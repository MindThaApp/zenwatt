using System.Globalization;
using System.Text;

namespace ZenWatt.Core.Stress;

/// <summary>What the user chose for one stability test.</summary>
public sealed record StressOptions(StressProgram Program, int MinutesPerCore, IReadOnlyList<int>? CoresToIgnore = null)
{
    public static readonly int[] MinuteChoices = [1, 6, 20];

    public static StressOptions Default => new(StressProgram.Prime95, 6);
}

/// <summary>
/// Builds the config.ini for ZenWatt's private copy of CoreCycler from that copy's own default.config.ini.
/// Every setting that could change firmware values, add a scheduled task, need administrator rights or
/// reach the network is forced off, whatever the default file says.
/// </summary>
public static class CoreCyclerConfig
{
    /// <summary>Settings ZenWatt always sets, by section. Tests assert these.</summary>
    public static readonly IReadOnlyList<(string Section, string Key, string Value)> Forced =
    [
        ("General", "useConfigFile", ""),
        ("General", "maxIterations", "1"),
        ("General", "stopOnError", "0"),
        ("General", "skipCoreOnError", "1"),
        ("General", "beepOnError", "0"),
        ("General", "flashOnError", "0"),
        ("General", "lookForWheaErrors", "1"),
        ("General", "treatWheaWarningAsError", "1"),
        ("AutomaticTestMode", "enableAutomaticAdjustment", "0"),
        ("AutomaticTestMode", "enableResumeAfterUnexpectedExit", "0"),
        ("Logging", "logLevel", "2"),
        ("Logging", "useWindowsEventLog", "0"),
        ("Update", "enableUpdateCheck", "0"),
        ("Debug", "stressTestProgramWindowToForeground", "0"),
    ];

    public static string Build(string defaultIni, StressOptions options)
    {
        var values = new List<(string Section, string Key, string Value)>(Forced)
        {
            ("General", "stressTestProgram", options.Program == StressProgram.Prime95 ? "PRIME95" : "YCRUNCHER"),
            ("General", "runtimePerCore", options.MinutesPerCore.ToString(CultureInfo.InvariantCulture) + "m"),
            ("General", "coresToIgnore", options.CoresToIgnore is { Count: > 0 } ignore ? string.Join(", ", ignore) : ""),
        };
        return Apply(defaultIni, values);
    }

    /// <summary>Replaces key values inside their own section; adds a key at the end of its section when it is missing.</summary>
    public static string Apply(string ini, IEnumerable<(string Section, string Key, string Value)> values)
    {
        var pending = values.ToList();
        var lines = ini.Replace("\r\n", "\n").Split('\n').ToList();
        var output = new List<string>(lines.Count + pending.Count);
        string section = string.Empty;

        void FlushMissing(string closingSection)
        {
            foreach (var v in pending.Where(p => string.Equals(p.Section, closingSection, StringComparison.OrdinalIgnoreCase)).ToList())
            {
                output.Add($"{v.Key} = {v.Value}");
                pending.Remove(v);
            }
        }

        foreach (string raw in lines)
        {
            string line = raw.Trim();
            if (line.StartsWith('[') && line.EndsWith(']'))
            {
                FlushMissing(section);
                section = line[1..^1].Trim();
                output.Add(raw);
                continue;
            }
            int eq = line.IndexOf('=');
            if (eq > 0 && !line.StartsWith('#') && !line.StartsWith(';'))
            {
                string key = line[..eq].Trim();
                int hit = pending.FindIndex(p => string.Equals(p.Section, section, StringComparison.OrdinalIgnoreCase) && string.Equals(p.Key, key, StringComparison.OrdinalIgnoreCase));
                if (hit >= 0)
                {
                    output.Add($"{key} = {pending[hit].Value}");
                    pending.RemoveAt(hit);
                    continue;
                }
            }
            output.Add(raw);
        }
        FlushMissing(section);

        // Sections that did not exist at all.
        foreach (var group in pending.GroupBy(p => p.Section, StringComparer.OrdinalIgnoreCase))
        {
            output.Add(string.Empty);
            output.Add($"[{group.Key}]");
            output.AddRange(group.Select(v => $"{v.Key} = {v.Value}"));
        }

        var sb = new StringBuilder();
        sb.AppendJoin("\r\n", output);
        return sb.ToString();
    }

    /// <summary>Reads one value back from an ini text (section-aware). Used by tests and by the pre-run check.</summary>
    public static string? Read(string ini, string section, string key)
    {
        string current = string.Empty;
        foreach (string raw in ini.Replace("\r\n", "\n").Split('\n'))
        {
            string line = raw.Trim();
            if (line.StartsWith('[') && line.EndsWith(']'))
            {
                current = line[1..^1].Trim();
                continue;
            }
            int eq = line.IndexOf('=');
            if (eq > 0 && !line.StartsWith('#') && !line.StartsWith(';')
                && string.Equals(current, section, StringComparison.OrdinalIgnoreCase)
                && string.Equals(line[..eq].Trim(), key, StringComparison.OrdinalIgnoreCase))
                return line[(eq + 1)..].Trim();
        }
        return null;
    }

    /// <summary>True when every forced value is present in the text; the runner refuses to start otherwise.</summary>
    public static bool IsSafe(string ini) =>
        Forced.All(f => string.Equals(Read(ini, f.Section, f.Key) ?? (f.Value.Length == 0 ? "" : null), f.Value, StringComparison.Ordinal));
}
