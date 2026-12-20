using System.Text.RegularExpressions;

namespace ZenWatt.Core.Stress;

public enum StressProgram
{
    Prime95,
    YCruncher,
}

/// <summary>The user's own CoreCycler folder, as ZenWatt found it. ZenWatt never writes into this folder.</summary>
public sealed record CoreCyclerInstall(
    string Folder,
    string? Version,
    string? LicenseName,
    bool HasPrime95,
    bool HasYCruncher,
    string? Problem)
{
    public bool IsUsable => Problem is null;

    public bool Has(StressProgram program) => program == StressProgram.Prime95 ? HasPrime95 : HasYCruncher;
}

/// <summary>Checks a folder for the CoreCycler files ZenWatt needs. Reading only.</summary>
public static partial class CoreCyclerFolder
{
    public const string Script = "script-corecycler.ps1";
    public const string DefaultConfig = @"configs\default.config.ini";
    public const string ApicTool = @"tools\APICID.exe";
    public const string Prime95Folder = @"test_programs\p95";
    public const string Prime95Exe = @"test_programs\p95\prime95.exe";
    public const string YCruncherFolder = @"test_programs\y-cruncher";
    public const string YCruncherExe = @"test_programs\y-cruncher\y-cruncher.exe";
    public const string HomePage = "https://github.com/sp00n/corecycler";

    public static CoreCyclerInstall Probe(string folder)
    {
        if (string.IsNullOrWhiteSpace(folder) || !Directory.Exists(folder))
            return new(folder, null, null, false, false, "the folder does not exist");

        string script = Path.Combine(folder, Script);
        if (!File.Exists(script))
            return new(folder, null, null, false, false, $"{Script} is missing");

        string? version = null;
        foreach (string line in File.ReadLines(script).Take(80))
        {
            Match m = VersionLine().Match(line);
            if (m.Success)
            {
                version = m.Groups[1].Value;
                break;
            }
        }

        string licensePath = Path.Combine(folder, "LICENSE");
        string? license = File.Exists(licensePath) ? File.ReadLines(licensePath).FirstOrDefault(l => !string.IsNullOrWhiteSpace(l))?.Trim() : null;
        bool p95 = File.Exists(Path.Combine(folder, Prime95Exe));
        bool ycr = File.Exists(Path.Combine(folder, YCruncherExe));

        string? problem = null;
        if (!File.Exists(Path.Combine(folder, DefaultConfig)))
            problem = $"{DefaultConfig} is missing";
        else if (!Directory.Exists(Path.Combine(folder, "helpers")))
            problem = @"the helpers folder is missing";
        else if (!File.Exists(Path.Combine(folder, ApicTool)))
            problem = $"{ApicTool} is missing";
        else if (!p95 && !ycr)
            problem = "neither Prime95 nor y-cruncher is in test_programs";

        return new(folder, version, license, p95, ycr, problem);
    }

    [GeneratedRegex(@"^\$version\s*=\s*'([0-9.]+)'")]
    private static partial Regex VersionLine();
}
