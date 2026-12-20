using System.Diagnostics.Eventing.Reader;
using System.Globalization;
using System.Text.RegularExpressions;

namespace ZenWatt.Core;

public enum StabilityEventKind
{
    WheaFatal,
    WheaCorrected,
    WheaOther,
    Bugcheck,
    UnexpectedPowerLoss,
    UnexpectedShutdown,
}

/// <summary>One crash or hardware-error record from the System event log.</summary>
public sealed record StabilityEvent(DateTime Time, StabilityEventKind Kind, int EventId, string Provider, uint? BugcheckCode, int? ApicId, string Summary);

/// <summary>Reads WHEA, bugcheck and unexpected-shutdown records from the System log. Reading only.</summary>
public static partial class EventHistory
{
    public const string WheaProvider = "Microsoft-Windows-WHEA-Logger";
    public const string BugcheckProvider = "Microsoft-Windows-WER-SystemErrorReporting";
    public const string KernelPowerProvider = "Microsoft-Windows-Kernel-Power";
    public const string EventLogProvider = "EventLog";

    private const string Query =
        "*[System[(Provider[@Name='" + WheaProvider + "'])" +
        " or (Provider[@Name='" + BugcheckProvider + "'] and EventID=1001)" +
        " or (Provider[@Name='" + KernelPowerProvider + "'] and EventID=41)" +
        " or (Provider[@Name='" + EventLogProvider + "'] and EventID=6008)]]";

    public static StabilityEventKind? Classify(string provider, int eventId) => (provider, eventId) switch
    {
        (WheaProvider, 18) => StabilityEventKind.WheaFatal,
        (WheaProvider, 19) => StabilityEventKind.WheaCorrected,
        (WheaProvider, _) => StabilityEventKind.WheaOther,
        (BugcheckProvider, 1001) => StabilityEventKind.Bugcheck,
        (KernelPowerProvider, 41) => StabilityEventKind.UnexpectedPowerLoss,
        (EventLogProvider, 6008) => StabilityEventKind.UnexpectedShutdown,
        _ => null,
    };

    /// <summary>Bugcheck code from event 1001's first field, for example "0x0000007e (0x..., ...)".</summary>
    public static uint? ParseBugcheck(string? text)
    {
        if (string.IsNullOrWhiteSpace(text))
            return null;
        Match m = HexCode().Match(text);
        return m.Success && uint.TryParse(m.Groups[1].Value, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out uint code) ? code : null;
    }

    /// <summary>"Processor APIC ID: 5" in a WHEA message names the logical processor that reported the error.</summary>
    public static int? ParseApicId(string? message)
    {
        if (string.IsNullOrEmpty(message))
            return null;
        Match m = ApicLine().Match(message);
        return m.Success && int.TryParse(m.Groups[1].Value, out int id) ? id : null;
    }

    /// <summary>Bugchecks with bit 28 set are the "_M" variants of the same code (0x1000007E is 0x7E).</summary>
    public static uint Normalize(uint code) => (code & 0x10000000) != 0 && (code & 0x0FFFF000) == 0 ? code & 0xFFF : code;

    public static string BugcheckName(uint code) => Normalize(code) switch
    {
        0x0A => "IRQL_NOT_LESS_OR_EQUAL",
        0x1A => "MEMORY_MANAGEMENT",
        0x1E => "KMODE_EXCEPTION_NOT_HANDLED",
        0x3B => "SYSTEM_SERVICE_EXCEPTION",
        0x50 => "PAGE_FAULT_IN_NONPAGED_AREA",
        0x7E => "SYSTEM_THREAD_EXCEPTION_NOT_HANDLED",
        0x9F => "DRIVER_POWER_STATE_FAILURE",
        0xD1 => "DRIVER_IRQL_NOT_LESS_OR_EQUAL",
        0xEF => "CRITICAL_PROCESS_DIED",
        0x101 => "CLOCK_WATCHDOG_TIMEOUT",
        0x116 => "VIDEO_TDR_FAILURE",
        0x124 => "WHEA_UNCORRECTABLE_ERROR",
        0x133 => "DPC_WATCHDOG_VIOLATION",
        0x139 => "KERNEL_SECURITY_CHECK_FAILURE",
        _ => "unnamed",
    };

    public static string KindText(StabilityEventKind kind) => kind switch
    {
        StabilityEventKind.WheaFatal => "WHEA fatal hardware error",
        StabilityEventKind.WheaCorrected => "WHEA corrected hardware error",
        StabilityEventKind.WheaOther => "WHEA hardware record",
        StabilityEventKind.Bugcheck => "Bugcheck (blue screen)",
        StabilityEventKind.UnexpectedPowerLoss => "Restart without clean shutdown",
        StabilityEventKind.UnexpectedShutdown => "Unexpected shutdown",
        _ => kind.ToString(),
    };

