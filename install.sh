#!/usr/bin/env bash
# Install ZenWatt on Ubuntu, Debian and derivatives. Safe to run again: it skips what is done.
#
#   ./install.sh            everything below, in order; asks before it adds CoolerControl, LACT or ZenSMU
#   ./install.sh --all      everything below without asking (deps, mprime, smu, app, cores, fans, fan-driver, card, zensmu)
#   ./install.sh deps       system packages, with the stress tests ZenWatt runs
#   ./install.sh mprime     Prime95 for Linux (mprime), the most sensitive stress test, from mersenne.org
#   ./install.sh smu        ryzen_smu kernel driver (Curve Optimizer on AMD Ryzen)
#   ./install.sh app        ZenWatt itself, with its app menu entry
#   ./install.sh cores      let your login lock a stress test to one core
#   ./install.sh fans       CoolerControl's service + motherboard fan driver + auto-token
#   ./install.sh fans-app   CoolerControl's own desktop app, with its app menu entry (ZenWatt does not need it)
#   ./install.sh fan-driver motherboard fan sensor driver (it87 on Gigabyte, nct6775/nct6683 on ASUS/MSI/ASRock)
#   ./install.sh card       LACT, for the graphics card, without an app menu entry (asks first; "card yes" does not)
#   ./install.sh zensmu     ZenSMU + iGPU load tool (asks first; "zensmu yes" does not)
#   ./install.sh uninstall  remove ZenWatt's hardware access, boot services, app menu entry and command
set -euo pipefail

APP_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
# As root, for a page of ZenWatt, this is a copy in a folder of root's own, and the page names the real one. That name
# is only for what is said: root runs and reads nothing from there.
SHOWN_DIR="$APP_DIR"
[ "${2:-}" != --as-root ] || SHOWN_DIR="${3:-$APP_DIR}"
VENV="$APP_DIR/.venv"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
LAUNCHER="$HOME/.local/bin/zenwatt"
# The file name is the app id the window reports (setDesktopFileName in main.py).
DESKTOP="$DATA/applications/corecycler.desktop"
ICON="$DATA/icons/hicolor/scalable/apps/corecycler.svg"
SMU_REPO="https://github.com/amkillam/ryzen_smu.git"
SMU_REF="${RYZEN_SMU_REF:-d2983668300dd2a598e5a7dc40e71ce0678cc270}"
IT87_REPO="https://github.com/frankcrawford/it87.git"
IT87_REF="${IT87_REF:-2668ce9cc3f63b970e2348628d037afc0e46e269}"
IT87_CONF="/etc/modules-load.d/it87.conf"
IT87_MODPROBE="/etc/modprobe.d/it87.conf"
MPRIME_PAGE="https://www.mersenne.org/download/"
MPRIME_URL="https://download.mersenne.ca/gimps/v30/30.19/p95v3019b20.linux64.tar.gz"
MPRIME_SHA="4ce2377e03deb4cf189523136e26401ba08f67857a128e420dd030d00cdca601"
MPRIME_DIR="/opt/zenwatt-mprime"
MPRIME_LINK="/usr/local/bin/mprime"
FANS_MOD_CONF="/etc/modules-load.d/zenwatt-fans.conf"
FANS_REPO="https://apt.coolercontrol.org"
FANS_KEY="/usr/share/keyrings/coolercontrol-archive-keyring.gpg"
FANS_LIST="/etc/apt/sources.list.d/coolercontrol.sources"
CARD_VERSION="0.10.2"
CARD_PAGE="https://github.com/ilya-zlobintsev/LACT"
CARD_SAVED="/etc/lact/config.yaml"
ZENSMU_VERSION="0.13.18"
ZENSMU_PAGE="https://github.com/brauliobo/zensmu"
ZENSMU_DEB_SHA256="e6b94a70c6536c71d3d444c79303e84f9eb150a1f98080e951e10a452e7ff91d"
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

# asroot COMMAND...: for a command whose failure is dealt with. Ctrl+C (130) is no failure: it stops this script.
asroot() {
  local rc=0
  if [ "$(id -u)" -eq 0 ]; then
    "$@" || rc=$?
  else
    sudo "$@" || rc=$?
  fi
  [ "$rc" -ne 130 ] || exit 130
  return "$rc"
}

run_root() {
  if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi
}

# optional_step TEXT STEP...: run a step on its own, so that whatever fails there stops it but not the rest (bash
# ignores -e left of ||). TEXT is the warning then.
optional_step() {
  local rc=0 text="$1"
  shift
  bash "$APP_DIR/install.sh" "$@" || rc=$?
  if [ "$rc" -eq 130 ]; then
    last_steps # of what was finished before Ctrl+C
    exit 130
  fi
  [ "$rc" -eq 0 ] || warn "$text"
}

