using System.Collections.Concurrent;
using System.ComponentModel;
using Amazon.CloudWatch;
using Amazon.CloudWatch.Model;
using Amazon.ElasticLoadBalancingV2;
using Amazon.ElasticLoadBalancingV2.Model;
using InfraLens.Server.Safety;
using ModelContextProtocol;
using ModelContextProtocol.Server;

namespace InfraLens.Server.Tools;

public sealed record MetricPoint(DateTime At, double Value);

/// <summary>
/// One statistic of one metric for one resource. Status "no data" means CloudWatch returned no datapoints at all,
/// which is different from datapoints that are 0; the summary fields are then null.
/// </summary>
public sealed record MetricSeries(
    string Resource, string Metric, string Stat, string Unit, string Status,
    double? Minimum, double? Average, double? Maximum, double? Latest, DateTime? LatestAt,
    IReadOnlyList<MetricPoint> Points);

public sealed record MetricsResult(
    string Preset, DateTimeOffset From, DateTimeOffset To, int PeriodSeconds, IReadOnlyList<MetricSeries> Series);

[McpServerToolType]
public sealed class MetricsTools(
    IAmazonCloudWatch cloudWatch, LoadBalancerDimensions loadBalancers, ScopeGuard scope, TimeProvider time)
{
    internal const int MaxPoints = 30;

    private sealed record MetricSpec(string Namespace, string Name, string Stat, string Unit);

    private static readonly MetricSpec[] Alb =
    [
        new("AWS/ApplicationELB", "RequestCount", "Sum", "Count"),
        new("AWS/ApplicationELB", "TargetResponseTime", "Average", "Seconds"),
        new("AWS/ApplicationELB", "TargetResponseTime", "p95", "Seconds"),
        new("AWS/ApplicationELB", "HTTPCode_ELB_5XX_Count", "Sum", "Count"),
        new("AWS/ApplicationELB", "HTTPCode_ELB_504_Count", "Sum", "Count"),
        new("AWS/ApplicationELB", "HTTPCode_Target_5XX_Count", "Sum", "Count"),
        new("AWS/ApplicationELB", "HTTPCode_Target_4XX_Count", "Sum", "Count"),
    ];

    private static readonly MetricSpec[] Ecs =
    [
        new("AWS/ECS", "CPUUtilization", "Average", "Percent"),
        new("AWS/ECS", "CPUUtilization", "Maximum", "Percent"),
        new("AWS/ECS", "MemoryUtilization", "Average", "Percent"),
        new("AWS/ECS", "MemoryUtilization", "Maximum", "Percent"),
    ];

    private static readonly MetricSpec[] Sqs =
    [
        new("AWS/SQS", "ApproximateNumberOfMessagesVisible", "Maximum", "Count"),
        new("AWS/SQS", "ApproximateAgeOfOldestMessage", "Maximum", "Seconds"),
        new("AWS/SQS", "NumberOfMessagesSent", "Sum", "Count"),
        new("AWS/SQS", "NumberOfMessagesDeleted", "Sum", "Count"),
    ];

    private static readonly string[] Presets = ["alb", "ecs", "sqs"];

    [McpServerTool(Name = "cloudwatch_metrics", Title = "CloudWatch metrics (presets)",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("""
        CloudWatch metrics for one preset, each with unit, min/avg/max, latest value and up to 30 points.
        alb: RequestCount, TargetResponseTime (Average, p95), HTTPCode_ELB_5XX/504 and HTTPCode_Target_5XX/4XX counts.
        ecs: CPUUtilization and MemoryUtilization (Average, Maximum) per service.
        sqs: messages visible, age of oldest message, messages sent and deleted, per queue.
        Use it to prove load, saturation and backlog: CPU pinned at 100%, 5XX/504 spikes, latency, a queue that only grows.
        Status "no data" is not 0. The ALB publishes nothing when there is no traffic, so RequestCount with no data
        means no requests reached it; HTTPCode_* counts are only published when non-zero, so no data there means none.
        """)]
    public async Task<MetricsResult> Query(
        [Description("Preset: alb, ecs or sqs.")] string preset,
        [Description("How far back to look, in minutes (1-1440). Up to 30 minutes gives 1-minute points.")] int minutesBack = 30,
        [Description("Optional: one load balancer, service or queue name to narrow the preset. Default: all in scope.")]
        string? resource = null,
        CancellationToken cancellationToken = default)
    {
        preset = preset.Trim().ToLowerInvariant();
        if (!Presets.Contains(preset))
        {
            throw new McpException($"Unknown preset '{preset}'. Allowed presets: {string.Join(", ", Presets)}.");
        }

        var resources = preset switch
        {
            "alb" => resource is null ? scope.LoadBalancers : [scope.LoadBalancer(resource)],
            "ecs" => resource is null ? scope.Services : [scope.Service(resource)],
            _ => resource is null ? scope.Queues : [scope.Queue(resource)],
        };

        var window = scope.Window(minutesBack);
        var period = PeriodFor(window);
        var to = time.GetUtcNow();
        var from = to - window;

        var queries = new List<(string Id, string Resource, MetricSpec Spec, MetricStat Stat)>();
        foreach (var name in resources)
        {
            var (specs, dimensions) = preset switch
            {
                "alb" => (Alb, new List<Dimension>
                {
                    new() { Name = "LoadBalancer", Value = await loadBalancers.GetAsync(name, cancellationToken) },
                }),
                "ecs" => (Ecs, new List<Dimension>
                {
                    new() { Name = "ClusterName", Value = scope.Cluster },
                    new() { Name = "ServiceName", Value = name },
                }),
                _ => (Sqs, new List<Dimension> { new() { Name = "QueueName", Value = name } }),
            };

            foreach (var spec in specs)
            {
                queries.Add(($"m{queries.Count}", name, spec, new MetricStat
                {
                    Metric = new Metric { Namespace = spec.Namespace, MetricName = spec.Name, Dimensions = dimensions },
                    Period = period,
                    Stat = spec.Stat,
                }));
            }
        }

        var points = queries.ToDictionary(q => q.Id, _ => new List<MetricPoint>());
        string? next = null;
        do
        {
            var response = await cloudWatch.GetMetricDataAsync(new GetMetricDataRequest
            {
                MetricDataQueries = queries.Select(q => new MetricDataQuery { Id = q.Id, MetricStat = q.Stat, ReturnData = true }).ToList(),
                StartTime = from.UtcDateTime,
                EndTime = to.UtcDateTime,
                ScanBy = ScanBy.TimestampAscending,
                NextToken = next,
            }, cancellationToken);

            foreach (var result in response.MetricDataResults ?? [])
            {
                if (result.Id is not null && points.TryGetValue(result.Id, out var list))
                {
                    list.AddRange((result.Timestamps ?? []).Zip(result.Values ?? [], (t, v) => new MetricPoint(t, v)));
                }
            }
            next = response.NextToken;
        }
        while (!string.IsNullOrEmpty(next));

        var series = queries.Select(q => Summarize(q.Resource, q.Spec, points[q.Id])).ToList();
        return new MetricsResult(preset, from, to, period, series);
    }

    /// <summary>
    /// 60 s points up to a 30-minute window (at most 30 points); beyond that the shortest whole-minute period that
    /// still fits the window in 30 points.
    /// </summary>
    internal static int PeriodFor(TimeSpan window)
    {
        var seconds = (int)Math.Ceiling(window.TotalSeconds / MaxPoints);
        return Math.Max(60, (seconds + 59) / 60 * 60);
    }

    private static MetricSeries Summarize(string resource, MetricSpec spec, List<MetricPoint> all)
    {
        if (all.Count == 0)
        {
            return new MetricSeries(resource, spec.Name, spec.Stat, spec.Unit, "no data", null, null, null, null, null, []);
        }

        // Summary over the whole window; the point list keeps only the most recent MaxPoints.
        var ordered = all.OrderBy(p => p.At).ToList();
        var last = ordered[^1];
        return new MetricSeries(
            resource, spec.Name, spec.Stat, spec.Unit, "ok",
            ordered.Min(p => p.Value), Math.Round(ordered.Average(p => p.Value), 4), ordered.Max(p => p.Value),
            last.Value, last.At,
            ordered.TakeLast(MaxPoints).ToList());
    }
}

/// <summary>
/// Maps a load balancer's name to its CloudWatch "LoadBalancer" dimension (app/name/id) with DescribeLoadBalancers,
/// and remembers it. Entries expire so a sandbox torn down and recreated (new id) is not read as "no traffic".
/// </summary>
public sealed class LoadBalancerDimensions(IAmazonElasticLoadBalancingV2 elb, TimeProvider time)
{
    internal static readonly TimeSpan Ttl = TimeSpan.FromMinutes(15);
    private readonly ConcurrentDictionary<string, (string Dimension, DateTimeOffset Expires)> _cache = new(StringComparer.Ordinal);

    public async Task<string> GetAsync(string name, CancellationToken cancellationToken)
    {
        if (_cache.TryGetValue(name, out var hit) && hit.Expires > time.GetUtcNow())
        {
            return hit.Dimension;
        }

        DescribeLoadBalancersResponse response;
        try
        {
            response = await elb.DescribeLoadBalancersAsync(
                new DescribeLoadBalancersRequest { Names = [name] }, cancellationToken);
        }
        catch (LoadBalancerNotFoundException)
        {
            throw new McpException($"Load balancer '{name}' does not exist. Is the sandbox up?");
        }

        // arn:aws:elasticloadbalancing:region:account:loadbalancer/app/name/id -> app/name/id
        var arn = (response.LoadBalancers ?? []).FirstOrDefault()?.LoadBalancerArn
            ?? throw new McpException($"Load balancer '{name}' does not exist. Is the sandbox up?");
        var dimension = arn[(arn.IndexOf(":loadbalancer/", StringComparison.Ordinal) + ":loadbalancer/".Length)..];
        _cache[name] = (dimension, time.GetUtcNow() + Ttl);
        return dimension;
    }
}
