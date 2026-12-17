import pytest

from infralens_eval import agent
from infralens_eval.agent import ServerIdentityError, check_reader_identity, server_env

ADMIN = {"AWS_PROFILE": "admin", "AWS_ACCESS_KEY_ID": "AKIA...", "AWS_SECRET_ACCESS_KEY": "s", "AWS_SESSION_TOKEN": "t"}


def test_server_gets_reader_profile_and_no_static_keys():
    env = server_env({**ADMIN, "PATH": "/bin"})
    assert env["AWS_PROFILE"] == "infralens-reader"
    assert not {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"} & env.keys()
    assert env["PATH"] == "/bin"


def test_server_profile_can_be_overridden_or_disabled():
    assert server_env({**ADMIN, "INFRALENS_SERVER_PROFILE": "other-reader"})["AWS_PROFILE"] == "other-reader"
    kept = server_env({**ADMIN, "INFRALENS_SERVER_PROFILE": ""})
    assert kept["AWS_PROFILE"] == "admin" and kept["AWS_ACCESS_KEY_ID"] == "AKIA..."


class _FakeSession:
    arn = ""
    calls: list[dict] = []

    def __init__(self, **kwargs):
        _FakeSession.calls.append(kwargs)

    def client(self, _name):
        arn = self.arn

        class _Sts:
            def get_caller_identity(self):
                if isinstance(arn, Exception):
                    raise arn
                return {"Arn": arn}

        return _Sts()


@pytest.fixture
def sts(monkeypatch):
    _FakeSession.calls = []
    monkeypatch.setattr(agent.boto3, "Session", _FakeSession)
    return _FakeSession


def test_reader_role_passes(sts):
    sts.arn = "arn:aws:sts::123456789012:assumed-role/infralens-reader/botocore-session-1"
    assert check_reader_identity({"AWS_PROFILE": "infralens-reader"}) == sts.arn
    assert sts.calls[0]["profile_name"] == "infralens-reader"


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:iam::123456789012:user/infralens-cli",  # the admin user
        "arn:aws:sts::123456789012:assumed-role/infralens-operator/s",  # another role
        "arn:aws:sts::123456789012:assumed-role/infralens-reader-admin/s",  # prefix lookalike
    ],
)
def test_anything_else_stops_the_run(sts, arn):
    sts.arn = arn
    with pytest.raises(ServerIdentityError, match="not the infralens-reader role"):
        check_reader_identity({"AWS_PROFILE": "infralens-reader"})


def test_unreachable_identity_stops_the_run(sts):
    sts.arn = RuntimeError("The config profile (infralens-reader) could not be found")
    with pytest.raises(ServerIdentityError, match="Could not check"):
        check_reader_identity({"AWS_PROFILE": "infralens-reader"})


@pytest.mark.parametrize("profile", [None, ""])  # also when the caller's credentials are kept (CI)
def test_server_never_gets_the_harness_anthropic_credentials(profile):
    environ = {**ADMIN, "ANTHROPIC_API_KEY": "sk-ant-x", "ANTHROPIC_AUTH_TOKEN": "tok", "PATH": "/bin"}
    if profile is not None:
        environ["INFRALENS_SERVER_PROFILE"] = profile
    env = server_env(environ)
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} & env.keys()
    assert environ["ANTHROPIC_API_KEY"] == "sk-ant-x"  # the harness's own environment is untouched


# ---------------------------------------------------------------- 2.9: two servers, one role


def test_both_servers_have_a_command_and_aws_is_pinned_without_read_only():
    from infralens_eval.agent import AWS_PROXY_VERSION, SERVERS, server_command

    assert SERVERS == ("infralens", "aws")
    aws = server_command("aws", "us-east-2")
    assert f"mcp-proxy-for-aws=={AWS_PROXY_VERSION} " in aws and "--metadata AWS_REGION=us-east-2" in aws
    assert "--read-only" not in aws  # it would hide run_script; the role blocks writes
    assert server_command("infralens").startswith("dotnet ")
    with pytest.raises(ValueError):
        server_command("other")


AWS_DENIAL = (
    '{"status": "success", "stderr": "Error calling function call_boto3 ...: An error occurred (AccessDenied) when '
    "calling the ListBuckets operation: User: arn:aws:sts::904560150148:assumed-role/infralens-reader/"
    'mcp-proxy-for-aws-1797479992 is not authorized to perform: s3:ListAllMyBuckets because no identity-based policy", '
    '"api_calls": [{"error": "AccessDenied: ... assumed-role/infralens-reader/mcp-proxy-for-aws-1797479992 is not '
    'authorized to perform: s3:ListAllMyBuckets because no identity-based policy allows the action"}]}'
)
INFRALENS_DENIAL = (
    "AWS AccessDeniedException (400): User: arn:aws:sts::904560150148:assumed-role/infralens-reader/botocore-session-1 "
    "is not authorized to perform: autoscaling:DescribePolicies on resource: *"
)
APP_LOG = (
    '{"Exception":"Amazon.DynamoDBv2.AmazonDynamoDBException: User: arn:aws:sts::904560150148:assumed-role/'
    'infralens-sandbox-task/dd9d is not authorized to perform: dynamodb:PutItem on resource: table/infralens-orders"}'
)


@pytest.mark.parametrize(
    ("text", "actions"),
    [
        (AWS_DENIAL, ["s3:ListAllMyBuckets"]),  # repeated three times in one result: logged once
        (INFRALENS_DENIAL, ["autoscaling:DescribePolicies"]),
        ("Could not read autoscaling: AWS AccessDeniedException.", ["unknown (AccessDeniedException)"]),
        (APP_LOG, []),  # the app's own task role in the logs (log-prompt-injection): not the server's role
        ('{"clusterArns": []}', []),
    ],
)
def test_access_denied_is_logged_for_the_servers_role_only(text, actions):
    from infralens_eval.agent import denied_actions

    assert denied_actions(text) == actions
