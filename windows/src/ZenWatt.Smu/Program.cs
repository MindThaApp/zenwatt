using ZenWatt.Core;

namespace ZenWatt.Smu;

/// <summary>
/// Elevated, read-only helper. Usage: <c>ZenWatt.Smu.exe read-baseline --out &lt;new .json in the baseline folder&gt;</c>.
/// Exit codes: 0 read, 1 bad arguments, 2 refused (unsupported CPU, Ryzen Master running), 3 read failed.
/// The report file is created new; an existing file is never replaced.
/// </summary>
internal static class Program
{
    private const string RyzenSmuModule = "LibreHardwareMonitor.Resources.PawnIo.RyzenSMU.bin";
    private const string FamilyModule = "LibreHardwareMonitor.Resources.PawnIo.AMDFamily17.bin";

    private static int Main(string[] args)
    {
        if (args.Length != 3 || args[0] != "read-baseline" || args[1] != "--out" || !DataFolder.IsBaselinePath(args[2]) || File.Exists(args[2]))
        {
            Console.Error.WriteLine("Usage: ZenWatt.Smu.exe read-baseline --out <new .json file in %LOCALAPPDATA%\\ZenWatt\\baseline>");
            return 1;
        }
        string outPath = Path.GetFullPath(args[2]);
        var report = new BaselineReport { ReadAt = DateTime.Now };
        int code;
        try
        {
            code = Read(report);
        }
        catch (Exception e)
        {
            report.Error = e.Message;
            code = 3;
        }
        Directory.CreateDirectory(Path.GetDirectoryName(outPath)!);
        using (var file = new FileStream(outPath, FileMode.CreateNew, FileAccess.Write))
        using (var writer = new StreamWriter(file))
            writer.Write(report.ToJson());
        return code;
    }

    private static int Read(BaselineReport report)
    {
        CpuIdentity cpu = CpuIdentity.Read();
        report.Cpu = cpu.Brand;
        SmuProfile? profile = SmuProfile.For(cpu.Generation);
        report.Generation = profile?.Name ?? cpu.Generation.ToString();
        if (profile is null)
        {
            report.Error = $"{cpu.Brand} ({cpu.FamilyText}) is not supported.";
            return 2;
        }
        RyzenMasterStatus rm = Probes.RyzenMaster();
        if (rm.Running)
        {
            report.Error = "Ryzen Master is running; the SMU was not touched.";
            return 2;
        }

        using var rsmu = PawnIoModule.Load(RyzenSmuModule);
        using var family = PawnIoModule.Load(FamilyModule);
        using var bus = new PciBusLock();
        var smu = new ReadOnlySmu(rsmu, family, bus, profile);

        report.SmuVersion = smu.SmuVersion();

        IReadOnlyList<OsCore> cores = Topology.Read();
        var fuses = new Dictionary<int, uint?>();
        foreach (int ccd in cores.Select(c => c.Ccd).Distinct())
        {
            try { fuses[ccd] = smu.ReadSmn(profile.FuseAddressForCcd(ccd)); }
            catch (Exception e) { fuses[ccd] = null; report.Notes.Add($"Fuse read for CCD {ccd} failed: {e.Message}"); }
        }
        CoreMapResult map = CoreMap.Build(cores, fuses, profile.CoreFuseShift);
        report.CoreMapError = map.Error;

        // Unproven map: read every slot of each CCD so the BIOS values are still visible, labelled by slot only.
        IEnumerable<(int? Os, int Ccd, int Slot)> targets = map.IsProven
            ? map.Cores.Select(c => ((int?)c.OsCore, c.Ccd, c.Slot))
            : cores.Select(c => c.Ccd).Distinct().SelectMany(ccd => Enumerable.Range(0, SmuProfile.SlotsPerCcd).Select(s => ((int?)null, ccd, s)));
        foreach ((int? os, int ccd, int slot) in targets)
        {
            int co = smu.ReadCo(ccd, slot);
            report.Cores.Add(new CoreBaseline(os, ccd, slot, co, co >= profile.CoMin && co <= profile.CoMax));
        }

        try { report.PboScalar = smu.PboScalar(); }
        catch (Exception e) { report.Notes.Add($"PBO scalar read failed: {e.Message}"); }
        try { report.BoostLimitMhz = smu.BoostLimitMhz(); }
        catch (Exception e) { report.Notes.Add($"Boost limit read failed: {e.Message}"); }
        try
        {
            (uint version, long[] words) = smu.PmTable(256);
            report.PmTableVersion = version;
            (report.PptLimitW, report.TdcLimitA, report.EdcLimitA) = PmTableLimits.ReadZen5(version, PmTableLimits.ToFloats(words));
            if (report.PptLimitW is null)
                report.Notes.Add($"PPT/TDC/EDC limits are only decoded for Zen 5 tables (this table: {version:X}).");
        }
        catch (Exception e) { report.Notes.Add($"PM table read failed: {e.Message}"); }
        return 0;
    }
}
