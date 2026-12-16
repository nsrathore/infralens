using System.ComponentModel;
using Amazon.ApplicationAutoScaling;
using Amazon.ApplicationAutoScaling.Model;
using Amazon.ECS;
using Amazon.ECS.Model;
using InfraLens.Server.Safety;
using Amazon.Runtime;
using ModelContextProtocol;
using ModelContextProtocol.Server;

namespace InfraLens.Server.Tools;

public sealed record DeploymentInfo(
    string? Id, string? Status, string? RolloutState, string? RolloutStateReason, string? TaskDefinition,
    int Desired, int Running, int Pending, int FailedTasks, DateTime? CreatedAt, DateTime? UpdatedAt);

public sealed record ServiceEventInfo(DateTime? At, string? Message);

/// <summary>Application Auto Scaling limits on the service's desired count. Note says why they are missing.</summary>
public sealed record AutoscalingInfo(int? MinCapacity, int? MaxCapacity, string? Note);

public sealed record ServiceHealth(
    string Service, string? Status, int Desired, int Running, int Pending, string? TaskDefinition,
    bool CircuitBreakerEnabled, bool CircuitBreakerRollback, int? HealthCheckGracePeriodSeconds,
    AutoscalingInfo Autoscaling,
    IReadOnlyList<DeploymentInfo> Deployments, IReadOnlyList<ServiceEventInfo> RecentEvents);

public sealed record ContainerExit(string? Name, int? ExitCode, string? Reason, string? LastStatus);

public sealed record StoppedTask(
    string? TaskId, string? TaskDefinition, string? StopCode, string? StoppedReason, DateTime? StartedAt,
    DateTime? StoppedAt, string? CapacityProvider, IReadOnlyList<ContainerExit> Containers);

/// <summary>A secret's env var name and the Secrets Manager / SSM reference it resolves from. Never the value.</summary>
public sealed record SecretRef(string Name, string? ValueFrom);

public sealed record ContainerSpec(
    string? Name, string? Image, int? Cpu, int? MemoryHardMiB, int? MemorySoftMiB,
    IReadOnlyList<string> EnvVarNames, IReadOnlyDictionary<string, string> SafeEnvValues,
    IReadOnlyList<SecretRef> SecretRefs, IReadOnlyList<string>? HealthCheck,
    IReadOnlyList<int> ContainerPorts);

public sealed record TaskDefinitionSummary(
    string? Arn, string? Family, int? Revision, string? Cpu, string? Memory, string? TaskRoleArn,
    IReadOnlyList<ContainerSpec> Containers);

