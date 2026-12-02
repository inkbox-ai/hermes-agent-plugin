"""A host-reported model provider refusal reaches a correspondent as one short apology."""
import asyncio
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pkg = types.ModuleType("inkbox_plugin")
pkg.__path__ = [str(ROOT)]
sys.modules.setdefault("inkbox_plugin", pkg)

from inkbox_plugin import adapter as adapter_mod
from inkbox_plugin.adapter import MODEL_FAILURE_REPLY, InkboxAdapter, _is_host_model_failure


@pytest.mark.parametrize("content", [
    "❌ OpenAI API rejected the request and retrying won't help: HTTP 402: payment required",
    "Billing or credits exhausted: HTTP 402: payment required\n\nCheck the account balance.",
    "Provider reported usage/credit exhaustion (unverified): HTTP 402",
    "Anthropic rejected your API key, so the model can't be reached.",
    "API call failed after 3 retries: HTTP 429 insufficient_quota",
    "The request failed: Error code: 401 invalid_api_key\nTry again or use /reset to start a fresh session.",
])
def test_host_model_failure_notices_are_recognized(content):
    assert _is_host_model_failure(content)


@pytest.mark.parametrize("content", [
    "Here is the invoice. It shows the 402 payment required error you asked about.",
    "The request failed: the venue is booked that day.",
    "API call failed after 3 retries: connection reset",
    "I checked billing or credits exhausted alerts and found none.",
])
def test_ordinary_replies_are_untouched(content):
    assert not _is_host_model_failure(content)


def test_refusal_sends_one_generic_reply(monkeypatch):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    sent = []
    identity = types.SimpleNamespace(reply_all_email=lambda message_id, **kwargs: (
        sent.append(kwargs["body_text"]) or types.SimpleNamespace(id="msg-out")))
    monkeypatch.setattr(adapter_mod.asyncio, "to_thread", inline)
    adapter = object.__new__(InkboxAdapter)
    adapter.platform = types.SimpleNamespace(value="inkbox")
    adapter._identity_handle = "agent"
    adapter._inkbox = types.SimpleNamespace(get_identity=lambda _handle: identity)
    adapter._active_call_ws = {}
    adapter._voice_recently_closed = {}
    adapter._last_inbound_modality = {"email:thread-1": "email"}
    adapter._last_inbound_imessage = {}
    adapter._last_inbound_email = {"email:thread-1": {
        "subject": "Question", "rfc_message_id": "<in@example.com>",
        "stored_message_id": "stored-1", "from_address": "person@example.com",
    }}

    async def run():
        first = await adapter.send(
            "email:thread-1", "❌ OpenAI API rejected the request and retrying won't help: HTTP 402: payment required")
        second = await adapter.send("email:thread-1", "Billing or credits exhausted: HTTP 402: payment required")
        return first, second

    first, second = asyncio.run(run())
    assert first.success and second.success
    assert second.message_id == "suppressed-model-failure-notice"
    assert sent == [MODEL_FAILURE_REPLY]
