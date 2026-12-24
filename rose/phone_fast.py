"""Fast phone reads and taps: one kept-open helper process on the phone instead of an adb session per action.

The laptop pointer got fast by keeping one X connection open and waiting for the screen instead of sleeping
(rose/xinput.py). This is the same for the phone. `uiautomator dump` starts a Java VM and waits for a second of
quiet on every read (~2.3 s), and each `adb shell` is several round trips (~80 ms). Here a small helper
(android/phone-helper/RoseUi.java) stays running at the far end of one `adb shell`, and a read, a tap or a key press
is one line there and one answer back.

* No open port and no app to install: the helper runs as the shell user, like `uiautomator` and `input` do, and only
  over ROSE's own adb link. It holds the accessibility connection for 5 s after a read and ends with the link.
* It decides nothing. Approvals, confirm rules and element matching run on the laptop, before anything is sent.
* tap_node() has the phone check that the element is still where it was read, so a tap never uses old coordinates.
* Every call raises Unavailable when the helper can't be used and nothing was done: the caller then takes the old adb
  path. If the link drops after a tap was sent, that is a ToolError instead: tapping again could press twice.

Turn off with phone_fast = false in config.toml.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import hashlib
import os
import select
import subprocess
import threading
import time
import zlib
from pathlib import Path

from rose.common import ToolError
from rose.config import load_config

DEX = Path(__file__).resolve().parent / "assets" / "phone" / "rose-ui.dex"
PROC = "rose-phone-ui"  # the helper's process name on the phone
START_S = 8.0
ANSWER_S = 6.0
RETRY_S = 30.0  # after a failed start: use the old path this long before trying again
MAX_IDLE_S = 58 * 60  # the helper ends itself after an hour without a command: never write to one about to end
CHECK_AFTER_S = 20.0  # unused this long: ask for a sign of life first (the phone may have left the network)
CHECK_S = 2.0
QUIET_MS, QUIET_MAX_MS = 150, 1000  # a read waits for this much quiet, at most this long (then reads what is there)

_lock = threading.RLock()
_link: _Link | None = None
_retry_at = 0.0
_remote: str | None = None
_acted: float | None = None  # when ROSE last changed the screen by plain adb
_launched = float("-inf")  # and last started an app that way


class Unavailable(Exception):
    """The fast path can't be used and nothing was done on the phone: take the old path."""


class _Down(Exception):
    """The link failed. sent: the command had already gone out."""

    def __init__(self, why: str, sent: bool):
        super().__init__(why)
        self.sent = sent


class _Link:
    """One running helper: lines in, "<STATUS> <n>\\n" + n bytes out."""

    def __init__(self, cmd: list[str]):
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  bufsize=0)
        self.buf = b""
        self.used = time.monotonic()

    def _fill(self, end: float) -> None:
        left = end - time.monotonic()
        if left <= 0 or not select.select([self.p.stdout], [], [], left)[0]:
            raise _Down("no answer in time", True)
        chunk = os.read(self.p.stdout.fileno(), 1 << 18)
        if not chunk:
            raise _Down("the helper ended", True)
        self.buf += chunk

    def answer(self, timeout: float) -> tuple[str, bytes]:
        end = time.monotonic() + timeout
        while b"\n" not in self.buf:
            self._fill(end)
        head, self.buf = self.buf.split(b"\n", 1)
        status, _, size = head.decode(errors="replace").strip().partition(" ")
        if not size.isdigit():
            raise _Down(f"unexpected output: {head[:120]!r}", True)
        n = int(size)
        while len(self.buf) < n:
            self._fill(end)
        body, self.buf = self.buf[:n], self.buf[n:]
        self.used = time.monotonic()
        return status, body

    def ask(self, line: str, timeout: float) -> tuple[str, bytes]:
        try:
            self.p.stdin.write(line.encode() + b"\n")
        except OSError as e:
            raise _Down(str(e), False) from None
        return self.answer(timeout)

    def usable(self) -> bool:
        return self.p.poll() is None and time.monotonic() - self.used < MAX_IDLE_S

    def close(self) -> None:
        for step in (self.p.stdin.close, self.p.kill, self.p.stdout.close, lambda: self.p.wait(2)):
            with contextlib.suppress(Exception):
                step()


def _alive(link: _Link) -> bool:
    if not link.usable():
        return False
    if time.monotonic() - link.used < CHECK_AFTER_S:
        return True
    try:
        return link.ask("ping", CHECK_S)[0] == "OK"
    except _Down:
        return False


def running() -> bool:
    """The helper is up, so using it costs no start-up."""
    return _link is not None and _link.usable() and enabled()


def enabled() -> bool:
    return bool(load_config().get("phone_fast", True))


def _remote_dex() -> str:
    global _remote
    if _remote is None:  # the content hash in the name: a rebuilt helper is pushed again by itself
        _remote = f"/data/local/tmp/rose-ui-{hashlib.sha256(DEX.read_bytes()).hexdigest()[:10]}.dex"
    return _remote


