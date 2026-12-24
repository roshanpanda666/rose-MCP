"""The kept-open phone helper (rose/phone_fast.py) and the tools on top of it. A small local script stands in for the
helper; no adb and no phone."""

from __future__ import annotations

import sys
import time
import zlib
from types import SimpleNamespace

import pytest

from rose import phone_fast as F
from rose.common import ToolError
from rose.tools import phone as P
from rose.tools import phone_actions as A
from rose.tools import phone_macros as M

HELPER = r'''
import sys
out = sys.stdout.buffer
def send(status, body=b""):
    data = b"%s %d\n" % (status.encode(), len(body)) + body
    for i in range(0, len(data), 7):   # in pieces, like a network
        out.write(data[i:i+7]); out.flush()
send("OK", b"ready")
for line in sys.stdin:
    line = line.strip()
    open(sys.argv[1], "a").write(line + "\n")
    if line == "awake": send("LOCKED", b"the phone is locked")
    elif line.startswith("tap 13 "): sys.exit()
    elif line.startswith("tapnode"): send("STALE", b"moved")
    elif line.startswith("settle"): send("ERR", b"broken")
    elif line.startswith("shot"): send("OK", b"100 200\n\xff\xd8\x00\n\n" + bytes(range(256)))
    else: send("OK", b"7\t1\n<x/>")
'''


@pytest.fixture
def helper(monkeypatch, tmp_path):
    """Starts the stand-in helper; .sent() is what it was told, .starts how often it was started."""
    script, log = tmp_path / "helper.py", tmp_path / "sent"
    script.write_text(HELPER)
    state = SimpleNamespace(starts=0, sent=lambda: log.read_text().split("\n")[:-1] if log.exists() else [])

    def start():
        state.starts += 1
        link = F._Link([sys.executable, str(script), str(log)])
        assert link.answer(10) == ("OK", b"ready")
        return link

    monkeypatch.setattr(F, "_start", start)
    yield state
    F._drop()


def _node(text="", desc="", y=100, clickable=True):
    return (f'<node text="{text}" content-desc="{desc}" class="a.Button" package="app"'
            f'{" clickable=" + chr(34) + "true" + chr(34) if clickable else ""} bounds="[0,{y - 10}][100,{y + 10}]"></node>')


def _xml(*nodes):
    return "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy>" + "".join(nodes) + "</hierarchy>"


@pytest.fixture
def screens(monkeypatch):
    """Fast reads return these screens one after another (the last one stays); taps are recorded."""
    s = SimpleNamespace(xml=[], taps=[], stale=0, asked=[])

    def ui_xml(wake=False, after=-1, wait_ms=0, quiet_ms=0, max_ms=0):
        s.asked.append((wake, after))
        s.still = (quiet_ms, max_ms)
        return len(s.asked), s.xml.pop(0) if len(s.xml) > 1 else s.xml[0]

    def tap_node(x, y, label):
        if s.stale:
            s.stale -= 1
            raise F.Stale
        s.taps.append((x, y, label))

    monkeypatch.setattr(F, "ui_xml", ui_xml)
    monkeypatch.setattr(F, "tap_node", tap_node)
    monkeypatch.setattr(P, "_adb", lambda *a, **k: pytest.fail(f"adb used: {a}"))
    return s


# ---------------- the link ----------------

def test_one_process_for_many_commands(helper):
    assert F.ui_xml() == (7, "<x/>")
    assert F.shot(1024) == (100, 200, b"\xff\xd8\x00\n\n" + bytes(range(256)))
    F.tap(1, 2)
    assert helper.starts == 1 and helper.sent()[-1] == "tap 1 2"


def test_compressed_screen_reads(monkeypatch):
    xml = '<node text="Größe &amp; Speicher"/>'
    monkeypatch.setattr(F, "_ask", lambda *a, **k: zlib.compress(f"12\t1\n{xml}".encode()))
    assert F.ui_xml() == (12, xml)
    monkeypatch.setattr(F, "_ask", lambda *a, **k: zlib.compress(b"12\t1\n<x/>")[:-6])
    with pytest.raises(F.Unavailable):  # the caller then reads the old way
        F.ui_xml()


