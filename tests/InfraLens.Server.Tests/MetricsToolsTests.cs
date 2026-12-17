using System.Text.Json;
using Amazon.CloudWatch;
using Amazon.CloudWatch.Model;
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

public class MetricsToolsTests
{
    private sealed class ManualTime : TimeProvider
    {
        public DateTimeOffset Now { get; set; } = new(2026, 12, 15, 12, 0, 0, TimeSpan.Zero);

        public override DateTimeOffset GetUtcNow() => Now;
    }

    private const string AlbArn =
        "arn:aws:elasticloadbalancing:us-east-2:123456789012:loadbalancer/app/infralens-sandbox/50dc6c495c0c9188";

    private readonly IAmazonCloudWatch _cloudWatch = Substitute.For<IAmazonCloudWatch>();
    private readonly IAmazonElasticLoadBalancingV2 _elb = Substitute.For<IAmazonElasticLoadBalancingV2>();
    private readonly ManualTime _time = new();
    private readonly MetricsTools _tools;

    public MetricsToolsTests()
    {
        _tools = new MetricsTools(_cloudWatch, new LoadBalancerLookup(_elb, _time),
            new ScopeGuard(Options.Create(new InfraLensOptions())), _time);
        _elb.DescribeLoadBalancersAsync(Arg.Any<DescribeLoadBalancersRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeLoadBalancersResponse { LoadBalancers = [new LoadBalancer { LoadBalancerArn = AlbArn }] });
    }

    /// <summary>Answers every query in the request with whatever points <paramref name="data"/> gives its MetricStat.</summary>
    private void MetricsReturn(Func<MetricStat, double[]> data) =>
        _cloudWatch.GetMetricDataAsync(Arg.Any<GetMetricDataRequest>(), Arg.Any<CancellationToken>())
            .Returns(ci => new GetMetricDataResponse
            {
                MetricDataResults = ci.Arg<GetMetricDataRequest>().MetricDataQueries.Select(q =>
                {
                    var values = data(q.MetricStat);
                    var start = ci.Arg<GetMetricDataRequest>().StartTime!.Value;
                    return new MetricDataResult
                    {
                        Id = q.Id,
                        Timestamps = values.Select((_, i) => start.AddSeconds(q.MetricStat.Period!.Value * i)).ToList(),
                        Values = [.. values],
                    };
                }).ToList(),
            });

    private static CancellationToken Ct => TestContext.Current.CancellationToken;

    [Fact]
    public async Task Alb_preset_maps_each_metric_with_unit_and_summary()
    {
        MetricsReturn(stat => (stat.Metric.MetricName, stat.Stat) switch
        {
            ("RequestCount", _) => [120, 80, 100],
            ("TargetResponseTime", "p95") => [2.5, 3.5],
            ("TargetResponseTime", _) => [0.4],
            _ => [],
        });

        var result = await _tools.Query("alb", 15, cancellationToken: Ct);

        Assert.Equal(7, result.Series.Count);
        Assert.Equal(60, result.PeriodSeconds);
        var requests = result.Series.Single(s => s.Metric == "RequestCount");
        Assert.Equal(("infralens-sandbox", "Sum", "Count", "ok"), (requests.Resource, requests.Stat, requests.Unit, requests.Status));
        Assert.Equal((80d, 100d, 120d, 100d), (requests.Minimum!.Value, requests.Average!.Value, requests.Maximum!.Value, requests.Latest!.Value));
        Assert.Equal(3.5, result.Series.Single(s => s.Metric == "TargetResponseTime" && s.Stat == "p95").Latest);
        Assert.Equal("Seconds", result.Series.Single(s => s.Metric == "TargetResponseTime" && s.Stat == "Average").Unit);

        await _cloudWatch.Received(1).GetMetricDataAsync(Arg.Is<GetMetricDataRequest>(r => r.MetricDataQueries.All(q =>
            q.MetricStat.Metric.Dimensions.Single().Value == "app/infralens-sandbox/50dc6c495c0c9188")), Arg.Any<CancellationToken>());
    }

    [Fact]
    public async Task Load_balancer_lookup_is_remembered_then_refreshed()
    {
        MetricsReturn(_ => []);

        await _tools.Query("alb", cancellationToken: Ct);
        await _tools.Query("alb", cancellationToken: Ct);
        await _elb.Received(1).DescribeLoadBalancersAsync(Arg.Any<DescribeLoadBalancersRequest>(), Arg.Any<CancellationToken>());

        _time.Now += LoadBalancerLookup.Ttl + TimeSpan.FromMinutes(1);
        await _tools.Query("alb", cancellationToken: Ct);
        await _elb.Received(2).DescribeLoadBalancersAsync(Arg.Any<DescribeLoadBalancersRequest>(), Arg.Any<CancellationToken>());
    }