# menu_entry hide|show NAME, menu_entry show-all: the app menu of this user, see companion.py. Never as root: that
# would be root's own menu.
menu_entry() {
  local src
  for src in "$APP_DIR/src" "$APP_DIR"; do # a checkout, the .deb package
    [ -f "$src/corecycler/power/companion.py" ] || continue
    PYTHONPATH="$src" python3 -B -P -m corecycler.power.companion "$@"
    return
  done
  echo "the app menu was not changed: companion.py is not there" >&2
  return 1
}

masked() { [ "$(systemctl is-enabled "$1" 2>/dev/null)" = masked ]; }

start_it_yourself() {
  local first=
  if masked "$1"; then first="sudo systemctl unmask $1 && "; fi
  echo "Its service is not running. To start it: ${first}sudo systemctl enable --now $1"
}

# ask QUESTION: true only after a typed yes. Without a keyboard nobody can answer, so that is a no.
ask() {
  local answer=
  [ -t 0 ] || return 1
  read -r -p "$1 [y/N] " answer || { echo >&2 && return 1; }
  [[ "${answer,,}" == y || "${answer,,}" == yes ]]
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
  printf '%s\n' "$2" | run_root tee "$1.new" >/dev/null
  run_root chmod 644 "$1.new"
  run_root mv "$1.new" "$1"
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
  if unfinished "$FANS_LIST" "$text" && [ "$(tr -d '\0' <"$FANS_LIST")" != "$text" ]; then run_root rm -f "$FANS_LIST"; fi
}

install_deps() {
  say "System packages (asks for your password)"
  command -v apt-get >/dev/null || die "this step needs apt. Install the packages listed in docs/installation.md, then run: ./install.sh app"
  drop_half_source
  # The libxcb/libxkbcommon packages let Qt draw a normal window with minimise and close.
  sudo apt-get update
  # pkexec asks for the password when ZenWatt sets up hardware access.
  asroot apt-get install -y python3 python3-venv git pkexec stress-ng stressapptest dmidecode \
    libegl1 libgl1 libdbus-1-3 libfontconfig1 libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 \
    libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 libxcb-xkb1 || {
    # Also when a package of another program is only half installed. What the next steps need decides.
    command -v git >/dev/null && python3 -c 'import ensurepip, venv' 2>/dev/null ||
      die "apt could not install the packages; see the messages above"
    warn "apt reported an error, see above. Going on, because what ZenWatt's own install needs is there."
  }
}

# Not in apt, and not ours to ship: fetched from its own makers, into a folder only root can change.
install_mprime() (
  if command -v mprime >/dev/null; then
    say "Prime95 (mprime) is already installed. It is left as it is."
    return
  fi
  if [ "$(dpkg --print-architecture 2>/dev/null)" != amd64 ]; then
    say "Prime95 (mprime) is set up on 64-bit PCs only. Its page: $MPRIME_PAGE"
    return
  fi
  [ ! -e "$MPRIME_LINK" ] && [ ! -L "$MPRIME_LINK" ] || [ "$(readlink "$MPRIME_LINK")" = "$MPRIME_DIR/mprime" ] ||
    die "$MPRIME_LINK is already there and is not mprime, so it was left as it is"
  say "Prime95 (mprime), free under the GIMPS licence: $MPRIME_PAGE"
  command -v curl >/dev/null || asroot apt-get install -y curl ca-certificates || true
  dir="$(sudo mktemp -d /tmp/zenwatt-mprime.XXXXXXXXXX)"
  [[ "$dir" == /tmp/zenwatt-mprime.* ]] || die "could not make a download folder"
  trap 'sudo rm -rf -- "$dir"' EXIT
  asroot curl -fsSL -o "$dir/mprime.tar.gz" "$MPRIME_URL" || die "Prime95 could not be downloaded"
  echo "$MPRIME_SHA  $dir/mprime.tar.gz" | sudo sha256sum --check --status ||
    die "the Prime95 download is not the expected file, so it was not installed"
  run_root mkdir -p "$MPRIME_DIR"
  run_root tar -xzf "$dir/mprime.tar.gz" -C "$MPRIME_DIR" --no-same-owner
  run_root ln -sfn "$MPRIME_DIR/mprime" "$MPRIME_LINK"
)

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
    asroot apt-get update || true # a new system knows no packages yet; the next line says what is missing
    # New kernel headers build every driver. One of another program that fails makes apt report an error too.
    asroot apt-get install -y git dkms build-essential "linux-headers-$(uname -r)" || true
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
# terminal is closed. Whatever stops it takes back a source and key that brought no PROGRAM, which PACKAGE holds.
get_coolercontrol() {
  set -euo pipefail
  list="$1" key="$2" key_url="$3" program="$4" text="$5" package="$6" mine='' fetch='' theirs='' finished=''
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
  if ! { apt-get update && apt-get install -y "$package"; } && [ ! -x "$program" ]; then
    echo "error: CoolerControl could not be installed; see the messages above" >&2
    exit 1
  fi
  finished=yes
}

