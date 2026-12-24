"""OCR engine switch (rose/ocr.py): RapidOCR as tesseract-style TSV, tesseract as the fallback."""

from __future__ import annotations

import types

import pytest
from PIL import Image

from rose import jarvis, ocr
from rose.tools import pointer, screenshot


class FakeEngine:
    """Stands in for RapidOCR: two lines of words with quad boxes, in the pixels of the image it gets."""

    def __init__(self):
        self.seen = []

    def __call__(self, arr, return_word_box=False):
        self.seen.append(arr.shape)
        return types.SimpleNamespace(word_results=[
            (("File", 0.99, [[10, 10], [40, 10], [40, 24], [10, 24]]),
             ("Edit", 0.97, [[50, 10], [80, 10], [80, 24], [50, 24]])),
            (("Save", 0.95, [[10, 40], [44, 40], [44, 54], [10, 54]]),),
        ])


@pytest.fixture
def rapid(monkeypatch):
    eng = FakeEngine()
    ocr.forget()  # no frames remembered from another test
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "_get", lambda: eng)
    return eng


def test_falls_back_when_unavailable(monkeypatch):
    monkeypatch.setattr(ocr, "available", lambda: False)
    img = Image.new("L", (100, 60), 255)
    assert ocr.tsv(img) is None and ocr.text(img) is None


def test_not_available_without_models(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "MODEL_DIR", tmp_path)
    assert not ocr.models_present() and not ocr.available()
    assert ocr.engine_name() == "tesseract"


def test_config_can_force_tesseract(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "MODEL_DIR", tmp_path)
    for f in ocr.MODEL_FILES:
        (tmp_path / f).write_bytes(b"x")
    monkeypatch.setattr(ocr, "installed", lambda: True)
    monkeypatch.setattr(ocr, "load_config", lambda: {"ocr_engine": "tesseract"})
    assert not ocr.available()
    monkeypatch.setattr(ocr, "load_config", lambda: {"ocr_engine": "auto"})
    assert ocr.available()


def test_tsv_is_tesseract_shaped(rapid):
    t = ocr.tsv(Image.new("L", (200, 100), 255))
    rows = [r.split("\t") for r in t.splitlines()]
    assert rows[0][0] == "level" and rows[1][:1] == ["1"] and rows[1][8:10] == ["200", "100"]
    words = [r for r in rows if r[0] == "5"]
    assert [w[11] for w in words] == ["File", "Edit", "Save"]
    assert words[0][2] == words[1][2] != words[2][2]  # one block per OCR line
    assert words[0][6:10] == ["10", "10", "30", "14"] and float(words[0][10]) == pytest.approx(99)


def test_prescaled_shrinks_then_scales_boxes_back(rapid):
    t = ocr.tsv(Image.new("L", (400, 200), 255), prescaled=2)
    assert rapid.seen[-1][:2] == (100, 200)  # ran on the original size
    first = [r.split("\t") for r in t.splitlines() if r.startswith("5\t")][0]
    assert first[6:10] == ["20", "20", "60", "28"]  # back in the enlarged image's pixels


def test_text_orders_lines(rapid):
    assert ocr.text(Image.new("L", (200, 100), 255)) == "File Edit\nSave"


def test_engine_error_means_fallback(monkeypatch):
    def boom():
        raise RuntimeError("onnx broke")
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "_get", boom)
    assert ocr.tsv(Image.new("L", (10, 10))) is None


def test_jarvis_reads_rapid_boxes(rapid):
    boxes = jarvis.recognize(Image.new("L", (200, 100), 255), 1.0, (1000, 0))
    texts = sorted(b["text"] for b in boxes)
    assert "Save" in texts and any("File" in t for t in texts)
    save = next(b for b in boxes if b["text"] == "Save")
    assert save["sx"] == 1027 and save["sy"] == 47  # screen pixels, offset applied


def test_screenshot_text_uses_rapid(rapid, monkeypatch):
    called = []
    monkeypatch.setattr(screenshot.subprocess, "run", lambda *a, **k: called.append(a))
    out = screenshot._ocr_uncached(Image.new("RGB", (300, 120), "white"), 4000)
    assert "File Edit" in out and "Save" in out and not called  # tesseract never ran
    lines, conf = screenshot._tess_lines(Image.new("L", (200, 100), 255), "6")
    assert lines == ["File Edit", "Save"] and conf > 90


def test_pointer_tsv_uses_rapid_and_caches(rapid, monkeypatch):
    monkeypatch.setattr(pointer.subprocess, "Popen", lambda *a, **k: pytest.fail("tesseract must not run"))
    pointer._tsv_cache.clear()
    gray = Image.new("L", (240, 120), 255)
    t1 = pointer._tsv_cached(gray, None, 2)
    t2 = pointer._tsv_cached(gray, None, 2)
    assert t1 == t2 and len(rapid.seen) == 1
    pointer._tsv_cache.clear()


def test_models_cli_lists_ocr(capsys):
    from rose import models
    assert models.cli("status") == 0
    assert "ocr" in capsys.readouterr().out
    assert models.cli("fetch", "nope") == 1


def test_models_stt_entry_reports_files(tmp_path, monkeypatch):
    from rose import config, models
    monkeypatch.setattr(config, "ROSE_HOME", tmp_path)
    e = next(x for x in models.entries() if x.name == "stt")
    assert e.status() == "model missing" and "app.stt_local fetch" in e.fetch()
    d = tmp_path / "models" / models.STT_DIR_NAME
    d.mkdir(parents=True)
    for f in models.STT_FILES:
        (d / f).write_bytes(b"x")
    assert e.status().startswith("ready")
