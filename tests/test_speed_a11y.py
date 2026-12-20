"""Electron/Chromium accessibility: launch switch, .desktop parsing, doctor."""

from __future__ import annotations

from pathlib import Path

import pytest

from rose.tools import a11y, apps, projects


@pytest.fixture
def a11y_on(monkeypatch):
    monkeypatch.setattr(a11y, "enabled", lambda: True)


def _fake_chromium(tmp_path: Path) -> Path:
    d = tmp_path / "app"
    d.mkdir()
    exe = d / "someapp"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (d / "v8_context_snapshot.bin").write_bytes(b"")
    return exe


def test_detects_chromium_by_marker_files(tmp_path):
    exe = _fake_chromium(tmp_path)
    assert a11y.is_chromium([str(exe)])
    plain = tmp_path / "plain"
    plain.write_text("")
    assert not a11y.is_chromium([str(plain)], "Text Editor")


def test_detects_by_name_and_skips_env_prefix():
    assert a11y.is_chromium(["env", "FOO=1", "/usr/bin/slack"], "")
    assert a11y.is_chromium(["/usr/bin/brave-browser-stable"])
    assert not a11y.is_chromium(["/usr/bin/gnome-calculator"], "Calculator")


def test_launch_adds_switch_and_env_once(a11y_on):
    cmd, env = a11y.chromium_launch(["/usr/bin/brave-browser-stable", a11y.FLAG])
    assert cmd.count(a11y.FLAG) == 1 and env == {"ACCESSIBILITY_ENABLED": "1"}
    cmd, env = a11y.chromium_launch(["/usr/bin/gnome-calculator"], "Calculator")
    assert cmd == ["/usr/bin/gnome-calculator"] and env == {}


def test_launch_respects_config_off(monkeypatch):
    monkeypatch.setattr(a11y, "enabled", lambda: False)
    assert a11y.chromium_launch(["/usr/bin/code"], "code") == (["/usr/bin/code"], {})


def test_desktop_exec_drops_field_codes(tmp_path):
    f = tmp_path / "x.desktop"
    f.write_text("[Desktop Entry]\nType=Application\nName=X\n"
                 "Exec=/usr/bin/flatpak run --command=brave com.brave.Browser @@u %U @@\n")
    assert a11y.desktop_exec(f) == ["/usr/bin/flatpak", "run", "--command=brave", "com.brave.Browser"]
    bad = tmp_path / "bad.desktop"
    bad.write_text("not a desktop file")
    assert a11y.desktop_exec(bad) is None


def test_open_app_launches_chromium_with_switch(tmp_path, monkeypatch, a11y_on):
    exe = _fake_chromium(tmp_path)
    d = tmp_path / "apps"
    d.mkdir()
    (d / "myel.desktop").write_text(f"[Desktop Entry]\nType=Application\nName=My Electron\nExec={exe} %U\n")
    (d / "calc.desktop").write_text("[Desktop Entry]\nType=Application\nName=Calc\nExec=/usr/bin/gnome-calculator\n")
    monkeypatch.setattr(apps, "_APP_DIRS", [d])
    apps._apps_cache["key"] = None
    calls = []
    monkeypatch.setattr(apps, "launch_detached", lambda cmd, **kw: calls.append((cmd, kw)))
    monkeypatch.setattr(apps, "require", lambda *a: "/usr/bin/gtk-launch")
    assert "accessibility on" in apps.open_app("My Electron")
    assert calls[-1][0] == [str(exe), a11y.FLAG]
    assert calls[-1][1]["env_extra"] == {"ACCESSIBILITY_ENABLED": "1"}
    apps.open_app("calc")
    assert calls[-1][0] == ["gtk-launch", "calc"]  # not Chromium: unchanged path
    apps._apps_cache["key"] = None


def test_open_in_code_passes_switch(tmp_path, monkeypatch, a11y_on):
    calls = []
    monkeypatch.setattr(projects.shutil, "which", lambda n: "/usr/bin/code")
    monkeypatch.setattr(projects, "launch_detached", lambda cmd, **kw: calls.append((cmd, kw)))
    projects.open_in_code(tmp_path)
    cmd, kw = calls[0]
    assert cmd == ["/usr/bin/code", a11y.FLAG, str(tmp_path)]
    assert kw["env_extra"]["ACCESSIBILITY_ENABLED"] == "1"


def test_launch_detached_merges_env(monkeypatch):
    from rose import common
    seen = {}

    class P:
        def __init__(self, cmd, **kw):
            seen.update(kw["env"])
    monkeypatch.setattr(common.subprocess, "Popen", P)
    monkeypatch.setenv("ROSE_NO_SCOPE", "1")
    common.launch_detached(["true"], env_extra={"ACCESSIBILITY_ENABLED": "1"})
    assert seen["ACCESSIBILITY_ENABLED"] == "1"


def test_classify_and_doctor(monkeypatch):
    census = [{"app": "gsd-power", "pid": 1, "windows": 0, "nodes": 1},
              {"app": "electron", "pid": 11, "windows": 1, "nodes": 2},
              {"app": "code", "pid": 12, "windows": 1, "nodes": 40},
              {"app": "game", "pid": 13, "windows": 1, "nodes": 3}]
    res = a11y.classify(census)
    assert [r["app"] for r in res["empty"]] == ["electron", "game"]
    assert [r["app"] for r in res["ok"]] == ["code"]

    from rose.tools import ui
    monkeypatch.setattr(ui, "_call", lambda req, timeout=20: {"apps": census})
    info = {11: {"cmd": "/opt/x/electron /app", "flag": False, "env": False},
            13: {"cmd": "/usr/games/game", "flag": False, "env": False}}
    monkeypatch.setattr(a11y, "_proc_info", lambda pid: info[pid])
    out = a11y.a11y_doctor()
    by = {r["app"]: r for r in out["empty"]}
    assert "started without" in by["electron"]["fix"]
    assert "no accessibility support" in by["game"]["fix"]
    assert "2 app(s) with an empty tree" in out["summary"]


def test_doctor_registered_read_only_and_untrusted():
    from rose import guard, server
    names = [fn.__name__ for fn, _ in server._tool_table(include_optional=False)]
    assert "a11y_doctor" in names and "a11y_doctor" in guard.UNTRUSTED_TOOLS
