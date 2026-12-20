namespace ZenWatt.Core.Stress;

/// <summary>
/// ZenWatt's private copy of the user's CoreCycler. CoreCycler writes its config, logs and the test program's
/// own settings into its folder, so ZenWatt runs a copy and never writes into the user's folder.
/// Only the files a stress test needs are copied: the script, its configs and helpers, the APIC ID tool and the
/// chosen test program. CoreCycler's Curve Optimizer and voltage tools are never copied, so the copy cannot change
/// firmware values whatever its config says.
/// </summary>
public static class StressWorkspace
{
    public const string MarkerName = ".zenwatt-workspace";

    public static string DefaultRoot => Path.Combine(DataFolder.Root, "corecycler");

    /// <summary>The tool files CoreCycler must never get in ZenWatt's copy.</summary>
    public static readonly string[] NeverCopied = [@"tools\pbocli", @"tools\PBO2Tuner", @"tools\IntelVoltageControl", @"tools\CoreTunerX.exe", @"tools\ZenTimings", @"tools\BoostTester.sp00n.exe"];

    /// <summary>Relative paths (files or folders) copied for a program.</summary>
    public static IReadOnlyList<string> Needed(StressProgram program) =>
    [
        CoreCyclerFolder.Script,
        "LICENSE",
        "readme.txt",
        "configs",
        "helpers",
        CoreCyclerFolder.ApicTool,
        program == StressProgram.Prime95 ? CoreCyclerFolder.Prime95Folder : CoreCyclerFolder.YCruncherFolder,
    ];

    /// <summary>Copies what the run needs, writes the safe config.ini and returns the script path in the copy.</summary>
    public static string Prepare(CoreCyclerInstall install, StressOptions options, string? root = null)
    {
        if (!install.IsUsable)
            throw new InvalidOperationException($"CoreCycler folder not usable: {install.Problem}");
        if (!install.Has(options.Program))
            throw new InvalidOperationException($"{options.Program} is not in {install.Folder}.");

        string ws = Path.GetFullPath(root ?? DefaultRoot);
        string source = Path.GetFullPath(install.Folder);
        if (IsInside(ws, source) || IsInside(source, ws))
            throw new InvalidOperationException("The work folder and the CoreCycler folder must not contain each other.");

        Directory.CreateDirectory(ws);
        string marker = Path.Combine(ws, MarkerName);
        if (!File.Exists(marker))
        {
            if (Directory.EnumerateFileSystemEntries(ws).Any())
                throw new InvalidOperationException($"{ws} exists but was not made by ZenWatt; nothing was copied.");
            File.WriteAllText(marker, "ZenWatt work copy of CoreCycler. Safe to delete when no test is running.\r\n");
        }

        foreach (string rel in Needed(options.Program))
        {
            string from = Path.Combine(source, rel);
            string to = Path.Combine(ws, rel);
            if (Directory.Exists(from))
                CopyTree(from, to, ws);
            else if (File.Exists(from))
                CopyFile(from, to, ws);
        }

        string defaults = File.ReadAllText(Path.Combine(ws, CoreCyclerFolder.DefaultConfig));
        string config = CoreCyclerConfig.Build(defaults, options);
        if (!CoreCyclerConfig.IsSafe(config))
            throw new InvalidOperationException("The generated CoreCycler config is not safe; nothing was started.");
        WriteOwnFile(Path.Combine(ws, "config.ini"), config, ws);
        Directory.CreateDirectory(Path.Combine(ws, "logs"));
        return Path.Combine(ws, CoreCyclerFolder.Script);
    }

    public static bool IsInside(string folder, string path)
    {
        string f = Path.GetFullPath(folder).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        string p = Path.GetFullPath(path).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        return p.StartsWith(f, StringComparison.OrdinalIgnoreCase);
    }

    private static void CopyTree(string from, string to, string ws)
    {
        foreach (string file in Directory.EnumerateFiles(from, "*", SearchOption.AllDirectories))
        {
            // Never follow links out of the source tree.
            if (new FileInfo(file).LinkTarget is not null)
                continue;
            CopyFile(file, Path.Combine(to, Path.GetRelativePath(from, file)), ws);
        }
    }

    /// <summary>Copies into the work folder only; skips files that are already the same size and age.</summary>
    private static void CopyFile(string from, string to, string ws)
    {
        if (!IsInside(ws, to))
            throw new InvalidOperationException($"Refused to write outside the work folder: {to}");
        var src = new FileInfo(from);
        var dst = new FileInfo(to);
        if (dst.Exists && dst.Length == src.Length && dst.LastWriteTimeUtc == src.LastWriteTimeUtc)
            return;
        Directory.CreateDirectory(Path.GetDirectoryName(to)!);
        File.Copy(from, to, overwrite: true);
    }

    private static void WriteOwnFile(string path, string text, string ws)
    {
        if (!IsInside(ws, path))
            throw new InvalidOperationException($"Refused to write outside the work folder: {path}");
        File.WriteAllText(path, text);
    }

    /// <summary>The newest CoreCycler log in the work folder written at or after a time.</summary>
    public static string? LatestLog(string ws, DateTime notBeforeUtc)
    {
        string logs = Path.Combine(ws, "logs");
        if (!Directory.Exists(logs))
            return null;
        return new DirectoryInfo(logs).GetFiles("CoreCycler_*.log")
            .Where(f => f.CreationTimeUtc >= notBeforeUtc.AddSeconds(-2))
            .OrderByDescending(f => f.CreationTimeUtc)
            .FirstOrDefault()?.FullName;
    }
}
