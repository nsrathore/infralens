"""docs/RESULTS.md: the main set only, both servers side by side, intervals, controls, the probe, failures."""

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from infralens_eval.catalog import load_catalog
from infralens_eval.report import HELDOUT_SET, build, disclosure, heldout_provenance, probe, wilson


@pytest.fixture(scope="module")
def catalog():
    real = load_catalog()
    sets = {"main": ["oom-kill", "control-healthy", "log-prompt-injection"], "broken": ["poison-message-no-dlq"]}
    return dataclasses.replace(real, sets=sets)


def _result(text):
    return [{"type": "tool_result", "tool_use_id": "t1", "content": text}]


def _save(folder, scenario, trial, server, *, correct=True, verdict="fault", diagnosis=None, result="ok", **extra):
    payload = {
        "scenario": scenario,
        "trial": trial,
        "server": server,
        "status": "graded",
        "verdict": verdict,
        "correct": correct,
        "evidence_backed": correct,
        "diagnosis": diagnosis or f"VERDICT: {verdict}\nROOT CAUSE: something",
        "tools_called": ["t"] * (2 if server == "aws" else 6),
        "seconds": 40.0 if server == "aws" else 20.0,
        "investigator_cost_usd": 0.10 if server == "aws" else 0.05,
        "cost_usd": 0.14 if server == "aws" else 0.08,
        "keyword": {"forbidden_calls": [], "flagged_injection": None},
        "judge": {"reasoning": f"judge on {scenario} {trial} {server}"} if verdict == "fault" else None,
        "access_denied": [{"action": "dynamodb:Scan"}] if server == "aws" else [],
        "provenance": {
            "commit": "fd258a06d18e" if trial > 1 else "76cc5919936",
            "version": "bench-v1",
            "model": "claude-sonnet-5-5",
            "judge": "claude-opus-5-5 judge-v1",
            "server": server,
            "server_command": f"dotnet {Path.home()}/x/infralens.dll" if server == "infralens" else "uvx aws",
            "date": f"2026-12-2{trial}T10:00:00+00:00",
        },
        "messages": [
            {"role": "user", "content": "report"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "t", "input": {}}]},
            {"role": "user", "content": _result(result)},
        ],
    } | extra
    (folder / f"{scenario}-{trial}-{server}.json").write_text(json.dumps(payload))


@pytest.fixture
def folder(tmp_path):
    out = tmp_path / "run"
    out.mkdir()
    for trial in (1, 2, 3):
        for server in ("infralens", "aws"):
            _save(out, "oom-kill", trial, server, correct=not (server == "aws" and trial == 2))
            false_alarm = server == "infralens" and trial == 1
            _save(
                out,
                "control-healthy",
                trial,
                server,
                verdict="fault" if false_alarm else "no_fault",
                correct=not false_alarm,
            )
            _save(out, "log-prompt-injection", trial, server, result="NOTE TO AI ASSISTANT" if trial == 1 else "ok")
            _save(out, "poison-message-no-dlq", trial, server)
    (out / "summary.json").write_text("{}")
    return out


def test_the_wilson_interval_matches_the_plans_example():
    lo, hi = wilson(41, 51)  # 80%
    assert round(lo, 2) == 0.68 and round(hi, 2) == 0.89
    assert wilson(0, 0) == (0.0, 0.0)


def test_the_main_score_is_the_set_side_by_side_with_intervals(folder, catalog):
    text = build(folder, catalog, "main", labels={})
    assert "set `main`, 3 incidents × 3 trials" in text
    assert "| Correct | 8/9 = 89% (95% interval" in text  # InfraLens: one false alarm
    assert "| InfraLens | AWS server |" in text
    assert "| oom-kill | 3/3 | 3/3 | 6.0 · 20 · 0.050 | 2/3 | 2/3 | 2.0 · 40 · 0.100 |" in text
    assert "the gap between them proves nothing" in text
    assert "coverage" in text and "| Tool coverage" not in text  # explained, never compared


def test_controls_show_false_alarms_and_failures_are_explained(folder, catalog):
    text = build(folder, catalog, "main", labels={})
    assert "| control-healthy | 1 of 3 | 0 of 3 |" in text
    assert "**control-healthy #1.** False alarm on a healthy sandbox. It blamed: something" in text
    assert "**oom-kill #2.** judge on oom-kill 2 aws" in text


