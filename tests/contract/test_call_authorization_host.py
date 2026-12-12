"""Inbound call authorization through Hermes's real allowlist check."""

import pytest

pytest.importorskip("hermes_cli.plugins")

from gateway.config import Platform
from gateway.platform_registry import PlatformEntry, platform_registry
from gateway.run import GatewayRunner

from inkbox_plugin.adapter import InkboxAdapter


@pytest.mark.parametrize(("allowed", "user_id", "phone", "expected"), [
    ("+15555550101", "contact-1", "+15555550101", True),
    ("+15555550101", "+15555550101", "+15555550101", True),
    ("contact-1", "contact-1", "+15555550199", True),
    ("+15555550101", "contact-2", "+15555550199", False),
    ("+15555550101", "+15555550199", "+15555550199", False),
])
def test_caller_matches_the_host_allowlist(tmp_path, monkeypatch, allowed, user_id, phone, expected):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("GATEWAY_ALLOWED_USERS", "GATEWAY_ALLOW_ALL_USERS", "INKBOX_ALLOW_ALL_USERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", allowed)
    platform_registry.register(PlatformEntry(
        name="inkbox", label="Inkbox", adapter_factory=lambda config: None, check_fn=lambda: True,
        allowed_users_env="INKBOX_ALLOWED_USERS", allow_all_env="INKBOX_ALLOW_ALL_USERS",
    ))
    adapter = object.__new__(InkboxAdapter)
    adapter.platform = Platform("inkbox")
    adapter.gateway_runner = object.__new__(GatewayRunner)
    assert adapter._caller_authorized(user_id, phone) is expected
    monkeypatch.setenv("INKBOX_ALLOW_ALL_USERS", "true")
    assert adapter._caller_authorized(user_id, phone) is True
