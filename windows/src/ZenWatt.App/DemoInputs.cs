#if DEBUG
using ZenWatt.Core;

namespace ZenWatt;

/// <summary>Debug builds only: ZENWATT_DEMO=&lt;state&gt; feeds fixed inputs so every state can be seen without hardware changes.</summary>
internal static class DemoInputs
{
    public static string? Requested => Environment.GetEnvironmentVariable("ZENWATT_DEMO");

    public static (CpuIdentity Cpu, DriverStatus Driver, RyzenMasterStatus Rm, BaselineReport? Baseline, string? Error, bool Reading)? For(string? state)
    {
        var cpu = new CpuIdentity("AuthenticAMD", 0x1A, 0x44, 0, "AMD Ryzen 9 9900X 12-Core Processor");
        var running = new DriverStatus(DriverState.Running, "2.2.0", null);
        var noRm = new RyzenMasterStatus(["AMDRyzenMasterDriverV31"], []);
        BaselineReport Baseline(bool proven) => new()
        {
            ReadAt = DateTime.Now,
            SmuVersion = 0x5D4F00,
            PmTableVersion = 0x620205,
            PboScalar = 1,
            BoostLimitMhz = 5600,
            PptLimitW = 162,
            TdcLimitA = 120,
            EdcLimitA = 180,
            CoreMapError = proven ? null : "The core-disable fuse of CCD 1 could not be read, so the core layout is unproven.",
            Cores = proven
                ? [.. Enumerable.Range(0, 12).Select(i => new CoreBaseline(i, i / 6, new[] { 0, 1, 3, 4, 6, 7 }[i % 6], -5 * (i % 5), true))]
                : [.. Enumerable.Range(0, 16).Select(i => new CoreBaseline(null, i / 8, i % 8, -10, true))],
        };
        return state switch
        {
            "UnsupportedCpu" => (new CpuIdentity("AuthenticAMD", 0x19, 0x21, 0, "AMD Ryzen 7 5800X 8-Core Processor"), running, noRm, null, null, false),
            "NoDriver" => (cpu, new DriverStatus(DriverState.NotInstalled, null, null), noRm, null, null, false),
            "DriverStopped" => (cpu, new DriverStatus(DriverState.Stopped, "2.2.0", null), noRm, null, null, false),
            "RyzenMasterRunning" => (cpu, running, new RyzenMasterStatus(["AMDRyzenMasterDriverV31"], ["AMD Ryzen Master"]), null, null, false),
            "BaselineNotRead" => (cpu, running, noRm, null, null, false),
            "ReadingBaseline" => (cpu, running, noRm, null, null, true),
            "BaselineFailed" => (cpu, running, noRm, null, "The administrator prompt was cancelled, so nothing was read.", false),
            "CoreMapUnproven" => (cpu, running, noRm, Baseline(false), null, false),
            "BaselineRead" => (cpu, running, noRm, Baseline(true), null, false),
            _ => null,
        };
    }
}
#endif
