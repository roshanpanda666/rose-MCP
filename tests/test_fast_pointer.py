"""Fast pointer: targets found with few accessibility calls, OCR only on a miss and only of what changed, clicks that
check instead of wait, and marks that number the things inside a container."""

from __future__ import annotations

import subprocess
import time
import types
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from rose import effects, ocr, xinput
from rose.common import ToolError
from rose.tools import input as inp
from rose.tools import marks, pointer, ui

REAL = {n: getattr(xinput, n) for n in ("move", "click", "drag")}  # before conftest's guard replaces them


# ---------------- finding ----------------


def _tree(monkeypatch, names, els):
    """A fake accessibility helper; returns the list of requests it got."""
    asked = []

    def call(req, timeout=0):
        asked.append(req)
        if req["op"] == "names":
            return {"gen": 7, "names": [] if req.get("containers") else names}
        return {"elements": [{"i": i, "window": "W", **els[i]} for i in req["idx"] if i in els]}

    monkeypatch.setattr(ui, "_call", call)
    monkeypatch.setattr("rose.jarvis.cache_candidates", lambda words, area: None)
    return asked


BTN = {"role": "button", "name": "Send", "x": 50, "y": 60, "w": 40, "h": 20, "actionable": True}


def test_only_matching_elements_are_located_and_ocr_stays_off(monkeypatch):
    asked = _tree(monkeypatch, ["File", "Edit", "Send", "Help"], {2: BTN})
    monkeypatch.setattr(pointer, "_ocr_candidates", lambda *a, **k: pytest.fail("OCR must not start on a tree hit"))
    found, how = pointer._find("Send", "auto")
    assert [(c["x"], c["y"]) for c in found] == [(50, 60)] and "accessibility tree" in how
    assert [r.get("idx") for r in asked] == [None, [2]]


def test_plain_text_must_match_closer_than_a_control(monkeypatch):
    text = {**BTN, "role": "static", "name": "Send the report to the whole team today", "actionable": False}
    _tree(monkeypatch, [text["name"]], {0: text})
    assert pointer._tree_candidates(["send"]) == []


def test_window_without_a_tree_is_read_before_other_windows(monkeypatch):
    asked = _tree(monkeypatch, [], {})
    monkeypatch.setattr(pointer, "_ocr_candidates", lambda w, area, procs=None: (
        [{"text": "Send", "source": "ocr", "x": 5, "y": 5, "score": 1.0}], "active window"))
    found, how = pointer._find("Send", "auto")
    assert found and how == "OCR of active window" and not any(r.get("all") for r in asked)


def test_ocr_phrase_with_its_neighbour_is_not_a_second_match():
    one = {"text": "Archive", "x": 330, "y": 114, "score": 0.99, "box": (300, 105, 360, 123)}
    both = {"text": "Archive Forward", "x": 365, "y": 114, "score": 0.88, "box": (300, 105, 430, 123)}
    other = {"text": "Archive", "x": 330, "y": 500, "score": 0.99, "box": (300, 490, 360, 510)}
    assert pointer._dedupe([both, one]) == [one]
    assert len(pointer._dedupe([both, one, other])) == 2  # a real second place is still ambiguous


def test_a_miss_right_after_a_click_waits_for_the_target(monkeypatch):
    looks = []

    def find(target, area):
        looks.append(1)
        return ([] if len(looks) < 3 else [{"text": "Rename", "source": "tree:menu item", "x": 1, "y": 2}]), "tree"

    monkeypatch.setattr(pointer, "_find", find)
    monkeypatch.setattr(inp, "_last_click", time.monotonic())
    assert pointer._choose("Rename", "auto", 0)["x"] == 1 and len(looks) == 3
    looks.clear()
    monkeypatch.setattr(inp, "_last_click", -1e9)  # no click: a miss is a miss, at once
    with pytest.raises(ToolError, match="isn't visible"):
        pointer._choose("Rename", "auto", 0)
    assert len(looks) == 1


