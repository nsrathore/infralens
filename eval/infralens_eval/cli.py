"""infralens-eval: list | validate | catalog-md | inject <id> | restore | run [ids...]"""

from __future__ import annotations

import argparse
import asyncio
import json
import traceback
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog import REPO_ROOT, Scenario, load_catalog, order_runs, report_with_start
from .prices import BudgetExceeded, price_for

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
    import boto3

    from .agent import check_reader_identity, investigate, server_env
    from .grader import grade
    from .inject import apply_baseline, inject, outputs
    from .load import LoadGenerator
    from .ready import ReadyContext, wait_until_ready

    price = price_for(args.model)  # an unpriced model can't be tracked or capped: refuse before spending
    print(
        f"Prices for {price.model} checked {price.checked}"
        + (f"; cap ${args.max_usd:.2f}" if args.max_usd is not None else "")
    )
    # Before anything is injected: a wrong profile must stop the run while the sandbox is still healthy.
    print(f"MCP server identity: {check_reader_identity(server_env())}", flush=True)
    catalog = load_catalog()
    selected = [catalog.get(i) for i in args.ids] if args.ids else catalog.scenarios
    context = {k: catalog.defaults[k] for k in ("cluster", "service", "log_group")}
    out_dir = _resume_dir(args.resume) if args.resume else RESULTS_DIR / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)

    apply_baseline(args.region)
    out = outputs()
    base_url = out["alb_url"]
    clients = {name: boto3.client(name, region_name=args.region) for name in ("ecs", "cloudwatch", "sqs", "logs")}

    def attempt(scenario: Scenario, trial: int, base_row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        injected_at = datetime.now(UTC)
        base_row["injected_at"] = injected_at.isoformat()
        inject(scenario, args.region)
        transcript = None
        with LoadGenerator(base_url, scenario.load) as load:
            ctx = ReadyContext(clients, out, injected_at, load_stats=lambda: dict(load.stats.by_status or {}))
            ready = wait_until_ready(scenario.ready_when, ctx, scenario.ready_timeout_seconds)
            print(f"  {'ready' if ready.ready else 'NOT READY'} after {ready.seconds:.0f}s: {ready.detail}", flush=True)
            if ready.ready:
                prompt = report_with_start(scenario.report, injected_at)
                left = None if args.max_usd is None else args.max_usd - spent_usd(rows)
                transcript = asyncio.run(investigate(prompt, context, model=args.model, budget_usd=left))
        row = {**base_row, "ready": asdict(ready), "load": asdict(load.stats)}
        if transcript is None:
            print("  INJECTION FAILED: left out of the score", flush=True)
            row |= {"status": "injection_failed", "passed": None}
            return row, row
        result = grade(scenario, transcript.diagnosis, transcript.tools_called)
        print(
            f"  {'PASS' if result.passed else 'FAIL'}  calls={result.tool_calls} coverage={result.evidence_coverage}"
            + ("  (hit the turn limit)" if transcript.hit_turn_limit else ""),
            flush=True,
        )
        row |= {
            "status": "graded",
            "passed": result.passed,
            **asdict(result),
            "tokens_in": transcript.input_tokens,
            "tokens_cache_write": transcript.cache_write_tokens,
            "tokens_cache_read": transcript.cache_read_tokens,
            "tokens_out": transcript.output_tokens,
            "cost_usd": round(transcript.cost_usd, 6),
            "seconds": transcript.seconds,
            "hit_turn_limit": transcript.hit_turn_limit,
        }
        return row, {**row, "diagnosis": transcript.diagnosis, "messages": transcript.messages}

    rows: list[dict[str, Any]] = []
    planned = order_runs(selected, args.trials)
    try:
        run_all(planned, out_dir, attempt, lambda: apply_baseline(args.region), rows, max_usd=args.max_usd)
    finally:
        _summarize(out_dir, args.model, rows, planned, args.max_usd, price.checked)


def run_all(
    runs: list[tuple[Scenario, int]],
    out_dir: Path,
    attempt: Callable[[Scenario, int, dict[str, Any]], tuple[dict[str, Any], dict[str, Any]]],
    restore: Callable[[], None],
    rows: list[dict[str, Any]],
    max_usd: float | None = None,
) -> None:
    """Runs each (scenario, trial) and restores the sandbox after every one, whatever happened.

    A run that already has a result file in out_dir is skipped and its row reused (--resume). An exception
    from the API, the server or the harness is recorded as run_error (in <id>-<trial>.error.json, so a
    resume retries it) and the next run starts. If the restore itself fails the sandbox can't be trusted
    for later runs, so that error stops everything.

    With max_usd, no run starts once the rows' cost reaches it, and an investigation that reaches it mid-way
    is stopped (budget_stopped, in .error.json so a resume with a higher cap reruns it); the sandbox is
    restored and the run ends.
    """
    for scenario, trial in runs:
        result_file = out_dir / f"{scenario.id}-{trial}.json"
        if result_file.exists():
            saved = json.loads(result_file.read_text(encoding="utf-8"))
            rows.append({k: v for k, v in saved.items() if k not in ("diagnosis", "messages")})
            print(f"[{scenario.id} #{trial}] already done ({saved.get('status')}), skipped", flush=True)
            continue
        if max_usd is not None and spent_usd(rows) >= max_usd:
            print(f"Spent ${spent_usd(rows):.2f} of --max-usd ${max_usd:.2f}; stopping before {scenario.id} #{trial}")
            return
        print(f"[{scenario.id} #{trial}] injecting…", flush=True)
        base_row = {
            "scenario": scenario.id,
            "trial": trial,
            "kind": scenario.kind,
            "difficulty": scenario.difficulty,
            "category": scenario.category,
        }
        try:
            row, payload = attempt(scenario, trial, base_row)
            _write(result_file, payload)
            out_dir.joinpath(f"{scenario.id}-{trial}.error.json").unlink(missing_ok=True)
        except BudgetExceeded as exc:
            row = {**base_row, "status": "budget_stopped", "passed": None, "cost_usd": round(exc.spent_usd, 6)}
            _write(out_dir / f"{scenario.id}-{trial}.error.json", row)
            print(f"  BUDGET REACHED mid-investigation ({exc}). Left out of the score; stopping.", flush=True)
        except Exception as exc:
            row = {**base_row, "status": "run_error", "passed": None, "error": f"{type(exc).__name__}: {exc}"}
            _write(out_dir / f"{scenario.id}-{trial}.error.json", {**row, "traceback": traceback.format_exc()})
            print(f"  RUN ERROR: {row['error']}. Left out of the score.", flush=True)
        finally:
            restore()
        rows.append(row)
        if row["status"] == "budget_stopped":
            return


def spent_usd(rows: list[dict[str, Any]]) -> float:
    return sum(r.get("cost_usd") or 0.0 for r in rows)


def _resume_dir(value: str) -> Path:
    path = Path(value)
    candidates = [path, RESULTS_DIR / path] if not path.is_absolute() else [path]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate.resolve()
    raise SystemExit(f"--resume: no results folder at {value}")


def _summarize(
    out_dir: Path,
    model: str,
    rows: list[dict[str, Any]],
    planned: list[tuple[Scenario, int]],
    max_usd: float | None,
    prices_checked: str,
) -> None:
    graded = [r for r in rows if r["status"] == "graded"]
    statuses = ("injection_failed", "run_error", "budget_stopped")
    unscored = {s: [r["scenario"] for r in rows if r["status"] == s] for s in statuses}
    done = {(r["scenario"], r["trial"]) for r in rows}
    not_run = [f"{s.id}#{t}" for s, t in planned if (s.id, t) not in done]
    passed = sum(r["passed"] for r in graded)
    tokens = {
        f"tokens_{k}": sum(r.get(f"tokens_{k}") or 0 for r in rows) for k in ("in", "cache_write", "cache_read", "out")
    }
    cost = {"cost_usd": round(spent_usd(rows), 4), "max_usd": max_usd, "prices_checked": prices_checked, **tokens}
    summary = {"model": model, "passed": passed, "graded": len(graded), **unscored, "not_run": not_run, **cost}
    _write(out_dir / "summary.json", {**summary, "rows": rows})
    notes = [f"{len(ids)} {status}: {', '.join(ids)}" for status, ids in unscored.items() if ids]
    if not_run:
        notes.append(f"{len(not_run)} not run")
    excluded = f" (not scored: {'; '.join(notes)})" if notes else ""
    cap = f" of ${max_usd:.2f} cap" if max_usd is not None else ""
    print(f"\n{passed}/{len(graded)} passed{excluded}. Cost ${cost['cost_usd']:.2f}{cap}. Results in {out_dir}")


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

    sub.add_parser("restore", help="return the sandbox to the healthy baseline").set_defaults(func=cmd_restore)

    p_run = sub.add_parser("run", help="inject, investigate with Claude, grade, restore")
    p_run.add_argument("ids", nargs="*", help="scenario ids (default: all)")
    p_run.add_argument("--trials", type=int, default=1)
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--max-usd", type=float, default=None, help="stop the run once Claude spend reaches this")
    p_run.add_argument("--resume", metavar="FOLDER", help="results folder of an earlier run: skip runs with a result")
    p_run.set_defaults(func=cmd_run)

    args = parser.parse_args()
    if getattr(args, "model", "unset") is None:
        from .agent import DEFAULT_MODEL

        args.model = DEFAULT_MODEL
    args.func(args)


if __name__ == "__main__":
    main()
