"""Neuron view: pulse events from logged(), laptop-only page and stream, no args leak."""

import asyncio
import json

from rose import common, neuron, pulse
from tests.test_server import _client


def test_logged_fires_and_settles_without_args(monkeypatch):
    seen = []
    monkeypatch.setattr(pulse, "_publish", seen.append)

    @common.logged
    def phone_message(contact: str, message: str = "") -> str:
        return "sent"

    phone_message("Mum", message="secret words")
    fire, settle = seen[-2:]
    assert fire["type"] == "fire" and fire["tool"] == "phone_message" and fire["group"] == "phone"
    assert settle["type"] == "settle" and settle["id"] == fire["id"] and settle["ok"] is True
    assert "secret" not in json.dumps(seen) and "Mum" not in json.dumps(seen)


def test_failed_call_settles_not_ok(monkeypatch):
    seen = []
    monkeypatch.setattr(pulse, "_publish", seen.append)

    @common.logged
    def git_status() -> str:
        raise RuntimeError("boom")

    try:
        git_status()
    except RuntimeError:
        pass
    assert seen[-1]["type"] == "settle" and seen[-1]["ok"] is False and seen[-1]["group"] == "dev"


def test_publish_never_breaks_the_call(monkeypatch):
    def bad(_):
        raise ValueError("viewer gone")

    monkeypatch.setattr(pulse, "_publish", bad)

    @common.logged
    def list_dir() -> str:
        return "ok"

    assert list_dir() == "ok"


def test_stream_replays_then_goes_live():
    async def run():
        pulse.fire("memory_save", "Forge")
        gen = pulse.stream(heartbeat=0.05)
        assert (await gen.__anext__()).startswith("retry:")
        out = []
        while True:
            chunk = await gen.__anext__()
            if chunk.startswith(": beat"):
                break
            out.append(json.loads(chunk[6:]))
        assert out and out[-1]["replay"] and out[-1]["tool"] == "memory_save"
        assert pulse.subscribers() == 1
        await asyncio.to_thread(pulse.fire, "ui_click", "Forge")  # from a worker thread, as tools run
        live = json.loads((await asyncio.wait_for(gen.__anext__(), 1))[6:])
        assert live["tool"] == "ui_click" and "replay" not in live
        await gen.aclose()
        assert pulse.subscribers() == 0

    asyncio.run(run())


def test_groups():
    assert pulse.group_of("browser_open") == "web" and pulse.group_of("memory_recall") == "memory"
    assert pulse.group_of("speak") == "core"


def test_page_and_stream_are_laptop_only(auth_state):
    with _client() as c:  # TestClient's peer is not 127.0.0.1, like a request through the tunnel
        assert c.get(neuron.PATH).status_code == 404
        assert c.get(neuron.EVENTS_PATH).status_code == 404


def test_page_served_locally_with_csp(auth_state, monkeypatch):
    from rose import fingerprint
    monkeypatch.setattr(fingerprint, "is_local", lambda request: True)
    with _client() as c:
        r = c.get(neuron.PATH)
        assert r.status_code == 200 and neuron.SCRIPT_PATH in r.text
        nonce = r.headers["content-security-policy"].split("'nonce-")[1].split("'")[0]
        assert f'nonce="{nonce}"' in r.text and "/neuron/events" in r.text


def test_poll_since():
    first = pulse.poll(0)
    a = pulse.fire("speak", "Forge")
    after = pulse.poll(first["seq"])
    assert [e["tool"] for e in after["events"]] == ["speak"] and after["events"][0]["id"] == a
    assert pulse.poll(after["seq"])["events"] == []
    assert pulse.poll(after["seq"] + 999)["events"]  # ROSE restarted under the viewer: start over


def test_poll_route_local_and_phone_lock(auth_state, monkeypatch):
    from rose import fingerprint
    with _client() as c:
        assert c.get(neuron.POLL_PATH).status_code == 404 and c.get(neuron.SCRIPT_PATH).status_code == 404
    monkeypatch.setattr(fingerprint, "is_local", lambda request: True)
    monkeypatch.setattr(fingerprint, "lost_armed", lambda: False)
    monkeypatch.setattr(fingerprint, "lock_state", lambda: "locked")
    with _client() as c:
        r = c.get(neuron.POLL_PATH, params={"since": 0})
        assert r.status_code == 200 and "seq" in r.json()
        assert c.get(neuron.POLL_PATH, params={"for": "phone"}).status_code == 423
        js = c.get(neuron.SCRIPT_PATH)
        assert js.status_code == 200 and "RoseNeuron" in js.text


