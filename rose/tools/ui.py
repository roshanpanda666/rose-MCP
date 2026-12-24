"""Accessibility-based UI control: list, read, click and fill controls by NAME (no screenshots).

This is ROSE's PREFERRED way to see and act on desktop apps (tree-first): observe with ui_list /
ui_read, act with ui_click / ui_fill by name or id, then read back to confirm. Screenshots are the
fallback for apps whose tree is empty (canvas apps, games, remote desktops, video).

Uses AT-SPI through the system Python (rose/atspi_helper.py). Works with GTK/GNOME apps out of the box;
Chromium/Electron apps (Brave, VS Code, Slack...) expose their UI only when accessibility is on
(`ui_enable_app_accessibility` turns it on for new app launches).
"""

from __future__ import annotations

import contextlib
import json
import select
import subprocess
import threading
import time
from pathlib import Path

from rose.common import ToolError, display_env, run
from rose.tools.apps import active_window as _x_active
from rose.tools.apps import focus_window

HELPER = Path(__file__).resolve().parent.parent / "atspi_helper.py"
SYSTEM_PY = "/usr/bin/python3"

# Apps that only expose a tree when toolkit accessibility is on (and after a restart).
CHROMIUM_LIKE = ("brave", "chrome", "chromium", "code", "visual studio code", "vscodium", "slack", "discord",
                 "electron", "teams", "signal", "obsidian", "spotify", "element", "whatsapp", "notion", "cursor")


def _parse(stdout: str, stderr: str = "") -> dict:
    try:
        out = json.loads(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ToolError(f"Accessibility helper failed: {(stderr or stdout)[-300:]}") from None
    if not out.pop("ok"):
        raise ToolError(out["error"])
    return out


def _call_once(req: dict, timeout: float = 20) -> dict:
    """One request in a fresh helper process (slower: interpreter + gi start-up every time)."""
    try:
        p = subprocess.run([SYSTEM_PY, str(HELPER)], input=json.dumps(req), capture_output=True, text=True,
                           timeout=timeout, env=display_env())
    except subprocess.TimeoutExpired:
        raise ToolError("The app didn't answer accessibility queries in time (it may be busy or frozen).") from None
    except FileNotFoundError:
        raise ToolError(f"{SYSTEM_PY} not found: ui_* tools need the system Python with python3-gi.") from None
    return _parse(p.stdout, p.stderr)


class _Helper:
    """One long-lived `atspi_helper.py --serve` process shared by all ui_* calls (requests serialized).
    Saves ~90 ms of start-up and ~150 ms of app enumeration per call. Restarted if it dies or hangs,
    and recycled every RECYCLE requests to keep its memory bounded."""

    RECYCLE = 500

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.served = 0
        self.lock = threading.Lock()

    def _stop(self) -> None:
        if self.proc is not None:
            with contextlib.suppress(Exception):
                self.proc.kill()
                self.proc.wait(timeout=2)
        self.proc = None

    def _start(self) -> subprocess.Popen:
        if self.proc is None or self.proc.poll() is not None or self.served >= self.RECYCLE:
            self._stop()
            self.proc = subprocess.Popen([SYSTEM_PY, str(HELPER), "--serve"], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                         bufsize=1, env=display_env())
            self.served = 0
        return self.proc

    def _ask(self, req: dict, timeout: float) -> str | None:
        """The reply line, or None if the process is gone (caller restarts). Raises on timeout."""
        proc = self._start()
        try:
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            return None
        ready, _, _ = select.select([proc.stdout], [], [], timeout)
        if not ready:
            self._stop()  # a hung app blocks the helper; never reuse it
            raise ToolError("The app didn't answer accessibility queries in time (it may be busy or frozen).")
        line = proc.stdout.readline()
        if not line:
            return None
        self.served += 1
        return line

    def call(self, req: dict, timeout: float) -> dict:
        with self.lock:
            line = self._ask(req, timeout)
            if line is None:  # helper died (or was recycled mid-way): one fresh try
                self._stop()
                line = self._ask(req, timeout)
            if line is None:
                self._stop()
                raise OSError("persistent accessibility helper unavailable")
        return _parse(line)


_helper = _Helper()


def _call(req: dict, timeout: float = 20) -> dict:
    """Run one request through the AT-SPI helper (system Python) and return its reply.
    Waits up to ~3 s for an app that is running but hasn't exposed its window yet (Chromium/Electron)."""
    for attempt in range(7):
        try:
            return _call_inner(req, timeout)
        except ToolError as e:
            if "NOT_READY:" not in str(e):
                raise
            if attempt == 6:
                app = str(e).split("NOT_READY:", 1)[1].strip()
                raise ToolError(f"{app} Make sure it was started with --force-renderer-accessibility (Brave/Chrome) "
                                "or call ui_enable_app_accessibility; then try again.") from None
            time.sleep(0.5)
    raise AssertionError("unreachable")


def _call_inner(req: dict, timeout: float) -> dict:
    try:
        return _helper.call(req, timeout)
    except FileNotFoundError:
        raise ToolError(f"{SYSTEM_PY} not found: ui_* tools need the system Python with python3-gi.") from None
    except OSError:
        return _call_once(req, timeout)  # persistent mode broken: fall back to one process per call
    except ToolError as e:
        if "No accessible window" not in str(e):
            raise
        # Belt and braces against a stale cache in the long-lived helper: confirm with a fresh process.
        return _call_once(req, timeout)


def _a11y_enabled() -> bool | None:
    try:
        out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "toolkit-accessibility"],
                             capture_output=True, text=True, timeout=5, env=display_env()).stdout.strip()
        return out == "true"
    except Exception:
        return None


