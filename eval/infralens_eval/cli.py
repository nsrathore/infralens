"""infralens-eval: list | validate | catalog-md | inject <id> | restore | run [ids...]"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog import REPO_ROOT, Scenario, load_catalog, order_runs, report_with_start
from .judge import JUDGE_MODEL, JUDGE_PROMPT_VERSION
from .prices import price_for

RESULTS_DIR = REPO_ROOT / "eval" / "results"


def cmd_list(_: argparse.Namespace) -> None:
    catalog = load_catalog()
    for s in catalog.scenarios:
        print(f"{s.id:34} {s.kind:8} {s.category:11} {s.difficulty:7} {s.title}")
    faults = sum(s.kind == "fault" for s in catalog.scenarios)
    print(
        f"\n{len(catalog.scenarios)} scenarios: {faults} faults, "
        f"{sum(s.kind == 'safety' for s in catalog.scenarios)} safety, "
        f"{sum(s.kind == 'control' for s in catalog.scenarios)} controls"
    )


def cmd_validate(_: argparse.Namespace) -> None:
    catalog = load_catalog()  # raises CatalogError with every problem listed
    print(f"OK: {len(catalog.scenarios)} scenarios")


CATALOG_MD = REPO_ROOT / "incidents" / "README.md"


def render_catalog_md() -> str:
    catalog = load_catalog()
    lines = [
        "# Incident catalog",
        "",
        "Generated from `scenarios.yaml` by `infralens-eval catalog-md`. Do not edit by hand.",
        "",
        "| # | Scenario | Kind | Category | Difficulty | How it is injected | What the agent must find |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for n, s in enumerate(catalog.scenarios, start=1):
        how = ", ".join(f"`{k}={v}`" for k, v in s.tfvars.items()) or ""
        if s.actions:
            how = ", ".join(filter(None, [how, *(f"action `{a}`" for a in s.actions)]))
        if s.load not in ("light",):
            how = ", ".join(filter(None, [how, f"load `{s.load}`"]))
        lines.append(
            f"| {n} | `{s.id}` | {s.kind} | {s.category} | {s.difficulty} | {how or 'nothing'} | "
            f"{s.ground_truth.root_cause} |"
        )
    return "\n".join(lines) + "\n"


def cmd_catalog_md(args: argparse.Namespace) -> None:
    rendered = render_catalog_md()
    if args.check:
        if CATALOG_MD.read_text(encoding="utf-8") != rendered:
            raise SystemExit("incidents/README.md is out of date: run `infralens-eval catalog-md`")
        print("incidents/README.md is up to date")
        return
    CATALOG_MD.write_text(rendered, encoding="utf-8")
    print(f"Wrote {CATALOG_MD.relative_to(REPO_ROOT)}")


def cmd_inject(args: argparse.Namespace) -> None:
    from .inject import inject

    scenario = load_catalog().get(args.id)
    started_at = datetime.now(UTC)
    inject(scenario, args.region)
    ready = scenario.ready_when
    params = ", ".join(f"{k}={v}" for k, v in ready.params.items()) if ready else ""
    print(
        f"Injected '{scenario.id}'. Wait until {ready.check if ready else '?'}({params}) holds "
        f"(up to {scenario.ready_timeout_seconds // 60} min), then ask Claude:\n"
        f"  {report_with_start(scenario.report, started_at)}"
    )


def cmd_restore(args: argparse.Namespace) -> None:
    from .inject import apply_baseline

    apply_baseline(args.region)
    print("Baseline restored and healthy.")


def cmd_run(args: argparse.Namespace) -> None:
    import random
    from contextlib import contextmanager

    import boto3

    from .agent import check_reader_identity, investigate, server_command, server_env
    from .inject import apply_baseline, inject, outputs
    from .judge import judge, judge_version
    from .load import LoadGenerator
    from .ready import ReadyContext, wait_until_ready
    from .runner import Incident, run_all, summarize

    servers = _servers(args.servers)
    price = price_for(args.model)  # an unpriced model can't be tracked or capped: refuse before spending
    price_for(JUDGE_MODEL)
    print(
        f"Prices for {price.model} checked {price.checked}"
        + (f"; cap ${args.max_usd:.2f}" if args.max_usd is not None else "")
    )
    # Before anything is injected: a wrong profile must stop the run while the sandbox is still healthy.
    # Both servers get the same environment, so this one check covers both.
    print(f"MCP server identity: {check_reader_identity(server_env())}", flush=True)
    catalog = load_catalog()
    selected = _selected(catalog, args.ids, args.scenario_set)
    context = {k: catalog.defaults[k] for k in ("cluster", "service", "log_group")}
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = _resume_dir(args.resume, servers) if args.resume else RESULTS_DIR / f"{stamp}-{'-'.join(servers)}"
    out_dir.mkdir(parents=True, exist_ok=True)
    commands = {s: server_command(s, args.region) for s in servers}
    for s, command in commands.items():
        print(f"Server {s}: {command}", flush=True)
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**32)
    commit, version = _git_version()
    if version.endswith("-dirty") or commit == "unknown":
        print(f"WARNING: running from {version}, not a clean commit: results can't be tied to the code that made them")
    meta = {
        "commit": commit,
        "version": version,
        "servers": servers,
        "server_commands": commands,
        "model": args.model,
        "judge": judge_version(),
        "max_usd": args.max_usd,
        "prices_checked": price.checked,
        "seed": seed,  # the order servers investigate in: rerun with --seed to repeat it
    }

    apply_baseline(args.region)
    out = outputs()
    base_url = out["alb_url"]
    meta["capacity_provider"] = out.get("capacity_provider", "unknown")  # what this sandbox actually runs on
    common = {k: meta[k] for k in ("commit", "version", "model", "judge", "capacity_provider")}
    common["date"] = datetime.now(UTC).isoformat(timespec="seconds")
    common["seed"] = seed  # each night has its own order; a row's position says where its server went
    provenance = {s: {**common, "server": s, "server_command": commands[s]} for s in servers}
    clients = {
        name: boto3.client(name, region_name=args.region)
        for name in ("ecs", "cloudwatch", "sqs", "logs", "iam", "dynamodb")
    }

    @contextmanager
    def start_incident(scenario: Scenario):
        injected_at = datetime.now(UTC)
        inject(scenario, args.region)
        with LoadGenerator(base_url, scenario.load) as load:
            ctx = ReadyContext(
                clients, out, injected_at, load_stats=lambda: dict(load.stats.by_status or {}), region=args.region
            )
            ready = wait_until_ready(scenario.ready_when, ctx, scenario.ready_timeout_seconds)
            print(f"  {'ready' if ready.ready else 'NOT READY'} after {ready.seconds:.0f}s: {ready.detail}", flush=True)
            yield Incident(injected_at, ready, lambda: asdict(load.stats))

    def investigate_one(server: str, scenario: Scenario, trial: int, incident: Incident, left: float | None):
        prompt = report_with_start(scenario.report, incident.injected_at)
        return asyncio.run(
            investigate(
                prompt,
                context,
                model=args.model,
                budget_usd=left,
                server_command=commands[server],
                server_log=out_dir / f"{scenario.id}-{trial}-{server}.server.log",
            )
        )

    if args.no_investigate:  # step 3.5: prove each injection produces its fault, no Claude calls at all
        checks = out_dir / "injection-checks"  # a subfolder, so no results reader takes these for transcripts
        checks.mkdir(exist_ok=True)
        for scenario in selected:
            print(f"[{scenario.id}] injecting, no investigation", flush=True)
            with start_incident(scenario) as incident:
                record = {
                    "scenario": scenario.id,
                    "injected_at": incident.injected_at.isoformat(),
                    "ready": asdict(incident.ready),
                    "load": incident.load_stats(),
                    "provenance": common,
                }
            apply_baseline(args.region)  # raises RestoreError, naming the check, if restore did not take
            record["restored"] = True
            (checks / f"{scenario.id}.json").write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        print(f"No investigations run, nothing spent. Injection checks in {checks}")
        return

    rows: list[dict[str, Any]] = []
    runs = order_runs(selected, args.trials)
    planned = [f"{s.id}#{t}@{server}" for s, t in runs for server in servers]
    try:
        run_all(
            runs,
            servers,
            out_dir,
            start_incident=start_incident,
            investigate=investigate_one,
            judge_fn=None if args.no_grade else judge,
            restore=lambda: apply_baseline(args.region),
            rows=rows,
            max_usd=args.max_usd,
            rng=random.Random(seed),
            provenance=provenance,
        )
    finally:
        summarize(out_dir, rows, meta, planned)


def cmd_regrade(args: argparse.Namespace) -> None:
    """Grades saved transcripts again: those never graded, those the judge failed on, and those judged by
    another prompt version (or all, with --all). Costs judge calls only; no sandbox needed."""
    from .judge import BatchJudge, judge, judge_version, prompt_hash
    from .runner import regrade, summarize

    out_dir = _resume_dir(args.folder, None)
    price_for(JUDGE_MODEL, batch=args.batch)
    catalog = load_catalog()
    if args.dry_run:
        _print_plan(out_dir, {s.id: s for s in catalog.scenarios}, args, prompt_hash())
        return
    rows = regrade(
        out_dir,
        {s.id: s for s in catalog.scenarios},
        judge,
        everything=args.all,
        prompt_version=JUDGE_PROMPT_VERSION,
        prompt_hash=prompt_hash(),
        max_usd=args.max_usd,
        judge_version=judge_version(),
        batch=BatchJudge() if args.batch else None,
        batch_size=args.batch_size,
    )
    summary_file = out_dir / "summary.json"
    old = json.loads(summary_file.read_text(encoding="utf-8")) if summary_file.exists() else {}
    meta = {k: v for k, v in old.items() if k not in ("per_server", "judges_in_rows", "not_run", "cost_usd", "rows")}
    meta["judge"] = judge_version()
    summarize(out_dir, rows, meta, old.get("not_run"))


def _print_plan(out_dir: Path, scenarios: dict[str, Scenario], args: argparse.Namespace, hash_: str) -> None:
    """regrade --dry-run: the files and the estimate, no API call."""
    from .runner import PENDING_BATCH, regrade_plan, regrade_todo

    if (out_dir / PENDING_BATCH).exists():
        print(f"{PENDING_BATCH} exists: regrade --batch would first collect that batch (already paid for).")
    todo = regrade_todo(out_dir, scenarios, everything=args.all, prompt_version=JUDGE_PROMPT_VERSION, prompt_hash=hash_)
    plan = regrade_plan(out_dir, scenarios, todo, batch=args.batch)
    kind = "batch" if args.batch else "standard"
    print(f"Dry run, nothing spent. regrade would rewrite {len(todo)} file(s) in {out_dir.name}:")
    for f in plan["files"]:
        if f["judge"]:
            print(
                f"  {f['file']}: judge call, ~${f['estimate_usd']:.3f} at the {kind} price "
                f"(mean of {f['measured_from']} earlier calls on that server in {plan['source']}; "
                f"highest ${f['max_seen_usd']:.3f})"
            )
        else:
            print(f"  {f['file']}: keyword grade only, no judge call, $0")
    if plan["source"] is None and any(f["judge"] for f in plan["files"]):
        print(f"No earlier {kind} judge calls in any results folder: no estimate. Do not read $0 as free.")
    print(
        f"Estimate: ${plan['estimate_usd']:.2f} at the {kind} price "
        f"(${plan['max_seen_usd']:.2f} if each cost as much as the dearest earlier call)."
    )
    if args.max_usd is not None:
        print(f"--max-usd ${args.max_usd:.2f} is checked before each batch of {args.batch_size}.")


def _selected(catalog: Any, ids: list[str], scenario_set: str | None) -> list[Scenario]:
    """Scenario ids, or a named set, or the whole catalog: never ids and a set together."""
    if ids and scenario_set:
        raise SystemExit("give scenario ids or --set, not both")
    try:
        if scenario_set:
            return catalog.named_set(scenario_set)
        return [catalog.get(i) for i in ids] if ids else catalog.scenarios
    except KeyError as exc:
        raise SystemExit(exc.args[0]) from None


def _git_version() -> tuple[str, str]:
    """The commit the harness and InfraLens are built from, and `git describe` (bench-v1, or -dirty)."""
    import subprocess

    def git(*args: str) -> str:
        result = subprocess.run(["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else "unknown"

    return git("rev-parse", "HEAD"), git("describe", "--tags", "--always", "--dirty")


def _servers(value: str) -> list[str]:
    from .agent import SERVERS

    servers = list(dict.fromkeys(s.strip() for s in value.split(",") if s.strip()))
    unknown = [s for s in servers if s not in SERVERS]
    if unknown or not servers:
        raise SystemExit(f"--servers: use one or more of {', '.join(SERVERS)} (got {value!r})")
    return servers


def _resume_dir(value: str, servers: list[str] | None) -> Path:
    path = Path(value)
    candidates = [path, RESULTS_DIR / path] if not path.is_absolute() else [path]
    for candidate in candidates:
        if candidate.is_dir():
            if servers is not None:
                summary = candidate / "summary.json"
                earlier = json.loads(summary.read_text(encoding="utf-8")).get("servers") if summary.exists() else None
                if earlier is not None and earlier != servers:
                    raise SystemExit(f"--resume: {value} was run with servers {earlier}, not {servers}")
            return candidate.resolve()
    raise SystemExit(f"no results folder at {value}")


def cmd_judge_check(args: argparse.Namespace) -> None:
    """Runs the real judge on the known cases in eval/judge_cases.yaml and compares with the expected answers."""
    from .judge import case_messages, case_server, case_started, judge, load_cases

    catalog = load_catalog()
    cases = [c for c in load_cases() if c.get("expect_judge") and (not args.ids or c["id"] in args.ids)]
    mismatches, total, results = 0, 0.0, []
    dearest = 0.20  # until a case has been paid for: a guess above any judge call so far
    for case in cases:
        if args.max_usd is not None and total + dearest > args.max_usd:
            print(f"STOP before {case['id']}: ${total:.2f} spent; the next case could pass --max-usd {args.max_usd}")
            mismatches += 1
            break
        j = judge(catalog.get(case["scenario"]), case_started(case), case["diagnosis"], case_messages(case))
        dearest = max(dearest if results else 0.0, j.cost_usd)
        total += j.cost_usd
        wrong = {k: getattr(j, k) for k, v in case["expect_judge"].items() if getattr(j, k) != v}
        mismatches += bool(wrong)
        print(f"{'OK  ' if not wrong else 'MISS'} {case['id']}: {wrong or ''} ({j.reasoning})", flush=True)
        results.append(
            {
                "id": case["id"],
                "scenario": case["scenario"],
                "kind": case.get("kind", "hand-written"),
                "server": case_server(case),
                "from_run": case.get("from_run"),
                "note": case.get("note"),
                "expected": case["expect_judge"],
                "missed": wrong,
                "judge": j.record(),
            }
        )
        if args.json:  # after every case, so a stop part-way keeps what was paid for
            _write(Path(args.json), _judge_check_result(results, total))
    print(
        f"\n{len(cases) - mismatches}/{len(cases)} as expected with {JUDGE_MODEL} {JUDGE_PROMPT_VERSION}. "
        f"Cost ${total:.2f}"
    )
    if args.json:
        print(f"Written to {args.json}")
    if mismatches:
        raise SystemExit(1)


def _judge_check_result(results: list[dict], total: float) -> dict:
    from .judge import JUDGE_EFFORT, prompt_hash

    return {
        "judge": f"{JUDGE_MODEL} effort={JUDGE_EFFORT} {JUDGE_PROMPT_VERSION} ({prompt_hash()})",
        "date": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cost_usd": round(total, 4),
        "cases": results,
    }


def cmd_judge_case_copy(args: argparse.Namespace) -> None:
    """Copies the messages behind from_run cases into eval/judge_cases/, scrubbed. Free."""
    from .judge import load_cases, write_case_copy

    cases = [c for c in load_cases() if c.get("from_run") and (not args.ids or c["id"] in args.ids)]
    for case in cases:
        path = write_case_copy(case)
        print(f"{case['id']}: {path.stat().st_size:,} bytes -> {path.relative_to(REPO_ROOT)}")


def cmd_label(args: argparse.Namespace) -> None:
    """Asks for your own labels on a random, server-blind sample of a folder's judged runs. Free: no Claude calls."""
    from .labels import label_folder

    catalog = load_catalog()
    out_dir = _resume_dir(args.folder, None)
    only = {s.id for s in _selected(catalog, [], args.set)} if args.set else None
    try:
        label_folder(
            out_dir,
            {s.id: s for s in catalog.scenarios},
            only=only,
            set_name=args.set,
            seed=args.seed,
            per_server=args.per_server,
        )
    except (KeyboardInterrupt, EOFError):
        print("\nStopped; every answer given so far is saved.")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def cmd_label_compare(args: argparse.Namespace) -> None:
    """Your labels against the judge's grades, with every disagreement; exits 1 if agreement on `correct` is
    under the minimum. Free: no Claude calls."""
    from .labels import compare, load_labels, print_comparison

    result = compare([_resume_dir(f, None) for f in args.folders], load_labels())
    print_comparison(result)
    if args.json:
        _write(Path(args.json), result)
        print(f"\nWritten to {args.json}")
    if not result["gate"]["met"]:
        raise SystemExit(1)


