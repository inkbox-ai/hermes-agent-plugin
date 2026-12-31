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


def _email_adapter(monkeypatch, sent):
    async def inline(func, *args, **kwargs):
        return func(*args, **kwargs)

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
    return adapter


def _provider_error(status, code, reason, message):
    # The OpenAI client's exception text, as Hermes quotes it.
    return (f"Error code: {status} - {{'error': {{'message': '{message}', 'type': '{code}', "
            f"'code': '{code}', 'reason': '{reason}', 'request_id': 'req-synthetic'}}}}")


REFUSALS = {
    "included_credits_unavailable": "OpenAI rejected the request and retrying won't help. Pick another model with /model,"
    " or check the details in `~/.hermes/logs/agent.log`.\n\nProvider said: "
    + _provider_error(402, "payment_required", "included_credits_unavailable", "payment required: included_credits_unavailable"),
    "included_credits_exhausted": "❌ OpenAI rejected the request and retrying won't help: "
    + _provider_error(402, "payment_required", "included_credits_exhausted", "payment required: included_credits_exhausted"),
    "spending_limit_reached": "Billing or credits exhausted: "
    + _provider_error(402, "payment_required", "spending_limit_reached", "payment required: spending_limit_reached"),
    "model_capacity_reserved": "OpenAI rate-limited every one of 3 attempts \u2014 it looks temporarily unavailable. Wait a"
    " minute and send /retry, or switch models with /model. To avoid this in future, add a backup provider with"
    " `hermes fallback add`.\n\nProvider said: "
    + _provider_error(429, "capacity_reserved", "model_capacity_reserved", "model capacity reserved: model_capacity_reserved"),
    "customer_model_key_rejected": "OpenAI rejected your API key, so the model can't be reached. Update it in Settings,"
    " or run `hermes setup` in a terminal.\n\nProvider said: "
    + _provider_error(401, "model_key_invalid", "customer_model_key_rejected", "model key invalid: customer_model_key_rejected"),
    "customer_credits_exhausted": "\u274c OpenAI rejected the request and retrying won't help: "
    + _provider_error(402, "payment_required", "customer_credits_exhausted", "payment required: customer_credits_exhausted"),
}


@pytest.mark.parametrize("reason", sorted(REFUSALS))
def test_account_refusal_sends_the_sdk_reply(monkeypatch, reason):
    from inkbox.model_refusals import MODEL_REFUSAL_REPLIES

    sent = []
    adapter = _email_adapter(monkeypatch, sent)
    assert _is_host_model_failure(REFUSALS[reason])
    result = asyncio.run(adapter.send("email:thread-1", REFUSALS[reason]))
    assert result.success
    assert sent == [MODEL_REFUSAL_REPLIES[reason]]


@pytest.mark.parametrize("content", [
    "OpenAI rate-limited every one of 3 attempts \u2014 it looks temporarily unavailable. Wait a minute and send /retry,"
    " or switch models with /model. To avoid this in future, add a backup provider with `hermes fallback add`."
    "\n\nProvider said: Error code: 429 - {'error': {'message': 'Rate limit reached', 'type': 'rate_limit_error'}}",
    "OpenAI returned a server error on all 3 attempts \u2014 it looks temporarily unavailable. To avoid this in future,"
    " add a backup provider with `hermes fallback add`.\n\nProvider said: Error code: 503 - {'error': {'message':"
    " 'upstream unavailable', 'type': 'server_error'}}",
    "❌ OpenAI rejected the request and retrying won't help: "
    + _provider_error(402, "payment_required", "some_new_reason", "payment required: some_new_reason"),
])
def test_other_refusals_send_the_generic_reply_without_provider_text(monkeypatch, content):
    sent = []
    adapter = _email_adapter(monkeypatch, sent)
    assert asyncio.run(adapter.send("email:thread-1", content)).success
    assert sent == [MODEL_FAILURE_REPLY]


def test_malformed_status_and_final_are_one_safe_reply(monkeypatch):
    sent = []
    adapter = _email_adapter(monkeypatch, sent)
    for text in ("❌ Provider rejected the request and retrying won't help: HTTP 400: private",
                 "Provider rejected this request as malformed, so the model didn't answer. Start a clean session with /new"):
        assert asyncio.run(adapter.send("email:thread-1", text)).success
    assert sent == [MODEL_FAILURE_REPLY]


@pytest.mark.parametrize("text", [
    "Provider requires user and assistant turns to strictly alternate and rejected this conversation's shape.",
    "Provider refused this request because of a policy on your account",
    "Hermes couldn't verify Provider's security certificate, so the connection was refused.",
    "This conversation holds a result from a connected app that may only go to a model that does not train on your data",
    "A firewall/CDN in front of Provider blocked the request before it reached the model.",
])
def test_other_terminal_failures_are_filtered(text):
    assert _is_host_model_failure(text)
