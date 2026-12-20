using System.Globalization;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Windows.ApplicationModel.DataTransfer;
using ZenWatt.Core;
using ZenWatt.Core.Stress;

namespace ZenWatt;

/// <summary>The stability-test panel: runs the user's own CoreCycler from ZenWatt's work copy. Never writes BIOS values.</summary>
public sealed partial class MainWindow
{
    private readonly StressRunner _runner = new();
    private readonly DispatcherTimer _stressTimer = new() { Interval = TimeSpan.FromSeconds(2) };
    private StressSettings _stressSettings = StressSettings.Load();
    private CoreCyclerInstall? _install;
    private IReadOnlyList<string> _otherPrograms = [];
    private StressProgress _progress = StressProgress.Empty;
    private StressRunRecord? _run;
    private string? _runPath;
    private bool _preparing;
    private bool _stopping;
    private bool _userStopped;
    private int _coreCount = Environment.ProcessorCount / 2;
    private readonly List<StabilityEvent> _wheaDuringRun = [];
    private DateTime _lastWheaCheck;
    private StressView _stressView = StressStateModel.Evaluate(new StressInputs(false, null, StressOptions.Default, [], false, false, false, StressProgress.Empty, null, null, 0));
    private bool _stressUiReady;

    private void InitStress()
    {
        ProgramBox.Items.Add("Prime95");
        ProgramBox.Items.Add("y-cruncher");
        foreach (int m in StressOptions.MinuteChoices)
            MinutesBox.Items.Add($"{m} min");
        ProgramBox.SelectedIndex = _stressSettings.Program == StressProgram.Prime95 ? 0 : 1;
        MinutesBox.SelectedIndex = Math.Max(0, Array.IndexOf(StressOptions.MinuteChoices, _stressSettings.Options.MinutesPerCore));
        _stressUiReady = true;
        _stressTimer.Tick += (_, _) => PollRun();
        _runner.Exited += (_, _) => DispatcherQueue.TryEnqueue(FinishRun);
        Closed += (_, _) =>
        {
            // Closing ZenWatt ends its test too; a test nobody watches is not left running.
            if (_runner.IsRunning)
            {
                _userStopped = true;
                _runner.Stop();
                SaveRun(RunOutcome.StoppedByUser, "ZenWatt was closed during the test.");
            }
        };
    }

