"""Phone actions: contact resolution, confirm gates, WhatsApp read-back before/after Send."""

from __future__ import annotations

import time as time_mod  # A.time.sleep is patched in tests; the clock itself is real

import pytest

from rose.common import ToolError
from rose.tools import phone_actions as A

CONTACTS = {
    "Rahul Sharma": {"name": "Rahul Sharma", "numbers": ["+919876543210"], "primary": ""},
    "Rahul Office": {"name": "Rahul Office", "numbers": ["+911234567890"], "primary": ""},
    "Mom": {"name": "Mom", "numbers": ["+919000000001", "+919000000002"], "primary": "+919000000002"},
    "Priya": {"name": "Priya", "numbers": ["+919111111111", "+919222222222"], "primary": ""},
    "Prachi's Dad": {"name": "Prachi's Dad", "numbers": ["+919333333333"], "primary": ""},
}


@pytest.fixture
def ph(monkeypatch):
    monkeypatch.setattr(A, "_contacts", lambda: CONTACTS)
    monkeypatch.setattr(A, "_awake", lambda: None)
    monkeypatch.setattr(A.time, "sleep", lambda s: None)
    shell = []
    monkeypatch.setattr(A.phone, "_shell", lambda *a, **k: shell.append(a) or "")
    monkeypatch.setattr(A.phone, "_adb", lambda *a, **k: "mCallState=2")
    return shell


def test_number_normalising():
    assert A._norm_number("098765 43210") == "+919876543210"
    assert A._norm_number("+1 (415) 555-0100") == "+14155550100"


def test_resolve(ph):
    assert A._resolve("mom") == ("Mom", "+919000000002")
    with pytest.raises(ToolError, match="Several contacts"):
        A._resolve("rahul")
    assert A._resolve("rahul sharma")[1] == "+919876543210"
    with pytest.raises(ToolError, match="several numbers"):
        A._resolve("priya")
    with pytest.raises(ToolError, match="No contact"):
        A._resolve("zzz qqq")


def test_similar_name_is_never_sent_to(ph, monkeypatch):
    """2026-12-07 regression: "Prachi's wedding" (a group) went to the contact "Prachi's Dad"."""
    from rose import whatsapp_autoreply as W
    monkeypatch.setattr(W, "inbox_group", lambda who: None)
    monkeypatch.setattr(W, "inbox_contact", lambda who: None)
    with pytest.raises(ToolError, match="Similar names: Prachi's Dad"):
        A._resolve("Prachi's wedding")
    with pytest.raises(ToolError, match="No contact named"):
        A.phone_message("Prachi's wedding", "gift ideas", confirm=True)
    assert ph == []                                                       # nothing opened on the phone
    assert A._resolve("prachi's dad")[0] == "Prachi's Dad"
    assert [p["name"] for p in A.phone_contacts("Prachi's wedding")] == ["Prachi's Dad"]  # search stays fuzzy


def test_group_is_refused(ph, monkeypatch):
    from rose import whatsapp_autoreply as W
    monkeypatch.setattr(W, "inbox_group", lambda who: "Prachi's wedding")
    with pytest.raises(ToolError, match="is a WhatsApp group"):
        A.phone_message("Prachi's wedding", "gift ideas", confirm=True)
    assert ph == []


def test_call_needs_confirm_then_calls(ph):
    with pytest.raises(ToolError, match="confirm=true"):
        A.phone_call("mom")
    assert "Calling Mom" in A.phone_call("mom", confirm=True)
    assert ph[-1] == ("am", "start", "-a", "android.intent.action.CALL", "-d", "tel:+919000000002")


def _screen(box_text, sent=False):
    nodes = [{"text": box_text, "desc": "", "id": "com.whatsapp:id/entry", "cls": "EditText", "clickable": True,
              "pkg": "com.whatsapp", "x": 300, "y": 2200},
             {"text": "", "desc": "Send", "id": "com.whatsapp:id/send", "cls": "ImageButton", "clickable": True,
              "pkg": "com.whatsapp", "x": 1000, "y": 2200}]
    if sent:
        nodes.append({"text": "on my way", "desc": "", "id": "com.whatsapp:id/message_text", "cls": "TextView",
                      "clickable": False, "pkg": "com.whatsapp", "x": 700, "y": 1800})
    return nodes


