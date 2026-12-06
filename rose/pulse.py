"""Live activity feed for the neuron view (/neuron).

logged() calls fire()/settle() for every tool call. Each open /neuron/events stream gets its own bounded asyncio
queue; events are handed over with call_soon_threadsafe, because tools run in worker threads. Events carry only
the tool name, its group, the caller, ok and duration: never args or results (those stay in the redacted log).
Publishing never blocks and never raises: a slow or dead viewer loses events, the tool call does not notice.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time

QUEUE_MAX = 500
_subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
_lock = threading.Lock()
_ids = itertools.count(1)
_seq = 0  # one per event, for poll(since)
_recent: list[dict] = []  # last few events, replayed to a new viewer so the graph is not empty on open
RECENT_MAX = 200
REPLAY = 60  # events a new viewer starts with

# Tool name prefix -> group (one dendrite cluster each in the view). First match wins; the rest is "core".
GROUPS = (
    ("phone_", "phone"), ("whatsapp_", "phone"), ("send_to_phone", "phone"),
    ("browser_", "web"), ("agent_browser_", "web"), ("open_url", "web"),
    ("memory_", "memory"),
    ("git_", "dev"), ("github_", "dev"), ("project_", "dev"), ("docker", "dev"), ("explain_error", "dev"),
    ("new_project", "dev"), ("open_project", "dev"), ("list_projects", "dev"), ("hand_to_claude", "dev"),
    ("forge_", "bridge"), ("bridge_", "bridge"), ("freellm_", "bridge"), ("claude_job", "bridge"),
    ("ui_", "screen"), ("screen_", "screen"), ("take_screenshot", "screen"), ("click_on_screen", "screen"),
    ("find_on_screen", "screen"), ("mouse_", "screen"), ("type_text", "screen"), ("press_keys", "screen"),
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
        _publish({"type": "settle", "id": cid, "tool": tool, "group": group_of(tool), "ok": bool(ok), "ms": int(ms),
                  "t": time.time()})
    except Exception:
        pass


def recent() -> list[dict]:
    with _lock:
        return _recent[-REPLAY:]


def poll(since: int = 0) -> dict:
    """Events after seq `since` (the last REPLAY when since is 0 or older than the buffer), for viewers in other
    processes (ROSE Desktop, the phone app) that can't hold a stream open. seq restarts at 0 with ROSE."""
    with _lock:
        seq = _seq
        if since <= 0 or since > seq:
            events = _recent[-REPLAY:]
        else:
            events = [e for e in _recent if e["seq"] > since]
    return {"seq": seq, "events": events}


async def stream(heartbeat: float = 15.0):
    """Server-sent events for one viewer: recent history, then live events, with a comment line as heartbeat."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(QUEUE_MAX)
    sub = (loop, q)
    with _lock:
        _subs.add(sub)
    try:
        yield "retry: 2000\n\n"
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
