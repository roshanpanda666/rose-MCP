"""Vision mode: the AR helper's tracking/annotation logic, its HTTP API, the brain answers, and the ROSE tools."""

import argparse
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from rose import fingerprint, guard, output, profiles, vision_prices
from rose import vision_helper as vh
from rose.common import ToolError
from rose.tools import vision


# ---------------- geometry and parsing ----------------

def test_iou_and_coordinates():
    assert vh.iou([0, 0, 1, 1], [0, 0, 1, 1]) == 1
    assert vh.iou([0, 0, 0.5, 0.5], [0.5, 0.5, 1, 1]) == 0
    assert abs(vh.iou([0, 0, 0.5, 1], [0.25, 0, 0.75, 1]) - 1 / 3) < 1e-9
    assert vh.from_1000([900, 800, 100, 200]) == [0.1, 0.2, 0.9, 0.8]  # reordered
    assert vh.from_1000([-50, 0, 2000, 500]) == [0.0, 0.0, 1.0, 0.5]   # clamped
    assert vh.from_1000([10, 10, 11, 11]) is None                      # too small
    assert vh.from_1000(["a", 1, 2, 3]) is None
    assert vh.to_1000([0.1234, 0.5, 1, 0]) == [123, 500, 1000, 0]
    b = vh.point_box([500, 500])
    assert b[0] < 0.5 < b[2] and b[1] < 0.5 < b[3]
    assert vh.point_box(["x"]) is None
    assert vh.visible_fraction([0.5, 0, 1.5, 1]) == 0.5


def test_parse_json_tolerates_chatter():
    assert vh.parse_json('<think>hmm</think>```json\n{"say": "hi"}\n```') == {"say": "hi"}
    assert vh.parse_json('Sure! {"say": "a", "marks": []} hope that helps') == {"say": "a", "marks": []}
    assert vh.parse_json("just words") == {"say": "just words"}
    assert vh.parse_json("") == {}


def test_clean_ann_limits_fields():
    a = vh.clean_ann({"kind": "weird", "label": "x" * 99, "color": "red", "price": "₹500", "evil": 1})
    assert a == {"kind": "box", "label": "x" * 48, "note": "₹500", "color": "#ff4d4f"}
    assert vh.clean_ann({"kind": "step"})["step"] == 1
    assert "color" not in vh.clean_ann({"color": "url(javascript:1)"})
    assert vh.clean_ann({"kind": "step", "step": 500})["step"] == 99


def test_money():
    assert vh.money(1500, "INR") == "₹1,500"
    assert vh.money(12000, "INR") == "₹12k"
    assert vh.money(12500, "usd") == "$12.5k"
    assert vh.money(250000, "EUR") == "€250k"


# ---------------- the world: tracking + labels ----------------

def test_detections_keep_ids_and_follow_objects():
    w = vh.World()
    w.detections([([0.1, 0.1, 0.3, 0.3], "cup", 0.8), ([0.6, 0.6, 0.9, 0.9], "phone", 0.7)], seq=1)
    ids = {o.cls: o.id for o in w.objs.values()}
    w.moved({}, 0.066, 2)
    w.detections([([0.12, 0.1, 0.32, 0.3], "cup", 0.8)], seq=2)  # the cup moved a little
    cup = w.objs[ids["cup"]]
    assert cup.box[0] > 0.1 and len([o for o in w.objs.values() if o.cls == "cup"]) == 1


def test_flow_moves_boxes_and_sets_velocity():
    w = vh.World()
    w.detections([([0.1, 0.1, 0.3, 0.3], "cup", 0.8)], seq=1)
    oid = next(iter(w.objs))
    w.moved({oid: (0.05, 0.0, 1.0)}, 0.1, 2)
    o = w.objs[oid]
    assert abs(o.box[0] - 0.15) < 1e-9 and o.vel[0] > 0
    assert o.box_at(1) == [0.1, 0.1, 0.3, 0.3] or o.box_at(1) == o.box  # history lines detections up


