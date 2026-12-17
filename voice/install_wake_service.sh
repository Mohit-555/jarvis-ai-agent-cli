#!/usr/bin/env bash
# Installs the "Hey Jarvis" listener as a systemd USER service (starts at login).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$ROOT/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
echo "Project : $ROOT"
echo "Python  : $PY"

"$PY" -c "import whisper, numpy" 2>/dev/null || { echo "ERROR: openai-whisper/numpy missing in $PY  ->  $PY -m pip install openai-whisper numpy"; exit 1; }

mkdir -p "$HOME/.config/systemd/user"
sed -e "s|@ROOT@|$ROOT|g" -e "s|@PYTHON@|$PY|g" "$ROOT/voice/jarvis-wake.service" > "$HOME/.config/systemd/user/jarvis-wake.service"

systemctl --user daemon-reload
systemctl --user enable --now jarvis-wake.service
echo
echo "Installed. Watch it live with:   journalctl --user -u jarvis-wake -f"
echo "Or:                              tail -f ~/.jarvis/logs/wake_word.log"
