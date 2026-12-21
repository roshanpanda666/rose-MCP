"""Sensitive actions: the one place that lists what asks for a fingerprint when no approval window is open.

In fingerprint mode (2026-12-21), one fingerprint opens a 30-minute approval window (10 idle minutes close it
early) that covers EVERY tool, these included. With no window open, each action here asks for a fingerprint
(and that approval opens the window); Jarvis mode, the read tier and trusted-app rules never cover them.

To add an action, put its tool name in SENSITIVE_TOOLS (whole tool) or add an ArgRule (only when an
argument matches, e.g. opening a payment app). Users can also add tool names without a code change with
`fingerprint_sensitive_tools = ["tool_a", "tool_b"]` in config.toml; that list adds to the defaults here
and can never remove one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rose.config import load_config

SEND = "sends a message or email"
DELETE = "deletes files or data"
MONEY = "involves money or a payment"
RISK = "high-risk action"

# Whole tools: every call is sensitive.
SENSITIVE_TOOLS: dict[str, str] = {
    # sending email / messages / calls on the user's behalf
    "phone_message": SEND,
    "phone_call": SEND,
    "forge_send": SEND,
    # deleting files or data
    "trash_file": DELETE,
    "memory_forget": DELETE,
    "schedule_remove": DELETE,
}


@dataclass(frozen=True)
class ArgRule:
    """A call to one of `tools` is sensitive when one of its `args` matches `pattern` (case-insensitive)."""
    tools: frozenset[str]
    args: tuple[str, ...]
    pattern: str
    category: str


_PAY_APPS = (r"\b(g ?pay|google pay|phone ?pe|paytm|bhim|upi|amazon pay|cred|paypal|venmo|cash ?app|revolut|"
             r"wise|zelle|bank\w*|net ?banking|wallet|stripe|razorpay|binance|coinbase|crypto|zerodha|groww)\b")
_PAY_URLS = (r"^upi:|paypal\.|pay\.google\.|razorpay|paytm|phonepe|stripe\.com|checkout|billing|netbanking|"
             r"onlinebanking|\bbank|/pay(ment)?s?\b")
# Button / link labels a click tool might press. Clicking "Send" sends; clicking "Delete" deletes.
_SEND_BUTTONS = r"^\W*(send|send now|send message|send email|reply all and send|post|publish|share now)\W*$"
_DELETE_BUTTONS = (r"\b(delete|delete forever|delete permanently|permanently delete|empty (the )?(trash|bin)|"
                   r"erase|wipe|remove account|factory reset)\b")
_PAY_BUTTONS = (r"\b(pay|pay now|payment|buy|buy now|place (your )?order|checkout|check out|purchase|"
                r"send money|transfer|subscribe|confirm (order|payment)|upi pin)\b")

ARG_RULES: tuple[ArgRule, ...] = (
    ArgRule(frozenset({"phone_open_app", "open_app"}), ("app",), _PAY_APPS, MONEY),
    ArgRule(frozenset({"open_url", "browser_open", "agent_browser_open", "phone_open_url"}), ("url",),
            _PAY_URLS, MONEY),
    *(ArgRule(frozenset(tools), (arg,), pattern, category)
      for tools, arg in (({"phone_click_text", "click_on_screen"}, "target"), ({"browser_click"}, "text"),
                         ({"ui_click"}, "element"))
      for pattern, category in ((_SEND_BUTTONS, SEND), (_DELETE_BUTTONS, DELETE), (_PAY_BUTTONS, MONEY))),
    ArgRule(frozenset({"whatsapp_memory"}), ("action",), r"^forget$", DELETE),
    # one-call macros: the ones that send, call, share or delete are as sensitive as the tools they wrap
    ArgRule(frozenset({"phone_macro"}), ("macro",),
            r"^(message|text|call|video_call|whatsapp_call|reply_last|send_location|share_photo|youtube_share|web_share)$",
            SEND),
    ArgRule(frozenset({"phone_macro"}), ("macro",), r"^(delete_contact|block_number|notifications_clear)$", DELETE),
    ArgRule(frozenset({"laptop_macro"}), ("macro",), r"^(whatsapp_send|hand_to_claude|claude_ask|claude_followup)$", SEND),
    ArgRule(frozenset({"laptop_macro"}), ("macro",), r"^(downloads_sort|trash|empty_trash)$", DELETE),
    ArgRule(frozenset({"laptop_macro"}), ("macro",), r"^(kill|kill_port|suspend|restart|shutdown|logout|rose_restart|run_tests|run_task)$", RISK),
)


def _extra_tools() -> set[str]:
    v = load_config(copy=False).get("fingerprint_sensitive_tools") or []
    return {t for t in v if isinstance(t, str) and t} if isinstance(v, list) else set()


def reason(name: str, args: dict | None = None) -> str | None:
    """Why this call is sensitive ("sends a message or email", ...), or None for a routine call."""
    if name in SENSITIVE_TOOLS:
        return SENSITIVE_TOOLS[name]
    if name in _extra_tools():
        return RISK
    args = args or {}
    for rule in ARG_RULES:
        if name in rule.tools:
            for a in rule.args:
                v = args.get(a)
                if isinstance(v, str) and re.search(rule.pattern, v, re.I):
                    return rule.category
    return None


def is_sensitive(name: str, args: dict | None = None) -> bool:
    return reason(name, args) is not None


def names() -> list[str]:
    """Whole-tool sensitive names (defaults + config), for status displays."""
    return sorted(set(SENSITIVE_TOOLS) | _extra_tools())
