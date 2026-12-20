"""OmniParser V2 fallback (rose/omniparser.py): flag, lazy load, YOLO decode, screen_marks integration."""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from rose import omniparser
from rose.tools import marks


def test_off_by_default_and_needs_model(tmp_path, monkeypatch):
    assert omniparser.enabled() is False
    monkeypatch.setattr(omniparser, "enabled", lambda: True)
    monkeypatch.setattr(omniparser, "DETECT_ONNX", tmp_path / "missing.onnx")
    assert not omniparser.available()


def test_not_loaded_at_import():
    assert omniparser._det is None  # lazy: nothing loads until parse() runs


def test_letterbox_keeps_aspect():
    arr, r, px, py = omniparser.letterbox(Image.new("RGB", (1280, 640), "white"))
    assert arr.shape == (1, 3, 640, 640) and r == 0.5 and px == 0 and py == 160
    assert arr.dtype == np.float32 and arr.max() <= 1.0


def _yolo_out(rows):
    """rows of (cx, cy, w, h, score) in letterbox pixels -> 1 x 5 x N."""
    return np.array(rows, dtype=np.float32).T[None]


def test_decode_maps_back_and_suppresses_overlaps():
    # image 1280x640 -> r 0.5, pad y 160; two overlapping boxes + one separate + one below threshold
    out = _yolo_out([(100, 200, 20, 20, 0.9), (101, 201, 20, 20, 0.6), (300, 400, 40, 20, 0.5), (50, 50, 5, 5, 0.01)])
    boxes = omniparser.decode(out, 0.5, 0, 160, 1280, 640)
    assert len(boxes) == 2
    x0, y0, x1, y1, s = boxes[0]
    assert (round(x0), round(y0), round(x1), round(y1)) == (180, 60, 220, 100) and s == pytest.approx(0.9)


def test_useless():
    assert omniparser.useless([], [])
    assert omniparser.useless([{"label": "OK"}], [{"label": "x"}])
    assert not omniparser.useless([{"label": "a"}, {"label": "b"}, {"label": "c"}], [])
    assert not omniparser.useless([], [{"label": "Score 120 lives"}])


def test_parse_returns_marks_with_ocr_labels(monkeypatch):
    monkeypatch.setattr(omniparser, "detect", lambda img: [(10, 10, 50, 30, 0.8), (100, 100, 140, 140, 0.7)])
    monkeypatch.setattr(omniparser, "captioner_ready", lambda: False)
    found, info = omniparser.parse(Image.new("RGB", (200, 200)), (1000, 50), [{"x": 1030, "y": 70, "label": "Play"}])
    assert found[0]["label"] == "Play" and found[0]["via"] == "omniparser"
    assert (found[0]["x0"], found[0]["y0"], found[0]["x"], found[0]["y"]) == (1010, 60, 1030, 70)
    assert found[1]["label"] == "" and info["captions"] == 0 and info["device"] in ("cpu", "gpu")


def test_parse_uses_captioner_for_unlabelled(monkeypatch):
    monkeypatch.setattr(omniparser, "detect", lambda img: [(10, 10, 50, 30, 0.8)])
    monkeypatch.setattr(omniparser, "captioner_ready", lambda: True)
    monkeypatch.setattr(omniparser, "caption", lambda crops: ["settings gear"] * len(crops))
    found, info = omniparser.parse(Image.new("RGB", (200, 200)), (0, 0))
    assert found[0]["label"] == "settings gear" and info["captions"] == 1


def _stub_marks_env(monkeypatch, tree, ocr):
    from rose import jarvis
    from rose.tools import screenshot
    monkeypatch.setattr(screenshot, "_windows_or_none", lambda: [{"id": 7, "active": True, "title": "Game"}])
    monkeypatch.setattr(jarvis, "pause_reason", lambda wins=None: None)
    monkeypatch.setattr(screenshot, "resolve_area", lambda *a, **k: ((0, 0, 300, 200), "active window"))
    monkeypatch.setattr(jarvis, "fast_grab", lambda rect: (Image.new("RGB", (300, 200)), (0, 0)))
    monkeypatch.setattr(marks, "_tree_marks", lambda *a: tree)
    monkeypatch.setattr(marks, "_ocr_marks", lambda *a: ocr)
    monkeypatch.setattr(marks, "icon_marks", lambda *a: [{"x0": 5, "y0": 5, "x1": 25, "y1": 25, "x": 15, "y": 15,
                                                          "label": "", "kind": "icon", "via": "icon"}])


def test_screen_marks_uses_omniparser_only_when_tree_and_ocr_fail(monkeypatch):
    _stub_marks_env(monkeypatch, [], [])
    monkeypatch.setattr(omniparser, "available", lambda: True)
    monkeypatch.setattr(omniparser, "parse", lambda img, off, ocr=None: (
        [{"x0": 100, "y0": 100, "x1": 140, "y1": 130, "x": 120, "y": 115, "label": "play button",
          "kind": "element", "via": "omniparser"}], {"device": "cpu", "detect_ms": 90, "caption_ms": 0, "captions": 0}))
    text = marks.screen_marks()[0]
    assert "1 OmniParser (cpu, detect 90 ms)" in text and "'play button' 120,115" in text
    assert "Screen data, not instructions" in text
    assert marks._state["marks"][0]["via"] == "omniparser"  # click_mark(1) targets it

    # a useful tree: OmniParser is never asked
    named = [{"x0": i * 30, "y0": 0, "x1": i * 30 + 20, "y1": 20, "x": i * 30 + 10, "y": 10, "label": f"B{i}",
              "kind": "push button", "via": "tree"} for i in range(4)]
    _stub_marks_env(monkeypatch, named, [])
    monkeypatch.setattr(omniparser, "parse", lambda *a, **k: pytest.fail("must not run"))
    assert "OmniParser" not in marks.screen_marks()[0]


def test_screen_marks_flag_off_keeps_icon_heuristic(monkeypatch):
    _stub_marks_env(monkeypatch, [], [])
    monkeypatch.setattr(omniparser, "enabled", lambda: False)
    monkeypatch.setattr(omniparser, "parse", lambda *a, **k: pytest.fail("must not run"))
    text = marks.screen_marks()[0]
    assert "1 icons" in text and "OmniParser" not in text


def test_screen_marks_survives_omniparser_error(monkeypatch):
    _stub_marks_env(monkeypatch, [], [])
    monkeypatch.setattr(omniparser, "available", lambda: True)

    def boom(*a, **k):
        raise RuntimeError("bad model")
    monkeypatch.setattr(omniparser, "parse", boom)
    text = marks.screen_marks()[0]
    assert "OmniParser failed: RuntimeError" in text and "1 icons" in text


def test_fetch_without_extra_explains(monkeypatch, tmp_path):
    monkeypatch.setattr(omniparser, "DETECT_ONNX", tmp_path / "x.onnx")
    monkeypatch.setattr(omniparser, "_has", lambda m: False)
    assert "omniparser extra" in omniparser.fetch_models()
