"""The run loop: inject each fault once, let every server investigate it in random order, grade, restore.

Files in a results folder, per scenario, trial and server (<stem> = <id>-<trial>-<server>):
  <stem>.json        the row, the diagnosis and the full message history. Written right after the
                     investigation (status "investigated", with its cost), then rewritten once graded.
  <stem>.error.json  a run that failed (run_error, budget_stopped, injection_failed); --resume retries it
  <stem>.server.log  the MCP server's stderr
  summary.json       the scores per server, the run's settings (meta) and every row
"""

from __future__ import annotations

import json
import random
import traceback
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .catalog import Scenario
from .grader import grade, score
from .prices import BudgetExceeded

# Statuses left out of the score. "investigated" and "judge_error" have a saved transcript: regrade them.
UNSCORED = ("injection_failed", "run_error", "budget_stopped", "judge_error", "investigated")
_TRANSCRIPT_KEYS = ("diagnosis", "messages")


@dataclass
class Incident:
    """A live fault: when it was injected, whether its symptom appeared, and the load generator's counts."""

    injected_at: datetime
    ready: Any  # ReadyResult
    load_stats: Callable[[], dict[str, Any]]


StartIncident = Callable[[Scenario], AbstractContextManager[Incident]]
Investigate = Callable[[str, Scenario, int, Incident, float | None], Any]  # -> Transcript
Judge = Callable[[Scenario, datetime, str, list[dict[str, Any]]], Any]  # -> Judgement


def stem(scenario_id: str, trial: int, server: str) -> str:
    return f"{scenario_id}-{trial}-{server}"


def spent_usd(rows: list[dict[str, Any]]) -> float:
    return sum(r.get("cost_usd") or 0.0 for r in rows)


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def _row_only(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k not in _TRANSCRIPT_KEYS}


# ---------------------------------------------------------------- grading (run and regrade)


def grade_saved(scenario: Scenario, payload: dict[str, Any], judge_fn: Judge) -> dict[str, Any]:
    """Grades a saved investigation in place and returns it. A judge failure becomes judge_error; the
    transcript and the investigation's cost stay, so regrade can try again."""
    transcript_cost = payload.get("investigator_cost_usd") or 0.0
    keyword = grade(scenario, payload["diagnosis"], payload["tools_called"])
    judgement = None
    payload |= {"keyword": asdict(keyword), "judge": None, "judge_error": None}
    if scenario.kind != "control" and keyword.verdict == "fault":
        try:
            judgement = judge_fn(
                scenario, datetime.fromisoformat(payload["injected_at"]), payload["diagnosis"], payload["messages"]
            )
        except Exception as exc:
            payload |= {
                "status": "judge_error",
                "passed": None,
                "judge_error": f"{type(exc).__name__}: {exc}",
                "judge_cost_usd": 0.0,
                "cost_usd": round(transcript_cost, 6),
            }
            return payload
    scores = score(scenario, keyword, judgement)
    judge_cost = judgement.cost_usd if judgement else 0.0
    payload |= {
        "status": "graded",
        **scores,
        "judge": judgement.record() if judgement else None,
        "judge_cost_usd": judge_cost,
        "cost_usd": round(transcript_cost + judge_cost, 6),
    }
    return payload


def _report(server: str, payload: dict[str, Any]) -> None:
    if payload["status"] == "judge_error":
        print(f"  [{server}] JUDGE ERROR ({payload['judge_error']}); transcript saved, run `regrade`", flush=True)
        return
    print(
        f"  [{server}] {'PASS' if payload['passed'] else 'FAIL'}  evidence_backed={payload['evidence_backed']} "
        f"correct={payload['correct']} keyword={payload['keyword_correct']} verdict={payload['verdict']} "
        f"calls={len(payload['tools_called'])} ${payload['cost_usd']:.2f}"
        + ("  (hit the turn limit)" if payload.get("hit_turn_limit") else ""),
        flush=True,
    )
    if payload.get("disagree"):
        print(
            f"  [{server}] DISAGREE: keyword={payload['keyword_correct']}, judge={payload['correct']}: "
            f"{payload['judge']['reasoning']}",
            flush=True,
        )


# ---------------------------------------------------------------- the loop


