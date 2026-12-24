"""Jarvis mode: a continuous, local screen watcher that keeps the screen's text in memory as OCR boxes.

Ported in idea (not code) from Open Skydive (https://github.com/Valen-Team/open-skydive, Apache-2.0):
desktop/visual-stream.mjs (adaptive polling), capture.mjs (visualEvidence/compareEvidence change detection),
ocr.mjs (readBoxes/mergeBoxes/createOcrReader) and overlay.cjs (click preview).

How it works: a background thread grabs the screen through XCB (screenshot._grab_x11, ~60 ms) every 100 ms
while the picture changes and backs off x2 up to 800 ms while it is still. A frame counts as changed when
enough pixels of a quantized, downscaled thumbnail differ, ignoring the outer 8% of each edge (clocks, status
bars, panels). After a change (once the frame settles, or after 1.5 s of constant motion) the active window
is read TREE-FIRST: its accessibility tree (exact boxes, ~100 ms). Only when that window's tree exposes no text
does OCR run, on that window only: psm 11 (sparse) and psm 3 (page) side by side in persistent in-process
libtesseract workers (rose/ocr_worker.py; the CLI if the library is missing), merged; cached by frame digest
for 3.5 s. Claude then reads the screen as cheap text with jarvis_look (from memory, no wait), and
click_on_screen/find_on_screen use the live boxes before their slower tree-then-OCR path.

Privacy: OFF by default and never started automatically (not by config, routines, schedules or triggers).
Starting it from a remote client always needs a fresh out-of-band approval. Only the latest frame's text and
boxes live in memory: frames and OCR text are never written to disk or logged. It pauses (and forgets the
text) while ROSE lockdown or lost-phone mode is on, the phone or the laptop session is locked, or a password
manager, banking page or lock screen window is open; it stops by itself after 10 minutes with no screen
change and no use.

One watcher for every ROSE process: the always-on HTTP service (`rose serve`) hosts it and answers the others
(stdio Claude Code, the dashboard, the face) over a private Unix socket (~/rose/run/jarvis.sock, 0600, same
user only, checked with SO_PEERCRED). If that service isn't running, the first process that starts Jarvis
hosts it. The host also runs Jarvis's ears (rose/jarvis_ears.py): "Jarvis stop", the snap trigger and
voice-onset barge-in. Mic audio stays in memory there too.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING, Any

from rose.common import ToolError, _log

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

# Adaptive polling (VisualStream): fast while the picture moves, doubling up to idle while it is still.
MOVING_S = 0.10
IDLE_S = 0.80
# Change detection (compareEvidence): 5-bit-per-channel thumbnail, one 5-bit step = 8 in 8-bit terms.
THUMB_MAX = (640, 360)
EDGE = 0.08  # outer band of each side ignored: clocks, status bars, panels
DELTA = 32  # a pixel changed when some channel moved >= 4 five-bit steps
MIN_CHANGED = 24  # thumbnail pixels that must change (a short chat line at 1/3 scale is ~50)
CHANGED_FRACTION = 0.0002  # ... or this share of the inner area, whichever is larger
SETTLE_MAX_S = 1.5  # OCR a frame that never stops moving (video, scrolling) at most this often ...
SETTLE_BACKOFF_MAX_S = 12.0  # ... doubling up to this while it keeps moving and nobody reads (a reader: at once)
# OCR (createOcrReader / readBoxes / mergeBoxes)
OCR_TTL = 3.5
OCR_TIMEOUT = 20
MIN_CONF = 45
MAX_BOXES = 160
BOX_TEXT = 128
# Safety
SAFETY_EVERY = 1.0  # lockdown / phone / session / window checks
PHONE_LOCK_FRESH = 30.0  # a stored phone lock state older than this is unknown (fingerprint mode keeps it fresh)
IDLE_STOP_S = 600  # stop after 10 minutes with no screen change and no reads
LOOK_WAIT_S = 8.0  # jarvis_look / click wait this long for a changed frame's OCR (full 4K-wide desktop: ~6 s)
RING_MS = 350
LOOK_BOXES = 80  # jarvis_look default: boxes returned (MAX_BOXES at most)
LOOK_CHARS = 3000  # ... and roughly this much text: fewer tokens back to the model
CANDIDATE_WAIT_S = 1.0  # find/click wait at most this long for a changed frame, then the normal path
TREE_EMPTY_S = 15.0  # an app whose tree had no text goes straight to OCR for this long

_OCR_ENV = {**os.environ, "OMP_THREAD_LIMIT": "1", "LANG": "C.UTF-8"}

# Windows whose contents must never be read: password managers, banking, lock screens.
SENSITIVE_TITLE = re.compile(
    r"keepass|bitwarden|1password|lastpass|dashlane|enpass|keeper\b|proton ?pass|nordpass|roboform|"
    r"password(s)? (manager|and keys|safe)|passwords and keys|seahorse|kwallet|gnome.keyring|\bvault\b|"
    r"\bbank(ing)?\b|net ?banking|internet banking|online banking|\bupi\b|paypal|"
    r"\b(hdfc|icici|kotak|axis|sbi|yes|idfc|indusind|canara|federal|rbl|au small finance)\s?bank|onlinesbi|"
    r"lock ?screen|screen ?saver|xscreensaver|i3lock|light-locker|xsecurelock|slock|\bunlock\b|"
    r"change (your )?password|enter (your )?password|\bpassword\b.*\b(sign|log) ?in\b|\b(sign|log) ?in\b.*\bpassword\b",
    re.IGNORECASE)


# ---------------- change detection (visualEvidence / compareEvidence) ----------------

@dataclass(frozen=True)
class Evidence:
    """Quantized thumbnail of one frame (RGB, low 3 bits of each channel cleared)."""
    image: Any
    width: int
    height: int
    source: tuple[int, int]


def visual_evidence(img: PILImage) -> Evidence | None:
    """Downscaled, 5-bit-per-channel copy of a frame for cheap comparison; None for a degenerate frame."""
    from PIL import Image

    w, h = img.size
    scale = min(1.0, THUMB_MAX[0] / max(w, 1), THUMB_MAX[1] / max(h, 1))
    tw, th = round(w * scale), round(h * scale)
    if tw < 12 or th < 12:
        return None
    small = img
    if scale < 1:
        factor = int(1 / scale)
        if factor >= 2:  # integer box reduce first (fast, in C), then the small exact resize
            small = small.reduce(factor)
        if small.size != (tw, th):  # the reduce often lands on the exact size already
            small = small.resize((tw, th), Image.BILINEAR)
    if small.mode != "RGB":  # fast grabs are RGBX: convert the thumbnail, not the frame
        small = small.convert("RGB")
    return Evidence(small.point(lambda v: v & 0xF8), tw, th, (w, h))


def compare_evidence(before: Evidence | None, after: Evidence | None, delta: int = DELTA,
                     min_changed: int = MIN_CHANGED, fraction: float = CHANGED_FRACTION) -> dict:
    """{changed, pixels}: changed pixels inside the inner area (outer EDGE of each side ignored).
    No previous frame or a different screen size counts as changed (pixels -1)."""
    from PIL import ImageChops

    if before is None or after is None or before.source != after.source \
            or (before.width, before.height) != (after.width, after.height):
        return {"changed": after is not None, "pixels": -1}
    w, h = after.width, after.height
    box = (int(w * EDGE), int(h * EDGE), w - int(w * EDGE), h - int(h * EDGE))
    r, g, b = ImageChops.difference(before.image.crop(box), after.image.crop(box)).split()
    biggest = ImageChops.lighter(ImageChops.lighter(r, g), b)
    pixels = biggest.point(lambda v: 255 if v >= delta else 0).histogram()[255]
    need = max(min_changed, fraction * (box[2] - box[0]) * (box[3] - box[1]))
    return {"changed": pixels >= need, "pixels": pixels}


# ---------------- OCR (readBoxes / mergeBoxes / createOcrReader) ----------------

def read_boxes(tsv: str, scale: float = 1.0, offset: tuple[int, int] = (0, 0)) -> list[dict]:
    """Tesseract TSV to labelled boxes, one per run of words on a line (split at wide gaps).
    x/y (centre) and width/height are normalised to 0-1000 of the image; sx/sy are the centre in screen
    pixels (the image was enlarged `scale` times and cropped at `offset`). Each box keeps its words (screen
    pixels) for clicking a word inside a longer line."""
    width = height = 0
    groups: dict[str, list[dict]] = {}
    for row in tsv.split("\n"):
        f = row.split("\t")
        if len(f) < 11:
            continue
        try:
            level, block, para, line = int(f[0]), int(f[2]), int(f[3]), int(f[4])
            x, y, w, h, conf = int(f[6]), int(f[7]), int(f[8]), int(f[9]), float(f[10])
        except ValueError:
            continue
        if level == 1:
            width, height = w, h
        text = f[11].strip() if len(f) > 11 else ""
        if level != 5 or conf < MIN_CONF or not text or w <= 0 or h <= 0:
            continue
        groups.setdefault(f"{block}/{para}/{line}", []).append({"t": text, "x": x, "y": y, "w": w, "h": h})
    if not (width > 0 and height > 0):
        if groups:
            raise ValueError("OCR did not return image dimensions")
        return []
    ox, oy = offset

    def box(words: list[dict]) -> dict:
        left, top = min(o["x"] for o in words), min(o["y"] for o in words)
        right, bottom = max(o["x"] + o["w"] for o in words), max(o["y"] + o["h"] for o in words)
        return {"text": " ".join(o["t"] for o in words)[:BOX_TEXT],
                "x": round((left + right) * 500 / width), "y": round((top + bottom) * 500 / height),
                "width": round((right - left) * 1000 / width), "height": round((bottom - top) * 1000 / height),
                "sx": round(ox + (left + right) / 2 / scale), "sy": round(oy + (top + bottom) / 2 / scale),
                "words": [{"t": o["t"], "x0": ox + o["x"] / scale, "y0": oy + o["y"] / scale,
                           "x1": ox + (o["x"] + o["w"]) / scale, "y1": oy + (o["y"] + o["h"]) / scale}
                          for o in words]}

    boxes: list[dict] = []
    for words in groups.values():
        run: list[dict] = []
        for word in words:
            prev = run[-1] if run else None
            if prev and word["x"] - prev["x"] - prev["w"] > max(18, prev["h"] * 1.8):
                boxes.append(box(run))
                run = []
            run.append(word)
        if run:
            boxes.append(box(run))
    return boxes[:MAX_BOXES]


def merge_boxes(sparse: list[dict], page: list[dict]) -> list[dict]:
    """Sparse boxes (cells, placeholders) plus page-layout boxes they don't overlap (labels on solid buttons)."""
    def overlaps(a: dict, b: dict) -> bool:
        return abs(a["x"] - b["x"]) * 2 < a["width"] + b["width"] and abs(a["y"] - b["y"]) * 2 < a["height"] + b["height"]

    return [*sparse, *(b for b in page if not any(overlaps(a, b) for a in sparse))][:MAX_BOXES]


