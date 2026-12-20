using ZenWatt.Core;

namespace ZenWatt.Core.Tests;

public class StateModelTests
{
    private static readonly CpuIdentity Zen5 = new("AuthenticAMD", 0x1A, 0x44, 0, "AMD Ryzen 9 9900X 12-Core Processor");
    private static readonly DriverStatus Running = new(DriverState.Running, "2.2.0", null);
    private static readonly RyzenMasterStatus NoRm = new([], []);
    private static readonly BaselineReport Proven = new() { ReadAt = new DateTime(2026, 12, 21, 10, 0, 0), Cores = [new CoreBaseline(0, 0, 0, -10, true)] };
    private static readonly BaselineReport Unproven = new() { Cores = [new CoreBaseline(null, 0, 0, -10, true)], CoreMapError = "CCD 0 fuse unreadable." };

    private static StateInputs Ok(BaselineReport? b = null) => new(Zen5, Running, NoRm, false, b, null);

    public static TheoryData<StateInputs, AppState, PrimaryAction, bool> Cases => new()
    {
        { new StateInputs(null, null, null, false, null, null), AppState.Detecting, PrimaryAction.None, false },
        { Ok() with { Cpu = new CpuIdentity("GenuineIntel", 6, 0xB7, 1, "Intel") }, AppState.UnsupportedCpu, PrimaryAction.CopyDetails, false },
        { Ok() with { Cpu = new CpuIdentity("AuthenticAMD", 0x19, 0x21, 0, "Ryzen 7 5800X") }, AppState.UnsupportedCpu, PrimaryAction.CopyDetails, false },
        { Ok() with { Driver = new DriverStatus(DriverState.NotInstalled, null, null) }, AppState.NoDriver, PrimaryAction.GetPawnIo, false },
        { Ok() with { Driver = new DriverStatus(DriverState.Stopped, "2.2.0", null) }, AppState.DriverStopped, PrimaryAction.StartPawnIo, false },
        { Ok() with { RyzenMaster = new RyzenMasterStatus(["AMDRyzenMasterDriverV26"], ["AMD Ryzen Master"]) }, AppState.RyzenMasterRunning, PrimaryAction.CheckAgain, false },
        { Ok(), AppState.BaselineNotRead, PrimaryAction.ReadBaseline, true },
        { Ok() with { Reading = true }, AppState.ReadingBaseline, PrimaryAction.None, false },
        { Ok() with { ReadError = "PawnIO refused the module." }, AppState.BaselineFailed, PrimaryAction.TryAgain, true },
        { Ok(Unproven), AppState.CoreMapUnproven, PrimaryAction.CopyDetails, true },
        { Ok(Proven), AppState.BaselineRead, PrimaryAction.CopyReport, true },
        { Ok(Proven) with { Session = SessionPhase.Testing, SessionDetail = "Core 7 at -18" }, AppState.Testing, PrimaryAction.Pause, false },
        { Ok(Proven) with { Session = SessionPhase.CrashRecovered }, AppState.CrashRecovered, PrimaryAction.ResumeTuning, false },
        { Ok(Proven) with { Session = SessionPhase.Done }, AppState.Done, PrimaryAction.UseAtStartup, false },
    };

    [Theory]
    [MemberData(nameof(Cases))]
    public void EachStateHasOnePrimaryAndOnlyWorkingControls(StateInputs inputs, AppState state, PrimaryAction primary, bool canRead)
    {
        StateView v = AppStateModel.Evaluate(inputs);
        Assert.Equal(state, v.State);
        Assert.Equal(primary, v.Primary);
        Assert.Equal(canRead, v.CanReadBaseline);
        Assert.False(string.IsNullOrWhiteSpace(v.Status));
        Assert.Equal(primary == PrimaryAction.None, string.IsNullOrEmpty(v.PrimaryLabel));
    }

    [Fact]
    public void NoTwoStatesShareAStatusLine()
    {
        var statuses = Cases.Select(row => AppStateModel.Evaluate((StateInputs)row[0]))
            .GroupBy(v => v.State)
            .Select(g => g.First().Status)
            .ToList();
        Assert.Equal(statuses.Count, statuses.Distinct().Count());
    }

    [Fact]
    public void RyzenMasterInstalledButClosedDoesNotBlock()
    {
        StateView v = AppStateModel.Evaluate(Ok() with { RyzenMaster = new RyzenMasterStatus(["AMDRyzenMasterDriverV26"], []) });
        Assert.Equal(AppState.BaselineNotRead, v.State);
    }

    [Theory]
    [InlineData("AMD Ryzen Master", true)]
    [InlineData("AMDRyzenMasterDriverV26", true)]
    [InlineData("explorer", false)]
    public void RecognisesRyzenMasterProcess(string name, bool expected) => Assert.Equal(expected, Probes.IsRyzenMasterProcess(name));

    [Fact]
    public void ReportNamesStateBaselineAndAdvice()
    {
        StateView v = AppStateModel.Evaluate(Ok(Proven));
        var events = new List<StabilityEvent> { new(DateTime.Now, StabilityEventKind.Bugcheck, 1001, EventHistory.BugcheckProvider, 0x133, null, "Bugcheck") };
        string text = ReportText.Build(v, Zen5, Running, new RyzenMasterStatus(["AMDRyzenMasterDriverV26"], []), Proven, events);
        Assert.Contains("BaselineRead", text);
        Assert.Contains("CO -10", text);
        Assert.Contains("DPC_WATCHDOG_VIOLATION", text);
        Assert.Contains("Consider removing it", text);
    }
}