    /// <summary>Re-reads the CoreCycler folder, other stress programs and the last run. Called from CheckAsync off the UI thread.</summary>
    private void ProbeStress(IReadOnlyList<StabilityEvent>? events)
    {
#if DEBUG
        if (Environment.GetEnvironmentVariable("ZENWATT_STRESS_DEMO") is not null)
            return;
#endif
        _stressSettings = StressSettings.Load();
        _install = _stressSettings.CoreCyclerFolder is { } f ? CoreCyclerFolder.Probe(f) : null;
        var other = _runner.OtherStressPrograms();
        if (!_runner.IsRunning)
            other.AddRange(_runner.OwnProcesses().Select(p => { using (p) return $"{p.ProcessName}.exe from ZenWatt's work copy"; }));
        _otherPrograms = other;
        try { _coreCount = Topology.Read().Count; } catch (Exception e) when (e is InvalidOperationException or System.ComponentModel.Win32Exception) { }

        if (_runner.IsRunning || _run is not null)
            return;
        if (StressRuns.Latest() is not { } latest)
            return;
        (_runPath, _run) = latest;
        _progress = ReadProgress(_run.LogPath);
        if (_run.Outcome == RunOutcome.Running && !StressRuns.IsAlive(_run.ProcessId, _run.StartedAt) && events is not null)
        {
            string detail = StressRuns.DescribeInterruption(_run, events, _progress) ?? "ZenWatt was not running when it ended.";
            _run = _run with { Outcome = RunOutcome.Interrupted, Detail = detail };
            try { StressRuns.Save(_runPath, _run); }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException) { }
        }
    }

    private static StressProgress ReadProgress(string? log)
    {
        if (log is null || !File.Exists(log))
            return StressProgress.Empty;
        try
        {
            using var fs = new FileStream(log, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            using var reader = new StreamReader(fs);
            var lines = new List<string>();
            while (reader.ReadLine() is { } line)
                lines.Add(line);
            return CoreCyclerLog.Parse(lines);
        }
        catch (IOException)
        {
            return StressProgress.Empty;
        }
    }

    private StressOptions CurrentOptions => _stressSettings.Options;

    private void RenderStress()
    {
        bool cpuOk = _cpu?.IsSupported == true;
        RunOutcome? outcome = _run?.Outcome is RunOutcome.Running ? null : _run?.Outcome;
#if DEBUG
        if (DemoStress.Apply(this)) { }
#endif
        _stressView = StressStateModel.Evaluate(new StressInputs(cpuOk, _install, CurrentOptions, _otherPrograms, _preparing, _runner.IsRunning || DemoRunning, _stopping,
            _progress, outcome, _run?.Detail, _coreCount));

        StressPanel.Visibility = _stressView.State == StressState.Hidden ? Visibility.Collapsed : Visibility.Visible;
        StressStatus.Text = _stressView.Status;
        StressCard.BorderBrush = new SolidColorBrush(_stressView.Severity switch
        {
            Severity.Success => Colors.SeaGreen,
            Severity.Warning => Colors.DarkGoldenrod,
            Severity.Error => Colors.Firebrick,
            _ => (Windows.UI.Color)Application.Current.Resources["ZenSlate"],
        });
        bool busy = _stressView.State is StressState.Preparing or StressState.Running or StressState.Stopping;
        StressBusy.IsActive = busy;
        StressBusy.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;

        StressPrimary.Visibility = _stressView.Primary == StressAction.None ? Visibility.Collapsed : Visibility.Visible;
        StressPrimary.Content = _stressView.PrimaryLabel;
        ToolTipService.SetToolTip(StressPrimary, StressTip(_stressView.Primary));
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetHelpText(StressPrimary, StressTip(_stressView.Primary));
        // Secondary buttons only when they work now and the primary does not already do the same thing.
        StressStart.Visibility = _stressView.CanStart && _stressView.Primary != StressAction.StartTest ? Visibility.Visible : Visibility.Collapsed;
        StressCopy.Visibility = _stressView.ShowsResults && _stressView.Primary != StressAction.CopyResults ? Visibility.Visible : Visibility.Collapsed;
        StressFolder.Visibility = _install is not null && _stressView.CanChangeOptions ? Visibility.Visible : Visibility.Collapsed;

        StressGet.Visibility = _install is not { IsUsable: true } && _stressView.State is StressState.NotSetUp or StressState.FolderInvalid ? Visibility.Visible : Visibility.Collapsed;
        StressOptionsRow.Visibility = _stressView.CanChangeOptions ? Visibility.Visible : Visibility.Collapsed;
        // Keep the boxes showing the saved choice without saving again.
        _stressUiReady = false;
        ProgramBox.SelectedIndex = _stressSettings.Program == StressProgram.Prime95 ? 0 : 1;
        MinutesBox.SelectedIndex = Math.Max(0, Array.IndexOf(StressOptions.MinuteChoices, _stressSettings.Options.MinutesPerCore));
        _stressUiReady = true;
        if (_install is { } inst)
        {
            CoreCyclerLine.Text = $"CoreCycler {inst.Version ?? "(version unknown)"} · {inst.Folder}";
            ToolTipService.SetToolTip(CoreCyclerLine, $"Licence: {inst.LicenseName ?? "no LICENSE file found"}. ZenWatt runs a work copy and never changes this folder.");
        }
        else
        {
            CoreCyclerLine.Text = string.Empty;
        }

        StressResults.Visibility = _stressView.ShowsResults ? Visibility.Visible : Visibility.Collapsed;
        StressResults.Text = ResultsText();
    }

    private string ResultsText()
    {
        bool running = _stressView.State is StressState.Running or StressState.Stopping;
        var lines = _progress.Cores.Select(c => StressReport.CoreLine(c, running)).ToList();
        foreach (StabilityEvent w in _wheaDuringRun)
            lines.Add($"WHEA {w.Time.ToString("HH:mm:ss", CultureInfo.InvariantCulture)}: {w.Summary}");
        if (_progress.FatalError is { } fatal)
            lines.Add($"CoreCycler: {fatal}");
        return string.Join("\r\n", lines);
    }

    private static string StressTip(StressAction a) => a switch
    {
        StressAction.ChooseFolder => "Choose the folder where you unpacked CoreCycler (it holds script-corecycler.ps1). Get it from github.com/sp00n/corecycler.",
        StressAction.CheckAgain => "Check again whether the other stress test has been closed.",
        StressAction.StartTest => "Run CoreCycler on every core once with the chosen test program and time. BIOS values are only read, never changed.",
        StressAction.StopTest => "Stop the test now and close the test program.",
        StressAction.CopyResults => "Copy the test results as text.",
        _ => string.Empty,
    };

    private async void OnStressPrimary(object sender, RoutedEventArgs e)
    {
        switch (_stressView.Primary)
        {
            case StressAction.ChooseFolder:
                await ChooseFolderAsync();
                break;
            case StressAction.CheckAgain:
                await CheckAsync();
                break;
            case StressAction.StartTest:
                await StartTestAsync();
                break;
            case StressAction.StopTest:
                await StopTestAsync();
                break;
            case StressAction.CopyResults:
                CopyStress();
                break;
        }
    }

    private async void OnStressStart(object sender, RoutedEventArgs e) => await StartTestAsync();

    private void OnStressCopy(object sender, RoutedEventArgs e) => CopyStress();

    private async void OnStressGet(object sender, RoutedEventArgs e) => await Windows.System.Launcher.LaunchUriAsync(new Uri(CoreCyclerFolder.HomePage + "/releases"));

    private async void OnStressFolder(object sender, RoutedEventArgs e) => await ChooseFolderAsync();

    private void OnStressOptionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (!_stressUiReady || ProgramBox.SelectedIndex < 0 || MinutesBox.SelectedIndex < 0)
            return;
        _stressSettings = _stressSettings with
        {
            Program = ProgramBox.SelectedIndex == 0 ? StressProgram.Prime95 : StressProgram.YCruncher,
            MinutesPerCore = StressOptions.MinuteChoices[MinutesBox.SelectedIndex],
        };
        _stressSettings.Save();
        RenderStress();
    }

    private async Task ChooseFolderAsync()
    {
        var picker = new Windows.Storage.Pickers.FolderPicker();
        picker.FileTypeFilter.Add("*");
        WinRT.Interop.InitializeWithWindow.Initialize(picker, WinRT.Interop.WindowNative.GetWindowHandle(this));
        Windows.Storage.StorageFolder? folder = await picker.PickSingleFolderAsync();
        if (folder is null)
            return;
        _stressSettings = _stressSettings with { CoreCyclerFolder = folder.Path };
        _stressSettings.Save();
        _install = await Task.Run(() => CoreCyclerFolder.Probe(folder.Path));
        RenderStress();
    }

    private async Task StartTestAsync()
    {
        if (_install is not { IsUsable: true } install || _runner.IsRunning)
            return;
        StressOptions options = CurrentOptions;
        _preparing = true;
        _userStopped = false;
        _run = null;
        _progress = StressProgress.Empty;
        _wheaDuringRun.Clear();
        RenderStress();
        try
        {
            DateTime started = DateTime.Now;
            int pid = await Task.Run(() => _runner.Start(install, options));
            _runPath = StressRuns.NewPath(started);
            _run = new StressRunRecord(started, options.Program, options.MinutesPerCore, install.Version, _runner.Workspace, pid);
            StressRuns.Save(_runPath, _run);
            _lastWheaCheck = started;
            _stressTimer.Start();
        }
        catch (Exception e) when (e is InvalidOperationException or IOException or UnauthorizedAccessException or System.ComponentModel.Win32Exception)
        {
            _run = new StressRunRecord(DateTime.Now, options.Program, options.MinutesPerCore, install.Version, _runner.Workspace, 0, null, DateTime.Now, RunOutcome.Failed, e.Message);
        }
        finally
        {
            _preparing = false;
            RenderStress();
        }
    }

    private async Task StopTestAsync()
    {
        _userStopped = true;
        _stopping = true;
        RenderStress();
        await Task.Run(_runner.Stop);
        // The Exited handler finishes the run; if the host was already gone, finish here.
        if (!_runner.IsRunning)
            FinishRun();
    }

    private void PollRun()
    {
        if (_run is null)
            return;
        if (_run.LogPath is null && StressWorkspace.LatestLog(_runner.Workspace, _run.StartedAt.ToUniversalTime()) is { } log)
        {
            _run = _run with { LogPath = log };
            if (_runPath is not null)
                StressRuns.Save(_runPath, _run);
        }
        _progress = ReadProgress(_run.LogPath);
        if (DateTime.Now - _lastWheaCheck > TimeSpan.FromSeconds(10))
        {
            _lastWheaCheck = DateTime.Now;
            DateTime since = _run.StartedAt;
            _ = Task.Run(() =>
            {
                try { return EventHistory.Read(100).Where(e => e.Time >= since && e.Kind is StabilityEventKind.WheaFatal or StabilityEventKind.WheaCorrected or StabilityEventKind.WheaOther).ToList(); }
                catch (Exception) { return []; }
            }).ContinueWith(t => DispatcherQueue.TryEnqueue(() =>
            {
                _wheaDuringRun.Clear();
                _wheaDuringRun.AddRange(t.Result.OrderBy(w => w.Time));
                RenderStress();
            }), TaskScheduler.Default);
        }
        RenderStress();
    }

    private void FinishRun()
    {
        if (_run is null || _run.Outcome != RunOutcome.Running)
        {
            _stopping = false;
            RenderStress();
            return;
        }
        _stressTimer.Stop();
        if (_run.LogPath is null)
            _run = _run with { LogPath = StressWorkspace.LatestLog(_runner.Workspace, _run.StartedAt.ToUniversalTime()) };
        _progress = ReadProgress(_run.LogPath);
        // Make sure no test program from the work copy is left behind.
        _runner.Stop();

        if (_userStopped)
            SaveRun(RunOutcome.StoppedByUser, null);
        else if (_progress.FatalError is { } fatal)
            SaveRun(RunOutcome.Failed, fatal);
        else if (_progress.Finished)
            SaveRun(RunOutcome.Finished, null);
        else
            SaveRun(RunOutcome.Failed, $"CoreCycler ended early (exit code {_runner.ExitCode?.ToString(CultureInfo.InvariantCulture) ?? "unknown"}) before every core was tested.");
        _stopping = false;
        RenderStress();
        _ = CheckAsync();
    }

    private void SaveRun(RunOutcome outcome, string? detail)
    {
        if (_run is null)
            return;
        _run = _run with { EndedAt = DateTime.Now, Outcome = outcome, Detail = detail ?? _run.Detail };
        if (_runPath is not null)
        {
            try { StressRuns.Save(_runPath, _run); }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException) { }
        }
    }

    private void CopyStress()
    {
        string text = StressReport.Build(_stressView, CurrentOptions, _install, _run, _progress);
        if (_wheaDuringRun.Count > 0)
            text += "\r\n" + string.Join("\r\n", _wheaDuringRun.Select(w => $"WHEA {w.Time:yyyy-MM-dd HH:mm:ss}: {w.Summary}"));
        var package = new DataPackage();
        package.SetText(text);
        Clipboard.SetContent(package);
        StressStatus.Text = _stressView.Status + " Results copied.";
    }

