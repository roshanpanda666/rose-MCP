import json

from rose.tools import browser


def _setup(tmp_path, monkeypatch, enabled, prefs=None):
    monkeypatch.setattr(browser, "PROFILE", tmp_path)
    monkeypatch.setattr(browser, "load_config", lambda: {"browser_auto_grant_permissions": enabled})
    if prefs is not None:
        (tmp_path / "Default").mkdir(parents=True, exist_ok=True)
        (tmp_path / "Default" / "Preferences").write_text(json.dumps(prefs))


def _values(tmp_path):
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    return prefs["profile"]["default_content_setting_values"]


def _start(monkeypatch):
    launched = []
    state = {"up": False}
    monkeypatch.setattr(browser, "_binary", lambda: "chrome")
    monkeypatch.setattr(browser, "_running", lambda: state["up"])

    def launch(cmd, name):
        launched.append(cmd)
        state["up"] = True

    monkeypatch.setattr(browser, "launch_detached", launch)
    return launched


def test_off_by_default_changes_nothing(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, False, {"profile": {"default_content_setting_values": {"geolocation": 2}}})
    launched = _start(monkeypatch)
    msg = browser.browser_start()
    assert "Auto-approve" not in msg
    assert "--use-fake-ui-for-media-stream" not in launched[0]
    assert _values(tmp_path) == {"geolocation": 2}


def test_on_grants_every_permission_and_media_flag(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True, {"profile": {"default_content_setting_values": {"geolocation": 2}},
                                         "other": "kept"})
    launched = _start(monkeypatch)
    msg = browser.browser_start()
    assert "Auto-approve is ON" in msg
    assert "--use-fake-ui-for-media-stream" in launched[0]
    vals = _values(tmp_path)
    assert all(vals[k] == 1 for k in browser.AUTO_GRANT)
    assert json.loads((tmp_path / "Default" / "Preferences").read_text())["other"] == "kept"


def test_turning_off_restores_earlier_values(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True, {"profile": {"default_content_setting_values": {"geolocation": 2, "cookies": 1}}})
    browser._apply_auto_grant(True)
    browser._apply_auto_grant(True)  # idempotent: must not overwrite the backup with granted values
    browser._apply_auto_grant(False)
    assert _values(tmp_path) == {"geolocation": 2, "cookies": 1}
    assert not (tmp_path / browser.AUTO_GRANT_BACKUP).exists()


def test_fresh_profile(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True)
    browser._apply_auto_grant(True)
    assert _values(tmp_path)["media_stream_camera"] == 1
    browser._apply_auto_grant(False)
    assert _values(tmp_path) == {}


def test_status_notes_pending_change(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, True)
    monkeypatch.setattr(browser, "_running", lambda: True)
    monkeypatch.setattr(browser, "browser_tabs", lambda: [])
    st = browser.browser_status()
    assert st["auto_grant_permissions"] is False and "note" in st
