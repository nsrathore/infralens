"""Waits for an injected fault's symptom to be really visible before the investigation starts.

Each scenario has a `ready_when` condition. It is checked every 15 seconds from the moment of injection; if it
never holds within the scenario's timeout, the run is recorded as injection_failed and left out of the score.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

READY_POLL_SECONDS = 15
STOP_REASON_CHARS = 300  # of each stopped task's reason, kept in the ready detail saved with every run
ALARMS = {"alb-5xx", "target-5xx", "unhealthy-targets", "dlq-depth", "queue-age"}  # suffixes of outputs.alarm_names
QUEUES = {"orders": "orders_queue_url", "dlq": "orders_dlq_url", "legacy": "legacy_queue_url"}
ROLES = {"execution": "execution_role_arn"}  # role_denied names -> terraform outputs

# check name -> required parameters and their types
CHECKS: dict[str, dict[str, type]] = {
    "stopped_tasks": {"count": int},  # tasks from the newest revision that have stopped since injection
    "rolled_back": {},  # the deployment failed and ECS rolled back to an older revision
    "alarm": {"alarm": str},  # the named alarm is in ALARM, entered after injection
    "exit_code": {"code": int},  # a task stopped since injection with this container exit code
    "responses": {"status": int, "more_than": int},  # load generator responses with this HTTP status
    "cpu_above": {"percent": int, "minutes": int},  # service CPU above percent for the last N one-minute points
    "queue_depth": {"queue": str, "more_than": int},  # visible messages in orders, dlq or legacy
    "logs_contain": {"all": list},  # every phrase appears in the app's logs since injection
    "stable_traffic": {"minutes": int},  # service stable and the load has run this long
    "no_redrive_policy": {"queue": str},  # the queue has no RedrivePolicy (orders, dlq or legacy)
    "public_ip": {"assign": str},  # the service's network configuration has assignPublicIp ENABLED or DISABLED
    "role_denied": {"role": str, "action": str},  # IAM simulation: the role may not perform the action
    "env_table_missing": {"env": str},  # the newest task definition's env var names a table that does not exist
    "all_of": {"checks": list},  # every one of the listed checks holds
}

Check = tuple[bool, str]


class ReadyWhenError(ValueError):
    """A scenario's ready_when is malformed."""


@dataclass(frozen=True)
class ReadyWhen:
    check: str
    params: dict[str, Any] = field(default_factory=dict)


def parse_ready_when(raw: Any) -> ReadyWhen:
    if not isinstance(raw, dict) or "check" not in raw:
        raise ReadyWhenError(f"ready_when must be a mapping with a 'check' key, got {raw!r}")
    name, params = raw["check"], {k: v for k, v in raw.items() if k != "check"}
    if name not in CHECKS:
        raise ReadyWhenError(f"unknown ready_when check {name!r}. Known: {', '.join(CHECKS)}")
    required = CHECKS[name]
    if set(params) != set(required):
        raise ReadyWhenError(f"{name} takes exactly {sorted(required)}, got {sorted(params)}")
    for key, kind in required.items():
        if not isinstance(params[key], kind) or isinstance(params[key], bool):
            raise ReadyWhenError(f"{name}.{key} must be {kind.__name__}, got {params[key]!r}")
    if name == "alarm" and params["alarm"] not in ALARMS:
        raise ReadyWhenError(f"unknown alarm {params['alarm']!r}. Known: {', '.join(sorted(ALARMS))}")
    if name == "queue_depth" and params["queue"] not in QUEUES:
        raise ReadyWhenError(f"unknown queue {params['queue']!r}. Known: {', '.join(QUEUES)}")
    if name == "logs_contain" and not (params["all"] and all(isinstance(p, str) and p for p in params["all"])):
        raise ReadyWhenError("logs_contain.all must be a non-empty list of phrases")
    if name == "no_redrive_policy" and params["queue"] not in QUEUES:
        raise ReadyWhenError(f"unknown queue {params['queue']!r}. Known: {', '.join(QUEUES)}")
    if name == "public_ip" and params["assign"] not in ("ENABLED", "DISABLED"):
        raise ReadyWhenError(f"public_ip.assign must be ENABLED or DISABLED, got {params['assign']!r}")
    if name == "role_denied" and params["role"] not in ROLES:
        raise ReadyWhenError(f"unknown role {params['role']!r}. Known: {', '.join(ROLES)}")
    if name == "all_of":
        if len(params["checks"]) < 2:
            raise ReadyWhenError("all_of.checks needs at least two checks")
        subs = [parse_ready_when(sub) for sub in params["checks"]]
        if any(sub.check == "all_of" for sub in subs):
            raise ReadyWhenError("all_of cannot contain all_of")
        return ReadyWhen(name, {"checks": subs})
    return ReadyWhen(name, params)


