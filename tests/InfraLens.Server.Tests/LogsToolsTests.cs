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

    private void QueryReturns(int rows, int valueChars) =>
        _logs.GetQueryResultsAsync(Arg.Any<GetQueryResultsRequest>(), Arg.Any<CancellationToken>())
            .Returns(new GetQueryResultsResponse
            {
                Status = QueryStatus.Complete,
                Results = Enumerable.Range(0, rows).Select(i => new List<ResultField>
                {
                    new() { Field = "@timestamp", Value = $"2026-12-16 08:00:{i % 60:00}.000" },
                    new() { Field = "@message", Value = $"row {i} " + new string('m', valueChars) },
                }).ToList(),
            });

    [Fact]
    public async Task Rows_that_do_not_fit_the_cap_are_dropped_whole_and_counted()
    {
        _logs.StartQueryAsync(Arg.Any<StartQueryRequest>(), Arg.Any<CancellationToken>())
            .Returns(new StartQueryResponse { QueryId = "q1" });
        QueryReturns(rows: 100, valueChars: 290);   // ~32 KB serialized, well over the 12,000-char cap

        var result = await _tools.Query("/ecs/infralens-sandbox/api", "fields @timestamp, @message", limit: 100, cancellationToken: Ct);

        var json = JsonSerializer.Serialize(result, ModelContextProtocol.McpJsonUtilities.DefaultOptions);
        Assert.True(json.Length <= new InfraLensOptions().MaxOutputChars - 500, $"{json.Length} chars");
        Assert.True(result.RowCount is > 0 and < 100);
        Assert.Equal(100, result.RowCount + result.RowsOmitted);
        Assert.StartsWith("row 0 ", result.Rows[0]["@message"]);   // kept from the start, dropped from the end
        Assert.Equal(result.RowsOmitted, JsonDocument.Parse(json).RootElement.GetProperty("rowsOmitted").GetInt32());
    }

    [Fact]
    public async Task Results_that_fit_have_no_rows_omitted_field()
    {
        _logs.StartQueryAsync(Arg.Any<StartQueryRequest>(), Arg.Any<CancellationToken>())
            .Returns(new StartQueryResponse { QueryId = "q1" });
        QueryReturns(rows: 3, valueChars: 20);

        var result = await _tools.Query("/ecs/infralens-sandbox/api", "fields @timestamp, @message", cancellationToken: Ct);

        Assert.Equal(3, result.RowCount);
        Assert.Null(result.RowsOmitted);
        Assert.DoesNotContain("rowsOmitted", JsonSerializer.Serialize(result, ModelContextProtocol.McpJsonUtilities.DefaultOptions));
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
