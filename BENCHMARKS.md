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