def test_a_tap_is_never_sent_twice(helper):
    with pytest.raises(ToolError, match="may or may not"):
        F.tap(13, 5)  # the helper dies on it
    assert helper.sent() == ["tap 13 5"] and helper.starts == 1
    F.tap(1, 1)  # the next call starts a new one
    assert helper.starts == 2


def test_a_read_is_retried_on_a_new_link(helper):
    F.ui_xml()
    F._link.p.kill()
    F._link.p.wait()
    assert F.ui_xml()[0] == 7 and helper.starts == 2


def test_dead_link_is_noticed_before_a_tap(helper, monkeypatch):
    """The phone left the network while nothing was sent: the tap goes out once, on a new link."""
    F.ui_xml()
    F._link.p.send_signal(19)  # SIGSTOP: connected, but silent
    monkeypatch.setattr(F, "CHECK_S", 0.2)
    F._link.used -= F.CHECK_AFTER_S + 1
    F.tap(4, 4)
    assert helper.starts == 2 and helper.sent().count("tap 4 4") == 1


def test_off_in_config(helper, settings):
    settings(phone_fast=False)
    with pytest.raises(F.Unavailable):
        F.ui_xml()
    assert helper.starts == 0


def test_failed_start_is_not_tried_again_at_once(monkeypatch):
    tries = []
    monkeypatch.setattr(F, "_start", lambda: tries.append(1) or (_ for _ in ()).throw(F.Unavailable("no phone")))
    for _ in range(3):
        with pytest.raises(F.Unavailable):
            F.tap(1, 1)
    assert len(tries) == 1


def test_label_survives_the_trip(helper):
    import base64
    with pytest.raises(F.Stale):
        F.tap_node(5, 6, "Größe 👍\nx")
    cmd, x, y, label = helper.sent()[-1].split()
    assert (cmd, x, y, base64.b64decode(label).decode()) == ("tapnode", "5", "6", "Größe 👍\nx")


# ---------------- tools on top ----------------

def test_a_read_right_after_starting_an_app_waits_for_it(screens, monkeypatch):
    screens.xml = [_xml(_node("Storage"))]
    A.phone_click_text("storage")
    assert screens.still == A.QUICK
    F.acted(launch=True)
    A.phone_click_text("storage")
    assert screens.still == A.CALM


def test_plain_adb_actions_are_noted(monkeypatch):
    monkeypatch.setattr(P, "require", lambda *a: "adb")
    monkeypatch.setattr(P, "_server_started", True)
    monkeypatch.setattr(P, "_pick_serial", lambda: "x")
    monkeypatch.setattr(P.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=b"", stderr=b""))
    for script, acts, launches in (("dumpsys window", 0, 0), ("input swipe 1 2 3 4", 1, 0), ("am start -a x", 1, 1),
                                   ("c=$(cmd package resolve-activity x); am start -n $c", 1, 1)):
        monkeypatch.setattr(F, "_acted", None)
        monkeypatch.setattr(F, "_launched", float("-inf"))
        P._adb("shell", script)
        assert (F._acted_ms() >= 0, F.just_launched()) == (bool(acts), bool(launches))


def test_a_label_that_shows_late_is_still_found(screens):
    screens.xml = [_xml(_node("Loading")), _xml(_node("Storage", y=300))]
    A.phone_click_text("storage")
    assert screens.taps == [(50, 300, "Storage")] and screens.still == A.CALM


def test_click_text_taps_what_it_read(screens):
    screens.xml = [_xml(_node("Storage", y=300))]
    assert A.phone_click_text("storage") == "Tapped 'Storage' on the phone."
    assert screens.taps == [(50, 300, "Storage")] and screens.asked == [(True, -1)]


