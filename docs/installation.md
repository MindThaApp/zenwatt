<!-- markdownlint-disable MD013 -->

# Installation

The main [README](../README.md) covers the quick NixOS flake install. This page covers
the full NixOS module, other distros, kernel modules, and stress backends.

The Curve Optimizer and power settings need permission once, and then no `sudo`: see
[Device access](#device-access). Clock stretch and per-core power need a run as root.

## NixOS module

```nix
{
  imports = [ inputs.corecycler.nixosModules.default ];

  services.corecycler = {
    enable = true;
    deviceAccessUser = "your-username";  # required -- user added to the corecycler group
  };
}
```

The module handles the package, kernel modules, a udev rule for MSR, a systemd
oneshot for SMU sysfs permissions, and the `corecycler` group. No manual kernel-module
setup is needed. Reading MSR (clock stretch, per-core power) still needs a run as root: see
[Device access](#device-access).

Fuller example (AMD Zen 5 desktop, Nuvoton Super I/O, DDR5 temps):

```nix
services.corecycler = {
  enable = true;
  deviceAccessUser = "your-username";
  unfreeBackends = true;   # include mprime (best for CO tuning) and y-cruncher
  zenpower = true;         # zenpower5: richer monitoring than k10temp
  nct6775 = true;          # Nuvoton Super I/O: motherboard Vcore fallback
  spd5118 = true;          # DDR5 DIMM temperatures via the SPD hub
};
```

### Module options

| Option | Type | Default | Description |
|---|---|---|---|
| `enable` | bool | `false` | Enable ZenWatt |
| `unfreeBackends` | bool | `false` | Include mprime and y-cruncher (unfree). When false, stress-ng and stressapptest are bundled |
| `ryzenSmu` | bool | `true` | Load [ryzen_smu](https://github.com/amkillam/ryzen_smu) for SMU access: CO read/write on Zen 3-5 (Zen 1 and 2 have no Curve Optimizer) |
| `zenpower` | bool | `false` | Load [zenpower5](https://github.com/mattkeenan/zenpower5) instead of k10temp -- temps, SVI2 voltage (Zen 1-4), RAPL power. Blacklists k10temp |
| `coretemp` | bool | `false` | Load in-tree coretemp for Intel CPU temperatures |
| `nct6775` | bool | `false` | Load in-tree nct6775 for Nuvoton NCT6775-NCT6799 Super I/O (Vcore, fans, temps): ASUS, MSI, ASRock |
| `nct6683` | bool | `false` | Load in-tree nct6683 for Nuvoton NCT6683/6686/6687 Super I/O: modern MSI (B550, B650, X570, X670) |
| `it87` | bool | `false` | Load out-of-tree [it87](https://github.com/frankcrawford/it87) for ITE Super I/O (Gigabyte) |
| `cpuid` | bool | `false` | Load in-tree cpuid module for `/dev/cpu/*/cpuid` |
| `spd5118` | bool | `false` | Load spd5118 + i2c_dev for DDR5 DIMM temperature monitoring |
| `deviceAccess` | bool | `true` | Grant `deviceAccessUser` access to the SMU files without sudo. MSR still needs root |
| `deviceAccessUser` | string | `""` | Username for device access (required when `deviceAccess` is true) |
| `autoResume.enable` | bool | `false` | Resume the active tuner session after login, sudo-less via the device-access group |
| `autoResume.delaySeconds` | int | `120` | Settle time after login before that resume runs |

Out-of-tree modules (ryzen_smu, zenpower5, it87) are built against your running kernel;
both GCC and Clang/LTO kernels (e.g. CachyOS) are auto-detected. In-tree modules (msr,
nct6775, nct6683, coretemp, cpuid, spd5118 + i2c_dev) load via `boot.kernelModules`.

### Package-only (no module)

```nix
# FOSS-only (stress-ng + stressapptest bundled, no unfree software)
environment.systemPackages = [ inputs.corecycler.packages.${pkgs.system}.default ];

# Full (also bundles mprime -- requires allowUnfree)
environment.systemPackages = [ inputs.corecycler.packages.${pkgs.system}.full ];
```

| Variant | Backends | Unfree |
|---|---|---|
| `packages.default` | stress-ng, stressapptest | No |
| `packages.full` | stress-ng, stressapptest, mprime, y-cruncher | Yes (mprime, y-cruncher) |

`packages.full` is built off-CI (its unfree backends are not on `cache.nixos.org`, so CI
only eval-gates it); build it yourself with `nix build .#full` and `allowUnfree`. Both
variants bundle setpriv (util-linux); core pinning uses a systemd cgroup scope
(`systemd-run -p AllowedCPUs=...`), so the host needs systemd — without it, stress
launches are refused rather than run unpinned.

## Nix (any distro)

```bash
nix run github:MindThaApp/zenwatt        # FOSS-only
nix run github:MindThaApp/zenwatt#full   # with mprime and y-cruncher
```

## Other distros

PySide6 is installed into a venv because `pip3 install` is blocked by PEP 668 on recent
Ubuntu / Fedora / Mint. Start ZenWatt as your own user and click **Set up hardware access**
in the status bar once; a run with `sudo` must use the venv's python.

This guide writes commands as `corecycler ...`, the name the Nix package installs. After
`install.sh` the command is `zenwatt ...`; from source it is
`.venv/bin/python src/corecycler/main.py ...`.

### Arch Linux

```bash
sudo pacman -S python pyside6 stress-ng dmidecode
yay -S stressapptest        # AUR -- not in the official repos
yay -S mprime-bin           # AUR, optional -- unfree, best backend for CO tuning
yay -S y-cruncher           # AUR, optional -- unfree, secondary validation

git clone https://github.com/amkillam/ryzen_smu.git
cd ryzen_smu && make && sudo make install && sudo modprobe ryzen_smu

git clone https://github.com/MindThaApp/zenwatt.git ~/zenwatt
cd ~/zenwatt && python src/corecycler/main.py
```

### Ubuntu / Debian

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/MindThaApp/zenwatt.git ~/zenwatt
~/zenwatt/install.sh --all   # installs everything (ZenWatt, ryzen_smu, CoolerControl + fan driver, LACT, ZenSMU)
```

Run `install.sh` as your normal user (`./install.sh` asks before adding CoolerControl, LACT, or ZenSMU;
`./install.sh --all` installs everything without asking). It installs the system packages, builds
[ryzen_smu](https://github.com/amkillam/ryzen_smu) through DKMS so kernel updates rebuild it,
loads it at boot, and adds ZenWatt to the app menu. The steps also run one at a time
(`install.sh deps`, `smu`, `app`, `cores`, `fans`, `fan-driver`, `card`, `zensmu`), and `install.sh uninstall` removes hardware access,
the boot services, the menu entry and the `zenwatt` command, and says how to remove the driver.
It also says which settings stay: values in force now last until a restart, and ZenSMU, LACT and
CoolerControl go on setting what you saved in them. To stop ZenSMU at start:
`sudo systemctl disable zensmu-apply.service`, and the same for `zensmu-enforce.service` if you switched
that on.
The driver is pinned to a tested commit; set `RYZEN_SMU_REF` to a full commit id to build another.
It is downloaded and built in a folder only root can change.

If the script says to restart the PC, do that before the first per-core test. With Secure Boot on,
the kernel can refuse the ryzen_smu driver; the script then prints how to enroll its signing key, and
repeats it at the end. Do that before the restart, so one restart is enough.
The script installs stress-ng and stressapptest. mprime and y-cruncher are separate downloads, so
pick stress-ng as the backend if you do not have them. If a terminal does not find `zenwatt`, log
out and back in once.

ZenWatt runs through XWayland on Wayland desktops, for a normal title bar and a desktop widget
that can stay on top. That needs `libxcb-cursor0` and the other `libxcb` packages the script
installs; without them it falls back to native Wayland. `QT_QPA_PLATFORM=wayland` forces that.

### Core locking

Every stress process runs in a systemd scope locked to the cores under test. As a normal user
that needs the `cpuset` controller, which many systems do not give to a login by default.
Without it systemd ignores the lock, so ZenWatt refuses to start a test and says why.
`install.sh cores` sets it up on Ubuntu and Debian. By hand, on any distro with systemd:

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=cpu cpuset memory pids\n' \
  | sudo tee /etc/systemd/system/user@.service.d/50-zenwatt-cpuset.conf
sudo systemctl daemon-reload
```

Then restart the PC once. A run as root does not need this.

### Fans

The Fans tab uses the CoolerControl service. `install.sh fans` adds its package source, installs
CoolerControl's service (without its desktop app, so without a menu entry), checks for a missing motherboard fan sensor driver (`install.sh fan-driver`), and
automatically creates a ZenWatt access token when CoolerControl still uses its default password.
If you set a custom CoolerControl password, click **Auto-connect** on the Fans tab with your password
(or paste a write-access token manually). ZenWatt keeps the token in
`~/.config/corecycler/coolercontrol-token`, readable only by you. **Change token** on the Fans tab replaces it.

If no fans show up, ZenWatt detects known boards (such as Gigabyte boards needing the out-of-tree
[it87](https://github.com/frankcrawford/it87) DKMS module, or ASUS/MSI/ASRock boards needing
`nct6775`/`nct6683`) and offers an **Install fan driver** button right on the Fans tab (or run
`./install.sh fan-driver`). Graphics card fans are on the Graphics card tab instead; set each fan in one place only.

**Open CoolerControl** shows its own page, <http://127.0.0.1:11987>, in your browser. To have its desktop app
too, click **Install desktop app** on the Fans tab or run `./install.sh fans-app`; the tab then opens that
instead. A desktop app that is there already stays.

### App menu entries of CoolerControl and LACT

**Hide from app menu** and **Show in app menu** on the Fans and Graphics card tabs change only your own menu:
ZenWatt puts a file with the same name as the program's menu entry in `~/.local/share/applications` (or in
`$XDG_DATA_HOME/applications`). It starts with a line that says ZenWatt made it; a file of yours without that
line is never changed or removed. `install.sh card` hides the entry of a LACT it installs, never of one that was
there. `install.sh uninstall` and **Uninstall ZenWatt** show the entries again. If you remove the `.deb` in
another way, delete those files yourself.

### Graphics card (LACT) and power limits (ZenSMU)

Both are optional; without them only their own pages stop.

- **Graphics card tab:** `install.sh card` installs [LACT](https://github.com/ilya-zlobintsev/LACT) on 64-bit
  Ubuntu 24.04, Ubuntu 26.04 and Debian 13, after asking. It takes one tested version from LACT's own releases
  and checks the file before installing it. A LACT that is there already stays as it is. On other systems, follow
  LACT's page. LACT gets no updates with the system. The step changes no value of the card and does not
  switch on overclocking support, but settings that an earlier LACT left in `/etc/lact/config.yaml` are used
  again; the step says so before it asks. If the
  tab says your user may not use it, set `daemon.admin_user` to your user name in
  `/etc/lact/config.yaml` and restart `lactd`. Settings you keep are saved in LACT, so they return
  after sleep and a restart, also when ZenWatt is closed or removed.
- **Power & Clocks and iGPU Tuning tabs:** `install.sh zensmu` installs [ZenSMU](https://github.com/brauliobo/zensmu)
  (verified `.deb` on 64-bit Ubuntu/Debian) plus `vkmark` on Ubuntu 26.04/Debian 13 or `glmark2-x11` on Ubuntu 24.04.
  For manual installs without `sudo`, `zensmu` must be a real file (no symlink) in `/usr/bin` or `/usr/local/bin`,
  owned by root and writable only by root.

### Fedora

```bash
sudo dnf install python3 stress-ng stressapptest dmidecode kernel-devel gcc make

git clone https://github.com/amkillam/ryzen_smu.git
cd ryzen_smu && make && sudo make install && sudo modprobe ryzen_smu && cd ..

git clone https://github.com/MindThaApp/zenwatt.git ~/zenwatt
cd ~/zenwatt
python3 -m venv .venv && .venv/bin/pip install PySide6
.venv/bin/python src/corecycler/main.py
```

### From source (any distro)

```bash
git clone https://github.com/MindThaApp/zenwatt.git ~/zenwatt
cd ~/zenwatt
./install.sh deps    # Ubuntu and Debian only: python3-venv, the window libraries, stress tests
python3 -m venv .venv && .venv/bin/pip install PySide6
.venv/bin/python src/corecycler/main.py
```

Set up [core locking](#core-locking) before the first stress test. Install kernel modules, and on other
distros the stress backends, separately (below). Requires Python 3.12+ and PySide6 >= 6.7. The one-time
hardware access needs `pkexec`, which most desktops have.

## Device access

Stress testing and temperature monitoring work as your own user. Everything that reads a
model-specific register or the SMU needs permission on those devices:

| Feature | Plain user | One-time setup (group `zenwatt`) | By hand or NixOS (group `corecycler`) | As root |
|---|---|---|---|---|
| Stress testing (per-core cycling) | Full | Full | Full | Full |
| Temperature, per-CCD temps, frequency | Full | Full | Full | Full |
| Package power | Via hwmon (zenpower) or ZenSMU | Same | Same | Full |
| Per-core power (RAPL MSR) | N/A | N/A | N/A (see below) | Full |
| Clock stretch detection (APERF/MPERF) | N/A | N/A | N/A (see below) | Full |
| Vcore voltage | Via Super I/O or zenpower | Same | Same | Same |
| DIMM info (dmidecode) | N/A | N/A | N/A | Full |
| Curve Optimizer (SMU read/write) | N/A | Full | Full | Full |
| Power limits, clock limits, boot profile | N/A | Full; asks for the administrator password for power limits over 100 W, other values past the safe limits, and the boot profile | N/A | Full |
| Kernel error detection (MCE) | Kernel journal or `dmesg` | Same | Full | Full |

Three limits worth knowing. The kernel opens `/dev/cpu/*/msr` only for a program with
`CAP_SYS_RAWIO`, whatever the file's group is, so those two rows need a root run. `dmidecode` reads the raw DMI table, which only root may open,
so the Memory tab's DIMM details need a root run whatever else you grant. And MCE
detection reads `dmesg`, or the kernel journal where `kernel.dmesg_restrict` is 1: that
needs membership of `adm` or `systemd-journal`. With neither, no kernel error can be seen,
so add yourself to `adm` and log in again, or set the sysctl under
[Grant it to your user by hand](#grant-it-to-your-user-by-hand-no-sudo). Without access the status bar warns and unavailable data shows "N/A" rather than
stale values.

### One-time setup from inside the app (recommended)

ZenWatt starts without asking for a password. Without root and without this setup it runs
read-only: monitoring, sensors and live values work, and the first action that changes
hardware (Apply, a Curve Optimizer write, a clock limit, a boot service) opens the setup
dialog, as does **Set up hardware access** in the status bar. The dialog lists what it
grants and why; **Set up** asks for the administrator password once (pkexec), **Not now**
stays read-only. The same from a terminal: `corecycler access`, `corecycler access setup`,
`corecycler access remove`.

**Going back to an older ZenWatt:** choose **Remove setup** (or run `corecycler access remove`) *before* you
switch, then set up again in the older one. Versions before 2026-12-26 offer their own older helper as an
update, which undoes later protections and can leave boot services behind. Remove setup also removes ZenWatt's boot
services, so turn on what you used at boot again afterwards.

The setup installs:

| What | Where |
|---|---|
| Group `zenwatt`, your user added to it | `/etc/group` |
| Three root-owned copies of one helper (the app's own folder is never run as root) | `/usr/local/lib/zenwatt/zenwatt-hw`, `zenwatt-extreme`, `zenwatt-admin` |
| udev rule (GPU) and boot oneshot that apply the file permissions | `/etc/udev/rules.d/70-zenwatt.rules`, `/etc/systemd/system/zenwatt-perms.service` |
| polkit actions and rule | `/usr/share/polkit-1/actions/io.github.mindthaapp.zenwatt.policy`, `/etc/polkit-1/rules.d/70-zenwatt.rules` |

Each helper program does one class of work and has its own polkit action:

| Program | Does | Password |
|---|---|---|
| `zenwatt-hw` | SMU commands from a fixed list (Curve Optimizer, PPT/TDC/EDC, scalar, boost limit) with range checks per CPU generation; reads the core-fuse SMN addresses only; zensmu writes within its safe limits; the OS power mode; the iGPU re-check target (`/run/corecycler/igpu-target`: a clock in range, `auto`, `pause` or `resume`, nothing else) | none for group `zenwatt`, in any session |
| `zenwatt-extreme` | one fixed command that reads all CPU figures (`zensmu status --json`); zensmu writes and boot profiles with `--allow-extreme`; boot Curve Optimizer values below -35 | administrator, every time (one apply asks once) |
| `zenwatt-admin` | boot services, the zensmu boot profile, setup and undo | administrator (kept for a few minutes) |

Group `zenwatt` gets write access (owner stays root) to `cpuN/cpufreq/scaling_max_freq`,
`cpuN/online` (the workload profile's Cores option) and, for the AMD graphics inside the processor only,
`pp_od_clk_voltage` and `power_dpm_force_performance_level`. A separate graphics card gets none of this. The SMU mailbox (`smu_args`, `rsmu_cmd`, `mp1_smu_cmd`,
`hsmp_smu_cmd`) and `smn` stay root-only: every SMU command goes through `zenwatt-hw`, so a
program running as you can send only the listed commands with in-range values. `smt/control`
stays root-only (SMT off switches the sibling threads off one by one) and so does the RAPL
energy counter (a power side channel; the package power readout falls back to hwmon).

The helper validates every argument with full-string matches, runs `zensmu` only from
`/usr/bin` or `/usr/local/bin` when every path component is root-owned and not group- or
world-writable (no symlinks), and takes zensmu profiles on stdin (root never opens a path you
name). The SMU allowlist follows the `ryzen_smu` driver's codename; CPUs it does not list get
no SMU commands. Each installed copy has its role written into it at setup and runs only from
its own path, so a renamed copy or symlink cannot borrow another role. Every zensmu run and SMU
command holds one lock, so they never interleave. `zenwatt-hw smu-batch` sends up to 64
commands in one call, for reading and writing all cores at once.

Boot-service files are never sent as text: the app sends fields (your user name, the app's
Python and source paths, tool paths, clock values) and the helper builds the files from fixed
templates. ZenWatt's own boot and crash-resume services always run as you (`User=`,
`SupplementaryGroups=zenwatt`), never as root; the only root units run the iGPU clock script
the helper writes itself.

The hardware action is open to group `zenwatt` in any session, local, remote or none: a
group member can always start a process outside a seat (`systemd-run --user`, a service), so
a session check would not be a boundary. The group itself is the boundary.

Still only for root: clock stretch and power per core (`/dev/cpu/*/msr`, for which the kernel
asks for `CAP_SYS_RAWIO` whatever the file permissions), and `dmidecode`. MCE
detection falls back from `dmesg` to the kernel journal (groups `adm`/`systemd-journal`).

Security: any program running as you can then change CPU power and voltage settings within
the helper's limits, like with other tuning tools.

Group membership starts at the next login; the app offers to restart itself with `sg
zenwatt` to use it at once. **Remove setup** in the same dialog undoes everything (boot services, rules,
helper, permissions back to root, your group membership; the group is deleted only if the
setup created it and nobody else is in it).

Updates: the helper this app would install comes from the app's own folder, which you can
write to, so ZenWatt never pushes an update. When its copy differs from the installed one,
the status bar says "helper update available" and the dialog offers **Install update**,
showing the source path and SHA-256 first; the installed helper keeps working until then.
Packaged installs (deb, AUR, Nix) are the trusted source for the helper.

A launcher without sudo (`corecycler access launcher APP_DIR PYTHON` prints one):

```bash
#!/bin/bash
APP="$HOME/zenwatt"
PY="$HOME/zenwatt/.venv/bin/python"
if [ -z "${ZENWATT_SG:-}" ] && command -v sg >/dev/null && ! id -nG | tr ' ' '\n' | grep -qx zenwatt \
   && getent group zenwatt | cut -d: -f4 | tr ',' '\n' | grep -qx "$(id -un)"; then
  export ZENWATT_SG=1
  exec sg zenwatt -c "$(printf '%q ' "$0" "$@")"
fi
cd "$APP" && exec env PYTHONPATH="$APP/src" "$PY" src/corecycler/main.py "$@"
```

Running as root (the old `sudo` launcher) keeps working unchanged. The password-free panic
sudoers rule (`/etc/sudoers.d/corecycler-panic`) is legacy and can only be installed from a
root run, when only root can change the app and its Python. With the setup a shortcut can
run `corecycler panic` as you instead.

### Grant it to your user by hand (no sudo)

The manual route; a GUI then runs as your own user, in your own session, with your own
settings and file ownership.

On NixOS the module does it -- set `deviceAccess = true` (the default) and
`deviceAccessUser` to your username. On other distros there are three parts. The group,
the MSR udev rule and unrestricted `dmesg`:

```bash
sudo groupadd -f corecycler && sudo usermod -aG corecycler "$USER"
echo 'SUBSYSTEM=="msr", KERNEL=="msr[0-9]*", GROUP="corecycler", MODE="0640"' \
  | sudo tee /etc/udev/rules.d/99-corecycler-msr.rules
echo 'kernel.dmesg_restrict = 0' | sudo tee /etc/sysctl.d/99-corecycler-dmesg.conf
sudo sysctl --system && sudo udevadm control --reload && sudo modprobe msr
```

The MSR rule alone does not give clock stretch or per-core power: the kernel still refuses
those reads to a program that does not run as root.

Then the SMU permissions oneshot, which is under
[ryzen_smu kernel module](#ryzen_smu-kernel-module) because it has to be ordered after the
module loads. Log out and back in for the group to take effect.

### Or run as root

```bash
sudo corecycler          # Nix-installed
sudo python src/corecycler/main.py  # from source
```

Running as root is supported: all persistent state (the history database at
`~/.local/share/corecycler/history/history.db` and settings at
`~/.config/corecycler/`) always resolves to the INVOKING user, so root and
non-root runs share one database, and files a root run creates are handed back
to the user. History that an older version wrote to `/root` is adopted into
the user database once at startup under `sudo` (the source is renamed `*.adopted`;
if it does not work, a note says why and the source stays where it is). The
graphical session handshake (Wayland socket / X11 authority) and the desktop's
appearance are derived from the invoking user's session automatically -- the
appearance read-only, so nothing is written into their configuration; when no
display is reachable the app exits with an actionable message instead of
aborting.

One thing depends on your distribution: a D-Bus session bus authenticates by peer
credentials, and some refuse a connection from another user (CachyOS does). A run tests
the bus before using it, so nothing is left calling an address it cannot reach; where the
bus does refuse, desktop notifications are unavailable under sudo. Nothing else about a
sudo run is second class: the Wayland socket is reached by its own path rather than
through your runtime directory, which is what root borrowing that directory used to
complain about once per lookup.

On Zen 5, Vcore telemetry uses SVI3, which no Linux driver supports yet; the tool falls
back to the motherboard Super I/O chip (Nuvoton NCT668x/NCT677x-NCT679x, ITE
IT862x-IT877x), scanning input labels for the Vcore channel. If neither source is
available, Vcore shows "N/A".

## Kernel modules

None are required for basic stress testing; each unlocks more functionality.

| Module | Type | Purpose | Required for |
|---|---|---|---|
| `msr` | In-tree | `/dev/cpu/N/msr` for APERF/MPERF and per-core RAPL | Clock stretch, per-core power |
| `ryzen_smu` | Out-of-tree | SMU sysfs for CO read/write, PBO limits, PM table | Curve Optimizer tab, Auto-Tuner |
| `zenpower` / `zenpower5` | Out-of-tree | Richer AMD hwmon than k10temp: package power, and SVI2 voltage on Zen 1-4 (no voltage on Zen 5) | Better voltage/power monitoring |
| `nct6683` / `nct6775` | In-tree | Nuvoton Super I/O (Vcore via label scan) | Motherboard Vcore on Zen 5 |
| `it87` | Out-of-tree | ITE Super I/O | Motherboard Vcore on Gigabyte boards |
| `spd5118` + `i2c_dev` | In-tree | DDR5 DIMM temperature via the SPD hub | Live DIMM temperatures |
| `coretemp` | In-tree | Intel CPU temperature | Intel systems only |

On non-NixOS distros, load in-tree modules with `sudo modprobe <name>`; build
out-of-tree modules from source.

## Stress backends

You need at least one. The Nix package bundles them automatically.

| Backend | License | Sensitivity | Best for | Bundled in Nix |
|---|---|---|---|---|
| mprime (Prime95 CLI) | Unfree (free to use) | Highest | CO tuning, finding per-core limits | `packages.full` only |
| stress-ng | GPL-2.0 | Medium | General stability, quick screening | Both variants |
| y-cruncher | Freeware | Medium-High | Secondary validation, AVX-heavy | `packages.full` only |
| stressapptest | Apache-2.0 | High (memory) | DDR5/RAM stability, memory controller | Both variants |

**mprime** is the most sensitive backend for CO tuning: its small-FFT workloads draw
high single-core power and surface CO instability as computation errors rather than
hard crashes. It is unfree; `packages.full` includes it, or install separately:
`pkgs.mprime` (NixOS, needs `allowUnfree`), `yay -S mprime-bin` (Arch), or download from
[mersenne.org](https://www.mersenne.org/download/) and `install -m755 mprime /usr/local/bin/`.

**stress-ng** installs from every distro's repos and is bundled in both Nix variants;
**stressapptest** likewise, except on Arch where it is AUR-only. **y-cruncher** is
packaged as `pkgs.y-cruncher` (bundled in `packages.full`) and as the AUR `y-cruncher`;
everywhere else download the tarball from
[numberworld.org](http://www.numberworld.org/y-cruncher/) and extract it anywhere --
ZenWatt finds it (see [Where ZenWatt looks for a
backend](#where-zenwatt-looks-for-a-backend)).

## Where ZenWatt looks for a backend

`corecycler doctor` prints every external tool, where it resolved from, and any
candidate it found but has not been told to use.

A backend is located in this order, most explicit first:

1. `CORECYCLER_<TOOL>_BIN` -- e.g.
   `CORECYCLER_Y_CRUNCHER_BIN=/home/you/y-cruncher/y-cruncher`, `CORECYCLER_MPRIME_BIN`,
   `CORECYCLER_STRESS_NG_BIN`.
2. The path recorded in `~/.config/corecycler/tool-paths.json`, which the GUI writes
   when you pick a binary in the missing-backend dialog.
3. `PATH`.

An explicit path that is not an executable file is refused with the reason -- it never
silently falls back to a different binary.

**Why a tool on your PATH can still be "not found": `sudo` replaces PATH.** Debian,
Ubuntu, Linux Mint, Fedora and Arch all ship `Defaults secure_path=...` in
`/etc/sudoers`, so a directory you added to PATH in your shell is gone inside
`sudo corecycler`; a desktop launcher never sees a shell PATH at all. mprime and
y-cruncher are extracted tarballs, so this is their normal state.

ZenWatt therefore also looks for an extracted mprime or y-cruncher in the invoking
user's `~`, `~/Downloads`, `/opt`, `/usr/local`, `/usr/local/lib` and `/usr/lib`, and
offers what it finds. It never runs a binary found that way until you pick it: it runs
as root, and silently executing something found in `$HOME` is exactly what `secure_path`
exists to prevent. Once picked, the path is recorded and every later run resolves it
without asking.

## ryzen_smu kernel module

Required for the Curve Optimizer tab and Auto-Tuner; not for stress testing. The
[amkillam fork](https://github.com/amkillam/ryzen_smu) supports Zen 1 through Zen 5; Curve Optimizer itself needs Zen 3 or
newer. On NixOS the module handles it when `ryzenSmu = true` (default). On other distros:

```bash
git clone https://github.com/amkillam/ryzen_smu.git
cd ryzen_smu && make && sudo make install && sudo modprobe ryzen_smu

ls /sys/kernel/ryzen_smu_drv/
# Expected to include: mp1_smu_cmd  rsmu_cmd  smu_args  smn  version  pm_table
```

Reading/writing CO through sysfs needs root, or group ownership of the four SMU
files. A udev rule races the driver's own sysfs creation, so grant them from a
oneshot ordered after the module load -- the same thing the NixOS module does:

```bash
sudo groupadd -f corecycler && sudo usermod -aG corecycler "$USER"

# /etc/systemd/system/corecycler-smu-permissions.service
[Unit]
After=systemd-modules-load.service
ConditionPathExists=/sys/kernel/ryzen_smu_drv/smu_args

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'cd /sys/kernel/ryzen_smu_drv && chgrp corecycler smu_args mp1_smu_cmd rsmu_cmd smn && chmod 0660 smu_args mp1_smu_cmd rsmu_cmd smn'

[Install]
WantedBy=multi-user.target
```

`smn` is in that list because an SMN register read is a *write* of the address,
and the SMU's core-disable fuse -- read over SMN -- is the only thing that says
which physical core slots are fused off on a harvested CPU whose BIOS renumbers
core ids. Without it, per-core CO is refused on those parts rather than applied
to the wrong core. Granting the group write access to `smn` also grants it
arbitrary SMN register access; it is the same trust boundary as the SMU mailbox
files next to it, so grant it only to a user you would already trust with those.
