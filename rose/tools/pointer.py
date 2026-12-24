"""Find something on screen by its text and click it: the precise way to aim the mouse.

Vision models guess coordinates badly (measured 150-1100 px off on this laptop), so ROSE locates targets
itself: first in the accessibility tree of the active window (exact boxes), then with OCR word boxes
on the active window. One match is clicked; several are listed so the caller can pick one;
none is an error (then: take_screenshot, or mouse_click with coordinates).

Speed (BENCHMARKS.md, section 6): the tree is asked for names first and positions only for the matches; OCR runs
only when the tree has no match, on the window's pixels straight from memory, and re-reads only what changed; the
fixed waits are replaced by checks: the target is where it was a moment before the press (same pixels, or the
same element box), the pointer really is on it, and a target that isn't there yet right after a click is waited for.
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import threading
from io import BytesIO
from typing import Literal

from rose.common import ToolError
from rose.tools import screenshot

_WORD = re.compile(r"[\w@#.+-]+", re.UNICODE)


def _norm(s: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(s or "")]


def _score(target: list[str], cand: list[str]) -> float:
    """1.0 exact phrase, 0.9 phrase inside, else fuzzy similarity of the joined text."""
    if not target or not cand:
        return 0.0
    if cand == target:
        return 1.0
    n = len(target)
    if any(cand[i:i + n] == target for i in range(len(cand) - n + 1)):
        return 0.9 if len(cand) <= n + 3 else 0.75
    return difflib.SequenceMatcher(None, " ".join(target), " ".join(cand)).ratio() * 0.85


def _tree_candidates(target: list[str], everywhere: bool = False) -> list[dict]:
    """Elements whose name matches `target`. Two small requests instead of every element's box: all visible names,
    then role and position of the ones that match. Layout containers are only looked at when nothing else does."""
    global _tree_names
    try:
        from rose.tools.ui import _call

        out: list[dict] = []
        for containers in (False, True):
            got = _call({"op": "names", "all": everywhere, "containers": containers}, timeout=20)
            names = got.get("names", [])
            if not containers and not everywhere:
                _tree_names = len(names)
            scored = [(sc, i) for i, n in enumerate(names) if (sc := _score(target, _norm(n))) >= 0.75]
            if not scored:
                continue
            scored.sort(key=lambda t: (-t[0], t[1]))
            by_index = {i: sc for sc, i in scored[:MAX_LOCATE]}
            els = _call({"op": "locate", "gen": got["gen"], "idx": list(by_index)}, timeout=20).get("elements", [])
            for b in els:
                sc = by_index[b["i"]]
                if sc < 0.9 and not b.get("actionable"):  # plain text must match closely; controls may contain it
                    continue
                sc += 0.05 if b.get("actionable") else 0  # prefer the button over its label
                where = f" in '{b['window']}'" if everywhere and b.get("window") else ""
                out.append({"text": b["name"][:80], "source": f"tree:{b['role']}{where}", "x": b["x"], "y": b["y"],
                            "score": sc, "ref": (got["gen"], b["i"])})
            if out:
                break
        return out
    except Exception:
        return []


MAX_LOCATE = 60  # positions asked for at most this many matching names
_tree_names = 0  # named elements the active window's tree had at the last lookup (few = an app without a tree)


# One thread per tesseract: two OCR passes run side by side here, and tesseract's OpenMP threads oversubscribe the
# CPU badly (a 2 s pass took 18 s); single-threaded it is about as fast on its own.
_OCR_ENV = {**os.environ, "OMP_THREAD_LIMIT": "1"}


_TSV_CACHE_S = 30.0
_tsv_cache: dict[str, tuple[float, str]] = {}


def _tsv_cached(gray, procs: list | None, prescaled: float = 1.0) -> str:
    """Sparse-OCR TSV of `gray`, reused while the very same pixels come back (find then click, or a retry):
    a ~5 ms digest instead of a 1-3 s tesseract run."""
    import hashlib
    import time

    key = hashlib.blake2b(gray.tobytes(), digest_size=16).hexdigest() + f"{gray.size}"
    now = time.monotonic()
    hit = _tsv_cache.get(key)
    if hit and now - hit[0] < _TSV_CACHE_S:
        return hit[1]
    from rose import ocr
    tsv = ocr.tsv(gray, prescaled)  # RapidOCR (rose/ocr.py); None = tesseract below
    if tsv is not None:
        if tsv.count("\n") > 2:
            if len(_tsv_cache) >= 6:
                _tsv_cache.clear()
            _tsv_cache[key] = (now, tsv)
        return tsv
    buf = BytesIO()
    gray.save(buf, format="PNG", compress_level=1)
    proc = subprocess.Popen(["tesseract", "stdin", "stdout", "--psm", "11", "-l", "eng", "tsv"], env=_OCR_ENV,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if procs is not None:
        procs.append(proc)
    try:
        out, _ = proc.communicate(buf.getvalue(), timeout=40)
    except subprocess.TimeoutExpired:
        proc.kill()
        out = b""
    tsv = out.decode(errors="replace")
    if tsv.strip():
        if len(_tsv_cache) >= 6:
            _tsv_cache.clear()
        _tsv_cache[key] = (now, tsv)
    return tsv


_ocr_frame: tuple | None = None  # (image, screen offset) the last OCR read, to compare the target's pixels with


def _grab_area(rect) -> tuple:
    """(RGB image, screen offset) of a screen rectangle (None = everything), straight from memory; (None, (0, 0))
    when the screen can't be captured."""
    from rose import jarvis

    got = jarvis.fast_grab(rect)
    if got is not None:
        return jarvis.as_rgb(got[0]), got[1]
    img = screenshot._grab_x11()
    if img is None or rect is None:
        return img, (0, 0)
    x0, y0, x1, y1 = screenshot._clamp(img, rect)
    return img.crop((x0, y0, x1, y1)), (x0, y0)