def test_click_text_reads_again_when_the_element_moved(screens):
    screens.xml, screens.stale = [_xml(_node("Storage", y=300)), _xml(_node("Storage", y=500))], 1
    A.phone_click_text("storage")
    assert screens.taps == [(50, 500, "Storage")]


def test_click_text_send_still_needs_confirm(screens):
    screens.xml = [_xml(_node(desc="Send"))]
    with pytest.raises(ToolError, match="confirm=true"):
        A.phone_click_text("send")
    assert not screens.taps


@pytest.mark.parametrize("args", [{"pick": 2}, {"pick": 1, "confirm": True}])
def test_a_pick_or_a_yes_is_not_carried_to_a_new_screen(screens, args):
    screens.xml, screens.stale = [_xml(_node("Send", y=100), _node("Send", y=200))], 1
    with pytest.raises(ToolError, match="nothing was tapped" if args.get("confirm") else "nothing was tapped|confirm"):
        A.phone_click_text("send", **args)
    assert not screens.taps


def test_moving_forever_taps_nothing(screens):
    screens.xml, screens.stale = [_xml(_node("Storage"))], 99
    with pytest.raises(ToolError, match="nothing was tapped"):
        A.phone_click_text("storage")
    assert not screens.taps


def test_locked_phone_is_refused_without_trying_the_old_path(monkeypatch):
    monkeypatch.setattr(F, "_ask", lambda *a, **k: (_ for _ in ()).throw(F.Locked("x")))
    monkeypatch.setattr(F, "running", lambda: True)
    monkeypatch.setattr(P, "_adb", lambda *a, **k: pytest.fail("adb used"))
    for call in (A.phone_ui_list, lambda: A.phone_click_text("OK"), A._awake):
        with pytest.raises(ToolError, match="phone is locked"):
            call()


def test_without_the_helper_the_old_path_runs(monkeypatch):
    calls = []

    def adb(*a, **k):
        calls.append(a)
        return _xml(_node("Storage", y=300)) if "uiautomator" in a else "isKeyguardShowing=false"

    monkeypatch.setattr(P, "_adb", adb)
    assert A.phone_click_text("Storage") == "Tapped 'Storage' on the phone."
    assert calls[-1] == ("shell", "input tap 50 300")
    assert P.phone_tap(3, 4, coords="phone") and calls[-1] == ("shell", "input tap 3 4")


def test_wait_reads_again_only_after_a_change(screens):
    screens.xml = [_xml(_node("Loading")), _xml(_node("Loading")), _xml(_node("Done"))]
    assert A._wait_ui(lambda ns: ns[0]["text"] == "Done", 5, A.QUICK)
    assert [after for _, after in screens.asked] == [-1, 1, 2]


def test_wait_falls_back_when_the_helper_goes_away(monkeypatch):
    monkeypatch.setattr(A, "_ui", lambda: [{"text": "Done"}])
    assert A._wait_ui(lambda ns: ns[0]["text"] == "Done", 5, A.QUICK)


def test_saving_never_uses_the_fast_reader(monkeypatch):
    """Share and save steps keep the slow reads and the plain tap they were tested with."""
    for name in ("ui_xml", "tap_node", "tap", "settle"):
        monkeypatch.setattr(F, name, lambda *a, **k: pytest.fail("fast path used"))
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    shell = []
    monkeypatch.setattr(P, "_shell", lambda *a, **k: shell.append(a) or "")
    monkeypatch.setattr(P, "_adb", lambda *a, **k: "")
    monkeypatch.setattr(A, "_ui", lambda: [{"text": "Save", "desc": "", "id": "save", "pkg": M.PKG[p], "cls": "",
                                            "clickable": True, "x": 7, "y": 8} for p in ("contacts", "keep")])
    M.phone_macro("add_contact", confirm=True, who="Sam", value="+15550100")
    M.phone_macro("quick_note", confirm=True, text="x")
    assert shell.count(("input", "tap", "7", "8")) >= 2


# ---------------- sending and calling with fast reads ----------------

