"""One OCR engine for all of ROSE: RapidOCR (PaddleOCR PP-OCRv6 tiny models on ONNX Runtime), with tesseract
as the fallback.

Callers keep their tesseract parsers: `tsv()` returns RapidOCR's result as tesseract TSV (a level-1 page row
with the image size, then one level-5 row per word; each OCR line is its own block), so screen_ocr,
click_on_screen, screen_marks and Jarvis read it unchanged. When RapidOCR can't run (not installed, models
not downloaded, config `ocr_engine = "tesseract"`, or an error), `tsv()` returns None and the caller runs
tesseract exactly as before.

Measured on this laptop (BENCHMARKS.md, section 4): full 1920x1080 screen 983 ms vs 1363-1456 ms for tesseract,
an 800x600 window 323 ms vs 740-852 ms, and 98% vs 91% of the words read correctly on a synthetic UI.

Models (~6.9 MB) live in ~/rose/models/rapidocr. Nothing is downloaded during a tool call: `fetch_models()`
(`rose models fetch ocr`) downloads them once. The engine loads lazily on first use (~0.5 s) and stays loaded.
Text from OCR is screen content: callers keep treating it as untrusted data.
"""

from __future__ import annotations

import threading
from typing import Any

from rose.config import ROSE_HOME, load_config

MODEL_DIR = ROSE_HOME / "models" / "rapidocr"
MODEL_FILES = ("PP-OCRv6_det_tiny.onnx", "PP-OCRv6_rec_tiny.onnx")
THREADS = 4  # measured best on 8 cores (2: slower, 8: slower under load)

_lock = threading.Lock()
_engine: Any = None
_failed = False  # the engine failed to load once: don't retry on every call


def _wanted() -> bool:
    return str(load_config().get("ocr_engine", "auto") or "auto").lower() in ("auto", "rapidocr")


def installed() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("rapidocr") is not None and importlib.util.find_spec("onnxruntime") is not None
    except (ImportError, ValueError):
        return False


def models_present() -> bool:
    return all((MODEL_DIR / f).is_file() for f in MODEL_FILES)


def available() -> bool:
    """RapidOCR will be used: wanted by config, installed, models downloaded and not broken."""
    return not _failed and _wanted() and installed() and models_present()


def engine_name() -> str:
    return "rapidocr" if available() else "tesseract"


def _params() -> dict:
    from rapidocr import ModelType
    return {"Global.use_cls": False, "Global.log_level": "error", "Global.model_root_dir": str(MODEL_DIR),
            "Det.model_type": ModelType.TINY, "Rec.model_type": ModelType.TINY,
            "EngineConfig.onnxruntime.intra_op_num_threads": THREADS}


def _get():
    global _engine, _failed
    if _engine is None:
        from rapidocr import RapidOCR
        try:
            _engine = RapidOCR(params=_params())
        except Exception:
            _failed = True
            raise
    return _engine


def fetch_models() -> str:
    """Download the tiny det/rec models into MODEL_DIR (RapidOCR checks their SHA-256)."""
    if not installed():
        return "RapidOCR is not installed: uv tool install --force --python /usr/bin/python3 '.[speed]'"
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    global _engine, _failed
    _engine, _failed = None, False
    import numpy as np
    with _lock:
        _get()(np.full((64, 256, 3), 255, dtype=np.uint8))  # models load (and download) on the first read
    return f"RapidOCR models ready in {MODEL_DIR}" if models_present() else "RapidOCR models did not download."


def to_tsv(width: int, height: int, lines: list[list[tuple[str, float, tuple[int, int, int, int]]]]) -> str:
    """Tesseract-format TSV: header, a level-1 page row (image size), then level-5 word rows. Each line of words
    is its own block (block_num = line index + 1, par 1, line 1)."""
    rows = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
            f"1\t1\t0\t0\t0\t0\t0\t0\t{width}\t{height}\t-1\t"]
    for b, ws in enumerate([ws for ws in lines if ws], 1):
        for n, (t, conf, (x, y, w, h)) in enumerate(ws, 1):
            rows.append(f"5\t1\t{b}\t1\t1\t{n}\t{x}\t{y}\t{w}\t{h}\t{conf:.2f}\t{t.replace(chr(9), ' ')}")
    return "\n".join(rows) + "\n"


def tsv(img, prescaled: float = 1.0) -> str | None:
    """RapidOCR on `img` as tesseract TSV, or None (caller falls back to tesseract).

    prescaled: the caller already enlarged `img` this many times for tesseract. RapidOCR doesn't need it, so
    the image is shrunk back first (faster) and the boxes are scaled up again: coordinates match `img`."""
    if not available():
        return None
    try:
        work = img
        if prescaled > 1:
            work = img.resize((max(1, round(img.width / prescaled)), max(1, round(img.height / prescaled))))
        import numpy as np

        arr = np.asarray(work.convert("RGB") if work.mode not in ("L", "RGB") else work)
        with _lock:
            res = _get()(arr, return_word_box=True)
        k = prescaled if prescaled > 1 else 1.0
        lines = []
        for line in res.word_results or ():
            ws = []
            for word, score, pts in line or ():
                word = str(word).strip()
                if not word:
                    continue
                xs, ys = [p[0] * k for p in pts], [p[1] * k for p in pts]
                x0, y0 = int(min(xs)), int(min(ys))
                ws.append((word, float(score) * 100, (x0, y0, max(1, int(max(xs)) - x0), max(1, int(max(ys)) - y0))))
            lines.append(ws)
        return to_tsv(img.width, img.height, lines)
    except Exception:
        return None


def text(img, prescaled: float = 1.0) -> str | None:
    """Plain text, one OCR line per line, top to bottom then left to right; None = use tesseract."""
    t = tsv(img, prescaled)
    if t is None:
        return None
    lines: dict[str, list[tuple[int, int, str]]] = {}
    for row in t.splitlines()[2:]:
        f = row.split("\t")
        if len(f) >= 12 and f[0] == "5":
            lines.setdefault(f[2], []).append((int(f[7]), int(f[6]), f[11]))
    ordered = sorted(lines.values(), key=lambda ws: (min(w[0] for w in ws), min(w[1] for w in ws)))
    return "\n".join(" ".join(w[2] for w in sorted(ws, key=lambda w: w[1])) for ws in ordered)
