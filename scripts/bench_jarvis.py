"""Benchmark: the old screen-agent loop vs Jarvis mode, plus guard overhead and tool-list size.

    uv run python scripts/bench_jarvis.py [--word Code] [--runs 5] [--logs]

Read-only: it grabs the screen and reads text, but never clicks, types, or touches the clipboard. Nothing is
saved (no screenshots, no OCR text); only timings are printed. --logs adds per-tool latency from ~/rose/logs.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def ms(fn, runs: int = 5) -> tuple[float, object]:
    out, times = None, []
    for _ in range(runs):
        t = time.perf_counter()
        out = fn()
        times.append((time.perf_counter() - t) * 1000)
    return statistics.median(times), out


def row(name: str, value: float | str, note: str = "") -> None:
    v = f"{value:9.1f} ms" if isinstance(value, float) else f"{value:>12}"
    print(f"  {name:44} {v}  {note}")


def bench_old(word: str, runs: int) -> dict:
    from rose import jarvis
    from rose.tools import pointer, screenshot

    print("BEFORE (current loop: every step grabs and reads the screen again)")
    res = {}
    res["grab"], _ = ms(screenshot._grab_x11, runs)
    row("XCB screen grab", res["grab"])
    res["look"], _ = ms(lambda: screenshot.screen_text(screenshot._grab_x11(), max_chars=4000), 1)
    row("take_screenshot text (grab + OCR CLI, psm 3)", res["look"])
    orig = jarvis.cache_candidates
    jarvis.cache_candidates = lambda *a, **k: None  # force the old path
    try:
        res["find"], (cands, how) = ms(lambda: pointer._find(word, "auto"), 1)
    finally:
        jarvis.cache_candidates = orig
    row(f"find_on_screen('{word}') tree -> OCR", res["find"], f"{len(cands)} match(es) via {how}")
    return res


def bench_jarvis(word: str, runs: int) -> dict:
    from rose import jarvis
    from rose.tools.pointer import _norm

    print("AFTER (Jarvis mode: one background watcher, reads from memory)")
    w = jarvis.Jarvis()
    w.start(thread=False)
    res = {}
    t = time.perf_counter()
    w.tick()
    time.sleep(0.12)
    w.tick()  # settled: tree or OCR read
    deadline = time.time() + 15
    while w.pending_since is not None and time.time() < deadline:
        time.sleep(0.1)
        w.tick()
    res["first_read"] = (time.perf_counter() - t) * 1000
    row("first full read (grab + tree/OCR)", res["first_read"], f"source={w.source or '-'} boxes={len(w.boxes)}"
        + (f" PAUSED: {w.paused}" if w.paused else ""))
    img = jarvis._default_grab()
    res["evidence"], ev = ms(lambda: jarvis.visual_evidence(img), runs)
    row("downscale + quantize (change hash input)", res["evidence"])
    res["compare"], _ = ms(lambda: jarvis.compare_evidence(ev, ev), runs)
    row("compare two frames", res["compare"])
    res["tick_still"], _ = ms(w.tick, runs)
    row("one watcher tick, screen unchanged", res["tick_still"])
    res["look"], out = ms(lambda: w.look(), 50)
    row("jarvis_look (cache, no screenshot)", res["look"], f"{out.get('count', 0)} boxes, target < 50 ms")
    res["look_q"], _ = ms(lambda: w.look(word), 50)
    row(f"jarvis_look('{word}')", res["look_q"])
    res["find"], got = ms(lambda: w.candidates(_norm(word), "auto"), 20)
    row(f"find from cache ('{word}')", res["find"], f"{len(got[0]) if got else 0} match(es), target < 150 ms")
    try:
        from rose import ocr_worker
        if ocr_worker.available() and img is not None:
            act = next((x for x in jarvis._windows() if x.get("active")), {})
            crop, off = jarvis._crop_to(img, (0, 0), act)
            gray, scale, _ = jarvis._ocr_input(crop)
            res["ocr_window"], _ = ms(lambda: jarvis.recognize(gray, scale, off), 1)
            row(f"OCR active window {crop.width}x{crop.height} (persistent workers, psm 11+3)", res["ocr_window"])
            full = jarvis._ocr_input(img)[0]
            res["ocr_full"], _ = ms(lambda: jarvis.recognize(full, 1.0, (0, 0)), 1)
            row(f"OCR whole screen {img.width}x{img.height} (for comparison)", res["ocr_full"])
    except Exception as e:
        row("OCR", "skipped", str(e)[:60])
    w.stop()
    return res


def bench_guard() -> None:
    from rose import guard

    print("GUARD (approval/lockdown/rate checks per call)")
    plain = lambda: "ok"  # noqa: E731
    wrapped = guard.guarded("jarvis_status", plain, read_only=True)
    n = 2000
    t = time.perf_counter()
    for _ in range(n):
        plain()
    base = (time.perf_counter() - t) / n * 1e6
    t = time.perf_counter()
    for _ in range(n):
        wrapped()
    g = (time.perf_counter() - t) / n * 1e6
    row("guard wrapper overhead per call", f"{g - base:.0f} µs", "local caller")
    from rose import jarvis
    jarvis._session_cache[0] = 0.0
    t = time.perf_counter()
    for _ in range(n):
        jarvis.session_active()
    row("Jarvis session-grant check (cached)", f"{(time.perf_counter() - t) / n * 1e6:.1f} µs")


def bench_tools() -> None:
    import asyncio

    from mcp.server.mcpserver import MCPServer

    from rose import profiles, server

    print("TOOL LIST (sent with every request; ~4 chars per token)")
    m = MCPServer(name="rose")
    server.register_tools(m)
    tools = asyncio.run(m._tool_manager.list_tools()) if asyncio.iscoroutinefunction(m._tool_manager.list_tools) \
        else m._tool_manager.list_tools()
    names = [t.name for t in tools]

    def size(sel):
        return sum(len(json.dumps({"name": t.name, "description": t.description, "inputSchema": t.parameters}))
                   for t in tools if sel is None or t.name in sel)

    for prof in ("full", "voice", "desktop"):
        sel = profiles.expand(prof, names)
        chars = size(sel)
        row(f"profile '{prof}': {len(sel) if sel else len(names)} tools", f"{chars // 4} tok", f"{chars} chars")


def bench_logs() -> None:
    import collections
    import glob

    from rose.config import LOG_DIR

    print("REAL CALLS (~/rose/logs, last 14 days, ok calls)")
    d = collections.defaultdict(list)
    for f in sorted(glob.glob(str(LOG_DIR / "20*.jsonl")))[-14:]:
        for line in open(f):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ok") and "ms" in r and r.get("tool") in (
                    "take_screenshot", "screen_ocr", "find_on_screen", "click_on_screen", "type_text", "press_keys",
                    "ui_list", "jarvis_look", "run_steps", "mouse_click"):
                d[r["tool"]].append(r["ms"])
    for t, v in sorted(d.items(), key=lambda kv: -statistics.median(kv[1])):
        v.sort()
        row(f"{t} (n={len(v)})", f"{statistics.median(v):.0f} ms", f"p90 {v[int(len(v) * 0.9)]:.0f} ms")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--word", default="File", help="visible text to look for (default: File)")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--logs", action="store_true")
    a = ap.parse_args()
    old = bench_old(a.word, a.runs)
    print()
    new = bench_jarvis(a.word, a.runs)
    print()
    print("LOOK -> FIND (ROSE side; the model round trip between calls is extra, ~2 s median)")
    before = old["look"] + old["find"]
    after = new["look"] + new["find"]
    row("before: take_screenshot + find_on_screen", before)
    row("after: jarvis_look + find from cache", after, f"{before / max(after, 0.01):.0f}x faster")
    print()
    bench_guard()
    print()
    bench_tools()
    if a.logs:
        print()
        bench_logs()
    return 0


if __name__ == "__main__":
    sys.exit(main())
