"""Phone alarm macros that need the Clock app's screen: alarm_list and alarm_delete.

Android has no public intent to delete an alarm (DISMISS_ALARM only turns one off / skips it), so alarm_delete
scripts Google Clock here on the laptop in one go: open Alarms, read every card from the screen tree (scrolling),
pick the card for that time (and label), expand it, tap Delete, then read the list again to prove it is gone.
No model round trips between steps.

The tree is read with `uiautomator dump` (not phone_actions._ui) because a card is a subtree: its time, label,
upcoming text and on/off switch are children of one CardView, and the card's bounds say which Delete button
belongs to it. Every tap is made from a dump that showed Google Clock in front, so a tap never lands in another app.

Card layout (Google Clock, read from the phone 2026-12-21):
  CardView id=alarm_card desc='Alarm Wake up. Today 7:00 am Alarm is currently enabled.'
    TextView id=upcoming_instance_label 'Today' / 'Not scheduled' / 'Mon, Tue'
    TextView id=label 'Wake up'                       (absent when there is no label)
    TextView id=digital_clock '7:00 am'               (tapping it opens the time picker: never tap it)
    Switch   id=onoff checked=true|false
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from rose import phone_fast
from rose.common import ToolError
from rose.tools import phone
from rose.tools import phone_actions as A
from rose.tools import phone_control as C
from rose.tools.phone_macros import PKG, _need, _start, macro

CLOCK = PKG["clock"]
_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
MAX_SCREENS = 40  # scroll limit: about 80 alarms (a drag moves about two cards)


@dataclass
class Card:
    time: str      # "07:00" (24-hour)
    label: str
    on: bool
    when: str      # Clock's upcoming text: "Today", "Tomorrow", "Not scheduled", "Mon, Wed"
    box: tuple[int, int, int, int]
    tap: tuple[int, int]  # a point on the card that expands it (not the clock, not the switch)
    switch: tuple[int, int]
    delete: tuple[int, int] | None  # the Delete button, when the card is expanded and it is on screen

    def key(self) -> tuple:  # tells cards apart across scrolled screens
        return (self.time, self.label.casefold(), self.on, self.when)

    def ident(self) -> tuple:  # the alarm itself: survives on/off (which changes `when`)
        return (self.time, self.label.casefold())

    def public(self) -> dict:
        return {"time": self.time, "label": self.label, "on": self.on, "when": self.when}


def _box(n: ET.Element) -> tuple[int, int, int, int] | None:
    m = _BOUNDS.match(n.get("bounds", ""))
    return tuple(map(int, m.groups())) if m else None  # type: ignore[return-value]


def _rid(n: ET.Element) -> str:
    return n.get("resource-id", "").rsplit("/", 1)[-1]


def _time24(s: str) -> str:
    """'7:00\u202fam' / '19:05' / '7:00 a.m.' -> '07:00'; '' if it isn't a time."""
    t = " ".join(s.replace("\u202f", " ").replace("\xa0", " ").split()).lower()
    t = t.replace("a.m.", "am").replace("p.m.", "pm")
    try:
        h, mi = C._parse_time(t)
    except ToolError:
        return ""
    return f"{h:02d}:{mi:02d}"


@dataclass
class Screen:
    cards: list[Card]       # cards shown whole on screen, top to bottom
    list_box: tuple[int, int, int, int] | None
    snackbar: str
    sig: tuple


def _dump() -> ET.Element:
    phone_fast.release()  # Android lets one screen reader connect at a time
    raw = phone._adb("exec-out", "uiautomator", "dump", "/dev/tty", timeout=20)
    xml = raw[raw.find("<?xml"):raw.rfind(">") + 1] if "<?xml" in raw else ""
    if not xml:
        raise ToolError("Couldn't read the phone screen (is it awake and unlocked?).")
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        raise ToolError("The phone sent an unreadable screen tree; try again.") from None


