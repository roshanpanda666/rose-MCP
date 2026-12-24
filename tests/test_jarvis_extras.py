"""Jarvis mode, second part: tree-first reading, the cross-process host, snap trigger, voice onset and barge-in,
"Jarvis stop", the Jarvis hotkey, click verification, fast typing, run_steps, local fast commands, the session
grant and the dashboard status endpoint. Synthetic frames and audio only: no screen, mic or tesseract needed."""

from __future__ import annotations

import array
import importlib.util
import math
import random
import threading
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from rose import clickcheck, fastpath, jarvis, jarvis_ears, jarvis_hotkey, snap
from rose.common import ToolError

RATE = 16000


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def safe(monkeypatch):
    flags = {"windows": [{"title": "Editor", "app": "code", "active": True, "x": 100, "y": 50, "width": 800,
                          "height": 500}]}
    for name in ("_lockdown", "_lost_mode", "_phone_locked", "_session_locked"):
        monkeypatch.setattr(jarvis, name, lambda: False)
    monkeypatch.setattr(jarvis, "_windows", lambda: flags["windows"])
    return flags


def _screen(color=(30, 30, 30), size=(1280, 720)):
    return Image.new("RGB", size, color)


# ---------------- tree first, OCR only without tree text ----------------

class Fake:
    def __init__(self):
        self.frame = _screen()
        self.tree = None
        self.ocr_calls = []
        self.tree_calls = 0

    def grab(self):
        return self.frame

    def tree_fn(self):
        self.tree_calls += 1
        return self.tree

    def ocr(self, gray, scale, offset, procs):
        self.ocr_calls.append((gray.size, offset))
        return [{"text": "Hello", "x": 1, "y": 1, "width": 1, "height": 1, "sx": 10, "sy": 10, "words": []}]


def _watcher(safe, fake, clock):
    j = jarvis.Jarvis(grab=fake.grab, ocr=fake.ocr, clock=clock, windows=lambda: safe["windows"], tree=fake.tree_fn)
    j.start(thread=False)
    return j


def _settle(j, clock):
    j.tick()
    clock.t += 0.1
    j.tick()


def test_tree_text_means_no_ocr(safe):
    fake, clock = Fake(), Clock()
    fake.tree = [{"name": n, "x": 10 * i, "y": 20, "w": 40, "h": 20, "role": "push button", "actionable": True}
                 for i, n in enumerate(["Send", "Cancel", "Attach file", "Subject"])]
    j = _watcher(safe, fake, clock)
    _settle(j, clock)
    assert fake.ocr_calls == [] and j.source == "tree"
    assert [b["text"] for b in j.boxes][:2] == ["Send", "Cancel"]
    cands, _ = j.candidates(["send"], "desktop")
    assert cands[0]["source"].startswith("jarvis-tree") and (cands[0]["x"], cands[0]["y"]) == (0, 20)


def test_no_tree_text_ocrs_only_the_active_window_and_remembers(safe):
    fake, clock = Fake(), Clock()
    fake.tree = [{"name": "", "x": 1, "y": 1}]
    j = _watcher(safe, fake, clock)
    _settle(j, clock)
    assert j.source == "ocr" and fake.ocr_calls == [((1600, 1000), (100, 50))]  # the active window only (small: read at 2x)
    assert fake.tree_calls == 1
    fake.frame = _screen((200, 200, 200))  # a change: this app has no tree text, so no new tree walk
    _settle(j, clock)
    assert fake.tree_calls == 1 and len(fake.ocr_calls) == 2


def test_look_is_instant_compact_and_capped(safe):
    fake, clock = Fake(), Clock()
    j = _watcher(safe, fake, clock)
    _settle(j, clock)
    j.boxes = [{"text": f"line {i} " + "x" * 40, "sx": i, "sy": i, "x": 0, "y": 0, "width": 0, "height": 0}
               for i in range(160)]
    j.pending_since = clock.t  # a change is being read: look must not wait for it
    t0 = time.perf_counter()
    out = j.look()
    assert (time.perf_counter() - t0) < 0.05
    assert out["fresh"] is False and set(out["boxes"][0]) == {"text", "sx", "sy"}
    assert out["more"] > 0 and sum(len(b["text"]) for b in out["boxes"]) <= jarvis.LOOK_CHARS
    assert set(j.look(detail=True)["boxes"][0]) >= {"x", "y", "width", "height"}


# ---------------- cross-process host ----------------

@pytest.fixture
def hosted(monkeypatch, safe):
    from rose.common import session_type  # noqa: F401
    monkeypatch.setattr("rose.common.session_type", lambda: "x11")
    fake = Fake()
    w = jarvis.Jarvis(grab=fake.grab, ocr=fake.ocr, windows=lambda: safe["windows"], tree=lambda: None)
    monkeypatch.setattr(jarvis, "WATCHER", w)
    monkeypatch.setattr("rose.ocr_worker.available", lambda: True)
    monkeypatch.setattr("rose.common.notify_desktop", lambda *a, **k: None)
    assert jarvis.host(ears=False)
    yield w
    w.stop()
    jarvis.unhost()


