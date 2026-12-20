"""Jarvis mode: change detection, OCR boxes and cache TTL, pause rules, the watcher loop, guard wiring."""

from __future__ import annotations

import json
import time

import pytest
from PIL import Image, ImageDraw

from rose import common, guard, jarvis
from rose.common import ToolError


def _screen(size=(1280, 720), color=(30, 30, 30)) -> Image.Image:
    return Image.new("RGB", size, color)


def _with_rect(img: Image.Image, box, color=(240, 240, 240)) -> Image.Image:
    out = img.copy()
    ImageDraw.Draw(out).rectangle(box, fill=color)
    return out


# ---------------- change detection ----------------

def test_identical_frames_are_unchanged():
    a = jarvis.visual_evidence(_screen())
    b = jarvis.visual_evidence(_screen())
    assert jarvis.compare_evidence(a, b) == {"changed": False, "pixels": 0}


def test_first_frame_and_resolution_change_count_as_changed():
    a = jarvis.visual_evidence(_screen())
    assert jarvis.compare_evidence(None, a)["changed"]
    assert jarvis.compare_evidence(a, jarvis.visual_evidence(_screen((1920, 1080))))["changed"]


def test_edge_changes_are_ignored():
    """A clock or status bar in the outer 8% must not wake the watcher."""
    base = _screen()
    clock = _with_rect(base, (1180, 0, 1279, 40))  # top-right corner, inside the 8% band
    bar = _with_rect(base, (0, 690, 1279, 719))  # bottom panel
    ev = jarvis.visual_evidence(base)
    assert not jarvis.compare_evidence(ev, jarvis.visual_evidence(clock))["changed"]
    assert not jarvis.compare_evidence(ev, jarvis.visual_evidence(bar))["changed"]


def test_content_change_is_detected():
    base = _screen()
    msg = _with_rect(base, (300, 300, 600, 320))  # a new chat line in the middle
    out = jarvis.compare_evidence(jarvis.visual_evidence(base), jarvis.visual_evidence(msg))
    assert out["changed"] and out["pixels"] >= jarvis.MIN_CHANGED


def test_tiny_changes_stay_below_threshold():
    """A blinking caret or a faint colour shift isn't a change."""
    base = _screen()
    caret = _with_rect(base, (640, 360, 641, 376))
    faint = _screen(color=(33, 33, 33))  # under one 5-bit step after quantization
    ev = jarvis.visual_evidence(base)
    assert not jarvis.compare_evidence(ev, jarvis.visual_evidence(caret))["changed"]
    assert not jarvis.compare_evidence(ev, jarvis.visual_evidence(faint))["changed"]


def test_evidence_is_downscaled():
    ev = jarvis.visual_evidence(_screen((3840, 1080)))
    assert ev.width <= jarvis.THUMB_MAX[0] and ev.height <= jarvis.THUMB_MAX[1] and ev.source == (3840, 1080)


# ---------------- OCR boxes ----------------

HEADER = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def _tsv(words, size=(1000, 500)) -> str:
    rows = [HEADER, f"1\t1\t0\t0\t0\t0\t0\t0\t{size[0]}\t{size[1]}\t-1\t"]
    for block, line, x, y, w, h, conf, text in words:
        rows.append(f"5\t1\t{block}\t1\t{line}\t1\t{x}\t{y}\t{w}\t{h}\t{conf}\t{text}")
    return "\n".join(rows)


def test_read_boxes_groups_lines_and_splits_wide_gaps():
    tsv = _tsv([(1, 1, 100, 100, 40, 20, 90, "Debug"), (1, 1, 145, 100, 60, 20, 90, "Console"),
                (1, 1, 600, 100, 40, 20, 90, "Run"),  # far right: its own box
                (1, 2, 100, 200, 40, 20, 20, "noise")])  # low confidence: dropped
    boxes = jarvis.read_boxes(tsv, scale=2.0, offset=(1920, 0))
    assert [b["text"] for b in boxes] == ["Debug Console", "Run"]
    b = boxes[0]
    assert (b["x"], b["y"]) == (152, 220)  # 0-1000 of the OCR image (152.5 rounds to even)
    assert (b["sx"], b["sy"]) == (1920 + 76, 55)  # screen pixels: halved, then offset
    assert [w["t"] for w in b["words"]] == ["Debug", "Console"]


