"""Desktop notifications through notify-send (libnotify), and countdown timers."""

from __future__ import annotations

import secrets
import shlex
import shutil
from pathlib import Path
from typing import Literal

from rose.common import ToolError, display_env, require, run


def send_notification(
    title: str,
    message: str = "",
    urgency: Literal["low", "normal", "critical"] = "normal",
) -> str:
    """Show a desktop notification."""
    require("notify-send", "sudo apt install libnotify-bin")
    run(["notify-send", "--app-name=ROSE", f"--urgency={urgency}", title, message])
    return f"Notification shown: {title}"


TIMER_SOUND = "/usr/share/sounds/freedesktop/stereo/alarm-clock-elapsed.oga"
MAX_TIMER_S = 24 * 3600


def set_timer(minutes: float = 0, seconds: int = 0, label: str = "") -> str:
    """Countdown timer on the laptop: a desktop notification and a chime when it ends. Runs as a systemd user
    timer, so it survives ROSE restarts. Cancel: systemctl --user stop <unit>.timer (unit is in the reply)."""
    total = round(float(minutes or 0) * 60) + int(seconds or 0)
    if total < 1 or total > MAX_TIMER_S:
        raise ToolError("Timer must be between 1 second and 24 hours.")
    label = " ".join((label or "").split())[:80]
    for cmd in ("systemd-run", "notify-send"):
        require(cmd, "sudo apt install systemd libnotify-bin")
    title = f"⏰ {label}" if label else "⏰ Timer done"
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    span = " ".join(f"{v} {u}" for v, u in ((h, "h"), (m, "min"), (s, "s")) if v)
    note = ["notify-send", "--app-name=ROSE", "--urgency=critical", title, f"{span} timer finished"]
    sound = ["paplay", TIMER_SOUND] if Path(TIMER_SOUND).exists() and shutil.which("paplay") else ["true"]
    unit = f"rose-timer-{secrets.token_hex(3)}"
    env = display_env()
    run(["systemd-run", "--user", "--collect", f"--unit={unit}", f"--on-active={total}s",
         *[f"--setenv={k}={env[k]}" for k in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR") if env.get(k)],
         "/bin/sh", "-c", shlex.join(note) + "; " + shlex.join(sound)])
    return f"Timer set: {span}" + (f" ({label})" if label else "") + f". Cancel: systemctl --user stop {unit}.timer"