def parse_screen(root: ET.Element) -> Screen | None:
    """The Alarms tab as cards; None when Google Clock's alarm list isn't what the phone is showing."""
    lst = next((n for n in root.iter("node") if _rid(n) == "alarm_recycler_view"
                and n.get("package") == CLOCK), None)
    if lst is None:
        return None
    lb = _box(lst)
    cards = []
    for c in lst.iter("node"):
        if _rid(c) != "alarm_card":
            continue
        box = _box(c)
        kids = {(_rid(k)): k for k in c.iter("node") if k is not c}
        clock, sw = kids.get("digital_clock"), kids.get("onoff")
        if box is None or clock is None or sw is None:
            continue  # cut off at the list's edge: seen whole on another screen
        if lb and (box[1] < lb[1] or box[3] > lb[3]):
            continue
        t = _time24(clock.get("text", "") or clock.get("content-desc", ""))
        cb, sb = _box(clock), _box(sw)
        if not t or cb is None or sb is None:
            continue
        lab = kids.get("label")
        label = " ".join((lab.get("text", "") if lab is not None else "").split())
        up = kids.get("upcoming_instance_label")
        when = " ".join((up.get("text", "") if up is not None else "").split())
        delete = None
        for k in c.iter("node"):
            words = (k.get("text", "").strip().lower(), k.get("content-desc", "").strip().lower())
            kb = _box(k)
            if "delete" in words and kb and kb[3] <= (lb[3] if lb else 10 ** 6):
                delete = ((kb[0] + kb[2]) // 2, (kb[1] + kb[3]) // 2)
                break
        tap = ((cb[2] + sb[0]) // 2, (cb[1] + cb[3]) // 2)
        swp = ((sb[0] + sb[2]) // 2, (sb[1] + sb[3]) // 2)
        cards.append(Card(t, label, sw.get("checked") == "true", when, box, tap, swp, delete))
    snack = " ".join(n.get("text", "") for n in root.iter("node") if _rid(n) == "snackbar_text")
    sig = tuple((c.key(), c.box[1]) for c in cards)
    return Screen(cards, lb, snack.strip(), sig)


def _screen(seconds: float = 6) -> Screen:
    end = time.monotonic() + seconds
    while True:
        try:
            s = parse_screen(_dump())
            if s is not None:
                return s
        except ToolError:
            pass
        if time.monotonic() > end:
            raise ToolError("Google Clock's alarm list didn't show on the phone (is it awake and unlocked?). "
                            "Nothing was changed.")
        time.sleep(0.5)


def _swipe(s: Screen, down: bool, fling: bool = False, alt: bool = False) -> None:
    """down=True shows the alarms further down the list (finger moves up).

    The drag runs down the left quarter of the list (alt=True: the right third, next to the switches) between
    30% and 72% of its height, so it never starts on the round Add-alarm button (bottom centre) or the tab bar
    under the list: a drag that starts there scrolls nothing, and the scan used to stop after the first screen."""
    x1, y1, x2, y2 = s.list_box or (0, 300, 1080, 2100)
    w, h = x2 - x1, y2 - y1
    x = x1 + (w * 2 // 3 if alt else w // 4)
    top, bot = y1 + h * 30 // 100, y1 + h * 72 // 100
    a, b = (bot, top) if down else (top, bot)
    phone._shell("input", "swipe", str(x), str(a), str(x), str(b), "120" if fling else "500")
    time.sleep(0.35 if fling else 0.6)


def _merge(seen: list[Card], new: list[Card]) -> int:
    """Append the cards of the next screen that aren't already in `seen` (overlap = the longest suffix of seen
    that is a prefix of new). Returns how many were added."""
    ks, kn = [c.key() for c in seen], [c.key() for c in new]
    for o in range(min(len(ks), len(kn)), -1, -1):
        if o == 0 or ks[-o:] == kn[:o]:
            seen.extend(new[o:])
            return len(new) - o
    return 0


def _open() -> Screen:
    A._awake()
    _start("-a", "android.intent.action.SHOW_ALARMS", "-p", CLOCK)
    time.sleep(0.8)
    s = _screen()
    for _ in range(12):  # back to the top of the list (it keeps its old scroll position)
        _swipe(s, down=False, fling=True)
        nxt = _screen()
        if nxt.sig == s.sig:
            return nxt
        s = nxt
    return s


def scan() -> tuple[list[Card], Screen]:
    """Every alarm, top to bottom, and the last screen (the list's bottom).

    Keeps scrolling down until two drags in a row bring no new card and leave the screen as it was (the second
    drag uses another spot on the list, in case the first one hit something that doesn't scroll)."""
    s = _open()
    seen: list[Card] = list(s.cards)
    stuck = 0
    for _ in range(MAX_SCREENS):
        _swipe(s, down=True, alt=stuck > 0)
        nxt = _screen()
        moved = nxt.sig != s.sig
        added = _merge(seen, nxt.cards) if moved else 0
        s = nxt
        if added or moved:
            stuck = 0
            continue
        stuck += 1
        if stuck >= 2:
            break
    return seen, s


def _bring(s: Screen, want, tries: int = MAX_SCREENS) -> tuple[Screen, Card]:
    """Scroll up from the bottom until a card `want(card)` is on screen whole."""
    for _ in range(tries):
        hit = next((c for c in s.cards if want(c)), None)
        if hit:
            return s, hit
        _swipe(s, down=False)
        nxt = _screen()
        if nxt.sig == s.sig:
            _swipe(s, down=False, alt=True)
            nxt = _screen()
            if nxt.sig == s.sig:
                break
        s = nxt
    raise ToolError("Lost the alarm while scrolling back to it. Nothing was deleted.")


def match(cards: list[Card], t: str, label: str) -> tuple[list[Card], list[Card]]:
    """(cards at time t, the ones of those that the label picks). Label: exact (case-insensitive), else the
    cards whose label contains it."""
    at = [c for c in cards if c.time == t]
    if not label:
        return at, at
    want = label.casefold()
    exact = [c for c in at if c.label.casefold() == want]
    return at, exact or [c for c in at if want in c.label.casefold()]


def _pick(cards: list[Card], t: str, label: str) -> Card | dict:
    """The one card to act on, or a result dict saying why nothing was done."""
    at, picked = match(cards, t, label)
    if not at:
        near = sorted({c.time for c in cards})
        return {"done": False, "reason": f"No alarm at {t} on the phone. Nothing was changed.", "alarms_at": near}
    if len(picked) == 1:
        return picked[0]
    if not picked:
        return {"done": False, "reason": f"No alarm at {t} is labelled '{label}'. Nothing was changed.",
                "matches": [c.public() for c in at]}
    why = (f"{len(picked)} alarms at {t} match" + (f" the label '{label}'" if label else "") +
           ". Nothing was changed: say which one (by label), or delete it in the Clock app.")
    return {"done": False, "reason": why, "matches": [c.public() for c in picked]}


def _same(c: Card, target: Card) -> bool:
    return c.ident() == target.ident() and c.on == target.on


def _count(cards: list[Card], target: Card, on: bool | None = None) -> int:
    return sum(1 for c in cards if c.ident() == target.ident() and (on is None or c.on == on))


def _desc(c: Card) -> str:
    return c.time + (f" '{c.label}'" if c.label else "")


def delete_alarm(t: str, label: str) -> str | dict:
    cards, s = scan()
    target = _pick(cards, t, label)
    if isinstance(target, dict):
        return target
    before = _count(cards, target)
    s, card = _bring(s, lambda c: _same(c, target))
    # Only one card is expanded at a time, and an expanded card may show 'Add label' etc.: after the tap, ours is
    # the expanded one (it has a Delete button) at the same time with the same switch state.
    mine = (lambda c: c.time == target.time and c.on == target.on and c.delete is not None)
    if card.delete is None:
        phone._shell("input", "tap", str(card.tap[0]), str(card.tap[1]))  # expand it
        time.sleep(0.6)
        s = _screen()
        if not any(mine(c) for c in s.cards):  # expanded card runs past the bottom: pull it up a bit
            low = max((c for c in s.cards if c.time == target.time), key=lambda c: c.box[1], default=card)
            x1, top, x2, _y2 = s.list_box or (0, 300, 1080, 0)
            x = x1 + (x2 - x1) // 4  # left side: clear of the Add-alarm button at the bottom centre
            phone._shell("input", "swipe", str(x), str(low.box[1]), str(x), str(top + 50), "600")
            time.sleep(0.6)
            s = _screen()
    hits = [c for c in s.cards if mine(c)]
    if len(hits) != 1:
        raise ToolError(f"Expanded the {_desc(target)} alarm but saw no single Delete button for it. "
                        "Nothing was deleted.")
    x, y = hits[0].delete  # type: ignore[misc]
    phone._shell("input", "tap", str(x), str(y))
    time.sleep(0.7)
    after, _ = scan()
    left = _count(after, target)
    if left == before - 1:
        return f"Deleted the {_desc(target)} alarm on the phone (checked: it's gone from the list)."
    raise ToolError(f"Tapped Delete on the {_desc(target)} alarm, but the list still shows {left} such alarm(s). "
                    "Check the Clock app (its snackbar offers Undo).")


def turn_off(t: str, label: str) -> str | dict:
    cards, s = scan()
    target = _pick(cards, t, label)
    if isinstance(target, dict):
        return target
    if not target.on:
        return f"The {_desc(target)} alarm is already off."
    h, mi = (int(x) for x in target.time.split(":"))
    extra = (["--es", "android.intent.extra.alarm.SEARCH_MODE", "android.label",
              "--es", "android.intent.extra.alarm.MESSAGE", target.label] if target.label else
             ["--es", "android.intent.extra.alarm.SEARCH_MODE", "android.time",
              "--ei", "android.intent.extra.alarm.HOUR", str(h), "--ei", "android.intent.extra.alarm.MINUTES",
              str(mi), "--ez", "android.intent.extra.alarm.IS_PM", "true" if h >= 12 else "false"])
    _start("-a", "android.intent.action.DISMISS_ALARM", *extra)
    time.sleep(0.8)
    was_off = _count(cards, target, on=False)
    cards2, s = scan()
    if _count(cards2, target, on=False) > was_off:
        return f"Turned off the {_desc(target)} alarm on the phone (DISMISS_ALARM; it's still in the list)."
    # Clock skipped only the next ring (repeating alarm) or ignored the intent: flip its switch instead
    s, card = _bring(s, lambda c: _same(c, target))
    phone._shell("input", "tap", str(card.switch[0]), str(card.switch[1]))
    time.sleep(0.6)
    cards3, _ = scan()
    if _count(cards3, target, on=False) > was_off:
        return f"Turned off the {_desc(target)} alarm on the phone (its switch; it's still in the list)."
    raise ToolError(f"Tried to turn off the {_desc(target)} alarm but the list still shows it on. "
                    "Check the Clock app.")


# ---------------- macros ----------------

@macro("time", "", "every alarm on the phone: time (24h), label, on/off, next ring")
def m_alarm_list(**_):
    cards, _s = scan()
    return {"alarms": [c.public() for c in cards], "count": len(cards)} if cards else "No alarms on the phone."


@macro("time", "time, text (label, optional), mode=delete|off",
       "delete an alarm (mode=off: turn it off, keep it). Several at that time: picks by label, else lists them",
       "deletes (or turns off) an alarm")
def m_alarm_delete(time="", text="", mode="", **_):
    t = _time24(_need(time, "a time ('07:00', '7 am')"))
    if not t:
        raise ToolError("time must look like 07:30 (24-hour) or 7:30 pm.")
    label = " ".join(text.split())
    m = mode.strip().lower() or "delete"
    if m in ("off", "disable", "dismiss"):
        return turn_off(t, label)
    if m != "delete":
        raise ToolError("mode must be delete (default) or off.")
    return delete_alarm(t, label)
