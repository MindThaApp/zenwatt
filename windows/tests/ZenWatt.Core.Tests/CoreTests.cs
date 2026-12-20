using ZenWatt.Core;

namespace ZenWatt.Core.Tests;

public class CpuIdentityTests
{
    [Theory]
    [InlineData("AuthenticAMD", 0x1A, 0x44, CpuGeneration.Zen5GraniteRidge)]
    [InlineData("AuthenticAMD", 0x19, 0x61, CpuGeneration.Zen4Raphael)]
    [InlineData("AuthenticAMD", 0x19, 0x21, CpuGeneration.OtherAmd)]
    [InlineData("AuthenticAMD", 0x1A, 0x70, CpuGeneration.OtherAmd)]
    [InlineData("GenuineIntel", 0x06, 0xB7, CpuGeneration.NotAmd)]
    public void Classifies(string vendor, int family, int model, CpuGeneration expected) =>
        Assert.Equal(expected, CpuIdentity.Classify(vendor, family, model));

    [Fact]
    public void DecodesZen5Signature()
    {
        // 9900X: family 1Ah (0Fh + 0Bh), model 44h, stepping 0.
        (int family, int model, int stepping) = CpuIdentity.DecodeSignature(0x00B40F40);
        Assert.Equal((0x1A, 0x44, 0), (family, model, stepping));
    }
}

public class CoEncodingTests
{
    [Fact]
    public void ReadArgumentPacksCcdAndSlot() => Assert.Equal(0x10500000u, CoEncoding.ReadArgument(1, 5));

    [Theory]
    [InlineData(0x0000FFE2u, -30)]
    [InlineData(0x00000000u, 0)]
    [InlineData(0x0000000Au, 10)]
    [InlineData(0x1050FFCEu, -50)]
    public void DecodesTwosComplement(uint response, int expected) => Assert.Equal(expected, CoEncoding.Decode(response));

    [Fact]
    public void RejectsSlotOutsideCcd() => Assert.Throws<ArgumentOutOfRangeException>(() => CoEncoding.ReadArgument(0, 8));

    [Fact]
    public void ProfileHoldsOnlyReadCommands()
    {
        SmuProfile p = SmuProfile.For(CpuGeneration.Zen5GraniteRidge)!;
        Assert.Equal(new HashSet<uint> { 0xD5, 0x6D, 0x6E }, p.ReadCommands.ToHashSet());
        Assert.DoesNotContain(0x06u, p.ReadCommands);
        Assert.DoesNotContain(0x07u, p.ReadCommands);
        Assert.Equal(0x304A03DCu + (1u << 25), p.FuseAddressForCcd(1));
    }
}

public class CoreMapTests
{
    private static List<OsCore> TwoCcdsOfSix() =>
        [.. Enumerable.Range(0, 12).Select(i => new OsCore(i, i / 6))];

    [Fact]
    public void MapsCoresOntoLiveSlotsInOrder()
    {
        // CCD 0 has slots 2 and 5 fused off; CCD 1 has slots 0 and 7 fused off.
        var fuses = new Dictionary<int, uint?> { [0] = 0b0010_0100, [1] = 0b1000_0001 };
        CoreMapResult r = CoreMap.Build(TwoCcdsOfSix(), fuses, 0);
        Assert.True(r.IsProven);
        Assert.Equal([0, 1, 3, 4, 6, 7], r.Cores.Where(c => c.Ccd == 0).Select(c => c.Slot));
        Assert.Equal([1, 2, 3, 4, 5, 6], r.Cores.Where(c => c.Ccd == 1).Select(c => c.Slot));
        Assert.Equal(6, r.Cores.Single(c => c.Ccd == 1 && c.Slot == 1).OsCore);
    }

    [Fact]
    public void FailsClosedWhenFuseDisagreesWithWindows()
    {
        var fuses = new Dictionary<int, uint?> { [0] = 0b0000_0100, [1] = 0b1000_0001 };
        CoreMapResult r = CoreMap.Build(TwoCcdsOfSix(), fuses, 0);
        Assert.False(r.IsProven);
        Assert.Empty(r.Cores);
        Assert.Contains("7 live slots", r.Error);
    }

    [Fact]
    public void FailsClosedWhenFuseUnreadable()
    {
        CoreMapResult r = CoreMap.Build(TwoCcdsOfSix(), new Dictionary<int, uint?> { [0] = 0x24, [1] = null }, 0);
        Assert.False(r.IsProven);
        Assert.Contains("CCD 1", r.Error);
    }

    [Fact]
    public void RejectsAllOnesFuse()
    {
        CoreMapResult r = CoreMap.Build(TwoCcdsOfSix(), new Dictionary<int, uint?> { [0] = 0xFFFFFFFF, [1] = 0x81 }, 0);
        Assert.False(r.IsProven);
    }

    [Fact]
    public void TopologyAssignsCcdFromL3()
    {
        var cores = Enumerable.Range(0, 4).Select(i => (IReadOnlyCollection<int>)new[] { 2 * i, (2 * i) + 1 }).Reverse().ToList();
        var l3 = new List<IReadOnlyCollection<int>> { new[] { 4, 5, 6, 7 }, new[] { 0, 1, 2, 3 } };
        IReadOnlyList<OsCore> t = Topology.FromMasks(cores, l3);
        Assert.Equal([0, 0, 1, 1], t.Select(c => c.Ccd));
        Assert.Equal([0, 1, 2, 3], t.Select(c => c.Index));
    }
}

