#!/bin/bash
# Launcher: routes system audio into BlackHole while running, restores it on exit.
#   ./run.sh                          # voice mode, duck music when someone talks
#   ./run.sh --on-speech pause        # voice mode, pause the player instead
#   ./run.sh --mode ambient --spatial 0.3   # always-on room blend
set -euo pipefail
cd "$(dirname "$0")"

if command -v SwitchAudioSource >/dev/null 2>&1; then
  PREV="$(SwitchAudioSource -c)"
  echo "Routing system output: '$PREV' -> 'BlackHole 2ch'"
  SwitchAudioSource -s "BlackHole 2ch" >/dev/null
  trap 'echo; echo "Restoring system output -> '"'"'$PREV'"'"'"; SwitchAudioSource -s "$PREV" >/dev/null' EXIT
else
  echo "note: set System Settings > Sound > Output to 'BlackHole 2ch' manually."
  echo "      (brew install switchaudio-osx  to make this automatic)"
fi

exec ./.venv/bin/python transparency.py "$@"
