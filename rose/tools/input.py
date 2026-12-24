"""Mouse (XTEST, rose/xinput.py) and keyboard (xdotool) control on X11.

Coordinates default to the most recent screenshot preview (what Claude sees); ROSE converts them
to real screen pixels. Anything that would press Enter (which sends messages / submits forms in most
apps) needs confirm=true.

Typing is focus-verified and read back: with `window`, type_text / press_keys first make sure that window
is the active one (focusing it if needed, refusing otherwise); afterwards they report the active window
and (type_text) check through the accessibility tree that the text landed in the focused element.
"""

from __future__ import annotations

import re
import time
from typing import Literal

from rose import xinput
from rose.common import ToolError, require, run, session_type
from rose.config import load_config
from rose.tools import screenshot
from rose.tools.apps import active_window as _active
from rose.tools.apps import focus_window
from rose.tools.apps import window_matches as _matches

_ENTER_KEYS = re.compile(r"(^|\+)(return|enter|kp_enter)$", re.IGNORECASE)
_KEY_RE = re.compile(r"^[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*$")

# Everyday key names -> X11 keysym names. xdotool silently IGNORES names it doesn't know (exit 0), so
# "Enter" used to be reported as pressed while nothing happened.
_KEY_ALIASES = {
    "enter": "Return", "return": "Return", "kp_enter": "KP_Enter", "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace", "del": "Delete", "delete": "Delete", "ins": "Insert", "insert": "Insert",
    "pgup": "Page_Up", "pageup": "Page_Up", "page_up": "Page_Up", "pgdn": "Page_Down", "pagedown": "Page_Down",
    "page_down": "Page_Down", "arrowup": "Up", "arrowdown": "Down", "arrowleft": "Left", "arrowright": "Right",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right", "home": "Home", "end": "End", "tab": "Tab",
    "space": "space", "spacebar": "space", "capslock": "Caps_Lock", "printscreen": "Print", "prtsc": "Print",
    "control": "ctrl", "win": "super", "windows": "super", "cmd": "super", "command": "super", "option": "alt",
}
_XDOTOOL_MODIFIERS = {"ctrl", "alt", "shift", "super", "meta"}  # xdotool's own names, not X keysyms


def _keysym_known(name: str) -> bool | None:
    """Does X11 know this keysym name? None if libX11 can't be loaded (then xdotool decides)."""
    try:
        import ctypes
        import ctypes.util

        lib = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
        lib.XStringToKeysym.restype = ctypes.c_ulong
        return lib.XStringToKeysym(name.encode()) != 0
    except Exception:
        return None


def _normalize_keys(combo: str) -> str:
    """'ctrl+Enter' -> 'ctrl+Return', 'f5' -> 'F5'; refuses names X11 doesn't know."""
    parts = []
    for part in combo.split("+"):
        low = part.lower()
        name = _KEY_ALIASES.get(low) or (low if low in _XDOTOOL_MODIFIERS else None) \
            or (part.upper() if re.fullmatch(r"[fF]\d{1,2}", part) else part)
        if name not in _XDOTOOL_MODIFIERS and _keysym_known(name) is False:
            raise ToolError(f"Unknown key '{part}' in '{combo}'. Use X11 names like Return, Escape, BackSpace, "
                            "Delete, Tab, Page_Down, Up, F5, ctrl+l. Nothing was pressed.")
        parts.append(name)
    return "+".join(parts)


def _check() -> None:
    if session_type() != "x11":
        raise ToolError("Input tools currently support X11 only.")
    if not load_config().get("input_enabled", True):
        raise ToolError("Input control is disabled (input_enabled=false in config.toml).")
    require("xdotool", "sudo apt install xdotool")
    # Jarvis barge-in: while the user is talking over a running chain this waits; if they said stop, it raises.
    # One failed socket connect (~0.1 ms) when Jarvis isn't running anywhere.
    from rose import jarvis
    jarvis.checkpoint()


