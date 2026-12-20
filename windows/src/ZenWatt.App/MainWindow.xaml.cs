using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Windows.ApplicationModel.DataTransfer;
using ZenWatt.Core;

namespace ZenWatt;

public sealed partial class MainWindow : Window
{
    private CpuIdentity? _cpu;
    private DriverStatus? _driver;
    private RyzenMasterStatus? _rm;
    private BaselineReport? _baseline;
    private IReadOnlyList<StabilityEvent>? _events;
    private string? _eventsError;
    private string? _readError;
    private bool _reading;
    private bool _checking;
    private StateView _view = AppStateModel.Evaluate(new StateInputs(null, null, null, false, null, null));

    public MainWindow()
    {
        InitializeComponent();
        AppWindow.Resize(new Windows.Graphics.SizeInt32(1180, 900));
        InitStress();
        Render();
        _ = CheckAsync();
    }

    private async Task CheckAsync()
    {
        if (_checking)
            return;
        _checking = true;
        Render();
        try
        {
            (_cpu, _driver, _rm, _baseline) = await Task.Run(() => (CpuIdentity.Read(), Probes.PawnIo(), Probes.RyzenMaster(), DataFolder.LatestBaseline()));
#if DEBUG
            if (DemoInputs.For(DemoInputs.Requested) is { } demo)
                (_cpu, _driver, _rm, _baseline, _readError, _reading) = demo;
#endif
            Render();
            try
            {
                _events = await Task.Run(() => EventHistory.Read());
                _eventsError = null;
            }
            catch (Exception e) when (e is UnauthorizedAccessException or System.Diagnostics.Eventing.Reader.EventLogException)
            {
                _eventsError = e.Message;
            }
            await Task.Run(() => ProbeStress(_events));
        }
        finally
        {
            _checking = false;
            Render();
        }
    }

    private async Task ReadBaselineAsync()
    {
        string helper = Path.Combine(AppContext.BaseDirectory, "smu", "ZenWatt.Smu.exe");
        if (!File.Exists(helper))
        {
            _readError = $"The helper is missing: {helper}";
            Render();
            return;
        }
        Directory.CreateDirectory(DataFolder.Baselines);
        string outPath = DataFolder.NewBaselinePath(DateTime.Now);
        _reading = true;
        _readError = null;
        Render();
        try
        {
            int exit = await Task.Run(() =>
            {
                var start = new ProcessStartInfo(helper)
                {
                    UseShellExecute = true,
                    Verb = "runas",
                    WindowStyle = ProcessWindowStyle.Hidden,
                    ArgumentList = { "read-baseline", "--out", outPath },
                };
                using Process p = Process.Start(start)!;
                p.WaitForExit();
                return p.ExitCode;
            });
            BaselineReport? report = File.Exists(outPath) ? BaselineReport.FromJson(await File.ReadAllTextAsync(outPath)) : null;
            if (report is null)
                _readError = $"The helper ended with code {exit} and wrote no report.";
            else if (report.Error is not null)
                _readError = report.Error;
            else
                _baseline = report;
        }
        catch (Win32Exception e) when (e.NativeErrorCode == 1223)
        {
            _readError = "The administrator prompt was cancelled, so nothing was read.";
        }
        catch (Exception e)
        {
            _readError = e.Message;
        }
        finally
        {
            _reading = false;
            _rm = await Task.Run(Probes.RyzenMaster);
            Render();
        }
    }

