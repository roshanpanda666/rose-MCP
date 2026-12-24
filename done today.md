# Done tonight: faster phone interaction (24 Dec 2026)

## Summary

**Done**
- Live since 14:34 (24 Dec): fast phone reads and taps everywhere, now also for messages, voice notes and calls. rose.service and
  rose-watch.service are active on the new code.
- Old and new code on the same phone and link, middle values:

| Step or tool | Before | After | Faster |
|---|---|---|---|
| WhatsApp message | 3.75 s | 1.56 s | 2.4x |
| WhatsApp voice note, all of it | 7.15 s | 4.90 s | 1.5x |
| Voice note: only handing it over and seeing it in the chat | 4.12 s | 1.72 s | 2.4x |
| Call (pretend, nothing dialled) | 2.75 s | 0.80 s | 3.4x |
| `phone_screenshot` (text) | 2798 ms | 282 ms | 9.9x |
| `phone_ui_list` | 2888 ms | 311 ms | 9.3x |
| Macro step: wake and lock check | 182 ms | 23 ms | 8.1x |
| Macro step: wait for a label | 2488 ms | 328 ms | 7.6x |
| Macro step: tap a label | 2799 ms | 435 ms | 6.4x |
| `phone_click_text` | 2850 ms | 467 ms | 6.1x |
| Macro: `home` | 61 ms | 13 ms | 4.7x |
| Macro: 5-step flow | 10200 ms | 2314 ms | 4.4x |
| `phone_screenshot` (image) | 385 ms | 88 ms | 4.4x |
| `phone_tap` | 80 ms | 25 ms | 3.2x |
| Click within 3 s of starting an app | 3047 ms | 1085 ms | 2.8x |

- Only the text screenshot gets to about 10x (13.6x in the first round, 9.9x in the second). A tap can't beat one network round
  trip. Clicks, macros and sends have to wait for the app and until the screen is still.
- The voice note check is fixed. At 14:13 WhatsApp's own fingerprint lock covered the chat before ROSE could read it.
- Every send and call result now says how long it took.
- Live OCR cache of the phone screen: tried and not used, it is slower after a tap.
- All 1,139 tests pass on the final code.

**Not done**
- Not tested on the phone: a real call, WhatsApp video calls, SMS, the Speaker button, and a voice note with WhatsApp's lock showing.
  Automated tests cover the lock (a replay of 14:13), the call and the video call, but not SMS or the Speaker button.
- Steps that share or save (photo, contact, note) still use the old, slower screen reads.
- The home screen has a very large tree: reading it takes 1.0 to 1.4 s (before: 4.1 s, one measurement).

**Needs you**
- Nothing right now. You can delete the test messages ("Rose speed test ...") and voice notes in your own chat.

**To go back:** set `phone_fast = false` in `~/.config/rose/config.toml` for the old way of reading the phone, or follow
`~/rose/backups/rose-tool-20261224-before-fast-sends/ROLLBACK.txt` for the version from before 14:34
(`rose-tool-20261224-before-phone-fast` for the one from before 14:07).

---

## Log

### 03:27 Started; read the laptop speedup and the phone code
- No code changed yet.
- The laptop got fast by keeping one connection open instead of starting a program per action, reading the whole
  screen in one call, waiting for the screen instead of sleeping a fixed time, and keeping the old way as fallback.
- The phone code still does it the slow way: a new `adb` process per call, a fresh `uiautomator dump` per screen
  read, a wake key press and lock check before each tool, and fixed sleeps in macros.
- Found an unused helper already in the repo (`android/phone-helper/RoseUi.java`, committed 0a9212d) that keeps the
  phone's screen reader open. It is a good base for the fast path.

### 03:31 Baseline timings on the real phone (partly done)
- Added `scripts/bench_phone_tools.py`. It only opens Settings, taps the Settings title and the "Storage" row, and goes back.
- Before, middle value of 5 to 10 runs: `phone_tap` 148 ms, `phone_ui_list` 2868 ms, `phone_screenshot` (text) 2757 ms,
  `phone_screenshot` (image) 484 ms, `phone_click_text` 2662 ms, wake and lock check 199 ms.
- Where the time goes: `uiautomator dump` 2325 ms, starting any Java program on the phone about 1150 ms, one screen
  capture 374 ms, one `adb shell` call that does nothing 79 ms (the network alone: 20 ms average, 6 ms at best).
