"""Mouse input straight through the X server (XTEST over one kept-open connection).

xdotool needs a new process for every move and every click, and ROSE then slept 50 ms because it couldn't tell
whether the pointer had arrived. Here a move is one request plus a position read-back (~0.3 ms), and a click is
only sent once the pointer is confirmed to be on the target. If something else is moving the mouse (the user has
a hand on it), the pointer is put back once; if it leaves again nothing is clicked.

xdotool remains the fallback when python-xlib or the XTEST extension isn't usable.
"""

from __future__ import annotations

import contextlib
import threading
import time

from rose.common import ToolError, display_env, run

BUTTONS = {"left": 1, "middle": 2, "right": 3, "up": 4, "down": 5, "left_wheel": 6, "right_wheel": 7}
HOLD_S = 0.008  # button held this long (xdotool: 12 ms)
HOVER_S = 0.012  # after arriving: let the app see the pointer (enter/hover) before the press
TOLERANCE = 1  # px the pointer may be off the target
DRAG_STEPS = 12

_lock = threading.RLock()
_display = None
_broken = False


def _d():
    """The kept-open display, or None when XTEST can't be used (then: xdotool)."""
    global _display, _broken
    if _broken:
        return None
    if _display is None:
        try:
            from Xlib import display
            d = display.Display(display_env().get("DISPLAY") or None)
            if not d.has_extension("XTEST"):
                raise RuntimeError("no XTEST")
            _display = d
        except Exception:
            _broken = True
            return None
    return _display


def _reset() -> None:
    global _display
    with contextlib.suppress(Exception):
        _display.close()
    _display = None


def _fake(d, kind: int, detail: int = 0, x: int = 0, y: int = 0) -> None:
    from Xlib.ext import xtest
    xtest.fake_input(d, kind, detail, x=x, y=y)


def _position(d) -> tuple[int, int]:
    p = d.screen().root.query_pointer()
    return int(p.root_x), int(p.root_y)


def _on(pos: tuple[int, int], x: int, y: int) -> bool:
    return abs(pos[0] - x) <= TOLERANCE and abs(pos[1] - y) <= TOLERANCE


def move(x: int, y: int) -> bool:
    """Put the pointer at screen (x, y). True when it is confirmed there (False: moved away again, or off-screen)."""
    from Xlib import X

    with _lock:
        for attempt in range(2):  # a second try covers a connection that went away (X restarted)
            d = _d()
            if d is None:
                break
            try:
                _fake(d, X.MotionNotify, 0, x, y)
                d.sync()
                return _on(_position(d), x, y)
            except Exception:
                _reset()
    run(["xdotool", "mousemove", str(x), str(y)])
    time.sleep(0.05)
    return True


def _press(d, button: int, down: bool) -> None:
    from Xlib import X
    _fake(d, X.ButtonPress if down else X.ButtonRelease, button)
    d.sync()


def click(button: str = "left", clicks: int = 1, delay_s: float = 0.08,
          at: tuple[int, int] | None = None) -> None:
    """Press and release at the pointer, `clicks` times. at: the pointer must be there right before the first
    press; it is put back once, and if it won't stay nothing is clicked (ToolError)."""
    n = BUTTONS[button]
    with _lock:
        d = _d()
        if d is None:
            run(["xdotool", "click", "--repeat", str(clicks), "--delay", str(round(delay_s * 1000)), str(n)])
            return
        if at is not None and not _on(_position(d), *at) and not move(*at):
            raise ToolError(f"The mouse didn't stay at ({at[0]}, {at[1]}): someone is moving it, or that point is "
                            "off-screen. Nothing was clicked.")
        for i in range(clicks):
            if i:
                time.sleep(delay_s)
            _press(d, n, True)
            try:
                time.sleep(HOLD_S)
            finally:
                _press(d, n, False)  # never leave a button held down


def drag(start: tuple[int, int], end: tuple[int, int], button: str = "left") -> None:
    """Drag with the button held, through intermediate points: many apps only start a drag after some travel."""
    n = BUTTONS[button]
    with _lock:
        if not move(*start):
            raise ToolError("The mouse didn't stay at the start of the drag. Nothing was dragged.")
        time.sleep(HOVER_S)
        d = _d()
        if d is None:
            run(["xdotool", "mousedown", str(n)])
        else:
            _press(d, n, True)
        try:
            for i in range(1, DRAG_STEPS + 1):
                time.sleep(0.012)
                move(round(start[0] + (end[0] - start[0]) * i / DRAG_STEPS),
                     round(start[1] + (end[1] - start[1]) * i / DRAG_STEPS))
            time.sleep(0.04)
        finally:
            d = _d()
            if d is None:
                run(["xdotool", "mouseup", str(n)])
            else:
                _press(d, n, False)
