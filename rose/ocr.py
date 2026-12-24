"""One OCR engine for all of ROSE: RapidOCR (PaddleOCR PP-OCRv6 tiny models on ONNX Runtime), with tesseract
as the fallback.

Callers keep their tesseract parsers: `tsv()` returns RapidOCR's result as tesseract TSV (a level-1 page row
with the image size, then one level-5 row per word; each OCR line is its own block), so screen_ocr,
click_on_screen, screen_marks and Jarvis read it unchanged. When RapidOCR can't run (not installed, models
not downloaded, config `ocr_engine = "tesseract"`, or an error), `tsv()` returns None and the caller runs
tesseract exactly as before.

Measured on this laptop (BENCHMARKS.md, section 4): full 1920x1080 screen 983 ms vs 1363-1456 ms for tesseract,
an 800x600 window 323 ms vs 740-852 ms, and 98% vs 91% of the words read correctly on a synthetic UI.

Repeat reads of the same area are incremental: only the parts whose pixels changed since the last read go through
the models, the other lines are reused exactly as they were read (`_read_lines`). A click that toggles one button in
a 1900x1040 window then costs ~40-80 ms instead of ~900 ms. The last few frames and their lines stay in memory only,
for at most KEEP_S seconds, and `forget()` drops them (Jarvis calls it when it pauses or stops).

Models (~6.9 MB) live in ~/rose/models/rapidocr. Nothing is downloaded during a tool call: `fetch_models()`
(`rose models fetch ocr`) downloads them once. The engine loads lazily on first use (~0.5 s) and stays loaded.
Text from OCR is screen content: callers keep treating it as untrusted data.
"""

from __future__ import annotations

import re
import threading
import time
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


# ---------------- incremental reads ----------------

KEEP_S = 60.0  # forget a frame this long after it was last read
KEEP_FRAMES = 4  # areas remembered (e.g. two windows and two popups)
PAD = 10  # px around a change that is read again with it
MERGE_GAP = 24  # px: changes closer than this (vertically) are read as one part
MAX_PARTS = 5
MAX_SHARE = 0.5  # more than this share of the area changed: read it all
FULL_SIDE = 736  # RapidOCR enlarges images whose short side is below this; parts must get the same enlargement

_frames: dict[tuple, dict] = {}  # image shape -> {"px": array, "lines": [...], "at": time}
_purge_timer: threading.Timer | None = None


def forget() -> None:
    """Drop every remembered frame and its text."""
    _frames.clear()


def from_parts() -> bool:
    """The newest frame's text was (partly) kept from earlier reads."""
    last = next(reversed(_frames.values()), None) if _frames else None
    return bool(last and last["parts"])


def _purge() -> None:
    """Forget frames not read for KEEP_S; runs by itself, so screen text never lingers after the last read."""
    global _purge_timer
    with _lock:
        now = time.monotonic()
        for k in [k for k, f in _frames.items() if now - f["at"] >= KEEP_S - 1]:
            _frames.pop(k, None)
        _purge_timer = None
        if _frames:
            _schedule_purge()


def _schedule_purge() -> None:
    global _purge_timer
    if _purge_timer is None:
        _purge_timer = threading.Timer(KEEP_S, _purge)
        _purge_timer.daemon = True
        _purge_timer.start()


