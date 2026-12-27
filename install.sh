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

# unfinished FILE TEXT: FILE is not there, or holds TEXT or only the start of it, from a run that was stopped.
# Anything else is the user's own and is never written over.
unfinished() {
  local have
  [ ! -L "$1" ] || return 1
  [ -e "$1" ] || return 0
  have="$(tr -d '\0' <"$1")" || return 1
  [[ "$2" == "$have"* ]]
}

# write_whole FILE TEXT: as root, and never half a file, whenever this is stopped.
write_whole() {
  printf '%s\n' "$2" | sudo tee "$1.new" >/dev/null
  sudo chmod 644 "$1.new"
  sudo mv "$1.new" "$1"
}

# What is wrong with a system file that stays as it is.
left_alone() {
  if [ -r "$1" ]; then echo "$1 was changed, so it was left as it is."; else echo "$1 cannot be read, so it was left as it is."; fi
}

# The package source of CoolerControl that the fans step writes.
fans_source() {
  local tree=debian
  if (. /etc/os-release && [[ " ${ID:-} ${ID_LIKE:-} " == *" ubuntu "* ]]); then tree=ubuntu; fi
  printf '%s\n' 'Types: deb' "URIs: $FANS_REPO/$tree" 'Suites: stable' 'Components: main' \
    "Architectures: $(dpkg --print-architecture)" "Signed-By: $FANS_KEY"
}

# With half a source file, left by an older version that was stopped, apt does nothing at all.
drop_half_source() {
  local text
  [ -e "$FANS_LIST" ] || return 0
  text="$(fans_source)"
  if unfinished "$FANS_LIST" "$text" && [ "$(tr -d '\0' <"$FANS_LIST")" != "$text" ]; then sudo rm -f "$FANS_LIST"; fi
}

install_deps() {
  say "System packages (asks for your password)"
  command -v apt-get >/dev/null || die "this step needs apt. Install the packages listed in docs/installation.md, then run: ./install.sh app"
  drop_half_source
  # The libxcb/libxkbcommon packages let Qt draw a normal window with minimise and close.
  sudo apt-get update
  # pkexec asks for the password when ZenWatt sets up hardware access.
  sudo apt-get install -y python3 python3-venv git pkexec stress-ng stressapptest dmidecode \
    libegl1 libgl1 libdbus-1-3 libfontconfig1 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
    libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xkb1 || {
    # Also when a package of another program is only half installed. What the next steps need decides.
    command -v git >/dev/null && python3 -c 'import ensurepip, venv' 2>/dev/null ||
      die "apt could not install the packages; see the messages above"
    warn "apt reported an error, see above. Going on, because what ZenWatt's own install needs is there."
  }
}

smu_built() {
  command -v dkms >/dev/null && dkms status ryzen_smu 2>/dev/null | grep -F "$(uname -r)" | grep -q installed
}

smu_version() {
  dkms status ryzen_smu | head -n 1 | sed 's/[,:].*//' | tr -d ' '
}

