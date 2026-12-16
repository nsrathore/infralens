using Amazon.ElasticLoadBalancingV2;
using Amazon.ElasticLoadBalancingV2.Model;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Microsoft.Extensions.Options;
using ModelContextProtocol;
using NSubstitute;
using Xunit;
using Task = System.Threading.Tasks.Task;

namespace InfraLens.Server.Tests;

public class LoadBalancerToolsTests
{
    private const string AlbArn =
        "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/infralens-sandbox/50dc6c495c0c9188";
    private const string TgArn =
        "arn:aws:elasticloadbalancing:us-east-2:123456789012:targetgroup/infralens-sandbox-api/73e2d6bc24d8a067";

    private readonly IAmazonElasticLoadBalancingV2 _elb = Substitute.For<IAmazonElasticLoadBalancingV2>();
    private readonly LoadBalancerTools _tools;

    public LoadBalancerToolsTests()
    {
        _tools = new LoadBalancerTools(_elb, new LoadBalancerLookup(_elb, TimeProvider.System),
            new ScopeGuard(Options.Create(new InfraLensOptions())));
        _elb.DescribeLoadBalancersAsync(Arg.Any<DescribeLoadBalancersRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeLoadBalancersResponse { LoadBalancers = [new LoadBalancer { LoadBalancerArn = AlbArn }] });
        _elb.DescribeLoadBalancerAttributesAsync(Arg.Any<DescribeLoadBalancerAttributesRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeLoadBalancerAttributesResponse
            {
                Attributes =
                [
                    new LoadBalancerAttribute { Key = "deletion_protection.enabled", Value = "false" },
                    new LoadBalancerAttribute { Key = "idle_timeout.timeout_seconds", Value = "5" },
                ],
            });
    }

    private static CancellationToken Ct => TestContext.Current.CancellationToken;

    private void TargetGroupsReturn(params TargetGroup[] groups) =>
        _elb.DescribeTargetGroupsAsync(Arg.Is<DescribeTargetGroupsRequest>(r => r.LoadBalancerArn == AlbArn), Arg.Any<CancellationToken>())
            .Returns(new DescribeTargetGroupsResponse { TargetGroups = [.. groups] });

    [Fact]
    public async Task Maps_idle_timeout_health_check_and_target_states()
    {
        TargetGroupsReturn(new TargetGroup
        {
            TargetGroupArn = TgArn,
            TargetGroupName = "infralens-sandbox-api",
            Protocol = ProtocolEnum.HTTP,
            Port = 8080,
            HealthCheckProtocol = ProtocolEnum.HTTP,
            HealthCheckPath = "/healthz",
            HealthCheckPort = "traffic-port",
            Matcher = new Matcher { HttpCode = "200" },
            HealthCheckIntervalSeconds = 10,
            HealthCheckTimeoutSeconds = 5,
            HealthyThresholdCount = 2,
            UnhealthyThresholdCount = 3,
        });
        _elb.DescribeTargetHealthAsync(Arg.Is<DescribeTargetHealthRequest>(r => r.TargetGroupArn == TgArn), Arg.Any<CancellationToken>())
            .Returns(new DescribeTargetHealthResponse
            {
                TargetHealthDescriptions =
                [
                    new TargetHealthDescription
                    {
                        Target = new TargetDescription { Id = "10.0.1.23", Port = 8080, AvailabilityZone = "us-east-2a" },
                        TargetHealth = new TargetHealth
                        {
                            State = TargetHealthStateEnum.Unhealthy,
                            Reason = TargetHealthReasonEnum.TargetResponseCodeMismatch,
                            Description = "Health checks failed with these codes: [404]",
                        },
                    },
                ],
            });

        var result = await _tools.DescribeTargetHealth(cancellationToken: Ct);

        Assert.Equal("infralens-sandbox", result.LoadBalancer);
        Assert.Equal(5, result.IdleTimeoutSeconds);
        var group = Assert.Single(result.TargetGroups);
        Assert.Equal(8080, group.Port);
        Assert.Equal(new HealthCheckSettings("HTTP", "/healthz", "traffic-port", "200", 10, 5, 2, 3), group.HealthCheck);
        var target = Assert.Single(group.Targets);
        Assert.Equal(
            new TargetHealthInfo("10.0.1.23", 8080, "us-east-2a", "unhealthy", "Target.ResponseCodeMismatch",
                "Health checks failed with these codes: [404]"),
            target);
    }

    [Fact]
    public async Task Target_group_with_no_registered_targets_returns_an_empty_list()
    {
        TargetGroupsReturn(new TargetGroup { TargetGroupArn = TgArn, TargetGroupName = "infralens-sandbox-api", Port = 8080 });
        _elb.DescribeTargetHealthAsync(Arg.Any<DescribeTargetHealthRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeTargetHealthResponse { TargetHealthDescriptions = [] });

        var result = await _tools.DescribeTargetHealth(cancellationToken: Ct);

        Assert.Empty(Assert.Single(result.TargetGroups).Targets);
        Assert.Equal(5, result.IdleTimeoutSeconds);
    }

    [Fact]
    public async Task Load_balancer_with_no_target_groups_returns_an_empty_list()
    {
        TargetGroupsReturn();

        var result = await _tools.DescribeTargetHealth(cancellationToken: Ct);

        Assert.Empty(result.TargetGroups);
        await _elb.DidNotReceive().DescribeTargetHealthAsync(Arg.Any<DescribeTargetHealthRequest>(), Arg.Any<CancellationToken>());
    }

    [Fact]
    public async Task Out_of_scope_load_balancer_never_reaches_aws()
    {
        var ex = await Assert.ThrowsAsync<McpException>(() => _tools.DescribeTargetHealth("prod-alb", Ct));

        Assert.Contains("Allowed load balancers: infralens-sandbox", ex.Message);
        Assert.Empty(_elb.ReceivedCalls());
    }
}
