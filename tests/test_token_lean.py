"""Token-lean results for model clients: scaled photos and frames, trimmed JSON and OCR, one-call composites
(claude_usage, phone_selfie). The Rose apps (full_image_clients) keep full-size images and full JSON."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import pytest
from mcp.server.mcpserver import Image
from PIL import Image as PILImage

from rose import fingerprint, guard, output
from rose.common import REDACT_RESULTS, ToolError
from rose.tools import (
    claude_app,
    phone,
    phone_actions,
    phone_cam,
    phone_guard,
    pointer,
    screenshot,
)


def _jpeg(w: int, h: int) -> Image:
    buf = BytesIO()
    PILImage.new("RGB", (w, h), "gray").save(buf, format="JPEG")
    return Image(data=buf.getvalue(), format="jpeg")


def _size(img: Image) -> tuple[int, int]:
    return PILImage.open(BytesIO(img.data)).size


# ---------------- images ----------------

def test_photos_scaled_for_model_clients_with_a_note():
    out = output.lean_media("phone_photo", ["Saved to /x.jpg", _jpeg(1600, 1200)], client="Claude (abc)")
    assert _size(out[1]) == (1024, 768)
    assert out[-1] == "[image sent at 1024x768 (full 1600x1200 on disk)]"


def test_full_image_clients_get_the_original():
    img = _jpeg(1600, 1200)
    out = output.lean_media("phone_photo", ["Saved", img], client="Phone app")
    assert out == ["Saved", img]


def test_live_frames_use_the_frame_side_without_a_note():
    out = output.lean_media("phone_camera_live_frame", ['{"seq":3}', _jpeg(1280, 720)], client="Claude (abc)")
    assert _size(out[1]) == (768, 432) and len(out) == 2


def test_coordinate_previews_and_small_images_untouched():
    big = _jpeg(1600, 1200)
    assert output.lean_media("phone_screenshot", ["p", big], client="Claude (abc)")[1] is big  # maps to taps
    small = _jpeg(640, 480)
    assert output.lean_media("phone_photo", ["p", small], client="Claude (abc)")[1] is small  # no re-encode


def test_sizes_are_configurable(settings):
    settings(model_image_side=0, model_frame_side=512)
    img = _jpeg(1600, 1200)
    assert output.lean_media("webcam_capture", ["w", img], client="Claude (abc)")[1] is img  # 0 = never scale
    assert _size(output.lean_media("webcam_live_frame", ["{}", _jpeg(1280, 720)], client="x")[1]) == (512, 288)


def test_full_image_clients_take_patterns(settings):
    settings(full_image_clients=["Phone app", "Rose*"])
    assert output.full_images("Rose desktop") and output.full_images("Phone app")
    assert not output.full_images("Claude (abc)") and not output.full_images("Forge")


def test_image_tokens_are_logged_for_the_report():
    from rose.config import LOG_DIR

    output.lean_media("phone_photo", ["p", _jpeg(1600, 1200)], client="Claude (abc)")
    last = json.loads(max(LOG_DIR.glob("output-*.jsonl")).read_text().splitlines()[-1])
    assert last["tool"] == "phone_photo" and last["image"] is True
    assert last["tokens_est"] == output.image_tokens(1024, 768) == 1049
    assert any(r["tool"] == "phone_photo" for r in output.report(1))


def test_image_tokens_follow_claudes_own_downscale():
    assert output.image_tokens(750, 1000) == 1000
    assert output.image_tokens(3136, 3136) == output.image_tokens(1568, 1568)


def test_screen_frame_for_a_model_has_no_floor(monkeypatch):
    monkeypatch.setattr(output, "full_images", lambda client=None: False)
    monkeypatch.setattr(screenshot, "_grab_x11", lambda: PILImage.new("RGB", (1920, 1080), "white"))
    meta = json.loads(screenshot.screen_frame(monitor=-1, max_side=1280)[0])
    assert (meta["width"], meta["height"], meta["scale"]) == (768, 432, 2.5)  # mapping still exact
    meta = json.loads(screenshot.screen_frame(monitor=-1, max_side=320)[0])
    assert meta["width"] == 320


def test_phone_screenshot_preview_is_smaller(monkeypatch):
    buf = BytesIO()
    PILImage.new("RGB", (1080, 2400), "white").save(buf, format="PNG")
    monkeypatch.setattr(phone, "screencap", lambda timeout=30: buf.getvalue())
    note, img = phone.phone_screenshot(include_image=True)
    assert _size(img) == (461, 1024) and "preview 461x1024" in note


# ---------------- trimmed JSON / OCR ----------------

def _live(monkeypatch, client_full: bool):
    monkeypatch.setattr(output, "full_images", lambda client=None: client_full)
    monkeypatch.setattr(phone_cam, "require", lambda *a: None)
    monkeypatch.setattr(phone_cam, "_state", lambda: {"camera": "back", "quality": "medium", "port": 1, "token": "t"})
    monkeypatch.setattr(phone_cam, "_active", lambda: True)
    monkeypatch.setattr(phone_cam, "_get_frame", lambda st, after=0: (b"\xff\xd8jpeg", 7, 0.0))
    return json.loads(phone_cam.phone_camera_live_stream("back")[0])


def test_live_stream_json_trimmed_for_models(monkeypatch):
    assert set(_live(monkeypatch, False)) == {"camera", "seq", "torch", "max_minutes"}


def test_live_stream_json_full_for_the_phone_app(monkeypatch):
    info = _live(monkeypatch, True)
    assert info["stream"].endswith("/t/live.mjpg") and "content_type" in info


def test_clean_ocr_drops_noise_keeps_numbers():
    raw = "Inbox    (3)\n| = —\n@ ©\n5%\n€9\nx\nSend\nSend\n— Done —\n$12.50 / mo\n| a |"
    assert screenshot.clean_ocr(raw) == "Inbox (3)\n5%\n€9\nSend\n— Done —\n$12.50 / mo"


def test_ocr_phrases_split_on_wide_gaps(monkeypatch):
    def w(t, x0, x1):
        return {"t": t, "x0": x0, "y0": 100, "x1": x1, "y1": 110}
    rows = [[w("Sam", 10, 40), w("-", 43, 48), w("Pro", 51, 80), w("Settings", 300, 380)]]
    monkeypatch.setattr(pointer, "_ocr_rows", lambda area, procs=None: (rows, 1000, 0, "x"))
    got = pointer.ocr_phrases()
    assert [p["text"] for p in got] == ["Sam - Pro", "Settings"]
    assert (got[0]["x"], got[0]["y"]) == (1045, 105)


# ---------------- claude_usage ----------------

USAGE_PAGE = ("Text in the active window:\nSettings\nUsage\nPlan usage limits\nCurrent session\nResets in 2 hr 13 min\n"
              "23% used\nWeekly limits\nLearn more about usage limits\nAll models\nResets Tue 9:30 AM\n41% used\n"
              "Chats\nProjects")


class _Desk:
    """A fake desktop: the Claude window, OCR phrases per step, recorded clicks."""

    def __init__(self, monkeypatch, phrases: list[list[dict]], pages: list[str], window: bool = True):
        self.clicks: list[tuple[int, int]] = []
        self.keys: list[str] = []
        self.opened = []
        win = {"id": "0x1", "title": "Claude", "app": "Claude", "x": 0, "y": 0, "width": 1200, "height": 900}
        self.wins = [win] if window else []
        from rose.tools import apps
        from rose.tools import input as inp

        monkeypatch.setattr(apps, "list_windows", lambda: self.wins)
        monkeypatch.setattr(apps, "focus_window", lambda w: "ok")

        def open_app(a):
            self.opened.append(a)
            self.wins.append(win)
        monkeypatch.setattr(apps, "open_app", open_app)
        monkeypatch.setattr(inp, "_check", lambda: None)
        monkeypatch.setattr(inp, "_move", lambda x, y: self.clicks.append((x, y)))
        monkeypatch.setattr(claude_app, "run", lambda cmd: self.keys.append(cmd[-1]) if cmd[1] == "key" else None)
        monkeypatch.setattr(claude_app.time, "sleep", lambda s: None)
        monkeypatch.setattr(claude_app, "_phrases", lambda: phrases.pop(0))
        monkeypatch.setattr(screenshot, "screen_ocr", lambda area="": pages.pop(0))


def P(text, x, y):
    return {"text": text, "x": x, "y": y}


def test_claude_usage_clicks_profile_settings_usage(monkeypatch):
    desk = _Desk(monkeypatch, [
        [P("New chat", 100, 80), P("Sam - Pro", 120, 860), P("Upgrade to Max", 900, 860)],
        [P("Settings", 120, 700), P("Settings", 600, 40), P("Help", 120, 740)],
        [P("General", 200, 150), P("Usage", 200, 300), P("Usage", 700, 200)],
    ], ["Text in the active window:\nNew chat\nSam Pro", USAGE_PAGE])
    out = claude_app.claude_usage()
    assert desk.clicks == [(120, 860), (120, 700), (200, 300)]
    assert out.splitlines() == ["Claude usage (desktop app, Settings > Usage):", "Plan usage limits",
                                "Current session", "Resets in 2 hr 13 min", "23% used", "Weekly limits",
                                "All models", "Resets Tue 9:30 AM", "41% used"]
    assert desk.opened == []


def test_claude_usage_already_on_the_page_clicks_nothing(monkeypatch):
    desk = _Desk(monkeypatch, [], [USAGE_PAGE])
    assert "41% used" in claude_app.claude_usage()
    assert desk.clicks == []


def test_claude_usage_opens_the_app_when_closed(monkeypatch):
    desk = _Desk(monkeypatch, [], [USAGE_PAGE], window=False)
    claude_app.claude_usage()
    assert desk.opened == [claude_app.APP_ID]


def test_claude_usage_no_profile_button_clicks_nothing(monkeypatch):
    desk = _Desk(monkeypatch, [[P("Upgrade to Pro", 900, 860), P("Sam - Pro", 120, 100)]], ["Text:\nhello"])
    with pytest.raises(ToolError, match="profile button"):
        claude_app.claude_usage()
    assert desk.clicks == []


def test_claude_usage_menu_without_settings_is_closed(monkeypatch):
    desk = _Desk(monkeypatch, [[P("Sam Max", 120, 860)], [P("Help", 120, 740)]], ["Text:\nhello"])
    with pytest.raises(ToolError, match="no Settings"):
        claude_app.claude_usage()
    assert desk.clicks == [(120, 860)] and desk.keys == ["Escape"]


def test_usage_lines_filter():
    assert claude_app.usage_lines("Chats\nLearn more about limits\n 23%  used \n23% used\nResets soon") == [
        "23% used", "Resets soon"]


# ---------------- phone_selfie ----------------

class _Phone:
    def __init__(self, monkeypatch, tmp_path, new_file: bool = True, shutter: bool = True):
        self.cmds: list[str] = []
        self.listings = ["IMG_1.jpg\nIMG_0.jpg", "IMG_2.jpg\nIMG_1.jpg" if new_file else "IMG_1.jpg"]
        clock = iter(range(10**6))
        monkeypatch.setattr(phone_cam, "_active", lambda: False)
        monkeypatch.setattr(phone_actions, "_awake", lambda: None)
        monkeypatch.setattr(phone_guard, "OUT_DIR", tmp_path)
        monkeypatch.setattr(phone_guard.time, "sleep", lambda s: None)
        monkeypatch.setattr(phone_guard.time, "monotonic", lambda: float(next(clock)))
        node = {"desc": "Shutter", "text": "", "id": "com.cam:id/shutter_button", "clickable": True, "x": 540, "y": 2000}
        monkeypatch.setattr(phone_actions, "_wait_ui", lambda pred, s: pred([node]) if shutter else None)
        monkeypatch.setattr(phone_actions, "_tap", lambda n: self.cmds.append(f"tap {n['x']},{n['y']}"))
        monkeypatch.setattr(phone, "_shell", lambda *a, **k: self.cmds.append(" ".join(a)) or "")

        def adb(*a, **k):
            if a[:1] == ("pull",):
                buf = BytesIO()
                PILImage.new("RGB", (3000, 4000), "white").save(buf, format="JPEG")
                Path(a[-1]).write_bytes(buf.getvalue())
                self.cmds.append("pull " + a[-2])
                return ""
            if "ls -t" in a[-1]:
                return self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
            self.cmds.append(a[-1])
            return ""
        monkeypatch.setattr(phone, "_adb", adb)


def test_phone_selfie_one_call(monkeypatch, tmp_path):
    ph = _Phone(monkeypatch, tmp_path)
    text, img = phone_guard.phone_selfie()
    assert ph.cmds[0] == phone_guard.SELFIE_INTENT and "CAMERA_FACING 1" in ph.cmds[0]
    assert ph.cmds[1:] == ["tap 540,2000", "input keyevent KEYCODE_HOME", "pull /sdcard/DCIM/Camera/IMG_2.jpg"]
    assert "IMG_2.jpg" in text and str(tmp_path) in text
    # the model gets it scaled; the full file stays on disk
    out = output.lean_media("phone_selfie", [text, img], client="Claude (abc)")
    assert _size(out[1]) == (768, 1024)
    assert PILImage.open(next(tmp_path.glob("selfie-*.jpg"))).size == (3000, 4000)


def test_phone_selfie_camera_key_when_no_shutter_label(monkeypatch, tmp_path):
    ph = _Phone(monkeypatch, tmp_path, shutter=False)
    phone_guard.phone_selfie()
    assert "input keyevent KEYCODE_CAMERA" in ph.cmds


def test_phone_selfie_no_photo_closes_the_camera(monkeypatch, tmp_path):
    ph = _Phone(monkeypatch, tmp_path, new_file=False)
    with pytest.raises(ToolError, match="no new photo"):
        phone_guard.phone_selfie()
    assert ph.cmds[-1] == "input keyevent KEYCODE_HOME"


def test_phone_selfie_refuses_while_live_view_runs(monkeypatch):
    monkeypatch.setattr(phone_cam, "_active", lambda: True)
    with pytest.raises(ToolError, match="live view"):
        phone_guard.phone_selfie()


def test_shutter_ignores_video_buttons():
    vid = {"desc": "Video shutter", "text": "", "id": "", "clickable": True}
    pic = {"desc": "Take photo", "text": "", "id": "", "clickable": True}
    assert phone_guard._shutter([vid, pic]) is pic


# ---------------- safety rules ----------------

def test_new_tools_keep_the_safety_rules():
    assert "phone_selfie" in guard.ALWAYS_APPROVE and guard.needs_fresh("phone_selfie", {})
    assert "phone_selfie" in fingerprint.DEFAULT_FRESH
    assert "claude_usage" in guard.GUI_TOOLS and "claude_usage" in guard.UNTRUSTED_TOOLS
    assert "claude_usage" in REDACT_RESULTS
