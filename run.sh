#!/usr/bin/env sh
# Repo Cycle launcher for macOS / Linux (Windows: run.cmd)
cd "$(dirname "$0")" || exit 1

PY=$(command -v python3 || command -v python)
if [ -z "$PY" ]; then
    echo "[ERROR] python3 not found in PATH."
    exit 1
fi

"$PY" - <<'PYCHECK' || exit 1
import sys
if sys.version_info < (3, 10):
    sys.exit("[ERROR] Python 3.10+ required (found %d.%d)." % sys.version_info[:2])
try:
    import tkinter
except ImportError:
    sys.exit(
        "[ERROR] tkinter is missing.\n"
        "  Debian/Ubuntu: sudo apt install python3-tk\n"
        "  Fedora:        sudo dnf install python3-tkinter\n"
        "  Arch:          sudo pacman -S tk\n"
        "  macOS:         use the python.org installer, or: brew install python-tk"
    )
PYCHECK

if [ "$(uname)" != "Darwin" ]; then
    if ! command -v xclip >/dev/null 2>&1 && ! command -v xsel >/dev/null 2>&1 && ! command -v wl-copy >/dev/null 2>&1; then
        echo "[tip] Install xclip (X11) or wl-clipboard (Wayland) so copied replies survive after Repo Cycle exits."
    fi
fi

echo "Launching Repo Cycle..."
nohup "$PY" repo_cycle.py >/dev/null 2>&1 &
exit 0
