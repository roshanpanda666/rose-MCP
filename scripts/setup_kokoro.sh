#!/usr/bin/env bash
# Kokoro TTS sidecar for phone_voice_note: its own venv + model files, outside ROSE's install.
# Re-running is safe: existing files are kept.
set -euo pipefail
K="${ROSE_KOKORO_HOME:-$HOME/.local/share/rose-kokoro}"
REL=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
mkdir -p "$K/models"
[ -x "$K/venv/bin/python" ] || uv venv -q --python /usr/bin/python3 "$K/venv"
VIRTUAL_ENV="$K/venv" uv pip install -q kokoro-onnx soundfile
for f in kokoro-v1.0.onnx voices-v1.0.bin; do
  [ -s "$K/models/$f" ] || { curl -sSfL -o "$K/models/$f.part" "$REL/$f" && mv "$K/models/$f.part" "$K/models/$f"; }
done
echo "Kokoro ready in $K"