def _wa(cls_id, text="", desc="", y=100):
    return (f'<node text="{text}" content-desc="{desc}" resource-id="com.whatsapp:id/{cls_id}" class="android.view.View" '
            f'package="com.whatsapp" clickable="true" bounds="[100,{y - 20}][300,{y + 20}]"></node>')


def _wa_chat(name, box="", notes=(), video=False):
    nodes = [_wa("conversation_contact_name", name), _wa("entry", box or "Message", y=2200)]
    nodes += [_wa("main_layout", desc=d, y=500 + 200 * i) for i, d in enumerate(notes)]
    if box:
        nodes.append(_wa("send", desc="Send", y=2300))
    if video:
        nodes.append(_wa("video", desc="Video call", y=150))
    return _xml(*nodes)


def _note(t, secs=3, state="read"):
    lt = time.localtime(t)
    return f"You, audio message, {secs} seconds, {lt.tm_hour % 12 or 12}:{lt.tm_min:02d}\u202f{'pm' if lt.tm_hour > 11 else 'am'}, {state}"


class Phone:
    """A pretend phone with its own clock: `scene(seconds since the first command)` -> (activity in front, screen)."""

    def __init__(self, monkeypatch, scene):
        self.now, self.t0, self.scene, self.shell, self.taps, self.reads = 1000.0, None, scene, [], [], 0
        monkeypatch.setattr(time, "monotonic", lambda: self.now)
        monkeypatch.setattr(time, "sleep", self.sleep)
        monkeypatch.setattr(F, "ui_xml", self.ui_xml)
        monkeypatch.setattr(F, "tap_node", self.tap_node)
        monkeypatch.setattr(A, "_awake", lambda: None)
        monkeypatch.setattr(A, "_ui", lambda: pytest.fail("slow read used"))
        monkeypatch.setattr(P, "_shell", self.run)
        monkeypatch.setattr(P, "_adb", self.adb)

    def sleep(self, s):
        self.now += s

    def at(self):
        return self.scene(self, self.now - (self.t0 or self.now))

    def ui_xml(self, wake=False, after=-1, wait_ms=0, quiet_ms=0, max_ms=0):
        self.now += 0.3 + quiet_ms / 1000
        self.reads += 1
        return self.reads, self.at()[1]

    def tap_node(self, x, y, label):
        self.now += 0.05
        self.taps.append(label)

    def run(self, *a, **k):
        self.t0 = self.t0 or self.now
        self.shell.append(a)
        return ""

    def adb(self, *a, **k):
        self.now += 0.08
        if "topResumedActivity" in a[1]:
            return f"topResumedActivity=ActivityRecord{{1 u0 {self.at()[0]} t1}}"
        return self.at()[0]

    def opened(self):
        return [i for i, a in enumerate(self.shell) if "android.intent.action.VIEW" in a]


CHAT, LOCK, LIST = "com.whatsapp/.Conversation", "com.whatsapp/.authentication.AppAuthenticationActivity", \
    "com.whatsapp/.home.ui.HomeActivity"


@pytest.fixture
def me(monkeypatch):
    from rose import whatsapp_autoreply as W
    from rose.tools import phone_guard as G
    noted = []
    monkeypatch.setattr(W, "inbox_group", lambda who: None)
    monkeypatch.setattr(W, "inbox_contact", lambda who: ("Sam Lee", "+15550100"))
    monkeypatch.setattr(W, "note_sent", lambda *a: noted.append(a))
    monkeypatch.setattr(A, "_start_render", lambda text: SimpleNamespace(result=lambda: b"OGG"))  # no worker thread
    monkeypatch.setattr(G, "_push_audio", lambda data, ext="mp3": "content://media/external/audio/media/7")
    return noted