def test_phone_copy_in_step():
    from pathlib import Path
    copy = Path.home() / "0x/projects/rose-phone-app/frontend/neuron-view.js"
    if not copy.exists():
        return
    body = copy.read_text().split("\n", 1)[1]
    assert body == neuron.SCRIPT_FILE.read_text(), "copy rose/assets/neuron-view.js to the phone app"


# ---------------- growth: lifetime tally per tool ----------------

def _growth_home(monkeypatch, tmp_path, logs: dict | None = None):
    logdir = tmp_path / "logs"
    logdir.mkdir()
    for name, lines in (logs or {}).items():
        (logdir / name).write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    monkeypatch.setattr(pulse, "LOG_DIR", logdir)
    monkeypatch.setattr(pulse, "GROWTH_FILE", tmp_path / "neuron_growth.json")
    monkeypatch.setattr(pulse, "_pending", {})
    monkeypatch.setattr(pulse, "_saved_at", __import__("time").time())  # no background save mid-test


def test_growth_seeds_from_logs_once(monkeypatch, tmp_path):
    _growth_home(monkeypatch, tmp_path, {
        "2026-11-19.jsonl": [{"ts": "2026-11-19T19:32:29", "tool": "take_screenshot", "args": {"p": "secret"},
                              "ok": True, "result": "x", "ms": 5},
                             {"ts": "2026-11-19T19:33:00", "tool": "read_file", "ok": False, "ms": 1},
                             {"event": "fingerprint", "decision": "x", "tool": "read_file", "ms": 3}],
        "2026-11-20.jsonl": [{"ts": "2026-11-20T08:00:00", "tool": "take_screenshot", "ok": True, "ms": 9}],
        "output-2026-11-20.jsonl": [{"ts": "2026-11-20T08:00:00", "tool": "speak", "ok": True, "ms": 9}],
    })
    g = pulse.growth()
    assert g["total"] == 3 and set(g["tools"]) == {"take_screenshot", "read_file"}
    assert g["tools"]["take_screenshot"]["calls"] == 2 and g["tools"]["take_screenshot"]["group"] == "screen"
    assert g["tools"]["read_file"]["failed"] == 1
    assert "secret" not in pulse.GROWTH_FILE.read_text()
    (tmp_path / "logs" / "2026-11-21.jsonl").write_text(json.dumps({"ts": "2026-11-21T08:00:00", "tool": "speak",
                                                                     "ok": True, "ms": 1}) + "\n")
    assert pulse.growth()["total"] == 3  # seeded once; later calls are counted live, not re-read


def test_growth_counts_live_calls_and_merges_processes(monkeypatch, tmp_path):
    _growth_home(monkeypatch, tmp_path)
    monkeypatch.setattr(pulse, "SAVE_EVERY", 3600)
    pulse.settle(pulse.fire("memory_save", "Forge"), "memory_save", True, 4)
    pulse.settle(pulse.fire("memory_save", "Forge"), "memory_save", False, 4)
    g = pulse.growth()  # unsaved counts included
    assert g["tools"]["memory_save"]["calls"] == 2 and g["tools"]["memory_save"]["failed"] == 1
    pulse._save()
    assert json.loads(pulse.GROWTH_FILE.read_text())["tools"]["memory_save"]["calls"] == 2
    data = json.loads(pulse.GROWTH_FILE.read_text())  # another ROSE process saved in between
    data["tools"]["git_status"] = {"group": "dev", "calls": 5, "failed": 0, "first": 1.0, "last": 2.0}
    pulse.GROWTH_FILE.write_text(json.dumps(data))
    pulse.settle(pulse.fire("memory_save", "Forge"), "memory_save", True, 4)
    pulse._save()
    tools = json.loads(pulse.GROWTH_FILE.read_text())["tools"]
    assert tools["memory_save"]["calls"] == 3 and tools["git_status"]["calls"] == 5
    assert pulse.growth()["total"] == 8


def test_poll_and_stream_carry_growth(monkeypatch, tmp_path):
    _growth_home(monkeypatch, tmp_path)
    monkeypatch.setattr(pulse, "SAVE_EVERY", 3600)
    pulse.settle(pulse.fire("speak", "Forge"), "speak", True, 1)
    fresh = pulse.poll(0)
    assert fresh["growth"]["tools"]["speak"]["calls"] >= 1
    assert "growth" not in pulse.poll(fresh["seq"])  # only fresh starts carry it; live events add to it

    async def run():
        gen = pulse.stream(heartbeat=0.05)
        assert (await gen.__anext__()).startswith("retry:")
        first = json.loads((await gen.__anext__())[6:])
        await gen.aclose()
        return first

    first = asyncio.run(run())
    assert first["type"] == "growth" and first["tools"]["speak"]["calls"] >= 1
