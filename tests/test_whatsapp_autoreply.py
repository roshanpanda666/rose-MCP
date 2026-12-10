"""WhatsApp auto-reply: notification parsing, rule matching, safety gates (off, dry run, groups, cooldown, cap)."""

from __future__ import annotations

from datetime import datetime

import pytest

from rose import whatsapp_autoreply as W

T0 = datetime(2026, 12, 5, 10, 0)
MS0 = int(T0.timestamp() * 1000)


def rec(tag, title, text, when, flags="AUTO_CANCEL", group=None):
    lines = [f"  NotificationRecord(0x0a1b2c3d: pkg=com.whatsapp user=UserHandle{{0}} id=1 tag={tag} importance=4 "
             f"key=0|com.whatsapp|1|{tag}|10234: Notification(channel=msg)",
             f"    when={when}", f"    flags={flags}",
             f"      android.title=String ({title})", f"      android.text=String ({text})"]
    if group is not None:
        lines.append(f"      android.isGroupConversation=Boolean ({str(group).lower()})")
    return "\n".join(lines)


OTHER = "  NotificationRecord(0x0fff: pkg=com.google.android.gm user=UserHandle{0} id=2 tag=null key=0|gm|2|null|1\n" \
        "      android.title=String (Inbox)\n      android.text=String (hi)"


def test_parse_marks_people_groups_summary_unknown():
    dump = "\n".join([
        OTHER,
        rec("919000000002@s.whatsapp.net", "Mom", "where are you", MS0),
        rec("1203630@g.us", "Family: Dad", "dinner?", MS0),
        rec("null", "WhatsApp", "5 messages from 3 chats", MS0, flags="GROUP_SUMMARY"),
        rec("447700900123@s.whatsapp.net", "+44 7700 900123", "hello", MS0),
    ])
    mom, fam, summ, unk = W.parse(dump)
    assert (mom["title"], mom["number"], mom["group"], mom["unknown"]) == ("Mom", "+919000000002", False, False)
    assert fam["group"] and summ["summary"] and unk["unknown"]


RULES = [
    {"name": "mom", "from": "Mom", "match": "where|call", "reply": "Driving, call you soon."},
    {"name": "night", "from": "*", "hours": "22:00-07:00", "reply": "Asleep, will reply in the morning."},
]


def msg(title="Mom", text="where are you", **k):
    return {"title": title, "text": text, "number": "", "group": False, "summary": False, "unknown": False, **k}


def test_rules_match_sender_text_hours():
    rs, bad = W.rules({"whatsapp_autoreply_rules": RULES})
    assert not bad
    assert W.match(msg(), rs, T0)["name"] == "mom"
    assert W.match(msg(text="hi"), rs, T0) is None                       # no keyword, daytime
    assert W.match(msg(text="hi"), rs, T0.replace(hour=23))["name"] == "night"  # wraps midnight
    assert W.match(msg(title="Raj", text="hi"), rs, T0.replace(hour=3))["name"] == "night"
    assert W.match(msg(group=True), rs, T0) is None
    assert W.match(msg(title="+44 7700 900123", unknown=True), rs, T0.replace(hour=23)) is None


def test_bad_rules_reported():
    rs, bad = W.rules({"whatsapp_autoreply_rules": [{"from": "Mom"}, {"reply": "x", "hours": "9-5"},
                                                    {"reply": "x", "match": "("}, {"reply": "ok"}]})
    assert len(rs) == 1 and len(bad) == 3


@pytest.fixture
def env(monkeypatch, tmp_path):
    cfg = {"whatsapp_autoreply_enabled": True, "whatsapp_autoreply_dry_run": False,
           "whatsapp_autoreply_max_per_hour": 10, "whatsapp_autoreply_rules": RULES}
    monkeypatch.setattr(W, "load_config", lambda: dict(cfg))
    monkeypatch.setattr(W, "STATE_PATH", tmp_path / "wa.json")
    monkeypatch.setattr(W, "SWITCH_PATH", tmp_path / "switch.json")
    monkeypatch.setattr(W, "_started_ms", 0)
    monkeypatch.setattr(W, "_seen", set())
    monkeypatch.setattr(W, "_phone_busy", lambda: "")
    from rose import guard, push
    monkeypatch.setattr(guard, "lockdown", lambda: False)
    pushed, sent = [], []
    monkeypatch.setattr(push, "push", lambda *a, **k: pushed.append(a))
    monkeypatch.setattr(W, "_send", lambda m, r: sent.append((m["number"] or m["title"], r)))
    return cfg, pushed, sent


