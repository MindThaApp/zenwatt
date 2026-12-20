using System.Globalization;
using System.Text;

namespace ZenWatt.Core.Stress;

/// <summary>Plain-text results of a stability test, for the results box and the clipboard.</summary>
public static class StressReport
{
    /// <summary>One line per core. A core still marked as testing after the run ended did not finish.</summary>
    public static string CoreLine(CoreResult r, bool running = true) => r.Outcome switch
    {
        CoreOutcome.Passed => $"Core {r.Core,2}: passed",
        CoreOutcome.Testing => running ? $"Core {r.Core,2}: testing…" : $"Core {r.Core,2}: under test when the run ended, no result",
        CoreOutcome.Error => $"Core {r.Core,2}: ERROR{(r.Detail is null ? string.Empty : " - " + r.Detail)}",
        _ => $"Core {r.Core,2}: not tested yet",
    };

    public static string Build(StressView view, StressOptions options, CoreCyclerInstall? install, StressRunRecord? run, StressProgress progress)
    {
        var sb = new StringBuilder();
        sb.AppendLine("ZenWatt stability test");
        sb.AppendLine($"Status: {view.Status}");
        sb.AppendLine($"Test: {StressStateModel.ProgramName(options.Program)}, {options.MinutesPerCore} min per core, one pass");
        if (install is not null)
            sb.AppendLine($"CoreCycler {install.Version ?? "(version unknown)"} from {install.Folder}");
        if (run is not null)
        {
            sb.AppendLine($"Started: {run.StartedAt.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture)}" +
                (run.EndedAt is { } end ? $", ended {end.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture)} ({run.Outcome})" : string.Empty));
            if (run.LogPath is not null)
                sb.AppendLine($"CoreCycler log: {run.LogPath}");
        }
        if (progress.FatalError is not null)
            sb.AppendLine($"CoreCycler error: {progress.FatalError}");
        if (progress.WheaSeen)
            sb.AppendLine("A WHEA record was logged during the test (see the event history).");
        sb.AppendLine();
        bool running = view.State is StressState.Running or StressState.Stopping;
        foreach (CoreResult r in progress.Cores)
            sb.AppendLine(CoreLine(r, running));
        return sb.ToString();
    }
}
