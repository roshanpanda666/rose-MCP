"""Direct device control by command (no screenshots or mouse): media, audio devices, Bluetooth devices,
Wi-Fi networks, speech, opening files, stopping processes, and user-defined command presets.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from rose.common import ToolError, display_env, launch_detached, run, run_text
from rose.config import load_config

MAX_OUTPUT = 8000
_out = run_text


# ---------------- media (MPRIS over D-Bus, works with Spotify, browsers, VLC, ...) ----------------

def _players() -> list[str]:
    names = _out(["busctl", "--user", "list", "--no-legend"]).splitlines()
    return [l.split()[0] for l in names if l.startswith("org.mpris.MediaPlayer2.")]


def _mpris_get(player: str, prop: str) -> str:
    return _out(["gdbus", "call", "--session", "--dest", player, "--object-path", "/org/mpris/MediaPlayer2",
                 "--method", "org.freedesktop.DBus.Properties.Get", "org.mpris.MediaPlayer2.Player", prop])


def _player_info(p: str) -> dict:
    status = re.search(r"'(\w+)'", _mpris_get(p, "PlaybackStatus"))
    meta = _mpris_get(p, "Metadata")
    title = re.search(r"'xesam:title': <'((?:[^'\\]|\\.)*)'>", meta)
    artist = re.search(r"'xesam:artist': <\['((?:[^'\\]|\\.)*)'", meta)
    return {"player": p.removeprefix("org.mpris.MediaPlayer2.").split(".")[0], "bus": p,
            "status": status.group(1) if status else "?", "title": title.group(1) if title else None,
            "artist": artist.group(1) if artist else None}


def media_control(action: Literal["status", "play_pause", "play", "pause", "next", "previous", "stop"] = "status",
                  player: str = "") -> dict | str:
    """Media playback (Spotify, browser, VLC...): status/play/pause/next... Default: the playing player."""
    buses = _players()
    with ThreadPoolExecutor(max_workers=max(1, len(buses))) as pool:
        players = list(pool.map(_player_info, buses))
    if not players:
        return "Nothing is playing and no media player is open."
    if action == "status":
        return {"players": [{k: v for k, v in p.items() if k != "bus"} for p in players]}
    target = next((p for p in players if player and player.lower() in p["player"].lower()), None) if player else \
        next((p for p in players if p["status"] == "Playing"), players[0])
    if target is None:
        raise ToolError(f"No player matches '{player}'. Open players: {[p['player'] for p in players]}")
    method = {"play_pause": "PlayPause", "play": "Play", "pause": "Pause", "next": "Next",
              "previous": "Previous", "stop": "Stop"}[action]
    run(["gdbus", "call", "--session", "--dest", target["bus"], "--object-path", "/org/mpris/MediaPlayer2",
         "--method", f"org.mpris.MediaPlayer2.Player.{method}"])
    return f"{method} on {target['player']}" + (f" ({target['title']})" if target["title"] else "") + "."


# ---------------- audio devices ----------------

def _wpctl_section(kind: str) -> list[dict]:
    text = _out(["wpctl", "status"])
    audio = text.split("Audio", 1)[1].split("Video", 1)[0] if "Audio" in text else text
    block = audio.split(f"{kind}:", 1)[1] if f"{kind}:" in audio else ""
    rows = []
    for line in block.splitlines()[1:]:
        if re.search(r"(Sinks|Sources|Filters|Streams):", line):
            break
        m = re.search(r"(\*?)\s*(\d+)\.\s+(.+?)(?:\s+\[vol:.*\])?\s*$", line)
        if m:
            rows.append({"id": int(m.group(2)), "name": m.group(3).strip(), "default": m.group(1) == "*"})
    return rows


def audio_devices() -> dict:
    """Audio outputs and inputs, with defaults."""
    return {"outputs": _wpctl_section("Sinks"), "inputs": _wpctl_section("Sources")}


def set_audio_device(device: str, kind: Literal["output", "input"] = "output") -> str:
    """Set default output/input device by id or name part."""
    devs = _wpctl_section("Sinks" if kind == "output" else "Sources")
    d = device.strip().lower()
    hits = [x for x in devs if d == str(x["id"]) or d in x["name"].lower()]
    if len(hits) != 1:
        raise ToolError(f"{'No' if not hits else 'Several'} {kind}s match '{device}': "
                        f"{[x['name'] for x in (hits or devs)]}")
    run(["wpctl", "set-default", str(hits[0]["id"])])
    return f"Default {kind}: {hits[0]['name']}."


def set_mic_muted(muted: bool) -> str:
    """Mute/unmute the default mic."""
    run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "1" if muted else "0"])
    return f"Microphone {'muted' if muted else 'unmuted'}."


# ---------------- Bluetooth devices ----------------

def _bt(*args: str, timeout: float = 15) -> str:
    return subprocess.run(["bluetoothctl", *args], capture_output=True, text=True, timeout=timeout,
                          env=display_env()).stdout


def bluetooth_devices() -> list[dict]:
    """Paired Bluetooth devices and connection state."""
    devs = [m.groups() for line in _bt("devices", "Paired").splitlines()
            if (m := re.match(r"Device ([0-9A-F:]{17}) (.+)", line.strip()))]
    with ThreadPoolExecutor(max_workers=max(1, len(devs))) as pool:
        infos = list(pool.map(lambda d: _bt("info", d[0]), devs))
    return [{"name": name, "address": addr, "connected": "Connected: yes" in info}
            for (addr, name), info in zip(devs, infos, strict=True)]


def _bt_is_powered() -> bool:
    return "Powered: yes" in _bt("show", timeout=5)


def bluetooth_power(state: Literal["on", "off"]) -> str:
    """Turn the laptop's Bluetooth adapter on or off (bluetoothctl power on|off)."""
    state = str(state).strip().lower()  # type: ignore[assignment]
    state = {"true": "on", "yes": "on", "1": "on", "false": "off", "no": "off", "0": "off"}.get(state, state)
    if state not in ("on", "off"):
        raise ToolError(f"Use on or off, not '{state}'.")
    on = state == "on"
    if _bt_is_powered() == on:
        return f"Bluetooth already {state}."
    out = _bt("power", state)
    if on and not _bt_is_powered():
        # Soft-blocked by GNOME's Bluetooth toggle (rfkill): clear it the way GNOME does, then retry.
        from rose.tools.quick import _busbool
        try:
            _busbool("BluetoothAirplaneMode", False)
        except Exception:
            pass
        out = _bt("power", "on")
    if _bt_is_powered() != on:
        raise ToolError(f"Couldn't turn Bluetooth {state}. {out.strip()[-160:] or 'No Bluetooth adapter found?'}")
    return f"Bluetooth {state}."


