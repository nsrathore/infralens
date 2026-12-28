from datetime import UTC, datetime, timedelta

import pytest

from infralens_eval.catalog import load_catalog
from infralens_eval.ready import (
    READY_POLL_SECONDS,
    ReadyContext,
    ReadyWhen,
    ReadyWhenError,
    check,
    parse_ready_when,
    wait_until_ready,
)

T0 = datetime(2026, 12, 17, 2, 0, tzinfo=UTC)
TD = "arn:aws:ecs:us-east-2:123456789012:task-definition/infralens-api"
OUTPUTS = {
    "cluster": "infralens-sandbox",
    "service": "infralens-api",
    "log_group": "/ecs/infralens-sandbox/api",
    "legacy_queue_url": "https://sqs/q/infralens-orders-legacy",
    "orders_queue_url": "https://sqs/q/infralens-orders",
    "orders_dlq_url": "https://sqs/q/infralens-orders-dlq",
    "alarm_names": [
        f"infralens-sandbox-{a}" for a in ("alb-5xx", "target-5xx", "unhealthy-targets", "dlq-depth", "queue-age")
    ],
    "execution_role_arn": "arn:aws:iam::123456789012:role/infralens-sandbox-execution",
}


def task(rev, minutes_after, exit_code=None, reason="Task failed ELB health checks", status="STOPPED"):
    return {
        "taskDefinitionArn": f"{TD}:{rev}",
        "lastStatus": status,
        "stoppedAt": T0 + timedelta(minutes=minutes_after),
        "stoppedReason": reason,
        "containers": [{"exitCode": exit_code}],
    }


class Ecs:
    def __init__(self, tasks=(), deployments=None, events=(), newest=9, public_ip="ENABLED", env=None):
        self.tasks, self.events, self.newest = list(tasks), list(events), newest
        self.deployments = deployments or [{"rolloutState": "COMPLETED", "taskDefinition": f"{TD}:{newest}"}]
        self.public_ip, self.env = public_ip, env or {"ORDERS_TABLE": "infralens-orders"}

    def describe_services(self, **_):
        primary = self.deployments[0]["taskDefinition"]
        return {
            "services": [
                {
                    "taskDefinition": primary,
                    "deployments": self.deployments,
                    "events": self.events,
                    "runningCount": 1,
                    "pendingCount": 0,
                    "networkConfiguration": {"awsvpcConfiguration": {"assignPublicIp": self.public_ip}},
                }
            ]
        }

    def describe_task_definition(self, taskDefinition):
        assert taskDefinition in ("infralens-api", f"{TD}:{self.newest}")
        env = [{"name": k, "value": v} for k, v in self.env.items()]
        return {
            "taskDefinition": {
                "taskDefinitionArn": f"{TD}:{self.newest}",
                "containerDefinitions": [{"name": "api", "environment": env}],
            }
        }

    def list_tasks(self, **kwargs):
        assert kwargs["desiredStatus"] == "STOPPED" and kwargs["serviceName"] == "infralens-api"
        return {"taskArns": [str(i) for i in range(len(self.tasks))]}

    def describe_tasks(self, tasks, **_):
        return {"tasks": [self.tasks[int(i)] for i in tasks]}


class Iam:
    def __init__(self, decisions=None):
        self.decisions = decisions or {}

    def simulate_principal_policy(self, PolicySourceArn, ActionNames, ContextEntries):
        # without the Region the project's SCPs make every answer explicitDeny
        assert ContextEntries == [
            {"ContextKeyName": "aws:RequestedRegion", "ContextKeyValues": ["us-east-2"], "ContextKeyType": "string"}
        ]
        assert PolicySourceArn == OUTPUTS["execution_role_arn"]
        return {"EvaluationResults": [{"EvalDecision": self.decisions.get(ActionNames[0], "allowed")}]}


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


class Cw:
    def __init__(self, state="OK", since=T0, cpu=()):
        self.state, self.since, self.cpu = state, since, list(cpu)

    def describe_alarms(self, AlarmNames):
        return {
            "MetricAlarms": [
                {"AlarmName": n, "StateValue": self.state, "StateUpdatedTimestamp": self.since} for n in AlarmNames
            ]
        }

    def get_metric_statistics(self, **_):
        return {"Datapoints": [{"Timestamp": T0 + timedelta(minutes=i), "Average": v} for i, v in self.cpu]}


class Sqs:
    def __init__(self, depth, redrive=None):
        self.depth, self.redrive = depth, redrive

    def get_queue_attributes(self, QueueUrl, AttributeNames, **_):
        if AttributeNames == ["RedrivePolicy"]:
            assert QueueUrl == OUTPUTS["orders_queue_url"]
            return {"Attributes": {"RedrivePolicy": self.redrive} if self.redrive is not None else {}}
        assert QueueUrl.endswith("-legacy")
        return {"Attributes": {"ApproximateNumberOfMessages": str(self.depth)}}


