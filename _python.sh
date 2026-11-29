# Shared helper, sourced by the other .sh scripts: sets PY to a Python 3.10+ interpreter with sqlite3.
# Linux: python3, then python. macOS: python3.14 .. python3.10, then python3, then python, with the python.org and
# Homebrew folders added to PATH when missing (see below).
# Nothing is installed; stdlib only is required. Linux and macOS counterpart of _python.cmd.
_tf3_cands="python3 python"
if [ "$(uname -s 2>/dev/null)" = "Darwin" ]; then
    # macOS: /usr/bin/python3 is Apple's 3.9 (Command Line Tools) or a stub that offers to install them. Look first
    # for the versioned Pythons that python.org and Homebrew install, also when their folders are not in PATH
    # (a .command started from Finder may not get the PATH set in ~/.zshrc).
    for _tf3_d in /Library/Frameworks/Python.framework/Versions/Current/bin /opt/homebrew/bin /usr/local/bin; do
        case ":$PATH:" in *":$_tf3_d:"*) ;; *) [ -d "$_tf3_d" ] && PATH="$_tf3_d:$PATH" ;; esac
    done
    export PATH
    _tf3_cands="python3.14 python3.13 python3.12 python3.11 python3.10 python3 python"
fi
PY=
_tf3_stub=
# no Command Line Tools: /usr/bin/python3 only opens a dialog offering them (and they bring Python 3.9, too old).
# It is a real Python only when the selected developer folder (Command Line Tools or Xcode) has one: xcode-select can
# still name a folder that was deleted since.
if [ "$(uname -s 2>/dev/null)" = "Darwin" ]; then
    _tf3_dev=$(xcode-select -p 2>/dev/null)
    [ -n "$_tf3_dev" ] && [ -x "$_tf3_dev/usr/bin/python3" ] || _tf3_stub=/usr/bin/python3
fi
for c in $_tf3_cands; do
    [ -n "$_tf3_stub" ] && [ "$(command -v "$c")" = "$_tf3_stub" ] && continue
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys, sqlite3; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
        PY=$c
        break
    fi
done
if [ -z "$PY" ]; then
    echo
    if [ "$(uname -s 2>/dev/null)" = "Darwin" ]; then
        _tf3_v=
        _tf3_why=
        if command -v python3 >/dev/null 2>&1 && [ "$(command -v python3)" != "$_tf3_stub" ]; then
            _tf3_v=$(python3 --version 2>&1)
            # 3.10+ that still failed the check above: built without sqlite3 (some pyenv / source builds)
            if python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; then
                _tf3_why="python3 is $_tf3_v, but it has no sqlite3 module"
            elif [ -n "$_tf3_v" ]; then
                _tf3_why="python3 is $_tf3_v, too old"
            fi
        fi
        echo "[TF3 Dashboard] Python 3.10 or newer with sqlite3 was not found${_tf3_why:+ ($_tf3_why)}."
        echo "Install it once, then start TF3 Dashboard again:"
        echo "  - from https://www.python.org/downloads/macos/ (the \"macOS 64-bit universal2 installer\"), or"
        echo "  - with Homebrew:  brew install python"
        echo "Check with:  python3 --version   (3.10 or higher is fine; open a new Terminal window after installing)."
    else
        echo "[TF3 Dashboard] Python 3.10+ (with sqlite3) was not found. Install it with your package manager, e.g.:"
        echo "  Arch / CachyOS / Manjaro:  sudo pacman -S python"
        echo "  Debian / Ubuntu / Mint:    sudo apt install python3"
        echo "  Fedora:                    sudo dnf install python3"
        echo "  openSUSE:                  sudo zypper install python3"
    fi
    echo "Nothing else is needed: no pip, no venv, no packages."
    echo
    return 1 2>/dev/null || exit 1
fi
unset _tf3_cands _tf3_d _tf3_v _tf3_why _tf3_stub _tf3_dev
export PYTHONIOENCODING=utf-8
export PYTHONDONTWRITEBYTECODE=1