def _patch(frame: tuple | None, x: int, y: int, r: int):
    """The square of radius `r` around screen (x, y) in a frame, with the point's position in it, or None."""
    if frame is None or frame[0] is None:
        return None
    img, (ox, oy) = frame
    x0, y0 = max(0, x - ox - r), max(0, y - oy - r)
    x1, y1 = min(img.width, x - ox + r + 1), min(img.height, y - oy + r + 1)
    if x1 - x0 < 12 or y1 - y0 < 12:
        return None
    return img.crop((x0, y0, x1, y1)), (x - ox - x0, y - oy - y0), (ox + x0, oy + y0)


def _ocr_rows(area: str, procs: list | None = None) -> tuple[list[list[dict]], int, int, str]:
    """OCR word boxes of `area`, grouped into screen rows (left to right): (rows, offset x, offset y, label)."""
    from rose import ocr

    rect, label = screenshot.resolve_area(area)
    img, (ox, oy) = _grab_area(rect)
    if img is None:
        raise ToolError("Can't capture the screen for OCR (X11 only).")
    global _ocr_frame
    _ocr_frame = (img, (ox, oy))
    # tesseract reads small UI text far better enlarged; RapidOCR doesn't need it
    scale = 2 if img.width <= 2000 and not ocr.available() else 1
    gray = img.convert("L")
    if scale > 1:
        gray = gray.resize((gray.width * scale, gray.height * scale))
    tsv = _tsv_cached(gray, procs, scale)
    words = []
    for row in tsv.splitlines()[1:]:
        f = row.split("\t")
        if len(f) < 12 or not _norm(f[11]) or float(f[10] or -1) < 30:  # skip "|", ">" and other non-words
            continue
        left, top, w, h = (int(v) / scale for v in f[6:10])
        words.append({"t": f[11].strip(), "x0": left, "y0": top, "x1": left + w, "y1": top + h})
    # Rows by geometry (sparse OCR splits a label like "Debug Console" into separate blocks): same row when the
    # vertical centres are within half a word height; a phrase continues while the gap is under ~1.2 heights.
    words.sort(key=lambda w: ((w["y0"] + w["y1"]) / 2, w["x0"]))
    rows: list[list[dict]] = []
    for w in words:
        cy, h = (w["y0"] + w["y1"]) / 2, w["y1"] - w["y0"]
        row = next((r for r in rows if abs((r[0]["y0"] + r[0]["y1"]) / 2 - cy) <= max(4, h * 0.5)), None)
        (row.append(w) if row is not None else rows.append([w]))
    for ws in rows:
        ws.sort(key=lambda w: w["x0"])
    return rows, ox, oy, label


def _wide_gap(a: dict, b: dict) -> bool:
    """A gap between two words on a row wider than ~1.2 word heights: they belong to different labels."""
    return b["x0"] - a["x1"] > 1.2 * max(a["y1"] - a["y0"], b["y1"] - b["y0"])


