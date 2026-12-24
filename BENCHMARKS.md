# Speed upgrades: benchmarks

Branch `speed-upgrades`. Machine: 8-core x86-64 laptop, no GPU, 11 GB RAM, Debian 13, X11.
Times are wall-clock from simple `time.monotonic()` wraps around the real code path, run on the live desktop.
"Before" is the code on `main`; "after" is the commit named in each section.

## 1. Electron / Chromium accessibility

Test: a small Electron 45 window (2 buttons, 1 text field, 1 link) started by ROSE's code. Then `ui_list`
on that window after 4 s.

| | Elements `ui_list` sees | `ui_list` time | What the agent must do next |
|---|---|---|---|
| Before (plain launch) | 0 | 229 ms | Fall back to screenshot + OCR (see section 4 for its cost) |
| After (`--force-renderer-accessibility` + `ACCESSIBILITY_ENABLED=1`) | 7 | 41 ms | Act by name |

`a11y_doctor` on the live desktop: 49-53 ms. It found 2 apps with an empty tree: Claude Desktop and the
ROSE wheel. Both were started outside `open_app`. Brave and VS Code were already fine, because their
launchers already pass the switch.

## 4. OCR engine: RapidOCR (done before 2, because the OmniParser fallback checks OCR results)

Before: tesseract 5 everywhere (CLI for screen_ocr and click_on_screen, libtesseract workers running psm 11 + 3
for Jarvis and screen_marks). After: RapidOCR 3.10 with PP-OCRv6 **tiny** det/rec models on ONNX Runtime,
4 threads, behind `rose/ocr.py`. tesseract is still the fallback.

Choosing the model (ran outside ROSE; load average 7-11 on 8 cores, video playing, medians of 3-5 interleaved runs):

| Engine | 1920x1080 screen | 800x600 window | Words right on a synthetic dark UI (61 words) |
|---|---|---|---|
| tesseract (psm 3) | 1363-2828 ms | 740-1481 ms | 91% |
| RapidOCR PP-OCRv6 small (default models) | 4754-10438 ms | 3709 ms | 100% |
| RapidOCR PP-OCRv5 mobile | 17343 ms | 3289 ms | 89% |
| RapidOCR PP-OCRv4 mobile (en) | 23005 ms | 6035 ms | 100% |
| **RapidOCR PP-OCRv6 tiny, 4 threads** | **983-2766 ms** | **323-781 ms** | **98%** |

Threads for tiny: 2 → 1124/381 ms, 4 → 983/323 ms, 8 → 1246/504 ms (screen/window). A bigger rec batch (16, 32)
was slower.

Through ROSE's own functions (the same images; load 7-8; medians of 3; engine switched by config):

| Code path | Image | tesseract (before) | RapidOCR (after) |
|---|---|---|---|
| click_on_screen / find_on_screen (`pointer._tsv_cached`) | 1920x1080 | 4397-4882 ms | 2641-2655 ms |
| click_on_screen / find_on_screen | 800x600 | 1303-1385 ms | 879-945 ms |
| screen_ocr / take_screenshot text | 1920x1080 | 2568-2751 ms | 2810-2908 ms (a tie under load) |
| screen_ocr / take_screenshot text | 800x600 | 1488-1502 ms | 861-877 ms |
| screen_marks / click check (`jarvis.recognize`) | 1920x1080 | 2787-2874 ms | 2873-2874 ms (a tie) |
| screen_marks / click check | 800x600 | 1311-1389 ms | 907 ms |

One-time cost: the first OCR in a process loads the models, 2.45 s (lazy, never at server start).
The Jarvis live watcher keeps tesseract-style inputs (remote-desktop enhancement), so it gains less.

## 2. OmniParser V2 fallback for screen_marks

When the tree and OCR both find too little (under 3 named controls and under 3 words), screen_marks asks
OmniParser's icon detector (fine-tuned YOLOv8, exported once to ONNX, run with ONNX Runtime on CPU; CUDA
when present). Off unless `omniparser_enabled = true`. Loaded on first use. Marks work with click_mark.

Test images: a synthetic 1280x720 game HUD with no text (9 round play buttons, 6 hearts, a health bar,
8 star shapes), and the 1920x1080 VS Code screen. Load average 4-5.

| | Game HUD (no text) | VS Code screen |
|---|---|---|
| Before: the edge-blob icon heuristic | 8 marks, 16 ms | 134 blobs (30 kept), 64 ms |
| After: OmniParser detector, first call (lazy load) | 21 elements, 844 ms | 104 elements, 730 ms |
| After: OmniParser detector, warm | 596 ms | 662 ms |
| Through `screen_marks`' hook, warm (load 8-9) | 21 elements, 915 ms | not used: the tree and OCR are rich |

