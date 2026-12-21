"""Fingerprint approvals: every remote ROSE tool call needs a passkey (WebAuthn, user verification) on the phone.

Opt-in with `approval_mode = "fingerprint"` (`rose fingerprint enable`, which needs a registered passkey).
The default "passphrase" mode is untouched.

How a remote call is decided (guard.guarded calls gate()):

1. Lost-phone mode armed (`rose fingerprint lost on`): every call parks and only the laptop fallback
   (passphrase + a physical key press on the laptop) approves it.
2. Phone locked (ADB keyguard / screen asleep) -> the call is refused at once.
3. Trusted clients (fingerprint_trusted_clients, default the Rose apps: "Phone app") follow rule 4 like everyone
   else by default: reads and changes both need a fingerprint, then the windows cover them
   (fingerprint_trusted_reads_need_window / fingerprint_trusted_changes_need_window, default on; off = that tier
   runs without a fingerprint while the phone isn't locked). "Fresh" calls (calls, messages, camera, mic, code-running,
   file-changing, confirm=true) still need a fingerprint from them too.
4. The approval window (2026-12-21): one fingerprint opens a window for that caller that covers EVERY tool,
   fresh and sensitive ones included (sending messages, email, voice notes, WhatsApp, deletes, payments).
   It lasts fingerprint_approval_window_minutes (1-120, default 30: a hard cap that nothing extends) and ends
   early after fingerprint_idle_minutes (1-60, default 10) with no ROSE tool call from that caller; every call
   resets the idle timer. The phone locking does NOT end it: a locked phone still refuses calls, but after
   unlocking the same window carries on. Lost-phone mode, lockdown and turning fingerprint mode off end it.
   While ADB can't see the phone ("unknown"), an open window still covers calls (2026-12-12 fix).
   With no window open, sensitive actions (rose/sensitive.py plus fingerprint_sensitive_tools) and fresh
   tools (calls, messages, camera, mic, confirm=true) ask for a fingerprint, and that approval opens the window.
   Jarvis mode (started by the user): routine, non-fresh tools run with no prompt while it is on
   (fingerprint_jarvis_routine_free, default on); sensitive and fresh calls ask unless a window is open.
5. Live frames (webcam_live_frame / screen_frame / phone_camera_live_frame) run while the matching stream start was approved for
   this caller, until the stream stops (a phone lock ends live-view tickets, not the approval window).
6. Anything else parks: the phone gets a push that opens the approval page; "Approve with fingerprint"
   asks the phone's passkey (userVerification=required) and ROSE checks the signature against the key
   registered with `rose fingerprint register`.

Every decision is logged; every executed call is pushed to the phone (batched, never live frames).
"""

from __future__ import annotations

import fnmatch
import hashlib
import html
import json
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

from rose import common, physkey, sensitive, webauthn
from rose import push as pushmod
from rose.common import ToolError, _log
from rose.config import ROSE_HOME, get_public_url, load_config

PASSKEY_PATH = ROSE_HOME / "auth" / "passkeys.json"
LOCK_STATE = ROSE_HOME / "phone_lock.json"
WINDOWS = ROSE_HOME / "fp_windows.json"
STREAMS = ROSE_HOME / "fp_streams.json"
LOST_FLAG = ROSE_HOME / "FP_LOST"

WEBAUTHN_PATH = "/rose/approve/webauthn"
FALLBACK_PATH = "/rose/approve/fallback"
REGISTER_PATH = "/rose/passkey/register"
DEVICE_REGISTER_PATH = "/rose/device/register"
DEVICE_APPROVE_PATH = "/rose/approve/device"
# Rose app security screen: one fingerprint opens a short management session (list/revoke keys, re-key, passphrase).
DEVICE_CHALLENGE_PATH = "/rose/device/challenge"
DEVICE_SESSION_PATH = "/rose/device/session"
DEVICE_KEYS_PATH = "/rose/device/keys"
DEVICE_REMOVE_PATH = "/rose/device/keys/remove"
DEVICE_REKEY_PATH = "/rose/device/rekey"
DEVICE_PASSPHRASE_PATH = "/rose/device/passphrase"
MANAGE_MSG = "ROSE-MANAGE-v1"
MANAGE_CHALLENGE_TTL = 120
MANAGE_SESSION_TTL = 300
APP_SCHEME = "rosevoice"  # the Rose Voice phone app (dev.rose.voice) opens rosevoice://approve and ://register
APP_PACKAGE = "dev.rose.voice"
DEVICE_MSG = "ROSE-APPROVE-v1"
TEST_TOOL = "fingerprint_test"

LOCK_MAX_AGE = 5.0  # seconds before the guard re-checks the phone itself
LOCK_PROBE_TIMEOUT = 3.0
LOCK_EVERY = 2.0  # rose-watch polling interval
REG_TTL = 600
FALLBACK_SECONDS = 60
STREAM_TICKET_MAX = 30 * 60  # a live view approved once can't outlive this (or a phone lock, or *_live_stop)
NOTIFY_COALESCE = 10.0

DEFAULT_FRESH = ["phone_call", "phone_message", "phone_voice_note", "phone_call_control", "webcam_capture", "webcam_live_stream",
                 "phone_photo", "phone_selfie", "phone_mic_record", "mic_live_start", "phone_camera_live_stream",
                 "vision_start"]
# Never gated: reading an approval's status, and switching a live feed OFF (only ever reduces access).
ALWAYS_ALLOWED = {"check_approval", "webcam_live_stop", "screen_live_stop", "mic_live_stop", "jarvis_stop",
                  "phone_camera_live_stop", "vision_stop"}
# Read tier: read-only tools (list, read, status, search) run without a fingerprint, as long as the phone isn't
# locked and lost-phone mode is off. These reads stay gated even so: they capture the screen, clipboard or camera,
# or send text to outside services (OPEN_WORLD_READS, ALWAYS_APPROVE and the fresh tools are added at call time).
GATED_READS = {"clipboard_read", "clipboard_history", "find_on_screen", "screen_elements", "screen_frame",
               "screen_ocr", "take_screenshot", "phone_screenshot", "phone_ui_list", "whatsapp_autoreply",
               "jarvis_look"}
STREAM_OF_FRAME = {"webcam_live_frame": "webcam_live_stream", "screen_frame": "screen_live_stream",
                   "phone_camera_live_frame": "phone_camera_live_stream", "vision_look": "vision_start"}
STREAM_OF_STOP = {"webcam_live_stop": "webcam_live_stream", "screen_live_stop": "screen_live_stream",
                  "phone_camera_live_stop": "phone_camera_live_stream", "vision_stop": "vision_start"}
LIVE_FRAMES = set(STREAM_OF_FRAME)

# Covered by a running Jarvis session (one start = one approval): reading its in-memory cache. Clicks, typing
# and everything else keep their own rules.
JARVIS_SESSION_READS = {"jarvis_look", "jarvis_status"}


def jarvis_routine_free() -> bool:
    """Jarvis mode on = routine tools run with no fingerprint prompt (fingerprint_jarvis_routine_free, default on).
    Sensitive and fresh calls still ask; a locked phone and lost-phone mode still block."""
    return bool(load_config(copy=False).get("fingerprint_jarvis_routine_free", True))


def _jarvis_session() -> bool:
    try:
        from rose import jarvis
        return jarvis.session_active()
    except Exception:
        return False


_file_lock = threading.RLock()
_probe_mutex = threading.Lock()
_claim_lock = threading.Lock()


# ---------------- small file helpers ----------------

def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _write(path: Path, data, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if private:
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2 if private else None)
    os.replace(tmp, path)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _event(decision: str, tool: str = "", who: str = "", **extra) -> None:
    _log({"event": "fingerprint", "decision": decision, "tool": tool, "caller": who, **extra})


# ---------------- config ----------------

def mode() -> str:
    return load_config().get("approval_mode", "passphrase")


def enabled() -> bool:
    return mode() == "fingerprint"


def _minutes(key: str, default: int, top: int) -> int:
    try:
        return min(top, max(1, int(load_config().get(key, default))))
    except (TypeError, ValueError):
        return default


def window_minutes() -> int:
    """How long a fingerprint covers read-only tools."""
    return _minutes("fingerprint_window_minutes", 2, 60)


def change_window_minutes() -> int:
    """How long a fingerprint covers tools that change something (never longer than the read window)."""
    return min(window_minutes(), _minutes("fingerprint_change_window_minutes", 3, 60))


def idle_minutes() -> int:
    """A window ends after this many minutes without a call from its caller."""
    return _minutes("fingerprint_idle_minutes", 10, 60)


APPROVAL_WINDOW_DEFAULT = 30


def approval_window_minutes() -> int:
    """The approval window: after one fingerprint, a session client (Claude, the Rose apps) runs routine tools
    without asking again for this many minutes (fingerprint_approval_window_minutes, 1-120, default 30). The phone
    locking ends it early; sensitive actions (rose.sensitive) are never covered."""
    try:
        v = int(load_config(copy=False).get("fingerprint_approval_window_minutes", APPROVAL_WINDOW_DEFAULT))
    except (TypeError, ValueError):
        return APPROVAL_WINDOW_DEFAULT
    return min(120, max(1, v))


def app_session_minutes() -> int:
    """How long one fingerprint in a trusted Rose app covers routine tools: the approval window (the idle
    timeout can end it sooner)."""
    return approval_window_minutes()


def trusted(who: str) -> bool:
    """The Rose apps: their calls never need a fingerprint (a locked phone or lost-phone mode still block)."""
    v = load_config().get("fingerprint_trusted_clients", ["Phone app"])
    return who in (v if isinstance(v, list) else [])


def _session_glob(who: str) -> bool:
    """who matches fingerprint_session_clients (globs, default "Claude*")."""
    if not who or who == "?":
        return False
    pats = load_config(copy=False).get("fingerprint_session_clients", ["Claude*"])
    return any(isinstance(p, str) and p and fnmatch.fnmatchcase(who, p) for p in (pats if isinstance(pats, list) else []))


def session_client(who: str) -> bool:
    """One fingerprint opens a session that covers every tool for this caller: the trusted Rose apps, plus the
    clients matching fingerprint_session_clients (globs, default "Claude*": Claude connectors get a new OAuth client
    id now and then, so a fixed label would stop matching). The session still needs that first fingerprint."""
    return _session_glob(who) or (bool(who) and trusted(who))


def session_minutes(who: str) -> int:
    """Session length, the same for Claude and the Rose apps: the approval window (default 30 minutes).
    The older fingerprint_session_minutes / fingerprint_app_session_minutes keys are no longer read."""
    return approval_window_minutes()


def session_idle_seconds(who: str) -> int:
    """Idle cutoff for every approval window: fingerprint_idle_minutes (default 10), for every caller.
    (fingerprint_session_idle_minutes is no longer read.)"""
    return 60 * idle_minutes()


def fresh_tools() -> set[str]:
    v = load_config().get("fingerprint_fresh_tools")
    return set(v) if isinstance(v, list) else set(DEFAULT_FRESH)


