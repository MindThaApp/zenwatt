using System.Diagnostics;

namespace ZenWatt.Core.Stress;

/// <summary>
/// Starts and stops CoreCycler from ZenWatt's work copy. CoreCycler runs unelevated with a hidden console,
/// started through cmd.exe so its parent has no window: CoreCycler then has no window of ZenWatt's to change.
/// Stop ends only processes started from the work copy.
/// </summary>
public sealed class StressRunner : IDisposable
{
    private Process? _host;

    public string Workspace { get; }

    public StressRunner(string? workspace = null) => Workspace = Path.GetFullPath(workspace ?? StressWorkspace.DefaultRoot);

    public bool IsRunning => _host is { HasExited: false };

    public int? ExitCode => _host is { HasExited: true } h ? h.ExitCode : null;

    public event EventHandler? Exited;

    /// <summary>Starts a test after an explicit user action. Returns the host process id.</summary>
    public int Start(CoreCyclerInstall install, StressOptions options)
    {
        if (IsRunning)
            throw new InvalidOperationException("A test is already running.");
        if (OwnProcesses().Count > 0)
            throw new InvalidOperationException("A test program from an earlier run is still running. Stop it first.");

        string script = StressWorkspace.Prepare(install, options, Workspace);
        string comspec = Environment.GetEnvironmentVariable("ComSpec") is { Length: > 0 } c ? c : Path.Combine(Environment.SystemDirectory, "cmd.exe");
        string powershell = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe");
        var start = new ProcessStartInfo(comspec)
        {
            UseShellExecute = false,
            CreateNoWindow = true,
            WorkingDirectory = Workspace,
        };
        // cmd /c "<powershell>" -NoProfile -ExecutionPolicy Bypass -File "<script>"
        start.ArgumentList.Add("/c");
        start.ArgumentList.Add(powershell);
        start.ArgumentList.Add("-NoProfile");
        start.ArgumentList.Add("-ExecutionPolicy");
        start.ArgumentList.Add("Bypass");
        start.ArgumentList.Add("-File");
        start.ArgumentList.Add(script);

        _host = Process.Start(start) ?? throw new InvalidOperationException("Windows did not start CoreCycler.");
        _host.EnableRaisingEvents = true;
        _host.Exited += (_, _) => Exited?.Invoke(this, EventArgs.Empty);
        return _host.Id;
    }

    /// <summary>Ends the test: the host tree, then any test program still running from the work copy.</summary>
    public int Stop()
    {
        int stopped = 0;
        if (_host is { HasExited: false })
        {
            try
            {
                _host.Kill(entireProcessTree: true);
                stopped++;
            }
            catch (Exception e) when (e is InvalidOperationException or System.ComponentModel.Win32Exception) { }
        }
        foreach (Process p in OwnProcesses())
        {
            using (p)
            {
                try
                {
                    p.Kill(entireProcessTree: true);
                    stopped++;
                }
                catch (Exception e) when (e is InvalidOperationException or System.ComponentModel.Win32Exception) { }
            }
        }
        return stopped;
    }

    /// <summary>Processes whose executable lies inside the work copy (Prime95, y-cruncher, CoreCycler's helpers).</summary>
    public List<Process> OwnProcesses()
    {
        var own = new List<Process>();
        foreach (Process p in Process.GetProcesses())
        {
            string? path = null;
            try { path = p.MainModule?.FileName; }
            catch (Exception e) when (e is System.ComponentModel.Win32Exception or InvalidOperationException) { }
            if (path is not null && StressWorkspace.IsInside(Workspace, path))
                own.Add(p);
            else
                p.Dispose();
        }
        return own;
    }

    /// <summary>Names of stress programs running from anywhere else (another CoreCycler, a manual Prime95).</summary>
    public List<string> OtherStressPrograms()
    {
        var names = new List<string>();
        foreach (Process p in Process.GetProcesses())
        {
            using (p)
            {
                string name = p.ProcessName;
                if (!name.Equals("prime95", StringComparison.OrdinalIgnoreCase) && !name.StartsWith("y-cruncher", StringComparison.OrdinalIgnoreCase))
                    continue;
                string? path = null;
                try { path = p.MainModule?.FileName; }
                catch (Exception e) when (e is System.ComponentModel.Win32Exception or InvalidOperationException) { }
                if (path is null || !StressWorkspace.IsInside(Workspace, path))
                    names.Add($"{name}.exe");
            }
        }
        return names.Distinct(StringComparer.OrdinalIgnoreCase).ToList();
    }

    public void Dispose() => _host?.Dispose();
}
