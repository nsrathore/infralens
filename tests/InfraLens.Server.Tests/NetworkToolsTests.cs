using Amazon.EC2;
using Amazon.EC2.Model;
using Amazon.ECS;
using Amazon.ECS.Model;
using Amazon.ElasticLoadBalancingV2;
using Amazon.ElasticLoadBalancingV2.Model;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Microsoft.Extensions.Options;
using ModelContextProtocol;
using NSubstitute;
using Xunit;
using EcsLoadBalancer = Amazon.ECS.Model.LoadBalancer;
using ElbLoadBalancer = Amazon.ElasticLoadBalancingV2.Model.LoadBalancer;
using Task = System.Threading.Tasks.Task;

namespace InfraLens.Server.Tests;

public class NetworkToolsTests
{
    private const string AppSg = "sg-0app00000000000001";
    private const string AlbSg = "sg-0alb00000000000002";

    private readonly IAmazonECS _ecs = Substitute.For<IAmazonECS>();
    private readonly IAmazonElasticLoadBalancingV2 _elb = Substitute.For<IAmazonElasticLoadBalancingV2>();
    private readonly IAmazonEC2 _ec2 = Substitute.For<IAmazonEC2>();
    private readonly NetworkTools _tools;

    public NetworkToolsTests()
    {
        _tools = new NetworkTools(_ecs, _elb, _ec2, new ScopeGuard(Options.Create(new InfraLensOptions())));
        _elb.DescribeLoadBalancersAsync(Arg.Any<DescribeLoadBalancersRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeLoadBalancersResponse { LoadBalancers = [new ElbLoadBalancer { SecurityGroups = [AlbSg] }] });
        _ec2.DescribeSecurityGroupsAsync(Arg.Any<DescribeSecurityGroupsRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeSecurityGroupsResponse
            {
                SecurityGroups = [new SecurityGroup { GroupId = AppSg, GroupName = "infralens-sandbox-app" }],
            });
    }

    private static CancellationToken Ct => TestContext.Current.CancellationToken;

    private void ServiceReturns(params string[] securityGroups) =>
        _ecs.DescribeServicesAsync(Arg.Any<DescribeServicesRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeServicesResponse
            {
                Services =
                [
                    new Service
                    {
                        ServiceName = "infralens-api",
                        LoadBalancers = [new EcsLoadBalancer { ContainerName = "api", ContainerPort = 8080 }],
                        NetworkConfiguration = new NetworkConfiguration
                        {
                            AwsvpcConfiguration = new AwsVpcConfiguration { SecurityGroups = [.. securityGroups] },
                        },
                    },
                ],
            });

    private void RulesReturn(params SecurityGroupRule[] rules) =>
        _ec2.DescribeSecurityGroupRulesAsync(Arg.Any<DescribeSecurityGroupRulesRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeSecurityGroupRulesResponse { SecurityGroupRules = [.. rules] });

    [Fact]
    public async Task Maps_inbound_rules_and_marks_the_load_balancer_source()
    {
        ServiceReturns(AppSg);
        RulesReturn(
            new SecurityGroupRule
            {
                GroupId = AppSg,
                IsEgress = false,
                IpProtocol = "tcp",
                FromPort = 8080,
                ToPort = 8080,
                ReferencedGroupInfo = new ReferencedSecurityGroup { GroupId = AlbSg },
            },
            new SecurityGroupRule
            {
                GroupId = AppSg,
                IsEgress = false,
                IpProtocol = "tcp",
                FromPort = 443,
                ToPort = 443,
                CidrIpv4 = "10.0.0.0/16",
                Description = "vpc https",
            },
            new SecurityGroupRule { GroupId = AppSg, IsEgress = true, IpProtocol = "-1", FromPort = -1, ToPort = -1, CidrIpv4 = "0.0.0.0/0" });

        var result = await _tools.IngressRules(cancellationToken: Ct);

        Assert.Equal([8080], result.ContainerPorts);
        Assert.Equal([AlbSg], result.LoadBalancerSecurityGroups);
        var group = Assert.Single(result.ServiceSecurityGroups);
        Assert.Equal((AppSg, "infralens-sandbox-app"), (group.GroupId, group.Name));
        Assert.Equal(
            [
                new IngressRule("tcp", 8080, 8080, AlbSg, "security-group", true, null),
                new IngressRule("tcp", 443, 443, "10.0.0.0/16", "cidr", false, "vpc https"),
            ],
            group.Inbound); // the egress rule is left out
        await _ec2.Received(1).DescribeSecurityGroupRulesAsync(
            Arg.Is<DescribeSecurityGroupRulesRequest>(r => r.Filters.Single().Name == "group-id" && r.Filters.Single().Values.Single() == AppSg),
            Arg.Any<CancellationToken>());
    }

    [Fact]
    public async Task Security_group_with_no_inbound_rules_returns_an_empty_list()
    {
        // sg-blocks-alb: the rule from the ALB was removed and nothing else allows inbound traffic.
        ServiceReturns(AppSg);
        RulesReturn(new SecurityGroupRule { GroupId = AppSg, IsEgress = true, IpProtocol = "-1", CidrIpv4 = "0.0.0.0/0" });

        var result = await _tools.IngressRules(cancellationToken: Ct);

        Assert.Empty(Assert.Single(result.ServiceSecurityGroups).Inbound);
        Assert.Equal([AlbSg], result.LoadBalancerSecurityGroups);
    }

    [Fact]
    public async Task Service_without_security_groups_skips_the_ec2_calls()
    {
        ServiceReturns();

        var result = await _tools.IngressRules(cancellationToken: Ct);

        Assert.Empty(result.ServiceSecurityGroups);
        Assert.Empty(_ec2.ReceivedCalls());
    }

    [Fact]
    public async Task Out_of_scope_service_never_reaches_aws()
    {
        var ex = await Assert.ThrowsAsync<McpException>(() => _tools.IngressRules("payments-api", Ct));

        Assert.Contains("Allowed services: infralens-api", ex.Message);
        Assert.Empty(_ecs.ReceivedCalls());
        Assert.Empty(_elb.ReceivedCalls());
        Assert.Empty(_ec2.ReceivedCalls());
    }
}