def applies_to(who: str, is_remote: bool) -> bool:
    """Fingerprint rules apply to this caller (remote, or local when fingerprint_gate_local, minus exemptions)."""
    cfg = load_config(copy=False)
    if who in (cfg.get("fingerprint_exempt_clients") or []):
        return False
    return is_remote or bool(cfg.get("fingerprint_gate_local", False))


def lost_armed() -> bool:
    return LOST_FLAG.exists()


def links_for(who: str, url: str) -> dict:
    """The approval links to hand a client. approval_url is always the public page: it opens from any device
    (phone, another computer, a claude.ai session elsewhere). Non-app clients (claude.ai...) also get laptop_url,
    ROSE's own 127.0.0.1 page: the public ngrok link opens ngrok's warning page first, which some laptop browsers
    show blank, but 127.0.0.1 only opens in a browser on the ROSE laptop itself."""
    out = {"approval_url": url}
    u = urlparse(url)
    if who not in (load_config().get("fingerprint_trusted_clients", ["Phone app"]) or []) \
            and u.hostname not in ("127.0.0.1", "localhost"):
        out["laptop_url"] = f"http://127.0.0.1:{load_config()['http_port']}{u.path}?{u.query}"
    return out


def public_base() -> str:
    return (get_public_url() or f"http://127.0.0.1:{load_config()['http_port']}").rstrip("/")


def rp() -> tuple[str, str]:
    """(RP ID, origin) from the public URL: RP ID = its hostname, origin = scheme://host[:port]."""
    u = urlparse(public_base())
    return (u.hostname or ""), f"{u.scheme}://{u.netloc}"


# ---------------- passkeys ----------------

def _passkeys() -> dict:
    s = _read(PASSKEY_PATH, {})
    s.setdefault("credentials", {})
    s.setdefault("reg_tokens", {})
    s.setdefault("device_keys", {})
    return s


def _save_passkeys(s: dict) -> None:
    _write(PASSKEY_PATH, s, private=True)


def _user_id(s: dict) -> str:
    if not s.get("user_id"):
        s["user_id"] = webauthn.b64u(secrets.token_bytes(16))
    return s["user_id"]


def list_passkeys() -> list[dict]:
    return [{"name": c["name"], "created": c.get("created"), "last_used": c.get("last_used"),
             "alg": c.get("alg"), "sign_count": c.get("sign_count", 0)} for c in _passkeys()["credentials"].values()]


def list_device_keys() -> list[dict]:
    return [{"name": k["name"], "created": k.get("created"), "last_used": k.get("last_used"), "alg": "app-es256",
             "sign_count": 0} for k in _passkeys()["device_keys"].values()]


def has_app_key() -> bool:
    return bool(_passkeys()["device_keys"])


def remove_passkey(name: str) -> int:
    """Remove passkeys and Rose-app fingerprint keys with this name."""
    with _file_lock:
        s = _passkeys()
        before = len(s["credentials"]) + len(s["device_keys"])
        s["credentials"] = {k: v for k, v in s["credentials"].items() if v.get("name") != name}
        s["device_keys"] = {k: v for k, v in s["device_keys"].items() if v.get("name") != name}
        _save_passkeys(s)
    _event("passkey_removed", who="local", name=name)
    return before - len(s["credentials"]) - len(s["device_keys"])


def app_link(kind: str, **params: str) -> str:
    """rosevoice://<kind>?... for the Rose Voice app (ntfy actions and plain links open it directly)."""
    return f"{APP_SCHEME}://{kind}?" + "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())


def app_intent(kind: str, **params: str) -> str:
    """The same link as a Chrome intent:// URL (a web page can only open an app this way)."""
    q = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items())
    return f"intent://{kind}?{q}#Intent;scheme={APP_SCHEME};package={APP_PACKAGE};end"


def new_registration(name: str = "phone") -> str:
    """One-time registration token (10 min, stored hashed); returns the URL to open on the phone."""
    tok = secrets.token_urlsafe(24)
    with _file_lock:
        s = _passkeys()
        now = time.time()
        s["reg_tokens"] = {k: v for k, v in s["reg_tokens"].items() if v["expires"] > now}
        s["reg_tokens"][_hash(tok)] = {"expires": now + REG_TTL, "name": name[:40] or "phone"}
        _save_passkeys(s)
    _event("registration_started", who="local", name=name)
    return f"{public_base()}{REGISTER_PATH}?t={tok}"


def _reg_entry(s: dict, tok: str) -> dict | None:
    e = s["reg_tokens"].get(_hash(tok or ""))
    return e if e and e["expires"] > time.time() else None


def registration_valid(tok: str) -> bool:
    return _reg_entry(_passkeys(), tok) is not None


# Failed attempts are counted per kind, so a flood of bad signatures (anyone can POST garbage to the public
# routes) can't lock out passphrase approvals and vice versa. Requests naming an unknown key, approval or
# registration never count: only real attempts against something that exists do.
PASSPHRASE, SIGNATURE = "passphrase", "signature"
_sig_failures: list[float] = []


def _bucket(kind: str) -> list[float]:
    from rose import guard
    return guard._approve_failures if kind == PASSPHRASE else _sig_failures  # passphrase: shared with /rose/approve


def _lockout_check(kind: str = PASSPHRASE) -> None:
    now = time.time()
    q = _bucket(kind)
    q[:] = [t for t in q if now - t < 900]
    if len(q) >= 5:
        raise PermissionError("Too many failed attempts. Try again in 15 minutes.")


def _fail(kind: str = PASSPHRASE) -> None:
    _bucket(kind).append(time.time())


def registration_options(tok: str, passphrase: str) -> dict:
    """Passphrase checked -> PublicKeyCredentialCreationOptions (JSON, base64url fields)."""
    from rose import auth
    _lockout_check()
    with _file_lock:
        s = _passkeys()
        e = _reg_entry(s, tok)
        if not e:
            raise LookupError("This registration link expired. Run `rose fingerprint register` again.")
        if not auth.check_passphrase(passphrase):
            _fail()
            _event("registration_wrong_passphrase", who="phone")
            raise PermissionError("Wrong passphrase.")
        e["challenge"] = webauthn.b64u(secrets.token_bytes(32))
        uid = _user_id(s)
        _save_passkeys(s)
    rp_id, _ = rp()
    return {
        "challenge": e["challenge"],
        "rp": {"id": rp_id, "name": "ROSE"},
        "user": {"id": uid, "name": "rose-owner", "displayName": "ROSE owner"},
        "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in (-7, -8, -257)],
        "authenticatorSelection": {"authenticatorAttachment": "platform", "userVerification": "required",
                                   "residentKey": "preferred"},
        "attestation": "none",
        "timeout": 120000,
        "excludeCredentials": [{"type": "public-key", "id": cid} for cid in s["credentials"]],
    }


def registration_finish(tok: str, data: dict) -> dict:
    """Verify the attestation and store the passkey; the token is used up on success."""
    _lockout_check(SIGNATURE)
    rp_id, origin = rp()
    with _file_lock:
        s = _passkeys()
        e = _reg_entry(s, tok)
        if not e or not e.get("challenge"):
            raise LookupError("This registration link expired or wasn't started. Run `rose fingerprint register` again.")
        challenge = e.pop("challenge")  # single use, also on failure
        _save_passkeys(s)
        try:
            res = webauthn.verify_registration(webauthn.b64u_dec(data.get("clientDataJSON", "")),
                                               webauthn.b64u_dec(data.get("attestationObject", "")),
                                               challenge, origin, rp_id)
        except webauthn.WebAuthnError as err:
            _fail(SIGNATURE)
            _event("registration_failed", who="phone", reason=str(err))
            raise PermissionError(f"Passkey check failed: {err}") from None
        cid = webauthn.b64u(res["cred_id"])
        if cid in s["credentials"]:
            raise PermissionError("This passkey is already registered.")
        name = e["name"]
        taken = {c["name"] for c in s["credentials"].values()}
        n = 2
        while name in taken:
            name, n = f"{e['name']}-{n}", n + 1
        s["credentials"][cid] = {"name": name, "cose": webauthn.b64u(res["cose_key"]), "alg": res["alg"],
                                 "sign_count": res["sign_count"], "created": int(time.time()), "last_used": None,
                                 "transports": [t for t in (data.get("transports") or []) if isinstance(t, str)][:6]}
        del s["reg_tokens"][_hash(tok)]
        _save_passkeys(s)
    _event("passkey_registered", who="phone", name=name, alg=res["alg"])
    _notify_push("🔑 ROSE passkey registered", f"New passkey '{name}' added to ROSE. If this wasn't you: "
                 "rose fingerprint remove " + name, "high", "key")
    return {"name": name, "alg": res["alg"]}


def _load_p256(spki_b64u: str):
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_der_public_key
    try:
        der = webauthn.b64u_dec(spki_b64u)
        if len(der) > 512:
            raise ValueError
        pub = load_der_public_key(der)
    except (ValueError, TypeError, webauthn.WebAuthnError):
        raise PermissionError("Bad public key.") from None
    if not isinstance(pub, ec.EllipticCurvePublicKey) or pub.curve.name != "secp256r1":
        raise PermissionError("The app key must be EC P-256.")
    return der, pub


def device_register(tok: str, passphrase: str, public_key: str, device: str = "") -> dict:
    """The Rose Voice app registers its fingerprint-locked Keystore key (registration link + passphrase)."""
    from rose import auth
    _lockout_check()
    der, _ = _load_p256(public_key)
    with _file_lock:
        s = _passkeys()
        e = _reg_entry(s, tok)
        if not e:
            raise LookupError("This registration link expired or was used. Run `rose fingerprint register-app` again.")
        if not auth.check_passphrase(passphrase):
            _fail()
            _event("registration_wrong_passphrase", who="rose-app")
            raise PermissionError("Wrong passphrase.")
        kid = webauthn.b64u(hashlib.sha256(der).digest())[:22]
        base_name = (e["name"] if e["name"] != "phone" else f"app-{device}" if device else "app")[:40]
        taken = {c["name"] for c in s["credentials"].values()} | {k["name"] for k in s["device_keys"].values()
                                                                    if k is not s["device_keys"].get(kid)}
        name, n = base_name, 2
        while name in taken:
            name, n = f"{base_name}-{n}", n + 1
        s["device_keys"][kid] = {"name": name, "spki": webauthn.b64u(der), "created": int(time.time()),
                                 "last_used": None, "device": device[:60]}
        del s["reg_tokens"][_hash(tok)]
        _save_passkeys(s)
    _event("app_key_registered", who="rose-app", name=name)
    _notify_push("🔑 ROSE app fingerprint registered", f"The Rose app key '{name}' can now approve ROSE actions. "
                 "If this wasn't you: rose fingerprint remove " + name, "high", "key")
    return {"name": name, "key_id": kid}


# ---------------- phone lock state ----------------

