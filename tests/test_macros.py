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
    listed = M.phone_macro_list()
    names = set(" ".join(v for k, v in listed.items() if k not in ("*", "query")).replace("*", "").split())
    for want in ("delete_contact", "message", "text", "youtube_play", "navigate", "google_reviews", "call",
                 "clear_recents", "take_photo", "share_photo", "calendar_add", "weather", "morning_brief"):
        assert want in names
    assert M.phone_macro("list") == listed and len(str(listed)) < 3000  # compact: names only
    assert set(L.laptop_macro("list", query="claude")) >= {"claude_ask", "claude_followup"}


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
    assert sensitive.reason("laptop_macro", {"macro": "empty_trash"}) == sensitive.DELETE
    assert sensitive.reason("phone_macro", {"macro": "whatsapp_call"}) == sensitive.SEND


def test_laptop_confirm_and_dispatch(monkeypatch):
    with pytest.raises(ToolError, match="confirm=true"):
        L.laptop_macro("kill", target="firefox")
    from rose.tools import apps
    seen = []
    monkeypatch.setattr(apps, "move_window", lambda w, monitor=None, maximize=None: seen.append((w, monitor,
                                                                                               maximize)) or "ok")
    L.laptop_macro("to_monitor", target="Visual Studio Code", value="1")
    assert seen == [("Visual Studio Code", 1, True)]


# ---------------- second batch ----------------

from rose.tools import laptop_macros_extra as LX  # noqa: E402
from rose.tools import phone_macros_extra as PX  # noqa: E402


def test_counts_grew():
    assert len(M.MACROS) >= 140 and len(L.MACROS) >= 140


def test_calc_is_safe():
    assert PX.calc("18% of 2450").endswith("= 441.0")
    assert PX.calc("2 x (3+4)").endswith("= 14")
    with pytest.raises(ToolError, match="Only numbers"):
        PX.calc("__import__('os').system('id')")
    with pytest.raises(ToolError, match="too big"):
        PX.calc("9**999999")


def test_currency_parse(monkeypatch):
    monkeypatch.setattr(PX, "_http_json", lambda url: {"rates": {"INR": 85.0}, "time_last_update_utc": "x"})
    assert PX.currency("100 usd to inr").startswith("100 USD = 8,500.00 INR")
    with pytest.raises(ToolError, match="100 usd to inr"):
        PX.currency("lots of money")


def test_time_in():
    assert "Asia/Kolkata" in PX.time_in("Bhubaneswar") and "Europe/London" in PX.time_in("london")


def test_settings_page_and_dial(ph):
    shell, _ = ph
    M.phone_macro("settings_page", value="bluetooth")
    assert shell[-1] == ("am", "start", "-a", "android.settings.BLUETOOTH_SETTINGS")
    M.phone_macro("dial", who="sunil")  # opens the dialer, never calls: no confirm needed
    assert shell[-1][-2:] == ("-d", "tel:+919000000101") and "android.intent.action.DIAL" in shell[-1]
    with pytest.raises(ToolError, match="confirm=true"):
        M.phone_macro("end_call")


def test_latest_otp(ph, monkeypatch):
    import datetime as dt
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    monkeypatch.setattr(PX, "m_read_sms", lambda value="": {"sms": [
        {"from": "AX-BANK", "body": "Your OTP is 482913. Do not share.", "at": now}]})
    assert M.phone_macro("latest_otp")["otp"] == "482913"


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(LX, "_spawn", lambda cmd, cwd=None: calls.append((cmd, cwd)))
    return calls


def test_folder_file_and_ghostty(spawned, tmp_path):
    f = tmp_path / "notes.md"
    f.write_text("x")
    L.laptop_macro("open_folder", target=str(tmp_path))
    L.laptop_macro("edit_file", target=str(f))
    L.laptop_macro("ghostty_open", target=str(tmp_path))
    L.laptop_macro("ghostty_open", target=str(f))
    assert spawned[0][0] == ["thunar", str(tmp_path)]
    assert spawned[1][0] == ["code", str(f)]
    assert spawned[2][0][:2] == ["ghostty", f"--working-directory={tmp_path}"]
    assert spawned[2][0][-1] == f"thunar {tmp_path} & exec bash"
    assert spawned[3][0][-1] == f"code {f}; exec bash"
    import subprocess
    for cmd, _ in spawned[2:4]:
        assert subprocess.run(["bash", "-n", "-c", cmd[-1]]).returncode == 0  # valid shell
    with pytest.raises(ToolError, match="is a file"):
        L.laptop_macro("open_folder", target=str(f))


def test_obsidian_vault_registers_new_folder(spawned, tmp_path, monkeypatch):
    cfg = tmp_path / "obsidian.json"
    cfg.write_text('{"vaults": {"a": {"path": "/old"}}}')
    monkeypatch.setattr(LX, "OBSIDIAN_JSON", cfg)
    monkeypatch.setattr(LX, "_obsidian_running", lambda: False)
    vault = tmp_path / "vault"
    vault.mkdir()
    assert "newly registered" in L.laptop_macro("obsidian_vault", target=str(vault))
    import json
    assert str(vault) in [v["path"] for v in json.loads(cfg.read_text())["vaults"].values()]
    assert spawned[-1][0][0] == "xdg-open" and spawned[-1][0][1].startswith("obsidian://open?path=")
    monkeypatch.setattr(LX, "_obsidian_running", lambda: True)
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ToolError, match="Obsidian is running"):
        L.laptop_macro("obsidian_vault", target=str(other))
    assert "Opened" in L.laptop_macro("obsidian_vault", target=str(vault))  # known vault: fine while running


