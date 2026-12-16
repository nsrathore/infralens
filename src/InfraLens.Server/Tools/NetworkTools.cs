using System.ComponentModel;
using Amazon.EC2;
using Amazon.EC2.Model;
using Amazon.ECS;
using Amazon.ECS.Model;
using Amazon.ElasticLoadBalancingV2;
using Amazon.ElasticLoadBalancingV2.Model;
using InfraLens.Server.Safety;
using ModelContextProtocol;
using ModelContextProtocol.Server;
using Ec2Filter = Amazon.EC2.Model.Filter;

namespace InfraLens.Server.Tools;

/// <summary>One inbound rule. Source is a CIDR, a security group id or a prefix list id, as SourceType says.</summary>
public sealed record IngressRule(
    string Protocol, int? FromPort, int? ToPort, string? Source, string SourceType, bool FromLoadBalancer, string? Description);

public sealed record SecurityGroupIngress(string GroupId, string? Name, IReadOnlyList<IngressRule> Inbound);

public sealed record NetworkIngressResult(
    string Service, IReadOnlyList<int> ContainerPorts, IReadOnlyList<string> LoadBalancerSecurityGroups,
    IReadOnlyList<SecurityGroupIngress> ServiceSecurityGroups);

[McpServerToolType]
public sealed class NetworkTools(IAmazonECS ecs, IAmazonElasticLoadBalancingV2 elb, IAmazonEC2 ec2, ScopeGuard scope)
{
    [McpServerTool(Name = "network_ingress_rules", Title = "Security group inbound rules",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("""
        Inbound rules of the ECS service's security groups, the load balancer's security group ids, and the container
        ports the load balancer sends traffic to. Rules from the load balancer's security group are marked fromLoadBalancer.
        Use when health checks time out (Target.Timeout in elb_target_health) or requests never reach the tasks:
        the service needs an inbound rule from the load balancer's security group (or a CIDR covering it) on the
        container port. No such rule means the security group is blocking the load balancer.
        """)]
    public async Task<NetworkIngressResult> IngressRules(
        [Description("Service name, e.g. infralens-api. Default: the sandbox service.")] string? service = null,
        CancellationToken cancellationToken = default)
    {
        var name = service is null ? scope.Services[0] : scope.Service(service);

        var lbGroupsTask = LoadBalancerSecurityGroupsAsync(cancellationToken);
        var services = await ecs.DescribeServicesAsync(
            new DescribeServicesRequest { Cluster = scope.Cluster, Services = [name] }, cancellationToken);
        var svc = (services.Services ?? []).FirstOrDefault()
            ?? throw new McpException($"Service '{name}' not found in cluster '{scope.Cluster}'.");

        var groupIds = svc.NetworkConfiguration?.AwsvpcConfiguration?.SecurityGroups ?? [];
        var containerPorts = (svc.LoadBalancers ?? []).Select(l => l.ContainerPort).OfType<int>().Distinct().Order().ToList();
        var lbGroups = await lbGroupsTask;
        if (groupIds.Count == 0)
        {
            return new NetworkIngressResult(name, containerPorts, lbGroups, []);
        }

        var groupsTask = ec2.DescribeSecurityGroupsAsync(
            new DescribeSecurityGroupsRequest { GroupIds = groupIds }, cancellationToken);
        var rules = new List<SecurityGroupRule>();
        string? next = null;
        do
        {
            var page = await ec2.DescribeSecurityGroupRulesAsync(new DescribeSecurityGroupRulesRequest
            {
                Filters = [new Ec2Filter { Name = "group-id", Values = groupIds }],
                NextToken = next,
            }, cancellationToken);
            rules.AddRange(page.SecurityGroupRules ?? []);
            next = page.NextToken;
        }
        while (!string.IsNullOrEmpty(next));

        var names = ((await groupsTask).SecurityGroups ?? []).ToDictionary(g => g.GroupId, g => g.GroupName, StringComparer.Ordinal);
        var lbSet = lbGroups.ToHashSet(StringComparer.Ordinal);
        var groups = groupIds.Select(id => new SecurityGroupIngress(
            id,
            names.GetValueOrDefault(id),
            [.. rules.Where(r => r.GroupId == id && r.IsEgress != true).Select(r => ToIngress(r, lbSet))])).ToList();

        return new NetworkIngressResult(name, containerPorts, lbGroups, groups);
    }

    private async Task<IReadOnlyList<string>> LoadBalancerSecurityGroupsAsync(CancellationToken cancellationToken)
    {
        try
        {
            var response = await elb.DescribeLoadBalancersAsync(
                new DescribeLoadBalancersRequest { Names = [.. scope.LoadBalancers] }, cancellationToken);
            return [.. (response.LoadBalancers ?? []).SelectMany(l => l.SecurityGroups ?? []).Distinct()];
        }
        catch (LoadBalancerNotFoundException)
        {
            return [];
        }
    }

    private static IngressRule ToIngress(SecurityGroupRule r, HashSet<string> loadBalancerGroups)
    {
        var referenced = r.ReferencedGroupInfo?.GroupId;
        var (source, type) = referenced is not null ? (referenced, "security-group")
            : r.CidrIpv4 is not null ? (r.CidrIpv4, "cidr")
            : r.CidrIpv6 is not null ? (r.CidrIpv6, "cidr")
            : r.PrefixListId is not null ? (r.PrefixListId, "prefix-list")
            : (null, "unknown");
        return new IngressRule(
            r.IpProtocol == "-1" ? "all" : r.IpProtocol ?? "unknown",
            r.FromPort is -1 ? null : r.FromPort,
            r.ToPort is -1 ? null : r.ToPort,
            source,
            type,
            referenced is not null && loadBalancerGroups.Contains(referenced),
            r.Description);
    }
}
