from rose.tools import screenshot

XRANDR_CURRENT = """\
Screen 0: minimum 320 x 200, current 3840 x 1080, maximum 16384 x 16384
eDP-1 connected 1920x1080+1920+0 (normal left inverted right x axis y axis) 344mm x 194mm
   1920x1080     60.02*+
HDMI-1 connected primary 1920x1080+0+0 (normal left inverted right x axis y axis) 477mm x 268mm
   1920x1080     60.00*+
DP-1 disconnected (normal left inverted right x axis y axis)
DP-2 connected (normal left inverted right x axis y axis)
"""


def test_parse_xrandr_current_primary_first_skips_inactive():
    assert screenshot._parse_xrandr_current(XRANDR_CURRENT) == [
        {"index": 0, "name": "HDMI-1", "x": 0, "y": 0, "width": 1920, "height": 1080, "primary": True},
        {"index": 1, "name": "eDP-1", "x": 1920, "y": 0, "width": 1920, "height": 1080, "primary": False},
    ]


def test_monitors_never_asks_xrandr_to_reprobe(monkeypatch):
    calls = []
    monkeypatch.setattr(screenshot, "session_type", lambda: "x11")
    monkeypatch.setattr(screenshot.shutil, "which", lambda _: "/usr/bin/xrandr")
    monkeypatch.setattr(screenshot, "run", lambda cmd, **_: calls.append(cmd) or XRANDR_CURRENT.encode())
    screenshot._mon_cache.update(at=0.0, mons=None)
    assert [m["name"] for m in screenshot.monitors()] == ["HDMI-1", "eDP-1"]
    assert calls == [["xrandr", "--current"]]