def test_switch_off_sends_nothing_even_with_config_rules(env):
    """2026-12-07 regression: phone switch off, config.toml "night" rule still said "Asleep" at 22:19."""
    cfg, pushed, sent = env
    assert W.tick("", T0) == []                                             # first look: backlog
    night = T0.replace(hour=23)
    dump = "\n".join([rec("919000000002@s.whatsapp.net", "Mom", "where are you", MS0 + 1000),
                      rec("919000000011@s.whatsapp.net", "Sambit", "hi", MS0 + 2000)])
    assert W.tick(dump, night) == [] and sent == []
    assert not W._active(cfg)                                               # config enabled, switch off
    box = W._load()["inbox"]                                                # the inbox still fills
    assert {e["title"] for e in box} == {"Mom", "Sambit"}


def test_inbox_group_names(env):
    st = {"inbox": [{"at": 1, "chat": "x", "title": "Prachi's wedding (12 messages): Sambit Wp", "who": "them",
                     "text": "hi", "group": True, "read": False},
                    {"at": 1, "chat": "y", "title": "Family: Dad", "who": "them", "text": "hi", "group": True,
                     "read": False}]}
    W._save(st)
    assert W.inbox_group("prachi's wedding") == "Prachi's wedding"
    assert W.inbox_group("Prachi's Wedding group") == "Prachi's wedding"
    assert W.inbox_group("family") == "Family"
    assert W.inbox_group("Prachi") is None


def test_tool_test_action(env):
    assert W.whatsapp_autoreply("test", sender="Mom", text="where are you")["rule"] == "mom"
    assert W.whatsapp_autoreply("test", sender="+44 7700 900123", text="hi")["would_reply"] is False


def test_phone_switch_conversation_flows(env, monkeypatch, tmp_path):
    cfg, pushed, sent = env
    cfg["whatsapp_autoreply_enabled"] = False          # rules off: only the switch is on
    (tmp_path / "switch.json").write_text('{"on": true, "by": "Phone app"}')
    calls = []
    monkeypatch.setattr(W, "ai_reply", lambda m, h, *a: calls.append((m["text"], [x["text"] for x in h])) or f"re: {m['text']}")
    monkeypatch.setattr(W, "_pending", {})
    tag = "919000000002@s.whatsapp.net"
    t = lambda s: T0.replace(second=s)
    W.tick("", t(0))
    # two quick messages: WhatsApp updates ONE notification and keeps its `when`
    assert W.tick(rec(tag, "Maa", "kaha ho?", MS0 + 1000), t(1)) == []     # still typing: wait
    assert W.tick(rec(tag, "Maa", "khana khaya?", MS0 + 1000), t(2)) == []  # same `when`, new text: still new
    out = W.tick(rec(tag, "Maa", "khana khaya?", MS0 + 1000), t(6))          # quiet for 4 s: answer both
    assert out[0]["outcome"] == "sent" and calls[0] == ("kaha ho?\nkhana khaya?", [])
    assert sent[-1] == ("+919000000002", "re: kaha ho?\nkhana khaya?")
    # she answers back right away: no cooldown, and Rose sees the conversation so far
    W.tick(rec(tag, "Maa", "ok beta", MS0 + 1000), t(8))
    W.tick(rec(tag, "Maa", "ok beta", MS0 + 1000), t(12))
    assert len(sent) == 2 and calls[1][1] == ["kaha ho?", "khana khaya?", "re: kaha ho?\nkhana khaya?"]
    assert W.tick(rec("1203630@g.us", "Family: Dad", "dinner?", MS0 + 3000), t(20)) == []  # never groups
    (tmp_path / "switch.json").write_text('{"on": false}')
    assert W.tick(rec("919000000003@s.whatsapp.net", "Asha", "hey", MS0 + 4000), t(30)) == []


