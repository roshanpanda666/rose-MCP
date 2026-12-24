"""Time ROSE's message, voice note and call steps on the real phone (BENCHMARKS.md section 7).

REAL messages and voice notes, so only to yourself: it stops unless WhatsApp's header for the contact ends in "(You)".
It never calls: the call command is dropped, and the call state is pretended to change CALL_STARTS_S later (real calls
on this phone started dialling 0.4 to 0.7 s after the request).

Usage: python scripts/bench_phone_sends.py "<your own contact name>" [runs] [message|voice|call ...]
Compare two versions of the code by setting PYTHONPATH. Contacts are looked up before the clock starts.
"""
from __future__ import annotations

import re
import statistics
import sys
import time

import rose
from rose import talk, whatsapp_autoreply
from rose.tools import phone, phone_actions as A, phone_guard

CALL_STARTS_S = 0.7
VOICE_TEXT = "Rose speed test."
ME = ""
_shell, _adb = phone._shell, phone._adb
_call_at: list[float] = []


def shell(*a, **k):
    if any("intent.action.CALL" in str(x) for x in a):  # never dial
        _call_at[:] = [time.monotonic()]
        return ""
    return _shell(*a, **k)


def adb(*a, **k):
    if any("intent.action.CALL" in str(x) for x in a):
        raise SystemExit("A call command took another route. Stopping.")
    out = _adb(*a, **k)  # the real command, for its real time
    if any("mCallState" in str(x) for x in a):
        on = _call_at and time.monotonic() - _call_at[0] >= CALL_STARTS_S
        return re.sub(r"mCallState=\d", f"mCallState={2 if on else 0}", str(out))
    return out


def chat(number: str) -> list[dict]:
    """What the user's own chat shows now, read the slow way; stops if any other chat opened."""
    _shell("am", "start", "-a", "android.intent.action.VIEW", "-d",
           f"https://api.whatsapp.com/send?phone={number.lstrip('+')}", "-p", "com.whatsapp")
    time.sleep(1.5)
    nodes = A._ui()
    header = [n["text"] for n in nodes if n["id"].endswith("conversation_contact_name")]
    if not header or not header[0].endswith("(You)"):
        raise SystemExit("This is not your own WhatsApp chat (or WhatsApp is locked). Nothing more is sent.")
    return nodes


def home() -> None:
    _shell("input", "keyevent", "KEYCODE_HOME")
    time.sleep(1.5)


def show(name: str, s: list[float]) -> None:
    s = sorted(s)
    print(f"{name:34} n={len(s)} p50={statistics.median(s):6.2f} s  min={s[0]:6.2f}  max={s[-1]:6.2f}", flush=True)


def main() -> None:
    global ME
    ME, runs = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 3
    cases = sys.argv[3:] or ["message", "voice", "call"]
    whatsapp_autoreply.note_sent = lambda *a, **k: None  # test texts don't belong in ROSE's inbox or style notes
    talk.harvest = lambda *a, **k: None
    phone._shell, phone._adb = shell, adb
    print("rose from", rose.__file__)
    name, number = A._resolve(ME)
    parts: dict[str, list[float]] = {"push": []}
    push = phone_guard._push_audio

    def timed_push(*a, **k):
        t = time.monotonic()
        uri = push(*a, **k)
        parts["push"].append(time.monotonic() - t)
        parts["pushed_at"] = [time.monotonic()]
        return uri

    phone_guard._push_audio = timed_push
    chat(number)
    for case in cases:
        took, after, wrong = [], [], 0
        for i in range(runs):
            home()
            text = f"Rose speed test {time.strftime('%H:%M:%S')}"
            t = time.monotonic()
            if case == "message":
                said = A.phone_message(ME, text, confirm=True)
            elif case == "voice":
                said = A.phone_voice_note(ME, VOICE_TEXT, confirm=True)
            else:
                said = A.phone_call(ME, confirm=True)
            end = time.monotonic()
            took.append(end - t)
            ok = said.startswith("Calling " if case == "call" else "Sent ")
            if case == "voice":
                after.append(end - parts["pushed_at"][0])
            if case == "message":  # untimed: did it land?
                ok = ok and any(text in n["text"] and not n["id"].endswith("/entry") for n in chat(number))
            wrong += not ok
            print(f"  {case} {i + 1}: {took[-1]:.2f} s {'ok' if ok else 'WRONG'} {said.replace(number, '<own>')[-110:]}",
                  flush=True)
        show(case + (" (pretend, not dialled)" if case == "call" else ""), took)
        if case == "voice":
            show("  voice: put the clip on the phone", parts["push"])
            show("  voice: hand over, see it in chat", after)
        if wrong:
            print(f"  WRONG in {wrong} of {runs}")
    home()


if __name__ == "__main__":
    main()