def test_unseen_plain_objects_drop_but_labelled_ones_stay(monkeypatch):
    t = [100.0]
    monkeypatch.setattr(vh.time, "monotonic", lambda: t[0])
    w = vh.World()
    w.detections([([0.1, 0.1, 0.3, 0.3], "cup", 0.8), ([0.6, 0.6, 0.9, 0.9], "phone", 0.7)], seq=1)
    cup = next(o.id for o in w.objs.values() if o.cls == "cup")
    w.annotate([{"id": cup, "label": "my cup"}])
    t[0] += 3
    w.detections([], seq=2)
    assert [o.cls for o in w.objs.values()] == ["cup"]  # the phone went, the labelled cup stays
    t[0] += 10
    w.detections([], seq=3)
    assert not w.objs


def test_labelled_object_off_screen_is_kept_then_dropped(monkeypatch):
    t = [100.0]
    monkeypatch.setattr(vh.time, "monotonic", lambda: t[0])
    w = vh.World()
    w.detections([([0.1, 0.1, 0.3, 0.3], "cup", 0.8), ([0.5, 0.5, 0.7, 0.7], "pen", 0.8)], seq=1)
    ids = {o.cls: o.id for o in w.objs.values()}
    w.annotate([{"id": ids["cup"], "label": "cup"}])
    w.moved({ids["cup"]: (-0.5, 0, 1), ids["pen"]: (0.6, 0, 1)}, 0.1, 2)  # both leave the frame
    t[0] += 5
    w.moved({}, 0.1, 3)
    w.detections([], seq=3)
    assert ids["cup"] in w.objs and ids["pen"] not in w.objs
    t[0] += vh.OFFSCREEN_KEEP + 1
    w.moved({}, 0.1, 4)
    assert ids["cup"] not in w.objs


def test_annotate_by_id_box_point_and_arrows():
    w = vh.World()
    w.detections([([0.1, 0.1, 0.3, 0.3], "button", 0.8)], seq=1)
    bid = next(iter(w.objs))
    r = w.annotate([{"id": bid, "label": "reset button", "kind": "highlight"},
                    {"box": [105, 95, 305, 300], "label": "same thing"},       # matches the tracked button
                    {"box": [600, 600, 800, 800], "label": "port"},             # new brain object
                    {"id": 999, "label": "stale"}],
                   arrows=[{"from": bid, "to": [700, 200], "label": "goes here"}], caption="Press it")
    assert r == {"placed": 3, "missed": 1}
    snap = w.snapshot(brains=True)
    labelled = {o["label"] for o in snap["objs"] if "label" in o}
    assert labelled == {"same thing", "port"} and snap["caption"] == "Press it"
    assert len(snap["arrows"]) == 1 and snap["arrows"][0]["l"] == "goes here"
    page = w.snapshot()
    assert all(len(o["b"]) == 4 and "v" in o for o in page["objs"])
    w.annotate([], clear=True)
    assert not w.arrows and all(o.ann is None for o in w.objs.values())
    assert all(o.source == "det" for o in w.objs.values())  # brain-only boxes go with clear


def test_world_caps_objects():
    w = vh.World()
    w.detections([([i / 100, 0, i / 100 + 0.009, 0.01], "x", 0.5) for i in range(60)], seq=1)
    assert len(w.objs) <= vh.MAX_OBJECTS


# ---------------- brain rose ----------------

def _vision(**kw):
    a = argparse.Namespace(brain="rose", preset="look", find="", currency="INR", env_file="", model="",
                           rose_python="", models="/nonexistent", weights="w.pt", no_detector=True, cam_port=1,
                           cam_token="t", token="T", port=0)
    for k, v in kw.items():
        setattr(a, k, v)
    v = vh.Vision(a)
    v.jpeg = b"\xff\xd8fake\xff\xd9"
    return v


class FakeBrain:
    def __init__(self, answer):
        self.answer, self.calls, self.last_model = answer, [], "fake"

    def ask(self, system, text, jpeg, max_tokens=700):
        self.calls.append((system, text))
        return self.answer


def test_ask_applies_marks_new_boxes_and_arrows():
    v = _vision()
    v.world.detections([([0.1, 0.1, 0.3, 0.3], "cable", 0.6)], seq=1)
    cid = next(iter(v.world.objs))
    v.brain = FakeBrain({"say": "Plug the cable into the port.",
                         "marks": [{"id": cid, "label": "USB-C cable", "kind": "highlight"}],
                         "new": [{"box": [600, 400, 700, 500], "label": "port", "kind": "pin"}],
                         "arrows": [{"from": cid, "to": [650, 450], "label": "here"}]})
    r = v.ask("where does this cable go?")
    assert r["say"].startswith("Plug") and r["placed"] == 2 and r["missed"] == 0
    assert "cable" in v.brain.calls[0][1] and "where does this cable go" in v.brain.calls[0][1]
    assert v.world.caption == r["say"] and len(v.world.arrows) == 1


