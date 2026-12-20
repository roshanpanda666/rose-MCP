"""Phone Jarvis: Portal's accessibility service on/off over ADB, reads only while on, idle auto-off."""

from __future__ import annotations

import json
import time

import pytest

from rose import jarvis
from rose.common import ToolError
from rose.tools import phone_actions as A
from rose.tools import phone_jarvis as PJ

KDE = "org.kde.kdeconnect_tp/org.kde.kdeconnect.KdeConnectAccessibilityService"
TREE = {"className": "android.widget.FrameLayout", "text": "", "contentDescription": "", "resourceId": "",
        "packageName": "com.android.settings", "isClickable": False, "isVisibleToUser": True,
        "boundsInScreen": {"left": 0, "top": 0, "right": 1084, "bottom": 2412},
        "children": [
            {"className": "android.widget.TextView", "text": "Wi-Fi", "contentDescription": "",
             "resourceId": "android:id/title", "packageName": "com.android.settings", "isClickable": True,
             "isVisibleToUser": True, "boundsInScreen": {"left": 0, "top": 300, "right": 1084, "bottom": 400}},
            {"className": "android.widget.ImageView", "text": "", "contentDescription": "Search",
             "resourceId": "", "packageName": "com.android.settings", "isClickable": True,
             "isVisibleToUser": True, "boundsInScreen": {"left": 900, "top": 100, "right": 1000, "bottom": 200}},
            {"className": "android.widget.TextView", "text": "Hidden", "contentDescription": "", "resourceId": "",
             "packageName": "x", "isClickable": False, "isVisibleToUser": False,
             "boundsInScreen": {"left": 0, "top": 0, "right": 10, "bottom": 10}},
        ]}


class FakePhone:
    def __init__(self, services=(KDE,), installed=True, service_starts=True):
        self.services = list(services)
        self.installed = installed
        self.service_starts = service_starts
        self.calls: list[tuple] = []
        self.tree = TREE
        self.reachable = True

    def shell(self, *a, **k):
        if not self.reachable:
            raise ToolError("The phone isn't connected.")
        self.calls.append(a)
        if a[:4] == ("settings", "get", "secure", "enabled_accessibility_services"):
            return ":".join(self.services) or "null"
        if a[:4] == ("settings", "put", "secure", "enabled_accessibility_services"):
            self.services = a[4].split(":")
            return ""
        if a[:4] == ("settings", "delete", "secure", "enabled_accessibility_services"):
            self.services = []
            return ""
        if a[:2] == ("pm", "path"):
            return "package:/data/app/base.apk" if self.installed else ""
        if a[:2] == ("content", "query"):
            on = PJ.SERVICE in self.services and self.service_starts
            uri = a[3]
            if not on:
                return 'Row: 0 result={"status":"error","error":"Accessibility service not available"}'
            if uri.endswith("/ping"):
                return 'Row: 0 result={"status":"success","result":"pong"}'
            if uri.endswith("/a11y_tree_full"):
                return "Row: 0 result=" + json.dumps({"status": "success", "result": json.dumps(self.tree)})
        return ""


@pytest.fixture
def fp(monkeypatch, tmp_path):
    f = FakePhone()
    monkeypatch.setattr(PJ, "STATE", tmp_path / "phone_jarvis.json")
    monkeypatch.setattr(PJ.phone, "_shell", f.shell)
    monkeypatch.setattr(PJ.time, "sleep", lambda s: None)
    return f


def test_start_adds_portal_keeps_other_services_and_locks_servers(fp):
    out = jarvis.jarvis_start(device="phone")
    assert out["phone_jarvis"] == "on"
    assert fp.services == [KDE, PJ.SERVICE]
    inserts = [c[3] for c in fp.calls if c[:2] == ("content", "insert")]
    assert f"{PJ.URI}/toggle_socket_server" in inserts and f"{PJ.URI}/toggle_websocket_server" in inserts
    for c in fp.calls:
        if c[:2] == ("content", "insert") and "toggle_" in c[3]:
            assert "enabled:b:false" in c  # servers only ever switched OFF
    assert PJ.is_on()


def test_stop_removes_only_portal(fp):
    PJ.start()
    assert "off" in jarvis.jarvis_stop(device="phone")
    assert fp.services == [KDE]
    assert not PJ.is_on()


