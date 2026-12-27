#!/usr/bin/env bash
# Install ZenWatt on Ubuntu, Debian and derivatives. Safe to run again: it skips what is done.
#
#   ./install.sh            everything below, in order
#   ./install.sh deps       system packages, with the stress tests ZenWatt runs
#   ./install.sh smu        ryzen_smu kernel driver (Curve Optimizer on AMD Ryzen)
#   ./install.sh app        ZenWatt itself, with its app menu entry
#   ./install.sh cores      let your login lock a stress test to one core
#   ./install.sh fans       CoolerControl, for the CPU and case fans
#   ./install.sh uninstall  remove ZenWatt's hardware access, boot services, app menu entry and command
set -euo pipefail

APP_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
VENV="$APP_DIR/.venv"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
LAUNCHER="$HOME/.local/bin/zenwatt"
# The file name is the app id the window reports (setDesktopFileName in main.py).
DESKTOP="$DATA/applications/corecycler.desktop"
ICON="$DATA/icons/hicolor/scalable/apps/corecycler.svg"
SMU_REPO="https://github.com/amkillam/ryzen_smu.git"
SMU_REF="${RYZEN_SMU_REF:-d2983668300dd2a598e5a7dc40e71ce0678cc270}"
FANS_REPO="https://apt.coolercontrol.org"
FANS_KEY="/usr/share/keyrings/coolercontrol-archive-keyring.gpg"
FANS_LIST="/etc/apt/sources.list.d/coolercontrol.sources"
SMU_CONF="/etc/modules-load.d/ryzen_smu.conf"
ADMIN_HELPER="/usr/local/lib/zenwatt/zenwatt-admin"
CORES_CONF="/etc/systemd/system/user@.service.d/50-zenwatt-cpuset.conf"

RESTART=   # what the full install repeats at its end, where it does not scroll away
ENROLL=

