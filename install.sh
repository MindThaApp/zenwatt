#!/usr/bin/env bash
# Install ZenWatt on Ubuntu, Debian and derivatives. Safe to run again: it skips what is done.
#
#   ./install.sh            everything below, in order
#   ./install.sh deps       system packages, with the stress tests ZenWatt runs
#   ./install.sh smu        ryzen_smu kernel driver (Curve Optimizer on AMD Ryzen)
#   ./install.sh app        ZenWatt itself, with its app menu entry
#   ./install.sh cores      let your login lock a stress test to one core
#   ./install.sh fans       CoolerControl, for the CPU and case fans
#   ./install.sh uninstall  remove the app menu entry and the zenwatt command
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
SMU_SRC="$DATA/zenwatt/ryzen_smu"
FANS_REPO="https://apt.coolercontrol.org"
FANS_KEY="/usr/share/keyrings/coolercontrol-archive-keyring.gpg"
FANS_LIST="/etc/apt/sources.list.d/coolercontrol.sources"
CORES_CONF="/etc/systemd/system/user@.service.d/50-zenwatt-cpuset.conf"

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
  sudo apt-get install -y python3 python3-venv git stress-ng stressapptest dmidecode \
    libegl1 libgl1 libdbus-1-3 libfontconfig1 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
    libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xkb1
}

smu_built() {
  command -v dkms >/dev/null && dkms status ryzen_smu 2>/dev/null | grep -F "$(uname -r)" | grep -q installed
}

install_smu() {
  if ! grep -q AuthenticAMD /proc/cpuinfo; then
    say "ryzen_smu skipped: this is not an AMD CPU"
    return
  fi
  say "ryzen_smu kernel driver (asks for your password)"
  if smu_built; then
    echo "Already installed for kernel $(uname -r)."
  else
    command -v apt-get >/dev/null || die "this step needs apt. See the ryzen_smu section of docs/installation.md"
    sudo apt-get install -y git dkms build-essential "linux-headers-$(uname -r)"
    if [ ! -d "$SMU_SRC/.git" ]; then
      mkdir -p "$(dirname "$SMU_SRC")"
      git clone "$SMU_REPO" "$SMU_SRC"
    fi
    git -C "$SMU_SRC" fetch --quiet origin
    git -C "$SMU_SRC" checkout --quiet --detach "$SMU_REF"
    if dkms status ryzen_smu 2>/dev/null | grep -q .; then
      # Known to DKMS from an earlier kernel: build it for this one.
      sudo dkms autoinstall -k "$(uname -r)"
    else
      sudo make -C "$SMU_SRC" dkms-install
    fi
    smu_built || die "DKMS did not install ryzen_smu for kernel $(uname -r); see the messages above"
  fi
  echo ryzen_smu | sudo tee /etc/modules-load.d/ryzen_smu.conf >/dev/null
  if ! sudo modprobe ryzen_smu; then
    warn "the driver is installed but the kernel refused to load it."
    if command -v mokutil >/dev/null && mokutil --sb-state 2>/dev/null | grep -q enabled; then
      warn "Secure Boot is on, so its signing key must be enrolled once. Run the line for your system,"
      warn "choose a one-time password, reboot and pick 'Enroll MOK':"
      warn "  Ubuntu: sudo mokutil --import /var/lib/shim-signed/mok/MOK.der"
      warn "  Debian: sudo mokutil --import /var/lib/dkms/mok.pub"
    fi
    warn "ZenWatt works without it, apart from Curve Optimizer and the Auto-Tuner."
  fi
}

install_app() {
  say "ZenWatt"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' ||
    die "ZenWatt needs Python 3.12 or newer (Ubuntu 24.04, Debian 13 or later)"
  [ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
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
  done <"$APP_DIR/assets/corecycler.desktop" >"$DESKTOP"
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
  say "Restart the PC once so the per-core tests can lock to a core."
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
    local tree=debian
    if (. /etc/os-release && [[ " ${ID:-} ${ID_LIKE:-} " == *" ubuntu "* ]]); then tree=ubuntu; fi
    sudo apt-get install -y curl ca-certificates
    curl -fsSL "$FANS_REPO/coolercontrol-archive-keyring.gpg" | sudo tee "$FANS_KEY.new" >/dev/null
    [ -s "$FANS_KEY.new" ] || die "CoolerControl's signing key could not be downloaded"
    sudo chmod 644 "$FANS_KEY.new"
    sudo mv "$FANS_KEY.new" "$FANS_KEY"
    printf '%s\n' 'Types: deb' "URIs: $FANS_REPO/$tree" 'Suites: stable' 'Components: main' \
      "Architectures: $(dpkg --print-architecture)" "Signed-By: $FANS_KEY" | sudo tee "$FANS_LIST" >/dev/null
    sudo apt-get update
    sudo apt-get install -y coolercontrol
  fi
  sudo systemctl enable --now coolercontrold
  say "CoolerControl is running. It changes no fan until you set one. Open ZenWatt's Fans tab to connect it."
}

uninstall_app() {
  rm -f "$LAUNCHER" "$DESKTOP" "$ICON"
  echo "Removed the app menu entry and the zenwatt command."
  echo "Your settings, the ryzen_smu driver and $APP_DIR are still there."
  if [ -f "$CORES_CONF" ]; then
    echo "So is the core locking setting. To remove it: sudo rm $CORES_CONF"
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
    install_fans || warn "CoolerControl was not installed. ZenWatt works without it, apart from the Fans tab."
    ;;
  deps) install_deps ;;
  smu) install_smu ;;
  app) install_app ;;
  cores) install_cores ;;
  fans) install_fans ;;
  uninstall) uninstall_app ;;
  *) die "unknown step '$1' (use: deps, smu, app, cores, fans, uninstall, or nothing for everything)" ;;
esac
