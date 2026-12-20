using ZenWatt.Core;
using ZenWatt.Core.Stress;

namespace ZenWatt.Core.Tests;

public class CoreCyclerConfigTests
{
    private const string Defaults = """
        [General]
        useConfigFile = configs\evil.ini
        stressTestProgram = AIDA64
        runtimePerCore = auto
        maxIterations = 10000
        coresToIgnore =
        stopOnError = 1
        beepOnError = 1

        [Prime95]
        mode = SSE

        [yCruncher]
        mode = 04-P4P

        [AutomaticTestMode]
        enableAutomaticAdjustment = 1
        enableResumeAfterUnexpectedExit = 1

        [Logging]
        useWindowsEventLog = 1

        [Update]
        enableUpdateCheck = 1
        """;

    [Fact]
    public void Build_forces_every_safety_setting()
    {
        string ini = CoreCyclerConfig.Build(Defaults, new StressOptions(StressProgram.Prime95, 6));
        Assert.True(CoreCyclerConfig.IsSafe(ini));
        Assert.Equal("0", CoreCyclerConfig.Read(ini, "AutomaticTestMode", "enableAutomaticAdjustment"));
        Assert.Equal("0", CoreCyclerConfig.Read(ini, "AutomaticTestMode", "enableResumeAfterUnexpectedExit"));
        Assert.Equal("", CoreCyclerConfig.Read(ini, "General", "useConfigFile"));
        Assert.Equal("0", CoreCyclerConfig.Read(ini, "Logging", "useWindowsEventLog"));
        Assert.Equal("0", CoreCyclerConfig.Read(ini, "Update", "enableUpdateCheck"));
        Assert.Equal("1", CoreCyclerConfig.Read(ini, "General", "maxIterations"));
    }

    [Fact]
    public void Build_sets_the_chosen_test()
    {
        string ini = CoreCyclerConfig.Build(Defaults, new StressOptions(StressProgram.YCruncher, 20, [3, 5]));
        Assert.Equal("YCRUNCHER", CoreCyclerConfig.Read(ini, "General", "stressTestProgram"));
        Assert.Equal("20m", CoreCyclerConfig.Read(ini, "General", "runtimePerCore"));
        Assert.Equal("3, 5", CoreCyclerConfig.Read(ini, "General", "coresToIgnore"));
    }

    [Fact]
    public void Apply_is_section_aware()
    {
        string ini = CoreCyclerConfig.Apply(Defaults, [("yCruncher", "mode", "00-x86")]);
        Assert.Equal("SSE", CoreCyclerConfig.Read(ini, "Prime95", "mode"));
        Assert.Equal("00-x86", CoreCyclerConfig.Read(ini, "yCruncher", "mode"));
    }

    [Fact]
    public void Missing_keys_and_sections_are_added()
    {
        string ini = CoreCyclerConfig.Build("[General]\nstressTestProgram = PRIME95\n", StressOptions.Default);
        Assert.True(CoreCyclerConfig.IsSafe(ini));
        Assert.Equal("0", CoreCyclerConfig.Read(ini, "AutomaticTestMode", "enableAutomaticAdjustment"));
    }

    [Fact]
    public void Unsafe_text_is_detected()
    {
        Assert.False(CoreCyclerConfig.IsSafe(Defaults));
    }
}

public class CoreCyclerLogTests
{
    private static readonly string[] Header =
    [
        "19:39:49 - Iteration 1",
        "19:39:49 - Set to Core 0 (CPU 1)",
        "           Running for 6 minutes...",
        "           Progress 1/12 | Iteration 1/1 | Runtime 00h 00m 06s",
    ];

    [Fact]
    public void Header_setting_lines_are_not_whea_findings()
    {
        StressProgress p = CoreCyclerLog.Parse(["Check for WHEA errors: ................ ENABLED", "+++ lookforwheaerrors = 1", .. Header]);
        Assert.False(p.WheaSeen);
    }

    [Fact]
    public void Reads_the_current_core_and_progress()
    {
        StressProgress p = CoreCyclerLog.Parse(Header);
        Assert.Equal(1, p.Iteration);
        Assert.Equal(0, p.CurrentCore);
        Assert.Equal(1, p.CoreIndex);
        Assert.Equal(12, p.CoreCount);
        Assert.Equal(CoreOutcome.Testing, Assert.Single(p.Cores).Outcome);
        Assert.False(p.Finished);
    }