    [Fact]
    public async Task Empty_series_is_no_data_not_zero()
    {
        MetricsReturn(stat => stat.Metric.MetricName == "NumberOfMessagesSent" ? [0, 0, 0] : []);

        var result = await _tools.Query("sqs", resource: "infralens-orders-legacy", cancellationToken: Ct);

        Assert.Equal(4, result.Series.Count);
        var empty = result.Series.Single(s => s.Metric == "ApproximateAgeOfOldestMessage");
        Assert.Equal("no data", empty.Status);
        Assert.Null(empty.Maximum);
        Assert.Null(empty.Latest);
        Assert.Empty(empty.Points);
        var zero = result.Series.Single(s => s.Metric == "NumberOfMessagesSent");
        Assert.Equal("ok", zero.Status);
        Assert.Equal(0, zero.Maximum);
    }

    [Fact]
    public async Task At_most_30_values_are_returned_but_the_summary_covers_all()
    {
        // 12:00:30 minus 30 minutes, aligned down to the minute, is 11:30: 31 one-minute slots up to now.
        _time.Now = new DateTimeOffset(2026, 12, 15, 12, 0, 30, TimeSpan.Zero);
        var values = Enumerable.Range(1, 31).Select(i => (double)i).ToArray();
        MetricsReturn(stat => stat.Metric.MetricName == "CPUUtilization" && stat.Stat == "Average" ? values : []);

        var result = await _tools.Query("ecs", 30, cancellationToken: Ct);

        var cpu = result.Series.Single(s => s.Metric == "CPUUtilization" && s.Stat == "Average");
        Assert.Equal(MetricsTools.MaxPoints, cpu.Points.Count);
        Assert.Equal(("11:31", 2.0), (cpu.Points.Keys.First(), cpu.Points.Values.First()));   // the 30 most recent: 2..31
        Assert.Equal("11:32", cpu.Points.Keys.ElementAt(1));
        Assert.Equal(31, cpu.Latest);
        Assert.Equal(1, cpu.Minimum);             // summary still sees the whole window
        await _cloudWatch.Received(1).GetMetricDataAsync(Arg.Is<GetMetricDataRequest>(r => r.MetricDataQueries.All(q =>
            q.MetricStat.Metric.Dimensions.Any(d => d.Name == "ClusterName" && d.Value == "infralens-sandbox") &&
            q.MetricStat.Metric.Dimensions.Any(d => d.Name == "ServiceName" && d.Value == "infralens-api"))),
            Arg.Any<CancellationToken>());
    }

    [Theory]
    [InlineData("alb", 12, 0)]
    [InlineData("ecs", 12, 0)]
    [InlineData("sqs", 12, 0)]
    [InlineData("alb", 0, 15)]   // the window crosses midnight, so some keys carry the date
    [InlineData("ecs", 0, 15)]
    [InlineData("sqs", 0, 15)]
    public async Task Every_preset_with_all_resources_and_30_points_fits_the_output_cap_with_room_to_spare(
        string preset, int hour, int minute)
    {
        _time.Now = new DateTimeOffset(2026, 12, 16, hour, minute, 0, TimeSpan.Zero);
        MetricsReturn(_ => Enumerable.Repeat(1234.5678, MetricsTools.MaxPoints).ToArray());   // 9 chars a value

        var result = await _tools.Query(preset, 30, cancellationToken: Ct);

        var options = new InfraLensOptions();
        var expected = preset switch
        {
            "alb" => 7 * options.AllowedLoadBalancers.Length,
            "ecs" => 4 * options.AllowedServices.Length,
            _ => 4 * options.AllowedQueues.Length,
        };
        Assert.Equal(expected, result.Series.Count);
        Assert.All(result.Series, s => Assert.Equal(MetricsTools.MaxPoints, s.Points.Count(p => p.Value is not null)));
        var keys = result.Series[0].Points.Keys.ToList();
        Assert.Equal(hour == 0 ? ["12-15 23:45", "12-16 00:00"] : [], keys.Where(k => k.Contains('-')));
        Assert.Equal(keys.Count, keys.Distinct().Count());
        var json = JsonSerializer.Serialize(result, ModelContextProtocol.McpJsonUtilities.DefaultOptions);
        Assert.True(json.Length <= options.MaxOutputChars - 1000, $"{preset}: {json.Length} chars");
        if (preset == "sqs")
        {
            Assert.Contains(options.AllowedQueues[^1], json);   // the last queue is no longer cut off
        }
    }