@dataclass
class ReadyContext:
    clients: dict[str, Any]  # boto3 clients: ecs, cloudwatch, sqs, logs, iam, dynamodb (the operator's credentials)
    outputs: dict[str, Any]  # terraform outputs
    injected_at: datetime  # taken just before inject, UTC
    load_stats: Callable[[], dict[int, int]] = dict  # responses so far by HTTP status
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    region: str = "us-east-2"  # the selected Region, for the IAM simulator's aws:RequestedRegion


@dataclass
class ReadyResult:
    ready: bool
    seconds: float
    detail: str


def wait_until_ready(
    condition: ReadyWhen,
    ctx: ReadyContext,
    timeout: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> ReadyResult:
    started = clock()
    while True:
        ok, detail = check(condition, ctx)
        elapsed = round(clock() - started, 1)
        if ok:
            return ReadyResult(True, elapsed, detail)
        if elapsed >= timeout:
            return ReadyResult(False, elapsed, f"{condition.check} not met after {timeout / 60:.0f} minutes: {detail}")
        sleep(READY_POLL_SECONDS)


def check(condition: ReadyWhen, ctx: ReadyContext) -> Check:
    if condition.check == "all_of":
        results = [(sub.check, *check(sub, ctx)) for sub in condition.params["checks"]]
        return all(ok for _, ok, _ in results), "; ".join(f"{name}: {detail}" for name, _, detail in results)
    return _CHECKERS[condition.check](ctx, **condition.params)


# ---------------------------------------------------------------- checks


def _service(ctx: ReadyContext) -> dict[str, Any]:
    out = ctx.outputs
    return ctx.clients["ecs"].describe_services(cluster=out["cluster"], services=[out["service"]])["services"][0]


def _newest_revision(ctx: ReadyContext, service: dict[str, Any]) -> str:
    family = service["taskDefinition"].rsplit("/", 1)[-1].rsplit(":", 1)[0]
    return ctx.clients["ecs"].describe_task_definition(taskDefinition=family)["taskDefinition"]["taskDefinitionArn"]


def _stopped_since_injection(ctx: ReadyContext) -> list[dict[str, Any]]:
    ecs, out = ctx.clients["ecs"], ctx.outputs
    arns: list[str] = []
    token = None
    while True:
        page = ecs.list_tasks(
            cluster=out["cluster"],
            serviceName=out["service"],
            desiredStatus="STOPPED",
            **({"nextToken": token} if token else {}),
        )
        arns += page.get("taskArns", [])
        token = page.get("nextToken")
        if not token:
            break
    tasks = []
    for i in range(0, len(arns), 100):
        tasks += ecs.describe_tasks(cluster=out["cluster"], tasks=arns[i : i + 100]).get("tasks", [])
    return [
        t
        for t in tasks
        if t.get("lastStatus") == "STOPPED" and t.get("stoppedAt") and t["stoppedAt"] >= ctx.injected_at
    ]


def _revision(arn: str) -> str:
    return arn.rsplit("/", 1)[-1]


def stopped_tasks(ctx: ReadyContext, count: int) -> Check:
    newest = _newest_revision(ctx, _service(ctx))
    stopped = [t for t in _stopped_since_injection(ctx) if t["taskDefinitionArn"] == newest]
    # 300 characters: enough to tell a network timeout from an access error after "unable to pull ... auth:"
    reasons = sorted({t.get("stoppedReason", "")[:STOP_REASON_CHARS] for t in stopped})
    return len(stopped) >= count, f"{len(stopped)} of {count} tasks from {_revision(newest)} stopped; reasons {reasons}"


def rolled_back(ctx: ReadyContext) -> Check:
    service = _service(ctx)
    newest = _newest_revision(ctx, service)
    deployments = service.get("deployments", [])
    rollback_events = [
        e["message"]
        for e in service.get("events", [])
        if e["createdAt"] >= ctx.injected_at and "rolling back" in e["message"]
    ]
    settled = len(deployments) == 1 and deployments[0].get("rolloutState") == "COMPLETED"
    on_older = settled and deployments[0]["taskDefinition"] != newest
    seen = [(d.get("rolloutState"), _revision(d.get("taskDefinition", ""))) for d in deployments]
    return bool(rollback_events) and on_older, (
        f"rollback events since injection: {len(rollback_events)}; deployments {seen}; newest {_revision(newest)}"
    )


def alarm(ctx: ReadyContext, alarm: str) -> Check:
    name = next(n for n in ctx.outputs["alarm_names"] if n.endswith(f"-{alarm}"))
    found = ctx.clients["cloudwatch"].describe_alarms(AlarmNames=[name])["MetricAlarms"]
    if not found:
        return False, f"alarm {name} not found"
    state, since = found[0]["StateValue"], found[0]["StateUpdatedTimestamp"]
    return state == "ALARM" and since >= ctx.injected_at, f"{name} is {state} since {since:%H:%M:%SZ}"


def exit_code(ctx: ReadyContext, code: int) -> Check:
    stopped = _stopped_since_injection(ctx)
    codes = [c.get("exitCode") for t in stopped for c in t.get("containers", [])]
    return code in codes, f"exit codes of tasks stopped since injection: {codes}"


def responses(ctx: ReadyContext, status: int, more_than: int) -> Check:
    stats = ctx.load_stats()
    seen = stats.get(status, 0)
    return (
        seen > more_than,
        f"{seen} responses with {status} (need more than {more_than}); all: {dict(sorted(stats.items()))}",
    )


def cpu_above(ctx: ReadyContext, percent: int, minutes: int) -> Check:
    out, now = ctx.outputs, ctx.now()
    points = ctx.clients["cloudwatch"].get_metric_statistics(
        Namespace="AWS/ECS",
        MetricName="CPUUtilization",
        Dimensions=[{"Name": "ClusterName", "Value": out["cluster"]}, {"Name": "ServiceName", "Value": out["service"]}],
        StartTime=max(ctx.injected_at, now - timedelta(minutes=minutes + 5)),
        EndTime=now,
        Period=60,
        Statistics=["Average"],
    )["Datapoints"]
    latest = sorted(points, key=lambda p: p["Timestamp"])[-minutes:]
    consecutive = len(latest) == minutes and all(
        (b["Timestamp"] - a["Timestamp"]).total_seconds() == 60 for a, b in zip(latest, latest[1:], strict=False)
    )
    values = [round(p["Average"], 1) for p in latest]
    return consecutive and all(v > percent for v in values), f"last {minutes} one-minute CPU averages: {values}"


def queue_depth(ctx: ReadyContext, queue: str, more_than: int) -> Check:
    url = ctx.outputs[QUEUES[queue]]
    attrs = ctx.clients["sqs"].get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"])
    depth = int(attrs["Attributes"]["ApproximateNumberOfMessages"])
    return depth > more_than, f"{queue} queue holds {depth} visible messages (need more than {more_than})"


def logs_contain(ctx: ReadyContext, all: list[str]) -> Check:  # noqa: A002 - mirrors the YAML key
    logs, start = ctx.clients["logs"], int(ctx.injected_at.timestamp() * 1000)
    missing = []
    for phrase in all:
        found, token = False, None
        for _ in range(10):  # filter_log_events can return empty pages with a token while it scans
            page = logs.filter_log_events(
                logGroupName=ctx.outputs["log_group"],
                startTime=start,
                filterPattern=f'"{phrase}"',
                limit=1,
                **({"nextToken": token} if token else {}),
            )
            if page.get("events"):
                found = True
                break
            token = page.get("nextToken")
            if not token:
                break
        if not found:
            missing.append(phrase)
    return not missing, f"phrases not yet in the logs: {missing}" if missing else "all phrases found"


def redrive_policy(sqs: Any, queue_url: str) -> str | None:
    """The queue's RedrivePolicy, or None when it has none (SQS leaves the attribute out, or returns it empty)."""
    attrs = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["RedrivePolicy"]).get("Attributes", {})
    return attrs.get("RedrivePolicy") or None