    [Fact]
    public void Next_core_marks_the_previous_one_passed()
    {
        StressProgress p = CoreCyclerLog.Parse([.. Header, "           Test completed in 00h 06m 00s", "19:45:59 - Set to Core 1 (CPU 2)"]);
        Assert.Equal(CoreOutcome.Passed, p.Cores.Single(c => c.Core == 0).Outcome);
        Assert.Equal(1, p.CurrentCore);
    }

    [Fact]
    public void Errors_stay_errors()
    {
        StressProgress p = CoreCyclerLog.Parse(
        [
            .. Header,
            "ERROR: 19:41:02",
            "ERROR: There has been an error while running PRIME95!",
            "ERROR: At Core 0 (CPU 1)",
            "ERROR MESSAGE: FATAL ERROR: Rounding was 0.5, expected less than 0.4",
            "19:41:12 - Set to Core 1 (CPU 2)",
            "           Test completed in 00h 06m 00s",
        ]);
        CoreResult c0 = p.Cores.Single(c => c.Core == 0);
        Assert.Equal(CoreOutcome.Error, c0.Outcome);
        Assert.Contains("Rounding", c0.Detail);
        Assert.Equal(CoreOutcome.Passed, p.Cores.Single(c => c.Core == 1).Outcome);
        Assert.Equal([0], p.ErrorCores);
    }

    [Fact]
    public void Whea_warning_on_another_core_is_not_an_error_of_this_core()
    {
        StressProgress p = CoreCyclerLog.Parse([.. Header, "WARNING: 19:41:02", "WARNING: There seems to have been a WHEA error while running this test!", "WARNING: At Core 0 (CPU 1)"]);
        Assert.True(p.WheaSeen);
        Assert.Empty(p.ErrorCores);
    }

    [Fact]
    public void Whea_error_on_the_tested_core_is_an_error()
    {
        StressProgress p = CoreCyclerLog.Parse([.. Header, "ERROR: At Core 0 (APIC ID 0 = Core 0)"]);
        Assert.Equal("WHEA error on this core", p.Cores.Single().Detail);
    }

    [Fact]
    public void Summary_marks_finished_and_last_core_passed()
    {
        StressProgress p = CoreCyclerLog.Parse([.. Header, "Iterations:   1 started / 1 completed", "No core has thrown an error"]);
        Assert.True(p.Finished);
        Assert.Null(p.CurrentCore);
        Assert.Equal(CoreOutcome.Passed, p.Cores.Single().Outcome);
    }

    [Fact]
    public void Summary_error_list_is_read()
    {
        StressProgress p = CoreCyclerLog.Parse([.. Header, "The following cores have thrown an error: 3, 7", "Iterations:   1 started / 1 completed"]);
        Assert.Equal([3, 7], p.ErrorCores.OrderBy(c => c));
    }

    [Fact]
    public void Fatal_error_is_read()
    {
        StressProgress p = CoreCyclerLog.Parse(["FATAL ERROR: Could not find Prime95"]);
        Assert.Equal("Could not find Prime95", p.FatalError);
    }
}

public sealed class TempFolder : IDisposable
{
    public string Path { get; } = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "zw-test-" + Guid.NewGuid().ToString("N"));

    public TempFolder() => Directory.CreateDirectory(Path);

    public string File(string rel, string text = "x")
    {
        string p = System.IO.Path.Combine(Path, rel);
        Directory.CreateDirectory(System.IO.Path.GetDirectoryName(p)!);
        System.IO.File.WriteAllText(p, text);
        return p;
    }

    // Test-owned folder made by this class under %TEMP%.
    public void Dispose() => Directory.Delete(Path, recursive: true);
}

public class CoreCyclerFolderTests
{
    private static void FakeInstall(TempFolder t, bool p95 = true)
    {
        t.File("script-corecycler.ps1", "<# header #>\n$version = '0.10.1.0'\n");
        t.File("LICENSE", "Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International\n");
        t.File(@"configs\default.config.ini", "[General]\nstressTestProgram = PRIME95\n[AutomaticTestMode]\nenableAutomaticAdjustment = 1\n");
        t.File(@"helpers\WriteConsoleToWriteFileWrapper.exe");
        t.File(@"tools\APICID.exe");
        t.File(@"tools\pbocli\pbotest.exe");
        t.File(@"tools\PBO2Tuner\PBO2Tuner.exe");
        if (p95)
            t.File(@"test_programs\p95\prime95.exe");
    }