def ocr_phrases(area: str = "active_window") -> list[dict]:
    """Every label OCR reads in `area`: [{text, x, y}] with screen-pixel centres, top to bottom."""
    rows, ox, oy, _ = _ocr_rows(area)
    out = []
    for ws in rows:
        start = 0
        for i in range(1, len(ws) + 1):
            if i == len(ws) or _wide_gap(ws[i - 1], ws[i]):
                span = ws[start:i]
                x0, y0 = min(w["x0"] for w in span), min(w["y0"] for w in span)
                x1, y1 = max(w["x1"] for w in span), max(w["y1"] for w in span)
                out.append({"text": " ".join(w["t"] for w in span), "x": round(ox + (x0 + x1) / 2),
                            "y": round(oy + (y0 + y1) / 2)})
                start = i
    return sorted(out, key=lambda p: (p["y"], p["x"]))


def _ocr_candidates(target: list[str], area: str, procs: list | None = None) -> tuple[list[dict], str]:
    """OCR word boxes matching `target`. `procs` (optional) collects the tesseract process so a caller that no
    longer needs the result can kill it."""
    rows, ox, oy, label = _ocr_rows(area, procs)
    out = []
    n = len(target)
    for ws in rows:
        for i in range(len(ws)):
            for j in range(i + 1, min(len(ws), i + n + 1) + 1):
                span = ws[i:j]
                if j - i > 1 and _wide_gap(span[-2], span[-1]):
                    break  # gap too wide: a different label
                sc = _score(target, _norm(" ".join(w["t"] for w in span)))
                if sc >= 0.8:
                    x0, y0 = min(w["x0"] for w in span), min(w["y0"] for w in span)
                    x1, y1 = max(w["x1"] for w in span), max(w["y1"] for w in span)
                    out.append({"text": " ".join(w["t"] for w in span)[:80], "source": "ocr",
                                "x": round(ox + (x0 + x1) / 2), "y": round(oy + (y0 + y1) / 2),
                                "box": (ox + x0, oy + y0, ox + x1, oy + y1),
                                "score": sc - 0.01 * (j - i)})  # tighter span wins ties
    if not out:
        out = _joined_candidates(target, rows, ox, oy)
    global _ocr_frame
    for c in out:
        c["seen"] = _patch(_ocr_frame, c["x"], c["y"], SEEN_RADIUS)
    _ocr_frame = None  # only the small squares around the matches are kept
    return out, label


def _joined_candidates(target: list[str], rows: list[list[dict]], ox: int, oy: int) -> list[dict]:
    """Labels OCR glued to the text before them ('chatMute 3' for a Mute 3 button next to a chat line). The target
    must begin at a word or a capital and end where a word ends; its box is its share of the letters."""
    want = "".join(target)
    out = []
    if len(want) < 3:
        return out
    for ws in rows:
        chars = []  # (character, starts a word or capital, ends a word, x0, x1, word)
        for w in ws:
            t = w["t"]
            step = (w["x1"] - w["x0"]) / max(1, len(t))
            for k, ch in enumerate(t):
                if ch.isalnum():
                    starts = k == 0 or not t[k - 1].isalnum() or (ch.isupper() and t[k - 1].islower())
                    ends = k == len(t) - 1 or not t[k + 1].isalnum()
                    chars.append((ch.lower()[0], starts, ends, w["x0"] + k * step, w["x0"] + (k + 1) * step, w))
        text = "".join(c[0] for c in chars)
        at = text.find(want)
        while at >= 0:
            span = chars[at:at + len(want)]
            words = [span[0][5], *(b[5] for a, b in zip(span, span[1:], strict=False) if b[5] is not a[5])]
            if span[0][1] and span[-1][2] and not any(_wide_gap(a, b) for a, b in zip(words, words[1:], strict=False)):
                x0, x1 = span[0][3], span[-1][4]
                y0, y1 = min(w["y0"] for w in words), max(w["y1"] for w in words)
                out.append({"text": " ".join(target)[:80], "source": "ocr", "x": round(ox + (x0 + x1) / 2),
                            "y": round(oy + (y0 + y1) / 2), "box": (ox + x0, oy + y0, ox + x1, oy + y1), "score": 0.85})
            at = text.find(want, at + 1)
    return out


def _ocr_sure(words: list[str], area: str) -> tuple[list[dict], str]:
    """OCR matches in `area`. No match in a read that was put together from parts: read it all once before saying so
    (a part can join a label to its neighbour)."""
    from rose import ocr

    out, label = _ocr_candidates(words, area)
    if not out and ocr.from_parts():
        ocr.forget()
        out, label = _ocr_candidates(words, area)
    return out, label