# Prints what the modules file must hold when it is not there or this script wrote it, whole or half; fails when it
# holds anything else. A line of the user, also one switched off with #, stays.
smu_conf_text() {
  local have='' note="# ZenWatt installed ryzen_smu " line=''
  [ ! -L "$SMU_CONF" ] || return 1
  if [ -e "$SMU_CONF" ]; then have="$(tr -d '\0' <"$SMU_CONF")" || return 1; fi
  if [[ "$have" =~ ^("$note"[0-9a-f]{40})($|$'\n') ]]; then
    line="${BASH_REMATCH[1]}"$'\n'
  elif [[ "$have" =~ ^"$note"[0-9a-f]*$ || "$note" == "$have"* ]]; then
    have=
  fi
  [[ "${line}ryzen_smu" == "$have"* ]] && printf '%s\n' "${line}ryzen_smu"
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
    warn "  sudo dkms remove $(smu_version) --all"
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
    drop_half_source
    sudo apt-get update || true # a new system knows no packages yet; the next line says what is missing
    # New kernel headers build every driver. One of another program that fails makes apt report an error too.
    sudo apt-get install -y git dkms build-essential "linux-headers-$(uname -r)" || true
    command -v dkms >/dev/null || die "the packages to build the driver could not be installed; see the messages above"
    if dkms status ryzen_smu 2>/dev/null | grep -q .; then
      # Known to DKMS from an earlier kernel: build it for this one.
      warn_ref_unused
      # This builds every driver; one of another program that fails must not stop this one, checked below.
      sudo dkms autoinstall -k "$(uname -r)" || true
    else
      build_smu
      if smu_conf_text >/dev/null 2>&1; then write_whole "$SMU_CONF" "# ZenWatt installed ryzen_smu $SMU_REF"$'\n'ryzen_smu; fi
    fi
    smu_built || die "DKMS did not install ryzen_smu for kernel $(uname -r); see the messages above"
  fi
  local text
  if ! grep -qsE '^[[:space:]]*ryzen_smu[[:space:]]*$' "$SMU_CONF"; then
    if text="$(smu_conf_text 2>/dev/null)"; then
      write_whole "$SMU_CONF" "$text"
    else
      warn "$(left_alone "$SMU_CONF") The driver does not load at start"
      warn "unless that file has a line with only: ryzen_smu"
    fi
  fi
  if ! sudo modprobe ryzen_smu; then
    warn "the driver is installed but the kernel refused to load it."
    if command -v mokutil >/dev/null && mokutil --sb-state 2>/dev/null | grep -q enabled; then
      ENROLL=yes
      enroll_steps >&2
    fi
    warn "ZenWatt works without it, apart from Curve Optimizer and the Auto-Tuner."
  fi
}

# The .venv runs, has pip, and belongs to the Python this system has now. An upgrade of the system breaks that.
venv_fits() {
  local now lib
  now="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  [ -f "$VENV/pyvenv.cfg" ] || return 1 # without it, this is the Python of the system
  [ "$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" = "$now" ] || return 1
  for lib in "$VENV"/lib/python3*; do
    [ "$lib" = "$VENV/lib/python$now" ] || return 1
  done
  "$VENV/bin/python" -m pip --version >/dev/null 2>&1
}

make_venv() {
  if [ -L "$VENV" ]; then
    # Emptying it would empty the folder it points to.
    die "$VENV is a link to another folder. It does not work with the Python of this system. Remove the link, then run this again"
  elif [ -f "$VENV/pyvenv.cfg" ] && [ ! -L "$VENV/pyvenv.cfg" ]; then
    echo "Making $VENV again for the Python this system has now."
    # pyvenv.cfg says whose folder this is. It stays until it is replaced, so that a run that is stopped here can go on.
    find "$VENV" -mindepth 1 -maxdepth 1 ! -name pyvenv.cfg -exec rm -rf -- {} +
    python3 -m venv "$VENV"
  elif [ ! -e "$VENV" ] || { [ -d "$VENV" ] && [ -z "$(find "$VENV" -type f -print -quit)" ]; }; then
    python3 -m venv "$VENV"
  else
    die "$VENV has files but no pyvenv.cfg of its own, so it may not be ZenWatt's. Move it away, then run this again"
  fi
}

