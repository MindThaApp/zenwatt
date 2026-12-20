using ZenWatt.Core;

namespace ZenWatt.Smu;

/// <summary>
/// The helper's only path to the SMU. It sends a message only when its id is in the profile's read-command list and
/// never calls the module's register-write function. There is no CO or limit write anywhere in this build.
/// </summary>
internal sealed class ReadOnlySmu(PawnIoModule rsmu, PawnIoModule family, PciBusLock bus, SmuProfile profile)
{
    public uint SmuVersion()
    {
        using (bus.Hold())
            return (uint)rsmu.Execute("ioctl_get_smu_version", [], 1)[0];
    }

    public uint ReadSmn(uint address)
    {
        using (bus.Hold())
            return (uint)family.Execute("ioctl_read_smn", [address], 1)[0];
    }

    public int ReadCo(int ccd, int slot) => CoEncoding.Decode(Send(profile.GetCoCommand, CoEncoding.ReadArgument(ccd, slot)));

    public float PboScalar() => BitConverter.Int32BitsToSingle((int)Send(profile.GetPboScalarCommand, 0));

    public uint BoostLimitMhz() => Send(profile.GetBoostLimitCommand, 0);

    /// <summary>PM table version and the first <paramref name="words"/> 64-bit words (two floats each).</summary>
    public (uint Version, long[] Words) PmTable(int words)
    {
        using (bus.Hold())
        {
            long[] resolved = rsmu.Execute("ioctl_resolve_pm_table", [], 2);
            rsmu.Execute("ioctl_update_pm_table", [], 0);
            long[] table = rsmu.Execute("ioctl_read_pm_table", [], words);
            return ((uint)resolved[0], table);
        }
    }

    private uint Send(uint command, uint argument)
    {
        if (!profile.ReadCommands.Contains(command))
            throw new InvalidOperationException($"SMU message 0x{command:X2} is not a read command and is refused.");
        using (bus.Hold())
        {
            long[] output = rsmu.Execute("ioctl_send_smu_command", [command, argument, 0, 0, 0, 0, 0], 6);
            return (uint)output[0];
        }
    }
}