say() { printf '\n==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

install_deps() {
  say "System packages (asks for your password)"
  command -v apt-get >/dev/null || die "this step needs apt. Install the packages listed in docs/installation.md, then run: ./install.sh app"
  # The libxcb/libxkbcommon packages let Qt draw a normal window with minimise and close.
  sudo apt-get update
  # pkexec asks for the password when ZenWatt sets up hardware access.
  sudo apt-get install -y python3 python3-venv git pkexec stress-ng stressapptest dmidecode \
    libegl1 libgl1 libdbus-1-3 libfontconfig1 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
    libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xkb1
}

smu_built() {
  command -v dkms >/dev/null && dkms status ryzen_smu 2>/dev/null | grep -F "$(uname -r)" | grep -q installed
}

# Download the driver into a folder only root can change and build it there. In a
# folder of yours, any program could swap the files before root runs them.
build_smu() (
  [[ "$SMU_REF" =~ ^[0-9a-f]{40}$ ]] || die "RYZEN_SMU_REF must be a full commit id (40 characters)"
  src="$(sudo mktemp -d /tmp/zenwatt-smu.XXXXXXXXXX)"
  [[ "$src" == /tmp/zenwatt-smu.* ]] || die "could not make a build folder"
  trap 'sudo rm -rf -- "$src"' EXIT
  sudo git init --quiet "$src"
  sudo git -C "$src" fetch --quiet --depth 1 "$SMU_REPO" "$SMU_REF"
  sudo git -C "$src" checkout --quiet --detach FETCH_HEAD
  [ "$(sudo git -C "$src" rev-parse HEAD)" = "$SMU_REF" ] || die "the ryzen_smu download is not the expected version"
  sudo make -C "$src" dkms-install
)

warn_ref_unused() {
  if [ -n "${RYZEN_SMU_REF:-}" ] && ! grep -qF "$SMU_REF" "$SMU_CONF" 2>/dev/null; then
    warn "RYZEN_SMU_REF was not used: a driver is already installed. To replace it, remove it first:"
    warn "  sudo dkms remove $(dkms status ryzen_smu | head -n 1 | cut -d, -f1 | tr -d ' ') --all"
  fi
}

enroll_steps() {
  echo "Secure Boot is on, so the signing key of the ryzen_smu driver must be enrolled once. Run the line for"
  echo "your system, choose a one-time password, restart and pick 'Enroll MOK' in the blue screen:"
  echo "  Ubuntu: sudo mokutil --import /var/lib/shim-signed/mok/MOK.der"
  echo "  Debian: sudo mokutil --import /var/lib/dkms/mok.pub"
}

install_smu() {
  if ! grep -q AuthenticAMD /proc/cpuinfo; then
    say "ryzen_smu skipped: this is not an AMD CPU"
    return
  fi
  say "ryzen_smu kernel driver (asks for your password)"
  if smu_built; then
    echo "Already installed for kernel $(uname -r)."
    warn_ref_unused
  else
    command -v apt-get >/dev/null || die "this step needs apt. See the ryzen_smu section of docs/installation.md"
    sudo apt-get update || true # a new system knows no packages yet; the next line says what is missing
    sudo apt-get install -y git dkms build-essential "linux-headers-$(uname -r)"
    if dkms status ryzen_smu 2>/dev/null | grep -q .; then
      # Known to DKMS from an earlier kernel: build it for this one.
      warn_ref_unused
      sudo dkms autoinstall -k "$(uname -r)"
    else
      build_smu
      printf '%s\n' "# ZenWatt installed ryzen_smu $SMU_REF" ryzen_smu | sudo tee "$SMU_CONF" >/dev/null
    fi
    smu_built || die "DKMS did not install ryzen_smu for kernel $(uname -r); see the messages above"
  fi
  grep -qx ryzen_smu "$SMU_CONF" 2>/dev/null || echo ryzen_smu | sudo tee "$SMU_CONF" >/dev/null
  if ! sudo modprobe ryzen_smu; then
    warn "the driver is installed but the kernel refused to load it."
    if command -v mokutil >/dev/null && mokutil --sb-state 2>/dev/null | grep -q enabled; then
      ENROLL=yes
      enroll_steps >&2
    fi
    warn "ZenWatt works without it, apart from Curve Optimizer and the Auto-Tuner."
  fi
}

install_app() {
  say "ZenWatt"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' ||
    die "ZenWatt needs Python 3.12 or newer (Ubuntu 24.04, Debian 13 or later)"
  # Also repairs one that was cut short: without pip nothing below works.
  "$VENV/bin/python" -m pip --version >/dev/null 2>&1 || python3 -m venv "$VENV"
  # Editable, so the app always runs this folder's code and "git pull" updates it.
  "$VENV/bin/python" -m pip install --quiet --disable-pip-version-check --editable "$APP_DIR"

  mkdir -p "$(dirname "$LAUNCHER")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
  "$VENV/bin/corecycler" access launcher "$APP_DIR" "$VENV/bin/python" >"$LAUNCHER.new"
  chmod 755 "$LAUNCHER.new"
  mv "$LAUNCHER.new" "$LAUNCHER"
  install -m 644 "$APP_DIR/assets/icon.svg" "$ICON"
  while IFS= read -r line; do
    case "$line" in
    Exec=*) printf 'Exec="%s"\n' "$LAUNCHER" ;;
    Icon=*) printf 'Icon=%s\n' "$ICON" ;;
    *) printf '%s\n' "$line" ;;
    esac
  done <"$APP_DIR/assets/corecycler.desktop" >"$DESKTOP.new"
  mv "$DESKTOP.new" "$DESKTOP"
  if command -v update-desktop-database >/dev/null; then
    update-desktop-database "$DATA/applications" || true
  fi
  say "Done. Open ZenWatt from your app menu."
}

cores_ready() {
  grep -qw cpuset "/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/cgroup.controllers" 2>/dev/null
}

install_cores() {
  if cores_ready; then
    say "Core locking already works for your login."
    return
  fi
  command -v systemctl >/dev/null || die "this step needs systemd"
  if [ ! -f "$CORES_CONF" ]; then
    say "Core locking for the per-core tests (asks for your password)"
    # Without cpuset, systemd accepts AllowedCPUs for a user's programs and then ignores it.
    sudo mkdir -p "$(dirname "$CORES_CONF")"
    printf '%s\n' '# Lets ZenWatt lock a stress test to one core. Delete this file to undo.' \
      '[Service]' 'Delegate=cpu cpuset memory pids' | sudo tee "$CORES_CONF" >/dev/null
    sudo systemctl daemon-reload
  fi
  RESTART=yes
  say "Restart the PC once so the per-core tests can lock to a core."
}

last_steps() {
  [ -n "$ENROLL$RESTART" ] || return 0
  say "Last steps"
  if [ -z "$ENROLL" ]; then
    echo "Restart the PC once so the per-core tests can lock to a core."
    return
  fi
  enroll_steps
  [ -z "$RESTART" ] || echo "That one restart also lets the per-core tests lock to a core."
}