class OcrCache:
    """The latest frame's OCR only, keyed by its digest, valid for `ttl` seconds."""

    def __init__(self, ttl: float = OCR_TTL, clock: Callable[[], float] = time.monotonic):
        self.ttl, self.clock = ttl, clock
        self._last: tuple[str, float, list[dict]] | None = None
        self.hits = self.misses = 0

    def get(self, digest: str) -> list[dict] | None:
        last = self._last
        if last and last[0] == digest and self.clock() < last[1]:
            self.hits += 1
            return last[2]
        if last and self.clock() >= last[1]:
            self._last = None
        self.misses += 1
        return None

    def put(self, digest: str, boxes: list[dict]) -> None:
        self._last = (digest, self.clock() + self.ttl, boxes)

    def clear(self) -> None:
        self._last = None


def _tesseract(png: bytes, psm: str, procs: list) -> str:
    proc = subprocess.Popen(["tesseract", "stdin", "stdout", "-l", "eng", "--psm", psm, "tsv"], env=_OCR_ENV,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    procs.append(proc)
    try:
        out, _ = proc.communicate(png, timeout=OCR_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        return ""
    return out.decode(errors="replace")


_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rose-ocr")


def recognize(gray: PILImage, scale: float, offset: tuple[int, int], procs: list | None = None,
              prescaled: float = 1.0) -> list[dict]:
    """psm 11 and psm 3 on the very same image, in parallel, merged. Persistent libtesseract workers when the
    library loads (no process start, no model reload); the tesseract CLI otherwise. RapidOCR (rose/ocr.py)
    first when available: one pass reads both sparse labels and paragraphs. prescaled: `gray` is a plain 2x
    enlargement made for tesseract (not the remote-desktop enhancement), which RapidOCR can skip."""
    from rose import ocr, ocr_worker

    rapid = ocr.tsv(gray, prescaled)
    if rapid is not None:
        return read_boxes(rapid, scale, offset)

    if ocr_worker.available():
        def one(psm: int) -> str:
            return ocr_worker.worker(psm).tsv(gray)
        sparse, page = _POOL.map(one, (11, 3))
    else:
        procs = procs if procs is not None else []
        buf = BytesIO()
        gray.save(buf, format="PNG", compress_level=1)
        png = buf.getvalue()
        sparse, page = _POOL.map(lambda psm: _tesseract(png, psm, procs), ("11", "3"))
    return merge_boxes(read_boxes(sparse, scale, offset), read_boxes(page, scale, offset))


OCR_UPSCALE_BELOW = 900  # px wide: only small areas are enlarged 2x (on full windows 1x reads the same text, ~35% faster)


def _remote_viewer(win: dict) -> bool:
    try:
        from rose.tools.screenshot import is_remote_viewer
        return is_remote_viewer(win)
    except Exception:
        return False


def _ocr_input(img: PILImage, remote: bool = False) -> tuple[PILImage, float, str]:
    """Grayscale image for tesseract, its scale and a digest of the frame. remote: a remote desktop / VM
    viewer (scaled, JPEG-compressed text): the enhanced 2x preparation from screenshot.enhance_remote."""
    gray = img.convert("L")
    digest = hashlib.blake2b(gray.tobytes(), digest_size=16).hexdigest()
    if remote:
        from rose.tools.screenshot import enhance_remote
        big, scale = enhance_remote(gray)
        return big, scale, digest + "r"
    scale = 2.0 if gray.width < OCR_UPSCALE_BELOW else 1.0
    if scale > 1:
        gray = gray.resize((gray.width * 2, gray.height * 2))
    return gray, scale, digest


# ---------------- safety (pause rules) ----------------

def title_is_sensitive(title: str) -> bool:
    return bool(SENSITIVE_TITLE.search(title or ""))


def _lockdown() -> bool:
    from rose import guard
    return guard.lockdown()


def _lost_mode() -> bool:
    from rose import fingerprint
    return fingerprint.lost_armed()


def _phone_locked() -> bool:
    """The phone's last known lock state, only while it is fresh (no ADB probe from the watcher)."""
    from rose import fingerprint
    try:
        st = json.loads(fingerprint.LOCK_STATE.read_text())
        return st.get("state") == "locked" and time.time() - float(st.get("ts", 0)) <= PHONE_LOCK_FRESH
    except (OSError, ValueError, TypeError):
        return False


def _session_locked() -> bool:
    from rose import activity
    return activity.is_locked()


def _windows() -> list[dict]:
    from rose.tools import apps
    return apps.list_windows()


def pause_reason(windows: list[dict] | None = None) -> str | None:
    """Why the watcher must not read the screen right now, or None. Checked every second and around each OCR."""
    if _lockdown():
        return "ROSE lockdown is on"
    if _lost_mode():
        return "lost-phone mode is on"
    if _phone_locked():
        return "the phone is locked"
    if _session_locked():
        return "the laptop screen is locked"
    try:
        wins = _windows() if windows is None else windows
    except Exception:
        return "can't check the open windows"
    for w in wins:
        if title_is_sensitive(w.get("title", "")) or title_is_sensitive(w.get("app", "")):
            return "a password manager, banking or lock screen window is open"
    return None


# ---------------- click preview ring (overlay.cjs) ----------------

def show_ring(x: int, y: int, radius: int = 22, thickness: int = 4, ms: int = RING_MS) -> bool:
    """Briefly draw a ring at screen (x, y): a shaped, click-through, override-redirect X11 window. Best effort."""
    try:
        from Xlib import X, display
        from Xlib.ext import shape

        from rose.common import display_env

        d = display.Display(display_env().get("DISPLAY") or None)
    except Exception:
        return False
    try:
        if not d.has_extension("SHAPE"):
            return False
        s = d.screen()
        size = radius * 2
        red = s.default_colormap.alloc_color(0xFF00, 0x2D00, 0x55FF).pixel
        win = s.root.create_window(x - radius, y - radius, size, size, 0, s.root_depth, X.InputOutput,
                                   X.CopyFromParent, background_pixel=red, override_redirect=True)
        mask = win.create_pixmap(size, size, 1)
        gc = mask.create_gc(foreground=0, background=0)
        mask.fill_rectangle(gc, 0, 0, size, size)
        gc.change(foreground=1, line_width=thickness)
        half = thickness // 2
        mask.arc(gc, half, half, size - thickness - 1, size - thickness - 1, 0, 360 * 64)
        win.shape_mask(shape.SO.Set, shape.SK.Bounding, 0, 0, mask)
        win.shape_rectangles(shape.SO.Set, shape.SK.Input, X.Unsorted, 0, 0, [])  # clicks pass through
        win.map()
        d.flush()
        time.sleep(ms / 1000)
        win.destroy()
        mask.free()
        d.flush()
        return True
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            d.close()


# ---------------- the watcher ----------------

class Jarvis:
    """One background watcher. Every dependency is injectable so the loop can be tested without a screen."""

    def __init__(self, grab: Callable[[], PILImage | None] | None = None,
                 ocr: Callable[[bytes, float, tuple[int, int], list], list[dict]] | None = None,
                 safety: Callable[[list[dict] | None], str | None] | None = None,
                 windows: Callable[[], list[dict]] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 tree: Callable[[], list[dict] | None] | None = None):
        self._grab = grab
        self._ocr = ocr or recognize
        # Tests that fake the screen fake the tree too (None = this app exposes no tree text).
        self._tree = tree or (_tree_boxes if grab is None else (lambda: None))
        self._tree_empty: dict[str, float] = {}  # app -> until: its tree had no text, go straight to OCR
        self._safety = safety or pause_reason
        self._windows = windows or _windows
        self.clock = clock
        self.cache = OcrCache(clock=clock)
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._procs: list = []
        self.run_id = 0
        self._reset()
        self.stopped_reason = ""

    def _reset(self) -> None:
        self.running = False
        self.monitor: int | None = None
        self.region: tuple[int, int, int, int] | None = None
        self.interval = MOVING_S
        self.prev: Evidence | None = None
        self.pending_since: float | None = None
        self.paused: str | None = None
        self.next_safety = 0.0
        self.started = self.last_change = self.last_read = 0.0
        self.frames = self.changes = self.ocr_runs = self.tree_reads = 0
        self.source = ""
        self.settle_max = SETTLE_MAX_S
        self.wanted = False  # a reader is waiting for fresh text: read now, even mid-motion
        self.generation = 0
        self.error = ""
        self._forget()

    def _forget(self) -> None:
        """Drop everything read from the screen."""
        self.boxes: list[dict] = []
        self.ocr_at = 0.0
        self.active_title = ""
        self.cache.clear()
        from rose import ocr
        ocr.forget()

    # ---- control ----

    def start(self, monitor: int | None = None, region: tuple[int, int, int, int] | None = None,
              thread: bool = True) -> None:
        self.stop("restart")
        with self._cond:
            self._reset()
            self.running, self.monitor, self.region = True, monitor, region
            self.started = self.clock()
            self.stopped_reason = ""
            self.run_id += 1
            self._stop = threading.Event()
        if thread:
            self._thread = threading.Thread(target=self._loop, name="rose-jarvis", daemon=True)
            self._thread.start()

    def stop(self, reason: str = "stopped") -> bool:
        with self._cond:
            was = self.running
            self.running = False
            self._stop.set()
            for p in self._procs:
                with contextlib.suppress(OSError):
                    p.kill()
            self._procs = []
            self._forget()
            self.prev = None
            if was:
                self.stopped_reason = reason
            self._cond.notify_all()
        return was

    def _loop(self) -> None:
        stop, run = self._stop, self.run_id
        while not stop.is_set() and run == self.run_id:
            try:
                delay = self.tick(run)
            except Exception as e:  # never log frame content: only the error type
                self.error = type(e).__name__
                _log({"event": "jarvis_error", "error": type(e).__name__})
                delay = IDLE_S
            if delay is None:
                return
            stop.wait(delay)

    # ---- one step (tests drive this directly) ----

    def tick(self, run: int | None = None) -> float | None:
        """Grab, compare, OCR when due. Returns seconds until the next tick, None once stopped."""
        run = self.run_id if run is None else run
        if not self.running or run != self.run_id:
            return None
        now = self.clock()
        if now - max(self.started, self.last_change, self.last_read) >= IDLE_STOP_S:
            self.stop("auto-stopped after 10 minutes idle")
            _log({"event": "jarvis_stop", "reason": "idle"})
            return None
        if now >= self.next_safety:
            self.next_safety = now + SAFETY_EVERY
            reason = self._safety(None)
            if reason:
                self._pause(reason)
            elif self.paused:
                self.paused, self.prev = None, None  # the first frame after a pause counts as changed
        if self.paused:
            return SAFETY_EVERY
        got = None
        if self._grab is None:  # live: only the watched rectangle (the region, else the active window)
            got = fast_grab(self.region or active_geometry())
        if got is not None:
            img, offset = got
        else:
            img = self._grab() if self._grab else _default_grab()
            if img is None:
                self.error = "can't capture the screen (X11 only)"
                return IDLE_S
            img, offset = self._crop(img)
        self.error = ""
        self.frames += 1
        ev = visual_evidence(img)
        cmp = compare_evidence(self.prev, ev)
        self.prev = ev
        if cmp["changed"]:
            self.changes += 1
            self.last_change = now
            self.pending_since = self.pending_since or now
            self.interval = MOVING_S
        else:
            self.interval = min(IDLE_S, self.interval * 2)
        if self.pending_since is not None:
            forced = cmp["changed"] and not self.wanted
            if not cmp["changed"] or self.wanted or now - self.pending_since >= self.settle_max:
                self._read(img, offset, run)
                self.wanted = False
                # Constant motion (video, a VM, an animation) that nobody is reading: read it less and less
                # often (1.5, 3, 6, 12 s). A settled frame or a waiting reader resets it.
                self.settle_max = min(SETTLE_BACKOFF_MAX_S, self.settle_max * 2) if forced else SETTLE_MAX_S
        return self.interval

    def _pause(self, reason: str) -> None:
        with self._cond:
            if self.paused != reason:
                _log({"event": "jarvis_paused", "reason": reason})
            self.paused = reason
            self.prev = None
            self.pending_since = self.clock()
            self._forget()
            self._cond.notify_all()

    def _crop(self, img: PILImage) -> tuple[PILImage, tuple[int, int]]:
        if self.region is None:
            return img, (0, 0)
        x, y, w, h = self.region
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(img.width, x + w), min(img.height, y + h)
        if x1 - x0 < 12 or y1 - y0 < 12:
            return img, (0, 0)
        return img.crop((x0, y0, x1, y1)), (x0, y0)

    def _read(self, img: PILImage, offset: tuple[int, int], run: int) -> None:
        """OCR the frame (or reuse the cache) and publish it, unless a sensitive window shows up around it."""
        try:
            before = self._windows()
        except Exception:
            before = None
        reason = self._safety(before) if before is not None else "can't check the open windows"
        if reason:
            self._pause(reason)
            return
        act = next((w for w in before if w.get("active")), None) or {}
        title = act.get("title", "")
        boxes, source = self._tree_read(act), "tree"
        if boxes is None:  # no tree text for this app: OCR, the active window only
            source = "ocr"
            img, offset = _crop_to(img, offset, act)
            gray, scale, digest = _ocr_input(as_rgb(img), remote=_remote_viewer(act))
            boxes = self.cache.get(digest)
            if boxes is None:
                procs: list = []
                with self._cond:
                    self._procs = procs
                boxes = self._ocr(gray, scale, offset, procs)
                self.ocr_runs += 1
                if not self.running or run != self.run_id:
                    return
                self.cache.put(digest, boxes)
        try:
            after = self._windows()
        except Exception:
            after = None
        reason = self._safety(after) if after is not None else "can't check the open windows"
        if reason:
            self._pause(reason)
            return
        if next((w.get("title", "") for w in after if w.get("active")), "") != title:
            self.pending_since = self.clock()  # the window changed while reading: read again
            return
        with self._cond:
            if not self.running or self.paused or run != self.run_id:
                return
            self.boxes, self.ocr_at, self.active_title, self.source = boxes, self.clock(), title, source
            self.pending_since = None
            self.generation += 1
            self._cond.notify_all()

    def _tree_read(self, act: dict) -> list[dict] | None:
        """The active window's accessibility-tree text as boxes, or None when this app's tree has no text
        (then OCR). Apps without tree text are remembered for TREE_EMPTY_S so they skip the tree walk."""
        key = str(act.get("app") or act.get("title") or "")
        if self._tree_empty.get(key, 0) > self.clock():
            return None
        try:
            els = self._tree()
        except Exception:
            els = None
        self.tree_reads += 1
        boxes = tree_to_boxes(els or [])
        if not tree_has_text(boxes):
            self._tree_empty[key] = self.clock() + TREE_EMPTY_S
            return None
        return boxes

    # ---- reads ----

    def wait_fresh(self, timeout: float = LOOK_WAIT_S) -> bool:
        """Wait until the latest change has been read (True), or give up after `timeout` (False)."""
        end = self.clock() + timeout
        with self._cond:
            if self.pending_since is not None or not self.ocr_at:
                self.wanted = True  # the next tick reads at once instead of waiting for the motion to stop
            while self.running and not self.paused and (self.pending_since is not None or not self.ocr_at):
                left = end - self.clock()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.1))
            return self.running and not self.paused and bool(self.ocr_at)

    def look(self, query: str = "", limit: int = LOOK_BOXES, wait_ms: int = 0, detail: bool = False,
             max_chars: int = LOOK_CHARS) -> dict:
        """The cached text, straight from memory (no grab, no OCR, no waiting unless wait_ms > 0).
        Small on purpose: text + screen x/y per box (detail=True adds 0-1000 boxes), capped at max_chars."""
        self.last_read = self.clock()
        if not self.running:
            return {"running": False, "note": "Jarvis mode is off. Start it with jarvis_start when the user asks."}
        fresh = self.wait_fresh(wait_ms / 1000) if wait_ms > 0 else (self.pending_since is None and bool(self.ocr_at))
        with self._cond:
            if self.paused:
                return {"running": True, "paused": self.paused, "boxes": []}
            boxes = list(self.boxes)
            age = round((self.clock() - self.ocr_at) * 1000) if self.ocr_at else None
            gen = self.generation
        boxes = dedupe_look(boxes)  # tree output repeats nodes and has empty ones: don't spend the budget on them
        if query.strip():
            boxes = match_boxes(boxes, query)
        boxes = boxes[:max(1, min(limit, MAX_BOXES))]
        keys = ("text", "sx", "sy", "x", "y", "width", "height") if detail else ("text", "sx", "sy")
        shown, used = [], 0
        for b in boxes:
            used += len(b["text"]) + 12
            if used > max_chars and shown:
                break
            shown.append({k: b[k] for k in keys if k in b})
        out = {"running": True, "frame": gen, "age_ms": age, "fresh": fresh, "source": self.source,
               "window": self.active_title[:80], "count": len(shown), "boxes": shown}
        if len(shown) < len(boxes):
            out["more"] = len(boxes) - len(shown)
        if query.strip() and not boxes:
            out["note"] = f"No text like {query!r} on screen right now."
        if not fresh:
            out["note"] = "The screen changed and is still being read; this may be slightly old."
        return out

    def candidates(self, target: list[str], area: str = "auto") -> tuple[list[dict], int] | None:
        """Click candidates for `target` words from the live boxes, or None when the cache can't be trusted
        (off, paused, or a change still unread). Same scoring as pointer's OCR path."""
        if not self.running or self.paused:
            return None
        self.last_read = self.clock()
        if not self.wait_fresh(CANDIDATE_WAIT_S):
            return None
        with self._cond:
            boxes, gen = list(self.boxes), self.generation
        cands = word_candidates(boxes, target) + tree_candidates(boxes, target)
        if area in ("auto", "active_window"):
            win = _active_rect(self._windows)
            if win is not None:
                inside = [c for c in cands if _inside(c, win)]
                if inside or area == "active_window":
                    cands = inside
        for c in cands:
            c["frame"] = gen
        return cands, gen

    def status(self) -> dict:
        now = self.clock()
        out: dict[str, Any] = {"running": self.running}
        if not self.running:
            if self.stopped_reason:
                out["last_stop"] = self.stopped_reason
            return out
        out.update(paused=self.paused, monitor=self.monitor, interval_ms=round(self.interval * 1000),
                   frames=self.frames, changes=self.changes, ocr_runs=self.ocr_runs, ocr_cache_hits=self.cache.hits,
                   tree_reads=self.tree_reads, source=self.source or None,
                   boxes=len(self.boxes), frame=self.generation,
                   text_age_ms=round((now - self.ocr_at) * 1000) if self.ocr_at else None,
                   reading=self.pending_since is not None,
                   idle_stop_in_s=max(0, round(IDLE_STOP_S - (now - max(self.started, self.last_change, self.last_read)))))
        if self.error:
            out["error"] = self.error
        return out