def _overlaps(a: dict, b: dict) -> bool:
    """Two OCR phrases that share words on screen ('Archive' and 'Archive Forward' of one toolbar)."""
    p, q = a.get("box"), b.get("box")
    return bool(p and q) and min(p[2], q[2]) - max(p[0], q[0]) > 1 and min(p[3], q[3]) - max(p[1], q[1]) > 1


def _dedupe(cands: list[dict]) -> list[dict]:
    cands.sort(key=lambda c: -c["score"])
    kept: list[dict] = []
    for c in cands:
        if any(_overlaps(c, k) for k in kept):
            continue  # the same words again with a neighbour attached: not another place
        if all(abs(c["x"] - k["x"]) > 12 or abs(c["y"] - k["y"]) > 12 for k in kept):
            kept.append(c)
    best = kept[0]["score"] if kept else 0
    return [c for c in kept if c["score"] >= best - 0.12][:8]  # only the close contenders


def _find(target: str, area: str) -> tuple[list[dict], str]:
    words = _norm(target)
    if not words:
        raise ToolError("Say what to find: the visible text of the button, link, tab or field.")
    # Jarvis mode on: its live OCR boxes answer at once (no new grab, no tesseract). None = off, paused or the
    # screen changed and is still being read: then the usual tree-then-OCR path below.
    from rose import jarvis

    live = jarvis.cache_candidates(words, area)
    if live:
        return _dedupe(live), "Jarvis live OCR of the screen"
    # Named controls first (exact boxes, and icons like a player's Pause are named there): the active window's
    # tree, then every visible window's tree (e.g. the other monitor). OCR only after that: it also reads words
    # inside documents and chats, so it would find "Pause" in a sentence before the real button. An active window
    # without a tree is read by OCR before other windows are searched: what is in front is what is meant.
    # One after the other: OCR used to start at the same time "just in case", but a started read can't be
    # cancelled, so every tree hit left 1-2 s of four busy cores behind and the next OCR waited for all of them.
    tree = _tree_candidates(words)
    if tree:
        return _dedupe(tree), "accessibility tree of the active window"
    bare = _tree_names < 5
    ocr, label = _ocr_sure(words, area) if bare or area != "auto" else ([], "")
    if ocr or area != "auto":
        return _dedupe(ocr), f"OCR of {label}"
    tree = _tree_candidates(words, everywhere=True)
    if tree:
        return _dedupe(tree), "accessibility trees of all visible windows"
    if not bare:
        ocr, label = _ocr_sure(words, area)
        if ocr:
            return _dedupe(ocr), f"OCR of {label}"
    ocr, label = _ocr_sure(words, "desktop")
    return _dedupe(ocr), f"OCR of {label}"


def screen_elements(max_elements: int = 80) -> dict:
    """Clickable elements of the active window with exact screen boxes (named or not), for picking icons
    visually: the phone app numbers them on a screenshot and asks a vision model which one is meant."""
    from rose.tools.ui import _call

    els = _call({"op": "boxes", "unnamed": True}, timeout=15).get("elements", [])
    els = [e for e in els if e.get("actionable") and 8 <= e["w"] <= 400 and 8 <= e["h"] <= 200]
    els.sort(key=lambda e: e["w"] * e["h"])  # small controls (icons) first
    out = [{"x": e["x"], "y": e["y"], "w": e["w"], "h": e["h"], "role": e["role"], "name": e["name"][:40]}
           for e in els[:max(5, min(max_elements, 150))]]
    return {"elements": out, "count": len(out)}


def find_on_screen(target: str, area: Literal["auto", "active_window", "desktop"] = "auto") -> dict:
    """Where visible text is on screen (button, link, tab, label): exact screen coordinates. Tree first, then OCR."""
    cands, how = _find(target, area)
    return {"found": len(cands), "searched": how,
            "note": "x/y are SCREEN pixels: use click_on_screen(target, pick=N, button='left'|'none') or "
                    "mouse_click/mouse_move with coords='screen'.",
            "matches": [{"n": i + 1, "text": c["text"], "x": c["x"], "y": c["y"], "via": c["source"]}
                        for i, c in enumerate(cands)]}