def _start() -> _Link:
    from rose.tools import phone
    serial = phone.active_serial()
    if not serial:
        raise Unavailable("no phone connected")
    dex = _remote_dex()
    base = ["adb", "-s", serial]
    script = (f"[ -f {dex} ] || {{ echo NOFILE 0; exit; }}; CLASSPATH={dex} exec app_process /system/bin "
              f"--nice-name={PROC} RoseUi 2>/dev/null")
    for attempt in range(2):
        link = _Link([*base, "shell", "-T", script])
        try:
            status, _ = link.answer(START_S)
        except _Down as e:
            link.close()
            raise Unavailable(f"the phone helper didn't start ({e})") from None
        if status == "OK":
            return link
        link.close()
        if status != "NOFILE" or attempt:
            break
        try:
            p = subprocess.run([*base, "push", str(DEX), dex], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            break
        if p.returncode:
            break
    raise Unavailable("the phone helper didn't start")


def _drop() -> None:
    global _link
    if _link is not None:
        _link.close()
        _link = None


atexit.register(_drop)


def _ask(line: str, acts: bool = False, timeout: float = ANSWER_S) -> bytes:
    """One command, one answer. acts: it presses something, so it is never sent twice."""
    global _link, _retry_at
    if not enabled():
        raise Unavailable("phone_fast is off")
    with _lock:
        for attempt in range(2):
            if _link is not None and not _alive(_link):
                _drop()
            if _link is None:
                if time.monotonic() < _retry_at:
                    raise Unavailable("the phone helper isn't available right now")
                try:
                    _link = _start()
                except (Unavailable, OSError) as e:
                    _retry_at = time.monotonic() + RETRY_S
                    raise Unavailable(str(e)) from None
            try:
                status, body = _link.ask(line, timeout)
                break
            except _Down as e:
                _drop()
                if acts and e.sent:
                    raise ToolError("The phone link dropped just as this was sent, so it may or may not have gone "
                                    "through. Look at the phone screen before trying again.") from None
                if attempt:
                    _retry_at = time.monotonic() + RETRY_S
                    raise Unavailable(str(e)) from None
    if status == "OK":
        return body
    why = body.decode(errors="replace")
    if status == "LOCKED":
        raise Locked(why)
    if status == "STALE":
        raise Stale(why)
    if acts and status != "BUSY":  # Android refused half-way: don't press again by another route
        raise ToolError(f"The phone refused the input: {why[:200]}")
    raise Unavailable(why)


class Locked(Exception):
    """The phone is locked; nothing was done."""


class Stale(Exception):
    """The element is no longer where it was read; nothing was tapped."""


# ---------------- commands ----------------

def acted(launch: bool = False) -> None:
    """Something changed the phone screen by plain adb just now: the next read waits for it to settle."""
    global _acted, _launched
    _acted = time.monotonic()
    if launch:
        _launched = _acted


def just_launched(within_s: float = 3.0) -> bool:
    """An app was started moments ago: the screen may still show the one from before."""
    return time.monotonic() - _launched < within_s


def _acted_ms() -> int:
    ms = -1 if _acted is None else round((time.monotonic() - _acted) * 1000)
    return ms if ms < 60_000 else -1


def awake() -> None:
    """Wake the screen; Locked if the keyguard is up."""
    _ask("awake")


def ui_xml(wake: bool = False, after: int = -1, wait_ms: int = 0, quiet_ms: int = QUIET_MS,
           max_ms: int = QUIET_MAX_MS) -> tuple[int, str]:
    """(change number, uiautomator-style XML) of the screen, read once it has been still for quiet_ms.
    after=<an earlier change number>: first wait up to wait_ms for the screen to change since that read."""
    body = _ask(f"ui {int(wake)} {quiet_ms} {max_ms} {after} {wait_ms} {_acted_ms()}",
                timeout=ANSWER_S + (max_ms + wait_ms) / 1000)
    if body[:1] == b"\x78":  # zlib; the plain form starts with a digit
        try:
            body = zlib.decompress(body)
        except zlib.error as e:
            raise Unavailable(f"unreadable screen data ({e})") from None
    head, _, xml = body.decode(errors="replace").partition("\n")
    return int(head.split("\t")[0]), xml


def settle(max_s: float, quiet_ms: int = QUIET_MS) -> None:
    """Wait until the screen has been still for quiet_ms, at most max_s."""
    _ask(f"settle {quiet_ms} {round(max_s * 1000)} {_acted_ms()}", timeout=ANSWER_S + max_s)


def tap(x: int, y: int) -> None:
    _ask(f"tap {int(x)} {int(y)}", acts=True)


def tap_node(x: int, y: int, label: str) -> None:
    """Tap (x, y) if an element with exactly this text or description is still centred there; else Stale."""
    _ask(f"tapnode {int(x)} {int(y)} {base64.b64encode(label.encode()).decode()}", acts=True)


def key(code: int) -> None:
    _ask(f"key {int(code)}", acts=True)


def shot(side: int, quality: int = 75) -> tuple[int, int, bytes]:
    """(full width, full height, JPEG scaled down on the phone to `side` px)."""
    body = _ask(f"shot {side} {quality}", timeout=15)
    head, _, jpeg = body.partition(b"\n")
    w, h = head.split()
    if jpeg[:2] != b"\xff\xd8":
        raise Unavailable("the phone sent no image")
    return int(w), int(h), jpeg


def release() -> None:
    """Let go of the accessibility connection, so `uiautomator dump` can run (Android allows one at a time)."""
    with _lock:
        if _link is not None and _link.usable():
            with contextlib.suppress(Exception):
                _ask("release")
