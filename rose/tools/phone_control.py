"""Phone device controls over ADB: volume, media, quick settings, status, screen, notifications, calls in
progress, alarms/timers, URLs, showing text and scrolling. Add-on to rose/tools/phone.py and phone_actions.py (those stay
as they are); everything here uses Android's own shell commands, no pixel guessing:

* volume: `cmd media_session volume --stream N --get/--set` (Android 10+), key events as a fallback;
* settings: `cmd wifi`, `cmd bluetooth_manager`, `svc data`, `cmd connectivity airplane-mode`,
  `cmd notification set_dnd`, `cmd location`, `cmd power set-mode`, `cmd uimode night` (dark mode),
  `cmd audio set-ringer-mode` and `settings put` (brightness, rotation, screen timeout). The flashlight, hotspot
  and NFC have no working shell command, so a small on-device helper (rose/assets/phone/rose-ctl.dex, run with
  app_process as the shell user) calls the camera / tethering / NFC services directly; the flashlight falls back
  to its quick-settings tile;
* status: one `adb shell` round trip with dumpsys/settings reads.

Anything that can cut the phone off from ROSE (Wi-Fi off, airplane on, mobile data off, hotspot on: wireless
ADB runs over the network), dismiss notifications or answer/end a call is approval-worthy; the network ones need
confirm=true.
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Literal

from rose.common import ToolError
from rose.tools import phone

STREAMS = {"call": 0, "system": 1, "ring": 2, "media": 3, "alarm": 4, "notification": 5}
_VOL = re.compile(r"volume is (\d+) in range \[(\d+)\.\.(\d+)\]")
_premute: dict[str, int] = {}


# ---------------- volume ----------------

def _vol_get(stream: str) -> tuple[int, int, int]:
    """(current, min, max) for a stream."""
    out = phone._shell("cmd", "media_session", "volume", "--stream", str(STREAMS[stream]), "--get")
    m = _VOL.search(out)
    if not m:
        raise ToolError("This phone doesn't report volume levels (needs Android 10+).")
    return int(m[1]), int(m[2]), int(m[3])


def _vol_set(stream: str, value: int) -> None:
    phone._shell("cmd", "media_session", "volume", "--show", "--stream", str(STREAMS[stream]), "--set", str(value))


def _vol_text(stream: str, cur: int, lo: int, hi: int) -> str:
    pct = round(100 * (cur - lo) / max(1, hi - lo))
    return f"Phone {stream} volume {cur}/{hi} ({pct}%)" + (" - muted." if cur == lo else ".")


def phone_volume(action: Literal["get", "up", "down", "set", "max", "mute", "unmute"] = "get",
                 stream: Literal["media", "ring", "alarm", "call", "notification", "system"] = "media",
                 level: int | None = None, steps: int = 1) -> str:
    """Phone volume: get, up/down (steps), set (level 0-100 %), max, mute, unmute. stream: media (default),
    ring, alarm, call, notification, system. Silent/vibrate: phone_setting('ringer', ...)."""
    steps = max(1, min(int(steps), 15))
    try:
        cur, lo, hi = _vol_get(stream)
    except ToolError:
        if action in ("up", "down") and stream == "media":  # old Android: plain key presses
            for _ in range(steps):
                phone._shell("input", "keyevent", "KEYCODE_VOLUME_UP" if action == "up" else "KEYCODE_VOLUME_DOWN")
            return f"Pressed volume {action} {steps}x on the phone."
        raise
    if action == "get":
        return _vol_text(stream, cur, lo, hi)
    if action in ("up", "down"):
        new = cur + steps if action == "up" else cur - steps
    elif action == "set":
        if level is None or not 0 <= level <= 100:
            raise ToolError("set needs level 0-100 (percent).")
        new = lo + round((hi - lo) * level / 100)
    elif action == "max":
        new = hi
    elif action == "mute":
        if cur > lo:
            _premute[stream] = cur
        new = lo
    else:  # unmute
        new = _premute.pop(stream, 0) or (cur if cur > lo else lo + max(1, (hi - lo) // 3))
    new = max(lo, min(hi, new))
    _vol_set(stream, new)
    return _vol_text(stream, new, lo, hi)


# ---------------- media ----------------

MEDIA_KEYS = {"play_pause": "KEYCODE_MEDIA_PLAY_PAUSE", "play": "KEYCODE_MEDIA_PLAY",
              "pause": "KEYCODE_MEDIA_PAUSE", "next": "KEYCODE_MEDIA_NEXT", "previous": "KEYCODE_MEDIA_PREVIOUS",
              "stop": "KEYCODE_MEDIA_STOP", "forward": "KEYCODE_MEDIA_FAST_FORWARD",
              "rewind": "KEYCODE_MEDIA_REWIND"}


def phone_media(action: Literal["play_pause", "play", "pause", "next", "previous", "stop", "forward",
                                "rewind"]) -> str:
    """Control whatever is playing on the phone (Spotify, YouTube, ...)."""
    phone._shell("input", "keyevent", MEDIA_KEYS[action])
    return f"Sent {action.replace('_', '/')} to the phone's media player."


# ---------------- quick settings ----------------

SETTINGS = Literal["wifi", "bluetooth", "mobile_data", "airplane", "dnd", "location", "battery_saver",
                   "auto_rotate", "brightness", "screen_timeout", "flashlight", "torch", "hotspot", "nfc",
                   "dark_mode", "ringer"]
_ON = {"on", "true", "1", "enable", "enabled", "yes"}
_OFF = {"off", "false", "0", "disable", "disabled", "no"}
_NAMES = {"dnd": "Do Not Disturb", "wifi": "Wi-Fi", "nfc": "NFC", "hotspot": "Wi-Fi hotspot",
          "flashlight": "flashlight", "torch": "flashlight", "dark_mode": "dark mode"}
RINGER = {"normal": "NORMAL", "ring": "NORMAL", "sound": "NORMAL", "on": "NORMAL", "vibrate": "VIBRATE",
          "vibration": "VIBRATE", "silent": "SILENT", "mute": "SILENT", "off": "SILENT"}

# On-device helper (android/phone-helper/RoseCtl.java) for switches with no working shell command: flashlight,
# hotspot, NFC. Its remote name carries the content hash, so a rebuilt dex is pushed again automatically.
CTL_DEX = Path(__file__).resolve().parent.parent / "assets" / "phone" / "rose-ctl.dex"
_ctl_remote: str | None = None


def _onoff(value: str) -> bool:
    v = value.strip().lower()
    if v in _ON:
        return True
    if v in _OFF:
        return False
    raise ToolError("value must be 'on', 'off' or 'toggle'.")


def _run(*args: str) -> str:
    out = phone._shell(*args)
    if re.search(r"\b(Exception|Error|Unknown command|not allowed|Permission Denial)\b", out):
        raise ToolError(f"The phone refused: {out.strip()[-200:]}")
    return out


def _sh(script: str) -> str:
    """Run a raw shell line (pipes allowed) on the phone; for fixed, ROSE-written commands only."""
    return str(phone._adb("shell", script, timeout=20))


def _ctl_path() -> str:
    global _ctl_remote
    if _ctl_remote is None:
        _ctl_remote = f"/data/local/tmp/rose-ctl-{hashlib.sha256(CTL_DEX.read_bytes()).hexdigest()[:10]}.dex"
    return _ctl_remote


def _ctl_shell(script: str, timeout: float = 20) -> str:
    """Run a shell line that uses the helper (guarded by `[ -f dex ]`); pushes the helper first if it isn't there."""
    out = str(phone._adb("shell", script, timeout=timeout))
    if out.strip().endswith("NOFILE"):
        phone._adb("push", str(CTL_DEX), _ctl_path(), timeout=60)
        out = str(phone._adb("shell", script, timeout=timeout))
    return out


