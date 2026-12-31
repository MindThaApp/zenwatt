#!/usr/bin/env bash
# Build a Debian/Ubuntu .deb package for ZenWatt.
# Usage: ./scripts/build-deb.sh [VERSION]
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-0.2.0}"
OUT_DIR="${OUT_DIR:-$APP_DIR/dist}"
PKG_NAME="zenwatt"
DEB_FILE="$OUT_DIR/${PKG_NAME}_${VERSION}_all.deb"

command -v dpkg-deb >/dev/null || { echo "error: dpkg-deb is required" >&2; exit 1; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

STAGE="$WORK/${PKG_NAME}_${VERSION}_all"
mkdir -p \
  "$STAGE/DEBIAN" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/lib/zenwatt" \
  "$STAGE/usr/share/applications" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps" \
  "$STAGE/usr/share/metainfo" \
  "$STAGE/usr/share/doc/zenwatt"

# Copy Python package (excluding caches)
cp -a "$APP_DIR/src/corecycler" "$STAGE/usr/lib/zenwatt/"
find "$STAGE/usr/lib/zenwatt" -type d -name '__pycache__' -exec rm -rf {} +
find "$STAGE/usr/lib/zenwatt" -type f -name '*.pyc' -delete

# Include install.sh for optional companion setups (ryzen_smu, CoolerControl, fan-driver, LACT, ZenSMU)
install -m 755 "$APP_DIR/install.sh" "$STAGE/usr/lib/zenwatt/install.sh"
install -m 644 "$APP_DIR/LICENSE" "$STAGE/usr/share/doc/zenwatt/copyright"

# Launcher script
cat >"$STAGE/usr/bin/zenwatt" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="/usr/lib/zenwatt${PYTHONPATH:+:$PYTHONPATH}"
# Prefer XWayland on Wayland when libxcb-cursor is available, for normal window decorations and on-top widget.
if [ -z "${QT_QPA_PLATFORM:-}" ] && [ -n "${WAYLAND_DISPLAY:-}" ] && [ -n "${DISPLAY:-}" ]; then
  if ldconfig -p 2>/dev/null | grep -q libxcb-cursor; then
    export QT_QPA_PLATFORM=xcb
  fi
fi
exec /usr/bin/python3 -m corecycler.main "$@"
EOF
chmod 755 "$STAGE/usr/bin/zenwatt"
ln -s zenwatt "$STAGE/usr/bin/corecycler"

# Desktop entry, icon, and AppStream metainfo (for GNOME Software & Ubuntu App Center)
sed -e 's|^Exec=.*|Exec=/usr/bin/zenwatt|' -e 's|^Icon=.*|Icon=corecycler|' \
  "$APP_DIR/assets/corecycler.desktop" >"$STAGE/usr/share/applications/corecycler.desktop"
chmod 644 "$STAGE/usr/share/applications/corecycler.desktop"
install -m 644 "$APP_DIR/assets/icon.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/corecycler.svg"
install -m 644 "$APP_DIR/assets/io.github.mindthaapp.zenwatt.metainfo.xml" \
  "$STAGE/usr/share/metainfo/io.github.mindthaapp.zenwatt.metainfo.xml"

INSTALLED_KB="$(du -sk "$STAGE/usr" | awk '{print $1}')"

cat >"$STAGE/DEBIAN/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Installed-Size: ${INSTALLED_KB}
Maintainer: MindThaApp <253346805+MindThaApp@users.noreply.github.com>
Homepage: https://github.com/MindThaApp/zenwatt
Depends: python3 (>= 3.12), python3-pyside6.qtcore, python3-pyside6.qtdbus, python3-pyside6.qtgui, python3-pyside6.qtnetwork, python3-pyside6.qtsvg, python3-pyside6.qtwidgets, pkexec, dmidecode, stress-ng, stressapptest, libxcb-cursor0
Recommends: vkmark | glmark2-x11, dkms, git, curl
Description: Per-core CPU stability tester and AMD Curve Optimizer tuner
 ZenWatt stress-tests one CPU core at a time at full single-threaded boost,
 includes a crash-safe automatic Curve Optimizer tuner for AMD Ryzen, and
 integrates fan control (CoolerControl), GPU control (LACT), and APU power
 profiles (ZenSMU).
EOF

cat >"$STAGE/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
echo "ZenWatt installed. For optional drivers & companions (ryzen_smu, CoolerControl, fan driver, LACT, ZenSMU), run:"
echo "  /usr/lib/zenwatt/install.sh --all"
EOF
chmod 755 "$STAGE/DEBIAN/postinst"

cat >"$STAGE/DEBIAN/prerm" <<'EOF'
#!/usr/bin/env bash
set -e
case "${1:-}" in
remove | purge)
  if [ -x /usr/local/lib/zenwatt/zenwatt-admin ]; then
    /usr/local/lib/zenwatt/zenwatt-admin uninstall >/dev/null 2>&1 || true
  fi
  echo "Nothing else is needed to remove ZenWatt. Optional: if LACT or CoolerControl is missing from your app menu"
  echo "because ZenWatt hid it, delete its file to show it again:"
  echo "  ~/.local/share/applications/io.github.ilya_zlobintsev.LACT.desktop"
  echo "  ~/.local/share/applications/org.coolercontrol.CoolerControl.desktop"
  ;;
esac
EOF
chmod 755 "$STAGE/DEBIAN/prerm"

mkdir -p "$OUT_DIR"
dpkg-deb --build --root-owner-group "$STAGE" "$DEB_FILE"
(cd "$OUT_DIR" && sha256sum "$(basename "$DEB_FILE")" >SHA256SUMS.txt)
echo "Built: $DEB_FILE"
cat "$OUT_DIR/SHA256SUMS.txt"
