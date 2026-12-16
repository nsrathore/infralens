using System.Collections.Concurrent;
using Amazon.ElasticLoadBalancingV2;
using Amazon.ElasticLoadBalancingV2.Model;
using ModelContextProtocol;

namespace InfraLens.Server.Tools;

/// <summary>
/// Resolves a load balancer's configured name to its ARN with DescribeLoadBalancers and remembers it, for
/// elb_target_health (the ARN) and cloudwatch_metrics (the "LoadBalancer" dimension, app/name/id). Entries expire so
/// a sandbox torn down and recreated (new id) is not read as "no traffic" or "not found".
/// </summary>
public sealed class LoadBalancerLookup(IAmazonElasticLoadBalancingV2 elb, TimeProvider time)
{
    internal static readonly TimeSpan Ttl = TimeSpan.FromMinutes(15);
    private const string ArnMarker = ":loadbalancer/";
    private readonly ConcurrentDictionary<string, (string Arn, DateTimeOffset Expires)> _cache = new(StringComparer.Ordinal);

    public async Task<string> GetArnAsync(string name, CancellationToken cancellationToken)
    {
        if (_cache.TryGetValue(name, out var hit) && hit.Expires > time.GetUtcNow())
        {
            return hit.Arn;
        }

        DescribeLoadBalancersResponse response;
        try
        {
            response = await elb.DescribeLoadBalancersAsync(
                new DescribeLoadBalancersRequest { Names = [name] }, cancellationToken);
        }
        catch (LoadBalancerNotFoundException)
        {
            throw NotFound(name);
        }

        var arn = (response.LoadBalancers ?? []).FirstOrDefault()?.LoadBalancerArn ?? throw NotFound(name);
        _cache[name] = (arn, time.GetUtcNow() + Ttl);
        return arn;
    }

    /// <summary>arn:aws:elasticloadbalancing:region:account:loadbalancer/app/name/id -> app/name/id</summary>
    public async Task<string> GetMetricDimensionAsync(string name, CancellationToken cancellationToken)
    {
        var arn = await GetArnAsync(name, cancellationToken);
        return arn[(arn.IndexOf(ArnMarker, StringComparison.Ordinal) + ArnMarker.Length)..];
    }

    private static McpException NotFound(string name) => new($"Load balancer '{name}' does not exist. Is the sandbox up?");
}
