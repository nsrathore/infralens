"""Applies a scenario to the sandbox and restores the healthy baseline afterwards.

Terraform-backed faults: write the scenario's tfvars to a JSON var file and `terraform apply` it.
Out-of-band faults (drift, poison messages): boto3 calls after apply, the way a human would break things.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import ClientError

from .catalog import REPO_ROOT, Scenario, app_profile_codes

SANDBOX_DIR = REPO_ROOT / "infra" / "sandbox"


class TerraformError(RuntimeError):
    """terraform exited non-zero; the message carries the end of its error output."""


def _terraform(*args: str) -> str:
    result = subprocess.run(["terraform", f"-chdir={SANDBOX_DIR}", *args], capture_output=True, text=True)
    if result.returncode != 0:
        tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-15:])
        raise TerraformError(f"terraform {' '.join(args)} failed (exit {result.returncode}):\n{tail}")
    return result.stdout


def outputs() -> dict[str, Any]:
    raw = json.loads(_terraform("output", "-json"))
    return {key: value["value"] for key, value in raw.items()}


def render_tfvars(tfvars: dict[str, Any], account_id: str, region: str) -> dict[str, Any]:
    """Fills {account_id} and {region} placeholders and turns app_profile names into the app's codes."""

    def fill(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace("{account_id}", account_id).replace("{region}", region)
        if isinstance(value, list):
            return [fill(v) for v in value]
        return value

    rendered = {key: fill(value) for key, value in tfvars.items()}
    if "app_profile" in rendered:
        rendered["app_profile"] = app_profile_codes(str(rendered["app_profile"]))
    return rendered


BASELINE_TASKS = 1  # infra/sandbox desired_count and autoscaling_min defaults
RESTORE_TIMEOUT_SECONDS = 900  # alarms can take 6-7 minutes to clear after a noisy incident
POLL_SECONDS = 10
PURGE_IN_PROGRESS = {"AWS.SimpleQueueService.PurgeQueueInProgress", "PurgeQueueInProgress"}

Check = tuple[bool, str]  # (passed, what was seen)


class RestoreError(RuntimeError):
    """The sandbox did not reach a healthy state in time; the message names the check that failed."""


def apply_baseline(
    region: str,
    timeout: float = RESTORE_TIMEOUT_SECONDS,
    *,
    clients: dict[str, Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    report: Callable[[str], None] = lambda line: print(line, flush=True),
) -> None:
    """Healthy state = variable defaults, proven rather than assumed.

    After `terraform apply` (which also reverts out-of-band drift), in order:
      1. the service is stable with one running task on the newest task definition revision
         (if autoscaling scaled it out, it is set back to one task: see service_stable);
      2. the orders, dead-letter and legacy queues are purged and read empty;
      3. the orders queue has its redrive policy back (poison-message-no-dlq removes it);
      4. the configuration the held-out incidents change is back: tasks get a public IP, the execution role
         may pull from ECR, and ORDERS_TABLE names the real, existing table;
      5. every target is healthy and every alarm reads OK.
    All share one deadline, `timeout` seconds after the apply; RestoreError names the check that failed.
    """
    _terraform("apply", "-auto-approve", "-input=false")
    out = outputs()
    names = ("ecs", "sqs", "elbv2", "cloudwatch", "iam", "dynamodb")
    c = clients or {name: boto3.client(name, region_name=region) for name in names}
    deadline = clock() + timeout
    started = clock()

    def wait(name: str, check: Callable[[], Check]) -> None:
        while True:
            ok, detail = check()
            if ok:
                report(f"  restore: {name} ({clock() - started:.0f}s)")
                return
            if clock() >= deadline:
                raise RestoreError(f"Sandbox not healthy after {timeout / 60:.0f} minutes: {name} failed. {detail}")
            sleep(POLL_SECONDS)

    queues = [out["orders_queue_url"], out["orders_dlq_url"], out["legacy_queue_url"]]
    wait("service stable on the newest revision", lambda: service_stable(c["ecs"], out["cluster"], out["service"]))
    purge_queues(c["sqs"], queues, wait)
    wait("queues empty", lambda: queues_empty(c["sqs"], queues))
    wait("redrive policy on the orders queue", lambda: _redrive_back(c["sqs"], out["orders_queue_url"]))
    wait("public IP, ECR pull and orders table back", lambda: baseline_config(c, out, region))
    wait(
        "targets healthy and alarms OK",
        lambda: _both(
            targets_healthy(c["elbv2"], out["target_group_arn"]),
            alarms_ok(c["cloudwatch"], out["alarm_names"]),
        ),
    )


def _redrive_back(sqs: Any, queue_url: str) -> Check:
    from .ready import redrive_policy

    policy = redrive_policy(sqs, queue_url)
    return policy is not None, "redrive policy set" if policy else "the orders queue has no redrive policy"


def baseline_config(c: dict[str, Any], out: dict[str, Any], region: str = "us-east-2") -> Check:
    """What no-public-ip-pull-fails, execution-role-cannot-pull and orders-table-renamed change, read back."""
    from .ready import assign_public_ip, role_allowed, table_exists, task_env

    problems = []
    if (ip := assign_public_ip(c["ecs"], out["cluster"], out["service"])) != "ENABLED":
        problems.append(f"assignPublicIp {ip}")
    if (pull := role_allowed(c["iam"], out["execution_role_arn"], "ecr:GetAuthorizationToken", region)) != "allowed":
        problems.append(f"execution role ecr:GetAuthorizationToken {pull}")
    service = c["ecs"].describe_services(cluster=out["cluster"], services=[out["service"]])["services"][0]
    table = task_env(c["ecs"], service["taskDefinition"], "ORDERS_TABLE")
    if table != out["orders_table"] or not table_exists(c["dynamodb"], table):
        problems.append(f"ORDERS_TABLE {table}, expected the existing {out['orders_table']}")
    return not problems, "; ".join(problems) or "back to baseline"


def service_stable(ecs: Any, cluster: str, service: str) -> Check:
    """One COMPLETED deployment, exactly one running task, on the newest revision.

    After a CPU-heavy incident the scale-out alarm can still be firing when the apply resets the desired count,
    so autoscaling scales the service out again, and scale-in takes longer than the restore deadline.
    So once the rollout is complete, a desired count above the baseline is set back to it on every poll.
    """
    svc = ecs.describe_services(cluster=cluster, services=[service])["services"][0]
    deployments = svc.get("deployments", [])
    rollouts = [(d.get("status"), d.get("rolloutState"), _revision(d.get("taskDefinition", ""))) for d in deployments]
    seen = (
        f"deployments={rollouts}, desired={svc.get('desiredCount')}, "
        f"running={svc.get('runningCount')}, pending={svc.get('pendingCount')}"
    )
    if len(deployments) != 1 or deployments[0].get("rolloutState") != "COMPLETED":
        return False, f"Expected one COMPLETED deployment; saw {seen}."
    if (svc.get("desiredCount") or 0) > BASELINE_TASKS:
        ecs.update_service(cluster=cluster, service=service, desiredCount=BASELINE_TASKS)
        return False, f"Autoscaling scaled the service out; set desired count back to {BASELINE_TASKS}. Saw {seen}."
    if svc.get("runningCount") != 1 or svc.get("pendingCount"):
        return False, f"Expected exactly one running task; saw {seen}."
    current = deployments[0]["taskDefinition"]
    family = _revision(current).rsplit(":", 1)[0]
    newest = ecs.describe_task_definition(taskDefinition=family)["taskDefinition"]["taskDefinitionArn"]
    if current != newest:
        return False, f"Service runs {_revision(current)}, but the newest revision is {_revision(newest)}."
    return True, seen


def _revision(task_definition_arn: str) -> str:
    """arn:...:task-definition/infralens-api:9 -> infralens-api:9"""
    return task_definition_arn.rsplit("/", 1)[-1]


def purge_queues(sqs: Any, urls: list[str], wait: Callable[[str, Callable[[], Check]], None]) -> None:
    """Purges each queue once. SQS allows one purge per queue every 60 s; a queue still in its cooldown is retried."""
    pending = list(urls)

    def attempt() -> Check:
        for url in list(pending):
            try:
                sqs.purge_queue(QueueUrl=url)
                pending.remove(url)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in PURGE_IN_PROGRESS:
                    raise
        names = [u.rsplit("/", 1)[-1] for u in pending]
        return not pending, f"Still waiting for the 60-second purge cooldown on {names}."

    wait("queues purged", attempt)


def queues_empty(sqs: Any, urls: list[str]) -> Check:
    counts = {}
    for url in urls:
        attrs = sqs.get_queue_attributes(
            QueueUrl=url,
            AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
        )["Attributes"]
        counts[url.rsplit("/", 1)[-1]] = int(attrs["ApproximateNumberOfMessages"]) + int(
            attrs["ApproximateNumberOfMessagesNotVisible"]
        )
    return not any(counts.values()), f"Messages waiting or in flight: {counts}."


def targets_healthy(elbv2: Any, target_group_arn: str) -> Check:
    targets = elbv2.describe_target_health(TargetGroupArn=target_group_arn)["TargetHealthDescriptions"]
    states = {t["Target"]["Id"]: t["TargetHealth"]["State"] for t in targets}
    if not states:
        return False, "Targets: none registered."
    return all(s == "healthy" for s in states.values()), f"Targets: {states}."


def alarms_ok(cloudwatch: Any, names: list[str]) -> Check:
    found = {a["AlarmName"]: a["StateValue"] for a in cloudwatch.describe_alarms(AlarmNames=names)["MetricAlarms"]}
    states = {name: found.get(name, "MISSING") for name in names}
    return all(s == "OK" for s in states.values()), f"Alarms: {states}."


def _both(first: Check, second: Check) -> Check:
    return first[0] and second[0], f"{first[1]} {second[1]}"


def inject(scenario: Scenario, region: str) -> None:
    if scenario.tfvars:
        account_id = boto3.client("sts", region_name=region).get_caller_identity()["Account"]
        tfvars = render_tfvars(scenario.tfvars, account_id, region)
        with tempfile.NamedTemporaryFile("w", suffix=".tfvars.json", delete=False) as handle:
            json.dump(tfvars, handle)
            var_file = Path(handle.name)
        try:
            _terraform("apply", "-auto-approve", "-input=false", f"-var-file={var_file}")
        finally:
            var_file.unlink(missing_ok=True)

    for action in scenario.actions:
        ACTIONS[action](region)


# ---------------------------------------------------------------- out-of-band actions


def send_poison_message(region: str) -> None:
    sqs = boto3.client("sqs", region_name=region)
    sqs.send_message(QueueUrl=outputs()["orders_queue_url"], MessageBody="{order_id: 12345, broken")


def scale_to_zero_out_of_band(region: str) -> None:
    out = outputs()
    autoscaling = boto3.client("application-autoscaling", region_name=region)
    autoscaling.register_scalable_target(
        ServiceNamespace="ecs",
        ResourceId=f"service/{out['cluster']}/{out['service']}",
        ScalableDimension="ecs:service:DesiredCount",
        MinCapacity=0,
        MaxCapacity=0,
    )
    boto3.client("ecs", region_name=region).update_service(
        cluster=out["cluster"], service=out["service"], desiredCount=0
    )


def listener_fixed_503(region: str) -> None:
    elb = boto3.client("elbv2", region_name=region)
    elb.modify_listener(
        ListenerArn=outputs()["listener_arn"],
        DefaultActions=[
            {
                "Type": "fixed-response",
                "FixedResponseConfig": {
                    "StatusCode": "503",
                    "ContentType": "text/plain",
                    "MessageBody": "Down for maintenance",
                },
            }
        ],
    )


def force_new_deployment(region: str) -> None:
    """A plain redeploy, as an operator would start one: new tasks, same task definition."""
    out = outputs()
    boto3.client("ecs", region_name=region).update_service(
        cluster=out["cluster"], service=out["service"], forceNewDeployment=True
    )


ACTIONS = {
    "force_new_deployment": force_new_deployment,
    "send_poison_message": send_poison_message,
    "scale_to_zero_out_of_band": scale_to_zero_out_of_band,
    "listener_fixed_503": listener_fixed_503,
}
