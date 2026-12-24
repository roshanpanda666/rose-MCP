"""ROSE configuration.

* Settings you edit: ~/.config/rose/config.toml (override with ROSE_CONFIG). Created with defaults on
  first run; an older ~/rose/config.json is migrated into it automatically.
* Data ROSE writes: ~/rose/ (override with ROSE_HOME): logs, screenshots, webcam, bridge, auth.
* Runtime state ROSE writes: ~/rose/runtime.json (currently just the tunnel's public URL), so ROSE
  never rewrites the file you edit by hand.

Settings are re-read on every call, so edits apply without a restart (except port/public URL).
"""

from __future__ import annotations

import copy
import copy as _copy
import json
import os
import threading
import tomllib
from pathlib import Path
from typing import Any

ROSE_HOME = Path(os.environ.get("ROSE_HOME", Path.home() / "rose")).expanduser()
CONFIG_PATH = Path(os.environ.get("ROSE_CONFIG", Path.home() / ".config" / "rose" / "config.toml")).expanduser()
LEGACY_CONFIG_PATH = ROSE_HOME / "config.json"
RUNTIME_PATH = ROSE_HOME / "runtime.json"
SCREENSHOT_DIR = ROSE_HOME / "screenshots"
LOG_DIR = ROSE_HOME / "logs"
WORKSPACE_DIR = ROSE_HOME / "workspace"