def test_guide_preset_asks_for_steps():
    v = _vision(preset="guide")
    v.brain = FakeBrain({"say": "ok"})
    v.ask("how do I reset this")
    assert vh.GUIDE_RULE in v.brain.calls[0][0]


def test_market_prices_items_and_totals():
    v = _vision(preset="market")
    v.world.detections([([0.1, 0.1, 0.2, 0.2], "watch", 0.6), ([0.4, 0.4, 0.5, 0.5], "watch", 0.6),
                        ([0.7, 0.7, 0.8, 0.8], "hand", 0.6)], seq=1)
    w1, w2, hand = sorted(v.world.objs)
    v.brain = FakeBrain({"items": [{"n": w1, "name": "Seiko 5", "low": 2500, "high": 4000},
                                   {"n": w2, "name": "Casio F-91W", "low": 400, "high": 600},
                                   {"n": hand, "skip": True}, {"n": 999, "name": "ghost", "low": 1, "high": 2}],
                         "say": "Two watches."})
    r = v.ask("how much is all this worth?")
    assert r["items"] == 2 and r["total"] == "2 items · ₹2,900–₹4,600"
    notes = {o.ann["label"]: o.ann["note"] for o in v.world.objs.values() if o.ann}
    assert notes == {"Seiko 5": "₹2,500–₹4,000 est.", "Casio F-91W": "₹400–₹600 est."}
    assert "INR" in v.brain.calls[0][0]


def test_market_with_nothing_to_price():
    v = _vision(preset="market")
    v.brain = FakeBrain({})
    assert "don't see any items" in v.ask("")["say"]
    assert not v.brain.calls


def test_brain_failure_is_a_spoken_answer():
    v = _vision()

    class Down:
        last_model = ""

        def ask(self, *a, **k):
            raise RuntimeError("no Groq key")
    v.brain = Down()
    r = v.ask("what is this")
    assert r.get("error") and "vision model" in r["say"]


def test_sold_prices_update_tags(monkeypatch):
    v = _vision(preset="market", rose_python="/usr/bin/python3")
    v.world.detections([([0.1, 0.1, 0.2, 0.2], "watch", 0.6)], seq=1)
    oid = next(iter(v.world.objs))
    v.world.annotate([{"id": oid, "label": "Seiko 5", "kind": "tag", "note": "₹2,500 est."}])

    class P:
        returncode, stdout = 0, json.dumps({"Seiko 5": {"median": 8999, "n": 3}})
    monkeypatch.setattr(vh.subprocess, "run", lambda *a, **k: P())
    v._sold_prices([(oid, "Seiko 5")])
    assert v.world.objs[oid].ann["note"] == "sold ~₹8,999"


def test_configure_switches_and_clears():
    v = _vision()
    v.world.detections([([0.1, 0.1, 0.2, 0.2], "watch", 0.6)], seq=1)
    v.world.annotate([{"id": next(iter(v.world.objs)), "label": "x"}])
    st = v.configure({"brain": "claude", "preset": "market", "find": "watch, ring", "currency": "usd"})
    assert st["brain"] == "claude" and st["preset"] == "market" and st["find"] == ["watch", "ring"]
    assert v.vocab() == ["watch", "ring"] and v.currency == "USD" and v.vocab_dirty
    assert all(o.ann is None for o in v.world.objs.values())  # a new preset starts clean
    v.configure({"brain": "nonsense", "preset": "nope"})
    assert v.brain_name == "claude" and v.preset == "market"
    v.configure({"find": ""})
    assert v.vocab() == vh.MARKET_GOODS