def click_on_screen(target: str, button: Literal["left", "right", "middle", "none"] = "left", clicks: int = 1,
                    pick: int = 0, area: Literal["auto", "active_window", "desktop"] = "auto") -> str:
    """Click visible text ("Send", a tab or link name) at its exact position (tree, else OCR, all monitors).
    button='none' = hover. Several matches: lists them; call again with pick=N."""
    from rose import clickcheck, effects
    from rose.tools import input as inp

    inp._check()
    c = _choose(target, area, pick)
    if button != "none":
        # Right before the click: is the target still where it was found? The screen was still moving (page
        # loading, animation, popup fading)? Wait until it settles around the target, find it again and retry
        # once, instead of refusing straight away.
        try:
            _verify_target(c, _norm(target))
        except _Unsettled:
            _wait_settled(c["x"], c["y"])
            c = _choose(target, area, pick)
            try:
                _verify_target(c, _norm(target))
            except _Unsettled as e:
                raise ToolError(f"{e} (still changing after waiting {SETTLE_MAX_S:g} s for it to settle). "
                                "Nothing was clicked.") from None
    inp._move(c["x"], c["y"])
    if button == "none":
        return f"Moved the mouse to '{c['text']}' at screen ({c['x']}, {c['y']}) [found via {c['source']}]. Not clicked."
    # Aimed by OCR (not an exact tree box): afterwards report whether the click did anything.
    checked = c["source"] in ("ocr", "jarvis")
    hover = None
    if checked and not effects.reporting():  # else the [after] line says it
        inp.time.sleep(HOVER_PAINT_S)  # let hover styling show so it isn't mistaken for the click's effect
        hover = _grab_around(c)
    inp._click(button, clicks, at=(c["x"], c["y"]))
    effect = clickcheck.watch(hover, lambda: _grab_around(c), c["x"], c["y"], EFFECT_WAIT_S) if hover else None
    if checked:
        _reread_soon(area)
    out = (f"{button.capitalize()}-clicked '{c['text']}' at screen ({c['x']}, {c['y']}) [found via {c['source']}]."
           + clickcheck.effect_note(effect))
    if effects.reporting():
        return out  # the [after] line names the active window
    act = inp._active()
    return out + (f" Active window now: '{act['title'][:80]}'." if act else "")


EFFECT_WAIT_S = 0.3  # after an OCR-aimed click, watch at most this long for something to change
HOVER_PAINT_S = 0.03
SETTLE_MAX_S = 2.0  # a moving target: wait at most this long for the area around it to stop changing
SETTLE_STEP_S = 0.04
APPEAR_S = 1.0  # a target missing right after a click (menu or page still opening): keep looking this long
AFTER_CLICK_S = 2.0  # ... when ROSE clicked at most this long ago
SAME_SHARE = 0.01  # more of those pixels changed: read the spot again (another short label is only ~2%)
SEEN_RADIUS = 28  # px around the target that must look the same as when it was found


class _Unsettled(ToolError):
    """The target moved or its area changed just before the click: worth one retry once the screen settles."""


def _choose(target: str, area: str, pick: int) -> dict:
    import time

    from rose.tools import input as inp

    cands, how = _find(target, area)
    end = time.monotonic() + APPEAR_S
    while not cands and time.monotonic() < end and time.monotonic() - inp._last_click < AFTER_CLICK_S + APPEAR_S:
        time.sleep(0.06)  # just clicked: the menu, dialog or page with this target may still be opening
        cands, how = _find(target, area)
    if not cands:
        raise ToolError(f"'{target}' isn't visible on screen ({how}). Check with take_screenshot "
                        "(include_image=false for text), scroll, or open the right window first. Nothing was clicked.")
    if len(cands) > 1 and not pick:
        listing = "; ".join(f"{i + 1}) '{c['text']}' at ({c['x']}, {c['y']})" for i, c in enumerate(cands))
        raise ToolError(f"'{target}' matches {len(cands)} places ({how}): {listing}. Nothing was clicked: call "
                        "again with pick=N (top-to-bottom order isn't guaranteed; use the coordinates).")
    if pick and not 1 <= pick <= len(cands):
        raise ToolError(f"pick must be 1-{len(cands)}.")
    return cands[(pick or 1) - 1]


def _grab_around(c: dict) -> tuple | None:
    """(frame, offset) of the active window (where an OCR target was found), or of the whole screen."""
    from rose import jarvis

    rect = jarvis.active_geometry()
    if rect is None or not (rect[0] <= c["x"] < rect[0] + rect[2] and rect[1] <= c["y"] < rect[1] + rect[3]):
        rect = None
    img, off = _grab_area(rect)
    return (img, off) if img is not None else None


def _look(x: int, y: int, r: int) -> tuple | None:
    """The square around screen (x, y) as it is now (see _patch)."""
    return _patch(_grab_area((x - r, y - r, 2 * r + 1, 2 * r + 1)), x, y, r)