def _ctl(*args: str, timeout: float = 20) -> str:
    """Run one RoseCtl command on the phone (~0.3-0.7 s); pushes the helper first if it isn't there."""
    dex = _ctl_path()
    out = _ctl_shell(f"if [ -f {dex} ]; then CLASSPATH={dex} app_process / RoseCtl {' '.join(args)}; "
                     "else echo NOFILE; fi", timeout=timeout)
    line = next((ln for ln in reversed(out.splitlines()) if ln.startswith(("OK ", "ERR "))), out.strip())
    if not line.startswith("OK "):
        raise ToolError(f"The phone refused: {line.removeprefix('ERR ')[-200:]}")
    return line[3:]


def _torch_on() -> bool:
    """The flashlight's state, from the camera service's torch log (newest entry first)."""
    out = _sh("dumpsys media.camera | grep -m1 'Torch for camera id'")
    return "turned on" in out


# The camera service turns the torch off as soon as the client that switched it on dies, so a one-shot
# `RoseCtl torch on` only blinks. "on" starts `RoseCtl torch hold` detached on the phone (process name below);
# it keeps its binder client alive until "off" kills it.
TORCH_PROC = "rose-torch"
TORCH_LOG = "/data/local/tmp/rose-torch.log"
# Its comm stays "main" (app_process), so pkill can't see the nice name; pidof reads the cmdline and can.
TORCH_KILL = f"for p in $(pidof {TORCH_PROC}); do kill $p; done; true"