    private void Render()
    {
        _view = AppStateModel.Evaluate(new StateInputs(_cpu, _driver, _rm, _reading, _baseline, _readError));

        CpuLine.Text = _cpu is null ? "Checking the processor…" : $"{_cpu.Brand} · {SmuProfile.For(_cpu.Generation)?.Name ?? _cpu.FamilyText}";
        StatusText.Text = _view.Status;
        StateStrip.BorderBrush = new SolidColorBrush(_view.Severity switch
        {
            Severity.Success => Colors.SeaGreen,
            Severity.Warning => Colors.DarkGoldenrod,
            Severity.Error => Colors.Firebrick,
            _ => (Windows.UI.Color)Application.Current.Resources["ZenSlate"],
        });
        bool busy = _reading || _checking;
        Busy.IsActive = busy;
        Busy.Visibility = busy ? Visibility.Visible : Visibility.Collapsed;

        PrimaryButton.Visibility = _view.Primary == PrimaryAction.None ? Visibility.Collapsed : Visibility.Visible;
        PrimaryButton.Content = _view.PrimaryLabel;
        PrimaryButton.IsEnabled = !busy;
        ToolTipService.SetToolTip(PrimaryButton, PrimaryTip(_view.Primary));
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetHelpText(PrimaryButton, PrimaryTip(_view.Primary));
        // The primary already copies in some states; never show two buttons doing the same thing.
        CopyButton.Visibility = _view.Primary is PrimaryAction.CopyReport or PrimaryAction.CopyDetails ? Visibility.Collapsed : Visibility.Visible;
        RefreshButton.Visibility = _view.Primary == PrimaryAction.CheckAgain ? Visibility.Collapsed : Visibility.Visible;
        RefreshButton.IsEnabled = !busy;

        RenderBaseline();
        RenderCards();
        RenderStress();
    }

    private static string PrimaryTip(PrimaryAction action) => action switch
    {
        PrimaryAction.GetPawnIo => "Open the PawnIO website to download its installer. ZenWatt does not install drivers itself.",
        PrimaryAction.StartPawnIo => "Start the PawnIO driver service. Windows asks for administrator rights.",
        PrimaryAction.CopyDetails => "Copy the full details and report as text.",
        PrimaryAction.CheckAgain => "Check again whether Ryzen Master is still running.",
        PrimaryAction.ReadBaseline => "Read each core's Curve Optimizer value and the PBO limits as the BIOS set them. Read-only; Windows asks for administrator rights.",
        PrimaryAction.TryAgain => "Read the BIOS baseline again. Read-only; Windows asks for administrator rights.",
        PrimaryAction.CopyReport => "Copy the whole report (state, baseline, drivers and crash history) as text.",
        _ => string.Empty,
    };

    private void RenderBaseline()
    {
        BaselinePanel.Visibility = _view.ShowsBaseline && _baseline is not null ? Visibility.Visible : Visibility.Collapsed;
        CcdGrid.Children.Clear();
        CcdGrid.ColumnDefinitions.Clear();
        if (_baseline is null)
            return;

        string smu = _baseline.SmuVersion is { } v ? $"SMU firmware {BaselineReport.FormatSmuVersion(v)} · " : string.Empty;
        BaselineMeta.Text = $"{smu}read {_baseline.ReadAt.ToString("g", CultureInfo.CurrentCulture)} · " +
            (_baseline.CoreMapProven ? "core layout proven from the core-disable fuse" : "core layout unproven, shown by SMU slot");

        var ccds = _baseline.Cores.GroupBy(c => c.Ccd).OrderBy(g => g.Key).ToList();
        Windows.UI.Color[] tints = [(Windows.UI.Color)Application.Current.Resources["ZenCopper"], (Windows.UI.Color)Application.Current.Resources["ZenTeal"]];
        for (int i = 0; i < ccds.Count; i++)
        {
            CcdGrid.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            Windows.UI.Color tint = tints[i % tints.Length];
            var panel = new StackPanel { Spacing = 8 };
            panel.Children.Add(new TextBlock { Text = $"CCD {ccds[i].Key}", Style = (Style)Application.Current.Resources["BodyStrongTextBlockStyle"], IsTextSelectionEnabled = true });
            var tiles = new Grid { ColumnSpacing = 8, RowSpacing = 8 };
            for (int c = 0; c < 4; c++)
                tiles.ColumnDefinitions.Add(new ColumnDefinition { Width = new GridLength(1, GridUnitType.Star) });
            var cores = ccds[i].OrderBy(c => c.Slot).ToList();
            for (int r = 0; r < (cores.Count + 3) / 4; r++)
                tiles.RowDefinitions.Add(new RowDefinition { Height = GridLength.Auto });
            for (int k = 0; k < cores.Count; k++)
            {
                FrameworkElement tile = Tile(cores[k], tint);
                Grid.SetColumn(tile, k % 4);
                Grid.SetRow(tile, k / 4);
                tiles.Children.Add(tile);
            }
            panel.Children.Add(tiles);
            var card = new Border
            {
                Style = (Style)Application.Current.Resources["ZenCard"],
                Background = new SolidColorBrush(Windows.UI.Color.FromArgb(28, tint.R, tint.G, tint.B)),
                Child = panel,
            };
            Grid.SetColumn(card, i);
            CcdGrid.Children.Add(card);
        }
    }