# add_coolercontrol PACKAGE PROGRAM
add_coolercontrol() {
  run_root bash -c "$(declare -f unfinished get_coolercontrol); get_coolercontrol \"\$@\"" get_coolercontrol \
    "$FANS_LIST" "$FANS_KEY" "$FANS_REPO/coolercontrol-archive-keyring.gpg" "$2" "$(fans_source)" "$1"
}

board_fans_present() {
  local h name
  for h in /sys/class/hwmon/hwmon*; do
    [ -r "$h/name" ] || continue
    name="$(tr '[:upper:]' '[:lower:]' <"$h/name" 2>/dev/null || true)"
    case "$name" in "" | amdgpu | nouveau | i915 | xe | nvidia) continue ;; esac
    if compgen -G "$h/fan*_input" >/dev/null || compgen -G "$h/pwm*" >/dev/null; then
      return 0
    fi
  done
  return 1
}

detect_fan_driver() {
  local vendor name
  vendor="$(tr '[:upper:]' '[:lower:]' </sys/class/dmi/id/board_vendor 2>/dev/null || true)"
  name="$(tr '[:lower:]' '[:upper:]' </sys/class/dmi/id/board_name 2>/dev/null || true)"
  if [[ "$vendor" == *gigabyte* ]]; then
    echo "it87 dkms"
  elif [[ "$vendor" == *micro-star* || "$vendor" == *msi* ]]; then
    if [[ "$name" =~ (B550|B650|B850|X570|X670|X870|A520|A620) ]]; then
      echo "nct6683 intree"
    else
      echo "nct6775 intree"
    fi
  elif [[ "$vendor" == *asus* || "$vendor" == *asrock* ]]; then
    echo "nct6775 intree"
  else
    return 1
  fi
}

build_it87() (
  [[ "$IT87_REF" =~ ^[0-9a-f]{40}$ ]] || die "IT87_REF must be a full commit id (40 characters)"
  tmp="$(run_root mktemp -d /tmp/zenwatt-it87.XXXXXXXXXX)"
  [[ "$tmp" == /tmp/zenwatt-it87.* ]] || die "could not make a build folder"
  trap 'run_root rm -rf -- "$tmp"' EXIT
  src="$tmp/it87"
  run_root mkdir -p "$src"
  run_root git init --quiet "$src"
  run_root git -C "$src" fetch --quiet --depth 1 "$IT87_REPO" "$IT87_REF"
  run_root git -C "$src" checkout --quiet --detach FETCH_HEAD
  [ "$(run_root git -C "$src" rev-parse HEAD)" = "$IT87_REF" ] || die "the it87 download is not the expected version"
  run_root bash -c 'cd "$1" && ./dkms-install.sh' _ "$src"
)

install_fan_driver() {
  if board_fans_present; then
    say "Motherboard fan sensors are already present."
    return
  fi
  local spec drv kind
  if ! spec="$(detect_fan_driver)"; then
    say "No known motherboard fan driver matched this board; skipping."
    return
  fi
  read -r drv kind <<<"$spec"
  say "Motherboard fan sensor driver: $drv (asks for your password)"
  if [ "$kind" = dkms ]; then
    if ! { command -v dkms >/dev/null && dkms status it87 2>/dev/null | grep -F "$(uname -r)" | grep -q installed; }; then
      command -v apt-get >/dev/null || die "this step needs apt to build it87"
      asroot apt-get update || true
      asroot apt-get install -y git dkms build-essential "linux-headers-$(uname -r)" || true
      command -v dkms >/dev/null || die "the packages to build it87 could not be installed"
      if dkms status it87 2>/dev/null | grep -q .; then
        run_root dkms autoinstall -k "$(uname -r)" || true
      else
        build_it87
      fi
    fi
    write_whole "$IT87_CONF" "# ZenWatt installed it87"$'\n'it87
    if ! run_root modprobe it87 2>/dev/null; then
      write_whole "$IT87_MODPROBE" "# Allow it87 to share the Super I/O port with ACPI"$'\n'"options it87 ignore_resource_conflict=1"
      run_root modprobe it87 || die "it87 is installed but could not be loaded (check dmesg | grep it87)"
    fi
  else
    write_whole "$FANS_MOD_CONF" "# ZenWatt motherboard fan sensor driver"$'\n'"$drv"
    run_root modprobe "$drv" || die "could not load kernel module $drv"
  fi
  if systemctl is-active --quiet coolercontrold 2>/dev/null; then
    run_root systemctl restart coolercontrold || true
  fi
  say "Loaded $drv motherboard fan driver."
}