def test_groq_brain_uses_env_file_key(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nGROQ_API_KEY='gsk_test'\n")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    sent = {}

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": '{"say": "a mug"}'}}]}).encode()

    def fake_open(req, timeout=0):
        sent["auth"] = req.headers.get("Authorization")
        sent["body"] = json.loads(req.data)
        return R()
    monkeypatch.setattr(vh.urllib.request, "urlopen", fake_open)
    b = vh.Brain(str(env))
    assert b.ask("sys", "q", b"\xff\xd8x") == {"say": "a mug"}
    assert sent["auth"] == "Bearer gsk_test" and sent["body"]["model"] == vh.GROQ_MODELS[0]
    img = sent["body"]["messages"][1]["content"][1]["image_url"]["url"]
    assert img.startswith("data:image/jpeg;base64,")


# ---------------- the helper's HTTP API ----------------

@pytest.fixture
def served():
    v = _vision()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), vh.handler(v, "TOK"))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield v, base
    v.stop()
    httpd.shutdown()


def _post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.load(r)


def test_http_needs_the_token_and_serves_the_page(served):
    v, base = served
    with urllib.request.urlopen(base + "/TOK/", timeout=5) as r:
        assert b"ROSE Vision" in r.read()
    for bad in ("/", "/WRONG/", "/WRONG/api/state"):
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + bad, timeout=5)


def test_http_annotate_config_state_and_stop(served):
    v, base = served
    v.world.detections([([0.1, 0.1, 0.3, 0.3], "cup", 0.8)], seq=1)
    oid = next(iter(v.world.objs))
    assert _post(base + "/TOK/api/annotate", {"items": [{"id": oid, "label": "coffee"}],
                                              "caption": "Your coffee"}) == {"placed": 1, "missed": 0}
    with urllib.request.urlopen(base + "/TOK/api/state", timeout=5) as r:
        st = json.load(r)
    assert st["objs"][0]["label"] == "coffee" and st["caption"] == "Your coffee" and st["brain"] == "rose"
    assert _post(base + "/TOK/api/config", {"brain": "claude"})["brain"] == "claude"
    assert _post(base + "/TOK/api/ask", {"question": "hi"}) == {"say": "", "brain": "claude"}  # Claude answers
    assert _post(base + "/TOK/api/stop", {}) == {"stopped": True} and v.ended


def test_page_is_self_contained():
    page = vh.PAGE.read_text()
    assert "http://" not in page.replace("http://www.w3.org", "") and "https://" not in page  # nothing external
    for needle in ("live.mjpg", "EventSource(\"events\")", "post(\"config\"", "wakeLock", "getUserMedia", "api/frame-in"):
        assert needle in page


# ---------------- prices ----------------

def test_prices_clean_keeps_asked_names_only():
    data = {"items": {"Seiko 5": {"median": "8999", "n": 3}, "Evil": {"median": 1}, "Casio": {"median": 0},
                      "Bad": "x"}}
    assert vision_prices.clean(data, ["Seiko 5", "Casio", "Bad"]) == {"Seiko 5": {"median": 8999.0, "n": 3}}
    assert vision_prices.clean({}, ["a"]) == {}


# ---------------- ROSE tools ----------------

def test_vision_tools_keep_the_camera_rules():
    assert {"vision_start", "vision_look"} <= guard.ALWAYS_APPROVE
    assert "vision_start" in fingerprint.DEFAULT_FRESH and "vision_stop" in fingerprint.ALWAYS_ALLOWED
    assert fingerprint.STREAM_OF_FRAME["vision_look"] == "vision_start"
    assert fingerprint.STREAM_OF_STOP["vision_stop"] == "vision_start"
    assert "vision_look" in guard.LIVE_FRAME_TOOLS and "vision_look" in guard.UNTRUSTED_TOOLS
    assert "vision_look" in output.FRAME_TOOLS
    assert guard.needs_fresh("vision_start", {})


def test_vision_tools_in_phone_and_voice_profiles():
    names = ["vision_start", "vision_look", "vision_annotate", "vision_set", "vision_stop"]
    phone = profiles.expand("phone", names)
    assert set(names) <= phone
    assert {"vision_start", "vision_look", "vision_annotate"} <= set(profiles.VOICE)


def test_tools_refuse_when_vision_is_off(monkeypatch):
    monkeypatch.setattr(vision, "_active", lambda: False)
    for call in (lambda: vision.vision_look("x"), lambda: vision.vision_annotate([{"id": 1}]),
                 lambda: vision.vision_set(brain="rose")):
        with pytest.raises(ToolError, match="Vision mode is off"):
            call()


