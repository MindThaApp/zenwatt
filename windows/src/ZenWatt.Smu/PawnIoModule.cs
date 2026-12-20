using System.ComponentModel;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace ZenWatt.Smu;

/// <summary>
/// One loaded PawnIO module, opened on the PawnIO device the same way LibreHardwareMonitorLib does
/// (device protocol: 32-byte function name followed by 64-bit inputs).
/// </summary>
internal sealed class PawnIoModule : IDisposable
{
    private const int FunctionNameLength = 32;
    private const uint DeviceType = 41394u << 16;
    private const uint LoadBinary = DeviceType | (0x821 << 2);
    private const uint ExecuteFunction = DeviceType | (0x841 << 2);

    private readonly SafeFileHandle _handle;

    private PawnIoModule(SafeFileHandle handle) => _handle = handle;

    /// <summary>Loads a signed module blob embedded in LibreHardwareMonitorLib.</summary>
    public static PawnIoModule Load(string resourceName)
    {
        Assembly lhm = typeof(LibreHardwareMonitor.Hardware.Computer).Assembly;
        using Stream stream = lhm.GetManifestResourceStream(resourceName)
            ?? throw new InvalidOperationException($"The PawnIO module {resourceName} is missing from LibreHardwareMonitorLib.");
        using var memory = new MemoryStream();
        stream.CopyTo(memory);
        byte[] blob = memory.ToArray();

        SafeFileHandle handle = CreateFile(@"\\?\GLOBALROOT\Device\PawnIO", 0xC0000000, 3, IntPtr.Zero, 3, 0x80, IntPtr.Zero);
        if (handle.IsInvalid)
        {
            int error = Marshal.GetLastWin32Error();
            handle.Dispose();
            throw new Win32Exception(error, $"The PawnIO device could not be opened ({new Win32Exception(error).Message}).");
        }
        unsafe
        {
            fixed (byte* p = blob)
            {
                if (!DeviceIoControl(handle, LoadBinary, p, (uint)blob.Length, null, 0, out _, IntPtr.Zero))
                {
                    int error = Marshal.GetLastWin32Error();
                    handle.Dispose();
                    throw new Win32Exception(error, $"PawnIO refused the {resourceName} module ({new Win32Exception(error).Message}).");
                }
            }
        }
        return new PawnIoModule(handle);
    }

    public unsafe long[] Execute(string function, long[] input, int outputLength)
    {
        byte[] request = new byte[FunctionNameLength + (input.Length * sizeof(long))];
        Encoding.ASCII.GetBytes(function, 0, Math.Min(function.Length, FunctionNameLength - 1), request, 0);
        Buffer.BlockCopy(input, 0, request, FunctionNameLength, input.Length * sizeof(long));
        long[] output = new long[outputLength];
        fixed (byte* pIn = request)
        fixed (long* pOut = output)
        {
            if (!DeviceIoControl(_handle, ExecuteFunction, pIn, (uint)request.Length, pOut, (uint)(outputLength * sizeof(long)), out uint read, IntPtr.Zero))
            {
                int error = Marshal.GetLastWin32Error();
                throw new Win32Exception(error, $"{function} failed ({new Win32Exception(error).Message}).");
            }
            if (read < outputLength * sizeof(long))
                Array.Resize(ref output, (int)(read / sizeof(long)));
        }
        return output;
    }

    public void Dispose() => _handle.Dispose();

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    private static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr security, uint creation, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern unsafe bool DeviceIoControl(SafeFileHandle device, uint code, void* inBuffer, uint inSize, void* outBuffer, uint outSize, out uint returned, IntPtr overlapped);
}

/// <summary>The machine-wide PCI bus mutex that PawnIO users share (LibreHardwareMonitor, PC Power Portal's helper).</summary>
internal sealed class PciBusLock : IDisposable
{
    private readonly Mutex _mutex;
    private bool _held;

    public PciBusLock()
    {
        var security = new MutexSecurity();
        security.AddAccessRule(new MutexAccessRule(new SecurityIdentifier(WellKnownSidType.WorldSid, null), MutexRights.FullControl, AccessControlType.Allow));
        _mutex = MutexAcl.Create(false, @"Global\Access_PCI", out _, security);
    }

    public IDisposable Hold(int timeoutMs = 5000)
    {
        try { _held = _mutex.WaitOne(timeoutMs); }
        catch (AbandonedMutexException) { _held = true; }
        if (!_held)
            throw new TimeoutException("Another program held the PCI bus lock for more than 5 seconds.");
        return new Release(this);
    }

    public void Dispose() => _mutex.Dispose();

    private sealed class Release(PciBusLock owner) : IDisposable
    {
        public void Dispose()
        {
            if (owner._held)
            {
                owner._held = false;
                owner._mutex.ReleaseMutex();
            }
        }
    }
}