def _wait_settled(x: int, y: int, timeout: float = SETTLE_MAX_S) -> bool:
    """Wait until two looks in a row show the same pixels around (x, y). False on timeout."""
    import time

    from rose import clickcheck

    end = time.monotonic() + timeout
    prev = _look(x, y, SEEN_RADIUS)
    while time.monotonic() < end:
        time.sleep(SETTLE_STEP_S)
        cur = _look(x, y, SEEN_RADIUS)
        if prev is None or cur is None:
            return False
        if clickcheck.area_stable(prev[0], cur[0], *cur[1]):
            return True
        prev = cur
    return False


def _verify_target(c: dict, words: list[str]) -> None:
    """Right before a click: the target must still be where it was found.

    Tree: the element's box is asked again (one cheap call). OCR: the pixels around it must be the ones that were
    read; if they changed, a fresh OCR of a small crop must find the text at the same spot. OCR and Jarvis targets
    must also not be blank. config click_preview_ms > 0 shows a ring on OCR targets first (off by default)."""
    from rose import clickcheck, jarvis
    from rose.config import load_config

    if c["source"].startswith("tree:"):
        return _verify_element(c)
    if c["source"] not in ("ocr", "jarvis"):
        return None
    x, y = c["x"], c["y"]
    preview = int(load_config(copy=False).get("click_preview_ms", 0) or 0)
    first = c.get("seen") or _look(x, y, SEEN_RADIUS)
    if preview > 0:
        jarvis.show_ring(x, y, ms=min(preview, 2000))
    if c["source"] == "jarvis":
        if not jarvis.still_there(c, words):
            raise _Unsettled(f"'{c['text']}' moved on screen before the click")
    now = _look(x, y, SEEN_RADIUS)
    if first is None or now is None:
        return None
    if c["source"] == "ocr" and not clickcheck.area_stable(first[0], now[0], *now[1], share=SAME_SHARE):
        frame = _grab_area((x - 260, y - 70, 521, 141))
        fresh = clickcheck.relocate_ocr(frame[0], {**c, "x": x - frame[1][0], "y": y - frame[1][1]}, words)
        if fresh is not None:
            fresh = {**fresh, "x": fresh["x"] + frame[1][0], "y": fresh["y"] + frame[1][1]}
        if clickcheck.moved(c, fresh, RELOCATE_TOLERANCE):
            where = "isn't there any more" if fresh is None else f"moved to ({fresh['x']}, {fresh['y']})"
            raise _Unsettled(f"'{c['text']}' {where}")
        first, now = now, _look(x, y, SEEN_RADIUS)  # it is there but looks different: is it still changing?
        if now is None:
            return None
    check = clickcheck.inspect_target(first[0], now[0], *now[1])
    if not check["ok"]:
        if "changed" in check["why"]:
            raise _Unsettled(f"Not clicking '{c['text']}': {check['why']}")
        raise ToolError(f"Not clicking '{c['text']}': {check['why']}. Nothing was clicked.")
    return None


def _verify_element(c: dict) -> None:
    """A tree target: same element, still showing, in the same place."""
    if "ref" not in c:
        return
    from rose import clickcheck
    from rose.tools.ui import _call

    gen, i = c["ref"]
    try:
        els = _call({"op": "locate", "gen": gen, "idx": [i]}, timeout=3).get("elements", [])
    except ToolError:
        return  # another lookup replaced the list, or the helper restarted: the box is milliseconds old anyway
    if not els:
        raise _Unsettled(f"'{c['text']}' isn't there any more")
    if clickcheck.moved(c, els[0], RELOCATE_TOLERANCE):
        raise _Unsettled(f"'{c['text']}' moved to ({els[0]['x']}, {els[0]['y']})")


RELOCATE_TOLERANCE = 3  # px: a fresh crop OCR may round the centre by a pixel or two

_reread = threading.Lock()


def _reread_soon(area: str) -> None:
    """After an OCR-aimed click, read what the click changed in the background: the next click in this window then
    finds its text ready. Same rules as every screen read (jarvis.pause_reason), one at a time, memory only."""
    from rose import jarvis, ocr

    if not ocr.available() or not _reread.acquire(blocking=False):
        return

    def work():
        import time
        try:
            time.sleep(0.35)
            if jarvis.pause_reason() is None:
                _ocr_rows("active_window" if area == "auto" else area)
        except Exception:
            pass
        finally:
            _reread.release()

    threading.Thread(target=work, name="rose-reread", daemon=True).start()
