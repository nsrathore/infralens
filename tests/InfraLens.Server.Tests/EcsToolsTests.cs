using System.Net;
using System.Text.Json;
using Amazon.ApplicationAutoScaling;
using Amazon.ApplicationAutoScaling.Model;
using Amazon.ECS;
using Amazon.ECS.Model;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Amazon.Runtime;
using Microsoft.Extensions.Options;
using ModelContextProtocol;
using NSubstitute;
using Xunit;
using Task = System.Threading.Tasks.Task;

namespace InfraLens.Server.Tests;

public class EcsToolsTests
{
    private readonly IAmazonECS _ecs = Substitute.For<IAmazonECS>();
    private readonly IAmazonApplicationAutoScaling _autoscaling = Substitute.For<IAmazonApplicationAutoScaling>();
    private readonly EcsTools _tools;

    public EcsToolsTests()
    {
        _tools = new EcsTools(_ecs, _autoscaling, new ScopeGuard(Options.Create(new InfraLensOptions())));
        _autoscaling.DescribeScalableTargetsAsync(Arg.Any<DescribeScalableTargetsRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeScalableTargetsResponse { ScalableTargets = [] });
    }

    private void ServiceReturns(Service service) =>
        _ecs.DescribeServicesAsync(Arg.Any<DescribeServicesRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeServicesResponse { Services = [service] });

    private void TaskDefinitionReturns(params Amazon.ECS.Model.KeyValuePair[] environment) =>
        _ecs.DescribeTaskDefinitionAsync(Arg.Any<DescribeTaskDefinitionRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeTaskDefinitionResponse
            {
                TaskDefinition = new TaskDefinition
                {
                    Family = "infralens-api",
                    Revision = 12,
                    ContainerDefinitions = [new ContainerDefinition { Name = "api", Environment = [.. environment] }],
                },
            });

    private static Amazon.ECS.Model.KeyValuePair Env(string name, string value) => new() { Name = name, Value = value };

    [Fact]
    public async Task Service_health_includes_grace_period_and_autoscaling_limits()
    {
        ServiceReturns(new Service { ServiceName = "infralens-api", HealthCheckGracePeriodSeconds = 0 });
        _autoscaling.DescribeScalableTargetsAsync(
                Arg.Is<DescribeScalableTargetsRequest>(r =>
                    r.ServiceNamespace == ServiceNamespace.Ecs &&
                    r.ResourceIds.Single() == "service/infralens-sandbox/infralens-api" &&
                    r.ScalableDimension == ScalableDimension.EcsServiceDesiredCount),
                Arg.Any<CancellationToken>())
            .Returns(new DescribeScalableTargetsResponse
            {
                ScalableTargets = [new ScalableTarget { MinCapacity = 1, MaxCapacity = 1 }],
            });

        var health = await _tools.DescribeService("infralens-api", cancellationToken: TestContext.Current.CancellationToken);

        Assert.Equal(0, health.HealthCheckGracePeriodSeconds);
        Assert.Equal(new AutoscalingInfo(1, 1, null), health.Autoscaling);
    }

    [Fact]
    public async Task Service_health_says_when_autoscaling_is_not_configured()
    {
        ServiceReturns(new Service { ServiceName = "infralens-api" });

        var health = await _tools.DescribeService("infralens-api", cancellationToken: TestContext.Current.CancellationToken);

        Assert.Null(health.Autoscaling.MaxCapacity);
        Assert.Contains("not configured", health.Autoscaling.Note);
    }

    [Fact]
    public async Task Service_health_still_answers_when_autoscaling_is_denied()
    {
        ServiceReturns(new Service { ServiceName = "infralens-api", RunningCount = 2 });
        _autoscaling.DescribeScalableTargetsAsync(Arg.Any<DescribeScalableTargetsRequest>(), Arg.Any<CancellationToken>())
            .Returns<DescribeScalableTargetsResponse>(_ => throw new AmazonServiceException("denied")
            {
                ErrorCode = "AccessDeniedException",
                StatusCode = HttpStatusCode.Forbidden,
            });

        var health = await _tools.DescribeService("infralens-api", cancellationToken: TestContext.Current.CancellationToken);

        Assert.Equal(2, health.Running);
        Assert.Equal("Could not read autoscaling: AWS AccessDeniedException.", health.Autoscaling.Note);
    }

    [Fact]
    public async Task Task_definition_shows_values_only_for_approved_settings()
    {
        TaskDefinitionReturns(
            Env("PORT", "8081"),
            Env("QUEUE_URL", "https://sqs.us-east-2.amazonaws.com/123456789012/infralens-orders-legacy"),
            Env("WORK_SECONDS", "2"));

        var td = await _tools.DescribeTaskDefinition("infralens-api:12", TestContext.Current.CancellationToken);

        var values = Assert.Single(td.Containers).SafeEnvValues;
        Assert.Equal("8081", values["PORT"]);
        Assert.EndsWith("/infralens-orders-legacy", values["QUEUE_URL"]);
        Assert.Equal("2", values["WORK_SECONDS"]);
    }

