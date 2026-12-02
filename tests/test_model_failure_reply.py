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
    "❌ OpenAI rejected the request and retrying won't help: HTTP 402: payment required",
    "OpenAI rejected the request and retrying won't help. Pick another model with /model, or check the details.",
    "Billing or credits exhausted: HTTP 402: payment required\n\nCheck the account balance.",
    "❌ Billing or credits exhausted \u2014 HTTP 402: payment required",
    "Provider reported usage/credit exhaustion (unverified): HTTP 402",
    "Anthropic rejected your API key, so the model can't be reached. Update it in Settings.",
    "Nous Portal rejected your sign-in, so the model can't be reached. Sign in again: `hermes auth add nous`.",
    "Model 'gpt-6-luna' isn't available on OpenAI. Pick a different model with /model (or `hermes model`).",
    "OpenAI rate-limited every one of 3 attempts \u2014 it looks temporarily unavailable. Wait a minute and send /retry,"
    " or switch models with /model. To avoid this in future, add a backup provider with `hermes fallback add`."
    "\n\nProvider said: HTTP 429",
    "OpenAI returned a server error on all 3 attempts \u2014 it looks temporarily unavailable. To avoid this in future,"
    " add a backup provider with `hermes fallback add`.",
    "OpenAI is rate-limiting requests right now \u2014 its usage limit resets in 3h. To avoid this in future,"
    " add a backup provider with `hermes fallback add`.",
    "❌ Rate limited after 3 retries \u2014 HTTP 429",
    "❌ API failed after 3 retries \u2014 HTTP 503",
])
def test_host_model_failure_notices_are_recognized(content):
    assert _is_host_model_failure(content)


@pytest.mark.parametrize("content", [
    "Here is the invoice. It shows the 402 payment required error you asked about.",
    "The request failed: the venue is booked that day.",
    "The request failed: GitHub returned 403 for that repository.",
    "The request failed: your billing address is missing.",
    "API call failed after 3 retries: HTTP 429 insufficient_quota",
    "Stripe rejected your API key, so I couldn't charge the card.",
    "Your bank rejected the request and retrying won't help.",
    "I checked billing or credits exhausted alerts and found none.",
    "The vendor returned a server error on all 3 attempts, so I'll try again tomorrow.",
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
