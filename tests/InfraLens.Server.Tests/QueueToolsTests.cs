using Amazon.CloudWatch;
using Amazon.CloudWatch.Model;
using Amazon.SQS;
using Amazon.SQS.Model;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Microsoft.Extensions.Options;
using ModelContextProtocol;
using NSubstitute;
using Xunit;
using Task = System.Threading.Tasks.Task;

namespace InfraLens.Server.Tests;

public class QueueToolsTests
{
    private const string Base = "https://sqs.us-east-2.amazonaws.com/123456789012/";

    private readonly IAmazonSQS _sqs = Substitute.For<IAmazonSQS>();
    private readonly IAmazonCloudWatch _cloudWatch = Substitute.For<IAmazonCloudWatch>();
    private readonly QueueTools _tools;

    public QueueToolsTests()
    {
        _tools = new QueueTools(_sqs, _cloudWatch, new ScopeGuard(Options.Create(new InfraLensOptions())), TimeProvider.System);
        _cloudWatch.GetMetricDataAsync(Arg.Any<GetMetricDataRequest>(), Arg.Any<CancellationToken>())
            .Returns(new GetMetricDataResponse { MetricDataResults = [] });
    }

    private static CancellationToken Ct => TestContext.Current.CancellationToken;

    private void QueuesListed(params string[] names) =>
        _sqs.ListQueuesAsync(Arg.Any<ListQueuesRequest>(), Arg.Any<CancellationToken>())
            .Returns(new ListQueuesResponse { QueueUrls = [.. names.Select(n => Base + n)] });

    private void Attributes(string name, Dictionary<string, string> attributes) =>
        _sqs.GetQueueAttributesAsync(Arg.Is<GetQueueAttributesRequest>(r => r.QueueUrl == Base + name), Arg.Any<CancellationToken>())
            .Returns(new GetQueueAttributesResponse { Attributes = attributes });

    [Fact]
    public async Task Maps_depth_in_flight_age_visibility_and_redrive_for_each_queue()
    {
        // ListQueues on the shared prefix also returns a queue outside the allowlist; it must not appear.
        QueuesListed("infralens-orders", "infralens-orders-dlq", "infralens-orders-legacy", "infralens-orders-shadow");
        Attributes("infralens-orders", new()
        {
            ["ApproximateNumberOfMessages"] = "0",
            ["ApproximateNumberOfMessagesNotVisible"] = "2",
            ["VisibilityTimeout"] = "30",
            ["RedrivePolicy"] = """{"deadLetterTargetArn":"arn:aws:sqs:us-east-2:123456789012:infralens-orders-dlq","maxReceiveCount":3}""",
        });
        Attributes("infralens-orders-dlq", new() { ["ApproximateNumberOfMessages"] = "0", ["VisibilityTimeout"] = "30" });
        Attributes("infralens-orders-legacy", new()
        {
            ["ApproximateNumberOfMessages"] = "412",
            ["ApproximateNumberOfMessagesNotVisible"] = "0",
            ["VisibilityTimeout"] = "30",
        });
        var now = DateTime.UtcNow;
        _cloudWatch.GetMetricDataAsync(Arg.Any<GetMetricDataRequest>(), Arg.Any<CancellationToken>())
            .Returns(ci => new GetMetricDataResponse
            {
                // Ids follow the order of the in-scope queues found: orders, dlq, legacy.
                MetricDataResults =
                [
                    new MetricDataResult { Id = "q0", Values = [4], Timestamps = [now] },
                    new MetricDataResult { Id = "q1", Values = [], Timestamps = [] },
                    new MetricDataResult { Id = "q2", Values = [1800, 1740], Timestamps = [now, now.AddMinutes(-1)] },
                ],
            });

        var result = await _tools.Stats(cancellationToken: Ct);

        Assert.Empty(result.MissingQueues);
        Assert.Equal(["infralens-orders", "infralens-orders-dlq", "infralens-orders-legacy"], result.Queues.Select(q => q.Name));
        Assert.Equal(new QueueStats("infralens-orders", 0, 2, 4, 30, "infralens-orders-dlq", 3), result.Queues[0]);
        Assert.Equal(new QueueStats("infralens-orders-dlq", 0, null, null, 30, null, null), result.Queues[1]);
        Assert.Equal(new QueueStats("infralens-orders-legacy", 412, 0, 1800, 30, null, null), result.Queues[2]);
        await _sqs.Received(1).ListQueuesAsync(
            Arg.Is<ListQueuesRequest>(r => r.QueueNamePrefix == "infralens-orders"), Arg.Any<CancellationToken>());
    }

    [Fact]
    public async Task No_queues_found_lists_them_as_missing_without_further_calls()
    {
        QueuesListed();

        var result = await _tools.Stats(cancellationToken: Ct);

        Assert.Empty(result.Queues);
        Assert.Equal(new InfraLensOptions().AllowedQueues, result.MissingQueues);
        await _sqs.DidNotReceive().GetQueueAttributesAsync(Arg.Any<GetQueueAttributesRequest>(), Arg.Any<CancellationToken>());
        Assert.Empty(_cloudWatch.ReceivedCalls());
    }

    [Fact]
    public async Task Out_of_scope_queue_never_reaches_aws()
    {
        var ex = await Assert.ThrowsAsync<McpException>(() => _tools.Stats("payments-queue", Ct));

        Assert.Contains("Allowed queues: infralens-orders, infralens-orders-dlq, infralens-orders-legacy", ex.Message);
        Assert.Empty(_sqs.ReceivedCalls());
        Assert.Empty(_cloudWatch.ReceivedCalls());
    }

    [Theory]
    [InlineData("""{"deadLetterTargetArn":"arn:aws:sqs:us-east-2:1:infralens-orders-dlq","maxReceiveCount":"5"}""", "infralens-orders-dlq", 5)]
    [InlineData("not json", null, null)]
    [InlineData(null, null, null)]
    public void Redrive_policy_is_parsed_leniently(string? json, string? dlq, int? max) =>
        Assert.Equal((dlq, max), QueueTools.ParseRedrive(json));
}