def test_ai_reply_is_cleaned_and_falls_back(monkeypatch):
    monkeypatch.setattr(W, "_groq", lambda: ("", "m"))
    assert W.ai_reply({"title": "Raj", "text": "hi"}) == {"reply": W.AI_FALLBACK, "plan": ""}
    assert len(W._clean_ai("word " * 200)) <= W.MAX_AI_REPLY + 1


def test_parse_ai_json_and_never_sends_broken_json():
    assert W._parse_ai('{"reply": "what time maa? 🙂", "plan": ""}') == ("what time maa? 🙂", "")
    assert W._parse_ai('<think>x</think>{"reply": "ok", "plan": "Maa meets you at 18:30"}')[1] == "Maa meets you at 18:30"
    assert W._parse_ai("haha what happened 😂") == ("haha what happened 😂", "")
    assert W._parse_ai('{"reply": "oops') == ("", "")


def test_busy_mode_tells_once_then_stays_quiet(env, monkeypatch, tmp_path):
    cfg, pushed, sent = env
    (tmp_path / "switch.json").write_text('{"on": true, "mode": "meeting", "note": "free after 18:00"}')
    got = []
    monkeypatch.setattr(W, "ai_reply", lambda m, h, mode, note: got.append((mode, note)) or "In a meeting, text you after 6")
    monkeypatch.setattr(W, "_pending", {})
    tag = "919000000002@s.whatsapp.net"
    W.tick("", T0)
    W.tick(rec(tag, "Raj", "call?", MS0 + 1000), T0.replace(second=1))
    W.tick(rec(tag, "Raj", "call?", MS0 + 1000), T0.replace(second=5))
    assert sent == [("+919000000002", "In a meeting, text you after 6")] and got == [("meeting", "free after 18:00")]
    W.tick(rec(tag, "Raj", "urgent pls", MS0 + 1000), T0.replace(second=10))
    W.tick(rec(tag, "Raj", "urgent pls", MS0 + 1000), T0.replace(second=15))
    assert len(sent) == 1                                  # told once; quiet for 30 min


def test_switch_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "SWITCH_PATH", tmp_path / "s.json")
    assert W.switch()["mode"] == "chat" and W.switch()["on"] is False
    (tmp_path / "s.json").write_text('{"on": true, "mode": "evil", "note": "' + "x" * 999 + '"}')
    assert W.switch()["mode"] == "chat" and len(W.switch()["note"]) == W.MAX_NOTE


def test_asked_if_bot_skips_only_that_question(env, monkeypatch, tmp_path):
    cfg, pushed, sent = env
    (tmp_path / "switch.json").write_text('{"on": true, "mode": "chat"}')
    replies = iter(["HANDOFF", "all good, you? 🙂"])
    monkeypatch.setattr(W, "ai_reply", lambda *a: next(replies))
    monkeypatch.setattr(W, "_pending", {})
    tag = "919000000002@s.whatsapp.net"
    W.tick("", T0)
    W.tick(rec(tag, "Neha", "is this a bot?", MS0 + 1000), T0.replace(second=1))
    out = W.tick(rec(tag, "Neha", "is this a bot?", MS0 + 1000), T0.replace(second=5))
    assert out[0]["outcome"] == "asked_if_bot" and sent == []
    assert "asked if it's really you" in pushed[-1][0]
    W.tick(rec(tag, "Neha", "how are you", MS0 + 1000), T0.replace(second=10))
    W.tick(rec(tag, "Neha", "how are you", MS0 + 1000), T0.replace(second=15))
    assert sent == [("+919000000002", "all good, you? 🙂")]     # no mute: the chat goes on


def test_inbox_logs_with_autoreply_off_and_digest_marks_read(env, monkeypatch):
    cfg, pushed, sent = env
    monkeypatch.setattr(W.time, "time", lambda: T0.timestamp() + 60)  # inbox windows count from T0, not today
    cfg["whatsapp_autoreply_enabled"] = False             # nothing answers, but the inbox still fills
    W.tick("", T0)
    W.tick(rec("919000000004@s.whatsapp.net", "Sambit", "Sticker", MS0 + 1000), T0)
    W.tick(rec("919000000005@s.whatsapp.net", "Abhishek", "picnic on sat?", MS0 + 2000), T0)
    W.tick(rec("null", "WhatsApp", "2 messages from 2 chats", MS0 + 3000, flags="GROUP_SUMMARY"), T0)
    assert sent == []
    out = W.whatsapp_inbox()
    assert [c["chat"] for c in out["chats"]] == ["Sambit", "Abhishek"] and out["count"] == 2
    assert W.whatsapp_inbox()["chats"] == []               # read now
    assert len(W.whatsapp_inbox(since_hours=72)["chats"]) == 2


