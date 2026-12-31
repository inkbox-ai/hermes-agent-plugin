"""Scheduled WhatsApp replies pass through the adapter and the real SDK with mocked HTTP."""
import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import httpx
import pytest

from inkbox_plugin import scheduled_whatsapp
from inkbox_plugin.adapter import send_inkbox_direct
from tests.test_whatsapp import conversation_wire, factory, real_identity, uid  # noqa: F401
from tests.test_whatsapp_groups import group

CHAT = "whatsapp:" + uid(30)


@pytest.fixture
def router(monkeypatch):
    def metadata(t):
        return t.thread_id, {"job_id": t.job["id"], "thread_id": t.thread_id}, {}
    scheduler = NS(_live_route_metadata=metadata)
    monkeypatch.setitem(sys.modules, "cron", NS(scheduler_delivery=scheduler))
    scheduled_whatsapp.install()
    scheduled_whatsapp.install()

    def resolve(execution="a" * 32, **changes):
        t = NS(platform_name="inkbox", chat_id=CHAT, thread_id=CHAT, origin_target=True,
               job={"id": "job", "execution_id": execution, "deliver": "origin"},
               origin={"platform": "inkbox", "chat_id": CHAT, "thread_id": CHAT})
        vars(t).update(changes)
        return scheduler._live_route_metadata(t)[1]
    return resolve


@pytest.fixture
def gateway(factory):  # noqa: F811
    clients = []

    def start():
        adapter = factory("imessage").adapter
        client = real_identity(adapter)
        clients.append(client)
        adapter._identity_id = uid(100)
        adapter._reply_identity.get_whatsapp_conversation = Mock(return_value=NS(**group()))
        adapter._message_handler.__self__._is_user_authorized = lambda source: True
        adapter._lookup_contact_email = Mock(side_effect=AssertionError("email fallback"))
        return adapter, client.whatsapp._http.post

    yield start
    for client in clients:
        client.close()


def test_group_survives_restart_and_deduplicates_by_execution(gateway, router):
    adapter, post = gateway()
    adapter._last_inbound_modality[CHAT] = "whatsapp"
    post.side_effect = httpx.ReadTimeout("sensitive")
    failed = asyncio.run(adapter.send(CHAT, "result", metadata=router()))
    assert not failed.success and "sensitive" not in failed.error
    assert adapter._send_retry_is_final(failed)
    key = post.call_args.kwargs["headers"]["Idempotency-Key"]
    restarted, sent = gateway()

    async def repeat():
        return await asyncio.gather(*(restarted.send(CHAT, "result", metadata=router()) for _ in range(2)))

    assert all(item.success for item in asyncio.run(repeat()))
    assert sent.call_count == 2
    for call in sent.call_args_list:
        assert call.kwargs["headers"]["Idempotency-Key"] == key
        assert call.kwargs["json"] == {"text": "result", "conversation_id": uid(30)}
    assert asyncio.run(restarted.send(CHAT, "result", metadata=router("b" * 32))).success
    assert sent.call_args.kwargs["headers"]["Idempotency-Key"] != key


def test_unverified_routes_cannot_redirect(gateway, router):
    adapter, post = gateway()
    for meta in (router(None), router(origin_target=False), router(origin={}), router() | {"job_id": "other"},
                 router(thread_id="whatsapp:" + uid(31)), router() | {"mode": "email"},
                 router() | {"_inkbox_whatsapp_route": {"chat": CHAT}}):
        assert not asyncio.run(adapter.send(CHAT, "result", metadata=meta)).success
    assert not asyncio.run(adapter.send("+15555550101", "result", metadata=router())).success
    assert asyncio.run(adapter.send(CHAT, "[SILENT]", metadata=router())).success
    assert "error" in asyncio.run(send_inkbox_direct({}, CHAT, "result"))
    assert "error" in asyncio.run(send_inkbox_direct({}, "contact", "result", thread_id=CHAT))
    post.assert_not_called()


def test_current_access_checked_on_every_attempt(gateway, router):
    adapter, post = gateway()
    get = adapter._reply_identity.get_whatsapp_conversation
    for override in ({"id": uid(33)}, {"agent_identity_id": uid(23)}, {"is_group": False},
                     {"unresolved_participant_count": 1}):
        get.return_value = NS(**(group() | override))
        assert not asyncio.run(adapter.send(CHAT, "result", metadata=router())).success
    get.return_value = NS(**group())
    adapter._message_handler.__self__._is_user_authorized = lambda source: False
    assert not asyncio.run(adapter.send(CHAT, "result", metadata=router())).success
    post.assert_not_called()


@pytest.mark.parametrize("condition", [None, "recipient_reply", "configuration"])
def test_unanswered_limit_is_a_definite_rejection(gateway, router, condition):
    from inkbox.exceptions import InkboxAPIError

    adapter, post = gateway()
    detail = {"error": "whatsapp_unanswered_message_limit", "private": "sensitive"}
    if condition:
        detail["retry_condition"] = condition
    post.side_effect = InkboxAPIError(429, detail)
    result = asyncio.run(adapter.send(CHAT, "result", metadata=router()))
    assert not result.success and adapter._send_retry_is_final(result)
    assert result.raw_response["retry_condition"] == (condition or "recipient_reply")
    if condition == "configuration":
        assert "configuration" in result.error and "reply" not in result.error
    else:
        assert "recipient reply" in result.error
    assert result.raw_response["inkbox_rejected"] is True
    assert "sensitive" not in str(result)


def test_direct_origin_rechecks_peer_and_owner(gateway, router):
    adapter, post = gateway()
    get = adapter._reply_identity.get_whatsapp_conversation
    dm = conversation_wire(uid(30), is_group=False)
    get.return_value = NS(**dm)
    authorize = Mock(return_value=True)
    adapter._message_handler.__self__._is_user_authorized = authorize
    assert asyncio.run(adapter.send(CHAT, "result", metadata=router())).success
    source = authorize.call_args.args[0]
    assert source.chat_type == "dm"
    assert source.user_id == CHAT and source.user_id_alt == dm["remote_number"]
    assert post.call_args.kwargs["json"] == {"text": "result", "conversation_id": uid(30)}
    authorize.return_value = False
    assert not asyncio.run(adapter.send(CHAT, "result", metadata=router())).success
    authorize.return_value = True
    for change in ({"agent_identity_id": uid(101)}, {"participants": ["+15555550101"]},
                   {"is_group": True}, {"unresolved_participant_count": 1}, {"local_number": dm["remote_number"]}):
        get.return_value = NS(**(dm | change))
        assert not asyncio.run(adapter.send(CHAT, "result", metadata=router())).success
    post.assert_called_once()


def test_scheduled_result_is_not_progress(gateway, router):
    adapter, post = gateway()
    assert asyncio.run(adapter.send(CHAT, "⏰ Reminder: call mom", metadata=router())).success
    assert not asyncio.run(adapter.send(CHAT, "⚠️ Cron 'test' failed: details", metadata=router())).success
    assert not asyncio.run(adapter.send(CHAT, "⛔ Cron 'test' did not run: check configuration", metadata=router())).success
    post.assert_called_once()
