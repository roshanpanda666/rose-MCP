"""Jarvis mode's ears: one mic thread in the process that hosts the watcher (rose/jarvis.py).

It reuses the wake-word pipeline (rose.wake: MicStream, the offline Vosk model, record_until_quiet) and does
three things, each only while it is switched on:

* snap trigger (config snap_enabled, off by default): a finger snap or clap runs config snap_action (toggle
  Jarvis, or the active window's minimize/maximize). Never a click or a send.
* "Jarvis stop" (config jarvis_stop_phrase, on): while Jarvis is running or paused, a Vosk recognizer limited
  to the stop phrase listens; a hit, double-checked by the free recognizer on the last few seconds, stops
  Jarvis at once. One-way: the phrase can only stop, never start or act.
* barge-in (config jarvis_barge_in, on): while Jarvis runs an action chain, voice onset pauses the chain the
  moment the user starts talking; what they say then (a small command grammar) resumes or cancels it.

The mic is open only while one of those needs it. Audio stays in memory: never recorded to disk, never
logged; only events like "snap" or "stopped by voice" are logged, without any words.
"""

from __future__ import annotations

import collections
import json
import re
import threading
import time
from collections.abc import Callable

from rose import snap
from rose.common import _log

CHECK_EVERY = 1.0  # re-read the switches this often
STOP_GRAMMAR = ["jarvis stop", "stop jarvis", "jarvis", "stop", "[unk]"]
STOP_HIT = re.compile(r"\b(jarvis stop|stop jarvis)\b")


class StopPhrase:
    """'Jarvis stop' on 0.1 s chunks with Vosk: grammar hit, then a free-recognizer double check."""

    def __init__(self, model_factory: Callable | None = None):
        self._model_factory = model_factory
        self.model = self.grammar = None
        self.recent: collections.deque = collections.deque(maxlen=30)  # 3 s, in memory only

    def _ensure(self) -> bool:
        if self.grammar is not None:
            return True
        try:
            if self._model_factory is not None:
                self.model, self.grammar = self._model_factory()
            else:
                from vosk import KaldiRecognizer, Model, SetLogLevel

                from rose import wake
                if not wake.available():
                    return False
                SetLogLevel(-1)
                self.model = Model(str(wake.MODEL))
                self.grammar = KaldiRecognizer(self.model, wake.RATE, json.dumps(STOP_GRAMMAR))
        except Exception:
            return False
        return True

    def reset(self) -> None:
        self.recent.clear()
        if self.grammar is not None:
            self.grammar.Reset()

    def feed(self, chunk: bytes) -> bool:
        if not self._ensure():
            return False
        self.recent.append(chunk)
        final = self.grammar.AcceptWaveform(chunk)
        res = json.loads(self.grammar.Result() if final else self.grammar.PartialResult())
        text = res.get("text" if final else "partial", "")
        if not STOP_HIT.search(text):
            return False
        self.grammar.Reset()
        ok = self._confirm(b"".join(self.recent))
        self.recent.clear()
        return ok

    def _confirm(self, pcm: bytes) -> bool:
        if self._model_factory is not None:  # tests: the grammar's word is final
            return True
        try:
            from vosk import KaldiRecognizer

            from rose import wake
            free = KaldiRecognizer(self.model, wake.RATE)
            free.AcceptWaveform(pcm)
            text = json.loads(free.FinalResult()).get("text", "")
        except Exception:
            return True  # the grammar heard it; failing the check must not keep Jarvis running
        # "jarvis" is rare in speech; the free model often hears it as "service"/"jervis": accept those + stop
        return bool(re.search(r"\b(jarvis|jervis|service|travis)\b.{0,12}\bstop\b|\bstop\b.{0,12}\b(jarvis|jervis|service|travis)\b",
                              text))

    def transcribe_commands(self, pcm: bytes) -> str:
        """What was said after a barge-in onset, limited to the command words (snap.GRAMMAR)."""
        if not self._ensure() or self._model_factory is not None:
            return ""
        from vosk import KaldiRecognizer

        from rose import wake
        rec = KaldiRecognizer(self.model, wake.RATE, json.dumps(snap.GRAMMAR))
        rec.AcceptWaveform(pcm)
        return json.loads(rec.FinalResult()).get("text", "")


