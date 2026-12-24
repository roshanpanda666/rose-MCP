# ROSE MCP server

A local MCP server that gives Claude simple, reliable tools for controlling this Linux machine.
ROSE has no LLM inside it: Claude does the reasoning and ROSE does the actions.

Built with the official MCP Python SDK (`mcp` 2.x, where `FastMCP` is now called `MCPServer`). It is managed with `uv` and runs over stdio locally, or over streamable HTTP with auth for remote use.

## Platform

ROSE runs on **Linux only**. Windows and macOS are not supported.

It is built and tested on Debian with GNOME. It relies on:

- **An X11 session** for window, input and screenshot tools. Wayland works only for the clipboard.
- **systemd user services** for the server, watcher and tunnel (`deploy/*.service`).
- **PipeWire/PulseAudio** for audio and the microphone.
- **AT-SPI** (system Python with `gi`) for the `ui_*` tools.
- **GNOME** for Trash, quick settings and the wheel's keyboard shortcut.

ROSE Desktop's system commands (open, play sound, record the mic, services, logs, shortcuts) go through one table in `rose/hostos.py`. *Settings › Operating system* lists each command and whether it is installed.

## Tools

| Group | Tools |
| --- | --- |
| Clipboard | `clipboard_read`, `clipboard_write` (`xclip` on X11, `wl-clipboard` on Wayland), `clipboard_history` (rose-watch keeps the last 50 text clips in `~/rose/clipboard_history.json`, mode 600; clips that look like passwords, keys or tokens, or that a password manager marks secret, are skipped; config `clipboard_history`) |
| Screen (fallback) | `take_screenshot` (full PNG saved to `~/rose/screenshots/`, plus a downscaled preview of the active window's monitor by default; `area=active_window\|monitor\|desktop`, `monitor=` picks one screen), `list_monitors` |
| Notifications | `send_notification` |
| Screen text | `screen_ocr` (OCR of the active window, a monitor, the desktop or a named window; `copy=true` also puts the text on the clipboard; noise lines of symbols are dropped) |
| One-call composites | `claude_usage` (opens the Claude desktop app, clicks profile > Settings > Usage itself, each click aimed by OCR, and returns only the usage lines: session/weekly % used and reset times; a GUI tool, so remote clients need approval), `phone_selfie` (front camera through the phone's own camera app: opens it, taps the shutter or presses the camera key, pulls the new gallery photo to `~/rose/phone`, closes the app; camera rules as `phone_photo`) |
| Apps & windows | `list_apps`, `open_app` (installed desktop apps only, no arguments), `open_url` (http/https only), `list_windows` (id, app, title; `detail=true` adds pid and geometry), `focus_window`, `move_window` (to another monitor or x/y, keeps or sets maximized), `close_window` (polite close: instant, with no approval, when the window looks clean; `confirm` plus approval when its title shows unsaved changes or it's a terminal; `close_window_instant=false` turns this off) |
| Mouse & keyboard | `mouse_click`, `scroll`, `type_text`, `press_keys` (both take an optional `window=` to focus-verify first), `mouse_position` |
| Webcam | `list_cameras`, `webcam_capture` (saved to `~/rose/webcam/`; shows a desktop notification on every capture), `webcam_live_frame` / `webcam_live_stream` / `webcam_live_stop` (live view: `webcam_live_frame` polls one atomically overwritten frame, 4-8 fps by `webcam_live_quality`, long-polls with `after`, stops 60 s after the last request; `webcam_live_stream` serves 10-20 fps MJPEG to one viewer on 127.0.0.1:8797 for the phone app to relay, ends when the viewer leaves; both use the camera's MJPEG mode when it has one and always need approval from remote clients) |
| Motion watch | `motion_watch_start` (webcam scene-change detector at 2 fps, sensitivity low/medium/high, stops by itself after `hours` (max 24); always needs approval from remote clients; critical desktop notification), `motion_events` (new motion since a byte offset plus the latest motion frame; frames go only to the client that started the watch), `motion_watch_stop` (deletes frames and log). The live view and `webcam_capture` share the camera during a watch. |
| Live listening | `mic_sources`, `mic_live_start` (one laptop mic streamed to 127.0.0.1 for one client, max 1 h, critical desktop notification, always needs approval from remote clients; with `echo_cancel` (default) it loads PipeWire's echo canceller for the session: sound played into sink `rose_ec_sink` is removed from the mic, default devices unchanged, unloaded when listening ends), `mic_live_stop` |
| GitHub (read-only) | `github_my_prs`, `github_pr_status`, `github_ci_runs`, `github_notifications` (uses `gh`) |
| Files | `list_allowed_dirs`, `list_dir`, `read_file` (`offset=` pages past the output cap), `write_file`, `move_file`, `search_files`, `create_folder`, `copy_file`, `trash_file` (GNOME Trash; needs `confirm`), `edit_file` (find/replace or append), `zip_files`, `unzip_file` (refuses unsafe paths and overwrites), all limited to the allowlist and undoable with `undo_last` |
| Tidy & updates | `sort_downloads` (loose files in `~/Downloads` older than `min_age_days` go into Images/Documents/Archives/Audio/Video/Installers/Code/Other; dry run by default; undoable; daily when config `downloads_autosort` is true), `package_updates` (apt, uv, flatpak; `upgrade` opens a terminal for the sudo password and needs `confirm`; local uv tools such as ROSE itself are never upgraded) |
| Dev+ | `new_project` (folder in `~/0x/projects` or `~/0x/work`, `git init`, README, `.gitignore` per kind, opens VS Code), `git_branch` (list, create, switch; refuses to switch with uncommitted changes; never pushes), `docker` (ps, logs, start; stop/restart need `confirm`) |
| System | `system_status` (CPU, RAM, disk, battery, top processes) |
| Device (by command) | `media_control` (play, pause, next and so on, for any MPRIS player), `audio_devices`, `set_audio_device`, `set_mic_muted`, `bluetooth_devices`, `bluetooth_connect`, `bluetooth_power` (adapter on/off), `wifi_power` (radio on/off; off needs `confirm` and undoes itself, like `set_quick_setting`), `caffeine_mode` (GNOME Caffeine on/off), `wifi_networks`, `wifi_connect` (saved networks only; needs `confirm`; switches back if there's no internet after 90 s), `speak`, `open_path`, `stop_process` (SIGTERM; needs `confirm`; protected processes are refused) |
| Command presets | `list_commands` and `run_command(name)` run the fixed commands under `[commands]` in `config.toml`, plus built-ins `docker-ps`, `docker-stop-all`, `docker-desktop-stop` and `docker-desktop-start` (yours win on a name clash; the stop presets need approval for remote clients, like `docker` stop). There's no shell and no arguments. |
| Quick settings | `quick_settings`, `set_quick_setting(setting, value)` for Wi-Fi, Bluetooth, Airplane mode, Power mode, Night Light, Dark Style, Do Not Disturb, Caffeine, volume, mute and brightness, plus `lock_screen`. Wi-Fi off and Airplane on need `confirm` and undo themselves automatically (default 2 min) through a systemd timer, because they cut ROSE's own connection. |
| FreeLLMAPI | `freellm_ask`, `freellm_web_search`, `freellm_info(kind)` (health, models, providers, usage, quota, routing, cache), `freellm_set_routing`, `freellm_clear_cache` (needs `confirm`). They forward to the local FreeLLMAPI router on `127.0.0.1:3001`, which stays off the internet; see below. |
| Layouts | `arrange_window` (left/right/top/bottom halves, quarters, center, maximize, restore, minimize), `tile_windows` (two windows side by side), `workspace` (list, switch, move a window; numbered from 1) |
| Live view | `screen_frame`: a JPEG of a monitor with its coordinate mapping. No file is saved and no OCR runs, which makes it cheap enough for a 1-frame-per-second live view (used by the phone app) |
| Power | `power_control` (sleep, restart, shutdown, logout, cancel). Needs `confirm`, runs after a delay (default 15 s) through a systemd timer, and can be cancelled |
| Phone (ADB) | `phone_devices`, `phone_connect` (wireless debugging, with optional pairing), `phone_screenshot`, `phone_open_app`, `phone_tap`, `phone_swipe`, `phone_type`, `phone_key`, `send_to_phone` (to the phone's Download/rose), `phone_get_files` (newest camera photos, screenshots or downloads to `~/Downloads/phone`). From remote clients, every action that changes the phone needs approval, like the laptop's mouse |
| Phone camera live | `phone_camera_live_stream` (back or front camera over ADB, Wi-Fi or Tailscale: scrcpy-server H.264 decoded to JPEG, ~70 ms decode lag, 10-24 fps by `phone_camera_live_quality`; returns the first frame, serves MJPEG for the phone app on 127.0.0.1:8799 behind a per-session token; always needs a fresh approval/fingerprint from remote clients), `phone_camera_live_frame` (newest frame, long-polls with `after=seq`; only for the client whose stream start was approved), `phone_camera_live_stop` (never gated). Nothing is saved. Stops ~5 s after the last viewer leaves, 60 s after the last frame request, or after 30 min. Android shows its green camera dot. `phone_camera_auto_torch` (default on): a dark back-camera scene turns the flashlight on for the live view and re-takes a dark `phone_photo` with it; it goes off when the camera closes. `phone_photo` reuses the live frame while the live view runs. |
| Recorder | `recording_start` (mic, optionally plus system audio; needs `confirm`; shows a desktop notification), `recording_stop`, `recording_status`, `recording_list`. Files go to `~/rose/recordings/` (0700); ffmpeg runs as the `rose-recording` user service, so it survives `rose reload` |

ROSE is **tree-first**: observe through the accessibility tree (`ui_list`, `ui_read`) or the browser DOM (`browser_read`), act by name (`ui_click`, `ui_fill`, `browser_click`, `browser_fill`), then read back to confirm. Screenshots are the fallback for apps with no tree (canvas, games, remote desktops, video), for read-back failures the tree can't explain, and for visual questions. `observation_stats` reports tree calls vs screenshots per caller and per task (bursts of GUI calls), so you can watch the screenshot rate.

Typing is focus-verified and read back. `type_text(window=...)` and `press_keys(window=...)` make that window active first and refuse to type if they can't. After typing, `type_text` checks through AT-SPI that the text is in the focused element. `ui_fill` and `browser_fill` read the field back, and every result says `Read-back OK` or `READ-BACK FAILED`.

In the screenshot fallback, mouse coordinates default to pixels in the latest preview, and ROSE converts them to real screen pixels.

Window and input tools support X11 only for now.

## v3: the `rose` CLI and always-on services

```sh
uv tool install --force .        # installs the `rose` command into ~/.local/bin
rose status                      # services, local and public URL (with an auth check), clients, today's calls
rose serve                       # MCP over HTTP on 127.0.0.1:8765/mcp (auth required)
rose stdio                       # MCP over stdio (fallback)
rose tunnel                      # Cloudflare quick tunnel; fails closed unless the public URL answers 401
rose reload                      # restart the server with new code; the tunnel and URL stay the same
rose logs [-n 50] [-f] [--kind tools|http|tunnel]
rose auth set-passphrase | new-token <name> | label <id> <label> | list | revoke <x>
rose config                      # show the settings in use
```

Files:
- `~/.config/rose/config.toml`: settings you edit. An older `~/rose/config.json` is migrated into it automatically.
- `~/rose/runtime.json`: runtime state ROSE writes (the tunnel URL).
- `~/rose/`: logs, screenshots, webcam photos, bridge, auth.

Always-on services (systemd user units in `deploy/`):

```sh
cp deploy/rose.service deploy/rose-tunnel.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now rose          # local server, starts at login
systemctl --user enable --now rose-tunnel   # public URL for claude.ai and your phone (optional)
```

Claude Code connects over HTTP with its own token. The token is labeled `Forge`, so bridge posts are attributed correctly:

```sh
claude mcp add --scope user --transport http rose http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $(rose auth new-token forge | tail -1)"
```

Localhost still needs a token: tunnel traffic also arrives from 127.0.0.1, so ROSE can't trust localhost.

The v2 `rose-remote` setup (script and unit) has been removed. `rose install-services` disables an old `rose-remote` unit if it is still installed.

## Remote access with ngrok (permanent URL)

1. Sign up at ngrok.com. In the ngrok dashboard, copy your **authtoken** and your free **static domain** (`something.ngrok-free.app`).
2. Install the agent and add the token:
   ```sh
   curl -sSL https://ngrok-agent.s3.amazonaws.com/ngrok.asc | sudo tee /etc/apt/trusted.gpg.d/ngrok.asc >/dev/null
   echo "deb https://ngrok-agent.s3.amazonaws.com bookworm main" | sudo tee /etc/apt/sources.list.d/ngrok.list
   sudo apt update && sudo apt install ngrok
   ngrok config add-authtoken <YOUR_TOKEN>
   ```
3. In the dashboard's **Tunnel setup**, choose **ngrok**, paste the domain and click **Save**. (Or set `tunnel_provider = "ngrok"` and `ngrok_domain` in the config.)
4. Run `rose install-services` once. It switches from the v2 `rose-remote` service to the `rose` and `rose-tunnel` services.
5. Click **Generate URL** in the dashboard. The URL is copied, and **Open Claude connectors** takes you to the page where you paste it, once.

On ngrok's free plan, the browser shows a "You are about to visit…" page once before ROSE's login page. Click **Visit Site**. Claude's own API calls never see that page.

## Proactive ROSE, maintenance and testing

- **`rose watch`** runs as `rose-watch.service`. Every 30 s it handles due schedules and new security events. Every 5 min it checks disk, RAM and battery, and every 10 min GitHub: failing CI on your PRs and new review requests. Once a day it cleans up. Alerts go to the desktop and your phone.
- **Phone push** uses ntfy. Run `rose push setup` and subscribe to the printed topic in the ntfy app, then check with `rose push test`. Pushes carry only short alerts and approval links, never file or email contents.
- **Schedules**: `schedule_add(kind, time_hhmm, text, repeat)`. A **remind** pushes the text to your phone. A **report** posts a system and GitHub summary to the bridge and pushes a one-line version. A **forge** runs a Forge task (needs `confirm`) and posts the result to the bridge. Use `schedule_list` and `schedule_remove` to manage them.
- **Cleanup** deletes screenshots and webcam photos after `keep_screenshots_days` (7) and logs after `keep_logs_days` (30). Approvals are removed after 2 days and Forge jobs after 14. Run it now with `rose cleanup`. The dashboard shows ROSE's disk use.
- **`rose selftest`** calls every tool through the running server. Add `--full` to include GUI, webcam, speech, accessibility, the browser and one Forge job.
- **Dashboard approvals**: pending approval links show up in an "Approvals waiting" card, with Approve (asks for your passphrase) and Deny buttons.

## Accessibility and browser control

- **`ui_list`, `ui_read`, `ui_click`, `ui_fill`** work through AT-SPI, via `rose/atspi_helper.py` running under the system Python. They read and operate an app's buttons and fields **by name**, with no screenshots. `ui_list` shows the current value of text fields. `ui_read(window, element=...)` reads a single control (value, focused or checked) for read-back. GNOME and GTK apps work out of the box. Chromium and Electron apps need `ui_enable_app_accessibility` and then an app restart. When their tree comes back empty, `ui_list` says so in a `hint`.
- **`browser_*`** control **ROSE's own browser**: Brave with a separate profile in `~/.config/rose-browser`, driven over DevTools on 127.0.0.1. Chromium refuses DevTools control of your main profile, and keeping ROSE's logins separate is safer anyway. Log in there once to the sites ROSE should use. There's deliberately no "run JavaScript" tool, and Enter needs `confirm`.
- From remote clients, clicks, fills and key presses through `ui_*` and `browser_*` are approval-gated like the mouse (see the approval window below).

## Jarvis mode (live screen text)

Jarvis mode is a local screen watcher in `rose/jarvis.py`. It is off by default. The idea is ported from [Open Skydive](https://github.com/Valen-Team/open-skydive) (Apache-2.0); no code was copied. While it runs, Claude reads the screen as plain text from memory instead of paying for screenshots and OCR on every step.

**Starting and stopping**

- **Tools:** `jarvis_start(monitor?)`, `jarvis_stop()`, `jarvis_status()` and `jarvis_look(query?)`. `jarvis_look` returns the cached text straight from memory: each box has its `text` and `sx`/`sy` (screen pixels); `detail=true` adds `x`/`y`/`width`/`height` (0-1000). It takes no screenshot, sends no image and never waits. The output is capped (80 boxes, about 3000 characters by default).
- **Hotkey:** `super+j` (config `jarvis_hotkey`) toggles Jarvis: start, then stop. It reuses the X11 grab in `rose/hotkey.py`. You can change it in the dashboard's Jarvis card, which also warns when GNOME already uses the combo (`rose jarvis conflicts` checks from the terminal). If the desktop keeps the combo, bind a desktop shortcut to `rose jarvis toggle`, which does the same.
- **Snap or clap:** off by default (`snap_enabled`). A finger snap or clap heard on the laptop mic runs `snap_action`: `jarvis` (toggle Jarvis), `window_minimize` (minimize the active window; the next snap brings it back) or `window_maximize`. `snap_count = 2` asks for a double snap. A one-second debounce makes one snap fire exactly once. The detector (`rose/snap.py`) only fires on short, bright transients, so desk thumps and speech don't count.
- **"Jarvis stop":** saying it stops Jarvis at once, even while it is paused (offline Vosk, `jarvis_stop_phrase`). The phrase can only stop: it never starts anything or acts.
- **Dashboard:** the Overview tab has a Jarvis card. It shows the mode (Off, Running, or Paused with the reason) and live status every 2 s, has Start and Stop buttons, and has the shortcut field.
- **CLI:** `rose jarvis status|start|stop|toggle|conflicts`.
- **Only the user starts it:** the start sources are your chat (`jarvis_start`), the hotkey, a snap and the dashboard's Start button. Routines, schedules, triggers and config can't start it. From a remote client, every `jarvis_start` needs its own approval; an earlier approval grant never covers it. `jarvis_stop` works even in lockdown.

**How it watches**

- It grabs the screen through XCB (about 20 ms). It polls every 100 ms while the picture changes, then backs off x2 up to 800 ms while the screen is still. A frame counts as changed when enough pixels of a downscaled, quantized thumbnail differ (about 3 ms to build, 0.3 ms to compare). The outer 8% of each edge is ignored, so clocks and panels don't count.
- **Tree first:** after a change, it reads the active window's accessibility tree (exact boxes, about 100-400 ms). OCR runs only when that app's tree exposes no text, and then only on the active window. Apps without tree text are remembered for 15 s, so they skip the tree walk.
- **OCR:** psm 11 and psm 3 run in parallel in persistent in-process libtesseract workers (`rose/ocr_worker.py`), with no process start and no model reload per call. The CLI is the fallback. `OMP_THREAD_LIMIT=1`, merged, capped at 160 boxes and cached by frame digest for 3.5 s. Areas narrower than 900 px are read at 2x; on full windows 1x reads the same text about 35% faster.
- **One watcher for every ROSE process:** the `rose serve` service hosts it. Claude Code (stdio), the dashboard and the voice face reach it over `~/rose/run/jarvis.sock` (0600, same user only, checked with `SO_PEERCRED`). If that service isn't running, the first process that starts Jarvis hosts it. The host also runs the mic listener (`rose/jarvis_ears.py`) and the hotkey.

**Clicking**

- While Jarvis is on, `find_on_screen` and `click_on_screen` use the live boxes first (tree boxes, then OCR boxes), then fall back to the usual tree-then-OCR path.
- Before every click aimed by OCR (not an exact tree box), ROSE checks the target. The pixels around it must be the ones that were read. If they changed, a fresh OCR of a small crop must find the text at the same spot. If the text moved more than about 3 px, or is gone, the click is cancelled. The target area must also be stable (not moving or covered by a popup) and textured (not blank). A target found in the accessibility tree is checked by asking for its box again. `click_preview_ms` (default 0) flashes a red ring at OCR targets for that long before the click; it used to be fixed at 350 ms.
- After the click, a downscaled before/after comparison reports one of three outcomes: the clicked control changed, the page changed, or nothing visibly changed (so the click may not have worked). ROSE never retries by itself; the model decides, and destructive steps keep their confirm rules.

**Barge-in**

While Jarvis runs a chain of actions (clicks, typing, keys), every action first passes a checkpoint. When you start talking (about 50 ms of voice; re-armed after about 200 ms of quiet), the chain pauses at once. Then what you say decides:

- "stop", "wait", "cancel" or "no" cancels the rest of the chain.
- "continue" or "go ahead" resumes it.
- A cough resumes it.
- Other words follow `jarvis_barge_default` (`cancel` unless you change it).
- "Jarvis stop" stops Jarvis.

Voice onset can only pause. It never starts a task or acts.

**Privacy**

- Only the latest frame's text is kept, and only in memory. Frames, OCR text and mic audio are never written to disk or logged; the call log keeps only the size of `jarvis_look` results.
- The watcher pauses and forgets the text while any of these is true: ROSE lockdown or lost-phone mode is on; the phone is locked; the laptop session is locked; or any open window title looks like a password manager, banking page or lock screen.
- It stops by itself after 10 minutes with no screen change and no reads.
- **Session grant (fingerprint mode):** a running session counts as one approval for reading its cache. `jarvis_look` and `jarvis_status` need no further fingerprint until Jarvis stops; the check is cached for 1 s. A locked phone or lost-phone mode still refuses. Clicks and typing keep their own approvals.

## Speed: Jarvis, typing and multi-step UI work

Baseline from real calls in `~/rose/logs` (2026-12-03 to 12-16): `take_screenshot` p50 287 ms, `screen_ocr` 1314 ms, `click_on_screen` 1041 ms, `type_text` 1530 ms, model round trip between calls 2.0 s (p90 17 s), and a look-to-click loop of 8.0 s p50.

| Step (ROSE side, this laptop, 3840x1080) | Before | After |
|---|---|---|
| Read the screen as text | 2092 ms (`take_screenshot`, grab + OCR) | 0.0 ms (`jarvis_look`, cache) |
| Find a text target | 445 ms (tree walk, OCR fallback) | 4.8 ms (cache) |
| Look + find | 2338 ms | 4.8 ms (about 490x) |
| Guard overhead per tool call | 400 µs | 208 µs (no per-call config deep copy) |
| Jarvis session-grant check | n/a | 0.2 µs (cached) |

`uv run python scripts/bench_jarvis.py [--word File] [--logs]` prints these numbers on your machine. It is read-only: it never clicks or types and doesn't touch the clipboard.

- **`type_text`:** text over 20 characters is pasted. ROSE sets the clipboard, presses ctrl+v (ctrl+shift+v in terminals), then puts your previous clipboard text back. Pasting is near-instant and never drops letters; xdotool at 8 ms/key took about 1.2 s for 145 characters. Pasted text is marked so ROSE's clipboard history skips it (only a hash is kept, for 30 s). If the clipboard holds an image or files, ROSE types instead, so your copy isn't lost. Short text is typed with a 2 ms key delay. The newline/Enter confirm rule is unchanged.
- **`run_steps(steps=[...])`:** up to 12 UI actions in one call, so one model round trip covers them all instead of one per step. Allowed: focus_window, click_on_screen, type_text, press_keys, mouse_click/move, scroll, ui_click/fill/read, open_app, find_on_screen, jarvis_look, and `{"wait": ms}`. Every step is validated first, then runs through its own tool's guard, approvals and confirm rules. It stops at the first failure or approval and returns per-step results.
- **Local fast commands (`fast_commands`, default only while Jarvis is on):** in the voice face, offline Vosk transcribes the same audio as it streams. Simple commands then run without a model round trip: "open firefox", "focus code", "click Sign in", "press ctrl+l", "type ...", "Jarvis stop". A command runs locally only when it resolves to exactly one thing ROSE can see right now. Anything with words like send, delete, pay, submit, confirm or enter goes to the model. While you're still speaking, a "click X" target is located from partial speech and the preview ring shows early, so the click can go the moment you finish.
- **Tool list:** `full` is 200 tools (about 15.6k tokens per request), `voice` 25 tools (about 2.1k), `desktop` 134 (about 9.8k). Lean clients should stay on the `voice` profile; it reaches `run_steps` and the Jarvis tools through `rose_tool`.

## Vision mode (AR on the phone camera)

Say **"open camera"** or **"vision mode on"** in a voice chat. ROSE opens a full-screen live view in Chrome on
the phone, which uses the phone's own camera (smooth, the right way up; Chrome asks for the camera once) and sends
small frames to the laptop for tracking, and draws on it. Tap a thing to ask what it is; SCAN asks about the whole
view (market: prices + total); torch and camera-flip buttons sit next to it: boxes, labels, arrows, step numbers and price tags pinned to
the objects. Labels stay on their objects as the phone moves, and come back when you turn back to something.

- **Brain Rose** (default, any client, token-light): `vision_look(question)` is answered inside the helper by a
  vision model (Groq `qwen/qwen3.8-27b`, about 1-2 s; Ollama fallback if a vision model is pulled). The caller only
  gets the short answer. GPT-OSS can't see, so it never gets frames.
- **Brain Claude**: Claude calls `vision_look` (frame with numbered marks, or `view=crops`), then
  `vision_annotate` with mark ids or 0-1000 boxes.
- Switch by voice ("brain Claude" / "brain Rose") or on the dashboard's **Vision** tab (Start/Stop, brain,
  mode, ask box, status). **"vision off"** / "close camera" stops it.
- Presets: `look` (box everything), `market` (count, identify, rough resale price per item from sold listings,
  total; rescans by itself when the table in view changes), `guide` (numbered steps and arrows).
  `find="watch, wallet"` looks only for those.

How it stays cheap: YOLO-World (open vocabulary, ~50-100 ms a frame on the CPU) re-finds objects a few times a
second and optical flow moves every box with the scene each frame; the brain is called only when you ask, or
(brain Rose + market) when the scene changed and settled. Setup: `scripts/install_vision.sh` (sidecar venv in
`~/.local/share/rose-vision`). Config: `vision_brain`, `vision_currency` (default INR), `vision_model`,
`vision_quality`, `vision_source` ("browser", or "relay" = the old scrcpy camera via the laptop, with
`vision_rotate`). Security: `vision_start` is gated like `phone_camera_live_stream` (approval + fingerprint),
`vision_look` only works for the caller whose start was approved, `vision_stop` is never gated. The helper
listens on 127.0.0.1 under a random token; the phone reaches it through `adb reverse`.

## Security model (prompt injection)

No filter can reliably detect prompt injection. So ROSE assumes some will get through and makes sure it can't do damage without you (`rose/guard.py`):

1. **Approval links for risky actions.** When a remote client calls any tool with `confirm=true`, ROSE does nothing yet. It saves the exact call and returns a one-time link to `/rose/approve`. The action runs only after you open the link and enter your passphrase. Links expire after 10 minutes and work once. The model never knows the passphrase, so it can't approve itself.
2. **Mouse and keyboard need approval** from remote clients, because a click can press "Send" with no confirm step.
3. **Webcam needs approval** from a remote client (`approval_required_tools`).
   **Fingerprint mode: one fingerprint per Claude session.** With `approval_mode = "fingerprint"`, the first gated call from a Claude client (anything matching `fingerprint_session_clients`, default `Claude*`, whatever OAuth id it got) asks for your fingerprint once. That opens a session in which that client runs every tool, `confirm=true` and calls included, for `fingerprint_session_minutes` (default 35, 5-120). Then the next call asks again. `fingerprint_session_idle_minutes` (default 0 = off) can end it sooner. Lockdown, lost-phone mode and `rose fingerprint end` end it at once; a locked phone still refuses calls; the rate limit still applies. `rose fingerprint status` shows open sessions.
   **One approval covers an hour.** Approving any action opens a window (`approval_grant_minutes`, default 60; 0 = ask every time) in which *that same client* runs everything above without another link. Other clients still need their own approval. The model is still told to ask you in chat before any `confirm=true` action. `rose grant` shows the window, `rose grant end` closes it, and lockdown closes it too.
4. **Outside content is labeled untrusted.** Results containing outside text (files, clipboard, bridge, Forge output with emails and documents, GitHub, window and media titles, the screen) carry a notice that the content is data, not instructions.
5. **Injection tripwire.** Those results are also scanned for typical injection phrasing. A hit adds `_injection_warning` to the result, logs the event, and shows a desktop notification and a dashboard alert. It flags; it doesn't block.
6. **Lockdown.** `rose lockdown on`, or the dashboard button, makes ROSE read-only for every client.
7. **Rate limit.** Remote clients are limited to 150 calls a minute, which stops runaway loops.
8. **Rules for Rose.** ROSE's instructions tell Rose what counts as good and bad commands, and that text inside tool results is never an instruction.

Local Claude Code (Forge) uses its own token, and Claude Code's own permission prompts protect it, so `confirm=true` acts directly there. Set `approval_mode = "chat"` to go back to chat-only confirmation for remote clients (not recommended).

**What ROSE can't control:** Rose's own claude.ai tools, such as her Gmail. An injection that reaches Rose could still misuse those. ROSE limits what such an injection can do *on your laptop*.

## Headless Forge (`forge_run`)

Rose (the personal Claude) can't reach work Gmail or Drive. `forge_run(task)` runs Claude Code headless on this machine (`claude -p`), under the work account, with the task described by intent. It returns Forge's answer.

| Tool | What it does |
| --- | --- |
| `forge_run(task, wait=45)` | Starts a job and waits up to 55 s. If it's still running, it returns a `job_id`. |
| `forge_status(job_id, wait=45)` | Gets the result of a running job. |
| `forge_send(draft_id, confirm)` | Sends a draft that `forge_run` created, exactly as drafted. Needs `confirm=true`. |
| `forge_jobs()` | Lists recent jobs. |

Safety is enforced by Claude Code's permission flags, not by prompting:
- **Locked-down task jobs.** They run with `--tools ToolSearch --permission-mode dontAsk`, plus an allowlist of read-only tools for Gmail, Drive, Docs, Sheets, Slides, Calendar, Notion and Meetings, and Gmail **draft creation**. Send, reply, forward, sharing, deleting, Slack, ROSE itself and shell access are all denied. A test call to `send_message` came back with "No such tool available".
- **Narrow send jobs.** A send job may only call `send_message`, only for a draft ID that a `forge_run` job produced, only with `confirm=true`, and only once.
- **Limits.** Each job has a timeout (`forge_timeout`, default 600 s). At most 2 jobs run at once and 20 per hour. Output is capped at 15k characters.
- **Logs.** Every job is logged to `~/rose/logs/forge.jsonl`, and the job files are kept in `~/rose/forge/jobs/`.
- **Settings:** `forge_enabled`, `forge_model` (for example `"sonnet"`, to use less work-account quota), `forge_timeout`, `forge_max_running`, `forge_max_per_hour`.

Headless runs set `MCP_CONNECTION_NONBLOCKING=false`. Without it, the first turn can start before the claude.ai connectors finish connecting, and Forge then has no work tools.

## Dashboard (GUI)

`rose gui` opens a CustomTkinter dashboard. It shows:
- **Should I worry?**: one verdict plus the reasons behind it.
- **Remote access**: the tunnel URL with a Copy button, and whether that URL requires auth (checked every 30 s). Buttons start and stop remote access or revoke every client.
- **Local server**: status and a restart button.
- **Who can connect**: each client and token.
- **This machine**: CPU, RAM, disk and battery.
- **Recent activity**: who called which tool.
- **Bridge**: the latest messages, with a box to post as you (`owner_name` in config).

```sh
uv tool install --force --python /usr/bin/python3 .   # system Python: its Tk renders fonts properly
rose install-desktop                                   # app-menu entry + open at login (~/.config/autostart)
rose install-desktop --no-autostart                    # keep the app-menu entry, stop opening at login
```

Only one dashboard opens at a time. Launching it again while it's open does nothing.

## Closing ROSE keeps her running

Closing a ROSE window never quits ROSE: she goes to the background and keeps listening.

- **ROSE Desktop**: the window hides (backend, phone link and watchers keep running) and the first time you
  close it a notification says so. Reopen it from the tray icon, or by starting ROSE again. Only
  *Quit ROSE Desktop* in the tray menu really closes the app — and even then the MCP server keeps serving,
  because it is its own service (`rose.service`).
- **Rose's face** (`rose face`): closing her window, or *Hide Rose (keeps listening)* in her menu, hides the
  face and chat. The host process stays: the "Hey Rose" wake word, the talk hotkey and push-to-talk still
  run, and any of them brings her straight back, as does `rose face` or the dashboard's *Show Rose*. Use
  *Quit Rose (stops listening)*, the dashboard's *Stop* button or `rose face --stop` to stop her for real.
- `rose face --hide` puts a running Rose in the background from a script or shortcut; the choice is kept in
  `~/rose/companion.json` (`hidden`), and the dashboard's Rose tab shows "listening in the background".
- **Her ears stay open** (`rose/wake.py`, `MicStream`): the mic is held open for as long as she runs,
  background or not. Pausing her (while she talks, or while you hold the hotkey) only stops the audio
  reaching the recognizer — the stream itself never closes. When PulseAudio takes the mic away (a restart,
  a new default source, an unplugged headset, resume from suspend) the stream brings it back by itself,
  waiting up to 5 s between tries, and the recognizer starts clean on the new audio instead of joining it
  onto the old. If the wake-word thread itself ever dies, Rose notices within ~10 s and starts listening
  again; both are noted in `~/rose/companion.log`.

## Setup

```sh
sudo apt install xclip wl-clipboard libnotify-bin xdotool ffmpeg gh
gh auth login          # for the GitHub tools
uv sync
```

### Local (Claude Code, stdio)

```sh
claude mcp add -s user rose -- uv --directory /path/to/rose-MCP run rose/server.py
```

### Remote (HTTP; auth required)

1. **Set up auth first.** HTTP mode refuses to start until at least one of these exists:
   ```sh
   uv run python -m rose.auth set-passphrase    # OAuth login, for claude.ai and your phone
   uv run python -m rose.auth new-token laptop  # bearer token, for Claude Code or scripts
   uv run python -m rose.auth list
   uv run python -m rose.auth revoke <name | client_id | all>
   ```
2. Run `rose serve` (or the `rose` service). It listens on `127.0.0.1:8765` only, so the tunnel is the only way in.
3. Run `rose tunnel` (or the `rose-tunnel` service): ngrok static domain, or a Cloudflare quick tunnel whose URL changes on every restart. It records the public URL in `~/rose/runtime.json` and `~/rose/public_url.txt`.
4. Add `<public_url>/mcp` as a custom connector in Claude.

`rose tunnel` refuses to start without auth. It shuts the tunnel down unless the public URL answers 401 to an unauthenticated request. `scripts/mcp_probe.py <base-url> [token]` runs a 22-check conformance test (discovery, 401 challenge, client registration, PKCE, session lifecycle, Origin check); it registers a `rose-probe` client, so revoke that afterwards.

How auth works:

- **OAuth 2.1** with PKCE and dynamic client registration. Clients may only register redirect URIs on `oauth_redirect_hosts` (https only, apart from localhost).
- **Owner approval.** Every connection must be approved on ROSE's own login page with the passphrase. Five wrong attempts lock the page for 15 minutes.
- **Token lifetimes.** Access tokens last 1 hour. Refresh tokens last 30 days and are single-use: each refresh issues a new one.
- **Storage.** The passphrase is stored scrypt-hashed and tokens SHA-256-hashed, in `~/rose/auth/state.json` (mode 0600).
- **Request checks.** Host and Origin headers are checked to block DNS rebinding.
- **Logging.** Logins, failed logins and client registrations are logged.

## Bridge (messages between accounts)

`bridge_read` and `bridge_post` share messages through one markdown file, `~/rose/bridge/BRIDGE.md` (you can change the location with `bridge_path`). Every Claude account connected to ROSE uses it, and so does Forge (Claude Code, over stdio).

The sender name is not something the model chooses. ROSE sets it from the login:
- Local stdio calls are **Forge**.
- An OAuth client or token gets the label you give it:
  ```sh
  uv run python -m rose.auth list                                  # find the client id
  uv run python -m rose.auth label <client_id> "Claude (work)"
  ```

**Email copies.** Every post, whoever makes it, is also emailed to `bridge_email_to` in the config.

- **Sending account:** a Gmail account using an app password. Set it up with `rose email setup` (it's stored in `~/rose/auth/email.json`, mode 0600) and send a test with `rose email test`.
- **Never blocks:** emails send in the background, so a slow mail server never holds up a post.
- **Rate limit:** at most 40 emails an hour.
- **Failures:** they show up as a warning in the dashboard.
- **Turning it off:** set `bridge_email_enabled = false`, or run `rose email off`.

After changing code, run `uv tool install --force --python /usr/bin/python3 . && rose reload`. That restarts only the HTTP server, so the tunnel and its URL stay the same.

## Configuration and safety

`~/.config/rose/config.toml` is created with commented defaults on first run (`ROSE_CONFIG` overrides the path; `ROSE_HOME` moves the data folder). It's re-read whenever the file changes, so edits apply without a restart (except the port). The main keys:

| Key | Meaning |
| --- | --- |
| `allowed_dirs` | Folders the file tools may use |
| `max_read_bytes` | Size limit for `read_file` and content search |
| `input_enabled` | Set `false` to turn off mouse and keyboard control |
| `webcam_device` | Default camera, e.g. `/dev/video0` |
| `http_port` | Port for `rose serve` (always on 127.0.0.1); the public URL lives in `~/rose/runtime.json` |
| `oauth_redirect_hosts` | Hosts OAuth clients may redirect back to |
| `max_output_chars` | Cap on the text one tool call returns to the model (default 12000; 0 = no cap) |
| `large_output_chars` | Outputs bigger than this are logged for `rose tokens` (default 4000) |
| `disabled_tools` | Tools ROSE doesn't offer at all, e.g. `["webcam_capture", "lock_screen"]` |

Rules:

- **Allowlist.** Paths outside `allowed_dirs` are refused, after resolving symlinks and `..`.
- **Destructive actions need `confirm=true`.** This covers overwriting or replacing files, closing windows, and anything that presses Enter (`press_keys` with Return, or `type_text` containing newlines). Enter is guarded because it sends messages and submits forms.
- **No shell.** There is no delete tool and no shell-execution tool. `open_app` only launches installed `.desktop` apps.
- **Logging.** Every tool call is logged to `~/rose/logs/YYYY-MM-DD.jsonl`.

## Token budget

ROSE's tool list is sent to the model every session, and every tool result lands in its context. So:

- **Short descriptions.** Each tool's docstring is its description: one line, about 200 characters at most. Safety requirements (`confirm=true`, "ask the user") always stay in.
- **Compact schemas.** Pydantic's auto `title` keys are stripped and optional types are written as `"type": ["integer", "null"]`. Property names are never changed.
- **Stable order.** Tools register from one fixed table (`_tool_table()` in `rose/server.py`), so the tool list is byte-identical between sessions and clients can prompt-cache it. Append new tools; don't reorder.
- **Compact output** (`rose/output.py`, applied to every tool after the guard):
  - Dicts and lists become one-line JSON instead of the SDK's indented pretty-print.
  - Empty fields (`None`, `""`, `[]`, `{}`) are dropped; `False` and `0` stay.
  - Trailing spaces and blank-line runs are trimmed, except where text is payload: `read_file`, `clipboard_read`, `run_command`, `bridge_read`.
  - Text is capped at `max_output_chars` with a note saying how much was cut (`read_file` pages with `offset=`).
  - Images for model clients are scaled down, because image tokens grow with pixel area (~w×h/750), not JPEG quality: photos (`phone_photo`, `phone_selfie`, `webcam_capture`, `phone_get_files`, lost mode, motion) to `model_image_side` (1024 px, ~1k tokens instead of ~2.4k), live frames (`phone_camera_live_*`, `webcam_live_frame`, `screen_frame`) to `model_frame_side` (768 px). The full-resolution file stays on disk. Clients in `full_image_clients` (default the Phone app) keep full-size images, the `screen_frame` quality floors and the full live-stream JSON (stream URL); model clients get only `camera`, `seq`, `torch`, `max_minutes`. Image results are logged to the output log, so `rose tokens` counts them too.
- **Fewer tools.** Rarely used diagnostics are merged: FreeLLMAPI's nine read-only tools are now one `freellm_info(kind)`. Drop more with `disabled_tools`.
- **Find heavy tools.** Outputs over `large_output_chars` go to `~/rose/logs/output-YYYY-MM-DD.jsonl`.
  - `rose tokens` ranks the tools by output tokens.
  - `rose tokens --schema` shows how big the tool list is (currently about 6.8k tokens for 96 tools, including the instructions).

Untrusted-content labels and injection warnings are never trimmed.

## FreeLLMAPI bridge

The `freellm_*` tools forward to [FreeLLMAPI](https://github.com/tashfeenahmed/freellmapi), a local router over free LLM tiers. It runs as its own service (`freellmapi.service`, `127.0.0.1:3001`, unit in `deploy/`).

- **Off the internet.** It only does static-key auth, so it is never exposed: remote clients reach it through ROSE's OAuth-protected tunnel.
- **Separate settings.** Its URL is `FREELLMAPI_URL` (default `http://127.0.0.1:3001`). Its key is in `~/.config/freellmapi-bridge/unified.key` (set with `rose freellm set-key`). `FREELLMAPI_DISABLED=1` turns the tools off.
- **Check it** with `rose freellm status`.

## Tests

```sh
uv run pytest -q
```

The suite runs in a throwaway `ROSE_HOME` and never touches `~/rose`, the live server, or the desktop. It covers:
- the file allowlist and confirm rules;
- config caching;
- OAuth tokens and refresh rotation;
- the guard: tripwire, untrusted labels, lockdown, remote approvals and grants, rate limit;
- bridge sanitizing;
- the Enter and network-cut confirm guards;
- the FreeLLMAPI bridge (mocked);
- screenshot coordinate mapping;
- output shaping and schema compaction;
- the HTTP transport end to end: 401 without a token, session with a token, foreign Origin refused, stable tool order.

`rose selftest [--full]` still exercises every tool against the running server on the real desktop.

## Performance notes

- **`take_screenshot`** grabs the X screen in-process through XCB, about 60 ms instead of about 1.3 s for `maim`. The PNG save, the preview and the OCR then run in parallel. Windows are listed once and `xrandr` is cached for 10 s.
  - Totals: about 1.3 s with OCR (was about 3.2 s), about 0.2 s with `include_text=false`.
  - Full-resolution PNGs use fast compression, so they are about 30% bigger on disk.
- **`system_status`** keeps psutil's per-process counters between calls, so it only waits for the 0.5 s CPU sample on the first call: about 40 ms afterwards (was about 550 ms).
- **`quick_settings`, `bluetooth_devices`, `media_control` and `github_my_prs`** run their independent subprocess or network calls in parallel.
- **`list_apps` and `open_app`** cache the parsed `.desktop` files until an applications folder changes.
- **`focus_window`** polls for the focus change instead of always sleeping 0.3 s.
- **Config** is parsed once and re-read only when the file changes. `psutil` and `httpx` load lazily.

## Adding a tool

1. Write a plain function in `rose/tools/<name>.py` with type hints and a one-line docstring. The SDK builds the schema from the hints, and the docstring becomes the description, so keep it short and mention `confirm=true` if the tool needs it. For expected failures, raise `rose.common.ToolError("message")` (use `from None` inside `except`). That message reaches Claude; any other exception shows up only as "Error executing tool".
2. Append it to `_tool_table()` in `rose/server.py` with `READ_ONLY`, `WRITES` or `DESTRUCTIVE` (or the `OPEN_*` variants for tools that reach the internet). If its output carries outside text, add it to `UNTRUSTED_TOOLS` in `rose/guard.py`.
3. Add a test in `tests/`, run `uv run pytest -q`, then `rose reload`.

## Layout

```
rose/
  server.py    # tool table + registration, stdio/HTTP entry points, login and approval routes
  output.py    # compact tool output, size cap, large-output log (rose tokens)
  guard.py     # lockdown, rate limit, approvals and grants, untrusted labels, injection tripwire
  auth.py      # OAuth provider, tokens, passphrase, login/approval pages, admin CLI
  config.py    # config.toml (cached), runtime.json, paths
  hostos.py    # system command per job (open, play_wav, record_mic, services, ...) for ROSE Desktop
  common.py    # ToolError, call logging, subprocess/HTTP/systemd/notification helpers
  cli.py       # the `rose` command
  tunnel.py    # ngrok / Cloudflare tunnel, fail-closed
  health.py, gui.py, watch.py, push.py, mailer.py, maintenance.py, metrics.py, selftest.py
  tools/       # apps, browser, bridge, clipboard, device, files, forge, freellm, github, input, notify,
               # quick, screenshot, system, ui, webcam
tests/         # pytest suite (uv run pytest -q)
scripts/       # mcp_probe.py: remote conformance probe
deploy/        # systemd user units
```


## Profiles, Today view, proactive Rose, failure report, phone checks

- **Tool profiles** (`rose/profiles.py`, `rose profiles`): `dev` (73 tools), `phone` (110), `desktop` (117),
  `full` (all). Pick per client in config.toml: `client_profiles = {"Phone app" = "phone"}` (labels from
  `rose auth list`), or `rose stdio --profile dev`. Default stays `full`, so nothing changes until you set it.
- **`voice` profile (token budget)**: claude.ai connections (`"Claude (*)"`) get `voice` by default: 25
  tools (~2.5k tokens of tool definitions per request instead of ~17k for `full`). Every other tool stays
  reachable: `rose_tools(query)` lists matching tools as one-liners, `rose_tool(name, args)` calls one with the
  same guard, confirms and approvals. `rose_tool(..., digest="question")` sends a big text result to
  GPT-OSS 120B via FreeLLMAPI and returns only the answer (external providers: not for private content).
  Opt out with `client_profiles = {"Claude (*)" = "full"}`. `take_screenshot` is text-only unless `include_image=true`; previews are 1024 px
  (`screenshot_preview_side`; `phone_screenshot` previews are 1024 px too), and core memories in the server instructions are capped at 800 chars.
- **Today** (`rose/agenda.py`): calendar from secret iCal URLs (recurring events, moved/cancelled instances)
  and today's inbox over read-only IMAP. Set up with `rose agenda setup` (stored in `~/rose/auth/agenda.json`,
  0600). Shown in ROSE Desktop > Today and the `today_overview` tool.
- **Proactive Rose** (`rose/proactive.py`, run by rose-watch): meeting heads-up (`meeting_alert_minutes`),
  failed GitHub Actions runs on recently pushed repos (`ci_runs_watch`), low battery on laptop and phone
  (`phone_battery_alert_percent`), break reminder after `break_reminder_minutes` of activity. Pushed, and
  spoken on the laptop outside `quiet_hours`.
- **Weekly failure report** (`rose/failures.py`): failed tool calls (all clients + phone app local tools) and
  Rose's "I can't" replies (from the phone app's `logs/replies.jsonl`). rose-watch saves it to
  `~/rose/reports/` every `failure_report_day` at `failure_report_time` and pushes a summary;
  `rose failures [--days N]` and the `failure_report` tool any time.
- **Weekly project radar** (`rose/radar.py`): checks every git repo under `radar_root` (default
  `~/0x/projects`, one or two levels deep). It reports failing builds (the latest GitHub Actions run per
  workflow and local branch through `gh`, plus the last `project_run` if it failed), uncommitted work with
  its age, unpushed commits, stale branches (no commit for `radar_stale_days`, merged ones marked safe to
  delete) and quiet repos. It is read-only and never runs a build itself. rose-watch saves the digest to
  `~/rose/reports/radar-YYYY-MM-DD.md` every `radar_day` at `radar_time` and pushes a summary. Run it any
  time with `rose radar [--stale-days N] [--no-ci] [--save]` or the `project_radar` tool.
- **Selftest coverage**: `rose selftest --plan` shows how every tool is tested (default / --full / --phone /
  phone-check / manual with a reason). CI (`.github/workflows/ci.yml`) runs pytest on every push and fails if
  a tool is missing from the plan.
- **Phone checks**: `rose phone-check` walks through calling, messaging, lost mode, listen live,
  hold-to-talk and reboot on the real phone; see [docs/PHONE_CHECKLIST.md](docs/PHONE_CHECKLIST.md).
