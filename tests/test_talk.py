"""Rose learns how the owner texts (rose/talk.py): his lines only as style, Rose's replies scored, never-list skipped."""

from __future__ import annotations

import pytest

from rose import talk
from rose import whatsapp_autoreply as W
from rose.common import ToolError


def _bubble(text, x1, x2, y):
    return {"text": text, "desc": "", "id": "com.whatsapp:id/message_text", "cls": "TextView", "clickable": False,
            "pkg": "com.whatsapp", "x": (x1 + x2) // 2, "y": y, "x1": x1, "x2": x2}


SCREEN = [
    _bubble("bro kab aa raha", 30, 500, 300),            # them: left
    _bubble("kal pakka, 6 baje", 700, 1050, 400),        # me: right
    _bubble("12:41 pm", 900, 1050, 420),                 # timestamp: skipped
    _bubble("haan bhai done 👍", 650, 1050, 500),        # me
    {"text": "", "desc": "", "id": "com.whatsapp:id/entry", "cls": "EditText", "clickable": True,
     "pkg": "com.whatsapp", "x": 500, "y": 2200, "x1": 0, "x2": 1084},
]


def test_key_same_for_number_formats():
    assert talk.key("+91 98765 43210") == talk.key("919876543210") == "9876543210"
    assert talk.key("", " Sunil  Anna ") == "sunil anna"


def test_bubbles_split_me_and_them():
    assert talk.bubbles(SCREEN) == [("them", "bro kab aa raha"), ("me", "kal pakka, 6 baje"),
                                    ("me", "haan bhai done 👍")]


def test_harvest_keeps_only_owners_lines_once():
    assert talk.harvest("Sunil", "+919876543210", SCREEN) == 2
    assert talk.harvest("Sunil", "+919876543210", SCREEN) == 0  # deduped
    with talk._db() as con:
        rows = con.execute("SELECT who, text FROM lines").fetchall()
    assert rows == [("me", "kal pakka, 6 baje"), ("me", "haan bhai done 👍")]


def test_harvest_skips_roses_own_replies():
    talk.add("9876543210", "Sunil", "rose", "kal pakka, 6 baje")
    assert talk.harvest("Sunil", "+919876543210", SCREEN) == 1


def test_never_list_and_learning_off_store_nothing(monkeypatch):
    monkeypatch.setattr(W, "lists", lambda cfg=None: (["Sunil"], []))
    assert talk.harvest("Sunil", "+919876543210", SCREEN) == 0
    monkeypatch.setattr(W, "lists", lambda cfg=None: ([], []))
    monkeypatch.setattr(W, "switch", lambda: {"learn": False})
    talk.record("Sunil", "+919876543210", "me", "hi")
    assert talk.harvest("Sunil", "+919876543210", SCREEN) == 0
    with talk._db() as con:
        assert con.execute("SELECT COUNT(*) FROM lines").fetchone()[0] == 0


def test_their_reaction_scores_roses_reply():
    talk.add("c1", "Raj", "rose", "haan bas chill", at=100)
    talk.add("c1", "Raj", "them", "nice, me too", at=110)
    talk.add("c1", "Raj", "rose", "kal ka plan karte", at=120)
    talk.add("c1", "Raj", "them", "?", at=130)
    with talk._db() as con:
        assert con.execute("SELECT text, score FROM lines WHERE who='rose' ORDER BY at").fetchall() == [
            ("haan bas chill", 1), ("kal ka plan karte", -1)]


def test_prompt_block_uses_his_lines_never_theirs():
    for t in ("kal pakka", "haan bhai", "chal theek", "done yaar"):
        talk.add("c1", "Raj", "me", t)
    talk.add("c1", "Raj", "them", "THEIR WAY OF TALKING")
    talk.add("c1", "Raj", "rose", "what's up", at=1)
    with talk._db() as con:
        con.execute("UPDATE lines SET score=-1 WHERE who='rose'")
    block = talk.prompt_block("c1", "Raj")
    assert "kal pakka" in block and "done yaar" in block and "THEIR WAY" not in block
    assert "confused them" in block and "what's up" in block
    assert "kal pakka" in talk.prompt_block("someone new")  # few lines with them: his general voice


def test_prompt_block_empty_when_nothing_known():
    assert talk.prompt_block("nobody") == ""


def test_card_built_from_his_lines_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(W, "_groq_text", lambda sys, user: seen.setdefault("u", user) and "short, lowercase, hinglish")
    for i in range(6):
        talk.add("c1", "Raj", "me", f"mine {i}")
    talk.add("c1", "Raj", "them", "theirs")
    assert talk.rebuild("c1", "Raj") == "short, lowercase, hinglish"
    assert "mine 5" in seen["u"] and "theirs" not in seen["u"]
    assert "How he texts Raj: short, lowercase, hinglish" in talk.prompt_block("c1", "Raj")
    assert not talk._due("c1")


def test_tool_show_stats_forget():
    talk.add("9876543210", "Sunil Anna", "me", "aata hu")
    assert talk.whatsapp_memory("stats")["contacts"][0]["yours"] == 1
    assert talk.whatsapp_memory("show", "sunil")["contacts"][0]["your_messages"] == 1
    assert talk.whatsapp_memory("forget", "Sunil Anna")["chats"] == 1
    with pytest.raises(ToolError, match="Nothing stored"):
        talk.whatsapp_memory("show", "sunil")


def test_ai_reply_prompt_gets_his_style(monkeypatch):
    for t in ("kal pakka", "haan bhai", "chal theek", "done yaar"):
        talk.add("9876543210", "Raj", "me", t)
    sent = {}

    class R:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": '{"reply": "haan bhai", "plan": ""}'}}]}

    import httpx
    monkeypatch.setattr(W, "_groq", lambda: ("k", "m"))
    monkeypatch.setattr(httpx, "post", lambda url, json, **k: sent.update(body=json) or R())
    W.ai_reply({"title": "Raj", "number": "+919876543210", "text": "kab milega"})
    system = sent["body"]["messages"][0]["content"]
    assert "SOUND LIKE SAM" in system and "OWNER_NAME" not in system and "chal theek" in system
    W.ai_reply({"title": "Raj", "number": "+919876543210", "text": "hi"}, mode="butler")
    assert "SOUND LIKE" not in sent["body"]["messages"][0]["content"]  # butler isn't the owner


# ---------------- long-term memory: facts, earlier lines, terminal input ----------------

EXPORT = """06/12/2026, 21:15 - Priya: exam on friday, so scared
06/12/2026, 21:16 - Sam: you'll smash it
it's just physics
06/12/2026, 21:17 - Priya: <Media omitted>
07/12/2026, 09:05 - Priya: thanks yaar
"""


def test_parse_export_android_and_iphone_formats():
    msgs = talk.parse_export(EXPORT)
    assert [(w, t) for w, t, _ in msgs] == [("Priya", "exam on friday, so scared"),
                                            ("Sam", "you'll smash it\nit's just physics"), ("Priya", "thanks yaar")]
    ios = talk.parse_export("[07/12/26, 9:05:12 PM] Priya: hi")
    from datetime import datetime
    assert ios[0][0] == "Priya" and datetime.fromtimestamp(ios[0][2]).hour == 21


def test_import_once_refuses_groups_and_strangers():
    res = talk.import_export(EXPORT, me="Sam")
    assert (res["contact"], res["added"], res["yours"]) == ("Priya", 3, 1)
    assert talk.import_export(EXPORT, me="Sam")["added"] == 0  # same file again: nothing new
    with pytest.raises(ToolError):
        talk.import_export(EXPORT + "07/12/2026, 09:06 - Ravi: me too\n", me="Sam")
    with pytest.raises(ToolError):
        talk.import_export(EXPORT, me="Nobody")


def test_facts_written_cleaned_and_mirrored(monkeypatch):
    talk.import_export(EXPORT, me="Sam")
    chat = talk.key("", "Priya")
    seen = {}

    def fake(system, user):
        seen["user"] = user
        return '{"facts": ["Her physics exam is on Fri (said 2026-12-06)", "Her OTP is 482913", "  "]}'
    monkeypatch.setattr(W, "_groq_text", fake)
    mirrored = []
    monkeypatch.setattr(talk, "_to_mind", lambda name, items: mirrored.append((name, items)))
    assert not talk.facts_due(chat)  # 3 lines: not enough yet
    monkeypatch.setattr(talk, "FACTS_EVERY", 3)
    assert talk.facts_due(chat)
    assert talk.update_facts(chat, "Priya") == ["Her physics exam is on Fri (said 2026-12-06)"]  # secrets dropped
    assert "] OWNER_NAME: you'll smash it" in seen["user"] and "] Priya: thanks yaar" in seen["user"]
    assert mirrored == [("Priya", ["Her physics exam is on Fri (said 2026-12-06)"])]
    assert not talk.facts_due(chat)
    monkeypatch.setattr(W, "_groq_text", lambda s, u: "")  # model down: old facts stay
    assert talk.update_facts(chat, "Priya") == ["Her physics exam is on Fri (said 2026-12-06)"]
    shown = talk.whatsapp_memory("show", "Priya")["contacts"][0]
    assert shown["facts"] and shown["last_message"].startswith("2026-12-07")
    talk.whatsapp_memory("forget", "Priya")
    assert talk.facts(chat) == [] and mirrored[-1] == ("Priya", [])


def test_memory_block_shows_older_lines_not_the_live_ones():
    talk.import_export(EXPORT, me="Sam")
    chat = talk.key("", "Priya")
    block = talk.memory_block(chat, "Priya", before=9e12, skip=["thanks yaar"])
    assert "MEMORY OF EARLIER CHATS WITH PRIYA" in block
    assert "Priya: exam on friday" in block and "you: you'll smash it" in block
    assert "thanks yaar" not in block
    assert talk.memory_block(talk.key("", "Nobody"), "Nobody") == ""


def test_ai_reply_prompt_gets_long_term_memory(monkeypatch):
    talk.import_export(EXPORT, me="Sam")
    sent = {}

    class R:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": '{"reply": "how did the exam go?", "plan": ""}'}}]}

    import httpx
    monkeypatch.setattr(httpx, "post", lambda url, json, **k: sent.setdefault("body", json) and R())
    monkeypatch.setattr(W, "_groq", lambda: ("k", "m"))
    W.ai_reply({"title": "Priya", "number": "", "text": "heyy"}, [])
    system = sent["body"]["messages"][0]["content"]
    assert "MEMORY OF EARLIER CHATS WITH PRIYA" in system and "exam on friday" in system
    assert "Never mention Rose, AI, a bot" in system


def test_mind_person_facts_section_and_recall(monkeypatch, tmp_path):
    from rose import mind
    monkeypatch.setattr(mind, "vault", lambda: tmp_path / "mind")
    nid = mind.person_facts("Priya", ["Her exam is on Fri"])
    note = (tmp_path / "mind" / f"{nid}.md").read_text()
    assert "## From WhatsApp\n- Her exam is on Fri" in note
    assert "Priya (WhatsApp): Her exam is on Fri" in mind.recall("Priya")["from_chats"]
    mind.person_facts("Priya", [])
    assert "From WhatsApp" not in (tmp_path / "mind" / f"{nid}.md").read_text()
    assert mind.person_facts("Nobody", []) is None
