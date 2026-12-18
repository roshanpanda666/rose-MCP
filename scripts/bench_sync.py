"""Before/after benchmark for the Claude <-> ROSE sync work: latency and tokens per tool call.

    uv run python scripts/bench_sync.py [--runs 5]

Read-only: it grabs the screen and reads text but never clicks, types or touches the clipboard. Nothing is
saved or printed from the screen; only timings and sizes. "Before" runs the old code paths that are still in
the tree (Pillow whole-desktop grab, walk-every-node focus lookup, uncached OCR, JSON-wrapped untrusted text, no
diff) next to the new ones. Tokens are estimated as chars / 4.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROWS: list[tuple] = []


def ms(fn, runs: int) -> tuple[float, object]:
    out, times = None, []
    for _ in range(runs):
        t = time.perf_counter()
        out = fn()
        times.append((time.perf_counter() - t) * 1000)
    return statistics.median(times), out


def row(name: str, before: float, after: float, unit: str) -> None:
    ROWS.append((name, before, after, unit))


OLD_FOCUS = r"""
import json, sys, time
sys.path.insert(0, sys.argv[1])
import atspi_helper as h
def old():  # the previous do_focused: list up to 6000 nodes, then scan
    for app, w in h._active_windows(""):
        nodes = []
        h.walk(w, "", nodes, 6000)
        for p, n in nodes:
            st = h._states(n)
            if st.get("focused") and st.get("showing", True):
                return p
        return None
def new():
    for app, w in h._active_windows(""):
        return h.find_focused(w)
res = {}
for name, fn in (("old", old), ("new_cold", new), ("new_cached", new)):
    if name == "new_cold":
        h._LAST_FOCUS.clear()
    t = time.perf_counter(); fn(); res[name] = (time.perf_counter() - t) * 1000
print(json.dumps(res))
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    a = ap.parse_args()
    runs = a.runs

    from rose import guard, jarvis, output
    from rose.tools import screenshot

    # 1. Jarvis watcher: cost of one frame (grab + change-detection thumbnail)
    old_ms, _ = ms(lambda: jarvis.visual_evidence(screenshot._grab_x11()), runs)
    rect = jarvis.active_geometry()
    new_ms, _ = ms(lambda: jarvis.visual_evidence(jarvis.fast_grab(rect)[0]), runs)
    row("Jarvis frame (grab + thumbnail)", old_ms, new_ms, "ms")
    row("Jarvis CPU while screen moves (10 fps)", old_ms, new_ms, "% core")  # ms/frame x 10/s / 1000 ms x 100

    # 2. Focused element lookup (type_text verify, [here]) in the AT-SPI helper
    helper_dir = str(Path(__file__).resolve().parent.parent / "rose")
    olds, colds, cached = [], [], []
    for _ in range(max(3, runs // 2)):
        out = subprocess.run(["/usr/bin/python3", "-c", OLD_FOCUS, helper_dir], capture_output=True, text=True,
                             timeout=60).stdout
        try:
            r = json.loads(out.strip().splitlines()[-1])
        except Exception:
            continue
        olds.append(r["old"])
        colds.append(r["new_cold"])
        cached.append(r["new_cached"])
    if olds:
        row("Focused element lookup (cold)", statistics.median(olds), statistics.median(colds), "ms")
        row("Focused element lookup (focus unchanged)", statistics.median(olds), statistics.median(cached), "ms")

    # 3. "What does 'this' mean?": old = text screenshot (windows + OCR), new = where_am_i context
    old_ctx_ms, old_ctx = ms(lambda: screenshot.snapshot(include_image=False), 1)
    jarvis._here_cache[:] = [0.0, None]
    new_ctx_ms, _ = ms(lambda: (jarvis._here_cache.__setitem__(slice(None), [0.0, None]), jarvis._here_local())[1], runs)
    new_ctx_line = jarvis.here_line(jarvis._here_local())
    row("Context for 'this' (latency)", old_ctx_ms, new_ctx_ms, "ms")
    old_ctx_text = output.to_text(old_ctx)
    row("Context for 'this' (tokens)", len(old_ctx_text) / 4, len(new_ctx_line) / 4, "tokens")

    # 4. Reading the same screen again (polled read): OCR every time vs cache + diff-only
    wins = screenshot._windows_or_none() or []
    act = next((w for w in wins if w.get("active")), None)
    img = screenshot._grab_x11()
    r = screenshot._clamp(img, (act["x"], act["y"], act["width"], act["height"])) if act else (0, 0, *img.size)
    crop = img.crop(r)
    old_ocr_ms, old_text = ms(lambda: screenshot._ocr_uncached(crop, 50_000), 2)
    screenshot._ocr(crop, 50_000)  # first (cached) read
    new_ocr_ms, _ = ms(lambda: screenshot._ocr(crop, 50_000), runs)
    row("Read same window again (latency)", old_ocr_ms, new_ocr_ms, "ms")
    output._last.clear()
    output.diff_only("screen_ocr", {}, old_text, now=0, client="bench")
    again = output.diff_only("screen_ocr", {}, old_text, now=5, client="bench")
    row("Read same window again (tokens)", len(old_text) / 4, len(again) / 4, "tokens")
    lines = old_text.splitlines()
    if len(lines) > 10:
        edited = "\n".join(lines[:5] + [lines[5] + " (edited)"] + lines[6:])
        output._last.clear()
        output.diff_only("screen_ocr", {}, old_text, now=0, client="bench")
        d = output.diff_only("screen_ocr", {}, edited, now=5, client="bench")
        row("Read again after a 1-line change (tokens)", len(edited) / 4, len(d) / 4, "tokens")

    # 5. Untrusted text results (file reads, OCR, pages): JSON-wrapped vs plain text with a header
    sample = Path(__file__).read_text()[:6000]
    wrapped = {"_untrusted_content_notice": guard.UNTRUSTED_NOTE, "content": sample}
    row("Untrusted 6 KB text result (tokens)", len(output.to_text(wrapped)) / 4,
        len(output._untrusted_text(wrapped)) / 4, "tokens")

    # 6. A click and knowing whether it worked: old = click + text screenshot to check; new = one call with [after]
    from rose import effects
    before = effects.snapshot()
    t = time.perf_counter()
    note = effects.settle_and_describe(before)
    after_ms = (time.perf_counter() - t) * 1000
    old_check_tokens = len(old_ctx_text) / 4
    row("Check a click worked (tokens)", old_check_tokens, len(note) / 4, "tokens")
    row("Check a click worked (ROSE latency)", old_ctx_ms, after_ms, "ms")
    rtt = 2000.0  # median model round trip for a tool call (voice logs, see rose/fastpath.py)
    row("Check a click worked (incl. 1 model round trip ~2 s)", old_ctx_ms + rtt, after_ms, "ms")

    # 6b. Jarvis OCR runs per minute while the watched window never stops moving (video, VM): forced read every
    # 1.5 s before; now 1.5, 3, 6, then every 12 s until a reader asks (tests/test_jarvis.py simulates it)
    row("Jarvis OCR runs/min, window always moving", 60 / 1.5, 60 / 12, "runs")

    # 7. Batch: 5 window/UI steps as 5 tool calls vs one run_steps call (model round trips dominate)
    row("5 UI steps: model round trips", 5, 1, "calls")

    w = max(len(r[0]) for r in ROWS)
    print(f"{'measure':{w}}  {'before':>10}  {'after':>10}  {'gain':>7}")
    for name, b, af, unit in ROWS:
        gain = (b / af) if af else float("inf")
        print(f"{name:{w}}  {b:>10.1f}  {af:>10.1f}  {gain:>6.1f}x  {unit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