def _run(arr, offset: tuple[int, int] = (0, 0), side: int | None = None) -> list[list[tuple]]:
    """OCR one image: lines of (word, confidence, (x, y, w, h)) shifted by `offset`. side: enlarge the image until
    its short side is this long (None = the engine's own rule)."""
    eng = _get()
    det = getattr(eng, "text_det", None)
    old = getattr(det, "limit_side_len", None)
    if side is not None and old is not None:
        det.limit_side_len = side
    try:
        res = eng(arr, return_word_box=True)
    finally:
        if side is not None and old is not None:
            det.limit_side_len = old
    if getattr(res, "boxes", ()) is None:
        return []  # no text at all in this image (word_results then holds a placeholder)
    ox, oy = offset
    lines = []
    found = res.word_results or ()
    if any(len(item) != 3 for line in found for item in (line or ((),))):
        # One line without words (a lone symbol) makes RapidOCR leave out the word boxes of every line. That used to
        # end in an error and the slow tesseract fallback: take the line boxes and share them out over the words.
        found = [_words_of(t, sc, box) for t, sc, box in zip(res.txts or (), res.scores or (), res.boxes, strict=False)]
    for line in found:
        ws = []
        for word, score, pts in line or ():
            word = str(word).strip()
            if not word:
                continue
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            x0, y0 = min(xs), min(ys)
            box = (x0, y0, max(1, max(xs) - x0), max(1, max(ys) - y0))
            for i, (part, (x, y, w, h)) in enumerate(_unglue(arr, word, box)):
                if i:  # two labels: a line each, so they are never read as one phrase
                    lines.append(ws)
                    ws = []
                ws.append((part, float(score) * 100, (ox + x, oy + y, w, h)))
        lines.append(ws)
    return lines


_GLUED = re.compile(r"(?<=[a-z])(?=[A-Z])")


def _unglue(arr, word: str, box: tuple) -> list[tuple[str, tuple]]:
    """[(word, box)], or two of them when the engine ran two labels into one word ('chat' and a 'Mute' button beside
    it: 'chatMute'). Only at a capital after a small letter, and only where the picture has a real gap: a run of
    columns without any strokes, far wider than the space between letters. 'JavaScript' stays one word."""
    cuts = [m.start() for m in _GLUED.finditer(word)]
    if len(cuts) != 1:
        return [(word, box)]
    x, y, w, h = box
    part = arr[max(0, int(y)):int(y + h), max(0, int(x)):int(x + w)]
    if part.size == 0:
        return [(word, box)]
    part = part.astype("int16")
    inner = part[part.shape[0] // 5: max(1, part.shape[0] * 4 // 5)]  # a button's top and bottom edges are outside
    flat = inner.max(axis=0) - inner.min(axis=0) < 24  # same colour from top to bottom: background, a button's side
    if flat.ndim == 2:
        flat = flat.all(axis=1)
    runs, start = [], None
    for i, blank in enumerate([*flat.tolist(), False]):
        if blank and start is None:
            start = i
        elif not blank and start is not None:
            if start > 0 and i < len(flat):  # not the margins
                runs.append((i - start, start, i))
            start = None
    joined = []
    for n, a, b in runs:  # a thin line inside the gap is the button's edge, not a letter
        if joined and a - joined[-1][2] <= 2 and min(n, joined[-1][0]) >= max(3, 0.12 * h):
            joined[-1] = (b - joined[-1][1], joined[-1][1], b)
        else:
            joined.append((n, a, b))
    runs = sorted(joined, reverse=True)
    if not runs or runs[0][0] < max(5, 0.3 * h) or (len(runs) > 1 and runs[1][0] * 2 > runs[0][0]):
        return [(word, box)]
    _, a, b = runs[0]
    k = cuts[0]
    if abs((a + b) / 2 / len(flat) - k / len(word)) > 0.2:  # the gap isn't where the capital is
        return [(word, box)]
    return [(word[:k], (x, y, max(1, a), h)), (word[k:], (x + b, y, max(1, w - b), h))]


def _words_of(text: str, score: float, box) -> list[tuple]:
    """The words of an OCR line with boxes estimated from their share of its characters."""
    text = str(text)
    x0, x1 = float(min(p[0] for p in box)), float(max(p[0] for p in box))
    y0, y1 = float(min(p[1] for p in box)), float(max(p[1] for p in box))
    per, at, out = (x1 - x0) / max(1, len(text)), 0, []
    for word in text.split():
        i = text.index(word, at)
        at = i + len(word)
        a, b = x0 + i * per, x0 + at * per
        out.append((word, score, [[a, y0], [b, y0], [b, y1], [a, y1]]))
    return out


def _extent(ws: list[tuple]) -> tuple[float, float, float, float]:
    return (min(w[2][0] for w in ws), min(w[2][1] for w in ws),
            max(w[2][0] + w[2][2] for w in ws), max(w[2][1] + w[2][3] for w in ws))


def _overlap(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def changed_parts(old, new, lines: list[list[tuple]]) -> list[tuple[int, int, int, int]] | None:
    """Rectangles to read again: every changed pixel, padded, and grown until no known text line is cut by an edge.
    [] = nothing changed; None = too much changed (read it all)."""
    import numpy as np

    diff = old != new
    if diff.ndim == 3:
        diff = diff.any(axis=2)
    rows = np.flatnonzero(diff.any(axis=1))
    if not len(rows):
        return []
    h, w = diff.shape
    parts = []
    for run in np.split(rows, np.flatnonzero(np.diff(rows) > MERGE_GAP) + 1):
        y0, y1 = int(run[0]), int(run[-1]) + 1
        cols = np.flatnonzero(diff[y0:y1].any(axis=0))
        parts.append((max(0, int(cols[0]) - PAD), max(0, y0 - PAD), min(w, int(cols[-1]) + 1 + PAD), min(h, y1 + PAD)))
    if len(parts) > MAX_PARTS:
        return None
    boxes = [_extent(ws) for ws in lines if ws]
    grown = True
    while grown:  # a line touched by a part is read whole; parts that now meet become one
        grown = False
        for i, p in enumerate(parts):
            for b in boxes:
                if _overlap(p, b) and not (p[0] <= b[0] and p[1] <= b[1] and p[2] >= b[2] and p[3] >= b[3]):
                    p = (max(0, min(p[0], int(b[0]) - 4)), max(0, min(p[1], int(b[1]) - 4)),
                         min(w, max(p[2], int(b[2]) + 5)), min(h, max(p[3], int(b[3]) + 5)))
                    if p != parts[i]:
                        parts[i], grown = p, True
        for i in range(len(parts) - 1, 0, -1):
            hit = next((j for j in range(i) if _overlap(parts[i], parts[j])), None)
            if hit is not None:
                a, b = parts[hit], parts.pop(i)
                parts[hit], grown = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])), True
    if sum((p[2] - p[0]) * (p[3] - p[1]) for p in parts) > MAX_SHARE * w * h:
        return None
    return parts


