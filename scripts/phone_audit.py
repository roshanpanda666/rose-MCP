"""Read-only health and safety audit of a linked Android phone, over ADB.

    uv run python scripts/phone_audit.py [--serial IP:PORT] [--connect IP:PORT] [-o report.md] [--quick]

Answers "why is the phone glitchy?": sideloaded / unknown packages, apps holding accessibility, device
admin, overlay, notification-listener or install-package powers, battery and CPU hogs, wakelocks, storage
pressure, crash spam in the last log buffer, and how old the build and security patch are.

Every command it runs only reads state: `pm list`, `dumpsys` without reset flags, `settings get`, `getprop`,
`df`, `logcat -d`. It never installs, uninstalls, taps, grants or revokes. Output is a markdown report with
full package names, so removals can be approved afterwards by hand.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import date, datetime

SERIAL: str | None = None

# Powers worth knowing about per app. Accessibility, device admin and overlay are the classic trio behind
# both malware and "my phone feels laggy / taps go to the wrong place".
RISKY_PERMS = [
    "android.permission.BIND_ACCESSIBILITY_SERVICE",
    "android.permission.SYSTEM_ALERT_WINDOW",
    "android.permission.REQUEST_INSTALL_PACKAGES",
    "android.permission.MANAGE_EXTERNAL_STORAGE",
    "android.permission.READ_SMS",
    "android.permission.RECEIVE_SMS",
    "android.permission.READ_CALL_LOG",
    "android.permission.PROCESS_OUTGOING_CALLS",
    "android.permission.RECORD_AUDIO",
    "android.permission.CAMERA",
    "android.permission.ACCESS_BACKGROUND_LOCATION",
    "android.permission.READ_CONTACTS",
    "android.permission.QUERY_ALL_PACKAGES",
]

# Installers that mean "came from a store the user chose". Anything else is sideloaded or unattributed.
TRUSTED_INSTALLERS = {
    "com.android.vending",  # Play Store
    "com.nothing.appstore",
    "com.sec.android.app.samsungapps",
    "com.amazon.venezia",
}

VENDOR_PREFIXES = ("com.nothing.", "com.android.", "com.google.android.", "com.mediatek.", "com.qualcomm.")


def adb(*args: str, timeout: int = 90) -> str:
    cmd = ["adb"] + (["-s", SERIAL] if SERIAL else []) + list(args)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return f"<<error: {e}>>"
    return (p.stdout or "") + (p.stderr if p.returncode and not p.stdout else "")


def sh(cmd: str, timeout: int = 90) -> str:
    return adb("shell", cmd, timeout=timeout)


def section(title: str) -> str:
    return f"\n## {title}\n"


def table(headers: list[str], rows: list[list[str]], empty: str = "_nothing found_") -> str:
    if not rows:
        return empty + "\n"
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return "\n".join(out) + "\n"


def pick_serial(wanted: str | None, connect: str | None) -> str | None:
    if connect:
        print(adb("connect", connect, timeout=20).strip(), file=sys.stderr)
        time.sleep(1)
    out = adb("devices")
    devices = [ln.split("\t")[0] for ln in out.splitlines()[1:] if ln.strip().endswith("device")]
    if wanted:
        if wanted not in devices:
            sys.exit(f"serial {wanted} is not in `adb devices`:\n{out}")
        return wanted
    if not devices:
        sys.exit(f"no device online. Turn on Wireless debugging and pass --connect IP:PORT.\n{out}")
    if len(devices) > 1:
        print(f"several devices, using {devices[0]} (override with --serial): {devices}", file=sys.stderr)
    return devices[0]


# --- sections ---------------------------------------------------------------


def device_info() -> str:
    props = {k: sh(f"getprop {k}").strip() for k in (
        "ro.product.manufacturer", "ro.product.model", "ro.build.version.release",
        "ro.build.version.sdk", "ro.build.version.security_patch", "ro.build.display.id",
        "ro.build.date", "ro.boot.verifiedbootstate", "ro.debuggable", "ro.secure",
    )}
    patch, stale = props["ro.build.version.security_patch"], ""
    try:
        age = (date.today() - datetime.strptime(patch, "%Y-%m-%d").date()).days
        stale = f" ({age} days old{' — behind, update available' if age > 90 else ''})"
    except ValueError:
        pass
    uptime = sh("uptime").strip()
    rows = [[k, v] for k, v in props.items()]
    rows.append(["security patch age", patch + stale])
    rows.append(["uptime", uptime])
    boot = props["ro.boot.verifiedbootstate"]
    note = ""
    if boot and boot.lower() != "green":
        note = f"\n> **Verified boot is `{boot}`, not `green`** — the bootloader is unlocked or the system is modified.\n"
    if props["ro.debuggable"] == "1":
        note += "\n> **ro.debuggable=1** — this is not a stock user build.\n"
    return section("Device, build and update status") + table(["item", "value"], rows) + note


def packages() -> tuple[str, list[str], dict[str, str]]:
    """Third-party packages with their installer, flagging sideloads."""
    raw = sh("pm list packages -3 -i -u")
    pkgs: dict[str, str] = {}
    for ln in raw.splitlines():
        m = re.match(r"package:(\S+?)\s+installer=(\S+)", ln.strip())
        if m:
            pkgs[m.group(1)] = m.group(2)
        elif ln.startswith("package:"):
            pkgs[ln.strip()[8:].split()[0]] = "null"
    enabled = set()
    for ln in sh("pm list packages -3 -e").splitlines():
        if ln.startswith("package:"):
            enabled.add(ln.strip()[8:])
    rows, suspicious = [], []
    for pkg, inst in sorted(pkgs.items()):
        sideloaded = inst not in TRUSTED_INSTALLERS
        flags = []
        if sideloaded:
            flags.append("sideloaded" if inst in ("null", "com.android.shell", "adb") else f"installer {inst}")
        if pkg not in enabled:
            flags.append("disabled/uninstalled-for-user")
        if sideloaded and pkg.startswith(VENDOR_PREFIXES):
            flags.append("vendor-looking name, not from a store — check closely")
        if sideloaded and re.fullmatch(r"[a-z]{2,}\.[a-z0-9]{6,}(\.[a-z0-9]+)?", pkg):
            flags.append("random-looking name")
        if sideloaded:
            suspicious.append(pkg)
        rows.append([pkg, inst, ", ".join(flags) or "ok"])
    body = section(f"Third-party apps ({len(pkgs)}, {len(suspicious)} not from a store)")
    if suspicious:
        body += "Not installed by a store — these are the ones to look at first:\n\n"
        body += "".join(f"- `{p}`\n" for p in suspicious) + "\n"
    body += table(["package", "installer", "flags"], rows)
    return body, sorted(pkgs), pkgs


def powers(pkgs: list[str], quick: bool) -> str:
    body = section("High-risk powers")

    acc_on = sh("settings get secure accessibility_enabled").strip()
    acc = sh("settings get secure enabled_accessibility_services").strip()
    body += f"**Accessibility** (enabled={acc_on}): services granted — a service here can read every screen and tap for you.\n\n"
    body += table(["component"], [[c] for c in acc.split(":") if c and c != "null"])

    listeners = sh("settings get secure enabled_notification_listeners").strip()
    body += "\n**Notification listeners** (read every notification, incl. OTP codes):\n\n"
    body += table(["component"], [[c] for c in listeners.split(":") if c and c != "null"])

    dp = sh("dumpsys device_policy")
    admins = sorted(set(re.findall(r"(?:Admin|ComponentInfo)\{?([\w.]+)/[\w.$]+", dp)))
    body += "\n**Device admin / owner** (can lock, wipe, and resists uninstall):\n\n"
    body += table(["package"], [[a] for a in admins])
    if "Device Owner" in dp or "Profile Owner" in dp:
        body += "\n> device/profile owner present — see `adb shell dumpsys device_policy` in full.\n"

    overlay = sh("cmd appops query-op SYSTEM_ALERT_WINDOW allow")
    body += "\n**Draw-over-other-apps (overlay)** — common cause of ghost taps, tap-jacking and black flashes:\n\n"
    body += table(["package"], [[p.strip()] for p in overlay.splitlines() if p.strip() and "No operations" not in p])

    for op, label in (("REQUEST_INSTALL_PACKAGES", "Install unknown apps"),
                      ("GET_USAGE_STATS", "Usage access"),
                      ("BIND_ACCESSIBILITY_SERVICE", "Accessibility appop")):
        o = sh(f"cmd appops query-op {op} allow")
        hits = [[p.strip()] for p in o.splitlines() if p.strip() and "No operations" not in p and "Unknown" not in p]
        body += f"\n**{label} ({op})**:\n\n" + table(["package"], hits)

    vpn = sh("settings get global always_on_vpn_app").strip()
    body += f"\n**Always-on VPN app**: `{vpn or 'none'}`\n"
    body += f"**Unknown-sources (legacy global)**: `{sh('settings get global install_non_market_apps').strip()}`\n"
    body += f"**ADB over network enabled**: `{sh('getprop service.adb.tcp.port').strip() or 'off'}`\n"

    if quick:
        return body + "\n_(--quick: per-app granted permission scan skipped)_\n"

    body += "\n### Granted risky permissions, per third-party app\n\n"
    rows = []
    for pkg in pkgs:
        d = sh(f"dumpsys package {pkg}", timeout=30)
        granted = {p for p in RISKY_PERMS if re.search(rf"{re.escape(p)}: granted=true", d)}
        granted |= {p for p in RISKY_PERMS if re.search(rf"^\s*{re.escape(p)}$", d, re.M) and "granted=" not in d}
        if granted:
            rows.append([pkg, ", ".join(sorted(p.rsplit('.', 1)[-1] for p in granted))])
    body += table(["package", "granted"], rows)
    return body


def battery() -> str:
    body = section("Battery")
    b = sh("dumpsys battery")
    keep = [ln.strip() for ln in b.splitlines() if re.search(r"level|health|temperature|status|scale|present", ln)]
    body += "```\n" + "\n".join(keep) + "\n```\n"

    uids = {}
    for ln in sh("pm list packages -U").splitlines():
        m = re.match(r"package:(\S+)\s+uid:(\d+)", ln.strip())
        if m:
            uids[m.group(2)] = m.group(1)

    stats = sh("dumpsys batterystats --charged", timeout=180)
    power = stats.split("Estimated power use (mAh):", 1)
    rows = []
    if len(power) > 1:
        for ln in power[1].splitlines()[1:60]:
            m = re.match(r"\s*Uid (\w+): ([\d.]+)", ln)
            if m:
                uid = str(int(m.group(1), 16)) if not m.group(1).isdigit() else m.group(1)
                rows.append([uids.get(uid, f"uid {m.group(1)}"), m.group(2)])
            elif re.match(r"\s*(Screen|Cell|Wifi|Bluetooth|Idle|Camera|Flashlight|GPS)", ln):
                rows.append([ln.strip().split(":")[0], ln.strip().split(":")[-1].strip()])
            elif ln.strip() and not ln.startswith("    "):
                break
    body += "\n**Estimated power use since last full charge (mAh, biggest first-ish):**\n\n"
    body += table(["who", "mAh"], rows[:25], "_batterystats gave no power estimate (phone may have been reset recently)_")

    wl = re.findall(r"Wake lock (\S+) (\S+).*?realtime", stats)
    top = Counter(uids.get(u, u) for u, _ in wl).most_common(12)
    body += "\n**Apps holding wakelocks (keep the CPU awake, drain battery, cause stutter):**\n\n"
    body += table(["app/uid", "wakelock entries"], [[k, v] for k, v in top])

    pw = sh("dumpsys power")
    held = re.findall(r"(PARTIAL_WAKE_LOCK|SCREEN_BRIGHT_WAKE_LOCK|FULL_WAKE_LOCK)\s+'([^']*)'.*?\(uid=(\d+)", pw)
    body += "\n**Wakelocks held right now:**\n\n"
    body += table(["type", "tag", "owner"], [[t, tag, uids.get(u, f"uid {u}")] for t, tag, u in held[:20]])

    thermal = sh("dumpsys thermalservice")
    m = re.search(r"Thermal Status: (\d+)", thermal)
    if m and m.group(1) != "0":
        body += f"\n> **Thermal status {m.group(1)}** (0 = none) — the phone is throttling, which looks exactly like 'glitchy'.\n"
    return body


def cpu_and_memory() -> str:
    body = section("CPU and memory")
    top = sh("top -b -n 1 -m 15 -o %CPU,RES,ARGS", timeout=60)
    if "<<error" in top or "Unknown option" in top or not top.strip():
        top = sh("top -b -n 1 -m 15", timeout=60)
    body += "**Top processes by CPU:**\n\n```\n" + "\n".join(top.splitlines()[:22]) + "\n```\n"

    cpu = sh("dumpsys cpuinfo")
    body += "\n**dumpsys cpuinfo (load averages and per-process share):**\n\n```\n"
    body += "\n".join(cpu.splitlines()[:25]) + "\n```\n"

    mem = sh("dumpsys meminfo")
    tail = mem.split("Total RAM:", 1)
    body += "\n**RAM:**\n\n```\nTotal RAM:" + ("\n".join(tail[1].splitlines()[:8]) if len(tail) > 1 else " ?") + "\n```\n"

    procs = sh("dumpsys activity processes | grep -c ProcessRecord").strip()
    body += f"\nRunning process records: `{procs}`\n"
    return body


def storage() -> str:
    body = section("Storage")
    body += "```\n" + sh("df -h /data /storage/emulated 2>/dev/null").strip() + "\n```\n"
    ds = sh("dumpsys diskstats")
    keep = [ln for ln in ds.splitlines() if re.search(r"Free|Size|Cache|System|Data|App", ln)]
    body += "\n```\n" + "\n".join(keep[:20]) + "\n```\n"
    m = re.search(r"/data\s+\S+\s+\S+\s+\S+\s+(\d+)%", sh("df /data"))
    if m and int(m.group(1)) > 90:
        body += f"\n> **/data is {m.group(1)}% full** — above ~90% Android slows down badly and apps misbehave.\n"
    return body


def crashes() -> str:
    """Crash/ANR spam is the most direct evidence of what is actually glitching."""
    body = section("Recent crashes and ANRs")
    log = adb("logcat", "-b", "crash", "-d", "-t", "400", timeout=60)
    pkgs = Counter(re.findall(r"Process: ([\w.]+)", log) + re.findall(r"FATAL EXCEPTION.*?\n.*?Process: ([\w.]+)", log))
    body += table(["package", "crash lines"], [[k, v] for k, v in pkgs.most_common(15)],
                  "_crash buffer empty (or cleared by a recent reboot)_")
    anr = sh("ls -lt /data/anr 2>/dev/null | head -10")
    if anr.strip() and "No such" not in anr and "Permission denied" not in anr:
        body += "\n**Recent ANR traces:**\n\n```\n" + anr.strip() + "\n```\n"
    main = adb("logcat", "-b", "main", "-d", "-t", "600", timeout=60)
    loops = Counter(re.findall(r"ActivityManager.*?Process ([\w.]+) .*?has died", main))
    if loops:
        body += "\n**Processes dying repeatedly:**\n\n" + table(["package", "deaths"], [[k, v] for k, v in loops.most_common(10)])
    return body


def main() -> None:
    global SERIAL
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--serial", help="adb serial / IP:PORT to audit")
    ap.add_argument("--connect", help="adb connect this IP:PORT first")
    ap.add_argument("--quick", action="store_true", help="skip the per-app permission scan")
    ap.add_argument("-o", "--out", help="write the markdown report here as well as stdout")
    a = ap.parse_args()

    SERIAL = pick_serial(a.serial, a.connect)
    print(f"auditing {SERIAL} (read-only)...", file=sys.stderr)

    report = [f"# Phone audit — {SERIAL} — {datetime.now():%Y-%m-%d %H:%M}",
              "\nRead-only. Nothing was installed, removed, granted or revoked.\n",
              device_info()]
    pkg_body, pkg_list, _ = packages()
    report.append(pkg_body)
    report.append(powers(pkg_list, a.quick))
    report.append(battery())
    report.append(cpu_and_memory())
    report.append(storage())
    report.append(crashes())
    report.append("\n---\nReview the flagged packages before removing anything: "
                  "`adb shell pm list packages -3 -i` shows where each came from.\n")

    text = "\n".join(report)
    print(text)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
        print(f"\nwritten to {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
