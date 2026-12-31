"""Untagged progress stays local without swallowing trusted final replies."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from inkbox_plugin.adapter import InkboxAdapter, _host_final_reply, _is_hermes_admin_notice


PROGRESS = "👁️ Looking at the image Describe what is visibly in this image."


@pytest.mark.parametrize("body", [PROGRESS, "👁 Looking at the image Describe the image briefly to confirm..."])
@pytest.mark.parametrize("approval", [None, False, "true", 1, True])
def test_known_vision_producer_requires_boolean_approval(body, approval):
    assert _is_hermes_admin_notice(body, {"is_approval_prompt": approval}) is (approval is not True)


@pytest.mark.parametrize("body", ["👁️ A blue bird", "Looking at the image shows a bird", "👁️ Looking at the imagery"])
def test_other_eye_text_is_not_progress(body):
    assert not _is_hermes_admin_notice(body)


@pytest.mark.parametrize("final", [None, "answer", "rendered", "host", "other_turn"])
@pytest.mark.parametrize("notice", [None, "tool_progress"])
@pytest.mark.parametrize("chat,body", [("whatsapp:synthetic", PROGRESS), ("email:synthetic", "⏰ Scheduling create")])
def test_progress_send_preserves_only_matching_final(final, notice, chat, body):
    async def run():
        adapter = object.__new__(InkboxAdapter)
        turn = {"id": "inbound-1", "route": {"mode": chat.split(":")[0], "chat_id": chat}}
        if final == "answer":
            turn["answer"] = body
        if final == "rendered":
            turn["rendered"] = {"text_content": body}
        adapter._native_turns = NS(rows={"key": {"chat_id": chat, "turns": [turn]}},
                                  send=AsyncMock(return_value=NS(success=True, message_id="answer")))
        adapter._conversation_state = Mock(return_value=NS(row=lambda _: {"routes": {}}))
        adapter._stop_imessage_typing_for_chat = Mock()
        token = _host_final_reply.set((chat, "inbound-1" if final == "host" else "other"))
        try:
            result = await adapter.send(chat, body, reply_to="inbound-1",
                                        metadata={"notice_type": notice} if notice else None)
        finally:
            _host_final_reply.reset(token)
        delivered = final in {"answer", "rendered", "host"} and notice is None
        assert adapter._native_turns.send.await_count == int(delivered)
        assert result.message_id == ("answer" if delivered else "suppressed-admin-notice")
    asyncio.run(run())


def test_scheduling_progress_requires_a_known_action_and_preserves_approvals():
    assert _is_hermes_admin_notice("⏰ Scheduling resume")
    assert not _is_hermes_admin_notice("⏰ Scheduling create", {"is_approval_prompt": True})
    assert not _is_hermes_admin_notice("⏰ Scheduling update for tomorrow")
    assert not _is_hermes_admin_notice("⏰ Scheduling a meeting")


@pytest.mark.parametrize("body", ["⏰ Scheduling list (×2)", "⏰ Scheduling create (×10)"])
def test_repeated_progress_requires_exact_counter(body):
    assert _is_hermes_admin_notice(body)
    assert not _is_hermes_admin_notice(body + " tomorrow")
    assert not _is_hermes_admin_notice(body, {"is_approval_prompt": True})


@pytest.mark.parametrize("chat_id,message_id,notice,delivered", [
    ("chat", "event", None, True),
    ("other", "event", None, False),
    ("chat", "other", None, False),
    ("chat", "event", "tool_progress", False),
])
def test_plain_email_final_matches_the_originating_event(chat_id, message_id, notice, delivered):
    from inkbox_plugin.conversation import reply_route

    async def run():
        adapter = object.__new__(InkboxAdapter)
        adapter._inkbox = Mock()
        adapter._native_turns = None
        adapter._reply_identity = Mock()
        adapter._reply_identity.reply_all_email.return_value = NS(id="mail")
        adapter._active_call_ws = adapter._last_inbound_email = adapter._voice_recently_closed = {}
        adapter._stop_imessage_typing_for_chat = Mock()
        adapter._remember_outbound_context = Mock()
        route = dict(mode="email", message_id="event", chat_id="chat",
                     stored_message_id="source", to_email="user@example.test")
        origin = reply_route.set(route)
        final = _host_final_reply.set((chat_id, message_id))
        try:
            result = await adapter.send("chat", "⏰ Scheduling create", metadata={"notice_type": notice})
        finally:
            _host_final_reply.reset(final)
            reply_route.reset(origin)
        assert adapter._reply_identity.reply_all_email.call_count == int(delivered)
        assert result.message_id == ("mail" if delivered else "suppressed-admin-notice")

    asyncio.run(run())