def test_tree_target_that_moved_or_vanished_is_not_clicked(monkeypatch):
    c = {"text": "Send", "source": "tree:button", "x": 50, "y": 60, "ref": (7, 2)}
    _tree(monkeypatch, [], {2: BTN})
    pointer._verify_target(c, ["send"])
    _tree(monkeypatch, [], {2: {**BTN, "y": 90}})
    with pytest.raises(ToolError, match="moved"):
        pointer._verify_target(c, ["send"])
    _tree(monkeypatch, [], {})
    with pytest.raises(ToolError, match="isn't there"):
        pointer._verify_target(c, ["send"])


def test_same_pixels_need_no_second_ocr(monkeypatch):
    img = Image.new("RGB", (200, 100), "white")
    ImageDraw.Draw(img).text((85, 45), "Send", fill="black")
    monkeypatch.setattr("rose.jarvis.fast_grab", lambda rect: None)
    monkeypatch.setattr(pointer.screenshot, "_grab_x11", lambda: img)
    monkeypatch.setattr("rose.clickcheck.relocate_ocr", lambda *a: pytest.fail("OCR must not run again"))
    seen = pointer._patch((img, (0, 0)), 97, 51, pointer.SEEN_RADIUS)
    pointer._verify_target({"text": "Send", "source": "ocr", "x": 97, "y": 51, "seen": seen}, ["send"])


def test_label_glued_to_its_neighbour_is_found():
    def w(t, x0, x1):
        return {"t": t, "x0": x0, "y0": 10, "x1": x1, "y1": 24}
    row = [w("the", 0, 24), w("chatMute", 30, 94), w("3", 98, 106)]
    got = pointer._joined_candidates(["mute", "3"], [row], 1000, 0)
    assert len(got) == 1 and 1062 <= got[0]["box"][0] <= 1063 and got[0]["x"] == 1084
    assert pointer._joined_candidates(["mute", "3"], [[w("chatMute", 30, 94), w("30", 98, 114)]], 0, 0) == []
    assert pointer._joined_candidates(["ute", "3"], [row], 0, 0) == []  # not at a word or capital


# ---------------- incremental OCR ----------------


class Reader:
    """Fake RapidOCR: every dark rectangle row it is given is one word 'w'; remembers the image sizes it got."""

    def __init__(self):
        self.seen = []

    def __call__(self, arr, return_word_box=True):
        import numpy as np
        self.seen.append(arr.shape[:2])
        rows = np.flatnonzero((arr < 100).any(axis=1))
        lines = []
        for run in (np.split(rows, np.flatnonzero(np.diff(rows) > 1) + 1) if len(rows) else []):
            y0, y1 = int(run[0]), int(run[-1]) + 1
            cols = np.flatnonzero((arr[y0:y1] < 100).any(axis=0))
            x0, x1 = int(cols[0]), int(cols[-1]) + 1
            lines.append(((f"w{x1 - x0}", 0.9, [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]),))
        return types.SimpleNamespace(word_results=lines, boxes=[1] if lines else None)


@pytest.fixture
def reader(monkeypatch):
    r = Reader()
    ocr.forget()
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "_get", lambda: r)
    yield r
    ocr.forget()


def _page(*rects):
    img = Image.new("L", (800, 600), 255)
    for r in rects:
        ImageDraw.Draw(img).rectangle(r, fill=0)
    return img


def _words(t):
    return [(f[11], int(f[6]), int(f[7])) for f in (r.split("\t") for r in t.splitlines()) if f[0] == "5"]


def test_only_the_changed_part_is_read_again(reader):
    a, b, c = (20, 20, 99, 39), (20, 200, 119, 219), (20, 400, 139, 419)
    ocr.tsv(_page(a, b))
    assert reader.seen == [(600, 800)] and not ocr.from_parts()
    assert _words(ocr.tsv(_page(a, b))) == [("w80", 20, 20), ("w100", 20, 200)] and len(reader.seen) == 1
    got = _words(ocr.tsv(_page(a, b, c)))  # a new line: right place, others kept
    assert got == [("w80", 20, 20), ("w100", 20, 200), ("w120", 20, 400)] and ocr.from_parts()
    assert len(reader.seen) == 2 and reader.seen[1][0] < 60
    assert _words(ocr.tsv(_page(a, c))) == [("w80", 20, 20), ("w120", 20, 400)]  # a line that went away is gone


