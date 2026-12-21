"""Phone actions by name, not by guessed pixels: call someone, message them on WhatsApp/SMS, tap a button by its
label. Built on Android itself:

* contacts: `content query` on the contacts provider (read-only);
* call: the CALL intent with tel:<number>;
* WhatsApp: api.whatsapp.com/send?phone=..&text=.. opened in WhatsApp (chat opens with the message typed in);
  SMS: the SENDTO smsto: intent with sms_body;
* buttons: `uiautomator dump` gives every on-screen element with its text / content-desc / bounds (tree-first,
  like ui_* on the laptop); we tap the centre of the matched element.

Every message is read back before Send (the input box must hold exactly the text) and after (box empty, text in
the chat). Calling and sending need confirm=true: Rose passes it only when the user clearly asked.
"""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote

from rose.common import ToolError, _log
from rose.config import load_config
from rose.tools import phone

MAX_MSG = 2000
SENDISH = re.compile(r"^(send|call|pay|delete|remove|post|submit|confirm|buy|place order|transfer)\b", re.I)
_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


# ---------------- screen tree ----------------

def _ui() -> list[dict]:
    """Every element on the phone screen: through Portal while phone Jarvis is on (about 2x faster), else
    uiautomator dump."""
    from rose.tools import phone_jarvis
    nodes = phone_jarvis.read_nodes()
    if nodes is not None:
        return nodes
    raw = phone._adb("exec-out", "uiautomator", "dump", "/dev/tty", timeout=20)
    xml = raw[raw.find("<?xml"):raw.rfind(">") + 1] if "<?xml" in raw else ""
    if not xml:
        raise ToolError("Couldn't read the phone screen (is it awake and unlocked?).")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise ToolError("The phone sent an unreadable screen tree; try again.") from None
    out = []
    for n in root.iter("node"):
        m = _BOUNDS.match(n.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        out.append({"text": n.get("text", ""), "desc": n.get("content-desc", ""), "id": n.get("resource-id", ""),
                    "cls": n.get("class", "").rsplit(".", 1)[-1], "clickable": n.get("clickable") == "true",
                    "pkg": n.get("package", ""), "x": (x1 + x2) // 2, "y": (y1 + y2) // 2,
                    "x1": x1, "x2": x2})
    return out


def _wait_ui(pred, seconds: float):
    end = time.monotonic() + seconds
    while True:
        try:
            nodes = _ui()
            hit = pred(nodes)
            if hit:
                return hit
        except ToolError:
            pass
        if time.monotonic() > end:
            return None
        time.sleep(0.6)


def _tap(node: dict) -> None:
    phone._shell("input", "tap", str(node["x"]), str(node["y"]))


def _awake() -> None:
    phone._shell("input", "keyevent", "KEYCODE_WAKEUP")
    out = phone._adb("shell", "dumpsys window | grep -iE 'mDreamingLockscreen|isKeyguardShowing|mShowingLockscreen'")
    if re.search(r"(isKeyguardShowing|mDreamingLockscreen|mShowingLockscreen)=true", out):
        raise ToolError("The phone is locked. In the Rose app call phone_unlock (it asks the user for the PIN "
                        "privately; never ask for a PIN in chat), then try again. Otherwise the user unlocks it.")


def phone_ui_list(filter: str = "") -> list[dict]:
    """Buttons/labels on the phone screen (text, description, clickable), from the screen tree; filter by text."""
    _awake()
    f = filter.strip().lower()
    items = []
    for n in _ui():
        label = n["text"] or n["desc"]
        if not label or (f and f not in label.lower()):
            continue
        items.append({"text": n["text"][:80], "desc": n["desc"][:80], "id": n["id"].rsplit("/", 1)[-1],
                      "clickable": n["clickable"]})
    return items[:120]


def phone_click_text(target: str, pick: int = 0, confirm: bool = False) -> str:
    """Tap a phone button/item by its visible text or description (exact screen-tree position, no guessing).
    Several matches: lists them; pass pick=N. Send/Call/Pay-like buttons need confirm."""
    t = target.strip().lower()
    if not t:
        raise ToolError("Say what to tap.")
    _awake()
    nodes = [n for n in _ui() if n["text"] or n["desc"]]
    exact = [n for n in nodes if t in (n["text"].lower(), n["desc"].lower())]
    hits = exact or [n for n in nodes if t in n["text"].lower() or t in n["desc"].lower()]
    if not hits:
        raise ToolError(f"Nothing labelled '{target}' on the phone screen. phone_ui_list shows what's there.")
    if len(hits) > 1 and not pick:
        lines = "\n".join(f"{i}. {(n['text'] or n['desc'])[:60]} ({n['cls']}, y={n['y']})" for i, n in enumerate(hits, 1))
        raise ToolError(f"Several matches for '{target}':\n{lines}\nCall again with pick=N.")
    if pick and not 1 <= pick <= len(hits):
        raise ToolError(f"pick must be 1..{len(hits)}.")
    n = hits[(pick or 1) - 1]
    label = n["text"] or n["desc"]
    if SENDISH.search(label) and not confirm:
        raise ToolError(f"'{label}' may send, call or pay. If the user asked for it, call again with confirm=true.")
    _tap(n)
    return f"Tapped '{label[:60]}' on the phone."


# ---------------- contacts ----------------

def _cc() -> str:
    return re.sub(r"\D", "", str(load_config().get("phone_country_code", "91"))) or "91"


def _norm_number(raw: str) -> str:
    """'+91 98765-43210', '098765 43210', '9876543210' -> '+919876543210'."""
    s = raw.strip()
    digits = re.sub(r"\D", "", s)
    if not digits:
        return ""
    if s.startswith("+"):
        return "+" + digits
    if s.startswith("00"):
        return "+" + digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        return "+" + _cc() + digits[1:]
    if len(digits) == 10:
        return "+" + _cc() + digits
    return "+" + digits if len(digits) > 10 else digits


_contacts_cache: tuple[float, dict[str, dict]] | None = None
CONTACTS_TTL = 300.0  # `content query` boots a Java VM on the phone (~2 s); contacts rarely change mid-task


def _contacts() -> dict[str, dict]:
    """Phone contacts by name (kept in memory for CONTACTS_TTL; never written to disk)."""
    global _contacts_cache
    if _contacts_cache and time.monotonic() - _contacts_cache[0] < CONTACTS_TTL:
        return _contacts_cache[1]
    people = _contacts_uncached()
    if people:
        _contacts_cache = (time.monotonic(), people)
    return people


def _contacts_uncached() -> dict[str, dict]:
    out = phone._adb("shell", "content query --uri content://com.android.contacts/data/phones "
                              "--projection display_name:data1:is_primary:is_super_primary", timeout=20)
    people: dict[str, dict] = {}
    for line in out.splitlines():
        m = re.search(r"display_name=(.*?), data1=(.*?), is_primary=(\d+), is_super_primary=(\d+)", line)
        if not m:
            continue
        name, num = m.group(1).strip(), _norm_number(m.group(2))
        if not name or not num or name == "NULL":
            continue
        p = people.setdefault(name, {"name": name, "numbers": [], "primary": ""})
        if num not in p["numbers"]:
            p["numbers"].append(num)
        if m.group(3) == "1" or m.group(4) == "1":
            p["primary"] = num
    return people


def _find(who: str, people: dict[str, dict], fuzzy: bool = True) -> list[dict]:
    q = re.sub(r"\s+", " ", who.strip().lower())
    names = list(people)
    exact = [n for n in names if n.lower() == q]
    if exact:
        return [people[n] for n in exact]
    words = q.split()
    contains = [n for n in names if all(w in n.lower() for w in words)]
    if contains:
        starts = [n for n in contains if n.lower().startswith(q)]
        return [people[n] for n in (starts if len(starts) == 1 else contains)]
    if not fuzzy:
        return []
    close = difflib.get_close_matches(q, [n.lower() for n in names], n=5, cutoff=0.72)
    return [people[n] for n in names if n.lower() in close]


def phone_contacts(query: str) -> list[dict]:
    """Search the phone's contacts by name (fuzzy): names and numbers."""
    if not query.strip():
        raise ToolError("Give a name to search for.")
    return [{"name": p["name"], "numbers": p["numbers"][:4]} for p in _find(query, _contacts())[:10]]


def _resolve(who: str) -> tuple[str, str]:
    """(display name, +E.164 number) for a contact name or a number; ToolError if unclear."""
    if re.fullmatch(r"[\d\s()+-]{7,}", who.strip()):
        return who.strip(), _norm_number(who)
    people = _contacts()
    # Exact name or all words in the name only: a merely similar name is never used to call or send
    # (2026-12-07: "Prachi's wedding" went to the contact "Prachi's Dad").
    hits = _find(who, people, fuzzy=False)
    if not hits:
        close = _find(who, people)
        hint = (" Similar names: " + "; ".join(p["name"] for p in close[:5]) + ". Don't pick one yourself: ask "
                "the user who they meant.") if close else " phone_contacts searches them."
        raise ToolError(f"No contact named '{who}' on the phone. Nothing was sent. If it's a WhatsApp group, "
                        f"groups can't be messaged yet: tell the user.{hint}")
    if len(hits) > 1:
        raise ToolError("Several contacts match: " + "; ".join(f"{p['name']} ({', '.join(p['numbers'][:2])})"
                                                                for p in hits[:6]) + ". Ask the user which one.")
    p = hits[0]
    if p["primary"]:
        return p["name"], p["primary"]
    if len(p["numbers"]) > 1:
        raise ToolError(f"{p['name']} has several numbers: {', '.join(p['numbers'][:4])}. Ask the user which one "
                        "and pass it as who.")
    return p["name"], p["numbers"][0]


# ---------------- call / message ----------------

def phone_call(who: str, confirm: bool = False) -> str:
    """Call a contact (name: exact, or all its words) or number from the phone. Needs confirm=true (pass it when the user asked)."""
    name, number = _resolve(who)
    if not confirm:
        raise ToolError(f"This calls {name} ({number}). If the user asked for it, call again with confirm=true.")
    _awake()
    phone._shell("am", "start", "-a", "android.intent.action.CALL", "-d", f"tel:{number}")
    time.sleep(2.5)
    state = phone._adb("shell", "dumpsys telephony.registry | grep -m1 mCallState")
    if "mCallState=0" in state:
        return f"Asked the phone to call {name} ({number}), but no call started (check the phone)."
    return f"Calling {name} ({number}) on the phone."


def _find_node(nodes, ids=(), descs=(), texts=()):
    for n in nodes:
        if (n["id"] and n["id"].rsplit("/", 1)[-1] in ids) or (n["desc"] and n["desc"].lower() in descs) \
                or (n["text"] and n["text"].lower() in texts):
            return n
    return None


def _whatsapp_recipient(who: str, tool: str) -> tuple[str, str]:
    """(name, number) of ONE person on WhatsApp. Someone who just texted: the exact chat they wrote from.
    A WhatsApp group: ToolError (only people can be sent to)."""
    from rose import whatsapp_autoreply
    group = whatsapp_autoreply.inbox_group(who)
    if group:
        raise ToolError(f"'{group}' is a WhatsApp group. {tool} can only send to one person, so nothing "
                        "was sent. Tell the user to post it in the group themselves.")
    return whatsapp_autoreply.inbox_contact(who) or _resolve(who)


def phone_message(who: str, message: str, app: str = "whatsapp", confirm: bool = False) -> str:
    """Send a message to ONE person: contact name exactly as the user said it, or a number; app whatsapp
    (default) or sms. Groups can't be messaged: say so, never pick a similar name. Needs confirm=true."""
    message = message.strip()
    if not message:
        raise ToolError("Give the message text.")
    if len(message) > MAX_MSG:
        raise ToolError(f"Message too long ({len(message)} chars, max {MAX_MSG}).")
    app = app.strip().lower()
    if app not in ("whatsapp", "sms"):
        raise ToolError("app must be 'whatsapp' or 'sms'.")
    name, number = _whatsapp_recipient(who, "phone_message") if app == "whatsapp" else _resolve(who)
    if not confirm:
        raise ToolError(f"This sends to {name} ({number}) on {app}: \"{message[:120]}\". If the user asked for it, "
                        "call again with confirm=true.")
    return _send_message(name, number, message, app)


def _send_message(name: str, number: str, message: str, app: str, check_sent: bool = True) -> str:
    """Open the chat with the text, tap Send. check_sent=False (WhatsApp auto-reply) skips
    note_sent (the auto-reply logs its own reply). No read-back and no after-send wait."""
    _awake()
    if app == "whatsapp":
        url = f"https://api.whatsapp.com/send?phone={number.lstrip('+')}&text={quote(message, safe='')}"
        phone._shell("am", "start", "-a", "android.intent.action.VIEW", "-d", url, "-p", "com.whatsapp")
        ids, descs = ("send",), ("send",)
    else:
        phone._shell("am", "start", "-a", "android.intent.action.SENDTO", "-d", f"smsto:{number}",
                     "--es", "sms_body", message)
        ids, descs = ("compose_message_send_button", "send_message_button_icon"), ("send sms", "send message", "send")

    def ready(nodes):
        if any("isn't on whatsapp" in (n["text"] or "").lower() or "not on whatsapp" in (n["text"] or "").lower()
               for n in nodes):
            return "notwa"
        send = _find_node(nodes, ids=ids, descs=descs)
        return (send, nodes) if send else None

    time.sleep(0.7)  # let the chat open first: a screen read of the old screen is a wasted ~3 s
    got = _wait_ui(ready, 12)
    if got == "notwa":
        raise ToolError(f"{name} ({number}) isn't on WhatsApp. Try app='sms'.")
    if not got:
        raise ToolError(f"The {app} chat with {name} didn't open with a Send button. Nothing was sent; check the phone.")
    send, nodes = got
    _tap(send)  # no read-back before Send (user's choice, 2026-12-06): it blocked sends during calls
    if app == "whatsapp":  # the owner's own bubbles on screen teach Rose how he texts this person (rose/talk.py)
        from rose import talk
        talk.harvest(name, number, nodes)
    if app == "whatsapp" and check_sent:  # the user's own message: Rose's WhatsApp inbox and auto-reply should know it
        from rose import whatsapp_autoreply
        whatsapp_autoreply.note_sent(name, number, message)
    return f"Sent to {name} ({number}) on {app}: \"{message[:120]}\"."  # no after-send wait (user's choice)


# ---------------- WhatsApp voice note ----------------

MAX_VOICE_NOTE = 1500
VOICE_NOTE_VOICE = "af_heart"  # Kokoro voice (Piper sounded too robotic, 2026-12-20)
KOKORO_HOME = Path(os.environ.get("ROSE_KOKORO_HOME", Path.home() / ".local" / "share" / "rose-kokoro"))
KOKORO_HELPER = Path(__file__).resolve().parent.parent / "kokoro_helper.py"
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


def _kokoro(text: str) -> bytes:
    """WAV of `text` in Rose's Kokoro voice, made by the Kokoro sidecar (its own venv; slow is fine)."""
    py = KOKORO_HOME / "venv" / "bin" / "python"
    if not py.exists() or not (KOKORO_HOME / "models" / "kokoro-v1.0.onnx").exists():
        raise ToolError("Kokoro voice isn't installed (run scripts/setup_kokoro.sh in rose-MCP). Nothing was sent.")
    voice = str(load_config().get("voice_note_voice", VOICE_NOTE_VOICE) or VOICE_NOTE_VOICE)
    with tempfile.TemporaryDirectory(prefix="rose-vn-") as d:
        out = Path(d) / "note.wav"
        try:
            p = subprocess.run([str(py), "-I", str(KOKORO_HELPER), voice, "1.0", str(out)], input=text,
                               capture_output=True, text=True, timeout=300, cwd=str(KOKORO_HOME))
        except subprocess.TimeoutExpired:
            raise ToolError("Kokoro took longer than 300 s. Nothing was sent.") from None
        if p.returncode or not out.exists():
            raise ToolError("Kokoro failed: " + (p.stderr or "no output").strip()[-300:] + " Nothing was sent.")
        return out.read_bytes()


def _voice_note_in_chat(nodes: list[dict], name: str, sent_at: float) -> bool:
    """The chat with `name` is open and its newest bubble is our audio message, stamped this minute or the last."""
    if not any(n["id"].endswith("conversation_contact_name") and name.lower() in n["text"].lower() for n in nodes):
        return False
    bubbles = [n for n in nodes if n["desc"].startswith(("You, audio message", "You, voice message"))]
    if not bubbles:
        return False
    stamp = _CLOCK.search(max(bubbles, key=lambda n: n["y"])["desc"])
    if not stamp:
        return False
    ok = set()
    for t in (sent_at - 60, sent_at, sent_at + 60):  # phone clock may show 12 h or 24 h time
        lt = time.localtime(t)
        ok |= {(lt.tm_hour, lt.tm_min), (lt.tm_hour % 12 or 12, lt.tm_min)}
    return (int(stamp.group(1)), int(stamp.group(2))) in ok


# Buttons that finish a share without sending anything else: a system share sheet / "Send to X?" dialog, or
# WhatsApp's preview screen. Roshan saw one of these after phone_voice_note on 2026-12-20 and had to press it.
_SHARE_CONFIRM = {"ok", "send", "share", "share now", "send now"}
_SHARE_PKGS = ("com.whatsapp", "android", "com.android.intentresolver", "com.android.systemui")


def _share_confirm(nodes: list[dict], name: str) -> dict | None:
    """The OK/Send/Share button of a dialog that stands between the shared clip and the chat, else None.
    Never in an open chat (its Send button sends the typed text) and never in another app."""
    if any(n["id"].endswith("conversation_contact_name") for n in nodes):
        return None
    targets = _SHARE_CONFIRM | {f"send to {name.lower()}"}
    for n in nodes:
        if n["pkg"] not in _SHARE_PKGS:
            continue
        label = (n["text"] or n["desc"]).strip().lower()
        if label in targets or (n["pkg"] == "com.whatsapp" and n["id"].rsplit("/", 1)[-1] == "send"):
            return n
    return None


_render_pool = None


def _start_render(text: str):
    """Kokoro + Opus for `text` in a worker thread; returns a Future of the Ogg/Opus bytes."""
    global _render_pool
    from concurrent.futures import ThreadPoolExecutor

    from rose.tools import phone_guard
    if _render_pool is None:
        _render_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="voice-note-tts")
    return _render_pool.submit(lambda: phone_guard._to_opus(_kokoro(text)))