def test_voice_note_is_seen_after_whatsapps_app_lock(monkeypatch, me):
    """2026-12-24 14:13: the chat showed for a second, then WhatsApp's fingerprint lock covered it, and after the lock
    the chat list came up. The note had been sent, but ROSE said it couldn't see it."""
    sent = _note(time.time())

    def scene(ph, s):
        if len(ph.opened()) and s > 4:
            return CHAT, _wa_chat("Sam Lee (You)", notes=[_note(time.time() - 7200), sent])
        return (LOCK, _xml(_wa("lock", "Unlock"))) if s < 4 else (LIST, _xml(_wa("row", "Someone else")))

    ph = Phone(monkeypatch, scene)
    msg = A.phone_voice_note("Sam", "hi", confirm=True)
    assert msg.startswith("Sent Sam Lee") and me and "Took" in msg
    assert len(ph.opened()) == 1 and ph.taps == []  # opened the chat once, pressed nothing
    assert sum("android.intent.action.SEND" in a for a in ph.shell) == 1


def test_voice_note_behind_a_lock_nobody_opens(monkeypatch, me):
    ph = Phone(monkeypatch, lambda ph, s: (LOCK, _xml(_wa("lock", "Unlock"))))
    msg = A.phone_voice_note("Sam", "hi", confirm=True)
    assert "fingerprint lock" in msg and "Don't send it again" in msg and me == []
    assert ph.opened() == [] and ph.taps == [] and ph.now - 1000 < 40


def test_voice_note_is_seen_when_the_user_left_whatsapp(monkeypatch, me):
    def scene(ph, s):
        if ph.opened():
            return CHAT, _wa_chat("Sam Lee", notes=[_note(time.time(), state="delivered")])
        return "com.example.notes/.Main", _xml(_node("Send"))

    ph = Phone(monkeypatch, scene)
    assert A.phone_voice_note("Sam", "hi", confirm=True).startswith("Sent ")
    assert len(ph.opened()) == 1 and ph.taps == []


def test_a_note_from_a_moment_ago_is_not_taken_for_the_new_one(monkeypatch, me):
    old = _note(time.time())
    ph = Phone(monkeypatch, lambda ph, s: (CHAT, _wa_chat("Sam Lee", notes=[old])))
    assert A.phone_voice_note("Sam", "one", confirm=True).startswith("Sent ")
    assert "couldn't see it" in A.phone_voice_note("Sam", "two", confirm=True)  # still only one on screen
    ph.scene = lambda ph, s: (CHAT, _wa_chat("Sam Lee", notes=[old, old, old]))
    assert A.phone_voice_note("Sam", "three", confirm=True).startswith("Sent ")


def test_message_waits_for_the_right_chat(monkeypatch, me):
    """A quick read can still show the chat from before, even with the same text in its box."""
    seen = []

    def scene(ph, s):
        who = "Someone Else" if s < 1.5 else "Sam Lee"
        seen.append(who)
        return CHAT, _wa_chat(who, box="ok")

    ph = Phone(monkeypatch, scene)
    msg = A.phone_message("Sam", "ok", confirm=True)
    assert seen[0] == "Someone Else" and seen[-1] == "Sam Lee" and ph.taps == ["Send"]
    assert "Took" in msg and ph.now - 1000 < 3


def test_message_waits_for_its_own_text(monkeypatch, me):
    ph = Phone(monkeypatch, lambda ph, s: (CHAT, _wa_chat("Sam Lee", box="old draft" if s < 1.5 else "on  my way")))
    A.phone_message("Sam", "on my way", confirm=True)
    assert ph.taps == ["Send"] and ph.now - 1000 > 1.5


def test_message_to_a_chat_with_another_title_still_goes_on_a_calm_screen(monkeypatch, me):
    ph = Phone(monkeypatch, lambda ph, s: (CHAT, _wa_chat("+1 555 0100", box="hi")))
    assert A.phone_message("Sam", "hi", confirm=True).startswith("Sent to Sam Lee")
    assert ph.taps == ["Send"] and ph.now - 1000 > A.CHECKED_S