auto_connect_fans() {
  [ "$(id -u)" -ne 0 ] || return 0
  local cfg="${XDG_CONFIG_HOME:-$HOME/.config}/corecycler"
  local tokfile="$cfg/coolercontrol-token"
  [ ! -s "$tokfile" ] || return 0
  command -v python3 >/dev/null || return 0
  python3 - "$tokfile" <<'PY' 2>/dev/null || true
import base64, http.client, json, os, sys, time
from pathlib import Path

tokfile = Path(sys.argv[1])
creds = base64.b64encode(b"CCAdmin:coolAdmin").decode("ascii")
for _ in range(10):
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 11987, timeout=3)
        conn.request("POST", "/login", headers={"Authorization": f"Basic {creds}", "Accept": "application/json"})
        reply = conn.getresponse()
        reply.read()
        cookies = "; ".join(c.split(";", 1)[0].strip() for c in reply.headers.get_all("Set-Cookie", []) if c.strip())
        conn.close()
        if reply.status != 200 or not cookies:
            sys.exit(0)
        conn = http.client.HTTPConnection("127.0.0.1", 11987, timeout=3)
        body = json.dumps({"label": "ZenWatt", "write_access": True, "expires_at": None})
        conn.request("POST", "/tokens", body=body, headers={"Cookie": cookies, "Content-Type": "application/json", "Accept": "application/json"})
        reply = conn.getresponse()
        raw = reply.read()
        conn.close()
        if reply.status != 200:
            sys.exit(0)
        token = json.loads(raw).get("token", "")
        if not token:
            sys.exit(0)
        tokfile.parent.mkdir(parents=True, exist_ok=True)
        tmp = tokfile.with_suffix(".new")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(token + "\n")
        tmp.replace(tokfile)
        print("Created and saved a ZenWatt access token in CoolerControl automatically.")
        sys.exit(0)
    except OSError:
        time.sleep(0.5)
PY
}

install_fans() {
  local new=
  if [ -x /usr/bin/coolercontrold ]; then
    warn_fans_source_off
    if systemctl is-active --quiet coolercontrold; then
      say "CoolerControl is already installed and running."
      board_fans_present || install_fan_driver || warn "Motherboard fan driver could not be set up automatically."
      auto_connect_fans
      return
    fi
  else
    say "CoolerControl for the CPU and case fans (asks for your password)"
    command -v apt-get >/dev/null || die "this step needs apt. See https://docs.coolercontrol.org/installation/"
    if ! unfinished "$FANS_LIST" "$(fans_source)"; then warn_fans_source_off; fi
    # Only the service. Its own window and app menu entry are the package coolercontrol, see install_fans_app.
    add_coolercontrol coolercontrold /usr/bin/coolercontrold
    new=yes
  fi
  sudo systemctl enable --now coolercontrold
  systemctl is-active --quiet coolercontrold || die "CoolerControl is installed but does not run. See: systemctl status coolercontrold"
  board_fans_present || install_fan_driver || warn "Motherboard fan driver could not be set up automatically."
  auto_connect_fans
  if [ -z "$new" ]; then
    say "CoolerControl is running, with any fan settings saved in it. ZenWatt's Fans tab connects to it."
    return
  fi
  say "CoolerControl is running. It changes no fan until you set one. Open ZenWatt's Fans tab to connect it."
}

apt_offers() { LC_ALL=C apt-cache policy "$1" 2>/dev/null | grep -q '^ *Candidate: [^(]'; }

# The source that the fans step wrote is there, whole and with its key.
fans_source_whole() {
  [ -e "$FANS_KEY" ] && [ -r "$FANS_LIST" ] && [ "$(tr -d '\0' <"$FANS_LIST")" = "$(fans_source)" ]
}