def test_bad_choices_are_refused():
    with pytest.raises(ToolError, match="brain must be"):
        vision.vision_set(brain="gpt")
    with pytest.raises(ToolError, match="preset must be"):
        vision.vision_set(preset="party")
    with pytest.raises(ToolError, match="lists"):
        vision.vision_annotate("not a list")
    with pytest.raises(ToolError, match="At most"):
        vision.vision_annotate([{"id": 1}] * 41)


def test_look_with_brain_rose_returns_only_the_answer(monkeypatch):
    calls = []

    def req(path, body=None, timeout=10, raw=False):
        calls.append(path)
        if path == "api/state":
            return {"brain": "rose", "objs": []}
        return {"say": "That's the reset button.", "placed": 1, "model": "q"}
    monkeypatch.setattr(vision, "_req", req)
    out = vision.vision_look("what's this button?")
    assert len(out) == 1 and json.loads(out[0]) == {"say": "That's the reset button.", "drawn": 1}
    assert calls == ["api/state", "api/ask"]


def test_look_with_brain_claude_returns_marked_frame(monkeypatch):
    import base64

    objs = [{"id": 3, "box": [1, 2, 3, 4], "what": "cable"}]

    def req(path, body=None, timeout=10, raw=False):
        if path == "api/state":
            return {"brain": "claude", "seq": 9, "objs": objs, "preset": "look"}
        assert "side=768" in path and raw
        return b"\xff\xd8jpg", {"X-Objects": base64.urlsafe_b64encode(json.dumps(objs).encode()).decode()}
    monkeypatch.setattr(vision, "_req", req)
    out = vision.vision_look("where does this go?")
    head = json.loads(out[0])
    assert head["objects"] == objs and head["seq"] == 9 and "vision_annotate" in head["next"]
    assert out[1].data == b"\xff\xd8jpg"
    assert len(vision.vision_look(view="none")) == 1


def test_annotate_posts_items(monkeypatch):
    sent = {}
    monkeypatch.setattr(vision, "_req", lambda path, body=None, **k: sent.update(path=path, body=body) or
                        {"placed": 1, "missed": 1})
    msg = vision.vision_annotate([{"id": 1, "label": "a"}], arrows=[{"from": 1, "to": [5, 5]}], caption="hi")
    assert sent["path"] == "api/annotate" and sent["body"]["caption"] == "hi" and sent["body"]["clear"] is True
    assert msg.startswith("Drawn 1") and "not found" in msg


def test_set_remembers_the_brain(monkeypatch, settings):
    monkeypatch.setattr(vision, "_req", lambda path, body=None, **k: {"brain": body.get("brain"), "objs": []})
    r = vision.vision_set(brain="claude")
    assert r["brain"] == "claude"
    from rose.config import load_config
    assert load_config()["vision_brain"] == "claude"


def test_stop_when_off_is_harmless(monkeypatch):
    monkeypatch.setattr(vision, "_active", lambda: False)
    from rose.tools import phone, phone_cam
    monkeypatch.setattr(phone, "_adb", lambda *a, **k: "")
    monkeypatch.setattr(phone_cam, "phone_camera_live_stop", lambda: "x")
    assert vision.vision_stop() == "Vision mode wasn't on."


def _start_env(monkeypatch, tmp_path, source="browser"):
    from rose.tools import phone, phone_cam, phone_control
    monkeypatch.setattr(vision, "STATE", tmp_path / "s.json")
    monkeypatch.setattr(vision, "load_config", lambda: {"vision_source": source, "vision_rotate": 90})
    cam = {"stopped": 0}
    monkeypatch.setattr(phone_cam, "ensure_stream", lambda c, q: {"port": 8799, "token": "camtok"})
    monkeypatch.setattr(phone_cam, "_active", lambda: True)
    monkeypatch.setattr(phone_cam, "phone_camera_live_stop", lambda: cam.update(stopped=cam["stopped"] + 1))
    active = [False]
    monkeypatch.setattr(vision, "_active", lambda: active[0])
    ran, adb, am = [], [], []

    def fake_run(cmd, **k):
        ran.append(cmd)
        active[0] = True
    monkeypatch.setattr(vision, "run", fake_run)
    monkeypatch.setattr(vision, "_req", lambda path, body=None, **k: {"status": "live"})
    monkeypatch.setattr(phone, "_adb", lambda *a, **k: adb.append(a) or "")
    monkeypatch.setattr(phone_control, "_run", lambda *a: am.append(a) or "")
    monkeypatch.setattr(vision, "notify_desktop", lambda *a, **k: None)
    return ran, adb, am, cam


