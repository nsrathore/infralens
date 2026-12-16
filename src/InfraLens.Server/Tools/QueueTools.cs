using System.ComponentModel;
using System.Text.Json;
using Amazon.CloudWatch;
using Amazon.CloudWatch.Model;
using Amazon.SQS;
using Amazon.SQS.Model;
using InfraLens.Server.Safety;
using ModelContextProtocol.Server;

namespace InfraLens.Server.Tools;

public sealed record QueueStats(
    string Name, int? MessagesWaiting, int? MessagesInFlight, double? OldestMessageAgeSeconds, int? VisibilityTimeoutSeconds,
    string? DeadLetterQueue, int? MaxReceiveCount);

public sealed record QueueStatsResult(IReadOnlyList<QueueStats> Queues, IReadOnlyList<string> MissingQueues);

[McpServerToolType]
public sealed class QueueTools(IAmazonSQS sqs, IAmazonCloudWatch cloudWatch, ScopeGuard scope, TimeProvider time)
{
    private static readonly TimeSpan AgeLookback = TimeSpan.FromMinutes(15);

    private static readonly List<string> Attributes =
    [
        QueueAttributeName.ApproximateNumberOfMessages,
        QueueAttributeName.ApproximateNumberOfMessagesNotVisible,
        QueueAttributeName.VisibilityTimeout,
        QueueAttributeName.RedrivePolicy,
    ];

    [McpServerTool(Name = "sqs_queue_stats", Title = "SQS queue stats",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("""
        For each in-scope SQS queue (the orders queue, its dead-letter queue and the legacy queue): APPROXIMATE messages
        waiting and in flight (SQS only estimates these), approximate age of the oldest message (from CloudWatch, latest
        point in the last 15 minutes; left out when CloudWatch has no recent data), visibility timeout, dead-letter queue
        and max receive count (left out when no redrive policy is set).
        Use when work is accepted but never processed, or messages are retried or dead-lettered:
        a queue that only grows while its consumer is idle (for example the legacy queue nobody reads), a visibility
        timeout shorter than processing time, or messages piling up in the dead-letter queue.
        missingQueues lists in-scope queues that do not exist.
        """)]
    public async Task<QueueStatsResult> Stats(
        [Description("Optional: one queue name. Default: every in-scope queue.")] string? queue = null,
        CancellationToken cancellationToken = default)
    {
        var wanted = queue is null ? scope.Queues : [scope.Queue(queue)];

        // GetQueueUrl is not granted to the read-only role; one ListQueues on the names' shared prefix finds them all.
        var listed = await sqs.ListQueuesAsync(
            new ListQueuesRequest { QueueNamePrefix = CommonPrefix(wanted), MaxResults = 1000 }, cancellationToken);
        var urls = (listed.QueueUrls ?? [])
            .GroupBy(QueueName, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.First(), StringComparer.Ordinal);

        var present = wanted.Where(urls.ContainsKey).ToList();
        var missing = wanted.Where(n => !urls.ContainsKey(n)).ToList();
        if (present.Count == 0)
        {
            return new QueueStatsResult([], missing);
        }

        var agesTask = OldestMessageAgesAsync(present, cancellationToken);
        var attributes = await Task.WhenAll(present.Select(name => sqs.GetQueueAttributesAsync(
            new GetQueueAttributesRequest { QueueUrl = urls[name], AttributeNames = Attributes }, cancellationToken)));
        var ages = await agesTask;

        var queues = present.Select((name, i) =>
        {
            var a = attributes[i].Attributes ?? [];
            var (dlq, maxReceives) = ParseRedrive(a.GetValueOrDefault(QueueAttributeName.RedrivePolicy));
            return new QueueStats(
                name,
                Int(a, QueueAttributeName.ApproximateNumberOfMessages),
                Int(a, QueueAttributeName.ApproximateNumberOfMessagesNotVisible),
                ages.GetValueOrDefault(name),
                Int(a, QueueAttributeName.VisibilityTimeout),
                dlq,
                maxReceives);
        }).ToList();

        return new QueueStatsResult(queues, missing);
    }

    /// <summary>SQS does not report the oldest message's age; CloudWatch's ApproximateAgeOfOldestMessage does.</summary>
    private async Task<Dictionary<string, double?>> OldestMessageAgesAsync(List<string> queues, CancellationToken cancellationToken)
    {
        var to = time.GetUtcNow();
        var response = await cloudWatch.GetMetricDataAsync(new GetMetricDataRequest
        {
            MetricDataQueries = queues.Select((name, i) => new MetricDataQuery
            {
                Id = $"q{i}",
                MetricStat = new MetricStat
                {
                    Metric = new Metric
                    {
                        Namespace = "AWS/SQS",
                        MetricName = "ApproximateAgeOfOldestMessage",
                        Dimensions = [new Dimension { Name = "QueueName", Value = name }],
                    },
                    Period = 60,
                    Stat = "Maximum",
                },
                ReturnData = true,
            }).ToList(),
            StartTime = (to - AgeLookback).UtcDateTime,
            EndTime = to.UtcDateTime,
            ScanBy = ScanBy.TimestampDescending,
        }, cancellationToken);

        var byId = (response.MetricDataResults ?? []).Where(r => r.Id is not null).ToDictionary(r => r.Id!);
        return queues.Select((name, i) => (name, value: byId.TryGetValue($"q{i}", out var r) && r.Values is { Count: > 0 }
                ? r.Values.Zip(r.Timestamps ?? []).MaxBy(p => p.Second).First
                : (double?)null))
            .ToDictionary(x => x.name, x => x.value, StringComparer.Ordinal);
    }

    private static string QueueName(string url) => url.TrimEnd('/').Split('/').Last();

    private static int? Int(Dictionary<string, string> attributes, string key) =>
        int.TryParse(attributes.GetValueOrDefault(key), out var value) ? value : null;

    /// <summary>{"deadLetterTargetArn":"arn:aws:sqs:...:infralens-orders-dlq","maxReceiveCount":3} (count may be a string).</summary>
    internal static (string? DeadLetterQueue, int? MaxReceiveCount) ParseRedrive(string? json)
    {
        if (string.IsNullOrWhiteSpace(json))
        {
            return (null, null);
        }
        try
        {
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            var dlq = root.TryGetProperty("deadLetterTargetArn", out var arn) ? arn.GetString()?.Split(':').Last() : null;
            int? max = !root.TryGetProperty("maxReceiveCount", out var count) ? null
                : count.ValueKind == JsonValueKind.Number ? count.GetInt32()
                : int.TryParse(count.GetString(), out var parsed) ? parsed : null;
            return (dlq, max);
        }
        catch (JsonException)
        {
            return (null, null);
        }
    }

    internal static string CommonPrefix(IReadOnlyList<string> names)
    {
        var prefix = names[0];
        foreach (var name in names.Skip(1))
        {
            var i = 0;
            while (i < prefix.Length && i < name.Length && prefix[i] == name[i])
            {
                i++;
            }
            prefix = prefix[..i];
        }
        return prefix;
    }
}