def test_plan_is_told_to_owner_once_and_his_answer_is_remembered(env, monkeypatch, tmp_path):
    cfg, pushed, sent = env
    (tmp_path / "switch.json").write_text('{"on": true, "mode": "chat"}')
    answers = iter([{"reply": "oh nice, what time maa? 🙂", "plan": ""},
                    {"reply": "ok let me check and confirm 👍", "plan": "Maa will meet you today at 18:30"},
                    {"reply": "👍", "plan": "Maa will meet you today at 18:30"}])
    seen = []
    monkeypatch.setattr(W, "ai_reply", lambda m, h, *a: seen.append([x["text"] for x in h]) or next(answers))
    monkeypatch.setattr(W, "_pending", {})
    notices = []
    monkeypatch.setattr(W, "_post_notice", lambda text: notices.append(text))
    tag = "919000000002@s.whatsapp.net"
    t = lambda s: T0.replace(second=s)
    W.tick("", t(0))
    for i, (txt, s0) in enumerate([("we will meet you today", 1), ("6.30", 10), ("ok", 20)]):
        W.tick(rec(tag, "Maa", txt, MS0 + 1000), t(s0))
        W.tick(rec(tag, "Maa", txt, MS0 + 1000), t(s0 + 5))
    assert len(sent) == 3
    assert len(notices) == 1 and "Maa will meet you today at 18:30" in notices[0] and "Maa" in notices[0]
    assert [p for p in pushed if "plan" in p[0]][0][1].startswith("Maa will meet you today at 18:30")
    monkeypatch.setattr(W.time, "time", lambda: T0.timestamp() + 60)  # plans show for 24 h after T0
    W.note_sent("Maa", "+91 90000 00002", "sorry maa, free at 7.30")   # the owner answers via phone_message
    st = W._load()
    assert st["convo"]["+919000000002"][-1]["text"] == "sorry maa, free at 7.30"
    assert st["plans"]["+919000000002"]["answered"]
    chat = W.whatsapp_inbox()["chats"][0]
    assert chat["chat"] == "Maa" and "you answered" in chat["plan"]
    assert [x["who"] for x in chat["messages"]][-2:] == ["rose", "me"]


def test_never_list_keeps_rose_quiet_but_logs(env, monkeypatch, tmp_path):
    cfg, pushed, sent = env
    (tmp_path / "switch.json").write_text('{"on": true, "mode": "chat", "never": "Boss, +91 90000 00009"}')
    monkeypatch.setattr(W, "ai_reply", lambda *a: {"reply": "hey 🙂", "plan": ""})
    monkeypatch.setattr(W, "_pending", {})
    W.tick("", T0)
    for s0 in (1, 5):
        W.tick("\n".join([rec("919000000008@s.whatsapp.net", "Boss", "status?", MS0 + 1000),
                          rec("919000000009@s.whatsapp.net", "Ravi", "yo", MS0 + 1000),
                          rec("919000000007@s.whatsapp.net", "Asha", "hii", MS0 + 1000)]), T0.replace(second=s0))
    assert sent == [("+919000000007", "hey 🙂")]                # Boss by name, Ravi by number: no reply
    assert {c["chat"] for c in W.whatsapp_inbox()["chats"]} == {"Boss", "Ravi", "Asha"}


