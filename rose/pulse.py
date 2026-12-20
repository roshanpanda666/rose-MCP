"""Live activity feed for the neuron view (/neuron).

logged() calls fire()/settle() for every tool call. Each open /neuron/events stream gets its own bounded asyncio
queue; events are handed over with call_soon_threadsafe, because tools run in worker threads. Events carry only
the tool name, its group, the caller, ok and duration: never args or results (those stay in the redacted log).
Publishing never blocks and never raises: a slow or dead viewer loses events, the tool call does not notice.

Growth: every finished call also counts toward its tool's lifetime tally in ROSE_HOME/neuron_growth.json, which the
view turns into longer dendrites, new side branches and thicker synapses, so the neuron grows with use. Every ROSE
process (rose serve and each stdio server) adds its own counts under a file lock, at most every SAVE_EVERY seconds.
"""

from __future__ import annotations

import asyncio
import atexit
import fcntl
import itertools
import json
import os
import threading
import time

import re
from datetime import datetime

from rose.config import LOG_DIR, ROSE_HOME

QUEUE_MAX = 500
_subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_lock = threading.Lock()
_ids = itertools.count(1)
_seq = 0  # one per event, for poll(since)
_recent: list[dict] = []  # last few events, replayed to a new viewer so the graph is not empty on open
RECENT_MAX = 200
REPLAY = 60  # events a new viewer starts with
GROWTH_FILE = ROSE_HOME / "neuron_growth.json"
SAVE_EVERY = 5.0  # seconds between tally writes (a burst of calls costs one write)
_pending: dict[str, dict] = {}  # tool -> {calls, failed, last} not yet written to GROWTH_FILE
_saved_at = 0.0

# Tool name prefix -> group (one dendrite cluster each in the view). First match wins; the rest is "core".
GROUPS = (
    ("phone_", "phone"), ("whatsapp_", "phone"), ("send_to_phone", "phone"),
    ("browser_", "web"), ("agent_browser_", "web"), ("open_url", "web"),
    ("memory_", "memory"),
    ("git_", "dev"), ("github_", "dev"), ("project_", "dev"), ("docker", "dev"), ("explain_error", "dev"),
    ("new_project", "dev"), ("open_project", "dev"), ("list_projects", "dev"), ("hand_to_claude", "dev"),
    ("forge_", "bridge"), ("bridge_", "bridge"), ("freellm_", "bridge"), ("claude_job", "bridge"),
    ("ui_", "screen"), ("screen_", "screen"), ("take_screenshot", "screen"), ("click_on_screen", "screen"),
    ("find_on_screen", "screen"), ("jarvis_", "screen"), ("mouse_", "screen"), ("type_text", "screen"), ("press_keys", "screen"),
    ("scroll", "screen"), ("webcam_", "screen"), ("recording_", "screen"), ("motion_", "screen"),
    ("read_file", "files"), ("write_file", "files"), ("edit_file", "files"), ("list_dir", "files"),
    ("search_files", "files"), ("copy_file", "files"), ("move_file", "files"), ("trash_file", "files"),
    ("zip_files", "files"), ("unzip_file", "files"), ("create_folder", "files"), ("sort_downloads", "files"),
    ("clipboard_", "files"),
)


def group_of(tool: str) -> str:
    for prefix, group in GROUPS:
        if tool.startswith(prefix):
            return group
    return "core"


def _publish(event: dict) -> None:
    global _seq
    with _lock:
        _seq += 1
        event["seq"] = _seq
        _recent.append(event)
        del _recent[:-RECENT_MAX]
        subs = list(_subs)
    for loop, q in subs:
        try:
            loop.call_soon_threadsafe(_put, q, event)
        except RuntimeError:  # loop closed: the viewer is gone
            with _lock:
                _subs.discard((loop, q))


def _put(q: asyncio.Queue, event: dict) -> None:
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        pass


def fire(tool: str, caller: str) -> int:
    """A tool call started. Returns the id settle() needs."""
    cid = next(_ids)
    try:
        _publish({"type": "fire", "id": cid, "tool": tool, "group": group_of(tool), "caller": str(caller)[:40],
                  "t": time.time()})
    except Exception:
        pass
    return cid


def settle(cid: int, tool: str, ok: bool, ms: int) -> None:
    """The call with id cid finished."""
    try:
        _count(tool, ok)
    except Exception:
        pass
    try:
        _publish({"type": "settle", "id": cid, "tool": tool, "group": group_of(tool), "ok": bool(ok), "ms": int(ms),
                  "t": time.time()})
    except Exception:
        pass


def _count(tool: str, ok: bool) -> None:
    """Add one finished call to the lifetime tally (written out by _save, at most every SAVE_EVERY seconds)."""
    with _lock:
        p = _pending.setdefault(tool, {"calls": 0, "failed": 0, "last": 0.0})
        p["calls"] += 1
        p["failed"] += 0 if ok else 1
        p["last"] = time.time()
        due = time.time() - _saved_at >= SAVE_EVERY
    if due:  # off the tool's thread: the first save may seed the tally from the logs
        threading.Thread(target=_save, name="neuron-growth", daemon=True).start()


def _read_growth() -> dict:
    try:
        data = json.loads(GROWTH_FILE.read_text())
        return data if isinstance(data, dict) and isinstance(data.get("tools"), dict) else {}
    except (OSError, ValueError):
        return {}


