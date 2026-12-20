using Microsoft.UI.Xaml;

namespace ZenWatt;

public partial class App : Application
{
    private MainWindow? _window;

    public App() => InitializeComponent();

    protected override void OnLaunched(LaunchActivatedEventArgs args)
    {
#if DEBUG
        // Debug builds only: ZENWATT_DATA_ROOT points the data folder at a test folder.
        if (Environment.GetEnvironmentVariable("ZENWATT_DATA_ROOT") is { Length: > 0 } dataRoot)
            Core.DataFolder.RootOverride = dataRoot;
#endif
        _window = new MainWindow();
#if DEBUG
        // Debug builds only: ZENWATT_OFFSCREEN=1 shows the window off-screen without focus, for screenshot checks.
        if (Environment.GetEnvironmentVariable("ZENWATT_OFFSCREEN") == "1")
        {
            _window.AppWindow.Move(new Windows.Graphics.PointInt32(-4000, 0));
            _window.AppWindow.Show(false);
            return;
        }
#endif
        _window.Activate();
    }
}