def test_message_after_whatsapps_app_lock(monkeypatch, me):
    def scene(ph, s):
        if s < 20:
            return LOCK, _xml(_wa("lock", "Unlock"))
        return (CHAT, _wa_chat("Sam Lee", box="hi")) if len(ph.opened()) > 1 else (LIST, _xml(_wa("row", "x")))

    ph = Phone(monkeypatch, scene)
    assert A.phone_message("Sam", "hi", confirm=True).startswith("Sent to") and ph.taps == ["Send"]
    ph2 = Phone(monkeypatch, lambda ph, s: (LOCK, _xml(_wa("lock", "Unlock"))))
    with pytest.raises(ToolError, match="fingerprint lock.*Nothing was sent"):
        A.phone_message("Sam", "hi", confirm=True)
    assert ph2.taps == []


def test_call_returns_as_soon_as_it_starts(monkeypatch, me):
    monkeypatch.setattr(A, "_resolve", lambda who: ("Sam Lee", "+15550100"))
    ph = Phone(monkeypatch, lambda ph, s: ("mCallState=2" if s > 0.7 else "mCallState=0", ""))
    msg = A.phone_call("Sam", confirm=True)
    assert msg.startswith("Calling Sam Lee") and "Took" in msg and ph.now - 1000 < 1.2
    assert [a[3] for a in ph.shell] == ["android.intent.action.CALL"]
    ph = Phone(monkeypatch, lambda ph, s: ("mCallState=0", ""))
    assert "no call started" in A.phone_call("Sam", confirm=True) and len(ph.shell) == 1


def test_video_call_only_in_the_right_chat_and_once(monkeypatch, me):
    who = []

    def scene(ph, s):
        who.append("Someone Else" if s < 1 else "Sam Lee")
        return CHAT, _wa_chat(who[-1], video=True)

    ph = Phone(monkeypatch, scene)
    assert M.phone_macro("video_call", who="Sam", confirm=True).startswith("Video calling Sam Lee")
    assert who[0] == "Someone Else" and ph.taps == ["Video call"]  # not a second time while the chat still shows


def test_enter_keeps_the_old_route(monkeypatch):
    fast, shell = [], []
    monkeypatch.setattr(F, "key", fast.append)
    monkeypatch.setattr(P, "_shell", lambda *a, **k: shell.append(a))
    P.phone_key("back")
    P.phone_key("enter", confirm=True)
    assert fast == [4] and shell == [("input", "keyevent", "KEYCODE_ENTER")]


def test_screenshot_maps_back_to_phone_pixels(monkeypatch):
    from io import BytesIO

    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", (460, 1024)).save(buf, "JPEG")
    monkeypatch.setattr(F, "shot", lambda side, quality=75: (1084, 2412, buf.getvalue()))
    text, _ = P.phone_screenshot(include_image=True)
    assert "1084x2412" in text and "460x1024" in text
    assert P._to_phone(230, 512, "screenshot") == (542, 1207)


def test_second_link_showing_up_does_not_fail_the_call(monkeypatch):
    serials, ran = iter([None, "a:5555"]), []

    def run(cmd, **k):
        ran.append(cmd)
        ok = "-s" in cmd
        return SimpleNamespace(returncode=0 if ok else 1, stdout=b"done" if ok else b"",
                               stderr=b"" if ok else b"adb: more than one device/emulator")

    monkeypatch.setattr(P, "require", lambda *a: "adb")
    monkeypatch.setattr(P, "_server_started", True)
    monkeypatch.setattr(P, "_pick_serial", lambda: next(serials))
    monkeypatch.setattr(P.subprocess, "run", run)
    assert P._shell("true") == "done" and len(ran) == 2


def test_slow_dump_ends_a_reader_held_by_another_rose_process(monkeypatch):
    dumps, killed = iter(["Killed", _xml(_node("Hi"))]), []
    monkeypatch.setattr(P, "_adb", lambda *a, **k: next(dumps) if "uiautomator" in a else killed.append(a) or "ended")
    assert "Hi" in A._uiautomator_dump() and len(killed) == 1