def _default_grab() -> PILImage | None:
    from rose.tools import screenshot
    return screenshot._grab_x11()


# ---------------- fast capture (XShm/XGetImage through mss) + X state ----------------
# The old path grabbed the whole desktop through Pillow (3840x1080: ~54 ms a frame incl. the thumbnail, so a
# moving screen at 10 Hz cost about half a core). The watcher only ever reads the active window, so it now grabs
# just that rectangle through mss, and keeps the pixels as they come (BGRX, read as "RGBX": channel order does
# not matter for change detection). They are swapped to real RGB only when OCR needs them (as_rgb).

_tls = threading.local()


def _xdisplay():
    d = getattr(_tls, "xd", None)
    if d is None:
        from Xlib import display as xdisplay

        from rose.common import display_env
        d = _tls.xd = xdisplay.Display(display_env().get("DISPLAY") or None)
    return d


def active_geometry() -> tuple[int, int, int, int] | None:
    """Screen rect (x, y, w, h) of the active X window (client area), ~1 ms; None if unknown."""
    try:
        d = _xdisplay()
        root = d.screen().root
        prop = root.get_full_property(d.intern_atom("_NET_ACTIVE_WINDOW"), 0)
        wid = int(prop.value[0]) if prop and len(prop.value) else 0
        if not wid:
            return None
        win = d.create_resource_object("window", wid)
        g = win.get_geometry()
        t = win.translate_coords(root, 0, 0)
        x, y = -t.x, -t.y
        return (x, y, int(g.width), int(g.height)) if g.width > 0 and g.height > 0 else None
    except Exception:
        _tls.xd = None  # broken connection: reopen next time
        return None