def test_new_sensitive_macros_need_confirm():
    for name in ("trash", "empty_trash", "kill_port", "restart", "shutdown", "run_task", "airplane"):
        with pytest.raises(ToolError, match="confirm=true"):
            L.laptop_macro(name, target="x", value="1", text="x")


def test_claude_macros(monkeypatch):
    from rose.tools import handoff
    got = []
    monkeypatch.setattr(handoff, "hand_to_claude", lambda task, project="", confirm=False, continue_session=False:
                        got.append((task, project, confirm, continue_session)) or "ok")
    with pytest.raises(ToolError, match="confirm=true"):
        L.laptop_macro("claude_followup", text="also fix lint")
    L.laptop_macro("claude_ask", text="add a README", project="rose-MCP", confirm=True)
    L.laptop_macro("claude_followup", text="also fix lint", confirm=True)
    assert got == [("add a README", "rose-MCP", True, False), ("also fix lint", "", True, True)]
    assert sensitive.reason("laptop_macro", {"macro": "claude_followup"}) == sensitive.SEND


# ---------------- youtube_share / web_share ----------------

@pytest.mark.parametrize("macro", ["youtube_share", "web_share"])
def test_share_macros_need_confirm_and_fingerprint(ph, macro, monkeypatch):
    searched = []
    monkeypatch.setattr(L, "first_youtube_result", lambda q: searched.append(q) or ("dQw4w9WgXcQ", "t"))
    with pytest.raises(ToolError, match="confirm=true"):
        M.phone_macro(macro, who="sunil", query="anything")
    assert ph == ([], []) and searched == []  # no search, nothing touched the phone
    assert sensitive.reason("phone_macro", {"macro": macro}) == sensitive.SEND


def test_youtube_share_sends_title_and_link(ph, monkeypatch):
    sent = []
    monkeypatch.setattr(L, "first_youtube_result", lambda q: ("dQw4w9WgXcQ", "Never Gonna **Give** You Up"))
    monkeypatch.setattr(A, "_send_message", lambda *a, **k: sent.append(a) or "ok")
    out = M.phone_macro("youtube_share", who="sunil", query="rick roll", confirm=True)
    assert sent == [("Sunil Annaa", "+919000000101", "Never Gonna Give You Up\nhttps://youtu.be/dQw4w9WgXcQ",
                     "whatsapp")]
    assert "Never Gonna Give You Up" in out and "https://youtu.be/dQw4w9WgXcQ" in out


def test_youtube_share_bad_contact_fails_before_search(ph, monkeypatch):
    monkeypatch.setattr(L, "first_youtube_result", lambda q: pytest.fail("searched before resolving contact"))
    with pytest.raises(ToolError):
        M.phone_macro("youtube_share", who="Nobody Atall", query="x", confirm=True)


def _fake_search(monkeypatch, results):
    from rose.tools import freellm
    monkeypatch.setattr(freellm, "freellm_web_search", lambda q, max_results=5: {"results": results})


RESULTS = [{"title": "no link", "url": "javascript:alert(1)"},
           {"title": "Python 3.13.0 | Python.org", "url": "https://www.python.org/downloads/release/python-3130",
            "content": "# Python 3.13.0\n\nNote: superseded.\n\n**Release date:** Oct 7\n\n"
                       "Python 3.13.0 is the newest major release of the [Python](https://python.org) language. "
                       "It has many features."}]


def test_web_share_text(ph, monkeypatch):
    _fake_search(monkeypatch, RESULTS)
    sent = []
    monkeypatch.setattr(A, "_send_message", lambda *a, **k: sent.append(a) or "ok")
    out = M.phone_macro("web_share", who="sunil", query="python 3.13", confirm=True)
    msg = sent[0][2]
    assert msg == ("Python 3.13.0 | Python.org\n"
                   "Python 3.13.0 is the newest major release of the Python language.\n"
                   "https://www.python.org/downloads/release/python-3130")
    assert "https://www.python.org/downloads/release/python-3130" in out


def test_web_share_voice_then_link(ph, monkeypatch):
    _fake_search(monkeypatch, RESULTS)
    sent, notes = [], []
    monkeypatch.setattr(A, "_send_message", lambda *a, **k: sent.append(a) or "ok")
    monkeypatch.setattr(A, "phone_voice_note", lambda who, text, confirm=False: notes.append((who, text, confirm))
                        or f"Sent {who} a voice note")
    out = M.phone_macro("web_share", who="sunil", query="python 3.13", mode="voice", confirm=True)
    spoken = "Python 3.13.0 | Python.org. Python 3.13.0 is the newest major release of the Python language."
    assert notes == [("Sunil Annaa", spoken, True)]
    assert sent[0][2].endswith("https://www.python.org/downloads/release/python-3130") and "voice note" in out


def test_web_share_voice_unsure_skips_link(ph, monkeypatch):
    _fake_search(monkeypatch, RESULTS)
    sent = []
    monkeypatch.setattr(A, "_send_message", lambda *a, **k: sent.append(a) or "ok")
    monkeypatch.setattr(A, "phone_voice_note", lambda *a, **k: "Asked WhatsApp to send ... couldn't see it.")
    out = M.phone_macro("web_share", who="sunil", query="x", mode="voice", confirm=True)
    assert sent == [] and "link was not sent" in out


def test_web_share_no_link_sends_nothing(ph, monkeypatch):
    _fake_search(monkeypatch, [{"title": "x", "url": ""}])
    monkeypatch.setattr(A, "_send_message", lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(ToolError, match="Nothing was sent"):
        M.phone_macro("web_share", who="sunil", query="x", confirm=True)
    with pytest.raises(ToolError, match="mode must be"):
        M.phone_macro("web_share", who="sunil", query="x", mode="video", confirm=True)
