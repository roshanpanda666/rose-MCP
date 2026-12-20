"""Kokoro TTS sidecar helper: runs under the Kokoro venv's Python (~/.local/share/rose-kokoro/venv), never inside ROSE.

ROSE's own environment stays untouched: kokoro-onnx (with its bundled espeak-ng) lives only in the sidecar venv,
and rose/tools/phone_actions.py calls this file with `python -I kokoro_helper.py <voice> <speed> <out.wav>`,
the text on stdin. It imports nothing from ROSE. Models: <sidecar>/models/kokoro-v1.0.onnx and voices-v1.0.bin
(scripts/setup_kokoro.sh downloads them).
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: kokoro_helper.py <voice> <speed> <out.wav>  (text on stdin)", file=sys.stderr)
        return 2
    voice, speed, out = sys.argv[1], float(sys.argv[2]), sys.argv[3]
    text = sys.stdin.read().strip()
    if not text:
        print("no text", file=sys.stderr)
        return 2
    import soundfile as sf
    from kokoro_onnx import Kokoro

    models = os.path.join(os.path.dirname(sys.executable), "..", "..", "models")
    kokoro = Kokoro(os.path.join(models, "kokoro-v1.0.onnx"), os.path.join(models, "voices-v1.0.bin"))
    lang = "en-gb" if voice.startswith(("bf_", "bm_")) else "en-us"
    samples, rate = kokoro.create(text, voice=voice, speed=speed, lang=lang)
    sf.write(out, samples, rate, format="WAV")
    return 0


if __name__ == "__main__":
    sys.exit(main())