def _read_lines(arr) -> list[list[tuple]]:
    """Lines of `arr`, reading only what changed since the last read of an area of this size. Hold _lock."""
    key = arr.shape
    prev = _frames.get(key)
    parts = changed_parts(prev["px"], arr, prev["lines"]) if prev else None
    mixed = bool(parts) or bool(prev and prev["parts"] and parts is not None)
    if parts is None:
        lines = _run(arr)
    elif not parts:
        lines = prev["lines"]
    else:
        lines = [ws for ws in prev["lines"] if ws and not any(_overlap(_extent(ws), p) for p in parts)]
        zoom = max(1.0, FULL_SIDE / min(arr.shape[:2]))  # what the full read of this area would use
        for x0, y0, x1, y1 in parts:
            side = max(32, round(min(x1 - x0, y1 - y0) * zoom))
            lines += _run(arr[y0:y1, x0:x1], (x0, y0), side)
        lines.sort(key=lambda ws: (_extent(ws)[1], _extent(ws)[0]) if ws else (0, 0))
    _frames.pop(key, None)
    _frames[key] = {"px": arr, "lines": lines, "at": time.monotonic(), "parts": mixed}
    while len(_frames) > KEEP_FRAMES:
        _frames.pop(next(iter(_frames)))
    _schedule_purge()
    return lines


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

        arr = np.array(work.convert("RGB") if work.mode not in ("L", "RGB") else work)  # a copy: it is kept
        with _lock:
            read = _read_lines(arr)
        k = prescaled if prescaled > 1 else 1.0
        lines = [[(t, conf, (int(x * k), int(y * k), max(1, int((x + w) * k) - int(x * k)),
                             max(1, int((y + h) * k) - int(y * k)))) for t, conf, (x, y, w, h) in ws] for ws in read]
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