def _torch_hold() -> None:
    """Start the background torch holder and wait for its OK/ERR line."""
    dex = _ctl_path()
    _ctl_shell(f"if [ -f {dex} ]; then {TORCH_KILL}; rm -f {TORCH_LOG}; "
               f"CLASSPATH={dex} nohup app_process / --nice-name={TORCH_PROC} RoseCtl torch hold "
               f"</dev/null >{TORCH_LOG} 2>&1 & else echo NOFILE; fi")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        time.sleep(0.25)
        out = _sh(f"cat {TORCH_LOG} 2>/dev/null")
        line = next((ln for ln in out.splitlines() if ln.startswith(("OK ", "ERR "))), None)
        if line and line.startswith("OK "):
            return
        if line:
            raise ToolError(f"The phone refused: {line.removeprefix('ERR ')[-200:]}")
    _sh(TORCH_KILL)
    raise ToolError("The phone refused: the torch helper didn't answer in 5 s")


def _torch_switch(on: bool) -> None:
    if on:
        _torch_hold()
    else:
        _sh(TORCH_KILL)  # its exit turns a torch it switched on off
        _ctl("torch", "off")           # and this covers a torch switched on elsewhere


# Morse SOS (... --- ...) twice, as alternating on/off milliseconds starting with "on". Unit 250 ms: dot 1,
# dash 3, gap inside a letter 1, between letters 3, between the two rounds 7. Played by one RoseCtl process on
# the phone, so the timing is exact (an adb call per flash would add ~0.4 s each).
_U = 250
_S, _O = [_U] * 5, [3 * _U, _U, 3 * _U, _U, 3 * _U]
_SOS_ROUND = _S + [3 * _U] + _O + [3 * _U] + _S
SOS_PATTERN = _SOS_ROUND + [7 * _U] + _SOS_ROUND


def _flash_sos() -> str:
    _sh(TORCH_KILL)  # a held torch would fight the pattern's own client
    _ctl("torch", "pattern", ",".join(map(str, SOS_PATTERN)), timeout=sum(SOS_PATTERN) / 1000 + 15)
    return "Phone flashlight flashed SOS (... --- ...) twice; it's off now."


def _flashlight(on: bool) -> str:
    try:
        try:
            _torch_switch(on)
        except ToolError:  # the camera service is briefly busy now and then: one quick retry
            time.sleep(0.3)
            _torch_switch(on)
    except ToolError as e:
        # Only when this phone won't let the shell drive the torch at all: tap the quick-settings tile instead.
        if not re.search(r"Security|not available|ClassNotFound|NoSuchMethod", str(e)) or not _tile_flashlight(on):
            raise ToolError(f"Couldn't switch the flashlight ({e}).") from None
    return f"Phone flashlight turned {'on' if on else 'off'}."


def _tile_flashlight(on: bool) -> bool:
    """Fallback for phones where the camera service refuses the shell: tap the quick-settings tile."""
    from rose.tools import phone_actions as A
    if _torch_on() == on:
        return True
    phone._shell("cmd", "statusbar", "expand-settings")
    time.sleep(0.5)  # let the panel finish opening: a dump mid-animation misses the tile and costs another ~2.5 s
    try:
        tile = A._wait_ui(lambda ns: next((n for n in ns if re.search(r"flash ?light|torch", n["text"] + " " + n["desc"], re.I)), None), 3)
        if not tile:
            return False
        A._tap(tile)
        return True
    finally:
        time.sleep(0.4)
        phone._shell("cmd", "statusbar", "collapse")


def _ringer_mode() -> str:
    m = re.search(r"mode \(internal\) = (\w+)", _sh("dumpsys audio | grep -m1 'mode (internal)'"))
    return m[1] if m else ""


# Current on/off state of each toggle: (shell command, parser). Used for value='toggle'.
_STATE: dict = {
    "wifi": ("settings get global wifi_on", lambda o: o.strip() not in ("0", "")),
    "bluetooth": ("settings get global bluetooth_on", lambda o: o.strip() not in ("0", "")),
    "mobile_data": ("settings get global mobile_data", lambda o: o.strip() not in ("0", "")),
    "airplane": ("settings get global airplane_mode_on", lambda o: o.strip() == "1"),
    "dnd": ("settings get global zen_mode", lambda o: o.strip() not in ("0", "")),
    "location": ("settings get secure location_mode", lambda o: o.strip() not in ("0", "")),
    "battery_saver": ("settings get global low_power", lambda o: o.strip() == "1"),
    "auto_rotate": ("settings get system accelerometer_rotation", lambda o: o.strip() == "1"),
    "dark_mode": ("cmd uimode night", lambda o: "yes" in o),
}