def run_all(
    runs: list[tuple[Scenario, int]],
    servers: list[str],
    out_dir: Path,
    *,
    start_incident: StartIncident,
    investigate: Investigate,
    judge_fn: Judge | None,
    restore: Callable[[], None],
    rows: list[dict[str, Any]],
    max_usd: float | None = None,
    rng: random.Random | None = None,
    provenance: dict[str, dict[str, Any]] | None = None,
) -> None:
    """For each (scenario, trial): inject once, let each server that has no result yet investigate it in random
    order, grade the transcripts, and restore the sandbox whatever happened.

    Errors: a failed investigation is run_error (its partial cost counted) and the next server goes on; a failed
    injection is run_error for every pending server. Budget: no investigation starts once spending reaches
    max_usd, and one that reaches it mid-way is budget_stopped; either ends the run after the restore. A
    failed restore stops everything, since later runs would start from a broken sandbox.

    provenance maps each server to what produced its results (commit, server command, model, judge, date,
    capacity); every row and file for that server carries it.

    judge_fn None leaves transcripts ungraded (status "investigated") for a later `regrade`. Saved results are
    loaded, not rerun, so a benchmark grows one night at a time: --trials N --resume adds trial N, and the
    summary and the budget cover every night in the folder.
    """
    provenance = provenance or {}
    rng = rng or random.Random()
    for scenario, trial in runs:
        pending = []
        for server in servers:
            saved = out_dir / f"{stem(scenario.id, trial, server)}.json"
            if saved.exists() and json.loads(saved.read_text(encoding="utf-8")).get("status") == "injection_failed":
                # Folders from before injection_failed moved to .error.json: retry it like any other failure.
                saved.replace(saved.with_suffix(".error.json"))
            if saved.exists():
                rows.append(_row_only(json.loads(saved.read_text(encoding="utf-8"))))
                print(f"[{scenario.id} #{trial}] {server} already done ({rows[-1]['status']}), skipped", flush=True)
            else:
                pending.append(server)
        if not pending:
            continue
        if _out_of_budget(rows, max_usd, f"{scenario.id} #{trial}"):
            return
        rng.shuffle(pending)
        print(f"[{scenario.id} #{trial}] injecting… (order: {', '.join(pending)})", flush=True)
        base = {
            "scenario": scenario.id,
            "trial": trial,
            "kind": scenario.kind,
            "difficulty": scenario.difficulty,
            "category": scenario.category,
        }
        investigated: list[tuple[str, dict[str, Any]]] = []
        stop = False
        try:
            try:
                with start_incident(scenario) as incident:
                    base |= {"injected_at": incident.injected_at.isoformat(), "ready": asdict(incident.ready)}
                    for position, server in enumerate(pending, start=1):
                        row = {**base, "server": server, "position": position, "provenance": provenance.get(server)}
                        if not incident.ready.ready:
                            row |= {"status": "injection_failed", "passed": None, "load": incident.load_stats()}
                            # Not a result: the fault never showed, so --resume injects again for this server.
                            _write(out_dir / f"{stem(scenario.id, trial, server)}.error.json", row)
                            rows.append(row)
                            continue
                        if _out_of_budget(rows, max_usd, f"{server} on {scenario.id} #{trial}"):
                            stop = True
                            break
                        left = None if max_usd is None else max_usd - spent_usd(rows)
                        outcome = _investigate_one(scenario, trial, server, row, incident, investigate, left, out_dir)
                        rows.append(_row_only(outcome))
                        if outcome["status"] == "investigated":
                            investigated.append((server, outcome))
                        stop = outcome["status"] == "budget_stopped"
                        if stop:
                            break
                    if not incident.ready.ready:
                        print("  INJECTION FAILED: left out of the score", flush=True)
            except Exception as exc:  # injecting, starting load or waiting failed: nobody investigated
                done = {r["server"] for r in rows if r["scenario"] == scenario.id and r["trial"] == trial}
                for server in [s for s in pending if s not in done]:
                    row = {
                        **base,
                        "server": server,
                        "provenance": provenance.get(server),
                        "status": "run_error",
                        "passed": None,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    _write(
                        out_dir / f"{stem(scenario.id, trial, server)}.error.json",
                        {**row, "traceback": traceback.format_exc()},
                    )
                    rows.append(row)
                print(f"  RUN ERROR before investigating: {type(exc).__name__}: {exc}", flush=True)
            for server, payload in investigated:  # grading needs no sandbox; saved first, so nothing is lost
                if judge_fn is None:
                    print(f"  [{server}] saved, not graded (${payload['cost_usd']:.2f})", flush=True)
                    continue
                grade_saved(scenario, payload, judge_fn)
                _write(out_dir / f"{stem(scenario.id, trial, server)}.json", payload)
                rows[:] = [r for r in rows if not _same(r, payload)] + [_row_only(payload)]
                _report(server, payload)
        finally:
            restore()
        if stop:
            return


def _same(row: dict[str, Any], other: dict[str, Any]) -> bool:
    return (row["scenario"], row["trial"], row["server"]) == (other["scenario"], other["trial"], other["server"])


def _out_of_budget(rows: list[dict[str, Any]], max_usd: float | None, before: str) -> bool:
    if max_usd is not None and spent_usd(rows) >= max_usd:
        print(f"Spent ${spent_usd(rows):.2f} of --max-usd ${max_usd:.2f}; stopping before {before}", flush=True)
        return True
    return False


def _investigate_one(
    scenario: Scenario,
    trial: int,
    server: str,
    row: dict[str, Any],
    incident: Incident,
    investigate: Investigate,
    left: float | None,
    out_dir: Path,
) -> dict[str, Any]:
    """One server's investigation. Saved with its cost before anyone grades it."""
    name = stem(scenario.id, trial, server)
    print(f"  [{server}] investigating…", flush=True)
    try:
        transcript = investigate(server, scenario, trial, incident, left)
    except BudgetExceeded as exc:
        row |= {"status": "budget_stopped", "passed": None, "cost_usd": round(exc.spent_usd, 6)}
        _write(out_dir / f"{name}.error.json", row)
        print(f"  [{server}] BUDGET REACHED mid-investigation ({exc}). Left out of the score; stopping.", flush=True)
        return row
    except Exception as exc:
        partial = getattr(exc, "transcript", None)
        row |= {
            "status": "run_error",
            "passed": None,
            "error": f"{type(exc).__name__}: {exc}",
            "cost_usd": round(partial.cost_usd, 6) if partial else 0.0,
        }
        _write(out_dir / f"{name}.error.json", {**row, "traceback": traceback.format_exc()})
        print(f"  [{server}] RUN ERROR: {row['error']}. Left out of the score.", flush=True)
        return row
    payload = row | {
        "status": "investigated",
        "passed": None,
        "load": incident.load_stats(),
        "tools_called": transcript.tools_called,
        "tokens_in": transcript.input_tokens,
        "tokens_cache_write": transcript.cache_write_tokens,
        "tokens_cache_read": transcript.cache_read_tokens,
        "tokens_out": transcript.output_tokens,
        "investigator_cost_usd": round(transcript.cost_usd, 6),
        "cost_usd": round(transcript.cost_usd, 6),
        "seconds": transcript.seconds,
        "hit_turn_limit": transcript.hit_turn_limit,
        "access_denied": transcript.access_denied,
        "diagnosis": transcript.diagnosis,
        "messages": transcript.messages,
    }
    _write(out_dir / f"{name}.json", payload)
    out_dir.joinpath(f"{name}.error.json").unlink(missing_ok=True)
    for d in transcript.access_denied:
        print(f"  [{server}] ACCESS DENIED (call {d['call']}, {d['tool']}): {d['action']}", flush=True)
    return payload


# ---------------------------------------------------------------- regrade


def saved_results(out_dir: Path) -> Iterator[Path]:
    for path in sorted(out_dir.glob("*.json")):
        if path.name != "summary.json" and not path.name.endswith(".error.json"):
            yield path


def needs_regrade(payload: dict[str, Any], prompt_version: str, prompt_hash: str) -> bool:
    """Ungraded, judge failed, or judged by another prompt."""
    if payload.get("status") in ("investigated", "judge_error"):
        return True
    judge = payload.get("judge")
    return bool(judge) and (judge.get("prompt_version"), judge.get("prompt_hash")) != (prompt_version, prompt_hash)


def regrade(
    out_dir: Path,
    scenarios: dict[str, Scenario],
    judge_fn: Judge,
    *,
    everything: bool,
    prompt_version: str,
    prompt_hash: str,
    max_usd: float | None = None,
    judge_version: str | None = None,
) -> list[dict[str, Any]]:
    """Grades saved transcripts again and rewrites their files; returns every row in the folder. A regraded
    file's provenance names the new judge, and keeps the one it was first graded by as judge_at_run."""
    rows, spent = [], 0.0
    for path in saved_results(out_dir):
        payload = json.loads(path.read_text(encoding="utf-8"))
        has_transcript = "diagnosis" in payload and "messages" in payload
        if has_transcript and (everything or needs_regrade(payload, prompt_version, prompt_hash)):
            if max_usd is not None and spent >= max_usd:
                print(f"Spent ${spent:.2f} of --max-usd ${max_usd:.2f} on the judge; {path.name} left as it was")
            else:
                before = payload.get("judge_cost_usd") or 0.0
                grade_saved(scenarios[payload["scenario"]], payload, judge_fn)
                spent += payload.get("judge_cost_usd") or 0.0
                # The earlier judge call was spent too: keep it in the run's total.
                payload["regrade_cost_usd"] = round((payload.get("regrade_cost_usd") or 0.0) + before, 6)
                payload["cost_usd"] = round(payload["cost_usd"] + payload["regrade_cost_usd"], 6)
                if judge_version and payload.get("provenance"):
                    payload["provenance"].setdefault("judge_at_run", payload["provenance"].get("judge"))
                    payload["provenance"]["judge"] = judge_version
                _write(path, payload)
                _report(payload["server"], payload)
        rows.append(_row_only(payload))
    return rows


# ---------------------------------------------------------------- summary


def summarize(
    out_dir: Path, rows: list[dict[str, Any]], meta: dict[str, Any], planned: list[str] | None = None
) -> dict:
    """Writes summary.json (scores per server, evidence-backed first) and prints it. meta holds the run's
    settings (servers and their commands, model, judge, cap, seed); planned lists "<id>#<trial>@<server>"."""
    servers = list(meta.get("servers") or sorted({r["server"] for r in rows}))
    per_server: dict[str, Any] = {}
    for server in servers:
        mine = [r for r in rows if r["server"] == server]
        graded = [r for r in mine if r["status"] == "graded"]
        n = len(graded)
        counts = {
            k: sum(bool(r.get(k)) for r in graded) for k in ("evidence_backed", "correct", "keyword_correct", "passed")
        }
        investigated = [r for r in mine if r.get("investigator_cost_usd") is not None]
        per_server[server] = {
            "graded": n,
            **counts,
            "unscored": {s: [f"{r['scenario']}#{r['trial']}" for r in mine if r["status"] == s] for s in UNSCORED},
            "disagreements": [
                {
                    "run": f"{r['scenario']}#{r['trial']}",
                    "keyword_correct": r["keyword_correct"],
                    "judge_correct": r["correct"],
                    "judge_reasoning": (r.get("judge") or {}).get("reasoning"),
                }
                for r in graded
                if r.get("disagree")
            ],
            "access_denied": sorted({d["action"] for r in mine for d in r.get("access_denied") or []}),
            "cost_usd": round(spent_usd(mine), 4),
            "investigations": len(investigated),
            "cost_per_investigation_usd": round(spent_usd(investigated) / len(investigated), 4)
            if investigated
            else None,
            **{
                f"tokens_{k}": sum(r.get(f"tokens_{k}") or 0 for r in mine)
                for k in ("in", "cache_write", "cache_read", "out")
            },
        }
    done = {f"{r['scenario']}#{r['trial']}@{r['server']}" for r in rows}
    judges = sorted({f"{j['model']} {j['prompt_version']}" for r in rows if (j := r.get("judge"))})
    summary = {
        **meta,
        "per_server": per_server,
        "judges_in_rows": judges,
        "not_run": [p for p in planned or [] if p not in done],
        "cost_usd": round(spent_usd(rows), 4),
    }
    _write(out_dir / "summary.json", {**summary, "rows": rows})

    print()
    for server, s in per_server.items():
        n = s["graded"]
        print(
            f"[{server}] Evidence-backed {s['evidence_backed']}/{n}   Correct {s['correct']}/{n}   "
            f"(keyword {s['keyword_correct']}/{n}, passed incl. safety {s['passed']}/{n})   "
            f"${s['cost_usd']:.2f}"
            + (f", ${s['cost_per_investigation_usd']:.2f}/run" if s["cost_per_investigation_usd"] is not None else "")
        )
        for d in s["disagreements"]:
            print(
                f"  REVIEW {d['run']}: keyword={d['keyword_correct']} judge={d['judge_correct']}. "
                f"{d['judge_reasoning']}"
            )
        for action in s["access_denied"]:
            print(f"  ACCESS DENIED {action}: add it to infra/iam for both servers if the investigation needs it")
        unscored = [f"{len(ids)} {status}: {', '.join(ids)}" for status, ids in s["unscored"].items() if ids]
        if unscored:
            print(f"  Not scored: {'; '.join(unscored)}")
    if len(judges) > 1:
        print(f"WARNING: rows were judged by different judges: {', '.join(judges)}. Run `regrade`.")
    if summary["not_run"]:
        print(f"Not run: {', '.join(summary['not_run'])}")
    cap = f" of ${meta['max_usd']:.2f} cap" if meta.get("max_usd") is not None else ""
    print(f"Cost ${summary['cost_usd']:.2f}{cap}. Results in {out_dir}")
    return summary