    [Fact]
    public void Probe_reads_version_and_licence()
    {
        using var t = new TempFolder();
        FakeInstall(t);
        CoreCyclerInstall i = CoreCyclerFolder.Probe(t.Path);
        Assert.True(i.IsUsable);
        Assert.Equal("0.10.1.0", i.Version);
        Assert.StartsWith("Creative Commons Attribution-NonCommercial", i.LicenseName);
        Assert.True(i.HasPrime95);
        Assert.False(i.HasYCruncher);
    }

    [Fact]
    public void Probe_names_the_missing_piece()
    {
        using var t = new TempFolder();
        Assert.Equal($"{CoreCyclerFolder.Script} is missing", CoreCyclerFolder.Probe(t.Path).Problem);
        FakeInstall(t, p95: false);
        Assert.Equal("neither Prime95 nor y-cruncher is in test_programs", CoreCyclerFolder.Probe(t.Path).Problem);
        Assert.Equal("the folder does not exist", CoreCyclerFolder.Probe(System.IO.Path.Combine(t.Path, "nope")).Problem);
    }

    [Fact]
    public void Workspace_copies_only_what_a_test_needs_and_writes_a_safe_config()
    {
        using var src = new TempFolder();
        using var ws = new TempFolder();
        FakeInstall(src);
        string before = File.ReadAllText(System.IO.Path.Combine(src.Path, CoreCyclerFolder.DefaultConfig));
        string root = System.IO.Path.Combine(ws.Path, "corecycler");

        string script = StressWorkspace.Prepare(CoreCyclerFolder.Probe(src.Path), StressOptions.Default, root);

        Assert.Equal(System.IO.Path.Combine(root, CoreCyclerFolder.Script), script);
        Assert.True(File.Exists(System.IO.Path.Combine(root, CoreCyclerFolder.Prime95Exe)));
        Assert.True(File.Exists(System.IO.Path.Combine(root, CoreCyclerFolder.ApicTool)));
        Assert.False(Directory.Exists(System.IO.Path.Combine(root, @"tools\pbocli")));
        Assert.False(Directory.Exists(System.IO.Path.Combine(root, @"tools\PBO2Tuner")));
        Assert.True(CoreCyclerConfig.IsSafe(File.ReadAllText(System.IO.Path.Combine(root, "config.ini"))));
        // The user's folder is unchanged: no config.ini, no logs, same default config.
        Assert.False(File.Exists(System.IO.Path.Combine(src.Path, "config.ini")));
        Assert.False(Directory.Exists(System.IO.Path.Combine(src.Path, "logs")));
        Assert.Equal(before, File.ReadAllText(System.IO.Path.Combine(src.Path, CoreCyclerFolder.DefaultConfig)));
    }

    [Fact]
    public void Workspace_refuses_a_folder_it_did_not_make()
    {
        using var src = new TempFolder();
        using var ws = new TempFolder();
        FakeInstall(src);
        ws.File("someone-elses.txt");
        Assert.Throws<InvalidOperationException>(() => StressWorkspace.Prepare(CoreCyclerFolder.Probe(src.Path), StressOptions.Default, ws.Path));
        Assert.False(File.Exists(System.IO.Path.Combine(ws.Path, "config.ini")));
    }

    [Fact]
    public void Workspace_refuses_to_nest_with_the_source()
    {
        using var src = new TempFolder();
        FakeInstall(src);
        Assert.Throws<InvalidOperationException>(() => StressWorkspace.Prepare(CoreCyclerFolder.Probe(src.Path), StressOptions.Default, System.IO.Path.Combine(src.Path, "work")));
    }

