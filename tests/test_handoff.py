"""hand_to_claude: right window, prompt in the URI, Enter only once the new Claude tab is in front."""

from __future__ import annotations

from pathlib import Path

import pytest

from rose.common import ToolError
from rose.tools import handoff


@pytest.fixture
def vs(monkeypatch):
    titles = ["main.py - rose-MCP - Visual Studio Code"]
    sent, keys = [], []
    win = {"id": "0x1", "title": titles[0]}
    monkeypatch.setattr(handoff, "_vscode_windows", lambda: [dict(win, title=titles[-1])])
    monkeypatch.setattr(handoff, "_active_title", lambda: titles[-1])
    monkeypatch.setattr(handoff.shutil, "which", lambda n: "/usr/bin/code")
    monkeypatch.setattr(handoff.projects, "_index",
                        lambda: [{"name": "rose-MCP", "path": "/x/rose-MCP", "group": "personal", "depth": 2}])
    monkeypatch.setattr("rose.tools.apps.focus_window", lambda w: "ok")

    def launch(cmd, cwd=None, name=""):
        sent.append(cmd)
        if cmd[1] == "--open-url":
            titles.append("Claude Code - rose-MCP - Visual Studio Code")
    monkeypatch.setattr(handoff, "launch_detached", launch)
    monkeypatch.setattr(handoff, "run", lambda cmd: keys.append(cmd))
    monkeypatch.setattr(handoff, "_focus_claude_input", lambda t: keys.append("focus-input") or True)
    monkeypatch.setattr(handoff, "_active_id", lambda: "0x1")
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    monkeypatch.setattr(handoff, "_followup_a11y", lambda folder, task: "")  # tests below cover the link path
    return titles, sent, keys


def test_needs_confirm(vs):
    with pytest.raises(ToolError, match="confirm=true"):
        handoff.hand_to_claude("fix the tests")


def test_sends_to_front_window(vs):
    titles, sent, keys = vs
    msg = handoff.hand_to_claude("Fix the failing test in tests/test_x.py & explain", confirm=True)
    assert sent[-1][:2] == ["/usr/bin/code", "--open-url"]
    assert sent[-1][2] == handoff.URI + "Fix%20the%20failing%20test%20in%20tests%2Ftest_x.py%20%26%20explain"
    assert keys == ["focus-input", ["xdotool", "key", "--clearmodifiers", "Return"]]
    assert "Sent to Claude Code" in msg and "rose-MCP" in msg


def test_no_enter_when_tab_not_confirmed(vs, monkeypatch):
    titles, sent, keys = vs
    monkeypatch.setattr(handoff, "launch_detached", lambda cmd, **kw: sent.append(cmd))  # title never changes
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    msg = handoff.hand_to_claude("do it", confirm=True)
    assert keys == [] and "NOT press Enter" in msg


def test_folder_from_title():
    assert handoff._folder_of("Claude Code - rose-MCP - Visual Studio Code") == "rose-MCP"
    assert handoff._folder_of("Visual Studio Code") == ""
    assert handoff._folder_of("rose-MCP - Visual Studio Code") == "rose-MCP"
    assert handoff._folder_of("YouTube Music - Brave") == ""
    assert Path  # noqa


def test_session_dir_encoding():
    assert handoff.session_dir(Path("/home/sam/0x/projects/rose-MCP")).name == "-home-sam-0x-projects-rose-MCP"
    assert handoff.session_dir(Path("/home/r/.config/a_b")).name == "-home-r--config-a-b"


def test_continue_session_adds_newest(vs, monkeypatch, tmp_path):
    titles, sent, keys = vs
    monkeypatch.setattr(handoff, "CLAUDE_PROJECTS", tmp_path)
    d = tmp_path / "-x-rose-MCP"
    d.mkdir()
    old, new = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    import os
    (d / f"{old}.jsonl").write_text("{}")
    (d / f"{new}.jsonl").write_text("{}")
    (d / "notes.jsonl").write_text("{}")
    os.utime(d / f"{old}.jsonl", (1, 1))
    msg = handoff.hand_to_claude("go on", confirm=True, continue_session=True)
    assert sent[-1][2] == handoff.URI + "go%20on&session=" + new
    assert "Continued session aaaaaaaa" in msg and keys