install_app() {
  say "ZenWatt"
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' ||
    die "ZenWatt needs Python 3.12 or newer (Ubuntu 24.04, Debian 13 or later)"
  venv_fits || make_venv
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
  # Without cpuset, systemd accepts AllowedCPUs for a user's programs and then ignores it.
  local conf='# Lets ZenWatt lock a stress test to one core. Delete this file to undo.
[Service]
Delegate=cpu cpuset memory pids'
  if unfinished "$CORES_CONF" "$conf"; then
    if [ "$(tr -d '\0' 2>/dev/null <"$CORES_CONF")" != "$conf" ]; then
      say "Core locking for the per-core tests (asks for your password)"
      sudo mkdir -p "$(dirname "$CORES_CONF")"
      write_whole "$CORES_CONF" "$conf"
      sudo systemctl daemon-reload
    fi
  elif ! grep -qsE -e '^Delegate[[:space:]]*=(.*[[:space:]])?cpuset([[:space:]]|$)' \
    -e '^Delegate[[:space:]]*=[[:space:]]*([Yy]|[Yy][Ee][Ss]|[Tt]|[Tt][Rr][Uu][Ee]|[Oo][Nn]|1)[[:space:]]*$' "$CORES_CONF"; then
    warn "$(left_alone "$CORES_CONF")"
    warn "Per-core tests do not start unless it has the line: Delegate=cpu cpuset memory pids"
    return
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

# No entry in the source file is on. An empty or unreadable file says nothing.
fans_source_off() {
  [ -s "$FANS_LIST" ] && [ -r "$FANS_LIST" ] || return 1
  tr -d '\r' <"$FANS_LIST" | tr '[:upper:]' '[:lower:]' | awk '
    function entry_ends() { if (type && !off) on = 1; type = off = 0 }
    /^[ \t]*$/ { entry_ends() }
    /^types:/ { type = 1 }
    /^enabled:[ \t]*(no|false|without|off|disable|0)[ \t]*$/ { off = 1 }
    END { entry_ends(); exit on }'
}

warn_fans_source_off() {
  if fans_source_off; then
    warn "CoolerControl's package source is switched off, so it gets no updates. An upgrade of the system does that."
    warn "It was left like that. To switch it on, edit $FANS_LIST"
  fi
}

# Runs as root from start to end, so that taking things back never needs the password again, also when the
# terminal is closed. Whatever stops it takes back a source and key that brought no CoolerControl.
get_coolercontrol() {
  set -euo pipefail
  list="$1" key="$2" key_url="$3" program="$4" text="$5" mine='' fetch='' theirs='' finished=''
  key_named() { grep -RqsF -- "$key" "${list%/*}" "${list%.d/*}"; }
  take_back() {
    trap '' INT TERM HUP
    rm -f "$key.new" "$list.new"
    [ -z "$finished" ] && [ ! -x "$program" ] || return 0
    [ -z "$mine" ] || rm -f "$list"
    [ -z "$fetch" ] || [ -n "$theirs" ] || key_named || rm -f "$key"
  }
  if unfinished "$list" "$text"; then
    mine=yes
    if [ -e "$key" ] && [ ! -e "$list" ]; then theirs=yes; fi # nothing says that a stopped run left this key
    rm -f "$list" # from a run that was stopped; written again below
    # A key that no source names is fetched again, for it may be old. One that another source names stays as it is.
    if [ ! -e "$key" ] || ! key_named; then fetch=yes; fi
  elif [ ! -e "$key" ] && key_named; then
    fetch=yes
  fi
  trap take_back EXIT
  trap 'exit 130' INT TERM HUP
  apt-get update || true
  apt-get install -y curl ca-certificates || true # without curl, the download below says so
  if [ -n "$fetch" ]; then
    if ! curl -fsSL "$key_url" >"$key.new" || [ ! -s "$key.new" ]; then
      echo "error: CoolerControl's signing key could not be downloaded" >&2
      exit 1
    fi
    chmod 644 "$key.new"
    mv "$key.new" "$key"
  fi
  if [ -n "$mine" ]; then
    printf '%s\n' "$text" >"$list.new"
    chmod 644 "$list.new"
    mv "$list.new" "$list"
  else
    echo "Using the package source that is already in $list"
  fi
  # apt reports an error too when a package of another program is only half installed.
  if ! { apt-get update && apt-get install -y coolercontrol; } && [ ! -x "$program" ]; then
    echo "error: CoolerControl could not be installed; see the messages above" >&2
    exit 1
  fi
  finished=yes
}

install_fans() {
  if [ -x /usr/bin/coolercontrold ]; then
    warn_fans_source_off
    if systemctl is-active --quiet coolercontrold; then
      say "CoolerControl is already installed and running."
      return
    fi
  else
    say "CoolerControl for the CPU and case fans (asks for your password)"
    command -v apt-get >/dev/null || die "this step needs apt. See https://docs.coolercontrol.org/installation/"
    if ! unfinished "$FANS_LIST" "$(fans_source)"; then warn_fans_source_off; fi
    sudo bash -c "$(declare -f unfinished get_coolercontrol); get_coolercontrol \"\$@\"" get_coolercontrol \
      "$FANS_LIST" "$FANS_KEY" "$FANS_REPO/coolercontrol-archive-keyring.gpg" /usr/bin/coolercontrold "$(fans_source)"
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
    echo "  sudo dkms remove $(smu_version) --all"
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
