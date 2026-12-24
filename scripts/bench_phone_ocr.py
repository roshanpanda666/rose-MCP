"""Would a live OCR cache of the phone screen beat the fast tree reads (rose/phone_fast.py)? BENCHMARKS.md section 7.

A prototype for measuring only: nothing in ROSE uses it. A thread keeps taking screenshots through the kept-open
helper, reads the changed parts with rose/ocr.py and keeps the newest text in memory, the way laptop Jarvis does.
Harmless: it only opens Settings, taps "Storage" and goes back. Frames stay in memory and are dropped at the end.

Usage: python scripts/bench_phone_ocr.py [runs] [longest screenshot side ...]
"""
from __future__ import annotations

import statistics
import sys
import threading
import time
from io import BytesIO

import bench_phone_tools as B
from PIL import Image

from rose import ocr, phone_fast
from rose.tools import phone, phone_actions as A


class Live:
    """The newest screen text: `lines` = [(text, x, y in phone pixels)] of a screenshot asked for at `taken`."""

    def __init__(self, side: int, pause: float = 0.05):
        self.side, self.pause, self.stop = side, pause, False
        self.lines, self.taken, self.frames, self.bytes = [], 0.0, 0, 0
        self.shot_ms, self.ocr_ms = [], []
        self.new = threading.Condition()
        self.error = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def once(self) -> None:
        t0 = time.monotonic()
        w, _, jpeg = phone_fast.shot(self.side, 75)
        t1 = time.monotonic()
        img = Image.open(BytesIO(jpeg)).convert("RGB")
        tsv = ocr.tsv(img)
        t2 = time.monotonic()
        k = w / img.width
        words: dict[str, list] = {}
        for row in (tsv or "").splitlines()[2:]:
            f = row.split("\t")
            words.setdefault(f[2], []).append((f[11], *map(int, f[6:10])))
        lines = [(" ".join(x[0] for x in ws), (min(x[1] for x in ws) + max(x[1] + x[3] for x in ws)) / 2 * k,
                  (min(x[2] for x in ws) + max(x[2] + x[4] for x in ws)) / 2 * k) for ws in words.values()]
        self.shot_ms.append((t1 - t0) * 1000)
        self.ocr_ms.append((t2 - t1) * 1000)
        with self.new:
            self.lines, self.taken = lines, t0
            self.frames += 1
            self.bytes += len(jpeg)
            self.new.notify_all()

    def run(self) -> None:
        while not self.stop:
            try:
                self.once()
            except Exception as e:  # noqa: BLE001 - reported by wait()
                self.error = e
                return
            time.sleep(self.pause)

    def wait(self, pred, after: float, seconds: float = 8):
        """Lines of the first screenshot taken after `after` that pred accepts."""
        end = time.monotonic() + seconds
        with self.new:
            while not (self.taken >= after and pred(self.lines)):
                if self.error or not self.new.wait(max(0.0, end - time.monotonic())):
                    raise SystemExit(f"live OCR never saw it ({self.error}): {[x[0] for x in self.lines][:20]}")
            return self.lines


def page_open(lines) -> bool:
    texts = [x[0].lower() for x in lines]
    return any("storage manager" in t or "gb total" in t for t in texts) and not any("search settings" in t
                                                                                     for t in texts)


def helper_cpu() -> float:
    """Seconds of phone CPU the helper has used."""
    f = phone._adb("shell", f"cat /proc/$(pidof {phone_fast.PROC} | cut -d' ' -f1)/stat").rsplit(")", 1)[-1].split()
    return (int(f[11]) + int(f[12])) / 100


def show(name: str, ms: list[float]) -> None:
    ms = sorted(ms)
    print(f"  {name:46} n={len(ms):2} p50={statistics.median(ms):7.1f} min={ms[0]:7.1f} max={ms[-1]:7.1f}", flush=True)


def timed(call) -> float:
    t = time.monotonic()
    call()
    return (time.monotonic() - t) * 1000


def main() -> None:
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 6
    sides = [int(s) for s in sys.argv[2:]] or [1024, 1600]
    ocr.tsv(Image.new("RGB", (400, 200), "white"))  # load the models first, untimed
    print("fast tree reads")
    B.settings_home()
    A._screen()
    show("read a still screen", [timed(A._screen) for _ in range(runs)])
    tree = [n for n in A._screen() if n["text"]]
    ms = []
    for _ in range(runs):
        B.settings_home()
        A._screen()
        n = next(n for n in A._screen() if n["text"] == B.ROW)
        B.guard()
        t = time.monotonic()
        assert A._tap_seen(n) and A._wait_ui(B.inside, 8, still=A.QUICK)
        ms.append((time.monotonic() - t) * 1000)
    show("tap, then the new page is read", ms)

    for side in sides:
        print(f"live OCR, screenshots {side} px")
        B.settings_home()
        ocr.forget()
        live = Live(side)
        show("first read: screenshot + full OCR", [timed(live.once)])
        live.thread.start()
        try:
            lines = live.wait(lambda ls: True, time.monotonic())
            show("read a still screen, from memory", [timed(lambda: list(live.lines)) for _ in range(runs)])
            show("read a still screen, screenshot taken after asking",
                 [timed(lambda: live.wait(lambda ls: True, time.monotonic())) for _ in range(runs)])
            exact = [n for n in tree if any(x[0] == n["text"] for x in lines)]
            near = [n for n in exact if any(x[0] == n["text"] and n["x1"] - 12 <= x[1] <= n["x2"] + 12
                                            and abs(x[2] - n["y"]) <= 40 for x in lines)]
            print(f"  labels read exactly {len(exact)} of {len(tree)}, of those in the right place {len(near)}; "
                  f"misread: {[n['text'] for n in tree if n not in exact]}")
            f0, b0, c0, p0, t0 = live.frames, live.bytes, time.process_time(), helper_cpu(), time.monotonic()
            time.sleep(5)
            s = time.monotonic() - t0
            print(f"  cost on a still screen: {(live.frames - f0) / s:.1f} screenshots/s, "
                  f"{(live.bytes - b0) / s / 1024:.0f} KB/s, laptop CPU {(time.process_time() - c0) / s:.0%} of a core, "
                  f"phone CPU {(helper_cpu() - p0) / s:.0%} of a core")
            ms = []
            for _ in range(runs):
                B.settings_home()
                row = next(x for x in live.wait(lambda ls: any(x[0] == B.ROW for x in ls), time.monotonic())
                           if x[0] == B.ROW)
                B.guard()
                t = time.monotonic()
                phone_fast.tap(round(row[1]), round(row[2]))
                live.wait(page_open, t)
                ms.append((time.monotonic() - t) * 1000)
            show("tap, then the new page is read", ms)
            show("one screenshot", live.shot_ms)
            show("OCR of one screenshot (changed parts)", live.ocr_ms)
        finally:
            live.stop = True
            live.thread.join(10)
            ocr.forget()
    B.settings_home()
    phone._adb("shell", "input keyevent KEYCODE_HOME")


if __name__ == "__main__":
    main()