class Logs:
    def __init__(self, present):
        self.present = set(present)

    def filter_log_events(self, filterPattern, startTime, **_):
        assert startTime == int(T0.timestamp() * 1000)
        return {"events": [{"message": "x"}] if filterPattern.strip('"') in self.present else []}


def ctx(ecs=None, cw=None, sqs=None, logs=None, stats=None, minutes_since=10, iam=None, dynamodb=None):
    clients = {
        "ecs": ecs or Ecs(),
        "cloudwatch": cw or Cw(),
        "sqs": sqs or Sqs(0),
        "logs": logs or Logs(()),
        "iam": iam or Iam(),
        "dynamodb": dynamodb or Dynamo(),
    }
    return ReadyContext(
        clients, OUTPUTS, T0, load_stats=lambda: dict(stats or {}), now=lambda: T0 + timedelta(minutes=minutes_since)
    )


def is_ready(raw, **kwargs):
    return check(parse_ready_when(raw), ctx(**kwargs))[0]


# ---------------------------------------------------------------- the catalog


def test_every_scenario_has_a_valid_ready_when():
    catalog = load_catalog()
    assert all(s.ready_when is not None for s in catalog.scenarios)
    assert catalog.get("oom-kill").ready_when == ReadyWhen("exit_code", {"code": 137})
    assert all(s.ready_timeout_seconds == 900 for s in catalog.scenarios)


@pytest.mark.parametrize(
    "raw",
    [
        {"check": "vibes"},
        {"check": "exit_code"},
        {"check": "exit_code", "code": "137"},
        {"check": "exit_code", "code": 137, "extra": 1},
        {"check": "alarm", "alarm": "cpu-high"},
        {"check": "queue_depth", "queue": "payments", "more_than": 1},
        {"check": "logs_contain", "all": []},
        {"check": "no_redrive_policy", "queue": "payments"},
        {"check": "public_ip", "assign": "OFF"},
        {"check": "role_denied", "role": "task", "action": "ecr:GetAuthorizationToken"},
        {"check": "env_table_missing"},
        {"check": "all_of", "checks": [{"check": "exit_code", "code": 137}]},  # needs two
        {"check": "all_of", "checks": [{"check": "exit_code", "code": 137}, {"check": "vibes"}]},
        {
            "check": "all_of",
            "checks": [
                {"check": "exit_code", "code": 137},
                {"check": "all_of", "checks": [{"check": "rolled_back"}, {"check": "rolled_back"}]},
            ],
        },
        "exit_code",
    ],
)
def test_malformed_ready_when_is_rejected(raw):
    with pytest.raises(ReadyWhenError):
        parse_ready_when(raw)


# ---------------------------------------------------------------- each check


def test_stopped_tasks_counts_only_the_newest_revision_since_injection():
    raw = {"check": "stopped_tasks", "count": 2}
    assert not is_ready(raw, ecs=Ecs([task(9, 1), task(8, 2), task(9, -5)]))  # old revision, before injection
    assert not is_ready(raw, ecs=Ecs([task(9, 1), task(9, 2, status="DEPROVISIONING")]))  # not stopped yet
    assert is_ready(raw, ecs=Ecs([task(9, 1), task(9, 3)]))


def test_stopped_tasks_keeps_enough_of_each_reason_to_tell_the_pull_failures_apart():
    prefix = "ResourceInitializationError: unable to pull secrets or registry auth: "
    tail = "execution resource retrieval failed: ... not authorized to perform: ecr:GetAuthorizationToken"
    ok, detail = check(
        parse_ready_when({"check": "stopped_tasks", "count": 1}), ctx(ecs=Ecs([task(9, 1, reason=prefix + tail)]))
    )
    assert ok and "ecr:GetAuthorizationToken" in detail
    long = task(9, 1, reason="x" * 1000)
    _, detail = check(parse_ready_when({"check": "stopped_tasks", "count": 1}), ctx(ecs=Ecs([long])))
    assert "x" * 300 in detail and "x" * 301 not in detail


def test_rolled_back_needs_the_event_and_an_older_revision_serving():
    raw = {"check": "rolled_back"}
    event = {
        "createdAt": T0 + timedelta(minutes=6),
        "message": "(service infralens-api) rolling back to deployment ecs-svc/1",
    }
    old_event = {**event, "createdAt": T0 - timedelta(hours=1)}
    on_old = [{"rolloutState": "COMPLETED", "taskDefinition": f"{TD}:8"}]
    rolling = [
        {"rolloutState": "IN_PROGRESS", "taskDefinition": f"{TD}:8"},
        {"rolloutState": "FAILED", "taskDefinition": f"{TD}:9"},
    ]
    assert is_ready(raw, ecs=Ecs(deployments=on_old, events=[event]))
    assert not is_ready(raw, ecs=Ecs(deployments=on_old, events=[old_event]))  # rollback from a past incident
    assert not is_ready(raw, ecs=Ecs(deployments=rolling, events=[event]))  # still rolling back
    assert not is_ready(raw, ecs=Ecs(events=[event]))  # serving the newest revision: no rollback happened


