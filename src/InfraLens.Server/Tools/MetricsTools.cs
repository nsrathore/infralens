using System.ComponentModel;
using Amazon.CloudWatch;
using Amazon.CloudWatch.Model;
using InfraLens.Server.Safety;
using ModelContextProtocol;
using ModelContextProtocol.Server;

namespace InfraLens.Server.Tools;

/// <summary>
/// One statistic of one metric for one resource. Status "no data" means CloudWatch returned no datapoints at all,
/// which is different from datapoints that are 0; the summary fields are then null.
/// <see cref="Points"/> maps the start of each period (UTC "HH:mm"; when the points cross midnight, the first point
/// and the first one of the new day are "MM-dd HH:mm") to its value, oldest first, null where CloudWatch has no
/// datapoint: gaps (including not-yet-published recent periods) stay visible, and no reader has to work out a
/// point's time from its position and the period.
/// Compact on purpose: the sqs preset carries 12 series of 30 points within the output cap.
/// </summary>
public sealed record MetricSeries(
    string Resource, string Metric, string Stat, string Unit, string Status,
    double? Minimum, double? Average, double? Maximum, double? Latest, DateTime? LatestAt,
    IReadOnlyDictionary<string, double?> Points);

public sealed record MetricsResult(
    string Preset, DateTimeOffset From, DateTimeOffset To, int PeriodSeconds, IReadOnlyList<MetricSeries> Series);

[McpServerToolType]
public sealed class MetricsTools(
    IAmazonCloudWatch cloudWatch, LoadBalancerLookup loadBalancers, ScopeGuard scope, TimeProvider time)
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
        Use for trends in traffic, latency, error counts, CPU and memory, and queue activity.
        A series with no datapoints has status "no data", which is not the same as 0: CloudWatch publishes some of
        these metrics only when there is traffic or a non-zero count.
        points: one per period, oldest first, keyed by the period's start in UTC as "HH:mm". When the points cross
        midnight, the first point and the first point of each new day are "MM-dd HH:mm" (the year is in from/to).
        A null value means CloudWatch has no datapoint for that period.
        CloudWatch publishes datapoints a few minutes after the period ends, so the newest periods are often still
        null; latestAt is the newest datapoint it has published.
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
        var from = AlignDown(to - window, period);

        var queries = new List<(string Id, string Resource, MetricSpec Spec, MetricStat Stat)>();
        foreach (var name in resources)
        {
            var (specs, dimensions) = preset switch
            {
                "alb" => (Alb, new List<Dimension>
                {
                    new() { Name = "LoadBalancer", Value = await loadBalancers.GetMetricDimensionAsync(name, cancellationToken) },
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

        var points = queries.ToDictionary(q => q.Id, _ => new List<(DateTime At, double Value)>());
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
                    list.AddRange((result.Timestamps ?? []).Zip(result.Values ?? [], (t, v) => (t, v)));
                }
            }
            next = response.NextToken;
        }
        while (!string.IsNullOrEmpty(next));

        var series = queries.Select(q => Summarize(q.Resource, q.Spec, points[q.Id], from, to, period)).ToList();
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

    /// <summary>Rounds down to a whole period since the Unix epoch, which is how CloudWatch aligns its datapoints.</summary>
    internal static DateTimeOffset AlignDown(DateTimeOffset at, int periodSeconds) =>
        DateTimeOffset.FromUnixTimeSeconds(at.ToUnixTimeSeconds() / periodSeconds * periodSeconds);

    private static MetricSeries Summarize(
        string resource, MetricSpec spec, List<(DateTime At, double Value)> all,
        DateTimeOffset from, DateTimeOffset to, int period)
    {
        if (all.Count == 0)
        {
            return new MetricSeries(resource, spec.Name, spec.Stat, spec.Unit, "no data",
                null, null, null, null, null, new OrderedDictionary<string, double?>());
        }

        // One slot per period in [from, to); the summary covers every datapoint, the values only the last MaxPoints.
        var slots = new double?[(int)Math.Ceiling((to - from).TotalSeconds / period)];
        foreach (var (at, value) in all)
        {
            var index = (int)Math.Floor((new DateTimeOffset(DateTime.SpecifyKind(at, DateTimeKind.Utc)) - from).TotalSeconds / period);
            if (index >= 0 && index < slots.Length)
            {
                slots[index] = Math.Round(value, 4);
            }
        }
        var skipped = Math.Max(0, slots.Length - MaxPoints);

        var ordered = all.OrderBy(p => p.At).ToList();
        var last = ordered[^1];
        return new MetricSeries(
            resource, spec.Name, spec.Stat, spec.Unit, "ok",
            Math.Round(ordered.Min(p => p.Value), 4), Math.Round(ordered.Average(p => p.Value), 4),
            Math.Round(ordered.Max(p => p.Value), 4), Math.Round(last.Value, 4), last.At,
            PointsByTime(slots, skipped, from, period));
    }

    /// <summary>
    /// The shown slots keyed by their period start, "HH:mm". If they span midnight, the first key and the first key
    /// of each new day carry "MM-dd " too: every time stays unambiguous at a fraction of the size of dating them all.
    /// </summary>
    internal static OrderedDictionary<string, double?> PointsByTime(double?[] slots, int skip, DateTimeOffset from, int period)
    {
        var starts = Enumerable.Range(skip, slots.Length - skip).Select(i => from.AddSeconds((double)i * period).UtcDateTime).ToList();
        var crossesMidnight = starts.Count > 0 && starts[0].Date != starts[^1].Date;
        var points = new OrderedDictionary<string, double?>();
        for (var n = 0; n < starts.Count; n++)
        {
            var dated = crossesMidnight && (n == 0 || starts[n].Date != starts[n - 1].Date);
            points.Add(starts[n].ToString(dated ? "MM-dd HH:mm" : "HH:mm", System.Globalization.CultureInfo.InvariantCulture),
                slots[skip + n]);
        }
        return points;
    }
}
