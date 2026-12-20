"""Phone device controls: volume maths, network-cut confirm gates, status parsing, call-state guards."""

from __future__ import annotations

import pytest

from rose.common import ToolError
from rose.tools import phone_control as C


@pytest.fixture
def ph(monkeypatch):
    calls = []
    state = {"vol": 7, "call": "0", "adb": ""}

    def shell(*a, **k):
        calls.append(a)
        if a[:3] == ("cmd", "media_session", "volume") and "--get" in a:
            return f"volume is {state['vol']} in range [0..15]"
        if a[:2] == ("wm", "size"):
            return "Physical size: 1080x2400"
        return ""

    def adb(*a, **k):
        if a[-1].startswith("dumpsys telephony.registry"):
            return f"mCallState={state['call']}"
        return state["adb"]

    monkeypatch.setattr(C.phone, "_shell", shell)
    monkeypatch.setattr(C.phone, "_adb", adb)
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    C._premute.clear()
    return calls, state


def _sets(calls):
    return [c[-1] for c in calls if "--set" in c]


def test_volume(ph):
    calls, state = ph
    assert "7/15" in C.phone_volume("get")
    assert "9/15" in C.phone_volume("up", steps=2)
    assert "15/15" in C.phone_volume("up", steps=20)
    assert "0/15" in C.phone_volume("set", level=0)
    assert _sets(calls)[-1] == "0"
    C.phone_volume("set", level=50)
    assert _sets(calls)[-1] == "8"
    with pytest.raises(ToolError, match="level 0-100"):
        C.phone_volume("set", level=150)
    assert "muted" in C.phone_volume("mute")
    state["vol"] = 0
    C.phone_volume("unmute")
    assert _sets(calls)[-1] == "7"
    C.phone_volume("up", stream="ring")
    assert calls[-1][calls[-1].index("--stream") + 1] == "2"


def test_volume_fallback_keys_on_old_android(ph, monkeypatch):
    calls, _ = ph
    monkeypatch.setattr(C, "_vol_get", lambda s: (_ for _ in ()).throw(ToolError("old")))
    assert "2x" in C.phone_volume("down", steps=2)
    assert calls[-1] == ("input", "keyevent", "KEYCODE_VOLUME_DOWN")


def test_media(ph):
    calls, _ = ph
    C.phone_media("next")
    assert calls[-1] == ("input", "keyevent", "KEYCODE_MEDIA_NEXT")


def test_settings_network_cut_needs_confirm(ph):
    calls, _ = ph
    for setting, value in (("wifi", "off"), ("airplane", "on"), ("mobile_data", "off")):
        with pytest.raises(ToolError, match="confirm=true"):
            C.phone_setting(setting, value)
    assert not calls
    assert "Wi-Fi turned off" in C.phone_setting("wifi", "off", confirm=True)
    assert calls[-1] == ("cmd", "wifi", "set-wifi-enabled", "disabled")
    C.phone_setting("wifi", "on")
    C.phone_setting("dnd", "on")
    assert calls[-1] == ("cmd", "notification", "set_dnd", "priority")
    C.phone_setting("brightness", "50%")
    assert calls[-1][-1] == "127"
    C.phone_setting("screen_timeout", "60")
    assert calls[-1][-1] == "60000"
    with pytest.raises(ToolError, match="'on', 'off' or 'toggle'"):
        C.phone_setting("bluetooth", "maybe")


def test_status_parsing(ph):
    _, state = ph
    state["adb"] = """@@battery
Current Battery Service state:
  AC powered: false
  USB powered: true
  status: 2
  level: 81
  temperature: 312
@@power
  mWakefulness=Awake
@@lock
  isKeyguardShowing=false
@@focus
  mCurrentFocus=Window{1a u0 com.whatsapp/com.whatsapp.HomeActivity}
@@wifi
  mWifiInfo SSID: "HomeNet", BSSID: aa:bb
@@call
  mCallState=0
@@s_wifi_on
1
@@s_zen_mode
0
@@s_screen_brightness
128
@@s_screen_brightness_mode
0
@@v_media
volume is 5 in range [0..15]
@@storage
/dev/block/dm-5  110G  60G  50G  55% /data
"""
    s = C.phone_status()
    assert s["battery"] == {"level": 81, "state": "charging", "plugged": "usb", "temp_c": 31.2}
    assert s["screen_on"] and not s["locked"]
    assert s["foreground_app"] == "com.whatsapp"
    assert s["wifi_network"] == "HomeNet" and s["wifi"] is True and s["dnd"] is False
    assert s["brightness"] == "50%" and s["volume"] == {"media": "5/15"}
    assert s["storage"]["free"] == "50G" and s["call"] == "idle"


