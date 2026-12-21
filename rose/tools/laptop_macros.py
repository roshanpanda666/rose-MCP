"""Laptop macros: whole laptop tasks in ONE tool call (the laptop twin of phone_macros).

Each macro runs locally with keyboard/xdotool/wmctrl/D-Bus/CLI calls through ROSE's existing tools, never
pixel guesses, so a remote assistant spends one round trip instead of one per step.

laptop_macro(macro, ...) runs one; laptop_macro_list() lists them with their arguments.

Safety: anything that sends, deletes, closes unsaved work, cuts the network, stops processes, runs code,
records, or suspends the laptop needs confirm=true (Rose passes it only when the user clearly asked).
Underlying tools keep their own checks too (close_window refuses unsaved work without confirm, etc.).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote, quote_plus

from rose.common import ToolError
from rose.config import ROSE_HOME
from rose.tools.phone_macros import Macro, list_macros

MACROS: dict[str, Macro] = {}
SPEAKER = "Stone 190"  # Roshan's Bluetooth speaker
REC_PID = ROSE_HOME / "run" / "screen_record.json"
REC_DIR = Path.home() / "Videos" / "rose"
YT_ID = re.compile(r'"videoId":"([\w-]{11})"')
YT_TITLED = re.compile(r'"videoRenderer":\{"videoId":"([\w-]{11})".{0,4000}?"title":\{"runs":\[\{"text":"((?:[^"\\]|\\.)*)"',
                       re.DOTALL)


def macro(group: str, args: str, about: str, confirm: str = ""):
    def deco(fn):
        MACROS[fn.__name__.removeprefix("m_")] = Macro(fn, args, about, group, confirm)
        return fn
    return deco


def _need(v: str, what: str) -> str:
    v = (v or "").strip()
    if not v:
        raise ToolError(f"This macro needs {what}.")
    return v


def _onoff(v: str) -> str:
    s = (v or "on").strip().lower()
    if s in ("on", "true", "1", "yes", "enable"):
        return "on"
    if s in ("off", "false", "0", "no", "disable"):
        return "off"
    raise ToolError("value must be on or off.")


def _youtube_results_html(query: str) -> str:
    req = urllib.request.Request(f"https://www.youtube.com/results?search_query={quote_plus(query)}",
                                 headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)",
                                          "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(1_500_000).decode(errors="replace")


def first_youtube_video(query: str) -> str:
    """Video id of the first YouTube search result (one HTTP GET from the laptop; no clicking)."""
    m = YT_ID.search(_youtube_results_html(query))
    if not m:
        raise ToolError(f"YouTube found no video for '{query}'.")
    return m.group(1)


def first_youtube_result(query: str) -> tuple[str, str]:
    """(video id, title) of the first real video in the YouTube results (one HTTP GET; ads and shorts use
    other renderers, so they're skipped). The title is '' when the page didn't carry one."""
    html = _youtube_results_html(query)
    m = YT_TITLED.search(html)
    if m:
        try:
            title = json.loads(f'"{m.group(2)}"')
        except ValueError:
            title = m.group(2)
        return m.group(1), " ".join(title.split())
    m = YT_ID.search(html)
    if not m:
        raise ToolError(f"YouTube found no video for '{query}'.")
    return m.group(1), ""


def _contact_number(who: str) -> tuple[str, str]:
    from rose.tools import phone_actions, phone_macros
    return phone_actions._whatsapp_recipient(phone_macros._who(who), "whatsapp_web")


# ---------------- apps & windows ----------------

@macro("windows", "target (app)", "open an app")
def m_open_app(target="", **_):
    from rose.tools import apps
    return apps.open_app(_need(target, "an app (target)"))


@macro("windows", "target (project name; 'recent')", "open a ~/0x project in VS Code")
def m_open_project(target="", **_):
    from rose.tools import projects
    return projects.open_project(_need(target, "a project (target)"))


@macro("windows", "target (file path), project?", "open a file in VS Code")
def m_open_file(target="", project="", **_):
    from rose.tools import projects
    if project.strip():
        return projects.open_project(project, file=_need(target, "a file (target)"))
    from rose.tools import files
    p = files._resolve(_need(target, "a file (target)"))
    if not p.exists():
        raise ToolError(f"No such file: {p}")
    subprocess.Popen(["code", "-g", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return f"Opened {p} in VS Code."


@macro("windows", "target (window title part)", "focus a window")
def m_focus(target="", **_):
    from rose.tools import apps
    return apps.focus_window(_need(target, "a window (target)"))


def _layout(layout: str):
    def run(target="", value="", **_):
        from rose.tools import apps
        mon = int(value) if value.strip().isdigit() else None
        return apps.arrange_window(_need(target, "a window (target)"), layout, monitor=mon)
    return run


for _lay, _about in (("maximize", "maximize a window"), ("minimize", "minimize a window"),
                     ("left", "snap a window to the left half"), ("right", "snap a window to the right half"),
                     ("center", "center a window")):
    MACROS[f"window_{_lay}"] = Macro(_layout(_lay), "target (window), value (monitor 0/1, optional)", _about,
                                     "windows")


@macro("windows", "target (window), value (monitor 0 or 1)", "move a window to a monitor, maximized")
def m_to_monitor(target="", value="", **_):
    from rose.tools import apps
    if not value.strip().isdigit():
        raise ToolError("value must be the monitor number (0 or 1).")
    return apps.move_window(_need(target, "a window (target)"), monitor=int(value), maximize=True)


@macro("windows", "target (left window), text (right window), value (monitor)", "tile two windows side by side")
def m_tile(target="", text="", value="", **_):
    from rose.tools import apps
    return apps.tile_windows(_need(target, "the left window (target)"), _need(text, "the right window (text)"),
                             monitor=int(value) if value.strip().isdigit() else None)


@macro("windows", "target (window)", "close a window (refuses unsaved work unless confirm=true)")
def m_close_window(target="", confirm=False, **_):
    from rose.tools import apps
    return apps.close_window(_need(target, "a window (target)"), confirm=confirm)


@macro("windows", "", "list open windows")
def m_windows(**_):
    from rose.tools import apps
    return apps.list_windows()


# ---------------- web ----------------

@macro("web", "query (url)", "open a link in Brave")
def m_open_url(query="", **_):
    from rose.tools import apps
    return apps.open_url(_need(query, "a url (query)"))


@macro("web", "query", "Google search in Brave")
def m_search(query="", **_):
    from rose.tools import apps
    return apps.open_url(f"https://www.google.com/search?q={quote_plus(_need(query, 'query'))}")


@macro("web", "query", "play the first YouTube result in Brave")
def m_youtube_play(query="", **_):
    from rose.tools import apps
    vid = first_youtube_video(_need(query, "query"))
    apps.open_url(f"https://www.youtube.com/watch?v={vid}")
    return f"Playing YouTube video {vid} for '{query}' in the browser."


@macro("web", "query", "play on YouTube Music in Brave (first match)")
def m_youtube_music_play(query="", **_):
    from rose.tools import apps
    vid = first_youtube_video(_need(query, "query"))
    apps.open_url(f"https://music.youtube.com/watch?v={vid}")
    return f"Playing '{query}' on YouTube Music in the browser."


@macro("web", "target (who)", "open a WhatsApp Web chat (sends nothing)")
def m_whatsapp_web_open_chat(target="", **_):
    from rose.tools import apps
    name, number = _contact_number(_need(target, "who (target)"))
    apps.open_url(f"https://web.whatsapp.com/send?phone={number.lstrip('+')}")
    return f"Opened the WhatsApp Web chat with {name} ({number})."


@macro("web", "target (who), text, value=voice|text (default voice)",
       "WhatsApp message: voice note in Rose's voice (sent from the phone) or text via WhatsApp Web",
       "sends a WhatsApp message")
def m_whatsapp_send(target="", text="", value="", **_):
    from rose.tools import apps, input as inp, phone_actions
    who, msg = _need(target, "who (target)"), _need(text, "text (the user's words)")
    if (value or "voice").strip().lower() != "text":
        return phone_actions.phone_voice_note(_contact_number(who)[0], msg, confirm=True)
    name, number = _contact_number(who)
    apps.open_url(f"https://web.whatsapp.com/send?phone={number.lstrip('+')}&text={quote(msg, safe='')}")
    end = time.monotonic() + 25
    while time.monotonic() < end:
        win = apps.active_window() or {}
        if "whatsapp" in str(win.get("title", "")).lower():
            break
        time.sleep(0.8)
    else:
        raise ToolError("WhatsApp Web didn't come to the front. Nothing was sent.")
    time.sleep(6)  # the chat loads and fills the box with the text
    inp.press_keys("Return", confirm=True, window="WhatsApp")
    return f"Pressed Send in WhatsApp Web to {name} ({number}): \"{msg[:120]}\". Check the chat if unsure."


@macro("web", "", "Claude usage limits (reads the Claude desktop app)")
def m_claude_usage(**_):
    from rose.tools import claude_app
    return claude_app.claude_usage()


@macro("web", "", "open the Claude usage page in the browser")
def m_claude_usage_page(**_):
    from rose.tools import apps
    return apps.open_url("https://claude.ai/settings/usage")


@macro("web", "", "open Gmail in the browser")
def m_gmail(**_):
    from rose.tools import apps
    return apps.open_url("https://mail.google.com/")


@macro("web", "", "open Google Calendar in the browser")
def m_calendar(**_):
    from rose.tools import apps
    return apps.open_url("https://calendar.google.com/")


# ---------------- media & audio ----------------

def _media(action: str):
    def run(**_):
        from rose.tools import device
        return device.media_control(action)
    return run


for _act in ("play_pause", "play", "pause", "next", "previous"):
    MACROS[_act] = Macro(_media(_act), "", f"media {_act.replace('_', '/')}", "media")


@macro("media", "", "what's playing")
def m_now_playing(**_):
    from rose.tools import device
    return device.media_control("status")


def _qs(setting: str, about: str, args: str = "value", confirm_off: bool = False):
    def run(value="", confirm=False, **_):
        from rose.tools import quick
        v = value.strip() or "on"
        return quick.set_quick_setting(setting, v, confirm=confirm)
    return Macro(run, args, about, "media" if setting in ("volume", "mute") else "device")


MACROS["volume"] = _qs("volume", "set the volume (0-100)", "value (0-100)")
MACROS["mute"] = _qs("mute", "mute on/off")
MACROS["brightness"] = _qs("brightness", "screen brightness (0-100)", "value (0-100)")
MACROS["dnd"] = _qs("do_not_disturb", "Do Not Disturb on/off")
MACROS["night_light"] = _qs("night_light", "night light on/off")
MACROS["dark_mode"] = _qs("dark_style", "dark style on/off")
MACROS["caffeine"] = _qs("caffeine", "keep the laptop awake on/off")


@macro("device", "value (on/off)", "Wi-Fi on/off (off cuts the network: confirm=true)")
def m_wifi(value="", confirm=False, **_):
    from rose.tools import device
    return device.wifi_power(_onoff(value), confirm=confirm)


@macro("device", "value (on/off)", "Bluetooth on/off")
def m_bluetooth(value="", **_):
    from rose.tools import device
    return device.bluetooth_power(_onoff(value))


@macro("media", "value (on/off; default on)", f"connect (or disconnect) the {SPEAKER} speaker and play through it")
def m_speaker(value="", **_):
    from rose.tools import device
    on = _onoff(value) == "on"
    if on:
        device.bluetooth_power("on")
    out = device.bluetooth_connect(SPEAKER, connect=on)
    if on:
        time.sleep(2.0)
        try:
            out += " " + device.set_audio_device(SPEAKER, "output")
        except ToolError as e:
            out += f" (couldn't switch the output yet: {e})"
    return out


@macro("media", "target (device name part)", "switch audio output (speaker, headphones, HDMI...)")
def m_audio_output(target="", **_):
    from rose.tools import device
    return device.set_audio_device(_need(target, "a device (target)"), "output")


@macro("media", "", "list audio devices")
def m_audio_devices(**_):
    from rose.tools import device
    return device.audio_devices()


# ---------------- screen ----------------

@macro("screen", "", "screenshot (saved; path returned)")
def m_screenshot(**_):
    from rose.tools import screenshot
    return screenshot.take_screenshot()


@macro("screen", "", "lock the screen")
def m_lock(**_):
    from rose.tools import quick
    return quick.lock_screen()


@macro("screen", "", "suspend the laptop", "suspends the laptop")
def m_suspend(**_):
    from rose.tools import power
    return power.power_control("sleep", confirm=True)


def _rec_state() -> dict:
    try:
        st = json.loads(REC_PID.read_text())
        os.kill(int(st["pid"]), 0)
        return st
    except (OSError, ValueError, KeyError):
        return {}


@macro("screen", "value (max minutes, default 30)", "record the screen (ffmpeg, X11)", "records the screen")
def m_screen_record(value="", **_):
    if _rec_state():
        return "The screen is already being recorded (screen_record_stop ends it)."
    if not shutil.which("ffmpeg"):
        raise ToolError("ffmpeg is not installed.")
    mins = max(1, min(int(value) if value.strip().isdigit() else 30, 180))
    REC_DIR.mkdir(parents=True, exist_ok=True)
    REC_PID.parent.mkdir(parents=True, exist_ok=True)
    out = REC_DIR / f"screen-{time.strftime('%Y%m%d-%H%M%S')}.mp4"
    size = subprocess.run(["xdpyinfo"], capture_output=True, text=True, env={**os.environ, "DISPLAY": ":0"}).stdout
    m = re.search(r"dimensions:\s+(\d+x\d+)", size)
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "x11grab", "-framerate", "24",
                          *(["-video_size", m.group(1)] if m else []), "-i", os.environ.get("DISPLAY", ":0"),
                          "-t", str(mins * 60), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                          str(out)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    REC_PID.write_text(json.dumps({"pid": p.pid, "file": str(out)}))
    return f"Recording the screen (up to {mins} min) to {out}. screen_record_stop ends it."


@macro("screen", "", "stop the screen recording")
def m_screen_record_stop(**_):
    st = _rec_state()
    if not st:
        return "No screen recording is running."
    os.kill(int(st["pid"]), signal.SIGINT)  # ffmpeg finishes the file on SIGINT
    for _ in range(20):
        time.sleep(0.25)
        if not _rec_state():
            break
    REC_PID.unlink(missing_ok=True)
    return f"Screen recording saved: {st['file']}."


# ---------------- clipboard / time ----------------

@macro("clipboard", "", "read the clipboard")
def m_clipboard(**_):
    from rose.tools import clipboard
    return clipboard.clipboard_read()


@macro("clipboard", "text", "copy text to the clipboard")
def m_copy(text="", **_):
    from rose.tools import clipboard
    return clipboard.clipboard_write(_need(text, "text"))


@macro("time", "value (minutes), text (label)", "timer: notification + chime when it ends")
def m_timer(value="", text="", **_):
    from rose.tools import notify
    try:
        mins = float(_need(value, "minutes (value)"))
    except ValueError:
        raise ToolError("value must be minutes.") from None
    return notify.set_timer(minutes=mins, label=text)


@macro("time", "value (time, e.g. 18:30), text (label)", "alarm at a clock time (notification + chime)")
def m_alarm(value="", text="", **_):
    import datetime as dt

    from rose.tools import notify, phone_control
    h, mi = phone_control._parse_time(_need(value, "a time (value)"))
    now = dt.datetime.now()
    when = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if when <= now:
        when += dt.timedelta(days=1)
    secs = int((when - now).total_seconds())
    return notify.set_timer(seconds=secs, label=text or f"Alarm {h:02d}:{mi:02d}")


# ---------------- status / processes ----------------

@macro("status", "", "battery, CPU, RAM, disk, top processes")
def m_status(**_):
    from rose.tools import system
    return system.system_status()


@macro("status", "target (process name or pid)", "stop a process (SIGTERM)", "stops a process")
def m_kill(target="", **_):
    from rose.tools import device
    return device.stop_process(_need(target, "a process (target)"), confirm=True)


@macro("status", "", "ROSE's own health: watcher, phone link, approvals mode")
def m_rose_status(**_):
    from rose import watch
    from rose.tools import phone
    return {"watch": watch.watch_status(), "phone_link": phone.link_status()}


@macro("status", "", "restart the ROSE service (drops live connections for a few seconds)",
       "restarts ROSE")
def m_rose_restart(**_):
    subprocess.Popen(["bash", "-c", "sleep 2; systemctl --user restart rose.service"],
                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return "ROSE restarts in 2 s; reconnect after ~10 s."


# ---------------- dev ----------------

@macro("dev", "project", "git status of a project")
def m_git_status(project="", **_):
    from rose.tools import dev
    return dev.git_status(project)


@macro("dev", "project", "git pull --ff-only (never merges or rewrites)")
def m_git_pull(project="", **_):
    from rose.tools import dev
    repo = dev._repo(project)
    p = dev._git(repo, "pull", "--ff-only", timeout=60, check=False)
    out = (p.stdout + p.stderr).strip()
    if p.returncode:
        raise ToolError(f"git pull failed in {repo.name}: {out[-400:]}")
    return f"{repo.name}: {out[-400:] or 'up to date'}"


@macro("dev", "project", "what a commit would contain + a suggested message (commits nothing)")
def m_commit_preview(project="", **_):
    from rose.tools import dev
    staged = dev.git_diff_summary(project, staged=True)
    unstaged = dev.git_diff_summary(project, staged=False)
    files = [f.get("path", f) if isinstance(f, dict) else f
             for f in (staged.get("files") or unstaged.get("files") or [])]
    names = sorted({Path(str(f)).stem for f in files})[:4]
    suggestion = (f"chore: update {', '.join(names)}" if names else "")
    return {"staged": staged, "unstaged": unstaged, "suggested_message": suggestion,
            "note": "Show the user, then git_commit(confirm=true) only on an explicit yes. Never push."}


@macro("dev", "project", "run the project's tests (in a terminal)", "runs the project's tests")
def m_run_tests(project="", **_):
    from rose.tools import dev
    tasks = dev.project_tasks(project).get("tasks", {})
    task = next((t for t in ("test", "tests", "pytest", "check") if t in tasks), None)
    if not task:
        raise ToolError(f"No test task found. Tasks: {', '.join(tasks) or 'none'}.")
    return dev.project_run(project, task, confirm=True)


@macro("dev", "text (task, the user's words), project", "hand a task to Claude Code in VS Code",
       "sends a task to Claude Code")
def m_hand_to_claude(text="", project="", **_):
    from rose.tools import handoff
    return handoff.hand_to_claude(_need(text, "the task (text)"), project=project, confirm=True)


@macro("dev", "text (the user's words), project (default: VS Code window in front)",
       "ask Claude Code a NEW prompt (new session tab in VS Code; Enter pressed and confirmed)",
       "sends a prompt to Claude Code")
def m_claude_ask(text="", project="", **_):
    from rose.tools import handoff
    return handoff.hand_to_claude(_need(text, "the prompt (text)"), project=project, confirm=True)


@macro("dev", "text (the user's words), project (default: VS Code window in front)",
       "follow-up prompt in the CURRENT Claude Code session (newest session there; Enter pressed and confirmed)",
       "sends a follow-up to Claude Code")
def m_claude_followup(text="", project="", **_):
    from rose.tools import handoff
    return handoff.hand_to_claude(_need(text, "the prompt (text)"), project=project, confirm=True,
                                  continue_session=True)


@macro("dev", "project", "explain the latest error in a project's run logs")
def m_explain_error(project="", **_):
    from rose.tools import dev
    return dev.explain_error(project)


@macro("dev", "", "today's standup (yesterday/today/blockers)")
def m_standup(**_):
    from rose import activity
    return activity.standup()


@macro("dev", "", "today at a glance (calendar, mail, tasks)")
def m_today(**_):
    from rose import agenda
    return agenda.today_overview()


# ---------------- files ----------------

@macro("files", "query (name part), target (folder; default ~/0x)", "find files by name")
def m_find_file(query="", target="", **_):
    from rose.tools import files
    q = _need(query, "a name (query)")
    root = target.strip() or str(Path.home() / "0x")
    return files.search_files(root, name_pattern=f"*{q}*" if "*" not in q else q, max_results=20)


@macro("files", "query (name part), target (folder; default ~/0x)", "find a file and open it in VS Code")
def m_find_and_open(query="", target="", **_):
    from rose.tools import files
    q = _need(query, "a name (query)")
    root = target.strip() or str(Path.home() / "0x")
    found = [line.strip() for line in str(files.search_files(root, name_pattern=f"*{q}*", max_results=10))
             .splitlines() if line.strip().startswith("/")]
    if not found:
        raise ToolError(f"No file matching '{q}' under {root}.")
    if len(found) > 1:
        raise ToolError("Several files match: " + "; ".join(found[:8]) + ". Say which one.")
    return m_open_file(target=found[0])


@macro("files", "", "what a Downloads cleanup would move (moves nothing)")
def m_downloads_preview(**_):
    from rose.tools import organize
    return organize.sort_downloads(dry_run=True)


@macro("files", "", "sort Downloads into folders", "moves files in Downloads")
def m_downloads_sort(**_):
    from rose.tools import organize
    return organize.sort_downloads(dry_run=False)


# ---------------- routines ----------------

def _routine(name: str):
    def run(**_):
        from rose.tools import routines
        return routines.run_routine(name)
    return run


for _r, _about in (("work", "work mode: last project + terminal, work music, DND, dark, performance"),
                   ("night", "night mode: night light, dim, quiet, DND, music paused"),
                   ("break", "break: music paused, DND off, stretch reminder")):
    MACROS[f"{_r}_mode"] = Macro(_routine(_r), "", _about, "routines")


# ---------------- tools ----------------

def laptop_macro_list(query: str = "") -> dict:
    """Laptop macro names by group (compact). query: full details (args, confirm) of matching macros only."""
    return list_macros(MACROS, query)


def laptop_macro(macro: str, target: str = "", text: str = "", query: str = "", value: str = "",
                 project: str = "", confirm: bool = False) -> object:
    """Whole laptop task in ONE call: claude_ask/claude_followup(text,project), open_project(target), open_folder,
    youtube_play(query), volume(value), git_status(project), work_mode... Guess names; don't list. Sends/kills/power
    need confirm=true."""
    name = macro.strip().lower().replace("-", "_").replace(" ", "_")
    if name in ("list", "help", ""):
        return laptop_macro_list(query)
    m = MACROS.get(name)
    if not m:
        import difflib
        close = difflib.get_close_matches(name, list(MACROS), n=4, cutoff=0.5)
        raise ToolError(f"No laptop macro '{macro}'." + (f" Did you mean: {', '.join(close)}?" if close else "")
                        + " macro='list' shows them all.")
    if m.confirm and not confirm:
        bits = ", ".join(f"{k}={v!r}" for k, v in (("target", target), ("text", text[:80]), ("query", query),
                                                    ("value", value), ("project", project)) if v)
        raise ToolError(f"{name} {m.confirm}" + (f" [{bits}]" if bits else "")
                        + ". If the user asked for it, call again with confirm=true.")
    return m.fn(target=target, text=text, query=query, value=value, project=project, confirm=confirm)


# second batch of macros registers itself into MACROS
from rose.tools import laptop_macros_extra  # noqa: E402,F401