def _is_on(setting: str) -> bool:
    if setting in ("flashlight", "torch"):
        return _torch_on()
    if setting in ("nfc", "hotspot"):
        return _ctl(setting, "state").endswith(" on")
    cmd, parse = _STATE[setting]
    return parse(_sh(cmd))


def _brightness(value: str) -> str:
    v = value.strip().lower()
    if v == "auto":
        _run("settings", "put", "system", "screen_brightness_mode", "1")
        return "Phone brightness set to automatic."
    if v in ("up", "down", "max", "min"):
        cur = _sh("settings get system screen_brightness").strip()
        now = int(cur) / 2.55 if cur.isdigit() else 50
        pct = {"up": now + 15, "down": now - 15, "max": 100, "min": 0}[v]
    else:
        try:
            pct = float(v.rstrip("%"))
        except ValueError:
            raise ToolError("brightness takes 0-100, up, down, max, min or 'auto'.") from None
        if not 0 <= pct <= 100:
            raise ToolError("brightness takes 0-100, up, down, max, min or 'auto'.")
    pct = max(0.0, min(100.0, pct))
    _run("settings", "put", "system", "screen_brightness_mode", "0")
    _run("settings", "put", "system", "screen_brightness", str(max(1, round(pct * 2.55))))
    return f"Phone brightness set to {pct:.0f}%."


def phone_setting(setting: SETTINGS, value: str = "on", confirm: bool = False) -> str:
    """Phone setting. value on/off/toggle; flashlight also sos (Morse SOS, ~16 s); dark_mode also auto; ringer normal/vibrate/silent; brightness
    0-100/up/down/max/min/auto; screen_timeout seconds. Wi-Fi/data off, airplane/hotspot on need confirm=true."""
    if setting == "brightness":
        return _brightness(value)
    if setting == "screen_timeout":
        try:
            secs = int(float(value))
        except ValueError:
            raise ToolError("screen_timeout takes seconds (15-1800).") from None
        secs = max(15, min(secs, 1800))
        _run("settings", "put", "system", "screen_off_timeout", str(secs * 1000))
        return f"Phone screen timeout set to {secs} s."
    if setting == "ringer":
        mode = RINGER.get(value.strip().lower())
        if not mode:
            raise ToolError("ringer takes normal, vibrate or silent.")
        _run("cmd", "audio", "set-ringer-mode", mode)
        got = _ringer_mode()
        if got and got != mode:
            raise ToolError(f"The phone kept its ringer on {got.lower()} (Do Not Disturb may be blocking it).")
        return f"Phone ringer set to {mode.lower()}."
    if setting in ("flashlight", "torch") and value.strip().lower() == "sos":
        return _flash_sos()
    if setting == "dark_mode" and value.strip().lower() == "auto":
        _run("cmd", "uimode", "night", "auto")
        return "Phone dark mode set to automatic (follows sunset/sunrise)."

    on = (not _is_on(setting)) if value.strip().lower() == "toggle" else _onoff(value)
    cuts = ((setting == "wifi" and not on) or (setting == "airplane" and on) or (setting == "mobile_data" and not on)
            or (setting == "hotspot" and on))
    if cuts and not confirm:
        raise ToolError(f"Turning {_NAMES.get(setting, setting.replace('_', ' '))} {'on' if on else 'off'} can "
                        "disconnect ROSE from the phone (wireless ADB runs over the network). Ask the user, then "
                        "call with confirm=true.")
    if setting in ("flashlight", "torch"):
        return _flashlight(on)
    if setting == "wifi":
        try:
            _run("cmd", "wifi", "set-wifi-enabled", "enabled" if on else "disabled")
        except ToolError:
            _run("svc", "wifi", "enable" if on else "disable")
    elif setting == "bluetooth":
        try:
            _run("cmd", "bluetooth_manager", "enable" if on else "disable")
        except ToolError:
            _run("svc", "bluetooth", "enable" if on else "disable")
    elif setting == "mobile_data":
        try:
            _run("cmd", "phone", "data", "enable" if on else "disable")
        except ToolError:
            _run("svc", "data", "enable" if on else "disable")
    elif setting == "airplane":
        _run("cmd", "connectivity", "airplane-mode", "enable" if on else "disable")
    elif setting == "dnd":
        _run("cmd", "notification", "set_dnd", "priority" if on else "off")
    elif setting == "location":
        _run("cmd", "location", "set-location-enabled", "true" if on else "false")
    elif setting == "battery_saver":
        _run("cmd", "power", "set-mode", "1" if on else "0")
    elif setting == "auto_rotate":
        _run("settings", "put", "system", "accelerometer_rotation", "1" if on else "0")
    elif setting == "dark_mode":
        _run("cmd", "uimode", "night", "yes" if on else "no")
    elif setting in ("nfc", "hotspot"):
        got = _ctl(setting, "on" if on else "off")
        if not got.endswith(" on" if on else " off"):
            raise ToolError(f"The phone's {_NAMES[setting]} is still {got.split()[-1]}.")
    return f"Phone {_NAMES.get(setting, setting.replace('_', ' '))} turned {'on' if on else 'off'}."


