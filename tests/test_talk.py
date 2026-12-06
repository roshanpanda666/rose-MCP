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
