"""Fingerprint (WebAuthn passkey) approvals: real ES256 keys, real authData / clientData / CBOR."""

from __future__ import annotations

import hashlib
import json
import struct
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from rose import fingerprint as fp
from rose import guard, physkey, webauthn
from rose.common import ToolError

BASE = "https://rose.example.test"
RP_ID = "rose.example.test"
ORIGIN = BASE
UP, UV, AT = 0x01, 0x04, 0x40


# ---------------- a tiny CBOR encoder + fake authenticator ----------------

def cbor(v) -> bytes:
    def head(mt, n):
        if n < 24:
            return bytes([mt << 5 | n])
        for ai, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([mt << 5 | ai]) + n.to_bytes(size, "big")
        raise ValueError
    if isinstance(v, bool):
        return b"\xf5" if v else b"\xf4"
    if v is None:
        return b"\xf6"
    if isinstance(v, int):
        return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return head(3, len(b)) + b
    if isinstance(v, list):
        return head(4, len(v)) + b"".join(cbor(x) for x in v)
    if isinstance(v, dict):
        return head(5, len(v)) + b"".join(cbor(k) + cbor(x) for k, x in v.items())
    raise TypeError(v)


class Authenticator:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        nums = self.key.public_key().public_numbers()
        self.cose = cbor({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        self.cred_id = b"cred-" + __import__("os").urandom(16)
        self.count = 0

    def create(self, challenge, origin=ORIGIN, rp_id=RP_ID, flags=UP | UV | AT, typ="webauthn.create"):
        cd = json.dumps({"type": typ, "challenge": challenge, "origin": origin}).encode()
        ad = (hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", 0) + bytes(16)
              + struct.pack(">H", len(self.cred_id)) + self.cred_id + self.cose)
        att = cbor({"fmt": "none", "attStmt": {}, "authData": ad})
        return {"clientDataJSON": webauthn.b64u(cd), "attestationObject": webauthn.b64u(att)}

    def get(self, aid, challenge, count=None, origin=ORIGIN, flags=UP | UV, bad_sig=False):
        self.count = self.count + 1 if count is None else count
        cd = json.dumps({"type": "webauthn.get", "challenge": challenge, "origin": origin}).encode()
        ad = hashlib.sha256(RP_ID.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        if bad_sig:
            sig = self.key.sign(b"something else", ec.ECDSA(hashes.SHA256()))
        return {"id": aid, "credentialId": webauthn.b64u(self.cred_id), "clientDataJSON": webauthn.b64u(cd),
                "authenticatorData": webauthn.b64u(ad), "signature": webauthn.b64u(sig)}


# ---------------- fixtures ----------------

@pytest.fixture
def phone(monkeypatch):
    """Control the phone lock state: phone('unlocked'|'locked'|'unknown')."""
    state = {"s": "unlocked"}
    monkeypatch.setattr(fp, "_probe_lock", lambda: state["s"])

    def set_state(s):
        state["s"] = s
        fp.set_lock_state(s, "test")
    set_state("unlocked")
    return set_state


@pytest.fixture
def base(monkeypatch, auth_state, phone):
    monkeypatch.setattr(fp, "public_base", lambda: BASE)
    monkeypatch.setattr(fp, "NOTIFY_COALESCE", 1000.0)
    for p in (fp.PASSKEY_PATH, fp.WINDOWS, fp.STREAMS, fp.LOST_FLAG):
        p.unlink(missing_ok=True)
    guard._approve_failures.clear()
    fp._sig_failures.clear()
    guard._rate.clear()
    guard.end_grant("test")
    yield auth_state[0]
    fp.flush_notifications()
    for p in (fp.PASSKEY_PATH, fp.WINDOWS, fp.STREAMS, fp.LOST_FLAG, fp.LOCK_STATE):
        p.unlink(missing_ok=True)
    guard._approve_failures.clear()
    fp._sig_failures.clear()
    guard.set_lockdown(False)


def _register(passphrase, authn=None, **create_kw):
    authn = authn or Authenticator()
    url = fp.new_registration("phone")
    tok = url.split("t=", 1)[1]
    opts = fp.registration_options(tok, passphrase)
    res = fp.registration_finish(tok, authn.create(opts["challenge"], **create_kw))
    return authn, res


@pytest.fixture
def fpmode(base, settings, monkeypatch):
    """Fingerprint mode on, one registered passkey, remote caller 'Claude (test)'."""
    authn, _ = _register(base)
    # read tier off: these tests drive the window mechanics with read tools (the read tier has its own tests)
    # session clients off: these tests drive plain windows with a "Claude (test)" caller (sessions have their own tests)
    settings(approval_mode="fingerprint", fingerprint_window_minutes=5, fingerprint_free_reads=False,
             fingerprint_session_clients=[])
    who = {"c": "Claude (test)"}
    monkeypatch.setattr(guard, "caller", lambda: who["c"])
    return {"authn": authn, "passphrase": base, "who": who}


def _counter():
    calls = []

    def tool(path: str = "x") -> str:
        calls.append(path)
        return f"read {path}"
    return calls, tool


def _approve(authn, aid, **kw):
    rec = guard.load_approval(aid)
    return fp.approve_webauthn(aid, authn.get(aid, rec["challenge"], **kw))


# ---------------- registration ----------------

def test_registration_ok(base):
    _, res = _register(base)
    keys = fp.list_passkeys()
    assert res["name"] == "phone" and len(keys) == 1 and keys[0]["alg"] == -7
    assert oct(fp.PASSKEY_PATH.stat().st_mode & 0o777) == "0o600"


@pytest.mark.parametrize("kw, why", [
    ({"origin": "https://evil.example"}, "origin"),
    ({"rp_id": "evil.example"}, "rpIdHash"),
    ({"flags": UP | AT}, "verification"),
    ({"typ": "webauthn.get"}, "type"),
])
def test_registration_rejects_bad_ceremony(base, kw, why):
    with pytest.raises(PermissionError, match=why):
        _register(base, **kw)
    assert fp.list_passkeys() == []


def test_registration_rejects_wrong_challenge_and_passphrase(base):
    tok = fp.new_registration("phone").split("t=", 1)[1]
    with pytest.raises(PermissionError, match="Wrong passphrase"):
        fp.registration_options(tok, "nope")
    fp.registration_options(tok, base)
    with pytest.raises(PermissionError, match="challenge"):
        fp.registration_finish(tok, Authenticator().create("not-the-challenge"))
    with pytest.raises(LookupError):  # the challenge was used up by the failed attempt
        fp.registration_finish(tok, Authenticator().create("x"))


def test_enable_refuses_without_passkey(base, settings):
    assert fp.cli(["enable"]) == 1
    assert fp.mode() == "passphrase"


# ---------------- assertions ----------------

def test_assertion_runs_parked_call_once(fpmode):
    calls, fn = _counter()
    tool = guard.guarded("read_file", fn, read_only=True)
    res = tool("a.txt")
    assert res["status"] == "approval_required" and calls == []
    rec = _approve(fpmode["authn"], res["approval_id"])
    assert rec["status"] == "done" and calls == ["a.txt"]
    with pytest.raises(LookupError):
        _approve(fpmode["authn"], res["approval_id"])
    assert calls == ["a.txt"] and guard.check_approval(res["approval_id"])["status"] == "done"


def test_replayed_or_foreign_challenge_rejected(fpmode):
    a = fpmode["authn"]
    tool = guard.guarded("phone_call", lambda number="1": "called", read_only=False)
    r1, r2 = tool(), tool()
    old = guard.load_approval(r1["approval_id"])["challenge"]
    with pytest.raises(PermissionError, match="signature"):
        fp.approve_webauthn(r1["approval_id"], a.get(r1["approval_id"], old, bad_sig=True))
    with pytest.raises(PermissionError, match="challenge"):  # the failed attempt used the challenge up
        fp.approve_webauthn(r1["approval_id"], a.get(r1["approval_id"], old))
    assertion = a.get(r1["approval_id"], guard.load_approval(r1["approval_id"])["challenge"])
    assertion2 = dict(assertion, id=r2["approval_id"])
    with pytest.raises(PermissionError, match="challenge"):  # r1's signature can't approve r2
        fp.approve_webauthn(r2["approval_id"], assertion2)
    assert fp.approve_webauthn(r1["approval_id"], assertion)["status"] == "done"


def test_sign_count_regression_rejected(fpmode):
    a = fpmode["authn"]
    tool = guard.guarded("phone_message", lambda to="x": "sent", read_only=False)
    assert _approve(a, tool()["approval_id"], count=5)["status"] == "done"
    with pytest.raises(PermissionError, match="cloned"):
        _approve(a, tool()["approval_id"], count=3)


def test_uv_flag_and_unknown_credential_rejected(fpmode):
    tool = guard.guarded("phone_call", lambda: "called", read_only=False)
    with pytest.raises(PermissionError, match="verification"):
        _approve(fpmode["authn"], tool()["approval_id"], flags=UP)
    with pytest.raises(LookupError, match="Unknown passkey"):  # not an attempt: no strike, challenge kept
        _approve(Authenticator(), tool()["approval_id"])


def test_failures_count_toward_lockout(fpmode):
    tool = guard.guarded("phone_call", lambda: "called", read_only=False)
    aid = tool()["approval_id"]
    for _ in range(5):
        with pytest.raises(PermissionError):
            _approve(fpmode["authn"], aid, bad_sig=True)
    with pytest.raises(PermissionError, match="Too many"):
        _approve(fpmode["authn"], aid)


def test_passphrase_cannot_approve_fingerprint_record(fpmode):
    tool = guard.guarded("read_file", lambda path="x": "text", read_only=True)
    aid = tool()["approval_id"]
    with pytest.raises(PermissionError, match="fingerprint"):
        guard.approve(aid, fpmode["passphrase"])
    assert guard.load_approval(aid)["status"] == "pending"


# ---------------- windows, fresh tools, phone lock ----------------

def test_window_is_per_caller_and_skips_fresh_tools(fpmode):
    calls, fn = _counter()
    read = guard.guarded("read_file", fn, read_only=True)
    call = guard.guarded("phone_call", lambda: "called", read_only=False)
    _approve(fpmode["authn"], read("1")["approval_id"])
    assert fp.window_active("Claude (test)")
    assert read("2") == {"_untrusted_content_notice": guard.UNTRUSTED_NOTE, "content": "read 2"}
    assert call()["status"] == "approval_required"  # fresh: always a new fingerprint
    fpmode["who"]["c"] = "Other client"
    assert read("3")["status"] == "approval_required"  # another caller doesn't share the window
    assert calls == ["1", "2"]


def test_fresh_tool_never_opens_window(fpmode):
    cam = guard.guarded("webcam_capture", lambda: "photo", read_only=False)
    assert _approve(fpmode["authn"], cam()["approval_id"])["status"] == "done"
    assert not fp.window_active("Claude (test)")
    assert cam()["status"] == "approval_required"


def test_phone_locked_denies_instantly(fpmode, phone):
    phone("locked")
    tool = guard.guarded("read_file", lambda path="x": "text", read_only=True)
    before = set(guard.APPROVAL_DIR.glob("*.json"))
    with pytest.raises(ToolError, match="locked"):
        tool()
    assert set(guard.APPROVAL_DIR.glob("*.json")) == before  # nothing parked, nothing pushed


def test_unknown_state_never_uses_window(fpmode):
    read = guard.guarded("read_file", lambda path="x": "text", read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    fp._write(fp.LOCK_STATE, {"state": "unknown", "ts": __import__("time").time()})
    assert fp.window_active("Claude (test)")
    parked = read()
    assert parked["status"] == "approval_required"
    assert parked["phone_lock_state"] == "unknown" and "adb devices" in parked["note"]


def test_app_session_works_while_lock_state_unknown(fpmode, settings, phone):
    """2026-12-12: ADB went 'unauthorized', the lock state stuck at unknown, and every Phone app step asked
    for a new fingerprint although the session from the last one was open."""
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("memory_recall", lambda query="x": "facts", read_only=True)
    change = guard.guarded("open_app", lambda app="x": "opened", read_only=False)
    fresh = guard.guarded("hand_to_claude", lambda task="t": "handed", read_only=False)
    _approve(fpmode["authn"], read()["approval_id"])
    phone("unknown")
    assert read(query="open it")["content"] == "facts" and change(app="ROSE") == "opened" and fresh() == "handed"
    _age_window("Phone app", last_used=11 * 60)  # the idle timeout still ends it
    parked = read(query="again")
    assert parked["status"] == "approval_required" and parked["phone_lock_state"] == "unknown"
    phone("locked")
    with pytest.raises(ToolError, match="locked"):
        read(query="locked")


def test_unlocked_approvals_carry_no_lock_note(fpmode):
    parked = guard.guarded("read_file", lambda path="x": "text", read_only=True)()
    assert parked["status"] == "approval_required" and "phone_lock_state" not in parked


def test_lock_transition_ends_window(fpmode, phone):
    read = guard.guarded("read_file", lambda path="x": "text", read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    phone("locked")
    assert not fp.window_active("Claude (test)")
    phone("unlocked")
    assert read()["status"] == "approval_required"


def test_stale_state_is_reprobed(fpmode, phone, monkeypatch):
    phone("unlocked")
    fp._write(fp.LOCK_STATE, {"state": "unlocked", "ts": 0})
    monkeypatch.setattr(fp, "_probe_lock", lambda: "locked")
    with pytest.raises(ToolError, match="locked"):
        guard.guarded("read_file", lambda: "x", read_only=True)()


def test_live_frames_follow_stream_ticket(fpmode, phone):
    start = guard.guarded("webcam_live_stream", lambda: {"stream": "on"}, read_only=False)
    frame = guard.guarded("webcam_live_frame", lambda: "frame", read_only=False)
    stop = guard.guarded("webcam_live_stop", lambda: "stopped", read_only=False)
    with pytest.raises(ToolError, match="webcam_live_stream first"):
        frame()
    _approve(fpmode["authn"], start()["approval_id"])
    assert frame()["content"] == "frame"
    fpmode["who"]["c"] = "Other client"
    with pytest.raises(ToolError):
        frame()
    fpmode["who"]["c"] = "Claude (test)"
    assert stop() == "stopped"  # switching off never needs a fingerprint
    with pytest.raises(ToolError):
        frame()
    _approve(fpmode["authn"], start()["approval_id"])
    phone("locked")
    with pytest.raises(ToolError, match="locked"):
        frame()
    phone("unlocked")
    with pytest.raises(ToolError, match="webcam_live_stream first"):  # the lock ended the ticket
        frame()


def test_lockdown_still_wins(fpmode):
    guard.set_lockdown(True, "test")
    with pytest.raises(ToolError, match="LOCKDOWN"):
        guard.guarded("write_file", lambda path="x", confirm=False: "w", read_only=False)("a", confirm=True)


# ---------------- callers, modes ----------------

def test_forge_exempt_unless_gate_local(fpmode, settings):
    fpmode["who"]["c"] = "Forge"
    tool = guard.guarded("take_screenshot", lambda: "shot", read_only=True)
    assert tool()["content"] == "shot"
    settings(fingerprint_gate_local=True)
    assert tool()["status"] == "approval_required"


def test_exempt_client_keeps_passphrase_rules(fpmode, settings):
    settings(fingerprint_exempt_clients=["Claude (test)"])
    assert guard.guarded("list_dir", lambda: "ls", read_only=True)()["content"] == "ls"
    res = guard.guarded("type_text", lambda text="": "typed", read_only=False)("hi")
    assert res["status"] == "approval_required"
    assert guard.load_approval(res["approval_id"]).get("mode") is None  # a normal passphrase record


def test_passphrase_mode_unchanged(base, settings, monkeypatch):
    monkeypatch.setattr(guard, "caller", lambda: "Claude (test)")
    assert fp.mode() == "passphrase"
    assert guard.guarded("list_dir", lambda: "ls", read_only=True)()["content"] == "ls"
    res = guard.guarded("type_text", lambda text="": "typed", read_only=False)("hi")
    assert "mode" not in guard.load_approval(res["approval_id"])
    assert guard.approve(res["approval_id"], base)["status"] == "done"
    guard.end_grant("test")


def test_unknown_mode_fails_closed(base, settings, monkeypatch):
    monkeypatch.setattr(guard, "caller", lambda: "Claude (test)")
    settings(approval_mode="fingerprnt")
    assert guard.guarded("type_text", lambda text="": "typed", read_only=False)("hi")["status"] == "approval_required"
    settings(approval_mode="chat")  # documented "chat" mode stays as it was
    assert guard.guarded("type_text", lambda text="": "typed", read_only=False)("hi") == "typed"


# ---------------- laptop fallback, lost-phone mode ----------------

def test_fallback_needs_passphrase_and_physical_key(fpmode, monkeypatch):
    pressed = {"ok": False, "key": None}

    def fake_wait(key, timeout):
        pressed["key"] = key
        return pressed["ok"]
    monkeypatch.setattr(physkey, "wait_for_key", fake_wait)
    calls, fn = _counter()
    aid = guard.guarded("read_file", fn, read_only=True)("f")["approval_id"]
    with pytest.raises(PermissionError, match="Wrong passphrase"):
        fp.fallback_start(aid, "wrong", wait=True)
    rec = fp.fallback_start(aid, fpmode["passphrase"], wait=True)  # no key press
    assert rec["status"] == "pending" and calls == [] and "fallback_error" in rec
    keys = pressed["key"].split()
    assert len(keys) == 3 and len(set(keys)) == 3 and all(k in physkey.KEY_CODES for k in keys)
    pressed["ok"] = True
    rec = fp.fallback_start(aid, fpmode["passphrase"], wait=True)
    assert rec["status"] == "done" and calls == ["f"]
    assert fp.window_active("Claude (test)")  # the promised window opens, as with a fingerprint


def test_fallback_approval_grants_promised_session_even_when_action_fails(fpmode, settings, monkeypatch):
    """The approval says 'approving also lets <caller> run routine ROSE tools for 20 minutes': approving it
    with the laptop fallback must open that session for the same caller, even when the approved call fails
    (e.g. click_on_screen while the approval page itself is the active window)."""
    monkeypatch.setattr(physkey, "wait_for_key", lambda key, timeout: True)
    settings(fingerprint_approval_window_minutes=20, fingerprint_trusted_clients=["Phone app", "Claude (test)"])

    def broken_click(target: str = "") -> str:
        raise ToolError("nothing to click: the approval page is the active window")
    click = guard.guarded("click_on_screen", broken_click, read_only=False)
    focus = guard.guarded("focus_window", lambda window="": f"focused {window}", read_only=False)
    parked = click("OK")
    assert parked["status"] == "approval_required" and "20 minutes" in parked["action"]
    rec = fp.fallback_start(parked["approval_id"], fpmode["passphrase"], wait=True)
    assert rec["status"] == "failed"
    assert fp.window_active("Claude (test)", read_only=False)
    assert focus("0x1") == "focused 0x1"  # the very next calls run without asking again
    with pytest.raises(ToolError, match="nothing to click"):
        click("OK")
    fpmode["who"]["c"] = "Other client"  # other sessions still need their own approval
    assert focus("0x1")["status"] == "approval_required"


def test_fingerprint_approval_grants_window_even_when_action_fails(fpmode):
    def broken(window: str = "") -> str:
        raise RuntimeError("boom")
    tool = guard.guarded("focus_window", broken, read_only=False)
    rec = _approve(fpmode["authn"], tool("w")["approval_id"])
    assert rec["status"] == "failed" and fp.window_active("Claude (test)", read_only=False)


def test_lost_mode_ignores_lock_and_needs_fallback(fpmode, phone, monkeypatch):
    monkeypatch.setattr(physkey, "wait_for_key", lambda key, timeout: True)
    fp.set_lost(True)
    phone("locked")
    res = guard.guarded("read_file", lambda path="x": "text", read_only=True)()
    assert res["status"] == "approval_required"
    with pytest.raises(PermissionError, match="Lost-phone"):
        _approve(fpmode["authn"], res["approval_id"])
    assert fp.fallback_start(res["approval_id"], fpmode["passphrase"], wait=True)["status"] == "done"


def test_fingerprint_test_round_trip(fpmode):
    res = fp._new_approval(fp.TEST_TOOL, {}, "rose fingerprint test", fresh=True, test=True)
    rec = _approve(fpmode["authn"], res["approval_id"])
    assert rec["status"] == "done" and "round trip OK" in rec["result"]
    assert not fp.window_active("rose fingerprint test")


# ---------------- notifications ----------------

def test_notify_batches_calls_and_skips_frames(fpmode, monkeypatch):
    import rose.push
    sent = []
    monkeypatch.setattr(rose.push, "push", lambda title, message="", **k: sent.append((title, message, k)))
    fp.flush_notifications()
    sent.clear()
    for t in ("read_file", "list_dir", "read_file"):
        fp.note_call("Claude (test)", t)
    fp.note_call("Claude (test)", "screen_frame")
    assert sent == []  # coalesced, nothing yet
    fp.flush_notifications()
    assert len(sent) == 1 and sent[0][0].startswith("ROSE: 3 calls") and "read_file, list_dir" in sent[0][1]
    assert sent[0][2]["priority"] == "low"
    fp.note_call("Claude (test)", "list_dir")
    fp.flush_notifications()
    assert sent[-1][0] == "ROSE: Claude (test) ran list_dir"


# ---------------- CBOR / evdev units ----------------

@pytest.mark.parametrize("raw", [b"\xa1\x01\x02\x00", b"\x5f\x41\x00\xff", b"\xc0\x00", b"\xfb" + bytes(8),
                                 b"\xa2\x01\x01\x01\x02", b"\x5a\xff\xff\xff\xff"])
def test_cbor_strict(raw):
    with pytest.raises(webauthn.WebAuthnError):
        webauthn.cbor_decode(raw)


def test_cbor_roundtrip():
    v = {1: 2, -1: b"\x00", "a": [True, None, "x"]}
    assert webauthn.cbor_decode(cbor(v)) == v


def test_keyboards_skip_virtual_devices(tmp_path, monkeypatch):
    dev = tmp_path / "devices"
    real = ('I: Bus=0011 Vendor=0001 Product=0001 Version=ab83\nN: Name="AT Translated Set 2 keyboard"\n'
            'S: Sysfs=/devices/platform/i8042/serio0/input/input3\nH: Handlers=sysrq kbd leds event3 \n'
            'B: EV=120013\nB: KEY=402000000 3803078f800d001 feffffdfffefffff fffffffffffffffe\n')
    virt = ('I: Bus=0006 Vendor=0000 Product=0000 Version=0000\nN: Name="xdotool virtual keyboard"\n'
            'S: Sysfs=/devices/virtual/input/input30\nH: Handlers=sysrq kbd event30 \n'
            'B: EV=120013\nB: KEY=402000000 3803078f800d001 feffffdfffefffff fffffffffffffffe\n')
    mouse = ('I: Bus=0003 Vendor=1 Product=2 Version=1\nN: Name="Mouse"\nS: Sysfs=/devices/pci0/usb1/input/input9\n'
             'H: Handlers=mouse0 event9 \nB: EV=17\nB: KEY=1f0000 0 0 0 0\n')
    dev.write_text(real + "\n" + virt + "\n" + mouse)
    monkeypatch.setattr(physkey, "DEVICES", dev)
    assert physkey.keyboards(physkey.KEY_CODES["K"]) == ["/dev/input/event3"]


# ---------------- HTTP pages ----------------

def test_approval_page_and_webauthn_route(fpmode, monkeypatch):
    from starlette.testclient import TestClient

    from rose import server
    client = TestClient(server.build_http_app("http://127.0.0.1:8765", 8765), base_url="http://127.0.0.1:8765")
    tool = guard.guarded("read_file", lambda path="x": "text", read_only=True)  # after the real tools registered
    aid = tool()["approval_id"]
    r = client.get(f"{guard.APPROVE_PATH}?id={aid}")
    assert r.status_code == 200 and "Approve with fingerprint" in r.text and "Phone dead or lost?" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'nonce-" in csp and "frame-ancestors 'none'" in csp and r.headers["cache-control"] == "no-store"
    r = client.post(guard.APPROVE_PATH, data={"id": aid, "passphrase": fpmode["passphrase"], "action": "approve"})
    assert r.status_code == 401 and guard.load_approval(aid)["status"] == "pending"
    rec = guard.load_approval(aid)
    r = client.post(fp.WEBAUTHN_PATH, json=fpmode["authn"].get(aid, rec["challenge"]))
    assert r.status_code == 200 and r.json()["status"] == "done"


# ---------------- Rose app (Android Keystore key, fingerprint per use) ----------------

class AppKey:
    """Stands in for the Rose Voice app's Keystore key: P-256, SHA256withECDSA over device_message()."""

    def __init__(self):
        from cryptography.hazmat.primitives import serialization
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.spki = webauthn.b64u(self.key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))
        self.kid = ""

    def register(self, passphrase, device="A142"):
        tok = fp.new_registration("phone").split("t=", 1)[1]
        res = fp.device_register(tok, passphrase, self.spki, device)
        self.kid = res["key_id"]
        return res

    def sign(self, aid, challenge=None, msg=None):
        challenge = challenge or fp.device_options(aid)["challenge"]
        sig = self.key.sign(msg or fp.device_message(aid, challenge), ec.ECDSA(hashes.SHA256()))
        return {"id": aid, "key_id": self.kid, "challenge": challenge, "signature": webauthn.b64u(sig)}


@pytest.fixture
def appmode(fpmode):
    k = AppKey()
    k.register(fpmode["passphrase"])
    return {**fpmode, "app": k}


def test_app_registration_needs_link_and_passphrase(base):
    k = AppKey()
    tok = fp.new_registration("phone").split("t=", 1)[1]
    with pytest.raises(PermissionError, match="Wrong passphrase"):
        fp.device_register(tok, "nope", k.spki, "A142")
    with pytest.raises(LookupError):
        fp.device_register("bogus", base, k.spki, "A142")
    res = fp.device_register(tok, base, k.spki, "A142")
    assert res["name"] == "app-A142" and fp.has_app_key() and fp.status()["passkeys"] == ["app-A142"]
    with pytest.raises(LookupError):  # one use
        fp.device_register(tok, base, k.spki, "A142")
    assert fp.remove_passkey("app-A142") == 1 and not fp.has_app_key()


def test_app_registration_rejects_non_p256(base):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec as ec_
    other = ec_.generate_private_key(ec_.SECP384R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    tok = fp.new_registration("phone").split("t=", 1)[1]
    for bad in (webauthn.b64u(other), "!!", webauthn.b64u(b"junk")):
        with pytest.raises(PermissionError):
            fp.device_register(tok, base, bad)
    assert not fp.has_app_key()


def test_app_signature_runs_parked_call_once(appmode):
    calls, fn = _counter()
    tool = guard.guarded("read_file", fn, read_only=True)
    aid = tool("a.txt")["approval_id"]
    opts = fp.device_options(aid)
    assert opts["tool"] == "read_file" and opts["caller"] == "Claude (test)" and opts["window_minutes"] == 5
    rec = fp.approve_device(aid, appmode["app"].sign(aid))
    assert rec["status"] == "done" and calls == ["a.txt"]
    assert fp.window_active("Claude (test)")
    with pytest.raises(LookupError):
        fp.approve_device(aid, appmode["app"].sign(aid, challenge="x"))
    assert calls == ["a.txt"]


def test_app_rejects_bad_signature_stale_challenge_and_foreign_origin(appmode):
    k = appmode["app"]
    tool = guard.guarded("phone_call", lambda number="1": "called", read_only=False)
    aid = tool()["approval_id"]
    ch = fp.device_options(aid)["challenge"]
    with pytest.raises(PermissionError, match="signature"):
        fp.approve_device(aid, k.sign(aid, ch, msg=b"something else"))
    with pytest.raises(PermissionError, match="challenge"):  # the failed attempt used the challenge up
        fp.approve_device(aid, k.sign(aid, ch))
    ch = fp.device_options(aid)["challenge"]
    foreign = f"{fp.DEVICE_MSG}\n{aid}\n{ch}\nhttps://evil.example".encode()
    with pytest.raises(PermissionError, match="signature"):
        fp.approve_device(aid, k.sign(aid, ch, msg=foreign))
    stranger = AppKey()
    stranger.kid = k.kid  # a key the server never saw, claiming the registered id
    with pytest.raises(PermissionError, match="signature"):
        fp.approve_device(aid, stranger.sign(aid))
    assert guard.load_approval(aid)["status"] == "pending"
    assert fp.approve_device(aid, k.sign(aid))["status"] == "done"


def test_app_cannot_approve_in_lost_mode(appmode):
    fp.set_lost(True)
    aid = guard.guarded("read_file", lambda path="x": "text", read_only=True)()["approval_id"]
    with pytest.raises(PermissionError, match="Lost-phone"):
        fp.device_options(aid)
    with pytest.raises(PermissionError, match="Lost-phone"):
        fp.approve_device(aid, appmode["app"].sign(aid, challenge="x"))


def test_push_opens_app_when_registered(appmode, monkeypatch):
    import rose.push
    sent = []
    monkeypatch.setattr(rose.push, "push", lambda title, message="", **k: sent.append(k))
    res = guard.guarded("read_file", lambda path="x": "text", read_only=True)()
    k = sent[-1]
    public = f"https://rose.example.test/rose/approve?id={res['approval_id']}"
    assert k["url"].startswith("rosevoice://approve?u=https%3A%2F%2Frose.example.test%2Frose%2Fapprove%3Fid%3D")
    assert k["actions"][0]["url"] == k["url"] and k["actions"][0]["label"].startswith("Approve")
    assert k["actions"][1]["url"] == public
    assert k["approve_url"] == public  # rides on the desktop notification to the phone app
    assert res["approval_url"] == public  # opens from any device
    assert res["laptop_url"].startswith("http://127.0.0.1:")  # plus the laptop page for non-app clients


# ---------------- trusted clients (the Rose apps) ----------------

def test_trusted_client_skips_fingerprint_for_everyday_tools_only(fpmode, settings):
    settings(fingerprint_trusted_clients=["Phone app"], fingerprint_trusted_reads_need_window=False)
    fpmode["who"]["c"] = "Phone app"
    assert guard.guarded("read_file", lambda path="x": "text", read_only=True)()["content"] == "text"
    assert guard.guarded("system_status", lambda: "ok", read_only=True)() == "ok"
    # fresh calls (calls, camera, code-running, confirm=true) still need the fingerprint, even from the apps
    assert guard.guarded("phone_call", lambda: "called", read_only=False)()["status"] == "approval_required"
    assert guard.guarded("webcam_capture", lambda: "photo", read_only=False)()["status"] == "approval_required"
    assert guard.guarded("hand_to_claude", lambda task="t": "ok", read_only=False)()["status"] == "approval_required"

    def closer(title: str = "w", confirm: bool = False) -> str:
        return "closed"
    assert guard.guarded("close_window", closer, read_only=False)(confirm=True)["status"] == "approval_required"
    fpmode["who"]["c"] = "Claude (test)"
    assert guard.guarded("phone_call", lambda: "called", read_only=False)()["status"] == "approval_required"


def test_trusted_client_still_blocked_when_locked_or_lost(fpmode, settings, phone):
    settings(fingerprint_trusted_clients=["Phone app"], fingerprint_trusted_reads_need_window=False)
    fpmode["who"]["c"] = "Phone app"
    phone("locked")
    with pytest.raises(ToolError, match="locked"):
        guard.guarded("read_file", lambda path="x": "text", read_only=True)()
    phone("unlocked")
    fp.LOST_FLAG.parent.mkdir(parents=True, exist_ok=True)
    fp.LOST_FLAG.touch()
    try:
        res = guard.guarded("read_file", lambda path="x": "text", read_only=True)()
        assert res["status"] == "approval_required"
    finally:
        fp.LOST_FLAG.unlink(missing_ok=True)


def test_trusted_apps_work_while_locked_when_opted_in(fpmode, settings, phone):
    settings(fingerprint_trusted_clients=["Phone app"], fingerprint_trusted_when_locked=True, fingerprint_window_minutes=10,
             fingerprint_trusted_reads_need_window=False)
    phone("locked")
    fpmode["who"]["c"] = "Phone app"
    assert guard.guarded("read_file", lambda path="x": "text", read_only=True)()["content"] == "text"
    # a fresh call parks for the fingerprint instead of running with the screen off
    assert guard.guarded("webcam_capture", lambda: "photo", read_only=False)()["status"] == "approval_required"
    fpmode["who"]["c"] = "Claude (test)"  # any other client: still refused while locked
    with pytest.raises(ToolError, match="locked"):
        guard.guarded("read_file", lambda path="x": "text", read_only=True)()
    fpmode["who"]["c"] = "Phone app"  # lost-phone mode still parks even the apps
    fp.LOST_FLAG.parent.mkdir(parents=True, exist_ok=True)
    fp.LOST_FLAG.touch()
    try:
        assert guard.guarded("read_file", lambda path="x": "text", read_only=True)()["status"] == "approval_required"
    finally:
        fp.LOST_FLAG.unlink(missing_ok=True)


def test_window_minutes_allows_an_hour(settings):
    settings(fingerprint_window_minutes=60)
    assert fp.window_minutes() == 60
    settings(fingerprint_window_minutes=500)
    assert fp.window_minutes() == 60


def _age_window(who: str, **shift):
    """Move a window's timestamps into the past by the given seconds (until / change_until / last_used)."""
    w = fp._read(fp.WINDOWS, {})
    for k, s in shift.items():
        w[who][k] = float(w[who][k]) - s
    fp._write(fp.WINDOWS, w)


def test_change_window_is_shorter_than_read_window(fpmode, settings):
    settings(fingerprint_window_minutes=60, fingerprint_change_window_minutes=3, fingerprint_idle_minutes=10)
    calls, fn = _counter()
    read = guard.guarded("read_file", fn, read_only=True)
    write = guard.guarded("focus_window", lambda path="x": "wrote", read_only=False)
    _approve(fpmode["authn"], read("1")["approval_id"])
    assert write() == "wrote"  # inside the change window
    _age_window("Claude (test)", change_until=4 * 60)  # change window over, read window still open
    assert read("2")["content"] == "read 2"
    assert write()["status"] == "approval_required"
    assert fp.window_active("Claude (test)") and not fp.window_active("Claude (test)", read_only=False)


def test_idle_timeout_ends_window_and_use_resets_it(fpmode, settings):
    settings(fingerprint_window_minutes=60, fingerprint_idle_minutes=10)
    calls, fn = _counter()
    read = guard.guarded("read_file", fn, read_only=True)
    _approve(fpmode["authn"], read("1")["approval_id"])
    _age_window("Claude (test)", last_used=9 * 60)
    assert read("2")["content"] == "read 2"  # still inside idle limit; this call resets the timer
    _age_window("Claude (test)", last_used=9 * 60)
    assert read("3")["content"] == "read 3"
    _age_window("Claude (test)", last_used=11 * 60)
    assert not fp.window_active("Claude (test)")
    assert read("4")["status"] == "approval_required"
    assert calls == ["1", "2", "3"]


def test_change_window_never_outlasts_read_window(settings):
    settings(fingerprint_window_minutes=2, fingerprint_change_window_minutes=10)
    assert fp.change_window_minutes() == 2
    settings(fingerprint_window_minutes=60, fingerprint_change_window_minutes=99)
    assert fp.change_window_minutes() == 60


def test_old_window_records_cover_no_changes(fpmode):
    import time as _t
    fp._write(fp.WINDOWS, {"Claude (test)": {"until": _t.time() + 600, "approval_id": "x"}})
    assert not fp.window_active("Claude (test)", read_only=False)
    assert not fp.window_active("Claude (test)")  # no last_used: treated as idle


def test_trusted_app_reads_need_fingerprint_then_read_window(fpmode, settings):
    settings(fingerprint_window_minutes=60, fingerprint_change_window_minutes=3)
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    first = read()
    assert first["status"] == "approval_required"
    assert read()["approval_id"] == first["approval_id"]  # a repeated poll reuses the prompt: one push
    assert _approve(fpmode["authn"], first["approval_id"])["status"] == "done"
    assert read() == ["w"]  # inside the read window


def test_trusted_reads_free_when_turned_off(fpmode, settings):
    settings(fingerprint_trusted_reads_need_window=False)
    fpmode["who"]["c"] = "Phone app"
    assert guard.guarded("system_status", lambda: ["w"], read_only=True)() == ["w"]


def test_trusted_app_changes_need_fingerprint_then_app_session(fpmode, settings):
    settings(fingerprint_window_minutes=60, fingerprint_change_window_minutes=3,
             fingerprint_trusted_reads_need_window=False)
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    change = guard.guarded("focus_window", lambda: "focused", read_only=False)
    assert read() == ["w"]
    parked = change()
    assert parked["status"] == "approval_required"
    assert _approve(fpmode["authn"], parked["approval_id"])["status"] == "done"
    assert change() == "focused"
    _age_window("Phone app", change_until=4 * 60)  # the short change window no longer applies to the apps
    assert change() == "focused"
    assert read() == ["w"]


def test_trusted_app_old_behaviour_when_turned_off(fpmode, settings):
    settings(fingerprint_trusted_changes_need_window=False)
    fpmode["who"]["c"] = "Phone app"
    change = guard.guarded("focus_window", lambda: "focused", read_only=False)
    assert change() == "focused"


# ---------------- the Rose app session (one fingerprint, up to an hour) ----------------

def test_app_session_one_fingerprint_covers_every_routine_tool(fpmode, settings):
    settings(fingerprint_approval_window_minutes=60, fingerprint_idle_minutes=10)
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    change = guard.guarded("focus_window", lambda: "focused", read_only=False)
    fresh = guard.guarded("hand_to_claude", lambda task="t": "handed", read_only=False)
    cam = guard.guarded("webcam_capture", lambda: "photo", read_only=False)
    call = guard.guarded("phone_call", lambda: "called", read_only=False)
    first = read()
    assert first["status"] == "approval_required" and "60 minutes" in first["action"]
    assert _approve(fpmode["authn"], first["approval_id"])["status"] == "done"
    assert read() == ["w"] and change() == "focused" and fresh() == "handed" and cam()["content"] == "photo"
    assert call()["status"] == "approval_required"  # sensitive: never covered by the session
    _age_window("Phone app", change_until=50 * 60, until=50 * 60)  # 50 min in, still covered
    assert fresh() == "handed"
    _age_window("Phone app", change_until=11 * 60, until=11 * 60)  # past the hour: asks again
    assert read()["status"] == "approval_required"


def test_app_session_opened_by_a_fresh_call(fpmode, settings):
    fpmode["who"]["c"] = "Phone app"
    call = guard.guarded("hand_to_claude", lambda task="t": "handed", read_only=False)
    parked = call()
    assert parked["status"] == "approval_required"
    assert _approve(fpmode["authn"], parked["approval_id"])["status"] == "done"
    assert call() == "handed"
    assert guard.guarded("read_file", lambda path="x": "text", read_only=True)()["content"] == "text"


def test_app_session_ends_after_idle(fpmode, settings):
    settings(fingerprint_approval_window_minutes=60, fingerprint_idle_minutes=10)
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    _age_window("Phone app", last_used=9 * 60)
    assert read() == ["w"]  # resets the idle timer
    _age_window("Phone app", last_used=11 * 60)
    assert not fp.window_active("Phone app")
    assert guard.guarded("hand_to_claude", lambda task="t": "x", read_only=False)()["status"] == "approval_required"


def test_app_session_ended_by_phone_lock_and_locked_calls_refused(fpmode, settings, phone):
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    phone("locked")
    assert not fp.window_active("Phone app")
    with pytest.raises(ToolError, match="locked"):
        read()
    phone("unlocked")
    assert read()["status"] == "approval_required"  # the lock ended the window: a new fingerprint


def test_app_session_ended_by_lost_mode_and_lockdown(fpmode, settings):
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    fp.end_windows("lost-phone mode on")
    assert not fp.window_active("Phone app")


def test_other_clients_never_get_an_app_session(fpmode, settings):
    settings(fingerprint_window_minutes=60, fingerprint_change_window_minutes=60)
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    assert read() == ["w"]
    assert guard.guarded("phone_call", lambda: "called", read_only=False)()["status"] == "approval_required"
    phone_state = fp._read(fp.WINDOWS, {})["Claude (test)"]
    assert not phone_state.get("session")


def test_local_page_puts_passphrase_first(fpmode):
    from types import SimpleNamespace
    aid = guard.guarded("read_file", lambda path="x": "text", read_only=True)()["approval_id"]
    page, _ = fp.approval_page(guard.load_approval(aid), local=True)
    assert "ROSE passphrase" in page and "Approve with fingerprint" not in page and "Phone dead or lost?" not in page
    req = lambda host, fwd="", client="127.0.0.1": SimpleNamespace(
        headers={"host": host, **({"x-forwarded-for": fwd} if fwd else {})}, client=SimpleNamespace(host=client))
    assert fp.is_local(req("127.0.0.1:8765"))
    assert not fp.is_local(req("abc-def.ngrok-free.dev"))           # through the tunnel
    assert not fp.is_local(req("127.0.0.1:8765", fwd="1.2.3.4"))      # forwarded


def test_claude_gets_laptop_link_apps_get_public(fpmode):
    pub = "https://x.ngrok-free.dev/rose/approve?id=a"
    assert fp.links_for("Phone app", pub) == {"approval_url": pub}
    assert fp.links_for("Claude (b1)", pub) == {   # public link first, laptop page as an extra
        "approval_url": pub, "laptop_url": f"http://127.0.0.1:{fp.load_config()['http_port']}/rose/approve?id=a"}
    local = "http://127.0.0.1:8765/rose/approve?id=a"  # no tunnel: one link, no duplicate
    assert fp.links_for("Claude (b1)", local) == {"approval_url": local}


# ---------------- read tier ----------------

def test_read_tier_runs_reads_without_fingerprint(fpmode, settings, monkeypatch):
    settings(approval_mode="fingerprint", fingerprint_free_reads=True)
    monkeypatch.setattr(fp, "lock_state", lambda: "unlocked")
    calls, fn = _counter()
    assert guard.guarded("read_file", fn, read_only=True)("a.txt") is not None and calls == ["a.txt"]
    calls2, fn2 = _counter()
    res = guard.guarded("write_file", fn2, read_only=False)("b.txt")
    assert res["status"] == "approval_required" and calls2 == []


def test_read_tier_keeps_captures_outside_services_and_locked_phone_gated(fpmode, settings, monkeypatch):
    settings(approval_mode="fingerprint", fingerprint_free_reads=True)
    monkeypatch.setattr(fp, "lock_state", lambda: "unlocked")
    for name in ("clipboard_read", "screen_frame", "freellm_ask", "phone_location", "phone_photo"):
        calls, fn = _counter()
        res = guard.guarded(name, fn, read_only=True)("x")
        assert isinstance(res, dict) and res.get("status") == "approval_required" and calls == [], name
    monkeypatch.setattr(fp, "lock_state", lambda: "locked")
    calls, fn = _counter()
    with pytest.raises(ToolError):
        guard.guarded("list_dir", fn, read_only=True)("x")
    assert calls == []


def test_read_tier_config_can_gate_a_read(fpmode, settings, monkeypatch):
    settings(approval_mode="fingerprint", fingerprint_free_reads=True, fingerprint_gated_reads=["read_file"])
    monkeypatch.setattr(fp, "lock_state", lambda: "unlocked")
    calls, fn = _counter()
    assert guard.guarded("read_file", fn, read_only=True)("a.txt")["status"] == "approval_required" and calls == []


# ---------------- close_window: instant when the window looks clean ----------------

def _closer(calls):
    def close_window(window: str = "", confirm: bool = False) -> str:
        calls.append((window, confirm))
        return "closed"
    return close_window


def test_clean_close_window_skips_fingerprint(fpmode, monkeypatch):
    from rose.tools import apps
    monkeypatch.setattr(apps, "close_is_clean", lambda w: w == "0x1")
    calls = []
    tool = guard.guarded("close_window", _closer(calls), read_only=False)
    assert tool(window="0x1") == "closed" and calls == [("0x1", True)]
    assert tool(window="0x1", confirm=True) == "closed"  # confirm=true on a clean window: still no approval
    # unsaved (or unknown) window: normal confirm + fingerprint path
    assert tool(window="0x2", confirm=True)["status"] == "approval_required"
    assert len(calls) == 2


def test_clean_close_window_still_blocked_when_lost_or_locked(fpmode, monkeypatch, phone):
    from rose.tools import apps
    monkeypatch.setattr(apps, "close_is_clean", lambda w: True)
    calls = []
    tool = guard.guarded("close_window", _closer(calls), read_only=False)
    phone("locked")
    with pytest.raises(ToolError):
        tool(window="0x1")
    phone("unlocked")
    monkeypatch.setattr(fp, "lost_armed", lambda: True)
    assert tool(window="0x1")["status"] == "approval_required"
    assert calls == []


# ---------------- Claude sessions: one fingerprint unlocks every tool for a set time ----------------

def test_claude_session_one_fingerprint_covers_every_tool(fpmode, settings, monkeypatch):
    settings(fingerprint_session_clients=["Claude*"], fingerprint_approval_window_minutes=35)
    fpmode["who"]["c"] = "Claude (9f00aa11)"  # a fresh OAuth client id: the glob still matches
    first = guard.guarded("system_status", lambda: "ok", read_only=True)()
    assert first["status"] == "approval_required" and "35 minutes" in first["action"]
    _approve(fpmode["authn"], first["approval_id"])
    assert guard.guarded("system_status", lambda: "ok", read_only=True)() == "ok"
    # fresh calls (confirm=true, code-running) are covered too: no second fingerprint
    assert guard.guarded("hand_to_claude", lambda task="t": "handed", read_only=False)() == "handed"

    def keys(keys: str = "Return", confirm: bool = False) -> str:
        return "pressed"
    assert guard.guarded("press_keys", keys, read_only=False)(confirm=True) == "pressed"
    # no idle cutoff by default; when the window expires, the next call asks again
    real = time.time
    monkeypatch.setattr(fp.time, "time", lambda: real() + 34 * 60)
    assert guard.guarded("system_status", lambda: "ok", read_only=True)() == "ok"
    monkeypatch.setattr(fp.time, "time", lambda: real() + 36 * 60)
    assert guard.guarded("system_status", lambda: "ok", read_only=True)()["status"] == "approval_required"


def test_claude_session_is_per_caller_and_other_clients_keep_windows(fpmode, settings):
    settings(fingerprint_session_clients=["Claude*"])
    fpmode["who"]["c"] = "Claude (aaaa)"
    _approve(fpmode["authn"], guard.guarded("system_status", lambda: "ok", read_only=True)()["approval_id"])
    fpmode["who"]["c"] = "Claude (bbbb)"  # another Claude client needs its own fingerprint
    assert guard.guarded("system_status", lambda: "ok", read_only=True)()["status"] == "approval_required"
    fpmode["who"]["c"] = "Other bot"  # not a session client: plain window, fresh calls still ask
    _approve(fpmode["authn"], guard.guarded("system_status", lambda: "ok", read_only=True)()["approval_id"])
    assert guard.guarded("phone_call", lambda: "called", read_only=False)()["status"] == "approval_required"


def test_claude_session_ends_on_lockdown_and_lost_mode_and_blocks_when_locked(fpmode, settings, phone, monkeypatch):
    settings(fingerprint_session_clients=["Claude*"])
    fpmode["who"]["c"] = "Claude (cccc)"
    read = guard.guarded("system_status", lambda: "ok", read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    assert read() == "ok"
    phone("locked")  # a locked phone refuses calls and ends the session
    with pytest.raises(ToolError):
        read()
    phone("unlocked")
    parked = read()
    assert parked["status"] == "approval_required"
    _approve(fpmode["authn"], parked["approval_id"])
    assert read() == "ok"
    guard.set_lockdown(True, "test")
    try:
        with pytest.raises(ToolError):
            guard.guarded("press_keys", lambda keys="a": "x", read_only=False)()
    finally:
        guard.set_lockdown(False)
    assert read()["status"] == "approval_required"  # lockdown ended the session
    _approve(fpmode["authn"], read()["approval_id"])
    fp.set_lost(True)
    try:
        assert read()["status"] == "approval_required"
        assert fp.status()["windows"] == {}
    finally:
        fp.set_lost(False)


def test_claude_session_idle_cutoff_optional(fpmode, settings, monkeypatch):
    settings(fingerprint_session_clients=["Claude*"], fingerprint_approval_window_minutes=35,
             fingerprint_session_idle_minutes=5)
    fpmode["who"]["c"] = "Claude (dddd)"
    read = guard.guarded("system_status", lambda: "ok", read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    real = time.time
    monkeypatch.setattr(fp.time, "time", lambda: real() + 6 * 60)
    assert read()["status"] == "approval_required"


def test_claude_and_apps_share_the_approval_window_length(fpmode, settings):
    settings(fingerprint_session_clients=["Claude*"], fingerprint_trusted_clients=["Phone app", "Claude (eeee)"])
    assert fp.session_minutes("Claude (eeee)") == 30 and fp.session_idle_seconds("Claude (eeee)") == 0
    assert fp.session_minutes("Phone app") == 30 and fp.session_idle_seconds("Phone app") > 0
    settings(fingerprint_approval_window_minutes=120)  # (a different length: the config cache keys on size+mtime)
    assert fp.session_minutes("Claude (eeee)") == 120 == fp.session_minutes("Phone app")
    assert not fp.session_client("Other bot") and not fp.session_client("?")


# ---------------- the 30-minute approval window, sensitive actions, Jarvis mode ----------------

def _claude_session(fpmode, settings, who="Claude (win)", **cfg):
    settings(fingerprint_session_clients=["Claude*"], **cfg)
    fpmode["who"]["c"] = who
    read = guard.guarded("system_status", lambda: "ok", read_only=True)
    _approve(fpmode["authn"], read()["approval_id"])
    return read


def test_approval_window_defaults_to_30_minutes_then_expires(fpmode, settings, monkeypatch):
    read = _claude_session(fpmode, settings)
    change = guard.guarded("focus_window", lambda window="": "focused", read_only=False)
    assert fp.approval_window_minutes() == 30
    real = time.time
    monkeypatch.setattr(fp.time, "time", lambda: real() + 29 * 60)
    assert read() == "ok" and change() == "focused"  # routine tools: no second fingerprint
    monkeypatch.setattr(fp.time, "time", lambda: real() + 31 * 60)
    assert not fp.window_active("Claude (win)")
    assert read()["status"] == "approval_required"
    assert change()["status"] == "approval_required"


def test_phone_app_window_is_30_minutes_too(fpmode, settings, monkeypatch):
    fpmode["who"]["c"] = "Phone app"
    read = guard.guarded("system_status", lambda: ["w"], read_only=True)
    first = read()
    assert "30 minutes" in first["action"]
    _approve(fpmode["authn"], first["approval_id"])
    _age_window("Phone app", until=31 * 60, change_until=31 * 60)
    assert read()["status"] == "approval_required"


def test_phone_lock_ends_the_window_early(fpmode, settings, phone):
    read = _claude_session(fpmode, settings)
    assert read() == "ok"
    phone("locked")
    assert not fp.window_active("Claude (win)") and fp.status()["windows"] == {}
    with pytest.raises(ToolError, match="locked"):  # still refused while locked
        read()
    phone("unlocked")
    assert read()["status"] == "approval_required"


def test_lock_seen_after_unknown_still_ends_the_window(fpmode, settings, phone):
    read = _claude_session(fpmode, settings)
    phone("unknown")  # ADB flaky: the session survives (2026-12-12 fix)
    assert fp.window_active("Claude (win)")
    phone("locked")  # then the phone is seen locked: the session ends
    assert not fp.window_active("Claude (win)")
    phone("unlocked")
    assert read()["status"] == "approval_required"


SENSITIVE_CALLS = [
    ("phone_message", lambda who="", message="", app="whatsapp": "sent", {"who": "Mum", "message": "hi"}),
    ("phone_call", lambda who="": "calling", {"who": "Mum"}),
    ("forge_send", lambda draft_id="": "sent", {"draft_id": "d1"}),
    ("trash_file", lambda path="": "trashed", {"path": "/tmp/x"}),
    ("memory_forget", lambda memory_id=0: "forgot", {"memory_id": 3}),
    ("schedule_remove", lambda schedule_id="": "removed", {"schedule_id": "s1"}),
    ("phone_open_app", lambda app="": "opened", {"app": "Google Pay"}),
    ("open_url", lambda url="": "opened", {"url": "https://www.paypal.com/signin"}),
    ("phone_click_text", lambda target="", pick=0: "clicked", {"target": "Pay now"}),
    ("browser_click", lambda text="", tab="": "clicked", {"text": "Place order"}),
]


@pytest.mark.parametrize("name,fn,kwargs", SENSITIVE_CALLS, ids=[c[0] for c in SENSITIVE_CALLS])
def test_sensitive_action_reprompts_inside_the_window(fpmode, settings, name, fn, kwargs):
    _claude_session(fpmode, settings)
    tool = guard.guarded(name, fn, read_only=False)
    parked = tool(**kwargs)
    assert parked["status"] == "approval_required" and "sensitive" in parked["action"]
    assert fp.window_active("Claude (win)")  # the window stays open for routine tools
    assert _approve(fpmode["authn"], parked["approval_id"])["status"] == "done"
    assert tool(**kwargs)["status"] == "approval_required"  # the next one asks again: never covered


def test_routine_lookalikes_are_not_sensitive(fpmode, settings):
    _claude_session(fpmode, settings)
    assert guard.guarded("phone_open_app", lambda app="": "opened", read_only=False)(app="Spotify") == "opened"
    assert guard.guarded("phone_click_text", lambda target="", pick=0: "ok", read_only=False)(target="Settings") == "ok"
    assert guard.guarded("open_url", lambda url="": "ok", read_only=False)(url="https://example.com") == "ok"


def test_sensitive_list_extends_from_config(fpmode, settings):
    read = _claude_session(fpmode, settings, fingerprint_sensitive_tools=["focus_window"])
    assert read() == "ok"
    parked = guard.guarded("focus_window", lambda window="": "focused", read_only=False)()
    assert parked["status"] == "approval_required" and "sensitive" in parked["action"]


def test_sensitive_action_refused_while_locked(fpmode, settings, phone):
    phone("locked")
    with pytest.raises(ToolError, match="locked"):
        guard.guarded("phone_message", lambda who="", message="": "sent", read_only=False)(who="a", message="b")


def test_sensitive_beats_trusted_app_free_rules(fpmode, settings):
    settings(fingerprint_trusted_changes_need_window=False)
    fpmode["who"]["c"] = "Phone app"
    assert guard.guarded("focus_window", lambda: "focused", read_only=False)() == "focused"  # free routine change
    assert guard.guarded("trash_file", lambda path="": "x", read_only=False)(path="/tmp/y")["status"] == "approval_required"


def test_jarvis_mode_skips_prompts_for_routine_tools_only(fpmode, settings, phone, monkeypatch):
    monkeypatch.setattr(fp, "_jarvis_session", lambda: True)
    read = guard.guarded("read_file", lambda path="x": "text", read_only=True)
    change = guard.guarded("focus_window", lambda window="": "focused", read_only=False)
    assert read()["content"] == "text" and change() == "focused"  # no window, no fingerprint
    assert not fp.window_active("Claude (test)")
    msg = guard.guarded("phone_message", lambda who="", message="": "sent", read_only=False)
    assert msg(who="a", message="b")["status"] == "approval_required"  # sensitive: still a fresh fingerprint
    assert guard.guarded("hand_to_claude", lambda task="t": "x", read_only=False)()["status"] == "approval_required"
    phone("locked")
    with pytest.raises(ToolError, match="locked"):  # a locked phone still refuses everything
        change()
    phone("unlocked")
    monkeypatch.setattr(fp, "_jarvis_session", lambda: False)
    assert change()["status"] == "approval_required"  # Jarvis off: back to the normal rules


def test_jarvis_mode_rule_can_be_turned_off(fpmode, settings, monkeypatch):
    settings(fingerprint_jarvis_routine_free=False)
    monkeypatch.setattr(fp, "_jarvis_session", lambda: True)
    assert guard.guarded("focus_window", lambda window="": "x", read_only=False)()["status"] == "approval_required"


def test_window_state_for_dashboard(fpmode, settings, phone):
    assert fp.window_state()["active"] is False
    _claude_session(fpmode, settings)
    st = fp.window_state()
    assert st["active"] and st["caller"] == "Claude (win)" and st["session"]
    assert 29 * 60 < st["left_s"] <= 30 * 60 and st["minutes"] == 30
    phone("locked")
    assert fp.window_state()["active"] is False
