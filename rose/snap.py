"""Hands-free triggers heard on the laptop mic: finger snap/clap detection and voice onset.

SnapDetector is reusable: it reports "a snap happened" and the caller decides what that means. ROSE wires it
to a configurable action (config snap_action): toggle Jarvis mode, or toggle the active window's minimize /
maximize. A snap can only do one of those. It never clicks, types or sends anything.

VoiceOnset (ported in idea from Open Skydive's desktop/incremental.mjs) notices the user starting to speak:
~50 ms of voice, re-armed only after ~200 ms of quiet, so one utterance fires once. It only ever PAUSES a
running Jarvis action chain; what the user then says decides whether the chain resumes or is cancelled.

Both work on 16 kHz s16le mono chunks (rose.wake.MicStream). Audio stays in memory: nothing here records,
saves or logs it.
"""

from __future__ import annotations

import array
import math
import re
import shutil
import subprocess
import threading
import time

RATE = 16000


def _samples(chunk: bytes) -> array.array:
    return array.array("h", chunk[: len(chunk) // 2 * 2])


class SnapDetector:
    """A finger snap or a clap: a frame far louder than the room and than the frame before it (it starts at
    once), bright (most energy in high frequencies: rules out desk thumps and door bangs), and gone within
    MAX_FRAMES. count=1 fires on every snap, count=2 needs two within GAP. After firing, nothing fires for
    DEBOUNCE_S, so one snap (and its echo, or a double clap) fires exactly once.
    """

    FRAME = 160  # 10 ms
    MIN_LEVEL = 0.04  # frame RMS (full scale = 1)
    OVER_FLOOR = 8.0  # ... and this many times the room's noise floor
    JUMP = 4.0  # ... and this many times the frame before
    MIN_BRIGHT = 0.25  # first-difference energy share: ~1 for white noise, ~0.02 for a 200 Hz thump
    MAX_FRAMES = 8  # loud for at most 80 ms
    DECAY = 0.25
    GAP = (0.12, 0.8)  # seconds between the two events when count=2

    def __init__(self, count: int = 1, debounce_s: float = 1.0):
        self.count = 2 if int(count or 1) >= 2 else 1
        self.debounce = max(0.2, float(debounce_s))
        self.reset()

    def reset(self) -> None:
        self.t = 0
        self.floor: float | None = None
        self.prev = 0.0
        self.hit: list | None = None  # [start frame, peak level, bright at start]
        self.wait_quiet = False
        self.last_event = -10 ** 9
        self.quiet_until = 0
        self.fired = 0

    def feed(self, chunk: bytes) -> bool:
        """True if this chunk completes a snap (or the second of a double snap)."""
        a = _samples(chunk)
        fired = False
        for i in range(0, len(a) - self.FRAME + 1, self.FRAME):
            fired = self._frame(a[i:i + self.FRAME]) or fired
        return fired

    def _frame(self, f: array.array) -> bool:
        t, self.t = self.t, self.t + 1
        energy = sum(v * v for v in f)
        level = math.sqrt(energy / len(f)) / 32768
        diff = sum((f[k] - f[k - 1]) ** 2 for k in range(1, len(f)))
        bright = diff / (2 * energy) if energy else 0.0
        if self.floor is None:
            self.floor = max(level, 0.002)
        fired = False
        if self.hit is not None:
            start, peak, _ = self.hit
            if level > peak:
                self.hit[1] = peak = level
            if level <= peak * self.DECAY:
                ok = self.hit[2] >= self.MIN_BRIGHT
                self.hit = None
                fired = ok and self._event(start)
            elif t - start >= self.MAX_FRAMES:  # still loud: speech, music, a ringing bang
                self.hit = None
                self.wait_quiet = True
        elif self.wait_quiet:
            if level < self.floor * 3:
                self.wait_quiet = False
        elif level >= max(self.MIN_LEVEL, self.floor * self.OVER_FLOOR) and level >= self.prev * self.JUMP:
            self.hit = [t, level, bright]
        if self.hit is None and not self.wait_quiet:
            rate = 0.05 if level < self.floor else 0.002
            self.floor = max(0.002, self.floor + (level - self.floor) * rate)
        self.prev = level
        return fired

    def _event(self, start: int) -> bool:
        frames_per_s = RATE / self.FRAME
        if start < self.quiet_until:
            return False
        if self.count == 1:
            self.quiet_until = start + int(self.debounce * frames_per_s)
            self.fired += 1
            return True
        gap = (start - self.last_event) / frames_per_s
        if self.GAP[0] <= gap <= self.GAP[1]:
            self.last_event = -10 ** 9
            self.quiet_until = start + int(self.debounce * frames_per_s)
            self.fired += 1
            return True
        self.last_event = start
        return False


class VoiceOnset:
    """The user starts talking: ~50 ms of voice. Fires once per utterance; re-arms after ~200 ms of quiet."""

    LEVEL = 0.015  # RMS (full scale = 1)
    VOICED_S = 0.05
    QUIET_S = 0.2

    def __init__(self):
        self.voiced = 0
        self.quiet = 0
        self.active = False

    def push(self, chunk: bytes) -> bool:
        a = _samples(chunk)
        if not a:
            return False
        energy = sum(v * v for v in a) / (32768.0 ** 2)
        if energy < len(a) * self.LEVEL ** 2:
            self.voiced = 0
            self.quiet += len(a)
            if self.quiet >= RATE * self.QUIET_S:
                self.active = False
            return False
        self.quiet = 0
        self.voiced += len(a)
        if self.active or self.voiced < RATE * self.VOICED_S:
            return False
        self.active = True
        return True


# ---------------- what was said (after an onset) ----------------

STOP_PHRASE = re.compile(r"\b(jarvis\W*stop|stop\W*jarvis)\b", re.IGNORECASE)
# A real stop is a short command. "no" / "don't" alone are too common in ordinary talk (and the grammar
# recognizer maps chatter onto the nearest command word), so they only count as the whole utterance.
CANCEL_WORDS = re.compile(r"\b(stop|cancel|wait|hold on|abort|never ?mind|quit)\b", re.IGNORECASE)
CANCEL_ALONE = re.compile(r"^(no|don'?t|no no|no don'?t|no stop|don'?t do that)$", re.IGNORECASE)
RESUME_WORDS = re.compile(r"\b(continue|go on|go ahead|resume|carry on|keep going|yes|okay|ok|fine|proceed)\b",
                          re.IGNORECASE)
MAX_COMMAND_WORDS = 3  # longer than this (counting unrecognized words) = the user is talking, not commanding
# Words the small offline recognizer listens for after an onset (a grammar is far more accurate than free text).
GRAMMAR = ["jarvis stop", "stop jarvis", "stop", "cancel", "wait", "hold on", "no", "don't", "abort",
           "never mind", "continue", "go on", "go ahead", "resume", "carry on", "keep going", "yes", "okay",
           "proceed", "[unk]"]


def is_stop_phrase(text: str) -> bool:
    return bool(STOP_PHRASE.search(text or ""))


def decide(text: str, default: str = "resume") -> str:
    """'stop_jarvis' | 'cancel' | 'resume' for what the user said over a running chain.

    Only a real stop cancels: a short utterance (at most MAX_COMMAND_WORDS words, unrecognized ones counted)
    made of a stop word ("stop", "cancel", "wait", "hold on"...), or "no"/"don't" on their own. Talking that
    merely contains such a word, a cough, or anything unclear resumes; `default` (config jarvis_barge_default)
    only applies to a short utterance with no recognized word at all."""
    raw = " ".join((text or "").split())
    t = " ".join(raw.replace("[unk]", " ").split())
    if is_stop_phrase(t):
        return "stop_jarvis"
    if not raw:
        return "resume"
    if len(raw.split()) > MAX_COMMAND_WORDS:
        return "resume"
    if CANCEL_ALONE.match(raw) or CANCEL_WORDS.search(t):  # "no" + an unheard word: not a command
        return "cancel"
    if RESUME_WORDS.search(t) or t:
        return "resume"
    return default if default in ("cancel", "resume") else "resume"


# ---------------- snap actions ----------------

ACTIONS = ("jarvis", "window_minimize", "window_maximize", "off")
_win = {"minimized": None}
_win_lock = threading.Lock()


def _xdo(*args: str) -> str:
    from rose.common import display_env
    out = subprocess.run(["xdotool", *args], capture_output=True, text=True, timeout=3, env=display_env())
    return out.stdout.strip()


def toggle_minimize() -> str:
    """Minimize the active window; the next snap brings that same window back."""
    if not shutil.which("xdotool"):
        return "xdotool missing"
    with _win_lock:
        wid = _win["minimized"]
        if wid:
            _win["minimized"] = None
            _xdo("windowactivate", wid)
            return "restored"
        wid = _xdo("getactivewindow")
        if not wid:
            return "no active window"
        _xdo("windowminimize", wid)
        _win["minimized"] = wid
        return "minimized"


def toggle_maximize() -> str:
    from rose.common import display_env
    if not shutil.which("wmctrl"):
        return "wmctrl missing"
    subprocess.run(["wmctrl", "-r", ":ACTIVE:", "-b", "toggle,maximized_vert,maximized_horz"],
                   capture_output=True, timeout=3, env=display_env())
    return "toggled maximize"


def run_action(action: str) -> str:
    """Do what a snap means (config snap_action). Only these toggles exist: no clicks, typing or sending."""
    from rose.common import _log

    action = action if action in ACTIONS else "off"
    result = "off"
    if action == "jarvis":
        from rose import jarvis
        if jarvis.running():
            jarvis.stop("stopped by a snap")
            result = "jarvis stopped"
        else:
            try:
                jarvis.start("snap")
                result = "jarvis started"
            except Exception as e:  # paused rules / lockdown: say so, don't retry
                result = f"jarvis not started: {str(e)[:80]}"
    elif action == "window_minimize":
        result = toggle_minimize()
    elif action == "window_maximize":
        result = toggle_maximize()
    _log({"event": "snap", "action": action, "result": result[:80], "ts": time.strftime("%H:%M:%S")})
    return result