def test_important_people_and_urgent_words_alert_even_when_off(env, tmp_path):
    cfg, pushed, sent = env
    cfg["whatsapp_autoreply_enabled"] = False
    (tmp_path / "switch.json").write_text('{"on": false, "vip": "Maa"}')
    W.tick("", T0)
    W.tick(rec("919000000002@s.whatsapp.net", "Maa", "beta?", MS0 + 1000), T0)
    W.tick(rec("919000000002@s.whatsapp.net", "Maa", "hello", MS0 + 2000), T0)       # within 5 min: quiet
    W.tick(rec("919000000005@s.whatsapp.net", "Abhishek", "URGENT call me", MS0 + 3000), T0)
    W.tick(rec("919000000006@s.whatsapp.net", "Sunil", "how you doing", MS0 + 4000), T0)
    W.tick(rec("1203630@g.us", "Family: Dad", "urgent!!", MS0 + 5000), T0)            # groups never
    alerts = [p for p in pushed if p[0].startswith("💬")]
    assert [a[0] for a in alerts] == ["💬 Maa", "💬 Abhishek · urgent"] and sent == []


def test_morning_digest_once_after_time(env, monkeypatch):
    cfg, pushed, sent = env
    cfg["whatsapp_autoreply_enabled"] = False
    notices = []
    monkeypatch.setattr(W, "_post_notice", notices.append)
    monkeypatch.setattr(W, "_digest_done", "")
    monkeypatch.setattr(W, "_groq_text", lambda system, user: "Abhishek: picnic Sat, wants you free\nSambit: stickers")
    night = T0.replace(hour=1)
    W.tick("", night)
    W.tick(rec("919000000005@s.whatsapp.net", "Abhishek", "picnic sat?", MS0 + 1000), night)
    W.tick(rec("919000000004@s.whatsapp.net", "Sambit", "Sticker", MS0 + 2000), night)
    p = []
    assert W.digest(T0.replace(hour=7, minute=0), push=lambda *a, **k: p.append(a)) == ""   # not 07:30 yet
    out = W.digest(T0.replace(hour=7, minute=31), push=lambda *a, **k: p.append(a))
    assert out.startswith("Abhishek") and p[0][0] == "🌅 WhatsApp: 2 messages from 2 chats"
    import time as _t
    _t.sleep(0.05)
    assert notices and "Sambit" in notices[0]
    assert W.digest(T0.replace(hour=8), push=lambda *a, **k: p.append(a)) == "" and len(p) == 1  # once a day
    assert len(W.whatsapp_inbox()["chats"]) == 2                                             # still unread


def test_reply_goes_to_the_number_that_texted(env):
    W.tick("", T0)
    W.tick(rec("919000000005@s.whatsapp.net", "Abhishek Rao", "picnic sat?", MS0 + 1000), T0)
    assert W.inbox_contact("abhishek rao") == ("Abhishek Rao", "+919000000005")
    assert W.inbox_contact("Abhishek") == ("Abhishek Rao", "+919000000005")    # only one Abhishek texted
    assert W.inbox_contact("Ravi") is None and W.inbox_contact("+91 9000") is None


def test_no_repeats_and_emoji_diet():
    assert W._repeats("haha why, need a quick intro? 😅", ["haha why, need a quick intro? 😆"])
    assert not W._repeats("it's basically physics of tiny particles", ["haha why, need a quick intro?"])
    assert W._emoji_diet("nice 😂🔥 bro 👍", []) == "nice 😂🔥 bro"          # one emoji (cluster) only
    assert W._emoji_diet("nice 😂", ["ok 👍", "sure"]) == "nice"             # had one recently: none now
    assert W._emoji_diet("👍", ["ok 👍"]) == "👍"


def test_butler_mode_keeps_talking_without_emoji(env, monkeypatch, tmp_path):
    cfg, pushed, sent = env
    (tmp_path / "switch.json").write_text('{"on": true, "mode": "butler"}')
    got = []
    answers = iter(["Good day. Sam is occupied; do leave your message.", "Noted, I shall pass it on."])
    monkeypatch.setattr(W, "ai_reply", lambda m, h, mode, note: got.append(mode) or next(answers))
    monkeypatch.setattr(W, "_pending", {})
    tag = "919000000005@s.whatsapp.net"
    W.tick("", T0)
    for txt, s0 in (("hey", 1), ("tell him to call me", 10)):
        W.tick(rec(tag, "Abhishek", txt, MS0 + 1000), T0.replace(second=s0))
        W.tick(rec(tag, "Abhishek", txt, MS0 + 1000), T0.replace(second=s0 + 5))
    assert len(sent) == 2 and got == ["butler", "butler"]           # interactive: no 30-min cooldown
    assert W.switch()["mode"] == "butler"