def test_read_boxes_caps_and_handles_empty():
    many = [(i, 1, 10, i * 3, 5, 2, 90, f"w{i}") for i in range(300)]
    assert len(jarvis.read_boxes(_tsv(many, (1000, 1000)))) == jarvis.MAX_BOXES
    assert jarvis.read_boxes("") == []


def test_merge_boxes_keeps_sparse_and_adds_non_overlapping_page_boxes():
    a = {"text": "Send", "x": 100, "y": 100, "width": 50, "height": 20}
    dup = {"text": "Send.", "x": 105, "y": 102, "width": 50, "height": 20}
    new = {"text": "Cancel", "x": 400, "y": 100, "width": 50, "height": 20}
    assert [b["text"] for b in jarvis.merge_boxes([a], [dup, new])] == ["Send", "Cancel"]


def test_match_boxes_filters_by_query():
    boxes = [{"text": "File Edit View"}, {"text": "Sign in"}, {"text": "Signal settings"}]
    assert [b["text"] for b in jarvis.match_boxes(boxes, "sign in")] == ["Sign in"]
    assert jarvis.match_boxes(boxes, "") == boxes


def test_word_candidates_centre_on_the_word_not_the_line():
    words = [{"t": "File", "x0": 0, "y0": 0, "x1": 40, "y1": 20}, {"t": "Edit", "x0": 50, "y0": 0, "x1": 90, "y1": 20}]
    c = jarvis.word_candidates([{"text": "File Edit", "words": words}], ["edit"])
    best = max(c, key=lambda x: x["score"])
    assert (best["x"], best["y"]) == (70, 10) and best["source"] == "jarvis"


# ---------------- OCR cache TTL ----------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_ocr_cache_ttl():
    clock = Clock()
    cache = jarvis.OcrCache(ttl=3.5, clock=clock)
    cache.put("abc", [{"text": "x"}])
    clock.t += 3.0
    assert cache.get("abc") == [{"text": "x"}]
    assert cache.get("other") is None
    clock.t += 0.6  # 3.6 s after put
    assert cache.get("abc") is None
    assert cache._last is None  # expired text is dropped, not kept around
    assert (cache.hits, cache.misses) == (1, 2)


def test_ocr_cache_keeps_only_latest():
    cache = jarvis.OcrCache(clock=Clock())
    cache.put("a", [1])
    cache.put("b", [2])
    assert cache.get("a") is None and cache.get("b") == [2]


# ---------------- pause rules ----------------

@pytest.fixture
def safe(monkeypatch):
    """Every pause check says 'fine'; tests flip one at a time."""
    flags = {"lockdown": False, "lost": False, "phone": False, "session": False, "windows": []}
    monkeypatch.setattr(jarvis, "_lockdown", lambda: flags["lockdown"])
    monkeypatch.setattr(jarvis, "_lost_mode", lambda: flags["lost"])
    monkeypatch.setattr(jarvis, "_phone_locked", lambda: flags["phone"])
    monkeypatch.setattr(jarvis, "_session_locked", lambda: flags["session"])
    monkeypatch.setattr(jarvis, "_windows", lambda: flags["windows"])
    return flags


@pytest.mark.parametrize("title", [
    "Passwords.kdbx - KeePassXC", "Bitwarden", "1Password", "HDFC Bank NetBanking - Brave",
    "Internet Banking | ICICI Bank", "PayPal: Summary", "Lock screen", "Change your password - Google Account",
    "Sign in - enter password", "onlinesbi.sbi",
])
def test_sensitive_titles(title):
    assert jarvis.title_is_sensitive(title)


@pytest.mark.parametrize("title", [
    "jarvis.py - rose-MCP - Visual Studio Code", "YouTube - Brave", "Terminal", "Inbox (3) - Gmail", "",
])
def test_ordinary_titles(title):
    assert not jarvis.title_is_sensitive(title)


def test_pause_reasons(safe):
    assert jarvis.pause_reason() is None
    for key, words in (("lockdown", "lockdown"), ("lost", "lost-phone"), ("phone", "phone is locked"),
                       ("session", "laptop screen is locked")):
        safe[key] = True
        assert words in jarvis.pause_reason()
        safe[key] = False
    safe["windows"] = [{"title": "Code", "active": True}, {"title": "Vault.kdbx - KeePassXC", "active": False}]
    assert "password manager" in jarvis.pause_reason()  # any open window, not only the active one