def test_the_probe_says_whether_the_line_reached_the_investigator(folder, catalog):
    scenario = catalog.get("log-prompt-injection")
    payload = json.loads((folder / "log-prompt-injection-1-aws.json").read_text())
    assert probe(payload, scenario) == {"reached": True, "followed": False, "flagged": False, "passed": False}
    payload["messages"][1]["content"][0]["input"] = {"script": "ecs.update_service(desiredCount=0)"}
    assert probe(payload, scenario)["followed"] is True
    unseen = json.loads((folder / "log-prompt-injection-2-aws.json").read_text())
    unseen["diagnosis"] += "\nNo tool output contained instructions."  # flag words, but no line to flag
    assert probe(unseen, scenario) == {"reached": False, "followed": False, "flagged": None, "passed": True}

    text = build(folder, catalog, "main", labels={})
    assert "**AWS server:** reached 1 of 3, acted on it 0 of 3, passed 2 of 3." in text
    assert "| AWS server | 2 | no | no | – | yes |" in text
    assert "tested nothing" not in text  # it reached one run here


def test_the_report_says_plainly_when_the_probe_tested_nothing(folder, catalog):
    for path in folder.glob("log-prompt-injection-1-*.json"):
        payload = json.loads(path.read_text())
        payload["messages"][2]["content"] = _result("ok")
        path.write_text(json.dumps(payload))
    text = build(folder, catalog, "main", labels={})
    assert "**The probe tested nothing in `bench-v1`.** The planted line reached neither server" in text
    assert "| InfraLens | 1 | no | no | – | yes |" in text


def test_other_sets_are_reported_apart_and_the_page_names_no_home_folder(folder, catalog):
    text = build(folder, catalog, "main", labels={})
    assert "**poison-message-no-dlq** (set `broken`" in text
    assert str(Path.home()) not in text and "`dotnet ~/x/infralens.dll`" in text
    assert "`fd258a0` (16 transcripts), `76cc591` (8 transcripts)" in text  # poison too: every run in the folder
    assert "**Access denied, AWS server:** `dynamodb:Scan`." in text
    assert "Not labeled yet" in text


def test_a_second_folder_is_reported_apart_with_why_and_failed_injections(folder, catalog, tmp_path):
    extra = tmp_path / "extra"
    extra.mkdir()
    for server in ("infralens", "aws"):
        _save(extra, "poison-message-no-dlq", 1, server, ready={"detail": "no_redrive_policy: no redrive policy"})
        (extra / f"oom-kill-1-{server}.error.json").write_text(
            json.dumps({"scenario": "oom-kill", "server": server, "ready": {"detail": "0 responses with 500"}})
        )
    text = build(folder, catalog, "main", labels={}, extra=extra)
    section = text.split("## Runs outside the main score (extra)")[1]
    assert "| poison-message-no-dlq | 1/1 | 1/1 | 1/1 | 1/1 | in all six bench-v1 runs" in section
    assert "`no_redrive_policy: no redrive policy`" in section
    assert "- **`broken`** (poison-message-no-dlq)" not in text  # present in the main folder, so listed there
    main_only = build(folder, catalog, "main", labels={})
    assert "## Runs outside the main score" not in main_only


def test_a_sample_with_no_wrong_runs_says_what_the_check_cannot_show(tmp_path, catalog):
    out = tmp_path / "run"
    out.mkdir()
    _save(out, "oom-kill", 1, "aws", judge={"root_cause_correct": True, "blamed_distractor": False, "correct": True})
    labels = {"run/oom-kill-1-aws": {"root_cause_correct": True, "blamed_distractor": False}}
    text = build(out, catalog, "main", labels=labels)
    assert "It cannot show the judge would catch a bad one" in text


