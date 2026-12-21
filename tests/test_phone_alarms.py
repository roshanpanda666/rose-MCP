"""alarm_list / alarm_delete against a fake Google Clock: the XML matches the phone's real tree (2026-12-21)."""

from __future__ import annotations

import pytest

from rose.common import ToolError
from rose.tools import phone_alarms as P
from rose.tools import phone_macros as M

CARD_H, GAP, TOP, BOTTOM, EXPANDED_EXTRA = 408, 5, 294, 2181, 500


class FakeClock:
    """Alarms in a scrolling list, 4 whole cards per screen; tap a card to expand it, tap Delete to delete it."""

    def __init__(self, alarms, pkg=P.CLOCK, honours_dismiss=True):
        self.alarms = [dict(a) for a in alarms]
        self.offset = 0
        self.expanded = None  # index into alarms
        self.pkg = pkg
        self.honours_dismiss = honours_dismiss
        self.taps, self.intents = [], []

    def _layout(self):
        y, out = TOP - self.offset, []
        for i, a in enumerate(self.alarms):
            h = CARD_H + (EXPANDED_EXTRA if i == self.expanded else 0)
            out.append((i, a, y, y + h))
            y += h + GAP
        return out, y + self.offset - TOP

    def xml(self) -> str:
        cards = []
        for i, a, y1, y2 in self._layout()[0]:
            if y2 <= TOP or y1 >= BOTTOM:
                continue
            c1, c2 = max(y1, TOP), min(y2, BOTTOM)
            kids = ""
            if y1 >= TOP and y1 + 400 <= BOTTOM:
                h, mi = map(int, a["time"].split(":"))
                shown = f"{(h % 12) or 12}:{mi:02d}\u202f{'pm' if h >= 12 else 'am'}"
                when = a.get("when", "Today") if a["on"] else "Not scheduled"
                kids += f'<node resource-id="{P.CLOCK}:id/upcoming_instance_label" text="{when}" bounds="[95,{y1+50}][230,{y1+110}]" />'
                if a.get("label"):
                    kids += f'<node resource-id="{P.CLOCK}:id/label" text="{a["label"]}" bounds="[251,{y1+50}][414,{y1+110}]" />'
                kids += (f'<node resource-id="{P.CLOCK}:id/digital_clock" text="{shown}" content-desc="{shown}" '
                         f'bounds="[95,{y1+200}][401,{y1+355}]" />'
                         f'<node resource-id="{P.CLOCK}:id/onoff" checked="{str(a["on"]).lower()}" '
                         f'bounds="[852,{y1+215}][989,{y1+341}]" />')
                if i == self.expanded and y2 - 60 <= BOTTOM:
                    kids += f'<node text="Delete" bounds="[95,{y2-120}][400,{y2-20}]" clickable="true" />'
            cards.append(f'<node resource-id="{P.CLOCK}:id/alarm_card" package="{P.CLOCK}" '
                         f'bounds="[42,{c1}][1042,{c2}]">{kids}</node>')
        return (f'junk<?xml version="1.0"?><hierarchy><node package="{self.pkg}" bounds="[0,0][1084,2412]">'
                f'<node resource-id="{P.CLOCK}:id/alarm_recycler_view" package="{self.pkg}" '
                f'bounds="[0,{TOP}][1084,{BOTTOM}]">{"".join(cards)}</node></node></hierarchy>')

    def adb(self, *a, **k):
        return self.xml()

    def shell(self, *a, **k):
        if a[:2] == ("input", "swipe"):
            x_from, y_from, y_to = int(a[2]), int(a[3]), int(a[5])
            if 380 <= x_from <= 700 and y_from >= 1750:
                return ""  # started on the Add-alarm button (bottom centre): nothing scrolls
            total = self._layout()[1]
            self.offset = max(0, min(self.offset + (y_from - y_to), max(0, total - (BOTTOM - TOP))))
        elif a[:2] == ("input", "tap"):
            x, y = int(a[2]), int(a[3])
            self.taps.append((x, y))
            for i, al, y1, y2 in self._layout()[0]:
                if not y1 <= y <= y2:
                    continue
                if i == self.expanded and y >= y2 - 120:
                    del self.alarms[i]
                    self.expanded = None
                elif 852 <= x <= 989 and y1 + 215 <= y <= y1 + 341:
                    al["on"] = not al["on"]
                elif 95 <= x <= 401 and y1 + 200 <= y <= y1 + 355:
                    raise AssertionError("tapped the clock (opens the time picker)")
                else:
                    self.expanded = i
                break
        return ""

    def start(self, *a):
        self.intents.append(a)
        if "android.intent.action.DISMISS_ALARM" in a and self.honours_dismiss:
            if "android.label" in a:
                lab = a[a.index("android.intent.extra.alarm.MESSAGE") + 1]
                hits = [x for x in self.alarms if x.get("label") == lab]
            else:
                h = int(a[a.index("android.intent.extra.alarm.HOUR") + 1])
                mi = int(a[a.index("android.intent.extra.alarm.MINUTES") + 1])
                hits = [x for x in self.alarms if x["time"] == f"{h:02d}:{mi:02d}"]
            if hits:
                hits[0]["on"] = False
        return ""


ALARMS = [
    {"time": "07:00", "on": True},
    {"time": "07:00", "label": "Wake up", "on": True},
    {"time": "07:00", "on": False},
    {"time": "07:10", "on": False},
    {"time": "07:28", "on": False},
    {"time": "07:29", "on": True},
    {"time": "19:30", "label": "Gym", "on": True},
]