def test_continue_session_falls_back(vs, monkeypatch, tmp_path):
    titles, sent, keys = vs
    monkeypatch.setattr(handoff, "CLAUDE_PROJECTS", tmp_path)
    msg = handoff.hand_to_claude("go on", confirm=True, continue_session=True)
    assert "session=" not in sent[-1][2] and "new session" in msg


def test_background_job(vs, monkeypatch, tmp_path):
    titles, sent, keys = vs
    proj = tmp_path / "rose-MCP"
    proj.mkdir()
    monkeypatch.setattr(handoff.projects, "_index",
                        lambda: [{"name": "rose-MCP", "path": str(proj), "group": "personal", "depth": 2}])
    monkeypatch.setattr(handoff, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(handoff.os.path, "exists", lambda p: True)
    launched = []
    monkeypatch.setattr(handoff, "launch_detached", lambda cmd, cwd=None, name="": launched.append((cmd, cwd)))
    msg = handoff.hand_to_claude("run the tests and fix failures", confirm=True, mode="background")
    job_id = msg.split("job ")[1].split()[0]
    cmd, cwd = launched[0]
    assert cmd[-2:] == ["--job", str(tmp_path / "jobs" / job_id)] and cwd == str(proj)
    meta = handoff._read_meta(tmp_path / "jobs" / job_id)
    c = meta["cmd"]
    assert c[c.index("--permission-mode") + 1] == "acceptEdits"
    assert c[c.index("--tools") + 1] == "Read,Edit,Write,Glob,Grep,Bash"
    assert "--strict-mcp-config" in c and "Bash(git status:*)" in c and "Bash(git push:*)" in c
    assert "Bash" not in c[c.index("--allowedTools") + 1:c.index("--disallowedTools")]  # never bare Bash
    assert keys == [] and sent == []  # no VS Code, no keys
    st = handoff.claude_job_status(job_id)
    assert st["status"] in ("starting", "failed") and st["project"] == "rose-MCP"
    assert handoff.claude_job_status()["jobs"][0]["job_id"] == job_id


def test_job_status_bad_id():
    with pytest.raises(ToolError):
        handoff.claude_job_status("../x")


def test_enter_retried_until_submit_hook(monkeypatch, tmp_path):
    import json
    ev = tmp_path / "claude_events.jsonl"
    monkeypatch.setattr("rose.claude_events.EVENTS_PATH", ev)
    monkeypatch.setattr(handoff, "_active_title", lambda: "Claude Code - proj - Visual Studio Code")
    monkeypatch.setattr(handoff, "_focus_claude_input", lambda t: True)
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    keys = []

    def press(cmd):
        keys.append(cmd)
        if len(keys) == 3:  # third Enter lands
            ev.write_text(json.dumps({"ts": 100.0, "event": "UserPromptSubmit", "cwd": "/x/proj",
                                      "summary": "fix   the bug please", "message": ""}) + "\n")
    monkeypatch.setattr(handoff, "run", press)
    ev.write_text(json.dumps({"ts": 50.0, "event": "UserPromptSubmit", "cwd": "/x/proj",
                              "summary": "fix the bug please"}) + "\n")  # older: must not count
    assert handoff._press_enter_until_submitted(Path("/x/proj"), "fix the bug please", 99.0) is True
    assert len(keys) == 3


def test_enter_not_confirmed(monkeypatch, tmp_path):
    ev = tmp_path / "claude_events.jsonl"
    ev.write_text("")
    monkeypatch.setattr("rose.claude_events.EVENTS_PATH", ev)
    monkeypatch.setattr(handoff, "_active_title", lambda: "Claude Code - proj - Visual Studio Code")
    monkeypatch.setattr(handoff, "_focus_claude_input", lambda t: True)
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    keys = []
    monkeypatch.setattr(handoff, "run", keys.append)
    assert handoff._press_enter_until_submitted(Path("/x/proj"), "task", 0.0, tries=4) is False
    assert len(keys) == 4


def test_refocuses_window_and_input_before_enter(monkeypatch, tmp_path):
    """Focus stolen by another window: bring VS Code back by id, focus the Claude input, only then Enter."""
    monkeypatch.setattr("rose.claude_events.EVENTS_PATH", tmp_path / "none.jsonl")  # no hooks
    state = {"id": "0x9", "title": "Firefox"}
    calls = []

    def focus(w):
        calls.append(("focus", w))
        state.update(id="0x1", title="Claude Code - proj - Visual Studio Code")
    monkeypatch.setattr("rose.tools.apps.focus_window", focus)
    monkeypatch.setattr(handoff, "_active_id", lambda: state["id"])
    monkeypatch.setattr(handoff, "_active_title", lambda: state["title"])
    monkeypatch.setattr(handoff, "_focus_claude_input", lambda t: calls.append("input") or True)
    monkeypatch.setattr(handoff, "run", lambda cmd: calls.append(cmd[-1]))
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    assert handoff._press_enter_until_submitted(Path("/x/proj"), "t", 0.0, win_id="0x1") is True
    assert calls[:3] == [("focus", "0x1"), "input", "Return"]


def test_no_enter_when_window_cannot_be_focused(monkeypatch):
    monkeypatch.setattr("rose.tools.apps.focus_window", lambda w: "asked")
    monkeypatch.setattr(handoff, "_active_id", lambda: "0x9")
    monkeypatch.setattr(handoff, "_active_title", lambda: "Firefox")
    keys = []
    monkeypatch.setattr(handoff, "_focus_claude_input", lambda t: keys.append("input") or True)
    monkeypatch.setattr(handoff, "run", keys.append)
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    assert handoff._press_enter_until_submitted(Path("/x/proj"), "t", 0.0, win_id="0x1") is None
    assert keys == []


def test_no_enter_when_prompt_box_not_found(monkeypatch, tmp_path):
    """The prompt box can't be found on screen: never press Enter blind (it could land in an open file)."""
    monkeypatch.setattr("rose.claude_events.EVENTS_PATH", tmp_path / "none.jsonl")
    monkeypatch.setattr(handoff, "_active_title", lambda: "Claude Code - proj - Visual Studio Code")
    monkeypatch.setattr(handoff, "_focus_claude_input", lambda t: False)
    keys = []
    monkeypatch.setattr(handoff, "run", keys.append)
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    assert handoff._press_enter_until_submitted(Path("/x/proj"), "t", 0.0, tries=3) is False
    assert keys == []


def test_click_lands_on_lowest_best_match(monkeypatch):
    """OCR finds the task text in the editor and in the prompt box: click the box (lowest of the best matches)."""
    cands = [{"x": 500, "y": 300, "score": 0.97, "text": "fix the bug"},
             {"x": 1500, "y": 700, "score": 0.97, "text": "fix the bug"},
             {"x": 400, "y": 900, "score": 0.70, "text": "fix a bag"}]
    monkeypatch.setattr("rose.tools.pointer._ocr_candidates", lambda w, area: (cands, "active window"))
    clicks = []
    monkeypatch.setattr(handoff, "run", clicks.append)
    monkeypatch.setattr(handoff.time, "sleep", lambda s: None)
    assert handoff._focus_claude_input("fix the bug please now") is True
    assert clicks == [["xdotool", "mousemove", "1500", "700", "click", "1"]]


def _transcript(path, recs):
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in recs) + "\n")