    private static FrameworkElement Tile(CoreBaseline core, Windows.UI.Color tint)
    {
        string title = core.OsCore is { } n ? $"Core {n}" : $"Slot {core.Slot}";
        var stack = new StackPanel { Spacing = 2 };
        stack.Children.Add(new TextBlock { Text = title, Opacity = 0.8, IsTextSelectionEnabled = true });
        stack.Children.Add(new TextBlock
        {
            Text = core.Co.ToString("+0;-0;0", CultureInfo.InvariantCulture),
            FontSize = 28,
            FontWeight = Microsoft.UI.Text.FontWeights.SemiBold,
            IsTextSelectionEnabled = true,
        });
        stack.Children.Add(new TextBlock
        {
            Text = (core.OsCore is null ? "unmapped" : $"slot {core.Slot}") + (core.InRange ? string.Empty : " · out of range"),
            Opacity = 0.7,
            FontSize = 12,
            IsTextSelectionEnabled = true,
        });
        var tile = new Border
        {
            Padding = new Thickness(12, 10, 12, 10),
            CornerRadius = new CornerRadius(6),
            BorderThickness = new Thickness(0, 3, 0, 0),
            BorderBrush = new SolidColorBrush(tint),
            Background = (Brush)Application.Current.Resources["LayerFillColorDefaultBrush"],
            Child = stack,
        };
        string tip = $"{title}: Curve Optimizer {core.Co:+0;-0;0} as the BIOS set it (CCD {core.Ccd}, SMU slot {core.Slot}).";
        ToolTipService.SetToolTip(tile, tip);
        Microsoft.UI.Xaml.Automation.AutomationProperties.SetName(tile, tip);
        return tile;
    }

    private void RenderCards()
    {
        LimitsText.Text = _baseline is null
            ? "Not read yet."
            : $"PPT {Num(_baseline.PptLimitW, " W")}\nTDC {Num(_baseline.TdcLimitA, " A")}\nEDC {Num(_baseline.EdcLimitA, " A")}\n" +
              $"PBO scalar {Num(_baseline.PboScalar, "x")}\nBoost limit {(_baseline.BoostLimitMhz is { } f ? f + " MHz" : "not read")}" +
              (_baseline.Notes.Count > 0 ? "\n\n" + string.Join("\n", _baseline.Notes) : string.Empty);

        string pawn = _driver switch
        {
            null => "PawnIO: checking…",
            { State: DriverState.NotInstalled } => "PawnIO: not installed",
            { State: DriverState.Stopped } d => $"PawnIO {d.Version}: installed, service stopped",
            var d => $"PawnIO {d.Version}: running",
        };
        string rm = _rm switch
        {
            null => "Ryzen Master: checking…",
            { Installed: false, Running: false } => "Ryzen Master: not installed",
            var r => $"Ryzen Master: {(r.Running ? "running" : "not running")}, driver {(r.Installed ? string.Join(", ", r.DriverServices) : "not found")}\n\n{ReportText.RyzenMasterAdvice}",
        };
        DriversText.Text = pawn + "\n" + rm;

        if (_eventsError is not null)
        {
            HistorySummary.Text = $"The System event log could not be read: {_eventsError}";
            HistoryBox.Text = string.Empty;
        }
        else if (_events is null)
        {
            HistorySummary.Text = "Reading the System event log…";
            HistoryBox.Text = string.Empty;
        }
        else
        {
            HistorySummary.Text = _events.Count == 0
                ? "No crash, bugcheck or WHEA records in the System log."
                : string.Join("\n", EventHistory.SummaryLines(_events));
            HistoryBox.Text = string.Join("\r\n", _events.Select(e => $"{e.Time.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture)}  {e.Summary}"));
        }
    }

