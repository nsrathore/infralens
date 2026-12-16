using System.ComponentModel;
using System.Text.Json;
using Amazon.CloudWatchLogs;
using Amazon.CloudWatchLogs.Model;
using InfraLens.Server.Safety;
using ModelContextProtocol;
using ModelContextProtocol.Server;

namespace InfraLens.Server.Tools;

public sealed record LogGroupInfo(string Name, int? RetentionDays);

public sealed record LogQueryResult(
    string LogGroup,
    string Query,
    DateTimeOffset From,
    DateTimeOffset To,
    int RowCount,
    IReadOnlyList<IReadOnlyDictionary<string, string>> Rows,
    int? RowsOmitted = null);

[McpServerToolType]
public sealed class LogsTools(IAmazonCloudWatchLogs logs, ScopeGuard scope, TimeProvider time)
{
    private const int MaxRows = 200;
    internal const int MaxValueChars = 300;

    // Room left under the output cap for redaction, which can lengthen a value slightly.
    private const int OutputMargin = 500;
    private static readonly TimeSpan QueryTimeout = TimeSpan.FromSeconds(25);
    private static readonly TimeSpan PollInterval = TimeSpan.FromMilliseconds(500);

    [McpServerTool(Name = "logs_list_groups", Title = "List log groups",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("Lists the CloudWatch log groups InfraLens may read. Start here to find a service's log group name.")]
    public async Task<IReadOnlyList<LogGroupInfo>> ListGroups(CancellationToken cancellationToken)
    {
        var groups = new List<LogGroupInfo>();
        foreach (var prefix in scope.LogGroupPrefixes)
        {
            var response = await logs.DescribeLogGroupsAsync(
                new DescribeLogGroupsRequest { LogGroupNamePrefix = prefix, Limit = 50 }, cancellationToken);
            groups.AddRange((response.LogGroups ?? []).Select(g =>
                new LogGroupInfo(g.LogGroupName, g.RetentionInDays)));
        }
        return groups;
    }

    [McpServerTool(Name = "logs_query", Title = "Query logs (Logs Insights)",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("""
        Runs a CloudWatch Logs Insights query against one log group and returns the rows.
        Example query: fields @timestamp, LogLevel, Message, Exception | filter LogLevel = "Error" | sort @timestamp desc
        Field names are case-sensitive. .NET JSON logs use LogLevel, Message, Exception and Category, but not every
        line is .NET JSON: a field that comes back empty may be named differently, and @message always holds the raw line.
        The time window is minutesBack, counted back from now. To narrow it further inside the query, compare
        @timestamp with epoch milliseconds; a date string matches nothing.
        Values longer than 300 characters are shortened. If the rows don't fit the output cap, whole rows are
        dropped from the end and rowsOmitted says how many. Keep windows short and add filters.
        """)]
    public async Task<LogQueryResult> Query(
        [Description("Full log group name, e.g. /ecs/infralens-sandbox/api")] string logGroup,
        [Description("Logs Insights query string. A '| limit N' is appended if missing.")] string query,
        [Description("How far back to search, in minutes (1-1440).")] int minutesBack = 30,
        [Description("Maximum rows to return (1-200).")] int limit = 50,
        CancellationToken cancellationToken = default)
    {
        scope.LogGroup(logGroup);
        var window = scope.Window(minutesBack);
        limit = Math.Clamp(limit, 1, MaxRows);
        if (!query.Contains("| limit", StringComparison.OrdinalIgnoreCase))
        {
            query = $"{query} | limit {limit}";
        }

        var to = time.GetUtcNow();
        var from = to - window;
        var started = await logs.StartQueryAsync(new StartQueryRequest
        {
            LogGroupNames = [logGroup],
            QueryString = query,
            StartTime = from.ToUnixTimeSeconds(),
            EndTime = to.ToUnixTimeSeconds(),
            Limit = limit,
        }, cancellationToken);

        var deadline = time.GetUtcNow() + QueryTimeout;
        while (true)
        {
            var response = await logs.GetQueryResultsAsync(
                new GetQueryResultsRequest { QueryId = started.QueryId }, cancellationToken);

            if (response.Status == QueryStatus.Complete)
            {
                var rows = (response.Results ?? [])
                    .Select(fields => (IReadOnlyDictionary<string, string>)(fields ?? [])
                        .Where(f => f.Field is not null && f.Field != "@ptr")
                        .GroupBy(f => f.Field!)
                        .ToDictionary(g => g.Key, g => Shorten(g.First().Value ?? "")))
                    .ToList();
                return FitOutput(new LogQueryResult(logGroup, query, from, to, rows.Count, rows), scope.MaxOutputChars - OutputMargin);
            }

            if (response.Status == QueryStatus.Failed || response.Status == QueryStatus.Cancelled ||
                response.Status == QueryStatus.Timeout)
            {
                throw new McpException($"Logs Insights query ended with status {response.Status?.Value}. Check the query syntax.");
            }

            if (time.GetUtcNow() > deadline)
            {
                await logs.StopQueryAsync(new StopQueryRequest { QueryId = started.QueryId }, cancellationToken);
                throw new McpException($"Query did not finish within {QueryTimeout.TotalSeconds}s. Narrow the window or add a filter.");
            }

            await Task.Delay(PollInterval, time, cancellationToken);
        }
    }

    /// <summary>
    /// Drops whole rows from the end until the serialized result fits <paramref name="maxChars"/>, so the JSON stays
    /// complete instead of being cut mid-row by the guard's character cap.
    /// </summary>
    internal static LogQueryResult FitOutput(LogQueryResult result, int maxChars)
    {
        var rows = result.Rows;
        var fitted = result;
        var length = JsonSerializer.Serialize(fitted, McpJsonUtilities.DefaultOptions).Length;
        while (length > maxChars && rows.Count > 0)
        {
            // Estimate how many rows to drop from the average row size, then check again; at least one per pass.
            var perRow = Math.Max(1, length / Math.Max(1, rows.Count));
            var drop = Math.Clamp((length - maxChars + perRow - 1) / perRow, 1, rows.Count);
            rows = rows.Take(rows.Count - drop).ToList();
            fitted = result with { RowCount = rows.Count, Rows = rows, RowsOmitted = result.Rows.Count - rows.Count };
            length = JsonSerializer.Serialize(fitted, McpJsonUtilities.DefaultOptions).Length;
        }
        return fitted;
    }

    /// <summary>Keeps one long value (a stack trace, a request dump) from using up the output cap for the whole result.</summary>
    internal static string Shorten(string value) =>
        value.Length <= MaxValueChars ? value : $"{value[..MaxValueChars]}… [{value.Length - MaxValueChars} more chars]";

    [McpServerTool(Name = "logs_recent_errors", Title = "Recent errors and warnings",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("Shortcut: the most frequent error and warning messages in a log group, with the start of the exception, counts and last-seen time. Good first look; follow up with logs_query.")]
    public Task<LogQueryResult> RecentErrors(
        [Description("How far back to search, in minutes (1-1440).")] int minutesBack = 30,
        [Description("Log group; defaults to the API's log group.")] string? logGroup = null,
        CancellationToken cancellationToken = default)
    {
        // Message/Exception: .NET's JSON console logger (PascalCase). message: hand-written JSON lines. @message: plain text.
        // The message alone is often just "An unhandled exception was thrown"; the exception's first line says what threw.
        const string query = """
            fields @timestamp, coalesce(Message, message, @message) as msg, substr(Exception, 0, 200) as exception
            | filter @message like /(?i)(error|exception|fatal|warn|timeout|throttl|denied|oom|killed)/
            | stats count(*) as hits, latest(@timestamp) as last_seen by msg, exception
            | sort hits desc
            """;
        return Query(logGroup ?? scope.DefaultLogGroup, query, minutesBack, 25, cancellationToken);
    }
}
