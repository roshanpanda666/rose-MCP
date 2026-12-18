"""Local fast path: simple, known spoken commands run without a model round trip.

"open firefox", "focus code", "click Sign in", "press ctrl+l", "type hello there", "Jarvis stop", plus window
moves ("snap code to the left", "maximize this", "tile code and firefox", "move firefox to monitor two",
"workspace two"), web addresses ("open github dot com"), volume/brightness ("volume up", "set volume to forty"),
media ("pause", "next song"), "lock the screen" and timers ("set a timer for five minutes"): ROSE
already knows how to do these, so the voice host (rose/face_electron.py) resolves them here and skips the
model entirely (~2 s median round trip in the logs, up to 17 s at p90). Anything else, anything ambiguous,
and anything that could send, submit, delete or pay goes to the model as before.

A command is only taken locally when it resolves to exactly one thing ROSE can see right now: an installed
app, one matching window, one on-screen match for the text (from Jarvis's live cache). Otherwise resolve()
returns None and the model handles it. Enter and every other confirm rule still apply: press keys refuses
Enter here (the model path asks the user), and typing refuses newlines.

Incremental (ported in idea from Open Skydive's desktop/incremental.mjs IncrementalPlan): while the user is
still speaking, partial hypotheses are parsed; a "click X" target is located in the live cache and the
preview ring is shown early, so when the sentence ends the click can go at once.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field

# Words that mean the action may send, submit, delete, pay or otherwise not be undoable: never local.
RISKY = re.compile(r"\b(send|sent|submit|delete|remove|erase|wipe|pay|buy|purchase|order|checkout|confirm|post|"
                   r"publish|transfer|merge|deploy|push|shut ?down|restart|reboot|power|format|uninstall|"
                   r"sign out|log ?out|unsubscribe|accept|approve|call|message|reply|forward|enter|return)\b",
                   re.IGNORECASE)
_FILLER = re.compile(r"^(please |can you |could you |hey rose,? |rose,? |jarvis,? )+", re.IGNORECASE)
_W = r"[\w .+-]{1,40}?"  # a window/app name as spoken
_SIDE = (r"(?P<l>(top|bottom|upper|lower)\s+(left|right)|left|right|top|bottom|center|centre|middle)"
         r"(\s+(half|side|corner|of the screen|of the monitor))?")
_LEVEL = r"(?P<s>volume|sound|brightness)"
PATTERNS = [
    ("stop_jarvis", re.compile(r"^(jarvis\W*stop|stop\W*jarvis)\W*$", re.I)),
    ("timer", re.compile(r"^((set|start|make)\s+)?((a|an|the)\s+)?timer\s+(for\s+)?(?P<d>.+?)"
                         r"(\s+(called|named|labell?ed|for)\s+(?P<lb>.+))?$", re.I)),
    ("timer", re.compile(r"^((set|start|make)\s+)?((a|an)\s+)?(?P<d>.+?)\s+timer"
                         r"(\s+(called|named|labell?ed|for)\s+(?P<lb>.+))?$", re.I)),
    ("timer", re.compile(r"^remind\s+me\s+in\s+(?P<d>.+?)\s+to\s+(?P<lb>.+)$", re.I)),
    ("level", re.compile(r"^((turn|crank)\s+)?(the\s+)?(" + _LEVEL + r"\s+(?P<dir>up|down)|(?P<dir2>up|down)\s+"
                         r"(the\s+)?(?P<s2>volume|sound|brightness))(\s+by\s+(?P<n>.+?))?(\s*(percent|%))?$", re.I)),
    ("level", re.compile(r"^((set|change|put|make)\s+)?(the\s+)?" + _LEVEL + r"\s+(to\s+|at\s+)?(?P<abs>.+?)"
                         r"(\s*(percent|%))?$", re.I)),
    ("level", re.compile(r"^(?P<word>louder|quieter|softer|brighter|dimmer)$", re.I)),
    ("mute", re.compile(r"^(?P<x>mute|unmute)(\s+(the\s+)?(sound|audio|volume|laptop|computer|speakers?))?$", re.I)),
    ("media", re.compile(r"^(?P<x>pause|play|resume|unpause)(\s+(the\s+)?(music|song|video|media|playback|track))?$"
                         r"|^(?P<x2>stop)\s+(the\s+)?(music|song|video|media|playback)$"
                         r"|^(?P<x3>next|skip|previous)(\s+(the\s+)?(this\s+)?(song|track|video|one))?$"
                         r"|^(?P<x4>last|skip)\s+(this\s+|the\s+)?(song|track)$", re.I)),
    ("lock", re.compile(r"^lock\s+((the|my)\s+)?(screen|computer|laptop|pc)$", re.I)),
    ("workspace", re.compile(r"^((go|switch)\s+to\s+|show\s+)?(the\s+)?(workspace|desktop)\s+(?P<n>\w+)$", re.I)),
    ("to_workspace", re.compile(r"^(move|send|put)\s+(the\s+)?(?P<w>" + _W + r")(\s+window)?\s+to\s+(the\s+)?"
                                r"(workspace|desktop)\s+(?P<n>\w+)$", re.I)),
    ("to_monitor", re.compile(r"^(move|send|put|throw)\s+(the\s+)?(?P<w>" + _W + r")(\s+window)?\s+to\s+(the\s+)?"
                              r"((?P<other>other|next|second|main|primary)\s+(monitor|screen|display)|"
                              r"(monitor|screen|display)\s+(?P<n>\w+))$", re.I)),
    ("layout", re.compile(r"^(?P<v>maximi[sz]e|minimi[sz]e|restore|unmaximi[sz]e|hide)(\s+(the\s+)?(?P<w>" + _W +
                          r"))?(\s+window)?$", re.I)),
    ("layout", re.compile(r"^(move|snap|put|send|throw|push)\s+(the\s+)?(?P<w>" + _W + r")(\s+window)?\s+"
                          r"((to|on|onto|in|into)\s+(the\s+)?)?" + _SIDE + r"$", re.I)),
    ("tile", re.compile(r"^(tile\s+(?P<a>" + _W + r")\s+and\s+(?P<b>" + _W + r")(\s+side by side)?|(put|place)\s+"
                        r"(?P<a2>" + _W + r")\s+and\s+(?P<b2>" + _W + r")\s+(side by side|next to each other))$",
                        re.I)),
    ("open_url", re.compile(r"^(open|go to|visit|browse to|load|pull up)\s+(the\s+)?((web)?site\s+|page\s+)?"
                            r"(?P<x>.{3,100})$", re.I)),
    ("open_app", re.compile(r"^(open|launch|start)\s+(the\s+)?(?P<x>[\w .+-]{2,40}?)(\s+app)?\W*$", re.I)),
    ("focus_window", re.compile(r"^(focus|switch to|go to)\s+(the\s+)?(?P<x>[\w .+-]{2,40}?)(\s+window)?\W*$", re.I)),
    ("press_keys", re.compile(r"^(press|hit)\s+(?P<x>(ctrl|control|alt|shift|super)(\s*\+\s*|\s+)\w+|escape|esc|tab|"
                              r"f\d{1,2}|page ?down|page ?up|home|end|backspace)\W*$", re.I)),
    ("click", re.compile(r"^(click|tap|press|hit|select)\s+(on\s+)?(the\s+)?(?P<x>[\w .,'@#+-]{1,40}?)"
                         r"(\s+(button|link|tab|menu|option))?\W*$", re.I)),
    ("type", re.compile(r"^type\s+(?P<x>.{1,200})$", re.I)),
]


def parse(text: str) -> dict | None:
    """{'kind', 'arg', 'key'} for a known simple command, else None."""
    raw = " ".join((text or "").split()).strip()
    if PATTERNS[0][1].match(raw.strip(" .!,")):
        return {"kind": "stop_jarvis", "arg": "", "key": "stop_jarvis:"}
    t = _FILLER.sub("", raw).strip()
    if not t:
        return None
    for kind, rx in PATTERNS:
        m = rx.match(t)
        if not m:
            continue
        g = {k: (v or "").strip(" .") for k, v in m.groupdict().items()}
        arg = g.get("x", "")
        extra = _details(kind, g)
        if extra is None:
            continue
        if extra:
            key = extra.pop("_key")
            return {"kind": kind, "arg": key, "key": f"{kind}:{key.lower()}", **extra}
        if kind == "press_keys" and arg:
            arg = re.sub(r"\s*\+\s*|\s+", "+", arg.lower()).replace("control", "ctrl").replace("esc+", "esc")
            arg = {"esc": "Escape", "escape": "Escape", "tab": "Tab", "pagedown": "Page_Down", "page+down": "Page_Down",
                   "pageup": "Page_Up", "page+up": "Page_Up", "home": "Home", "end": "End",
                   "backspace": "BackSpace"}.get(arg, arg)
        if kind in ("click", "open_app", "focus_window") and RISKY.search(arg):
            return None  # "click send", "open the delete dialog": the model (and its confirm rules) decides
        if kind == "type" and ("\n" in arg or RISKY.search(arg) and len(arg.split()) <= 2):
            return None
        return {"kind": kind, "arg": arg, "key": f"{kind}:{arg.lower()}"}
    return None


_ONES = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_ONES.update({"a": 1, "an": 1, "oh": 0, "no": 0})
_TENS = {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)}
_UNITS = {"second": 1, "seconds": 1, "sec": 1, "secs": 1, "minute": 60, "minutes": 60, "min": 60, "mins": 60,
          "hour": 3600, "hours": 3600, "hr": 3600, "hrs": 3600}
_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
            "ninth": 9}
_THIS = {"", "this", "it", "that", "window", "this window", "that window", "current window", "active window"}
_LAYOUTS = {"maximise": "maximize", "maximize": "maximize", "minimise": "minimize", "minimize": "minimize",
            "hide": "minimize", "restore": "restore", "unmaximize": "restore", "unmaximise": "restore",
            "centre": "center", "middle": "center", "upper left": "top_left", "upper right": "top_right",
            "lower left": "bottom_left", "lower right": "bottom_right"}
# Common sites by spoken name, used only when no installed app / open window matches the name.
SITES = {"youtube": "youtube.com", "gmail": "mail.google.com", "github": "github.com", "google": "google.com",
         "google drive": "drive.google.com", "google calendar": "calendar.google.com", "reddit": "reddit.com",
         "linkedin": "linkedin.com", "netflix": "netflix.com", "whatsapp web": "web.whatsapp.com",
         "hacker news": "news.ycombinator.com", "wikipedia": "wikipedia.org", "amazon": "amazon.com"}
_DOMAIN = re.compile(r"^(https?://)?([a-z0-9-]+\.)+[a-z]{2,12}(/[\w./?=&%#~+-]*)?$")


def number(text: str) -> int | None:
    """'forty five' / '45' / 'a hundred' -> int; None if it isn't just a number."""
    toks = (text or "").lower().replace("-", " ").split()
    cur, seen = 0, False
    for t in toks:
        if t == "and" and seen:
            continue
        if t.isdigit():
            cur, seen = cur + int(t), True
        elif t in _ONES:
            cur, seen = cur + _ONES[t], True
        elif t in _TENS:
            cur, seen = cur + _TENS[t], True
        elif t == "hundred":
            cur, seen = max(cur, 1) * 100, True
        else:
            return None
    return cur if seen else None


