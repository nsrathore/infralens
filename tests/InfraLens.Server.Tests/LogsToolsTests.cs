using System.Text.Json;
using Amazon.CloudWatchLogs;
using Amazon.CloudWatchLogs.Model;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Microsoft.Extensions.Options;
using NSubstitute;
using Xunit;
using Task = System.Threading.Tasks.Task;

namespace InfraLens.Server.Tests;

public class LogsToolsTests
{
    private readonly IAmazonCloudWatchLogs _logs = Substitute.For<IAmazonCloudWatchLogs>();
    private readonly LogsTools _tools;

    public LogsToolsTests() =>
        _tools = new LogsTools(_logs, new ScopeGuard(Options.Create(new InfraLensOptions())), TimeProvider.System);

    private static CancellationToken Ct => TestContext.Current.CancellationToken;

    [Fact]
    public async Task Long_values_are_shortened_and_say_by_how_much()
    {
        var trace = new string('x', LogsTools.MaxValueChars + 450);
        _logs.StartQueryAsync(Arg.Any<StartQueryRequest>(), Arg.Any<CancellationToken>())
            .Returns(new StartQueryResponse { QueryId = "q1" });
        _logs.GetQueryResultsAsync(Arg.Any<GetQueryResultsRequest>(), Arg.Any<CancellationToken>())
            .Returns(new GetQueryResultsResponse
            {
                Status = QueryStatus.Complete,
                Results = [[new ResultField { Field = "Exception", Value = trace }, new ResultField { Field = "LogLevel", Value = "Error" }]],
            });

        var result = await _tools.Query("/ecs/infralens-sandbox/api", "fields Exception, LogLevel", cancellationToken: Ct);

        var row = Assert.Single(result.Rows);
        Assert.Equal("Error", row["LogLevel"]);
        Assert.Equal(new string('x', LogsTools.MaxValueChars) + "… [450 more chars]", row["Exception"]);
    }

    [Fact]
    public async Task Log_groups_leave_out_stored_bytes()
    {
        // CloudWatch updates storedBytes only now and then, so a group with fresh logs can report 0.
        _logs.DescribeLogGroupsAsync(Arg.Any<DescribeLogGroupsRequest>(), Arg.Any<CancellationToken>())
            .Returns(new DescribeLogGroupsResponse
            {
                LogGroups = [new LogGroup { LogGroupName = "/ecs/infralens-sandbox/api", StoredBytes = 0, RetentionInDays = 3 }],
            });

        var groups = await _tools.ListGroups(Ct);

        var json = JsonSerializer.Serialize(groups);
        Assert.DoesNotContain("StoredBytes", json, StringComparison.OrdinalIgnoreCase);
        Assert.Equal(new LogGroupInfo("/ecs/infralens-sandbox/api", 3), Assert.Single(groups));
    }
}
