#!/usr/bin/env sh
# Installs copilot365 into ~/.copilot365/venv, links it into ~/.local/bin,
# and registers the "Copilot 365" model in VS Code.
#   sh install.sh
set -eu

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then PY=$c; break; fi
done
[ -n "$PY" ] || { echo "Python 3.10+ not found. Install it and re-run." >&2; exit 1; }

SRC=$(cd "$(dirname "$0")" && pwd)
DATA=${COPILOT365_HOME:-$HOME/.copilot365}
VENV=$DATA/venv

echo "Creating virtual environment in $VENV"
"$PY" -m venv "$VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip "$SRC"

mkdir -p "$HOME/.local/bin"
ln -sf "$VENV/bin/copilot365" "$HOME/.local/bin/copilot365"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "Add ~/.local/bin to your PATH to run 'copilot365'." ;; esac

"$VENV/bin/copilot365" setup-vscode

[ "$(uname)" = Darwin ] && CLIP="pbcopy" PASTE="pbpaste" || CLIP="xclip -selection clipboard" PASTE="xclip -o -selection clipboard"
cat <<EOF

Installed. Next steps:
  1. copilot365 capture-script | $CLIP
     Open https://copilot.cloud.microsoft/chat in your browser, open DevTools, paste into the Console.
     Send a message (optionally click "New chat" + send a message a few times, one per VS Code chat you want).
     Then run in the Console:  copy(__copilotCapture)
  2. $PASTE | copilot365 import
  3. copilot365 serve
  4. In VS Code Copilot Chat, pick the model "Copilot 365".
Repeat steps 1-2 when the token expires (~1 hour).
EOF
