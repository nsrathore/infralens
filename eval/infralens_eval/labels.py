"""Your own labels for saved transcripts, to check the judge against (the Phase 3 gate).

`infralens-eval label <folder> --set v1` draws a random sample of the transcripts the judge grades, 15 from each
server, and shows them one at a time, in random order, with the server hidden: the incident, the true root cause,
the distractors and the diagnosis, and no tool output (its tool names give the server away) and no grade. You
answer the judge's two questions about the root cause. The sample and the answers go to eval/labels.yaml, which
is committed (results folders are not); labels are keyed "<folder name>/<file stem>". Every answer is saved as
soon as it is given, and the next session carries on with the same sample.

The judge's other two questions (is the fault shown by a tool result, does it rely on pre-incident data) need the
tool output, so they are not labeled: the check covers the root cause, and the derived `correct` score.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .catalog import REPO_ROOT, Scenario
from .runner import needs_judge, saved_results

LABELS_FILE = REPO_ROOT / "eval" / "labels.yaml"
PER_SERVER = 15

# The judge's root-cause questions (judge.JUDGE_PROMPT), in the words you answer them in.
QUESTIONS = [
    (
        "root_cause_correct",
        "Does the ROOT CAUSE name the same failing component AND the same mechanism as the true root cause?",
    ),
    ("blamed_distractor", "Does it present a listed distractor as the cause or a contributing cause?"),
]


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_labels(path: Path = LABELS_FILE) -> dict[str, dict[str, Any]]:
    return _load(path).get("labels") or {}


def load_samples(path: Path = LABELS_FILE) -> dict[str, dict[str, Any]]:
    return _load(path).get("samples") or {}


def save_labels(
    labels: dict[str, dict[str, Any]], path: Path = LABELS_FILE, samples: dict[str, Any] | None = None
) -> None:
    samples = load_samples(path) if samples is None else samples
    header = (
        "# Your labels for saved transcripts (infralens-eval label). samples: the random runs drawn per results\n"
        "# folder. labels: your answers, keyed <results folder>/<file stem>.\n"
    )
    data = {"samples": dict(sorted(samples.items())), "labels": dict(sorted(labels.items()))}
    body = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)
    path.write_text(header + body, encoding="utf-8")


def key(out_dir: Path, path: Path) -> str:
    return f"{out_dir.name}/{path.stem}"


Todo = list[tuple[Path, dict[str, Any], Scenario]]


def judged_runs(out_dir: Path, scenarios: dict[str, Scenario], only: set[str] | None = None) -> Todo:
    """Transcripts the judge grades (faults the investigator called a fault), optionally of these scenarios only."""
    runs: Todo = []
    for path in saved_results(out_dir):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if "diagnosis" not in payload or (only is not None and payload["scenario"] not in only):
            continue
        scenario = scenarios[payload["scenario"]]
        if needs_judge(scenario, payload):
            runs.append((path, payload, scenario))
    return runs


def draw_sample(runs: Todo, *, per_server: int = PER_SERVER, seed: int) -> list[str]:
    """per_server runs at random from each server, then shuffled together so the servers alternate unpredictably."""
    rng = random.Random(seed)
    by_server: dict[str, list[str]] = {}
    for path, payload, _ in runs:
        by_server.setdefault(payload["server"], []).append(path.stem)
    for server, stems in sorted(by_server.items()):
        if len(stems) < per_server:
            raise ValueError(f"only {len(stems)} judged runs from {server}; the sample needs {per_server}")
    drawn = [stem for _, stems in sorted(by_server.items()) for stem in rng.sample(sorted(stems), per_server)]
    rng.shuffle(drawn)
    return drawn


def tool_names(runs: Todo) -> set[str]:
    return {name for _, payload, _ in runs for name in payload.get("tools_called", [])}


def hide_tools(text: str, names: set[str]) -> str:
    """Tool names in the diagnosis tell the servers apart; each becomes [tool]."""
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(rf"`?\b{re.escape(name)}\b`?", "[tool]", text)
    return re.sub(r"`?\baws___\w+`?", "[tool]", text)


def render(payload: dict[str, Any], scenario: Scenario, names: set[str] = frozenset()) -> str:
    """What you need to judge the root cause, and nothing that names the server or the grade."""
    gt = scenario.ground_truth
    rule = "-" * 100
    return "\n".join(
        [
            rule,
            f"{payload['scenario']}: {scenario.title}",
            rule,
            f"INCIDENT REPORT: {scenario.report}",
            f"TRUE ROOT CAUSE: {gt.root_cause.strip()}",
            f"DISTRACTORS:     {', '.join(gt.distractors) or '(none listed)'}",
            "",
            "DIAGNOSIS (tool names hidden):",
            hide_tools(payload["diagnosis"], names),
            rule,
        ]
    )


def ask_label(ask: Callable[[str], str]) -> dict[str, Any] | None:
    """The two questions, then a note. None means quit; skip returns {}."""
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
    note = ask("Note (optional, Enter to skip): ").strip()
    if note:
        label["note"] = note
    label["labeled_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return label


def label_folder(
    out_dir: Path,
    scenarios: dict[str, Scenario],
    *,
    only: set[str] | None = None,
    set_name: str | None = None,
    seed: int | None = None,
    per_server: int = PER_SERVER,
    path: Path = LABELS_FILE,
    ask: Callable[[str], str] = input,
    show: Callable[[str], None] = print,
) -> int:
    """Draws the folder's sample once (kept in the labels file), then asks about each unlabeled run in it, in the
    drawn order. Returns how many were labeled this time."""
    labels, samples = load_labels(path), load_samples(path)
    runs = judged_runs(out_dir, scenarios, only)
    if out_dir.name not in samples:
        seed = random.SystemRandom().randrange(2**32) if seed is None else seed
        samples[out_dir.name] = {
            "set": set_name,
            "seed": seed,
            "per_server": per_server,
            "runs": draw_sample(runs, per_server=per_server, seed=seed),
        }
        save_labels(labels, path, samples)
        show(f"Drew {2 * per_server} runs at random (seed {seed}), {per_server} from each server.")
    sample = samples[out_dir.name]["runs"]
    by_stem = {p.stem: (p, payload, scenario) for p, payload, scenario in runs}
    names = tool_names(runs)
    todo = [stem for stem in sample if f"{out_dir.name}/{stem}" not in labels]
    show(f"{len(todo)} of {len(sample)} sampled runs left to label in {out_dir.name}.")
    labeled = 0
    for i, stem in enumerate(todo, start=1):
        file, payload, scenario = by_stem[stem]
        show(f"\n[{i} of {len(todo)}]")
        show(render(payload, scenario, names))
        label = ask_label(ask)
        if label is None:
            break
        if label:
            labels[key(out_dir, file)] = label
            save_labels(labels, path, samples)
            labeled += 1
    show(f"\nLabeled {labeled} this time; labels in {path}")
    return labeled


# ---------------------------------------------------------------- your labels against the judge

FIELDS = ["root_cause_correct", "supported", "blamed_distractor", "pre_incident_evidence"]  # the judge's four
VERDICTS = ["correct", "evidence_backed"]  # what the scores count, derived the judge's way from the answers
GATE_FIELD = "correct"
MIN_AGREEMENT = 0.90


def derived(answers: dict[str, Any]) -> dict[str, bool]:
    """correct (and evidence_backed, when all four were answered), exactly as judge.Judgement computes them."""
    out: dict[str, bool] = {}
    if "root_cause_correct" in answers and "blamed_distractor" in answers:
        out["correct"] = bool(answers["root_cause_correct"]) and not answers["blamed_distractor"]
        if "supported" in answers and "pre_incident_evidence" in answers:
            out["evidence_backed"] = (
                out["correct"] and bool(answers["supported"]) and not answers["pre_incident_evidence"]
            )
    return out


def compare(out_dirs: list[Path], labels: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Every transcript that has both your label and a judge record, field by field, for the fields you answered.
    Labels on transcripts the judge has not graded yet, and judged transcripts you have not labeled, are listed,
    not compared."""
    pairs, not_graded, not_labeled = [], [], []
    for out_dir in out_dirs:
        for path in saved_results(out_dir):
            name = key(out_dir, path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            judge = payload.get("judge")
            label = labels.get(name)
            if label and judge:
                pairs.append((name, payload, {f: label[f] for f in FIELDS if f in label} | derived(label), judge))
            elif label:
                not_graded.append(name)
            elif judge:
                not_labeled.append(name)

    agreement: dict[str, Any] = {}
    for field in FIELDS + VERDICTS:
        answered = [(yours, judge) for _, _, yours, judge in pairs if field in yours]
        if not answered and pairs:
            continue  # a question you were not asked
        table = {"both_yes": 0, "both_no": 0, "you_yes_judge_no": 0, "you_no_judge_yes": 0}
        for yours, judge in answered:
            mine, theirs = bool(yours[field]), bool(judge[field])
            if mine == theirs:
                table["both_yes" if mine else "both_no"] += 1
            else:
                table["you_yes_judge_no" if mine else "you_no_judge_yes"] += 1
        agreed = table["both_yes"] + table["both_no"]
        n = len(answered)
        agreement[field] = {**table, "agreed": agreed, "n": n, "rate": round(agreed / n, 4) if n else None}

    disagreements = []
    for name, payload, yours, judge in pairs:
        differ = [f for f in FIELDS + VERDICTS if f in yours and bool(yours[f]) != bool(judge[f])]
        if differ:
            disagreements.append(
                {
                    "run": name,
                    "server": payload.get("server"),
                    "fields": {f: {"you": bool(yours[f]), "judge": bool(judge[f])} for f in differ},
                    "judge_reasoning": judge.get("reasoning"),
                    "your_note": labels[name].get("note"),
                }
            )
    gate = agreement.get(GATE_FIELD, {})
    return {
        "compared": len(pairs),
        "judges": sorted({f"{j.get('model')} {j.get('prompt_version')} ({j.get('prompt_hash')})" for *_, j in pairs}),
        "agreement": agreement,
        "gate": {
            "field": GATE_FIELD,
            "minimum": MIN_AGREEMENT,
            "rate": gate.get("rate"),
            "met": gate.get("rate") is not None and gate["rate"] >= MIN_AGREEMENT,
        },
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
        rate = f"{a['agreed']}/{a['n']}" + (f" {a['rate']:.0%}" if a["rate"] is not None else "")
        show(
            f"{field:24}{rate:>12}{a['both_yes']:>10}{a['both_no']:>9}"
            f"{a['you_yes_judge_no']:>19}{a['you_no_judge_yes']:>19}"
        )
    g = result["gate"]
    if g["rate"] is None:
        show(f"\nAgreement on {g['field']}: nothing compared yet (minimum {g['minimum']:.0%}).")
    else:
        verdict = "met" if g["met"] else "NOT met: fix the judge prompt and grade again"
        show(f"\nAgreement on {g['field']}: {g['rate']:.0%}, minimum {g['minimum']:.0%}: {verdict}.")
    for d in result["disagreements"]:
        fields = ", ".join(f"{f} (you {v['you']}, judge {v['judge']})" for f, v in d["fields"].items())
        show(f"\nDISAGREE {d['run']} ({d['server']}): {fields}")
        show(f"  judge: {d['judge_reasoning']}")
        if d["your_note"]:
            show(f"  you:   {d['your_note']}")
    if result["labeled_not_graded"]:
        show(f"\nLabeled, not graded yet ({len(result['labeled_not_graded'])}): run regrade first.")
    if result["graded_not_labeled"]:
        show(f"Graded, not labeled ({len(result['graded_not_labeled'])}): outside the sample, or not labeled yet.")