def test_start_uses_the_phones_own_camera_in_chrome(monkeypatch, tmp_path):
    ran, adb, am, cam = _start_env(monkeypatch, tmp_path)
    msg = vision.vision_start(brain="claude", preset="market", find="watch")
    cmd = ran[0]
    assert cmd[0] == "systemd-run" and "--unit=rose-vision" in cmd and str(vision.HELPER) in cmd
    assert cmd[cmd.index("--brain") + 1] == "claude" and cmd[cmd.index("--find") + 1] == "watch"
    assert "--cam-token" not in cmd and cam["stopped"] == 1  # scrcpy lets go of the camera for Chrome
    assert ("reverse", "tcp:8797", "tcp:8797") in adb
    url = am[0][am[0].index("-d") + 1]
    st = json.loads((tmp_path / "s.json").read_text())
    assert url == f"http://127.0.0.1:8797/{st['token']}/" and len(st["token"]) > 20
    assert (tmp_path / "s.json").stat().st_mode & 0o077 == 0
    assert "brain claude" in msg and "market" in msg


def test_start_relay_fallback_rotates(monkeypatch, tmp_path):
    ran, _, _, cam = _start_env(monkeypatch, tmp_path, source="relay")
    vision.vision_start()
    cmd = ran[0]
    assert cmd[cmd.index("--cam-token") + 1] == "camtok" and cmd[cmd.index("--rotate") + 1] == "90"
    assert cam["stopped"] == 0


def test_start_says_when_chrome_waits_for_camera_permission(monkeypatch, tmp_path):
    _start_env(monkeypatch, tmp_path)
    monkeypatch.setattr(vision, "_req", lambda path, body=None, **k: {"status": "starting"})
    monkeypatch.setattr(vision.time, "sleep", lambda s: None)
    assert "tap Allow" in vision.vision_start()


def test_frame_upload_endpoint(served):
    v, base = served
    req = urllib.request.Request(base + "/TOK/api/frame-in", b"\xff\xd8\xff\xe0fake\xff\xd9",
                                 {"Content-Type": "image/jpeg", "X-T": "1000.5"})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 204
    assert v.status == "live" and v.in_seq == 1 and v.world.at == 1000.5
    bad = urllib.request.Request(base + "/TOK/api/frame-in", b"GIF89a", {"Content-Type": "image/jpeg"})
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(bad, timeout=5)
    with pytest.raises(urllib.error.HTTPError):  # wrong token
        urllib.request.urlopen(urllib.request.Request(base + "/X/api/frame-in", b"\xff\xd8", {}), timeout=5)


def test_upload_velocity_uses_the_phone_clock():
    v = _vision()
    v.frame_in(b"\xff\xd8a", 100.0)
    v.frame_in(b"\xff\xd8b", 100.1)
    assert v.in_prev_at == 100.1 and v.in_seq == 2


def test_tap_asks_about_that_object():
    v = _vision()
    v.world.detections([([0.1, 0.1, 0.3, 0.3], "router", 0.6)], seq=1)
    oid = next(iter(v.world.objs))
    v.brain = FakeBrain({"say": "That's your Wi-Fi router."})
    v.ask("", focus=oid)
    assert f"tapped object {oid}, a router" in v.brain.calls[0][1]


def test_tap_with_brain_claude_only_highlights(served):
    v, base = served
    v.brain_name = "claude"
    v.world.detections([([0.1, 0.1, 0.3, 0.3], "plug", 0.6)], seq=1)
    oid = next(iter(v.world.objs))
    assert _post(base + "/TOK/api/ask", {"focus": oid}) == {"say": "", "brain": "claude"}
    assert v.world.objs[oid].ann["kind"] == "highlight"


def test_instructions_mention_vision_and_fit():
    from rose import server
    assert "vision_start" in server.INSTRUCTIONS and "brain Claude/Rose" in server.INSTRUCTIONS
    assert len(server.INSTRUCTIONS) < server.INSTRUCTIONS_LIMIT
