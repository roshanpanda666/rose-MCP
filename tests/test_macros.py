"""Phone and laptop macros: dispatch, confirm gates, aliases, exact-name deletes, intents built locally."""

from __future__ import annotations

import pytest

from rose import sensitive
from rose.common import ToolError
from rose.tools import laptop_macros as L
from rose.tools import phone_actions as A
from rose.tools import phone_macros as M

CONTACTS = {
    "Sunil Annaa": {"name": "Sunil Annaa", "numbers": ["+919000000101"], "primary": ""},
    "Sunil's Mom": {"name": "Sunil's Mom", "numbers": ["+919000000102"], "primary": ""},
    "Sambit WP": {"name": "Sambit WP", "numbers": ["+919000000103"], "primary": ""},
    "sambit": {"name": "sambit", "numbers": ["+919000000104"], "primary": ""},
    "Roshan Panda": {"name": "Roshan Panda", "numbers": ["+919000000105"], "primary": ""},
}


@pytest.fixture
def ph(monkeypatch):
    monkeypatch.setattr(A, "_contacts", lambda: CONTACTS)
    monkeypatch.setattr(A, "_awake", lambda: None)
    monkeypatch.setattr(M.time, "sleep", lambda s: None)
    monkeypatch.setattr(M, "load_config", lambda: {})
    shell, adb = [], []
    monkeypatch.setattr(M.phone, "_shell", lambda *a, **k: shell.append(a) or "")
    monkeypatch.setattr(M.phone, "_adb", lambda *a, **k: adb.append(a) or "")
    return shell, adb


def test_list_covers_every_macro():
    names = {m["macro"] for m in M.phone_macro_list()}
    for want in ("delete_contact", "message", "text", "youtube_play", "navigate", "google_reviews", "call",
                 "clear_recents", "take_photo", "share_photo", "calendar_add", "weather", "morning_brief"):
        assert want in names
    assert M.phone_macro("list") == M.phone_macro_list()
    assert {m["macro"] for m in L.laptop_macro_list()} >= {"open_project", "to_monitor", "youtube_play",
                                                           "speaker", "kill", "git_status", "work_mode"}


def test_unknown_macro_suggests():
    with pytest.raises(ToolError, match="Did you mean: navigate"):
        M.phone_macro("navigat")


def test_aliases(ph):
    assert M._who("sunil") == "Sunil Annaa"
    assert M._who("Sambit") == "Sambit WP"
    assert M._resolve("sunil") == ("Sunil Annaa", "+919000000101")


@pytest.mark.parametrize("macro", ["message", "text", "call", "delete_contact", "share_photo", "block_number",
                                   "send_location", "video_call", "calendar_add", "take_photo", "add_contact"])
def test_confirm_required(ph, macro):
    with pytest.raises(ToolError, match="confirm=true"):
        M.phone_macro(macro, who="Roshan Panda", text="hi", value="9876543210", time="10:00")
    assert ph == ([], [])  # nothing touched the phone


def test_message_defaults_to_voice_note(ph, monkeypatch):
    got = {}
    monkeypatch.setattr(A, "phone_voice_note", lambda who, text, confirm: got.update(v=(who, text, confirm)) or "ok")
    monkeypatch.setattr(A, "phone_message", lambda *a, **k: got.update(t=(a, k)) or "ok")
    M.phone_macro("message", who="sunil", text="on my way", confirm=True)
    assert got == {"v": ("Sunil Annaa", "on my way", True)}
    M.phone_macro("text", who="Roshan Panda", text="hi", app="sms", confirm=True)
    assert got["t"] == (("Roshan Panda", "hi"), {"app": "sms", "confirm": True})


def test_delete_contact_exact_only(ph, monkeypatch):
    rows = [("11", "Sunil Annaa"), ("12", "Sunil's Mom")]
    monkeypatch.setattr(M, "_contact_rows", lambda: rows)
    with pytest.raises(ToolError, match="No contact is named exactly"):
        M.phone_macro("delete_contact", who="Sunil Ann", confirm=True)
    deleted = []
    monkeypatch.setattr(M.phone, "_adb", lambda *a, **k: deleted.append(a) or rows.pop(0) and "")
    assert "Deleted the contact Sunil Annaa" in M.phone_macro("delete_contact", who="sunil", confirm=True)
    assert "content://com.android.contacts/contacts/11" in deleted[0][1]


def test_delete_contact_duplicates_refused(ph, monkeypatch):
    monkeypatch.setattr(M, "_contact_rows", lambda: [("1", "Mom"), ("2", "Mom")])
    with pytest.raises(ToolError, match="2 contacts are named"):
        M.phone_macro("delete_contact", who="mom", confirm=True)


def test_navigate_intent(ph):
    shell, _ = ph
    M.phone_macro("navigate", query="Bhubaneswar Airport", mode="walk")
    assert shell[-1][:6] == ("am", "start", "-a", "android.intent.action.VIEW", "-d",
                             "google.navigation:q=Bhubaneswar%20Airport&mode=w")
    with pytest.raises(ToolError, match="mode must be"):
        M.phone_macro("navigate", query="x", mode="rocket")


def test_youtube_play_uses_video_id(ph, monkeypatch):
    shell, _ = ph
    monkeypatch.setattr(L, "first_youtube_video", lambda q: "dQw4w9WgXcQ")
    assert "dQw4w9WgXcQ" in M.phone_macro("youtube_play", query="never gonna")
    assert "https://www.youtube.com/watch?v=dQw4w9WgXcQ" in shell[-1]


def test_clear_recents_keeps_claude_duet(ph, monkeypatch):
    calls = []
    recents = ("* Recent #0: Task{a #15648 type=standard A=10229:com.anthropic.aibo}\n"
               "* Recent #1: Task{b #15674 type=standard A=10230:com.whatsapp}\n"
               "* Recent #2: Task{c #15677 type=standard I=com.google.android.contacts/x.PeopleActivity}\n"
               "* Recent #3: Task{d #15490 type=home I=com.nothing.launcher/y}")

    def adb(*a, **k):
        calls.append(a)
        if "recents" in a[-1]:
            return recents if len(calls) == 1 else recents.split("\n")[0]
        return ""
    monkeypatch.setattr(M.phone, "_adb", adb)
    out = M.phone_macro("clear_recents")
    assert calls[1][1] == "am stack remove 15674; am stack remove 15677"
    assert "Cleared 2" in out and "Claude Duet kept" in out


def test_when_parsing():
    assert M._when("2026-12-24 18:00").hour == 18
    assert M._when("tomorrow 9:00").minute == 0


def test_sensitive_rules():
    assert sensitive.reason("phone_macro", {"macro": "message"}) == sensitive.SEND
    assert sensitive.reason("phone_macro", {"macro": "delete_contact"}) == sensitive.DELETE
    assert sensitive.reason("phone_macro", {"macro": "navigate"}) is None
    assert sensitive.reason("laptop_macro", {"macro": "kill"}) == sensitive.RISK
    assert sensitive.reason("laptop_macro", {"macro": "volume"}) is None


def test_laptop_confirm_and_dispatch(monkeypatch):
    with pytest.raises(ToolError, match="confirm=true"):
        L.laptop_macro("kill", target="firefox")
    from rose.tools import apps
    seen = []
    monkeypatch.setattr(apps, "move_window", lambda w, monitor=None, maximize=None: seen.append((w, monitor,
                                                                                               maximize)) or "ok")
    L.laptop_macro("to_monitor", target="Visual Studio Code", value="1")
    assert seen == [("Visual Studio Code", 1, True)]