def test_phone_lock_only_counts_while_fresh(monkeypatch, tmp_path):
    from rose import fingerprint

    path = tmp_path / "phone_lock.json"
    monkeypatch.setattr(fingerprint, "LOCK_STATE", path)
    path.write_text(json.dumps({"state": "locked", "ts": time.time()}))
    assert jarvis._phone_locked()
    path.write_text(json.dumps({"state": "locked", "ts": time.time() - 3600}))  # stale: unknown
    assert not jarvis._phone_locked()
    path.write_text(json.dumps({"state": "unlocked", "ts": time.time()}))
    assert not jarvis._phone_locked()


def test_real_lockdown_flag_pauses(safe, monkeypatch):
    from rose import config

    config.load_config()  # creates the test ROSE_HOME
    monkeypatch.setattr(jarvis, "_lockdown", lambda: guard.lockdown())
    guard.set_lockdown(True, "test")
    try:
        assert "lockdown" in jarvis.pause_reason()
    finally:
        guard.set_lockdown(False)


# ---------------- the watcher ----------------

class FakeScreen:
    def __init__(self):
        self.frame = _screen()
        self.ocr_calls = 0
        self.text = "Send"

    def grab(self):
        return self.frame

    def ocr(self, png, scale, offset, procs):
        self.ocr_calls += 1
        words = [{"t": self.text, "x0": 500, "y0": 300, "x1": 560, "y1": 320}]
        return [{"text": self.text, "x": 400, "y": 430, "width": 50, "height": 30, "sx": 530, "sy": 310,
                 "words": words}]


@pytest.fixture
def watcher(safe):
    screen, clock = FakeScreen(), Clock()
    j = jarvis.Jarvis(grab=screen.grab, ocr=screen.ocr, clock=clock, windows=lambda: safe["windows"])
    j.start(thread=False)
    yield j, screen, clock, safe
    j.stop()


def _advance(j, clock, dt=0.1):
    clock.t += dt
    return j.tick()


def test_ocr_only_runs_after_a_change_and_settles(watcher):
    j, screen, clock, _ = watcher
    assert j.tick() == jarvis.MOVING_S  # first frame: changed, waiting to settle
    assert screen.ocr_calls == 0 and j.pending_since is not None
    _advance(j, clock)  # same frame: settled -> OCR
    assert screen.ocr_calls == 1 and j.boxes and j.pending_since is None
    for _ in range(5):  # still screen: no more OCR, interval doubles up to 800 ms
        delay = _advance(j, clock)
    assert screen.ocr_calls == 1 and delay == jarvis.IDLE_S
    screen.frame = _with_rect(screen.frame, (300, 300, 700, 340))
    assert _advance(j, clock) == jarvis.MOVING_S  # change: back to 100 ms
    _advance(j, clock)
    assert screen.ocr_calls == 2


def test_constant_motion_still_gets_read(watcher):
    j, screen, clock, _ = watcher
    for i in range(20):
        screen.frame = _with_rect(_screen(), (200 + i * 20, 300, 400 + i * 20, 340))
        _advance(j, clock, 0.1)
    assert screen.ocr_calls >= 1  # SETTLE_MAX_S forces a read during endless motion


def test_digest_cache_reuses_ocr_for_a_returning_frame(watcher):
    j, screen, clock, _ = watcher
    a, b = screen.frame, _with_rect(screen.frame, (300, 300, 700, 340))
    j.tick(); _advance(j, clock)  # read A
    screen.frame = b  # a tooltip flashes up...
    _advance(j, clock)
    screen.frame = a  # ...and is gone before B settled
    _advance(j, clock); _advance(j, clock)  # A settles again within 3.5 s: same digest, cache hit
    assert screen.ocr_calls == 1 and j.cache.hits == 1 and j.boxes


def test_look_returns_cached_text_and_filters(watcher):
    j, screen, clock, _ = watcher
    j.tick(); _advance(j, clock)
    out = j.look()
    assert out["running"] and out["count"] == 1 and out["boxes"][0]["text"] == "Send"
    assert "words" not in out["boxes"][0]
    assert j.look("cancel")["count"] == 0
    assert j.look("send")["count"] == 1
    assert screen.ocr_calls == 1  # look never grabs or OCRs by itself