def test_call_control_guards(ph):
    calls, state = ph
    with pytest.raises(ToolError, match="No call to end"):
        C.phone_call_control("end")
    with pytest.raises(ToolError, match="No incoming call"):
        C.phone_call_control("answer")
    state["call"] = "1"
    assert "Answered" in C.phone_call_control("answer")
    assert calls[-1] == ("input", "keyevent", "KEYCODE_CALL")
    assert "Rejected" in C.phone_call_control("reject")
    assert calls[-1] == ("input", "keyevent", "KEYCODE_ENDCALL")


def test_alarm_and_timer(ph):
    calls, _ = ph
    assert "19:30" in C.phone_alarm("7:30 pm", label="gym")
    a = calls[-1]
    assert a[:4] == ("am", "start", "-a", "android.intent.action.SET_ALARM")
    assert a[a.index("android.intent.extra.alarm.HOUR") + 1] == "19" and "gym" in a
    assert "10 min" in C.phone_alarm(timer_minutes=10)
    assert "600" in calls[-1]
    with pytest.raises(ToolError):
        C.phone_alarm("25:00")


def test_open_url_and_scroll(ph):
    calls, _ = ph
    with pytest.raises(ToolError, match="http"):
        C.phone_open_url("javascript:alert(1)")
    C.phone_open_url("https://youtube.com/watch?v=x")
    assert calls[-1][-1] == "https://youtube.com/watch?v=x"
    C.phone_scroll("down")
    assert calls[-1] == ("input", "swipe", "540", "1800", "540", "600", "300")


def test_notifications(ph):
    calls, state = ph
    state["adb"] = """  NotificationRecord(0x0abc: pkg=com.whatsapp user=UserHandle{0} id=1)
        android.title=String (Rahul)
        android.text=String (on my way)
  NotificationRecord(0x0def: pkg=android user=UserHandle{0} id=2)
        android.title=String (USB debugging connected)
"""
    assert C.phone_notifications("list") == [{"app": "com.whatsapp", "title": "Rahul", "text": "on my way"}]
    with pytest.raises(ToolError, match="confirm=true"):
        C.phone_notifications("clear_all")
    C.phone_notifications("quick_settings")
    assert calls[-1] == ("cmd", "statusbar", "expand-settings")


# ---------------- expanded quick settings ----------------

@pytest.fixture
def qs(monkeypatch):
    """Fake phone for quick settings: shell answers, RoseCtl answers and every command sent."""
    calls, ctl = [], []
    st = {"torch": "turned off", "ringer": "NORMAL", "rot": "0", "night": "no", "nfc": "off", "ap": "off",
          "bright": "128", "data": "1", "ctl_out": None}

    def shell(*a, **k):
        calls.append(a)
        cmd = " ".join(a)
        if a[:2] == ("cmd", "audio") and a[2] == "set-ringer-mode":
            st["ringer"] = a[3]
        if "media.camera" in cmd:
            return f"12-18 21:56:15 : Torch for camera id 0 {st['torch']} for client PID 678"
        if "mode (internal)" in cmd:
            return f"- mode (internal) = {st['ringer']}"
        if "accelerometer_rotation" in cmd and "get" in cmd:
            return st["rot"]
        if cmd == "cmd uimode night":
            return f"Night mode: {st['night']}"
        if "screen_brightness" in cmd and "get" in cmd:
            return st["bright"]
        if "mobile_data" in cmd and "get" in cmd:
            return st["data"]
        return ""

    def fake_ctl(*a):
        ctl.append(a)
        if st["ctl_out"]:
            raise ToolError(st["ctl_out"])
        what, op = a
        if what == "torch":
            st["torch"] = f"turned {op}"
            return f"torch {op} 0"
        if op != "state":
            st["nfc" if what == "nfc" else "ap"] = op
        return f"{what} {st['nfc' if what == 'nfc' else 'ap']}"

    monkeypatch.setattr(C.phone, "_shell", shell)
    monkeypatch.setattr(C, "_sh", lambda script: shell(script))
    monkeypatch.setattr(C, "_ctl", fake_ctl)
    monkeypatch.setattr(C, "_torch_hold", lambda: fake_ctl("torch", "on"))  # the detached holder, seen as "on"
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    return calls, ctl, st


