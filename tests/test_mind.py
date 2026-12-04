import json

import pytest

from rose import mind


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(mind, "load_config", lambda: {"mind_vault": str(tmp_path / "v"), "mind_enabled": True})
    monkeypatch.setattr(mind, "_known_projects", lambda: {"rose-mcp": "rose-MCP"})
    mind._read_only.clear()
    mind._read_only["_test"] = False  # tests decide what is read-only
    return tmp_path / "v"


def _e(tool, ts, caller="Phone app", ok=True, **args):
    return {"ts": ts, "caller": caller, "tool": tool, "args": args, "ok": ok, "result": "done"}


def test_episode_links_people_projects_tools_and_clients(vault):
    mind.ingest([_e("phone_message", "2026-12-04T10:00:00", who="Yashraj", message="<redacted 5 chars #ab>"),
                 _e("open_project", "2026-12-04T10:01:00", name="rose-mcp")])
    ep = (vault / "episodes" / "2026-12-04.md").read_text()
    assert "[[semantic/people/Yashraj|Yashraj]]" in ep and "[[semantic/projects/rose-MCP|rose-MCP]]" in ep
    person = (vault / "semantic" / "people" / "Yashraj.md").read_text()
    assert "layer: semantic" in person and "## Related" in person and "phone_message" in person
    assert "redacted" not in json.dumps(mind.graph()["nodes"])
    assert (vault / "working" / "Phone app.md").exists()


def test_repeated_sequence_becomes_recipe(vault):
    seq = []
    for day in ("03", "04"):
        seq += [_e("forge_run", f"2026-12-{day}T09:00:00", task="drive notes"),
                _e("phone_message", f"2026-12-{day}T09:02:00", who="Yashraj")]
    mind.ingest(seq)
    recipes = list((vault / "procedural").glob("*.md"))
    assert recipes and "forge_run" in recipes[0].read_text() and "## Steps" in recipes[0].read_text()
    r = mind.recall("message Yashraj")
    assert "Yashraj" in r["people"] and r["recipes"]


def test_read_only_tools_never_make_recipes_and_polls_are_skipped(vault):
    mind.set_read_only("read_file", True)
    mind.ingest([_e("read_file", "2026-12-04T09:00:00", path="a"), _e("system_status", "2026-12-04T09:00:30"),
                 _e("read_file", "2026-12-04T09:01:00", path="b"), _e("read_file", "2026-12-04T09:05:00", path="c")])
    assert not (vault / "procedural").exists()
    assert "system_status" not in (vault / "episodes" / "2026-12-04.md").read_text()


def test_dedupe_same_call(vault):
    assert mind.ingest([_e("open_app", "2026-12-04T09:00:00", name="x"), _e("open_app", "2026-12-04T09:00:30", name="x")]) == 1


def test_link_injection_is_neutralised(vault):
    mind.ingest([{"ts": "2026-12-04T09:00:00", "caller": "c", "tool": "open_url", "args": {}, "ok": False,
                  "error": "x]] [[evil|click\n# Heading"}])
    ep = (vault / "episodes" / "2026-12-04.md").read_text()
    assert "[[evil" not in ep and "\n# Heading" not in ep


def test_write_link_recall_and_decay(vault):
    w = mind.write("Yashraj gets the weekly notes", links="Yashraj, notes")
    assert set(w["linked"]) == {"Yashraj", "notes"}
    mind.write("fetch Drive notes → send to Yashraj", layer="procedural", title="Weekly notes")
    mind.link("Weekly notes", "Yashraj", why="he reads them")
    r = mind.recall("weekly notes")
    assert any("Weekly notes" == x["recipe"] for x in r["recipes"])
    assert r["recipes"][0]["steps"] == ["fetch Drive notes", "send to Yashraj"]
    assert mind._weight([1.0, 0], mind.HALF_LIFE) == pytest.approx(0.5)


def test_notes_section_survives_regeneration(vault):
    mind.ingest([_e("phone_call", "2026-12-04T09:00:00", who="Mum")])
    p = vault / "semantic" / "people" / "Mum.md"
    p.write_text(p.read_text().replace("_(your notes here are kept)_", "Call on Sundays"))
    mind.ingest([_e("phone_call", "2026-12-04T12:00:00", who="Mum")])
    assert "Call on Sundays" in p.read_text() and "uses: 2" in p.read_text()


def test_note_rejects_escape(vault):
    with pytest.raises(ValueError):
        mind.note("../../etc/passwd")


def test_recall_and_live_actions_light_up_memories(vault):
    import time as _t
    from datetime import datetime
    mind.ingest([_e("open_project", "2026-12-04T09:00:00", name="rose-mcp")])  # old: not lit
    assert mind.live()["active"] == {}
    mind.ingest([_e("open_project", datetime.now().isoformat(timespec="seconds"), name="rose-mcp", file="x")])
    lit = mind.live()["active"]
    assert "semantic/projects/rose-MCP" in lit and lit["semantic/projects/rose-MCP"][1] == "action"
    t0 = _t.time()
    mind.recall("rose-MCP")
    ev = mind.live(since=t0)["events"]
    assert ev and ev[-1]["why"] == "recall" and "rose-MCP" in ev[-1]["titles"]
    g = mind.graph()
    assert "active" in g and "events" in g


def test_recipe_steps_never_keep_confirm(vault):
    seq = []
    for day in ("03", "04"):
        seq += [_e("open_project", f"2026-12-{day}T09:00:00", name="rose-mcp", confirm="True"),
                _e("hand_to_claude", f"2026-12-{day}T09:01:00", task="fix", confirm="True")]
    mind.ingest(seq)
    text = "".join(p.read_text() for p in (vault / "procedural").glob("*.md"))
    assert "hand_to_claude(task=fix)" in text and "confirm" not in text