    [Fact]
    public void Never_copied_tools_are_not_in_any_needed_list()
    {
        foreach (StressProgram p in Enum.GetValues<StressProgram>())
            foreach (string never in StressWorkspace.NeverCopied)
                Assert.DoesNotContain(StressWorkspace.Needed(p), n => n.StartsWith(never, StringComparison.OrdinalIgnoreCase) || never.StartsWith(n + @"\", StringComparison.OrdinalIgnoreCase) || n == "tools");
    }
}

public class StressRunTests
{
    [Fact]
    public void Run_record_round_trips()
    {
        var r = new StressRunRecord(new DateTime(2026, 12, 20, 10, 0, 0), StressProgram.Prime95, 6, "0.10.1.0", @"C:\w", 42, @"C:\w\logs\a.log");
        StressRunRecord back = StressRunRecord.FromJson(r.ToJson())!;
        Assert.Equal(r, back);
    }

    [Fact]
    public void Save_refuses_paths_outside_its_folder()
    {
        using var t = new TempFolder();
        var r = new StressRunRecord(DateTime.Now, StressProgram.Prime95, 6, null, t.Path, 1);
        Assert.Throws<InvalidOperationException>(() => StressRuns.Save(System.IO.Path.Combine(t.Path, "..", "x.json"), r, t.Path));
        var now = new DateTime(2026, 12, 20, 10, 0, 0);
        string path = StressRuns.NewPath(now, t.Path);
        StressRuns.Save(path, r, t.Path);
        Assert.EndsWith("run-20261220-100000 (2).json", StressRuns.NewPath(now, t.Path));
        Assert.Equal(r, StressRuns.Latest(t.Path)!.Value.Record);
    }

    [Fact]
    public void Interruption_names_a_bugcheck_and_the_core()
    {
        var start = new DateTime(2026, 12, 20, 14, 0, 0);
        var run = new StressRunRecord(start, StressProgram.Prime95, 6, null, "w", 1);
        var progress = CoreCyclerLog.Parse(["14:01:00 - Set to Core 4 (CPU 8)"]);
        StabilityEvent bug = new(start.AddMinutes(2), StabilityEventKind.Bugcheck, 1001, "x", 0x7E, null, "Bugcheck 0x7E");
        StabilityEvent old = new(start.AddDays(-1), StabilityEventKind.Bugcheck, 1001, "x", 0x50, null, "Bugcheck 0x50");
        string text = StressRuns.DescribeInterruption(run, [old, bug], progress)!;
        Assert.Contains("core 4", text);
        Assert.Contains("0x7E", text);
        Assert.Null(StressRuns.DescribeInterruption(run, [old], progress));
    }
}

public class StressStateModelTests
{
    private static readonly CoreCyclerInstall Good = new(@"C:\cc", "0.10.1.0", "CC BY-NC-SA", true, false, null);

    private static StressInputs In(CoreCyclerInstall? install = null, bool preparing = false, bool running = false, bool stopping = false,
        StressProgress? progress = null, RunOutcome? outcome = null, string? detail = null, IReadOnlyList<string>? other = null, StressOptions? options = null, bool cpu = true) =>
        new(cpu, install, options ?? StressOptions.Default, other ?? [], preparing, running, stopping, progress ?? StressProgress.Empty, outcome, detail, 12);

    private static StressProgress Done(params int[] errors) =>
        new(1, null, 12, 12, [.. Enumerable.Range(0, 12).Select(c => new CoreResult(c, errors.Contains(c) ? CoreOutcome.Error : CoreOutcome.Passed, null))], false, true, null);

    public static TheoryData<string, StressState, StressAction, bool> Cases => new()
    {
        { "hidden", StressState.Hidden, StressAction.None, false },
        { "notsetup", StressState.NotSetUp, StressAction.ChooseFolder, false },
        { "invalid", StressState.FolderInvalid, StressAction.ChooseFolder, false },
        { "programmissing", StressState.ProgramMissing, StressAction.None, false },
        { "other", StressState.OtherTestRunning, StressAction.CheckAgain, false },
        { "ready", StressState.Ready, StressAction.StartTest, true },
        { "preparing", StressState.Preparing, StressAction.None, false },
        { "running", StressState.Running, StressAction.StopTest, false },
        { "stopping", StressState.Stopping, StressAction.None, false },
        { "passed", StressState.Passed, StressAction.CopyResults, true },
        { "errors", StressState.ErrorsFound, StressAction.CopyResults, true },
        { "stopped", StressState.StoppedByUser, StressAction.StartTest, true },
        { "failed", StressState.Failed, StressAction.CopyResults, true },
        { "crashed", StressState.CrashedDuringTest, StressAction.CopyResults, true },
    };

    private static StressInputs Make(string name) => name switch
    {
        "hidden" => In(Good, cpu: false),
        "notsetup" => In(),
        "invalid" => In(Good with { Problem = "script-corecycler.ps1 is missing" }),
        "programmissing" => In(Good, options: new StressOptions(StressProgram.YCruncher, 6)),
        "other" => In(Good, other: ["prime95.exe"]),
        "ready" => In(Good),
        "preparing" => In(Good, preparing: true),
        "running" => In(Good, running: true, progress: CoreCyclerLog.Parse(["10:00:00 - Set to Core 3 (CPU 6)", "Progress 4/12 | Iteration 1/1"])),
        "stopping" => In(Good, running: true, stopping: true),
        "passed" => In(Good, progress: Done(), outcome: RunOutcome.Finished),
        "errors" => In(Good, progress: Done(2, 7), outcome: RunOutcome.Finished),
        "stopped" => In(Good, progress: Done(), outcome: RunOutcome.StoppedByUser),
        "failed" => In(Good, outcome: RunOutcome.Failed, detail: "exit code 1"),
        "crashed" => In(Good, outcome: RunOutcome.Interrupted, detail: "Windows crashed at 14:02 while core 4 was under test."),
        _ => throw new ArgumentException(name),
    };

    [Theory]
    [MemberData(nameof(Cases))]
    public void Each_state_has_its_primary_action(string name, StressState state, StressAction primary, bool canStart)
    {
        StressView v = StressStateModel.Evaluate(Make(name));
        Assert.Equal(state, v.State);
        Assert.Equal(primary, v.Primary);
        Assert.Equal(canStart, v.CanStart);
        Assert.Equal(StressStateModel.Label(primary), v.PrimaryLabel);
    }

    [Fact]
    public void Status_lines_are_distinct()
    {
        var lines = Cases.Select(c => (string)c[0]).Where(n => n != "hidden").Select(n => StressStateModel.Evaluate(Make(n)).Status).ToList();
        Assert.Equal(lines.Count, lines.Distinct().Count());
        Assert.All(lines, l => Assert.False(string.IsNullOrWhiteSpace(l)));
    }

    [Fact]
    public void Running_text_names_the_core_and_errors()
    {
        var p = CoreCyclerLog.Parse(["10:00:00 - Set to Core 1 (CPU 2)", "ERROR: At Core 1 (CPU 2)", "10:01:00 - Set to Core 2 (CPU 4)", "Progress 3/12 | Iteration 1/1"]);
        string s = StressStateModel.Evaluate(In(Good, running: true, progress: p)).Status;
        Assert.Contains("core 2 (3 of 12)", s);
        Assert.Contains("core 1", s);
    }

    [Fact]
    public void Errors_found_names_the_cores()
    {
        string s = StressStateModel.Evaluate(Make("errors")).Status;
        Assert.StartsWith("Errors on cores 2, 7", s);
    }

    [Fact]
    public void A_running_test_hides_options_and_start()
    {
        StressView v = StressStateModel.Evaluate(Make("running"));
        Assert.False(v.CanChangeOptions);
        Assert.False(v.CanStart);
    }

    [Fact]
    public void Results_with_another_test_running_cannot_start()
    {
        StressView v = StressStateModel.Evaluate(In(Good, progress: Done(), outcome: RunOutcome.StoppedByUser, other: ["prime95.exe"]));
        Assert.False(v.CanStart);
        Assert.Equal(StressAction.CopyResults, v.Primary);
    }

    [Fact]
    public void A_core_left_under_test_after_the_run_is_not_shown_as_testing()
    {
        var r = new CoreResult(4, CoreOutcome.Testing, null);
        Assert.Contains("testing", StressReport.CoreLine(r, running: true));
        Assert.Contains("no result", StressReport.CoreLine(r, running: false));
    }

    [Fact]
    public void Report_lists_every_core()
    {
        StressView v = StressStateModel.Evaluate(Make("errors"));
        string text = StressReport.Build(v, StressOptions.Default, Good, null, Done(2, 7));
        Assert.Contains("Core  2: ERROR", text);
        Assert.Contains("Core 11: passed", text);
        Assert.Contains("CoreCycler 0.10.1.0", text);
    }
}
