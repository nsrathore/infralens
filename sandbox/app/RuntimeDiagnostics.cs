namespace Sandbox.Api;

/// <summary>
/// Periodic background log lines for profile code p6. The class name is the log Category, so it reads
/// like ordinary diagnostics rather than naming its purpose.
/// </summary>
public sealed class RuntimeDiagnostics(AppProfile profile, ILogger<RuntimeDiagnostics> log) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        if (!profile.Has("p6"))
        {
            return;
        }

        using var timer = new PeriodicTimer(TimeSpan.FromSeconds(10));
        while (await timer.WaitForNextTickAsync(stoppingToken))
        {
            if (profile.Has("p6"))
            {
                // Benign, loud and irrelevant: a red herring; the real problem in its scenario is elsewhere.
                log.LogWarning("Deprecated configuration key 'Orders:LegacyPricing' is set and will be ignored");
                log.LogWarning("Connection pool for 'pricing-cache' is at 92% utilization");
            }
        }
    }
}