def _probe_lock() -> str:
    """'locked' / 'unlocked' / 'unknown' straight from the phone over ADB (short timeout)."""
    import re

    from rose.tools import phone
    try:
        out = str(phone._adb("shell", "dumpsys window | grep -E 'mDreamingLockscreen|isKeyguardShowing|"
                             "mShowingLockscreen|KeyguardShowing' ; dumpsys power | grep -m1 mWakefulness=",
                             timeout=LOCK_PROBE_TIMEOUT, _retry=False))
    except Exception:
        return "unknown"
    if "mWakefulness=Asleep" in out or "mWakefulness=Dozing" in out:
        return "locked"
    if re.search(r"(KeyguardShowing|ShowingLockscreen|DreamingLockscreen)\W*[=:]\s*true", out, re.I):
        return "locked"
    if "mWakefulness=Awake" in out:  # positively awake and no keyguard: only then "unlocked"
        return "unlocked"
    return "unknown"


def set_lock_state(state: str, source: str = "guard") -> str:
    """Record the phone's lock state. Since 2026-12-21 the phone locking does NOT end approval windows: a locked
    phone refuses calls (see _gate), and after unlocking the same window carries on until its 30-minute cap or
    the idle timeout. Leaving 'unlocked' still ends live-view tickets (camera/screen streams)."""
    with _file_lock:
        prev = _read(LOCK_STATE, {}).get("state")
        _write(LOCK_STATE, {"state": state, "ts": time.time(), "source": source})
    if prev == "unlocked" and state != "unlocked":
        n = end_tickets(f"phone {state}")
        _event("phone_" + state, who=source, tickets_ended=n)
    return state


def lock_state() -> str:
    """Current lock state; re-checked over ADB when the stored one is older than LOCK_MAX_AGE seconds."""
    st = _read(LOCK_STATE, {})
    if st.get("state") in ("locked", "unlocked", "unknown") and time.time() - float(st.get("ts", 0)) <= LOCK_MAX_AGE:
        return st["state"]
    if not _probe_mutex.acquire(timeout=LOCK_PROBE_TIMEOUT + 2):
        return "unknown"
    try:
        st = _read(LOCK_STATE, {})  # someone else may have just refreshed it
        if st.get("state") and time.time() - float(st.get("ts", 0)) <= LOCK_MAX_AGE:
            return st["state"]
        return set_lock_state(_probe_lock(), "guard")
    finally:
        _probe_mutex.release()


def lock_loop() -> None:
    """rose-watch thread: poll the phone every 2 s while fingerprint mode is on."""
    while True:
        try:
            if enabled() and load_config().get("watch_enabled", True):
                set_lock_state(_probe_lock(), "watch")
        except Exception as e:
            _log({"event": "watch_error", "watcher": "fp-lock", "error": f"{type(e).__name__}: {e}"})
        time.sleep(LOCK_EVERY)


# ---------------- windows and live-view tickets ----------------

def _live(v: dict, now: float, read_only: bool = True) -> bool:
    idle = float(v["idle_s"]) if "idle_s" in v else 60 * idle_minutes()  # idle_s 0 = no idle cutoff (Claude sessions)
    if float(v.get("until", 0)) <= now or (idle and now - float(v.get("last_used", 0)) > idle):
        return False
    return read_only or float(v.get("change_until", 0)) > now


def window_active(who: str, read_only: bool = True) -> bool:
    """The caller's window covers this kind of call (read-only, or one that changes something)."""
    w = _read(WINDOWS, {}).get(who)
    return bool(w) and _live(w, time.time(), read_only)


def use_window(who: str, read_only: bool = True, fresh: bool = False, session_only: bool = False) -> bool:
    """Check the caller's approval window and, when it is open, reset its idle timer. An open window covers
    every call (fresh and sensitive ones included); the arguments are kept for older callers."""
    with _file_lock:
        now = time.time()
        w = _read(WINDOWS, {})
        v = w.get(who)
        if not v or not _live(v, now):
            return False
        v["last_used"] = now
        _write(WINDOWS, w)
        return True


def touch_window(who: str) -> None:
    """Any ROSE tool call from this caller resets its window's idle timer (never the 30-minute cap)."""
    if not who:
        return
    try:
        with _file_lock:
            now = time.time()
            w = _read(WINDOWS, {})
            v = w.get(who)
            if v and _live(v, now):
                v["last_used"] = now
                _write(WINDOWS, w)
    except Exception:
        pass