    /// <summary>
    /// Counts per kind (WHEA always listed, also when zero) and per bugcheck code. Codes are counted from the bugcheck
    /// records, falling back to restart records only when no bugcheck record exists, so one crash is never counted twice.
    /// </summary>
    public static IReadOnlyList<string> SummaryLines(IReadOnlyList<StabilityEvent> events)
    {
        var lines = new List<string>();
        int whea = events.Count(e => e.Kind is StabilityEventKind.WheaFatal or StabilityEventKind.WheaCorrected or StabilityEventKind.WheaOther);
        if (whea == 0)
            lines.Add("WHEA hardware errors: none");
        foreach (var group in events.GroupBy(e => e.Kind).OrderBy(g => g.Key))
            lines.Add($"{KindText(group.Key)}: {group.Count()}");
        bool haveBugcheckRecords = events.Any(e => e.Kind == StabilityEventKind.Bugcheck);
        StabilityEventKind source = haveBugcheckRecords ? StabilityEventKind.Bugcheck : StabilityEventKind.UnexpectedPowerLoss;
        foreach (var code in events.Where(e => e.Kind == source && e.BugcheckCode is not null)
                     .GroupBy(e => Normalize(e.BugcheckCode!.Value)).OrderByDescending(g => g.Count()).ThenBy(g => g.Key))
            lines.Add($"0x{code.Key:X} {BugcheckName(code.Key)}: {code.Count()}");
        return lines;
    }

    /// <summary>Newest first, at most <paramref name="max"/> records.</summary>
    public static IReadOnlyList<StabilityEvent> Read(int max = 500)
    {
        var list = new List<StabilityEvent>();
        var query = new EventLogQuery("System", PathType.LogName, Query) { ReverseDirection = true };
        using var reader = new EventLogReader(query);
        for (EventRecord? record = reader.ReadEvent(); record is not null && list.Count < max; record = reader.ReadEvent())
        {
            using (record)
            {
                StabilityEventKind? kind = Classify(record.ProviderName, record.Id);
                if (kind is null)
                    continue;
                list.Add(FromRecord(record, kind.Value));
            }
        }
        return list;
    }

    private static StabilityEvent FromRecord(EventRecord record, StabilityEventKind kind)
    {
        DateTime time = record.TimeCreated ?? DateTime.MinValue;
        uint? bugcheck = null;
        int? apic = null;
        string summary = KindText(kind);
        switch (kind)
        {
            case StabilityEventKind.Bugcheck:
                bugcheck = ParseBugcheck(PropertyText(record, 0));
                break;
            case StabilityEventKind.UnexpectedPowerLoss:
                if (record.Properties.Count > 0 && record.Properties[0].Value is { } v
                    && uint.TryParse(Convert.ToString(v, CultureInfo.InvariantCulture), out uint code) && code != 0)
                    bugcheck = code;
                break;
            case StabilityEventKind.WheaFatal or StabilityEventKind.WheaCorrected or StabilityEventKind.WheaOther:
                string? message = SafeDescription(record);
                apic = ParseApicId(message);
                string? component = ComponentLine().Match(message ?? string.Empty) is { Success: true } c ? c.Groups[1].Value.Trim() : null;
                if (component is not null)
                    summary += $": {component}";
                break;
        }
        if (bugcheck is { } b)
            summary += Normalize(b) == b ? $": 0x{b:X} {BugcheckName(b)}" : $": 0x{b:X} (0x{Normalize(b):X} {BugcheckName(b)})";
        if (apic is { } a)
            summary += $" (APIC ID {a})";
        return new StabilityEvent(time, kind, record.Id, record.ProviderName, bugcheck, apic, summary);
    }

    private static string? PropertyText(EventRecord record, int index) =>
        record.Properties.Count > index ? Convert.ToString(record.Properties[index].Value, CultureInfo.InvariantCulture) : null;

    private static string? SafeDescription(EventRecord record)
    {
        try { return record.FormatDescription(); }
        catch (EventLogException) { return null; }
    }

    [GeneratedRegex(@"0x([0-9a-fA-F]{1,8})")]
    private static partial Regex HexCode();

    [GeneratedRegex(@"Processor APIC ID:\s*(\d+)")]
    private static partial Regex ApicLine();

    [GeneratedRegex(@"Component:\s*([^\r\n]+)")]
    private static partial Regex ComponentLine();
}
