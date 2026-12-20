namespace ZenWatt.Core;

/// <summary>Every state the main screen can be in. Testing, CrashRecovered and Done come from tuning sessions (slice 3).</summary>
public enum AppState
{
    Detecting,
    UnsupportedCpu,
    NoDriver,
    DriverStopped,
    RyzenMasterRunning,
    BaselineNotRead,
    ReadingBaseline,
    BaselineFailed,
    CoreMapUnproven,
    BaselineRead,
    Testing,
    CrashRecovered,
    Done,
}

public enum PrimaryAction
{
    None,
    GetPawnIo,
    StartPawnIo,
    CopyDetails,
    CheckAgain,
    ReadBaseline,
    TryAgain,
    CopyReport,
    Pause,
    ResumeTuning,
    UseAtStartup,
}

public enum Severity
{
    Info,
    Success,
    Warning,
    Error,
}

/// <summary>Tuning session facts; always None in the read-only build.</summary>
public enum SessionPhase
{
    None,
    Testing,
    CrashRecovered,
    Done,
}

public sealed record StateInputs(
    CpuIdentity? Cpu,
    DriverStatus? Driver,
    RyzenMasterStatus? RyzenMaster,
    bool Reading,
    BaselineReport? Baseline,
    string? ReadError,
    SessionPhase Session = SessionPhase.None,
    string? SessionDetail = null);

/// <summary>What the screen shows in a state: one status line, one primary action, and which controls work now.</summary>
public sealed record StateView(AppState State, Severity Severity, string Status, PrimaryAction Primary, string PrimaryLabel, bool CanReadBaseline, bool ShowsBaseline);

/// <summary>
/// The one state model for the main screen. Each state names its real cause; no two causes share a status line.
/// Only the controls that work in a state are enabled (CanReadBaseline), the rest are hidden or explain why.
/// </summary>
public static class AppStateModel
{
    public static StateView Evaluate(StateInputs i)
    {
        if (i.Cpu is null || i.Driver is null || i.RyzenMaster is null)
            return View(AppState.Detecting, Severity.Info, "Checking the processor, the PawnIO driver and Ryzen Master…", PrimaryAction.None);

        if (!i.Cpu.IsSupported)
        {
            string why = i.Cpu.Generation switch
            {
                CpuGeneration.NotAmd => $"{i.Cpu.Brand} is not an AMD processor, so it has no Curve Optimizer.",
                _ => $"{i.Cpu.Brand} ({i.Cpu.FamilyText}) is not a Zen 4 or Zen 5 desktop processor, which this version supports.",
            };
            return View(AppState.UnsupportedCpu, Severity.Error, why, PrimaryAction.CopyDetails);
        }

        if (i.Driver.State == DriverState.NotInstalled)
            return View(AppState.NoDriver, Severity.Warning, "The PawnIO driver is not installed, so the BIOS Curve Optimizer values cannot be read.", PrimaryAction.GetPawnIo);
        if (i.Driver.State == DriverState.Stopped)
            return View(AppState.DriverStopped, Severity.Warning, "The PawnIO driver is installed but its service is stopped.", PrimaryAction.StartPawnIo);

        switch (i.Session)
        {
            case SessionPhase.CrashRecovered:
                return View(AppState.CrashRecovered, Severity.Warning, i.SessionDetail ?? "A crash ended the last session. Its change was rolled back and nothing was applied this boot.", PrimaryAction.ResumeTuning, showsBaseline: true);
        }

        if (i.RyzenMaster.Running)
            return View(AppState.RyzenMasterRunning, Severity.Warning, $"Ryzen Master is running ({string.Join(", ", i.RyzenMaster.RunningProcesses)}). Close it to read the SMU; both cannot use it at once.", PrimaryAction.CheckAgain, showsBaseline: i.Baseline is not null);

        switch (i.Session)
        {
            case SessionPhase.Testing:
                return View(AppState.Testing, Severity.Info, i.SessionDetail ?? "Testing.", PrimaryAction.Pause, showsBaseline: true);
            case SessionPhase.Done:
                return View(AppState.Done, Severity.Success, i.SessionDetail ?? "Every core is confirmed.", PrimaryAction.UseAtStartup, showsBaseline: true);
        }

        if (i.Reading)
            return View(AppState.ReadingBaseline, Severity.Info, "Reading the BIOS Curve Optimizer and PBO values (read-only)…", PrimaryAction.None, showsBaseline: i.Baseline is not null);

        if (i.ReadError is not null)
            return View(AppState.BaselineFailed, Severity.Error, $"Reading the baseline failed: {i.ReadError}", PrimaryAction.TryAgain, canRead: true, showsBaseline: i.Baseline is not null);

        if (i.Baseline is null)
            return View(AppState.BaselineNotRead, Severity.Info, "Ready. The BIOS Curve Optimizer and PBO values have not been read yet.", PrimaryAction.ReadBaseline, canRead: true);

        if (!i.Baseline.CoreMapProven)
            return View(AppState.CoreMapUnproven, Severity.Warning, $"Values were read by SMU slot, but the core layout is unproven: {i.Baseline.CoreMapError ?? "no cores were mapped."}", PrimaryAction.CopyDetails, canRead: true, showsBaseline: true);

        return View(AppState.BaselineRead, Severity.Success, $"Baseline read {i.Baseline.ReadAt:g}: {i.Baseline.Cores.Count} cores, values as the BIOS set them.", PrimaryAction.CopyReport, canRead: true, showsBaseline: true);
    }

    public static string Label(PrimaryAction action) => action switch
    {
        PrimaryAction.GetPawnIo => "Get PawnIO",
        PrimaryAction.StartPawnIo => "Start PawnIO",
        PrimaryAction.CopyDetails => "Copy details",
        PrimaryAction.CheckAgain => "Check again",
        PrimaryAction.ReadBaseline => "Read BIOS baseline",
        PrimaryAction.TryAgain => "Try again",
        PrimaryAction.CopyReport => "Copy report",
        PrimaryAction.Pause => "Pause",
        PrimaryAction.ResumeTuning => "Resume tuning",
        PrimaryAction.UseAtStartup => "Use at startup",
        _ => string.Empty,
    };

    private static StateView View(AppState state, Severity severity, string status, PrimaryAction primary, bool canRead = false, bool showsBaseline = false) =>
        new(state, severity, status, primary, Label(primary), canRead, showsBaseline);
}
