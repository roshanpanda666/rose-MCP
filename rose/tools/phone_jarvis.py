"""Phone Jarvis: on-demand fast phone screen reading through droidrun's Portal app (com.mobilerun.portal).

Portal is an accessibility service, so it can read every screen (banking and password fields included). ROSE keeps
it switched OFF and turns it on only for phone Jarvis mode:

* jarvis_start(device="phone") adds Portal's service to the phone's enabled accessibility services over ADB (other
  services, e.g. KDE Connect, are kept), forces Portal's HTTP and WebSocket servers off and hides its overlay.
* While on, the phone screen tree (phone_ui_list, phone_click_text, phone_screenshot, WhatsApp read-backs) comes
  from Portal's ContentProvider over ADB: `content query --uri content://com.mobilerun.portal/a11y_tree_full`.
  Portal only answers the ADB shell (uid 2000), root and itself (its ContentProviderAccessPolicy). A screen whose
  tree has no text (games, canvas apps, images) is read with local OCR of a screen capture instead.
* jarvis_stop(device="phone") removes only Portal's service again. rose-watch also turns it off after
  IDLE_OFF_S with no phone reads, and at once in lost-phone mode.

Measured on the user's phone (BENCHMARKS.md section 5): Portal median 1241 ms / p90 1501 ms vs uiautomator dump
2435 ms / 4534 ms on the same five screens. Off = the old uiautomator path, unchanged. Approvals are unchanged:
reads still go through phone_ui_list & co. (gated reads), and phone Jarvis never counts as a laptop Jarvis session.
"""

from __future__ import annotations

import json
import time
from io import BytesIO
from pathlib import Path

from rose.common import ToolError
from rose.config import ROSE_HOME
from rose.tools import phone

PKG = "com.mobilerun.portal"
SERVICE = f"{PKG}/{PKG}.service.MobilerunAccessibilityService"
URI = f"content://{PKG}"
STATE = ROSE_HOME / "phone_jarvis.json"
IDLE_OFF_S = 30 * 60  # rose-watch turns phone Jarvis off after this long with no phone screen reads
START_WAIT_S = 6.0  # Portal's service needs a moment after it is enabled
OCR_MIN_LABELS = 1  # a tree with fewer labelled nodes than this is read with OCR instead


# ---------------- local state (no ADB: reads check this first) ----------------

def _state() -> dict:
    try:
        return json.loads(Path(STATE).read_text())
    except (OSError, ValueError):
        return {}


def _save(**kw) -> None:
    s = {**_state(), **kw}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(STATE)


def is_on() -> bool:
    """Phone Jarvis was switched on by ROSE (local flag; costs no ADB call)."""
    return bool(_state().get("on"))


# ---------------- Portal over ADB ----------------

def _services() -> list[str]:
    raw = phone._shell("settings", "get", "secure", "enabled_accessibility_services").strip()
    return [s for s in raw.split(":") if s and s != "null"]


def _set_services(services: list[str]) -> None:
    if services:
        phone._shell("settings", "put", "secure", "enabled_accessibility_services", ":".join(services))
    else:
        phone._shell("settings", "delete", "secure", "enabled_accessibility_services")


def _query(path: str, timeout: float = 15) -> dict:
    """One Portal ContentProvider query, parsed: {"status": "success"|"error", ...}."""
    raw = phone._shell("content", "query", "--uri", f"{URI}/{path}", timeout=timeout)
    i = raw.find("result=")
    if i < 0:
        return {"status": "error", "error": raw.strip()[:200] or "no answer from Portal"}
    try:
        return json.loads(raw[i + 7:])
    except ValueError:
        return {"status": "error", "error": "unreadable answer from Portal"}


def _insert(path: str, *binds: str) -> None:
    args = ["content", "insert", "--uri", f"{URI}/{path}"]
    for b in binds:
        args += ["--bind", b]
    phone._shell(*args)


def _installed() -> bool:
    return bool(phone._shell("pm", "path", PKG).strip())


def _lock_down_portal() -> None:
    """Network servers off (read only over ADB) and no on-screen overlay."""
    _insert("toggle_socket_server", "enabled:b:false")
    _insert("toggle_websocket_server", "enabled:b:false")
    _insert("overlay_visible", "visible:b:false")


# ---------------- start / stop / status ----------------

def start() -> dict:
    if not _installed():
        raise ToolError("droidrun Portal isn't installed on the phone (com.mobilerun.portal), so phone Jarvis "
                        "can't start. Install it from droidrun's GitHub releases first.")
    services = _services()
    if SERVICE not in services:
        _set_services(services + [SERVICE])
    phone._shell("settings", "put", "secure", "accessibility_enabled", "1")
    end = time.monotonic() + START_WAIT_S
    while _query("ping", timeout=5).get("status") != "success":
        if time.monotonic() > end:
            _set_services([s for s in _services() if s != SERVICE])
            raise ToolError("Portal's accessibility service didn't start on the phone, so phone Jarvis is off "
                            "again. Android may be blocking it: open Portal once on the phone, then try again.")
        time.sleep(0.4)
    _lock_down_portal()
    now = time.time()
    _save(on=True, since=now, last=now, reads=0)
    return {"phone_jarvis": "on", "reader": "Portal (over ADB only; its network servers are off)",
            "auto_off_minutes": IDLE_OFF_S // 60,
            "note": "phone_ui_list / phone_click_text / phone_screenshot now read the phone through Portal."}