def duration(text: str) -> int | None:
    """'five minutes', '1 hour and 30 minutes', 'a minute and a half', 'half an hour', '90 seconds' -> seconds."""
    t = re.sub(r"\bhalf\s+an?\s+hour\b", "thirty minutes", (text or "").lower().replace("-", " "))
    toks = re.sub(r"(\d)(s|m|h)\b", r"\1 \2", t).split()
    toks = [{"s": "seconds", "m": "minutes", "h": "hours"}.get(x, x) for x in toks]
    total, buf, last = 0, [], None
    for tok in toks:
        if tok in _UNITS:
            half = buf[-3:] == ["and", "a", "half"]
            n = number(" ".join(buf[:-3] if half else buf))
            if n is None:
                return None
            total += n * _UNITS[tok] + (_UNITS[tok] // 2 if half else 0)
            buf, last = [], tok
        elif tok == "and" and not buf:
            continue
        else:
            buf.append(tok)
    if buf:
        if buf in (["a", "half"], ["and", "a", "half"]) and last:
            total += _UNITS[last] // 2
        else:
            return None
    return total or None


def _url(spoken: str) -> str | None:
    u = re.sub(r"\s*\b(dot)\b\s*", ".", spoken.lower())
    u = re.sub(r"\s*\b(slash)\b\s*", "/", u).replace(" ", "")
    return u if _DOMAIN.match(u) else None


def _details(kind: str, g: dict) -> dict | None:
    """Extra fields for the newer command kinds ({} = none needed); None = this pattern doesn't really apply."""
    if kind == "timer":
        secs = duration(g.get("d", ""))
        if not secs:
            return None
        label = g.get("lb", "")
        return {"_key": f"{secs}s {label}".strip(), "seconds": secs, "label": label}
    if kind == "level":
        setting = (g.get("s") or g.get("s2") or "").lower().replace("sound", "volume")
        if g.get("word"):
            w = g["word"].lower()
            setting = "brightness" if w in ("brighter", "dimmer") else "volume"
            return {"_key": f"{setting} {'+' if w in ('louder', 'brighter') else '-'}10", "setting": setting,
                    "delta": 10 if w in ("louder", "brighter") else -10}
        if g.get("abs"):
            n = number(g["abs"])
            if n is None or n > 100:
                return None
            return {"_key": f"{setting} ={n}", "setting": setting, "value": n}
        step = number(g["n"]) if g.get("n") else 10
        if step is None:
            return None
        sign = 1 if (g.get("dir") or g.get("dir2")).lower() == "up" else -1
        return {"_key": f"{setting} {sign * step:+d}", "setting": setting, "delta": sign * step}
    if kind == "mute":
        return {"_key": g["x"].lower(), "on": g["x"].lower() == "mute"}
    if kind == "media":
        w = (g.get("x") or g.get("x2") or g.get("x3") or g.get("x4")).lower()
        action = {"pause": "pause", "play": "play", "resume": "play", "unpause": "play", "stop": "stop",
                  "next": "next", "skip": "next", "previous": "previous", "last": "previous"}[w]
        return {"_key": action, "action": action}
    if kind == "lock":
        return {"_key": "screen"}
    if kind in ("workspace", "to_workspace"):
        n = number(g["n"]) or _ORDINAL.get(g["n"].lower())
        if not n:
            return None
        return {"_key": f"{g.get('w', '')} {n}".strip(), "number": n, "window_name": g.get("w", "")}
    if kind == "to_monitor":
        other = (g.get("other") or "").lower()
        if other in ("main", "primary"):
            mon = 0
        elif other == "second":
            mon = 1
        elif other:
            mon = None  # "other/next": the one it isn't on, worked out in resolve()
        else:
            n = number(g["n"]) or _ORDINAL.get(g["n"].lower())
            if not n:
                return None
            mon = n - 1  # spoken monitors count from one; list_monitors from zero
        return {"_key": f"{g['w']} {other or mon}", "window_name": g["w"], "monitor": mon}
    if kind == "layout":
        v = (g.get("v") or g.get("l") or "").lower()
        v = re.sub(r"\s+", " ", v)
        layout = _LAYOUTS.get(v, v.replace(" ", "_"))
        return {"_key": f"{g.get('w', '')} {layout}".strip(), "window_name": g.get("w", ""), "layout": layout}
    if kind == "tile":
        a, b = g.get("a") or g.get("a2"), g.get("b") or g.get("b2")
        return {"_key": f"{a} | {b}", "a": a, "b": b}
    if kind == "open_url":
        url = _url(g["x"])
        return {"_key": url, "url": url} if url else None
    return {}


def _one_window(name: str) -> dict | None:
    """The one open window `name` means ('this'/'it' = the active one); None if none or several."""
    from rose.tools import apps
    q = " ".join((name or "").lower().split())
    wins = apps.list_windows()
    if q in _THIS:
        hits = [w for w in wins if w.get("active")]
    else:
        hits = [w for w in wins if q in (w.get("title") or "").lower() or q in (w.get("app") or "").lower()]
    return hits[0] if len(hits) == 1 else None


def resolve(intent: dict | None) -> dict | None:
    """Check ROSE can do it unambiguously right now; returns the intent with what it resolved to, or None."""
    if not intent:
        return None
    kind, arg = intent["kind"], intent["arg"]
    try:
        if kind == "stop_jarvis":
            from rose import jarvis
            return intent if jarvis.running() else None
        if kind == "open_app":
            from rose.tools import apps
            apps_ = apps._installed_apps()
            q = arg.lower()
            hits = [i for i, n in apps_.items() if i.lower() == q or n.lower() == q]
            if len(hits) == 1:
                return {**intent, "app": hits[0]}
            return _site(intent) if not hits else None
        if kind == "focus_window":
            from rose.tools import apps
            q = arg.lower()
            hits = [w for w in apps.list_windows() if q in (w.get("title") or "").lower()
                    or q in (w.get("app") or "").lower()]
            if len(hits) == 1:
                return {**intent, "window": hits[0]["id"]}
            return _site(intent) if not hits else None
        if kind in ("layout", "to_workspace", "to_monitor"):
            w = _one_window(intent["window_name"])
            if w is None:
                return None
            if kind == "to_monitor" and intent["monitor"] is None:
                from rose.tools.screenshot import monitors
                mons = monitors()
                if len(mons) != 2:
                    return None  # "the other monitor" only means one thing with exactly two
                cx = w.get("x", 0) + w.get("width", 0) // 2
                cy = w.get("y", 0) + w.get("height", 0) // 2
                on = next((m["index"] for m in mons if m["x"] <= cx < m["x"] + m["width"]
                           and m["y"] <= cy < m["y"] + m["height"]), mons[0]["index"])
                return {**intent, "window": w["id"], "monitor": next(m["index"] for m in mons if m["index"] != on)}
            return {**intent, "window": w["id"]}
        if kind == "tile":
            a, b = _one_window(intent["a"]), _one_window(intent["b"])
            if a is None or b is None or a["id"] == b["id"]:
                return None
            return {**intent, "wa": a["id"], "wb": b["id"]}
        if kind in ("timer", "level", "mute", "media", "lock", "workspace", "open_url"):
            return intent
        if kind == "click":
            from rose import jarvis
            from rose.tools.pointer import _dedupe, _norm
            cands = jarvis.cache_candidates(_norm(arg), "active_window")
            cands = _dedupe(cands) if cands else []
            return {**intent, "cand": cands[0]} if len(cands) == 1 else None
        if kind in ("press_keys", "type"):
            return intent
    except Exception:
        return None
    return None


def _site(intent: dict) -> dict | None:
    """'open youtube' with no YouTube app or window: the site, if it's a well-known one."""
    url = SITES.get(" ".join(intent["arg"].lower().split()))
    if not url:
        return None
    return {**intent, "kind": "open_url", "url": url}


def run(intent: dict) -> str:
    """Do a resolved intent through the same tool functions (and their checks) the model would call."""
    kind, arg = intent["kind"], intent["arg"]
    if kind == "stop_jarvis":
        from rose import jarvis
        return jarvis.stop("stopped by voice ('Jarvis stop')")
    if kind == "open_app":
        from rose.tools import apps
        return apps.open_app(intent["app"])
    if kind == "focus_window":
        from rose.tools import apps
        return apps.focus_window(str(intent["window"]))
    if kind == "click":
        from rose.tools import pointer
        return pointer.click_on_screen(arg, area="active_window")
    if kind == "press_keys":
        from rose.tools import input as inp
        return inp.press_keys(arg)  # Enter is refused there without confirm: the model path asks the user
    if kind == "type":
        from rose.tools import input as inp
        return inp.type_text(arg)  # newlines refused without confirm
    if kind == "open_url":
        from rose.tools import apps
        return apps.open_url(intent["url"])
    if kind == "layout":
        from rose.tools import apps
        return apps.arrange_window(str(intent["window"]), intent["layout"])
    if kind == "to_monitor":
        from rose.tools import apps
        return apps.move_window(str(intent["window"]), monitor=intent["monitor"])
    if kind == "tile":
        from rose.tools import apps
        return apps.tile_windows(str(intent["wa"]), str(intent["wb"]))
    if kind == "workspace":
        from rose.tools import apps
        return apps.workspace("switch", number=intent["number"])
    if kind == "to_workspace":
        from rose.tools import apps
        return apps.workspace("move_window", number=intent["number"], window=str(intent["window"]))
    if kind == "level":
        from rose.tools import quick
        if "value" in intent:
            return quick.set_quick_setting(intent["setting"], str(intent["value"]))
        return quick.nudge(intent["setting"], intent["delta"])
    if kind == "mute":
        from rose.tools import quick
        return quick.set_quick_setting("mute", "on" if intent["on"] else "off")
    if kind == "media":
        from rose.tools import device
        out = device.media_control(intent["action"])
        return out if isinstance(out, str) else str(out)
    if kind == "lock":
        from rose.tools import quick
        return quick.lock_screen()
    if kind == "timer":
        from rose.tools import notify
        return notify.set_timer(seconds=intent["seconds"], label=intent["label"])
    raise ValueError(kind)


def try_local(text: str) -> str | None:
    """Run `text` locally if it is a known simple command ROSE can resolve; else None (send it to the model)."""
    r = resolve(parse(text))
    if r is None:
        return None
    return run(r)


@dataclass
class Incremental:
    """Partial speech hypotheses -> early target + preview ring. Holds no authority: final() re-checks."""

    shown: str = ""
    target: dict | None = None
    started: float = field(default_factory=time.monotonic)
    timings: dict = field(default_factory=dict)

    def partial(self, text: str) -> None:
        intent = parse(text)
        if not intent or intent["kind"] != "click":
            return
        if self.target is not None and self.target.get("key") == intent["key"]:
            return
        r = resolve(intent)
        if r is None:
            return
        self.target = r
        self.timings.setdefault("early_target_ms", round((time.monotonic() - self.started) * 1000))
        c = r["cand"]
        from rose import jarvis
        threading.Thread(target=jarvis.show_ring, args=(c["x"], c["y"]), kwargs={"ms": 600}, daemon=True).start()
        self.shown = r["key"]

    def final(self, text: str) -> dict | None:
        """The resolved intent for the final text (reusing the early target only if it is the same command)."""
        intent = parse(text)
        if not intent:
            return None
        if self.target is not None and self.target["key"] == intent["key"]:
            return self.target
        return resolve(intent)
