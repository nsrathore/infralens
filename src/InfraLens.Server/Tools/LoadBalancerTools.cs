using System.ComponentModel;
using Amazon.ElasticLoadBalancingV2;
using Amazon.ElasticLoadBalancingV2.Model;
using InfraLens.Server.Safety;
using ModelContextProtocol.Server;

namespace InfraLens.Server.Tools;

public sealed record TargetHealthInfo(
    string? Id, int? Port, string? AvailabilityZone, string? State, string? Reason, string? Description);

public sealed record HealthCheckSettings(
    string? Protocol, string? Path, string? Port, string? ExpectedCodes, int? IntervalSeconds, int? TimeoutSeconds,
    int? HealthyThreshold, int? UnhealthyThreshold);

public sealed record TargetGroupHealth(
    string? Name, string? Protocol, int? Port, HealthCheckSettings HealthCheck, IReadOnlyList<TargetHealthInfo> Targets);

public sealed record LoadBalancerHealth(
    string LoadBalancer, int? IdleTimeoutSeconds, IReadOnlyList<TargetGroupHealth> TargetGroups);

[McpServerToolType]
public sealed class LoadBalancerTools(IAmazonElasticLoadBalancingV2 elb, LoadBalancerLookup lookup, ScopeGuard scope)
{
    private const string IdleTimeoutKey = "idle_timeout.timeout_seconds";

    [McpServerTool(Name = "elb_target_health", Title = "Load balancer target health",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("""
        For the load balancer: its idle timeout, and for each target group the port, health check settings
        (path, port, expected codes, interval, timeout, thresholds) and every registered target's state, reason and description.
        Use when the ALB returns 5XX/504 or tasks are replaced for failing health checks.
        Target.Timeout: the health check gets no answer (blocked traffic, wrong port, or the app is not listening yet).
        Target.ResponseCodeMismatch: the app answers with an unexpected code (usually a wrong health check path).
        Compare the health check and target group port with the container's PORT from ecs_task_definition.
        Requests slower than the idle timeout get a 504 from the ALB even though the app finishes and logs success.
        No targets registered means no tasks are running behind it.
        """)]
    public async Task<LoadBalancerHealth> DescribeTargetHealth(
        [Description("Load balancer name. Default: the sandbox load balancer.")] string? loadBalancer = null,
        CancellationToken cancellationToken = default)
    {
        var name = loadBalancer is null ? scope.LoadBalancers[0] : scope.LoadBalancer(loadBalancer);
        var arn = await lookup.GetArnAsync(name, cancellationToken);

        var attributesTask = elb.DescribeLoadBalancerAttributesAsync(
            new DescribeLoadBalancerAttributesRequest { LoadBalancerArn = arn }, cancellationToken);
        var groups = await elb.DescribeTargetGroupsAsync(
            new DescribeTargetGroupsRequest { LoadBalancerArn = arn }, cancellationToken);

        var targetGroups = await Task.WhenAll((groups.TargetGroups ?? []).Select(async g =>
        {
            var health = await elb.DescribeTargetHealthAsync(
                new DescribeTargetHealthRequest { TargetGroupArn = g.TargetGroupArn }, cancellationToken);
            return new TargetGroupHealth(
                g.TargetGroupName,
                g.Protocol?.Value,
                g.Port,
                new HealthCheckSettings(
                    g.HealthCheckProtocol?.Value, g.HealthCheckPath, g.HealthCheckPort,
                    g.Matcher?.HttpCode ?? g.Matcher?.GrpcCode, g.HealthCheckIntervalSeconds, g.HealthCheckTimeoutSeconds,
                    g.HealthyThresholdCount, g.UnhealthyThresholdCount),
                (health.TargetHealthDescriptions ?? []).Select(t => new TargetHealthInfo(
                    t.Target?.Id, t.Target?.Port, t.Target?.AvailabilityZone,
                    t.TargetHealth?.State?.Value, t.TargetHealth?.Reason?.Value, t.TargetHealth?.Description)).ToList());
        }));

        var attributes = await attributesTask;
        var idle = (attributes.Attributes ?? []).FirstOrDefault(a => a.Key == IdleTimeoutKey)?.Value;
        return new LoadBalancerHealth(name, int.TryParse(idle, out var seconds) ? seconds : null, targetGroups);
    }
}