def test_other_processes_reach_the_watcher_over_the_socket(hosted):
    sock = jarvis._sock_path()
    assert oct(sock.stat().st_mode & 0o777) == "0o600"
    assert jarvis._ask("status")["mode"] == "off"
    out = jarvis._ask("start", source="dashboard")
    assert out["running"] and out["source"] == "dashboard" and hosted.running
    assert jarvis._ask("status")["mode"] == "running"
    with pytest.raises(ToolError, match="starts only from"):
        jarvis._ask("start", source="routine")
    assert "stopped" in jarvis._ask("stop", reason="test")
    assert not hosted.running


def test_a_second_host_is_refused_and_route_uses_the_socket(hosted, monkeypatch):
    srv = jarvis._host["server"]
    jarvis._host["server"] = None  # pretend to be another process
    try:
        assert jarvis.host(ears=False) is False
        assert jarvis._route("status")["running"] is False
    finally:
        jarvis._host["server"] = srv


def test_status_endpoint_for_the_dashboard(hosted):
    path = Path(__file__).resolve().parent.parent / "desktop" / "backend.py"
    spec = importlib.util.spec_from_file_location("rose_desktop_backend", path)
    backend = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backend)
    s = backend.jarvis_status()
    assert s["mode"] == "off" and s["hotkey_config"] == "super+j"
    assert backend.jarvis_start()["source"] == "dashboard"
    assert backend.jarvis_status()["mode"] == "running"
    assert "stopped" in backend.jarvis_stop()


# ---------------- barge-in gate ----------------

def test_gate_pauses_only_a_running_chain_then_resumes_or_cancels():
    clock = Clock()
    g = jarvis.Gate(clock=clock)
    assert not g.pause("talking")  # no chain running: onset does nothing
    g.checkpoint()  # an action: now a chain is running
    assert g.pause("talking") and g.state == "paused"
    threading.Timer(0.05, g.resume).start()
    g.checkpoint(timeout=2)  # waits, then goes on
    g.pause("talking")
    g.cancel("you said to stop")
    with pytest.raises(ToolError, match="you said to stop"):
        g.checkpoint()
    g.checkpoint()  # cancelling stops that chain once, not ROSE forever


def test_gate_resumes_when_nobody_decides():
    g = jarvis.Gate()
    g.checkpoint()
    g.pause("talking")
    g.checkpoint(timeout=0.05)  # no stop heard: just talking, the chain carries on
    assert g.state == "idle"


# ---------------- synthetic audio ----------------

def _pcm(samples) -> bytes:
    return array.array("h", [max(-32767, min(32767, int(v))) for v in samples]).tobytes()


def _silence(s, level=60):
    rnd = random.Random(1)
    return [rnd.gauss(0, level) for _ in range(int(RATE * s))]


def _snap_burst(amp=16000, ms=25):
    rnd = random.Random(2)
    n = int(RATE * ms / 1000)
    return [rnd.gauss(0, amp) * math.exp(-5 * i / n) for i in range(n)]


def _thump(amp=16000, ms=40, hz=90):
    n = int(RATE * ms / 1000)
    return [amp * math.sin(2 * math.pi * hz * i / RATE) * math.exp(-4 * i / n) for i in range(n)]


def _tone(s, amp=5000, hz=220):
    return [amp * math.sin(2 * math.pi * hz * i / RATE) for i in range(int(RATE * s))]


def _feed(det, samples):
    pcm = _pcm(samples)
    return sum(det.feed(pcm[i:i + 3200]) for i in range(0, len(pcm), 3200))


def test_snap_fires_once():
    assert _feed(snap.SnapDetector(), _silence(0.5) + _snap_burst() + _silence(0.6)) == 1


def test_snap_debounce_one_snap_and_its_echo_fire_once():
    det = snap.SnapDetector(debounce_s=1.0)
    assert _feed(det, _silence(0.5) + _snap_burst() + _silence(0.25) + _snap_burst() + _silence(0.5)) == 1
    assert _feed(det, _silence(1.2) + _snap_burst() + _silence(0.3)) == 1  # after the debounce: fires again


def test_desk_thump_speech_and_quiet_never_fire():
    det = snap.SnapDetector()
    assert _feed(det, _silence(0.5) + _thump() + _silence(0.5)) == 0  # dull: not bright enough
    assert _feed(det, _silence(0.3) + _tone(1.0) + _silence(0.5)) == 0  # sustained voice-like sound
    assert _feed(det, _silence(2.0)) == 0


def test_double_snap_mode():
    det = snap.SnapDetector(count=2)
    assert _feed(det, _silence(0.5) + _snap_burst() + _silence(1.5)) == 0
    assert _feed(det, _silence(0.5) + _snap_burst() + _silence(0.3) + _snap_burst() + _silence(0.5)) == 1


def test_voice_onset_fires_once_per_utterance_and_rearms_after_quiet():
    on = snap.VoiceOnset()
    chunks = lambda s: [_pcm(s)[i:i + 1600] for i in range(0, len(_pcm(s)), 1600)]  # noqa: E731
    fired = sum(on.push(c) for c in chunks(_tone(0.6, amp=3000)))
    assert fired == 1
    assert sum(on.push(c) for c in chunks(_silence(0.1) + _tone(0.3, amp=3000))) == 0  # short pause: same utterance
    assert sum(on.push(c) for c in chunks(_silence(0.3) + _tone(0.3, amp=3000))) == 1  # after 200 ms quiet: re-armed