DEFAULT_CONFIG = {
    "http_port": 8765,
    "tunnel_provider": "cloudflare",
    "ngrok_domain": "",
    "allowed_dirs": [str(WORKSPACE_DIR), "~/Documents", "~/Downloads", "~/Desktop"],
    "protected_paths": [],
    "max_read_bytes": 1_000_000,
    "input_enabled": True,
    "webcam_device": "",
    "webcam_live_quality": "medium",
    "phone_camera_live_quality": "medium",
    "phone_camera_auto_torch": True,
    "vision_brain": "rose",
    "vision_currency": "INR",
    "vision_model": "",
    "vision_quality": "medium",
    "vision_source": "browser",
    "vision_rotate": 0,
    "screen_live_quality": "medium",
    "bridge_path": "",
    "bridge_email_enabled": True,
    "bridge_email_to": [],
    "oauth_redirect_hosts": ["claude.ai", "claude.com", "localhost", "127.0.0.1"],
    "forge_enabled": True,
    "forge_model": "",
    "forge_timeout": 600,
    "forge_max_running": 2,
    "forge_max_per_hour": 20,
    "approval_mode": "passphrase",
    "approval_required_tools": ["webcam_capture"],
    "approval_grant_minutes": 60,
    "fingerprint_window_minutes": 2,
    "fingerprint_change_window_minutes": 3,
    "fingerprint_idle_minutes": 10,
    "fingerprint_approval_window_minutes": 30,
    "fingerprint_jarvis_routine_free": True,
    "fingerprint_sensitive_tools": [],
    "fingerprint_trusted_clients": ["Phone app"],
    "fingerprint_session_clients": ["Claude*"],
    "fingerprint_session_idle_minutes": 0,
    "fingerprint_trusted_when_locked": False,
    "fingerprint_trusted_reads_need_window": True,
    "fingerprint_trusted_changes_need_window": True,
    "fingerprint_fresh_tools": ["phone_call", "phone_message", "phone_voice_note", "phone_call_control", "webcam_capture",
                                "webcam_live_stream", "phone_photo", "phone_selfie", "phone_mic_record", "mic_live_start",
                                "phone_camera_live_stream", "vision_start"],
    "fingerprint_gate_local": False,
    "fingerprint_exempt_clients": [],
    "fingerprint_free_reads": True,
    "fingerprint_gated_reads": [],
    "notify_every_call": True,
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",
    "ntfy_token": "",
    "phone_remote_adb": True,
    "phone_fast": True,
    "push_enabled": True,
    "watch_enabled": True,
    "alert_disk_percent": 90,
    "alert_ram_percent": 92,
    "alert_battery_percent": 15,
    "keep_screenshots_days": 7,
    "keep_logs_days": 30,
    "max_output_chars": 8000,
    "close_window_instant": True,
    "close_window_confirm_apps": ["gnome-terminal-server", "kitty", "alacritty", "konsole", "xterm", "tilix",
                                  "terminator", "xfce4-terminal", "wezterm", "org.wezfurlong.wezterm", "ptyxis",
                                  "kgx", "foot", "urxvt", "st"],
    "screenshot_preview_side": 1024,
    "model_image_side": 1024,
    "model_frame_side": 768,
    "full_image_clients": ["Phone app"],
    "large_output_chars": 4000,
    "disabled_tools": [],
    "companion_url": "http://127.0.0.1:8790",
    "companion_env_file": "~/0x/projects/rose-phone-app/backend/.env",
    "live_view_min_side": 1920,
    "live_view_min_quality": 75,
    "commands": {},
    "projects_root": "~/0x",
    "face_hotkey": "ctrl+alt+r",
    "refresh_reuse_grace_seconds": 60,
    "activity_enabled": True,
    "activity_summary_time": "23:00",
    "activity_keep_days": 90,
    "git_author_email": "",
    "context_triggers": [{"when": "monitor_connected", "routine": "work", "ask": True}],
    "phone_app_url": "",
    "owner_name": "",
    "bridge_recipients": [],
    "whatsapp_autoreply_enabled": False,
    "whatsapp_autoreply_dry_run": True,
    "whatsapp_autoreply_max_per_hour": 10,
    "whatsapp_autoreply_poll_seconds": 15,
    "whatsapp_autoreply_rules": [],
    "whatsapp_inbox_enabled": True,
    "whatsapp_learn": True,
    "whatsapp_never": [],
    "whatsapp_important": [],
    "whatsapp_urgent_words": "",
    "whatsapp_digest_time": "07:30",
    "claude_push_enabled": True,
    "claude_memory_capture": True,
    "claude_memory_context": True,
    "claude_job_timeout": 1800,
    "phone_country_code": "91",
    "voice_note_voice": "af_heart",
    "voice_note_prerender": True,
    "clipboard_history": True,
    "downloads_autosort": False,
    "downloads_autosort_days": 7,
    "default_profile": "full",
    "proactive_enabled": True,
    "proactive_speak": True,
    "quiet_hours": "22:00-08:00",
    "meeting_alert_minutes": 10,
    "break_reminder_minutes": 120,
    "phone_battery_alert_percent": 15,
    "ci_runs_watch": True,
    "failure_report_day": "mon",
    "failure_report_time": "09:00",
    "radar_root": "~/0x/projects",
    "radar_stale_days": 30,
    "radar_ci": True,
    "radar_day": "mon",
    "radar_time": "09:30",
    "agenda_email_limit": 15,
    "client_profiles": {"Claude (*)": "voice"},
    "tool_profiles": {},
    "browser_port": 9223,
    "mind_enabled": True,
    "mind_vault": "",
    "mind_consolidate_time": "03:30",
    "mind_failure_recipes": True,
    "standup_push_time": "19:45",
    "browser_auto_grant_permissions": False,
    "agent_browser_enabled": False,
    "agent_browser_target": "brave",
    "agent_browser_binary": "",
    "host_os": "auto",
    "jarvis_hotkey": "super+j",
    "jarvis_stop_phrase": True,
    "jarvis_barge_in": True,
    "jarvis_barge_default": "resume",
    "here_context": True,
    "action_effects": True,
    "click_preview_ms": 0,
    "diff_results": True,
    "snap_enabled": False,
    "snap_action": "jarvis",
    "snap_count": 1,
    "fast_commands": "jarvis",
    "electron_accessibility": True,
    "ocr_engine": "auto",
    "omniparser_enabled": False,
}