def test_stop_when_portal_was_the_only_service_deletes_setting(fp):
    fp.services = []
    PJ.start()
    PJ.stop()
    assert fp.services == []
    assert ("settings", "delete", "secure", "enabled_accessibility_services") in fp.calls


def test_not_installed_refuses_and_changes_nothing(fp):
    fp.installed = False
    with pytest.raises(ToolError, match="isn't installed"):
        PJ.start()
    assert fp.services == [KDE] and not PJ.is_on()


def test_service_that_never_starts_is_switched_back_off(fp, monkeypatch):
    fp.service_starts = False
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(PJ.time, "monotonic", lambda: next(clock))
    with pytest.raises(ToolError, match="didn't start"):
        PJ.start()
    assert fp.services == [KDE] and not PJ.is_on()


def test_reads_use_portal_only_while_on(fp, monkeypatch):
    dumps = []
    monkeypatch.setattr(A.phone, "_adb", lambda *a, **k: dumps.append(a) or (
        '<?xml version="1.0"?><hierarchy><node text="Old" content-desc="" resource-id="" class="a.B" '
        'clickable="false" package="p" bounds="[0,0][10,10]"/></hierarchy>'))
    assert [n["text"] for n in A._ui()] == ["Old"]  # off: uiautomator, Portal never queried
    assert not any(c[:2] == ("content", "query") for c in fp.calls)
    PJ.start()
    dumps.clear()
    nodes = A._ui()
    assert not dumps
    labels = {(n["text"] or n["desc"]): n for n in nodes if n["text"] or n["desc"]}
    assert set(labels) == {"Wi-Fi", "Search"}  # invisible node dropped
    assert labels["Wi-Fi"]["clickable"] and labels["Wi-Fi"]["x"] == 542 and labels["Wi-Fi"]["y"] == 350
    assert labels["Wi-Fi"]["id"] == "android:id/title" and labels["Wi-Fi"]["cls"] == "TextView"
    PJ.stop()
    assert [n["text"] for n in A._ui()] == ["Old"] and dumps


def test_portal_enabled_outside_rose_is_not_used(fp, monkeypatch):
    fp.services = [KDE, PJ.SERVICE]  # on in Android, but phone Jarvis is off in ROSE
    assert PJ.read_nodes() is None
    assert not any(c[:2] == ("content", "query") for c in fp.calls)


def test_portal_error_falls_back_to_uiautomator(fp):
    PJ.start()
    fp.services = [KDE]  # e.g. Android killed the service
    assert PJ.read_nodes() is None


def test_empty_tree_reads_with_ocr(fp, monkeypatch):
    PJ.start()
    fp.tree = {**TREE, "children": []}
    monkeypatch.setattr(PJ, "_ocr_nodes", lambda: [{"text": "Level 3", "desc": "", "id": "", "cls": "OCR",
                                                     "clickable": False, "pkg": "", "x": 5, "y": 5, "x1": 0, "x2": 10}])
    assert [n["text"] for n in PJ.read_nodes() if n["text"]] == ["Level 3"]


def test_idle_auto_off(fp, monkeypatch):
    PJ.start()
    PJ.idle_tick()
    assert PJ.is_on()
    later = time.time() + PJ.IDLE_OFF_S + 1
    monkeypatch.setattr(PJ.time, "time", lambda: later)
    PJ.idle_tick()
    assert not PJ.is_on() and fp.services == [KDE]


def test_stop_while_offline_retries_from_watch(fp):
    PJ.start()
    fp.reachable = False
    assert "couldn't be reached" in PJ.stop()
    assert not PJ.is_on() and PJ._state()["pending_off"]
    fp.reachable = True
    PJ.idle_tick()
    assert fp.services == [KDE] and not PJ._state()["pending_off"]


def test_laptop_is_default_and_bad_device_refused(fp, monkeypatch):
    monkeypatch.setattr(jarvis, "start", lambda source, monitor=None: {"source": source})
    assert jarvis.jarvis_start() == {"source": "chat"}
    with pytest.raises(ToolError, match="device"):
        jarvis.jarvis_start(device="watch")
    assert fp.calls == []


def test_phone_jarvis_does_not_count_as_laptop_session(fp, monkeypatch):
    monkeypatch.setattr(jarvis, "status", lambda: {"running": False})
    jarvis._session_cache[:] = [0.0, False]
    PJ.start()
    assert not jarvis.session_active(max_age=0)  # approvals: no routine-free mode from phone Jarvis