@pytest.mark.parametrize("text,verdict", [
    ("jarvis stop", "stop_jarvis"), ("stop jarvis", "stop_jarvis"), ("wait", "cancel"), ("no don't", "cancel"),
    ("stop", "cancel"), ("hold on", "cancel"), ("no", "cancel"),
    ("continue", "resume"), ("go ahead", "resume"), ("", "resume"), ("[unk]", "resume"),
    # just talking: the grammar recognizer maps chatter onto command words, which must not cancel
    ("[unk] no [unk] [unk] okay", "resume"), ("[unk] [unk] stop [unk] [unk]", "resume"), ("no [unk]", "resume"),
    ("[unk] don't [unk]", "resume"), ("okay [unk] wait [unk] no", "resume"),
])
def test_barge_decision(text, verdict):
    assert snap.decide(text) == verdict
    assert snap.decide("[unk]", default="cancel") == "cancel"


# ---------------- ears: stop phrase, snap, barge-in ----------------

class FakeMic:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.closed = 0

    def read(self, n=3200):
        return self.chunks.pop(0) if self.chunks else b"\0" * 3200

    def close(self):
        self.closed += 1

    def shutdown(self):
        pass


class FakeStopper:
    def __init__(self, hit_at=None):
        self.n, self.hit_at = 0, hit_at

    def feed(self, chunk):
        self.n += 1
        return self.n == self.hit_at

    def reset(self):
        self.n = 0


def _ears(cfg, on, mic, stopper=None, **kw):
    events = {"stop": [], "snap": []}
    e = jarvis_ears.Ears(mic=mic, config=lambda: cfg, jarvis_on=lambda: on["v"], stopper=stopper or FakeStopper(),
                         on_stop=events["stop"].append, on_snap=events["snap"].append, **kw)
    return e, events


def test_stop_phrase_stops_jarvis_and_only_listens_while_jarvis_is_on():
    on = {"v": True}
    e, ev = _ears({"jarvis_stop_phrase": True, "jarvis_barge_in": False}, on, FakeMic([]), FakeStopper(hit_at=3))
    for _ in range(4):
        e.step()
    assert len(ev["stop"]) == 1 and "voice" in ev["stop"][0]
    on["v"] = False  # Jarvis off and no snap trigger: the mic closes, nothing is heard
    e._next_check = 0
    e.step()
    assert e.mic.closed == 1 and not e.listening


def test_stop_phrase_works_while_paused():
    """Paused (e.g. a banking window) still counts as on: the phrase must still stop it."""
    w = jarvis.Jarvis(grab=lambda: None, tree=lambda: None)
    w.running, w.paused = True, "a password manager, banking or lock screen window is open"
    e, ev = _ears({"jarvis_barge_in": False}, {"v": True}, FakeMic([]), FakeStopper(hit_at=1))
    e.jarvis_on = lambda: w.running
    e.step()
    assert len(ev["stop"]) == 1


def test_snap_runs_the_configured_action_only():
    pcm = _pcm(_silence(0.5) + _snap_burst() + _silence(0.5))
    chunks = [pcm[i:i + 3200] for i in range(0, len(pcm), 3200)]
    e, ev = _ears({"snap_enabled": True, "snap_action": "window_maximize"}, {"v": False}, FakeMic(chunks))
    for _ in range(len(chunks)):
        e.step()
    assert ev["snap"] == ["window_maximize"] and ev["stop"] == []


def test_snap_off_by_default_keeps_the_mic_closed():
    e, ev = _ears({}, {"v": False}, FakeMic([b"\1" * 3200]))
    e.step()
    assert not e.listening and ev["snap"] == []


@pytest.mark.parametrize("said,state", [("wait", "cancelled"), ("continue", "idle")])
def test_barge_in_pauses_the_chain_then_follows_what_was_said(said, state, monkeypatch):
    gate = jarvis.Gate()
    gate.checkpoint()  # a chain is running
    voice = _pcm(_tone(0.5, amp=3000))
    chunks = [voice[i:i + 3200] for i in range(0, len(voice), 3200)] + [_pcm(_silence(0.1))] * 20
    monkeypatch.setattr("rose.common._log", lambda *a, **k: None)
    e, ev = _ears({"jarvis_stop_phrase": False, "jarvis_barge_in": True}, {"v": True}, FakeMic(chunks),
                  transcribe=lambda pcm: said, gate=gate)
    for _ in range(3):
        e.step()
    assert e.events["barge_ins"] == 1 and gate.state == state


def test_snap_action_jarvis_toggles(monkeypatch):
    calls = []
    monkeypatch.setattr(jarvis, "running", lambda: bool(calls) and calls[-1] == "start")
    monkeypatch.setattr(jarvis, "start", lambda source, monitor=None: calls.append("start") or {"running": True})
    monkeypatch.setattr(jarvis, "stop", lambda reason="": calls.append("stop") or "stopped")
    assert snap.run_action("jarvis") == "jarvis started" and calls == ["start"]
    assert snap.run_action("jarvis") == "jarvis stopped"
    assert snap.run_action("rm -rf") == "off"  # unknown actions do nothing


