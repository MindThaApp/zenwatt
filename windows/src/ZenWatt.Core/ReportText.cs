using System.Globalization;
using System.Text;

namespace ZenWatt.Core;

/// <summary>The plain-text report behind "Copy report": everything the screen shows, in one copyable block.</summary>
public static class ReportText
{
    public const string RyzenMasterAdvice =
        "Ryzen Master's driver can change the same SMU settings and is a common suspect in bugchecks on tuned Ryzen systems. " +
        "Consider removing it (Settings > Apps). ZenWatt never removes it; it only stays off the SMU while Ryzen Master runs.";

    public static string Build(StateView view, CpuIdentity? cpu, DriverStatus? driver, RyzenMasterStatus? rm, BaselineReport? baseline, IReadOnlyList<StabilityEvent>? events)
    {
        var sb = new StringBuilder();
        CultureInfo c = CultureInfo.InvariantCulture;
        sb.AppendLine($"ZenWatt report, {DateTime.Now.ToString("yyyy-MM-dd HH:mm", c)}");
        sb.AppendLine($"State: {view.State}. {view.Status}");
        sb.AppendLine();
        if (cpu is not null)
            sb.AppendLine($"CPU: {cpu.Brand} ({cpu.FamilyText}), {SmuProfile.For(cpu.Generation)?.Name ?? "unsupported"}");
        if (driver is not null)
            sb.AppendLine($"PawnIO: {driver.State}{(driver.Version is null ? string.Empty : $", version {driver.Version}")}");
        if (rm is not null)
        {
            sb.AppendLine(rm.Installed
                ? $"Ryzen Master: driver installed ({string.Join(", ", rm.DriverServices)}), {(rm.Running ? "running" : "not running")}"
                : "Ryzen Master: not installed");
            if (rm.Installed)
                sb.AppendLine(RyzenMasterAdvice);
        }

        sb.AppendLine();
        if (baseline is null)
        {
            sb.AppendLine("BIOS baseline: not read.");
        }
        else
        {
            sb.AppendLine($"BIOS baseline, read {baseline.ReadAt.ToString("yyyy-MM-dd HH:mm:ss", c)}:");
            if (baseline.SmuVersion is { } smu)
                sb.AppendLine($"  SMU firmware {BaselineReport.FormatSmuVersion(smu)}, PM table version {baseline.PmTableVersion:X}");
            sb.AppendLine($"  PBO scalar: {Fmt(baseline.PboScalar, "x")}; boost limit (Fmax): {(baseline.BoostLimitMhz is { } f ? f + " MHz" : "not read")}");
            sb.AppendLine($"  PPT {Fmt(baseline.PptLimitW, " W")}, TDC {Fmt(baseline.TdcLimitA, " A")}, EDC {Fmt(baseline.EdcLimitA, " A")}");
            sb.AppendLine(baseline.CoreMapProven ? "  Core layout: proven from the core-disable fuse." : $"  Core layout: unproven. {baseline.CoreMapError}");
            foreach (CoreBaseline core in baseline.Cores)
            {
                string name = core.OsCore is { } n ? $"Core {n}" : "Slot";
                sb.AppendLine($"  {name,-8} CCD {core.Ccd} slot {core.Slot}: CO {core.Co:+0;-0;0}{(core.InRange ? string.Empty : " (outside the valid range)")}");
            }
            foreach (string note in baseline.Notes)
                sb.AppendLine($"  Note: {note}");
            if (baseline.Error is not null)
                sb.AppendLine($"  Error: {baseline.Error}");
        }

        sb.AppendLine();
        if (events is null)
        {
            sb.AppendLine("Crash and WHEA history: not read.");
        }
        else
        {
            sb.AppendLine($"Crash and WHEA history ({events.Count} records, newest first):");
            foreach (var group in events.GroupBy(e => e.Kind).OrderBy(g => g.Key))
                sb.AppendLine($"  {EventHistory.KindText(group.Key)}: {group.Count()}");
            foreach (var code in events.Where(e => e.BugcheckCode is not null).GroupBy(e => e.BugcheckCode!.Value).OrderByDescending(g => g.Count()))
                sb.AppendLine($"  Bugcheck 0x{code.Key:X} {EventHistory.BugcheckName(code.Key)}: {code.Count()}");
            foreach (StabilityEvent e in events.Take(100))
                sb.AppendLine($"  {e.Time.ToString("yyyy-MM-dd HH:mm:ss", c)}  {e.Summary}");
        }
        return sb.ToString();
    }

    private static string Fmt(float? v, string unit) => v is { } x ? x.ToString("0.##", CultureInfo.InvariantCulture) + unit : "not read";
}
