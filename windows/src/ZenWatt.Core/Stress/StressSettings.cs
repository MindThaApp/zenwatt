using System.Text.Json;

namespace ZenWatt.Core.Stress;

/// <summary>The user's stability-test choices, kept in ZenWatt's own settings file.</summary>
public sealed record StressSettings(string? CoreCyclerFolder, StressProgram Program = StressProgram.Prime95, int MinutesPerCore = 6)
{
    private static readonly JsonSerializerOptions Json = new() { WriteIndented = true, Converters = { new System.Text.Json.Serialization.JsonStringEnumConverter() } };

    public static StressSettings Empty => new(CoreCyclerFolder: null);

    public static string Path => System.IO.Path.Combine(DataFolder.Root, "stress-settings.json");

    public StressOptions Options => new(Program, StressOptions.MinuteChoices.Contains(MinutesPerCore) ? MinutesPerCore : 6);

    public static StressSettings Load(string? path = null)
    {
        string p = path ?? Path;
        try
        {
            return File.Exists(p) ? JsonSerializer.Deserialize<StressSettings>(File.ReadAllText(p), Json) ?? Empty : Empty;
        }
        catch (Exception e) when (e is JsonException or IOException or UnauthorizedAccessException)
        {
            return Empty;
        }
    }

    public void Save(string? path = null)
    {
        string p = path ?? Path;
        Directory.CreateDirectory(System.IO.Path.GetDirectoryName(p)!);
        File.WriteAllText(p, JsonSerializer.Serialize(this, Json));
    }
}