Check: on the HUD, ultralytics' own predict with the .pt weights finds the same 21 boxes as ROSE's ONNX
decoding. Peak memory of a process using the detector: 463 MB.

Captions (Florence-2) are not live. See the note in rose/omniparser.py. Until they are, elements carry the
OCR words inside them, or no label.

## 3. Voice pipeline

What ROSE had before: speech to text was Groq Whisper (`whisper-large-v3-turbo`, in the cloud). Text to speech
was Piper (`en_US-lessac-medium`, local, already sentence by sentence). End of turn was a fixed silence rule in
`rose/wake.py` (1.2 s of quiet after speech). STT and TTS run in the **rose-phone-app** backend. It serves every
voice client (desktop face, phone web app, Rose Voice widget). So 3a is built there.

### 3a. STT: Parakeet TDT 0.6B v2: done (rose-phone-app, branch `speed-upgrades`, commit d9e74ba)

int8 ONNX via onnx-asr, CPU. All transcription paths try it first. Groq Whisper stays the fallback:
`STT_ENGINE=groq`, a non-English language, a missing model, or any local error.

| | Per utterance | Source |
|---|---|---|
| Before: Groq Whisper | median 702 ms, p90 1178 ms, max 1515 ms (n=64, median 103 KB ≈ 3.2 s of speech) | rose-phone journal, last 14 days |
| After: Parakeet, normal load (2-3) | 260 ms (3.1 s), 370 ms (4.2 s), 526 ms (6.4 s) | median of 3 |
| After: Parakeet through `stt_local`, load 8-9 | 604 ms (2.7 s), 634 ms (3.0 s), 796 ms (6.1 s) | median of 5 |

One-time model load: 3.4-4.3 s, on the first voice turn after a restart. Memory: +1.05 GB in rose-phone.
Accuracy on the synthetic test clips: all words right except "bill" for "build" and "poll" for "pull" in one clip.
Groq Whisper got its spelling hints (`WHISPER_PROMPT`); Parakeet has none.

### 3b. TTS: Kokoro-82M: skipped (slower than what ROSE already has)

Same sentence ("Sure, I've opened VS Code on your second screen.", 2.8 s of audio), CPU, 4 threads:

| Engine | Time to make the audio |
|---|---|
| Piper (current, rose-phone) | 170 ms (5 chars: 65 ms; 101 chars: 474 ms) |
| Kokoro int8 | 2533 ms |
| Kokoro fp16 | 2522 ms |
| Kokoro fp32 | 2678 ms |
| (any Kokoro, 8 threads) | 3091-3467 ms |

Kokoro runs at about real time on this CPU, so the first sentence would start about 15x later than with Piper.
Sentence-by-sentence streaming is already in place with Piper. Kokoro sounds better, but it would only be
faster on a GPU.

### 3c. End-of-turn: LiveKit turn detector: not built (licence)

The LiveKit Model License says: "you may use these LiveKit models freely but can only use them together with
the LiveKit Agents framework. You cannot use the LiveKit models on a standalone basis or with any other
frameworks." ROSE's VAD is not LiveKit Agents, so the model can't be used here. Only its README and LICENSE
were downloaded. Before for reference: a fixed 1.2 s silence ends a turn (`wake.record_until_quiet`, quiet_s).

## 5. Phone UI tree: droidrun Portal: built as on-demand "phone Jarvis" (branch `phone-jarvis`)

Before, from ROSE's call log (`uiautomator dump` over ADB):

| Tool | n | Median | p90 |
|---|---|---|---|
| phone_ui_list | 160 | 3367 ms | 7118 ms |
| phone_click_text (dump + tap) | 81 | 3064 ms | 4437 ms |

Head-to-head on 2026-12-20, phone Nothing Phone (2a) (A142, Android 16) over wireless ADB (bare `adb shell true`
round trip 27 ms). Portal v1.1.0 (`com.mobilerun.portal`) from droidrun's GitHub release
(`droidrun/mobilerun-portal`, sha256 `73a97bcd…e54` matches the release digest). Each sample is one full round trip
plus parsing into the labelled-node list `phone_ui_list` builds: `adb exec-out uiautomator dump /dev/tty` versus
`adb shell content query --uri content://com.mobilerun.portal/a11y_tree_full`. 10 samples per method per screen,
interleaved, after one warm-up each. Script: `scripts/bench_phone_portal.py`.

