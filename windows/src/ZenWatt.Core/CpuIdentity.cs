using System.Runtime.Intrinsics.X86;
using System.Text;

namespace ZenWatt.Core;

/// <summary>CPU generations this build knows. Only the desktop Zen 4 and Zen 5 dies are supported.</summary>
public enum CpuGeneration
{
    NotAmd,
    OtherAmd,
    Zen4Raphael,
    Zen5GraniteRidge,
}

/// <summary>Vendor, family, model and brand from CPUID; no driver needed.</summary>
public sealed record CpuIdentity(string Vendor, int Family, int Model, int Stepping, string Brand)
{
    public CpuGeneration Generation => Classify(Vendor, Family, Model);

    public bool IsSupported => Generation is CpuGeneration.Zen4Raphael or CpuGeneration.Zen5GraniteRidge;

    public string FamilyText => $"family {Family:X2}h, model {Model:X2}h, stepping {Stepping}";

    /// <summary>Family/model ranges as in the Linux ZenWatt command table (smu/commands.py).</summary>
    public static CpuGeneration Classify(string vendor, int family, int model)
    {
        if (vendor != "AuthenticAMD")
            return CpuGeneration.NotAmd;
        if (family == 0x19 && model is >= 0x60 and <= 0x6F)
            return CpuGeneration.Zen4Raphael;
        if (family == 0x1A && model is >= 0x40 and <= 0x4F)
            return CpuGeneration.Zen5GraniteRidge;
        return CpuGeneration.OtherAmd;
    }

    /// <summary>Decodes CPUID leaf 1 EAX the standard way (extended family only when the base family is 0Fh).</summary>
    public static (int Family, int Model, int Stepping) DecodeSignature(uint eax)
    {
        int baseFamily = (int)((eax >> 8) & 0xF);
        int baseModel = (int)((eax >> 4) & 0xF);
        int extFamily = (int)((eax >> 20) & 0xFF);
        int extModel = (int)((eax >> 16) & 0xF);
        int family = baseFamily == 0xF ? baseFamily + extFamily : baseFamily;
        int model = baseFamily is 0xF or 0x6 ? (extModel << 4) | baseModel : baseModel;
        return (family, model, (int)(eax & 0xF));
    }

    public static CpuIdentity Read()
    {
        if (!X86Base.IsSupported)
            return new CpuIdentity("unknown", 0, 0, 0, "Not an x86 processor");

        (int _, int ebx, int ecx, int edx) = X86Base.CpuId(0, 0);
        string vendor = Encoding.ASCII.GetString(
            [.. BitConverter.GetBytes(ebx), .. BitConverter.GetBytes(edx), .. BitConverter.GetBytes(ecx)]);
        (int eax1, _, _, _) = X86Base.CpuId(1, 0);
        (int family, int model, int stepping) = DecodeSignature((uint)eax1);

        var brand = new StringBuilder();
        (int maxExt, _, _, _) = X86Base.CpuId(unchecked((int)0x80000000), 0);
        if ((uint)maxExt >= 0x80000004)
        {
            for (uint leaf = 0x80000002; leaf <= 0x80000004; leaf++)
            {
                (int a, int b, int c, int d) = X86Base.CpuId(unchecked((int)leaf), 0);
                foreach (int r in new[] { a, b, c, d })
                    brand.Append(Encoding.ASCII.GetString(BitConverter.GetBytes(r)));
            }
        }
        return new CpuIdentity(vendor, family, model, stepping, brand.ToString().TrimEnd('\0').Trim());
    }
}