- Found a bug in today's code: when the phone gets a second adb link in the middle of a task, calls fail for up to 10 s
  with "more than one device/emulator". 6 of 10 image screenshots failed that way. I will fix it as part of this.

### 03:38 Fast path built (not measured on an open phone yet)
- 03:33: the phone went to sleep and locked. I don't get around the lock, so tap and screen timings wait until it is unlocked.
- `android/phone-helper/RoseUi.java` and `rose/assets/phone/rose-ui.dex`: the unused screen reader is now a helper that
  stays running on the phone while ROSE uses it. It reads the screen, checks the lock, taps, presses keys and takes
  screenshots. It opens no port, installs no app, and lets go of the screen 5 s after the last read.
- `rose/phone_fast.py` (new): the laptop side, over one kept-open `adb shell`. Setting to turn it off: `phone_fast = false`.
- `rose/tools/phone.py`, `phone_actions.py`, `phone_macros.py`, `phone_jarvis.py`, `phone_alarms.py`, `rose/config.py`: use the helper,
  and fall back to the old way when it isn't available. Before a tap by label, the phone checks the label is still there.
- Fixed the "more than one device/emulator" failure.
- Everything that sends, calls, shares or saves keeps the old, slower screen reads on purpose: I can't test sending at night.
- Checked on the locked phone: the helper starts, a locked phone is refused, and the old way still works beside it.
  One round trip on the kept-open link: 17 ms, against 79 ms for one `adb shell`.

### 03:41 Safety and robustness, tests, docs
- A read right after an app was opened waits for the new app (1 s of quiet, as before), so a tap can't land in the old one.
- If the phone left the network, the dead link is noticed before a tap is sent. A tap is never sent twice.
- If the screen changes between the read and the tap, it is read and matched again. With a chosen number (`pick`) or
  `confirm=true` it stops instead and taps nothing.
- Files: `rose/phone_fast.py`, `rose/tools/phone.py`, `rose/tools/phone_actions.py`, `android/phone-helper/RoseUi.java`,
  `tests/test_phone_fast.py` (new), `tests/conftest.py`, `BENCHMARKS.md` section 7.
- Tests: full suite 1,124 passed at 03:39, and 1,128 (with the new ones) after these edits at 03:41.
- On the locked phone: helper start about 0.6 s, `phone_ui_list` refuses a locked phone in 17 ms, old way works beside it.

### 11:17 Phone unlocked, but in use: timings still waiting
- The phone was unlocked at 11:16, but it was being touched, with a WhatsApp chat open. I didn't tap or open anything.
- `scripts/bench_phone_tools.py`: now checks that Settings is in front before every sample, so a test tap can't land in another app.
- The timings start once the phone has been unlocked and untouched for 2 minutes, with no call and nothing playing.

### 13:48 Baseline finished; phone is on mobile data today; screen reads compressed
- The question from last night is settled: `phone_click_text` did open the Storage page. My check was wrong, because that
  page has no text "Storage" on it. Check fixed in `scripts/bench_phone_tools.py`; the old code is now right 4 of 4 times.
- Remaining baselines (old code, 4 runs each): `phone_click_text` 3187 ms, wait for a label 2627 ms, tap a label 2694 ms,
  `home` 231 ms, 5-step flow 11761 ms.
- The phone is on mobile data now, not Wi-Fi: one round trip takes about 100 ms, last night 17 to 20 ms. So last night's
  baseline can't be compared with today's numbers. Old and new code are measured again, alternating, on the same link.
- First numbers with the new code were taken on that slow link. The test stopped by itself when another app came to the front.
- `android/phone-helper/RoseUi.java`, `rose/phone_fast.py`, `rose/assets/phone/rose-ui.dex`: the screen tree is now sent
  compressed. The benchmark also has a separate case for a click just after an app was opened, where ROSE waits longer on purpose.
- Tests: 1,128 of 1,129 passed in the full run. The one failure, `test_voice_note_sends_to_the_resolved_chat`, passed in all
  5 repeats. It looks like an old race between two tests (a voice render left running by the test before), not this change.
- New: `scripts/bench_phone_ocr.py`, a prototype to measure a live OCR cache of the phone screen. Phone Jarvis has no such
  cache today: it asks Portal on every read, and uses OCR only when a screen has no text. Laptop Jarvis has one.

### 14:00 Two faults found in the helper and fixed
- On its first screenshot, Android's graphics library printed a debug line into the helper's answers. ROSE dropped the link and
  used the slow path for the next 30 s. That made `phone_click_text` take 2.7 s in one batch. Such output is now thrown away.
