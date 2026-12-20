using System.Diagnostics;
using System.ServiceProcess;
using Microsoft.Win32;

namespace ZenWatt.Core;

public enum DriverState
{
    NotInstalled,
    Stopped,
    Running,
}

public sealed record DriverStatus(DriverState State, string? Version, string? ImagePath);

/// <summary>Ryzen Master: its driver service(s) and whether its app is running.</summary>
public sealed record RyzenMasterStatus(IReadOnlyList<string> DriverServices, IReadOnlyList<string> RunningProcesses)
{
    public bool Installed => DriverServices.Count > 0;
    public bool Running => RunningProcesses.Count > 0;
}

/// <summary>Read-only checks of the PawnIO driver and Ryzen Master. Nothing here starts, stops or changes anything.</summary>
public static class Probes
{
    public static DriverStatus PawnIo()
    {
        string? image = null;
        using (RegistryKey? key = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Services\PawnIO"))
            image = key?.GetValue("ImagePath") as string;

        ServiceController? service = ServiceController.GetDevices()
            .FirstOrDefault(s => string.Equals(s.ServiceName, "PawnIO", StringComparison.OrdinalIgnoreCase));
        if (service is null && image is null)
            return new DriverStatus(DriverState.NotInstalled, null, null);

        DriverState state = DriverState.Stopped;
        try
        {
            if (service?.Status == ServiceControllerStatus.Running)
                state = DriverState.Running;
        }
        catch (InvalidOperationException)
        {
            state = DriverState.Stopped;
        }
        finally
        {
            service?.Dispose();
        }
        return new DriverStatus(state, FileVersion(image), image);
    }

    public static RyzenMasterStatus RyzenMaster()
    {
        var services = ServiceController.GetDevices()
            .Concat(ServiceController.GetServices())
            .Select(s => { string n = s.ServiceName; s.Dispose(); return n; })
            .Where(n => n.StartsWith("AMDRyzenMasterDriver", StringComparison.OrdinalIgnoreCase))
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .ToList();

        var processes = new List<string>();
        foreach (Process p in Process.GetProcesses())
        {
            using (p)
            {
                if (IsRyzenMasterProcess(p.ProcessName))
                    processes.Add(p.ProcessName);
            }
        }
        return new RyzenMasterStatus(services, processes.Distinct(StringComparer.OrdinalIgnoreCase).ToList());
    }

    /// <summary>"AMD Ryzen Master" and its helpers; spaces are ignored.</summary>
    public static bool IsRyzenMasterProcess(string name) =>
        name.Replace(" ", string.Empty, StringComparison.Ordinal).Contains("RyzenMaster", StringComparison.OrdinalIgnoreCase);

    private static string? FileVersion(string? imagePath)
    {
        if (string.IsNullOrEmpty(imagePath))
            return null;
        string path = imagePath.Trim('"');
        string windows = Environment.GetFolderPath(Environment.SpecialFolder.Windows);
        if (path.StartsWith(@"\SystemRoot\", StringComparison.OrdinalIgnoreCase))
            path = Path.Combine(windows, path[@"\SystemRoot\".Length..]);
        else if (path.StartsWith(@"System32\", StringComparison.OrdinalIgnoreCase))
            path = Path.Combine(windows, path);
        else if (path.StartsWith(@"\??\", StringComparison.Ordinal))
            path = path[4..];
        try
        {
            return File.Exists(path) ? FileVersionInfo.GetVersionInfo(path).FileVersion : null;
        }
        catch (IOException)
        {
            return null;
        }
    }
}
