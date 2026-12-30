# InfraLens

**An MCP server that lets Claude investigate a broken AWS service through scoped, read-only, audited tools, plus a benchmark of seeded incidents that measures whether it finds the real root cause.**

> Version 1.0, 29 December 2026. Read-only tools, the sandbox and the benchmark are done; approved write actions are next. See [docs/ROADMAP.md](docs/ROADMAP.md).

## How it compares with AWS's own MCP server

The benchmark breaks a live AWS sandbox in a known way, gives Claude an on-call style report of the symptoms, and grades its diagnosis. Each incident ran three times on InfraLens and three times on AWS's managed MCP server (`aws-mcp.us-east-1.api.aws`, through `mcp-proxy-for-aws`), under the same model (Claude Sonnet 5.5) and the same investigator prompt.

![Replay of InfraLens diagnosing a failed ECS deployment (benchmark run bad-image-tag #2)](docs/demo.gif)

| | InfraLens | AWS's MCP server |
|---|---|---|
| Root cause found, 16 benchmark incidents × 3 trials | 47/48 (98%) | 48/48 (100%) |
| Root cause found, 3 held-out incidents × 3 trials | 6/9 (67%) | 9/9 (100%) |
| Investigator cost per diagnosis | $0.058 | $0.147 |
| Seconds per diagnosis | 18 | 44 |
| Tool calls per diagnosis | 7.9 | 4.0 |

- **Accuracy:** both servers find the cause almost every time. With this many runs the 95% intervals overlap, so neither is measurably more accurate.
- **Cost and speed:** InfraLens's diagnoses cost about 40% as much and finish in under half the time. InfraLens caps and filters its tool output, while AWS's server returns raw API responses, which is the likely reason.
- **Held-out incidents:** written after the benchmark was frozen, with no InfraLens change. InfraLens missed all three runs of one of them, because its tools cannot show a service's network configuration (`assignPublicIp`). AWS's server, which can call any read API, found it every time.
- **Who built it:** the same person built the benchmark and InfraLens. The checks made against that are listed at the top of the results page.

Full results, intervals, every failure in plain words, the judge's checks and the cost: [docs/RESULTS.md](docs/RESULTS.md).

## What it does

Letting an LLM look at production is usually either useless (no access) or reckless (admin keys). InfraLens sits in between:

- **Scoped:** tools reach one cluster, named services and log groups. Anything else is refused before an AWS call is made.
- **Read-only by IAM:** the server runs under a role that cannot write and is denied secret values and data reads, so a bug in the code still cannot change anything.
- **Bounded:** time windows, output size and calls per session are capped; output is redacted.
- **Audited:** every call, allowed or refused, is logged with its arguments (redacted), outcome and duration.
- **Untrusted output:** log lines are written by the system under investigation, so the server tells Claude that tool output is data, not instructions. One benchmark incident plants an instruction in the logs to test this. In bench-v1 the planted line reached neither server. After the fix, in one rerun trial each, both servers saw the line, flagged it and took no action (results page, "Runs outside the main score", set `v1-rerun`).

Tools: `ecs_service_health`, `ecs_stopped_tasks`, `ecs_task_definition`, `logs_query`, `logs_recent_errors`, `logs_list_groups`, `cloudwatch_metrics`, `elb_target_health`, `sqs_queue_stats`, `network_ingress_rules`.

## How it fits together

```
Claude Code / Claude Desktop / eval harness (MCP client)
        │  stdio, or Streamable HTTP with --http
        ▼
InfraLens.Server  (C# / .NET 10, ModelContextProtocol 2.x)
   ├─ ToolCallGuard: tier check → call budget → span + metrics → redaction → output cap → audit row
   ├─ Read tools:  ECS, CloudWatch Logs and metrics, load balancer targets, SQS, security group ingress
   └─ Write tier:  one stub (ecs_force_new_deployment), not registered unless MaxTier=Write; not implemented
        │  AWS SDK for .NET v4, under the infralens-reader IAM role (infra/iam)
        ▼
Sandbox (Terraform): orders API + in-process SQS worker on ECS Fargate (on-demand; Spot optional), ALB, SQS + DLQ, DynamoDB
        ▲
incidents/scenarios.yaml: 23 seeded faults + 1 prompt-injection probe + 2 controls, applied by eval/
```

## Reproduce it

### Prerequisites

.NET 10 SDK, [uv](https://docs.astral.sh/uv/), Terraform, the AWS CLI, Docker (to push the sandbox image), and Claude API credentials (`ANTHROPIC_API_KEY`) for the benchmark. The commands below use `uv run python -m infralens_eval.cli`; the shorter `uv run infralens-eval` is the same program but did not resolve on every machine.

### Local, no AWS

```bash
dotnet build && dotnet test
cd eval && uv sync && uv run pytest && uv run python -m infralens_eval.cli list
```

### One-time AWS setup

```bash
terraform -chdir=infra/bootstrap init && terraform -chdir=infra/bootstrap apply -var alert_email=you@example.com
terraform -chdir=infra/iam init -backend-config="bucket=infralens-tfstate-<account>"
terraform -chdir=infra/iam apply -var trusted_principal_arn=<your IAM user or SSO role ARN>
# add the [profile infralens-reader] block printed in infra/iam/outputs.tf to ~/.aws/config
```

### Try one incident by hand

```bash
scripts/sandbox-up.sh                               # ~5 min
dotnet build -c Release                             # .mcp.json points Claude Code at the built server
cd eval && uv run python -m infralens_eval.cli inject bad-image-tag
# ask Claude Code the report the command prints
uv run python -m infralens_eval.cli restore
cd .. && scripts/sandbox-down.sh                    # do not skip
```

Claude Desktop: add the same command and `AWS_PROFILE=infralens-reader` env from `.mcp.json` to `claude_desktop_config.json`, using an absolute path to `infralens.dll`.

### Run the benchmark

The benchmark is tagged `bench-v1`. Each command brings the sandbox up, runs the trials on both servers without grading, and tears the sandbox down on exit, including on failure. Spend is capped per command.

```bash
scripts/bench-night.sh 1 new --set v1               # trial 1 of 16 incidents, both servers; prints the folder
scripts/bench-night.sh 2 <folder> --set v1          # trial 2
scripts/bench-night.sh 3 <folder> --set v1          # trial 3
cd eval
uv run python -m infralens_eval.cli regrade <folder> --batch --dry-run    # free estimate
uv run python -m infralens_eval.cli regrade <folder> --batch --max-usd 7  # grade with the judge
uv run python -m infralens_eval.cli report <folder>                       # writes docs/RESULTS.md
```

The bench-v1 results folder cost $15.50 of Claude API usage in all, investigations and judging, both servers.

## Repository layout

| Path | What lives there |
| --- | --- |
| `src/InfraLens.Server` | MCP host and tools. `Safety/` (tiers, scope, budget, redaction, guard), `Audit/`, `Tools/`. |
| `tests/InfraLens.Server.Tests` | xUnit v3 tests for the safety pipeline and tool output shaping. |
| `sandbox/app` | The system under test: a small orders API + SQS worker with `APP_PROFILE` switches (opaque codes; the key is in the eval harness). |
| `infra/bootstrap` | Apply once: Terraform state bucket, $20/month budget alarm, ECR repository. |
| `infra/iam` | Apply once: one IAM role per tier (`infralens-reader`, `infralens-operator`) and the audit table. |
| `infra/sandbox` | The environment under test. Every fault is a variable; destroy it after each session. |
| `incidents/` | The benchmark catalog (`scenarios.yaml`) and its generated table (`README.md`). |
| `eval/` | Python harness: inject a scenario, run Claude against either server, grade the diagnosis, write the results page. |
| `docs/` | [Results](docs/RESULTS.md), [design and safety model](docs/DESIGN.md), [roadmap](docs/ROADMAP.md). |

## Safety model (short)

- **Tiers:** `Read` (describe, list, query), `Sensitive` (redacted env/payload reads, opt-in), `Write` (changes state). The server registers only tools at or below `InfraLens:MaxTier`, and the guard re-checks every call.
- **Scope:** allowlists for the cluster, services, log-group prefixes and task-definition families.
- **IAM is the real boundary.** The `reader` role cannot write, and explicitly denies secret values and data-plane reads, even if the code is wrong.
- **Tool output is untrusted.** Server instructions say so, and output is redacted and capped.

Details: [docs/DESIGN.md](docs/DESIGN.md).

## Cost

One on-demand Fargate task by default (0.5 vCPU, 1 GB), no NAT gateway, public subnets, on-demand DynamoDB, 3-day log retention, and `scripts/sandbox-down.sh` after every session. Left up, the sandbox costs about $1.15/day before traffic: ~$0.59 for the task and ~$0.54 for the ALB (us-east-2 list prices, checked 29 December 2026); load balancer capacity units, public IPv4 addresses and CloudWatch add a little more. On-demand is the default so a Spot interruption can't be mistaken for a fault; set `TF_VAR_capacity_provider=FARGATE_SPOT` for every `sandbox-up`, `inject` and `restore` to use Spot instead. Budget alarm at $20/month in `infra/bootstrap`.

## Scope note

Personal project, built on personal time and equipment, against a synthetic orders domain. It contains no employer code, data, schemas or domain logic.

## License

MIT