def _on_off(state: str) -> str:
    state = str(state).strip().lower()
    state = {"true": "on", "yes": "on", "1": "on", "false": "off", "no": "off", "0": "off"}.get(state, state)
    if state not in ("on", "off"):
        raise ToolError(f"Use on or off, not '{state}'.")
    return state


def wifi_power(state: Literal["on", "off"], confirm: bool = False, undo_after: int = 120) -> str:
    """Turn the laptop's Wi-Fi radio on or off (nmcli radio wifi on|off). Off cuts ROSE's link: confirm=true,
    auto-undone after undo_after seconds."""
    from rose.tools import quick

    state = _on_off(state)
    if (_out(["nmcli", "radio", "wifi"]) == "enabled") == (state == "on"):
        return f"Wi-Fi already {state}."
    if state == "on":
        run(["nmcli", "radio", "wifi", "on"])
        return "Wi-Fi on."
    return quick._network_cut("wifi_off", ["nmcli", "radio", "wifi", "off"], ["nmcli", "radio", "wifi", "on"],
                              confirm, undo_after)


def caffeine_mode(state: Literal["on", "off"]) -> str:
    """Turn the GNOME Caffeine extension on or off (on = screen and laptop stay awake)."""
    from rose.tools import quick

    state = _on_off(state)
    if not quick.CAFFEINE_SCHEMAS.exists():
        raise ToolError("The Caffeine GNOME extension isn't installed.")
    if (quick._gset(quick.CAFFEINE, "user-enabled") == "true") == (state == "on"):
        return f"Caffeine already {state}."
    return quick.set_quick_setting("caffeine", state)


def bluetooth_connect(device: str, connect: bool = True) -> str:
    """Connect/disconnect a paired Bluetooth device (name part or address)."""
    devs = bluetooth_devices()
    d = device.strip().lower()
    hits = [x for x in devs if d == x["address"].lower() or d in x["name"].lower()]
    if len(hits) != 1:
        raise ToolError(f"{'No' if not hits else 'Several'} paired devices match '{device}': {[x['name'] for x in (hits or devs)]}")
    dev = hits[0]
    if connect:
        from rose.tools.quick import set_quick_setting
        set_quick_setting("bluetooth", "on")
        _bt("power", "on")
        out = _bt("connect", dev["address"], timeout=25)
        ok = "Connection successful" in out or any(x["connected"] for x in bluetooth_devices() if x["address"] == dev["address"])
        if not ok:
            raise ToolError(f"Couldn't connect {dev['name']}. Is it switched on and nearby? {out.strip()[-160:]}")
        return f"Connected {dev['name']}."
    _bt("disconnect", dev["address"])
    return f"Disconnected {dev['name']}."