install_fans() {
  if [ -x /usr/bin/coolercontrold ]; then
    if systemctl is-active --quiet coolercontrold; then
      say "CoolerControl is already installed and running."
      return
    fi
  else
    say "CoolerControl for the CPU and case fans (asks for your password)"
    command -v apt-get >/dev/null || die "this step needs apt. See https://docs.coolercontrol.org/installation/"
    # Its own package source, so it is updated with the rest of the system.
    local tree=debian known=""
    [ ! -e "$FANS_LIST" ] || known=yes
    if (. /etc/os-release && [[ " ${ID:-} ${ID_LIKE:-} " == *" ubuntu "* ]]); then tree=ubuntu; fi
    sudo apt-get update || true
    sudo apt-get install -y curl ca-certificates
    if ! curl -fsSL "$FANS_REPO/coolercontrol-archive-keyring.gpg" | sudo tee "$FANS_KEY.new" >/dev/null ||
      [ ! -s "$FANS_KEY.new" ]; then
      sudo rm -f "$FANS_KEY.new"
      die "CoolerControl's signing key could not be downloaded"
    fi
    sudo chmod 644 "$FANS_KEY.new"
    sudo mv "$FANS_KEY.new" "$FANS_KEY"
    printf '%s\n' 'Types: deb' "URIs: $FANS_REPO/$tree" 'Suites: stable' 'Components: main' \
      "Architectures: $(dpkg --print-architecture)" "Signed-By: $FANS_KEY" | sudo tee "$FANS_LIST" >/dev/null
    if ! { sudo apt-get update && sudo apt-get install -y coolercontrol; }; then
      # A source that does not work would make every later update of the system complain.
      [ -n "$known" ] || sudo rm -f "$FANS_LIST" "$FANS_KEY"
      die "CoolerControl could not be installed; see the messages above"
    fi
  fi
  sudo systemctl enable --now coolercontrold
  systemctl is-active --quiet coolercontrold || die "CoolerControl is installed but does not run. See: systemctl status coolercontrold"
  say "CoolerControl is running. It changes no fan until you set one. Open ZenWatt's Fans tab to connect it."
}

uninstall_app() {
  local told=
  # First, while its program is still here: root helpers, rules and boot services.
  if [ -e "$ADMIN_HELPER" ]; then
    say "Hardware access and boot services (asks for your password)"
    if [ -e "${ADMIN_HELPER%admin}hw" ] && [ -e "${ADMIN_HELPER%admin}extreme" ] &&
      "$VENV/bin/python" -c "import corecycler.cli" 2>/dev/null; then
      "$VENV/bin/corecycler" access remove || die "hardware access was not removed, so nothing else was. Run this again."
      told=1 # it also says which settings stay
    else
      pkexec "$ADMIN_HELPER" uninstall || die "hardware access was not removed, so nothing else was. Run this again."
    fi
  fi
  rm -f "$LAUNCHER" "$DESKTOP" "$ICON"
  echo "Removed the app menu entry and the zenwatt command."
  echo "Your settings and $APP_DIR are still there."
  if [ -z "$told" ] && [ -f "$APP_DIR/src/corecycler/access/leftovers.py" ]; then
    python3 -I "$APP_DIR/src/corecycler/access/leftovers.py" || true
  fi
  if compgen -G "/etc/systemd/system/corecycler-*" >/dev/null; then
    echo "Some boot services are too. To list them: systemctl list-unit-files 'corecycler-*'"
  fi
  if [ -e /etc/sudoers.d/corecycler-panic ] || [ ! -x /etc/sudoers.d ]; then
    echo "If you added the panic shortcut that needs no password, remove it: sudo rm /etc/sudoers.d/corecycler-panic"
  fi
  if command -v dkms >/dev/null && dkms status ryzen_smu 2>/dev/null | grep -q .; then
    echo "So is the ryzen_smu driver. To remove it:"
    echo "  sudo dkms remove $(dkms status ryzen_smu | head -n 1 | cut -d, -f1 | tr -d ' ') --all"
    echo "  sudo rm $SMU_CONF"
  fi
  if [ -f "$CORES_CONF" ]; then
    echo "So is the core locking setting. To remove it: sudo rm $CORES_CONF && sudo systemctl daemon-reload"
  fi
  if [ -x /usr/bin/coolercontrold ]; then
    echo "So is CoolerControl. Set your fans to automatic first, then: sudo apt remove coolercontrol coolercontrold"
  fi
}

[ "$(id -u)" -ne 0 ] || die "run this as your normal user, without sudo; it asks for your password when needed"

case "${1:-all}" in
all)
  install_deps
  install_smu
  install_app
  install_cores
  # On its own, so that any step that fails there stops it but not the rest (bash ignores -e left of ||).
  bash "$APP_DIR/install.sh" fans || warn "CoolerControl was not set up. ZenWatt works without it, apart from the Fans tab."
  last_steps
  ;;
deps) install_deps ;;
smu) install_smu ;;
app) install_app ;;
cores) install_cores ;;
fans) install_fans ;;
uninstall) uninstall_app ;;
*) die "unknown step '$1' (use: deps, smu, app, cores, fans, uninstall, or nothing for everything)" ;;
esac
