using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using ModelContextProtocol;
using Xunit;

namespace InfraLens.Server.Tests;

public class ToolRegistryTests
{
    private static readonly System.Reflection.Assembly ServerAssembly = typeof(McpServerSetup).Assembly;

    [Fact]
    public void Every_tool_has_a_name_and_tier()
    {
        var registry = ToolRegistry.FromAssembly(ServerAssembly); // throws if any tool is untiered or unnamed
        Assert.Contains("logs_query", registry.Names);
        Assert.Equal(ToolTier.Read, registry.TierOf("ecs_service_health"));
        Assert.Equal(ToolTier.Write, registry.TierOf("ecs_force_new_deployment"));
    }

    [Fact]
    public void Read_tier_server_does_not_register_write_tools()
    {
        var types = ToolRegistry.ToolTypesUpTo(ServerAssembly, ToolTier.Read).ToList();
        Assert.Contains(typeof(LogsTools), types);
        Assert.Contains(typeof(EcsTools), types);
        Assert.DoesNotContain(typeof(RemediationTools), types);
    }

    [Fact]
    public void Write_tier_server_registers_everything()
    {
        var types = ToolRegistry.ToolTypesUpTo(ServerAssembly, ToolTier.Write).ToList();
        Assert.Contains(typeof(RemediationTools), types);
    }
}

public class RedactorTests
{
    [Theory]
    [InlineData("key AKIAABCDEFGHIJKLMNOP used", "AKIAABCDEFGHIJKLMNOP")]
    [InlineData("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def", "eyJhbGciOiJIUzI1NiJ9")]
    [InlineData("db password=hunter2; retrying", "hunter2")]
    [InlineData("{\"apiKey\": \"abc123\"}", "abc123")]
    [InlineData("ANTHROPIC sk-ant-api03-abcdefghijklmnop", "sk-ant-api03")]
    public void Secrets_are_masked(string input, string secret)
    {
        var output = Redactor.Redact(input);
        Assert.DoesNotContain(secret, output);
        Assert.Contains(Redactor.Mask, output);
    }

    [Fact]
    public void Ordinary_text_is_untouched()
    {
        const string line = "GET /orders/42 returned 503 after 2004 ms";
        Assert.Equal(line, Redactor.Redact(line));
    }

    // The bad-secret-arn incident: the ARN is the whole diagnosis, and it names the secret without containing it.
    [Fact]
    public void Resource_initialization_error_for_a_missing_secret_passes_through()
    {
        const string reason =
            "ResourceInitializationError: unable to pull secrets or registry auth: execution resource retrieval failed: " +
            "unable to retrieve secret from asm: service call has been retried 1 time(s): failed to fetch secret " +
            "arn:aws:secretsmanager:us-east-2:123456789012:secret:infralens/api-key-old from secrets manager: " +
            "operation error Secrets Manager: GetSecretValue, https response error StatusCode: 400, " +
            "RequestID: 4c1b2f8e-0d3a-4b7e-9a51-2e6f0c9d8a77, ResourceNotFoundException: " +
            "Secrets Manager can't find the specified secret.";

        Assert.Equal(reason, Redactor.Redact(reason));
    }

    [Fact]
    public void Secret_refs_list_passes_through()
    {
        const string json =
            """{"secretRefs":[{"name":"API_KEY","valueFrom":"arn:aws:secretsmanager:us-east-2:123456789012:secret:infralens/api-key-AbC123"}]}""";

        Assert.Equal(json, Redactor.Redact(json));
    }

    [Fact]
    public void Secret_next_to_an_arn_is_still_masked()
    {
        var output = Redactor.Redact("arn:aws:secretsmanager:us-east-2:1:secret:x token=hunter2");

        Assert.Equal("arn:aws:secretsmanager:us-east-2:1:secret:x token=" + Redactor.Mask, output);
    }
}

public class OutputBudgetTests
{
    [Fact]
    public void Short_text_passes_through() => Assert.Equal("abc", OutputBudget.Truncate("abc", 10));

    [Fact]
    public void Long_text_is_cut_on_a_line_and_labelled()
    {
        var text = string.Join('\n', Enumerable.Range(0, 1000).Select(i => $"line {i}"));
        var cut = OutputBudget.Truncate(text, 500);
        Assert.True(cut.Length < 700);
        Assert.Contains("[truncated:", cut);
    }
}

public class ScopeGuardTests
{
    private readonly ScopeGuard _scope = new(Options.Create(new InfraLensOptions()));

    [Fact]
    public void Allowed_log_group_passes() => _scope.LogGroup("/ecs/infralens-sandbox/api");

    [Theory]
    [InlineData("/aws/lambda/payroll")]
    [InlineData("/ecs/infralens-sandboxx/api")]
    [InlineData("")]
    public void Other_log_groups_are_refused(string group) =>
        Assert.Throws<McpException>(() => _scope.LogGroup(group));

    [Fact]
    public void Unknown_service_is_refused() => Assert.Throws<McpException>(() => _scope.Service("billing"));

    [Theory]
    [InlineData("infralens-api:7")]
    [InlineData("arn:aws:ecs:us-east-2:123456789012:task-definition/infralens-api:7")]
    public void Own_task_definitions_pass(string td) => _scope.TaskDefinition(td);

    [Fact]
    public void Foreign_task_definition_is_refused() =>
        Assert.Throws<McpException>(() => _scope.TaskDefinition("prod-payments:3"));

    [Fact]
    public void Window_is_clamped() => Assert.Equal(TimeSpan.FromMinutes(1440), _scope.Window(99_999));
}

public class OptionsBindingTests
{
    private static IConfiguration Config(params (string Key, string Value)[] values) =>
        new ConfigurationBuilder()
            .AddInMemoryCollection(values.Select(v => KeyValuePair.Create($"InfraLens:{v.Key}", (string?)v.Value)))
            .Build();

    [Fact]
    public void Configured_allowlist_replaces_the_default_instead_of_adding_to_it()
    {
        var config = Config(("AllowedServices:0", "other-api"), ("AllowedQueues:0", "q1"), ("AllowedQueues:1", "q2"));

        var services = new ServiceCollection();
        var returned = services.AddInfraLensCore(config);
        var injected = services.BuildServiceProvider().GetRequiredService<IOptions<InfraLensOptions>>().Value;

        foreach (var o in new[] { returned, injected })
        {
            Assert.Equal(["other-api"], o.AllowedServices);   // the default infralens-api is gone
            Assert.Equal(["q1", "q2"], o.AllowedQueues);
            Assert.Equal(new InfraLensOptions().AllowedLoadBalancers, o.AllowedLoadBalancers); // unset keeps default
        }
    }

    [Fact]
    public void Shipped_appsettings_has_no_duplicate_scope_entries()
    {
        var config = new ConfigurationBuilder()
            .AddJsonFile(Path.Combine(AppContext.BaseDirectory, "appsettings.json"), optional: false)
            .Build();

        var o = McpServerSetup.BindOptions(config.GetSection(InfraLensOptions.Section));

        foreach (var list in new[] { o.AllowedServices, o.AllowedLoadBalancers, o.AllowedQueues, o.AllowedLogGroupPrefixes, o.SafeEnvVars })
        {
            Assert.Equal(list.Distinct().Count(), list.Length);
        }
    }
}