def test_a_line_that_changed_in_one_corner_is_read_whole(reader):
    ocr.tsv(_page((20, 200, 419, 219)))
    assert _words(ocr.tsv(_page((20, 200, 429, 219)))) == [("w410", 20, 200)]


def test_big_change_reads_everything(reader):
    ocr.tsv(_page((20, 20, 99, 39)))
    ocr.tsv(Image.new("L", (800, 600), 200))
    assert reader.seen == [(600, 800), (600, 800)] and not ocr.from_parts()


def test_line_without_words_does_not_lose_the_others(monkeypatch):
    ocr.forget()
    quad = [[10, 10], [110, 10], [110, 30], [10, 30]]
    res = types.SimpleNamespace(word_results=[((), ()), ((), ())], txts=("Open file", "*"), scores=(0.9, 0.6),
                                boxes=[quad, [[200, 10], [210, 10], [210, 30], [200, 30]]])
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "_get", lambda: lambda arr, return_word_box=True: res)
    assert [w[0] for w in _words(ocr.tsv(Image.new("L", (300, 60), 255)))] == ["Open", "file", "*"]
    ocr.forget()


# ---------------- marks ----------------


def _m(x0, y0, x1, y1, label="", kind="button", act=True, via="tree"):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "x": (x0 + x1) // 2, "y": (y0 + y1) // 2, "label": label,
            "kind": kind, "act": act, "via": via}


def test_a_page_container_no_longer_hides_what_is_in_it():
    page = _m(0, 0, 1900, 1000, "Chat", "document web", act=False)
    rows = [_m(0, y, 300, y + 60, "", "list item") for y in (100, 160)]
    names = [_m(10, y + 5, 120, y + 25, n, "static", act=False) for y, n in ((100, "Asha"), (160, "Bruno"))]
    mute = [_m(130, y + 20, 200, y + 40, "Mute") for y in (100, 160)]
    got = marks.merge([marks.split_containers([page, *rows, *names, *mute])])
    assert [(m["kind"], m["label"]) for m in got] == [("list item", "Asha"), ("button", "Mute"),
                                                     ("list item", "Bruno"), ("button", "Mute")]
    row = next(m for m in got if m["label"] == "Asha")
    assert (row["x"], row["y"]) == (65, 115)  # the row's middle is the Mute button: its name is clicked instead


def test_large_area_the_tree_knows_nothing_about_is_found():
    pane = _m(400, 100, 1400, 900, "Terminal", "terminal", act=False)
    assert marks.opaque_areas([pane, _m(0, 0, 80, 20, "File")]) == [pane]
    assert marks.opaque_areas([pane, _m(500, 200, 600, 220, "Link")]) == []


def test_too_many_marks_drop_text_not_the_send_button():
    text = [_m(0, 20 * i, 200, 20 * i + 15, f"line {i}", "text", act=False, via="ocr") for i in range(200)]
    got = marks.merge([[_m(900, 5000, 960, 5020, "Send")], text])
    assert len(got) == marks.MAX_MARKS and got[-1]["label"] == "Send"


@pytest.fixture
def one_mark(monkeypatch):
    clicked = []
    monkeypatch.setattr(inp, "_check", lambda: None)
    monkeypatch.setattr(inp, "_click", lambda button="left", clicks=1, at=None: clicked.append(at))
    monkeypatch.setattr("rose.tools.apps.active_window", lambda: {"id": "0x1", "title": "A"})

    def put(**m):
        marks._state.update(marks=[{"x": 5, "y": 6, "kind": "button", "label": "", **m}], window="0x1", title="A",
                            at=time.monotonic())
    return put, clicked


def test_sensitive_mark_must_be_clicked_by_name(one_mark):
    put, clicked = one_mark
    for label in ("Send", "Delete forever", "Pay now"):
        put(label=label)
        with pytest.raises(ToolError, match="click_on_screen"):
            marks.click_mark(1)
    assert clicked == []
    put(label="Reply")
    marks.click_mark(1)
    assert clicked == [(5, 6)]