def open_window(who: str, approval_id: str) -> None:
    """One fingerprint: a window covering every tool for approval_window_minutes (hard cap), ending early after
    fingerprint_idle_minutes without a call from this caller."""
    with _file_lock:
        now = time.time()
        w = {k: v for k, v in _read(WINDOWS, {}).items() if _live(v, now)}
        mins, idle_s = approval_window_minutes(), session_idle_seconds(who)
        until = now + 60 * mins
        w[who] = {"until": until, "change_until": until, "opened": now, "last_used": now,
                  "approval_id": approval_id, "session": True, "idle_s": idle_s}
        _write(WINDOWS, w)
    _event("session_opened", who=who, minutes=mins, idle_minutes=idle_s // 60)


def end_windows(reason: str = "", keep_sessions: bool = False) -> int:
    """End every fingerprint window and live-view ticket (lockdown, lost-phone mode, fingerprint mode off, the
    dashboard/CLI); returns how many were active. keep_sessions=True leaves approval windows open."""
    with _file_lock:
        now = time.time()
        live = {k: v for k, v in _read(WINDOWS, {}).items() if _live(v, now)}
        kept = {k: v for k, v in live.items() if keep_sessions and v.get("session")}
        n = len(live) - len(kept)
        n += sum(1 for c in _read(STREAMS, {}).values() for u in c.values() if float(u) > now)
        if kept:
            _write(WINDOWS, kept)
        else:
            WINDOWS.unlink(missing_ok=True)
        STREAMS.unlink(missing_ok=True)
    if n:
        _event("windows_ended", reason=reason, count=n)
    return n


def end_tickets(reason: str = "") -> int:
    """End every live-view ticket (camera/screen streams); approval windows stay."""
    with _file_lock:
        now = time.time()
        n = sum(1 for c in _read(STREAMS, {}).values() for u in c.values() if float(u) > now)
        STREAMS.unlink(missing_ok=True)
    if n:
        _event("tickets_ended", reason=reason, count=n)
    return n


def _ticket_valid(who: str, stream: str) -> bool:
    return float(_read(STREAMS, {}).get(who, {}).get(stream, 0)) > time.time()


def _set_ticket(who: str, stream: str) -> None:
    with _file_lock:
        s = _read(STREAMS, {})
        s.setdefault(who, {})[stream] = time.time() + STREAM_TICKET_MAX
        _write(STREAMS, s)


def _end_ticket(stream: str) -> None:
    with _file_lock:
        s = _read(STREAMS, {})
        for c in s.values():
            c.pop(stream, None)
        _write(STREAMS, s)


def status() -> dict:
    now = time.time()
    return {"mode": mode(), "passkeys": [p["name"] for p in list_passkeys() + list_device_keys()],
            "phone": _read(LOCK_STATE, {}).get("state", "unknown"), "lost_mode": lost_armed(),
            "approval_window_minutes": approval_window_minutes(), "jarvis_routine_free": jarvis_routine_free(),
            "sensitive_tools": sensitive.names(),
            "window_minutes": window_minutes(), "change_window_minutes": change_window_minutes(),
            "idle_minutes": idle_minutes(), "app_session_minutes": app_session_minutes(),
            "session_minutes": session_minutes(""),
            "session_idle_minutes": session_idle_seconds("") // 60,
            "session_clients": [c for c in (load_config().get("fingerprint_session_clients", ["Claude*"]) or [])
                                if isinstance(c, str)],
            "trusted": [c for c in (load_config().get("fingerprint_trusted_clients", ["Phone app"]) or [])
                        if isinstance(c, str)],
            "windows": {k: {"read_s": int(v["until"] - now), "left_s": int(v["until"] - now),
                            "change_s": max(0, int(float(v.get("change_until", 0)) - now)),
                            "idle_left_s": _idle_left(v, now), "session": bool(v.get("session"))}
                        for k, v in _read(WINDOWS, {}).items() if _live(v, now)}}


def _idle_left(v: dict, now: float) -> int | None:
    idle = float(v["idle_s"]) if "idle_s" in v else 60 * idle_minutes()
    return max(0, int(float(v.get("last_used", 0)) + idle - now)) if idle else None


def window_state() -> dict:
    """Approval-window summary for the dashboard: the longest-running open window, its 30-minute cap and the
    idle timer. The window closes at whichever comes first (ends_at / closes_in_s)."""
    now = time.time()
    live = [(k, v) for k, v in _read(WINDOWS, {}).items() if _live(v, now)]
    if not enabled():
        return {"enabled": False, "active": False}
    out = {"enabled": True, "active": bool(live), "phone": _read(LOCK_STATE, {}).get("state", "unknown"),
           "minutes": approval_window_minutes(), "idle_minutes": idle_minutes(),
           "jarvis_free": jarvis_routine_free() and _jarvis_session()}
    if live:
        k, v = max(live, key=lambda kv: float(kv[1]["until"]))
        left = max(0, int(float(v["until"]) - now))
        idle_left = _idle_left(v, now)
        closes = left if idle_left is None else min(left, idle_left)
        out.update(caller=k, until=float(v["until"]), left_s=left, idle_left_s=idle_left,
                   closes_in_s=closes, ends_at=now + closes, ends_by="idle" if closes < left else "cap",
                   session=bool(v.get("session")), count=len(live))
    return out


# ---------------- per-call notifications ----------------

_note_lock = threading.Lock()
_notes: list[tuple[str, str]] = []
_note_timer: threading.Timer | None = None


def _notify_push(title: str, message: str, priority: str = "low", tags: str = "") -> None:
    try:
        pushmod.push(title, message, priority=priority, tags=tags, desktop=False)
    except Exception:
        pass


_warn_sent: dict[str, float] = {}
WARN_PUSH_EVERY = 300  # at most one push per warning title per 5 minutes (failed checks are attacker-triggerable)


def _warn_push(title: str, message: str) -> None:
    now = time.time()
    if now - _warn_sent.get(title, 0) < WARN_PUSH_EVERY:
        return
    _warn_sent[title] = now
    _notify_push(title, message, "high", "warning")


def note_call(who: str, tool: str) -> None:
    """Queue a 'ROSE: <caller> ran <tool>' push; calls within NOTIFY_COALESCE seconds go out as one push."""
    global _note_timer
    if tool in LIVE_FRAMES or not load_config().get("notify_every_call", True):
        return
    with _note_lock:
        _notes.append((who, tool))
        if _note_timer is None:
            _note_timer = threading.Timer(NOTIFY_COALESCE, flush_notifications)
            _note_timer.daemon = True
            _note_timer.start()


def flush_notifications() -> None:
    global _note_timer
    with _note_lock:
        batch, _notes[:] = list(_notes), []
        if _note_timer is not None:
            _note_timer.cancel()
        _note_timer = None
    if not batch:
        return
    if len(batch) == 1:
        _notify_push(f"ROSE: {batch[0][0]} ran {batch[0][1]}", "Not you? Run `rose lockdown on` on the laptop.")
        return
    callers = sorted({w for w, _ in batch})
    tools = list(dict.fromkeys(t for _, t in batch))
    shown = ", ".join(tools[:8]) + (f" +{len(tools) - 8} more" if len(tools) > 8 else "")
    _notify_push(f"ROSE: {len(batch)} calls by {', '.join(callers)[:60]}", f"{shown}. Not you? `rose lockdown on`.")


# ---------------- the gate ----------------

def _new_approval(name: str, args: dict, who: str, fresh: bool, lost: bool = False, test: bool = False,
                  why_sensitive: str = "") -> dict:
    from rose import guard
    guard.APPROVAL_DIR.mkdir(parents=True, exist_ok=True)
    aid = secrets.token_urlsafe(18)
    summary = guard._describe(name, args)
    if why_sensitive:
        summary += f" [sensitive: it {why_sensitive}]"
    session = not (lost or test)
    mins = approval_window_minutes() if session else 0
    if session:
        summary += (f" (approving also lets {who} run EVERY ROSE tool, sending, deleting and payments included, "
                    f"for {mins} minutes without asking again; it closes sooner after {idle_minutes()} minutes "
                    "with no ROSE call)")
    rec = {"id": aid, "tool": name, "args": args, "caller": who, "created": time.time(), "status": "pending",
           "summary": summary, "grant_minutes": 0, "mode": "fingerprint", "fresh": bool(fresh),
           "window_minutes": mins, "session": session, "lost": bool(lost), "test": bool(test),
           "sensitive": bool(why_sensitive),
           "challenge": webauthn.b64u(secrets.token_bytes(32))}
    guard._save(rec)
    _event("approval_requested", name, who, lost=lost, fresh=fresh)
    url = f"{public_base()}{guard.APPROVE_PATH}?id={aid}"
    rec["push_queued"] = time.time()
    guard._save(rec)
    try:  # only the tool name and caller; the details stay behind the link
        app = not lost and has_app_key()  # tap -> the Rose app's fingerprint prompt; the page stays one button away
        pushmod.push("🔐 ROSE fingerprint needed" if not lost else "🔐 ROSE approval (lost-phone mode)",
                     f"{who} wants to run {name}. " + ("Tap and touch the sensor." if app else "Tap to review."),
                     url=app_link("approve", u=url) if app else url, priority="high", tags="lock", desktop=True,
                     actions=[{"action": "view", "label": "Approve 🔑", "url": app_link("approve", u=url), "clear": True},
                              {"action": "view", "label": "Open page", "url": url, "clear": True}] if app else None,
                     approve_url=url if app else "")
    except Exception:
        pass
    return {
        "status": "approval_required",
        "approval_id": aid,
        **links_for(who, url),
        "action": summary,
        "next": ("Nothing has happened yet. ROSE sent an approval request to the user's phone. Tell them what "
                 "it will do; they approve it with their fingerprint from the notification on their phone, or "
                 "at approval_url (give that link exactly; it opens from any device), within 10 minutes. If "
                 "laptop_url is present, also give it, labelled as the link for a browser on the ROSE laptop "
                 "itself. Then call check_approval(approval_id) for the result. Never ask the user for their "
                 "passphrase in chat."),
    }


def _pending_for(who: str, name: str, args: dict | None = None) -> dict | None:
    """An existing pending fingerprint approval for this caller+tool (so polled tools don't spam the phone).
    With args, only one for exactly the same arguments (approving it runs that call, not a different one)."""
    from rose import guard
    for p in sorted(guard.APPROVAL_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
        rec = guard.load_approval(p.stem)
        if rec and rec["status"] == "pending" and rec.get("mode") == "fingerprint" and rec["caller"] == who \
                and rec["tool"] == name and not rec.get("lost") and not rec.get("test") \
                and (args is None or (rec.get("args") == args and not rec.get("fresh"))) \
                and time.time() - float(rec.get("created", 0)) < guard.APPROVAL_TTL - 30:
            return rec
    return None


LOCKED_MSG = ("The user's phone is locked, so ROSE refuses every action right now. Tell the user to unlock their "
              "phone and ask again (or, if the phone is lost, use `rose fingerprint lost on` on the laptop).")

UNKNOWN_STATE_NOTE = ("ROSE can't read the phone's lock state right now (ADB isn't connected or isn't authorized: "
                      "check `adb devices` and accept the debugging prompt on the phone). An open approval "
                      "window still covers calls meanwhile.")


def free_read(name: str, read_only: bool, fresh: bool) -> bool:
    """A read-only call that needs no fingerprint (fingerprint_free_reads, default on). Anything that sends,
    writes, deletes or stops something is not read-only, so it still asks; so do captures and outside services."""
    cfg = load_config()
    if not read_only or fresh or not cfg.get("fingerprint_free_reads", True):
        return False
    from rose import guard
    gated = GATED_READS | guard.OPEN_WORLD_READS | guard.ALWAYS_APPROVE | LIVE_FRAMES | fresh_tools()
    return name not in gated and name not in set(cfg.get("fingerprint_gated_reads") or [])


def gate(name: str, bound: dict, who: str, fresh: bool = False, read_only: bool = False) -> dict | None:
    """Decide one gated call: None = run it now; a dict = parked (approval link); raises ToolError = denied.
    fresh=True (code-running, data-moving, confirm=true calls): never covered by an open window."""
    parked = _gate(name, bound, who, fresh, read_only)
    if parked is not None and parked.get("status") == "approval_required" and not lost_armed() \
            and lock_state() == "unknown":
        parked["phone_lock_state"] = "unknown"
        parked["note"] = UNKNOWN_STATE_NOTE
    return parked


def _gate(name: str, bound: dict, who: str, fresh: bool, read_only: bool) -> dict | None:
    if name in ALWAYS_ALLOWED:
        _event("allowed_always", name, who)
        return None
    if lost_armed():
        _event("lost_mode_park", name, who)
        return _new_approval(name, bound, who, fresh=True, lost=True)
    touch_window(who)  # any call from this caller resets its window's idle timer (never the cap)
    state = lock_state()
    fresh = fresh or name in fresh_tools()
    if state != "locked" and use_window(who):
        # The approval window: one fingerprint covers every tool, sensitive and fresh ones included, for
        # 30 minutes (cap) or until 10 idle minutes. A locked phone still refuses (below), without ending it.
        _event("allowed_window", name, who, phone=state)
        return None
    why = sensitive.reason(name, bound)
    if why:
        # Sending, deleting, money and the rest of rose.sensitive, with no window open: a fingerprint (which opens
        # the window). Jarvis mode, the read tier and trusted-app rules never cover them. A locked phone refuses.
        if state == "locked":
            _event("denied_phone_locked", name, who)
            raise ToolError(LOCKED_MSG)
        _event("sensitive_needs_fresh", name, who, why=why)
        return _new_approval(name, bound, who, fresh=True, why_sensitive=why)
    if session_client(who) and fresh:
        # No window open (checked above): calls, messages, camera, mic, code-running and confirm=true need it.
        _event("trusted_needs_fresh", name, who)
        return _new_approval(name, bound, who, fresh=True)
    # Trusted apps follow the same windows as everyone else by default: one fingerprint, then reads for
    # fingerprint_window_minutes and changes for fingerprint_change_window_minutes. Someone holding the unlocked
    # phone can then neither read nor drive the laptop through the app. Each tier can be switched back off.
    cfg = load_config()
    free = trusted(who) and (
        (read_only and not cfg.get("fingerprint_trusted_reads_need_window", True))
        or (not read_only and not cfg.get("fingerprint_trusted_changes_need_window", True)))
    if state == "locked" and free and load_config().get("fingerprint_trusted_when_locked", False):
        _event("allowed_trusted_locked", name, who)  # the Rose apps with the screen off (opt-in)
        return None
    if state == "locked":
        _event("denied_phone_locked", name, who)
        raise ToolError(LOCKED_MSG)
    if not fresh and jarvis_routine_free() and _jarvis_session():
        # Jarvis mode is on (only the user starts it): routine tools run with no prompt. Sensitive calls were
        # sent to a fresh fingerprint above, fresh ones (camera, mic, code-running, confirm=true) fall through
        # to the normal rules, and lost-phone mode and a locked phone were checked above.
        _event("allowed_jarvis_mode", name, who, phone=state)
        return None
    if name in JARVIS_SESSION_READS and not fresh and _jarvis_session():
        # The user started Jarvis themselves (hotkey, snap, dashboard, or an approved jarvis_start): that one
        # decision covers reading its cache until it stops. Lost-phone mode and a locked phone were checked above.
        _event("allowed_jarvis_session", name, who)
        return None
    if free_read(name, read_only, fresh):  # read tier (lost-phone mode and a locked phone were checked above)
        _event("allowed_read", name, who, phone=state)
        return None
    if free:  # the Rose apps: no fingerprint (lost-phone mode and a locked phone were checked above)
        _event("allowed_trusted", name, who)
        return None
    if name in STREAM_OF_FRAME:
        if state == "unlocked" and _ticket_valid(who, STREAM_OF_FRAME[name]):
            _event("allowed_stream", name, who)
            return None
        if name == "webcam_live_frame":
            raise ToolError("No approved webcam live view: call webcam_live_stream first (it needs the user's "
                            "fingerprint), then poll webcam_live_frame.")
        if name == "phone_camera_live_frame":
            raise ToolError("No approved phone camera live view: call phone_camera_live_stream first (it needs "
                            "the user's fingerprint), then poll phone_camera_live_frame.")
    if name in LIVE_FRAMES or not fresh:  # polled / retried calls: one pending approval at a time, one push
        existing = _pending_for(who, name, None if name in LIVE_FRAMES else bound)
        if existing:
            from rose import guard
            return {"status": "approval_required", "approval_id": existing["id"],
                    **links_for(who, f"{public_base()}{guard.APPROVE_PATH}?id={existing['id']}"),
                    "action": existing["summary"], "next": "Waiting for the user's fingerprint on the phone."}
    return _new_approval(name, bound, who, fresh=fresh)


def after_call(name: str, who: str, ok: bool = True) -> None:
    """Bookkeeping after a gated call ran: live-view tickets and the phone notification."""
    if ok and name in STREAM_OF_FRAME.values():
        _set_ticket(who, name)
    if name in STREAM_OF_STOP:
        _end_ticket(STREAM_OF_STOP[name])
    note_call(who, name)


# ---------------- approving ----------------

def _claim(aid: str) -> dict:
    """Atomically move a pending fingerprint approval to 'running' (so it runs exactly once)."""
    from rose import guard
    with _claim_lock:
        rec = guard.load_approval(aid)
        if not rec or rec["status"] != "pending":
            raise LookupError(f"This approval is {rec['status'] if rec else 'unknown'}.")
        if guard.lockdown():
            raise PermissionError("ROSE is in lockdown; turn it off first (rose lockdown off).")
        rec["status"] = "running"
        guard._save(rec)
        return rec


def _execute(rec: dict, how: str) -> dict:
    from rose import guard
    if rec.get("test"):
        rec["status"], rec["result"], rec["finished"] = "done", f"Fingerprint round trip OK ({how}).", time.time()
        guard._save(rec)
        _event("test_ok", TEST_TOOL, rec["caller"], how=how)
        return rec
    rec = guard._run_parked(rec)
    after_call(rec["tool"], rec["caller"], ok=rec["status"] == "done")
    return rec


def assertion_options(rec: dict) -> dict:
    rp_id, _ = rp()
    creds = _passkeys()["credentials"]
    return {"challenge": rec["challenge"], "rpId": rp_id, "userVerification": "required", "timeout": 60000,
            "allowCredentials": [{"type": "public-key", "id": cid, **({"transports": c["transports"]} if c.get("transports") else {})}
                                 for cid, c in creds.items()]}


def approve_webauthn(aid: str, data: dict) -> dict:
    """Verify a passkey assertion for a parked fingerprint approval, then run the call exactly once."""
    from rose import guard
    _lockout_check(SIGNATURE)
    _pending_fp(aid)
    cid = data.get("credentialId", "")
    if not isinstance(cid, str) or cid not in _passkeys()["credentials"]:
        # Unknown passkey: not an attempt at all (no strike, no push, the challenge stays valid for the owner).
        raise LookupError("Unknown passkey: register it with `rose fingerprint register` first.")
    rp_id, origin = rp()
    with _claim_lock:  # use up this challenge now, whatever happens (single use)
        rec = guard.load_approval(aid)
        if not rec or rec["status"] != "pending":
            raise LookupError(f"This approval is {rec['status'] if rec else 'unknown'}.")
        challenge = rec["challenge"]
        rec["challenge"] = webauthn.b64u(secrets.token_bytes(32))
        guard._save(rec)
    with _file_lock:
        s = _passkeys()
        cred = s["credentials"].get(cid)
        try:
            if not cred:
                raise webauthn.WebAuthnError("unknown passkey")
            count = webauthn.verify_assertion(
                webauthn.b64u_dec(data.get("clientDataJSON", "")), webauthn.b64u_dec(data.get("authenticatorData", "")),
                webauthn.b64u_dec(data.get("signature", "")), challenge, origin, rp_id,
                webauthn.b64u_dec(cred["cose"]), int(cred.get("sign_count", 0)))
        except webauthn.WebAuthnError as err:
            _fail(SIGNATURE)
            _event("fingerprint_failed", rec["tool"], rec["caller"], reason=str(err))
            _warn_push("⚠️ ROSE: fingerprint check failed", f"An approval for {rec['tool']} failed verification.")
            raise PermissionError(f"Fingerprint check failed: {err}") from None
        cred["sign_count"], cred["last_used"] = count, int(time.time())
        _save_passkeys(s)
    return _approved(aid, cred["name"], "fingerprint")


FAST_REPLY_S = 3.0  # the phone waits at most this long after the fingerprint; slower actions finish in the background


def _stamp(rec: dict, key: str) -> None:
    """Record when an approval reached a stage (first time only), for the approval_timing log."""
    if rec.get(key):
        return
    from rose import guard
    rec[key] = time.time()
    with _claim_lock:
        cur = guard.load_approval(rec["id"])
        if cur and cur.get("status") == rec.get("status") and not cur.get(key):
            cur[key] = rec[key]
            guard._save(cur)


def _approved(aid: str, key_name: str, how: str, wait: float | None = None) -> dict:
    """A fingerprint check passed: claim the approval, open the window, run the call once.
    The call runs in its own thread; the phone gets its answer once it finishes or after FAST_REPLY_S, whichever
    is first (2026-12-21: the phone said "Approving…" for the whole action, 13-85 s, and timed out at 60 s).
    A still-running call returns status 'running'; check_approval gives the result, and a failure is pushed."""
    rec = _claim(aid)
    rec["approved"] = time.time()
    _event("fingerprint_ok", rec["tool"], rec["caller"], passkey=key_name, how=how)
    _grant_window(rec)
    box: dict = {}
    done = threading.Event()

    def run():
        try:
            box["rec"] = _execute(rec, how)
        except Exception as e:  # _run_parked catches tool errors; this is bookkeeping going wrong
            box["error"] = e
            _log({"event": "approval_run_error", "tool": rec["tool"], "error": f"{type(e).__name__}: {e}"[:300]})
        finally:
            done.set()
        if box.get("late") and box.get("rec", {}).get("status") != "done":
            _notify_push(f"ROSE: {rec['tool']} failed after approval",
                         str(box.get("rec", {}).get("result") or box.get("error") or "")[:300], "high", "warning")

    threading.Thread(target=run, daemon=True, name=f"approved-{rec['tool']}").start()
    if done.wait(FAST_REPLY_S if wait is None else wait):
        if "error" in box:
            raise box["error"]
        return box["rec"]
    box["late"] = True
    if done.is_set() and "rec" in box:  # finished in the gap
        return box["rec"]
    return {**rec, "status": "running"}


def _approved_reply(rec: dict, tail: str = "") -> dict:
    """The phone's answer after a fingerprint. 'status' is the approval's ('done' = approved: the Rose app closes
    green; older app builds only know done/failed); 'action_status' says whether the action itself finished."""
    if rec["status"] == "running":
        return {"message": f"Approved. ROSE is doing it now; you'll get a push if it fails.{tail}",
                "status": "done", "action_status": "running"}
    if rec["status"] == "done":
        return {"message": f"Approved and done.{tail}", "status": "done", "action_status": "done"}
    return {"message": f"Approved, but the action failed: {str(rec.get('result', ''))[:300]}",
            "status": rec["status"], "action_status": rec["status"]}


def _grant_window(rec: dict) -> None:
    """Open the window the approval page promised ("approving also lets ... for N minutes") for the caller
    that asked. Called right after the approval is claimed and before the parked call runs, so the window
    is granted even when that call then fails. Lost-phone and test approvals promise none and open none."""
    if not rec.get("window_minutes") or rec.get("test") or rec.get("lost") or lost_armed():
        return
    open_window(rec["caller"], rec["id"])


def _pending_fp(aid: str) -> dict:
    from rose import guard
    rec = guard.load_approval(aid)
    if not rec or rec["status"] != "pending":
        raise LookupError(f"This approval is {rec['status'] if rec else 'unknown'}.")
    if rec.get("mode") != "fingerprint":
        raise PermissionError("This approval uses the passphrase, not a fingerprint.")
    if rec.get("lost") or lost_armed():
        raise PermissionError("Lost-phone mode is on: approve with the laptop fallback on the approval page.")
    return rec


def device_message(aid: str, challenge: str) -> bytes:
    """What the Rose app signs: bound to this approval, its current challenge and this ROSE's origin."""
    return f"{DEVICE_MSG}\n{aid}\n{challenge}\n{rp()[1]}".encode()


def device_options(aid: str) -> dict:
    """What the Rose app shows in its fingerprint prompt, plus the challenge to sign."""
    from rose import guard
    rec = _pending_fp(aid)
    _stamp(rec, "opened")
    return {"id": rec["id"], "tool": rec["tool"], "caller": rec["caller"], "summary": rec["summary"],
            "challenge": rec["challenge"], "origin": rp()[1], "fresh": bool(rec.get("fresh")),
            "window_minutes": int(rec.get("window_minutes") or 0),
            "expires_in": max(0, int(rec["created"] + guard.APPROVAL_TTL - time.time()))}


def approve_device(aid: str, data: dict) -> dict:
    """Verify the Rose app's fingerprint-unlocked Keystore signature, then run the call exactly once."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from rose import guard
    _lockout_check(SIGNATURE)
    _pending_fp(aid)
    kid0 = data.get("key_id", "")
    if not isinstance(kid0, str) or kid0 not in _passkeys()["device_keys"]:
        raise LookupError("Unknown app key (register the app again).")  # no strike, challenge kept
    with _claim_lock:  # the challenge is single use, whatever happens
        rec = guard.load_approval(aid)
        if not rec or rec["status"] != "pending":
            raise LookupError(f"This approval is {rec['status'] if rec else 'unknown'}.")
        challenge = rec["challenge"]
        rec["challenge"] = webauthn.b64u(secrets.token_bytes(32))
        guard._save(rec)
    with _file_lock:
        s = _passkeys()
        kid = data.get("key_id", "")
        key = s["device_keys"].get(kid) if isinstance(kid, str) else None
        try:
            if not key:
                raise webauthn.WebAuthnError("unknown app key (register the app again)")
            got = data.get("challenge", "")
            if not isinstance(got, str) or not secrets.compare_digest(got, challenge):
                raise webauthn.WebAuthnError("challenge mismatch (stale prompt; try again)")
            _, pub = _load_p256(key["spki"])
            try:
                pub.verify(webauthn.b64u_dec(data.get("signature", "")), device_message(aid, challenge),
                           ec.ECDSA(hashes.SHA256()))
            except InvalidSignature:
                raise webauthn.WebAuthnError("signature does not verify") from None
        except (webauthn.WebAuthnError, PermissionError) as err:
            _fail(SIGNATURE)
            _event("fingerprint_failed", rec["tool"], rec["caller"], reason=str(err), how="app")
            _warn_push("⚠️ ROSE: fingerprint check failed", f"An app approval for {rec['tool']} failed verification.")
            raise PermissionError(f"Fingerprint check failed: {err}") from None
        key["last_used"] = int(time.time())
        _save_passkeys(s)
    return _approved(aid, key["name"], "Rose app fingerprint")


# ---------------- Rose app security screen (management session) ----------------
#
# The app asks for a challenge for its key id, signs ROSE-MANAGE-v1\n<key_id>\n<challenge>\n<origin> with its
# fingerprint-locked Keystore key, and gets a session token valid MANAGE_SESSION_TTL seconds. The session can list
# and revoke keys; re-keying and changing the passphrase also need the current ROSE passphrase. Everything is
# logged and pushed to the phone. Challenges and sessions live in memory only (a restart ends them).

_manage_lock = threading.Lock()
_manage_challenges: dict[str, tuple[str, float]] = {}  # key_id -> (challenge, expires)
_manage_sessions: dict[str, dict] = {}  # sha256(token) -> {"kid", "until"}


def manage_message(kid: str, challenge: str) -> bytes:
    return f"{MANAGE_MSG}\n{kid}\n{challenge}\n{rp()[1]}".encode()


def manage_challenge(kid: str) -> dict:
    """A single-use challenge for a registered app key (unknown ids get nothing, so memory stays bounded)."""
    if not isinstance(kid, str) or kid not in _passkeys()["device_keys"]:
        raise LookupError("This app isn't registered with ROSE (register it again).")
    ch = webauthn.b64u(secrets.token_bytes(32))
    with _manage_lock:
        _manage_challenges[kid] = (ch, time.time() + MANAGE_CHALLENGE_TTL)
    return {"challenge": ch, "origin": rp()[1], "expires_in": MANAGE_CHALLENGE_TTL}


def manage_open(data: dict) -> dict:
    """Verify the fingerprint signature over the challenge; returns a short-lived session token."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    _lockout_check(SIGNATURE)
    kid = data.get("key_id", "")
    kid = kid if isinstance(kid, str) else ""
    if kid not in _passkeys()["device_keys"]:
        raise LookupError("Unknown app key (register the app again).")  # anyone can send this: no strike, no push
    with _manage_lock:
        ch, until = _manage_challenges.pop(kid, ("", 0.0))  # single use, whatever happens
    try:
        key = _passkeys()["device_keys"].get(kid)
        if not key:
            raise webauthn.WebAuthnError("unknown app key (register the app again)")
        got = data.get("challenge", "")
        if not ch or until < time.time() or not isinstance(got, str) or not secrets.compare_digest(got, ch):
            raise webauthn.WebAuthnError("challenge expired or mismatched (try again)")
        _, pub = _load_p256(key["spki"])
        try:
            pub.verify(webauthn.b64u_dec(data.get("signature", "")), manage_message(kid, ch),
                       ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            raise webauthn.WebAuthnError("signature does not verify") from None
    except (webauthn.WebAuthnError, PermissionError, ValueError) as err:
        _fail(SIGNATURE)
        _event("manage_failed", who="rose-app", reason=str(err))
        _warn_push("⚠️ ROSE: security screen check failed", "A Rose app fingerprint check failed.")
        raise PermissionError(f"Fingerprint check failed: {err}") from None
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with _manage_lock:
        for h in [h for h, v in _manage_sessions.items() if v["until"] < now]:
            del _manage_sessions[h]
        _manage_sessions[_hash(tok)] = {"kid": kid, "until": now + MANAGE_SESSION_TTL}
    _event("manage_opened", who="rose-app", name=key["name"])
    return {"session": tok, "name": key["name"], "expires_in": MANAGE_SESSION_TTL}


def _manage_session(tok: str) -> str:
    """The key id behind a live session token, or PermissionError."""
    with _manage_lock:
        s = _manage_sessions.get(_hash(tok or ""))
        if not s or s["until"] < time.time():
            raise PermissionError("Session expired. Unlock again with your fingerprint.")
        kid = s["kid"]
    if kid not in _passkeys()["device_keys"]:
        _end_manage_sessions(kid)
        raise PermissionError("This app's key was revoked.")
    return kid


def _end_manage_sessions(kid: str) -> None:
    with _manage_lock:
        for h in [h for h, v in _manage_sessions.items() if v["kid"] == kid]:
            del _manage_sessions[h]


def manage_keys(tok: str) -> dict:
    """Every key that can approve ROSE actions, plus the approval settings the app shows."""
    kid = _manage_session(tok)
    s = _passkeys()
    keys = [{"name": c["name"], "kind": "passkey", "created": c.get("created"), "last_used": c.get("last_used"),
             "this_device": False} for c in s["credentials"].values()]
    keys += [{"name": k["name"], "kind": "app", "device": k.get("device", ""), "created": k.get("created"),
              "last_used": k.get("last_used"), "this_device": i == kid} for i, k in s["device_keys"].items()]
    return {"keys": keys, "mode": mode(), "lost_mode": lost_armed(), "window_minutes": window_minutes(),
            "kinds": [{"kind": "app", "label": "Rose app fingerprint (Android Keystore, signs per use)"},
                      {"kind": "passkey", "label": "Passkey (WebAuthn, browser prompt)"}]}


def manage_remove(tok: str, name: str, passphrase: str = "") -> dict:
    """Revoke a key. The app's own key needs only the session; any other key also needs the ROSE passphrase
    (one unlocked phone must not be able to strip the owner's other keys)."""
    from rose import auth
    kid = _manage_session(tok)
    if not isinstance(name, str) or not name:
        raise LookupError("No key name given.")
    own = _passkeys()["device_keys"].get(kid, {}).get("name") == name
    if not own:
        _lockout_check()
        if not auth.check_passphrase(passphrase):
            _fail()
            _event("remove_wrong_passphrase", who="rose-app", name=name)
            raise PermissionError("Removing another key needs the ROSE passphrase.")
    n = remove_passkey(name)
    if not n:
        raise LookupError(f"No key named {name}.")
    if own:
        _end_manage_sessions(kid)
    _notify_push("🔑 ROSE key revoked", f"'{name}' can no longer approve ROSE actions (revoked from the Rose app).",
                 "high", "key")
    left = len(list_passkeys()) + len(list_device_keys())
    warn = "Fingerprint mode is on but no key is left: only the laptop fallback can approve." \
        if enabled() and not left else ""
    return {"removed": n, "self": own, "warning": warn}


def manage_rekey(tok: str, passphrase: str, public_key: str) -> dict:
    """Swap this app's key for a new one (keeps its name). Needs the session and the ROSE passphrase."""
    from rose import auth
    _lockout_check()
    kid = _manage_session(tok)
    der, _ = _load_p256(public_key)
    if not auth.check_passphrase(passphrase):
        _fail()
        _event("rekey_wrong_passphrase", who="rose-app")
        raise PermissionError("Wrong passphrase.")
    new_kid = webauthn.b64u(hashlib.sha256(der).digest())[:22]
    with _file_lock:
        s = _passkeys()
        old = s["device_keys"].pop(kid, None)
        if not old:
            raise PermissionError("This app's key was revoked.")
        s["device_keys"][new_kid] = {**old, "spki": webauthn.b64u(der), "created": int(time.time()), "last_used": None}
        _save_passkeys(s)
    _end_manage_sessions(kid)
    _event("app_key_rekeyed", who="rose-app", name=old["name"])
    _notify_push("🔑 ROSE app key changed", f"The Rose app key '{old['name']}' was replaced with a new one.", "high", "key")
    return {"name": old["name"], "key_id": new_kid}


def manage_passphrase(tok: str, current: str, new: str) -> dict:
    from rose import auth
    _lockout_check()
    _manage_session(tok)
    if not auth.check_passphrase(current):
        _fail()
        _event("passphrase_change_wrong", who="rose-app")
        raise PermissionError("Wrong current passphrase.")
    if new == current:
        raise ValueError("The new passphrase is the same as the old one.")
    auth.set_passphrase(new)
    _event("passphrase_changed", who="rose-app")
    _notify_push("🔐 ROSE passphrase changed", "Changed from the Rose app. If this wasn't you: rose auth set-passphrase "
                 "on the laptop.", "high", "key")
    return {"message": "Passphrase changed."}


# ---------------- laptop fallback (dead or lost phone) ----------------

_fallback_threads: dict[str, threading.Thread] = {}


def fallback_start(aid: str, passphrase: str, wait: bool = False) -> dict:
    """Passphrase checked -> ask for one physical key press on the laptop within 60 s; returns the record."""
    from rose import auth, guard
    _lockout_check()
    rec = guard.load_approval(aid)
    if not rec or rec["status"] != "pending" or rec.get("mode") != "fingerprint":
        raise LookupError(f"This approval is {rec['status'] if rec else 'unknown'}.")
    fb = rec.get("fallback") or {}
    if fb.get("until", 0) > time.time():
        return rec  # already waiting for the key
    if not auth.check_passphrase(passphrase):
        _fail()
        _event("fallback_wrong_passphrase", rec["tool"], rec["caller"])
        raise PermissionError("Wrong passphrase.")
    key = physkey.random_sequence()
    rec["fallback"] = {"key": key, "until": time.time() + FALLBACK_SECONDS}
    guard._save(rec)
    _event("fallback_started", rec["tool"], rec["caller"])
    common.notify_desktop("ROSE: press a key to approve",
                          f"Press {key} (in that order) on THIS laptop's keyboard within {FALLBACK_SECONDS} s to approve "
                          f"{rec['tool']} for {rec['caller']}. Didn't ask? Do nothing.", urgency="critical")
    _notify_push("⚠️ ROSE laptop fallback used", f"Passphrase entered to approve {rec['tool']} without the phone. "
                 "Not you? Run `rose lockdown on`.", "high", "warning")
    t = threading.Thread(target=_fallback_wait, args=(aid, key), daemon=True)
    _fallback_threads[aid] = t
    t.start()
    if wait:
        t.join()
    return guard.load_approval(aid) or rec


def _fallback_wait(aid: str, key: str) -> None:
    from rose import guard
    try:
        ok = physkey.wait_for_key(key, FALLBACK_SECONDS)
        err = ""
    except Exception as e:
        ok, err = False, f"{type(e).__name__}: {e}"
    rec = guard.load_approval(aid)
    if not ok:
        if rec and rec["status"] == "pending":
            rec.pop("fallback", None)
            rec["fallback_error"] = err or "No key press in time."
            guard._save(rec)
        _event("fallback_timeout", rec["tool"] if rec else "", rec["caller"] if rec else "", error=err)
        return
    try:
        rec = _claim(aid)
    except (LookupError, PermissionError) as e:
        _event("fallback_refused", error=str(e))
        return
    _event("fallback_ok", rec["tool"], rec["caller"])
    _notify_push("ROSE laptop fallback approved", f"{rec['caller']} ran {rec['tool']} (passphrase + key press).",
                 "high", "warning")
    _grant_window(rec)  # passphrase + key press on the laptop: the same window a fingerprint opens
    _execute(rec, "laptop fallback")


def local_physical_check(passphrase: str, prompt=print) -> bool:
    """CLI: passphrase + a physical key press (used to arm/disarm lost-phone mode)."""
    from rose import auth
    _lockout_check()
    if not auth.check_passphrase(passphrase):
        _fail()
        _event("lost_mode_wrong_passphrase", who="local")
        return False
    key = physkey.random_sequence()
    prompt(f"Press {key} on the laptop's built-in or USB keyboard within {FALLBACK_SECONDS} s...")
    try:
        return physkey.wait_for_key(key, FALLBACK_SECONDS)
    except RuntimeError as e:
        prompt(str(e))
        return False


def set_lost(on: bool) -> None:
    if on:
        LOST_FLAG.write_text(json.dumps({"since": time.time()}))
        end_windows("lost-phone mode on")
    else:
        LOST_FLAG.unlink(missing_ok=True)
    _event("lost_mode_on" if on else "lost_mode_off", who="local")
    _notify_push("ROSE lost-phone mode " + ("ON" if on else "off"),
                 "Every ROSE action now needs the passphrase + a key press on the laptop." if on
                 else "Fingerprint approvals on the phone work again.", "high", "warning")


# ---------------- pages ----------------

_CSP = ("default-src 'none'; script-src 'nonce-{n}'; style-src 'unsafe-inline'; connect-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'; img-src 'self' data:")

_JS_HELPERS = r"""
const b64u=b=>{const a=new Uint8Array(b);let s='';for(const c of a)s+=String.fromCharCode(c);return btoa(s).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'')};
const unb64u=s=>{s=s.replace(/-/g,'+').replace(/_/g,'/');s+='==='.slice((s.length+3)%4);return Uint8Array.from(atob(s),c=>c.charCodeAt(0))};
const say=(t,err)=>{const m=document.getElementById('msg');m.textContent=t;m.className=err?'err':'note'};
async function postJSON(url,body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),credentials:'same-origin'});let j={};try{j=await r.json()}catch(e){}return [r.ok,j]}
"""


def headers(nonce: str) -> dict:
    return {"X-Frame-Options": "DENY", "Content-Security-Policy": _CSP.format(n=nonce), "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


def _page(body: str, nonce: str, script: str = "", refresh: int = 0) -> str:
    from rose import auth
    extra = (".note{color:var(--muted);font-size:.9rem;margin:10px 0 0} details{margin-top:18px} "
             "summary{cursor:pointer;color:var(--muted);font-size:.9rem} .key{font:700 2rem/1 monospace;"
             "padding:8px 14px;border:2px solid var(--accent);border-radius:8px;display:inline-block;margin:6px 0}")
    page = auth._APPROVAL_PAGE.format(body=body).replace("</style>", extra + "</style>", 1)
    if refresh:
        page = page.replace("</title>", f"</title><meta http-equiv='refresh' content='{int(refresh)}'>", 1)
    if script:
        page = page.replace("</body>", f"<script nonce='{nonce}'>{_JS_HELPERS}{script}</script></body>", 1)
    return page


def _json_for_script(obj) -> str:
    return json.dumps(obj).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def is_local(request) -> bool:
    """Opened on the laptop itself (http://127.0.0.1:<port>), not through the public tunnel (which forwards)."""
    host = request.headers.get("host", "").split(":")[0]
    return host in ("127.0.0.1", "localhost") and not request.headers.get("x-forwarded-for") \
        and getattr(request.client, "host", "") in ("127.0.0.1", "::1")


def approval_page(rec: dict | None, message: str = "", local: bool = False) -> tuple[str, str]:
    """Fingerprint approval page; returns (html, CSP nonce). local: opened on the laptop (no passkey there, and
    no ngrok warning page): the passphrase + key press comes first."""
    from rose import guard
    nonce = secrets.token_urlsafe(16)
    if rec is None or rec.get("status") != "pending":
        return _page(f"<h1>ROSE</h1><p>{html.escape(message or 'Nothing to approve.')}</p>", nonce), nonce
    aid = html.escape(rec["id"])
    mins = max(0, int((rec["created"] + guard.APPROVAL_TTL - time.time()) // 60))
    fb = rec.get("fallback") or {}
    head = ("<h1>Approve this action?</h1>"
            f"<p><b>{html.escape(rec['caller'])}</b> asked ROSE to do this on your laptop. Only approve if "
            f"<b>you</b> asked for it just now. Expires in {mins} min.</p>"
            f"<pre>{html.escape(rec['summary'])}</pre>")
    if fb.get("until", 0) > time.time():
        left = int(fb["until"] - time.time())
        body = head + (f"<p>Now press this key on the <b>laptop's own keyboard</b> (within {left} s):</p>"
                       f"<div class='key'>{html.escape(fb['key'])}</div>"
                       "<p class='note'>This page refreshes by itself.</p>")
        return _page(body, nonce, refresh=2), nonce
    err = f"<p id='msg' class='err'>{html.escape(message)}</p>" if message else "<p id='msg' class='note'></p>"
    if rec.get("fallback_error"):
        err += f"<p class='err'>Laptop fallback: {html.escape(rec['fallback_error'])}</p>"
    deny = (f"<form method='post' action='{guard.APPROVE_PATH}'><input type='hidden' name='id' value='{aid}'>"
            "<div class='row'><button class='no' name='action' value='deny'>Deny</button></div></form>")
    fallback = (f"<form method='post' action='{FALLBACK_PATH}'><input type='hidden' name='id' value='{aid}'>"
                "<input type='password' name='passphrase' placeholder='ROSE passphrase' autocomplete='current-password' required>"
                "<div class='row'><button class='ok' name='action' value='fallback'>Continue on the laptop</button></div>"
                "<p class='note'>Then press the key ROSE shows here and on the laptop screen, on the laptop itself.</p></form>")
    lost = bool(rec.get("lost") or lost_armed())
    if local and not lost:
        body = head + "<p>On this laptop: enter your ROSE passphrase, then press the keys ROSE shows.</p>" \
            + fallback + err + deny
        return _page(body, nonce), nonce
    if lost:
        body = head + "<p>Lost-phone mode is on: approve with your passphrase plus a key press on the laptop.</p>" \
            + fallback + err + deny
        return _page(body, nonce), nonce
    app = ""
    if has_app_key():  # the Rose app's own prompt: one touch, no passkey picker
        app = ("<div class='row'><a class='ok' style='text-align:center;text-decoration:none;padding:12px' href='"
               + html.escape(app_intent("approve", u=f"{public_base()}{guard.APPROVE_PATH}?id={rec['id']}"))
               + "'>Approve in Rose app</a></div>")
    body = (head + app + "<div class='row'><button class='ok' id='fp'>Approve with fingerprint</button></div>" + err + deny
            + "<details><summary>Phone dead or lost?</summary>" + fallback + "</details>")
    _stamp(rec, "opened")
    script = ("const o=" + _json_for_script(assertion_options(rec)) + ",id=" + _json_for_script(rec["id"]) + ";"
              "document.getElementById('fp').onclick=async()=>{"
              "if(!window.PublicKeyCredential){say('This browser has no passkey support.',1);return}"
              "say('Waiting for your fingerprint…');let c;"
              "try{c=await navigator.credentials.get({publicKey:{challenge:unb64u(o.challenge),rpId:o.rpId,"
              "userVerification:'required',timeout:o.timeout,"
              "allowCredentials:o.allowCredentials.map(x=>({...x,id:unb64u(x.id)}))}})}"
              "catch(e){say('Cancelled or failed: '+e.name+'. Reload to try again.',1);return}"
              "const r=c.response;const [ok,j]=await postJSON('" + WEBAUTHN_PATH + "',{id:id,credentialId:b64u(c.rawId),"
              "clientDataJSON:b64u(r.clientDataJSON),authenticatorData:b64u(r.authenticatorData),signature:b64u(r.signature)});"
              "document.getElementById('fp').disabled=true;say(j.message||(ok?'Done.':'Failed.'),!ok);"
              "if(!ok&&j.retry){setTimeout(()=>location.reload(),2500)}};")
    return _page(body, nonce, script), nonce


def register_page(tok: str, message: str = "") -> tuple[str, str]:
    nonce = secrets.token_urlsafe(16)
    if not registration_valid(tok):
        return _page("<h1>ROSE passkey</h1><p>This registration link expired or was used. Run "
                     "<b>rose fingerprint register</b> on the laptop again.</p>", nonce), nonce
    body = ("<h1>Register this phone with ROSE</h1>"
            "<p>After this, ROSE actions are approved with this phone's fingerprint. Enter the ROSE passphrase, "
            "then confirm with your fingerprint.</p>"
            "<input type='password' id='pw' placeholder='ROSE passphrase' autocomplete='current-password' required autofocus>"
            "<div class='row'><button class='ok' id='go'>Register fingerprint</button></div>"
            f"<p id='msg' class='{'err' if message else 'note'}'>{html.escape(message)}</p>"
            "<p class='note'>Have the Rose app? <a href='"
            + html.escape(app_intent("register", base=public_base(), t=tok))
            + "'>Register it instead</a>: approvals then open its fingerprint prompt directly.</p>")
    script = ("const t=" + _json_for_script(tok) + ";"
              "document.getElementById('go').onclick=async()=>{"
              "if(!window.PublicKeyCredential){say('This browser has no passkey support.',1);return}"
              "say('Checking passphrase…');"
              "let [ok,o]=await postJSON('" + REGISTER_PATH + "/options',{t:t,passphrase:document.getElementById('pw').value});"
              "if(!ok){say(o.message||'Refused.',1);return}"
              "say('Now confirm with your fingerprint…');let c;"
              "try{c=await navigator.credentials.create({publicKey:{...o,challenge:unb64u(o.challenge),"
              "user:{...o.user,id:unb64u(o.user.id)},excludeCredentials:o.excludeCredentials.map(x=>({...x,id:unb64u(x.id)}))}})}"
              "catch(e){say('Cancelled or failed: '+e.name,1);return}"
              "const r=c.response;let [ok2,j]=await postJSON('" + REGISTER_PATH + "/finish',{t:t,"
              "clientDataJSON:b64u(r.clientDataJSON),attestationObject:b64u(r.attestationObject),"
              "transports:(r.getTransports?r.getTransports():[])});"
              "say(j.message||(ok2?'Registered.':'Failed.'),!ok2);if(ok2)document.getElementById('go').disabled=true};")
    return _page(body, nonce, script), nonce


# ---------------- HTTP routes ----------------

def add_routes(mcp) -> None:
    """WebAuthn approval, laptop fallback and passkey registration endpoints (only usable with valid ids/tokens)."""
    from starlette.concurrency import run_in_threadpool
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, JSONResponse

    def html_resp(pair: tuple[str, str], code: int = 200) -> HTMLResponse:
        return HTMLResponse(pair[0], code, headers=headers(pair[1]))

    def json_resp(obj: dict, code: int = 200) -> JSONResponse:
        return JSONResponse(obj, code, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    async def body_json(request: Request) -> dict:
        limit = 64 * 1024
        try:
            if int(request.headers.get("content-length") or 0) > limit:
                raise ValueError("too large")
        except (TypeError, ValueError):
            raise ValueError("too large") from None
        raw = bytearray()
        async for chunk in request.stream():  # stop reading at the cap instead of buffering any size
            raw += chunk
            if len(raw) > limit:
                raise ValueError("too large")
        raw = bytes(raw)
        d = json.loads(raw or b"{}")
        if not isinstance(d, dict):
            raise ValueError("not an object")
        return d

    @mcp.custom_route(WEBAUTHN_PATH, methods=["POST"], include_in_schema=False)
    async def webauthn_post(request: Request):
        try:
            data = await body_json(request)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        try:
            rec = await run_in_threadpool(approve_webauthn, str(data.get("id", "")), data)
        except LookupError as e:
            return json_resp({"message": str(e)}, 400)
        except PermissionError as e:
            return json_resp({"message": str(e), "retry": True}, 401)
        return json_resp(_approved_reply(rec, " You can go back to Claude."))

    @mcp.custom_route(FALLBACK_PATH, methods=["POST"], include_in_schema=False)
    async def fallback_post(request: Request):
        from rose import guard
        form = await request.form()
        aid = str(form.get("id", ""))
        try:
            rec = await run_in_threadpool(fallback_start, aid, str(form.get("passphrase", "")))
        except LookupError as e:
            return html_resp(approval_page(None, str(e)), 400)
        except PermissionError as e:
            return html_resp(approval_page(guard.load_approval(aid), str(e), local=is_local(request)), 401)
        return html_resp(approval_page(rec, local=is_local(request)) if rec["status"] == "pending" else
                         approval_page(None, f"This approval is {rec['status']}."))

    @mcp.custom_route(DEVICE_APPROVE_PATH, methods=["GET"], include_in_schema=False)
    async def device_get(request: Request):
        try:
            return json_resp(await run_in_threadpool(device_options, request.query_params.get("id", "")))
        except LookupError as e:
            return json_resp({"message": str(e)}, 404)
        except PermissionError as e:
            return json_resp({"message": str(e)}, 409)

    @mcp.custom_route(DEVICE_APPROVE_PATH, methods=["POST"], include_in_schema=False)
    async def device_post(request: Request):
        try:
            data = await body_json(request)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        try:
            rec = await run_in_threadpool(approve_device, str(data.get("id", "")), data)
        except LookupError as e:
            return json_resp({"message": str(e)}, 400)
        except PermissionError as e:
            return json_resp({"message": str(e), "retry": True}, 401)
        return json_resp(_approved_reply(rec))

    @mcp.custom_route(DEVICE_REGISTER_PATH, methods=["POST"], include_in_schema=False)
    async def device_register_post(request: Request):
        try:
            data = await body_json(request)
            res = await run_in_threadpool(device_register, str(data.get("t", "")), str(data.get("passphrase", "")),
                                          str(data.get("public_key", "")), str(data.get("device", ""))[:60])
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        except LookupError as e:
            return json_resp({"message": str(e)}, 400)
        except PermissionError as e:
            return json_resp({"message": str(e)}, 401)
        return json_resp({"message": f"Registered as '{res['name']}'.", **res})

    # ---- Rose app security screen (X-Rose-Session header carries the management session) ----

    def session_of(request: Request) -> str:
        return request.headers.get("x-rose-session", "")

    async def manage_call(fn, *args):
        try:
            return json_resp(await run_in_threadpool(fn, *args))
        except LookupError as e:
            return json_resp({"message": str(e)}, 404)
        except PermissionError as e:
            return json_resp({"message": str(e)}, 401)
        except ValueError as e:
            return json_resp({"message": str(e)}, 400)

    @mcp.custom_route(DEVICE_CHALLENGE_PATH, methods=["GET"], include_in_schema=False)
    async def manage_challenge_get(request: Request):
        return await manage_call(manage_challenge, request.query_params.get("key_id", ""))

    @mcp.custom_route(DEVICE_SESSION_PATH, methods=["POST"], include_in_schema=False)
    async def manage_session_post(request: Request):
        try:
            data = await body_json(request)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        return await manage_call(manage_open, data)

    @mcp.custom_route(DEVICE_KEYS_PATH, methods=["GET"], include_in_schema=False)
    async def manage_keys_get(request: Request):
        return await manage_call(manage_keys, session_of(request))

    @mcp.custom_route(DEVICE_REMOVE_PATH, methods=["POST"], include_in_schema=False)
    async def manage_remove_post(request: Request):
        try:
            data = await body_json(request)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        return await manage_call(manage_remove, session_of(request), str(data.get("name", ""))[:60],
                                 str(data.get("passphrase", "")))

    @mcp.custom_route(DEVICE_REKEY_PATH, methods=["POST"], include_in_schema=False)
    async def manage_rekey_post(request: Request):
        try:
            data = await body_json(request)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        return await manage_call(manage_rekey, session_of(request), str(data.get("passphrase", "")),
                                 str(data.get("public_key", "")))

    @mcp.custom_route(DEVICE_PASSPHRASE_PATH, methods=["POST"], include_in_schema=False)
    async def manage_passphrase_post(request: Request):
        try:
            data = await body_json(request)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        return await manage_call(manage_passphrase, session_of(request), str(data.get("current", "")),
                                 str(data.get("new", ""))[:256])

    @mcp.custom_route(REGISTER_PATH, methods=["GET"], include_in_schema=False)
    async def register_get(request: Request):
        tok = request.query_params.get("t", "")
        return html_resp(register_page(tok), 200 if registration_valid(tok) else 404)

    @mcp.custom_route(REGISTER_PATH + "/options", methods=["POST"], include_in_schema=False)
    async def register_options(request: Request):
        try:
            data = await body_json(request)
            opts = await run_in_threadpool(registration_options, str(data.get("t", "")), str(data.get("passphrase", "")))
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        except LookupError as e:
            return json_resp({"message": str(e)}, 400)
        except PermissionError as e:
            return json_resp({"message": str(e)}, 401)
        return json_resp(opts)

    @mcp.custom_route(REGISTER_PATH + "/finish", methods=["POST"], include_in_schema=False)
    async def register_finish(request: Request):
        try:
            data = await body_json(request)
            res = await run_in_threadpool(registration_finish, str(data.get("t", "")), data)
        except ValueError:
            return json_resp({"message": "Bad request."}, 400)
        except LookupError as e:
            return json_resp({"message": str(e)}, 400)
        except PermissionError as e:
            return json_resp({"message": str(e)}, 401)
        return json_resp({"message": f"Registered as '{res['name']}'. Test it on the laptop: rose fingerprint test"})


# ---------------- CLI ----------------

def cli(argv: list[str]) -> int:  # noqa: C901 (one branch per subcommand)
    import getpass
    import shutil
    import subprocess

    cmd, args = (argv[0] if argv else "status"), argv[1:]
    if cmd == "register":
        name = args[args.index("--name") + 1] if "--name" in args and args.index("--name") + 1 < len(args) else "phone"
        if not get_public_url():
            print("No public URL yet (start the tunnel: rose tunnel). WebAuthn needs the https URL.")
            return 1
        url = new_registration(name)
        print(f"Open this on your phone within 10 minutes (one use):\n\n  {url}\n")
        if shutil.which("qrencode"):
            subprocess.run(["qrencode", "-t", "ansiutf8", url])
        if "--push" in args:  # opt-in: the one-time token would otherwise travel through the ntfy server
            try:
                pushmod.push("🔑 Register ROSE passkey", "Tap to add this phone's fingerprint to ROSE.", url=url,
                             priority="high", tags="key", desktop=False)
                time.sleep(2)  # the push is sent from a background thread
            except Exception:
                pass
        print("Then test it: rose fingerprint test")
    elif cmd == "register-app":
        name = args[args.index("--name") + 1] if "--name" in args and args.index("--name") + 1 < len(args) else "phone"
        if not get_public_url():
            print("No public URL yet (start the tunnel: rose tunnel). The app needs the https URL.")
            return 1
        tok = new_registration(name).split("t=", 1)[1]
        link = app_link("register", base=public_base(), t=tok)
        print(f"On the phone with Rose Voice installed, scan the QR or open within 10 minutes (one use; add --push to "
              f"also send it as a phone push):\n\n  {link}\n")
        if shutil.which("qrencode"):
            subprocess.run(["qrencode", "-t", "ansiutf8", link])
        if "--push" in args:  # opt-in: the one-time token would otherwise travel through the ntfy server
            try:
                pushmod.push("🔑 Register Rose app fingerprint", "Tap to let the Rose app approve ROSE actions.",
                             url=link, priority="high", tags="key", desktop=False)
                time.sleep(2)
            except Exception:
                pass
        print("Then test it: rose fingerprint test")
    elif cmd == "list":
        keys = list_passkeys() + list_device_keys()
        if not keys:
            print("No passkeys. Register one: rose fingerprint register --name phone")
        for k in keys:
            used = time.strftime("%Y-%m-%d %H:%M", time.localtime(k["last_used"])) if k["last_used"] else "never"
            print(f"{k['name']:20} alg {k['alg']:>5}  created {time.strftime('%Y-%m-%d %H:%M', time.localtime(k['created']))}"
                  f"  last used {used}")
    elif cmd == "remove":
        if len(args) != 1:
            print("Usage: rose fingerprint remove <name>")
            return 1
        n = remove_passkey(args[0])
        print(f"Removed {n} passkey(s)." if n else f"No passkey named {args[0]}.")
        if n and enabled() and not list_passkeys() and not has_app_key():
            print("WARNING: fingerprint mode is on but no passkey is left: only the laptop fallback can approve.")
    elif cmd == "status":
        st = status()
        print(f"Approval mode: {st['mode']}")
        print(f"Passkeys: {', '.join(st['passkeys']) or 'none'}")
        print(f"Phone (last seen): {st['phone']}    Lost-phone mode: {'ON' if st['lost_mode'] else 'off'}")
        print(f"Approval window after a fingerprint: EVERY tool (sensitive included) for "
              f"{st['approval_window_minutes']} min max, closes after {st['idle_minutes']} min with no ROSE call; "
              "survives the phone locking (a locked phone still refuses calls)")
        print(f"Sensitive (asks when no window is open): {', '.join(st['sensitive_tools'])} + payment apps/links/buttons")
        print(f"Jarvis mode skips prompts for routine tools: {'yes' if st['jarvis_routine_free'] else 'no'}")
        print(f"Trusted Rose apps: {', '.join(st['trusted']) or 'none'}")
        for who, left in st["windows"].items():
            if left.get("session"):
                print(f"  open session: {who} ({left['read_s'] // 60} min {left['read_s'] % 60} s left)")
            else:
                print(f"  open window: {who} (reads {left['read_s']} s, changes {left['change_s']} s left)")
    elif cmd == "test":
        if not list_passkeys() and not has_app_key():
            print("Register a passkey first: rose fingerprint register")
            return 1
        res = _new_approval(TEST_TOOL, {}, "rose fingerprint test", fresh=True, test=True)
        print(f"Sent to your phone. Or open:\n\n  {res['approval_url']}\n\nWaiting up to 3 minutes...")
        from rose import guard
        end = time.time() + 180
        while time.time() < end:
            rec = guard.load_approval(res["approval_id"])
            if rec and rec["status"] != "pending":
                print(f"Result: {rec['status']} {rec.get('result', '')}")
                return 0 if rec["status"] == "done" else 1
            time.sleep(2)
        print("No answer in 3 minutes.")
        return 1
    elif cmd == "enable":
        if not list_passkeys() and not has_app_key():
            print("Refusing: no passkey registered. Run: rose fingerprint register, then rose fingerprint test.")
            return 1
        from rose.config import update_settings
        update_settings({"approval_mode": "fingerprint"})
        print("Fingerprint approvals ON for remote clients. Phone lock state now: " + lock_state())
        print("rose-watch polls the phone every 2 s (restart it if it was already running). Undo: rose fingerprint disable")
    elif cmd == "disable":
        from rose.config import update_settings
        update_settings({"approval_mode": "passphrase"})
        end_windows("fingerprint disabled")
        print("Back to passphrase approvals.")
    elif cmd == "end":
        n = end_windows("ended from the CLI")
        print(f"Ended {n} open window(s)/session(s). The next remote action asks for the fingerprint again.")
    elif cmd == "lost":
        if not args or args[0] not in ("on", "off"):
            print(f"Lost-phone mode is {'ON' if lost_armed() else 'off'}. Usage: rose fingerprint lost on|off")
            return 0
        if not local_physical_check(getpass.getpass("ROSE passphrase: ")):
            print("Not confirmed (wrong passphrase or no key press). Nothing changed.")
            return 1
        set_lost(args[0] == "on")
        print("Lost-phone mode " + ("ON: every remote action needs passphrase + a laptop key press."
                                    if args[0] == "on" else "off."))
    else:
        print("Usage: rose fingerprint register [--name N] | register-app [--name N] | test | enable | disable | status | list | "
              "remove <name> | end | lost on|off")
        return 1
    return 0
