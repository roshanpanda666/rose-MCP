"""Time ROSE's phone tools on the real phone (BENCHMARKS.md section 7). Harmless: it only opens Settings, taps the
Settings title and the "Storage" row, and goes back.

Usage: python scripts/bench_phone_tools.py [runs] [case ...]     (the phone must be unlocked and connected)

Prints one line per case (ms) and a JSON line. Calls the tool functions directly, so approvals are not in the numbers.
Compare two versions of the code by setting PYTHONPATH.
"""
from __future__ import annotations

import json
import statistics
import sys
import time

import rose
from rose.common import ToolError
from rose.tools import phone, phone_actions as A, phone_macros as M

PKG = "com.android.settings"
ROW = "Storage"
STILL = {"still": A.QUICK} if hasattr(A, "QUICK") else {}  # the version before the helper has no such argument
SETTLE = 1.2  # untimed, between runs: the screen is at rest before the next sample


def front() -> str:
    return str(phone._adb("shell", "dumpsys window | grep -m1 mCurrentFocus"))


def guard() -> None:
    """Before every sample: no tap may land in another app, so stop as soon as Settings isn't in front."""
    if PKG not in front():
        raise SystemExit(f"Settings is not in front ({front().strip()[-90:]}): someone may be using the phone. Stopping.")


def settings_home() -> None:
    phone._adb("shell", "am start -W -a android.settings.SETTINGS -f 0x14008000")
    time.sleep(SETTLE)
    guard()


def inside(nodes) -> bool:
    """The Storage page is open. Its title isn't in the page's text, so look for "Storage manager" / "... GB total"."""
    texts = [n["text"].strip() for n in nodes if n["pkg"] == PKG]
    return "Search settings" not in texts and any(t == "Storage manager" or t.endswith("GB total") for t in texts)


def flow() -> None:
    """What a macro does: wake check, open an app, wait for it, tap a label, wait for the page, read it, back."""
    A._awake()
    M._start("-a", "android.settings.SETTINGS")
    assert M._wait_pkg(PKG, 10, min_labels=6)
    assert M._tap_label((ROW,), PKG, 6, **STILL)
    assert A._wait_ui(inside, 8, **STILL)
    assert M._labels(PKG)
    phone.phone_key("back")


CASES = {  # name -> (prepare each run?, call)
    "phone_tap": (False, lambda: phone.phone_tap(281, 335, coords="phone")),
    "phone_ui_list": (False, lambda: A.phone_ui_list()),
    "phone_screenshot": (False, lambda: phone.phone_screenshot()),
    "phone_screenshot image": (False, lambda: phone.phone_screenshot(include_image=True)),
    "phone_click_text": (True, lambda: A.phone_click_text(ROW)),
    "click just after app start": (True, lambda: A.phone_click_text(ROW)),
    "macro step: awake check": (False, lambda: A._awake()),
    "macro step: wait for label": (False, lambda: A._wait_ui(lambda ns: any(n["text"] == ROW for n in ns), 5, **STILL)),
    "macro step: tap label": (True, lambda: M._tap_label((ROW,), PKG, 6, **STILL)),
    "macro: home": (True, lambda: M.phone_macro("home")),
    "macro: 5-step flow": (True, flow),
}


TRACE: list[str] = []  # what one sample asked the phone helper and adb


def trace(mod, name: str) -> None:
    call = getattr(mod, name)

    def traced(*a, **k):
        t, why = time.monotonic(), ""
        try:
            return call(*a, **k)
        except Exception as e:
            why = " " + repr(e)[:90]
            raise
        finally:
            TRACE.append(f"{' '.join(map(str, a))[:60]} {(time.monotonic() - t) * 1000:.0f} ms{why}")

    setattr(mod, name, traced)


def main() -> None:
    trace(phone, "_adb")
    if STILL:
        trace(phone.phone_fast, "_ask")
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    wanted = sys.argv[2:] or list(CASES)
    print("rose from", rose.__file__)
    out = {}
    settings_home()
    for name in wanted:
        fresh, call = CASES[name]
        ms, wrong = [], 0
        for i in range(runs):
            if fresh or i == 0:
                settings_home()
            else:
                time.sleep(0.25)
                guard()
            if name in ("phone_click_text", "macro step: tap label"):
                time.sleep(2.2)  # an ordinary click: past the 3 s after an app start in which ROSE waits for calm
                guard()
            TRACE.clear()
            t = time.monotonic()
            try:
                call()
            except (ToolError, AssertionError) as e:
                wrong += 1
                print("  failed:", name, repr(e)[:160])
                continue
            ms.append((time.monotonic() - t) * 1000)
            if STILL and ms[-1] > 1200 and "flow" not in name:
                print(f"  slow: {name} {ms[-1]:.0f} ms: {'; '.join(TRACE)}")
            if name in ("phone_click_text", "click just after app start", "macro step: tap label"):  # did the tap really open the page?
                time.sleep(SETTLE)
                if not inside(A._ui()):
                    wrong += 1
        if ms:
            ms.sort()
            out[name] = {"n": len(ms), "p50": round(statistics.median(ms), 1), "min": round(ms[0], 1),
                         "p90": round(ms[int(0.9 * (len(ms) - 1))], 1), "max": round(ms[-1], 1), "wrong": wrong}
            print(f"{name:28} n={len(ms):2} p50={out[name]['p50']:8} p90={out[name]['p90']:8} "
                  f"min={out[name]['min']:8} max={out[name]['max']:8} wrong={wrong}", flush=True)
    settings_home()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
