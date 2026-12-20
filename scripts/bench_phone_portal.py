"""Time Portal (ContentProvider over ADB) vs uiautomator dump on the same phone screens (BENCHMARKS.md section 5).

Usage: python scripts/bench_phone_portal.py <adb serial> [runs per screen]. Portal's accessibility service must be on.

Each sample = full round trip + parse into the same item list phone_ui_list builds (labelled nodes).
Methods are interleaved per sample so screen state / thermal drift hits both equally.
"""
import json, re, statistics, subprocess, sys, time
import xml.etree.ElementTree as ET

S = sys.argv[1]
N = int(sys.argv[2]) if len(sys.argv) > 2 else 10
SCREENS = [  # (name, launch command or None = leave as is)
    ("current app (Claude)", None),
    ("home launcher", "input keyevent KEYCODE_HOME"),
    ("Settings", "am start -W -a android.settings.SETTINGS"),
    ("Chrome", "monkey -p com.android.chrome -c android.intent.category.LAUNCHER 1"),
    ("Contacts", "monkey -p com.google.android.contacts -c android.intent.category.LAUNCHER 1"),
]
BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def adb(*a, timeout=30):
    return subprocess.run(["adb", "-s", S, *a], capture_output=True, timeout=timeout).stdout.decode(errors="replace")


def ui_dump():
    raw = adb("exec-out", "uiautomator", "dump", "/dev/tty")
    xml = raw[raw.find("<?xml"):raw.rfind(">") + 1]
    items = []
    for n in ET.fromstring(xml).iter("node"):
        m = BOUNDS.match(n.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        label = n.get("text", "") or n.get("content-desc", "")
        if label:
            items.append(label)
    return items


def portal():
    raw = adb("shell", "content", "query", "--uri", "content://com.mobilerun.portal/a11y_tree_full")
    body = json.loads(raw[raw.index("result=") + 7:])
    if body.get("status") != "success":
        raise RuntimeError(body)
    root = json.loads(body["result"])
    items = []

    def walk(n):
        b = n.get("boundsInScreen") or {}
        if b.get("right", 0) > b.get("left", 0) and b.get("bottom", 0) > b.get("top", 0):
            label = n.get("text", "") or n.get("contentDescription", "")
            if label:
                items.append(label)
        for c in n.get("children", []) or []:
            walk(c)

    for r in (root if isinstance(root, list) else [root]):
        walk(r)
    return items


def timed(fn):
    t = time.perf_counter()
    items = fn()
    return (time.perf_counter() - t) * 1000, items


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


allu, allp = [], []
print(f"| Screen | n | uiautomator median | uiautomator p90 | Portal median | Portal p90 | labels (ui / Portal) |")
print("|---|---|---|---|---|---|---|")
for name, cmd in SCREENS:
    if cmd:
        adb("shell", cmd)
        time.sleep(2.5)
    timed(ui_dump); timed(portal)  # warm-up, not counted
    u, p, lu, lp = [], [], set(), set()
    for i in range(N):
        order = (ui_dump, portal) if i % 2 == 0 else (portal, ui_dump)
        for fn in order:
            ms, items = timed(fn)
            (u if fn is ui_dump else p).append(ms)
            (lu if fn is ui_dump else lp).update(items)
    allu += u; allp += p
    print(f"| {name} | {N} | {statistics.median(u):.0f} ms | {pct(u, 90):.0f} ms | {statistics.median(p):.0f} ms | "
          f"{pct(p, 90):.0f} ms | {len(lu)} / {len(lp)} (shared {len(lu & lp)}) |", flush=True)
print(f"| **all** | {len(allu)} | {statistics.median(allu):.0f} ms | {pct(allu, 90):.0f} ms | "
      f"{statistics.median(allp):.0f} ms | {pct(allp, 90):.0f} ms | |")
