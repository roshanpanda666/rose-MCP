"""What an action did, attached to its result: the active window afterwards, windows that opened or closed, and
where the screen visibly changed. With that in the result, Claude needs no follow-up screenshot or read just to
learn whether a click, keypress or window move worked.

How: one small snapshot before the action (active window, window list, a 5-bit thumbnail of the whole screen
through the fast mss grab, ~15-35 ms), then the same look repeated after it until a change shows and the screen is
still again (0.4 s at most when nothing changes). The thumbnails are compared on a grid; changed cells are merged into
one box, reported in screen pixels with the window and monitor it falls in. Nothing is saved or logged.

Only the outermost call observes (run_steps reports once for the whole batch). Off with config
action_effects = false.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from rose.config import load_config

ACTIONS = {
    "click_on_screen", "mouse_click", "mouse_drag", "click_here", "click_mark", "scroll", "type_text", "press_keys",
    "ui_click", "ui_fill", "focus_window", "open_app", "open_url", "open_path", "close_window", "move_window",
    "arrange_window", "minimize_window", "resize_window", "tile_windows", "workspace",
}
STEP_S = 0.02  # between looks (each look takes ~15-35 ms itself)
SMALL_S = 0.06  # a small change alone: keep looking this long after the action
SETTLE_S = 0.15  # still moving this long after the first change (video, animation): describe it as it is
LATE_S = 0.4  # nothing changed: give up after this long (page loads, menus that animate in)
GRID = 16  # thumbnail split into GRID x GRID/2 cells for "where did it change"
CELL_SHARE = 0.02  # a cell counts as changed when this share of its pixels moved


def enabled() -> bool:
    try:
        return bool(load_config().get("action_effects", True))
    except Exception:
        return True


def _thumb():
    """(5-bit thumbnail Evidence, (screen x, y) offset) of the whole screen, or (None, (0, 0))."""
    from rose import jarvis

    try:
        got = jarvis.fast_grab(None)
        if got is None:
            from rose.tools import screenshot
            img = screenshot._grab_x11()
            return (jarvis.visual_evidence(img) if img is not None else None), (0, 0)
        img, off = got
        return jarvis.visual_evidence(img), off
    except Exception:
        return None, (0, 0)


# Where the running action clicked, and what that spot looked like just before the press. The thumbnail is too coarse
# for a ticked box or a pressed button; a full-resolution look at the clicked spot sees those, in the next frame.
_spot = threading.local()
SPOT_RADIUS = 40


def note_click(x: int, y: int) -> None:
    """Called right before a press (after the hover styling showed): remember how the spot looks now."""
    from rose.tools import pointer
    try:
        _spot.before = (x, y, pointer._look(x, y, SPOT_RADIUS))
    except Exception:
        _spot.before = None


def _spot_changed() -> bool:
    from rose import clickcheck
    from rose.tools import pointer

    got = getattr(_spot, "before", None)
    if not got or got[2] is None:
        return False
    x, y, was = got
    now = pointer._look(x, y, SPOT_RADIUS)
    return now is not None and not clickcheck.area_stable(was[0], now[0], *now[1], radius=SPOT_RADIUS, share=SPOT_SHARE)


SPOT_SHARE = 0.01  # share of the spot's pixels that must differ (a blinking caret is ~0.4%)


def snapshot() -> dict:
    from rose.tools import apps

    try:
        wins = apps.list_windows()
    except Exception:
        wins = []
    ev, off = _thumb()
    return {"wins": wins, "ev": ev, "off": off, "t": time.monotonic()}


def changed_box(before, after, off: tuple[int, int] = (0, 0)) -> tuple[int, int, int, int, int] | None:
    """(x0, y0, x1, y1, cells) in screen px around every changed grid cell, or None when nothing changed."""
    from PIL import ImageChops

    from rose.jarvis import DELTA

    if before is None or after is None or before.source != after.source \
            or (before.width, before.height) != (after.width, after.height):
        return None
    r, g, b = ImageChops.difference(before.image, after.image).split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v >= DELTA else 0)
    w, h = after.width, after.height
    cols, rows = GRID, max(2, GRID // 2)
    hit = []
    for i in range(rows):
        for j in range(cols):
            box = (w * j // cols, h * i // rows, w * (j + 1) // cols, h * (i + 1) // rows)
            area = max(1, (box[2] - box[0]) * (box[3] - box[1]))
            if mask.crop(box).histogram()[255] >= CELL_SHARE * area:
                hit.append(box)
    if not hit:
        return None
    sx, sy = after.source[0] / w, after.source[1] / h
    x0, y0 = min(b[0] for b in hit), min(b[1] for b in hit)
    x1, y1 = max(b[2] for b in hit), max(b[3] for b in hit)
    return (round(off[0] + x0 * sx), round(off[1] + y0 * sy), round(off[0] + x1 * sx), round(off[1] + y1 * sy),
            len(hit))


def _where(x: int, y: int, wins: list[dict]) -> str:
    """'in "Title"' for the topmost-ish window containing (x, y) (active first), plus the monitor."""
    from rose.tools import screenshot

    inside = [w for w in wins if w.get("x", 0) <= x < w.get("x", 0) + w.get("width", 0)
              and w.get("y", 0) <= y < w.get("y", 0) + w.get("height", 0)]
    inside.sort(key=lambda w: (not w.get("active"), w.get("width", 0) * w.get("height", 0)))
    out = f' in "{(inside[0].get("title") or inside[0].get("app") or "")[:50]}"' if inside else ""
    try:
        mons = screenshot.monitors()
        m = next((m for m in mons if m["x"] <= x < m["x"] + m["width"] and m["y"] <= y < m["y"] + m["height"]), None)
        if m is not None and len(mons) > 1:
            out += f" (monitor {m['index']})"
    except Exception:
        pass
    return out


def describe(before: dict, after: dict) -> str:
    """One line: active window, opened/closed windows, where the screen changed (or that nothing did)."""
    parts = []
    bw = {w["id"]: w for w in before.get("wins") or []}
    aw = {w["id"]: w for w in after.get("wins") or []}
    act_b = next((w for w in bw.values() if w.get("active")), None)
    act_a = next((w for w in aw.values() if w.get("active")), None)
    if act_a:
        same = act_b is not None and act_b["id"] == act_a["id"]
        parts.append(f'active "{(act_a.get("title") or act_a.get("app") or "")[:60]}"' + ("" if same else " (new)"))
    opened = [w for i, w in aw.items() if i not in bw]
    closed = [w for i, w in bw.items() if i not in aw]
    if opened:
        parts.append("opened " + ", ".join(f'"{(w.get("title") or w.get("app") or "")[:40]}"' for w in opened[:3]))
    if closed:
        parts.append("closed " + ", ".join(f'"{(w.get("title") or w.get("app") or "")[:40]}"' for w in closed[:3]))
    box = changed_box(before.get("ev"), after.get("ev"), after.get("off", (0, 0)))
    if box is None and after.get("spot"):
        parts.append("the clicked spot changed at ({}, {})".format(*after["spot"]))
    elif box is None:
        parts.append("screen: no visible change")
    else:
        x0, y0, x1, y1, cells = box
        size = "small" if cells <= 2 else ("large" if cells > GRID * GRID // 8 else "")
        parts.append(f"screen changed{(' (' + size + ')') if size else ''} at ({x0},{y0})-({x1},{y1})"
                     + _where((x0 + x1) // 2, (y0 + y1) // 2, after.get("wins") or []))
    return "[after] " + "; ".join(parts) + "."


def _windows_key(snap: dict) -> list:
    return [(w["id"], bool(w.get("active")), w.get("title")) for w in snap.get("wins") or []]


def settle_and_describe(before: dict) -> str:
    """Look until the action's effect shows and the screen is still again, instead of sleeping a fixed time: done
    two equal looks after a change (a small change gets SMALL_S: it may be only the pressed button, before the menu
    or dialog), SETTLE_S after it at most, and LATE_S in total when nothing changes."""
    start = time.monotonic()
    first_change = None
    prev = before
    while True:
        time.sleep(STEP_S)
        after = snapshot()
        now = time.monotonic()
        off = after.get("off", (0, 0))
        box = changed_box(before.get("ev"), after.get("ev"), off)
        windows = _windows_key(before) != _windows_key(after)
        spot = box is None and not windows and _spot_changed()
        if box is not None or windows or spot:
            first_change = first_change or now
            still = _windows_key(prev) == _windows_key(after) and changed_box(prev.get("ev"), after.get("ev"), off) is None
            small = not windows and (box is None or box[4] <= 2)
            if now - first_change >= SETTLE_S or (still and prev is not before and
                                                  (not small or now - start >= SMALL_S)):
                break
        elif now - start >= LATE_S:
            break
        prev = after
    if box is None and _spot_changed():
        after["spot"] = getattr(_spot, "before", None)[:2]
    _spot.before = None
    return describe(before, after)


def reporting() -> bool:
    """The running action's result will get an [after] line (outermost call, effects on)."""
    try:
        from rose import output
        return output.depth() == 1 and enabled()
    except Exception:
        return False


def attach(result: Any, note: str) -> Any:
    if not note:
        return result
    if isinstance(result, str):
        return f"{result} {note}" if result else note
    if isinstance(result, dict):
        if result.get("status") == "approval_required":
            return result
        return {**result, "after": note}
    if isinstance(result, list):
        return [*result, note]
    return result


def observed(name: str, fn):
    """Wrap an action tool: snapshot, run, attach what changed. Only the outermost call (output depth 1)."""
    import functools

    if name not in ACTIONS:
        return fn

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        from rose import output
        if output.depth() != 1 or not enabled():
            return fn(*args, **kwargs)
        _spot.before = None
        before = snapshot()
        result = fn(*args, **kwargs)
        try:
            note = settle_and_describe(before)
        except Exception:
            note = ""
        return attach(result, note)

    return wrapper