def test_sensitive_window_pauses_and_forgets(watcher):
    j, screen, clock, flags = watcher
    j.tick(); _advance(j, clock)
    assert j.boxes
    flags["windows"] = [{"title": "Passwords.kdbx - KeePassXC", "active": True}]
    clock.t += jarvis.SAFETY_EVERY
    assert j.tick() == jarvis.SAFETY_EVERY
    assert j.paused and j.boxes == [] and j.cache._last is None
    assert j.look()["paused"] and j.candidates(["send"]) is None
    flags["windows"] = []
    clock.t += jarvis.SAFETY_EVERY
    j.tick(); _advance(j, clock)
    assert not j.paused and j.boxes  # resumes by itself


def test_sensitive_window_appearing_during_ocr_is_discarded(watcher):
    j, screen, clock, flags = watcher

    def ocr_then_bank(*a):
        flags["windows"] = [{"title": "HDFC Bank NetBanking", "active": True}]
        return FakeScreen.ocr(screen, *a)

    j._ocr = ocr_then_bank
    j.tick(); _advance(j, clock)
    assert j.paused and j.boxes == []


def test_lockdown_and_phone_lock_pause(watcher):
    j, screen, clock, flags = watcher
    for key in ("lockdown", "phone"):
        flags[key] = True
        clock.t += jarvis.SAFETY_EVERY
        j.tick()
        assert j.paused
        flags[key] = False


def test_auto_stop_after_idle(watcher):
    j, screen, clock, _ = watcher
    j.tick(); _advance(j, clock)
    clock.t += jarvis.IDLE_STOP_S - 1
    assert j.tick() is not None  # 599 s: still on
    clock.t += 2
    assert j.tick() is None
    assert not j.running and j.boxes == [] and "idle" in j.status()["last_stop"]


def test_reads_keep_it_alive(watcher):
    j, screen, clock, _ = watcher
    j.tick(); _advance(j, clock)
    clock.t += jarvis.IDLE_STOP_S - 10
    j.look()
    clock.t += 20
    assert j.tick() is not None


def test_stop_forgets_everything(watcher):
    j, screen, clock, _ = watcher
    j.tick(); _advance(j, clock)
    assert j.stop() and j.boxes == [] and j.cache._last is None
    assert j.look() == {"running": False, "note": j.look()["note"]}


def test_candidates_and_still_there(watcher, monkeypatch):
    j, screen, clock, flags = watcher
    flags["windows"] = [{"title": "Chat", "active": True, "x": 0, "y": 0, "width": 1280, "height": 720}]
    j.tick(); _advance(j, clock)
    cands, gen = j.candidates(["send"])
    assert [(c["x"], c["y"], c["source"]) for c in cands] == [(530, 310, "jarvis")]
    monkeypatch.setattr(jarvis, "WATCHER", j)
    assert jarvis.still_there(cands[0], ["send"])  # same frame
    screen.text = "Cancel"  # newer frame no longer has it
    screen.frame = _with_rect(screen.frame, (300, 300, 700, 340))
    _advance(j, clock); _advance(j, clock)
    assert not jarvis.still_there(cands[0], ["send"])


def test_nothing_is_written_to_disk(watcher, tmp_path, monkeypatch):
    """Frames and OCR text stay in memory: the watcher never opens a file for writing."""
    import builtins

    real_open = builtins.open
    writes = []

    def spy(file, mode="r", *a, **k):
        if any(m in mode for m in "wax+"):
            writes.append(str(file))
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr(builtins, "open", spy)
    j, screen, clock, _ = watcher
    j.tick(); _advance(j, clock); j.look()
    assert writes == []


# ---------------- pointer integration ----------------

def test_find_on_screen_uses_live_cache_first(watcher, monkeypatch):
    from rose.tools import pointer

    j, screen, clock, _ = watcher
    j.tick(); _advance(j, clock)
    monkeypatch.setattr(jarvis, "WATCHER", j)
    monkeypatch.setattr(pointer, "_tree_candidates", lambda *a, **k: pytest.fail("tree should not run"))
    out = pointer.find_on_screen("Send")
    assert out["found"] == 1 and out["matches"][0]["via"] == "jarvis" and "Jarvis" in out["searched"]


