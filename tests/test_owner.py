"""Owner name in prompts and bridge recipients: nothing personal hardcoded."""
from __future__ import annotations

import getpass

from rose import auth, config
from rose.tools import bridge
from tests.conftest import REAL_OWNER_NAME


def test_owner_name_from_config_else_login(monkeypatch):
    monkeypatch.setattr(config, "load_config", lambda: {"owner_name": "  Ada "})
    assert REAL_OWNER_NAME() == "Ada"
    monkeypatch.setattr(config, "load_config", lambda: {"owner_name": ""})
    monkeypatch.setattr(getpass, "getuser", lambda: "grace")
    assert REAL_OWNER_NAME() == "Grace"


def test_named_fills_tokens():
    assert config.named("SOUND LIKE OWNER_NAME_UPPER: OWNER_NAME's style") == "SOUND LIKE SAM: Sam's style"
    assert config.named("no token") == "no token"


def test_recipients_from_labels_and_config(monkeypatch):
    monkeypatch.setattr(auth, "load_state", lambda: {"labels": {"a": "Claude (personal)", "b": "Forge", "c": "Sam"}})
    monkeypatch.setattr(config, "load_config", lambda: {"bridge_recipients": ["Claude (work)", "all"]})
    assert bridge.recipients() == ["all", "Forge", "Claude (personal)", "Claude (work)"]
