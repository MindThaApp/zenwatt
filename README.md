<!-- markdownlint-disable MD013 -->

# ZenWatt

ZenWatt grew out of a fork of linux-corecycler by Daaboulex.

Not affiliated with or endorsed by AMD. Ryzen is a trademark of Advanced Micro Devices, Inc.

<!-- BEGIN generated:badges -->
[![CI](https://github.com/MindThaApp/zenwatt/actions/workflows/ci.yml/badge.svg)](https://github.com/MindThaApp/zenwatt/actions/workflows/ci.yml)
[![NixOS unstable](https://img.shields.io/badge/NixOS-unstable-78C0E8?logo=nixos&logoColor=white)](https://nixos.org)
[![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPLv3-blue.svg)](./LICENSE)
<!-- END generated:badges -->

Per-core CPU stability testing and AMD PBO Curve Optimizer tuning for Linux -- a graphical tool that stress-tests one core at a time at full single-threaded boost, optionally reads and writes per-core Curve Optimizer offsets via the AMD SMU, and includes an **automatic crash-safe tuner** that searches each core's most aggressive stable undervolt for you. A Linux counterpart to [CoreCycler](https://github.com/sp00n/corecycler) (Windows).

## Install on Ubuntu or Debian

For Ubuntu 24.04, Ubuntu 26.04, Debian 13, or later.

### Option 1 — `.deb` package (easiest; GUI install & uninstall)

1. **Download:** [zenwatt_0.2.0_all.deb](https://github.com/MindThaApp/zenwatt/releases/download/v0.2.0/zenwatt_0.2.0_all.deb) ([release notes & checksums](https://github.com/MindThaApp/zenwatt/releases/tag/v0.2.0)).
2. Double-click the `.deb` file to install with **GNOME Software** / **App Center**, or run:
   ```bash
   sudo apt install ./zenwatt_0.2.0_all.deb
   ```
3. *(Optional)* To also set up the `ryzen_smu` driver, core locking, CoolerControl + motherboard fan driver, LACT, and ZenSMU in one command:
   ```bash
   /usr/lib/zenwatt/install.sh --all
   ```

### Option 2 — All-in-one installer script (from source)

Open a terminal and run as your normal user (no `sudo` in front of the last two lines):

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/MindThaApp/zenwatt.git ~/zenwatt
~/zenwatt/install.sh --all
```

*(Run `~/zenwatt/install.sh` without `--all` if you want to be asked before adding CoolerControl, LACT, or ZenSMU.)*

Then do what the script lists at its end, if anything (for example, a restart for core locking, or MOK enrollment if Secure Boot is enabled). Open **ZenWatt** from your app menu.

### Uninstall

- **From the GUI:**
  - If installed via `.deb`: open **GNOME Software** (or **App Center** / **Synaptic**) and click **Uninstall** on **ZenWatt** — or inside ZenWatt click **Settings → Uninstall ZenWatt...**.
  - If installed via `install.sh`: inside ZenWatt click **Settings → Uninstall ZenWatt...**.
- **From a terminal:**
  - `.deb` install: `sudo apt purge -y zenwatt`
  - Source install: `~/zenwatt/install.sh uninstall`

More details (updating, per-step commands, removing optional drivers/companions): [Installation](#ubuntu-and-debian). NixOS and other distros: [further down](#nixos-and-other-distros).

> **Status:** actively developed and tested on an **AMD Ryzen 9 9950X3D** (Zen 5, dual-CCD X3D, AM5). Other AMD Ryzen processors (Zen 2-5) should work but are less thoroughly tested; Intel CPUs are supported for stress testing only (no Curve Optimizer). Found a problem on other hardware? [Open an issue](https://github.com/MindThaApp/zenwatt/issues) with your CPU model.

## What's different in this fork

This fork of [Daaboulex/linux-corecycler](https://github.com/Daaboulex/linux-corecycler) adds support for AMD Strix Halo mobile APUs (Ryzen AI Max, e.g. the Ryzen AI Max+ 395) and a number of tuning and usability features. It is developed on a Ryzen AI Max+ 395 mini PC.

> **Pre-release:** these additions have been exercised on one Strix Halo machine but have not yet completed a full end-to-end tuning run there. Use the Panic button (everything back to stock) if anything looks wrong, and remember that a CO write lasts until a reboot, unless a profile is used at boot.

- **Trust CO writes:** Strix Halo firmware does not read Curve Optimizer values back, so an opt-in mode keeps a per-boot record of what was written and re-applies it periodically.
- **Power & Clocks tab:** one list of profiles holding APU power (STAPM, Slow/Fast PPT), time constants, temperatures, PBO limits, Fmax, iGPU clock and cores through [ZenSMU](https://github.com/brauliobo/zensmu), applied now, tried without saving, or used at boot, with the value in force beside every setting. Power boxes above the board's ceiling turn red and show the maximum, learned from ZenSMU clamp reports.
- **Auto-switch:** applies a profile per running program.
- **Auto-Tuner additions:** mixed workloads, clock-speed steps with per-step time and a run-time estimate, per-session power and clock limits, re-test only what changed, resume after abort or crash (also from the History tab), a background service that keeps tuning across a desktop crash, and Panic / Restore last known good buttons.
- **Graphics card tab:** live values, power limit, voltage and clock offsets and fan control for the graphics card, through
  [LACT](https://github.com/ilya-zlobintsev/LACT) if you have it installed. A change goes back by itself unless you
  click Keep.
- **Fans tab:** speeds of the CPU and case fans, and a fixed speed or a temperature curve for each, through
  [CoolerControl](https://gitlab.com/coolercontrol/coolercontrol) if you have it installed. Every curve reaches full
  speed at 90 °C, and **All fans automatic** gives them back to the BIOS.
- **Monitor tab:** live values of the cores under test, a power overview, and every sensor with charts, alerts, a
  report and a desktop widget that can stay on top.
- **No `sudo`:** ZenWatt starts read-only, and a one-time setup lets it make hardware changes from a fixed list.
- **iGPU tuning tab:** searches the iGPU Curve Optimizer offset with a GPU load and kernel-log monitor (floor -15 by default; lower only behind an explicit opt-in).
- **Usability:** live clock, temperature and power on the core under test, per-core tables in two columns, mouse wheel never changes a value unless the box was clicked, and the app gets a normal window title bar under sudo.

<!-- BEGIN generated:upstream -->
## Project

| | |
|---|---|
| **Type** | Fork of [Daaboulex/linux-corecycler](https://github.com/Daaboulex/linux-corecycler) |
| **License** | GPL-3.0-or-later |
| **Platforms** | Linux (`x86_64`; `aarch64` without the unfree backends), Windows (`x64`, beta) |

<!-- END generated:upstream -->

## What Is This?

AMD Precision Boost Overdrive Curve Optimizer (CO) adjusts the voltage-frequency curve per core: a negative offset lowers voltage at a given frequency so the core boosts higher within its limits. Each core is different -- one may hold -30 while another is unstable past -10 -- so finding the right value needs **per-core** testing.

All-core tests (Prime95 all threads, Cinebench) cannot find this: under all-core load every core runs at lower clocks and voltages than it would alone, so a core that passes all-core can still crash when it boosts to its single-threaded peak. ZenWatt tests one core at a time at full boost, cycling through every core, and adds idle and variable-load tests because CO instability often shows up on C-state wake and load transitions, not under sustained load.

Design principles:

- **Safety first** -- CO writes go only through the SMU and are volatile (a reboot clears them); BIOS PBO settings are never touched. The automatic tuner can never settle on a configuration that crashes the machine (see [Safety](#safety)).
- **Per-core, full-boost** -- one core under load at a time, the only way to expose per-core CO limits.
- **Correctness over "did not crash"** -- instability is judged by MCE events and self-checking compute workloads, not merely the absence of a crash.
- **Capability-driven** -- topology, sensors, and SMU support are probed; nothing is assumed.

## Safety

Read this before using the Curve Optimizer features. Full scope in [SECURITY.md](./SECURITY.md).

- **CO writes are volatile** -- they live only in the CPU's runtime SMU state and a reboot clears them. There is no path to BIOS/UEFI NVRAM.
- **What sets values again after a reboot, if you turned it on:**
  - a profile you chose with **Use at boot**: its limits, clocks and CO, also after sleep;
  - **Auto-switch**: applies its profile, with its CO, once ZenWatt is open;
  - **Continue automatically after a crash**: an unfinished tuning goes on by itself. On NixOS `autoResume` does the same after login.
- **To get only your BIOS values back** -- press **Stop at boot** in the Power & Clocks tab and check that it reports success, untick **Switch profiles automatically** there, and untick **Continue automatically after a crash** in the Auto-Tuner. On NixOS also set `autoResume.enable = false` and rebuild. Then reboot. ZenSMU, LACT and CoolerControl set again what you saved in them yourself.
- **Your BIOS PBO settings are never modified** -- only the runtime SMU state changes, and only when you explicitly write a value.
- **A stress test writes no CO and no voltage** -- it runs workloads pinned to cores. If per-core clock limits are in force, it asks to lift them for the run and puts them back afterwards. The Auto-Tuner does change CO, and can lower clock limits during its tests.
- **What writes CO** -- the Curve Optimizer tab (it asks before each write), the Auto-Tuner, iGPU Tuning, a profile you apply or that Auto-switch applies, the profile used at boot (at start and after sleep), the re-apply that comes with **Trust CO writes**, the check whether an undervolt is applied, the lower values offered when you raise a clock limit, the undo buttons in Power & Clocks, Panic (sets 0), Restore good, putting back values from before a tuning, and the matching commands in a terminal. While a tuning runs, the Curve Optimizer tab is locked and profiles are refused.
- **The automatic tuner is crash-safe** -- a CO write-ahead journal records every value before it is applied, CO=0 (stock) is the only floor it trusts, and a resume-crash circuit breaker forces all cores to stock and quarantines a profile that keeps crashing -- so no sequence of crashes, reboots, or resumes can loop the machine into re-crashing. See [Crash safety](docs/usage.md#crash-safety).
- **Thermal protection** -- a configurable temperature limit (default 95C) pauses testing; the tuner fails closed if no temperature sensor is readable.

## Installation

### Ubuntu and Debian

Start with the three steps in [Install on Ubuntu or Debian](#install-on-ubuntu-or-debian).

The script asks for your password when it needs it, and runs the steps below. It asks before
the last two installs. You can also run them one at a time, `deps` first:

| Command | Installs |
|---|---|
| `~/zenwatt/install.sh --all` | Everything below without prompting |
| `~/zenwatt/install.sh deps` | System packages, including the stress tests ZenWatt runs (stress-ng, stressapptest) |
| `~/zenwatt/install.sh mprime` | Prime95 for Linux (mprime), downloaded from mersenne.org and checked before it is installed |
| `~/zenwatt/install.sh smu` | The [ryzen_smu](https://github.com/amkillam/ryzen_smu) kernel driver, for Curve Optimizer and the Auto-Tuner |
| `~/zenwatt/install.sh app` | ZenWatt, its app menu entry and the `zenwatt` command |
| `~/zenwatt/install.sh cores` | Permission to lock a stress test to one core; restart the PC once afterwards |
| `~/zenwatt/install.sh fans` | CoolerControl's service + motherboard fan driver + automatic API token, for the Fans tab |
| `~/zenwatt/install.sh fans-app` | CoolerControl's own desktop app with its menu entry; optional, not part of the full install |
| `~/zenwatt/install.sh fan-driver` | Motherboard fan sensor driver (`it87` DKMS on Gigabyte, `nct6683`/`nct6775` on MSI/ASUS/ASRock) |
| `~/zenwatt/install.sh card` | LACT, for the Graphics card tab, without a menu entry of its own; asks first (`card yes` skips prompt) |
| `~/zenwatt/install.sh zensmu` | ZenSMU + `vkmark`/`glmark2-x11`, for Power & Clocks and iGPU Tuning (`zensmu yes` skips prompt) |
| `~/zenwatt/install.sh uninstall` | Nothing. Removes hardware access, the boot services, the menu entry and the `zenwatt` command |

- **CoreCycler:** nothing extra to install. The Linux per-core tester is built into ZenWatt; the separate CoreCycler
  download is for Windows only.
- **First test:** the script installs stress-ng, stressapptest and mprime (Prime95, downloaded from mersenne.org
  under its own licence). mprime is the first choice in the list and the most sensitive one.
- **`.deb` package:** you can rebuild it yourself anytime with `./scripts/build-deb.sh`.
- **`zenwatt: command not found`:** log out and back in once, so your terminal sees the new command.
- **Optional parts:** ZenWatt keeps working if you remove ryzen_smu, LACT, CoolerControl or the stress tests; only the pages that
  need them stop.
- **One icon in the app menu:** CoolerControl and LACT that ZenWatt installs get none of their own; the Fans and Graphics card
  tabs open them, and **Show in app menu** or **Install desktop app** there adds one. **Hide from app menu** also works for
  copies you had already.
- **Hardware access:** ZenWatt opens read-only. Click **Set up hardware access** in the status bar once to allow
  Curve Optimizer and power changes.
- **Fans tab:** connect it once with an access token from CoolerControl. See [Fans](docs/installation.md#fans).
- **Secure Boot:** if the kernel refuses to load ryzen_smu, the script prints how to enroll its signing key. Do that
  before you restart.
- **Update:** **Settings → Check for updates**. ZenWatt installs small updates (0.2.0 to 0.2.1) itself when you press
  **Update**, and goes back if the new version does not start. For larger ones it links to the release page. By hand:
  `git -C ~/zenwatt pull && ~/zenwatt/install.sh app`
- **If ZenWatt does not open after an update was cut off**, by a power cut for example, run these. They delete nothing:
  what differs is kept in `git stash list`.
  `mv -n ~/zenwatt/.git/index.lock ~/zenwatt/.git/index.lock.old` (only if that file is there), then
  `git -C ~/zenwatt stash --include-untracked && ~/zenwatt/install.sh app`
- **After an upgrade of Ubuntu itself:** run `~/zenwatt/install.sh` again. It repairs what the upgrade broke and says
  what it switched off.
- **Close or quit:** closing the window keeps ZenWatt and its desktop widget running in the top bar. To stop it, choose
  **Quit** from the top bar icon or press Ctrl+Q.

### NixOS and other distros

<!-- BEGIN generated:installation -->
Add the flake input and enable the NixOS module:

```nix
{
  inputs.corecycler.url = "github:MindThaApp/zenwatt";
}
```

```nix
{
  imports = [ inputs.corecycler.nixosModules.default ];

  services.corecycler = {
    enable = true;
    deviceAccessUser = "your-username";  # required -- grants SMU access without sudo
  };
}
```

The module handles the package, kernel modules (ryzen_smu and friends), udev rules, and
permissions. Or run it directly:

```bash
nix run github:MindThaApp/zenwatt        # FOSS-only
nix run github:MindThaApp/zenwatt#full   # with mprime and y-cruncher (unfree)
```

Other distros (Arch, Ubuntu, Fedora, from source), the full module options, and backend
setup are in [docs/installation.md](docs/installation.md).
<!-- END generated:installation -->

### Windows version (experimental / not fully tested)

A separate Windows app is in [`windows/`](windows/README.md): it reads the BIOS Curve Optimizer and PBO values per core (read-only) and runs a per-core stability test with your own copy of [CoreCycler](https://github.com/sp00n/corecycler). It never writes Curve Optimizer or other firmware settings.

> **Experimental:** the Windows build is early and has not been fully tested.

**Download:** [ZenWatt for Windows 0.1.0 (beta)](https://github.com/MindThaApp/zenwatt/releases/tag/windows-v0.1.0), a portable zip for Windows 10/11 x64. Unzip it and start `ZenWatt.exe`. It needs the [PawnIO](https://pawnio.eu/) driver to read CPU values; CoreCycler is downloaded separately. The exe is not code-signed, so SmartScreen may warn.

## Usage

Launch ZenWatt from the app menu, or with `zenwatt` (`corecycler` on NixOS). Curve Optimizer and
power changes need permission once: click **Set up hardware access** in the status bar, or set
`deviceAccessUser` on NixOS (see [docs/installation.md](docs/installation.md#device-access)).
After that no `sudo` is needed; running as root also works and stays supported.
Pick a backend and preset in the **Stress Test** tab and click **▶ Start**, or use the
**Auto-Tuner** tab to search every core's stable offset automatically. If a backend is
reported as not found, `zenwatt doctor` (`corecycler doctor` on NixOS) prints where it looked and what it found. The
full guide -- manual tuning workflow, the Auto-Tuner, and reading results -- is in
[docs/usage.md](docs/usage.md).

## Documentation

- [Installation](docs/installation.md) -- all distros, NixOS module options, backends, kernel modules.
- [Hardware support](docs/hardware.md) -- per-generation Curve Optimizer / SMU support.
- [Usage guide](docs/usage.md) -- presets, manual tuning, the Auto-Tuner, crash safety, reading results.
- [Architecture](docs/architecture.md) -- source layout, driver sources.

## Development

```bash
nix develop                                   # ruff, nixfmt, pre-commit
ruff check src                                # lint
nix develop '.#packages.x86_64-linux.default' \
  --command python -m pytest -m 'not slow'    # the suite, in the build's own env
nix flake check                               # build + every check (what CI runs)
corecycler doctor                             # every external tool and how it resolved
```

<!-- BEGIN generated:options -->
## Options

This module declares options under `services.corecycler`; see the
[module options](docs/installation.md#module-options) reference or
[`nix/module.nix`](nix/module.nix).
<!-- END generated:options -->

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).

## Credits

The **Monitor** tab's sensor engine, dashboard, history, alerts and floating widget come from
[CoreX](https://github.com/Edewin/corex) by Edewin (version 2.3.1, MIT License), vendored under
`src/corecycler/vendor/corex/` with its licence file. See *About the sensor engine* in the menu of its **All sensors** page.

<!-- BEGIN generated:footer -->
<!-- END generated:footer -->