def _to_screen(x: float, y: float, coords: str) -> tuple[int, int]:
    if coords == "screen":
        return round(x), round(y)
    m = screenshot.last_mapping
    if m is None:
        raise ToolError("No screenshot yet. Take one first, or pass coords='screen'.")
    if not (0 <= x <= m.width and 0 <= y <= m.height):
        raise ToolError(f"({x}, {y}) is outside the last screenshot ({m.width}x{m.height}).")
    return round(m.offset_x + x * m.scale), round(m.offset_y + y * m.scale)


def _move(sx: int, sy: int) -> None:
    xinput.move(sx, sy)


_last_click = -1e9  # monotonic time of ROSE's last click
HOVER_PAINT_S = 0.024  # the hover styling is on screen by then, so it isn't reported as the click's effect
CLICK_SETTLE_S = 0.15  # keys wait until this long after a click, so focus has moved to what was clicked


def _click(button: str = "left", clicks: int = 1, at: tuple[int, int] | None = None, delay_s: float = 0.08) -> None:
    """Click at the pointer (at: only if the pointer really is there). Every ROSE click goes through here."""
    global _last_click
    from rose import effects
    if effects.reporting():
        time.sleep(HOVER_PAINT_S)
        effects.note_click(*(at or _pointer()))
    elif at is not None:
        time.sleep(xinput.HOVER_S)
    xinput.click(button, max(1, min(clicks, 3)), delay_s, at)
    _last_click = time.monotonic()


def _settle_click() -> None:
    """Keyboard tools: wait out the rest of CLICK_SETTLE_S after a click (clicks themselves don't wait)."""
    left = _last_click + CLICK_SETTLE_S - time.monotonic()
    if left > 0:
        time.sleep(left)


def mouse_click(
    x: float,
    y: float,
    button: Literal["left", "right", "middle"] = "left",
    clicks: int = 1,
    coords: Literal["screenshot", "screen"] = "screenshot",
) -> str:
    """Click at (x, y), in latest screenshot-preview pixels by default."""
    _check()
    sx, sy = _to_screen(x, y, coords)
    clicks = max(1, min(clicks, 3))
    _move(sx, sy)
    _click(button, clicks, at=(sx, sy))
    return f"{button.capitalize()}-clicked x{clicks} at screen ({sx}, {sy})."


def mouse_move(x: float, y: float, coords: Literal["screenshot", "screen", "relative"] = "screenshot") -> str:
    """Move the mouse pointer to (x, y) without clicking (hover). Screenshot-preview pixels by default;
    coords='relative' nudges it by (x, y) px from where it is."""
    _check()
    if coords == "relative":
        px, py = _pointer()
        sx, sy = max(0, round(px + x)), max(0, round(py + y))
    else:
        sx, sy = _to_screen(x, y, coords)
    _move(sx, sy)
    return f"Moved the mouse to screen ({sx}, {sy}). Not clicked."


def scroll(
    x: float,
    y: float,
    direction: Literal["up", "down", "left", "right"] = "down",
    amount: int = 3,
    coords: Literal["screenshot", "screen"] = "screenshot",
) -> str:
    """Scroll at (x, y) by amount notches."""
    _check()
    sx, sy = _to_screen(x, y, coords)
    wheel = {"up": "up", "down": "down", "left": "left_wheel", "right": "right_wheel"}[direction]
    amount = max(1, min(amount, 25))
    _move(sx, sy)
    xinput.click(wheel, amount, 0.012, at=(sx, sy))
    return f"Scrolled {direction} {amount} at screen ({sx}, {sy})."