# Also run by the Fans tab, as root.
install_fans_app() {
  [ -x /usr/bin/coolercontrold ] || die "CoolerControl's service is not installed yet. First run: $SHOWN_DIR/install.sh fans"
  if [ -x /usr/bin/coolercontrol ]; then
    say "CoolerControl's desktop app is already installed."
    return
  fi
  say "CoolerControl's desktop app (asks for your password)"
  command -v apt-get >/dev/null || die "this step needs apt. See https://docs.coolercontrol.org/installation/"
  [ "$(id -u)" -ne 0 ] || export DEBIAN_FRONTEND=noninteractive # no terminal to ask in
  drop_half_source
  asroot apt-get update || true
  if apt_offers coolercontrol || fans_source_whole; then
    # apt reports an error too when a package of another program is only half installed.
    asroot apt-get install -y coolercontrol || [ -x /usr/bin/coolercontrol ] ||
      die "CoolerControl's desktop app could not be installed; see the messages above"
  elif fans_source_off; then
    die "CoolerControl's package source is switched off. To switch it on, edit $FANS_LIST"
  else
    add_coolercontrol coolercontrol /usr/bin/coolercontrol
  fi
  [ "$(id -u)" -eq 0 ] || menu_entry show coolercontrol || true # the Fans tab does this itself
  say "CoolerControl's desktop app is installed. ZenWatt's Fans tab opens it and can hide its app menu entry."
}

# Also a LACT in a folder of its own, known by its service.
lact_there() {
  [ -x /usr/bin/lact ] || [ -x /usr/local/bin/lact ] || [ -f /etc/systemd/system/lactd.service ] ||
    { [ -e /run/lactd.sock ] && systemctl is-active --quiet lactd; }
}

# LACT leaves its settings behind when it is removed, and sets them again as soon as it runs.
# In a folder that is closed to you they cannot be seen, so they may be there.
card_saved() {
  local folder="${CARD_SAVED%/*}"
  [ -e "$CARD_SAVED" ] || { [ -d "$folder" ] && [ ! -x "$folder" ]; }
}

tell_card_saved() {
  if card_saved; then echo "Any settings an earlier LACT saved in $CARD_SAVED are used again." >&2; fi
}

ask_card() {
  tell_card_saved
  ask "Set up LACT for the graphics card?"
}

# The package of LACT made for this system and its checksum. They are tied to one version of one system.
card_package() {
  local system
  [ "$(dpkg --print-architecture 2>/dev/null)" = amd64 ] || return 1
  system="$(. /etc/os-release && echo "${ID:-} ${VERSION_ID:-}")" || return 1
  case "$system" in
  "ubuntu 24.04") echo "ubuntu-2404 ee198a2582b851a746ce872200616dd9467f1b21d15986b86ec9a62f22d02b9d" ;;
  "ubuntu 26.04") echo "ubuntu-2604 7a71355c90f19050cb994996e9d771c7d82b2a0345eef1bac3c0524871a7f7e3" ;;
  "debian 13") echo "debian-13 899efdf0d0259119cc1f39e99c8427facd8888f8a99af57a1fd600b0d1e2c5a0" ;;
  *) return 1 ;;
  esac
}

# Like the driver: in a folder only root can change, so that what was checked is what gets installed.
get_lact() (
  file="lact-$CARD_VERSION-0.amd64.$1.deb"
  dir="$(run_root mktemp -d /tmp/zenwatt-lact.XXXXXXXXXX)"
  [[ "$dir" == /tmp/zenwatt-lact.* ]] || die "could not make a download folder"
  trap 'run_root rm -rf -- "$dir"' EXIT
  asroot curl -fsSL -o "$dir/$file" "$CARD_PAGE/releases/download/v$CARD_VERSION/$file" ||
    die "LACT could not be downloaded"
  echo "$2  $dir/$file" | run_root sha256sum --check --status ||
    die "the LACT download is not the expected file, so it was not installed"
  run_root chmod 755 "$dir" # apt reads it as a user of its own
  run_root chmod 644 "$dir/$file"
  # apt reports an error too when a package of another program is only half installed.
  asroot apt-get install -y "$dir/$file" ||
    [ "$(dpkg-query -W -f='${Status}' lact 2>/dev/null)" = "install ok installed" ] ||
    die "LACT could not be installed; see the messages above"
)

# deb_older PACKAGE VERSION: the package is installed, and older than VERSION.
deb_older() {
  local have
  have="$(dpkg-query -W -f='${Status}|${Version}' "$1" 2>/dev/null)" || return 1
  [[ "$have" == "install ok installed|"* ]] && dpkg --compare-versions "${have#*|}" lt "$2"
}

# The two update steps are run by ZenWatt's Updates window, as root. They only replace an older package by the version
# above; a LACT or ZenSMU that is not there, is newer, or came another way stays as it is.
update_card() {
  local package on=
  if ! deb_older lact "$CARD_VERSION"; then
    say "LACT has no older package to update. It is left as it is."
    return
  fi
  package="$(card_package)" || die "LACT $CARD_VERSION has no package for this system"
  [ "$(id -u)" -ne 0 ] || export DEBIAN_FRONTEND=noninteractive # no terminal to ask in
  if systemctl is-active --quiet lactd; then on=yes; fi
  asroot apt-get update || true
  command -v curl >/dev/null || asroot apt-get install -y curl ca-certificates || true
  # shellcheck disable=SC2086 # the name and the checksum
  get_lact $package
  ! deb_older lact "$CARD_VERSION" || die "apt did not replace the older LACT; see the messages above"
  if [ -n "$on" ]; then
    run_root systemctl restart lactd
    systemctl is-active --quiet lactd || die "LACT was updated but does not run. See: systemctl status lactd"
  fi
  say "LACT $CARD_VERSION is installed."
}

