#!/usr/bin/env bash
# Build dist/starkclean_<version>_<arch>.deb with dpkg-deb (no debhelper needed).
#   packaging/build-deb.sh
# Needs g++ and python3-dev to compile the C++ scanner.
# Install the result with:  sudo apt install ./dist/starkclean_<version>_<arch>.deb
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(python3 -c "import sys; sys.path.insert(0, '$ROOT'); import starkclean; print(starkclean.__version__)")"
APP_ID=com.stark.StarkClean
PKG=starkclean
ARCH="$(dpkg --print-architecture)"
OUT="$ROOT/dist"
"$ROOT/native/build.sh" >/dev/null
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

D="$STAGE/${PKG}_${VERSION}_${ARCH}"
install -d "$D/DEBIAN" "$D/usr/bin" "$D/usr/share/$PKG" "$D/usr/share/applications" \
    "$D/usr/share/icons/hicolor/scalable/apps" "$D/usr/share/metainfo" "$D/usr/share/doc/$PKG"

# Application code (no bytecode: Python compiles it on first run).
cp -r "$ROOT/starkclean" "$D/usr/share/$PKG/"
find "$D/usr/share/$PKG" -name __pycache__ -prune -exec rm -rf {} +
find "$D/usr/share/$PKG" -name "*.so" ! -name "_native.abi3.so" -delete
strip --strip-unneeded "$D/usr/share/$PKG/starkclean/_native.abi3.so"
find "$D/usr/share/$PKG" -type f -exec chmod 0644 {} +

cat > "$D/usr/bin/$PKG" <<'EOF'
#!/usr/bin/python3
import sys
sys.path.insert(0, "/usr/share/starkclean")
from starkclean.app import main
sys.exit(main(sys.argv))
EOF
chmod 0755 "$D/usr/bin/$PKG"

sed "s|^Exec=.*|Exec=$PKG %f|" "$ROOT/data/$APP_ID.desktop" > "$D/usr/share/applications/$APP_ID.desktop"
install -m 0644 "$ROOT/data/$APP_ID.svg" "$D/usr/share/icons/hicolor/scalable/apps/$APP_ID.svg"
install -m 0644 "$ROOT/data/$APP_ID.metainfo.xml" "$D/usr/share/metainfo/$APP_ID.metainfo.xml"

# Docs: copyright and a compressed changelog, as Debian policy expects.
{
    echo "Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/"
    echo "Upstream-Name: StarkClean"
    echo "Source: https://github.com/prateekstark/StarkClean"
    echo
    echo "Files: *"
    echo "Copyright: 2026 prateekstark"
    echo "License: MIT"
    sed 's/^$/./; s/^/ /' "$ROOT/LICENSE"
} > "$D/usr/share/doc/$PKG/copyright"
printf '%s (%s) unstable; urgency=medium\n\n  * Release %s.\n\n -- prateekstark <prateekstark@users.noreply.github.com>  %s\n' \
    "$PKG" "$VERSION" "$VERSION" "$(date -R)" | gzip -9n > "$D/usr/share/doc/$PKG/changelog.gz"
chmod 0644 "$D/usr/share/doc/$PKG/"*

SIZE_KB="$(du -sk --exclude=DEBIAN "$D" | cut -f1)"
cat > "$D/DEBIAN/control" <<EOF
Package: $PKG
Version: $VERSION
Architecture: $ARCH
Maintainer: prateekstark <prateekstark@users.noreply.github.com>
Installed-Size: $SIZE_KB
Depends: python3 (>= 3.12), python3-gi, python3-gi-cairo, gir1.2-gtk-4.0, gir1.2-adw-1 (>= 1.6), libc6 (>= 2.33), libstdc++6 (>= 12), libgcc-s1, findutils
Recommends: pkexec, libglib2.0-bin
Section: utils
Priority: optional
Homepage: https://github.com/prateekstark/StarkClean
Description: disk usage analyzer and cleaner (GTK 4 / libadwaita)
 StarkClean shows what fills your disk, in the spirit of ncdu, with a native
 GNOME interface: an explorer sorted by disk usage, overview charts, a large
 file finder, an exact duplicate finder, old files and folders, and
 rule-based cleanup suggestions for caches and build artefacts.
 .
 Items can be moved to the Trash or deleted permanently from the GUI, with
 confirmation and on-disk checks. Root-only folders can be read, and
 root-owned items deleted, on demand through polkit (pkexec).
EOF

cat > "$D/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    command -v update-desktop-database >/dev/null && update-desktop-database -q /usr/share/applications || true
    command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
EOF
cat > "$D/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    rm -rf /usr/share/starkclean/starkclean/__pycache__
    command -v update-desktop-database >/dev/null && update-desktop-database -q /usr/share/applications || true
    command -v gtk-update-icon-cache >/dev/null && gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor || true
fi
EOF
chmod 0755 "$D/DEBIAN/postinst" "$D/DEBIAN/postrm"

# Normalise permissions regardless of the builder's umask.
find "$D" -type d -exec chmod 0755 {} +
find "$D/usr/share" -type f -exec chmod 0644 {} +

mkdir -p "$OUT"
dpkg-deb --root-owner-group -Zxz --build "$D" "$OUT/${PKG}_${VERSION}_${ARCH}.deb" >/dev/null
echo "$OUT/${PKG}_${VERSION}_${ARCH}.deb"