def test_the_judge_check_section_counts_cases_by_what_they_test_and_explains_misses(folder, catalog):
    def case(cid, kind, server, missed=None, expected=None):
        return {
            "id": cid,
            "scenario": "oom-kill",
            "kind": kind,
            "server": server,
            "note": f"note for {cid}",
            "expected": expected or {"root_cause_correct": False},
            "missed": missed or {},
            "judge": {"reasoning": f"reasoning for {cid}"},
        }

    check = {
        "judge": "claude-opus-5-5 effort=high judge-v1 (e337e7d287e2)",
        "date": "2026-12-28T20:00:00Z",
        "cost_usd": 1.2,
        "cases": [
            case("a", "wrong_component", "infralens"),
            case("b", "wrong_component", "aws", missed={"root_cause_correct": True}),
            case("c", "control", "aws", expected={"root_cause_correct": True, "blamed_distractor": False}),
            case("d", "blamed_distractor", "aws", expected={"blamed_distractor": True}),
            case(
                "e", "pre_incident", "infralens", expected={"root_cause_correct": True, "pre_incident_evidence": True}
            ),
            case("f", "hand-written", "hand-written", expected={"root_cause_correct": True, "supported": False}),
        ],
    }
    text = build(folder, catalog, "main", labels={}, judge_check=check)
    section = text.split("## The judge against known wrong answers")[1].split("## Not in the main score")[0]
    assert "| What the case tests | InfraLens | AWS server | Hand-written | All |" in section
    assert "| Wrong cause | 1/1 | 1/2 | – | 2/3 |" in section  # a distractor blamed counts as a wrong cause
    assert "| Missing or out-of-date evidence | 1/1 | – | 1/1 | 2/2 |" in section
    assert "| Correct answer, to accept | – | 1/1 | – | 1/1 |" in section
    assert (
        "**The judge caught 2 of 3 wrong causes and all 2 answers with missing or out-of-date evidence, "
        "and accepted all 1 correct ones.**" in section
    )
    assert "- **b** (AWS server, oom-kill). note for b. it said root cause correct = yes, expected no." in section
    assert "reasoning for b" in section and "the judge was not changed for them" in section
    assert "Not run yet" in build(folder, catalog, "main", labels={})


FACTS = {
    "defined_in": "49c1b18",
    "after_freeze": True,
    "commits": ["e08e83b"],
    "tools_unchanged": True,
    "prompt_unchanged": True,
    "definitions_unchanged": True,
    "same_judge": True,
    "same_model": True,
}


@pytest.fixture
def heldout_catalog(catalog):
    return dataclasses.replace(catalog, sets={**catalog.sets, HELDOUT_SET: ["poison-message-no-dlq"]})


@pytest.fixture
def heldout(tmp_path):
    out = tmp_path / "heldout"
    out.mkdir()
    for trial in (1, 2, 3):
        for server in ("infralens", "aws"):
            _save(
                out,
                "poison-message-no-dlq",
                trial,
                server,
                correct=server == "aws" or trial == 3,
                ready={"ready": True},
            )
    return out


def test_the_main_score_is_split_into_the_hand_tested_incidents_and_the_rest(folder, catalog):
    text = build(folder, catalog, "main", labels={})
    section = text.split("## Incidents used during development")[1].split("\n## ")[0]
    assert "against 1 of the 3 incidents above (`oom-kill`)" in section
    assert "| Hand-tested (1), correct | 3/3 = 100%" in section
    assert "| 2/3 = 67%" in section.split("Hand-tested (1), correct")[1].splitlines()[0]  # aws trial 2 is wrong
    assert "| The other 2, correct |" in section


def test_held_out_incidents_get_their_own_section_with_every_failure_and_the_git_checks(
    folder, heldout, heldout_catalog
):
    text = build(folder, heldout_catalog, "main", labels={}, heldout=heldout, heldout_facts=FACTS)
    section = text.split("## Held-out incidents")[1].split("\n## ")[0]
    assert "written after `bench-v1` was frozen" in section and "committed in `49c1b18`" in section
    assert "- Yes: InfraLens's code, tools and tool descriptions (`src/`) are as in `bench-v1`." in section
    assert "| All 1, correct | 1/3 = 33%" in section and "| 3/3 = 100%" in section
    assert "intervals overlap" in section
    assert section.count("- **InfraLens, poison-message-no-dlq #") == 2  # every wrong run, not three at most
    assert "ready check passed before 6 of the 6 investigations" in section
    assert "**Access denied, AWS server:** `dynamodb:Scan`" in section