def test_mark_whose_spot_changed_is_not_clicked(one_mark, monkeypatch):
    put, clicked = one_mark
    white, black = Image.new("RGB", (29, 29), "white"), Image.new("RGB", (29, 29), "black")
    put(seen=(white, (14, 14), (0, 0)), via="icon", kind="icon")
    monkeypatch.setattr(pointer, "_look", lambda x, y, r: (black, (14, 14), (0, 0)))
    with pytest.raises(ToolError, match="changed or moved"):
        marks.click_mark(1)
    assert clicked == []
    monkeypatch.setattr(pointer, "_look", lambda x, y, r: (white, (14, 14), (0, 0)))
    marks.click_mark(1)
    assert clicked == [(5, 6)]


# ---------------- pressing ----------------


@pytest.fixture
def mouse(monkeypatch):
    """The real xinput functions on a fake X server; `drift` moves the pointer away after each move."""
    for name, fn in REAL.items():
        monkeypatch.setattr(xinput, name, fn)
    state = types.SimpleNamespace(pos=(0, 0), events=[], drift=0)

    def fake(d, kind, detail=0, x=0, y=0):
        if kind == 6:  # MotionNotify
            state.pos = (x + state.drift, y)
        else:
            state.events.append(({4: "press", 5: "release"}[kind], detail, state.pos))

    monkeypatch.setattr(xinput, "_d", lambda: types.SimpleNamespace(sync=lambda: None))
    monkeypatch.setattr(xinput, "_fake", fake)
    monkeypatch.setattr(xinput, "_position", lambda d: state.pos)
    return state


def test_click_goes_back_to_the_target_first(mouse):
    mouse.pos = (500, 500)  # the user nudged the mouse after ROSE moved it
    xinput.click("left", at=(10, 20))
    assert mouse.events == [("press", 1, (10, 20)), ("release", 1, (10, 20))]


def test_nothing_is_clicked_while_the_user_moves_the_mouse(mouse):
    mouse.drift = 40
    with pytest.raises(ToolError, match="Nothing was clicked"):
        xinput.click("left", at=(10, 20))
    assert mouse.events == []


def test_drag_always_releases_the_button(mouse, monkeypatch):
    moves = []

    def move(x, y):
        moves.append((x, y))
        if len(moves) == 4:
            raise RuntimeError("X went away")
        return True

    monkeypatch.setattr(xinput, "move", move)
    with pytest.raises(RuntimeError):
        xinput.drag((0, 0), (100, 0))
    assert [e[0] for e in mouse.events] == ["press", "release"]


def test_typing_right_after_a_click_waits_for_focus(monkeypatch):
    slept = []
    monkeypatch.setattr(inp.time, "sleep", slept.append)
    monkeypatch.setattr(inp, "_last_click", time.monotonic())
    inp._settle_click()
    assert slept and 0.05 < slept[0] <= inp.CLICK_SETTLE_S
    monkeypatch.setattr(inp, "_last_click", -1e9)
    slept.clear()
    inp._settle_click()
    assert not slept


def test_relative_move(monkeypatch):
    moved = []
    monkeypatch.setattr(inp, "_check", lambda: None)
    monkeypatch.setattr(inp, "_pointer", lambda: (100, 100))
    monkeypatch.setattr(inp, "_move", lambda x, y: moved.append((x, y)))
    inp.mouse_move(-30, 5, coords="relative")
    assert moved == [(70, 105)]


# ---------------- what the click did ----------------


def test_effect_check_stops_as_soon_as_the_screen_is_still(monkeypatch):
    from rose.jarvis import visual_evidence

    old = Image.new("RGB", (640, 360), "white")
    new = old.copy()
    ImageDraw.Draw(new).rectangle((100, 60, 500, 300), fill="black")
    shots = [old, new, new, new, new]
    snap = lambda img: {"wins": [{"id": "1", "active": True, "title": "A"}], "ev": visual_evidence(img), "off": (0, 0)}  # noqa: E731
    monkeypatch.setattr(effects, "snapshot", lambda: snap(shots.pop(0) if len(shots) > 1 else shots[0]))
    t = time.monotonic()
    out = effects.settle_and_describe(snap(old))
    assert "screen changed" in out and time.monotonic() - t < 0.3 and len(shots) == 2


