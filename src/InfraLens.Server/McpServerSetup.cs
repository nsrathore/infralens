using Amazon;
using Amazon.ApplicationAutoScaling;
using Amazon.CloudWatch;
using Amazon.CloudWatchLogs;
using Amazon.DynamoDBv2;
using Amazon.EC2;
using Amazon.ECS;
using Amazon.ElasticLoadBalancingV2;
using Amazon.SQS;
using InfraLens.Server.Audit;
using InfraLens.Server.Safety;
using InfraLens.Server.Tools;
using OpenTelemetry;
using OpenTelemetry.Metrics;
using OpenTelemetry.Trace;

namespace InfraLens.Server;

public static class McpServerSetup
{
    /// <summary>Options, AWS clients, safety services, audit and telemetry. Shared by stdio and HTTP hosts.</summary>
    public static InfraLensOptions AddInfraLensCore(this IServiceCollection services, IConfiguration config)
    {
        var section = config.GetSection(InfraLensOptions.Section);
        services.AddOptions<InfraLensOptions>().Bind(section).PostConfigure(o => ReplaceArrays(o, section));
        var options = BindOptions(section);

        services.AddSingleton(TimeProvider.System);
        services.AddSingleton<ScopeGuard>();
        services.AddSingleton<CallBudget>();
        services.AddSingleton(ToolRegistry.FromAssembly(typeof(McpServerSetup).Assembly));
        services.AddSingleton<ToolCallGuard>();

        // AWS: credentials come from the default chain (AWS_PROFILE locally, OIDC role in CI).
        // Point AWS_PROFILE at the infralens-readonly role profile, never at an admin profile.
        var aws = config.GetAWSOptions();
        aws.Region = RegionEndpoint.GetBySystemName(options.Region);
        services.AddDefaultAWSOptions(aws);
        services.AddAWSService<IAmazonCloudWatchLogs>();
        services.AddAWSService<IAmazonCloudWatch>();
        services.AddAWSService<IAmazonECS>();
        services.AddAWSService<IAmazonEC2>();
        services.AddAWSService<IAmazonApplicationAutoScaling>();
        services.AddAWSService<IAmazonElasticLoadBalancingV2>();
        services.AddAWSService<IAmazonSQS>();
        services.AddSingleton<LoadBalancerLookup>();

        services.AddSingleton<StderrAuditSink>();
        if (string.IsNullOrWhiteSpace(options.AuditTableName))
        {
            services.AddSingleton<IAuditSink>(sp => sp.GetRequiredService<StderrAuditSink>());
        }
        else
        {
            services.AddAWSService<IAmazonDynamoDB>();
            services.AddSingleton<IAuditSink, DynamoDbAuditSink>();
        }

        // Traces + metrics for every tool call. Exported only when an OTLP endpoint is configured
        // (local: an OTel collector / ADOT sidecar forwarding to CloudWatch; see docs/DESIGN.md).
        var otel = services.AddOpenTelemetry()
            .WithTracing(t => t.AddSource(Telemetry.Name, "Experimental.ModelContextProtocol"))
            .WithMetrics(m => m.AddMeter(Telemetry.Name));
        if (!string.IsNullOrWhiteSpace(config["OTEL_EXPORTER_OTLP_ENDPOINT"]))
        {
            otel.UseOtlpExporter();
        }

        return options;
    }

    /// <summary>Registers only the tool classes allowed at <paramref name="maxTier"/> and wraps every call in the guard.</summary>
    public static IMcpServerBuilder WithInfraLensTools(this IMcpServerBuilder builder, ToolTier maxTier)
    {
        builder.WithTools(ToolRegistry.ToolTypesUpTo(typeof(McpServerSetup).Assembly, maxTier));

        builder.WithRequestFilters(filters => filters.AddCallToolFilter(next => async (request, cancellationToken) =>
        {
            var services = request.Services ?? request.Server.Services
                ?? throw new InvalidOperationException("No service provider on the request.");
            var guard = services.GetRequiredService<ToolCallGuard>();
            return await guard.InvokeAsync(
                request.Params!.Name,
                request.Params.Arguments,
                request.Server.SessionId,
                ct => next(request, ct),
                cancellationToken);
        }));

        return builder;
    }

    internal static InfraLensOptions BindOptions(IConfigurationSection section)
    {
        var options = section.Get<InfraLensOptions>() ?? new InfraLensOptions();
        ReplaceArrays(options, section);
        return options;
    }

    /// <summary>
    /// The configuration binder appends configured array items to a property's default array instead of replacing it,
    /// so an allowlist could never be narrowed from config (and defaults showed up twice). A configured array wins.
    /// </summary>
    private static void ReplaceArrays(InfraLensOptions options, IConfigurationSection section)
    {
        foreach (var property in typeof(InfraLensOptions).GetProperties().Where(p => p.PropertyType == typeof(string[])))
        {
            var child = section.GetSection(property.Name);
            if (child.GetChildren().Any())
            {
                property.SetValue(options, child.Get<string[]>() ?? []);
            }
        }
    }
}
