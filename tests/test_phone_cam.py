"""Live phone camera: JPEG splitting, framed scrcpy packets, the helper's HTTP side and idle rules, the tools'
security wiring, and the dark-scene torch (no phone, camera or systemd needed)."""

from __future__ import annotations

import json
import struct
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from io import BytesIO

import pytest
from PIL import Image as PILImage

from rose import fingerprint, guard
from rose.common import ToolError
from rose.tools import phone_cam as PC
from rose.tools import phone_guard as G


def _jpeg(level: int) -> bytes:
    buf = BytesIO()
    PILImage.new("RGB", (64, 48), (level, level, level)).save(buf, format="JPEG")
    return buf.getvalue()


def test_split_jpegs_keeps_partial_tail():
    a, b = _jpeg(10), _jpeg(200)
    buf = bytearray(b"junk" + a + b[:20])
    assert PC.split_jpegs(buf) == [a]
    assert bytes(buf) == b[:20]
    buf += b[20:]
    assert PC.split_jpegs(buf) == [b] and not buf


def test_luma_tells_dark_from_bright():
    assert G.luma(_jpeg(5)) < G.DARK_LUMA < G.luma(_jpeg(180))
    assert G.luma(b"not a jpeg") == 255.0  # unreadable never counts as dark


def test_framed_packets_mark_frame_ends():
    cfg, frame = b"\x00\x00\x00\x01gSPS", b"\x00\x00\x00\x01eIDR"
    data = (b"h264" + struct.pack(">II", 0x80000000, 0) + struct.pack(">I", 960)  # session packet (size)
            + struct.pack(">QI", 1 << 62, len(cfg)) + cfg + struct.pack(">QI", 0, len(frame)) + frame)
    s = G.Scrcpy(camera="back", framed=True)
    chunks = [data[i:i + 7] for i in range(0, len(data), 7)]
    s.read = lambda: chunks.pop(0) if chunks else b""
    assert list(s.packets()) == [cfg, frame + G.AUD]


def test_scrcpy_camera_options(monkeypatch):
    seen = {}

    class P:
        def __init__(self, cmd, **k):
            seen["cmd"] = cmd[-1]

        def poll(self):
            return 1

        stdout = BytesIO(b"")

        def kill(self):
            pass

    monkeypatch.setattr(G, "_ensure_jar", lambda: None)
    monkeypatch.setattr(G, "_adb_base", lambda: ["adb"])
    monkeypatch.setattr(G.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "5000"})())
    monkeypatch.setattr(G.subprocess, "Popen", P)
    with pytest.raises(ToolError):
        G.Scrcpy(camera="back", max_fps=15, framed=True, torch=True).start()
    cmd = seen["cmd"]
    assert "camera_torch=true" in cmd and "max_fps=15" in cmd and "send_frame_meta=true" in cmd
    assert "raw_stream=true" not in cmd


@pytest.fixture
def helper():
    hub = PC.Hub()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), PC._handler(hub, "tok"))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield hub, f"http://127.0.0.1:{httpd.server_port}"
    hub.end()
    httpd.shutdown()


def test_frame_endpoint_long_polls_and_needs_token(helper):
    hub, base = helper
    hub.put(b"\xff\xd8one\xff\xd9")
    with urllib.request.urlopen(f"{base}/tok/frame") as r:
        assert r.read() == b"\xff\xd8one\xff\xd9" and r.headers["X-Seq"] == "1"
    t = time.monotonic()
    with urllib.request.urlopen(f"{base}/tok/frame?after=1") as r:  # nothing newer: 204 after ~1.5 s
        assert r.status == 204 and time.monotonic() - t > 1
    threading.Timer(0.2, hub.put, [b"\xff\xd8two\xff\xd9"]).start()
    with urllib.request.urlopen(f"{base}/tok/frame?after=1") as r:
        assert r.read() == b"\xff\xd8two\xff\xd9"
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(f"{base}/wrong/frame")


def test_stream_is_ffmpeg_style_multipart(helper):
    hub, base = helper
    hub.put(b"\xff\xd8A\xff\xd9")
    r = urllib.request.urlopen(f"{base}/tok/live.mjpg")
    assert r.headers["Content-Type"] == f"multipart/x-mixed-replace;boundary={PC.BOUNDARY}"
    head = r.read(60)
    assert head.startswith(b"--ffmpeg\r\nContent-Type: image/jpeg\r\nContent-Length: 5\r\n\r\n")
    assert hub.viewers == 1
    r.close()


def test_idle_rules(monkeypatch):
    hub = PC.Hub()
    now = hub.last_request
    assert not hub.idle(now + PC.IDLE_SECONDS - 1)
    assert hub.idle(now + PC.IDLE_SECONDS + 1)
    hub.viewers = 1
    assert not hub.idle(now + 10_000)  # someone watching: never idle
    hub.viewers, hub.left_at = 0, now + 100
    hub.last_request = now + 100
    assert hub.idle(now + 100 + PC.VIEWER_GRACE + 1)  # viewer left, nobody polling: off quickly


def test_frame_tool_needs_running_view(monkeypatch, tmp_path):
    monkeypatch.setattr(PC, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(PC, "_active", lambda: False)
    with pytest.raises(ToolError, match="phone_camera_live_stream first"):
        PC.phone_camera_live_frame()
    assert PC.phone_camera_live_stop() == "The phone camera live view wasn't running."


def test_security_wiring():
    assert {"phone_camera_live_stream", "phone_camera_live_frame"} <= guard.ALWAYS_APPROVE
    assert "phone_camera_live_frame" in guard.LIVE_FRAME_TOOLS
    assert "phone_camera_live_stream" in fingerprint.DEFAULT_FRESH
    assert "phone_camera_live_stop" in fingerprint.ALWAYS_ALLOWED
    assert fingerprint.STREAM_OF_FRAME["phone_camera_live_frame"] == "phone_camera_live_stream"
    assert fingerprint.STREAM_OF_STOP["phone_camera_live_stop"] == "phone_camera_live_stream"
    assert guard.needs_fresh("phone_camera_live_stream", {})


@pytest.fixture
def photo(monkeypatch, tmp_path):
    monkeypatch.setattr(G, "OUT_DIR", tmp_path)
    monkeypatch.setattr(PC, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(PC, "_active", lambda: False)
    monkeypatch.setattr(G, "load_config", lambda: {}, raising=False)
    grabs = []

    def grab(camera, torch=False, **k):
        grabs.append((camera, torch))
        return _jpeg(200 if torch else 3)

    monkeypatch.setattr(G, "_grab_jpeg", grab)
    return grabs


def test_dark_back_photo_retries_with_torch(photo):
    out = G.phone_photo("back")
    assert photo == [("back", False), ("back", True)] and "flashlight" in out[0]


def test_front_photo_never_uses_torch(photo):
    G.phone_photo("front")
    assert photo == [("front", False)]


def test_photo_reuses_live_frame(monkeypatch, photo, tmp_path):
    monkeypatch.setattr(PC, "_active", lambda: True)
    (tmp_path / "s.json").write_text(json.dumps({"camera": "back"}))
    monkeypatch.setattr(PC, "live_jpeg", lambda: _jpeg(150))
    G.phone_photo("back")
    assert photo == []  # no second camera session
    with pytest.raises(ToolError, match="live view is using the back camera"):
        G.phone_photo("front")
