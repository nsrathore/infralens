"""apply_baseline: terraform apply, then prove the sandbox healthy in order, with one 10-minute deadline."""

import pytest
from botocore.exceptions import ClientError

from infralens_eval import inject
from infralens_eval.inject import RestoreError, apply_baseline

TD = "arn:aws:ecs:us-east-2:123456789012:task-definition/infralens-api"
OUTPUTS = {
    "cluster": "infralens-sandbox",
    "service": "infralens-api",
    "target_group_arn": "arn:tg",
    "orders_queue_url": "https://sqs/q/infralens-orders",
    "orders_dlq_url": "https://sqs/q/infralens-orders-dlq",
    "legacy_queue_url": "https://sqs/q/infralens-orders-legacy",
    "alarm_names": ["a-5xx", "t-5xx", "unhealthy", "dlq", "age"],
    "orders_table": "infralens-orders",
    "execution_role_arn": "arn:aws:iam::123456789012:role/infralens-sandbox-execution",
}


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Ecs:
    def __init__(self, states, newest=f"{TD}:9", public_ip="ENABLED", orders_table="infralens-orders"):
        self.states, self.newest, self.updates = list(states), newest, []
        self.public_ip, self.orders_table = public_ip, orders_table

    def describe_services(self, **_):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        net = {"awsvpcConfiguration": {"assignPublicIp": self.public_ip}}
        return {"services": [{**state, "taskDefinition": self.newest, "networkConfiguration": net}]}

    def update_service(self, **kwargs):
        self.updates.append(kwargs)

    def describe_task_definition(self, taskDefinition):
        assert taskDefinition in ("infralens-api", self.newest)
        env = [{"name": "ORDERS_TABLE", "value": self.orders_table}]
        return {"taskDefinition": {"taskDefinitionArn": self.newest, "containerDefinitions": [{"environment": env}]}}


class Iam:
    def __init__(self, decision="allowed"):
        self.decision = decision

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ContextEntries):
        # without the Region the project's SCPs make every answer explicitDeny
        assert ContextEntries == [
            {"ContextKeyName": "aws:RequestedRegion", "ContextKeyValues": ["us-east-2"], "ContextKeyType": "string"}
        ]
        assert PolicySourceArn == OUTPUTS["execution_role_arn"] and ActionNames == ["ecr:GetAuthorizationToken"]
        return {"EvaluationResults": [{"EvalDecision": self.decision}]}


class Dynamo:
    class exceptions:  # noqa: N801 - mirrors the boto3 client attribute
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, tables=("infralens-orders",)):
        self.tables = set(tables)

    def describe_table(self, TableName):
        if TableName not in self.tables:
            raise self.exceptions.ResourceNotFoundException(TableName)
        return {"Table": {"TableName": TableName}}


def stable(rev=9, running=1, desired=None):
    return {
        "deployments": [{"status": "PRIMARY", "rolloutState": "COMPLETED", "taskDefinition": f"{TD}:{rev}"}],
        "desiredCount": running if desired is None else desired,
        "runningCount": running,
        "pendingCount": 0,
    }


ROLLING = {
    "deployments": [
        {"status": "PRIMARY", "rolloutState": "IN_PROGRESS", "taskDefinition": f"{TD}:9"},
        {"status": "ACTIVE", "rolloutState": "COMPLETED", "taskDefinition": f"{TD}:8"},
    ],
    "runningCount": 2,
    "pendingCount": 0,
}


class Sqs:
    def __init__(self, cooldown_until=0.0, clock=None, depth=0, redrive='{"maxReceiveCount":5}'):
        self.cooldown_until, self.clock, self.depth, self.purged = cooldown_until, clock, depth, []
        self.redrive = redrive

    def purge_queue(self, QueueUrl):
        if self.clock and self.clock() < self.cooldown_until and QueueUrl.endswith("-dlq"):
            raise ClientError({"Error": {"Code": "AWS.SimpleQueueService.PurgeQueueInProgress"}}, "PurgeQueue")
        self.purged.append(QueueUrl)

    def get_queue_attributes(self, AttributeNames, **_):
        if AttributeNames == ["RedrivePolicy"]:
            return {"Attributes": {"RedrivePolicy": self.redrive} if self.redrive is not None else {}}
        return {
            "Attributes": {"ApproximateNumberOfMessages": str(self.depth), "ApproximateNumberOfMessagesNotVisible": "0"}
        }


class Elb:
    def __init__(self, state="healthy"):
        self.state = state

    def describe_target_health(self, **_):
        return {"TargetHealthDescriptions": [{"Target": {"Id": "10.40.1.5"}, "TargetHealth": {"State": self.state}}]}


class Cw:
    def __init__(self, states=None):
        self.states = states or {}

    def describe_alarms(self, AlarmNames):
        return {"MetricAlarms": [{"AlarmName": n, "StateValue": self.states.get(n, "OK")} for n in AlarmNames]}


@pytest.fixture
def clock(monkeypatch):
    applied = []
    monkeypatch.setattr(inject, "_terraform", lambda *args: applied.append(args) or "")
    monkeypatch.setattr(inject, "outputs", lambda: OUTPUTS)
    c = Clock()
    c.applied = applied
    return c


def run(clock, ecs=None, sqs=None, elb=None, cw=None, iam=None, dynamodb=None):
    clients = {
        "ecs": ecs or Ecs([stable()]),
        "sqs": sqs or Sqs(),
        "elbv2": elb or Elb(),
        "cloudwatch": cw or Cw(),
        "iam": iam or Iam(),
        "dynamodb": dynamodb or Dynamo(),
    }
    lines = []
    apply_baseline("us-east-2", clients=clients, clock=clock, sleep=clock.sleep, report=lines.append)
    return clients, lines