@pytest.fixture
def clock(monkeypatch):
    def make(alarms=ALARMS, **kw):
        f = FakeClock(alarms, **kw)
        monkeypatch.setattr(P.phone, "_adb", f.adb)
        monkeypatch.setattr(P.phone, "_shell", f.shell)
        monkeypatch.setattr(P, "_start", f.start)
        monkeypatch.setattr(P.A, "_awake", lambda: None)
        monkeypatch.setattr(P.time, "sleep", lambda s: None)
        return f
    return make


def test_time24():
    assert P._time24("7:00\u202fam") == "07:00"
    assert P._time24("7:05 p.m.") == "19:05"
    assert P._time24("19:30") == "19:30"
    assert P._time24("7.30") == "07:30"
    assert P._time24("Today") == ""


def test_list_scrolls_and_keeps_duplicates(clock):
    f = clock()
    f.offset = 900  # Clock remembers its old scroll position
    got = M.phone_macro("alarm_list")
    assert got["count"] == 7
    assert [a["time"] for a in got["alarms"]] == [a["time"] for a in ALARMS]
    assert got["alarms"][1] == {"time": "07:00", "label": "Wake up", "on": True, "when": "Today"}
    assert got["alarms"][3]["on"] is False and got["alarms"][3]["when"] == "Not scheduled"


def test_delete_needs_confirm(clock):
    f = clock()
    with pytest.raises(ToolError, match="confirm=true"):
        M.phone_macro("alarm_delete", time="19:30")
    assert f.taps == [] and len(f.alarms) == 7


def test_delete_unique_time_far_down(clock):
    f = clock()
    out = M.phone_macro("alarm_delete", time="7:30 pm", confirm=True)
    assert "Deleted the 19:30 'Gym' alarm" in out and "gone" in out
    assert [a["time"] for a in f.alarms] == ["07:00", "07:00", "07:00", "07:10", "07:28", "07:29"]


def test_delete_by_label_among_same_time(clock):
    f = clock()
    out = M.phone_macro("alarm_delete", time="07:00", text="wake up", confirm=True)
    assert "Deleted the 07:00 'Wake up' alarm" in out
    assert sum(a["time"] == "07:00" for a in f.alarms) == 2
    assert not any(a.get("label") == "Wake up" for a in f.alarms)


def test_several_matches_without_label_deletes_nothing(clock):
    f = clock()
    out = M.phone_macro("alarm_delete", time="07:00", confirm=True)
    assert out["done"] is False and len(out["matches"]) == 3 and "Nothing was changed" in out["reason"]
    assert len(f.alarms) == 7 and not any(t for t in f.taps)


def test_label_not_found_and_time_not_found(clock):
    f = clock()
    out = M.phone_macro("alarm_delete", time="07:00", text="gym", confirm=True)
    assert out["done"] is False and "labelled 'gym'" in out["reason"] and len(out["matches"]) == 3
    out = M.phone_macro("alarm_delete", time="06:00", confirm=True)
    assert out["done"] is False and "No alarm at 06:00" in out["reason"]
    assert len(f.alarms) == 7 and f.taps == []


def test_off_mode_uses_dismiss_intent(clock):
    f = clock()
    out = M.phone_macro("alarm_delete", time="07:29", mode="off", confirm=True)
    assert "Turned off the 07:29 alarm" in out and "DISMISS_ALARM" in out
    assert len(f.alarms) == 7 and f.alarms[5]["on"] is False and f.taps == []
    assert any("android.time" in i and "android.intent.extra.alarm.IS_PM" in i for i in f.intents)


def test_off_mode_falls_back_to_switch(clock):
    f = clock(honours_dismiss=False)
    out = M.phone_macro("alarm_delete", time="19:30", mode="off", confirm=True)
    assert "its switch" in out and f.alarms[6]["on"] is False and len(f.alarms) == 7
    assert any("android.label" in i for i in f.intents)


def test_off_mode_already_off(clock):
    clock()
    assert "already off" in M.phone_macro("alarm_delete", time="07:28", mode="off", confirm=True)


def test_other_app_in_front_never_taps(clock, monkeypatch):
    f = clock(pkg="com.anthropic.claude")
    monkeypatch.setattr(P.time, "monotonic", iter(range(0, 1000, 5)).__next__)
    with pytest.raises(ToolError, match="didn't show"):
        M.phone_macro("alarm_delete", time="19:30", confirm=True)
    assert f.taps == [] and len(f.alarms) == 7


LONG = [{"time": f"{h:02d}:{m:02d}", "on": True} for h, m in
        [(4, 35), (4, 50), (5, 0), (5, 10), (5, 20), (5, 30), (5, 40), (5, 50), (6, 0), (6, 30), (7, 15), (8, 0)]]


def test_list_reads_past_first_screen_when_fab_swallows_centre_drags(clock):
    f = clock(LONG)
    got = M.phone_macro("alarm_list")
    assert [a["time"] for a in got["alarms"]] == [a["time"] for a in LONG]
    assert f.offset > 0


def test_delete_last_alarm_of_long_list(clock):
    f = clock(LONG)
    got = M.phone_macro("alarm_delete", time="08:00", confirm=True)
    assert "Deleted the 08:00 alarm" in got
    assert [a["time"] for a in f.alarms] == [a["time"] for a in LONG[:-1]]

