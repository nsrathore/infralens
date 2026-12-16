using System.Text.Json;
using Amazon.ECS;
using Amazon.ECS.Model;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Microsoft.Extensions.Options;
using ModelContextProtocol;
using NSubstitute;
using Xunit;
using Task = System.Threading.Tasks.Task;

namespace InfraLens.Server.Tests;

public class EcsToolsTests
{
    private readonly IAmazonECS _ecs = Substitute.For<IAmazonECS>();
    private readonly EcsTools _tools;

    public EcsToolsTests() => _tools = new EcsTools(_ecs, new ScopeGuard(Options.Create(new InfraLensOptions())));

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
