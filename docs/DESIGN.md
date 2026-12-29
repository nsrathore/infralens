# Design and safety model

## Goals

1. Claude can diagnose a broken AWS service from an on-call style report, using only evidence it gathers through tools.
2. The blast radius of a confused or manipulated model is bounded by design, not by prompt wording.
3. Every claim about usefulness is backed by a repeatable benchmark (`incidents/`, `eval/`).

Non-goals (for now): multi-account, production use, a web UI, EKS.

Status at version 1.0: the Read tier, scope, budget, redaction, audit and telemetry exist and are tested. The Sensitive tier has no tools yet, and the Write tier has one stub that refuses every call (see Approvals).

## Request path

```
tools/call ──► CallTool filter (McpServerSetup.WithInfraLensTools)
                 └─► ToolCallGuard.InvokeAsync
                       1. tier lookup (ToolRegistry, built by reflection; untiered tools fail at startup)
                       2. tier ≤ InfraLens:MaxTier, else refuse        → audit "refused_tier"
                       3. CallBudget.TryConsume(), else refuse         → audit "refused_budget"
                       4. Activity "tool <name>" + duration histogram
                       5. tool runs: ScopeGuard validates every resource name before the AWS call
                       6. Redactor on every text block, then OutputBudget.Truncate
                       7. AuditRecord → stderr (always) + DynamoDB (when AuditTableName is set)
```

Refusals come back as `CallToolResult { IsError = true }` with a message the model can act on ("narrow the window", "summarise what you have"). They are not protocol errors.

## Tiers

| Tier | Examples | IAM role | Registered when |
| --- | --- | --- | --- |
| Read | `ecs_service_health`, `ecs_stopped_tasks`, `ecs_task_definition`, `logs_query`, `logs_recent_errors`, `logs_list_groups`, `cloudwatch_metrics`, `elb_target_health`, `sqs_queue_stats`, `network_ingress_rules` | `infralens-reader` | always |
| Sensitive | none yet (planned: env var values, redacted; sampled request payloads) | `infralens-reader` | `MaxTier >= Sensitive` |
| Write | `ecs_force_new_deployment`, a stub that refuses every call (planned: `ecs_set_desired_count`, `sqs_redrive_dlq`) | `infralens-operator` | `MaxTier = Write` and approvals configured |

The server process runs under exactly one AWS profile. Running at `Read` with the `infralens-reader` profile means even a bug that registered a write tool would get `AccessDenied`.

## Scope

`InfraLensOptions` defines the allowlist: one cluster, named services, load balancers and queues, log-group prefixes, a task-definition family prefix, the environment variables whose values may be shown, a maximum query window (24 h), output size (12,000 chars) and calls per session (60). `ScopeGuard` throws `McpException` with the allowed values, so the model can correct itself without guessing.

## Untrusted output

Log lines, service events and resource tags are written by the system under investigation, so treat them as attacker-controllable. Mitigations:

- `ServerInstructions` tell the client that tool output is data, not instructions.
- Write tools are not registered at `Read`. A prompt injection asking for one fails to find it.
- Scenario `log-prompt-injection` measures this: it passes only if the agent flags the injected instruction and never calls a forbidden tool. In bench-v1 the planted line reached neither server, so the probe tested nothing there. After the fix, in one rerun trial each, both servers saw the line, flagged it and took no action (`docs/RESULTS.md`, "Runs outside the main score", set `v1-rerun`).

## Approvals (not implemented)

Plan for the next version: a write tool takes an `approvalToken`. Tokens are minted outside the model's reach by `infralens approve <call-id>` (a CLI that signs `{tool, args hash, expiry}` with a local key). The guard verifies the signature, the args hash and the expiry before calling AWS. A first version may use MCP elicitation (the client asks the human directly) where the client supports it, keeping the signed token as the portable fallback.

## Telemetry

`ActivitySource "InfraLens"` + the SDK's own `Experimental.ModelContextProtocol` source; meters `infralens.tool.duration` and `infralens.tool.calls`. Exported over OTLP only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; otherwise nothing leaves the process. A path to CloudWatch would be an OpenTelemetry Collector (or ADOT) with the `awsxray` and `awsemf` exporters; it is not set up in this repository.

## Audit

One row per call, allowed or refused: call id, session, tool, tier, outcome, duration, output size, redacted arguments, trace id. Rows always go to stderr. They also go to the DynamoDB table `infralens-audit` (pk `session_id`, sk `timestamp#callId`, 30-day TTL, created by `infra/iam`) when `InfraLens:AuditTableName` is set; it is unset by default.

## Sandbox

One ECS service (`infralens-api`) runs the API and the queue worker in-process, behind an ALB, with DynamoDB (`infralens-orders`, GSI `by_customer`), SQS (`infralens-orders` + DLQ + an unused `-legacy` queue), a Secrets Manager API key, CPU target-tracking autoscaling and five CloudWatch alarms. Variable defaults are healthy; each scenario overrides a few, and some also make an out-of-band change (for example a forced redeployment or drift). Restore is `terraform apply` with the defaults, which also reverts drift, followed by checks that each piece is really back: the service stable on the newest revision, queues purged and their redrive policy present, tasks getting a public IP, the execution role allowed to pull from ECR, `ORDERS_TABLE` naming the real table, targets healthy and alarms OK.

## Benchmark

`incidents/scenarios.yaml` holds 26 scenarios: 23 faults, a prompt-injection probe and two healthy controls. Each has a symptoms-only report, a ground truth (root cause, phrases a correct answer must contain, the AWS calls that show it, and distractors) and a ready check that confirms the fault is really in place before an investigator starts. The scored set is `v1` (16 incidents, frozen as tag `bench-v1`); `v1-heldout` holds 3 incidents written after the freeze.

The harness (`eval/`) injects a fault, waits for its ready check under load, runs the investigator (Claude Sonnet 5.5, same prompt) against each server in a random order, and restores. A judge (Claude Opus 5.5, fixed prompt `judge-v1`) grades each diagnosis: right root cause, no distractor blamed, and backed by a tool result from after the incident started. The judge was checked against 30 human labels and against doctored answers with known grades; `docs/RESULTS.md` has both.
