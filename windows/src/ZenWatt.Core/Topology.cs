using System.Runtime.InteropServices;

namespace ZenWatt.Core;

/// <summary>Physical cores and their CCD (L3 group), from GetLogicalProcessorInformationEx.</summary>
public static class Topology
{
    /// <summary>
    /// Numbers cores by their lowest logical processor and CCDs by their lowest logical processor, then gives each core
    /// the CCD whose L3 contains it. Logical processors are global indexes (group * 64 + bit).
    /// </summary>
    public static IReadOnlyList<OsCore> FromMasks(IReadOnlyList<IReadOnlyCollection<int>> cores, IReadOnlyList<IReadOnlyCollection<int>> l3Caches)
    {
        var l3 = l3Caches.Where(c => c.Count > 0).OrderBy(c => c.Min()).ToList();
        var result = new List<OsCore>();
        int index = 0;
        foreach (IReadOnlyCollection<int> core in cores.Where(c => c.Count > 0).OrderBy(c => c.Min()))
        {
            int first = core.Min();
            int ccd = l3.FindIndex(c => c.Contains(first));
            result.Add(new OsCore(index++, ccd < 0 ? 0 : ccd));
        }
        return result;
    }

    public static IReadOnlyList<OsCore> Read()
    {
        var cores = new List<IReadOnlyCollection<int>>();
        var l3 = new List<IReadOnlyCollection<int>>();
        uint length = 0;
        GetLogicalProcessorInformationEx(RelationAll, IntPtr.Zero, ref length);
        if (length == 0)
            return [];
        IntPtr buffer = Marshal.AllocHGlobal((int)length);
        try
        {
            if (!GetLogicalProcessorInformationEx(RelationAll, buffer, ref length))
                return [];
            int offset = 0;
            while (offset < length)
            {
                IntPtr entry = buffer + offset;
                int relationship = Marshal.ReadInt32(entry, 0);
                int size = Marshal.ReadInt32(entry, 4);
                if (size <= 0)
                    break;
                if (relationship == RelationProcessorCore)
                    cores.Add(ReadGroupMasks(entry + 8, groupCountOffset: 22, masksOffset: 24));
                else if (relationship == RelationCache && Marshal.ReadByte(entry + 8, 0) == 3)
                    l3.Add(ReadGroupMasks(entry + 8, groupCountOffset: 30, masksOffset: 32));
                offset += size;
            }
        }
        finally
        {
            Marshal.FreeHGlobal(buffer);
        }
        return FromMasks(cores, l3);
    }

    private static List<int> ReadGroupMasks(IntPtr body, int groupCountOffset, int masksOffset)
    {
        int groupCount = Math.Max(1, (int)(ushort)Marshal.ReadInt16(body, groupCountOffset));
        var processors = new List<int>();
        for (int g = 0; g < groupCount; g++)
        {
            IntPtr affinity = body + masksOffset + (g * 16);
            ulong mask = (ulong)Marshal.ReadInt64(affinity, 0);
            int group = (ushort)Marshal.ReadInt16(affinity, 8);
            for (int bit = 0; bit < 64; bit++)
                if (((mask >> bit) & 1) != 0)
                    processors.Add((group * 64) + bit);
        }
        return processors;
    }

    private const int RelationProcessorCore = 0;
    private const int RelationCache = 2;
    private const int RelationAll = 0xFFFF;

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetLogicalProcessorInformationEx(int relationshipType, IntPtr buffer, ref uint returnedLength);
}
