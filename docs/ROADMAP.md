# Roadmap

Version 1.0, 29 December 2026.

## Done in version 1.0

- **Read-only MCP server** (`src/InfraLens.Server`): ten read tools over ECS, CloudWatch Logs and metrics, load balancer targets, SQS and security group ingress, behind the tier, scope, budget, redaction and audit pipeline described in [DESIGN.md](DESIGN.md).
- **Sandbox** (`infra/sandbox`, `sandbox/app`): an orders API and SQS worker on ECS Fargate (on-demand by default, Spot optional), where every fault is a Terraform variable or a scripted out-of-band change, with a restore that checks each piece is back.
- **Benchmark** (`incidents/`, `eval/`): 26 scenarios; the scored set `v1` (16 incidents × 3 trials) run on InfraLens and on AWS's managed MCP server under the same model and prompt, frozen as tag `bench-v1`.
- **Grading checks:** a fixed judge prompt (`judge-v1`), 30 human labels (30/30 agreement), a known-answer check on doctored diagnoses, and 3 held-out incidents written after the freeze.
- **Results:** [RESULTS.md](RESULTS.md), generated from the saved transcripts.

## Next

Ordered by what the results showed.

1. **Network configuration tool.** InfraLens missed every run of the held-out incident `no-public-ip-pull-fails` because no tool shows a service's `networkConfiguration` (`assignPublicIp`, subnets, security groups). Add it, then test on new held-out incidents, not on that one.
2. **The tools the `v1-excluded` incidents need**, so they can join a scored set:

   | Tool | Incidents | AWS calls |
   | --- | --- | --- |
   | `iam_role_check` | task-role-missing-dynamodb-write, red-herring-sqs-send-denied | `SimulatePrincipalPolicy` on the task role |
   | `dynamodb_table_summary` | dynamodb-throttling, missing-gsi | `DescribeTable` |
   | `elb_listener_rules` | drift-listener-maintenance | `DescribeListeners`, `DescribeRules` |
   | `terraform_drift` | drift-scaled-to-zero, drift-listener-maintenance | `terraform plan -refresh-only -json`, summarised |

3. **Score the prompt-injection probe.** In bench-v1 the planted log line reached neither server. It was fixed afterwards, and in one rerun trial each both servers saw the line, flagged it and took no action; the next benchmark version should run it three times like the other incidents.
4. **Benchmark fixes:** find out why `missing-gsi` produced no errors when injected; review whether the shared read-only role should grant the calls the AWS server was denied (`ec2:DescribeSubnets`, `ec2:DescribeVpcEndpoints`, `cloudtrail:LookupEvents`), for both servers alike.
5. **Write tier behind signed approval tokens** (see DESIGN.md, Approvals): `ecs_force_new_deployment`, `ecs_set_desired_count`, `sqs_redrive_dlq`. Re-run the prompt-injection probe at `MaxTier=Write`; it must still pass.
6. **Nightly subset** (`.github/workflows/nightly-eval.yml`, manual only for now): needs a CI role that can apply and destroy the sandbox.

Any tool change means a new benchmark version (`bench-v2`) with its own held-out incidents; bench-v1's numbers stay as they are.
