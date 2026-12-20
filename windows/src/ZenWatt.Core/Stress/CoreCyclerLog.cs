using System.Text.RegularExpressions;

namespace ZenWatt.Core.Stress;

public enum CoreOutcome
{
    Pending,
    Testing,
    Passed,
    Error,
}

public sealed record CoreResult(int Core, CoreOutcome Outcome, string? Detail);

/// <summary>What CoreCycler's log says so far.</summary>
public sealed record StressProgress(
    int Iteration,
    int? CurrentCore,
    int CoreIndex,
    int CoreCount,
    IReadOnlyList<CoreResult> Cores,
    bool WheaSeen,
    bool Finished,
    string? FatalError)
{
    public static StressProgress Empty { get; } = new(0, null, 0, 0, [], false, false, null);

    public IEnumerable<int> ErrorCores => Cores.Where(c => c.Outcome == CoreOutcome.Error).Select(c => c.Core);

    public int PassedCount => Cores.Count(c => c.Outcome == CoreOutcome.Passed);
}

/// <summary>Reads CoreCycler's own log file. Pure text parsing; matches the plain lines CoreCycler writes.</summary>
public static partial class CoreCyclerLog
{
    public static StressProgress Parse(IEnumerable<string> lines)
    {
        var cores = new SortedDictionary<int, CoreResult>();
        int iteration = 0, index = 0, count = 0;
        int? current = null;
        int? errorCore = null;
        bool whea = false, finished = false;
        string? fatal = null;

        void Set(int core, CoreOutcome outcome, string? detail)
        {
            // An error is final for this run; later lines never turn it back into a pass.
            if (cores.TryGetValue(core, out var old) && old.Outcome == CoreOutcome.Error && outcome != CoreOutcome.Error)
                return;
            cores[core] = new CoreResult(core, outcome, detail ?? old?.Detail);
        }

        foreach (string raw in lines)
        {
            string line = raw.Trim();
            Match m;
            if ((m = IterationLine().Match(line)).Success)
            {
                iteration = int.Parse(m.Groups[1].Value);
            }
            else if ((m = SetToCore().Match(line)).Success)
            {
                if (current is { } prev && cores.TryGetValue(prev, out var p) && p.Outcome == CoreOutcome.Testing)
                    Set(prev, CoreOutcome.Passed, null);
                current = int.Parse(m.Groups[1].Value);
                Set(current.Value, CoreOutcome.Testing, null);
            }
            else if ((m = ProgressLine().Match(line)).Success)
            {
                index = int.Parse(m.Groups[1].Value);
                count = int.Parse(m.Groups[2].Value);
            }
            else if (line.StartsWith("Test completed in", StringComparison.Ordinal) && current is { } done)
            {
                Set(done, CoreOutcome.Passed, null);
            }
            else if ((m = ErrorAtCore().Match(line)).Success)
            {
                if (line.StartsWith("WARNING", StringComparison.Ordinal))
                {
                    // CoreCycler's WHEA warning: a WHEA record whose APIC ID points at another core. Not an error of this core.
                    whea = true;
                }
                else
                {
                    errorCore = int.Parse(m.Groups[2].Value);
                    Set(errorCore.Value, CoreOutcome.Error, line.Contains("APIC ID", StringComparison.Ordinal) ? "WHEA error on this core" : "stress test error");
                }
            }
            else if (line.StartsWith("ERROR MESSAGE:", StringComparison.Ordinal) && errorCore is { } ec)
            {
                cores[ec] = cores[ec] with { Detail = line["ERROR MESSAGE:".Length..].Trim() };
            }
            else if (line.StartsWith("WARNING: There seems to have been a WHEA error", StringComparison.Ordinal)
                || line.StartsWith("There has been a WHEA error while testing", StringComparison.Ordinal))
            {
                // Only CoreCycler's own WHEA findings; header lines such as "Check for WHEA errors: ENABLED" do not count.
                whea = true;
            }
            else if ((m = SummaryErrors().Match(line)).Success)
            {
                foreach (string part in m.Groups[1].Value.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                    if (int.TryParse(part, out int c))
                        Set(c, CoreOutcome.Error, null);
            }
            else if (line.StartsWith("FATAL ERROR:", StringComparison.Ordinal))
            {
                fatal = line["FATAL ERROR:".Length..].Trim();
            }
            else if (line.StartsWith("Iterations:", StringComparison.Ordinal) && line.Contains("completed", StringComparison.Ordinal))
            {
                finished = true;
            }
        }

        if (finished && current is { } last && cores.TryGetValue(last, out var l) && l.Outcome == CoreOutcome.Testing)
            Set(last, CoreOutcome.Passed, null);

        return new StressProgress(iteration, finished ? null : current, index, count, cores.Values.ToList(), whea, finished, fatal);
    }

    [GeneratedRegex(@"^\d{2}:\d{2}:\d{2} - Iteration (\d+)$")]
    private static partial Regex IterationLine();

    [GeneratedRegex(@"^\d{2}:\d{2}:\d{2} - Set to Core (\d+)")]
    private static partial Regex SetToCore();

    [GeneratedRegex(@"^Progress (\d+)/(\d+) \| Iteration")]
    private static partial Regex ProgressLine();

    [GeneratedRegex(@"^(ERROR|WARNING): At Core (\d+)")]
    private static partial Regex ErrorAtCore();

    [GeneratedRegex(@"^The following cores have thrown an error:\s*(.*)$")]
    private static partial Regex SummaryErrors();
}
