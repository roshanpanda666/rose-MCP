"""Global hotkey that toggles Jarvis mode (config jarvis_hotkey, default super+j; "" or "off" turns it off).

Reuses rose/hotkey.py's X11 passive grab. It runs in the process that hosts the watcher (rose/jarvis.py
host()), follows config changes within a few seconds, and can only toggle Jarvis: start (a user-initiated
start, source "hotkey") or stop. It never clicks, types or sends.

Desktops often keep Super shortcuts for themselves. desktop_conflicts() looks the combo up in GNOME's
keybindings (wm, shell, mutter, media keys and custom shortcuts) so the dashboard can warn; if X refuses the
grab, the error says so too. Then bind a desktop shortcut to `rose jarvis toggle`, which does the same.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import threading
from collections.abc import Callable

from rose.common import _log

DEFAULT = "super+j"
CHECK_EVERY = 3.0
GNOME_SCHEMAS = ("org.gnome.desktop.wm.keybindings", "org.gnome.shell.keybindings", "org.gnome.mutter.keybindings",
                 "org.gnome.mutter.wayland.keybindings", "org.gnome.settings-daemon.plugins.media-keys")
CUSTOM_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"


def spec(cfg: dict | None = None) -> str:
    """The configured combo, normalised ('Super+J' -> 'super+j'); '' when off."""
    if cfg is None:
        from rose.config import load_config
        cfg = load_config()
    s = str(cfg.get("jarvis_hotkey", DEFAULT) if cfg.get("jarvis_hotkey") is not None else DEFAULT).strip().lower()
    s = s.replace(" ", "").replace("-", "+").replace("win+", "super+").replace("windows+", "super+")
    return "" if s in ("", "off", "none", "disabled") else s


def validate(combo: str) -> str:
    """Normalised combo or ValueError (same rules as rose/hotkey.py: modifiers then one key; '' = off)."""
    from rose import hotkey

    s = spec({"jarvis_hotkey": combo})
    if s:
        mods, _ = hotkey.parse(s)
        if not mods:
            raise ValueError("use at least one modifier (super, ctrl, alt), e.g. super+j")
    return s


def gtk_accel(combo: str) -> str:
    """'super+j' -> '<Super>j' (GNOME's notation)."""
    *mods, key = combo.split("+")
    names = {"super": "Super", "ctrl": "Control", "control": "Control", "alt": "Alt", "shift": "Shift"}
    return "".join(f"<{names.get(m, m.capitalize())}>" for m in mods) + key.lower()


def _accel_key(accel: str) -> tuple[frozenset, str]:
    mods = frozenset(m.lower().replace("primary", "control").replace("ctrl", "control")
                     for m in re.findall(r"<(\w+)>", accel))
    return mods, re.sub(r"<\w+>", "", accel).strip().lower()


def desktop_conflicts(combo: str, run: Callable | None = None) -> list[str]:
    """Desktop shortcuts already bound to `combo` (GNOME via gsettings), e.g. ['org.gnome.shell.keybindings
    toggle-message-tray']. Empty when free or when this isn't GNOME."""
    if not combo or (run is None and not shutil.which("gsettings")):
        return []

    def gs(*args: str) -> str:
        if run is not None:
            return run(*args)
        try:
            return subprocess.run(["gsettings", *args], capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    want = _accel_key(gtk_accel(combo))
    hits = []
    for schema in GNOME_SCHEMAS:
        for line in gs("list-recursively", schema).splitlines():
            parts = line.split(" ", 2)
            if len(parts) < 3:
                continue
            accels = re.findall(r"'([^']*)'", parts[2])
            if any(a and _accel_key(a) == want for a in accels):
                hits.append(f"{parts[0]} {parts[1]}")
    try:
        paths = ast.literal_eval(gs("get", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings").strip()
                                 .removeprefix("@as ") or "[]")
    except (ValueError, SyntaxError):
        paths = []
    for path in paths if isinstance(paths, list) else []:
        binding = gs("get", f"{CUSTOM_SCHEMA}:{path}", "binding").strip().strip("'")
        if binding and _accel_key(binding) == want:
            cmd = gs("get", f"{CUSTOM_SCHEMA}:{path}", "command").strip().strip("'")
            if "jarvis" in cmd and "toggle" in cmd:
                continue  # the user's own shortcut for `rose jarvis toggle`: not a conflict
            name = gs("get", f"{CUSTOM_SCHEMA}:{path}", "name").strip().strip("'")
            hits.append(f"custom shortcut '{name or path}'")
    return hits


def toggle() -> str:
    """What the hotkey does: stop Jarvis if it runs, else start it (a user-initiated start)."""
    from rose import jarvis

    if jarvis.running():
        return jarvis.stop("stopped by the hotkey")
    try:
        jarvis.start("hotkey")
        return "Jarvis mode on."
    except Exception as e:
        from rose.common import notify_desktop
        notify_desktop("ROSE: Jarvis not started", str(e)[:200])
        return f"Jarvis not started: {e}"


class JarvisHotkey(threading.Thread):
    """Keeps a HotkeyGrabber for the configured combo; re-grabs when the config changes."""

    def __init__(self, grabber_factory: Callable | None = None, on_press: Callable[[], object] | None = None,
                 config: Callable[[], dict] | None = None):
        super().__init__(daemon=True, name="rose-jarvis-hotkey")
        from rose.config import load_config

        self.config = config or load_config
        self.on_press = on_press or toggle
        self.factory = grabber_factory or self._grabber
        self._halt = threading.Event()
        self.grabber = None
        self.current = None
        self.error = ""

    @staticmethod
    def _grabber(combo: str, on_press, on_error):
        from rose import hotkey
        from rose.common import display_env
        return hotkey.HotkeyGrabber(combo, on_press, on_error, display=display_env().get("DISPLAY"))

    def stop(self) -> None:
        self._halt.set()
        if self.grabber is not None:
            self.grabber.stop()

    def info(self) -> dict:
        ok = self.grabber is not None and getattr(self.grabber, "ok", threading.Event()).is_set()
        return {"hotkey": self.current or "", "active": bool(ok), "error": self.error or None}

    def _pressed(self) -> None:
        _log({"event": "jarvis_hotkey"})
        threading.Thread(target=self.on_press, daemon=True).start()

    def _error(self, msg: str) -> None:
        self.error = msg
        _log({"event": "jarvis_hotkey_error", "error": msg[:200]})

    def apply(self) -> None:
        """Grab the configured combo (or release it) if it changed. Tests call this directly."""
        try:
            want = spec(self.config())
        except Exception:
            want = self.current or ""
        if want == self.current:
            return
        if self.grabber is not None:
            self.grabber.stop()
            self.grabber = None
        self.current, self.error = want, ""
        if want:
            self.grabber = self.factory(want, self._pressed, self._error)
            self.grabber.start()

    def run(self) -> None:
        while not self._halt.is_set():
            self.apply()
            self._halt.wait(CHECK_EVERY)
        if self.grabber is not None:
            self.grabber.stop()


def start() -> JarvisHotkey:
    hk = JarvisHotkey()
    hk.start()
    return hk