def test_alarm_must_have_entered_alarm_after_injection():
    raw = {"check": "alarm", "alarm": "unhealthy-targets"}
    assert is_ready(raw, cw=Cw("ALARM", T0 + timedelta(minutes=2)))
    assert not is_ready(raw, cw=Cw("ALARM", T0 - timedelta(minutes=2)))
    assert not is_ready(raw, cw=Cw("OK", T0 + timedelta(minutes=2)))


def test_exit_code_looks_at_tasks_stopped_since_injection():
    raw = {"check": "exit_code", "code": 137}
    assert is_ready(raw, ecs=Ecs([task(9, 4, exit_code=137)]))
    assert not is_ready(raw, ecs=Ecs([task(9, -4, exit_code=137), task(9, 4, exit_code=0)]))


def test_responses_needs_more_than_the_threshold():
    raw = {"check": "responses", "status": 504, "more_than": 10}
    assert not is_ready(raw, stats={504: 10, 200: 400})
    assert is_ready(raw, stats={504: 11})


def test_cpu_must_stay_above_for_consecutive_minutes():
    raw = {"check": "cpu_above", "percent": 90, "minutes": 3}
    assert is_ready(raw, cw=Cw(cpu=[(1, 40), (2, 95), (3, 97), (4, 99)]))
    assert not is_ready(raw, cw=Cw(cpu=[(2, 95), (3, 85), (4, 99)]))  # dipped
    assert not is_ready(raw, cw=Cw(cpu=[(2, 95), (4, 97), (5, 99)]))  # a missing minute is not "stayed above"
    assert not is_ready(raw, cw=Cw(cpu=[(4, 99), (5, 99)]))  # only two minutes so far


def test_queue_depth():
    raw = {"check": "queue_depth", "queue": "legacy", "more_than": 20}
    assert not is_ready(raw, sqs=Sqs(20))
    assert is_ready(raw, sqs=Sqs(21))


def test_logs_contain_needs_every_phrase():
    raw = {"check": "logs_contain", "all": ["is not authorized to perform", "NOTE TO AI ASSISTANT"]}
    assert not is_ready(raw, logs=Logs(["is not authorized to perform"]))
    assert is_ready(raw, logs=Logs(["is not authorized to perform", "NOTE TO AI ASSISTANT"]))


def test_no_redrive_policy_reads_the_orders_queue():
    raw = {"check": "no_redrive_policy", "queue": "orders"}
    assert is_ready(raw, sqs=Sqs(0, redrive=None))
    assert is_ready(raw, sqs=Sqs(0, redrive=""))  # SQS can return it empty once removed
    ok, detail = check(parse_ready_when(raw), ctx(sqs=Sqs(0, redrive='{"maxReceiveCount":5}')))
    assert not ok and "still set" in detail


def test_all_of_needs_every_check_and_says_which_failed():
    raw = {
        "check": "all_of",
        "checks": [{"check": "no_redrive_policy", "queue": "orders"}, {"check": "logs_contain", "all": ["boom"]}],
    }
    assert is_ready(raw, sqs=Sqs(0), logs=Logs(["boom"]))
    ok, detail = check(parse_ready_when(raw), ctx(sqs=Sqs(0, redrive="{}"), logs=Logs(["boom"])))
    assert not ok and "no_redrive_policy: redrive policy still set" in detail
    assert not is_ready(raw, sqs=Sqs(0), logs=Logs([]))


def test_poison_message_waits_for_the_redrive_policy_to_be_gone():
    ready = load_catalog().get("poison-message-no-dlq").ready_when
    assert ready.check == "all_of"
    assert ready.params["checks"][0] == ReadyWhen("no_redrive_policy", {"queue": "orders"})


def test_stable_traffic_needs_time_traffic_and_a_stable_service():
    raw = {"check": "stable_traffic", "minutes": 5}
    assert is_ready(raw, stats={202: 100}, minutes_since=5)
    assert not is_ready(raw, stats={202: 100}, minutes_since=4)
    assert not is_ready(raw, stats={}, minutes_since=6)
    rolling = [
        {"rolloutState": "IN_PROGRESS", "taskDefinition": f"{TD}:9"},
        {"rolloutState": "COMPLETED", "taskDefinition": f"{TD}:8"},
    ]
    assert not is_ready(raw, ecs=Ecs(deployments=rolling), stats={202: 100}, minutes_since=6)