# ---------------- status ----------------

_STATUS_SCRIPT = "; ".join([
    "echo @@battery", "dumpsys battery",
    "echo @@power", "dumpsys power | grep -m1 mWakefulness=",
    "echo @@lock", "dumpsys window | grep -m2 -iE 'isKeyguardShowing|mShowingLockscreen'",
    "echo @@focus", "dumpsys window | grep -m1 mCurrentFocus",
    "echo @@wifi", "dumpsys wifi | grep -m1 'mWifiInfo SSID'",
    "echo @@call", "dumpsys telephony.registry | grep -m1 mCallState",
    *[f"echo @@s_{k}; settings get {ns} {k}" for ns, k in (
        ("global", "wifi_on"), ("global", "bluetooth_on"), ("global", "airplane_mode_on"),
        ("global", "mobile_data"), ("global", "zen_mode"), ("global", "low_power"),
        ("system", "screen_brightness"), ("system", "screen_brightness_mode"),
        ("system", "accelerometer_rotation"))],
    *[f"echo @@v_{n}; cmd media_session volume --stream {STREAMS[n]} --get" for n in ("media", "ring", "alarm")],
    "echo @@storage", "df -h /data | tail -1",
    "echo @@nfc", "cmd nfc status",
    "echo @@night", "cmd uimode night",
    "echo @@ringer", "dumpsys audio | grep -m1 'mode (internal)'",
    "echo @@torch", "dumpsys media.camera | grep -m1 'Torch for camera id'",
])