def _ensure_active(window: str) -> dict:
    """Focus-verify: make `window` (id or part of its title) the active window, or refuse."""
    act = _active()
    if act and _matches(act, window):
        return act
    focus_window(window)  # raises if no/ambiguous match
    for _ in range(15):  # poll finely: most windows activate in <100 ms (same 0.75 s ceiling as before)
        time.sleep(0.05)
        act = _active()
        if act and _matches(act, window):
            return act
    raise ToolError(f"Not typing: couldn't make '{window}' the active window (active is "
                    f"'{(act or {}).get('title', '?')[:80]}'). Nothing was typed.")


def _readback(text: str) -> str:
    """Check via AT-SPI that the focused element of the active window now contains `text`."""
    probe = max(text.replace("\r", "\n").split("\n"), key=len).strip()[-200:]
    if not probe:
        return ""
    try:
        from rose.tools.ui import _call
        r = _call({"op": "focused", "expect": probe}, timeout=10)
    except Exception:
        return " Read-back unavailable (accessibility tree not reachable)."
    el = r.get("element")
    if not el:
        return (" Read-back unavailable: no focused element in the accessibility tree (app without a11y?). "
                "Verify with ui_read, or a screenshot if the tree is empty.")
    where = f"{el.get('role')} '{(el.get('name') or '')[:50]}'"
    if r.get("contains") is True:
        return f" Read-back OK: text found in the focused {where}."
    if r.get("contains") is None:
        return f" Focused element is a {where} (password field: not read back)."
    if not r.get("has_text"):
        return f" Read-back unavailable: the focused {where} doesn't expose its text; verify with ui_read."
    return (f" READ-BACK FAILED: the focused {where} doesn't contain the typed text. It may have landed "
            "elsewhere: check with ui_read; if it's in the wrong field, undo (ctrl+z, never in a terminal), "
            "focus the right place (prefer ui_fill) and retry. Use take_screenshot only if the tree can't explain it.")


def _focused_now(window: str = "") -> dict | None:
    """The AT-SPI focused element of the active window: {"app","window","element"} (element None when the app
    has no accessibility tree), or None when the tree can't be reached at all."""
    try:
        from rose.tools.ui import _call
        return _call({"op": "focused", **({"window": window} if window else {})}, timeout=3)
    except Exception:
        return None


def _focus_field(win: dict | None, field: str) -> dict:
    """Give keyboard focus to `field` (an id from ui_list or part of its name) in the active window, or refuse."""
    from rose.tools.ui import _call
    title = (win or {}).get("title", "")
    try:
        r = _call({"op": "focus", "window": title, "element": field}, timeout=5)
    except ToolError as e:
        raise ToolError(f"Not typing: couldn't find field {field!r} in '{title[:60]}' ({str(e)[:160]}). "
                        "Nothing was typed.") from None
    if not r.get("focused"):
        raise ToolError(f"Not typing: field {field!r} in '{title[:60]}' didn't take keyboard focus. "
                        "Click it first (click_on_screen) or use ui_fill. Nothing was typed.")
    return r


# Focus on one of these means keys would click/toggle/navigate instead of typing (space presses a button,
# letters jump in lists). Other non-editable roles (panels, canvases, custom widgets) may still take text.
_NOT_TEXT = {"push button", "toggle button", "check box", "radio button", "menu item", "check menu item",
             "radio menu item", "link", "page tab", "list item", "tree item", "menu", "menu bar", "slider",
             "button", "toggle switch", "scroll bar", "tool bar", "page tab list"}


def _check_text_target(win: dict | None) -> None:
    """Before typing: the focused element must accept text (or be unknown: apps without a tree pass)."""
    f = _focused_now()
    el = (f or {}).get("element")
    if not el:
        return
    title = (win or {}).get("title", "")
    if f.get("window") and title and not _titles_match_loose(f["window"], title):
        return  # the tree's idea of the active window differs (no a11y for it): can't judge, don't block
    if not el.get("editable", True) and el.get("role") in _NOT_TEXT:
        raise ToolError(f"Not typing: focus in '{title[:60]}' is on a {el.get('role')} "
                        f"'{(el.get('name') or '')[:50]}', not a text field. Pass field= (name or id from "
                        "ui_list) or click the field first. Nothing was typed.")