| Screen | n | uiautomator median | uiautomator p90 | Portal median | Portal p90 |
|---|---|---|---|---|---|
| Claude app | 10 | 2317 ms | 2564 ms | 1180 ms | 1500 ms |
| Home launcher | 10 | 3339 ms | 4223 ms | 1333 ms | 1542 ms |
| Settings | 10 | 2313 ms | 3063 ms | 1158 ms | 1335 ms |
| Chrome | 10 | 4480 ms | 5703 ms | 1374 ms | 1456 ms |
| Contacts | 10 | 2317 ms | 2633 ms | 1194 ms | 1259 ms |
| **All** | 50 | **2435 ms** | **4534 ms** | **1241 ms** | **1501 ms** |

Portal was faster on every screen: 2.0x at the median and 3.0x at p90, and its spread is much tighter. Both
methods returned the same labels (on the home screen, 66 and 66, all identical in a same-moment read). ADB costs
about 27 ms, so most of Portal's ~1.2 s is the `content` command starting on the phone.

Through the real tool (`phone_ui_list`, home screen): 3717 ms with phone Jarvis off (uiautomator), and 1920, 1347
and 1289 ms with it on (Portal), with the same 66 labels. Switching phone Jarvis on takes about 4.7 s, mostly
waiting for the accessibility service to start.

What was built: Portal is used only while phone Jarvis is on.
- `jarvis_start(device="phone")` adds Portal's service to the phone's enabled accessibility services over ADB.
  It keeps the other services (KDE Connect), switches Portal's HTTP and WebSocket servers off, and hides its overlay.
- `jarvis_stop(device="phone")` removes only Portal's service.
- rose-watch also turns phone Jarvis off after 30 minutes with no phone reads, and at once in lost-phone mode. A
  stop that can't reach the phone is retried every 10 s.
- While phone Jarvis is on, `phone_actions._ui()` (phone_ui_list, phone_click_text, phone_screenshot, WhatsApp
  read-backs) reads through Portal. If Portal's tree has no text (games, canvas apps), the screen is read with
  local RapidOCR of a screen capture (about 0.4 to 0.6 s warm, plus about 0.25 s for the capture).
- While it is off, or if Portal doesn't answer, the old `uiautomator dump` path runs unchanged.
- Portal being on in Android settings without phone Jarvis is ignored.
- Fingerprint approvals and phone guards are unchanged. The phone mode goes through the existing `jarvis_start` /
  `jarvis_stop` tools, so it keeps their rules, and the reads are still the gated `phone_ui_list` & co. Phone
  Jarvis never counts as a laptop Jarvis session, so it doesn't turn on routine-tool-free mode.

Portal's ContentProvider answers only the ADB shell (uid 2000), root and Portal itself
(`ContentProviderAccessPolicy`), so other apps on the phone can't read it. While its service is on, it can read
every screen, banking and password fields included. Keep it off except during phone Jarvis.

## 6. Pointer: finding and clicking things on the laptop

Measured 2026-12-24 on a private X display (Xvfb, two 1920x1080 areas, xfwm4, own accessibility bus) with two Brave
windows showing the same test page: one with an accessibility tree, one without (OCR only). The page counted the
clicks it got, so a press on the wrong thing would show. Times include the `[after]` line. p50 in ms, n = 20 (n = 5
for the marks rows). "Press lands" is when the page saw the button go down.

| Action | Before | After | Press lands, before | Press lands, after |
|---|---|---|---|---|
| `mouse_move` | 54 | 1 | - | - |
| Hover on a named target (tree) | 230 | 13 | - | - |
| `click_on_screen`, tree | 690 | 137 | 201 | 56 |
| `click_on_screen`, OCR | 1838 | 152 | 798 | 71 |
| `ui_click` | 604 | 102 | - | - |
| `mouse_click` on an empty spot | 684 | 339 | 21 | 43 |
| `click_mark`, no tree | 328 | 123 | 24 | 42 |
| `click_mark`, tree | no usable mark | 122 | - | 42 |
| `screen_marks`, tree | 126 (2 marks) | 107 (72 marks) | - | - |
| `screen_marks`, no tree | 84 | 89 | - | - |
| `run_steps`, 6 clicks, tree | 2848 | 319 | - | - |
| `run_steps`, 6 clicks, OCR | 10730 | 1931 | - | - |

Limits:

- The first OCR of a window is still a full read (about 1.3 s). So is one after half the window changed, such as a
  long scroll (about 0.85 s).
- A raw `mouse_click` presses about 20 ms later than before: the pointer now rests on the target first, so that menus
  and hover styles see it.
- A click that changes nothing visible waits out the whole effect check (about 0.34 s).
- OCR sometimes reads a button as part of the text beside it, so it gets no number of its own in `screen_marks`. In
  the last run 2 of 10 presses by number found no mark for that reason; nothing was clicked. Over ten crops of the
  page 8 of 140 labels were lost this way, 12 before. `click_on_screen` with the label's text still finds them.
