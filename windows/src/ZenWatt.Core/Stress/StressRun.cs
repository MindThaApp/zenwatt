using System.Diagnostics;
using System.Text.Json;

namespace ZenWatt.Core.Stress;

public enum RunOutcome
{
    Running,
    Finished,
    StoppedByUser,
    Failed,
    Interrupted,
}

/// <summary>ZenWatt's own record of one stability test, kept so a crash during a test is found on the next start.</summary>
public sealed record StressRunRecord(
    DateTime StartedAt,
    StressProgram Program,
    int MinutesPerCore,
    string? CoreCyclerVersion,
    string Workspace,
    int ProcessId,
    string? LogPath = null,
    DateTime? EndedAt = null,
    RunOutcome Outcome = RunOutcome.Running,
    string? Detail = null)
{
    private static readonly JsonSerializerOptions Json = new() { WriteIndented = true, Converters = { new System.Text.Json.Serialization.JsonStringEnumConverter() } };

    public string ToJson() => JsonSerializer.Serialize(this, Json);

    public static StressRunRecord? FromJson(string text)
    {
        try { return JsonSerializer.Deserialize<StressRunRecord>(text, Json); }
        catch (JsonException) { return null; }
    }
}

/// <summary>Run records in ZenWatt's own data folder: one new file per run, never a user file.</summary>
public static class StressRuns
{
    public static string Folder => Path.Combine(DataFolder.Root, "stress");

    public static string NewPath(DateTime now, string? folder = null)
    {
        string stem = Path.Combine(folder ?? Folder, $"run-{now:yyyyMMdd-HHmmss}");
        string path = stem + ".json";
        for (int n = 2; File.Exists(path); n++)
            path = $"{stem} ({n}).json";
        return path;
    }

    public static void Save(string path, StressRunRecord record, string? folder = null)
    {
        string f = Path.GetFullPath(folder ?? Folder);
        if (!StressWorkspace.IsInside(f, path) || !path.EndsWith(".json", StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException($"Refused to write a run record outside {f}.");
        Directory.CreateDirectory(f);
        File.WriteAllText(path, record.ToJson());
    }

    public static (string Path, StressRunRecord Record)? Latest(string? folder = null)
    {
        string f = folder ?? Folder;
        if (!Directory.Exists(f))
            return null;
        foreach (FileInfo file in new DirectoryInfo(f).GetFiles("run-*.json").OrderByDescending(x => x.LastWriteTimeUtc))
            if (StressRunRecord.FromJson(File.ReadAllText(file.FullName)) is { } r)
                return (file.FullName, r);
        return null;
    }

    /// <summary>
    /// A run still marked Running whose process is gone ended without ZenWatt seeing it: the PC crashed, restarted
    /// or ZenWatt was closed. The events after its start say which.
    /// </summary>
    public static string? DescribeInterruption(StressRunRecord run, IReadOnlyList<StabilityEvent> events, StressProgress progress)
    {
        var after = events.Where(e => e.Time >= run.StartedAt).OrderBy(e => e.Time).ToList();
        string where = progress.CurrentCore is { } c ? $" while core {c} was under test" : string.Empty;
        StabilityEvent? bug = after.FirstOrDefault(e => e.Kind == StabilityEventKind.Bugcheck);
        if (bug is not null)
            return $"Windows crashed at {bug.Time:t}{where} ({bug.Summary}).";
        StabilityEvent? power = after.FirstOrDefault(e => e.Kind is StabilityEventKind.UnexpectedPowerLoss or StabilityEventKind.UnexpectedShutdown);
        if (power is not null)
            return $"The PC restarted without shutting down at {power.Time:t}{where}.";
        return null;
    }

    public static bool IsAlive(int pid, DateTime startedAt)
    {
        try
        {
            using Process p = Process.GetProcessById(pid);
            // Process ids are reused; a process that started after the run did is not ours.
            return !p.HasExited && p.StartTime <= startedAt.AddSeconds(30);
        }
        catch (Exception e) when (e is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            return false;
        }
    }
}