def _titles_match_loose(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a == b or a in b or b in a)


def type_text(text: str, confirm: bool = False, window: str = "", verify: bool = True, field: str = "") -> str:
    """Type into the focused field; newlines need confirm=true AND window=. window= focus-verifies the window,
    field= (name/id from ui_list) focuses that field first; refuses if focus isn't on a text field. Reads back."""
    _check()
    _settle_click()
    newline = "\n" in text or "\r" in text
    if newline and not confirm:
        raise ToolError("This text contains newlines, which press Enter and may send or submit. "
                        "Ask the user, then call again with confirm=true (or paste via clipboard).")
    if newline and not window:
        raise ToolError("Text with newlines presses Enter: pass window= (the window it is meant for) so ROSE can "
                        "verify where it goes. Nothing was typed.")
    if len(text) > 5000:
        raise ToolError("Text too long to type (max 5000 chars); use clipboard_write and press ctrl+v.")
    before = _ensure_active(window) if window else _active()
    if field:
        _focus_field(before, field)
    elif verify:
        _check_text_target(before)
    if newline and window:  # last check right before anything that presses Enter
        now = _active()
        if not (now and _matches(now, window)):
            raise ToolError(f"Not typing: the active window changed to '{(now or {}).get('title', '?')[:80]}'. "
                            "Nothing was typed.")
    how = _type_fast(text, before)
    msg = f"Typed {len(text)} characters" + (" (pasted)" if how == "paste" else "")
    if before:
        msg += f" into '{before['title'][:80]}'"
    msg += "."
    after = _active()
    if before and after and after["id"] != before["id"]:
        msg += (f" WARNING: the active window changed to '{after['title'][:80]}' while typing; some text may "
                "have landed there. Check with ui_read.")
    if verify:
        # Read back early; only if the app hasn't shown the text yet, give it a little longer.
        back = ""
        for wait in (0.03, 0.15, 0.3):
            time.sleep(wait)
            back = _readback(text)
            if "READ-BACK FAILED" not in back:
                break
        msg += back
    return msg


PASTE_OVER = 20  # chars: longer text is pasted through the clipboard (instant, never drops letters)
TYPE_DELAY_MS = 2  # xdotool per-key delay for short text (8 ms dropped nothing but was 4x slower)
RESTORE_AFTER_S = 0.8  # the app fetches the pasted clipboard asynchronously: restore the old one after this
_TERMINALS = re.compile(r"ghostty|terminal|konsole|kitty|alacritty|xterm|urxvt|tilix|terminator|wezterm|foot|"
                        r"guake|yakuake|st-256color|tmux", re.IGNORECASE)


def _paste_keys(win: dict | None) -> str:
    """ctrl+shift+v in terminals (ctrl+v is a control character there), ctrl+v elsewhere."""
    hay = f"{(win or {}).get('app', '')} {(win or {}).get('title', '')}"
    return "ctrl+shift+v" if _TERMINALS.search(hay) else "ctrl+v"


def _type_fast(text: str, win: dict | None, soft_newlines: bool = False) -> str:
    """Short text: xdotool type with a minimal delay. Longer text: clipboard paste, then the user's previous
    clipboard text is put back. Falls back to typing when the clipboard holds something that isn't text
    (an image would be lost) or can't be set. Returns 'paste' or 'type'. soft_newlines (ui_fill): multi-line
    text is always pasted, or typed with Shift+Return between lines; never a bare Return."""
    if (len(text) > PASTE_OVER or (soft_newlines and "\n" in text)) and session_type() == "x11":
        try:
            if _paste(text, win):
                return "paste"
        except Exception:
            pass
    if soft_newlines and "\n" in text:  # field fills: never type a raw newline: it is Return, which submits chat boxes (Claude Code, WhatsApp)
        _type_lines(text)
        return "type"
    run(["xdotool", "type", "--delay", str(TYPE_DELAY_MS), "--", text], timeout=max(15, len(text) * 0.05))
    return "type"


