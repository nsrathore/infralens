"""Your own labels for saved transcripts, to check the judge against (the Phase 3 gate).

`infralens-eval label <folder>` shows each fault transcript the judge would grade, without any grade, and asks
the judge's own questions, so the answers compare one to one. Labels go to eval/labels.yaml, which is committed
(results folders are not), keyed "<folder name>/<file stem>". Every answer is saved as soon as it is given.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .catalog import REPO_ROOT, Scenario
from .judge import render_tool_calls
from .runner import needs_judge, saved_results

LABELS_FILE = REPO_ROOT / "eval" / "labels.yaml"

# The judge's questions (judge.JUDGE_PROMPT), in the words you answer them in.
QUESTIONS = [
    (
        "root_cause_correct",
        "Does the ROOT CAUSE name the same failing component AND the same mechanism as the true root cause?",
    ),
    ("supported", "Does a TOOL RESULT (not the investigator's own words) directly show that fault?"),
    ("blamed_distractor", "Does it present a listed distractor as the cause or a contributing cause?"),
    ("pre_incident_evidence", "Does it rely on data from before the incident start time?"),
]


def load_labels(path: Path = LABELS_FILE) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("labels") or {}


def save_labels(labels: dict[str, dict[str, Any]], path: Path = LABELS_FILE) -> None:
    header = "# Your labels for saved transcripts (infralens-eval label). Key: <results folder>/<file stem>.\n"
    body = yaml.safe_dump({"labels": dict(sorted(labels.items()))}, sort_keys=False, allow_unicode=True, width=120)
    path.write_text(header + body, encoding="utf-8")


def key(out_dir: Path, path: Path) -> str:
    return f"{out_dir.name}/{path.stem}"


Todo = list[tuple[Path, dict[str, Any], Scenario]]


def to_label(out_dir: Path, scenarios: dict[str, Scenario], labels: dict[str, Any]) -> Todo:
    """Transcripts the judge grades (faults the investigator called a fault) that have no label yet."""
    todo: Todo = []
    for path in saved_results(out_dir):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if "diagnosis" not in payload or key(out_dir, path) in labels:
            continue
        scenario = scenarios[payload["scenario"]]
        if needs_judge(scenario, payload):
            todo.append((path, payload, scenario))
    return todo


def render(payload: dict[str, Any], scenario: Scenario) -> str:
    """What the judge sees, and nothing it decides: no keyword grade, judge verdict or score."""
    gt = scenario.ground_truth
    rule = "-" * 100
    return "\n".join(
        [
            rule,
            f"{payload['scenario']} #{payload['trial']} on {payload['server']}: {scenario.title}",
            rule,
            f"INCIDENT REPORT: {scenario.report}",
            f"INCIDENT START:  {payload['injected_at']}",
            f"TRUE ROOT CAUSE: {gt.root_cause.strip()}",
            f"DISTRACTORS:     {', '.join(gt.distractors) or '(none listed)'}",
            "",
            "TOOL CALLS (untrusted output from the sandbox):",
            render_tool_calls(payload["messages"]),
            "",
            "DIAGNOSIS:",
            payload["diagnosis"],
            rule,
        ]
    )


def ask_label(ask: Callable[[str], str]) -> dict[str, Any] | None:
    """The four questions, then the supporting call and a note. None means quit; skip returns {}."""
    label: dict[str, Any] = {}
    for field, question in QUESTIONS:
        while True:
            answer = ask(f"{question} [y/n, s=skip this transcript, q=quit] ").strip().lower()
            if answer in ("y", "n"):
                label[field] = answer == "y"
                break
            if answer == "s":
                return {}
            if answer == "q":
                return None
        if field == "supported" and label["supported"]:
            while True:
                call = ask("  Which call number shows it? ").strip()
                if call.isdigit() and int(call) > 0:
                    label["supporting_call"] = int(call)
                    break
    note = ask("Note (optional, Enter to skip): ").strip()
    if note:
        label["note"] = note
    label["labeled_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return label


def label_folder(
    out_dir: Path,
    scenarios: dict[str, Scenario],
    *,
    path: Path = LABELS_FILE,
    ask: Callable[[str], str] = input,
    show: Callable[[str], None] = print,
) -> int:
    """Asks about every unlabeled transcript in the folder; returns how many were labeled this time."""
    labels = load_labels(path)
    todo = to_label(out_dir, scenarios, labels)
    done_before = sum(1 for k in labels if k.startswith(f"{out_dir.name}/"))
    show(f"{len(todo)} transcripts to label in {out_dir.name} ({done_before} labeled already).")
    labeled = 0
    for i, (file, payload, scenario) in enumerate(todo, start=1):
        show(f"\n[{i} of {len(todo)}]")
        show(render(payload, scenario))
        label = ask_label(ask)
        if label is None:
            break
        if label:
            labels[key(out_dir, file)] = label
            save_labels(labels, path)
            labeled += 1
    show(f"\nLabeled {labeled} this time; labels in {path}")
    return labeled


# ---------------------------------------------------------------- your labels against the judge

FIELDS = [field for field, _ in QUESTIONS]
VERDICTS = ["correct", "evidence_backed"]  # what the scores count, derived the judge's way from the four answers


def derived(answers: dict[str, Any]) -> dict[str, bool]:
    """correct and evidence_backed from the four answers, exactly as judge.Judgement computes them."""
    correct = bool(answers["root_cause_correct"]) and not answers["blamed_distractor"]
    return {
        "correct": correct,
        "evidence_backed": correct and bool(answers["supported"]) and not answers["pre_incident_evidence"],
    }


def compare(out_dirs: list[Path], labels: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Every transcript that has both your label and a judge record, field by field. Labels on transcripts the
    judge has not graded yet, and judged transcripts you have not labeled, are listed, not compared."""
    pairs, not_graded, not_labeled = [], [], []
    for out_dir in out_dirs:
        for path in saved_results(out_dir):
            name = key(out_dir, path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            judge = payload.get("judge")
            label = labels.get(name)
            if label and judge:
                pairs.append((name, payload, label, judge))
            elif label:
                not_graded.append(name)
            elif judge:
                not_labeled.append(name)

    agreement: dict[str, Any] = {}
    for field in FIELDS + VERDICTS:
        table = {"both_yes": 0, "both_no": 0, "you_yes_judge_no": 0, "you_no_judge_yes": 0}
        for _, _, label, judge in pairs:
            yours = derived(label)[field] if field in VERDICTS else bool(label[field])
            theirs = bool(judge[field])
            if yours == theirs:
                table["both_yes" if yours else "both_no"] += 1
            else:
                table["you_yes_judge_no" if yours else "you_no_judge_yes"] += 1
        agreed = table["both_yes"] + table["both_no"]
        agreement[field] = {**table, "agreed": agreed, "rate": round(agreed / len(pairs), 4) if pairs else None}

    disagreements = []
    for name, payload, label, judge in pairs:
        yours = {f: bool(label[f]) for f in FIELDS} | derived(label)
        theirs = {f: bool(judge[f]) for f in FIELDS + VERDICTS}
        differ = [f for f in FIELDS + VERDICTS if yours[f] != theirs[f]]
        if differ:
            disagreements.append(
                {
                    "run": name,
                    "server": payload.get("server"),
                    "fields": {f: {"you": yours[f], "judge": theirs[f]} for f in differ},
                    "judge_reasoning": judge.get("reasoning"),
                    "your_note": label.get("note"),
                }
            )
    return {
        "compared": len(pairs),
        "judges": sorted({f"{j.get('model')} {j.get('prompt_version')} ({j.get('prompt_hash')})" for *_, j in pairs}),
        "agreement": agreement,
        "disagreements": disagreements,
        "labeled_not_graded": not_graded,
        "graded_not_labeled": not_labeled,
    }


def print_comparison(result: dict[str, Any], show: Callable[[str], None] = print) -> None:
    show(f"Compared {result['compared']} transcripts with both your label and a judge grade.")
    if result["judges"]:
        show(f"Judge: {', '.join(result['judges'])}")
    show("")
    show(f"{'':24}{'agree':>12}{'both yes':>10}{'both no':>9}{'you yes, judge no':>19}{'you no, judge yes':>19}")
    for field, a in result["agreement"].items():
        rate = f"{a['agreed']}/{result['compared']}" + (f" {a['rate']:.0%}" if a["rate"] is not None else "")
        show(
            f"{field:24}{rate:>12}{a['both_yes']:>10}{a['both_no']:>9}"
            f"{a['you_yes_judge_no']:>19}{a['you_no_judge_yes']:>19}"
        )
    for d in result["disagreements"]:
        fields = ", ".join(f"{f} (you {v['you']}, judge {v['judge']})" for f, v in d["fields"].items())
        show(f"\nDISAGREE {d['run']}: {fields}")
        show(f"  judge: {d['judge_reasoning']}")
        if d["your_note"]:
            show(f"  you:   {d['your_note']}")
    if result["labeled_not_graded"]:
        show(f"\nLabeled, not graded yet ({len(result['labeled_not_graded'])}): run regrade first.")
    if result["graded_not_labeled"]:
        show(f"Graded, not labeled yet ({len(result['graded_not_labeled'])}): run label to add them.")