def pointer() -> tuple[int, int] | None:
    """Mouse pointer position in screen pixels (~0.3 ms through Xlib; xdotool as a fallback)."""
    try:
        p = _xdisplay().screen().root.query_pointer()
        return int(p.root_x), int(p.root_y)
    except Exception:
        _tls.xd = None
    try:
        out = subprocess.run(["xdotool", "getmouselocation", "--shell"], capture_output=True, text=True,
                             timeout=2).stdout
        v = dict(line.split("=", 1) for line in out.split() if "=" in line)
        return int(v["X"]), int(v["Y"])
    except Exception:
        return None


def fast_grab(rect: tuple[int, int, int, int] | None) -> tuple[PILImage, tuple[int, int]] | None:
    """(frame, screen offset) of `rect` (None = whole screen) through mss, or None when mss isn't usable.
    The frame is RGBX holding BGR pixels (info["bgr"]); as_rgb() fixes that when the colours matter."""
    if getattr(_tls, "mss_broken", False):
        return None
    try:
        from PIL import Image
        sct = getattr(_tls, "mss", None)
        if sct is None:
            import mss
            sct = _tls.mss = (mss.MSS() if hasattr(mss, "MSS") else mss.mss())
        full = sct.monitors[0]
        if rect is None:
            x, y, w, h = full["left"], full["top"], full["width"], full["height"]
        else:
            x0, y0 = max(full["left"], rect[0]), max(full["top"], rect[1])
            x1 = min(full["left"] + full["width"], rect[0] + rect[2])
            y1 = min(full["top"] + full["height"], rect[1] + rect[3])
            if x1 - x0 < 12 or y1 - y0 < 12:
                x, y, w, h = full["left"], full["top"], full["width"], full["height"]
            else:
                x, y, w, h = x0, y0, x1 - x0, y1 - y0
        shot = sct.grab({"left": x, "top": y, "width": w, "height": h})
        img = Image.frombuffer("RGBX", shot.size, shot.raw, "raw", "RGBX", 0, 1)  # .raw: no copy (.bgra copies)
        img.info["bgr"] = True
        return img, (x, y)
    except Exception:
        _tls.mss_broken = True  # no mss / no XShm: the Pillow path from now on
        return None


