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