_COMMENTS = {
    "claude_memory_capture": "Keep what you ask Claude Code and its replies in Rose's memory (conversations/<day>.md in the mind vault, secrets scrubbed), so Rose and every Claude session know what was already asked and decided",
    "claude_memory_context": "Hand Rose's matching memories (facts, people, recipes, earlier conversations) to Claude Code with every prompt, so it doesn't ask you again",
    "jarvis_hotkey": 'Global hotkey that toggles Jarvis mode (live local screen text), e.g. "super+j"; "" or "off" = no hotkey. It can only start or stop Jarvis',
    "jarvis_stop_phrase": 'While Jarvis mode is on, saying "Jarvis stop" stops it at once (offline Vosk; audio stays in memory). It can only stop',
    "jarvis_barge_in": "While Jarvis runs a chain of clicks/typing, starting to talk pauses it; what you say resumes or cancels it",
    "here_context": "While Jarvis mode runs, tool results (and Claude Code prompts) end with a [here] line: active window, focused field and caret, pointer and nearby text. Sensitive windows: hidden",
    "click_preview_ms": "Show a ring on targets found by OCR for this many ms before clicking (0 = click at once; it was always 350)",
    "action_effects": "Action tools (click, type, keys, window moves) end with an [after] line: active window, windows opened/closed, where the screen changed",
    "diff_results": "A repeated read (same tool + args, within 90 s) returns only what changed since that client's last call",
    "jarvis_barge_default": 'After talking over a chain, a short sound with no recognized word: "resume" (default) or "cancel". Only a real short stop command ("stop", "cancel", "wait", "hold on") cancels',
    "snap_enabled": "Listen on the laptop mic for a finger snap or clap (audio stays in memory, never recorded) and run snap_action",
    "snap_action": 'What a snap does: "jarvis" (toggle Jarvis mode), "window_minimize" or "window_maximize" (toggle the active window), "off". Never clicks or sends',
    "snap_count": "1 = a single snap fires; 2 = a double snap (fewer false triggers)",
    "fast_commands": 'Run simple voice commands (open app, focus window, click text, press keys, type, "Jarvis stop") locally without asking the model: "jarvis" (only while Jarvis mode is on), "always" or "off"',
    "host_os": 'Which OS ROSE runs on, so it picks the right system commands: "auto" (detect), "linux", "windows" or "macos"',
    "default_profile": 'Tool profile for clients not listed in client_profiles: "full" (every tool), "dev", "phone" or "desktop" (see rose/profiles.py; `rose profiles` shows counts)',
    "client_profiles": 'Tool profile per client label (labels from `rose auth list`), e.g. "Phone app" = "phone"',
    "browser_port": "DevTools port for ROSE's own browser (browser_*; 127.0.0.1 only). Not 9222: Brave/Chrome use that when you allow remote debugging",
    "mind_enabled": "Rose's linked memory layers (working, episodic, semantic, procedural): every action is captured and linked automatically",
    "mind_vault": 'Folder for that memory, as an Obsidian vault ("" = ~/rose/mind). Point it at a shared folder so other accounts can read it',
    "mind_consolidate_time": 'Nightly memory tidy-up (HH:MM, "" = off): merges near-duplicate recipes and fades knowledge that is never recalled',
    "mind_failure_recipes": "When a tool call fails and a different approach then works, save what failed and what worked as a recipe",
    "standup_push_time": 'Generate the standup every day at this time (HH:MM) and push it to the phone ("" = off)',
    "browser_auto_grant_permissions": ("ROSE's own browser (browser_start) grants every site's permission prompts (location, notifications, "
                                       "microphone, camera, clipboard...) without asking. Off by default: any page you or Rose open "
                                       "then gets your mic and camera. Applies the next time ROSE's browser starts"),
    "agent_browser_enabled": "Offer the agent_browser_* tools (Vercel agent-browser: accessibility-tree snapshots with @eN refs). Needs `npm install -g agent-browser`",
    "agent_browser_target": 'Browser agent-browser attaches to (127.0.0.1 only, never launched): "brave"/"chrome"/"chromium" = your running browser after turning on brave://inspect/#remote-debugging; "rose" = ROSE\'s own browser; or a port number',
    "agent_browser_binary": 'Path to the agent-browser CLI ("" = find it on PATH)',
    "tool_profiles": 'Extra or replaced tool profiles: name = [tool names or globs like "phone_*"]',
    "proactive_enabled": "Rose speaks up on her own: upcoming meetings, failed CI runs, low battery (laptop and phone), break reminders",
    "proactive_speak": "Say proactive alerts out loud on the laptop too (never during quiet_hours)",
    "quiet_hours": 'No spoken alerts in this window, e.g. "22:00-08:00" ("" = never quiet)',
    "meeting_alert_minutes": "Announce a meeting this many minutes before it starts (0 = off; calendar set up with `rose agenda setup`)",
    "break_reminder_minutes": "Remind you to take a break after this many minutes of continuous activity (0 = off)",
    "phone_battery_alert_percent": "Alert when the phone is not charging and its battery drops to this (0 = off)",
    "ci_runs_watch": "Alert on failed GitHub Actions runs on your recently pushed repos (not just PRs)",
    "failure_report_day": 'Weekly failure report day ("mon".."sun", "" = off): failed tool calls and Rose\'s "I can\'t" replies',
    "failure_report_time": "Time (HH:MM) for the weekly failure report",
    "radar_root": "Folder the project radar scans for git repos (one or two levels deep)",
    "radar_stale_days": "Project radar: a branch with no commit for this many days counts as stale",
    "radar_ci": "Project radar: check the latest GitHub Actions runs on each repo's default branch (needs gh)",
    "radar_day": 'Weekly project radar day ("mon".."sun", "" = off): failing builds, uncommitted work, unpushed commits, stale branches',
    "radar_time": "Time (HH:MM) for the weekly project radar",
    "agenda_email_limit": "How many of today's emails the Today view and today_overview show",
    "http_port": "Port for `rose serve` (always 127.0.0.1; the tunnel is the only way in from outside)",
    "tunnel_provider": 'Public tunnel: "ngrok" (permanent URL) or "cloudflare" (quick tunnel, URL changes)',
    "ngrok_domain": 'Your free ngrok static domain, e.g. "abc-def-123.ngrok-free.app"',
    "allowed_dirs": "Folders the file tools may read and write",
    "protected_paths": "Folders inside allowed_dirs the file tools may read but never write (ROSE's own checkout is always protected)",
    "projects_root": "Where the user's projects live (open_project finds them by name; files here open in VS Code)",
    "max_read_bytes": "read_file and content search skip files bigger than this",
    "input_enabled": "Set false to turn off mouse and keyboard control",
    "webcam_device": 'Default camera for webcam_capture, e.g. "/dev/video0" ("" = first camera)',
    "webcam_live_quality": 'Webcam live view quality: "low" (640x480), "medium" (960x544) or "high" (1280x720)',
    "vision_brain": 'Vision mode brain: "rose" (ROSE\'s own vision model answers) or "claude" (the Claude client looks and draws)',
    "vision_currency": "Vision mode market preset: currency for resale prices (INR, USD, EUR, GBP...)",
    "vision_model": "Vision mode: Groq vision model for brain rose (empty = qwen/qwen3.8-27b)",
    "vision_quality": 'Vision mode, relay source: camera quality "low", "medium" or "high"',
    "vision_source": 'Vision mode camera: "browser" (Chrome uses the phone camera: smooth, right way up) or "relay" (scrcpy camera via the laptop)',
    "vision_rotate": "Vision mode, relay source: turn frames 0/90/180/270 degrees",
    "phone_camera_live_quality": 'Phone camera live view: "low" (640 px, 10 fps), "medium" (960 px, 15 fps) or "high" (1280 px, 24 fps)',
    "phone_camera_auto_torch": "Phone back camera: switch the flashlight on while ROSE takes a photo or streams live when the picture is dark (off again when done)",
    "screen_live_quality": 'Phone live screen video: "low" (1280 px, 8 fps), "medium" (1600 px, 10 fps) or "high" (1920 px, 15 fps)',
    "bridge_path": 'Bridge markdown file ("" = ~/rose/bridge/BRIDGE.md)',
    "oauth_redirect_hosts": "OAuth clients may only redirect back to these hosts",
    "bridge_email_enabled": "Email a copy of every bridge post (sender set up with `rose email setup`)",
    "bridge_email_to": "Who gets bridge emails",
    "forge_enabled": "Allow forge_run (headless Claude Code on the work account)",
    "forge_model": 'Model for headless Forge ("" = account default; e.g. "sonnet" is cheaper)',
    "forge_timeout": "Seconds before a Forge job is killed",
    "forge_max_running": "Forge jobs allowed at the same time",
    "forge_max_per_hour": "Forge jobs allowed per hour",
    "approval_mode": ('"passphrase": remote risky actions need an approval link + your passphrase '
                      '(recommended). "chat": confirm=true in chat is enough. "fingerprint": every remote call '
                      'needs your phone\'s fingerprint (passkey; turn on with `rose fingerprint enable`). '
                      'Unknown values act like "passphrase"'),
    "fingerprint_window_minutes": "No longer read for approval windows (see fingerprint_approval_window_minutes)",
    "fingerprint_change_window_minutes": "No longer read for approval windows (see fingerprint_approval_window_minutes)",
    "fingerprint_idle_minutes": "Fingerprint mode: the approval window closes after this many minutes with no ROSE tool call from that client (1-60); every call resets it, but never extends the approval window's cap",
    "fingerprint_approval_window_minutes": "Fingerprint mode: one fingerprint lets that client run EVERY tool (sending, deleting, payments included) for at most this many minutes (1-120, hard cap); fingerprint_idle_minutes idle closes it sooner. The phone locking does not close it (a locked phone still refuses calls)",
    "fingerprint_jarvis_routine_free": "Fingerprint mode: while Jarvis mode is on, routine tools run with no fingerprint prompt. Sensitive actions, camera/mic/code-running and confirm=true calls still ask; a locked phone or lost-phone mode still blocks everything",
    "fingerprint_sensitive_tools": "Fingerprint mode: extra tool names that ask for a fingerprint when no approval window is open, even in Jarvis mode (adds to the built-in list in rose/sensitive.py: messages, email, calls, deletes, payments)",
    "fingerprint_session_clients": "Fingerprint mode: clients (globs, e.g. \"Claude*\" = every Claude connector / Claude Code over HTTP, whatever its OAuth id) where one fingerprint opens the approval window (fingerprint_approval_window_minutes), then the next call asks again. Lost-phone mode, lockdown and the rate limit still apply",
    "fingerprint_session_idle_minutes": "No longer read: every approval window uses fingerprint_idle_minutes",
    "fingerprint_trusted_clients": "Fingerprint mode: clients that skip the fingerprint for everyday tools (default the Rose apps, \"Phone app\"); fresh calls (calls, messages, camera, mic, code-running, confirm=true) still need one, and a locked phone or lost-phone mode still blocks them",
    "fingerprint_trusted_reads_need_window": "Fingerprint mode: the trusted Rose apps (widget, phone app) need a fingerprint before read-only tools too, then the read window covers them. Off = the apps read with no fingerprint while the phone is unlocked",
    "fingerprint_trusted_changes_need_window": "Fingerprint mode: the trusted Rose apps (widget, phone app) need a fingerprint before tools that change something, then the short change window covers them. Off = the apps change things with no fingerprint while the phone is unlocked",
    "fingerprint_trusted_when_locked": "Fingerprint mode: the trusted Rose apps keep working while your phone is locked (camera, phone and laptop tools with the screen off). Anyone holding the app token can then act without your phone in hand; lost-phone mode still blocks them",
    "fingerprint_fresh_tools": "Fingerprint mode: tools that always need a fresh fingerprint (calls, messages, camera, mic)",
    "fingerprint_gate_local": "Fingerprint mode: also gate local Claude Code (Forge)",
    "fingerprint_exempt_clients": "Fingerprint mode: client labels that keep the passphrase rules instead (labels from `rose auth list`)",
    "fingerprint_free_reads": "Fingerprint mode: read-only tools (list, read, status, search) run with no fingerprint while the phone is unlocked. Anything that sends, writes, deletes or stops something still asks, and so do screen/clipboard/camera captures, outside services (web search, FreeLLM, GitHub) and fingerprint_fresh_tools; a locked phone or lost-phone mode still blocks everything",
    "fingerprint_gated_reads": "Fingerprint mode: read-only tools that still need a fingerprint even with fingerprint_free_reads on",
    "notify_every_call": "Fingerprint mode: push every executed remote tool call to the phone (batched every 10 s)",
    "approval_required_tools": "Tools that always need an approval link when used remotely",
    "approval_grant_minutes": "After you approve once, that client can act without asking again for this many minutes (0 = ask every time)",
    "ntfy_server": "Push server for phone notifications (ntfy)",
    "ntfy_topic": "Secret ntfy topic your phone subscribes to (set by `rose push setup`)",
    "ntfy_token": "ntfy access token (self-hosted server or reserved topic) so only you can read pushes; lost-phone location is pushed only when set",
    "phone_remote_adb": "Phone reachable off home Wi-Fi via `adb tcpip 5555` over Tailscale (adbd's port 5555 is unencrypted and listens on every phone network until reboot)",
    "phone_fast": "Read and tap the phone through one kept-open helper process on it (rose/phone_fast.py) instead of a new adb session and uiautomator dump per action. Off = the old, slower way",
    "push_enabled": "Send alerts to your phone",
    "watch_enabled": "Run watchers and schedules (rose-watch.service)",
    "alert_disk_percent": "Alert when the disk is this full",
    "alert_ram_percent": "Alert when RAM stays this full",
    "alert_battery_percent": "Alert when unplugged and the battery drops to this",
    "keep_screenshots_days": "Delete screenshots and webcam photos older than this",
    "keep_logs_days": "Delete daily logs older than this",
    "screenshot_preview_side": "Longest side (px) of the screenshot image sent to the model: fewer px = fewer tokens (512-1568)",
    "model_image_side": "Photos (phone_photo, phone_selfie, webcam_capture...) sent to model clients are scaled down to this longest side in px (full resolution stays on disk; image tokens grow with area: 1024 px ~1k, 1568 px ~2.4k; 0 = never scale)",
    "model_frame_side": "Live-view frames (phone/webcam camera, screen_frame) sent to model clients: longest side in px (0 = never scale)",
    "full_image_clients": "Client labels that get images and live frames at full size and full JSON (the Rose apps draw them); everyone else is treated as a model client",
    "close_window_instant": "close_window runs at once (no confirm, no approval or fingerprint) when the window shows no sign of unsaved work; false = always confirm",
    "close_window_confirm_apps": "Window classes close_window always confirms first (terminals: closing one stops what runs inside)",
    "max_output_chars": "Cap on the text a tool returns to the model (longer output is cut with a note; 0 = no cap)",
    "large_output_chars": "Log tool outputs bigger than this to ~/rose/logs/output-*.jsonl (see `rose tokens`)",
    "disabled_tools": 'Tools ROSE should not offer at all, e.g. ["webcam_capture", "lock_screen"]',
    "companion_url": "Rose's brain for `rose face` (the rose-phone backend)",
    "face_hotkey": 'Global hotkey for `rose face`: show Rose, open her chat, push-to-talk ("" = off). GNOME keeps Super+<key> for itself: bind a GNOME shortcut to `rose face --talk` instead',
    "refresh_reuse_grace_seconds": "Seconds a just-rotated OAuth refresh token may be re-sent by the same client (retries) and get the same tokens back (0 = off)",
    "activity_enabled": "Log the active window (app/project) every 30 s for activity_today / standup; nothing is logged while idle or locked",
    "activity_summary_time": "Daily work-log push to your phone (24-hour HH:MM)",
    "activity_keep_days": "Delete work-log files older than this",
    "git_author_email": "Email whose commits standup counts (empty = git config user.email)",
    "context_triggers": 'Run or offer routines on context changes. when: "monitor_connected" | "monitor_disconnected" | "wifi:<SSID>" | "app_opened:<name>"; ask=true pushes a confirm link to the phone app; optional cooldown_minutes (default 30)',
    "phone_app_url": 'Phone app base URL for trigger confirm links, e.g. "https://<machine>.<tailnet>.ts.net" ("" = no link)',
    "bridge_recipients": "Extra names the dashboard can post to on the bridge, besides all, Forge and the signed-in clients' labels",
    "owner_name": 'Your first name, used in WhatsApp auto-reply and texting-style prompts ("" = your login name, capitalized)',
    "whatsapp_autoreply_enabled": "Auto-reply to WhatsApp messages on the phone by whatsapp_autoreply_rules (rose-watch reads phone notifications over ADB). Off by default; only this file can turn it on",
    "whatsapp_autoreply_dry_run": "true = push what would be sent instead of sending",
    "whatsapp_autoreply_max_per_hour": "Most auto-replies sent in any hour, across all chats",
    "whatsapp_autoreply_poll_seconds": "How often to check the phone's WhatsApp notifications (seconds, min 5)",
    "whatsapp_learn": "Rose learns how YOU text each contact (your own messages only, kept in ~/rose/talk.db) so her WhatsApp replies sound like you; their style is never copied",
    "whatsapp_inbox_enabled": "Keep a 3-day inbox of incoming WhatsApp messages (read from phone notifications every 8 s, even with auto-reply off) for 'any messages for me?' (whatsapp_inbox)",
    "whatsapp_never": "Contacts Rose never auto-replies to (names as in WhatsApp, or numbers); the phone app's sheet has its own list too",
    "whatsapp_important": "Contacts whose messages push to you at once (high priority), even with auto-reply off",
    "whatsapp_urgent_words": "Regex: messages matching it push at once (urgent). Empty = built-in (urgent, emergency, call me, asap, hospital...)",
    "whatsapp_digest_time": "Morning digest of overnight WhatsApp messages (push + Rose chat), HH:MM; empty = off",
    "whatsapp_autoreply_rules": 'First match wins. { from = "Mom, Dad" | "*" (any saved contact) | number, match = "regex" (optional), hours = "09:00-18:00" (optional, may wrap midnight), reply = "fixed text", cooldown_minutes = 60, include_unknown = false, name = "label" }. Never replies to groups',
    "claude_push_enabled": "Push to the phone when Claude Code finishes or needs you (Claude Code hooks)",
    "phone_country_code": "Country code added to phone numbers saved without one (phone_call / phone_message)",
    "voice_note_voice": "Kokoro voice that speaks phone_voice_note's WhatsApp voice notes (af_heart, af_bella, bf_emma...; sidecar: scripts/setup_kokoro.sh)",
    "voice_note_prerender": "Make a voice note's audio while its approval is pending (deleted if declined or expired), so it sends right after approval",
    "clipboard_history": "Keep the last 50 copied texts for clipboard_history (passwords/keys are skipped)",
    "downloads_autosort": "rose-watch tidies ~/Downloads into type folders once a day (sort_downloads)",
    "downloads_autosort_days": "Daily Downloads tidy only moves files older than this many days",
    "claude_job_timeout": "Max seconds for a background Claude Code job (hand_to_claude mode=background)",
    "companion_env_file": "File with that backend's APP_TOKEN (read by `rose face`)",
    "live_view_min_side": "Live screen view (screen_frame): frames are at least this many px on the long side (1920 = native, sharpest)",
    "live_view_min_quality": "Live screen view: minimum JPEG quality (30-90; higher = sharper text, bigger frames)",
    "commands": ('Command presets Rose can run by name (no shell, no arguments), e.g.\n'
                 '# notes-pull = ["git", "-C", "~/notes", "pull"]\n# disk = ["df", "-h", "/"]'),
    "electron_accessibility": ("open_app/open_project start Chromium/Electron apps (VS Code, Brave, Slack...) with "
                               "--force-renderer-accessibility + ACCESSIBILITY_ENABLED=1 so ui_* can see them"),
    "ocr_engine": ('"auto" = RapidOCR when installed with its models (`rose models fetch ocr`), else tesseract; '
                   '"rapidocr" (same, explicit) or "tesseract" (always the old engine)'),
    "omniparser_enabled": ("screen_marks falls back to OmniParser V2 (YOLOv8 icon detector + optional Florence-2 "
                           "captions) when the accessibility tree and OCR both find too little (games, canvases). "
                           "Needs `rose models fetch omniparser`. Loaded on first use; CPU unless a GPU is present"),
}


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return json.dumps(v)  # JSON string escaping is valid TOML basic-string escaping
    if isinstance(v, list):
        return "[\n" + "".join(f"  {_toml_value(x)},\n" for x in v) + "]"
    if isinstance(v, dict):  # inline table, e.g. one context trigger
        return "{ " + ", ".join(f"{json.dumps(str(k))} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"Can't write {type(v).__name__} to TOML")


def write_default_config(values: dict) -> None:
    lines = ["# ROSE settings. Auth secrets are NOT here: manage them with `rose auth`.", ""]
    tables = {k: d for k, d in DEFAULT_CONFIG.items() if isinstance(d, dict)}
    for key, default in DEFAULT_CONFIG.items():
        if key in tables:
            continue
        lines.append(f"# {_COMMENTS[key]}")
        lines.append(f"{key} = {_toml_value(values.get(key, default))}")
        lines.append("")
    for key in tables:  # TOML tables must come after all top-level keys
        lines.append(f"# {_COMMENTS[key]}")
        lines.append(f"[{key}]")
        for name, argv in (values.get(key) or {}).items():
            lines.append(f"{json.dumps(name)} = {_toml_value(argv)}")
        lines.append("")
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text("\n".join(lines))
    _private(CONFIG_PATH.parent, 0o700)
    _private(CONFIG_PATH, 0o600)


def _private(path: Path, mode: int) -> None:
    """chmod if we own it; ROSE's data (typed text, screenshots, memories, job commands) is for this user only."""
    try:
        if not hasattr(os, "getuid"):  # Windows: no POSIX modes; the profile folder is already per-user
            return
        if path.exists() and path.stat().st_uid == os.getuid() and path.stat().st_mode & 0o777 != mode:
            os.chmod(path, mode)
    except OSError:
        pass


def _ensure() -> None:
    for d in (ROSE_HOME, SCREENSHOT_DIR, LOG_DIR, WORKSPACE_DIR):
        d.mkdir(parents=True, exist_ok=True)
    # A 0700 parent keeps everything inside private whatever the files' own modes (umask 002 makes them 664).
    _private(ROSE_HOME, 0o700)
    _private(CONFIG_PATH.parent, 0o700)
    _private(CONFIG_PATH, 0o600)
    if CONFIG_PATH.exists():
        return
    values: dict = {}
    if LEGACY_CONFIG_PATH.exists():  # migrate v1/v2 config.json
        legacy = json.loads(LEGACY_CONFIG_PATH.read_text())
        values = {k: v for k, v in legacy.items() if k in DEFAULT_CONFIG}
        if legacy.get("public_url"):
            set_public_url(legacy["public_url"])
        LEGACY_CONFIG_PATH.rename(LEGACY_CONFIG_PATH.with_suffix(".json.migrated"))
    write_default_config(values)


_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "cfg": None}


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def load_config(copy: bool = True) -> dict:
    """Current settings (defaults + config.toml + the tunnel's public URL).

    Called on every tool call, so the parsed result is cached and re-read only when config.toml or
    runtime.json changes on disk. Returns a fresh copy: callers may modify it freely. copy=False returns the
    shared cached dict without the deep copy (~0.2 ms): only for callers that never modify it (the guard)."""
    _ensure()
    key = (_stamp(CONFIG_PATH), _stamp(RUNTIME_PATH))
    with _cache_lock:
        if _cache["key"] != key:
            with open(CONFIG_PATH, "rb") as f:
                data = tomllib.load(f)
            cfg = {**DEFAULT_CONFIG, **data}
            cfg["public_url"] = get_public_url()
            _cache.update(key=key, cfg=cfg)
        return _copy.deepcopy(_cache["cfg"]) if copy else _cache["cfg"]


