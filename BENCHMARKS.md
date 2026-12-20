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
