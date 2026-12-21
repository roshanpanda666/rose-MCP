"""Live phone camera (back or front) over ADB (Wi-Fi or Tailscale), like the webcam live view.

One helper process (transient user service rose-phonecam, `python -m rose.tools.phone_cam`) holds the camera:
scrcpy-server streams H.264 with frame boundaries (no extra frame of delay), ffmpeg decodes it to JPEGs, and the
helper keeps only the newest JPEG in memory. It serves, on 127.0.0.1 only and under a random per-session token:

  /<token>/live.mjpg   multipart MJPEG for viewers (the phone app relays it; a few viewers at once)
  /<token>/frame       the newest JPEG (long-polls with ?after=<seq>), what phone_camera_live_frame returns

Nothing is written to disk except the session file (port, token, camera; mode 0600). The helper stops by itself
VIEWER_GRACE seconds after the last viewer leaves when nobody polled a frame for that long, IDLE_SECONDS after
the last frame request with no viewer, after MAX_SECONDS, or when the phone link drops. Android shows its green
camera dot the whole time (it can't be hidden); the laptop shows a notification on start.

Dark scene (back camera, phone_camera_auto_torch on): after ~3 s of dark frames the helper restarts the camera
once with scrcpy's camera_torch, so the flashlight lights the scene; closing the camera turns it off again.

Security: phone_camera_live_stream is approval-gated for remote clients and always needs a fresh fingerprint
(guard.ALWAYS_APPROVE); phone_camera_live_frame runs only for the caller whose stream start was approved
(fingerprint.STREAM_OF_FRAME) and is itself approval-gated in passphrase mode; phone_camera_live_stop is never
gated (it only switches the camera off).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Literal

from rose.common import ToolError, notify_desktop, require, run
from rose.config import ROSE_HOME, load_config

UNIT = "rose-phonecam"
PORT = 8799
STATE = ROSE_HOME / "phone" / ".cam-live.json"
BOUNDARY = "ffmpeg"  # same multipart format as ROSE's ffmpeg streams, so the phone app's relay parses it as-is
IDLE_SECONDS = 60      # no viewer and no frame request for this long: camera off
VIEWER_GRACE = 5       # the last viewer left and nobody polled frames lately: camera off after this
MAX_SECONDS = 1800     # hard cap per session (the fingerprint stream ticket ends then too)
MAX_VIEWERS = 3
START_TIMEOUT = 20

# quality -> (longest side, max fps, H.264 bit rate, JPEG q). Lower q = sharper, bigger.
QUALITIES = {
    "low": (640, 10, 1_500_000, 6),
    "medium": (960, 15, 3_000_000, 5),
    "high": (1280, 24, 6_000_000, 4),
}


# ---------------- helper process ----------------

class Hub:
    """Newest JPEG + who is watching. Thread-safe."""

    def __init__(self):
        self.cond = threading.Condition()
        self.jpeg = b""
        self.seq = 0
        self.at = 0.0
        self.viewers = 0
        self.last_request = time.monotonic()
        self.left_at = 0.0  # when the last viewer left (0 = never had one)
        self.ended = False
        self.torch = False  # the flashlight is on (dark scene)

    def put(self, jpeg: bytes) -> None:
        with self.cond:
            self.jpeg, self.seq, self.at = jpeg, self.seq + 1, time.time()
            self.cond.notify_all()

    def wait_newer(self, seq: int, timeout: float) -> tuple[bytes, int, float]:
        with self.cond:
            self.cond.wait_for(lambda: self.seq > seq or self.ended, timeout)
            return self.jpeg, self.seq, self.at

    def end(self) -> None:
        with self.cond:
            self.ended = True
            self.cond.notify_all()

    def idle(self, now: float) -> bool:
        with self.cond:
            if self.viewers:
                return False
            since_req = now - self.last_request
            if self.left_at and now - self.left_at > VIEWER_GRACE and since_req > VIEWER_GRACE:
                return True
            return since_req > IDLE_SECONDS


def split_jpegs(buf: bytearray) -> list[bytes]:
    """Take whole JPEGs (SOI..EOI) off the front of ffmpeg's image2pipe output; the rest stays in buf.
    ffmpeg's baseline JPEGs carry no thumbnail, and 0xFF in entropy data is stuffed, so EOI only ends a picture."""
    out = []
    while True:
        start = buf.find(b"\xff\xd8")
        if start < 0:
            buf.clear()
            return out
        end = buf.find(b"\xff\xd9", start + 2)
        if end < 0:
            del buf[:start]
            return out
        out.append(bytes(buf[start:end + 2]))
        del buf[:end + 2]