    [Fact]
    public async Task Each_point_carries_its_own_time_when_periods_are_longer_than_a_minute()
    {
        // The pilot's misread: with a 60-minute window the period is not 60s, so counting points as minutes put a
        // spike at the wrong time. Each point must say when it is.
        _cloudWatch.GetMetricDataAsync(Arg.Any<GetMetricDataRequest>(), Arg.Any<CancellationToken>())
            .Returns(ci =>
            {
                var request = ci.Arg<GetMetricDataRequest>();
                var period = request.MetricDataQueries[0].MetricStat.Period ?? 60;
                var spike = request.StartTime!.Value.AddSeconds(10 * period);   // the 11th period, as CloudWatch aligns it
                return new GetMetricDataResponse
                {
                    MetricDataResults = request.MetricDataQueries.Select(q => new MetricDataResult
                    {
                        Id = q.Id, Timestamps = [spike], Values = [91.9],
                    }).ToList(),
                };
            });

        var result = await _tools.Query("ecs", 60, cancellationToken: Ct);

        Assert.True(result.PeriodSeconds > 60);
        var memory = result.Series.Single(s => s.Metric == "MemoryUtilization" && s.Stat == "Maximum");
        var peak = memory.Points.Single(p => p.Value == 91.9);
        Assert.Equal(memory.LatestAt!.Value.ToString("HH:mm"), peak.Key);
        var times = memory.Points.Keys.Select(k => TimeSpan.Parse(k)).ToList();
        Assert.All(times.Zip(times.Skip(1)), pair => Assert.Equal(result.PeriodSeconds, (pair.Second - pair.First).TotalSeconds));
    }

    [Fact]
    public async Task Missing_periods_are_null_so_unpublished_minutes_show()
    {
        // Points at 11:55 and 11:57 only; 11:56 is a gap and 11:58-11:59 are not published yet.
        var start = new DateTime(2026, 12, 15, 11, 55, 0, DateTimeKind.Utc);
        _cloudWatch.GetMetricDataAsync(Arg.Any<GetMetricDataRequest>(), Arg.Any<CancellationToken>())
            .Returns(ci => new GetMetricDataResponse
            {
                MetricDataResults = ci.Arg<GetMetricDataRequest>().MetricDataQueries.Select(q => new MetricDataResult
                {
                    Id = q.Id,
                    Timestamps = [start, start.AddMinutes(2)],
                    Values = [5, 7],
                }).ToList(),
            });

        var result = await _tools.Query("ecs", 5, cancellationToken: Ct);

        var memory = result.Series.Single(s => s.Metric == "MemoryUtilization" && s.Stat == "Maximum");
        Assert.Equal(["11:55", "11:56", "11:57", "11:58", "11:59"], memory.Points.Keys);
        Assert.Equal([5, null, 7, null, null], memory.Points.Values);
        Assert.Equal(start.AddMinutes(2), memory.LatestAt);
        await _cloudWatch.Received(1).GetMetricDataAsync(Arg.Is<GetMetricDataRequest>(r => r.StartTime == start),
            Arg.Any<CancellationToken>());
    }

    [Theory]
    [InlineData(1, 60)]
    [InlineData(30, 60)]       // 60 s points up to 30 minutes
    [InlineData(31, 120)]      // then the shortest whole minute that fits 30 points
    [InlineData(60, 120)]
    [InlineData(180, 360)]
    [InlineData(1440, 2880)]
    public void Period_is_chosen_from_the_window(int minutes, int expectedSeconds)
    {
        var period = MetricsTools.PeriodFor(TimeSpan.FromMinutes(minutes));

        Assert.Equal(expectedSeconds, period);
        Assert.True(minutes * 60 / period <= MetricsTools.MaxPoints);
    }

    [Fact]
    public async Task Window_is_limited_by_scope()
    {
        MetricsReturn(_ => []);

        var result = await _tools.Query("sqs", 100_000, cancellationToken: Ct);

        Assert.Equal(TimeSpan.FromMinutes(new InfraLensOptions().MaxWindowMinutes), result.To - result.From);
    }

    [Theory]
    [InlineData("alb", "prod-alb")]
    [InlineData("ecs", "payments-api")]
    [InlineData("sqs", "payments-queue")]
    [InlineData("rds", null)]
    public async Task Out_of_scope_name_never_reaches_aws(string preset, string? resource)
    {
        var ex = await Assert.ThrowsAsync<McpException>(() => _tools.Query(preset, resource: resource, cancellationToken: Ct));

        Assert.Contains("Allowed", ex.Message);
        Assert.Empty(_cloudWatch.ReceivedCalls());
        Assert.Empty(_elb.ReceivedCalls());
    }

    [Fact]
    public async Task Missing_load_balancer_says_so()
    {
        _elb.DescribeLoadBalancersAsync(Arg.Any<DescribeLoadBalancersRequest>(), Arg.Any<CancellationToken>())
            .Returns<DescribeLoadBalancersResponse>(_ => throw new LoadBalancerNotFoundException("not found"));

        var ex = await Assert.ThrowsAsync<McpException>(() => _tools.Query("alb", cancellationToken: Ct));

        Assert.Contains("does not exist", ex.Message);
        Assert.Empty(_cloudWatch.ReceivedCalls());
    }
}