update_zensmu() {
  if ! deb_older zensmu "$ZENSMU_VERSION"; then
    say "ZenSMU has no older package to update. It is left as it is."
    return
  fi
  [ "$(id -u)" -ne 0 ] || export DEBIAN_FRONTEND=noninteractive
  asroot apt-get update || true
  command -v curl >/dev/null || asroot apt-get install -y curl ca-certificates || true
  get_zensmu
  ! deb_older zensmu "$ZENSMU_VERSION" || die "apt did not replace the older ZenSMU; see the messages above"
  say "ZenSMU $ZENSMU_VERSION is installed."
}

# install_card [yes]: with "yes" the question was answered already.
install_card() {
  local package saved=
  local answered="${1:-}"
  [ "$answered" != --as-root ] || answered=yes # run by the Graphics card tab: the password was the yes
  case "$answered" in "" | yes) ;; *) die "unknown word '$1' (use: card, or card yes)" ;; esac
  if lact_there; then
    say "LACT is already installed. It is left as it is."
    systemctl is-active --quiet lactd || start_it_yourself lactd
    return
  fi
  if ! package="$(card_package)"; then
    say "LACT, for the graphics card, has no package for this system that ZenWatt was tested with."
    echo "Its own page says how to install it: $CARD_PAGE"
    return
  fi
  if [ "$answered" != yes ] && ! ask_card; then
    say "LACT, for the graphics card, skipped. To set it up later: $APP_DIR/install.sh card"
    return
  fi
  say "LACT for the graphics card (asks for your password)"
  [ "$answered" != yes ] || tell_card_saved
  [ "$(id -u)" -ne 0 ] || export DEBIAN_FRONTEND=noninteractive # no terminal to ask in
  drop_half_source
  if card_saved; then saved=yes; fi
  asroot apt-get update || true
  asroot apt-get install -y curl ca-certificates || true # without curl, the download below says so
  # shellcheck disable=SC2086 # the name and the checksum
  get_lact $package
  # The app menu entry is the user's own, so not as root: the Graphics card tab hides it itself.
  if [ "$(id -u)" -ne 0 ] && menu_entry hide lact; then
    echo "LACT got no icon in your app menu: ZenWatt's Graphics card tab opens it, and can add the icon."
  fi
  run_root systemctl enable --now lactd
  systemctl is-active --quiet lactd || die "LACT is installed but does not run. See: systemctl status lactd"
  if [ -n "$saved" ]; then
    say "LACT is running with any settings saved in $CARD_SAVED. See ZenWatt's Graphics card tab."
  else
    say "LACT is running. It changes nothing on the card until you do, on ZenWatt's Graphics card tab."
  fi
  echo "It gets no updates with the system. New versions: $CARD_PAGE/releases"
}

zensmu_there() {
  [ -f /usr/bin/zensmu ] && [ ! -L /usr/bin/zensmu ] || { [ -f /usr/local/bin/zensmu ] && [ ! -L /usr/local/bin/zensmu ]; }
}

igpu_load_package() {
  local system
  system="$(. /etc/os-release && echo "${ID:-} ${VERSION_ID:-}")" || return 1
  case "$system" in
  "ubuntu 24.04") echo "glmark2-x11" ;;
  *) echo "vkmark" ;;
  esac
}

get_zensmu() (
  file="zensmu_${ZENSMU_VERSION}_amd64.deb"
  dir="$(run_root mktemp -d /tmp/zenwatt-zensmu.XXXXXXXXXX)"
  [[ "$dir" == /tmp/zenwatt-zensmu.* ]] || die "could not make a download folder"
  trap 'run_root rm -rf -- "$dir"' EXIT
  asroot curl -fsSL -o "$dir/$file" "$ZENSMU_PAGE/releases/download/v$ZENSMU_VERSION/$file" ||
    die "ZenSMU could not be downloaded"
  echo "$ZENSMU_DEB_SHA256  $dir/$file" | run_root sha256sum --check --status ||
    die "the ZenSMU download is not the expected file, so it was not installed"
  run_root chmod 755 "$dir"
  run_root chmod 644 "$dir/$file"
  asroot apt-get install -y "$dir/$file" ||
    [ "$(dpkg-query -W -f='${Status}' zensmu 2>/dev/null)" = "install ok installed" ] ||
    die "ZenSMU could not be installed; see the messages above"
)