def test_session_read_reply_pending_and_files(monkeypatch, tmp_path):
    import json

    from rose import claude_events
    folder = tmp_path / "proj"
    folder.mkdir()
    sid = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(handoff, "_resolve_folder", lambda p: folder)
    monkeypatch.setattr(handoff, "CLAUDE_PROJECTS", tmp_path / "cp")
    monkeypatch.setattr(handoff, "run", lambda cmd, timeout=15: b" M a.py\n?? b.py\n")
    _transcript(handoff.session_dir(folder) / f"{sid}.jsonl", [
        {"type": "user", "message": {"content": "fix the bug"}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": str(folder / "a.py")}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed it. Now running tests."},
                                                      {"type": "tool_use", "id": "t2", "name": "Bash",
                                                       "input": {"command": "pytest"}}]}},
    ])
    events = tmp_path / "ev.jsonl"
    events.write_text(json.dumps({"ts": 1, "event": "Notification", "session_id": sid,
                                  "message": "Claude needs your permission to use Bash"}) + "\n")
    monkeypatch.setattr(claude_events, "EVENTS_PATH", events)
    r = handoff.claude_session_read()
    assert r["session_id"] == sid and r["state"] == "waiting"
    assert r["last_reply"] == "Fixed it. Now running tests." and r["last_prompt"] == "fix the bug"
    assert r["pending_approvals"] == [{"tool": "Bash", "input": '{"command": "pytest"}'}]
    assert r["edited_files"] == ["a.py"] and r["git_changes"] == [" M a.py", "?? b.py"]