- Not measured: real clicks on the everyday desktop, the installed service, approvals from a remote client.

What changed: one kept-open X connection instead of an `xdotool` process per action; all visible elements in one
accessibility call; OCR only when the tree has no match, and only of the pixels that changed; checks that end as soon
as the screen is still instead of fixed sleeps; containers no longer hide the controls inside them from the marks.
GTK 4 windows report no usable positions, so they are read by OCR (clicks there were refused before).

## 7. Phone: taps and screen reading

Measured 2026-12-24, 14:17 to 14:34, on the Nothing Phone (2a) over Tailscale, with `scripts/bench_phone_tools.py` (Settings
app) and `scripts/bench_phone_sends.py` (real sends, only to the owner's own "(You)" chat). Tools are called directly, so
approvals are not included. "Before" is the code without the phone helper. Same phone and link (about 7 ms round trip at best).
Middle values: 5 runs each, 3 for the sends, the call and the old macro cases.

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

An earlier round the same day (13:52 to 14:06) gave similar numbers; the text screenshot was 13.6x then and 9.9x now.

Sends: a voice note's audio takes about 1.8 s to make and 1.6 s to put on the phone; neither changed. The first three old voice
notes (p50 9.69 s) are left out: making the audio took up to 4.4 s then, because the laptop was busy. The call test drops the
call command and pretends the call starts 0.7 s later, as past real calls did (0.4 to 0.7 s). Contacts were looked up before the
clock started (about 2 to 3 s when not remembered from the last 5 minutes). WhatsApp video calls
use the same code but were only tested without the phone; SMS and the Speaker button have no test for the new path yet.

Limits: `phone_tap` and `home` can't be faster than one round trip. Clicks and macro steps have to walk the screen tree and
wait until the screen is still. A click within 3 s of starting an app waits for 1 s of quiet on purpose: 1094 ms. Big trees
take longer: the launcher's home screen (200 KB of XML) takes about 1.0 to 1.4 s, against 4.1 s for one `uiautomator dump`.
The first call after a pause of an hour also starts the helper (0.3 to 1.3 s). On mobile data (100 ms round trip) an earlier
build read the screen in about 0.5 s and tapped in about 0.11 s.

Where the time went (p50 of 7): `uiautomator dump` 2325 ms; starting a Java program on the phone (every `content` call,
so Portal's reads too) 1147 ms; `screencap -j` 374 ms for 430 KB; an `adb shell` that does nothing 79 ms;
`adb devices` 7 ms. The network round trip was 20 ms on average, 6 to 82 ms.

What changed: one helper process stays running on the phone at the end of one `adb shell` (rose/phone_fast.py,
android/phone-helper/RoseUi.java). A round trip on it took 17 ms (p50 of 30, phone locked). Starting it takes about 0.6 s.

- The screen is read without starting Java each time, and once it has been still for 150 ms, not 1 s. Right after an app
  was started, and on pages that load from the internet, the 1 s rule stays.
- `phone_click_text` has the phone check that the label is still in the same place before it taps.
- Portal isn't needed for speed: its reads cost about 1.2 s because of the `content` command. Phone Jarvis still adds OCR
  for screens without text.
- Messages, voice notes, WhatsApp video calls and the Speaker button use the fast reads. Send and Video call are pressed on a quick
  read only if the chat's title is the right person and, for Send, the box holds exactly the text. Otherwise ROSE waits for a calm
  screen. A call is reported as soon as the phone's call state changes, not after a fixed 2.5 s.
- Steps that share or save (photo, contact, note) still use `uiautomator dump` and the plain tap, with their old timing.
- Without the helper (`phone_fast = false`, or it can't start) the old path runs.

### Live OCR cache of the phone screen: tried, not used

Phone Jarvis has no live OCR cache (it asks Portal on every read). `scripts/bench_phone_ocr.py` is a prototype of one: it keeps
taking screenshots through the helper and reads the changed parts with `rose/ocr.py`. p50 of 5, in ms:

| | Fast tree read | OCR, 1024 px | OCR, 1600 px |
|---|---|---|---|
| Tap, then the new page is read | 590 | 778 | 960 |
| Still screen, checked after asking | 270 | 151 | 153 |
| Still screen, last text from memory | - | under 0.1 | under 0.1 |
| Labels read exactly (of 15) | 15 | 14 | 14 |
| Constant cost: laptop / phone CPU, traffic | none | 21% / 32% of a core, 239 KB/s | 53% / 34%, 389 KB/s |

It is slower after a tap, which is what macros wait for. It doesn't know which text is a button, and it would keep taking
screenshots of everything on the phone. OCR stays the backup for screens without text.