# install_zensmu [yes]: with "yes" the question was answered already.
install_zensmu() {
  local load_pkg
  case "${1:-}" in "" | yes) ;; *) die "unknown word '$1' (use: zensmu, or zensmu yes)" ;; esac
  if [ "$(dpkg --print-architecture 2>/dev/null)" != amd64 ]; then
    say "ZenSMU has no prebuilt package for this architecture. See: $ZENSMU_PAGE"
    return
  fi
  if zensmu_there; then
    say "ZenSMU is already installed."
  else
    if [ "${1:-}" != yes ] && ! ask "Set up ZenSMU for Power & Clocks and iGPU Tuning?"; then
      say "ZenSMU skipped. To set it up later: $APP_DIR/install.sh zensmu"
      return
    fi
    say "ZenSMU for Power & Clocks and iGPU Tuning (asks for your password)"
    drop_half_source
    asroot apt-get update || true
    asroot apt-get install -y curl ca-certificates || true
    get_zensmu
    say "ZenSMU $ZENSMU_VERSION is installed."
  fi
  load_pkg="$(igpu_load_package || true)"
  if [ -n "$load_pkg" ] && ! command -v "${load_pkg%%-*}" >/dev/null 2>&1; then
    asroot apt-get install -y "$load_pkg" || warn "could not install $load_pkg (optional for iGPU Tuning load)"
  fi
}

# What it prints on stdout is also the message at the end of an uninstall inside ZenWatt: that it is done comes
# first, and what can be removed as well is clearly a choice. Progress goes to stderr.
uninstall_app() {
  local gone="the app menu entry and the zenwatt command" packages=coolercontrold menu='' src left stays=() extra=()
  # First, while its program is still here: root helpers, rules and boot services.
  if [ -e "$ADMIN_HELPER" ]; then
    say "Removing hardware access and boot services (asks for your password)" >&2
    if [ -e "${ADMIN_HELPER%admin}hw" ] && [ -e "${ADMIN_HELPER%admin}extreme" ] &&
      "$VENV/bin/python" -c "import corecycler.cli" 2>/dev/null; then
      # What it says stays is said below, once.
      "$VENV/bin/corecycler" access remove >/dev/null ||
        die "hardware access was not removed, so nothing else was. Run this again."
    else
      pkexec "$ADMIN_HELPER" uninstall >&2 || die "hardware access was not removed, so nothing else was. Run this again."
    fi
    gone="hardware access, its boot services, $gone"
  fi
  menu=$(menu_entry show-all) || warn "a LACT or CoolerControl that ZenWatt hid may still be missing from your app menu"
  rm -f "$LAUNCHER" "$DESKTOP" "$ICON"

  stays+=("Your ZenWatt settings and the folder $APP_DIR.")
  for src in "$APP_DIR/src" "$APP_DIR"; do # a checkout, the .deb package
    [ -f "$src/corecycler/access/leftovers.py" ] || continue
    while IFS= read -r left; do stays+=("$left"); done < <(python3 -I "$src/corecycler/access/leftovers.py" || true)
    break
  done
  if compgen -G "/etc/systemd/system/corecycler-*" >/dev/null; then
    stays+=("Some of ZenWatt's boot services. To list them: systemctl list-unit-files 'corecycler-*'")
  fi
  if command -v dkms >/dev/null && dkms status ryzen_smu 2>/dev/null | grep -q .; then
    stays+=("The ryzen_smu driver.")
    extra+=("The ryzen_smu driver:" "    sudo dkms remove $(smu_version) --all" "    sudo rm $SMU_CONF")
  fi
  if [ -d "$MPRIME_DIR" ]; then
    stays+=("Prime95 (mprime).")
    extra+=("Prime95:" "    sudo rm -r $MPRIME_DIR $MPRIME_LINK")
  fi
  if [ -f "$CORES_CONF" ]; then
    stays+=("The core locking setting.")
    extra+=("The core locking setting:" "    sudo rm $CORES_CONF && sudo systemctl daemon-reload")
  fi
  if [ -x /usr/bin/coolercontrold ]; then
    # apt stops at a name it does not know, so the desktop app is named only when it is there.
    if [ -x /usr/bin/coolercontrol ]; then packages="coolercontrol coolercontrold"; fi
    stays+=("CoolerControl, with the fan settings saved in it.")
    extra+=("CoolerControl (before removing CoolerControl, set your fans to automatic in it):"
      "    sudo apt remove $packages")
  fi
  if [ -x /usr/bin/lact ]; then
    stays+=("LACT, with the graphics card settings saved in it.")
    extra+=("LACT (before removing LACT, set the graphics card to its defaults in it):" "    sudo apt remove lact")
  elif lact_there; then
    stays+=("LACT, with the graphics card settings saved in it.")
    extra+=("LACT (before removing LACT, set the graphics card to its defaults in it):"
      "    remove it the way it was installed")
  fi
  if [ -e /etc/sudoers.d/corecycler-panic ] || [ ! -x /etc/sudoers.d ]; then
    extra+=("The panic shortcut that needs no password, if you added it:" "    sudo rm /etc/sudoers.d/corecycler-panic")
  fi

  echo "ZenWatt is uninstalled. You do not need to do anything else."
  echo
  echo "Removed: $gone."
  if [ -n "$menu" ]; then echo "$menu"; fi
  echo
  echo "What stays on this PC:"
  printf -- '- %s\n' "${stays[@]}"
  if [ ${#extra[@]} -gt 0 ]; then
    echo
    echo "Optional, only if you want to remove these too:"
    for left in "${extra[@]}"; do
      case "$left" in "    "*) echo "$left" ;; *) echo "- $left" ;; esac
    done
  fi
}