def test_whatsapp_sends_after_readback(ph, monkeypatch):
    screens = iter([_screen("on my way"), _screen("", sent=True)])
    monkeypatch.setattr(A, "_ui", lambda: next(screens))
    msg = A.phone_message("rahul sharma", "on my way", confirm=True)
    assert "Sent to Rahul Sharma" in msg
    assert ph[0][:4] == ("am", "start", "-a", "android.intent.action.VIEW")
    assert "phone=919876543210&text=on%20my%20way" in ph[0][5]
    assert ph[-1] == ("input", "tap", "1000", "2200")


def test_whatsapp_sends_even_when_box_differs(ph, monkeypatch):
    screens = iter([_screen(""), _screen("", sent=True)])  # box not filled yet (e.g. during a call)
    monkeypatch.setattr(A, "_ui", lambda: next(screens))
    assert "Sent to Rahul Sharma" in A.phone_message("rahul sharma", "on my way", confirm=True)
    assert ph[-1] == ("input", "tap", "1000", "2200")


def test_click_text_send_needs_confirm(ph, monkeypatch):
    monkeypatch.setattr(A, "_ui", lambda: _screen(""))
    with pytest.raises(ToolError, match="confirm=true"):
        A.phone_click_text("send")
    assert "Tapped 'Send'" in A.phone_click_text("send", confirm=True)


def test_whatsapp_sends_when_box_missing(ph, monkeypatch):
    monkeypatch.setattr(A, "_ui", lambda: _screen("on my way")[1:])  # Send button but no message box
    A.phone_message("rahul sharma", "on my way", confirm=True)
    assert ("input", "tap", "1000", "2200") in ph


def test_click_text_and_list_refuse_when_locked(ph, monkeypatch):
    def locked():
        raise ToolError("The phone is locked. Unlock it first, then ask again.")
    monkeypatch.setattr(A, "_awake", locked)
    monkeypatch.setattr(A, "_ui", lambda: _screen(""))
    for call in (lambda: A.phone_click_text("send", confirm=True), A.phone_ui_list):
        with pytest.raises(ToolError, match="locked"):
            call()
    assert not any(c[:2] == ("input", "tap") for c in ph)


# ---------------- WhatsApp voice note ----------------

@pytest.fixture
def vn(ph, monkeypatch):
    from rose import whatsapp_autoreply as W
    from rose.tools import phone_guard as G
    monkeypatch.setattr(W, "inbox_group", lambda who: None)
    monkeypatch.setattr(W, "inbox_contact", lambda who: None)
    noted, made = [], []
    monkeypatch.setattr(W, "note_sent", lambda *a: noted.append(a))
    monkeypatch.setattr(A, "_kokoro", lambda text: made.append(text) or b"WAV")
    monkeypatch.setattr(G, "_to_opus", lambda audio: b"OGG")
    monkeypatch.setattr(G, "_push_audio", lambda data, ext="mp3": "content://media/external/audio/media/7")
    return ph, noted, made


def _chat(name, desc):
    return [{"text": name, "desc": name, "id": "com.whatsapp:id/conversation_contact_name", "cls": "TextView",
             "clickable": False, "pkg": "com.whatsapp", "x": 400, "y": 170, "x1": 263, "x2": 670},
            {"text": "", "desc": desc, "id": "com.whatsapp:id/main_layout", "cls": "LinearLayout",
             "clickable": True, "pkg": "com.whatsapp", "x": 700, "y": 2080, "x1": 352, "x2": 1040}]


def _now_desc():
    lt = time_mod.localtime()
    return f"You, audio message, 5 seconds, {lt.tm_hour % 12 or 12}:{lt.tm_min:02d}\u202fpm, sent"


def test_voice_note_needs_words_and_confirm(vn):
    shell, noted, made = vn
    with pytest.raises(ToolError, match="Give the words"):
        A.phone_voice_note("rahul sharma", "   ", confirm=True)
    with pytest.raises(ToolError, match="too long"):
        A.phone_voice_note("rahul sharma", "x" * (A.MAX_VOICE_NOTE + 1), confirm=True)
    with pytest.raises(ToolError, match="confirm=true"):
        A.phone_voice_note("rahul sharma", "on my way")
    assert made == []  # no confirm: no audio made
    with pytest.raises(ToolError, match="Several contacts"):
        A.phone_voice_note("rahul", "on my way", confirm=True)
    # confirm=true starts Kokoro alongside the contact lookup (2026-12-21); the clip stays on the laptop
    assert shell == [] and noted == []          # nothing pushed to the phone, nothing sent