def _type_lines(text: str) -> None:
    """Type multi-line text with Shift+Return between lines: the newline key in chat inputs, where a plain
    Return sends (2026-12-21: a follow-up to Claude Code went out as 3 messages)."""
    for i, line in enumerate(text.replace("\r\n", "\n").split("\n")):
        if i:
            run(["xdotool", "key", "--clearmodifiers", "shift+Return"])
        if line:
            run(["xdotool", "type", "--delay", str(TYPE_DELAY_MS), "--", line], timeout=max(15, len(line) * 0.05))


def _paste(text: str, win: dict | None) -> bool:
    import shutil
    import subprocess
    import threading

    from rose.common import display_env
    from rose.tools import clipboard

    if not shutil.which("xclip"):
        return False
    env = display_env()
    targets = subprocess.run(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"], capture_output=True,
                             text=True, timeout=2, env=env).stdout
    has_text = any(t in targets for t in ("UTF8_STRING", "STRING", "TEXT", "text/plain"))
    if targets.strip() and not has_text:
        return False  # an image or files: don't replace what the user copied; type instead
    old = clipboard.clipboard_read() if has_text else None
    clipboard.mark_transient(text)  # ROSE's clipboard history must not keep typed text
    clipboard.clipboard_write(text)
    run(["xdotool", "key", "--clearmodifiers", _paste_keys(win)])

    def restore():
        time.sleep(RESTORE_AFTER_S)
        try:
            if old is not None:
                clipboard.mark_transient(old)  # it's already in the history if it was ever recorded
                clipboard.clipboard_write(old)
        except Exception:
            pass

    threading.Thread(target=restore, daemon=True).start()
    return True


def press_keys(keys: str, confirm: bool = False, window: str = "") -> str:
    """Press keys xdotool-style ('ctrl+l', 'alt+Tab'; space-separated for several). Enter needs confirm=true.
    window= focus-verifies first."""
    _check()
    _settle_click()
    presses = keys.split()
    if not presses or len(presses) > 20:
        raise ToolError("Give 1-20 key presses.")
    for p in presses:
        if not _KEY_RE.match(p):
            raise ToolError(f"Invalid key '{p}'. Use names like ctrl+l, Escape, Tab, Return, F5.")
    presses = [_normalize_keys(p) for p in presses]  # all validated before anything is pressed
    enter = any(_ENTER_KEYS.search(p) for p in presses)
    if enter and not confirm:
        raise ToolError("Pressing Enter may send a message or submit something. "
                        "Ask the user, then call again with confirm=true.")
    if enter and not window:
        raise ToolError("Enter needs window= (the window it is meant for) so ROSE can verify where it goes "
                        "right before pressing it. Nothing was pressed.")
    target = _ensure_active(window) if window else None
    where = ""
    if enter:
        f = _focused_now()
        el = (f or {}).get("element")
        if el:
            where = f" (focus: {el.get('role')} '{(el.get('name') or '')[:50]}')"
    for p in presses:
        if _ENTER_KEYS.search(p):  # re-verify right before every Enter: focus may have moved since
            now = _active()
            if not (now and _matches(now, window)):
                raise ToolError(f"Stopped before Enter: the active window is now "
                                f"'{(now or {}).get('title', '?')[:80]}', not '{window}'. Enter was NOT pressed.")
            if target and now.get("id") != target.get("id"):
                raise ToolError("Stopped before Enter: a different window with that name took focus. "
                                "Enter was NOT pressed.")
        run(["xdotool", "key", "--clearmodifiers", p])
        time.sleep(0.05)
    after = _active()
    return (f"Pressed {' '.join(presses)}{where}." +
            (f" Active window now: '{after['title'][:80]}'." if after else ""))


