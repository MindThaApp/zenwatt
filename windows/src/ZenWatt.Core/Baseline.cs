using System.Text.Json;
using System.Text.Json.Serialization;

namespace ZenWatt.Core;

/// <summary>One core's Curve Optimizer value as the BIOS left it. OsCore is null when the core map is unproven.</summary>
public sealed record CoreBaseline(int? OsCore, int Ccd, int Slot, int Co, bool InRange);

/// <summary>What the read-only helper found. Written once per read to a new file; never edited.</summary>
public sealed class BaselineReport
{
    public DateTime ReadAt { get; set; }
    public string Cpu { get; set; } = string.Empty;
    public string Generation { get; set; } = string.Empty;
    public uint? SmuVersion { get; set; }
    public uint? PmTableVersion { get; set; }
    public List<CoreBaseline> Cores { get; set; } = [];
    public string? CoreMapError { get; set; }
    public float? PboScalar { get; set; }
    public uint? BoostLimitMhz { get; set; }
    public float? PptLimitW { get; set; }
    public float? TdcLimitA { get; set; }
    public float? EdcLimitA { get; set; }
    public List<string> Notes { get; set; } = [];
    public string? Error { get; set; }

    [JsonIgnore]
    public bool CoreMapProven => CoreMapError is null && Cores.Count > 0;

    public static string FormatSmuVersion(uint v) => $"{(v >> 16) & 0xFF}.{(v >> 8) & 0xFF}.{v & 0xFF}";

    private static readonly JsonSerializerOptions Options = new() { WriteIndented = true };

    public string ToJson() => JsonSerializer.Serialize(this, Options);

    public static BaselineReport? FromJson(string json)
    {
        try { return JsonSerializer.Deserialize<BaselineReport>(json, Options); }
        catch (JsonException) { return null; }
    }
}

/// <summary>Zen 5 PM table header limits, indexes as in the Linux ZenWatt (smu/pmtable.py, 0x62xxxx tables).</summary>
public static class PmTableLimits
{
    public const float PptMinW = 30, PptMaxW = 1000, AmpMinA = 30, AmpMaxA = 2000;

    /// <summary>Two floats per 64-bit word, low half first.</summary>
    public static float[] ToFloats(IReadOnlyList<long> words)
    {
        var floats = new float[words.Count * 2];
        for (int i = 0; i < words.Count; i++)
        {
            floats[2 * i] = BitConverter.Int32BitsToSingle((int)(words[i] & 0xFFFFFFFF));
            floats[(2 * i) + 1] = BitConverter.Int32BitsToSingle((int)((ulong)words[i] >> 32));
        }
        return floats;
    }

    public static (float? Ppt, float? Tdc, float? Edc) ReadZen5(uint tableVersion, IReadOnlyList<float> floats)
    {
        if (((tableVersion >> 16) & 0xFF) != 0x62 || floats.Count < 200)
            return (null, null, null);
        return (Gate(floats[2], PptMinW, PptMaxW), Gate(floats[8], AmpMinA, AmpMaxA), Gate(floats[63], AmpMinA, AmpMaxA));
    }

    private static float? Gate(float value, float min, float max) =>
        float.IsFinite(value) && value >= min && value <= max ? value : null;
}

/// <summary>Where the app keeps its files: %LOCALAPPDATA%\ZenWatt. Nothing is written anywhere else.</summary>
public static class DataFolder
{
    /// <summary>Set only by Debug builds for test runs, so tests never use the real data folder.</summary>
    public static string? RootOverride { get; set; }

    public static string Root => RootOverride ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ZenWatt");

    public static string Baselines => Path.Combine(Root, "baseline");

    /// <summary>A new, unused file name for a baseline read; never an existing file.</summary>
    public static string NewBaselinePath(DateTime now)
    {
        string stem = Path.Combine(Baselines, $"baseline-{now:yyyyMMdd-HHmmss}");
        string path = stem + ".json";
        for (int n = 2; File.Exists(path); n++)
            path = $"{stem} ({n}).json";
        return path;
    }

    /// <summary>True only for a .json file directly inside the baseline folder.</summary>
    public static bool IsBaselinePath(string path, string? baselineFolder = null)
    {
        string folder = Path.GetFullPath(baselineFolder ?? Baselines).TrimEnd(Path.DirectorySeparatorChar);
        string full;
        try { full = Path.GetFullPath(path); }
        catch (Exception e) when (e is ArgumentException or NotSupportedException or PathTooLongException) { return false; }
        return string.Equals(Path.GetDirectoryName(full), folder, StringComparison.OrdinalIgnoreCase)
            && string.Equals(Path.GetExtension(full), ".json", StringComparison.OrdinalIgnoreCase);
    }

    public static BaselineReport? LatestBaseline()
    {
        if (!Directory.Exists(Baselines))
            return null;
        FileInfo? newest = new DirectoryInfo(Baselines).GetFiles("baseline-*.json").OrderByDescending(f => f.LastWriteTimeUtc).FirstOrDefault();
        return newest is null ? null : BaselineReport.FromJson(File.ReadAllText(newest.FullName));
    }
}