def _sections(out: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for chunk in out.split("@@")[1:]:
        name, _, body = chunk.partition("\n")
        parts[name.strip()] = body.strip()
    return parts


def phone_status() -> dict:
    """Phone battery, screen/lock, foreground app, Wi-Fi network, call state, volumes, toggles, storage."""
    s = _sections(phone._adb("shell", _STATUS_SCRIPT, timeout=25))
    bat = dict(re.findall(r"^\s*([\w ]+?): (.+)$", s.get("battery", ""), re.M))
    plugged = [k.split()[0] for k in ("AC powered", "USB powered", "Wireless powered") if bat.get(k) == "true"]
    st = {"2": "charging", "3": "discharging", "4": "not charging", "5": "full"}.get(bat.get("status", ""), "unknown")
    out: dict = {"battery": {"level": int(bat["level"]) if bat.get("level", "").isdigit() else None, "state": st,
                             "plugged": plugged[0].lower() if plugged else None,
                             "temp_c": int(bat["temperature"]) / 10 if bat.get("temperature", "").isdigit() else None}}
    out["screen_on"] = "Awake" in s.get("power", "")
    out["locked"] = bool(re.search(r"(isKeyguardShowing|mShowingLockscreen)=true", s.get("lock", "")))
    m = re.search(r"\s([\w.]+)/", s.get("focus", ""))
    out["foreground_app"] = m[1] if m else None
    m = re.search(r'SSID: "?([^",]*)"?,', s.get("wifi", ""))
    out["wifi_network"] = m[1] if m and m[1] not in ("<unknown ssid>", "") else None
    m = re.search(r"mCallState=(\d)", s.get("call", ""))
    out["call"] = {"0": "idle", "1": "ringing", "2": "in call"}.get(m[1]) if m else None

    def flag(k):
        v = s.get(f"s_{k}", "")
        return None if not v.lstrip("-").isdigit() else v != "0"
    out.update(wifi=flag("wifi_on"), bluetooth=flag("bluetooth_on"), airplane=flag("airplane_mode_on"),
               mobile_data=flag("mobile_data"), dnd=flag("zen_mode"), battery_saver=flag("low_power"),
               auto_rotate=flag("accelerometer_rotation"))
    b = s.get("s_screen_brightness", "")
    out["brightness"] = "auto" if s.get("s_screen_brightness_mode") == "1" else (
        f"{round(int(b) / 2.55)}%" if b.isdigit() else None)
    vols = {}
    for n in ("media", "ring", "alarm"):
        m = _VOL.search(s.get(f"v_{n}", ""))
        if m:
            vols[n] = f"{m[1]}/{m[3]}"
    out["volume"] = vols or None
    nfc = s.get("nfc", "").lower()
    out["nfc"] = "enabled" in nfc if "nfc is" in nfc else None
    night = s.get("night", "").lower()
    out["dark_mode"] = ("auto" if "auto" in night else "yes" in night) if "night mode" in night else None
    m = re.search(r"= (\w+)", s.get("ringer", ""))
    out["ringer"] = m[1].lower() if m else None
    out["flashlight"] = "turned on" in s.get("torch", "")
    df = s.get("storage", "").split()
    out["storage"] = {"size": df[1], "used": df[2], "free": df[3]} if len(df) >= 4 else None
    return out


# ---------------- screen ----------------

def _locked() -> bool:
    out = phone._adb("shell", "dumpsys window | grep -iE 'isKeyguardShowing|mShowingLockscreen'")
    return bool(re.search(r"(isKeyguardShowing|mShowingLockscreen)=true", out))


def phone_screen(action: Literal["wake", "lock", "unlock"]) -> str:
    """Phone screen: wake it, lock it (screen off), or unlock (only swipe/no-PIN locks; never enters a PIN)."""
    if action == "lock":
        phone._shell("input", "keyevent", "KEYCODE_SLEEP")
        return "Phone screen locked."
    phone._shell("input", "keyevent", "KEYCODE_WAKEUP")
    if action == "wake":
        return "Phone screen is on."
    phone._shell("wm", "dismiss-keyguard")
    time.sleep(0.8)
    if _locked():
        return ("The phone has a PIN lock: in the Rose app, phone_unlock asks the user for the PIN privately; "
                "otherwise the user unlocks it by hand.")
    return "Phone unlocked."


# ---------------- notifications ----------------

_NOTIF_FIELD = re.compile(r"android\.(title|text|bigText)=\w+ \((.*)\)\s*$")


def _notifications() -> list[dict]:
    out = phone._adb("shell", "dumpsys notification --noredact", timeout=25)
    items: list[dict] = []
    cur: dict | None = None
    for line in out.splitlines():
        m = re.search(r"NotificationRecord\(0x[0-9a-f]+: pkg=([\w.]+)", line)
        if m:
            cur = {"app": m[1], "title": "", "text": ""}
            items.append(cur)
            continue
        if cur is not None and (m := _NOTIF_FIELD.search(line)):
            key = "text" if m[1] == "bigText" and not cur["text"] else m[1]
            if key in ("title", "text") and not cur[key]:
                cur[key] = m[2][:200]
    seen, uniq = set(), []
    for n in items:
        k = (n["app"], n["title"], n["text"])
        if (n["title"] or n["text"]) and k not in seen and n["app"] != "android":
            seen.add(k)
            uniq.append(n)
    return uniq[:40]


def phone_notifications(action: Literal["list", "open", "quick_settings", "close", "clear_all"] = "list",
                        confirm: bool = False) -> list[dict] | str:
    """Phone notifications: list (app, title, text), open the shade, open quick settings, close it, or
    clear_all (dismisses everything: needs confirm=true)."""
    if action == "list":
        return _notifications() or "No notifications on the phone."
    if action == "open":
        phone._shell("cmd", "statusbar", "expand-notifications")
        return "Opened the phone's notification shade."
    if action == "quick_settings":
        phone._shell("cmd", "statusbar", "expand-settings")
        return "Opened the phone's quick settings."
    if action == "close":
        phone._shell("cmd", "statusbar", "collapse")
        return "Closed the phone's notification shade."
    if not confirm:
        raise ToolError("clear_all dismisses every notification on the phone. Ask the user, then confirm=true.")
    from rose.tools import phone_actions as A
    phone._shell("cmd", "statusbar", "expand-notifications")
    btn = A._wait_ui(lambda ns: next((n for n in ns if re.fullmatch(r"(clear|dismiss)( all)?",
                                                                       (n["text"] or n["desc"]).strip(), re.I)), None), 3)
    if not btn:
        phone._shell("cmd", "statusbar", "collapse")
        raise ToolError("No 'Clear all' button in the phone's notification shade (nothing clearable?).")
    A._tap(btn)
    time.sleep(0.4)
    phone._shell("cmd", "statusbar", "collapse")
    return "Cleared the phone's notifications."


# ---------------- calls in progress ----------------

def _call_state() -> str:
    m = re.search(r"mCallState=(\d)", phone._adb("shell", "dumpsys telephony.registry | grep -m1 mCallState"))
    return {"0": "idle", "1": "ringing", "2": "in call"}.get(m[1] if m else "", "unknown")


def phone_call_control(action: Literal["status", "answer", "end", "reject", "mute_mic", "speaker"]) -> str:
    """Handle the current phone call: status, answer (ringing), end/reject, mute_mic (toggles), speaker
    (toggles, taps the in-call Speaker button)."""
    state = _call_state()
    if action == "status":
        return f"Phone call state: {state}."
    if action == "answer":
        if state != "ringing":
            raise ToolError(f"No incoming call to answer (state: {state}).")
        phone._shell("input", "keyevent", "KEYCODE_CALL")
        return "Answered the call on the phone."
    if action in ("end", "reject"):
        if state == "idle":
            raise ToolError("No call to end on the phone.")  # ENDCALL while idle would just turn the screen off
        phone._shell("input", "keyevent", "KEYCODE_ENDCALL")
        return "Rejected the incoming call." if state == "ringing" else "Ended the call on the phone."
    if state != "in call":
        raise ToolError(f"No call in progress (state: {state}).")
    if action == "mute_mic":
        phone._shell("input", "keyevent", "KEYCODE_MUTE")
        return "Toggled the phone's microphone mute."
    from rose.tools import phone_actions as A
    btn = A._wait_ui(lambda ns: next((n for n in ns if re.search(r"speaker", n["text"] + " " + n["desc"], re.I)), None), 3, A.QUICK)
    if not btn:
        raise ToolError("No Speaker button on the phone's call screen (open the call screen first).")
    if not A._tap_seen(btn):
        raise ToolError("The phone screen changed before Speaker was pressed, so it was not pressed. Try again.")
    return "Toggled the phone's speaker."


# ---------------- alarms / timers ----------------

def _parse_time(t: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?\s*", t.lower())
    if not m:
        raise ToolError("time must look like 07:30 (24-hour) or 7:30 pm.")
    h, mi = int(m[1]), int(m[2] or 0)
    if m[3]:
        if not 1 <= h <= 12:
            raise ToolError("With am/pm the hour is 1-12.")
        h = h % 12 + (12 if m[3] == "pm" else 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ToolError("Invalid time.")
    return h, mi


_NEXT_ALARM = re.compile(r"Next alarm clock information:\s*\n\s*user:\d+.*?time:(\d+)")


def _next_alarm() -> str:
    out = _sh("dumpsys alarm | grep -A1 'Next alarm clock information'")
    m = _NEXT_ALARM.search(out)
    if not m:
        return "No alarm is set on the phone."
    import datetime as dt
    when = dt.datetime.fromtimestamp(int(m[1]) / 1000)
    day = "today" if when.date() == dt.date.today() else (
        "tomorrow" if when.date() == dt.date.today() + dt.timedelta(days=1) else when.strftime("%a %d %b"))
    return f"Next phone alarm: {when:%H:%M} {day}."


def phone_alarm(time: str = "", timer_minutes: float = 0, label: str = "",
                action: Literal["set", "next", "list", "dismiss", "snooze"] = "set") -> str:
    """Phone alarms. set: alarm at time ('07:30', '7:30 pm') or timer (timer_minutes), optional label.
    next: when the next alarm rings. list: open alarms. dismiss/snooze: the ringing alarm."""
    if action == "next":
        return _next_alarm()
    if action == "list":
        _run("am", "start", "-a", "android.intent.action.SHOW_ALARMS")
        return "Opened the phone's alarms."
    if action in ("dismiss", "snooze"):
        _run("am", "start", "-a", f"android.intent.action.{action.upper()}_ALARM")
        return f"Sent {action} to the phone's ringing alarm."
    label = label.strip()[:60]
    extra = ["--es", "android.intent.extra.alarm.MESSAGE", label] if label else []
    if timer_minutes:
        secs = round(float(timer_minutes) * 60)
        if not 1 <= secs <= 24 * 3600:
            raise ToolError("timer_minutes must be between 1 second and 24 hours.")
        _run("am", "start", "-a", "android.intent.action.SET_TIMER", "--ei", "android.intent.extra.alarm.LENGTH",
             str(secs), "--ez", "android.intent.extra.alarm.SKIP_UI", "true", *extra)
        mins, s = divmod(secs, 60)
        return f"Timer set on the phone for {mins} min" + (f" {s} s" if s else "") + (f" ({label})." if label else ".")
    if not time.strip():
        _run("am", "start", "-a", "android.intent.action.SHOW_ALARMS")
        return "Opened the phone's alarms."
    h, mi = _parse_time(time)
    _run("am", "start", "-a", "android.intent.action.SET_ALARM", "--ei", "android.intent.extra.alarm.HOUR", str(h),
         "--ei", "android.intent.extra.alarm.MINUTES", str(mi), "--ez", "android.intent.extra.alarm.SKIP_UI", "true",
         *extra)
    return f"Alarm set on the phone for {h:02d}:{mi:02d}" + (f" ({label})." if label else ".")


# ---------------- URLs / scrolling ----------------

def phone_open_url(url: str) -> str:
    """Open an http(s) link on the phone (its default browser or the matching app, e.g. YouTube, Maps)."""
    u = url.strip()
    if not re.fullmatch(r"https?://[^\s'\"<>]{3,2000}", u):
        raise ToolError("Give a full http(s):// link.")
    _run("am", "start", "-a", "android.intent.action.VIEW", "-d", u)
    return f"Opened {u[:120]} on the phone."


DISPLAY_BROWSERS = ("com.android.chrome/com.google.android.apps.chrome.Main",
                    "com.brave.browser/com.google.android.apps.chrome.Main")


def phone_display(text: str, color: str = "#ff5c8a", background: str = "#111111") -> str:
    """Show text big and centred on the phone screen (a full-screen page in Chrome). Use for 'display/show
    <text> on my phone'. One ADB call; nothing is saved on the phone."""
    import base64
    import html

    t = text.strip()
    if not t:
        raise ToolError("Give the text to show.")
    if len(t) > 2000:
        raise ToolError("Text is over 2000 characters; send a file with send_to_phone instead.")
    for c in (color, background):
        if not re.fullmatch(r"#[0-9a-fA-F]{3,8}|[a-zA-Z]{3,20}", c):
            raise ToolError(f"Bad colour: {c!r} (use #rrggbb or a CSS name).")
    size = "18vw" if len(t) <= 16 else "10vw" if len(t) <= 60 else "6vw"
    body = html.escape(t).replace("\n", "<br>")
    page = ("<!DOCTYPE html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>ROSE</title></head><body style='margin:0;min-height:100vh;background:{background};display:flex;"
            "align-items:center;justify-content:center'><h1 style='color:" + color + f";font:700 {size} system-ui,"
            "sans-serif;text-align:center;overflow-wrap:anywhere;padding:4vw'>" + body + "</h1></body></html>")
    url = "data:text/html;base64," + base64.b64encode(page.encode()).decode()
    last = ""
    for comp in DISPLAY_BROWSERS:
        try:
            _run("am", "start", "-n", comp, "-a", "android.intent.action.VIEW", "-d", url)
            return f"Showing on the phone: {t[:80]}"
        except ToolError as e:
            last = str(e)
    raise ToolError(f"Couldn't open Chrome or Brave on the phone. {last}")


def _screen_size() -> tuple[int, int]:
    out = phone._shell("wm", "size")
    sizes = re.findall(r"(\d+)x(\d+)", out)
    if not sizes:
        raise ToolError("Couldn't read the phone's screen size.")
    w, h = sizes[-1]  # "Override size" (if any) comes after "Physical size"
    return int(w), int(h)


def phone_scroll(direction: Literal["down", "up", "left", "right"] = "down", amount: float = 0.5) -> str:
    """Scroll the phone screen (down = see content further down). amount = fraction of the screen (0.1-0.9)."""
    w, h = _screen_size()
    a = max(0.1, min(float(amount), 0.9))
    cx, cy = w // 2, h // 2
    dy, dx = round(h * a / 2), round(w * a / 2)
    x1, y1, x2, y2 = {"down": (cx, cy + dy, cx, cy - dy), "up": (cx, cy - dy, cx, cy + dy),
                      "right": (cx + dx, cy, cx - dx, cy), "left": (cx - dx, cy, cx + dx, cy)}[direction]
    phone._shell("input", "swipe", str(x1), str(y1), str(x2), str(y2), "300")
    return f"Scrolled the phone {direction}."