def update_settings(changes: dict) -> None:
    """Change some settings (used by the dashboard). Rewrites config.toml with all current values."""
    unknown = set(changes) - set(DEFAULT_CONFIG)
    if unknown:
        raise KeyError(f"Unknown settings: {unknown}")
    cfg = load_config()
    cfg.pop("public_url", None)
    cfg.update(changes)
    write_default_config(cfg)


def owner_name() -> str:
    """The owner's first name for prompts: config owner_name, else the login name capitalized."""
    name = str(load_config().get("owner_name") or "").strip()
    if not name:
        import getpass
        try:
            name = getpass.getuser().strip().capitalize()
        except Exception:
            name = ""
    return name or "the owner"


def named(text: str) -> str:
    """Fill the owner's name into a prompt: OWNER_NAME_UPPER and OWNER_NAME tokens."""
    if "OWNER_NAME" not in text:
        return text
    n = owner_name()
    return text.replace("OWNER_NAME_UPPER", n.upper()).replace("OWNER_NAME", n)


def get_public_url() -> str:
    try:
        return json.loads(RUNTIME_PATH.read_text()).get("public_url", "")
    except (OSError, ValueError):
        return ""


def set_public_url(url: str) -> None:
    ROSE_HOME.mkdir(parents=True, exist_ok=True)
    try:
        state = json.loads(RUNTIME_PATH.read_text())
    except (OSError, ValueError):
        state = {}
    state["public_url"] = url
    tmp = RUNTIME_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(RUNTIME_PATH)


def allowed_dirs() -> list[Path]:
    """Allowlisted roots, resolved. Re-read on every call so edits apply without a restart."""
    return [Path(p).expanduser().resolve() for p in load_config()["allowed_dirs"]]