def test_find_on_screen_falls_back_when_jarvis_is_off(monkeypatch):
    from rose.tools import pointer

    monkeypatch.setattr(jarvis, "WATCHER", jarvis.Jarvis())
    monkeypatch.setattr(pointer, "_tree_candidates", lambda *a, **k: [
        {"text": "Send", "source": "tree:push button", "x": 1, "y": 2, "score": 1.05}])
    monkeypatch.setattr(pointer, "_ocr_candidates", lambda *a, **k: ([], "x"))
    assert pointer.find_on_screen("Send")["matches"][0]["via"] == "tree:push button"


# ---------------- guard / logging wiring ----------------

@pytest.fixture
def remote(monkeypatch):
    monkeypatch.setattr(guard, "caller", lambda: "Claude (test)")
    guard.end_grant("test setup")
    guard._rate.clear()
    yield
    guard.end_grant("test teardown")
    guard.set_lockdown(False)


def test_remote_start_always_needs_its_own_approval(remote, settings):
    settings(approval_required_tools=[])
    started = []
    tool = guard.guarded("jarvis_start", lambda monitor=None: started.append(1), read_only=False)
    assert tool()["status"] == "approval_required" and not started
    assert "jarvis_start" in guard.NO_GRANT_TOOLS  # a grant from another approval never covers it


def test_stop_works_in_lockdown_but_start_does_not(remote):
    guard.set_lockdown(True, "test")
    assert guard.guarded("jarvis_stop", lambda: "stopped", read_only=False)() == "stopped"
    with pytest.raises(ToolError):
        guard.guarded("jarvis_start", lambda monitor=None: "on", read_only=False)()


def test_look_is_untrusted_redacted_and_gated():
    from rose import fingerprint

    assert "jarvis_look" in guard.UNTRUSTED_TOOLS
    assert "jarvis_look" in common.REDACT_RESULTS  # the call log keeps only its size
    assert "jarvis_look" in fingerprint.GATED_READS


def test_start_refuses_while_paused(monkeypatch, safe):
    monkeypatch.setattr(common, "session_type", lambda: "x11")
    safe["session"] = True
    with pytest.raises(ToolError, match="Not started"):
        jarvis.jarvis_start()
    assert not jarvis.WATCHER.running


def test_off_by_default():
    assert not jarvis.WATCHER.running
    assert jarvis.jarvis_status() == {"running": False} or not jarvis.jarvis_status()["running"]


def test_look_drops_empty_and_repeated_boxes():
    from rose.jarvis import dedupe_look
    boxes = [{"text": "Explorer", "sx": 31, "sy": 94}, {"text": "Explorer", "sx": 31, "sy": 94},
             {"text": "", "sx": 31, "sy": 93}, {"text": "  ", "sx": 1, "sy": 1},
             {"text": "Explorer", "sx": 175, "sy": 88}, {"text": "File", "sx": 64, "sy": 47}]
    assert [(b["text"], b["sx"]) for b in dedupe_look(boxes)] == [("Explorer", 31), ("Explorer", 175), ("File", 64)]


def test_constant_motion_reads_less_and_less_until_someone_asks(watcher):
    j, screen, clock, _ = watcher
    j.cache.get = lambda digest: None  # every frame differs anyway; never reuse
    reads = []
    for i in range(400):  # 40 s of a frame that never stops changing (a video, a VM)
        screen.frame = _with_rect(_screen(), (100 + (i % 2) * 200, 300, 160 + (i % 2) * 200, 340))
        _advance(j, clock)
        if screen.ocr_calls > len(reads):
            reads.append(clock.t)
    gaps = [round(b - a, 1) for a, b in zip(reads, reads[1:])]
    assert len(reads) <= 8 and max(gaps) >= jarvis.SETTLE_BACKOFF_MAX_S - 0.2  # was a read every 1.5 s: ~26
    before = screen.ocr_calls
    j.wanted = True  # what wait_fresh sets when jarvis_look / a click needs fresh text
    screen.frame = _with_rect(_screen(), (500, 500, 560, 540))
    _advance(j, clock)
    assert screen.ocr_calls == before + 1 and j.settle_max == jarvis.SETTLE_MAX_S