def _handler(hub: Hub, token: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def do_GET(self):  # noqa: N802
            path, _, query = self.path.partition("?")
            if path == f"/{token}/frame":
                return self._frame(query)
            if path == f"/{token}/live.mjpg":
                return self._stream()
            self.send_error(404)

        def _frame(self, query: str):
            after = 0
            for part in query.split("&"):
                k, _, v = part.partition("=")
                if k == "after" and v.isdigit():
                    after = int(v)
            with hub.cond:
                hub.last_request = time.monotonic()
            jpeg, seq, at = hub.wait_newer(after, 1.5 if after else 6)
            if not jpeg:
                self.send_error(503, "no picture yet")
                return
            self.send_response(204 if seq <= after else 200)
            self.send_header("X-Seq", str(seq))
            self.send_header("X-At", f"{at:.3f}")
            self.send_header("X-Torch", "1" if hub.torch else "0")
            self.send_header("Cache-Control", "no-store")
            if seq <= after:
                self.end_headers()
                return
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            self.end_headers()
            self.wfile.write(jpeg)

        def _stream(self):
            with hub.cond:
                if hub.viewers >= MAX_VIEWERS:
                    self.send_error(429, "too many viewers")
                    return
                hub.viewers += 1
            try:
                self.send_response(200)
                self.send_header("Content-Type", f"multipart/x-mixed-replace;boundary={BOUNDARY}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                seq = 0
                while not hub.ended:
                    jpeg, new, _ = hub.wait_newer(seq, 2)
                    if new <= seq or not jpeg:
                        continue
                    seq = new
                    self.wfile.write(f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}"
                                     "\r\n\r\n".encode() + jpeg + b"\r\n")
                    self.wfile.flush()
            except OSError:
                pass  # viewer left
            finally:
                with hub.cond:
                    hub.viewers -= 1
                    if not hub.viewers:
                        hub.left_at = time.monotonic()

    return H


class Pipeline:
    """scrcpy camera -> ffmpeg (H.264 -> JPEG) -> hub. Restartable (e.g. with the torch on)."""

    def __init__(self, hub: Hub, camera: str, quality: str, torch: bool = False):
        from rose.tools import phone_guard

        max_side, fps, bit_rate, self.q = QUALITIES[quality]
        self.hub, self.torch = hub, torch
        self.cam = phone_guard.Scrcpy(camera=camera, max_size=max_side, bit_rate=bit_rate, max_fps=fps,
                                      framed=True, torch=torch)
        self.dec: subprocess.Popen | None = None
        self.drainer: threading.Thread | None = None
        self.stopping = False

    def start(self) -> None:
        self.cam.start()
        self.dec = subprocess.Popen(
            # No -fflags nobuffer: with it the raw H.264 demuxer emits nothing. The AUD after each frame ends its
            # access unit at once (~70 ms decode lag vs ~140 ms) but counts as an empty one: -max_error_rate 1.
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-flags", "low_delay", "-probesize", "32",
             "-analyzeduration", "0", "-max_error_rate", "1", "-f", "h264", "-i", "pipe:0",
             "-pix_fmt", "yuvj420p", "-c:v", "mjpeg", "-q:v", str(self.q), "-f", "image2pipe", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._feed, daemon=True).start()
        self.drainer = threading.Thread(target=self._drain, daemon=True)
        self.drainer.start()

    def _feed(self) -> None:
        try:
            for pkt in self.cam.packets():
                self.dec.stdin.write(pkt)
                self.dec.stdin.flush()
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.dec.stdin.close()
            except OSError:
                pass

    def _drain(self) -> None:
        buf = bytearray()
        while True:
            chunk = self.dec.stdout.read1(1 << 16)
            if not chunk:
                break
            buf += chunk
            for jpeg in split_jpegs(buf):
                self.hub.put(jpeg)

    def alive(self) -> bool:
        return bool(self.drainer and self.drainer.is_alive())

    def stop(self) -> None:
        self.stopping = True
        self.cam.stop()  # closing the camera turns the torch off too
        if self.dec:
            self.dec.kill()
        if self.drainer:
            self.drainer.join(2)


TORCH_WARMUP = 2.5   # seconds of auto-exposure before judging brightness
TORCH_DARK_CHECKS = 3  # dark this many checks in a row (1 s apart): torch on


def serve(camera: str, quality: str, serial: str, token: str, port: int = PORT, torch: bool = False) -> int:
    """Helper main loop: camera -> ffmpeg -> Hub -> HTTP, until idle / capped / the phone goes away.
    torch: switch the flashlight on (restarting the camera once) when the picture stays dark."""
    from rose.tools import phone, phone_guard

    if serial:
        phone._serial_cache = (time.monotonic() + 10**9, serial)  # the tool picked the phone: keep it
    hub = Hub()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), _handler(hub, token))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    pipe = Pipeline(hub, camera, quality)
    pipe.start()
    started = piped_at = time.monotonic()
    dark, next_check = 0, 0.0
    try:
        while pipe.alive():
            now = time.monotonic()
            if hub.idle(now) or now - started > MAX_SECONDS:
                break
            if torch and not pipe.torch and now - piped_at > TORCH_WARMUP and now >= next_check:
                next_check = now + 1
                with hub.cond:
                    jpeg = hub.jpeg
                dark = dark + 1 if jpeg and phone_guard.luma(jpeg) < phone_guard.DARK_LUMA else 0
                if dark >= TORCH_DARK_CHECKS:  # viewers stay connected: the hub keeps the last frame meanwhile
                    pipe.stop()
                    pipe = Pipeline(hub, camera, quality, torch=True)
                    try:
                        pipe.start()
                        hub.torch = True
                    except Exception:  # no torch on this phone: back to the plain camera
                        pipe = Pipeline(hub, camera, quality)
                        pipe.torch = True  # don't try again
                        pipe.start()
                    piped_at = time.monotonic()
            time.sleep(0.5)
    finally:
        hub.end()
        pipe.stop()
        httpd.shutdown()
        STATE.unlink(missing_ok=True)
    return 0


