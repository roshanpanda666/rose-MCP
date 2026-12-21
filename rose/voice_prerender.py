"""Pre-render WhatsApp voice notes while their approval is pending.

When phone_voice_note (or a phone_macro that sends a voice note) is parked behind an approval, ROSE starts the
Kokoro render at once and caches the Ogg/Opus clip under the approval id. Once the user approves, the parked
call only pushes the cached clip and sends it. Nothing is sent here: this only makes audio. The approval rules
(fresh fingerprint for every send, passphrase, lockdown) are untouched; a declined or expired approval deletes
the clip.

Files live in ROSE_HOME/voice-prerender (0700): <aid>.ogg (finished clip, 0600) and <aid>.json (meta: hash of
the text + voice, the rendering pid). The approval may be run by another process (the dashboard), so the cache
is on disk and a reader waits for a render that's still running in a live process.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path

from rose.common import _log
from rose.config import ROSE_HOME, load_config

CACHE_DIR = ROSE_HOME / "voice-prerender"
WAIT_RENDER = 300  # seconds a sender waits for a render already under way (Kokoro's own timeout)
STALE_AFTER = 3600  # leftovers older than this are swept (e.g. after a restart)
POLL = 2.0  # seconds between approval-status checks while watching

_lock = threading.Lock()
_events: dict[str, threading.Event] = {}  # renders running in this process: set when done (ok or failed)


def _voice() -> str:
    from rose.tools import phone_actions as A
    return str(load_config().get("voice_note_voice", A.VOICE_NOTE_VOICE) or A.VOICE_NOTE_VOICE)


def _key(text: str) -> str:
    return hashlib.sha256(f"{_voice()}\x00{text}".encode()).hexdigest()


def _paths(aid: str) -> tuple[Path, Path]:
    return CACHE_DIR / f"{aid}.ogg", CACHE_DIR / f"{aid}.json"


def _safe_id(aid: str) -> bool:
    return bool(aid) and len(aid) <= 64 and all(c.isalnum() or c in "-_" for c in aid)


def voice_note_text(name: str, args: dict) -> str | None:
    """The words a parked call will speak in a voice note, or None if it doesn't send one."""
    if name == "phone_voice_note":
        text = args.get("text")
    elif name == "phone_macro":
        macro = str(args.get("macro", "")).strip().lower().replace("-", "_").replace(" ", "_")
        if macro == "reply_last" and str(args.get("mode", "")).strip().lower() in ("text", "type", "typed"):
            return None
        text = args.get("text") if macro in ("message", "reply_last") else None
    else:
        return None
    if not isinstance(text, str):
        return None
    from rose.tools import phone_actions as A
    text = text.strip()
    return text if text and len(text) <= A.MAX_VOICE_NOTE else None


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def discard(aid: str, why: str = "") -> bool:
    """Delete the cached clip (and meta) for this approval; True if anything was there."""
    if not _safe_id(aid):
        return False
    had = False
    for p in _paths(aid):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()
            had = True
    if had and why:
        _log({"event": "voice_prerender_discarded", "why": why})
    return had


def sweep() -> None:
    """Drop leftovers: clips whose approval is no longer pending/running, and anything very old."""
    if not CACHE_DIR.exists():
        return
    from rose import guard
    now = time.time()
    for p in CACHE_DIR.iterdir():
        aid = p.name.split(".", 1)[0]
        with _lock:
            if aid in _events:
                continue
        try:
            old = now - p.stat().st_mtime > STALE_AFTER
        except FileNotFoundError:
            continue
        rec = guard.load_approval(aid)
        if old or not rec or rec["status"] not in ("pending", "running"):
            discard(aid, "swept")


def _render(aid: str, text: str, done: threading.Event) -> None:
    from rose.tools import phone_actions as A
    from rose.tools import phone_guard
    ogg, meta = _paths(aid)
    t0 = time.time()
    try:
        clip = phone_guard._to_opus(A._kokoro(text))
        tmp = ogg.with_suffix(".ogg.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(clip)
        if meta.exists():  # still wanted (not declined/expired while rendering)
            os.replace(tmp, ogg)
            _log({"event": "voice_prerender_ready", "seconds": round(time.time() - t0, 2)})
        else:
            tmp.unlink(missing_ok=True)
    except Exception as e:  # the send falls back to rendering itself
        meta.unlink(missing_ok=True)
        ogg.with_suffix(".ogg.tmp").unlink(missing_ok=True)
        _log({"event": "voice_prerender_failed", "error": f"{type(e).__name__}: {e}"[:300]})
    finally:
        done.set()
        with _lock:
            _events.pop(aid, None)
    _watch(aid)


def _watch(aid: str) -> None:
    """Delete the clip once the approval is declined, expires, or finished without using it."""
    from rose import guard
    deadline = time.time() + guard.APPROVAL_TTL + 900
    while time.time() < deadline:
        if not _paths(aid)[1].exists():
            return  # taken by the send, or discarded
        rec = guard.load_approval(aid)  # marks it expired once its TTL passed
        status = rec["status"] if rec else "unknown"
        if status not in ("pending", "running"):
            discard(aid, status)
            return
        time.sleep(POLL)
    discard(aid, "timeout")


def start(aid: str, name: str, args: dict) -> bool:
    """A voice-note call was just parked as approval `aid`: start rendering its clip now. Never raises."""
    try:
        if not load_config().get("voice_note_prerender", True) or not _safe_id(aid):
            return False
        text = voice_note_text(name, args)
        if text is None:
            return False
        with _lock:
            if aid in _events or _paths(aid)[1].exists():
                return False
            done = threading.Event()
            _events[aid] = done
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(CACHE_DIR, 0o700)
        _paths(aid)[1].write_text(json.dumps({"key": _key(text), "pid": os.getpid(), "started": time.time()}))
        threading.Thread(target=_render, args=(aid, text, done), daemon=True,
                         name=f"voice-prerender-{aid[:6]}").start()
        threading.Thread(target=sweep, daemon=True).start()
        return True
    except Exception as e:
        _log({"event": "voice_prerender_failed", "error": f"{type(e).__name__}: {e}"[:300]})
        with _lock:
            _events.pop(aid, None)
        return False


def has(aid: str) -> bool:
    """A pre-render was started (or finished) for this approval."""
    return _safe_id(aid) and _paths(aid)[1].exists()


def take(aid: str, text: str, wait: float = WAIT_RENDER) -> bytes | None:
    """The pre-rendered clip for this approval and exactly this text (waiting for a render under way), then
    removed from the cache. None = no usable clip: render it now."""
    if not _safe_id(aid):
        return None
    ogg, meta = _paths(aid)
    try:
        info = json.loads(meta.read_text())
    except (FileNotFoundError, ValueError):
        return None
    if info.get("key") != _key(text.strip()):
        discard(aid, "text_changed")
        return None
    if not ogg.exists():
        with _lock:
            ev = _events.get(aid)
        if ev is not None:
            ev.wait(wait)
        else:  # rendering in another process: poll while it lives
            end = time.time() + wait
            while not ogg.exists() and meta.exists() and _alive(int(info.get("pid", 0) or 0)) \
                    and time.time() < end:
                time.sleep(0.25)
    try:
        clip = ogg.read_bytes()
    except FileNotFoundError:
        clip = None
    discard(aid)
    if clip:
        _log({"event": "voice_prerender_used"})
    return clip or None