# ---------------- Wi-Fi networks ----------------

def wifi_networks() -> dict:
    """Wi-Fi in range (strongest first) and saved networks."""
    visible = []
    for line in _out(["nmcli", "-t", "-f", "IN-USE,SIGNAL,SECURITY,SSID", "dev", "wifi", "list"]).splitlines():
        parts = line.split(":", 3)
        if len(parts) == 4 and parts[3]:
            visible.append({"ssid": parts[3].replace("\\:", ":"), "signal": int(parts[1] or 0),
                            "secured": parts[2] not in ("", "--"), "connected": parts[0] == "*"})
    saved = [l.split(":")[0] for l in _out(["nmcli", "-t", "-f", "NAME,TYPE", "con", "show"]).splitlines()
             if l.endswith(":802-11-wireless")]
    return {"in_range": sorted(visible, key=lambda x: -x["signal"])[:20], "saved": saved}


def wifi_connect(network: str, confirm: bool = False) -> str:
    """Switch to a saved Wi-Fi network. Needs confirm=true (drops ROSE's link; reverts after 90 s if offline)."""
    lines = _out(["nmcli", "-t", "-f", "NAME,UUID,TYPE,ACTIVE", "con", "show"]).splitlines()
    saved = [dict(zip(("name", "uuid", "type", "active"), line.rsplit(":", 3), strict=False)) for line in lines]
    saved = [s for s in saved if s.get("type") == "802-11-wireless"]
    hit = [s for s in saved if s["name"].lower() == network.strip().lower()] or \
          [s for s in saved if network.strip().lower() in s["name"].lower()]
    if len(hit) != 1:
        raise ToolError(f"{'No' if not hit else 'Several'} saved networks match '{network}': {[s['name'] for s in (hit or saved)]}. "
                        "ROSE only switches to networks already saved on this laptop.")
    target = hit[0]
    if target["active"] == "yes":
        return f"Already connected to {target['name']}."
    if not confirm:
        raise ToolError(f"Switching to {target['name']} drops the current connection (ROSE is unreachable for a "
                        "moment). Ask the user, then call again with confirm=true.")
    current = next((s for s in saved if s["active"] == "yes"), None)
    from rose.tools.quick import _schedule
    rose_bin = os.path.join(os.path.dirname(sys.executable), "rose")
    if current and os.path.exists(rose_bin):  # safety net: come back if the new network has no internet
        _schedule([rose_bin, "net-fallback", current["uuid"]], 90, "wifi-fallback")
    _schedule(["nmcli", "con", "up", "uuid", target["uuid"]], 3, "wifi-switch")
    return (f"Switching to {target['name']} in 3s. If it has no internet after 90s, the laptop goes back to "
            f"{current['name'] if current else 'the previous network'}.")


def net_fallback(uuid: str) -> int:
    """CLI helper (scheduled by wifi_connect): reconnect `uuid` if there's no full connectivity."""
    if not re.fullmatch(r"[0-9a-f-]{36}", uuid):
        return 1
    state = subprocess.run(["nmcli", "-t", "-f", "CONNECTIVITY", "g"], capture_output=True, text=True).stdout.strip()
    if state != "full":
        subprocess.run(["nmcli", "con", "up", "uuid", uuid])
    return 0


# ---------------- speech, files, processes ----------------

def speak(text: str) -> str:
    """Speak text aloud (TTS)."""
    text = text.strip()
    if not text or len(text) > 500:
        raise ToolError("Text must be 1-500 characters.")
    # No --wait: speech-dispatcher queues it and speaks in the background, so the tool returns at once instead of
    # blocking for the whole utterance (a long sentence held the caller for seconds).
    run(["spd-say", "--", text], timeout=15)
    return "Speaking."


def open_path(path: str) -> str:
    """Open an allowed file/folder in its default app."""
    from rose.tools.files import _resolve
    p = _resolve(path)
    if not p.exists():
        raise ToolError(f"{p} doesn't exist.")
    from rose.tools import projects
    if projects.in_projects(p) and shutil.which("code"):  # the user's code (~/0x) opens in VS Code
        if p.is_dir():
            projects.open_in_code(p)
        else:  # the file's project as the workspace, the file in a tab
            root = next((d for d in p.parents if projects.in_projects(d) and projects._is_project(d)), p.parent)
            projects.open_in_code(root, p)
        return f"Opened {p} in VS Code."
    if p.is_file() and (p.suffix.lower() in RUNNABLE_EXT or os.access(p, os.X_OK)):
        raise ToolError(f"{p.name} is a program or launcher; ROSE won't run it with open_path. Open it yourself "
                        "if you trust it.")
    launch_detached(["xdg-open", str(p)], name="open")
    return f"Opened {p}."