# ---------------- tools ----------------

def _active() -> bool:
    from rose.common import systemctl_user

    return systemctl_user("is-active", UNIT) == "active"


def _stop_unit() -> None:
    from rose.common import systemctl_user

    systemctl_user("stop", UNIT)
    for _ in range(30):
        if not _active():
            break
        time.sleep(0.1)
    STATE.unlink(missing_ok=True)


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


_last_torch = False


def _quality(quality: str) -> str:
    q = (quality or load_config().get("phone_camera_live_quality") or "medium").lower()
    if q not in QUALITIES:
        raise ToolError(f"quality must be one of {', '.join(QUALITIES)}")
    return q


def _get_frame(st: dict, after: int = 0) -> tuple[bytes, int, float]:
    """(jpeg or b"" when nothing newer came in ~1.5 s, seq, unix time) from the running helper.
    Whether the torch is on lands in _last_torch."""
    global _last_torch
    url = f"http://127.0.0.1:{st['port']}/{st['token']}/frame" + (f"?after={int(after)}" if after else "")
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            _last_torch = r.headers.get("X-Torch") == "1"
            return r.read() if r.status == 200 else b"", int(r.headers.get("X-Seq", 0)), \
                float(r.headers.get("X-At", 0))
    except urllib.error.HTTPError as e:
        raise ToolError(f"The phone camera has no picture ({e.code}).") from None
    except OSError:
        raise ToolError("The phone camera live view isn't running: call phone_camera_live_stream.") from None


def live_jpeg() -> bytes | None:
    """The newest live frame while the live view runs (phone_photo uses it: the camera is busy then)."""
    st = _state()
    if not st or not _active():
        return None
    try:
        return _get_frame(st)[0] or None
    except ToolError:
        return None