    [Theory]
    [InlineData("DB_HOST")]         // ordinary unlisted setting
    [InlineData("port")]            // allowlist is case-sensitive
    [InlineData("PORT_OVERRIDE")]   // prefix of a listed name is not the name
    [InlineData("QUEUE_URL ")]      // nor is a near miss
    public async Task Variable_outside_the_list_never_shows_its_value(string name)
    {
        const string value = "do-not-leak-7f3a9c";
        TaskDefinitionReturns(Env("PORT", "8080"), Env(name, value));

        var td = await _tools.DescribeTaskDefinition("infralens-api:12", TestContext.Current.CancellationToken);

        var container = Assert.Single(td.Containers);
        Assert.Contains(name, container.EnvVarNames);
        Assert.False(container.SafeEnvValues.ContainsKey(name));
        // What the model receives: the whole serialized result carries the name but never the value.
        var json = JsonSerializer.Serialize(td, McpJsonUtilities.DefaultOptions);
        Assert.DoesNotContain(value, json);
        Assert.Contains("8080", json);
    }

    [Fact]
    public async Task Describe_service_maps_counts_deployments_and_events()
    {
        _ecs.DescribeServicesAsync(Arg.Any<DescribeServicesRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeServicesResponse
            {
                Services =
                [
                    new Service
                    {
                        ServiceName = "infralens-api",
                        Status = "ACTIVE",
                        DesiredCount = 2,
                        RunningCount = 0,
                        PendingCount = 2,
                        TaskDefinition = "arn:aws:ecs:us-east-2:1:task-definition/infralens-api:8",
                        Deployments =
                        [
                            new Deployment
                            {
                                Id = "ecs-svc/1", Status = "PRIMARY", RolloutState = DeploymentRolloutState.IN_PROGRESS,
                                TaskDefinition = "arn:aws:ecs:us-east-2:1:task-definition/infralens-api:8",
                                DesiredCount = 2, RunningCount = 0, FailedTasks = 5,
                            },
                        ],
                        Events = [new ServiceEvent { Message = "(service infralens-api) has started 2 tasks" }],
                    },
                ],
            });

        var health = await _tools.DescribeService("infralens-api", cancellationToken: TestContext.Current.CancellationToken);

        Assert.Equal(0, health.Running);
        Assert.Equal("infralens-api:8", health.TaskDefinition);
        var deployment = Assert.Single(health.Deployments);
        Assert.Equal("IN_PROGRESS", deployment.RolloutState);
        Assert.Equal(5, deployment.FailedTasks);
        Assert.Single(health.RecentEvents);
    }

    [Fact]
    public async Task Out_of_scope_service_never_reaches_aws()
    {
        await Assert.ThrowsAsync<McpException>(() => _tools.DescribeService("payments", cancellationToken: TestContext.Current.CancellationToken));
        await _ecs.DidNotReceiveWithAnyArgs().DescribeServicesAsync(default!, TestContext.Current.CancellationToken);
    }

    [Fact]
    public async Task No_stopped_tasks_returns_empty()
    {
        _ecs.ListTasksAsync(Arg.Any<ListTasksRequest>(), Arg.Any<CancellationToken>())
            .Returns(new ListTasksResponse { TaskArns = [] });

        Assert.Empty(await _tools.ListStoppedTasks("infralens-api", cancellationToken: TestContext.Current.CancellationToken));
    }

    [Fact]
    public async Task Task_definition_returns_secret_names_with_their_arns_and_they_survive_redaction()
    {
        const string oldArn = "arn:aws:secretsmanager:us-east-2:123456789012:secret:infralens/api-key-old";
        _ecs.DescribeTaskDefinitionAsync(Arg.Any<DescribeTaskDefinitionRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeTaskDefinitionResponse
            {
                TaskDefinition = new TaskDefinition
                {
                    Family = "infralens-api",
                    Revision = 9,
                    ContainerDefinitions =
                    [
                        new ContainerDefinition
                        {
                            Name = "api",
                            Secrets =
                            [
                                new Secret { Name = "DB_PASSWORD", ValueFrom = "arn:aws:ssm:us-east-2:123456789012:parameter/infralens/db" },
                                new Secret { Name = "API_KEY", ValueFrom = oldArn },
                            ],
                        },
                    ],
                },
            });

        var td = await _tools.DescribeTaskDefinition("infralens-api:9", TestContext.Current.CancellationToken);

        var refs = Assert.Single(td.Containers).SecretRefs;
        Assert.Equal(["API_KEY", "DB_PASSWORD"], refs.Select(r => r.Name));
        Assert.Equal(oldArn, refs[0].ValueFrom);

        // What the model actually receives: the tool result serialized by the MCP SDK, then redacted by the guard.
        var json = JsonSerializer.Serialize(td, McpJsonUtilities.DefaultOptions);
        var redacted = Redactor.Redact(json);
        Assert.Equal(json, redacted);
        Assert.Contains("\"secretRefs\"", redacted);
        Assert.Contains(oldArn, redacted);
    }
}
