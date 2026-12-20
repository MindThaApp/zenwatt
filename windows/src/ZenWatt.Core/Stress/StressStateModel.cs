using System.Globalization;

namespace ZenWatt.Core.Stress;

public enum StressState
{
    Hidden,
    NotSetUp,
    FolderInvalid,
    ProgramMissing,
    OtherTestRunning,
    Ready,
    Preparing,
    Running,
    Stopping,
    Passed,
    ErrorsFound,
    StoppedByUser,
    Failed,
    CrashedDuringTest,
}

public enum StressAction
{
    None,
    ChooseFolder,
    CheckAgain,
    StartTest,
    StopTest,
    CopyResults,
}

/// <summary>Facts the stability-test panel is drawn from.</summary>
public sealed record StressInputs(
    bool CpuSupported,
    CoreCyclerInstall? Install,
    StressOptions Options,
    IReadOnlyList<string> OtherPrograms,
    bool Preparing,
    bool Running,
    bool Stopping,
    StressProgress Progress,
    RunOutcome? LastOutcome,
    string? LastDetail,
    int CoreCount);

public sealed record StressView(StressState State, Severity Severity, string Status, StressAction Primary, string PrimaryLabel, bool CanChangeOptions, bool CanStart, bool ShowsResults);

/// <summary>The one state model for the stability-test panel. Each state has its own status line and one primary action.</summary>
public static class StressStateModel
{
    public static StressView Evaluate(StressInputs i)
    {
        if (!i.CpuSupported)
            return View(StressState.Hidden, Severity.Info, string.Empty, StressAction.None);

        if (i.Stopping)
            return View(StressState.Stopping, Severity.Info, "Stopping the test and closing the test program…", StressAction.None, results: true);

        if (i.Preparing)
            return View(StressState.Preparing, Severity.Info, "Copying CoreCycler into ZenWatt's work folder…", StressAction.None);

        if (i.Running)
            return View(StressState.Running, Severity.Info, RunningText(i), StressAction.StopTest, results: true);

        // A finished, stopped, failed or crashed run stays on screen until the next start.
        switch (i.LastOutcome)
        {
            case RunOutcome.Interrupted:
                return View(StressState.CrashedDuringTest, Severity.Error,
                    $"The last test did not finish. {i.LastDetail ?? "It ended without ZenWatt seeing it end."} Your BIOS values were not changed by the test.",
                    StressAction.CopyResults, options: true, start: CanStart(i), results: true);
            case RunOutcome.Failed:
                return View(StressState.Failed, Severity.Error, $"CoreCycler stopped with a problem: {i.LastDetail ?? "no reason given"}", StressAction.CopyResults, options: true, start: CanStart(i), results: true);
            case RunOutcome.StoppedByUser:
                return View(StressState.StoppedByUser, Severity.Warning,
                    $"You stopped the test. {Plural(i.Progress.PassedCount, "core")} passed before that{ErrorsSuffix(i.Progress)}.",
                    CanStart(i) ? StressAction.StartTest : StressAction.CopyResults, options: true, start: CanStart(i), results: true);
            case RunOutcome.Finished when i.Progress.ErrorCores.Any():
                return View(StressState.ErrorsFound, Severity.Warning,
                    $"Errors on {CoreList(i.Progress.ErrorCores)}; {Plural(i.Progress.PassedCount, "other core")} passed. These cores are not stable at the BIOS Curve Optimizer values.",
                    StressAction.CopyResults, options: true, start: CanStart(i), results: true);
            case RunOutcome.Finished:
                return View(StressState.Passed, Severity.Success,
                    $"All {Plural(i.Progress.PassedCount, "core")} passed {ProgramName(i.Options.Program)} for {i.Options.MinutesPerCore} min each{(i.Progress.WheaSeen ? ", with a WHEA warning on another core" : string.Empty)}.",
                    StressAction.CopyResults, options: true, start: CanStart(i), results: true);
        }

        if (i.Install is null)
            return View(StressState.NotSetUp, Severity.Info,
                "ZenWatt tests each core with your own copy of CoreCycler. Choose the folder where you unpacked it.",
                StressAction.ChooseFolder);

        if (!i.Install.IsUsable)
            return View(StressState.FolderInvalid, Severity.Warning, $"{i.Install.Folder} cannot be used: {i.Install.Problem}.", StressAction.ChooseFolder);

        if (!i.Install.Has(i.Options.Program))
            return View(StressState.ProgramMissing, Severity.Warning,
                $"{ProgramName(i.Options.Program)} is not in this CoreCycler folder. Choose another test program.",
                StressAction.None, options: true);

        if (i.OtherPrograms.Count > 0)
            return View(StressState.OtherTestRunning, Severity.Warning,
                $"Another stress test is running ({string.Join(", ", i.OtherPrograms)}). Close it first; two tests at once give wrong results.",
                StressAction.CheckAgain, options: true);

        return View(StressState.Ready, Severity.Info,
            $"Ready: {ProgramName(i.Options.Program)} on {Plural(i.CoreCount, "core")}, {i.Options.MinutesPerCore} min each, about {Duration(i)}. The CPU runs hot; you can stop at any time. BIOS values are only read, never changed.",
            StressAction.StartTest, options: true, start: true);
    }

    private static bool CanStart(StressInputs i) =>
        i.Install is { IsUsable: true } inst && inst.Has(i.Options.Program) && i.OtherPrograms.Count == 0;

    private static string RunningText(StressInputs i)
    {
        StressProgress p = i.Progress;
        if (p.CurrentCore is not { } core)
            return "Starting CoreCycler…";
        string of = p.CoreCount > 0 ? $" ({p.CoreIndex} of {p.CoreCount})" : string.Empty;
        string errors = p.ErrorCores.Any() ? $" Errors so far on {CoreList(p.ErrorCores)}." : " No errors so far.";
        return $"Testing core {core}{of} with {ProgramName(i.Options.Program)}.{errors}";
    }

    private static string ErrorsSuffix(StressProgress p) => p.ErrorCores.Any() ? $", errors on {CoreList(p.ErrorCores)}" : string.Empty;

    public static string ProgramName(StressProgram p) => p == StressProgram.Prime95 ? "Prime95" : "y-cruncher";

    public static string CoreList(IEnumerable<int> cores)
    {
        var list = cores.OrderBy(c => c).ToList();
        return (list.Count == 1 ? "core " : "cores ") + string.Join(", ", list);
    }

    public static string Plural(int n, string word) => n.ToString(CultureInfo.CurrentCulture) + " " + word + (n == 1 ? string.Empty : "s");

    private static string Duration(StressInputs i)
    {
        // CoreCycler waits about 10 s between cores and needs a little time to start each test program.
        var total = TimeSpan.FromMinutes(i.CoreCount * i.Options.MinutesPerCore) + TimeSpan.FromSeconds(i.CoreCount * 15);
        return total.TotalHours >= 1 ? $"{(int)total.TotalHours} h {total.Minutes} min" : $"{Math.Ceiling(total.TotalMinutes)} min";
    }

    public static string Label(StressAction a) => a switch
    {
        StressAction.ChooseFolder => "Choose CoreCycler folder",
        StressAction.CheckAgain => "Check again",
        StressAction.StartTest => "Start test",
        StressAction.StopTest => "Stop test",
        StressAction.CopyResults => "Copy results",
        _ => string.Empty,
    };

    private static StressView View(StressState s, Severity sev, string status, StressAction primary, bool options = false, bool start = false, bool results = false) =>
        new(s, sev, status, primary, Label(primary), options, start, results);
}
