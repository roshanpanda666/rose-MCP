"""Token-lean tool output: what ROSE sends back to the model.

Every tool result passes through `shape()` (outermost wrapper, after the guard), which:

* serializes dicts/lists as compact JSON (no indentation, no spaces after separators) instead of the
  SDK's indent=2 pretty-print;
* drops empty fields (None, "", [], {}) from dicts, recursively;
* trims trailing whitespace and runs of blank lines in text, except for tools whose text is payload
  that must stay exact (file contents, clipboard, command output);
* caps the text at `max_output_chars` (config; 0 = no cap) with a note saying how much was cut;
* keeps images/audio untouched (they don't count towards the cap);
* records outputs bigger than `large_output_chars` in ~/rose/logs/output-YYYY-MM-DD.jsonl, so
  `rose tokens` can show which tools are token-heavy.

Security labels added by the guard (`_untrusted_content_notice`, `_injection_warning`) are kept as-is.
"""

from __future__ import annotations

import contextvars
import functools
import json
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from rose.config import LOG_DIR, load_config

# Tools whose text output is payload: whitespace is meaningful, so it isn't normalized (only capped).
VERBATIM = {"read_file", "clipboard_read", "run_command", "bridge_read"}
# Structured data for app views (the phone's mind map), not for reading: cut JSON is useless there, so no cap.
# The tool keeps its own size bound (memory_graph: at most 600 nodes, default 60).
UNCAPPED = {"memory_graph"}
_BLANKS = re.compile(r"\n{3,}")
_TRAIL = re.compile(r"[ \t]+\n")


