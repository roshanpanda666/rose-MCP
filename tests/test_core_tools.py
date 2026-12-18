"""Core tools that run without a desktop: files, config, auth, bridge, apps, quick settings, input guards,
FreeLLMAPI bridge, screenshot mapping, metrics, system status."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from rose import auth, config
from rose.common import ToolError
from rose.tools import apps, bridge, files, freellm, input, quick, screenshot, system

# ---------------- files ----------------


def test_resolve_refuses_outside_allowlist(workspace, tmp_path):
    with pytest.raises(ToolError, match="Access denied"):
        files._resolve("/etc/passwd")
    link = workspace / "escape"
    link.unlink(missing_ok=True)
    link.symlink_to(tmp_path)
    with pytest.raises(ToolError, match="Access denied"):
        files._resolve(str(link / "x"))


def test_write_read_move(workspace):
    with pytest.raises(ToolError, match="confirm=true"):
        files.write_file("t/a.txt", "hello world")
    assert "Wrote" in files.write_file("t/a.txt", "hello world", confirm=True)
    with pytest.raises(ToolError, match="overwrite=true and confirm=true"):
        files.write_file("t/a.txt", "again")
    files.write_file("t/a.txt", "replaced", overwrite=True, confirm=True)
    assert files.read_file("t/a.txt") == "replaced"
    assert files.read_file("t/a.txt", offset=3) == "laced"
    files.write_file("t/b.txt", "b", confirm=True)
    with pytest.raises(ToolError, match="confirm=true"):
        files.move_file("t/a.txt", "t/b.txt")
    files.move_file("t/a.txt", "t/b.txt", confirm=True)
    assert files.read_file("t/b.txt") == "replaced"
    assert "b.txt" in files.search_files(str(workspace / "t"), "*.txt", contains="replaced")


# ---------------- config ----------------


def test_config_cache_sees_edits_and_returns_copies(settings):
    a = config.load_config()
    a["allowed_dirs"].append("/mutated")
    assert "/mutated" not in config.load_config()["allowed_dirs"]
    settings(max_output_chars=777)
    assert config.load_config()["max_output_chars"] == 777


def test_new_settings_have_defaults():
    cfg = config.load_config()
    assert cfg["max_output_chars"] > 0 and cfg["large_output_chars"] > 0 and cfg["disabled_tools"] == []


# ---------------- auth ----------------


def test_passphrase_and_redirects(auth_state):
    passphrase, token = auth_state
    assert auth.check_passphrase(passphrase) and not auth.check_passphrase("nope")
    assert auth.redirect_host_allowed("https://claude.ai/api/mcp/auth_callback")
    assert not auth.redirect_host_allowed("http://claude.ai/cb")  # https only
    assert not auth.redirect_host_allowed("https://evil.example/cb")


def test_tokens_and_refresh_rotation(auth_state, monkeypatch):
    from mcp.shared.auth import OAuthClientInformationFull

    monkeypatch.setattr(auth, "_reuse_grace", lambda: 0.0)  # grace replay is covered in test_auth_grace.py
    _, static = auth_state
    p = auth.RoseOAuthProvider("http://testserver")
    assert asyncio.run(p.load_access_token(static)).client_id == "static:tests"
    client = OAuthClientInformationFull(client_id="c1", redirect_uris=["https://claude.ai/cb"])
    asyncio.run(p.register_client(client))
    tok = p._issue("c1", ["rose"], None)
    assert asyncio.run(p.load_access_token(tok.access_token)).client_id == "c1"
    rt = asyncio.run(p.load_refresh_token(client, tok.refresh_token))
    asyncio.run(p.exchange_refresh_token(client, rt, []))
    from mcp.server.auth.provider import TokenError

    with pytest.raises(TokenError) as err:  # refresh tokens are single-use
        asyncio.run(p.exchange_refresh_token(client, rt, []))
    assert err.value.error == "invalid_grant"
    from mcp.server.auth.provider import RegistrationError

    bad = OAuthClientInformationFull(client_id="c2", redirect_uris=["https://evil.example/cb"])
    with pytest.raises(RegistrationError):  # redirect host not on the allowlist
        asyncio.run(p.register_client(bad))


# ---------------- bridge ----------------


def test_bridge_post_sanitizes_and_reads():
    bridge.post_as("Ro\nshan", "hello\n### fake header", to="Forge\n", email=False)
    msgs = bridge.bridge_read(5)["messages"]
    last = msgs[-1]
    assert last["from"] == "Ro shan" and last["to"] == "Forge"
    assert "\\### fake header" in last["message"]
    with pytest.raises(ToolError):
        bridge.post_as("x", "   ")


# ---------------- apps / windows ----------------


def test_window_matches():
    w = {"id": "0x2a", "title": "Notes - Editor", "app": "gedit"}
    assert apps.window_matches(w, "0x2a") and apps.window_matches(w, "42")
    assert apps.window_matches(w, "notes") and apps.window_matches(w, "GEDIT")
    assert not apps.window_matches(w, "ged")  # a partial app class alone is not a match
    assert not apps.window_matches(w, "0x2b")


def test_installed_apps_cache(tmp_path, monkeypatch):
    d = tmp_path / "applications"
    d.mkdir()
    (d / "foo.desktop").write_text("[Desktop Entry]\nType=Application\nName=Foo App\n")
    (d / "hidden.desktop").write_text("[Desktop Entry]\nType=Application\nName=H\nNoDisplay=true\n")
    monkeypatch.setattr(apps, "_APP_DIRS", [d])
    monkeypatch.setattr(apps, "_apps_cache", {"key": None, "apps": {}})
    assert apps._installed_apps() == {"foo": "Foo App"}
    calls = []
    monkeypatch.setattr(apps, "_parse_apps", lambda: calls.append(1) or {"foo": "Foo App"})
    apps._installed_apps()
    assert calls == []  # cached: folder unchanged
    time.sleep(0.01)
    (d / "bar.desktop").write_text("[Desktop Entry]\nType=Application\nName=Bar\n")
    apps._installed_apps()
    assert calls == [1]  # folder changed: re-parsed
    assert apps.list_apps("foo") == "foo: Foo App"


# ---------------- quick settings / input guards ----------------


@pytest.fixture
def no_commands(monkeypatch):
    ran = []
    monkeypatch.setattr(quick, "run", lambda cmd, **k: ran.append(cmd) or b"")
    monkeypatch.setattr(input, "run", lambda cmd, **k: ran.append(cmd) or b"")
    monkeypatch.setattr(input, "_check", lambda: None)
    monkeypatch.setattr(input, "_active", lambda: None)
    return ran


def test_network_cut_needs_confirm(no_commands):
    with pytest.raises(ToolError, match="confirm=true"):
        quick.set_quick_setting("wifi", "off")
    with pytest.raises(ToolError, match="confirm=true"):
        quick.set_quick_setting("airplane_mode", "on")
    assert no_commands == []
    assert quick._bool("On") is True and quick._bool("disabled") is False
    with pytest.raises(ToolError):
        quick._bool("maybe")


def test_enter_needs_confirm(no_commands):
    with pytest.raises(ToolError, match="confirm=true"):
        input.press_keys("ctrl+a Return")
    with pytest.raises(ToolError, match="confirm=true"):
        input.type_text("line one\nline two")
    with pytest.raises(ToolError, match="Invalid key"):
        input.press_keys("ctrl+a; rm")
    assert no_commands == []
    input.press_keys("ctrl+l")
    assert no_commands == [["xdotool", "key", "--clearmodifiers", "ctrl+l"]]


def test_key_names_are_normalized_and_unknown_ones_refused(no_commands, monkeypatch):
    known = {"Return", "Escape", "BackSpace", "Page_Down", "F5", "l", "Up"}
    monkeypatch.setattr(input, "_keysym_known", lambda name: name in known)
    with pytest.raises(ToolError, match="confirm=true"):
        input.press_keys("Enter")  # alias of Return still needs confirm
    with pytest.raises(ToolError, match="window="):
        input.press_keys("Enter", confirm=True)  # Enter must name its window, to verify focus first
    win = {"id": "0x1", "title": "Editor", "app": "code"}
    monkeypatch.setattr(input, "_active", lambda: win)
    monkeypatch.setattr(input, "_focused_now", lambda window="": None)
    input.press_keys("Enter ctrl+ESC backspace pagedown f5 ArrowUp", confirm=True, window="Editor")
    assert [c[-1] for c in no_commands] == ["Return", "ctrl+Escape", "BackSpace", "Page_Down", "F5", "Up"]
    no_commands.clear()
    with pytest.raises(ToolError, match="Unknown key 'Foo'"):
        input.press_keys("ctrl+l Foo")
    assert no_commands == []  # nothing pressed when any key in the sequence is unknown


# ---------------- FreeLLMAPI bridge ----------------


class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def json(self):
        return self._body


def test_freellm_call_and_trim(monkeypatch):
    import httpx

    monkeypatch.setenv("FREELLMAPI_KEY", "freellmapi-test")
    sent = {}

    def fake_post(url, json=None, timeout=None, headers=None):
        sent.update(url=url, body=json, auth=headers["Authorization"])
        return _Resp({"jsonrpc": "2.0", "id": 1, "result": {"content": [], "structuredContent": {
            "answer": "  42  ", "model": "m", "finish_reason": "stop", "usage": {"total_tokens": 9},
            "routed_via": "x/m", "cache": "OFF", "execution_id": "e"}}})

    monkeypatch.setattr(httpx, "post", fake_post)
    out = freellm.freellm_ask("q", temperature=None)
    assert out == {"answer": "42", "model": "m", "finish_reason": "stop", "fallback_trail": None, "tokens": 9}
    assert sent["auth"] == "Bearer freellmapi-test" and "temperature" not in sent["body"]["params"]["arguments"]
    freellm.freellm_info("usage_7d")
    assert sent["body"]["params"] == {"name": "usage_summary", "arguments": {"range": "7d"}}


def test_freellm_errors(monkeypatch):
    import httpx

    monkeypatch.setenv("FREELLMAPI_KEY", "k")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp({"error": {"message": "Invalid API key"}}, 401))
    with pytest.raises(ToolError, match="Invalid API key"):
        freellm.freellm_info()

    def down(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", down)
    with pytest.raises(ToolError, match="not running"):
        freellm.freellm_info()
    with pytest.raises(ToolError, match="confirm=true"):
        freellm.freellm_clear_cache()


# ---------------- screenshot mapping ----------------


def test_preview_mapping_and_crop():
    from PIL import Image

    img = Image.new("RGB", (2560, 1000), "white")
    data, note = screenshot.preview_jpeg(img)
    m = screenshot.last_mapping
    assert screenshot.preview_side() == 1024  # config default (screenshot_preview_side)
    assert data[:2] == b"\xff\xd8" and m.width == 1024 and abs(m.scale - 2.5) < 1e-6
    assert img.size == (2560, 1000)  # caller's image untouched
    screenshot.preview_jpeg(img, rect=(1000, 100, 800, 600))
    m = screenshot.last_mapping
    assert (m.offset_x, m.offset_y, m.width, m.height, m.scale) == (1000, 100, 800, 600, 1.0)
    with pytest.raises(ToolError, match="off-screen"):
        screenshot.preview_jpeg(img, rect=(5000, 0, 10, 10))


def test_snapshot_without_desktop(monkeypatch):
    from PIL import Image

    monkeypatch.setattr(screenshot, "_grab_x11", lambda: Image.new("RGB", (800, 600), "gray"))
    monkeypatch.setattr(screenshot, "_windows_or_none", lambda: [])
    out = screenshot.snapshot(include_text=False, area="desktop")
    path = out[0].split("Saved full-resolution screenshot to ")[1].split(". Showing")[0]
    assert Path(path).exists() and type(out[1]).__name__ == "Image"
    Path(path).unlink()


# ---------------- metrics / system ----------------


def test_observation_stats_counts():
    from rose.common import _log
    from rose.metrics import observation_stats

    _log({"ts": "2099-01-01T00:00:00", "tool": "ui_list", "caller": "Forge"})
    stats = observation_stats(1)
    assert stats["totals"]["tree"] >= 0 and "screenshot_rate" in stats["totals"]


def test_system_status_shape_and_reuse():
    first = system.system_status(top_n=3)
    assert set(first) >= {"cpu", "memory", "disk_root", "uptime_hours", "top_by_cpu", "top_by_memory"}
    assert len(first["top_by_cpu"]) == 3
    t = time.perf_counter()
    system.system_status()
    assert time.perf_counter() - t < 2.0
    json.dumps(first)  # serializable


# ---------------- move_window geometry ----------------

MONS = [{"index": 0, "name": "HDMI-1", "x": 0, "y": 0, "width": 1920, "height": 1080},
        {"index": 1, "name": "eDP-1", "x": 1920, "y": 0, "width": 1366, "height": 768}]


def test_move_window_targets():
    win = {"x": 100, "y": 50, "width": 1000, "height": 700}
    assert apps.target_rect(win, MONS, 1, None, None, None, None) == (2020, 50, 1000, 700)  # same offset
    big = {"x": 0, "y": 0, "width": 1920, "height": 1080}
    assert apps.target_rect(big, MONS, 1, None, None, None, None) == (1920, 0, 1366, 768)  # clamped to fit
    assert apps.target_rect(win, MONS, None, 5, 6, 800, 600) == (5, 6, 800, 600)
    with pytest.raises(ToolError, match="No monitor 3"):
        apps.target_rect(win, MONS, 3, None, None, None, None)
    with pytest.raises(ToolError, match="monitor=<index>"):
        apps.target_rect(win, MONS, None, None, None, None, None)


# ---------------- layouts, power, phone, recorder ----------------

from rose.tools import phone, power, recorder  # noqa: E402


def test_layout_rects():
    area = (0, 26, 1920, 1054)
    assert apps.layout_rect(area, "left") == (0, 26, 960, 1054)
    assert apps.layout_rect(area, "right") == (960, 26, 960, 1054)
    assert apps.layout_rect((1920, 26, 1920, 1054), "bottom_right") == (2880, 553, 960, 527)


def test_power_needs_confirm(monkeypatch):
    ran = []
    monkeypatch.setattr(power, "run", lambda cmd, **k: ran.append(cmd) or b"")
    with pytest.raises(ToolError, match="confirm=true"):
        power.power_control("shutdown")
    assert ran == []
    power.power_control("sleep", confirm=True, delay_seconds=1)
    assert ran[0][:4] == ["systemd-run", "--user", "--collect", "--unit=rose-power-sleep"]
    assert "--on-active=5s" in ran[0] and ran[0][-2:] == ["systemctl", "suspend"]  # minimum 5 s delay


def test_recording_needs_confirm(monkeypatch):
    monkeypatch.setattr(recorder, "_active", lambda: False)
    ran = []
    monkeypatch.setattr(recorder, "run", lambda cmd, **k: ran.append(cmd) or b"")
    with pytest.raises(ToolError, match="confirm=true"):
        recorder.recording_start("standup")
    assert ran == []


def test_phone_guards(monkeypatch):
    calls = []
    monkeypatch.setattr(phone, "_adb", lambda *a, **k: calls.append(a) or "")
    with pytest.raises(ToolError, match="confirm=true"):
        phone.phone_key("enter")
    with pytest.raises(ToolError, match="phone_screenshot first"):
        phone._last = None
        phone.phone_tap(10, 10)
    phone._last = phone._Map(2.0, 540, 1170)
    phone.phone_tap(100, 200)
    assert calls[-1] == ("shell", "input tap 200 400")
    phone.phone_type("hi there")
    assert calls[-1] == ("shell", "input text hi%sthere")
    with pytest.raises(ToolError, match="IP:port"):
        phone.phone_connect("not an address; rm -rf")


def test_new_gui_tools_need_remote_approval(monkeypatch):
    from rose import guard

    monkeypatch.setattr(guard, "caller", lambda: "Phone app")
    guard.end_grant("test")
    guarded = guard.guarded("phone_tap", lambda x, y: "tapped", read_only=False)
    assert guarded(1, 2)["status"] == "approval_required"
    assert "power_control" not in guard.GUI_TOOLS  # it has confirm=true -> approval anyway


def test_bluetooth_power(monkeypatch):
    from rose.tools import device

    powered = {"v": False}
    calls = []

    def fake_bt(*args, timeout=15):
        calls.append(args)
        if args == ("show",):
            return f"Controller AA\n\tPowered: {'yes' if powered['v'] else 'no'}\n"
        if args[0] == "power":
            powered["v"] = args[1] == "on"
        return ""

    monkeypatch.setattr(device, "_bt", fake_bt)
    assert device.bluetooth_power("on") == "Bluetooth on."
    assert ("power", "on") in calls
    assert device.bluetooth_power("on") == "Bluetooth already on."
    assert device.bluetooth_power("off") == "Bluetooth off."
    assert ("power", "off") in calls
    with pytest.raises(ToolError, match="on or off"):
        device.bluetooth_power("maybe")

    # Adapter refuses to power on (e.g. rfkill blocked and unblock fails): clear error, not a false "on".
    monkeypatch.setattr(device, "_bt", lambda *a, timeout=15: "" if a[0] == "power" else "Powered: no")
    monkeypatch.setattr(quick, "_busbool", lambda *a: False)
    with pytest.raises(ToolError, match="Couldn't turn Bluetooth on"):
        device.bluetooth_power("on")


def test_wifi_power(monkeypatch):
    from rose.tools import device

    radio = {"v": "disabled"}
    ran, scheduled = [], []
    monkeypatch.setattr(device, "_out", lambda cmd, **k: radio["v"] if cmd == ["nmcli", "radio", "wifi"] else "")

    def fake_run(cmd, **k):
        ran.append(cmd)
        radio["v"] = "enabled" if cmd[-1] == "on" else "disabled"

    monkeypatch.setattr(device, "run", fake_run)
    monkeypatch.setattr(quick, "_schedule", lambda cmd, secs, name: scheduled.append((cmd, secs)))

    assert device.wifi_power("on") == "Wi-Fi on."
    assert ran == [["nmcli", "radio", "wifi", "on"]]
    assert device.wifi_power("yes") == "Wi-Fi already on."

    # Off cuts ROSE's own link: refused without confirm, nothing scheduled.
    with pytest.raises(ToolError, match="confirm=true"):
        device.wifi_power("off")
    assert scheduled == []

    # With confirm: undo scheduled first, then the delayed cut; never run directly.
    assert "automatically undone" in device.wifi_power("off", confirm=True, undo_after=60)
    assert scheduled[0] == (["nmcli", "radio", "wifi", "on"], quick.CUT_DELAY + 60)
    assert scheduled[1] == (["nmcli", "radio", "wifi", "off"], quick.CUT_DELAY)
    assert ran == [["nmcli", "radio", "wifi", "on"]]

    radio["v"] = "disabled"
    assert device.wifi_power("off") == "Wi-Fi already off."  # no confirm needed when nothing changes
    with pytest.raises(ToolError, match="on or off"):
        device.wifi_power("maybe")


def test_caffeine_mode(monkeypatch, tmp_path):
    from rose.tools import device

    keys = {"user-enabled": "false", "cli-toggle": "false"}

    def fake_gset(schema, key, value=None):
        if value is None:
            return keys[key]
        keys[key] = value
        if key == "cli-toggle":  # the extension flips itself when this key changes
            keys["user-enabled"] = "false" if keys["user-enabled"] == "true" else "true"
        return value

    monkeypatch.setattr(quick, "CAFFEINE_SCHEMAS", tmp_path)
    monkeypatch.setattr(quick, "_gset", fake_gset)

    assert device.caffeine_mode("on").startswith("Caffeine on")
    assert keys["user-enabled"] == "true"
    assert device.caffeine_mode("on") == "Caffeine already on."
    assert device.caffeine_mode("off") == "Caffeine off."
    assert keys["user-enabled"] == "false"
    with pytest.raises(ToolError, match="on or off"):
        device.caffeine_mode("maybe")

    monkeypatch.setattr(quick, "CAFFEINE_SCHEMAS", tmp_path / "missing")
    with pytest.raises(ToolError, match="isn't installed"):
        device.caffeine_mode("on")
