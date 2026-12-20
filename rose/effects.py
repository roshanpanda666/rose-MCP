"""What an action did, attached to its result: the active window afterwards, windows that opened or closed, and
where the screen visibly changed. With that in the result, Claude needs no follow-up screenshot or read just to
learn whether a click, keypress or window move worked.

How: one small snapshot before the action (active window, window list, a 5-bit thumbnail of the whole screen
through the fast mss grab, ~35 ms) and one after it (~35 ms, after a short settle; if nothing changed yet, one
more look a little later for slower apps). The thumbnails are compared on a grid; changed cells are merged into
one box, reported in screen pixels with the window and monitor it falls in. Nothing is saved or logged.

Only the outermost call observes (run_steps reports once for the whole batch). Off with config
action_effects = false.
"""

from __future__ import annotations

import time
from typing import Any

from rose.config import load_config

ACTIONS = {
    "click_on_screen", "mouse_click", "mouse_drag", "click_here", "click_mark", "scroll", "type_text", "press_keys",
    "ui_click", "ui_fill", "focus_window", "open_app", "open_url", "open_path", "close_window", "move_window",
    "arrange_window", "minimize_window", "resize_window", "tile_windows", "workspace",
}
SETTLE_S = 0.15  # first look after the action
LATE_S = 0.35  # nothing changed yet: one more look this much later (page loads, menus that animate in)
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
    if box is None:
        parts.append("screen: no visible change")
    else:
        x0, y0, x1, y1, cells = box
        size = "small" if cells <= 2 else ("large" if cells > GRID * GRID // 8 else "")
        parts.append(f"screen changed{(' (' + size + ')') if size else ''} at ({x0},{y0})-({x1},{y1})"
                     + _where((x0 + x1) // 2, (y0 + y1) // 2, after.get("wins") or []))
    return "[after] " + "; ".join(parts) + "."


def settle_and_describe(before: dict) -> str:
    time.sleep(SETTLE_S)
    after = snapshot()
    if changed_box(before.get("ev"), after.get("ev"), after.get("off", (0, 0))) is None and \
            [w["id"] for w in after["wins"]] == [w["id"] for w in before.get("wins") or []]:
        time.sleep(LATE_S)
        after = snapshot()
    return describe(before, after)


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
        before = snapshot()
        result = fn(*args, **kwargs)
        try:
            note = settle_and_describe(before)
        except Exception:
            note = ""
        return attach(result, note)

    return wrapper