- The check "is the label still there?" before a tap read the whole screen again (60 to 400 ms). It now asks the app for that
  text first: 59 to 65 ms.
- Files: `android/phone-helper/RoseUi.java`, `rose/assets/phone/rose-ui.dex`; `scripts/bench_phone_tools.py` prints what
  happened in every slow sample.

### 14:01 Live OCR cache of the phone screen: benchmarked, not used
- Phone Jarvis has no live OCR cache, so I built a prototype (`scripts/bench_phone_ocr.py`; ROSE itself doesn't use it).
- Before (fast tree read) and with OCR at 1024 px: new page seen after a tap 590 ms and 778 ms; still screen 270 ms and 151 ms;
  labels read exactly 15 of 15 and 14 of 15.
- It also keeps a third of a phone CPU core and 21% of a laptop core busy, sends 239 KB/s, and would keep taking screenshots of
  everything on the phone. So the fast tree read stays.

### 14:05 Final timings and checks
- All timings are in the table at the top and in `BENCHMARKS.md` section 7. Every timed label tap opened the right page.
- On 5 Settings pages the fast read and the old one gave exactly the same labels, places and buttons.
- With the helper switched off, `phone_click_text` still works the old way (2.9 s).
- Tests: 1,129 passed (247 + 316 + 309 + 257).

### 14:07 Live
- You approved it. Backup of the version before: `~/rose/backups/rose-tool-20261224-before-phone-fast`.
- Reinstalled with the speed extra, then restarted rose.service and rose-watch.service. The only code that changed for the live
  version was the phone code and its setting; the laptop pointer work was already live.
- Both active, 0 restarts, no errors from the new processes, and the server answers. The installed copy pressed Home and read the
  phone's screen through the helper. No rollback needed. I did not call a tool through the live server itself, because that
  can ask for your fingerprint.

### 14:25 Message, voice note and call steps: fast reads built and tested, not live yet
- Why the 14:13 voice note was reported as "couldn't see it in the chat": WhatsApp's own fingerprint lock. The phone's history
  shows the chat opened at 14:13:20, the lock covered it at 14:13:21, and after the unlock at 14:13:24 WhatsApp showed its chat
  list, not the chat. ROSE's slow read takes 2.5 to 3.5 s, so it missed that one second, and it never opened the chat again.
- Fix: ROSE watches with fast reads, waits up to 30 s for you to open the lock (it never gets around it), then opens the chat once
  more and looks again. That sends nothing. If the lock stays on, the answer says so. A note sent a moment earlier is no longer
  taken for the new one.
- Messages, WhatsApp video calls and the Speaker button now use the fast reads too. A fast read may only press Send or Video call if
  the chat's title is the right person and, for Send, the box holds exactly your text. Otherwise ROSE waits for a calm screen, as before.
- Calls: ROSE answers as soon as the call starts, instead of always waiting 2.5 s.
- Every send and call result now says how long it took.
- Files: `rose/tools/phone_actions.py`, `phone_macros.py`, `phone_control.py`; tests in `tests/test_phone_fast.py` (the 14:13 case
  is one of them, and it fails without the fix), `tests/conftest.py`, `tests/test_voice_prerender.py`; new `scripts/bench_phone_sends.py`.
- Before (old code, 3 runs each, only to your own chat): message 3.75 s, voice note 9.69 s, call 2.75 s (pretend call, nothing dialled).
- Tests: 1,139 passed (247 + 316 + 309 + 267).
- Waiting for the phone to be free for the new timings. Rollback copy is ready: `~/rose/backups/rose-tool-20261224-before-fast-sends`.

### 14:33 Old against new, everything
- All numbers are in the table at the top and in `BENCHMARKS.md` section 7. Every timed tap opened the right page, and every test
  message and voice note was seen in your own chat.
- The first old voice notes took 9.69 s, but partly because the laptop was busy making the audio. I repeated them right after the new
  ones: 7.15 s. The table uses that.
- Sent in total, only to your "(You)" chat: 6 messages and 10 voice notes. No real call was placed.

### 14:34 Live
- Rollback copy: `~/rose/backups/rose-tool-20261224-before-fast-sends`.
- Reinstalled with the speed extra, restarted rose.service and rose-watch.service. The deploy changed three files:
  `phone_actions.py`, `phone_macros.py`, `phone_control.py`.
- Both active, 0 restarts, no errors from the new processes, the server answers, and the installed copy read the phone's screen
  through the helper. No rollback needed.
