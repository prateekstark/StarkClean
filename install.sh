#!/usr/bin/env bash
# Install StarkClean for the current user (no root needed).
#   ./install.sh            install
#   ./install.sh --remove   uninstall
set -euo pipefail

APP_ID=com.stark.StarkClean
SRC="$(cd "$(dirname "$0")" && pwd)"
PREFIX="${XDG_DATA_HOME:-$HOME/.local/share}"
LIB="$PREFIX/starkclean"
BIN="$HOME/.local/bin/starkclean"
DESKTOP="$PREFIX/applications/$APP_ID.desktop"
ICON="$PREFIX/icons/hicolor/scalable/apps/$APP_ID.svg"

if [[ "${1:-}" == "--remove" ]]; then
    rm -rf "$LIB" "$BIN" "$DESKTOP" "$ICON"
    rmdir "$(dirname "$ICON")" "$(dirname "$(dirname "$ICON")")" 2>/dev/null || true
    # Older versions created a user icon cache; refresh it so it does not list our icon.
    if [[ -f "$PREFIX/icons/hicolor/icon-theme.cache" ]]; then
        gtk4-update-icon-cache -q -t -f "$PREFIX/icons/hicolor" 2>/dev/null || true
    fi
    update-desktop-database "$PREFIX/applications" 2>/dev/null || true
    echo "StarkClean removed."
    exit 0
fi

if ! python3 - <<'EOF' 2>/dev/null
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_foreign("cairo")
from gi.repository import Gtk, Adw
assert (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 6)
EOF
then
    echo "Missing dependencies. Install them with:"
    echo "  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1"
    echo "(libadwaita 1.6 or newer is required: Ubuntu 25.04+)"
    exit 1
fi

# Compile the C++ scanner when a compiler and Python headers are available.
if command -v g++ >/dev/null && python3 -c 'import sysconfig, os, sys; sys.exit(not os.path.exists(os.path.join(sysconfig.get_paths()["include"], "Python.h")))'; then
    if "$SRC/native/build.sh" >/dev/null 2>&1; then
        echo "Built the C++ scanner."
    else
        echo "C++ scanner failed to build; using the slower find-based scanner."
    fi
else
    echo "No g++/python3-dev: using the slower find-based scanner."
    echo "  (sudo apt install g++ python3-dev, then rerun ./install.sh for the C++ scanner)"
fi

mkdir -p "$LIB" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
rm -rf "$LIB/starkclean"
cp -r "$SRC/starkclean" "$LIB/"
find "$LIB" -name __pycache__ -prune -exec rm -rf {} +
cat > "$BIN" <<EOF
#!/usr/bin/env bash
exec env PYTHONPATH="$LIB" python3 -m starkclean "\$@"
EOF
chmod +x "$BIN"
sed "s|^Exec=.*|Exec=$BIN %f|" "$SRC/data/$APP_ID.desktop" > "$DESKTOP"
cp "$SRC/data/$APP_ID.svg" "$ICON"
update-desktop-database "$PREFIX/applications" 2>/dev/null || true
# No icon cache for the user folder: GTK scans it directly, and a cache would go stale
# when other apps (e.g. browser web apps) add icons without updating it.
if [[ -f "$PREFIX/icons/hicolor/icon-theme.cache" ]]; then
    gtk4-update-icon-cache -q -t -f "$PREFIX/icons/hicolor" 2>/dev/null || true
fi

echo "StarkClean installed."
echo "  Launch from the app grid, or run: starkclean [FOLDER]"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "  (add ~/.local/bin to PATH to use the command)";; esac