public class EventHistoryTests
{
    [Theory]
    [InlineData("0x0000007e (0xffffffffc0000005, 0x0, 0x0, 0x0)", 0x7Eu)]
    [InlineData("0x00000133 (0x0000000000000001, 0x0000000000001e00)", 0x133u)]
    [InlineData("", null)]
    [InlineData("no code", null)]
    public void ParsesBugcheck(string text, uint? expected) => Assert.Equal(expected, EventHistory.ParseBugcheck(text));

    [Fact]
    public void ParsesApicId() =>
        Assert.Equal(13, EventHistory.ParseApicId("A corrected hardware error has occurred.\r\nComponent: Processor Core\r\nProcessor APIC ID: 13\r\n"));

    [Theory]
    [InlineData(EventHistory.WheaProvider, 18, StabilityEventKind.WheaFatal)]
    [InlineData(EventHistory.WheaProvider, 19, StabilityEventKind.WheaCorrected)]
    [InlineData(EventHistory.BugcheckProvider, 1001, StabilityEventKind.Bugcheck)]
    [InlineData(EventHistory.KernelPowerProvider, 41, StabilityEventKind.UnexpectedPowerLoss)]
    [InlineData(EventHistory.EventLogProvider, 6008, StabilityEventKind.UnexpectedShutdown)]
    public void Classifies(string provider, int id, StabilityEventKind kind) => Assert.Equal(kind, EventHistory.Classify(provider, id));

    [Fact]
    public void NamesOwnersBugchecks()
    {
        Assert.Equal("SYSTEM_THREAD_EXCEPTION_NOT_HANDLED", EventHistory.BugcheckName(0x7E));
        Assert.Equal("DPC_WATCHDOG_VIOLATION", EventHistory.BugcheckName(0x133));
        Assert.Equal("KMODE_EXCEPTION_NOT_HANDLED", EventHistory.BugcheckName(0x1E));
    }
}

public class BaselineTests
{
    [Fact]
    public void Zen5LimitsReadFromHeaderAndGated()
    {
        float[] f = new float[400];
        f[2] = 162; f[8] = 120; f[63] = 1e9f;
        var (ppt, tdc, edc) = PmTableLimits.ReadZen5(0x620205, f);
        Assert.Equal(162f, ppt);
        Assert.Equal(120f, tdc);
        Assert.Null(edc);
        Assert.Equal((null, null, null), PmTableLimits.ReadZen5(0x540104, f));
    }

    [Fact]
    public void FloatsUnpackLowHalfFirst()
    {
        long word = ((long)BitConverter.SingleToInt32Bits(2f) << 32) | (uint)BitConverter.SingleToInt32Bits(1f);
        Assert.Equal([1f, 2f], PmTableLimits.ToFloats([word]));
    }

    [Fact]
    public void BaselinePathMustBeJsonInsideFolder()
    {
        string folder = Path.Combine(Path.GetTempPath(), "zw-paths");
        Assert.True(DataFolder.IsBaselinePath(Path.Combine(folder, "baseline-1.json"), folder));
        Assert.False(DataFolder.IsBaselinePath(Path.Combine(folder, "sub", "baseline-1.json"), folder));
        Assert.False(DataFolder.IsBaselinePath(Path.Combine(folder, "..", "x.json"), folder));
        Assert.False(DataFolder.IsBaselinePath(Path.Combine(folder, "baseline-1.txt"), folder));
        Assert.False(DataFolder.IsBaselinePath(@"C:\Windows\System32\x.json", folder));
    }

    [Fact]
    public void JsonRoundTrips()
    {
        var b = new BaselineReport { Cpu = "x", Cores = [new CoreBaseline(0, 0, 0, -15, true)], PboScalar = 1 };
        BaselineReport back = BaselineReport.FromJson(b.ToJson())!;
        Assert.Equal(-15, back.Cores[0].Co);
        Assert.True(back.CoreMapProven);
        Assert.Null(BaselineReport.FromJson("{ not json"));
    }
}

public class EventSummaryTests
{
    private static StabilityEvent E(StabilityEventKind k, uint? code) => new(DateTime.Now, k, 0, "p", code, null, "s");

    [Fact]
    public void MVariantNormalisesToBaseCode()
    {
        Assert.Equal(0x7Eu, EventHistory.Normalize(0x1000007E));
        Assert.Equal(0x133u, EventHistory.Normalize(0x133));
        Assert.Equal("SYSTEM_THREAD_EXCEPTION_NOT_HANDLED", EventHistory.BugcheckName(0x1000007E));
    }

    [Fact]
    public void OneCrashIsCountedOnce()
    {
        var events = new List<StabilityEvent>
        {
            E(StabilityEventKind.Bugcheck, 0x7E),
            E(StabilityEventKind.UnexpectedPowerLoss, 0x1000007E),
            E(StabilityEventKind.UnexpectedShutdown, null),
        };
        IReadOnlyList<string> lines = EventHistory.SummaryLines(events);
        Assert.Contains("0x7E SYSTEM_THREAD_EXCEPTION_NOT_HANDLED: 1", lines);
        Assert.Contains("WHEA hardware errors: none", lines);
    }

    [Fact]
    public void FallsBackToRestartRecordsWithoutDumps()
    {
        IReadOnlyList<string> lines = EventHistory.SummaryLines([E(StabilityEventKind.UnexpectedPowerLoss, 0x133)]);
        Assert.Contains("0x133 DPC_WATCHDOG_VIOLATION: 1", lines);
    }
}
