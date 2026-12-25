"""Your own labels: fault transcripts only, no grades shown, the judge's questions, saved after every answer."""

import json

import pytest

from infralens_eval.catalog import load_catalog
from infralens_eval.judge import Judgement
from infralens_eval.labels import (
    QUESTIONS,
    compare,
    derived,
    label_folder,
    load_labels,
    print_comparison,
    render,
    to_label,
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


def test_only_the_transcripts_the_judge_grades_are_labeled(folder, scenarios):
    todo = to_label(folder, scenarios, {})
    assert [p.name for p, *_ in todo] == ["oom-kill-1-aws.json", "oom-kill-1-infralens.json"]
    assert [p.name for p, *_ in to_label(folder, scenarios, {f"{folder.name}/oom-kill-1-aws": {}})] == [
        "oom-kill-1-infralens.json"
    ]


def test_the_view_shows_the_truth_and_the_evidence_but_no_grade(folder, scenarios):
    payload = json.loads((folder / "oom-kill-1-aws.json").read_text())
    text = render(payload, scenarios["oom-kill"])
    assert scenarios["oom-kill"].ground_truth.root_cause.strip() in text
    assert '<call number="1" tool="ecs_stopped_tasks">' in text and "exit code 137" in text
    assert "ROOT CAUSE: tasks exit 137" in text
    assert "JUDGE SAYS" not in text and "passed" not in text and "keyword" not in text


def test_answers_are_saved_one_by_one_and_quit_keeps_them(folder, scenarios, tmp_path):
    labels_file = tmp_path / "labels.yaml"
    answers = iter(["y", "y", "x", "0", "2", "n", "n", "pool error was earlier", "q"])
    shown = []
    labeled = label_folder(folder, scenarios, path=labels_file, ask=lambda _: next(answers), show=shown.append)

    assert labeled == 1
    (key,) = load_labels(labels_file)
    assert key == f"{folder.name}/oom-kill-1-aws"
    label = load_labels(labels_file)[key]
    assert {k: label[k] for k in (*(f for f, _ in QUESTIONS), "supporting_call", "note")} == {
        "root_cause_correct": True,
        "supported": True,
        "blamed_distractor": False,
        "pre_incident_evidence": False,
        "supporting_call": 2,  # "x" and "0" are asked again
        "note": "pool error was earlier",
    }

    # The next session starts with what's left, and skip leaves a transcript for later.
    answers = iter(["s"])
    assert label_folder(folder, scenarios, path=labels_file, ask=lambda _: next(answers), show=shown.append) == 0
    assert f"1 transcripts to label in {folder.name} (1 labeled already)." in shown
    assert len(load_labels(labels_file)) == 1


def test_the_questions_are_the_judges():
    from infralens_eval.judge import JUDGE_SCHEMA

    assert {f for f, _ in QUESTIONS} | {"supporting_call"} <= set(JUDGE_SCHEMA["properties"])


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


def test_nothing_to_compare_yet(folder):
    result = compare([folder], {})
    assert result["compared"] == 0 and all(a["rate"] is None for a in result["agreement"].values())
    print_comparison(result, show=lambda _: None)