def _empty_tree_hint(window: str, app: str = "") -> str:
    """What to do when a window shows no usable tree: enable accessibility for Chromium/Electron apps,
    otherwise the screenshot fallback is legitimate."""
    who = f"{window} {app}".lower()
    if any(k in who for k in CHROMIUM_LIKE):
        if _a11y_enabled() is False:
            return ("This looks like a Chromium/Electron app and app accessibility is OFF. Call "
                    "ui_enable_app_accessibility, ask the user before restarting the app (it may have unsaved "
                    "work), then ui_list again. Only fall back to take_screenshot if it's still empty.")
        return ("This is a Chromium/Electron app: if it was started before accessibility was turned on, it "
                "must be restarted (ask the user first) before its tree appears; Brave needs "
                "--force-renderer-accessibility. Websites: use the user's signed-in Brave; ROSE's own browser "
                "(browser_*) only if the user asks. Fall back to take_screenshot only if that's not possible.")
    return ("This app exposes no usable accessibility tree (canvas app, game, remote desktop, video or no "
            "a11y support). Fall back to take_screenshot (area='active_window', include_image=false first if "
            "OCR text is enough).")


def _titles_match(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return bool(a and b) and (a == b or a in b or b in a)


def ui_list(window: str, max_elements: int = 150) -> dict:
    """PREFERRED way to see an app: its controls by name/id, field values, focus. window = title part or app."""
    try:
        out = _call({"op": "list", "window": window, "max": max(10, min(max_elements, 400))})
    except ToolError as e:
        if "No accessible window" in str(e):
            raise ToolError(f"{e}\n{_empty_tree_hint(window)}") from None
        raise
    if len(out.get("elements", [])) < 3:
        out["hint"] = _empty_tree_hint(out.get("window", window), out.get("app", ""))
    return out


def ui_read(window: str, max_chars: int = 6000, element: str = "") -> dict:
    """PREFERRED way to read an app's text. element=name/id reads one control (use to read back)."""
    req = {"op": "read", "window": window, "max_chars": max(500, min(max_chars, 20000))}
    if element:
        req["element"] = element
    try:
        out = _call(req)
    except ToolError as e:
        if "No accessible window" in str(e):
            raise ToolError(f"{e}\n{_empty_tree_hint(window)}") from None
        raise
    if not element and not out.get("text", "").strip():
        out["hint"] = _empty_tree_hint(out.get("window", window), out.get("app", ""))
    return out


def ui_click(window: str, element: str) -> str:
    """PREFERRED click: press a control by name ("Save") or id ("#0.3.1"). Reports the active window after."""
    from rose import effects
    from rose.tools import input as rose_input

    out = _call({"op": "click", "window": window, "element": element})
    if "done" in out:
        msg = out["done"]
    else:
        x, y = out["click_at"]  # no accessible action: click its centre
        rose_input._move(x, y)
        rose_input._click("left", at=(x, y))
        msg = f"Clicked {out['element']} at ({x}, {y})."
    rose_input._last_click = time.monotonic()  # typing next waits for the focus change; so does click_on_screen
    if effects.reporting():
        return msg  # the [after] line names the active window
    time.sleep(0.15)  # let a dialog or window switch land before reporting the active window
    act = _x_active()
    if act:
        msg += f" Active window now: '{act['title'][:80]}'."
    return msg


def _verify_value(readback: dict | None, text: str) -> str:
    if not readback:
        return " Read-back unavailable; check with ui_read(window, element=...)."
    v = readback.get("value")
    if v == "(hidden: password field)":
        return " (password field: value not read back)."
    if v is not None and " ".join(text.split()) in " ".join(str(v).split()):
        return " Read-back OK: the field contains the text."
    return (" READ-BACK FAILED: the field does not contain the expected text. Check with ui_read(window, "
            "element=...); if text went elsewhere, undo it (ctrl+z in that field, never in a terminal) and "
            "retry; use take_screenshot only if the tree doesn't explain it.")


def ui_fill(window: str, element: str, text: str) -> str:
    """PREFERRED typing: replace a field's text by name/id (no Enter). Reads it back."""
    if len(text) > 5000:
        raise ToolError("Text too long (max 5000).")
    out = _call({"op": "set_text", "window": window, "element": element, "text": text})
    if "done" in out:
        return out["done"] + "." + _verify_value(out.get("readback"), text)

    # No editable-text interface: we must type. Verify focus first so keystrokes can't land elsewhere.
    title = out.get("window", "")
    act = _x_active()
    if act and title and not _titles_match(act["title"], title):
        with contextlib.suppress(ToolError):
            focus_window(title)
        time.sleep(0.2)
        out = {**out, **_call({"op": "focus", "window": window, "element": out["id"]})}
        act = _x_active()
    if act and title and not _titles_match(act["title"], title):
        raise ToolError(f"Not typing: the active window is '{act['title'][:80]}', not '{title[:80]}', and it "
                        f"couldn't be focused. Call focus_window, then retry.")
    if not out.get("focused"):
        raise ToolError(f"Not typing: {out['focused_for_typing']} didn't take keyboard focus. Try ui_click on "
                        f"it first, then ui_fill again.")
    run(["xdotool", "key", "--clearmodifiers", "ctrl+a"])  # field focused: replace by typing
    # Multi-line or long text is pasted (newlines go in as text, never as Return, which submits chat inputs;
    # and 4000 chars paste instantly instead of ~30 s of keystrokes). Short single lines are typed.
    from rose.tools import input as rose_input
    how = rose_input._type_fast(text, act, soft_newlines=True)
    time.sleep(0.2)
    back = None
    end = time.time() + (0.5 if how == "type" else 2.5)  # a paste lands a moment later: re-read until it shows
    while True:
        try:
            back = _call({"op": "read", "window": window, "element": out["id"],
                          "max_chars": max(500, min(len(text) + 200, 20000))}).get("element")
        except ToolError:
            back = None
        if "Read-back OK" in _verify_value(back, text) or time.time() >= end:
            break
        time.sleep(0.25)
    verb = "Pasted" if how == "paste" else "Typed"
    return f"{verb} into {out['focused_for_typing']}." + _verify_value(back, text)


# GNOME 48's shell loads libatk-bridge whenever toolkit-accessibility is on, and that bridge has a
# use-after-free (g_object_unref from libatk-bridge) that segfaults gnome-shell; on X11 the session dies
# ("Oh no! Something has gone wrong"). NO_AT_BRIDGE=1 in the shell's unit keeps the shell's bridge off while
# apps keep theirs, so ui_* still works. It applies from the next login.
SHELL_DROPIN = Path.home() / ".config/systemd/user/org.gnome.Shell@x11.service.d/rose-no-at-bridge.conf"
SHELL_DROPIN_TEXT = """# Added by ROSE: keep gnome-shell's own accessibility bridge off (it crashes the shell on GNOME 48).
# Apps keep their own bridges. Remove this file to undo (takes effect at next login).
[Service]
Environment=NO_AT_BRIDGE=1
"""


def ensure_shell_bridge_off() -> bool:
    """Write the drop-in (once). True if it was added now, i.e. a log out and back in is needed."""
    if SHELL_DROPIN.exists():
        return False
    SHELL_DROPIN.parent.mkdir(parents=True, exist_ok=True)
    SHELL_DROPIN.write_text(SHELL_DROPIN_TEXT)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10)
    return True


def ui_enable_app_accessibility(enabled: bool = True) -> str:
    """Expose Chromium/Electron app UIs (VS Code, Brave, Slack) to ui_*; app restart needed."""
    added = ensure_shell_bridge_off() if enabled else False
    run(["gsettings", "set", "org.gnome.desktop.interface", "toolkit-accessibility", "true" if enabled else "false"])
    msg = f"App accessibility {'on' if enabled else 'off'}; restart the app for it to apply."
    if added:
        msg += (" Also turned off gnome-shell's own accessibility bridge (it crashes the session on GNOME 48); "
                "log out and back in once for that to apply.")
    return msg