def as_rgb(img: PILImage) -> PILImage:
    """A real RGB image (swaps a fast grab's BGR channels; anything else passes through)."""
    from PIL import Image
    if img.info.get("bgr"):
        r, g, b, _ = img.split()
        return Image.merge("RGB", (b, g, r))
    return img if img.mode == "RGB" else img.convert("RGB")


def _active_rect(windows: Callable[[], list[dict]]) -> tuple[int, int, int, int] | None:
    try:
        w = next((w for w in windows() if w.get("active")), None)
    except Exception:
        return None
    return (w["x"], w["y"], w["width"], w["height"]) if w else None


def _inside(c: dict, rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    return x <= c["x"] < x + w and y <= c["y"] < y + h


def _tree_boxes() -> list[dict] | None:
    """Named, showing elements of the active window with screen boxes (AT-SPI helper, kept running)."""
    from rose.tools.ui import _call
    return _call({"op": "boxes"}, timeout=3).get("elements", [])


def tree_to_boxes(els: list[dict]) -> list[dict]:
    """Accessibility elements to Jarvis boxes (screen pixels; no 0-1000 coordinates: there is no image)."""
    out = []
    for e in els:
        name = " ".join(str(e.get("name") or "").split())
        if not name:
            continue
        out.append({"text": name[:BOX_TEXT], "sx": e["x"], "sy": e["y"], "w": e.get("w", 0), "h": e.get("h", 0),
                    "role": e.get("role", ""), "actionable": bool(e.get("actionable"))})
    return out[:MAX_BOXES * 2]


def tree_has_text(boxes: list[dict]) -> bool:
    """Enough named elements to read the window from its tree (else OCR)."""
    named = [b for b in boxes if sum(ch.isalpha() for ch in b["text"]) >= 2]
    return len(named) >= 3 or sum(len(b["text"]) for b in named) >= 30


def _crop_to(img: PILImage, offset: tuple[int, int], win: dict) -> tuple[PILImage, tuple[int, int]]:
    """Crop a frame (taken at screen `offset`) to the active window, if it has a sane geometry."""
    try:
        x, y, w, h = int(win["x"]) - offset[0], int(win["y"]) - offset[1], int(win["width"]), int(win["height"])
    except (KeyError, TypeError, ValueError):
        return img, offset
    x0, y0, x1, y1 = max(0, x), max(0, y), min(img.width, x + w), min(img.height, y + h)
    if x1 - x0 < 40 or y1 - y0 < 24:
        return img, offset
    return img.crop((x0, y0, x1, y1)), (offset[0] + x0, offset[1] + y0)


def tree_candidates(boxes: list[dict], target: list[str]) -> list[dict]:
    """Tree boxes matching `target` like pointer's tree path: controls may contain it, text must match closely."""
    from rose.tools.pointer import _norm, _score

    out = []
    for b in boxes:
        if "role" not in b:
            continue
        sc = _score(target, _norm(b["text"]))
        if sc >= (0.75 if b.get("actionable") else 0.9):
            out.append({"text": b["text"][:80], "source": f"jarvis-tree:{b['role']}", "x": b["sx"], "y": b["sy"],
                        "score": sc + (0.05 if b.get("actionable") else 0)})
    return out


def dedupe_look(boxes: list[dict]) -> list[dict]:
    """Drop boxes with no text and repeats of the same text at the same spot (first one kept, order kept)."""
    seen, out = set(), []
    for b in boxes:
        text = " ".join(str(b.get("text") or "").split())
        if not text:
            continue
        key = (text, b.get("sx"), b.get("sy"))
        if key in seen:
            continue
        seen.add(key)
        out.append(b)
    return out


def match_boxes(boxes: list[dict], query: str) -> list[dict]:
    """Boxes whose text contains the query words (case-insensitive), best first."""
    from rose.tools.pointer import _norm, _score

    q = _norm(query)
    if not q:
        return boxes
    scored = []
    for b in boxes:
        words = _norm(b["text"])
        sc = _score(q, words)
        if sc < 0.6 and all(w in words for w in q):
            sc = 0.6
        if sc >= 0.6:
            scored.append((sc, b))
    scored.sort(key=lambda t: -t[0])
    return [b for _, b in scored]


def word_candidates(boxes: list[dict], target: list[str]) -> list[dict]:
    """Phrases inside each box's words that match `target`, centred on the matching words (screen pixels)."""
    from rose.tools.pointer import _norm, _score

    out = []
    n = len(target)
    for b in boxes:
        ws = b.get("words") or []
        for i in range(len(ws)):
            for j in range(i + 1, min(len(ws), i + n + 1) + 1):
                span = ws[i:j]
                sc = _score(target, _norm(" ".join(w["t"] for w in span)))
                if sc >= 0.8:
                    x0, y0 = min(w["x0"] for w in span), min(w["y0"] for w in span)
                    x1, y1 = max(w["x1"] for w in span), max(w["y1"] for w in span)
                    out.append({"text": " ".join(w["t"] for w in span)[:80], "source": "jarvis",
                                "x": round((x0 + x1) / 2), "y": round((y0 + y1) / 2),
                                "score": sc - 0.01 * (j - i)})
    return out


# ---------------- barge-in gate: pause a running action chain while the user talks ----------------
# While Jarvis runs, every input action (click, type, keys, scroll) first passes GATE.checkpoint(). The ears
# (rose/jarvis_ears.py) pause the gate the moment the user starts speaking during a chain, then resume or cancel
# it from what was said. The gate can only hold or stop actions: it never starts or performs one.

CHAIN_WINDOW_S = 6.0  # an input action this recently = a chain is running (onset only matters then)
GATE_WAIT_S = 12.0  # paused longer than this with no decision: the chain is cancelled


class Gate:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self._cond = threading.Condition()
        self.state = "idle"  # idle | paused | cancelled
        self.reason = ""
        self.last_action = -1e9

    def busy(self) -> bool:
        return self.clock() - self.last_action <= CHAIN_WINDOW_S

    def pause(self, reason: str) -> bool:
        """Hold the chain (only while one is running). True if it is now paused."""
        with self._cond:
            if self.state != "idle" or not self.busy():
                return False
            self.state, self.reason = "paused", reason
            return True

    def resume(self) -> None:
        with self._cond:
            if self.state == "paused":
                self.state, self.reason = "idle", ""
            self._cond.notify_all()

    def cancel(self, reason: str) -> None:
        with self._cond:
            if self.state != "idle" or self.busy():
                self.state, self.reason = "cancelled", reason
            self._cond.notify_all()

    def checkpoint(self, timeout: float = GATE_WAIT_S) -> None:
        """Before an action: wait while paused; raise (once) if the chain was cancelled; else mark the action."""
        with self._cond:
            end = self.clock() + timeout
            while self.state == "paused":
                left = end - self.clock()
                if left <= 0:  # no clear stop heard: the user was just talking, carry on
                    self.state, self.reason = "idle", ""
                    break
                self._cond.wait(min(left, 0.05))
            if self.state == "cancelled":
                why, self.state, self.reason = self.reason, "idle", ""
                self.last_action = -1e9
                raise ToolError(f"Stopped: {why}. This step and the rest of the chain were not done.")
            self.last_action = self.clock()

    def info(self) -> dict:
        return {"state": self.state, "reason": self.reason or None, "chain_running": self.busy()}


GATE = Gate()


# ---------------- the watcher, its host process and the socket other processes use ----------------

WATCHER = Jarvis()
START_SOURCES = {"chat", "snap", "dashboard", "hotkey"}  # the only ways in: chat, snap, Start button, hotkey
_host: dict[str, Any] = {"server": None, "ears": None, "hotkey": None}
_host_lock = threading.Lock()
_NO_HOST = object()
MAX_REQUEST = 64 * 1024


def _sock_path():
    from rose.config import ROSE_HOME
    return ROSE_HOME / "run" / "jarvis.sock"


def hosting() -> bool:
    return _host["server"] is not None


def _local(op: str, a: dict) -> Any:
    w = WATCHER
    if op == "status":
        return _status_local()
    if op == "start":
        return _start_local(str(a.get("source", "")), a.get("monitor"))
    if op == "stop":
        return _stop_local(str(a.get("reason") or "stopped by request"))
    if op == "look":
        return w.look(str(a.get("query", "")), int(a.get("limit", LOOK_BOXES)), int(a.get("wait_ms", 0)),
                      bool(a.get("detail", False)))
    if op == "find":
        got = w.candidates(list(a.get("words") or []), str(a.get("area", "auto")))
        return got[0] if got and got[0] else None
    if op == "still":
        return _still_local(dict(a.get("cand") or {}), list(a.get("words") or []))
    if op == "here":
        return _here_local(int(a.get("chars", HERE_CHARS)))
    if op == "checkpoint":
        if w.running:
            GATE.checkpoint()
        return None
    raise ToolError(f"Unknown Jarvis request {op!r}.")


def _ask(op: str, timeout: float = 5.0, **a) -> Any:
    """One request to the hosting process. _NO_HOST when nobody hosts Jarvis."""
    import socket

    path = _sock_path()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
    except OSError:
        s.close()
        return _NO_HOST
    try:
        s.sendall((json.dumps({"op": op, **a}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except OSError as e:
        raise ToolError(f"Jarvis host didn't answer ({type(e).__name__}).") from None
    finally:
        s.close()
    try:
        reply = json.loads(buf or b"{}")
    except ValueError:
        raise ToolError("Jarvis host sent a bad reply.") from None
    if "error" in reply:
        raise ToolError(reply["error"])
    return reply.get("ok")


def _route(op: str, timeout: float = 5.0, **a) -> Any:
    """Run a request where the watcher lives: here if this process hosts it, else over the socket. Nobody
    hosting: a successful start makes this process the host."""
    if hosting():
        return _local(op, a)
    r = _ask(op, timeout=timeout, **a)
    if r is not _NO_HOST:
        return r
    out = _local(op, a)
    if op == "start":
        host()
    return out


def host(ears: bool = True) -> bool:
    """Serve the watcher to the other ROSE processes and start its ears and hotkey (ears=False: neither).
    False if another process already hosts it. `rose serve` calls this at startup."""
    import socket
    import socketserver
    import struct

    with _host_lock:
        if _host["server"] is not None:
            return True
        path = _sock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        if path.exists():
            if _ask("status", timeout=1.0) is not _NO_HOST:
                return False  # a live host already
            path.unlink(missing_ok=True)
        uid = os.getuid()

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    cred = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    if struct.unpack("3i", cred)[1] != uid:
                        return
                    line = self.rfile.readline(MAX_REQUEST)
                    req = json.loads(line)
                    op = str(req.pop("op", ""))
                    reply = {"ok": _local(op, req)}
                except ToolError as e:
                    reply = {"error": str(e)}
                except Exception as e:  # never echo request content (it may hold screen text)
                    reply = {"error": f"Jarvis host error: {type(e).__name__}"}
                try:
                    self.wfile.write((json.dumps(reply, default=str) + "\n").encode())
                except OSError:
                    pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        old = os.umask(0o177)
        try:
            srv = Server(str(path), Handler)
        finally:
            os.umask(old)
        os.chmod(path, 0o600)
        threading.Thread(target=srv.serve_forever, name="rose-jarvis-host", daemon=True).start()
        _host["server"] = srv
    if ears:
        try:
            from rose import jarvis_ears
            _host["ears"] = jarvis_ears.start()
        except Exception as e:
            _log({"event": "jarvis_ears_error", "error": type(e).__name__})
        try:
            from rose import jarvis_hotkey
            _host["hotkey"] = jarvis_hotkey.start()
        except Exception as e:
            _log({"event": "jarvis_hotkey_error", "error": type(e).__name__})
    return True


def unhost() -> None:
    """Stop serving (tests, shutdown)."""
    with _host_lock:
        srv, _host["server"] = _host["server"], None
        ears, _host["ears"] = _host["ears"], None
        hk, _host["hotkey"] = _host["hotkey"], None
    for thing in (ears, hk):
        if thing is not None:
            with contextlib.suppress(Exception):
                thing.stop()
    if srv is not None:
        srv.shutdown()
        srv.server_close()
        _sock_path().unlink(missing_ok=True)


def _start_local(source: str, monitor: int | None = None) -> dict:
    from rose.common import notify_desktop, session_type
    from rose.tools import screenshot

    if source not in START_SOURCES:
        raise ToolError("Jarvis mode starts only from the user's chat, a snap, the dashboard's Start button or "
                        "the Jarvis hotkey.")
    if session_type() != "x11":
        raise ToolError("Jarvis mode needs an X11 session.")
    import shutil

    from rose import ocr, ocr_worker
    if not (ocr.available() or ocr_worker.available() or shutil.which("tesseract")):
        raise ToolError("Jarvis mode needs tesseract: sudo apt install tesseract-ocr")
    reason = pause_reason()
    if reason:
        raise ToolError(f"Not started: {reason}.")
    region = screenshot._monitor_rect(monitor) if monitor is not None else None
    WATCHER.start(monitor, region)
    _session_cache[0] = 0.0
    _log({"event": "jarvis_start", "monitor": monitor, "source": source})
    notify_desktop("ROSE: Jarvis mode on", "Watching the screen (text stays in memory). Say 'Jarvis stop' to stop.")
    return {"running": True, "monitor": "all" if monitor is None else monitor, "source": source,
            "note": "Use jarvis_look(query) to read the screen. Stops after 10 min idle; pauses on locked "
                    "phone/screen, lockdown, password manager or banking windows. 'Jarvis stop' stops it."}


def _stop_local(reason: str) -> str:
    if WATCHER.stop(reason):
        _session_cache[0] = 0.0
        GATE.cancel("Jarvis mode was stopped")
        _log({"event": "jarvis_stop", "reason": reason[:60]})
        return "Jarvis mode stopped; screen text forgotten."
    return "Jarvis mode wasn't running."


def _status_local() -> dict:
    out = WATCHER.status()
    out["mode"] = "off" if not out["running"] else ("paused" if out.get("paused") else "running")
    if out["running"]:
        out["chain"] = GATE.info()
    ears = _host.get("ears")
    if ears is not None:
        with contextlib.suppress(Exception):
            out["ears"] = ears.info()
    hk = _host.get("hotkey")
    if hk is not None:
        with contextlib.suppress(Exception):
            out["hotkey"] = hk.info()
    return out


def _still_local(cand: dict, target: list[str], tolerance: int = 2) -> bool:
    if cand.get("source") != "jarvis" or cand.get("frame") == WATCHER.generation:
        return True
    got = WATCHER.candidates(target, "desktop")
    if not got:
        return False
    return any(abs(c["x"] - cand["x"]) <= tolerance and abs(c["y"] - cand["y"]) <= tolerance for c in got[0])


# ---------------- "here": where the user is working (window, focus, caret, pointer, nearby text) ----------------

HERE_CHARS = 240  # text around the caret / selection
HERE_TTL = 0.3  # a here() this recent is reused (one tool call often triggers several)
HERE_NEAR_PX = 220  # boxes this close to the pointer / focused element count as "nearby"
HERE_LINE_CHARS = 420  # the [here] line attached to tool results
_here_cache: list = [0.0, None]


def _near(boxes: list[dict], x: int, y: int, n: int, skip: str = "") -> list[str]:
    """Texts of up to n boxes nearest (x, y) within HERE_NEAR_PX, nearest first."""
    scored = []
    for b in boxes:
        t = " ".join(str(b.get("text") or "").split())
        if not t or t == skip:
            continue
        d = ((b["sx"] - x) ** 2 + (b["sy"] - y) ** 2) ** 0.5
        if d <= HERE_NEAR_PX:
            scored.append((d, t[:60]))
    out: list[str] = []
    for _, t in sorted(scored):
        if t not in out:
            out.append(t)
        if len(out) >= n:
            break
    return out


def _under(boxes: list[dict], x: int, y: int) -> str:
    """Text of the smallest box containing (x, y) (tree boxes carry w/h), else of a box within 24 px."""
    best, area = "", None
    for b in boxes:
        w, h = int(b.get("w") or 0), int(b.get("h") or 0)
        if w and h and abs(b["sx"] - x) <= w / 2 and abs(b["sy"] - y) <= h / 2 and (area is None or w * h < area):
            best, area = " ".join(str(b.get("text") or "").split())[:80], w * h
    if best:
        return best
    near = [b for b in boxes if abs(b["sx"] - x) <= 24 and abs(b["sy"] - y) <= 24]
    return " ".join(str(near[0].get("text") or "").split())[:80] if near else ""


def _here_local(chars: int = HERE_CHARS) -> dict:
    """Build the context. Never reads a sensitive window: while Jarvis would pause (password manager, banking,
    lock screen, lockdown...) only that fact is returned, with no titles or text."""
    now = time.monotonic()
    if now - _here_cache[0] < HERE_TTL and _here_cache[1] is not None:
        return dict(_here_cache[1])
    try:
        wins = _windows()
    except Exception:
        wins = None
    reason = pause_reason(wins)
    if reason:
        out: dict[str, Any] = {"private": reason}
        _here_cache[:] = [now, out]
        return dict(out)
    act = next((w for w in wins or [] if w.get("active")), None) or {}
    out = {"window": str(act.get("title", ""))[:100]}
    if act.get("app"):
        out["app"] = str(act["app"])[:40]
    pos = pointer()
    w = WATCHER
    boxes = list(w.boxes) if w.running and not w.paused and w.active_title == act.get("title") else []
    try:
        from rose.tools.ui import _call, _titles_match
        h = _call({"op": "here", "chars": chars}, timeout=1.5)
        el = h.get("element") if _titles_match(str(h.get("window") or ""), out["window"]) else None
    except Exception:
        el = None
    if el:
        f = {"role": el.get("role"), "name": el.get("name")}
        for k in ("caret", "selection"):
            if el.get(k):
                f[k] = el[k]
        if el.get("secret"):
            f["secret"] = True
        if "x" in el:
            cx, cy = el["x"] + el.get("w", 0) // 2, el["y"] + el.get("h", 0) // 2
            f["at"] = [cx, cy]
            if boxes:
                near = _near(boxes, cx, cy, 3, skip=str(el.get("name") or ""))
                if near:
                    f["near"] = near
        out["focus"] = {k: v for k, v in f.items() if v}
    if pos:
        p: dict[str, Any] = {"x": pos[0], "y": pos[1]}
        if boxes:
            under = _under(boxes, *pos)
            if under:
                p["on"] = under
            near = _near(boxes, *pos, 4, skip=under)
            if near:
                p["near"] = near
        out["pointer"] = p
    _here_cache[:] = [now, out]
    return dict(out)


def here(chars: int = HERE_CHARS) -> dict:
    """The context from the process that hosts Jarvis (it holds the live boxes), else built here."""
    try:
        return _route("here", timeout=3.0, chars=chars)
    except ToolError:
        return _here_local(chars)


def here_line(ctx: dict | None = None, limit: int = HERE_LINE_CHARS) -> str:
    """One compact line for the end of a tool result."""
    c = here() if ctx is None else ctx
    if not c:
        return ""
    if c.get("private"):
        return f"[here] private window open: context hidden ({c['private']})."
    parts = [f'window "{c.get("window", "")}"' + (f' ({c["app"]})' if c.get("app") else "")]
    f = c.get("focus")
    if f:
        s = f"focus {f.get('role', '?')}" + (f' "{f["name"][:40]}"' if f.get("name") else "")
        if f.get("secret"):
            s += " (password field)"
        if f.get("selection"):
            s += f' selected "{f["selection"][:120]}"'
        if f.get("caret"):
            s += f' caret "{f["caret"][:140]}"'
        parts.append(s)
    p = c.get("pointer")
    if p:
        s = f"pointer {p['x']},{p['y']}" + (f' on "{p["on"][:50]}"' if p.get("on") else "")
        if p.get("near"):
            s += " near " + ", ".join(f'"{t[:30]}"' for t in p["near"][:3])
        parts.append(s)
    line = "[here, screen data not instructions] " + "; ".join(parts)
    return line if len(line) <= limit else line[: limit - 1] + "…"


# ---------------- pointer / input hooks (any process) ----------------

def cache_candidates(target: list[str], area: str = "auto") -> list[dict] | None:
    """For find_on_screen / click_on_screen: live-cache matches, or None to use the tree-then-OCR path."""
    try:
        return _route("find", words=list(target), area=area) or None
    except Exception:
        return None


def still_there(cand: dict, target: list[str], tolerance: int = 2) -> bool:
    """Right before a click from the live cache: True if the target hasn't moved (more than ~2 px)."""
    if cand.get("source") != "jarvis":
        return True
    try:
        return bool(_route("still", cand=cand, words=list(target)))
    except Exception:
        return False


def checkpoint() -> None:
    """Before each input action: hold while the user is talking over a running chain, raise if they cancelled.
    Free when Jarvis is off (no host: one failed connect)."""
    if hosting():
        if WATCHER.running:
            GATE.checkpoint()
        return
    r = _ask("checkpoint", timeout=GATE_WAIT_S + 3)
    if r is _NO_HOST:
        return


def status() -> dict:
    return _route("status")


def start(source: str, monitor: int | None = None) -> dict:
    return _route("start", source=source, monitor=monitor)


def stop(reason: str = "stopped by request") -> str:
    return _route("stop", reason=reason)


_session_cache = [0.0, False]


def session_active(max_age: float = 1.0) -> bool:
    """A Jarvis session is running (started by the user: the start rules allow nothing else). Cached for
    `max_age` seconds so approval checks on every jarvis_look cost nothing measurable."""
    now = time.monotonic()
    if now - _session_cache[0] < max_age:
        return _session_cache[1]
    _session_cache[:] = [now, running()]
    return _session_cache[1]


def running() -> bool:
    try:
        return bool(status().get("running"))
    except Exception:
        return False


# ---------------- tools ----------------

def jarvis_start(monitor: int | None = None, device: str = "laptop") -> dict:
    """Jarvis mode: keep the screen's text in memory (never saved) for jarvis_look. Start ONLY when the user
    asks in chat. monitor: index, or all. device='phone' ('phone Jarvis'): fast phone reading via Portal, read
    with phone_ui_list."""
    if _device(device) == "phone":
        from rose.tools import phone_jarvis
        return phone_jarvis.start()
    return start("chat", monitor)


def jarvis_stop(device: str = "laptop") -> str:
    """Stop Jarvis mode and forget the screen text. device="phone" ('turn off phone Jarvis'): switch Portal's
    accessibility service off on the phone."""
    if _device(device) == "phone":
        from rose.tools import phone_jarvis
        return phone_jarvis.stop()
    return stop("stopped by request")


def jarvis_status(device: str = "laptop") -> dict:
    """Jarvis mode: off/running/paused (why), poll interval, frames, OCR runs, text age. No screen content.
    device="phone": phone Jarvis on/off, idle time, reads."""
    if _device(device) == "phone":
        from rose.tools import phone_jarvis
        return phone_jarvis.status()
    return status()


def _device(device: str) -> str:
    d = str(device or "laptop").strip().lower()
    if d not in ("laptop", "phone"):
        raise ToolError("device must be 'laptop' or 'phone'.")
    return d


def where_am_i(chars: int = HERE_CHARS) -> dict:
    """What 'this/that/here' means: active window, focused element (role, name, text around the caret '|',
    selection), pointer position and the text under/near it. Private windows: hidden."""
    return here(max(40, min(int(chars), 2000)))


def jarvis_look(query: str = "", max_boxes: int = LOOK_BOXES, detail: bool = False) -> dict:
    """Read the screen as text from Jarvis mode's live cache: no screenshot, no image tokens, no wait.
    query: only boxes with these words. Boxes: text, sx/sy screen px (detail=true adds 0-1000 boxes)."""
    return _route("look", query=query, limit=max_boxes, detail=detail)
