namespace ZenWatt.Core;

/// <summary>
/// Read-only RSMU commands and core-disable fuse layout per supported die, ported from the Linux ZenWatt command
/// table (smu/commands.py). This build contains no write command ids at all.
/// </summary>
public sealed record SmuProfile(
    CpuGeneration Generation,
    string Name,
    uint GetCoCommand,
    uint GetPboScalarCommand,
    uint GetBoostLimitCommand,
    uint CoreFuseAddress,
    int CoreFuseShift,
    int CoMin,
    int CoMax)
{
    /// <summary>Stride between per-CCD fuse registers: CCD n sits at <c>address + (n &lt;&lt; 25)</c>.</summary>
    public const int CcdFuseStrideShift = 25;

    public const int SlotsPerCcd = 8;

    /// <summary>The only SMU message ids the helper may send. All of them read state.</summary>
    public IReadOnlySet<uint> ReadCommands { get; } = new HashSet<uint> { GetCoCommand, GetPboScalarCommand, GetBoostLimitCommand };

    public static SmuProfile? For(CpuGeneration generation) => generation switch
    {
        CpuGeneration.Zen4Raphael => new SmuProfile(generation, "Zen 4 (Raphael)", 0xD5, 0x6D, 0x6E, 0x30081CD0, 0, -50, 30),
        CpuGeneration.Zen5GraniteRidge => new SmuProfile(generation, "Zen 5 (Granite Ridge)", 0xD5, 0x6D, 0x6E, 0x304A03DC, 0, -50, 10),
        _ => null,
    };

    public uint FuseAddressForCcd(int ccd) => CoreFuseAddress + ((uint)ccd << CcdFuseStrideShift);
}

/// <summary>Curve Optimizer argument encoding for Zen 3/4/5 (CCD in bits 31:28, slot in bits 23:20, value in 15:0).</summary>
public static class CoEncoding
{
    /// <summary>Argument for the per-core CO read: the core's address with a zero value field.</summary>
    public static uint ReadArgument(int ccd, int slot)
    {
        if (ccd is < 0 or > 15) throw new ArgumentOutOfRangeException(nameof(ccd));
        if (slot is < 0 or >= SmuProfile.SlotsPerCcd) throw new ArgumentOutOfRangeException(nameof(slot));
        return ((uint)ccd << 28) | ((uint)slot << 20);
    }

    /// <summary>The CO value from the response's first argument (low 16 bits, two's complement).</summary>
    public static int Decode(uint response)
    {
        int raw = (int)(response & 0xFFFF);
        return raw < 0x8000 ? raw : raw - 0x10000;
    }
}
