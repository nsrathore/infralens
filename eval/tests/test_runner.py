"""The run loop: one injection, every server, random order, transcripts saved before judging, regrade."""

import json
import random
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from infralens_eval.catalog import load_catalog
from infralens_eval.judge import Judgement
from infralens_eval.prices import BudgetExceeded
from infralens_eval.ready import ReadyResult
from infralens_eval.runner import (
    PENDING_BATCH,
    needs_regrade,
    regrade,
    regrade_plan,
    regrade_todo,
    run_all,
    spent_usd,
    summarize,
)

T0 = datetime(2026, 12, 17, 5, 0, tzinfo=UTC)
GOOD = {
    "root_cause_correct": True,
    "supported": True,
    "supporting_call": 1,
    "supporting_quote": "q",
    "blamed_distractor": False,
    "pre_incident_evidence": False,
    "reasoning": "ok",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


@pytest.fixture
def runs(catalog):
    return [(catalog.get("oom-kill"), 1), (catalog.get("control-healthy"), 1)]


class World:
    """Fakes for the sandbox, the servers and the judge, with a log of what happened in which order."""

    def __init__(self, ready=True, cost=0.10, fail=(), judge_fails=False, inject_fails=False):
        self.events, self.ready, self.cost, self.fail = [], ready, cost, set(fail)
        self.judge_fails, self.inject_fails = judge_fails, inject_fails

    @contextmanager
    def start_incident(self, scenario):
        self.events.append(f"inject {scenario.id}")
        if self.inject_fails:
            raise RuntimeError("terraform apply failed")
        yield SimpleNamespace(
            injected_at=T0,
            ready=ReadyResult(ready=self.ready, seconds=30.0, detail="d"),
            load_stats=lambda: {"by_status": {"200": 10}},
        )
        self.events.append(f"load stopped {scenario.id}")

    def investigate(self, server, scenario, trial, incident, left):
        self.events.append(f"investigate {server} {scenario.id}")
        if server in self.fail:
            exc = RuntimeError("server crashed")
            exc.transcript = SimpleNamespace(cost_usd=0.04)
            raise exc
        if left is not None and self.cost >= left:
            raise BudgetExceeded(self.cost, left)
        verdict = "no_fault" if scenario.kind == "control" else "fault"
        return SimpleNamespace(
            tools_called=["ecs_stopped_tasks"],
            input_tokens=1,
            cache_write_tokens=2,
            cache_read_tokens=3,
            output_tokens=4,
            cost_usd=self.cost,
            seconds=5.0,
            hit_turn_limit=False,
            access_denied=[],
            diagnosis=f"VERDICT: {verdict}\nROOT CAUSE: tasks exit 137, OOM killed (memory)",
            messages=[{"role": "user", "content": "x"}],
        )

    def judge(self, scenario, started_at, diagnosis, messages):
        self.events.append(f"judge {scenario.id}")
        if self.judge_fails:
            raise RuntimeError("judge overloaded")
        return Judgement(**GOOD, prompt_hash="h", cost_usd=0.05)

    def restore(self):
        self.events.append("restore")


def _provenance(server):
    return {
        "commit": "abc123",
        "version": "bench-v1",
        "server": server,
        "server_command": f"{server}-cmd",
        "model": "claude-sonnet-5-5",
        "judge": "claude-opus-5-5 effort=high judge-v1 (h)",
        "date": "2026-12-18T09:00:00+00:00",
        "capacity_provider": "FARGATE",
    }


def _run(world, runs, tmp_path, servers=("infralens", "aws"), max_usd=None, seed=7, grade=True):
    rows = []
    run_all(
        runs,
        list(servers),
        tmp_path,
        start_incident=world.start_incident,
        investigate=world.investigate,
        judge_fn=world.judge if grade else None,
        restore=world.restore,
        rows=rows,
        max_usd=max_usd,
        rng=random.Random(seed),
        provenance={s: _provenance(s) for s in servers},
    )
    return rows


def test_one_injection_both_servers_random_order_graded_then_restored(runs, tmp_path):
    world = World()
    rows = _run(world, runs, tmp_path)
    oom = [e for e in world.events if "oom-kill" in e or e == "restore"][
        :7
    ]  # inject, 2 investigations, load off, 2 judge calls, restore
    assert oom[0] == "inject oom-kill" and oom.count("inject oom-kill") == 1
    assert {e for e in oom if e.startswith("investigate")} == {
        "investigate infralens oom-kill",
        "investigate aws oom-kill",
    }
    assert oom.index("load stopped oom-kill") < oom.index("judge oom-kill") < oom.index("restore") == 6
    assert world.events.count("restore") == 2  # once per injection, not per server
    assert sorted((r["scenario"], r["server"], r["status"]) for r in rows) == [
        ("control-healthy", "aws", "graded"),
        ("control-healthy", "infralens", "graded"),
        ("oom-kill", "aws", "graded"),
        ("oom-kill", "infralens", "graded"),
    ]
    oom_rows = sorted((r for r in rows if r["scenario"] == "oom-kill"), key=lambda r: r["position"])
    assert [r["position"] for r in oom_rows] == [1, 2] and all(r["injected_at"] == T0.isoformat() for r in oom_rows)
    assert oom_rows[0]["cost_usd"] == pytest.approx(0.15)  # investigator 0.10 + judge 0.05
    saved = json.loads((tmp_path / "oom-kill-1-aws.json").read_text())
    assert (
        saved["server"] == "aws" and saved["diagnosis"].startswith("VERDICT") and saved["judge"]["prompt_hash"] == "h"
    )


def test_the_order_is_random_but_repeatable_with_the_seed(catalog, tmp_path):
    many = [(catalog.get("oom-kill"), t) for t in range(1, 21)]

    def orders(seed, folder):
        folder.mkdir()
        world = World()
        _run(world, many, folder, seed=seed)
        return [e.split()[1] for e in world.events if e.startswith("investigate")][::2]  # who went first

    first = orders(1, tmp_path / "a")
    assert first == orders(1, tmp_path / "b")
    assert set(first) == {"infralens", "aws"}  # both go first sometimes


def test_a_judge_error_keeps_the_transcript_and_its_cost(runs, tmp_path):
    rows = _run(World(judge_fails=True), runs[:1], tmp_path)
    assert {r["status"] for r in rows} == {"judge_error"}
    assert all(r["cost_usd"] == pytest.approx(0.10) for r in rows)  # the investigation still counts
    saved = json.loads((tmp_path / "oom-kill-1-infralens.json").read_text())
    assert saved["status"] == "judge_error" and saved["messages"] and "judge overloaded" in saved["judge_error"]


def test_a_crashed_investigation_counts_its_cost_and_the_other_server_still_runs(runs, tmp_path):
    rows = _run(World(fail={"aws"}), runs[:1], tmp_path)
    by_server = {r["server"]: r for r in rows}
    assert by_server["aws"]["status"] == "run_error" and by_server["aws"]["cost_usd"] == pytest.approx(0.04)
    assert by_server["infralens"]["status"] == "graded"
    assert (tmp_path / "oom-kill-1-aws.error.json").exists() and not (tmp_path / "oom-kill-1-aws.json").exists()


def test_injection_failed_and_inject_errors_cover_every_server_and_still_restore(runs, tmp_path):
    (tmp_path / "a").mkdir()
    world = World(ready=False)
    rows = _run(world, runs[:1], tmp_path / "a")
    assert {(r["server"], r["status"]) for r in rows} == {
        ("infralens", "injection_failed"),
        ("aws", "injection_failed"),
    }
    assert not [e for e in world.events if e.startswith(("investigate", "judge"))] and "restore" in world.events

    (tmp_path / "b").mkdir()
    world = World(inject_fails=True)
    rows = _run(world, runs[:1], tmp_path / "b")
    assert {(r["server"], r["status"]) for r in rows} == {("infralens", "run_error"), ("aws", "run_error")}
    assert world.events[-1] == "restore"


def test_ctrl_c_still_restores_and_a_failed_restore_stops_the_run(runs, tmp_path):
    world = World()
    world.investigate = lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        _run(world, runs, tmp_path)
    assert world.events[-1] == "restore"

    world = World()
    world.restore = lambda: (_ for _ in ()).throw(RuntimeError("Sandbox not healthy after 15 minutes"))
    with pytest.raises(RuntimeError, match="not healthy"):
        _run(world, runs, tmp_path)
    assert world.events.count("inject control-healthy") == 0


def test_max_usd_stops_between_servers_and_mid_investigation(runs, tmp_path):
    (tmp_path / "a").mkdir()
    world = World(cost=0.30)
    rows = _run(world, runs, tmp_path / "a", max_usd=0.40)
    statuses = sorted(r["status"] for r in rows)
    # first server: 0.30 + 0.05 judge... the second has 0.10 left and needs 0.30: stopped mid-way
    assert statuses == ["budget_stopped", "graded"]
    assert "inject control-healthy" not in world.events and world.events[-1] == "restore"


def test_resume_reinjects_only_for_servers_without_a_result(runs, tmp_path):
    _run(World(fail={"aws"}), runs[:1], tmp_path)
    world = World()
    rows = _run(world, runs[:1], tmp_path)
    assert [e for e in world.events if e.startswith("investigate")] == ["investigate aws oom-kill"]
    assert {(r["server"], r["status"]) for r in rows} == {("infralens", "graded"), ("aws", "graded")}

    world = World()
    _run(world, runs[:1], tmp_path)
    assert world.events == []  # everything done: no injection at all


# ---------------------------------------------------------------- regrade


def test_regrade_grades_judge_errors_and_stale_prompts_and_keeps_every_cost(catalog, runs, tmp_path):
    _run(World(judge_fails=True), runs[:1], tmp_path)
    world = World()
    rows = regrade(
        tmp_path,
        {s.id: s for s in catalog.scenarios},
        world.judge,
        everything=False,
        prompt_version="judge-v1",
        prompt_hash="h",
    )
    assert {r["status"] for r in rows} == {"graded"} and world.events.count("judge oom-kill") == 2
    assert all(r["cost_usd"] == pytest.approx(0.15) for r in rows)

    world = World()
    regrade(
        tmp_path,
        {s.id: s for s in catalog.scenarios},
        world.judge,
        everything=False,
        prompt_version="judge-v1",
        prompt_hash="h",
    )
    assert world.events == []  # nothing stale

    rows = regrade(
        tmp_path,
        {s.id: s for s in catalog.scenarios},
        world.judge,
        everything=False,
        prompt_version="judge-v2",
        prompt_hash="new",
    )
    assert world.events.count("judge oom-kill") == 2
    assert all(r["cost_usd"] == pytest.approx(0.20) for r in rows)  # both judge calls are in the total
    assert not needs_regrade({"status": "graded", "judge": None}, "judge-v2", "new")  # controls: no judge


def test_regrade_judges_a_run_once_read_as_no_verdict_that_the_grader_now_accepts(catalog, runs, tmp_path):
    _run(World(), runs[:1], tmp_path)
    path = next(p for p in sorted(tmp_path.glob("*.json")) if p.name != "summary.json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    # As bench-v1 saved it: a bold verdict line, read as no verdict, so the judge was never asked.
    payload["diagnosis"] = "**VERDICT: fault**\n" + payload["diagnosis"].split("\n", 1)[1]
    payload["judge"] = None
    path.write_text(json.dumps(payload), encoding="utf-8")

    world = World()
    scenarios = {s.id: s for s in catalog.scenarios}
    regrade(tmp_path, scenarios, world.judge, everything=False, prompt_version="judge-v1", prompt_hash="h")
    assert world.events == ["judge oom-kill"]  # only that run; the other one already has its grade
    assert json.loads(path.read_text(encoding="utf-8"))["judge"]


def test_regrade_dry_run_lists_the_files_and_estimates_from_earlier_judge_calls(catalog, runs, tmp_path):
    tmp_path = tmp_path / "alone" / "run"  # no sibling folders to estimate from
    tmp_path.mkdir(parents=True)
    _run(World(), runs[:1], tmp_path)
    paths = [p for p in sorted(tmp_path.glob("*.json")) if p.name != "summary.json"]
    for path in paths:  # as if both were judged in a batch
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["judge"] = (payload["judge"] or {}) | {"cost_usd": 0.04, "batch": True}
        path.write_text(json.dumps(payload), encoding="utf-8")
    bold = paths[0]
    payload = json.loads(bold.read_text(encoding="utf-8"))
    payload["diagnosis"] = "**VERDICT: fault**\n" + payload["diagnosis"].split("\n", 1)[1]
    payload["judge"] = None
    bold.write_text(json.dumps(payload), encoding="utf-8")

    scenarios = {s.id: s for s in catalog.scenarios}
    todo = regrade_todo(tmp_path, scenarios, everything=False, prompt_version="judge-v1", prompt_hash="h")
    assert todo == [bold]
    plan = regrade_plan(tmp_path, scenarios, todo, batch=True)
    assert plan["files"] == [
        {"file": bold.name, "judge": True, "estimate_usd": 0.04, "max_seen_usd": 0.04, "measured_from": 1}
    ]
    assert regrade_plan(tmp_path, scenarios, todo, batch=False)["estimate_usd"] == 0.0  # no standard calls seen
    assert regrade_plan(tmp_path, scenarios, todo, batch=False)["source"] is None


def test_a_new_folder_is_estimated_from_the_judge_calls_in_other_results_folders(catalog, runs, tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    _run(World(), runs[:1], old)
    for path in old.glob("*-1-*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["judge"] = (payload["judge"] or {}) | {"cost_usd": 0.05, "batch": True}
        path.write_text(json.dumps(payload), encoding="utf-8")
    _run(World(), runs[:1], new, grade=False)

    scenarios = {s.id: s for s in catalog.scenarios}
    todo = regrade_todo(new, scenarios, everything=False, prompt_version="judge-v1", prompt_hash="h")
    plan = regrade_plan(new, scenarios, todo, batch=True)
    assert plan["source"] == "other results folders"
    assert plan["estimate_usd"] == pytest.approx(0.05 * len([f for f in plan["files"] if f["judge"]]))


def test_an_old_sibling_file_without_a_server_field_counts_toward_any_server(catalog, runs, tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"  # old: an early pilot, saved before results named a server
    old.mkdir()
    new.mkdir()
    _run(World(), runs[:1], old)
    for path in old.glob("*-1-*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("server")
        payload["judge"] = (payload["judge"] or {}) | {"cost_usd": 0.07, "batch": False}
        path.write_text(json.dumps(payload), encoding="utf-8")
    _run(World(), runs[:1], new, grade=False)

    scenarios = {s.id: s for s in catalog.scenarios}
    todo = regrade_todo(new, scenarios, everything=False, prompt_version="judge-v1", prompt_hash="h")
    plan = regrade_plan(new, scenarios, todo, batch=False)  # used to raise KeyError: 'server'
    judged = [f for f in plan["files"] if f["judge"]]
    assert judged and all(f["estimate_usd"] == 0.07 for f in judged)


def test_summary_scores_each_server_and_reports_cost_per_investigation(runs, tmp_path):
    rows = _run(World(), runs, tmp_path)
    summary = summarize(
        tmp_path,
        rows,
        {"servers": ["infralens", "aws"], "max_usd": None},
        [
            "oom-kill#1@infralens",
            "oom-kill#1@aws",
            "control-healthy#1@infralens",
            "control-healthy#1@aws",
            "missing-gsi#1@aws",
        ],
    )
    for server in ("infralens", "aws"):
        s = summary["per_server"][server]
        assert (s["graded"], s["evidence_backed"], s["correct"]) == (2, 2, 2)
        assert s["cost_per_investigation_usd"] == pytest.approx(0.125)  # (0.15 + 0.10) / 2: judge included
    assert summary["not_run"] == ["missing-gsi#1@aws"]
    assert json.loads((tmp_path / "summary.json").read_text())["per_server"]["aws"]["graded"] == 2


def test_resume_injects_again_after_injection_failed_and_counts_each_server_once(runs, tmp_path):
    _run(World(ready=False), runs[:1], tmp_path)
    for server in ("infralens", "aws"):  # a failure, not a result
        assert (tmp_path / f"oom-kill-1-{server}.error.json").exists()
        assert not (tmp_path / f"oom-kill-1-{server}.json").exists()
    world = World()
    rows = _run(world, runs[:1], tmp_path)
    assert world.events.count("inject oom-kill") == 1
    assert sorted(e for e in world.events if e.startswith("investigate")) == [
        "investigate aws oom-kill",
        "investigate infralens oom-kill",
    ]
    assert sorted((r["server"], r["status"]) for r in rows) == [("aws", "graded"), ("infralens", "graded")]
    assert not list(tmp_path.glob("*.error.json"))  # the old failures are cleared once a result exists
    summary = summarize(tmp_path, rows, {"servers": ["infralens", "aws"]})
    assert all(s["graded"] == 1 and not s["unscored"]["injection_failed"] for s in summary["per_server"].values())


def test_resume_retries_injection_failed_left_in_a_result_file_by_older_runs(runs, tmp_path):
    old = {"scenario": "oom-kill", "trial": 1, "server": "aws", "status": "injection_failed", "passed": None}
    (tmp_path / "oom-kill-1-aws.json").write_text(json.dumps(old))
    world = World()
    rows = _run(world, runs[:1], tmp_path)
    assert world.events.count("inject oom-kill") == 1
    assert [r["status"] for r in rows if r["server"] == "aws"] == ["graded"]
    assert json.loads((tmp_path / "oom-kill-1-aws.json").read_text())["status"] == "graded"


def test_every_result_and_error_file_says_what_produced_it(catalog, runs, tmp_path):
    for name, world, kwargs in [
        ("ok", World(), {}),
        ("not_ready", World(ready=False), {}),
        ("inject_error", World(inject_fails=True), {}),
        ("crash", World(fail={"aws"}), {}),
        ("budget", World(cost=0.30), {"max_usd": 0.20}),
    ]:
        (tmp_path / name).mkdir()
        rows = _run(world, runs[:1], tmp_path / name, **kwargs)
        files = list((tmp_path / name).glob("oom-kill-1-*.json"))
        assert files, name
        for f in files:
            server = f.name.split("-")[3].split(".")[0]
            assert json.loads(f.read_text())["provenance"] == _provenance(server), (name, f.name)
        assert all(r["provenance"]["server"] == r["server"] for r in rows), name


def test_regrade_names_the_new_judge_and_keeps_the_one_the_run_used(catalog, runs, tmp_path):
    _run(World(), runs[:1], tmp_path)
    regrade(
        tmp_path,
        {s.id: s for s in catalog.scenarios},
        World().judge,
        everything=True,
        prompt_version="judge-v2",
        prompt_hash="new",
        judge_version="claude-opus-5-5 effort=high judge-v2 (new)",
    )
    provenance = json.loads((tmp_path / "oom-kill-1-aws.json").read_text())["provenance"]
    assert provenance["judge"] == "claude-opus-5-5 effort=high judge-v2 (new)"
    assert provenance["judge_at_run"] == "claude-opus-5-5 effort=high judge-v1 (h)"
    assert provenance["commit"] == "abc123"


def test_three_nights_add_one_trial_each_ungraded_then_one_regrade(catalog, tmp_path):
    # Night N: --trials N --resume <folder>, with the cap growing each night (6, 11, 16 in the real plan).
    scenarios = [catalog.get("oom-kill"), catalog.get("control-healthy")]
    for night, cap in ((1, 0.6), (2, 1.1), (3, 1.6)):
        world = World()
        plan = [(s, t) for t in range(1, night + 1) for s in scenarios]
        rows = _run(world, plan, tmp_path, grade=False, max_usd=cap)
        injected = sorted(e for e in world.events if e.startswith("inject"))
        assert injected == ["inject control-healthy", "inject oom-kill"]  # only the new trial is injected
        assert not [e for e in world.events if e.startswith("judge")]  # grading waits for the batch
        assert len(rows) == 4 * night  # earlier nights' results are loaded, so the summary covers all of them
    assert {r["status"] for r in rows} == {"investigated"} and len(rows) == 12
    assert spent_usd(rows) == pytest.approx(12 * 0.10)

    judge = World()
    graded = regrade(
        tmp_path,
        {s.id: s for s in catalog.scenarios},
        judge.judge,
        everything=False,
        prompt_version="judge-v1",
        prompt_hash="h",
        max_usd=7,
    )
    assert {r["status"] for r in graded} == {"graded"} and len(graded) == 12
    assert judge.events.count("judge oom-kill") == 6  # faults only: controls are graded on the verdict line
    summary = summarize(tmp_path, graded, {"servers": ["infralens", "aws"]})
    assert all(s["graded"] == 6 for s in summary["per_server"].values())


class FakeBatch:
    """BatchJudge's interface: submit() returns an id; collect() returns a Judgement or an error per custom_id."""

    def __init__(self, cost=0.025, fail=(), interrupt=False):
        self.cost, self.fail, self.interrupt = cost, set(fail), interrupt
        self.submitted, self.collected, self.items = [], [], {}

    def submit(self, items):
        batch_id = f"b{len(self.submitted) + 1}"
        self.submitted.append([cid for cid, *_ in items])
        self.items[batch_id] = items
        return batch_id

    def collect(self, batch_id):
        self.collected.append(batch_id)
        if self.interrupt:
            raise KeyboardInterrupt
        return {
            cid: RuntimeError("batch request expired")
            if cid in self.fail
            else Judgement(**GOOD, prompt_hash="h", cost_usd=self.cost, batch=True)
            for cid, *_ in self.items.get(batch_id, [])
        }


def _three_ungraded_nights(catalog, tmp_path):
    scenarios = [catalog.get("oom-kill"), catalog.get("control-healthy")]
    plan = [(s, t) for t in range(1, 4) for s in scenarios]
    _run(World(), plan, tmp_path, grade=False)


def _regrade(catalog, tmp_path, batch, **kwargs):
    return regrade(
        tmp_path,
        {s.id: s for s in catalog.scenarios},
        World(judge_fails=True).judge,  # never called in batch mode
        everything=False,
        prompt_version="judge-v1",
        prompt_hash="h",
        judge_version="claude-opus-5-5 effort=high judge-v1 (h)",
        batch=batch,
        **kwargs,
    )


def test_batch_regrade_judges_faults_only_in_batches_and_records_batch_costs(catalog, tmp_path):
    _three_ungraded_nights(catalog, tmp_path)  # 12 transcripts: 6 oom-kill, 6 control-healthy
    batch = FakeBatch()
    rows = _regrade(catalog, tmp_path, batch, batch_size=5)
    assert {r["status"] for r in rows} == {"graded"} and len(rows) == 12
    # Files go in name order, 5 a batch: 5 controls (nothing to judge, no batch), 1 control + 4 faults, 2 faults.
    assert [len(ids) for ids in batch.submitted] == [4, 2]
    assert all(cid.startswith("r") and len(cid) <= 64 for ids in batch.submitted for cid in ids)
    oom = [r for r in rows if r["scenario"] == "oom-kill"]
    assert all(r["judge"]["batch"] and r["judge_cost_usd"] == pytest.approx(0.025) for r in oom)
    assert all(r["cost_usd"] == pytest.approx(0.125) for r in oom)
    assert not (tmp_path / PENDING_BATCH).exists()


def test_batch_regrade_checks_the_cap_between_batches_and_failed_requests_are_retried(catalog, tmp_path):
    _three_ungraded_nights(catalog, tmp_path)
    batch = FakeBatch(cost=0.04, fail={"r006-oom-kill-1-aws"})
    rows = _regrade(catalog, tmp_path, batch, batch_size=4, max_usd=0.03)
    # 4 controls (free); then 2 controls + 2 faults, one expired: $0.04, past the cap, so the last 4 faults wait.
    assert batch.submitted == [["r006-oom-kill-1-aws", "r007-oom-kill-1-infralens"]]
    statuses = sorted(r["status"] for r in rows)
    assert statuses.count("judge_error") == 1 and statuses.count("investigated") == 4

    batch = FakeBatch(cost=0.04)
    rows = _regrade(catalog, tmp_path, batch, batch_size=4)
    assert {r["status"] for r in rows} == {"graded"}
    assert sum(len(ids) for ids in batch.submitted) == 5  # the expired one and the four left by the cap


def test_a_stopped_batch_regrade_collects_its_batch_instead_of_paying_again(catalog, tmp_path):
    _three_ungraded_nights(catalog, tmp_path)
    with pytest.raises(KeyboardInterrupt):
        _regrade(catalog, tmp_path, FakeBatch(interrupt=True), batch_size=4)
    pending = json.loads((tmp_path / PENDING_BATCH).read_text())
    assert pending["batch_id"] == "b1" and len(pending["files"]) == 4

    with pytest.raises(RuntimeError, match="still pending; run regrade with --batch"):
        _regrade(catalog, tmp_path, None)  # a plain regrade would judge those transcripts a second time

    batch = FakeBatch()
    batch.items["b1"] = [(cid, None, None, None, None) for cid in pending["ids"].values()]
    rows = _regrade(catalog, tmp_path, batch, batch_size=4)
    assert batch.collected[0] == "b1" and set(pending["ids"].values()).isdisjoint(*batch.submitted)
    assert {r["status"] for r in rows} == {"graded"} and not (tmp_path / PENDING_BATCH).exists()


def test_each_nights_cap_counts_the_earlier_nights(catalog, tmp_path):
    oom = catalog.get("oom-kill")
    _run(World(cost=0.30), [(oom, 1)], tmp_path, grade=False)  # night 1 spends 0.60
    rows = _run(World(cost=0.30), [(oom, 1), (oom, 2)], tmp_path, grade=False, max_usd=0.80)
    assert [r["status"] for r in rows if r["trial"] == 2] == ["budget_stopped"]  # 0.20 left, needs 0.30