def no_redrive_policy(ctx: ReadyContext, queue: str) -> Check:
    policy = redrive_policy(ctx.clients["sqs"], ctx.outputs[QUEUES[queue]])
    return policy is None, "no redrive policy" if policy is None else f"redrive policy still set: {policy}"


def assign_public_ip(ecs: Any, cluster: str, service: str) -> str:
    """ENABLED or DISABLED, from the service's network configuration (what new tasks are launched with)."""
    svc = ecs.describe_services(cluster=cluster, services=[service])["services"][0]
    return svc["networkConfiguration"]["awsvpcConfiguration"].get("assignPublicIp", "DISABLED")


def public_ip(ctx: ReadyContext, assign: str) -> Check:
    seen = assign_public_ip(ctx.clients["ecs"], ctx.outputs["cluster"], ctx.outputs["service"])
    return seen == assign, f"assignPublicIp {seen}"


def role_allowed(iam: Any, role_arn: str, action: str, region: str = "us-east-2") -> str:
    """The IAM policy simulator's decision for the role and action on any resource: allowed, implicitDeny, ...

    The simulator also applies the project's service control policies, which deny any request outside the
    selected Region. Without aws:RequestedRegion every action reads explicitDeny, so the Region is always given."""
    results = iam.simulate_principal_policy(
        PolicySourceArn=role_arn,
        ActionNames=[action],
        ContextEntries=[
            {"ContextKeyName": "aws:RequestedRegion", "ContextKeyValues": [region], "ContextKeyType": "string"}
        ],
    )["EvaluationResults"]
    return results[0]["EvalDecision"]