def test_voice_note_refuses_groups(vn, monkeypatch):
    from rose import whatsapp_autoreply as W
    monkeypatch.setattr(W, "inbox_group", lambda who: "Prachi's wedding")
    with pytest.raises(ToolError, match="phone_voice_note can only send to one person"):
        A.phone_voice_note("Prachi's wedding", "congrats", confirm=True)
    assert vn[0] == []


def test_voice_note_sends_to_the_resolved_chat(vn, monkeypatch):
    shell, noted, made = vn
    monkeypatch.setattr(A, "_ui", lambda: _chat("Rahul Sharma", _now_desc()))
    msg = A.phone_voice_note("rahul sharma", "on my way", confirm=True)
    assert msg.startswith("Sent Rahul Sharma (+919876543210) a WhatsApp voice note")
    assert made == ["on my way"]
    cmd = shell[-1]
    assert cmd[:6] == ("am", "start", "-a", "android.intent.action.SEND", "-t", "audio/ogg")
    assert "919876543210@s.whatsapp.net" in cmd and "content://media/external/audio/media/7" in cmd
    assert cmd[-2:] == ("-p", "com.whatsapp")
    assert noted == [("Rahul Sharma", "+919876543210", "[voice note] on my way")]


def test_voice_note_unseen_is_not_resent(vn, monkeypatch):
    shell, noted, _ = vn
    monkeypatch.setattr(A, "_ui", lambda: _chat("Rahul Sharma", "You, audio message, 5 seconds, 3:07\u202fam, read"))
    monkeypatch.setattr(A.time, "monotonic", iter(range(0, 1000, 20)).__next__)  # _wait_ui gives up at once
    msg = A.phone_voice_note("rahul sharma", "on my way", confirm=True)
    assert "Don't send it again" in msg and noted == []
    assert sum(1 for c in shell if "android.intent.action.SEND" in c) == 1


def test_voice_note_needs_kokoro(ph, monkeypatch, tmp_path):
    from rose import whatsapp_autoreply as W
    monkeypatch.setattr(W, "inbox_group", lambda who: None)
    monkeypatch.setattr(W, "inbox_contact", lambda who: None)
    monkeypatch.setattr(A, "KOKORO_HOME", tmp_path)
    with pytest.raises(ToolError, match="setup_kokoro.sh"):
        A.phone_voice_note("rahul sharma", "on my way", confirm=True)
    assert not any("android.intent.action.SEND" in c for c in ph)


def _button(label, pkg, rid=""):
    return {"text": label, "desc": "", "id": rid, "cls": "Button", "clickable": True, "pkg": pkg,
            "x": 800, "y": 1500, "x1": 700, "x2": 900}


def test_voice_note_presses_the_share_dialog(vn, monkeypatch):
    shell, noted, _ = vn
    screens = iter([[_button("Cancel", "com.whatsapp"), _button("Send", "com.whatsapp", "android:id/button1")],
                    _chat("Rahul Sharma", _now_desc())])
    monkeypatch.setattr(A, "_ui", lambda: next(screens))
    msg = A.phone_voice_note("rahul sharma", "on my way", confirm=True)
    assert "pressed 'Send'" in msg and noted
    assert [c for c in shell if c[:2] == ("input", "tap")] == [("input", "tap", "800", "1500")]


def test_voice_note_never_presses_send_in_another_app_or_the_chat(vn, monkeypatch):
    shell, noted, _ = vn
    for screen in ([_button("Send", "com.anthropic.aibo")],
                   _chat("Rahul Sharma", "You, audio message, 5 seconds, 3:07\u202fam, read")
                   + [_button("", "com.whatsapp", "com.whatsapp:id/send")]):
        monkeypatch.setattr(A, "_ui", lambda s=screen: s)
        monkeypatch.setattr(A.time, "monotonic", iter(range(0, 1000, 20)).__next__)
        assert "Don't send it again" in A.phone_voice_note("rahul sharma", "on my way", confirm=True)
    assert not any(c[:2] == ("input", "tap") for c in shell) and noted == []
