"""Voice notes pre-rendered while their approval is pending (rose/voice_prerender.py)."""
import time

import pytest

from rose import guard
from rose import voice_prerender as V
from rose.tools import phone_actions as A
from rose.tools import phone_guard as G
from tests.test_phone_actions import ph  # noqa: F401 (fixture)


@pytest.fixture
def kokoro(monkeypatch):
    made = []
    monkeypatch.setattr(A, "_kokoro", lambda text: made.append(text) or b"WAV")
    monkeypatch.setattr(G, "_to_opus", lambda audio: b"OGG:" + audio)
    monkeypatch.setattr(V, "POLL", 0.05)
    return made


def _approval(tool="phone_voice_note", args=None, status="pending", created=None):
    guard.APPROVAL_DIR.mkdir(parents=True, exist_ok=True)
    aid = "a" * 10 + str(time.time_ns())[-14:]
    guard._save({"id": aid, "tool": tool, "args": args or {}, "caller": "test", "status": status,
                 "created": created or time.time(), "summary": "x"})
    return aid


def _wait(pred, t=3.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_text_of_parked_calls():
    assert V.voice_note_text("phone_voice_note", {"who": "x", "text": " hi "}) == "hi"
    assert V.voice_note_text("phone_macro", {"macro": "message", "who": "x", "text": "hi"}) == "hi"
    assert V.voice_note_text("phone_macro", {"macro": "reply_last", "text": "hi"}) == "hi"
    assert V.voice_note_text("phone_macro", {"macro": "reply_last", "text": "hi", "mode": "text"}) is None
    assert V.voice_note_text("phone_macro", {"macro": "text", "who": "x", "text": "hi"}) is None
    assert V.voice_note_text("phone_message", {"who": "x", "text": "hi"}) is None
    assert V.voice_note_text("phone_voice_note", {"text": "   "}) is None
    assert V.voice_note_text("phone_voice_note", {"text": "x" * (A.MAX_VOICE_NOTE + 1)}) is None


def test_rendered_while_pending_then_taken_once(kokoro):
    aid = _approval()
    assert V.start(aid, "phone_voice_note", {"who": "x", "text": "on my way"})
    assert _wait(lambda: V._paths(aid)[0].exists())
    assert kokoro == ["on my way"]
    assert oct(V._paths(aid)[0].stat().st_mode & 0o777) == "0o600"
    assert V.take(aid, "on my way") == b"OGG:WAV"
    assert not V._paths(aid)[0].exists() and not V._paths(aid)[1].exists()
    assert V.take(aid, "on my way") is None


def test_other_text_is_not_used(kokoro):
    aid = _approval()
    V.start(aid, "phone_voice_note", {"text": "on my way"})
    assert _wait(lambda: V._paths(aid)[0].exists())
    assert V.take(aid, "something else") is None
    assert not V._paths(aid)[0].exists()


def test_non_voice_calls_render_nothing(kokoro):
    aid = _approval("phone_message")
    assert not V.start(aid, "phone_message", {"who": "x", "text": "hi"})
    assert kokoro == []


def test_switch_off(kokoro, monkeypatch):
    monkeypatch.setattr(V, "load_config", lambda: {"voice_note_prerender": False})
    assert not V.start(_approval(), "phone_voice_note", {"text": "hi"})


def test_deny_deletes_the_clip(kokoro):
    aid = _approval()
    V.start(aid, "phone_voice_note", {"text": "on my way"})
    assert _wait(lambda: V._paths(aid)[0].exists())
    guard.deny(aid)
    assert not V._paths(aid)[0].exists() and not V._paths(aid)[1].exists()


def test_expired_approval_deletes_the_clip(kokoro):
    aid = _approval(created=time.time() - guard.APPROVAL_TTL + 0.3)
    V.start(aid, "phone_voice_note", {"text": "on my way"})
    assert _wait(lambda: V._paths(aid)[0].exists())
    assert _wait(lambda: not V._paths(aid)[0].exists(), 3)
    assert guard.load_approval(aid)["status"] == "expired"


def test_failed_render_falls_back(monkeypatch):
    def boom(text):
        raise RuntimeError("no kokoro")
    monkeypatch.setattr(A, "_kokoro", boom)
    aid = _approval()
    V.start(aid, "phone_voice_note", {"text": "hi"})
    assert _wait(lambda: not V._paths(aid)[1].exists())
    assert V.take(aid, "hi") is None


def test_take_waits_for_a_render_under_way(monkeypatch):
    monkeypatch.setattr(A, "_kokoro", lambda text: time.sleep(0.3) or b"WAV")
    monkeypatch.setattr(G, "_to_opus", lambda audio: b"OGG")
    aid = _approval()
    V.start(aid, "phone_voice_note", {"text": "hi"})
    assert V.take(aid, "hi") == b"OGG"


def test_guard_hook_starts_only_on_park(kokoro):
    aid = _approval()
    parked = {"status": "approval_required", "approval_id": aid}
    assert guard._prerender("phone_voice_note", {"text": "hi"}, parked) is parked
    assert _wait(lambda: V._paths(aid)[0].exists())
    V.discard(aid)
    assert guard._prerender("phone_voice_note", {"text": "hi"}, {"status": "done"}) == {"status": "done"}


def test_approved_send_uses_cached_clip(ph, monkeypatch, kokoro):
    """The parked phone_voice_note, run on approval, pushes the cached clip instead of rendering again."""
    from rose import whatsapp_autoreply as W
    monkeypatch.setattr(W, "inbox_group", lambda who: None)
    monkeypatch.setattr(W, "inbox_contact", lambda who: None)
    monkeypatch.setattr(W, "note_sent", lambda *a: None)
    monkeypatch.setattr(A, "_see_voice_note", lambda *a: True)
    pushed = []
    monkeypatch.setattr(G, "_push_audio", lambda data, ext="mp3": pushed.append(data) or "content://m/7")
    args = {"who": "rahul sharma", "text": "on my way"}
    aid = _approval(args=args)
    V.start(aid, "phone_voice_note", args)
    assert _wait(lambda: V._paths(aid)[0].exists())
    kokoro.clear()
    monkeypatch.setitem(guard._registry, "phone_voice_note", A.phone_voice_note)
    rec = guard.load_approval(aid)
    rec["status"] = "running"
    guard._run_parked(rec)
    assert pushed == [b"OGG:WAV"] and kokoro == []
    assert not V._paths(aid)[0].exists()


def _send_stubs(monkeypatch):
    from rose import whatsapp_autoreply as W
    monkeypatch.setattr(W, "inbox_group", lambda who: None)
    monkeypatch.setattr(W, "inbox_contact", lambda who: None)
    monkeypatch.setattr(W, "note_sent", lambda *a: None)
    monkeypatch.setattr(A, "_see_voice_note", lambda *a: True)
    pushed = []
    monkeypatch.setattr(G, "_push_audio", lambda data, ext="mp3": pushed.append(data) or "content://m/7")
    return pushed


def test_unparked_send_renders_while_looking_up_the_contact(ph, monkeypatch, kokoro):
    """Inside an approval window nothing is parked: Kokoro starts before the contact lookup and waking the
    phone, so those overlap the render instead of adding to it (2026-12-21)."""
    pushed = _send_stubs(monkeypatch)
    import threading
    looked_up, seen = threading.Event(), []
    # Kokoro only finishes once the lookup has happened: a render that started after the lookup (no overlap)
    # would still see it set, so also check the render had started before the lookup began.
    started = threading.Event()

    def tts(text):
        started.set()
        seen.append(looked_up.wait(3))
        return b"WAV"
    monkeypatch.setattr(A, "_kokoro", tts)
    real = A._whatsapp_recipient

    def lookup(who, tool):
        assert started.wait(3), "Kokoro should already be rendering when the contact lookup starts"
        looked_up.set()
        return real(who, tool)
    monkeypatch.setattr(A, "_whatsapp_recipient", lookup)
    logged = []
    monkeypatch.setattr(A, "_log", logged.append)
    A.phone_voice_note("rahul sharma", "on my way", confirm=True)
    assert seen == [True] and pushed == [b"OGG:WAV"]
    timing = [e for e in logged if e.get("event") == "voice_note_timing"]
    assert timing and timing[0]["prerendered"] is False
    assert {"recipient", "awake", "audio_ready", "pushed", "confirmed"} <= set(timing[0])


def test_no_confirm_never_renders(ph, monkeypatch, kokoro):
    with pytest.raises(Exception, match="confirm=true"):
        A.phone_voice_note("rahul sharma", "on my way")
    time.sleep(0.05)
    assert kokoro == []


def test_parked_send_reports_prerendered_in_timing(ph, monkeypatch, kokoro):
    pushed = _send_stubs(monkeypatch)
    logged = []
    monkeypatch.setattr(A, "_log", logged.append)
    args = {"who": "rahul sharma", "text": "on my way"}
    aid = _approval(args=args)
    V.start(aid, "phone_voice_note", args)
    assert _wait(lambda: V._paths(aid)[0].exists())
    kokoro.clear()
    monkeypatch.setitem(guard._registry, "phone_voice_note", A.phone_voice_note)
    rec = guard.load_approval(aid)
    rec["status"] = "running"
    guard._run_parked(rec)
    assert kokoro == [] and pushed == [b"OGG:WAV"]
    assert [e for e in logged if e.get("event") == "voice_note_timing"][0]["prerendered"] is True