def ensure_stream(camera: str = "back", quality: str = "") -> dict:
    """Start the live camera helper, or share the running one; returns its session (port, token, camera,
    quality). phone_camera_live_stream and vision mode both start the camera through here."""
    from rose.tools import phone_guard

    if camera not in ("back", "front"):
        raise ToolError("camera must be back or front")
    asked = quality
    quality = _quality(quality)
    require("ffmpeg", "sudo apt install ffmpeg")
    st = _state()
    if _active() and st.get("camera") == camera and (not asked or st.get("quality") == quality):
        quality = st.get("quality", quality)  # already running (e.g. the phone app's view): share it
    else:
        if _active():
            _stop_unit()  # one camera: switching side or quality restarts it
        base = phone_guard._adb_base()  # raises "No phone connected."
        serial = base[2] if len(base) > 2 else ""
        phone_guard._ensure_jar()
        token = secrets.token_urlsafe(18)
        st = {"camera": camera, "quality": quality, "port": PORT, "token": token, "started": time.time()}
        STATE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(st, f)
        env = [f"--setenv={k}={os.environ[k]}" for k in ("PATH", "HOME", "ANDROID_ADB_SERVER_PORT")
               if os.environ.get(k)]
        run(["systemd-run", "--user", "--collect", f"--unit={UNIT}", "--property=KillSignal=SIGINT",
             f"--property=RuntimeMaxSec={MAX_SECONDS + 30}", *env,
             sys.executable, "-m", "rose.tools.phone_cam", "--camera", camera, "--quality", quality,
             "--serial", serial, "--token", token, "--port", str(PORT),
             *(["--torch"] if phone_guard.auto_torch(camera) else [])])
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if not _active():
                STATE.unlink(missing_ok=True)
                raise ToolError("The phone camera didn't start (phone locked down, camera in use by another app, "
                                "or the ADB link dropped). `journalctl --user -u rose-phonecam` has details.")
            try:
                if _get_frame(st)[0]:
                    break
            except ToolError:
                time.sleep(0.3)
        else:
            _stop_unit()
            raise ToolError("The phone camera sent no picture.")
        notify_desktop("ROSE phone camera live", f"{camera} camera (stops by itself when nobody watches)",
                       urgency="critical")
    return st


def phone_camera_live_stream(camera: Literal["back", "front"] = "back", quality: str = "") -> list:
    """Watch the phone's back/front camera live ('look through my phone camera', 'see this on my phone').
    Returns the first frame; phone_camera_live_frame for more. quality: low/medium/high. Torch on when dark.
    phone_camera_live_stop when done."""
    from mcp.server.mcpserver import Image

    st = ensure_stream(camera, quality)
    quality = st.get("quality", "medium")
    jpeg, seq, at = _get_frame(st)
    _, max_fps, _, _ = QUALITIES[quality]
    info = {"camera": camera, "quality": quality, "fps": max_fps, "seq": seq, "age_s": round(time.time() - at, 2),
            "torch": _last_torch,
            "stream": f"http://127.0.0.1:{st['port']}/{st['token']}/live.mjpg",
            "content_type": f"multipart/x-mixed-replace;boundary={BOUNDARY}",
            "next": "phone_camera_live_frame(after=seq) for newer frames; phone_camera_live_stop when done.",
            "max_minutes": MAX_SECONDS // 60}
    from rose import output
    if not output.full_images():  # a model can't open the stream URL; the next step is in the instructions
        info = {k: info[k] for k in ("camera", "seq", "torch", "max_minutes")}
    return [json.dumps(info), Image(data=jpeg, format="jpeg")]


def phone_camera_live_frame(after: int = 0) -> list:
    """Newest frame of the running phone camera live view (start it with phone_camera_live_stream). after: the
    seq you have (waits ~1.5 s for a newer one, else "same")."""
    from mcp.server.mcpserver import Image

    st = _state()
    if not st or not _active():
        raise ToolError("The phone camera live view isn't running: call phone_camera_live_stream first.")
    jpeg, seq, at = _get_frame(st, after)
    meta = {"camera": st.get("camera"), "quality": st.get("quality"), "seq": seq,
            "age_s": round(time.time() - at, 2) if at else None, "torch": _last_torch}
    if not jpeg:
        return [json.dumps({**meta, "same": True})]
    return [json.dumps(meta), Image(data=jpeg, format="jpeg")]


def phone_camera_live_stop() -> str:
    """Stop the phone camera live view (camera off)."""
    if not _active():
        STATE.unlink(missing_ok=True)
        return "The phone camera live view wasn't running."
    _stop_unit()
    notify_desktop("ROSE phone camera stopped", "", urgency="low")
    return "Phone camera live view stopped."


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rose.tools.phone_cam")
    ap.add_argument("--camera", choices=["back", "front"], default="back")
    ap.add_argument("--quality", choices=list(QUALITIES), default="medium")
    ap.add_argument("--serial", default="")
    ap.add_argument("--token", required=True)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--torch", action="store_true", help="flashlight on when the picture stays dark")
    a = ap.parse_args(argv)
    return serve(a.camera, a.quality, a.serial, a.token, a.port, torch=a.torch)


if __name__ == "__main__":
    import signal

    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))  # systemctl stop sends SIGINT: run the cleanup
    sys.exit(main())