case "${1:-} ${2:-}" in
"fan-driver --as-root" | "fans-app --as-root") ;; # run by the Fans tab, which asked for the password
"card --as-root") ;;                               # run by the Graphics card tab, the same way
"card-update --as-root" | "zensmu-update --as-root") ;; # run by the Updates window, the same way
"card-check ") ;;                                  # changes nothing
*) [ "$(id -u)" -ne 0 ] || die "run this as your normal user, without sudo; it asks for your password when needed" ;;
esac

case "${1:-all}" in
all | --all)
  auto_yes=
  if [ "${1:-}" = --all ] || [ "${2:-}" = --yes ]; then auto_yes=yes; fi
  # Asked before the long work, so that nobody has to wait for the questions.
  fans=yes card=yes zensmu=yes
  if [ -z "$auto_yes" ]; then
    if [ ! -x /usr/bin/coolercontrold ]; then
      ask "Set up CoolerControl for the fans?" || fans=
    elif ! systemctl is-active --quiet coolercontrold; then
      # Stopped by its owner, perhaps, or an install that was cut off. A masked one was stopped on purpose.
      fans=stopped
      if ! masked coolercontrold; then
        echo "CoolerControl is installed but not running. Any fan settings saved in it are used when it starts." >&2
        if ask "Start it now and at every boot?"; then fans=yes; fi
      fi
    fi
    if ! lact_there && card_package >/dev/null; then ask_card || card=; fi
    if ! zensmu_there && [ "$(dpkg --print-architecture 2>/dev/null)" = amd64 ]; then
      ask "Set up ZenSMU for Power & Clocks and iGPU Tuning?" || zensmu=
    fi
  fi
  install_deps
  optional_step "Prime95 (mprime) was not set up. ZenWatt works without it, with stress-ng or stressapptest." mprime
  install_smu
  install_app
  install_cores
  if [ "$fans" = stopped ]; then
    warn_fans_source_off
    say "CoolerControl is already installed. It is left as it is."
    start_it_yourself coolercontrold
  elif [ -n "$fans" ]; then
    optional_step "CoolerControl was not set up. ZenWatt works without it, apart from the Fans tab." fans
  else
    say "CoolerControl, for the fans, skipped. To set it up later: $APP_DIR/install.sh fans"
  fi
  if [ -n "$card" ]; then
    optional_step "LACT was not set up. ZenWatt works without it, apart from the Graphics card tab." card yes
  else
    say "LACT, for the graphics card, skipped. To set it up later: $APP_DIR/install.sh card"
  fi
  if [ -n "$zensmu" ]; then
    optional_step "ZenSMU was not set up. ZenWatt works without it, apart from Power & Clocks and iGPU Tuning." zensmu yes
  else
    say "ZenSMU skipped. To set it up later: $APP_DIR/install.sh zensmu"
  fi
  last_steps
  ;;
deps) install_deps ;;
mprime) install_mprime ;;
smu) install_smu ;;
app) install_app ;;
cores) install_cores ;;
fans) install_fans ;;
fans-app) install_fans_app ;;
fan-driver) install_fan_driver ;;
card) install_card "${2:-}" ;;
card-check) card_package >/dev/null ;; # for the Graphics card tab: is there a package for this system
zensmu) install_zensmu "${2:-}" ;;
card-update) update_card ;;     # for the Updates window
zensmu-update) update_zensmu ;; # for the Updates window
uninstall) uninstall_app ;;
*) die "unknown step '$1' (use: --all, deps, mprime, smu, app, cores, fans, fans-app, fan-driver, card, zensmu, uninstall, or nothing for everything)" ;;
esac