def _seed() -> dict:
    """First run: build the tally from the tool-call logs ROSE already kept (ROSE_HOME/logs/YYYY-MM-DD.jsonl), so the
    neuron starts at the size its history earned instead of a sprout. Reads only tool names, ok and timestamps."""
    data: dict = {"since": time.time(), "tools": {}}
    for f in sorted(LOG_DIR.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl")):
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"ms"' not in line or '"event"' in line[:40]:
                continue
            try:
                e = json.loads(line)
                tool, at = e["tool"], datetime.fromisoformat(e["ts"]).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            if not isinstance(tool, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,60}", tool):
                continue
            t = data["tools"].setdefault(tool, {"group": group_of(tool), "calls": 0, "failed": 0, "first": at, "last": at})
            t["calls"] += 1
            t["failed"] += 0 if e.get("ok") else 1
            t["first"], t["last"] = min(t["first"], at), max(t["last"], at)
            data["since"] = min(data["since"], at)
    return data


def _write(data: dict) -> None:
    tmp = GROWTH_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")))
    os.replace(tmp, GROWTH_FILE)


def _locked_growth() -> dict:
    """GROWTH_FILE's tally, seeding it from the logs first if it doesn't exist yet. Caller holds the file lock."""
    data = _read_growth()
    if not data and not GROWTH_FILE.exists():
        data = _seed()
        _write(data)
    return data or {"since": time.time(), "tools": {}}


def _lockfile():
    GROWTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    lk = open(GROWTH_FILE.with_suffix(".lock"), "w")
    fcntl.flock(lk, fcntl.LOCK_EX)
    return lk


def _save() -> None:
    """Merge this process's pending counts into GROWTH_FILE (locked, so several ROSE processes can't lose counts)."""
    global _saved_at
    with _lock:
        pending = dict(_pending)
        _pending.clear()
        _saved_at = time.time()
    if not pending:
        return
    try:
        with _lockfile():
            data = _locked_growth()
            for tool, p in pending.items():
                t = data["tools"].setdefault(tool, {"group": group_of(tool), "calls": 0, "failed": 0,
                                                    "first": p["last"], "last": 0.0})
                t["calls"] += p["calls"]
                t["failed"] += p["failed"]
                t["last"] = max(t["last"], p["last"])
                t["group"] = group_of(tool)
            _write(data)
    except OSError:
        with _lock:  # keep the counts for the next try
            for tool, p in pending.items():
                q = _pending.setdefault(tool, {"calls": 0, "failed": 0, "last": 0.0})
                q["calls"] += p["calls"]
                q["failed"] += p["failed"]
                q["last"] = max(q["last"], p["last"])


atexit.register(_save)


def growth() -> dict:
    """Lifetime tally per tool, this process's unsaved counts included: {since, total, tools: {tool: {group,
    calls, failed, first, last}}}. Tool names and counts only."""
    if GROWTH_FILE.exists():
        data = _read_growth() or {"since": time.time(), "tools": {}}
    else:
        try:
            with _lockfile():
                data = _locked_growth()
        except OSError:
            data = {"since": time.time(), "tools": {}}
    tools = {k: dict(v) for k, v in data["tools"].items() if isinstance(v, dict)}
    with _lock:
        for tool, p in _pending.items():
            t = tools.setdefault(tool, {"group": group_of(tool), "calls": 0, "failed": 0, "first": p["last"], "last": 0.0})
            t["calls"] = int(t.get("calls", 0)) + p["calls"]
            t["failed"] = int(t.get("failed", 0)) + p["failed"]
            t["last"] = max(float(t.get("last", 0)), p["last"])
    for k, t in tools.items():
        t["group"] = group_of(k)
    return {"since": data.get("since"), "total": sum(int(t.get("calls", 0)) for t in tools.values()), "tools": tools}


def recent() -> list[dict]:
    with _lock:
        return _recent[-REPLAY:]


def poll(since: int = 0) -> dict:
    """Events after seq `since` (the last REPLAY when since is 0 or older than the buffer), for viewers in other
    processes (ROSE Desktop, the phone app) that can't hold a stream open. seq restarts at 0 with ROSE.
    A fresh start (since 0 or past the buffer) also carries `growth`, the lifetime tally the view grows from."""
    with _lock:
        seq = _seq
        fresh = since <= 0 or since > seq
        if fresh:
            events = _recent[-REPLAY:]
        else:
            events = [e for e in _recent if e["seq"] > since]
    out = {"seq": seq, "events": events}
    if fresh:
        out["growth"] = growth()
    return out


async def stream(heartbeat: float = 15.0):
    """Server-sent events for one viewer: recent history, then live events, with a comment line as heartbeat."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(QUEUE_MAX)
    sub = (loop, q)
    with _lock:
        _subs.add(sub)
    try:
        yield "retry: 2000\n\n"
        yield f"data: {json.dumps({'type': 'growth', **growth()})}\n\n"
        for ev in recent():
            yield f"data: {json.dumps({**ev, 'replay': True})}\n\n"
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), heartbeat)
            except asyncio.TimeoutError:
                yield ": beat\n\n"
                continue
            yield f"data: {json.dumps(ev)}\n\n"
    finally:
        with _lock:
            _subs.discard(sub)


def subscribers() -> int:
    with _lock:
        return len(_subs)