def test_healthy_sandbox_passes_every_check_in_order(clock):
    clients, lines = run(clock, ecs=Ecs([ROLLING, ROLLING, stable()]))
    assert clock.applied == [("apply", "-auto-approve", "-input=false")]
    assert [line.split(" (")[0].strip() for line in lines] == [
        "restore: service stable on the newest revision",
        "restore: queues purged",
        "restore: queues empty",
        "restore: redrive policy on the orders queue",
        "restore: public IP, ECR pull and orders table back",
        "restore: targets healthy and alarms OK",
    ]
    assert sorted(clients["sqs"].purged) == sorted(
        OUTPUTS[k] for k in ("orders_queue_url", "orders_dlq_url", "legacy_queue_url")
    )


def test_purge_cooldown_is_waited_out(clock):
    sqs = Sqs(cooldown_until=45, clock=clock)
    run(clock, sqs=sqs)
    assert OUTPUTS["orders_dlq_url"] in sqs.purged
    assert clock.now >= 45
    assert sqs.purged.count(OUTPUTS["orders_queue_url"]) == 1  # each queue purged once, not on every retry


@pytest.mark.parametrize(
    ("kwargs", "failed", "detail"),
    [
        ({"ecs": Ecs([ROLLING])}, "service stable on the newest revision", "Expected one COMPLETED deployment"),
        ({"ecs": Ecs([stable(rev=8)])}, "service stable on the newest revision", "newest revision is infralens-api:9"),
        (
            {"ecs": Ecs([stable(running=2, desired=1)])},
            "service stable on the newest revision",
            "exactly one running task",
        ),
        ({"sqs": Sqs(depth=3)}, "queues empty", "'infralens-orders': 3"),
        ({"sqs": Sqs(redrive=None)}, "redrive policy on the orders queue", "has no redrive policy"),
        ({"sqs": Sqs(redrive="")}, "redrive policy on the orders queue", "has no redrive policy"),
        ({"ecs": Ecs([stable()], public_ip="DISABLED")}, "public IP, ECR pull and orders table back", "DISABLED"),
        ({"iam": Iam("implicitDeny")}, "public IP, ECR pull and orders table back", "implicitDeny"),
        (
            {"ecs": Ecs([stable()], orders_table="infralens-orders-v2")},
            "public IP, ECR pull and orders table back",
            "ORDERS_TABLE infralens-orders-v2",
        ),
        (
            {"dynamodb": Dynamo(tables=())},
            "public IP, ECR pull and orders table back",
            "expected the existing infralens-orders",
        ),
        ({"elb": Elb("unhealthy")}, "targets healthy and alarms OK", "'10.40.1.5': 'unhealthy'"),
        ({"cw": Cw({"dlq": "ALARM"})}, "targets healthy and alarms OK", "'dlq': 'ALARM'"),
    ],
)
def test_gives_up_after_fifteen_minutes_naming_the_failed_check(clock, kwargs, failed, detail):
    with pytest.raises(RestoreError) as err:
        run(clock, **kwargs)
    assert f"after 15 minutes: {failed} failed" in str(err.value)
    assert detail in str(err.value)
    assert 900 <= clock.now < 900 + inject.POLL_SECONDS + 1


def test_service_scaled_out_by_autoscaling_is_set_back_to_one_task(clock):
    # After autoscaling-capped: the apply resets desired to 1, the still-firing CPU alarm scales it out to 3 again.
    scaled_out = stable(running=3, desired=3)
    ecs = Ecs([ROLLING, scaled_out, scaled_out, stable(running=3, desired=1), stable()])
    _, lines = run(clock, ecs=ecs)
    assert ecs.updates == [
        {"cluster": "infralens-sandbox", "service": "infralens-api", "desiredCount": 1},
        {"cluster": "infralens-sandbox", "service": "infralens-api", "desiredCount": 1},
    ]
    assert lines[0].startswith("  restore: service stable on the newest revision")


def test_desired_count_is_not_touched_during_a_rollout(clock):
    rolling_scaled = {**ROLLING, "desiredCount": 3}
    ecs = Ecs([rolling_scaled, stable()])
    run(clock, ecs=ecs)
    assert ecs.updates == []


def test_missing_alarm_is_not_ok(clock):
    class SomeAlarms(Cw):
        def describe_alarms(self, AlarmNames):
            return {"MetricAlarms": [{"AlarmName": "a-5xx", "StateValue": "OK"}]}

    with pytest.raises(RestoreError, match="'dlq': 'MISSING'"):
        run(clock, cw=SomeAlarms())


def test_other_purge_errors_are_not_swallowed(clock):
    class Denied(Sqs):
        def purge_queue(self, QueueUrl):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PurgeQueue")

    with pytest.raises(ClientError):
        run(clock, sqs=Denied())


def test_terraform_failure_says_why(monkeypatch):
    import subprocess

    def failing_run(cmd, **_):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Error: Error acquiring the state lock\nLock Info: ..."
        )

    monkeypatch.setattr(inject.subprocess, "run", failing_run)
    with pytest.raises(inject.TerraformError, match=r"terraform apply -auto-approve -input=false failed \(exit 1\)"):
        try:
            inject._terraform("apply", "-auto-approve", "-input=false")
        except inject.TerraformError as exc:
            assert "Error acquiring the state lock" in str(exc)
            raise