def test_a_small_change_at_the_clicked_spot_is_reported(monkeypatch):
    snap = {"wins": [{"id": "1", "active": True, "title": "A"}], "ev": None, "off": (0, 0)}
    monkeypatch.setattr(effects, "snapshot", lambda: dict(snap))
    off, on = Image.new("RGB", (81, 81), "white"), Image.new("RGB", (81, 81), "white")
    ImageDraw.Draw(on).rectangle((34, 34, 46, 46), fill="black")  # a ticked box
    monkeypatch.setattr(pointer, "_look", lambda x, y, r: (off, (40, 40), (0, 0)))
    effects.note_click(300, 200)
    monkeypatch.setattr(pointer, "_look", lambda x, y, r: (on, (40, 40), (0, 0)))
    assert "the clicked spot changed at (300, 200)" in effects.settle_and_describe(snap)
    assert "no visible change" in effects.settle_and_describe(snap)  # the spot is forgotten afterwards


# ---------------- GTK 4: no usable positions in its accessibility tree ----------------


def test_gtk4_windows_give_no_boxes():
    """atspi_helper needs gi, so this runs under the system Python (as in test_token_diet)."""
    code = (
        "import sys, types; sys.path.insert(0, sys.argv[1]); import atspi_helper as h\n"
        "app = lambda kit, ver: types.SimpleNamespace(get_toolkit_name=lambda: kit, get_toolkit_version=lambda: ver)\n"
        "print(h._no_positions(app('GTK', '4.18.6')), h._no_positions(app('gtk', '3.24.49')),\n"
        "      h._no_positions(app('Chromium', '4.0')), h._no_positions(object()))\n"
        "wins = [(app('GTK', '4.18.6'), 'g4'), (app('GTK', '3.24.49'), 'g3')]\n"
        "h._target_windows = lambda req: wins; h._name = str; h.showing = lambda w, exclude=(): [w + ' OK']\n"
        "h._box = lambda n: (5, 5, 9, 9); h._role = lambda n: 'button'\n"
        "print(h.do_names({'all': True})['names'], [e['name'] for e in h.do_boxes({'all': True})['elements']])\n")
    r = subprocess.run(["/usr/bin/python3", "-c", code, str(Path(pointer.__file__).parents[1])],
                       capture_output=True, text=True, timeout=30)
    if r.returncode and "gi" in r.stderr:
        pytest.skip(f"system python can't load atspi_helper: {r.stderr[-200:]}")
    assert r.stdout.split("\n")[:2] == ["True False False False", "['g3 OK'] ['g3 OK']"], r.stderr


# ---------------- two labels read as one word ----------------


def _written(parts, size=17):
    """An image with words at given x positions, and the box around all of them."""
    import numpy as np
    from PIL import ImageFont

    font = ImageFont.load_default(size=size)
    im = Image.new("RGB", (400, 40), "white")
    d = ImageDraw.Draw(im)
    for text, x, back in parts:
        if back:
            d.rectangle((x - 8, 4, x + d.textlength(text, font=font) + 8, 34), fill="#dde", outline="#99a")
        d.text((x, 9), text, font=font, fill="black")
    end = parts[-1][1] + d.textlength(parts[-1][0], font=font)
    return np.array(im), (parts[0][1], 8, end - parts[0][1], 20)


def test_a_button_glued_to_the_text_before_it_is_split():
    arr, box = _written([("chat", 20, False), ("Mute", 75, True)])
    (a, abox), (b, bbox) = ocr._unglue(arr, "chatMute", box)
    assert (a, b) == ("chat", "Mute") and abox[0] == 20 and abs(bbox[0] - 75) <= 3


def test_camel_case_words_stay_whole():
    for word in ("JavaScript", "YouTube", "GitHub", "iPhone"):
        arr, box = _written([(word, 20, False)])
        assert ocr._unglue(arr, word, box) == [(word, box)]
    assert ocr._unglue(arr, "plain", box) == [("plain", box)]