def prune(value: Any) -> Any:
    """Drop None / empty-string / empty-container fields from dicts, recursively (lists keep their items)."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            v = prune(v)
            if v is None or v == "" or v == [] or v == {}:
                continue
            out[k] = v
        return out
    if isinstance(value, list):
        return [prune(v) for v in value]
    return value


def to_text(value: Any) -> str:
    """Compact JSON for structured values; strings pass through."""
    if isinstance(value, str):
        return value
    return json.dumps(prune(value), ensure_ascii=False, separators=(",", ":"), default=str)


def tidy(text: str) -> str:
    """Strip trailing spaces on lines, collapse 3+ newlines to 2, strip the ends."""
    return _BLANKS.sub("\n\n", _TRAIL.sub("\n", text)).strip()


def cap(text: str, limit: int) -> tuple[str, bool]:
    """Cut `text` to `limit` chars (0 = unlimited), saying how much was left out."""
    if limit <= 0 or len(text) <= limit:
        return text, False
    return text[:limit] + f"\n…[cut: {len(text) - limit} more chars; ask for less or narrow the request]", True


def _is_media(x: Any) -> bool:
    return type(x).__name__ in ("Image", "Audio")


def _log_size(name: str, chars: int, truncated: bool, sent: int | None = None) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "tool": name, "chars": chars,
           "tokens_est": (chars if sent is None else sent) // 4, "truncated": truncated}
    if sent is not None and sent != chars:
        rec["sent_chars"] = sent  # after the max_output_chars cap: what the model actually got
    with (LOG_DIR / f"output-{datetime.now():%Y-%m-%d}.jsonl").open("a") as f:
        f.write(json.dumps(rec) + "\n")


def _untrusted_text(result: Any) -> Any:
    """The guard's {_untrusted_content_notice, content: "<text>"} as plain text with a one-line header: JSON
    would escape every newline and quote of the content (file reads, OCR, pages cost ~10-20% more tokens)."""
    if (isinstance(result, dict) and isinstance(result.get("content"), str)
            and "_untrusted_content_notice" in result and set(result) <= {"_untrusted_content_notice", "content",
                                                                         "_injection_warning"}):
        head = f"[{result['_untrusted_content_notice']}]"
        if result.get("_injection_warning"):
            head += f"\n[_injection_warning: {result['_injection_warning']}]"
        return f"{head}\n{result['content']}"
    return result


# ---------------- diff-only repeats ----------------
# Polled reads (the same tool with the same arguments again) return only what changed since that client's last
# identical call: "unchanged" when nothing did, or +/- lines when a big result changed a little. Asking again
# right after an "unchanged" reply returns the full result (the client may not have the earlier one any more).
DIFF_TOOLS = {"jarvis_look", "ui_read", "ui_list", "screen_ocr", "take_screenshot", "list_windows", "where_am_i",
              "screen_elements", "browser_read", "agent_browser_snapshot", "agent_browser_read", "phone_ui_list",
              "phone_notifications", "whatsapp_inbox", "git_status", "list_dir", "screen_marks"}
DIFF_TTL_S = 90.0  # older than this: send the full result again
FULL_AGAIN_S = 20.0  # an identical call this soon after an "unchanged" reply gets the full text
DIFF_MIN_CHARS = 800  # smaller results are sent whole when they changed
_last: dict[tuple, list] = {}


def _client() -> str:
    try:
        from rose import guard
        return guard.effective_caller()
    except Exception:
        return "?"


def diff_only(name: str, args: dict, text: str, now: float | None = None, client: str | None = None) -> str:
    import difflib
    import time as _t

    if name not in DIFF_TOOLS or not load_config().get("diff_results", True):
        return text
    now = _t.monotonic() if now is None else now
    key = (client if client is not None else _client(), name,
           json.dumps(args, sort_keys=True, default=str, separators=(",", ":")))
    prev = _last.get(key)
    if len(_last) > 200:
        for k in [k for k, v in _last.items() if now - v[0] > DIFF_TTL_S]:
            _last.pop(k, None)
    if prev is None or now - prev[0] > DIFF_TTL_S:
        _last[key] = [now, text, None]
        return text
    age = round(now - prev[0])
    if prev[1] == text:
        if prev[2] is not None and now - prev[2] <= FULL_AGAIN_S:
            _last[key] = [now, text, None]
            return text  # asked again right away: they want the full result
        _last[key] = [now, text, now]
        return (f"[unchanged since your last {name} call {age}s ago (same args). Need the full result again? "
                "Repeat this call now.]")
    _last[key] = [now, text, None]
    if len(text) < DIFF_MIN_CHARS:
        return text
    a, b = prev[1].splitlines(), text.splitlines()
    delta = [ln for ln in difflib.unified_diff(a, b, lineterm="", n=0)
             if not ln.startswith(("---", "+++", "@@"))]
    body = "\n".join(delta)
    if not delta or len(body) > len(text) // 2:
        return text
    return f"[changed since your last {name} call {age}s ago; only the differences (+ new, - gone)]\n{body}"


def shape_result(name: str, result: Any, limit: int, log_over: int) -> Any:
    """Turn one tool result into compact text (or [text, media...] when media is present)."""
    result = _untrusted_text(result)
    verbatim = name in VERBATIM
    if name in UNCAPPED:
        limit = 0
    if isinstance(result, list) and any(_is_media(x) for x in result):
        parts, budget, raw_chars, truncated = [], limit, 0, False
        for x in result:
            if _is_media(x):
                parts.append(x)
                continue
            t = to_text(x)
            t = t if verbatim else tidy(t)
            raw_chars += len(t)
            t, cut = cap(t, budget) if limit > 0 else (t, False)
            truncated |= cut
            budget = max(200, budget - len(t)) if limit > 0 else 0
            parts.append(t)
        if log_over and raw_chars > log_over:
            _log_size(name, raw_chars, truncated, sum(len(p) for p in parts if isinstance(p, str)))
        return parts
    text = to_text(result)
    if not verbatim:
        text = tidy(text)
    raw = len(text)
    text, truncated = cap(text, limit)
    if log_over and raw > log_over:
        _log_size(name, raw, truncated, len(text))
    return text


# Jarvis context: while Jarvis mode runs, the outermost tool result of each call ends with a short [here] line
# (active window, focused element, caret text, pointer and the text near it), so "this"/"that" needs no extra
# call. Nested calls (run_steps steps, rose_tool's target) don't add their own: run_steps adds one at the end.
NO_HERE = {"where_am_i", "jarvis_stop", "jarvis_status", "jarvis_start"}
_depth = contextvars.ContextVar("rose_shape_depth", default=0)


def depth() -> int:
    """How many shaped tool calls are running around this point (1 = inside a top-level tool call)."""
    return _depth.get()


def nested():
    """Context manager: tool calls inside it are nested (no [here] line of their own)."""
    return _Nested()


class _Nested:
    def __enter__(self):
        self._tok = _depth.set(_depth.get() + 1)

    def __exit__(self, *exc):
        _depth.reset(self._tok)


def here_suffix(name: str) -> str:
    """The [here] line for a top-level result, or '' (Jarvis off, nested call, config here_context = false)."""
    if name in NO_HERE or _depth.get() > 0 or not load_config().get("here_context", True):
        return ""
    try:
        from rose import jarvis
        if not jarvis.session_active():
            return ""
        return jarvis.here_line()
    except Exception:
        return ""


HERE_SAME_S = 120.0  # the same [here] line again this soon: a short marker instead (it can be ~100 tokens)
_last_here: dict[str, tuple[float, str]] = {}


def here_dedupe(line: str, now: float | None = None, client: str | None = None) -> str:
    """'[here: unchanged]' when this client got the identical [here] line within HERE_SAME_S."""
    import time as _t

    if not line:
        return line
    now = _t.monotonic() if now is None else now
    who = client if client is not None else _client()
    prev = _last_here.get(who)
    if prev and prev[1] == line and now - prev[0] <= HERE_SAME_S:
        return "[here: unchanged]"
    _last_here[who] = (now, line)
    return line


def add_here(result: Any, line: str) -> Any:
    if not line:
        return result
    if isinstance(result, list):
        return [*result, line]
    return f"{result}\n{line}" if result else line


# ---------------- images for model clients ----------------
# Image tokens grow with pixel area (~w*h/750), not with JPEG quality, so model clients get photos and live frames
# scaled down (config model_image_side / model_frame_side); the full-resolution file stays on disk. The Rose apps
# (config full_image_clients) draw these images on a screen, so they keep the full size. Tools whose images map
# back to screen/phone coordinates (take_screenshot, phone_screenshot, screen_frame, screen_marks) size their own
# previews and are not touched here.
PHOTO_TOOLS = {"phone_photo", "phone_selfie", "webcam_capture", "phone_lost_mode", "motion_events",
               "phone_get_files"}
FRAME_TOOLS = {"phone_camera_live_stream", "phone_camera_live_frame", "webcam_live_frame", "vision_look"}


def full_images(client: str | None = None) -> bool:
    """True for clients that draw images themselves (the Rose apps): full-size images and full JSON."""
    from fnmatch import fnmatchcase

    who = client if client is not None else _client()
    pats = load_config(copy=False).get("full_image_clients") or []
    return any(fnmatchcase(who, str(p)) for p in pats)


def image_tokens(width: int, height: int) -> int:
    """Rough Claude image cost: ~w*h/750 tokens after its own downscale to 1568 px on the long side."""
    k = min(1.0, 1568 / max(width, height, 1))
    return round(width * k * height * k / 750)


def shrink_image(img: Any, side: int, quality: int = 80) -> tuple[Any, tuple[int, int], tuple[int, int]]:
    """(image, original size, sent size): a JPEG copy scaled to `side` px on the long side when bigger."""
    from io import BytesIO

    from PIL import Image as PILImage

    try:
        pic = PILImage.open(BytesIO(img.data))
        pic.load()
    except Exception:
        return img, (0, 0), (0, 0)
    size = pic.size
    if side <= 0 or max(size) <= side:
        return img, size, size
    pic = pic.convert("RGB")
    pic.thumbnail((side, side), PILImage.Resampling.LANCZOS)
    buf = BytesIO()
    pic.save(buf, format="JPEG", quality=quality, optimize=True)
    return type(img)(data=buf.getvalue(), format="jpeg"), size, pic.size


def lean_media(name: str, parts: Any, client: str | None = None) -> Any:
    """Scale the images in a [text, Image, ...] result for model clients and log their token cost."""
    if not isinstance(parts, list) or not any(_is_media(x) for x in parts):
        return parts
    cfg = load_config(copy=False)
    side = 0
    if not full_images(client):
        if name in PHOTO_TOOLS:
            side = int(cfg.get("model_image_side", 1024) or 0)
        elif name in FRAME_TOOLS:
            side = int(cfg.get("model_frame_side", 768) or 0)
    out, tokens, notes = [], 0, []
    for x in parts:
        if type(x).__name__ == "Image":
            x, before, after = shrink_image(x, side)
            tokens += image_tokens(*after) if after[0] else 0
            if before != after:
                notes.append(f"[image sent at {after[0]}x{after[1]} (full {before[0]}x{before[1]} on disk)]")
        out.append(x)
    if tokens and depth() == 0 and int(cfg.get("large_output_chars", 4000) or 0):
        _log_image(name, tokens)
    if notes and name in PHOTO_TOOLS:  # live frames come many times a second: no note on each
        out.append(" ".join(notes))
    return out


def _log_image(name: str, tokens: int) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "tool": name, "chars": 0,
               "tokens_est": tokens, "truncated": False, "image": True}
        with (LOG_DIR / f"output-{datetime.now():%Y-%m-%d}.jsonl").open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def shaped(name: str, fn: Callable) -> Callable:
    """Wrap a tool so its result goes through `shape_result` with the current config limits."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with nested():
            result = fn(*args, **kwargs)
        cfg = load_config()
        out = shape_result(name, result, int(cfg.get("max_output_chars", 8000) or 0),
                           int(cfg.get("large_output_chars", 4000) or 0))
        out = lean_media(name, out)
        if isinstance(out, str) and _depth.get() == 0:  # only results the model reads directly
            out = diff_only(name, kwargs, out)
        return add_here(out, here_dedupe(here_suffix(name)))

    if hasattr(fn, "__signature__"):
        wrapper.__signature__ = fn.__signature__
    return wrapper


def report(days: int = 7) -> list[dict]:
    """Per-tool output sizes from the large-output log: calls over the threshold, avg/max tokens, cuts."""
    stats: dict[str, dict] = defaultdict(lambda: {"calls": 0, "total": 0, "max": 0, "truncated": 0})
    today = datetime.now().date()
    for i in range(days):
        path = LOG_DIR / f"output-{today - timedelta(days=i):%Y-%m-%d}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            s = stats[e["tool"]]
            s["calls"] += 1
            s["total"] += e["tokens_est"]
            s["max"] = max(s["max"], e["tokens_est"])
            s["truncated"] += bool(e.get("truncated"))
    rows = [{"tool": t, "large_calls": s["calls"], "avg_tokens": s["total"] // s["calls"],
             "max_tokens": s["max"], "truncated": s["truncated"], "total_tokens": s["total"]}
            for t, s in stats.items()]
    return sorted(rows, key=lambda r: -r["total_tokens"])