class Ears(threading.Thread):
    """Everything is injectable for tests: mic (has read/close/shutdown), config, jarvis state, actions."""

    def __init__(self, mic=None, config: Callable[[], dict] | None = None, jarvis_on: Callable[[], bool] | None = None,
                 on_stop: Callable[[str], None] | None = None, on_snap: Callable[[str], None] | None = None,
                 stopper: StopPhrase | None = None, transcribe: Callable[[bytes], str] | None = None,
                 gate=None, clock: Callable[[], float] = time.monotonic):
        super().__init__(daemon=True, name="rose-jarvis-ears")
        from rose import jarvis
        from rose.config import load_config

        self._halt = threading.Event()
        if mic is None:
            from rose import wake
            mic = wake.MicStream(self._halt)
        self.mic = mic
        self.config = config or load_config
        self.jarvis_on = jarvis_on or (lambda: jarvis.WATCHER.running)
        self.on_stop = on_stop or (lambda why: jarvis.stop(why))
        self.on_snap = on_snap or (lambda action: threading.Thread(target=snap.run_action, args=(action,),
                                                                    daemon=True).start())
        self.stopper = stopper or StopPhrase()
        self.transcribe = transcribe or getattr(self.stopper, "transcribe_commands", lambda pcm: "")
        self.gate = gate or jarvis.GATE
        self.clock = clock
        self.snapper = snap.SnapDetector()
        self.onset = snap.VoiceOnset()
        self.pre: collections.deque = collections.deque(maxlen=5)  # 0.5 s before an onset, in memory only
        self.switches = {"snap": False, "action": "jarvis", "stop": True, "barge": True, "default": "resume"}
        self._next_check = 0.0
        self.listening = False
        self.events = {"snaps": 0, "stops": 0, "barge_ins": 0}

    def stop(self) -> None:
        self._halt.set()
        self.mic.shutdown()

    def info(self) -> dict:
        s = self.switches
        return {"mic_open": self.listening, "snap": s["snap"] and s["action"], "stop_phrase": s["stop"],
                "barge_in": s["barge"], **self.events}

    def _refresh(self) -> None:
        now = self.clock()
        if now < self._next_check:
            return
        self._next_check = now + CHECK_EVERY
        cfg = self.config()
        count = int(cfg.get("snap_count", 1) or 1)
        if count != self.snapper.count:
            self.snapper = snap.SnapDetector(count=count)
        self.switches = {"snap": bool(cfg.get("snap_enabled", False)) and cfg.get("snap_action", "jarvis") != "off",
                         "action": str(cfg.get("snap_action", "jarvis")),
                         "stop": bool(cfg.get("jarvis_stop_phrase", True)),
                         "barge": bool(cfg.get("jarvis_barge_in", True)),
                         "default": str(cfg.get("jarvis_barge_default", "resume"))}

    def step(self) -> bool:
        """One chunk (tests drive this). False once halted."""
        if self._halt.is_set():
            return False
        self._refresh()
        s, on = self.switches, self.jarvis_on()
        need = s["snap"] or (on and (s["stop"] or s["barge"]))
        if not need:
            if self.listening:
                self.mic.close()
                self.listening = False
                self.snapper.reset()
                self.stopper.reset()
            self._halt.wait(0.5)
            return not self._halt.is_set()
        chunk = self.mic.read()
        if not chunk:
            return not self._halt.is_set()
        self.listening = True
        self.pre.append(chunk)
        if s["snap"] and self.snapper.feed(chunk):
            self.events["snaps"] += 1
            self.on_snap(s["action"])
            return True
        if on and s["stop"] and self.stopper.feed(chunk):
            self.events["stops"] += 1
            _log({"event": "jarvis_stop", "reason": "voice"})
            self.on_stop("stopped by voice ('Jarvis stop')")
            return True
        if on and s["barge"] and self.onset.push(chunk) and self.gate.busy():
            self._barge(s["default"])
        return True

    def _barge(self, default: str) -> None:
        if not self.gate.pause("you started talking"):
            return
        self.events["barge_ins"] += 1
        from rose import wake

        pcm = wake.record_until_quiet(self.mic.read, self._halt, start=b"".join(self.pre), max_s=6, quiet_s=0.8,
                                      give_up_s=2, heard=True)
        verdict = snap.decide(self.transcribe(pcm), default)
        del pcm
        self.pre.clear()
        _log({"event": "jarvis_barge_in", "verdict": verdict})
        if verdict == "stop_jarvis":
            self.on_stop("stopped by voice ('Jarvis stop')")
        elif verdict == "cancel":
            self.gate.cancel("you said to stop")
        else:
            self.gate.resume()

    def run(self) -> None:
        try:
            while self.step():
                pass
        finally:
            self.mic.shutdown()


def start() -> Ears:
    ears = Ears()
    ears.start()
    return ears
