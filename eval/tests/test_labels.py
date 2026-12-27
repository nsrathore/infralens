"""Your own labels: a random sample of judged runs, server hidden, no grades shown, saved after every answer."""

import json

import pytest

from infralens_eval.catalog import load_catalog
from infralens_eval.judge import Judgement
from infralens_eval.labels import (
    QUESTIONS,
    compare,
    derived,
    draw_sample,
    judged_runs,
    label_folder,
    load_labels,
    load_samples,
    print_comparison,
    render,
)


@pytest.fixture(scope="module")
def scenarios():
    return {s.id: s for s in load_catalog().scenarios}


def _save(folder, scenario, trial, server, verdict="fault", graded=False):
    payload = {
        "scenario": scenario,
        "trial": trial,
        "server": server,
        "status": "graded" if graded else "investigated",
        "injected_at": "2026-12-24T17:30:00+00:00",
        "diagnosis": f"VERDICT: {verdict}\nROOT CAUSE: tasks exit 137, OOM killed",
        "tools_called": ["ecs_stopped_tasks"],
        "messages": [
            {"role": "user", "content": "report"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t1", "name": "ecs_stopped_tasks", "input": {}}],
            },
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "exit code 137"}]},
        ],
    }
    if graded:
        payload |= {"keyword": {"correct": True}, "judge": {"reasoning": "JUDGE SAYS"}, "passed": True}
    (folder / f"{scenario}-{trial}-{server}.json").write_text(json.dumps(payload))


@pytest.fixture
def folder(tmp_path):
    out = tmp_path / "20261224T172846Z-infralens-aws"
    out.mkdir()
    _save(out, "oom-kill", 1, "aws", graded=True)
    _save(out, "oom-kill", 1, "infralens")
    _save(out, "wrong-queue-url", 1, "aws", verdict="no_fault")  # called no fault: the judge never sees it
    _save(out, "control-healthy", 1, "aws", verdict="no_fault")  # controls: graded on the verdict line
    (out / "summary.json").write_text("{}")
    (out / "poison-message-no-dlq-1-aws.error.json").write_text("{}")
    return out


def test_only_the_transcripts_the_judge_grades_are_candidates(folder, scenarios):
    assert [p.name for p, *_ in judged_runs(folder, scenarios)] == ["oom-kill-1-aws.json", "oom-kill-1-infralens.json"]
    assert judged_runs(folder, scenarios, only={"wrong-queue-url"}) == []  # --set: only its scenarios


def test_the_sample_takes_the_same_number_from_each_server_at_random_and_repeats_with_its_seed(tmp_path, scenarios):
    out = tmp_path / "run"
    out.mkdir()
    for trial in (1, 2, 3):
        for server in ("aws", "infralens"):
            _save(out, "oom-kill", trial, server)
    runs = judged_runs(out, scenarios)
    drawn = draw_sample(runs, per_server=2, seed=1)
    assert len(drawn) == 4 and sum(s.endswith("-aws") for s in drawn) == 2
    assert drawn == draw_sample(runs, per_server=2, seed=1)
    assert any(draw_sample(runs, per_server=2, seed=s) != drawn for s in range(2, 20))
    with pytest.raises(ValueError, match="only 3 judged runs from aws"):
        draw_sample(runs, per_server=4, seed=1)


def test_the_view_hides_the_server_its_tools_and_any_grade(folder, scenarios):
    payload = json.loads((folder / "oom-kill-1-aws.json").read_text())
    payload["diagnosis"] += "\nEVIDENCE: `ecs_stopped_tasks` and aws___run_script showed exit 137"
    text = render(payload, scenarios["oom-kill"], {"ecs_stopped_tasks"})
    assert scenarios["oom-kill"].ground_truth.root_cause.strip() in text
    assert "ROOT CAUSE: tasks exit 137" in text and "[tool] and [tool] showed exit 137" in text
    assert "aws" not in text.splitlines()[1] and "infralens" not in text.splitlines()[1]  # header: no server
    assert "ecs_stopped_tasks" not in text and "tool_result" not in text  # no tool output
    assert "JUDGE SAYS" not in text and "passed" not in text and "keyword" not in text


def test_answers_are_saved_one_by_one_on_one_kept_sample_and_quit_keeps_them(folder, scenarios, tmp_path):
    labels_file = tmp_path / "labels.yaml"
    answers = iter(["y", "x", "n", "pool error was earlier", "q"])
    shown = []
    labeled = label_folder(
        folder, scenarios, per_server=1, seed=3, path=labels_file, ask=lambda _: next(answers), show=shown.append
    )

    assert labeled == 1
    sample = load_samples(labels_file)[folder.name]
    assert sample["seed"] == 3 and sorted(sample["runs"]) == ["oom-kill-1-aws", "oom-kill-1-infralens"]
    (key,) = load_labels(labels_file)
    assert key == f"{folder.name}/{sample['runs'][0]}"  # in the drawn order
    label = load_labels(labels_file)[key]
    assert {k: label[k] for k in ("root_cause_correct", "blamed_distractor", "note")} == {
        "root_cause_correct": True,
        "blamed_distractor": False,  # "x" is asked again
        "note": "pool error was earlier",
    }

    # The next session keeps the same sample (another seed changes nothing) and starts with what's left.
    answers = iter(["s"])
    label_folder(folder, scenarios, seed=99, path=labels_file, ask=lambda _: next(answers), show=shown.append)
    assert load_samples(labels_file)[folder.name] == sample
    assert f"1 of 2 sampled runs left to label in {folder.name}." in shown
    assert len(load_labels(labels_file)) == 1