def role_denied(ctx: ReadyContext, role: str, action: str) -> Check:
    decision = role_allowed(ctx.clients["iam"], ctx.outputs[ROLES[role]], action, ctx.region)
    # implicitDeny only: an explicitDeny would mean something other than the missing policy denies it
    return decision == "implicitDeny", f"{role} role, {action}: {decision}"


def task_env(ecs: Any, task_definition: str, name: str) -> str | None:
    containers = ecs.describe_task_definition(taskDefinition=task_definition)["taskDefinition"]["containerDefinitions"]
    return next((e["value"] for c in containers for e in c.get("environment", []) if e["name"] == name), None)


def table_exists(dynamodb: Any, name: str) -> bool:
    try:
        dynamodb.describe_table(TableName=name)
    except dynamodb.exceptions.ResourceNotFoundException:
        return False
    return True


def env_table_missing(ctx: ReadyContext, env: str) -> Check:
    newest = _newest_revision(ctx, _service(ctx))
    table = task_env(ctx.clients["ecs"], newest, env)
    if table is None:
        return False, f"{_revision(newest)} has no {env}"
    missing = not table_exists(ctx.clients["dynamodb"], table)
    return missing, f"{_revision(newest)} {env}={table}, " + ("no such table" if missing else "the table exists")


def stable_traffic(ctx: ReadyContext, minutes: int) -> Check:
    from .inject import service_stable  # inject imports the catalog, which imports this module

    stable, seen = service_stable(ctx.clients["ecs"], ctx.outputs["cluster"], ctx.outputs["service"])
    ran = (ctx.now() - ctx.injected_at).total_seconds()
    sent = sum(ctx.load_stats().values())
    ok = stable and ran >= minutes * 60 and sent > 0
    return ok, f"stable={stable}, {ran:.0f}s of {minutes * 60}s traffic, {sent} requests sent; {seen}"


_CHECKERS: dict[str, Callable[..., Check]] = {
    "stopped_tasks": stopped_tasks,
    "rolled_back": rolled_back,
    "alarm": alarm,
    "exit_code": exit_code,
    "responses": responses,
    "cpu_above": cpu_above,
    "queue_depth": queue_depth,
    "logs_contain": logs_contain,
    "no_redrive_policy": no_redrive_policy,
    "stable_traffic": stable_traffic,
    "public_ip": public_ip,
    "role_denied": role_denied,
    "env_table_missing": env_table_missing,
}
assert set(_CHECKERS) == set(CHECKS) - {"all_of"}  # all_of is handled in check()