def phone_voice_note(who: str, text: str, confirm: bool = False) -> str:
    """WhatsApp voice note to ONE person in Rose's voice saying `text` (the user's own words, never empty).
    Contact exactly as said, or a number; no groups, never a similar name. Needs confirm=true."""
    text = text.strip()
    if not text:
        raise ToolError("Give the words for the voice note.")
    if len(text) > MAX_VOICE_NOTE:
        raise ToolError(f"Voice note text too long ({len(text)} chars, max {MAX_VOICE_NOTE}). Send it as "
                        "several voice notes, or as a text with phone_message.")
    from rose import guard, voice_prerender
    from rose.tools import phone_guard
    t0 = time.time()
    marks: dict = {}
    aid = guard.running_approval_id()  # approved after a pause: the clip was made while the user decided
    render = None
    if confirm and not (aid and voice_prerender.has(aid)):
        # No clip waiting (e.g. inside an approval window the call runs at once): start Kokoro now, so its
        # ~0.35 s per second of speech overlaps the contact lookup and waking the phone (sends nothing).
        render = _start_render(text)
    name, number = _whatsapp_recipient(who, "phone_voice_note")
    marks["recipient"] = time.time() - t0
    if not confirm:
        raise ToolError(f"This sends {name} ({number}) a WhatsApp voice note in Rose's voice saying: "
                        f"\"{text[:120]}\". If the user asked for it, call again with confirm=true.")
    _awake()
    marks["awake"] = time.time() - t0
    clip = voice_prerender.take(aid, text) if aid and render is None else None
    prerendered = clip is not None
    if clip is None:
        clip = render.result() if render is not None else phone_guard._to_opus(_kokoro(text))
    marks["audio_ready"] = time.time() - t0
    uri = phone_guard._push_audio(clip, ext="ogg")
    marks["pushed"] = time.time() - t0
    sent_at = time.time()
    # With a jid, WhatsApp sends the shared clip to that chat straight away (no preview screen).
    phone._shell("am", "start", "-a", "android.intent.action.SEND", "-t", "audio/ogg",
                 "--eu", "android.intent.extra.STREAM", uri, "--es", "jid", f"{number.lstrip('+')}@s.whatsapp.net",
                 "--grant-read-uri-permission", "-p", "com.whatsapp")
    time.sleep(1.0)
    taps = []

    def seen(nodes):
        if any("not on whatsapp" in t or "isn't on whatsapp" in t for t in (n["text"].lower() for n in nodes)):
            return "notwa"
        if _voice_note_in_chat(nodes, name, sent_at):
            return True
        button = _share_confirm(nodes, name) if len(taps) < 2 else None  # share sheet, then maybe "Send to X?"
        if button:
            _tap(button)
            taps.append((button["text"] or button["desc"]).strip())
            time.sleep(0.8)
        return None

    got = _wait_ui(seen, 12)
    if not got and taps:  # after the tap WhatsApp may go back to the last app: open the chat (sends nothing)
        phone._shell("am", "start", "-a", "android.intent.action.VIEW", "-d",
                     f"https://api.whatsapp.com/send?phone={number.lstrip('+')}", "-p", "com.whatsapp")
        time.sleep(1.0)
        got = _wait_ui(lambda nodes: _voice_note_in_chat(nodes, name, sent_at), 8)
    marks["confirmed"] = time.time() - t0
    _log({"event": "voice_note_timing", "chars": len(text), "prerendered": prerendered, "seen": bool(got),
          "taps": len(taps), **{k: round(v, 2) for k, v in marks.items()}})
    if got == "notwa":
        raise ToolError(f"{name} ({number}) isn't on WhatsApp. Nothing was sent.")
    if not got:
        return (f"Asked WhatsApp to send {name} ({number}) the voice note, but couldn't see it in the chat. "
                "Don't send it again: check the phone first.")
    from rose import whatsapp_autoreply  # the user's own words: Rose's WhatsApp inbox and auto-reply should know
    whatsapp_autoreply.note_sent(name, number, f"[voice note] {text}")
    pressed = f" (pressed {', '.join(repr(t) for t in taps)} on the phone)" if taps else ""
    return f"Sent {name} ({number}) a WhatsApp voice note in Rose's voice{pressed}: \"{text[:120]}\"."
