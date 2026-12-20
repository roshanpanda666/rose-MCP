"""More laptop macros (second batch): files and folders through Ghostty / Thunar / VS Code, Obsidian vaults,
dev and GitHub helpers, network checks, power, sites, quick lookups and ROSE itself. Registered into
laptop_macros.MACROS on import; same safety rules (confirm=true on deletes, kills, power and network cuts).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

from rose.common import ToolError
from rose.tools import phone_macros_extra as PX
from rose.tools.laptop_macros import MACROS, Macro, _need, _onoff, macro

HOME = Path.home()
OBSIDIAN_JSON = HOME / ".config" / "obsidian" / "obsidian.json"
MAIN_VAULT = HOME / "dx" / "D" / "my stuff" / "Obsidian Vault"


def _spawn(cmd: list[str], cwd: str | None = None) -> None:
    subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def _path(target: str, want: str = "any") -> Path:
    """A real path from what the user said: a path (~ ok), a ~/0x project name, or a folder under home
    (Downloads, Documents...). want: any | dir | file."""
    t = _need(target, "a file or folder (target)").strip().strip("'\"")
    p = Path(os.path.expanduser(t))
    if not p.is_absolute():
        p = HOME / t
    if p.exists():
        if want == "dir" and not p.is_dir():
            raise ToolError(f"{p} is a file, not a folder.")
        if want == "file" and p.is_dir():
            raise ToolError(f"{p} is a folder, not a file.")
        return p.resolve()
    if want != "file":
        from rose.tools import projects
        hits = projects._match(t)
        if len(hits) == 1 or (hits and hits[0].get("score", 0) >= 0.9):
            return Path(hits[0]["path"])
        if len(hits) > 1:
            raise ToolError("Several projects match: " + "; ".join(h["name"] for h in hits[:6]) + ". Say which.")
        for d in HOME.iterdir():  # 'downloads' -> ~/Downloads
            if d.is_dir() and d.name.lower() == t.lower():
                return d
    raise ToolError(f"No such file or folder: {p}")


# ---------------- files & folders: Ghostty / Thunar / VS Code ----------------

@macro("files", "target (folder: path, project or Downloads...)", "open a folder in Thunar (thunar <path> &)")
def m_open_folder(target="", **_):
    p = _path(target, "dir")
    _spawn(["thunar", str(p)])
    return f"Opened {p} in Thunar."


@macro("files", "target (file path)", "edit a file in VS Code (code <file>)")
def m_edit_file(target="", **_):
    p = _path(target, "file")
    _spawn(["code", str(p)])
    return f"Opened {p} in VS Code."


@macro("files", "target (folder; default home)", "open a Ghostty terminal in a folder")
def m_terminal(target="", **_):
    p = _path(target, "dir") if target.strip() else HOME
    _spawn(["ghostty", f"--working-directory={p}"], cwd=str(p))
    return f"Ghostty terminal open in {p}."


@macro("files", "target (file or folder)",
       "open through Ghostty: a terminal there that runs `thunar <path> &` (folder) or `code <file>` (file)")
def m_ghostty_open(target="", **_):
    p = _path(target)
    folder = p if p.is_dir() else p.parent
    run = f"thunar {shlex.quote(str(p))} &" if p.is_dir() else f"code {shlex.quote(str(p))};"
    _spawn(["ghostty", f"--working-directory={folder}", "-e", "bash", "-c", f"{run} exec bash"], cwd=str(folder))
    return f"Ghostty opened in {folder} and ran: {run.rstrip(';')}"


@macro("files", "target (file or folder)", "open with the default app (xdg-open)")
def m_open(target="", **_):
    p = _path(target)
    _spawn(["xdg-open", str(p)])
    return f"Opened {p}."


@macro("files", "target (folder; default ~/0x)", "open a folder as a VS Code workspace (code <folder>)")
def m_code_folder(target="", **_):
    p = _path(target, "dir") if target.strip() else HOME / "0x"
    _spawn(["code", str(p)])
    return f"Opened {p} in VS Code."


@macro("files", "", "open Downloads in Thunar")
def m_downloads(**_):
    return m_open_folder(target=str(HOME / "Downloads"))


@macro("files", "", "open the newest file in Downloads")
def m_latest_download(**_):
    files = [f for f in (HOME / "Downloads").iterdir() if f.is_file() and not f.name.endswith((".part", ".crdownload"))]
    if not files:
        raise ToolError("Downloads is empty.")
    f = max(files, key=lambda f: f.stat().st_mtime)
    _spawn(["xdg-open", str(f)])
    return f"Opened {f.name} from Downloads."


@macro("files", "target (folder; default home)", "biggest folders/files inside a folder")
def m_disk_usage(target="", **_):
    p = _path(target, "dir") if target.strip() else HOME
    try:
        out = subprocess.run(["du", "-xh", "--max-depth=1", str(p)], capture_output=True, text=True,
                             timeout=25).stdout
    except subprocess.TimeoutExpired:
        raise ToolError("du took too long; pick a smaller folder.") from None
    rows = [r for r in (line.split("\t", 1) for line in out.splitlines() if "\t" in line) if r[1] != str(p)]
    units = {"K": 1, "M": 1e3, "G": 1e6, "T": 1e9}
    size = lambda s: float(s[:-1]) * units.get(s[-1], 0.001) if s[-1] in units else float(s) / 1e3  # noqa: E731
    rows.sort(key=lambda r: size(r[0]), reverse=True)
    return [f"{s}  {Path(n).name or n}" for s, n in rows[:12]]


@macro("files", "target (file or folder)", "zip a file/folder next to itself")
def m_zip(target="", **_):
    from rose.tools import files
    p = _path(target)
    return files.zip_files([str(p)], str(p.parent / f"{p.name}.zip"))


@macro("files", "target (.zip)", "unzip next to itself (never overwrites)")
def m_unzip(target="", **_):
    from rose.tools import files
    return files.unzip_file(str(_path(target, "file")))


@macro("files", "target (file or folder)", "move to the trash", "moves it to the trash")
def m_trash(target="", **_):
    from rose.tools import files
    return files.trash_file(str(_path(target)), confirm=True)


@macro("files", "", "empty the trash", "permanently deletes everything in the trash")
def m_empty_trash(**_):
    subprocess.run(["gio", "trash", "--empty"], capture_output=True, timeout=60)
    return "Trash emptied."


@macro("files", "target (file)", "copy a file's full path to the clipboard")
def m_copy_path(target="", **_):
    from rose.tools import clipboard
    p = _path(target)
    clipboard.clipboard_write(str(p))
    return f"Copied: {p}"


# ---------------- Obsidian ----------------

def _vaults() -> dict:
    try:
        return json.loads(OBSIDIAN_JSON.read_text()).get("vaults", {})
    except (OSError, ValueError):
        return {}


def _obsidian_running() -> bool:
    return subprocess.run(["pgrep", "-fi", "obsidian"], capture_output=True).returncode == 0


@macro("obsidian", "target (folder: path or project)", "open a folder as an Obsidian vault (registers it if new)")
def m_obsidian_vault(target="", **_):
    p = _path(target, "dir")
    known = any(Path(v.get("path", "")) == p for v in _vaults().values())
    if not known:
        if _obsidian_running():
            raise ToolError(f"{p} isn't an Obsidian vault yet and Obsidian is running (it would overwrite the vault "
                            "list). Close Obsidian and ask again, or use Obsidian's 'Open folder as vault'.")
        data = json.loads(OBSIDIAN_JSON.read_text()) if OBSIDIAN_JSON.exists() else {}
        shutil.copy2(OBSIDIAN_JSON, OBSIDIAN_JSON.with_suffix(".json.rose-bak")) if OBSIDIAN_JSON.exists() else None
        data.setdefault("vaults", {})[secrets.token_hex(8)] = {"path": str(p), "ts": int(time.time() * 1000)}
        OBSIDIAN_JSON.parent.mkdir(parents=True, exist_ok=True)
        OBSIDIAN_JSON.write_text(json.dumps(data))
    from urllib.parse import quote
    _spawn(["xdg-open", f"obsidian://open?path={quote(str(p))}"])
    return f"Opened {p} as an Obsidian vault" + ("" if known else " (newly registered)") + "."


@macro("obsidian", "", "open the main Obsidian vault")
def m_obsidian(**_):
    return m_obsidian_vault(target=str(MAIN_VAULT))


@macro("obsidian", "text", "append a timestamped line to Inbox.md in the main vault")
def m_obsidian_capture(text="", **_):
    t = _need(text, "text")
    inbox = MAIN_VAULT / "Inbox.md"
    with inbox.open("a") as f:
        f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} {t}\n")
    return f"Added to {inbox.name}: {t[:100]}"


@macro("obsidian", "text", "append to today's daily note (Daily/YYYY-MM-DD.md) in the main vault")
def m_daily_note(text="", **_):
    t = _need(text, "text")
    d = MAIN_VAULT / "Daily"
    d.mkdir(exist_ok=True)
    note = d / f"{time.strftime('%Y-%m-%d')}.md"
    with note.open("a") as f:
        f.write(f"- {time.strftime('%H:%M')} {t}\n")
    return f"Added to {note.relative_to(MAIN_VAULT)}: {t[:100]}"


# ---------------- dev & GitHub ----------------

def _dev():
    from rose.tools import dev
    return dev


@macro("dev", "project", "git log of today")
def m_git_today(project="", **_):
    return _dev().git_log_today(project)


@macro("dev", "project", "diff summary (unstaged)")
def m_git_diff(project="", **_):
    return _dev().git_diff_summary(project)


@macro("dev", "project", "list branches")
def m_branches(project="", **_):
    return _dev().git_branch(project, "list")


@macro("dev", "project, text (branch name)", "create and switch to a new branch")
def m_new_branch(project="", text="", **_):
    return _dev().git_branch(project, "create", _need(text, "a branch name (text)"))


@macro("dev", "project, text (branch name)", "switch branch")
def m_switch_branch(project="", text="", **_):
    return _dev().git_branch(project, "switch", _need(text, "a branch name (text)"))


@macro("dev", "project", "the project's runnable tasks (npm scripts, make, pytest...)")
def m_tasks(project="", **_):
    return _dev().project_tasks(project)


@macro("dev", "project, text (task name)", "run a project task in a terminal", "runs code")
def m_run_task(project="", text="", **_):
    return _dev().project_run(project, _need(text, "a task (text)"), confirm=True)


@macro("dev", "project", "last lines of the project's run log")
def m_logs(project="", **_):
    return _dev().project_logs(project)


@macro("dev", "project", "open the project's GitHub page")
def m_github_repo(project="", **_):
    from rose.tools import apps
    dev = _dev()
    url = dev._git(dev._repo(project), "remote", "get-url", "origin", check=False).stdout.strip()
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    if not m:
        raise ToolError(f"No GitHub remote ({url or 'none'}).")
    return apps.open_url(f"https://github.com/{m.group(1)}")


@macro("dev", "", "my open PRs and PRs waiting for my review")
def m_my_prs(**_):
    from rose.tools import github
    return github.github_my_prs()


@macro("dev", "", "unread GitHub notifications")
def m_github_inbox(**_):
    from rose.tools import github
    return github.github_notifications()


@macro("dev", "query (owner/repo)", "recent GitHub Actions runs")
def m_ci(query="", **_):
    from rose.tools import github
    return github.github_ci_runs(_need(query, "owner/repo (query)"))


@macro("dev", "", "running Docker containers")
def m_docker_ps(**_):
    from rose.tools import docker
    return docker.docker("ps")


@macro("dev", "target (container)", "restart a Docker container", "restarts a container")
def m_docker_restart(target="", **_):
    from rose.tools import docker
    return docker.docker("restart", _need(target, "a container (target)"), confirm=True)


@macro("dev", "", "Claude Code background jobs")
def m_claude_jobs(**_):
    from rose.tools import handoff
    return handoff.claude_job_status()


@macro("dev", "", "list my ~/0x projects")
def m_projects(**_):
    from rose.tools import projects
    return projects.list_projects()


# ---------------- network ----------------

@macro("network", "", "local IP, public IP, Wi-Fi name")
def m_ip(**_):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))
        local = s.getsockname()[0]
    except OSError:
        local = None
    finally:
        s.close()
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=6) as r:
            public = r.read().decode().strip()
    except Exception:
        public = None
    ssid = subprocess.run(["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"], capture_output=True, text=True,
                          timeout=10).stdout
    wifi = next((line.split(":", 1)[1] for line in ssid.splitlines() if line.startswith("yes:")), None)
    return {"local_ip": local, "public_ip": public, "wifi": wifi}


@macro("network", "target (host, default 1.1.1.1)", "is the internet / a host reachable (ping)")
def m_ping(target="", **_):
    host = (target or "1.1.1.1").strip()
    if not re.fullmatch(r"[\w.-]{1,253}", host):
        raise ToolError("target must be a host name or IP.")
    p = subprocess.run(["ping", "-c", "3", "-W", "2", host], capture_output=True, text=True, timeout=15)
    stats = re.search(r"(\d+)% packet loss.*?(?:= [\d.]+/([\d.]+)/)?", p.stdout, re.S)
    rtt = re.search(r"= [\d.]+/([\d.]+)/", p.stdout)
    return {"host": host, "reachable": p.returncode == 0, "loss_pct": int(stats.group(1)) if stats else None,
            "avg_ms": float(rtt.group(1)) if rtt else None}


@macro("network", "", "listening TCP ports and their programs")
def m_ports(**_):
    out = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=10).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            prog = re.search(r'"([^"]+)",pid=(\d+)', line)
            rows.append({"port": parts[3].rsplit(":", 1)[-1], "addr": parts[3].rsplit(":", 1)[0],
                         "program": prog.group(1) if prog else "?", "pid": int(prog.group(2)) if prog else None})
    return sorted(rows, key=lambda r: int(r["port"]) if r["port"].isdigit() else 0)


@macro("network", "value (port)", "stop the program listening on a port", "stops a process")
def m_kill_port(value="", **_):
    from rose.tools import device
    port = _need(value, "a port (value)")
    hit = [r for r in m_ports() if r["port"] == port and r["pid"]]
    if not hit:
        raise ToolError(f"Nothing of yours is listening on port {port}.")
    return device.stop_process(str(hit[0]["pid"]), confirm=True)


@macro("network", "", "nearby Wi-Fi networks")
def m_wifi_networks(**_):
    from rose.tools import device
    return device.wifi_networks()


@macro("network", "target (network name)", "connect to a Wi-Fi network", "switches Wi-Fi network")
def m_wifi_connect(target="", **_):
    from rose.tools import device
    return device.wifi_connect(_need(target, "a network (target)"), confirm=True)


@macro("network", "", "paired Bluetooth devices")
def m_bluetooth_devices(**_):
    from rose.tools import device
    return device.bluetooth_devices()


@macro("network", "target (device name)", "connect a Bluetooth device")
def m_bt_connect(target="", **_):
    from rose.tools import device
    return device.bluetooth_connect(_need(target, "a device (target)"), connect=True)


@macro("network", "target (device name)", "disconnect a Bluetooth device")
def m_bt_disconnect(target="", **_):
    from rose.tools import device
    return device.bluetooth_connect(_need(target, "a device (target)"), connect=False)


@macro("network", "value (on/off)", "airplane mode (on cuts the network)", "changes airplane mode")
def m_airplane(value="", **_):
    from rose.tools import quick
    return quick.set_quick_setting("airplane_mode", _onoff(value), confirm=True)


# ---------------- audio / display nudges ----------------

for _n, _s, _d, _about in (("volume_up", "volume", 10, "volume +10%"), ("volume_down", "volume", -10, "volume -10%"),
                           ("brightness_up", "brightness", 10, "brightness +10%"),
                           ("brightness_down", "brightness", -10, "brightness -10%")):
    MACROS[_n] = Macro((lambda s, d: lambda value="", **_: __import__("rose.tools.quick", fromlist=["x"]).nudge(
        s, d * (int(value) if value.strip().isdigit() else 1)))(_s, _d), "value (times, default 1)", _about,
        "media" if _s == "volume" else "device")


@macro("media", "value (on/off)", "mute / unmute the microphone")
def m_mic_mute(value="", **_):
    from rose.tools import device
    return device.set_mic_muted(_onoff(value) == "on")


@macro("device", "value (performance|balanced|power-saver)", "power mode")
def m_power_mode(value="", **_):
    from rose.tools import quick
    return quick.set_quick_setting("power_mode", _need(value, "a mode (value)"))


@macro("device", "", "quick settings state (wifi, bt, dnd, volume, brightness...)")
def m_quick_settings(**_):
    from rose.tools import quick
    return quick.quick_settings()


# ---------------- windows / desktop ----------------

@macro("windows", "", "show the desktop (minimize everything)")
def m_show_desktop(**_):
    subprocess.run(["xdotool", "key", "super+d"], timeout=5)
    return "Showed the desktop."


@macro("windows", "value (workspace number)", "switch workspace")
def m_workspace(value="", **_):
    from rose.tools import apps
    return apps.workspace("switch", int(_need(value, "a number (value)")))


@macro("windows", "target (window), value (workspace)", "move a window to a workspace")
def m_window_to_workspace(target="", value="", **_):
    from rose.tools import apps
    return apps.workspace("move_window", int(_need(value, "a number (value)")), window=_need(target, "a window"))


@macro("screen", "", "read the text in the active window (OCR)")
def m_read_screen(**_):
    from rose.tools import screenshot
    return screenshot.screen_ocr()


@macro("screen", "", "screenshot of an area you drag (gnome-screenshot -a, copies to clipboard)")
def m_screenshot_area(**_):
    _spawn(["gnome-screenshot", "-a", "-c"])
    return "Drag over the area to capture; it goes to the clipboard."


# ---------------- power ----------------

for _n, _act, _conf in (("restart", "restart", "restarts the laptop"), ("shutdown", "shutdown", "shuts down the laptop"),
                        ("logout", "logout", "logs out (unsaved work is lost)")):
    MACROS[_n] = Macro((lambda a: lambda **_: __import__("rose.tools.power", fromlist=["x"]).power_control(
        a, confirm=True))(_act), "", f"{_n} (15 s delay; cancel_power stops it)", "screen", _conf)
MACROS["cancel_power"] = Macro(lambda **_: __import__("rose.tools.power", fromlist=["x"]).power_control("cancel"),
                               "", "cancel a pending restart/shutdown/sleep", "screen")


# ---------------- notify / speak / phone ----------------

@macro("time", "text", "desktop notification")
def m_notify(text="", **_):
    from rose.tools import notify
    return notify.send_notification("ROSE", _need(text, "text"))


@macro("media", "text", "say something out loud on the laptop")
def m_say(text="", **_):
    from rose.tools import device
    return device.speak(_need(text, "text"))


@macro("phone", "text", "show text big on the phone screen")
def m_show_on_phone(text="", **_):
    from rose.tools import phone_control
    return phone_control.phone_display(_need(text, "text"))


@macro("phone", "target (laptop file)", "send a laptop file to the phone")
def m_send_to_phone(target="", **_):
    from rose.tools import phone_files
    return phone_files.send_to_phone(str(_path(target, "file")))


@macro("phone", "value (count, default 1)", "copy the newest phone photo(s) here")
def m_phone_photos(value="", **_):
    from rose.tools import phone_files
    return phone_files.phone_get_files("camera", count=int(value) if value.strip().isdigit() else 1)


@macro("clipboard", "value (count, default 5)", "recent clipboard history")
def m_clipboard_history(value="", **_):
    from rose.tools import clipboard
    return clipboard.clipboard_history("list", n=int(value) if value.strip().isdigit() else 5)


# ---------------- sites ----------------

SITES = {
    "github": "https://github.com", "gmail": "https://mail.google.com", "drive": "https://drive.google.com",
    "calendar": "https://calendar.google.com", "meet": "https://meet.google.com", "notion": "https://www.notion.so",
    "claude": "https://claude.ai", "chatgpt": "https://chatgpt.com", "youtube": "https://www.youtube.com",
    "whatsapp": "https://web.whatsapp.com", "groq": "https://console.groq.com", "linkedin": "https://www.linkedin.com",
    "alphalake": "https://alphalake.ai", "anthropic_console": "https://console.anthropic.com",
    "netflix": "https://www.netflix.com", "amazon": "https://www.amazon.in", "maps": "https://maps.google.com",
    "translate": "https://translate.google.com", "photos": "https://photos.google.com", "x": "https://x.com",
    "reddit": "https://www.reddit.com", "hn": "https://news.ycombinator.com", "stackoverflow": "https://stackoverflow.com",
}


@macro("web", f"target ({', '.join(SITES)})", "open a common site")
def m_site(target="", **_):
    from rose.tools import apps
    t = _need(target, "a site (target)").lower().replace(" ", "_")
    if t not in SITES:
        raise ToolError(f"Known sites: {', '.join(SITES)}. Use open_url for others.")
    return apps.open_url(SITES[t])


# ---------------- lookups (same as the phone's, run here) ----------------

for _n, _fn, _args, _about in (("calc", PX.calc, "value (sum)", "work out a sum"),
                               ("currency", PX.currency, "value ('100 usd to inr')", "convert currency"),
                               ("define", PX.define, "value (word)", "dictionary definition"),
                               ("wiki", PX.wiki, "value (topic)", "Wikipedia summary"),
                               ("time_in", PX.time_in, "value (city/country)", "local time somewhere"),
                               ("crypto", PX.crypto, "value (coin)", "crypto price")):
    MACROS[_n] = Macro((lambda f: lambda value="", query="", **_: f(value or query))(_fn), _args, _about, "info")


def _phone_info(name: str):
    def run(value="", query="", **_):
        from rose.tools import phone_macros
        return phone_macros.MACROS[name].fn(query=query or value)
    return run


for _n, _about in (("weather", "weather (value = city)"), ("news", "news headlines (value = topic)"),
                   ("cricket", "live cricket scores (value = team)")):
    MACROS[_n] = Macro(_phone_info({"news": "news_headlines", "cricket": "cricket_score"}.get(_n, _n)),
                       "value", _about, "info")


# ---------------- ROSE ----------------

@macro("rose", "value (days, default 1)", "ROSE tool failures report")
def m_rose_failures(value="", **_):
    from rose import failures
    return failures.failure_report(int(value) if value.strip().isdigit() else 1)


@macro("rose", "", "open the ROSE project in VS Code")
def m_rose_code(**_):
    from rose.tools import projects
    return projects.open_project("rose-MCP")


@macro("rose", "", "pending apt/uv/flatpak updates")
def m_updates(**_):
    from rose.tools import packages
    return packages.package_updates("list", "all")