[McpServerToolType]
public sealed class EcsTools(IAmazonECS ecs, IAmazonApplicationAutoScaling autoscaling, ScopeGuard scope)
{
    [McpServerTool(Name = "ecs_service_health", Title = "ECS service health",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("Desired/running/pending counts, health check grace period, autoscaling min/max capacity, active and recent deployments with rollout state, and the latest service events for one ECS service. Use first when a service looks unhealthy.")]
    public async Task<ServiceHealth> DescribeService(
        [Description("Service name, e.g. infralens-api")] string service,
        [Description("How many recent service events to include (1-25).")] int events = 10,
        CancellationToken cancellationToken = default)
    {
        scope.Service(service);
        var scalingTask = DescribeAutoscalingAsync(service, cancellationToken);
        var response = await ecs.DescribeServicesAsync(
            new DescribeServicesRequest { Cluster = scope.Cluster, Services = [service] }, cancellationToken);
        var scaling = await scalingTask;

        var svc = (response.Services ?? []).FirstOrDefault()
            ?? throw new McpException($"Service '{service}' not found in cluster '{scope.Cluster}'.");

        var breaker = svc.DeploymentConfiguration?.DeploymentCircuitBreaker;
        return new ServiceHealth(
            svc.ServiceName,
            svc.Status,
            svc.DesiredCount ?? 0,
            svc.RunningCount ?? 0,
            svc.PendingCount ?? 0,
            ShortArn(svc.TaskDefinition),
            breaker?.Enable ?? false,
            breaker?.Rollback ?? false,
            svc.HealthCheckGracePeriodSeconds,
            scaling,
            (svc.Deployments ?? []).Select(d => new DeploymentInfo(
                d.Id, d.Status, d.RolloutState?.Value, d.RolloutStateReason, ShortArn(d.TaskDefinition),
                d.DesiredCount ?? 0, d.RunningCount ?? 0, d.PendingCount ?? 0, d.FailedTasks ?? 0,
                d.CreatedAt, d.UpdatedAt)).ToList(),
            (svc.Events ?? []).Take(Math.Clamp(events, 1, 25))
                .Select(e => new ServiceEventInfo(e.CreatedAt, e.Message)).ToList());
    }

    [McpServerTool(Name = "ecs_stopped_tasks", Title = "Recently stopped tasks",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("Recently stopped tasks for a service with stop code, stopped reason and each container's exit code. Explains crash loops, OOM kills (exit 137), failed health checks and image pull errors. ECS keeps stopped tasks for about an hour.")]
    public async Task<IReadOnlyList<StoppedTask>> ListStoppedTasks(
        [Description("Service name, e.g. infralens-api")] string service,
        [Description("Maximum tasks to return (1-20).")] int limit = 10,
        CancellationToken cancellationToken = default)
    {
        scope.Service(service);
        var list = await ecs.ListTasksAsync(new ListTasksRequest
        {
            Cluster = scope.Cluster,
            ServiceName = service,
            DesiredStatus = DesiredStatus.STOPPED,
            MaxResults = Math.Clamp(limit, 1, 20),
        }, cancellationToken);

        var arns = list.TaskArns ?? [];
        if (arns.Count == 0)
        {
            return [];
        }

        var described = await ecs.DescribeTasksAsync(
            new DescribeTasksRequest { Cluster = scope.Cluster, Tasks = arns }, cancellationToken);

        return (described.Tasks ?? [])
            .OrderByDescending(t => t.StoppedAt)
            .Select(t => new StoppedTask(
                t.TaskArn?.Split('/').Last(),
                ShortArn(t.TaskDefinitionArn),
                t.StopCode?.Value,
                t.StoppedReason,
                t.StartedAt,
                t.StoppedAt,
                t.CapacityProviderName,
                (t.Containers ?? []).Select(c => new ContainerExit(c.Name, c.ExitCode, c.Reason, c.LastStatus)).ToList()))
            .ToList();
    }

    [McpServerTool(Name = "ecs_task_definition", Title = "Task definition summary",
        ReadOnly = true, Destructive = false, Idempotent = true, OpenWorld = false)]
    [ToolTier(ToolTier.Read)]
    [Description("Image, CPU/memory, health check, ports, the NAMES of all environment variables, the VALUES of an approved list of plain settings (safeEnvValues, e.g. PORT, QUEUE_URL), and each secret's name with the ARN it points to (secretRefs) for a task definition. Other values and secret values are never returned. Compare two revisions to see what a deployment changed.")]
    public async Task<TaskDefinitionSummary> DescribeTaskDefinition(
        [Description("Family, family:revision, or ARN, e.g. infralens-api:7")] string taskDefinition,
        CancellationToken cancellationToken = default)
    {
        scope.TaskDefinition(taskDefinition);
        var response = await ecs.DescribeTaskDefinitionAsync(
            new DescribeTaskDefinitionRequest { TaskDefinition = taskDefinition }, cancellationToken);
        var td = response.TaskDefinition ?? throw new McpException($"Task definition '{taskDefinition}' not found.");

        return new TaskDefinitionSummary(
            td.TaskDefinitionArn, td.Family, td.Revision, td.Cpu, td.Memory, td.TaskRoleArn,
            (td.ContainerDefinitions ?? []).Select(c => new ContainerSpec(
                c.Name, c.Image, c.Cpu, c.Memory, c.MemoryReservation,
                (c.Environment ?? []).Select(e => e.Name).OfType<string>().Order(StringComparer.Ordinal).ToList(),
                (c.Environment ?? []).Where(e => e.Name is not null && scope.IsSafeEnvVar(e.Name))
                    .GroupBy(e => e.Name!, StringComparer.Ordinal)
                    .ToDictionary(g => g.Key, g => g.Last().Value ?? "", StringComparer.Ordinal),
                (c.Secrets ?? []).Where(s => s.Name is not null)
                    .Select(s => new SecretRef(s.Name, s.ValueFrom)).OrderBy(s => s.Name, StringComparer.Ordinal).ToList(),
                c.HealthCheck?.Command,
                (c.PortMappings ?? []).Select(p => p.ContainerPort ?? 0).ToList())).ToList());
    }

    /// <summary>
    /// Best effort: a missing scalable target or a failed call becomes a note, so service health still answers.
    /// </summary>
    private async Task<AutoscalingInfo> DescribeAutoscalingAsync(string service, CancellationToken cancellationToken)
    {
        try
        {
            var response = await autoscaling.DescribeScalableTargetsAsync(new DescribeScalableTargetsRequest
            {
                ServiceNamespace = ServiceNamespace.Ecs,
                ResourceIds = [$"service/{scope.Cluster}/{service}"],
                ScalableDimension = ScalableDimension.EcsServiceDesiredCount,
            }, cancellationToken);

            var target = (response.ScalableTargets ?? []).FirstOrDefault();
            return target is null
                ? new AutoscalingInfo(null, null, "No scalable target registered: autoscaling is not configured.")
                : new AutoscalingInfo(target.MinCapacity, target.MaxCapacity, null);
        }
        catch (AmazonServiceException ex)
        {
            return new AutoscalingInfo(null, null, $"Could not read autoscaling: AWS {ex.ErrorCode}.");
        }
    }

    private static string? ShortArn(string? arn) => arn?.Split('/').Last();
}