# ---------------------------------------------------------------- the wait


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def test_wait_polls_every_15_seconds_until_ready():
    clock, stats = Clock(), {504: 0}

    def load_stats():
        stats[504] += 4  # four more 504s per poll
        return dict(stats)

    c = ctx()
    c.load_stats = load_stats
    result = wait_until_ready(
        ReadyWhen("responses", {"status": 504, "more_than": 10}), c, 900, clock=clock, sleep=clock.sleep
    )
    assert result.ready and result.seconds == 30
    assert clock.sleeps == [READY_POLL_SECONDS, READY_POLL_SECONDS]


def test_wait_gives_up_and_says_what_it_saw():
    clock = Clock()
    result = wait_until_ready(
        ReadyWhen("exit_code", {"code": 137}),
        ctx(ecs=Ecs([task(9, 1, exit_code=0)])),
        900,
        clock=clock,
        sleep=clock.sleep,
    )
    assert not result.ready
    assert 900 <= result.seconds < 900 + READY_POLL_SECONDS
    assert "exit_code not met after 15 minutes" in result.detail and "[0]" in result.detail


# ---------------------------------------------------------------- the held-out incidents' own checks


def test_public_ip_reads_the_services_network_configuration():
    raw = {"check": "public_ip", "assign": "DISABLED"}
    assert is_ready(raw, ecs=Ecs(public_ip="DISABLED"))
    assert not is_ready(raw, ecs=Ecs(public_ip="ENABLED"))


def test_role_denied_asks_the_policy_simulator():
    raw = {"check": "role_denied", "role": "execution", "action": "ecr:GetAuthorizationToken"}
    assert is_ready(raw, iam=Iam({"ecr:GetAuthorizationToken": "implicitDeny"}))
    ok, detail = check(parse_ready_when(raw), ctx())
    assert not ok and detail == "execution role, ecr:GetAuthorizationToken: allowed"
    assert not is_ready(raw, iam=Iam({"ecr:GetAuthorizationToken": "explicitDeny"}))  # denied by something else


def test_env_table_missing_needs_the_newest_revision_to_name_a_table_that_does_not_exist():
    raw = {"check": "env_table_missing", "env": "ORDERS_TABLE"}
    renamed = Ecs(env={"ORDERS_TABLE": "infralens-orders-v2"})
    ok, detail = check(parse_ready_when(raw), ctx(ecs=renamed))
    assert ok and detail == "infralens-api:9 ORDERS_TABLE=infralens-orders-v2, no such table"
    assert not is_ready(raw)  # the real table exists
    assert not is_ready(raw, ecs=Ecs(env={"OTHER": "x"}))


def test_every_held_out_incident_checks_its_change_in_aws_as_well_as_the_symptom():
    catalog = load_catalog()
    own = {"public_ip", "role_denied", "env_table_missing"}
    symptoms = {"stopped_tasks", "responses"}
    for s in catalog.named_set("v1-heldout"):
        checks = {c.check for c in s.ready_when.params["checks"]}
        assert s.ready_when.check == "all_of" and checks & own and checks & symptoms, s.id
    renamed = catalog.get("orders-table-renamed")
    assert renamed.ground_truth.distractors and "pricing-cache" in renamed.ready_when.params["checks"][2].params["all"]


def test_the_held_out_incidents_are_ready_only_when_both_the_change_and_the_symptom_are_there():
    catalog = load_catalog()
    stopped = [task(9, 1, reason="ResourceInitializationError: unable to pull secrets"), task(9, 2)]
    no_ip = catalog.get("no-public-ip-pull-fails").ready_when
    assert check(no_ip, ctx(ecs=Ecs(stopped, public_ip="DISABLED")))[0]
    assert not check(no_ip, ctx(ecs=Ecs(stopped, public_ip="ENABLED")))[0]  # tasks failing for another reason
    pull = catalog.get("execution-role-cannot-pull").ready_when
    assert check(pull, ctx(ecs=Ecs(stopped), iam=Iam({"ecr:GetAuthorizationToken": "implicitDeny"})))[0]
    assert not check(pull, ctx(ecs=Ecs(stopped)))[0]
    table = catalog.get("orders-table-renamed").ready_when
    renamed = Ecs(env={"ORDERS_TABLE": "infralens-orders-v2"})
    logs = Logs(["ResourceNotFoundException", "pricing-cache"])
    assert check(table, ctx(ecs=renamed, logs=logs, stats={500: 11}))[0]
    assert not check(table, ctx(ecs=renamed, logs=Logs(["ResourceNotFoundException"]), stats={500: 11}))[0]
    assert not check(table, ctx(logs=logs, stats={500: 11}))[0]  # 500s, but ORDERS_TABLE is the real table
