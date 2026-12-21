"""Vision mode: the phone camera as a live AR view, with the brain's labels pinned on real objects.

"open camera" / "vision mode on" -> vision_start: the phone camera live stream starts (phone_cam), the vision
helper starts (rose/vision_helper.py, transient user service rose-vision, under the sidecar's Python with
YOLO-World + OpenCV), `adb reverse` lets the phone reach it, and Chrome on the phone opens the full-screen live
view. The helper tracks and boxes objects every frame; the brain is asked only when the user asks something
(or, brain rose + market preset, when the scene changed and settled), so it stays light on tokens.

Brains ("brain Claude" / "brain Rose" -> vision_set(brain=...)):
  claude  the Claude client looks with vision_look (frame with numbered marks, or a crop grid) and draws with
          vision_annotate (by mark id, or boxes/points in 0-1000).
  rose    vision_look(question) is answered inside the helper by a vision model (Groq Qwen, Ollama fallback);
          the caller gets only the short spoken answer, no image. Works from any client, GPT-OSS included.

Presets: look (default, box everything), market (count, identify and price items from sold listings, total),
guide (step markers and arrows for how-to questions). find="watch, wallet": only look for those.

Security: vision_start is gated exactly like phone_camera_live_stream (approval + fresh fingerprint for remote
clients); vision_look returns camera pictures, so it runs only for the caller whose vision_start was approved
(fingerprint.STREAM_OF_FRAME), like phone_camera_live_frame; vision_stop is never gated. The helper and the page
listen on 127.0.0.1 only, under a random per-session token; the phone reaches them over ADB.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Literal

from rose.common import ToolError, notify_desktop, run
from rose.config import ROSE_HOME, load_config

UNIT = "rose-vision"
PORT = 8797
STATE = ROSE_HOME / "vision" / ".session.json"
SIDECAR = Path(os.environ.get("ROSE_VISION_HOME", Path.home() / ".local" / "share" / "rose-vision"))
HELPER = Path(__file__).resolve().parent.parent / "vision_helper.py"
BRAINS = ("claude", "rose")
PRESETS = ("look", "market", "guide")
START_TIMEOUT = 25
LOOK_SIDE = 768  # marked frames for Claude: enough to read the mark numbers, cheap in tokens


def _sidecar_python() -> str:
    """The sidecar's Python when it has the detector, else ROSE's own (labels still work, no auto boxes)."""
    py = SIDECAR / "venv" / "bin" / "python"
    return str(py) if py.exists() else sys.executable


def _active() -> bool:
    from rose.common import systemctl_user

    return systemctl_user("is-active", UNIT) == "active"


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(st, f)


def _req(path: str, body: dict | None = None, timeout: float = 10, raw: bool = False):
    st = _state()
    if not st or not _active():
        raise ToolError("Vision mode is off. Say 'vision mode on' (vision_start) first.")
    url = f"http://127.0.0.1:{st['port']}/{st['token']}/{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return (r.read(), dict(r.headers)) if raw else json.load(r)
    except urllib.error.HTTPError as e:
        raise ToolError(f"Vision mode: HTTP {e.code}.") from None
    except OSError:
        raise ToolError("Vision mode isn't answering (it may have just stopped).") from None


def _pick(value: str, allowed: tuple, what: str) -> str:
    v = (value or "").strip().lower()
    if v and v not in allowed:
        raise ToolError(f"{what} must be one of {', '.join(allowed)}.")
    return v


def _backend_env() -> str:
    from rose.whatsapp_autoreply import GROQ_ENV  # the phone app's .env holds the Groq key

    return str(Path(str(load_config().get("whatsapp_autoreply_groq_env") or GROQ_ENV)).expanduser())


def _open_on_phone(url: str) -> None:
    from rose.tools import phone, phone_control

    phone._adb("reverse", f"tcp:{PORT}", f"tcp:{PORT}")
    last = ""
    for comp in phone_control.DISPLAY_BROWSERS:
        try:
            phone_control._run("am", "start", "-n", comp, "-a", "android.intent.action.VIEW", "-d", url)
            return
        except ToolError as e:
            last = str(e)
    raise ToolError(f"Vision is running, but Chrome didn't open on the phone. {last}")


def vision_start(brain: str = "", preset: str = "", find: str = "", camera: Literal["back", "front"] = "back") -> str:
    """Vision mode / 'open camera': AR live view of the phone camera in Chrome on the phone; labels stick to objects. brain: claude (you vision_look + vision_annotate) or rose. preset: look|market|guide. find: things to look for. Off: vision_stop."""
    from rose.tools import phone_cam

    cfg = load_config()
    brain = _pick(brain, BRAINS, "brain") or str(cfg.get("vision_brain") or "rose")
    preset = _pick(preset, PRESETS, "preset") or "look"
    st = _state()
    if _active() and st:
        _req("api/config", {"brain": brain, "preset": preset, "find": find})
        _open_on_phone(st["url"])
        return f"Vision mode already on (brain {brain}, {preset}); live view reopened on the phone."
    source = str(cfg.get("vision_source") or "browser")
    token = secrets.token_urlsafe(18)
    url = f"http://127.0.0.1:{PORT}/{token}/"
    st = {"port": PORT, "token": token, "url": url, "started": time.time(), "camera": camera, "source": source}
    if source == "relay":  # fallback: scrcpy camera on the laptop, relayed back to the page
        cam = phone_cam.ensure_stream(camera, str(cfg.get("vision_quality") or "medium"))
        cam_args = ["--cam-port", str(cam["port"]), "--cam-token", cam["token"],
                    "--rotate", str(int(cfg.get("vision_rotate") or 0))]
    else:  # the page uses the phone's own camera: the scrcpy camera must let go of it
        if phone_cam._active():
            phone_cam.phone_camera_live_stop()
        cam_args = []
    _save(st)
    env = [f"--setenv={k}={os.environ[k]}" for k in ("PATH", "HOME") if os.environ.get(k)]
    run(["systemd-run", "--user", "--collect", f"--unit={UNIT}", "--property=KillSignal=SIGINT",
         "--property=RuntimeMaxSec=1830", "--nice=5", *env,
         _sidecar_python(), "-I", str(HELPER), "--token", token, "--port", str(PORT), *cam_args,
         "--brain", brain, "--preset", preset,
         "--find", find[:300], "--currency", str(cfg.get("vision_currency") or "INR"),
         "--model", str(cfg.get("vision_model") or ""), "--env-file", _backend_env(),
         "--models", str(SIDECAR / "models"), "--rose-python", sys.executable])
    deadline = time.monotonic() + START_TIMEOUT
    up = False
    while time.monotonic() < deadline:
        if not _active():
            STATE.unlink(missing_ok=True)
            raise ToolError("Vision mode didn't start. `journalctl --user -u rose-vision` has details.")
        try:
            state = _req("api/state", timeout=2)
            up = True
            if source != "relay" or state.get("status") == "live":
                break
        except ToolError:
            pass
        time.sleep(0.3)
    if not up:
        _stop_unit()
        raise ToolError("Vision mode started but didn't answer.")
    _open_on_phone(url)
    if source != "relay":  # wait for the page's first frame (Chrome asks for the camera once)
        live = False
        for _ in range(40):
            try:
                live = _req("api/state", timeout=2).get("status") == "live"
            except ToolError:
                pass
            if live:
                break
            time.sleep(0.25)
        if not live:
            notify_desktop("ROSE vision mode on", "tap Allow for the camera in Chrome on the phone", urgency="critical")
            return (f"Vision mode on (brain {brain}, {preset}), but the camera isn't streaming yet: the user may "
                    "need to tap Allow for the camera in Chrome on the phone (asked once).")
    notify_desktop("ROSE vision mode on", f"phone {camera} camera, brain {brain}", urgency="critical")
    tip = ("Ask what it sees with vision_look; draw with vision_annotate." if brain == "claude"
           else "vision_look(question) answers and draws on the view.")
    return f"Vision mode on: live view open on the phone (brain {brain}, {preset}). {tip}"


def _stop_unit() -> None:
    from rose.common import systemctl_user

    systemctl_user("stop", UNIT)
    STATE.unlink(missing_ok=True)


def vision_stop() -> str:
    """Vision mode off ('vision off', 'close camera'): stops the live view and the phone camera."""
    from rose.tools import phone, phone_cam

    was = _active()
    if was:
        _stop_unit()
    STATE.unlink(missing_ok=True)
    try:
        phone._adb("reverse", "--remove", f"tcp:{PORT}", timeout=5)
    except ToolError:
        pass
    phone_cam.phone_camera_live_stop()
    if was:
        notify_desktop("ROSE vision mode off", "", urgency="low")
    return "Vision mode off." if was else "Vision mode wasn't on."


def vision_set(brain: str = "", preset: str = "", find: str | None = None, clear: bool = False) -> dict:
    """Switch vision mode live ('brain Claude/Rose', 'market scan', 'find my keys'); no args = status. brain: claude|rose. preset: look|market|guide. find: things to look for ('' = all). clear: wipe labels."""
    body: dict = {"clear": clear}
    if brain:
        body["brain"] = _pick(brain, BRAINS, "brain")
    if preset:
        body["preset"] = _pick(preset, PRESETS, "preset")
    if find is not None:
        body["find"] = find[:300]
    st = _req("api/config", body)
    if brain:
        from rose.config import update_settings

        update_settings({"vision_brain": body["brain"]})  # the next "vision mode on" keeps it
    return {k: st.get(k) for k in ("brain", "preset", "find", "status", "detector", "total", "scene_changed")} | {
        "objects": len(st.get("objs") or [])}


def vision_look(question: str = "", view: Literal["marks", "crops", "none"] = "marks") -> list:
    """Vision mode: what the camera sees. Brain rose + question: Rose answers and draws; you get the answer. Else: tracked objects (id, box 0-1000) + frame with numbered marks (view=crops: close-ups; none: list), then vision_annotate."""
    from mcp.server.mcpserver import Image

    st = _req("api/state")
    if question and st.get("brain") == "rose":
        r = _req("api/ask", {"question": question}, timeout=60)
        out = {"say": r.get("say", ""), "drawn": r.get("placed", 0)}
        for k in ("total", "items", "error"):
            if r.get(k):
                out[k] = r[k]
        return [json.dumps(out, ensure_ascii=False)]
    head = {"seq": st.get("seq"), "brain": st.get("brain"), "preset": st.get("preset"),
            "scene_changed": st.get("scene_changed"), "objects": st.get("objs") or []}
    if st.get("total"):
        head["total"] = st["total"]
    if view == "none":
        return [json.dumps(head, ensure_ascii=False)]
    q = f"api/frame?side={LOOK_SIDE}" + ("&crops=1" if view == "crops" else "&marks=1")
    jpeg, headers = _req(q, raw=True, timeout=10)
    try:
        head["objects"] = json.loads(base64.urlsafe_b64decode(headers.get("X-Objects", "") or "W10="))
    except ValueError:
        pass
    head["next"] = "vision_annotate(items=[{id, label, kind}], arrows=[...], caption=what you say)"
    return [json.dumps(head, ensure_ascii=False), Image(data=jpeg, format="jpeg")]


def vision_annotate(items: list[dict], arrows: list[dict] | None = None, caption: str = "",
                    clear: bool = True, seq: int = 0) -> str:
    """Draw on the vision live view; labels follow objects. items: {id} or {box:[x0,y0,x1,y1]}/{point:[x,y]} 0-1000, + label, kind (box/highlight/pin/tag/step/point), note, step, color. arrows: {from,to,label}. caption: subtitle."""
    if not isinstance(items, list) or (arrows is not None and not isinstance(arrows, list)):
        raise ToolError("items and arrows must be lists of objects.")
    if len(items) > 40 or len(arrows or []) > 20:
        raise ToolError("At most 40 items and 20 arrows.")
    r = _req("api/annotate", {"items": items, "arrows": arrows or [], "caption": caption[:240] if caption else
                              None, "clear": clear, "seq": seq})
    missed = f", {r['missed']} not found (stale id? look again)" if r.get("missed") else ""
    return f"Drawn {r.get('placed', 0)} label(s){missed}."


def status() -> dict:
    """For the dashboard: running?, brain, preset, detector, what the brain last said."""
    cfg = load_config()
    out = {"running": False, "brain": str(cfg.get("vision_brain") or "rose"),
           "sidecar": (SIDECAR / "venv" / "bin" / "python").exists(),
           "model": str(cfg.get("vision_model") or "qwen/qwen3.8-27b")}
    if not _active() or not _state():
        return out
    try:
        st = _req("api/state", timeout=3)
    except ToolError:
        return out
    out.update(running=True, **{k: st.get(k) for k in ("brain", "preset", "find", "status", "detector", "total",
                                                         "busy", "caption", "scene_changed")},
               objects=len(st.get("objs") or []), labelled=sum(1 for o in st.get("objs") or [] if o.get("label")),
               used_model=st.get("model") or "")
    return out