def test_session_read_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(handoff, "_resolve_folder", lambda p: tmp_path)
    monkeypatch.setattr(handoff, "CLAUDE_PROJECTS", tmp_path / "cp")
    with pytest.raises(ToolError, match="No Claude Code session"):
        handoff.claude_session_read()
    with pytest.raises(ToolError, match="Invalid session id"):
        handoff.claude_session_read(session_id="../../etc/passwd")


def test_followup_presses_enter_when_tab_already_in_front(vs, monkeypatch, tmp_path):
    """A follow-up lands in the session tab already in front: the title doesn't change, Enter still goes in
    (only after the prompt box is found and clicked)."""
    titles, sent, keys = vs
    monkeypatch.setattr(handoff, "CLAUDE_PROJECTS", tmp_path)
    titles.append("Claude Code - rose-MCP - Visual Studio Code")
    monkeypatch.setattr(handoff, "launch_detached", lambda cmd, **kw: sent.append(cmd))  # title stays the same
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    msg = handoff.hand_to_claude("and add tests", confirm=True, continue_session=True)
    assert keys[:2] == ["focus-input", ["xdotool", "key", "--clearmodifiers", "Return"]]
    assert "NOT press Enter" not in msg


def test_followup_other_window_in_front_sends_nothing(vs, monkeypatch):
    titles, sent, keys = vs
    monkeypatch.setattr(handoff, "_window_for", lambda folder: {"id": "0x1"})
    monkeypatch.setattr(handoff, "launch_detached", lambda cmd, **kw: titles.append("Firefox"))
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred() or None)
    msg = handoff.hand_to_claude("and add tests", project="rose-MCP", confirm=True, continue_session=True)
    assert keys == [] and "NOT press Enter" in msg


def test_submit_match_ignores_punctuation(tmp_path, monkeypatch):
    import json
    import time
    ev = tmp_path / "events.jsonl"
    ev.write_text(json.dumps({"ts": time.time(), "event": "UserPromptSubmit", "cwd": "/x/rose-MCP", "message": "",
                              "summary": "From Roshan: \u201cbuild macros\u201d \u2014 now"}) + "\n")
    monkeypatch.setattr("rose.claude_events.EVENTS_PATH", ev)
    assert handoff._prompt_submitted(Path("/x/rose-MCP"), 'From Roshan: "build macros" - now', time.time() - 5)
    assert not handoff._prompt_submitted(Path("/x/rose-MCP"), "something else", time.time() - 5)


def test_followup_a11y_fills_and_presses_send(monkeypatch):
    from rose.tools import ui
    calls = []
    monkeypatch.setattr(handoff, "_window_for", lambda folder: {"id": "0x1", "title": "Claude - proj - Visual Studio Code"})
    monkeypatch.setattr(ui, "ui_fill", lambda w, e, t: calls.append(("fill", e, t)) or "Read-back OK: yes")
    monkeypatch.setattr(ui, "ui_click", lambda w, e: calls.append(("click", e)) or "pressed")
    monkeypatch.setattr(handoff, "_prompt_submitted", lambda f, t, s: True)
    out = handoff._followup_a11y(Path("/x/proj"), "and add tests")
    assert calls == [("fill", "Message input", "and add tests"), ("click", "Send message")]
    assert out.startswith("Sent the follow-up")


def test_followup_a11y_no_panel_falls_back(monkeypatch):
    from rose.tools import ui
    monkeypatch.setattr(handoff, "_window_for", lambda folder: {"id": "0x1", "title": "t"})

    def nofill(w, e, t):
        raise ToolError("No element")
    monkeypatch.setattr(ui, "ui_fill", nofill)
    assert handoff._followup_a11y(Path("/x/proj"), "x") == ""


MULTI = "Test from ROSE.\nLine 2: line breaks.\nLine 3: one message please."