#if DEBUG
    private bool DemoRunning { get; set; }

    /// <summary>Debug builds only: ZENWATT_STRESS_DEMO=&lt;state&gt; feeds fixed inputs to the test panel.</summary>
    private static class DemoStress
    {
        private static bool _applied;

        public static bool Apply(MainWindow w)
        {
            string? state = Environment.GetEnvironmentVariable("ZENWATT_STRESS_DEMO");
            if (state is null || _applied)
                return false;
            _applied = true;
            var install = new CoreCyclerInstall(@"C:\Apps\CoreCycler", "0.10.1.0", "Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International", true, true, null);
            CoreResult R(int c, CoreOutcome o, string? d = null) => new(c, o, d);
            var mid = new StressProgress(1, 4, 5, 12, [R(0, CoreOutcome.Passed), R(1, CoreOutcome.Passed), R(2, CoreOutcome.Error, "FATAL ERROR: Rounding was 0.5, expected less than 0.4"), R(3, CoreOutcome.Passed), R(4, CoreOutcome.Testing)], false, false, null);
            var all = new StressProgress(1, null, 12, 12, [.. Enumerable.Range(0, 12).Select(c => R(c, CoreOutcome.Passed))], false, true, null);
            var errs = all with { Cores = [.. all.Cores.Select(c => c.Core is 2 or 7 ? c with { Outcome = CoreOutcome.Error, Detail = "stress test error" } : c)] };
            StressRunRecord Run(RunOutcome o, string? d = null) => new(DateTime.Now.AddMinutes(-80), StressProgram.Prime95, 6, "0.10.1.0", @"C:\work", 1, null, DateTime.Now, o, d);
            w._coreCount = 12;
            switch (state)
            {
                case "NotSetUp": w._install = null; break;
                case "FolderInvalid": w._install = install with { Folder = @"C:\Downloads", Problem = "script-corecycler.ps1 is missing" }; break;
                case "ProgramMissing": w._install = install with { HasYCruncher = false }; w._stressSettings = w._stressSettings with { Program = StressProgram.YCruncher }; break;
                case "OtherTestRunning": w._install = install; w._otherPrograms = ["prime95.exe"]; break;
                case "Ready": w._install = install; w._stressSettings = w._stressSettings with { Program = StressProgram.Prime95, MinutesPerCore = 6 }; break;
                case "Preparing": w._install = install; w._preparing = true; break;
                case "Running": w._install = install; w.DemoRunning = true; w._progress = mid; break;
                case "Stopping": w._install = install; w._stopping = true; w._progress = mid; break;
                case "Passed": w._install = install; w._progress = all; w._run = Run(RunOutcome.Finished); break;
                case "ErrorsFound": w._install = install; w._progress = errs; w._run = Run(RunOutcome.Finished); break;
                case "StoppedByUser": w._install = install; w._progress = mid with { CurrentCore = null }; w._run = Run(RunOutcome.StoppedByUser); break;
                case "Failed": w._install = install; w._progress = mid; w._run = Run(RunOutcome.Failed, "CoreCycler ended early (exit code 1) before every core was tested."); break;
                case "CrashedDuringTest": w._install = install; w._progress = mid; w._run = Run(RunOutcome.Interrupted, "Windows crashed at 14:02 while core 4 was under test (Bugcheck 0x7E SYSTEM_THREAD_EXCEPTION_NOT_HANDLED)."); break;
            }
            return true;
        }
    }
#else
    private bool DemoRunning => false;
#endif
}