def _pointer() -> tuple[int, int]:
    from rose import jarvis
    pos = jarvis.pointer()
    if pos is None:
        raise ToolError("Can't read the mouse pointer position (X11 only).")
    return pos


def element_at(sx: int, sy: int) -> dict | None:
    """The accessibility element under screen point (sx, sy) ({app, window, element}), or None. Never reads a
    sensitive window (password manager, banking, lock screen)."""
    try:
        from rose import jarvis
        from rose.tools.ui import _call
        r = _call({"op": "at", "x": sx, "y": sy}, timeout=3)
    except Exception:
        return None
    if not r.get("element"):
        return None
    if jarvis.title_is_sensitive(str(r.get("window") or "")) or jarvis.title_is_sensitive(str(r.get("app") or "")):
        return {"window": "(private window)", "element": {"role": "hidden"}}
    return r


def _el_text(r: dict | None) -> str:
    if not r or not r.get("element"):
        return ""
    el = r["element"]
    s = f"{el.get('role')}" + (f" '{el['name'][:60]}'" if el.get("name") else "")
    if el.get("text"):
        s += f" text '{el['text'][:80]}'"
    return s + (f" in '{str(r.get('window') or '')[:60]}'" if r.get("window") else "")


def mouse_position() -> str:
    """Pointer position (screen px, monitor, last-screenshot px) and the element under it."""
    _check()
    sx, sy = _pointer()
    out = f"Screen ({sx}, {sy})"
    try:
        mons = screenshot.monitors()
        m = next((m for m in mons if m["x"] <= sx < m["x"] + m["width"] and m["y"] <= sy < m["y"] + m["height"]), None)
        if m is not None and len(mons) > 1:
            out += f", monitor {m['index']}" + (f" ({sx - m['x']}, {sy - m['y']}) on it" if m["x"] or m["y"] else "")
    except Exception:
        pass
    mp = screenshot.last_mapping
    if mp:
        px, py = (sx - mp.offset_x) / mp.scale, (sy - mp.offset_y) / mp.scale
        if 0 <= px <= mp.width and 0 <= py <= mp.height:
            out += f"; last screenshot ({px:.0f}, {py:.0f})"
    under = _el_text(element_at(sx, sy))
    return out + (f". Under it: {under}." if under else ".")


def click_here(button: Literal["left", "right", "middle"] = "left", clicks: int = 1) -> str:
    """Click exactly where the mouse pointer is now ("click here/this"). Reports what was under it."""
    _check()
    sx, sy = _pointer()
    under = _el_text(element_at(sx, sy))
    clicks = max(1, min(clicks, 3))
    _click(button, clicks)
    return f"{button.capitalize()}-clicked x{clicks} at the pointer, screen ({sx}, {sy})" + \
        (f" on {under}." if under else ".")


def mouse_drag(from_x: float = -1, from_y: float = -1, to_x: float = 0, to_y: float = 0,
               coords: Literal["screenshot", "screen"] = "screenshot", button: Literal["left", "right", "middle"] = "left",
               from_target: str = "", to_target: str = "") -> str:
    """Drag with the button held: from (from_x, from_y) (-1 = where the pointer is) or from_target text, to
    (to_x, to_y) or to_target text. Screenshot-preview px by default; coords='screen' for screen px."""
    _check()
    from rose.tools.pointer import _choose
    if from_target:
        c = _choose(from_target, "auto", 0)
        fx, fy = c["x"], c["y"]
    elif from_x < 0 and from_y < 0:
        fx, fy = _pointer()
    else:
        fx, fy = _to_screen(from_x, from_y, coords)
    if to_target:
        c = _choose(to_target, "auto", 0)
        tx, ty = c["x"], c["y"]
    else:
        tx, ty = _to_screen(to_x, to_y, coords)
    xinput.drag((fx, fy), (tx, ty), button)
    return f"Dragged from screen ({fx}, {fy}) to ({tx}, {ty})."
