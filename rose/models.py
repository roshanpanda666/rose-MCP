"""Optional local models for the speed upgrades: what is installed, and one explicit command to download them.

`rose models` shows each one's state; `rose models fetch <name>` downloads it into ~/rose/models. ROSE never
downloads a model during a tool call: a missing model means the old engine is used.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class Entry:
    name: str
    what: str
    status: Callable[[], str]
    fetch: Callable[[], str]


def _ocr() -> Entry:
    from rose import ocr

    def status() -> str:
        if not ocr.installed():
            return "not installed (pip extra 'speed')"
        if not ocr.models_present():
            return "installed, models missing"
        return "ready" if ocr.available() else "ready but off (config ocr_engine)"
    return Entry("ocr", "RapidOCR PP-OCRv6 tiny (6.9 MB): screen OCR", status, ocr.fetch_models)


def _omniparser() -> Entry:
    from rose import omniparser

    def status() -> str:
        if not omniparser.detector_ready():
            return "detector missing"
        cap = "with captions" if omniparser.captioner_ready() else "no captioner"
        return f"ready, {cap}" + ("" if omniparser.enabled() else " (off: omniparser_enabled)")
    return Entry("omniparser", "OmniParser V2 icon detector (ONNX) + optional Florence-2: screen_marks fallback",
                 status, omniparser.fetch_models)


STT_DIR_NAME = "parakeet-tdt-0.6b-v2-int8"
STT_FILES = ("encoder-model.int8.onnx", "decoder_joint-model.int8.onnx", "vocab.txt")


def _stt() -> Entry:
    """Speech to text runs in the rose-phone backend (it serves every voice client); ROSE only reports it."""
    from rose.config import ROSE_HOME
    d = ROSE_HOME / "models" / STT_DIR_NAME

    def status() -> str:
        return "ready (used by rose-phone)" if all((d / f).is_file() for f in STT_FILES) else "model missing"

    def fetch() -> str:
        return ("Parakeet is loaded by the rose-phone backend. Download it there: "
                "cd ~/0x/projects/rose-phone-app/backend && uv run python -m app.stt_local fetch")
    return Entry("stt", "Parakeet TDT 0.6B v2 int8 (620 MB): voice input in rose-phone", status, fetch)


REGISTRY: list[Callable[[], Entry]] = [_ocr, _omniparser, _stt]


def entries() -> list[Entry]:
    return [f() for f in REGISTRY]


def cli(action: str, name: str = "") -> int:
    rows = entries()
    if action == "fetch":
        picked = [e for e in rows if name in ("", "all", e.name)]
        if not picked:
            print(f"No model {name!r}. Names: {', '.join(e.name for e in rows)}")
            return 1
        for e in picked:
            print(f"{e.name}: {e.fetch()}")
        return 0
    for e in rows:
        print(f"{e.name:12}{e.status():40}{e.what}")
    return 0