def test_flashlight_uses_helper_not_tile(qs):
    calls, ctl, st = qs
    assert "flashlight turned on" in C.phone_setting("flashlight", "on")
    assert ctl[-1] == ("torch", "on")
    assert "turned off" in C.phone_setting("torch", "off")
    assert ctl[-1] == ("torch", "off")
    assert any(C.TORCH_KILL in c for c in calls)  # off stops the holder that keeps it lit
    assert not any("expand-settings" in c for c in calls)
    C.phone_setting("torch", "toggle")  # off -> on, read from the camera service log
    assert ctl[-1] == ("torch", "on")


def test_flashlight_falls_back_to_tile(qs, monkeypatch):
    _, _, st = qs
    st["ctl_out"] = "camera 0: busy"  # a transient error never triggers the slow tile path
    monkeypatch.setattr(C, "_tile_flashlight", lambda on: pytest.fail("tile tried"))
    with pytest.raises(ToolError, match="busy"):
        C.phone_setting("flashlight", "on")
    st["ctl_out"] = "SecurityException: no"
    monkeypatch.setattr(C, "_tile_flashlight", lambda on: False)
    with pytest.raises(ToolError, match="Couldn't switch the flashlight"):
        C.phone_setting("flashlight", "on")
    monkeypatch.setattr(C, "_tile_flashlight", lambda on: True)
    assert "turned on" in C.phone_setting("flashlight", "on")


def test_ringer_modes(qs):
    calls, _, st = qs
    assert "vibrate" in C.phone_setting("ringer", "vibrate")
    assert ("cmd", "audio", "set-ringer-mode", "VIBRATE") in calls
    assert "silent" in C.phone_setting("ringer", "silent")
    assert "normal" in C.phone_setting("ringer", "normal")
    with pytest.raises(ToolError, match="normal, vibrate or silent"):
        C.phone_setting("ringer", "loud")


def test_ringer_readback_catches_refusal(qs, monkeypatch):
    calls, _, st = qs
    monkeypatch.setattr(C, "_ringer_mode", lambda: "VIBRATE")
    with pytest.raises(ToolError, match="kept its ringer on vibrate"):
        C.phone_setting("ringer", "silent")


def test_nfc_dark_mode_rotation(qs):
    calls, ctl, st = qs
    assert "NFC turned on" in C.phone_setting("nfc", "on")
    assert ctl[-1] == ("nfc", "on")
    C.phone_setting("nfc", "toggle")
    assert ctl[-1] == ("nfc", "off")
    C.phone_setting("dark_mode", "on")
    assert calls[-1] == ("cmd", "uimode", "night", "yes")
    assert "automatic" in C.phone_setting("dark_mode", "auto")
    st["rot"] = "1"
    assert "auto rotate turned off" in C.phone_setting("auto_rotate", "toggle")
    assert calls[-1][-1] == "0"


def test_hotspot_on_needs_confirm(qs):
    _, ctl, _ = qs
    with pytest.raises(ToolError, match="confirm=true"):
        C.phone_setting("hotspot", "on")
    assert not ctl
    assert "hotspot turned on" in C.phone_setting("hotspot", "on", confirm=True)
    assert "hotspot turned off" in C.phone_setting("hotspot", "off")  # turning it off never cuts the link


def test_toggle_still_gated(qs):
    """A toggle that resolves to a link-cutting change still needs confirm."""
    _, _, st = qs
    st["data"] = "1"
    with pytest.raises(ToolError, match="confirm=true"):
        C.phone_setting("mobile_data", "toggle")


def test_brightness_relative(qs):
    calls, _, st = qs
    st["bright"] = "128"  # ~50 %
    assert "65%" in C.phone_setting("brightness", "up")
    assert "100%" in C.phone_setting("brightness", "max")
    assert calls[-1][-1] == "255"
    C.phone_setting("brightness", "min")
    assert calls[-1][-1] == "1"


def test_volume_max(ph):
    calls, _ = ph
    assert "15/15" in C.phone_volume("max")