# ---------------- hotkey ----------------

def test_hotkey_spec_and_validation():
    assert jarvis_hotkey.spec({}) == "super+j"
    assert jarvis_hotkey.spec({"jarvis_hotkey": "Win+J"}) == "super+j"
    assert jarvis_hotkey.spec({"jarvis_hotkey": "off"}) == ""
    assert jarvis_hotkey.validate("Ctrl+Alt+J") == "ctrl+alt+j"
    with pytest.raises(ValueError):
        jarvis_hotkey.validate("j")
    with pytest.raises(ValueError):
        jarvis_hotkey.validate("hyper+j")
    assert jarvis_hotkey.gtk_accel("super+shift+j") == "<Super><Shift>j"


def test_hotkey_conflicts_with_gnome_bindings():
    gs = {
        ("list-recursively", "org.gnome.shell.keybindings"):
            "org.gnome.shell.keybindings toggle-quick-settings ['<Super>s']\n"
            "org.gnome.shell.keybindings focus-active-notification ['<Super>j', '<Super>n']\n",
        ("get", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings"):
            "['/c0/', '/c1/']",
    }
    custom = {"/c0/": ("<Super>J", "Mine", "rose jarvis toggle"), "/c1/": ("<Super>j", "Notes", "gedit")}

    def run(*args):
        if args[0] == "get" and ":" in args[1]:
            b, n, c = custom[args[1].split(":", 1)[1]]
            return {"binding": f"'{b}'", "name": f"'{n}'", "command": f"'{c}'"}[args[2]]
        return gs.get(args, "")

    hits = jarvis_hotkey.desktop_conflicts("super+j", run=run)
    assert hits == ["org.gnome.shell.keybindings focus-active-notification", "custom shortcut 'Notes'"]
    assert jarvis_hotkey.desktop_conflicts("super+k", run=run) == []


def test_hotkey_regrabs_when_config_changes_and_toggles():
    cfg = {"jarvis_hotkey": "super+j"}
    made = []

    class G:
        def __init__(self, combo, on_press, on_error):
            self.combo, self.on_press, self.stopped = combo, on_press, False
            self.ok = threading.Event()
            made.append(self)

        def start(self):
            self.ok.set()

        def stop(self):
            self.stopped = True

    pressed = []
    hk = jarvis_hotkey.JarvisHotkey(grabber_factory=G, on_press=lambda: pressed.append(1), config=lambda: cfg)
    hk.apply()
    assert [g.combo for g in made] == ["super+j"] and hk.info()["active"]
    hk.apply()
    assert len(made) == 1  # unchanged: no regrab
    cfg["jarvis_hotkey"] = "ctrl+alt+j"
    hk.apply()
    assert made[0].stopped and made[1].combo == "ctrl+alt+j"
    cfg["jarvis_hotkey"] = "off"
    hk.apply()
    assert made[1].stopped and hk.grabber is None
    made[0].on_press()
    time.sleep(0.05)
    assert pressed == [1]


def test_hotkey_toggle_starts_as_user_and_stops(monkeypatch):
    state = {"on": False, "source": None}
    monkeypatch.setattr(jarvis, "running", lambda: state["on"])
    monkeypatch.setattr(jarvis, "start", lambda source, monitor=None: state.update(on=True, source=source))
    monkeypatch.setattr(jarvis, "stop", lambda reason="": state.update(on=False) or "Jarvis mode stopped")
    assert jarvis_hotkey.toggle() == "Jarvis mode on." and state["source"] == "hotkey"
    assert "stopped" in jarvis_hotkey.toggle() and not state["on"]
    assert "hotkey" in jarvis.START_SOURCES


def test_new_config_keys_have_safe_defaults():
    from rose import config
    d = config.DEFAULT_CONFIG
    assert d["snap_enabled"] is False and d["jarvis_hotkey"] == "super+j" and d["jarvis_stop_phrase"] is True
    assert d["fast_commands"] == "jarvis" and d["jarvis_barge_default"] == "resume"


# ---------------- session grant ----------------

def test_running_session_covers_routine_clicks_but_not_sensitive_ones_or_a_locked_phone(monkeypatch, settings):
    from rose import fingerprint
    monkeypatch.setattr(fingerprint, "lost_armed", lambda: False)
    monkeypatch.setattr(fingerprint, "lock_state", lambda: "unlocked")
    monkeypatch.setattr(jarvis, "session_active", lambda max_age=1.0: True)
    assert fingerprint._gate("jarvis_look", {}, "Claude (x)", False, True) is None
    assert fingerprint._gate("click_on_screen", {"target": "File menu"}, "Claude (x)", False, False) is None
    out = fingerprint._gate("click_on_screen", {"target": "Send"}, "Claude (x)", False, False)  # sends: sensitive
    assert out and out["status"] == "approval_required"
    monkeypatch.setattr(fingerprint, "lock_state", lambda: "locked")
    with pytest.raises(ToolError, match="locked"):
        fingerprint._gate("jarvis_look", {}, "Claude (x)", False, True)


def test_session_check_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(jarvis, "running", lambda: calls.append(1) or True)
    jarvis._session_cache[0] = 0.0
    for _ in range(100):
        assert jarvis.session_active()
    assert len(calls) == 1


# ---------------- click verification ----------------

def _label(img, x, y, text="Send"):
    out = img.copy()
    ImageDraw.Draw(out).rectangle((x - 30, y - 12, x + 30, y + 12), fill=(250, 250, 250))
    ImageDraw.Draw(out).text((x - 18, y - 6), text, fill=(0, 0, 0))
    return out


def test_inspect_target_ok_blank_and_obscured():
    a = _label(_screen(), 400, 300)
    assert clickcheck.inspect_target(a, a, 400, 300)["ok"]
    assert "blank" in clickcheck.inspect_target(_screen(), _screen(), 400, 300)["why"]
    covered = a.copy()
    ImageDraw.Draw(covered).rectangle((350, 250, 450, 350), fill=(90, 20, 20))
    assert "changed" in clickcheck.inspect_target(a, covered, 400, 300)["why"]


def test_compare_click_reports_target_body_or_nothing():
    a = _label(_screen(), 400, 300)
    assert clickcheck.compare_click(a, a, 400, 300) == {"changed": False, "target": False, "body": False}
    pressed = a.copy()
    ImageDraw.Draw(pressed).rectangle((370, 288, 430, 312), fill=(60, 120, 250))
    r = clickcheck.compare_click(a, pressed, 400, 300)
    assert r["target"] and not r["body"]
    page = Image.new("RGB", a.size, (240, 240, 240))
    ImageDraw.Draw(page).rectangle((100, 100, 1100, 600), fill=(10, 80, 10))
    assert clickcheck.compare_click(a, page, 400, 300)["body"]
    assert "NOTHING" in clickcheck.effect_note({"changed": False, "target": False, "body": False})


def test_click_cancelled_when_target_moved_or_vanished(monkeypatch):
    from rose.tools import pointer
    monkeypatch.setattr(jarvis, "fast_grab", lambda rect: None)
    monkeypatch.setattr(pointer.screenshot, "_grab_x11", lambda: _label(_screen(), 400, 300))
    # the spot looked different when OCR read it, so it is located again
    seen = pointer._patch((_label(_screen(), 400, 300, "Edit"), (0, 0)), 400, 300, pointer.SEEN_RADIUS)
    monkeypatch.setattr(clickcheck, "relocate_ocr", lambda img, c, t: {"x": c["x"] + 9, "y": c["y"]})
    with pytest.raises(ToolError, match="moved"):
        pointer._verify_target({"text": "Send", "source": "ocr", "x": 400, "y": 300, "seen": seen}, ["send"])
    monkeypatch.setattr(clickcheck, "relocate_ocr", lambda img, c, t: None)
    with pytest.raises(ToolError, match="isn't there"):
        pointer._verify_target({"text": "Send", "source": "ocr", "x": 400, "y": 300, "seen": seen}, ["send"])
    monkeypatch.setattr(clickcheck, "relocate_ocr", lambda img, c, t: {"x": c["x"] + 1, "y": c["y"] - 1})
    pointer._verify_target({"text": "Send", "source": "ocr", "x": 400, "y": 300, "seen": seen}, ["send"])  # rounding: fine
    monkeypatch.setattr(jarvis, "still_there", lambda c, t: False)
    with pytest.raises(ToolError, match="moved"):
        pointer._verify_target({"text": "Send", "source": "jarvis", "x": 400, "y": 300}, ["send"])


# ---------------- fast typing ----------------

@pytest.fixture
def typing(monkeypatch):
    from rose.tools import clipboard
    from rose.tools import input as inp
    ran, clip = [], {"text": "old clip", "targets": "TARGETS\nUTF8_STRING\n"}
    monkeypatch.setattr(inp, "_check", lambda: None)
    monkeypatch.setattr(inp, "_active", lambda: {"id": 1, "title": "Notes", "app": "gedit"})
    monkeypatch.setattr(inp, "run", lambda cmd, **k: ran.append(cmd) or b"")
    monkeypatch.setattr(inp, "session_type", lambda: "x11")
    monkeypatch.setattr(inp, "RESTORE_AFTER_S", 0.0)
    monkeypatch.setattr(clipboard, "clipboard_read", lambda: clip["text"])
    monkeypatch.setattr(clipboard, "clipboard_write", lambda t: clip.update(text=t) or "ok")
    monkeypatch.setattr("shutil.which", lambda n: "/usr/bin/" + n)

    class R:
        def __init__(self, out):
            self.stdout = out

    monkeypatch.setattr("subprocess.run", lambda *a, **k: R(clip["targets"]))
    return inp, ran, clip


def test_short_text_is_typed_fast(typing):
    inp, ran, _ = typing
    msg = inp.type_text("hi there", verify=False)
    assert ran == [["xdotool", "type", "--delay", "2", "--", "hi there"]] and "pasted" not in msg


def test_long_text_is_pasted_and_the_old_clipboard_restored(typing):
    inp, ran, clip = typing
    text = "this is a longer sentence that would type slowly"
    msg = inp.type_text(text, verify=False)
    assert ["xdotool", "key", "--clearmodifiers", "ctrl+v"] in ran and "(pasted)" in msg
    time.sleep(0.1)
    assert clip["text"] == "old clip"


def test_terminals_paste_with_ctrl_shift_v(typing, monkeypatch):
    inp, ran, _ = typing
    monkeypatch.setattr(inp, "_active", lambda: {"id": 1, "title": "~/0x", "app": "com.mitchellh.ghostty"})
    inp.type_text("echo a fairly long command line here", verify=False)
    assert ["xdotool", "key", "--clearmodifiers", "ctrl+shift+v"] in ran


def test_image_on_clipboard_falls_back_to_typing(typing):
    inp, ran, clip = typing
    clip["targets"] = "TARGETS\nimage/png\n"
    inp.type_text("a long sentence with more than twenty chars", verify=False)
    assert ran[0][:2] == ["xdotool", "type"] and clip["text"] == "old clip"


def test_pasted_text_never_enters_clipboard_history():
    from rose.tools import clipboard
    clipboard.mark_transient("my typed message for the chat")
    assert not clipboard.record_clip("my typed message for the chat")
    assert clipboard.record_clip("something the user copied")


# ---------------- run_steps ----------------

class FakeTool:
    def __init__(self, fn):
        self.fn = fn
        self.parameters = {}
        self.description = ""
        self.name = fn.__name__

        class Meta:
            @staticmethod
            def validate_arguments(a):
                return a
        self.fn_metadata = Meta()


@pytest.fixture
def mcp(monkeypatch):
    from rose import server
    done = []
    tools = {
        "focus_window": FakeTool(lambda window: done.append(("focus", window)) or f"Focused {window}"),
        "type_text": FakeTool(lambda text, **k: done.append(("type", text)) or "Typed"),
        "press_keys": FakeTool(lambda keys, **k: (_ for _ in ()).throw(ToolError("Enter needs confirm"))
                               if "Return" in keys else done.append(("keys", keys)) or "Pressed"),
        "click_on_screen": FakeTool(lambda target, **k: {"status": "approval_required", "approval_id": "a1"}),
    }

    class TM:
        def get_tool(self, name):
            return tools.get(name)

    class M:
        _tool_manager = TM()

    monkeypatch.setattr(server, "_MCP", M())
    return server, done


def test_run_steps_runs_in_order_with_per_step_results(mcp):
    server, done = mcp
    out = server.run_steps([{"tool": "focus_window", "args": {"window": "Code"}}, {"wait": 10},
                            {"tool": "type_text", "args": {"text": "hi"}}, {"tool": "press_keys", "args": {"keys": "ctrl+s"}}])
    assert out["done"] == 4 and done == [("focus", "Code"), ("type", "hi"), ("keys", "ctrl+s")]
    assert out["steps"][0]["result"] == "Focused Code"


def test_run_steps_stops_on_failure_and_on_approval(mcp):
    server, done = mcp
    out = server.run_steps([{"tool": "press_keys", "args": {"keys": "Return"}}, {"tool": "type_text", "args": {"text": "x"}}])
    assert out["done"] == 0 and "confirm" in out["steps"][0]["error"] and done == []
    out = server.run_steps([{"tool": "click_on_screen", "args": {"target": "Send"}}, {"tool": "type_text", "args": {"text": "x"}}])
    assert out["steps"][0]["approval"]["status"] == "approval_required" and done == []


def test_run_steps_validates_everything_first(mcp):
    server, done = mcp
    with pytest.raises(ToolError, match="can't run in run_steps"):
        server.run_steps([{"tool": "type_text", "args": {"text": "x"}}, {"tool": "run_command", "args": {}}])
    assert done == []
    with pytest.raises(ToolError, match="At most"):
        server.run_steps([{"wait": 1}] * 13)


# ---------------- local fast commands ----------------

@pytest.mark.parametrize("text,kind,arg", [
    ("open firefox", "open_app", "firefox"), ("please focus code", "focus_window", "code"),
    ("click Sign in", "click", "Sign in"), ("press ctrl+l", "press_keys", "ctrl+l"),
    ("press escape", "press_keys", "Escape"), ("type hello there", "type", "hello there"),
    ("Jarvis stop", "stop_jarvis", ""),
])
def test_fast_commands_parse(text, kind, arg):
    p = fastpath.parse(text)
    assert p["kind"] == kind and p["arg"] == arg


@pytest.mark.parametrize("text", ["click send", "click the delete button", "press enter", "what's on my screen",
                                  "open the pay page", "click submit"])
def test_risky_or_unknown_commands_go_to_the_model(text):
    assert fastpath.parse(text) is None


def test_fast_click_needs_exactly_one_live_match(monkeypatch):
    one = [{"text": "Sign in", "source": "jarvis", "x": 5, "y": 6, "score": 1.0}]
    monkeypatch.setattr(jarvis, "cache_candidates", lambda w, a="auto": one)
    assert fastpath.resolve(fastpath.parse("click sign in"))["cand"]["x"] == 5
    monkeypatch.setattr(jarvis, "cache_candidates", lambda w, a="auto": one + [{**one[0], "x": 500}])
    assert fastpath.resolve(fastpath.parse("click sign in")) is None  # two: the model decides
    monkeypatch.setattr(jarvis, "cache_candidates", lambda w, a="auto": None)
    assert fastpath.resolve(fastpath.parse("click sign in")) is None


def test_partial_speech_locates_early_and_final_reuses_it(monkeypatch):
    rings, lookups = [], []
    monkeypatch.setattr(jarvis, "show_ring", lambda x, y, **k: rings.append((x, y)))
    monkeypatch.setattr(jarvis, "cache_candidates",
                        lambda w, a="auto": lookups.append(w) or [{"text": "Sign in", "source": "jarvis", "x": 5, "y": 6,
                                                                   "score": 1.0}])
    inc = fastpath.Incremental()
    inc.partial("click sign")
    inc.partial("click sign in")
    time.sleep(0.05)
    assert rings == [(5, 6), (5, 6)] or rings[-1] == (5, 6)
    n = len(lookups)
    r = inc.final("click sign in")
    assert r["cand"]["x"] == 5 and len(lookups) == n  # no second lookup
    assert "early_target_ms" in inc.timings


# ---------------- OCR worker (real libtesseract when installed) ----------------

def test_ocr_worker_reads_text_if_available():
    from rose import ocr_worker
    if not ocr_worker.available():
        pytest.skip("libtesseract not installed")
    img = Image.new("L", (360, 80), 255)
    ImageDraw.Draw(img).text((20, 30), "HELLO WORLD", fill=0)
    img = img.resize((1080, 240))
    boxes = jarvis.read_boxes(ocr_worker.worker(11).tsv(img), 1.0, (0, 0))
    assert any("HELLO" in b["text"].upper() for b in boxes)


# ---------------- fast path: windows, URLs, levels, media, timers ----------------

@pytest.mark.parametrize("text,kind,fields", [
    ("set a timer for five minutes", "timer", {"seconds": 300, "label": ""}),
    ("set a five minute timer", "timer", {"seconds": 300}),
    ("timer for a minute and a half", "timer", {"seconds": 90}),
    ("timer for half an hour", "timer", {"seconds": 1800}),
    ("set a timer for 1 hour and 30 minutes for pasta", "timer", {"seconds": 5400, "label": "pasta"}),
    ("remind me in twenty minutes to check the oven", "timer", {"seconds": 1200, "label": "check the oven"}),
    ("volume up", "level", {"setting": "volume", "delta": 10}),
    ("turn the volume down by twenty", "level", {"setting": "volume", "delta": -20}),
    ("turn up the volume", "level", {"setting": "volume", "delta": 10}),
    ("set volume to forty five", "level", {"setting": "volume", "value": 45}),
    ("brightness to seventy percent", "level", {"setting": "brightness", "value": 70}),
    ("dimmer", "level", {"setting": "brightness", "delta": -10}),
    ("mute", "mute", {"on": True}), ("unmute the sound", "mute", {"on": False}),
    ("pause", "media", {"action": "pause"}), ("next song", "media", {"action": "next"}),
    ("stop the music", "media", {"action": "stop"}),
    ("lock the screen", "lock", {}),
    ("go to workspace two", "workspace", {"number": 2}),
    ("move code to workspace 3", "to_workspace", {"number": 3, "window_name": "code"}),
    ("move firefox to monitor two", "to_monitor", {"monitor": 1, "window_name": "firefox"}),
    ("move this to the other monitor", "to_monitor", {"monitor": None, "window_name": "this"}),
    ("maximize", "layout", {"layout": "maximize", "window_name": ""}),
    ("snap code to the left", "layout", {"layout": "left", "window_name": "code"}),
    ("move firefox to the upper right corner", "layout", {"layout": "top_right"}),
    ("tile code and firefox", "tile", {"a": "code", "b": "firefox"}),
    ("open github dot com", "open_url", {"url": "github.com"}),
])
def test_fast_commands_parse_more(text, kind, fields):
    p = fastpath.parse(text)
    assert p is not None and p["kind"] == kind, p
    for k, v in fields.items():
        assert p[k] == v, (k, p)


@pytest.mark.parametrize("text", ["stop", "set volume to banana", "timer for banana", "set volume to 400",
                                  "play some jazz", "open my latest email", "move the meeting to friday"])
def test_unclear_commands_still_go_to_the_model(text):
    assert fastpath.resolve(fastpath.parse(text)) is None


def test_number_and_duration_words():
    assert fastpath.number("forty five") == 45 and fastpath.number("a hundred") == 100
    assert fastpath.number("banana") is None
    assert fastpath.duration("2 minutes and 30 seconds") == 150
    assert fastpath.duration("90s") == 90 and fastpath.duration("five") is None


WINS = [{"id": "0x1", "title": "rose — Visual Studio Code", "app": "code", "active": True,
         "x": 0, "y": 0, "width": 800, "height": 600},
        {"id": "0x2", "title": "GitHub — Mozilla Firefox", "app": "firefox", "active": False,
         "x": 2000, "y": 0, "width": 800, "height": 600}]


def test_window_commands_need_one_window(monkeypatch):
    from rose.tools import apps
    from rose.tools import screenshot
    monkeypatch.setattr(apps, "list_windows", lambda: WINS)
    assert fastpath.resolve(fastpath.parse("snap firefox to the left"))["window"] == "0x2"
    assert fastpath.resolve(fastpath.parse("maximize this"))["window"] == "0x1"  # the active one
    assert fastpath.resolve(fastpath.parse("maximize slack")) is None  # no such window
    monkeypatch.setattr(apps, "list_windows", lambda: WINS + [{**WINS[1], "id": "0x3"}])
    assert fastpath.resolve(fastpath.parse("snap firefox to the left")) is None  # two: the model decides
    monkeypatch.setattr(apps, "list_windows", lambda: WINS)
    r = fastpath.resolve(fastpath.parse("tile code and firefox"))
    assert (r["wa"], r["wb"]) == ("0x1", "0x2")
    assert fastpath.resolve(fastpath.parse("tile code and code")) is None
    mons = [{"index": 0, "x": 0, "y": 0, "width": 1920, "height": 1080},
            {"index": 1, "x": 1920, "y": 0, "width": 1920, "height": 1080}]
    monkeypatch.setattr(screenshot, "monitors", lambda: mons)
    assert fastpath.resolve(fastpath.parse("move firefox to the other monitor"))["monitor"] == 0
    monkeypatch.setattr(screenshot, "monitors", lambda: mons + [{**mons[1], "index": 2, "x": 3840}])
    assert fastpath.resolve(fastpath.parse("move firefox to the other monitor")) is None  # three: ambiguous


def test_known_site_only_when_no_app_or_window(monkeypatch):
    from rose.tools import apps
    monkeypatch.setattr(apps, "_installed_apps", lambda: {"firefox": "Firefox"})
    monkeypatch.setattr(apps, "list_windows", lambda: [])
    assert fastpath.resolve(fastpath.parse("open youtube"))["url"] == "youtube.com"
    assert fastpath.resolve(fastpath.parse("open firefox"))["app"] == "firefox"
    assert fastpath.resolve(fastpath.parse("open frobnicator")) is None
    monkeypatch.setattr(apps, "list_windows", lambda: [{**WINS[1], "title": "YouTube — Firefox", "app": "firefox"}])
    assert fastpath.resolve(fastpath.parse("go to youtube"))["kind"] == "focus_window"


def test_fast_run_calls_the_same_tools(monkeypatch):
    from rose.tools import apps, device, notify, quick
    calls = []
    monkeypatch.setattr(apps, "arrange_window",
                        lambda w, layout, monitor=None: calls.append(("arrange", w, layout)) or "ok")
    monkeypatch.setattr(apps, "open_url", lambda u: calls.append(("url", u)) or "ok")
    monkeypatch.setattr(quick, "nudge", lambda s, d: calls.append(("nudge", s, d)) or "ok")
    monkeypatch.setattr(quick, "set_quick_setting", lambda s, v, **k: calls.append(("set", s, v)) or "ok")
    monkeypatch.setattr(device, "media_control", lambda a, player="": calls.append(("media", a)) or "ok")
    monkeypatch.setattr(notify, "set_timer", lambda minutes=0, seconds=0, label="": calls.append(("timer", seconds, label)) or "ok")
    monkeypatch.setattr(apps, "list_windows", lambda: WINS)
    for t in ["snap code to the right", "open github dot com", "volume down", "set volume to 30", "mute", "next track",
              "set a timer for ten seconds for tea"]:
        fastpath.run(fastpath.resolve(fastpath.parse(t)))
    assert calls == [("arrange", "0x1", "right"), ("url", "github.com"), ("nudge", "volume", -10),
                     ("set", "volume", "30"), ("set", "mute", "on"), ("media", "next"), ("timer", 10, "tea")]


def test_set_timer_schedules_a_user_timer(monkeypatch):
    from rose.tools import notify
    ran = []
    monkeypatch.setattr(notify, "require", lambda *a: None)
    monkeypatch.setattr(notify, "run", lambda cmd, **k: ran.append(cmd) or b"")
    out = notify.set_timer(minutes=1, seconds=30, label="tea; rm -rf ~")
    cmd = ran[0]
    assert cmd[:3] == ["systemd-run", "--user", "--collect"] and "--on-active=90s" in cmd
    assert "'⏰ tea; rm -rf ~'" in cmd[-1]  # label is quoted for the shell, never run
    assert "1 min 30 s" in out
    with pytest.raises(ToolError):
        notify.set_timer(seconds=0)


def test_run_steps_accepts_whole_task_tools(mcp):
    server, _ = mcp
    for name in ("open_url", "arrange_window", "tile_windows", "set_quick_setting", "media_control", "set_timer"):
        assert name in server.STEP_TOOLS