def test_followup_multiline_goes_in_once_and_send_is_pressed_once(monkeypatch):
    """2026-12-21: a 3-line follow-up arrived as 3 messages (each newline typed as Return) and the last line
    stayed in the input. The whole prompt is filled once, Send is pressed once, and the input must be empty."""
    from rose.tools import ui
    calls = []
    monkeypatch.setattr(handoff, "_window_for", lambda folder: {"id": "0x1", "title": "Claude - proj - Visual Studio Code"})
    monkeypatch.setattr(ui, "ui_fill", lambda w, e, t: calls.append(("fill", e, t)) or "Pasted. Read-back OK")
    monkeypatch.setattr(ui, "ui_click", lambda w, e: calls.append(("click", e)) or "pressed")
    monkeypatch.setattr(handoff, "_prompt_submitted", lambda f, t, s: True)
    monkeypatch.setattr(handoff, "_input_text", lambda title: "")
    out = handoff._followup_a11y(Path("/x/proj"), MULTI)
    assert calls == [("fill", "Message input", MULTI), ("click", "Send message")]
    assert "one message" in out


def test_followup_left_in_the_input_is_reported_not_sent(monkeypatch):
    from rose.tools import ui
    monkeypatch.setattr(handoff, "_window_for", lambda folder: {"id": "0x1", "title": "t"})
    monkeypatch.setattr(ui, "ui_fill", lambda w, e, t: "Read-back OK")
    clicks = []
    monkeypatch.setattr(ui, "ui_click", lambda w, e: clicks.append(e) or "pressed")
    monkeypatch.setattr(handoff, "_prompt_submitted", lambda f, t, s: False)
    monkeypatch.setattr(handoff, "_wait", lambda pred, s, step=0.15: pred())
    monkeypatch.setattr(handoff, "_input_text", lambda title: MULTI)
    out = handoff._followup_a11y(Path("/x/proj"), MULTI)
    assert "NOT sent" in out and clicks == ["Send message"]  # never a second press


def _fill_env(monkeypatch, paste_ok=True):
    """ui_fill on a field without an editable-text interface (Claude Code's webview input): it must type."""
    from rose.tools import input as I
    from rose.tools import ui
    keys, typed, pasted = [], [], []
    monkeypatch.setattr(ui, "_call", lambda req: (
        {"window": "w", "id": "e1", "focused": True, "focused_for_typing": "Message input"} if req["op"] != "read"
        else {"element": {"value": MULTI}}))
    monkeypatch.setattr(ui, "_x_active", lambda: {"title": "w"})
    monkeypatch.setattr(I, "session_type", lambda: "x11")
    monkeypatch.setattr(I, "_paste", lambda text, win: pasted.append(text) or paste_ok)

    def run(cmd, **kw):
        if cmd[:2] == ["xdotool", "key"]:
            keys.append(cmd[-1])
        elif cmd[:2] == ["xdotool", "type"]:
            typed.append(cmd[-1])
    monkeypatch.setattr(ui, "run", run)
    monkeypatch.setattr(I, "run", run)
    monkeypatch.setattr(ui.time, "sleep", lambda s: None)
    return keys, typed, pasted


def test_ui_fill_pastes_multiline_text_never_a_bare_return(monkeypatch):
    from rose.tools import ui
    keys, typed, pasted = _fill_env(monkeypatch)
    out = ui.ui_fill("w", "Message input", MULTI)
    assert pasted == [MULTI] and typed == [] and "Return" not in keys and "Read-back OK" in out


def test_ui_fill_without_clipboard_types_lines_with_shift_return(monkeypatch):
    from rose.tools import ui
    keys, typed, pasted = _fill_env(monkeypatch, paste_ok=False)
    ui.ui_fill("w", "Message input", MULTI)
    assert typed == MULTI.split("\n") and all("\n" not in t for t in typed)
    assert keys.count("shift+Return") == 2 and "Return" not in keys


def test_type_text_keeps_newline_as_enter(monkeypatch):
    """type_text (terminals: one command per line) is unchanged: only ui_fill uses soft newlines."""
    from rose.tools import input as I
    typed = []
    monkeypatch.setattr(I, "session_type", lambda: "x11")
    monkeypatch.setattr(I, "run", lambda cmd, **kw: typed.append(cmd[-1]))
    assert I._type_fast("ls\npwd", None) == "type" and typed == ["ls\npwd"]