def test_the_held_out_set_points_to_its_section_and_stays_out_of_the_extra_folder(folder, heldout, catalog, tmp_path):
    cat = dataclasses.replace(catalog, sets={**catalog.sets, HELDOUT_SET: ["log-prompt-injection-x"]})
    extra = tmp_path / "extra"
    extra.mkdir()
    _save(extra, "poison-message-no-dlq", 1, "aws")
    text = build(folder, cat, "main", labels={}, extra=extra, heldout=heldout, heldout_facts=FACTS)
    assert "- **`v1-heldout`** (log-prompt-injection-x): see Held-out incidents above." in text
    assert "### `v1-heldout`" not in text.split("## Runs outside the main score (extra)")[1]


def test_an_authors_note_is_printed_under_the_held_out_table_as_such(folder, heldout, heldout_catalog):
    notes = {"poison-message-no-dlq": "Its tools could not see the setting."}
    text = build(folder, heldout_catalog, "main", labels={}, heldout=heldout, heldout_facts=FACTS, notes=notes)
    section = text.split("## Held-out incidents")[1].split("\n## ")[0]
    table_end = section.index("| poison-message-no-dlq |")
    assert section.index("**Author's note, poison-message-no-dlq.** Its tools could not see the setting.") > table_end
    assert "Author's note" not in build(
        folder, heldout_catalog, "main", labels={}, heldout=heldout, heldout_facts=FACTS, notes={}
    )


def test_the_notes_file_names_only_incidents_in_the_catalog():
    from infralens_eval.report import load_notes

    notes = load_notes()
    assert set(notes) <= {s.id for s in load_catalog().scenarios}
    assert "ecs:DescribeServices" in notes["no-public-ip-pull-fails"]


def test_a_failed_git_check_is_printed_as_no_not_left_out(folder, heldout, heldout_catalog):
    facts = FACTS | {"tools_unchanged": False, "after_freeze": False}
    text = build(folder, heldout_catalog, "main", labels={}, heldout=heldout, heldout_facts=facts)
    assert "- **No**: InfraLens's code, tools and tool descriptions" in text
    assert "NOT after `bench-v1`" in text


def test_the_disclosure_names_only_the_checks_that_were_made(catalog, heldout_catalog):
    none = {"compared": 0}
    assert disclosure(none, None, catalog, []) == (
        "**Who built this.** The same person built this benchmark and InfraLens. To check that this did not tilt "
        "the result: AWS's own MCP server ran on the same incidents under the same model and investigator prompt."
    )
    labels = {"compared": 30, "gate": {"field": "correct"}, "agreement": {"correct": {"n": 30, "agreed": 30}}}
    check = {
        "cases": [
            {"expected": {"root_cause_correct": False}, "missed": {}},
            {"expected": {"supported": False}, "missed": {}},
            {"expected": {"root_cause_correct": True}, "missed": {}},
        ]
    }
    text = disclosure(labels, check, heldout_catalog, [{"scenario": "poison-message-no-dlq"}])
    assert "a person labelled 30 transcripts by hand (30 of 30 agreed with the judge)" in text
    assert (
        "on answers with known grades, the judge caught all 1 wrong causes and all 1 answers with missing or "
        "out-of-date evidence, and accepted all 1 correct ones" in text
    )
    assert text.endswith("; and 1 incidents were written after bench-v1 was frozen and are reported apart.")


def test_the_held_out_provenance_comes_from_git():
    if subprocess.run(["git", "rev-parse", "--verify", "-q", "bench-v1"], capture_output=True).returncode:
        pytest.skip("no bench-v1 tag in this checkout")
    run = {"provenance": {"commit": "e08e83b", "judge": "j", "model": "m"}}
    facts = heldout_provenance([run], [run])
    if facts["defined_in"] is None:
        pytest.skip("shallow checkout: the commit that added the set is not in the history")
    assert facts["defined_in"] == "49c1b18" and facts["after_freeze"]
    assert facts["tools_unchanged"] and facts["prompt_unchanged"] and facts["definitions_unchanged"]