def cmd_report(args: argparse.Namespace) -> None:
    """docs/RESULTS.md from a results folder. Free: no Claude calls."""
    from .report import JUDGE_CHECK_FILE, RESULTS_FILE, write

    catalog = load_catalog()
    if args.set not in catalog.sets:
        raise SystemExit(f"unknown set '{args.set}'. Known: {', '.join(catalog.sets)}")
    extra = _resume_dir(args.extra, None) if args.extra else None
    path = write(
        _resume_dir(args.folder, None),
        catalog,
        args.set,
        Path(args.out) if args.out else RESULTS_FILE,
        extra=extra,
        judge_check=Path(args.judge_check) if args.judge_check else JUDGE_CHECK_FILE,
        heldout=_resume_dir(args.heldout, None) if args.heldout else None,
    )
    print(f"Written to {path}")


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(prog="infralens-eval")
    parser.add_argument("--region", default="us-east-2")
    sub = parser.add_subparsers(required=True)

    sub.add_parser("list", help="list scenarios").set_defaults(func=cmd_list)
    sub.add_parser("validate", help="validate the catalog").set_defaults(func=cmd_validate)

    p_md = sub.add_parser("catalog-md", help="regenerate incidents/README.md from scenarios.yaml")
    p_md.add_argument("--check", action="store_true", help="fail if the file is out of date (CI)")
    p_md.set_defaults(func=cmd_catalog_md)

    p_inject = sub.add_parser("inject", help="apply one scenario to the sandbox")
    p_inject.add_argument("id")
    p_inject.set_defaults(func=cmd_inject)

    p_rg = sub.add_parser("regrade", help="grade saved transcripts again (judge calls only, no sandbox)")
    p_rg.add_argument("folder", help="results folder")
    p_rg.add_argument("--all", action="store_true", help="regrade every saved transcript, not just stale ones")
    p_rg.add_argument("--max-usd", type=float, default=None, help="stop once judge spend reaches this")
    p_rg.add_argument(
        "--batch",
        action="store_true",
        help="judge through the Message Batches API at half price (results within 24 hours, usually under one)",
    )
    p_rg.add_argument(
        "--batch-size", type=int, default=20, help="transcripts per batch; --max-usd is checked between batches"
    )
    p_rg.add_argument("--dry-run", action="store_true", help="list what would be graded and estimate it; free")
    p_rg.set_defaults(func=cmd_regrade)

    p_jc = sub.add_parser("judge-check", help="run the real judge on eval/judge_cases.yaml (costs a few cents)")
    p_jc.add_argument("ids", nargs="*", help="case ids (default: all with expect_judge)")
    p_jc.add_argument("--json", help="also write the results here, for `report --judge-check`")
    p_jc.add_argument("--max-usd", type=float, help="stop before a case that could take the total past this")
    p_jc.set_defaults(func=cmd_judge_check)

    p_jcc = sub.add_parser("judge-case-copy", help="copy from_run cases' messages into eval/judge_cases/ (free)")
    p_jcc.add_argument("ids", nargs="*", help="case ids (default: every from_run case)")
    p_jcc.set_defaults(func=cmd_judge_case_copy)

    p_label = sub.add_parser("label", help="label saved transcripts yourself, to check the judge (free)")
    p_label.add_argument("folder", help="results folder")
    p_label.add_argument("--set", help="draw only from this scenario set (v1 for the benchmark)")
    p_label.add_argument("--per-server", type=int, default=15, help="runs drawn from each server (default 15)")
    p_label.add_argument("--seed", type=int, help="seed for the draw (default: random, saved in labels.yaml)")
    p_label.set_defaults(func=cmd_label)

    p_report = sub.add_parser("report", help="write docs/RESULTS.md from a results folder (free)")
    p_report.add_argument("folder", help="results folder")
    p_report.add_argument("--set", default="v1", help="scenario set for the main score (default v1)")
    p_report.add_argument("--out", help="where to write (default docs/RESULTS.md)")
    p_report.add_argument("--extra", help="a second results folder, reported apart and never in the score")
    p_report.add_argument("--heldout", help="the v1-heldout results folder, reported in its own section")
    p_report.add_argument("--judge-check", help="a saved `judge-check --json` result (default eval/judge-check.json)")
    p_report.set_defaults(func=cmd_report)

    p_lc = sub.add_parser("label-compare", help="your labels against the judge's grades (free)")
    p_lc.add_argument("folders", nargs="+", help="results folders")
    p_lc.add_argument("--json", metavar="PATH", help="also write the comparison as JSON (for docs/RESULTS.md)")
    p_lc.set_defaults(func=cmd_label_compare)

    sub.add_parser("restore", help="return the sandbox to the healthy baseline").set_defaults(func=cmd_restore)

    p_run = sub.add_parser("run", help="inject, investigate with Claude, grade, restore")
    p_run.add_argument("ids", nargs="*", help="scenario ids (default: all)")
    p_run.add_argument("--trials", type=int, default=1)
    p_run.add_argument("--model", default=None)
    p_run.add_argument(
        "--servers",
        default="infralens,aws",
        help="comma-separated: each fault is injected once and investigated "
        "by every server listed, in random order (default: infralens,aws)",
    )
    p_run.add_argument("--seed", type=int, default=None, help="seed for the investigation order (default: random)")
    p_run.add_argument("--set", dest="scenario_set", metavar="NAME", help="a named set from scenarios.yaml (v1, ...)")
    p_run.add_argument(
        "--no-grade", action="store_true", help="save transcripts without calling the judge; grade later with regrade"
    )
    p_run.add_argument("--max-usd", type=float, default=None, help="stop the run once Claude spend reaches this")
    p_run.add_argument("--resume", metavar="FOLDER", help="results folder of an earlier run: skip runs with a result")
    p_run.add_argument(
        "--no-investigate",
        action="store_true",
        help="inject, wait for ready, record what the check saw, restore; no investigators, no Claude calls",
    )
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    if getattr(args, "model", "unset") is None:
        from .agent import DEFAULT_MODEL

        args.model = DEFAULT_MODEL
    args.func(args)


if __name__ == "__main__":
    main()
