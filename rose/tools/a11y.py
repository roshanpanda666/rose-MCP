"""Chromium/Electron accessibility: launch those apps with their tree switched on, and find the ones without.

On Linux, Chromium and Electron apps (VS Code, Brave, Discord, Slack, ROSE Desktop...) expose only an empty
AT-SPI tree (the app plus a bare window) unless the renderer is told to build one: the command-line switch
`--force-renderer-accessibility`, or the environment variable ACCESSIBILITY_ENABLED=1 for Electron. Without
it, ui_list returns nothing and ROSE falls back to a screenshot + OCR (1-3 s and far less exact).

* `chromium_launch(cmd)`: the command and env to start such an app with its tree on (open_app, open_project).
* `a11y_doctor()`: which running apps show windows but an empty tree, and whether they were started without
  the switch. Read-only: it never restarts anything (the app may hold unsaved work).

Making it permanent outside ROSE (a .desktop file edit) is documented in docs/ELECTRON_ACCESSIBILITY.md;
ROSE never edits system files itself.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from rose.config import load_config

FLAG = "--force-renderer-accessibility"
ENV = {"ACCESSIBILITY_ENABLED": "1"}

# Names that give a Chromium/Electron app away when its binary can't be inspected (shell wrappers, flatpak).
NAMES = ("brave", "chrome", "chromium", "code", "vscodium", "codium", "cursor", "slack", "discord", "electron",
         "teams", "signal", "obsidian", "spotify", "element", "whatsapp", "notion", "claude-desktop", "rose-desktop",
         "vivaldi", "microsoft-edge", "opera", "postman", "insomnia", "figma", "mattermost", "zoom")
# Files that sit next to every Chromium/Electron binary.
MARKERS = ("chrome_100_percent.pak", "v8_context_snapshot.bin", "resources.pak", "snapshot_blob.bin")
# An app that shows a window but has at most this many accessible nodes (app + window + a frame) is empty.
EMPTY_NODES = 4


def enabled() -> bool:
    """Config `electron_accessibility` (on by default)."""
    return bool(load_config().get("electron_accessibility", True))


def _binary(cmd: list[str]) -> str:
    """The real program in an Exec-style command (skips `env VAR=x` prefixes)."""
    args = list(cmd)
    if args and os.path.basename(args[0]) == "env":
        args = args[1:]
        while args and "=" in args[0] and not args[0].startswith("-"):
            args = args[1:]
    return args[0] if args else ""


def is_chromium(cmd: list[str], name: str = "") -> bool:
    """A Chromium/Electron app: Chromium's resource files next to the real binary, or a known name."""
    exe = _binary(cmd)
    if exe:
        try:
            from shutil import which
            path = Path(which(exe) or exe).resolve()
            if path.is_file() and any((path.parent / m).exists() for m in MARKERS):
                return True
        except OSError:
            pass
    # program names only (a folder like /tmp/chromium-test/ must not count); flatpak ids sit in later args
    hay = f"{name} {' '.join(os.path.basename(a) for a in cmd[:5])}".lower()
    return any(k in hay for k in NAMES)


def chromium_launch(cmd: list[str], name: str = "") -> tuple[list[str], dict[str, str]]:
    """(command, extra env) to start `cmd` with its accessibility tree on, if it is a Chromium/Electron app
    and config electron_accessibility is on; otherwise `cmd` unchanged and no extra env."""
    if not enabled() or not cmd or not is_chromium(cmd, name):
        return list(cmd), {}
    out = list(cmd)
    if FLAG not in out:
        out.append(FLAG)
    return out, dict(ENV)


_FIELD_CODES = {"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m",
                "@@", "@@u", "@@U", "@@f", "@@F"}  # @@ = flatpak file-forwarding markers


def desktop_exec(path: Path) -> list[str] | None:
    """The Exec line of a .desktop file as argv, field codes (%U, %F...) dropped. None if unreadable."""
    import configparser

    cp = configparser.RawConfigParser(strict=False, interpolation=None)
    try:
        cp.read(path, encoding="utf-8")
        line = cp["Desktop Entry"].get("Exec", "")
        argv = shlex.split(line)
    except (configparser.Error, KeyError, UnicodeDecodeError, ValueError):
        return None
    argv = [a.replace("%%", "%") for a in argv if a not in _FIELD_CODES]
    return argv or None


# ---------------------------------------------------------------- doctor


def _proc_info(pid: int) -> dict:
    """Command line and whether the process (or its parent of the same exe) got the switch or the env var."""
    info = {"cmd": "", "flag": False, "env": False}
    try:
        import psutil
        p = psutil.Process(pid)
        cmd = p.cmdline()
        info["cmd"] = " ".join(cmd)[:160]
        info["flag"] = FLAG in cmd
        try:
            info["env"] = p.environ().get("ACCESSIBILITY_ENABLED") == "1"
        except (psutil.AccessDenied, OSError):
            pass
    except Exception:
        pass
    return info


def classify(census: list[dict]) -> dict:
    """Split the helper's census ([{app, pid, windows, nodes}]) into empty / ok apps. Apps without windows
    (tray icons, daemons) are left out: they have nothing to show."""
    empty, ok = [], []
    for a in census:
        if int(a.get("windows", 0)) <= 0:
            continue
        row = {"app": a.get("app", ""), "pid": a.get("pid", 0), "nodes": a.get("nodes", 0)}
        (empty if int(a.get("nodes", 0)) <= EMPTY_NODES else ok).append(row)
    return {"empty": empty, "ok": ok}


def a11y_doctor() -> dict:
    """Which running apps show windows but an EMPTY accessibility tree (ui_* sees nothing), and why."""
    from rose.tools import ui

    census = ui._call({"op": "census", "limit": 40}).get("apps", [])
    res = classify(census)
    for row in res["empty"]:
        info = _proc_info(int(row["pid"] or 0))
        chromium = is_chromium(info["cmd"].split()[:1], row["app"])
        row["chromium"] = chromium
        if chromium and not (info["flag"] or info["env"]):
            row["fix"] = (f"started without {FLAG}: restart it through open_app/open_project (ask the user first: "
                          "it may hold unsaved work)")
        elif chromium:
            row["fix"] = "has the switch: the tree builds lazily, focus or use the window once"
        else:
            row["fix"] = "no accessibility support (canvas app, game, remote view): use screen_marks / OCR"
    for row in res["ok"]:
        row.pop("pid", None)
    res["summary"] = (f"{len(res['empty'])} app(s) with an empty tree, {len(res['ok'])} with a usable one."
                      + (" Permanent fix for apps started outside ROSE: docs/ELECTRON_ACCESSIBILITY.md."
                         if any(r.get("chromium") for r in res["empty"]) else ""))
    return res