def test_alarm_next_and_dismiss(ph, monkeypatch):
    calls, _ = ph
    import datetime as dt
    t = int(dt.datetime(2030, 1, 2, 7, 30).timestamp() * 1000)
    monkeypatch.setattr(C, "_sh", lambda *a, **k: (calls.append(a), (
        "  Next alarm clock information: \n    user:0 pendingSend:false time:%d = 2030-01-02 07:30:00 = +1d" % t))[1])
    assert "07:30" in C.phone_alarm(action="next")
    monkeypatch.setattr(C, "_sh", lambda *a, **k: (calls.append(a), "  Next alarm clock information: \n  ")[1])
    assert "No alarm" in C.phone_alarm(action="next")
    monkeypatch.setattr(C.phone, "_shell", lambda *a, **k: (calls.append(a), "")[1])
    C.phone_alarm(action="dismiss")
    assert calls[-1][-1] == "android.intent.action.DISMISS_ALARM"


def test_ctl_pushes_helper_once(monkeypatch):
    sent = []
    answers = iter(["NOFILE", "OK torch on 0"])

    def adb(*a, **k):
        sent.append(a)
        return "" if a[0] == "push" else next(answers)

    monkeypatch.setattr(C.phone, "_adb", adb)
    monkeypatch.setattr(C, "_ctl_remote", None)
    assert C._ctl("torch", "on") == "torch on 0"
    assert [a[0] for a in sent] == ["shell", "push", "shell"]
    assert sent[1][1].endswith("rose-ctl.dex") and "/data/local/tmp/rose-ctl-" in sent[1][2]
    monkeypatch.setattr(C.phone, "_adb", lambda *a, **k: "ERR SecurityException: denied")
    with pytest.raises(ToolError, match="SecurityException"):
        C._ctl("nfc", "on")


def test_torch_hold_starts_detached_holder(monkeypatch):
    """A one-shot `torch on` only blinks (the camera service drops the torch when its client exits), so "on"
    starts a detached `RoseCtl torch hold` and waits for its OK line."""
    sent = []
    monkeypatch.setattr(C, "_ctl_shell", lambda script: sent.append(script) or "")
    logs = iter(["", "OK torch on 0"])
    monkeypatch.setattr(C, "_sh", lambda script: next(logs) if script.startswith("cat ") else "")
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    C._torch_hold()
    assert "nohup app_process" in sent[0] and "RoseCtl torch hold" in sent[0] and "2>&1 & else" in sent[0]
    assert f"--nice-name={C.TORCH_PROC}" in sent[0] and C.TORCH_KILL in sent[0]


def test_torch_hold_reports_refusal(monkeypatch):
    monkeypatch.setattr(C, "_ctl_shell", lambda script: "")
    monkeypatch.setattr(C, "_sh", lambda script: "ERR SecurityException: nope" if script.startswith("cat ") else "")
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    with pytest.raises(ToolError, match="SecurityException"):
        C._torch_hold()


def test_flashlight_sos_plays_one_pattern(qs, monkeypatch):
    calls, ctl, st = qs
    seen = []
    monkeypatch.setattr(C, "_ctl", lambda *a, **k: seen.append((a, k)) or "torch pattern 35")
    assert "SOS" in C.phone_setting("flashlight", "sos")
    (args, kw), = seen
    assert args[:2] == ("torch", "pattern")
    ms = [int(x) for x in args[2].split(",")]
    assert ms == C.SOS_PATTERN and len(ms) == 35 and len(ms) % 2  # ends on an "on" step; the helper turns it off
    assert ms[:6] == [250, 250, 250, 250, 250, 750] and ms[6] == 750  # S, letter gap, dash
    assert kw["timeout"] > sum(ms) / 1000  # adb must outlast the ~15 s pattern
    assert any(C.TORCH_KILL in c for c in calls)



def test_display_text(ph):
    import base64
    calls, _ = ph
    with pytest.raises(ToolError):
        C.phone_display("  ")
    with pytest.raises(ToolError, match="colour"):
        C.phone_display("hi", color="red;}<script>")
    assert "Hello <b>" in C.phone_display("Hello <b>")
    a = calls[-1]
    assert a[:3] == ("am", "start", "-n") and "chrome" in a[3]
    page = base64.b64decode(a[-1].split(",", 1)[1]).decode()
    assert "Hello &lt;b&gt;" in page and "<b>" not in page