def stop(reason: str = "stopped by request") -> str:
    _save(on=False, stopped=time.time(), reason=reason, pending_off=True)
    try:
        services = _services()
        if SERVICE in services:
            _set_services([s for s in services if s != SERVICE])
        if SERVICE in _services():
            raise ToolError("Asked the phone to switch Portal's accessibility service off, but it is still on. "
                            "Turn it off by hand: Settings > Accessibility > Mobilerun Portal.")
    except ToolError as e:
        if "still on" in str(e):
            raise
        return (f"Phone Jarvis is off in ROSE (ROSE won't read through Portal), but the phone couldn't be reached "
                f"to switch Portal's accessibility service off ({e}). It will be switched off when the phone is "
                "back (rose-watch retries every 10 s).")
    _save(pending_off=False)
    return "Phone Jarvis is off: Portal's accessibility service is switched off on the phone."


def status() -> dict:
    s = _state()
    out: dict = {"phone_jarvis": "on" if s.get("on") else "off"}
    if s.get("on"):
        out["on_for_minutes"] = round((time.time() - s.get("since", time.time())) / 60, 1)
        out["idle_minutes"] = round((time.time() - s.get("last", time.time())) / 60, 1)
        out["reads"] = s.get("reads", 0)
        out["auto_off_minutes"] = IDLE_OFF_S // 60
    elif s.get("reason"):
        out["last_stop"] = s["reason"]
    try:
        out["portal_service_enabled"] = SERVICE in _services()
    except ToolError:
        out["portal_service_enabled"] = "unknown (phone not reachable)"
    return out


def idle_tick() -> None:
    """rose-watch, every 10 s: switch phone Jarvis off when idle too long or in lost-phone mode. No ADB when off."""
    s = _state()
    if not s.get("on"):
        if s.get("pending_off"):  # an earlier stop couldn't reach the phone
            try:
                stop(s.get("reason") or "stopped by request")
            except ToolError:
                pass
        return
    try:
        from rose import fingerprint
        lost = fingerprint.lost_armed()
    except Exception:
        lost = False
    if lost:
        stop("lost-phone mode")
    elif time.time() - s.get("last", 0) > IDLE_OFF_S:
        stop(f"idle for {IDLE_OFF_S // 60} minutes")


# ---------------- reading ----------------

def _nodes_from_tree(root) -> list[dict]:
    """Portal's a11y_tree_full -> the node dicts phone_actions._ui() returns."""
    out: list[dict] = []

    def walk(n: dict) -> None:
        b = n.get("boundsInScreen") or {}
        x1, y1, x2, y2 = (int(b.get(k, 0)) for k in ("left", "top", "right", "bottom"))
        if x2 > x1 and y2 > y1 and n.get("isVisibleToUser", True):
            out.append({"text": str(n.get("text") or ""), "desc": str(n.get("contentDescription") or ""),
                        "id": str(n.get("resourceId") or ""),
                        "cls": str(n.get("className") or "").rsplit(".", 1)[-1],
                        "clickable": bool(n.get("isClickable")), "pkg": str(n.get("packageName") or ""),
                        "x": (x1 + x2) // 2, "y": (y1 + y2) // 2, "x1": x1, "x2": x2})
        for c in n.get("children") or ():
            if isinstance(c, dict):
                walk(c)

    for r in root if isinstance(root, list) else [root]:
        if isinstance(r, dict):
            walk(r)
    return out


def _ocr_nodes() -> list[dict]:
    """Screen text from local OCR of one screen capture (for screens with no text in the tree)."""
    from PIL import Image

    from rose import ocr
    img = Image.open(BytesIO(phone.screencap())).convert("RGB")
    tsv = ocr.tsv(img)
    if not tsv:
        return []
    out = []
    for row in tsv.splitlines()[2:]:
        f = row.split("\t")
        if len(f) < 12 or f[0] != "5" or not f[11].strip() or float(f[10]) < 45:
            continue
        x, y, w, h = (int(v) for v in f[6:10])
        out.append({"text": f[11].strip(), "desc": "", "id": "", "cls": "OCR", "clickable": False, "pkg": "",
                    "x": x + w // 2, "y": y + h // 2, "x1": x, "x2": x + w})
    return out


def read_nodes(nodes: list[dict] | None = None) -> list[dict] | None:
    """The phone screen's nodes while phone Jarvis is on; None = use uiautomator (off, or Portal didn't answer: the
    caller's old path still works). nodes: what the kept-open helper already read (rose/phone_fast.py, about 10x
    faster than a Portal query); a screen without text still gets its OCR here."""
    if not is_on():
        return None
    try:
        if nodes is None:
            res = _query("a11y_tree_full")
            if res.get("status") != "success":
                return None
            result = res.get("result")
            nodes = _nodes_from_tree(json.loads(result) if isinstance(result, str) else result)
    except (ToolError, ValueError, TypeError):
        return None
    if sum(1 for n in nodes if n["text"] or n["desc"]) < OCR_MIN_LABELS:
        try:
            nodes = nodes + _ocr_nodes()
        except Exception:
            pass
    s = _state()
    _save(last=time.time(), reads=int(s.get("reads", 0)) + 1)
    return nodes
