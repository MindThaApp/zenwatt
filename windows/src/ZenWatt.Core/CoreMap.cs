namespace ZenWatt.Core;

/// <summary>One physical core as Windows numbers it, and the CCD (L3 group) it sits in.</summary>
public sealed record OsCore(int Index, int Ccd);

/// <summary>Where the SMU addresses a Windows core: CCD and physical slot (0-7).</summary>
public sealed record CoreAddress(int OsCore, int Ccd, int Slot);

public sealed record CoreMapResult(IReadOnlyList<CoreAddress> Cores, string? Error)
{
    public bool IsProven => Error is null;
}

/// <summary>
/// Maps Windows cores to SMU slots from each CCD's core-disable fuse (bit set = slot fused off), the rule the
/// Linux ZenWatt uses (smu/driver.py): the CCD's cores in ascending order take its live slots in ascending order.
/// Any disagreement fails closed with a reason instead of guessing.
/// </summary>
public static class CoreMap
{
    public static CoreMapResult Build(IReadOnlyList<OsCore> cores, IReadOnlyDictionary<int, uint?> fuseByCcd, int fuseShift)
    {
        var result = new List<CoreAddress>();
        foreach (IGrouping<int, OsCore> group in cores.GroupBy(c => c.Ccd).OrderBy(g => g.Key))
        {
            int ccd = group.Key;
            var ordered = group.OrderBy(c => c.Index).ToList();
            if (!fuseByCcd.TryGetValue(ccd, out uint? fuse) || fuse is null)
                return new CoreMapResult([], $"The core-disable fuse of CCD {ccd} could not be read, so the core layout is unproven.");
            if (fuse == 0xFFFFFFFF)
                return new CoreMapResult([], $"The core-disable fuse of CCD {ccd} read as FFFFFFFFh, which is not a valid fuse value.");

            int disabled = (int)((fuse.Value >> fuseShift) & 0xFF);
            var live = Enumerable.Range(0, SmuProfile.SlotsPerCcd).Where(s => ((disabled >> s) & 1) == 0).ToList();
            if (live.Count != ordered.Count)
                return new CoreMapResult([],
                    $"CCD {ccd}: the fuse ({disabled:X2}h) leaves {live.Count} live slots, but Windows reports {ordered.Count} cores.");
            for (int i = 0; i < ordered.Count; i++)
                result.Add(new CoreAddress(ordered[i].Index, ccd, live[i]));
        }
        if (result.Count == 0)
            return new CoreMapResult([], "Windows reported no processor cores.");
        return new CoreMapResult(result, null);
    }
}
