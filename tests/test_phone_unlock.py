"""phone_unlock: PIN saved encrypted, typed only after approval, one wrong try stops further tries."""

from __future__ import annotations

import stat

import pytest

from rose import config, guard
from rose.common import ToolError
from rose.tools import phone_control as pc


@pytest.fixture
def phone(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROSE_HOME", tmp_path)
    monkeypatch.setattr(pc, "_unlock_failed_at", 0.0)
    monkeypatch.setattr(pc.time, "sleep", lambda s: None)
    st = {"locked": True, "right": "4321", "typed": []}
    monkeypatch.setattr(pc, "_locked", lambda: st["locked"])

    def shell(*a, **k):
        if a[:2] == ("input", "text"):
            st["typed"].append(a[2])
            st["pin"] = a[2]
        if a[:2] == ("input", "keyevent") and a[2] == "KEYCODE_ENTER" and st.get("pin") == st["right"]:
            st["locked"] = False
        return ""
    monkeypatch.setattr(pc.phone, "_shell", shell)
    monkeypatch.setattr(pc.phone, "_adb", lambda *a, **k: "Physical size: 1084x2412")
    return st, tmp_path


def test_pin_saved_encrypted_and_private(phone):
    st, home = phone
    pc.set_pin("4321")
    blob = (home / "auth" / "phone_pin.bin").read_bytes()
    assert b"4321" not in blob and pc._get_pin() == "4321"
    for f in ("phone_pin.bin", "phone_pin.key"):
        assert stat.S_IMODE((home / "auth" / f).stat().st_mode) == 0o600
    assert pc.clear_pin() and not pc.has_pin()


def test_unlock_types_pin_and_backs_off_after_a_wrong_one(phone):
    st, home = phone
    with pytest.raises(ToolError, match="No phone PIN saved"):
        pc.phone_unlock()
    pc.set_pin("1111")                                   # wrong
    with pytest.raises(ToolError, match="still locked"):
        pc.phone_unlock()
    with pytest.raises(ToolError, match="not trying again"):
        pc.phone_unlock()
    assert st["typed"] == ["1111"]                       # tried once only
    pc._unlock_failed_at = 0.0
    pc.set_pin("4321")
    assert pc.phone_unlock() == "Phone unlocked." and pc.phone_unlock() == "The phone is already unlocked."


def test_every_unlock_needs_its_own_approval():
    assert "phone_unlock" in guard.ALWAYS_APPROVE and "phone_unlock" in guard.NO_GRANT_TOOLS
    assert guard.needs_fresh("phone_unlock", {})