def test_the_questions_are_the_judges():
    from infralens_eval.judge import JUDGE_SCHEMA

    assert {f for f, _ in QUESTIONS} <= set(JUDGE_SCHEMA["properties"])


# ---------------------------------------------------------------- label-compare


def _judged(folder, stem, **answers):
    path = folder / f"{stem}.json"
    payload = json.loads(path.read_text())
    judge = {
        "root_cause_correct": True,
        "supported": True,
        "blamed_distractor": False,
        "pre_incident_evidence": False,
        "reasoning": f"reasoning for {stem}",
        "model": "claude-opus-5-5",
        "prompt_version": "judge-v1",
        "prompt_hash": "h",
    } | answers
    j = Judgement(
        **{
            k: judge[k]
            for k in ("root_cause_correct", "supported", "blamed_distractor", "pre_incident_evidence", "reasoning")
        },
        supporting_call=1,
        supporting_quote="q",
    )
    judge |= {"correct": j.correct, "evidence_backed": j.evidence_backed}
    path.write_text(json.dumps(payload | {"status": "graded", "judge": judge}))


def _label(**answers):
    return {
        "root_cause_correct": True,
        "supported": True,
        "blamed_distractor": False,
        "pre_incident_evidence": False,
    } | answers


def test_derived_verdicts_match_the_judges_own_rule():
    for rc in (True, False):
        for sup in (True, False):
            for blamed in (True, False):
                for pre in (True, False):
                    answers = {
                        "root_cause_correct": rc,
                        "supported": sup,
                        "blamed_distractor": blamed,
                        "pre_incident_evidence": pre,
                    }
                    j = Judgement(**answers, supporting_call=0, supporting_quote="", reasoning="")
                    assert derived(answers) == {"correct": j.correct, "evidence_backed": j.evidence_backed}
                    two = {"root_cause_correct": rc, "blamed_distractor": blamed}
                    assert derived(two) == {"correct": j.correct}  # what `label` asks


def test_compare_counts_agreement_per_field_and_lists_each_disagreement(folder):
    _judged(folder, "oom-kill-1-aws")
    _judged(folder, "oom-kill-1-infralens", supported=False)
    _judged(folder, "wrong-queue-url-1-aws")  # judged but never labeled
    labels = {
        f"{folder.name}/oom-kill-1-aws": _label(),
        f"{folder.name}/oom-kill-1-infralens": _label(note="call 1 shows exit 137"),
        f"{folder.name}/control-healthy-1-aws": _label(),  # labeled, no judge record
    }

    result = compare([folder], labels)

    assert result["compared"] == 2
    assert result["agreement"]["root_cause_correct"] == {
        "both_yes": 2,
        "both_no": 0,
        "you_yes_judge_no": 0,
        "you_no_judge_yes": 0,
        "agreed": 2,
        "n": 2,
        "rate": 1.0,
    }
    assert result["agreement"]["supported"]["you_yes_judge_no"] == 1
    assert result["agreement"]["evidence_backed"]["rate"] == 0.5
    (d,) = result["disagreements"]
    assert d["run"] == f"{folder.name}/oom-kill-1-infralens"
    assert d["fields"] == {
        "supported": {"you": True, "judge": False},
        "evidence_backed": {"you": True, "judge": False},
    }
    assert d["your_note"] == "call 1 shows exit 137" and d["judge_reasoning"] == "reasoning for oom-kill-1-infralens"
    assert result["labeled_not_graded"] == [f"{folder.name}/control-healthy-1-aws"]
    assert result["graded_not_labeled"] == [f"{folder.name}/wrong-queue-url-1-aws"]
    assert result["judges"] == ["claude-opus-5-5 judge-v1 (h)"]

    lines = []
    print_comparison(result, show=lines.append)
    text = "\n".join(lines)
    assert "Compared 2 transcripts" in text and "DISAGREE" in text and "1/2 50%" in text
    assert result["gate"] == {"field": "correct", "minimum": 0.9, "rate": 1.0, "met": True}


def test_root_cause_labels_are_compared_on_what_was_asked_and_the_gate_needs_90_percent(folder):
    _judged(folder, "oom-kill-1-aws")
    _judged(folder, "oom-kill-1-infralens", root_cause_correct=False)
    two = {"root_cause_correct": True, "blamed_distractor": False}
    labels = {f"{folder.name}/oom-kill-1-aws": two, f"{folder.name}/oom-kill-1-infralens": two}

    result = compare([folder], labels)

    assert set(result["agreement"]) == {"root_cause_correct", "blamed_distractor", "correct"}
    assert result["agreement"]["correct"]["rate"] == 0.5
    assert result["gate"]["met"] is False
    lines = []
    print_comparison(result, show=lines.append)
    assert any("50%, minimum 90%: NOT met" in line for line in lines)


def test_nothing_to_compare_yet(folder):
    result = compare([folder], {})
    assert result["compared"] == 0 and all(a["rate"] is None for a in result["agreement"].values())
    assert result["gate"]["met"] is False
    print_comparison(result, show=lambda _: None)
