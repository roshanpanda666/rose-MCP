"""The Claude desktop app's plan usage (Settings > Usage) in one tool call.

Done by hand it takes 6-8 calls (open the app, OCR, click the profile button, click Settings, click Usage, OCR
again) and ~5k tokens of screen text. claude_usage does the same clicks itself, each aimed by OCR of the Claude
window (never guessed pixels), and returns only the usage lines: session and weekly percentages and reset times.
"""

from __future__ import annotations

import re
import time

from rose.common import ToolError, run

APP_ID = "com.anthropic.Claude"
OPEN_WAIT_S = 20.0
# The profile button at the bottom of the sidebar reads "<name> <plan>"; OCR often joins them ("name - Pro").
PLAN_RE = re.compile(r"\b(free|pro|max|team|enterprise)(\s+plan)?\s*$", re.I)
# Lines worth returning from the usage page: numbers, limits, reset times and the section names.
USAGE_RE = re.compile(r"\d|\b(session|weekly|week|limits?|resets?|used|models?|opus|sonnet|haiku|extra usage|"
                      r"plan)\b", re.I)
SKIP_RE = re.compile(r"\b(learn more|upgrade|get more|buy|contact sales)\b", re.I)
MAX_LINES = 30


def _claude_window() -> dict | None:
    from rose.tools import apps

    for w in apps.list_windows():
        app = (w.get("app") or "").lower()
        if "claude" in app and not any(x in app for x in ("code", "brave", "chrome", "firefox")):
            return w
    return None


def _wait_window() -> dict:
    from rose.tools import apps

    w = _claude_window()
    if w is not None:
        return w
    apps.open_app(APP_ID)
    end = time.monotonic() + OPEN_WAIT_S
    while time.monotonic() < end:
        time.sleep(0.5)
        w = _claude_window()
        if w is not None:
            time.sleep(2.0)  # the page inside loads after the window appears
            return w
    raise ToolError("The Claude desktop app didn't open a window (is it installed? list_apps).")


def _click(x: int, y: int, settle: float = 1.0) -> None:
    from rose.tools import input as inp

    inp._move(x, y)
    run(["xdotool", "click", "1"])
    time.sleep(settle)


def _phrases() -> list[dict]:
    from rose.tools import pointer

    return pointer.ocr_phrases("active_window")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _pick(phrases: list[dict], word: str) -> list[dict]:
    """Phrases that are exactly `word` (a menu item or nav entry, not a sentence containing it)."""
    return [p for p in phrases if _words(p["text"]) == [word]]


def usage_lines(text: str) -> list[str]:
    """The usage numbers from the page text: lines with digits, limits, reset times or section names."""
    lines = []
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if line and USAGE_RE.search(line) and not SKIP_RE.search(line) and line not in lines:
            lines.append(line[:120])
    return lines[:MAX_LINES]


def _page_text() -> str:
    from rose.tools import screenshot

    text = screenshot.screen_ocr(area="active_window")
    return text.split("\n", 1)[1] if "\n" in text else ""


def _is_usage_page(text: str) -> bool:
    return bool(re.search(r"\d+\s*%\s*used", text, re.I)) or "usage limits" in text.lower()


def _result(text: str) -> str:
    lines = usage_lines(text)
    if not lines:
        raise ToolError("Opened Settings > Usage in the Claude app but found no usage numbers on it "
                        "(screen_ocr shows what is there).")
    return "Claude usage (desktop app, Settings > Usage):\n" + "\n".join(lines)


def claude_usage() -> str:
    """Claude plan usage (session and weekly % used, reset times) from the Claude desktop app's Settings > Usage.
    One call: opens the app and clicks there itself; returns only the numbers."""
    from rose.tools import apps
    from rose.tools import input as inp

    inp._check()
    win = _wait_window()
    apps.focus_window(win["id"])
    time.sleep(0.6)
    text = _page_text()
    if _is_usage_page(text):
        return _result(text)
    # 1) the profile button: bottom of the sidebar (left third, lower third of the window), "<name> <plan>"
    left, top = win["x"] + win["width"] // 3, win["y"] + win["height"] * 2 // 3
    phrases = _phrases()
    profile = [p for p in phrases if PLAN_RE.search(p["text"]) and p["x"] <= left and p["y"] >= top]
    if not profile:
        raise ToolError("Couldn't find the profile button (name and plan) at the bottom of the Claude window's "
                        "sidebar; is the sidebar collapsed? Nothing was clicked.")
    prof = max(profile, key=lambda p: p["y"])
    _click(prof["x"], prof["y"], settle=0.8)
    # 2) Settings in the menu that opens above the button
    above = [p for p in _pick(_phrases(), "settings") if p["y"] < prof["y"]]
    if not above:
        run(["xdotool", "key", "Escape"])
        raise ToolError("The profile menu opened but has no Settings entry. Closed the menu again.")
    item = max(above, key=lambda p: p["y"])  # the nearest one above the button
    _click(item["x"], item["y"], settle=1.5)
    # 3) Usage in the settings navigation (left-most match)
    usage = _pick(_phrases(), "usage")
    if not usage:
        raise ToolError("Settings opened in the Claude app but there is no Usage entry in it (screen_ocr shows "
                        "what is there).")
    nav = min(usage, key=lambda p: p["x"])
    _click(nav["x"], nav["y"], settle=2.0)
    text = _page_text()
    if not _is_usage_page(text):  # still loading: one more look
        time.sleep(2.0)
        text = _page_text()
    return _result(text)