# Files xdg-open could execute (launchers, scripts, binaries): open_path refuses them.
RUNNABLE_EXT = {".desktop", ".sh", ".bash", ".zsh", ".run", ".appimage", ".bin", ".exe", ".msi", ".jar", ".py",
                ".pl", ".rb", ".deb", ".rpm", ".flatpakref", ".command", ".bat", ".cmd", ".ps1"}


PROTECTED = {"rose", "ngrok", "cloudflared", "systemd", "gnome-shell", "Xorg", "Xwayland", "pipewire",
             "wireplumber", "NetworkManager", "dbus-daemon", "gnome-session-binary", "claude"}


def stop_process(target: str, confirm: bool = False) -> str:
    """SIGTERM one of your processes by pid or name. Needs confirm=true; system/ROSE/Claude protected."""
    import psutil

    me = psutil.Process().username()
    t = target.strip()
    procs = [psutil.Process(int(t))] if t.isdigit() else \
        [p for p in psutil.process_iter(["name", "username"]) if p.info["name"] and t.lower() == p.info["name"].lower()]
    procs = [p for p in procs if p.is_running()]
    if not procs:
        raise ToolError(f"No running process '{target}'. Use system_status to see the top processes.")
    for p in procs:
        name = p.name()
        if p.username() != me or p.pid in (os.getpid(), os.getppid()) or name in PROTECTED \
                or any("rose" in part for part in p.cmdline()[:3]):
            raise ToolError(f"Refusing to stop {name} (pid {p.pid}): it's protected or not your process.")
    if not confirm:
        mem = sum(p.memory_info().rss for p in procs) / 1024**2
        raise ToolError(f"This would stop {len(procs)} process(es) named {procs[0].name()} ({mem:.0f} MB). "
                        "Unsaved work in it may be lost. Ask the user, then call again with confirm=true.")
    for p in procs:
        p.send_signal(signal.SIGTERM)
    return f"Asked {len(procs)} {procs[0].name()} process(es) to quit."


# ---------------- user-defined command presets ----------------

def _docker_stop_all() -> dict:
    """Stop every running container (one call instead of ps + a stop per container)."""
    if not shutil.which("docker"):
        raise ToolError("Docker isn't installed.")
    try:
        ids = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=20).stdout.split()
        if not ids:
            return {"exit_code": 0, "output": "No running containers."}
        p = subprocess.run(["docker", "stop", *ids], capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise ToolError("docker stop took too long and was stopped.") from None
    out = (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip()
    return {"exit_code": p.returncode, "output": f"Stopped {len(ids)} container(s).\n{out}"[-MAX_OUTPUT:]}


# Built-in presets for fixed jobs, so they take one run_command call instead of several tool calls. A user
# preset with the same name ([commands] in config.toml) wins.
BUILTIN_PRESETS: dict[str, list[str] | tuple[str, object]] = {
    "docker-ps": ["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
    "docker-stop-all": ("stop every running container", _docker_stop_all),
    "docker-desktop-stop": ["systemctl", "--user", "stop", "docker-desktop"],
    "docker-desktop-start": ["systemctl", "--user", "start", "docker-desktop"],
}


def _presets() -> dict[str, list[str]]:
    cmds = load_config().get("commands", {}) or {}
    return {k: v for k, v in cmds.items() if isinstance(v, list) and v and all(isinstance(a, str) for a in v)}


def list_commands() -> dict:
    """Command presets: yours ([commands] in config.toml) and built-ins (marked)."""
    user = {name: " ".join(argv) for name, argv in _presets().items()}
    builtin = {name: (v[0] if isinstance(v, tuple) else " ".join(v)) + " (built-in)"
               for name, v in BUILTIN_PRESETS.items() if name not in user}
    return {**user, **builtin}


def run_command(name: str) -> dict:
    """Run a preset by name (fixed command, no arguments; list_commands shows them)."""
    presets = _presets()
    if name not in presets and name in BUILTIN_PRESETS:
        b = BUILTIN_PRESETS[name]
        if isinstance(b, tuple):
            return b[1]()
        presets = {name: list(b)}
    if name not in presets:
        raise ToolError(f"No preset '{name}'. Available: {list(presets) + [n for n in BUILTIN_PRESETS if n not in presets]}")
    argv = [os.path.expanduser(a) for a in presets[name]]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=display_env(),
                           cwd=Path.home(), stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise ToolError(f"'{argv[0]}' isn't installed or not on PATH.") from None
    except subprocess.TimeoutExpired:
        raise ToolError("The command took longer than 60s and was stopped.") from None
    out = (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip()
    return {"exit_code": p.returncode, "output": out[-MAX_OUTPUT:] if len(out) > MAX_OUTPUT else out}