    private static string Num(float? v, string unit) => v is { } x ? x.ToString("0.##", CultureInfo.CurrentCulture) + unit : "not read";

    private async void OnPrimary(object sender, RoutedEventArgs e)
    {
        switch (_view.Primary)
        {
            case PrimaryAction.GetPawnIo:
                await Windows.System.Launcher.LaunchUriAsync(new Uri("https://pawnio.eu/"));
                break;
            case PrimaryAction.StartPawnIo:
                await StartPawnIoAsync();
                break;
            case PrimaryAction.CopyDetails:
            case PrimaryAction.CopyReport:
                CopyReport();
                break;
            case PrimaryAction.CheckAgain:
                await CheckAsync();
                break;
            case PrimaryAction.ReadBaseline:
            case PrimaryAction.TryAgain:
                await ReadBaselineAsync();
                break;
        }
    }

    private async Task StartPawnIoAsync()
    {
        try
        {
            await Task.Run(() =>
            {
                var start = new ProcessStartInfo("sc.exe") { UseShellExecute = true, Verb = "runas", WindowStyle = ProcessWindowStyle.Hidden, ArgumentList = { "start", "PawnIO" } };
                using Process p = Process.Start(start)!;
                p.WaitForExit();
            });
        }
        catch (Win32Exception ex) when (ex.NativeErrorCode == 1223)
        {
            // Prompt cancelled: the state below still reports the stopped service.
        }
        await CheckAsync();
    }

    private async void OnAbout(object sender, RoutedEventArgs e)
    {
        string version = typeof(MainWindow).Assembly.GetName().Version?.ToString(3) ?? "0";
        var text = new RichTextBlock { IsTextSelectionEnabled = true, TextWrapping = TextWrapping.Wrap, MaxWidth = 520 };
        Microsoft.UI.Xaml.Documents.Paragraph P(params Microsoft.UI.Xaml.Documents.Inline[] inlines)
        {
            var p = new Microsoft.UI.Xaml.Documents.Paragraph { Margin = new Thickness(0, 0, 0, 10) };
            foreach (var i in inlines)
                p.Inlines.Add(i);
            text.Blocks.Add(p);
            return p;
        }
        Microsoft.UI.Xaml.Documents.Run R(string s) => new() { Text = s };
        Microsoft.UI.Xaml.Documents.Hyperlink L(string s, string url)
        {
            var h = new Microsoft.UI.Xaml.Documents.Hyperlink { NavigateUri = new Uri(url) };
            h.Inlines.Add(R(s));
            return h;
        }
        P(R($"ZenWatt {version} for Windows. Free and open source under the GPL-3.0 licence, with no paid features and no ads. "), L("Source code", "https://github.com/MindThaApp/zenwatt"));
        P(R("Stability tests run "), L("CoreCycler", Core.Stress.CoreCyclerFolder.HomePage),
          R(" by sp00n, licensed CC BY-NC-SA 4.0. ZenWatt does not include CoreCycler: it runs the copy you downloaded, from a work copy in ZenWatt's own folder, and never changes your CoreCycler folder."));
        P(R("Reading the SMU uses the signed "), L("PawnIO", "https://pawnio.eu/"), R(" driver modules as shipped in "),
          L("LibreHardwareMonitor", "https://github.com/LibreHardwareMonitor/LibreHardwareMonitor"), R(" (MPL-2.0; PawnIO modules LGPL-2.1)."));
        P(R("Tuning logic follows the Linux ZenWatt (GPL-3.0)."));
        var dialog = new ContentDialog
        {
            Title = "About ZenWatt",
            Content = new ScrollViewer { Content = text },
            CloseButtonText = "Close",
            XamlRoot = Content.XamlRoot,
        };
        await dialog.ShowAsync();
    }

    private void OnCopyReport(object sender, RoutedEventArgs e) => CopyReport();

    private async void OnRefresh(object sender, RoutedEventArgs e) => await CheckAsync();

    private void CopyReport()
    {
        string text = ReportText.Build(_view, _cpu, _driver, _rm, _baseline, _events);
        var package = new DataPackage();
        package.SetText(text);
        Clipboard.SetContent(package);
        StatusText.Text = _view.Status + " Report copied.";
    }
}
