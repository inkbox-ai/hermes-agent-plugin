import asyncio
from types import SimpleNamespace

import pytest
from inkbox.remote_mcp import RemoteMcp, RemoteToolError

from inkbox_plugin.terminal_reply import blocked, send, source


def test_terminal_reply_reconciles_uncertainty_and_separates_new_source(tmp_path):
    async def run():
        path = tmp_path / "session.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://inkbox.ai", identity="example", journal_path=path)
        bound = source("sms", {"message_id": "message-one", "sender": "+15550000001"})
        calls = []

        async def call(name, args, **kwargs):
            kwargs["before_execute"]()
            kwargs["before_submit"]()
            calls.append((name, args, kwargs["call_identity"]))
            if len(calls) == 1:
                raise RemoteToolError("Synthetic lost response")
            return {
                "content": [],
                "structuredContent": {"message_id": "accepted", "delivery_status": "sent", "recipients": ["+15550000001"]},
            }

        remote.call = call
        with pytest.raises(RemoteToolError, match="lost response"):
            await send(remote, None, "example", bound, {"text": "Finished", "audience": "all"}, path, lambda: None)
        reopened = RemoteMcp(api_key="synthetic", base_url="https://inkbox.ai", identity="example", journal_path=path)
        assert blocked(reopened, bound, path)
        with pytest.raises(RemoteToolError, match="pending"):
            await send(remote, None, "example", bound, {"text": "Different"}, path, lambda: None)
        await send(remote, None, "example", bound, {"text": "Finished"}, path, lambda: None)
        assert calls[0] == calls[1]
        await send(remote, None, "example", bound, {"text": "Finished"}, path, lambda: None)
        assert len(calls) == 2
        new = {**bound, "source_id": "message-two"}
        assert not blocked(reopened, new, path)
        await send(remote, None, "example", new, {"text": "Finished"}, path, lambda: None)
        assert calls[-1][2] != calls[0][2]

    asyncio.run(run())


def test_preparation_rejection_does_not_consume_final_reply(tmp_path):
    async def run():
        path = tmp_path / "session.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://inkbox.ai", identity="example", journal_path=path)
        bound = source("sms", {"message_id": "message", "sender": "+15550000001"})

        async def call(*args, **kwargs):
            return {"content": [], "isError": True}

        remote.call = call
        assert (await send(remote, None, "example", bound, {"text": "Finished"}, path, lambda: None))["isError"]
        assert not blocked(remote, bound, path)

    asyncio.run(run())


def test_reply_all_uses_current_server_destination_and_rechecks_source(tmp_path):
    async def run():
        path = tmp_path / "session.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://inkbox.ai", identity="example", journal_path=path)
        bound = source("email", {"message_id": "message", "sender": "sender@example.com"})
        original = SimpleNamespace(
            id="message",
            direction="inbound",
            reply_all_recipients=SimpleNamespace(to=["sender@example.com"], cc=["other@example.com"]),
        )
        client = SimpleNamespace(get_identity=lambda handle: SimpleNamespace(get_message=lambda mid: original))
        alive = True
        calls = []

        def validate():
            if not alive:
                raise RemoteToolError("Source ended")

        async def call(name, args, **kwargs):
            nonlocal alive
            calls.append((name, args))
            alive = False
            kwargs["before_submit"]()
            raise AssertionError("Cannot submit a retired source")

        remote.call = call
        with pytest.raises(RemoteToolError, match="Source ended"):
            await send(remote, client, "example", bound, {"text": "Finished"}, path, validate)
        assert calls[0][0] == "inkbox_email_reply"
        assert calls[0][1]["approved_recipients"] == {"to": ["sender@example.com"], "cc": ["other@example.com"], "bcc": []}
        assert not blocked(remote, bound, path)

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"delivery_status": "blocked_spam_filter"},
        {"delivery_status": "sending_failed"},
        {"message_id": ""},
        {"recipients": ["+15550000002"]},
        {"error": "synthetic_failure"},
    ],
)
def test_sms_receipt_requires_canonical_acceptance(tmp_path, changes):
    async def run():
        path = tmp_path / "receipt.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://example.test", identity="example", journal_path=path)
        bound = source("sms", {"message_id": "source", "sender": "+15550000001"})

        async def call(name, args, **kwargs):
            kwargs["before_execute"]()
            kwargs["before_submit"]()
            return {
                "content": [],
                "structuredContent": {
                    "message_id": "accepted",
                    "recipients": ["+15550000001"],
                    "delivery_status": "queued",
                    **changes,
                },
            }

        remote.call = call
        with pytest.raises(RemoteToolError):
            await send(remote, None, "example", bound, {"text": "Finished"}, path, lambda: None)
        assert blocked(remote, bound, path)

    asyncio.run(run())


def test_sender_only_reply_uses_stored_sender_and_settles_once(tmp_path):
    async def run():
        path = tmp_path / "session.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://example.test", identity="example", journal_path=path)
        bound = source("email", {"message_id": "parent"})
        original = SimpleNamespace(
            id="parent", direction="inbound", from_address="author@example.test", reply_to="reply@example.test",
            reply_all_recipients=SimpleNamespace(to=["reply@example.test"], cc=["copy@example.test"]),
        )
        client = SimpleNamespace(get_identity=lambda _: SimpleNamespace(get_message=lambda _: original))
        calls = []

        async def call(name, args, **kwargs):
            kwargs["before_submit"]()
            calls.append(args)
            return {"content": [], "structuredContent": {
                "id": "sent", "direction": "outbound", "to_addresses": ["reply@example.test"],
            }}

        remote.call = call
        args = {"text": "Done", "audience": "sender"}
        original.reply_all_recipients.to = []
        with pytest.raises(RemoteToolError):
            await send(remote, client, "example", bound, args, path, lambda: None)
        original.reply_all_recipients.to = [original.reply_to]
        for _ in range(2):
            await send(remote, client, "example", bound, args, path, lambda: None)
        assert len(calls) == 1
        assert calls[0]["reply_all"] is False
        assert calls[0]["approved_recipients"] == {"to": ["reply@example.test"], "cc": [], "bcc": []}
        assert blocked(remote, bound, path)
        with pytest.raises(RemoteToolError):
            await send(remote, client, "example", bound, dict(args, audience="other"), path, lambda: None)

    asyncio.run(run())


def test_direct_reply_confirmation_and_uncertainty(tmp_path):
    from inkbox_plugin.terminal_reply import current_email, direct_reply, source_hash

    async def run():
        parent = "03f5d985-beaf-459b-b87a-68bf67e678d2"
        bound = source("email", {"message_id": parent})
        args = {"message_id": parent.upper()}
        assert current_email(bound, args)
        assert not current_email(bound, {"message_id": "other"})
        assert not current_email(source("sms", {"message_id": parent}), args)
        path = tmp_path / "replies.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://example.test", identity="example", journal_path=path)
        journal = remote.terminal_replies()
        replies = iter([
            {"isError": True},
            {"isError": True, "_meta": {"inkbox/error": {"code": "invalid_arguments"}}},
            {"structuredContent": {"direction": "outbound", "id": "sent"}},
        ])

        async def call(name, arguments, **kwargs):
            kwargs["before_execute"]()
            kwargs["before_submit"]()
            return next(replies)

        remote.call = call
        for state in ("pending", "pending", "accepted"):
            await direct_reply(remote, bound, args, path, lambda: None, call_identity="call")
            entry = journal.lookup(source_hash(bound))
            assert entry["submitted"] and entry["state"] == state
        with pytest.raises(RemoteToolError):
            await direct_reply(remote, bound, args, path, lambda: None, call_identity="another")

    asyncio.run(run())


@pytest.mark.parametrize("code, message, retryable", [
    ("forwarded_api_409", "Forwarded API request conflicted with current state (upstream_status=409): "
                          "Reply recipients do not match the selected message.", True),
    ("forwarded_api_409", "idempotency_in_progress", False),
    ("temporarily_unavailable", "Retry shortly", True),
    ("invalid_arguments", "Invalid reply", True),
    ("forwarded_api_429", "Rate limited", True),
    ("forwarded_api_503", "Unavailable", False),
])
def test_correcting_rejected_direct_reply(tmp_path, code, message, retryable):
    from inkbox_plugin.terminal_reply import direct_reply, source_hash

    async def run():
        path = tmp_path / "reply.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://example.test", identity="example", journal_path=path)
        bound = source("email", {"message_id": "parent"})
        journal = remote.terminal_replies()
        key = source_hash(bound)
        calls = []

        async def call(name, arguments, **kwargs):
            kwargs["before_submit"]()
            assert journal.lookup(key)["state"] == "pending"
            assert blocked(remote, bound, path)
            calls.append(arguments)
            if len(calls) == 1:
                return {"isError": True, "_meta": {"inkbox/error": {"code": code}},
                        "content": [{"type": "text", "text": message}]}
            return {"structuredContent": {"direction": "outbound", "id": "corrected"}}

        remote.call = call
        async def reply(operation):
            return await direct_reply(remote, bound, {"message_id": "parent", "body_text": operation},
                                      path, lambda: None, call_identity=operation)

        await reply("first")
        if retryable:
            assert journal.lookup(key)["state"] == "rejected"
            assert blocked(remote, bound, path)
            await reply("corrected")
            assert journal.lookup(key)["accepted_id"] == "corrected"
            earlier = await send(remote, None, "example", bound, {"text": "Another reply"}, path, lambda: None)
            assert "No new message" in earlier["content"][0]["text"]
            assert len(calls) == 2
        else:
            with pytest.raises(RemoteToolError, match="pending"):
                await reply("corrected")
            assert len(calls) == 1

    asyncio.run(run())

def test_private_rejection_withholds_group_text_and_renews_only_after_rejection(tmp_path):
    async def run():
        path = tmp_path / "replies.sqlite"
        remote = RemoteMcp(api_key="synthetic", base_url="https://example.test", identity="example", journal_path=path)
        bound = source("email", {"message_id": "current"})
        original = SimpleNamespace(id="current", direction="inbound",
                                   reply_all_recipients=SimpleNamespace(to=["me@example.test"], cc=["cc@example.test"]))
        client = SimpleNamespace(get_identity=lambda _: SimpleNamespace(get_message=lambda _: original))
        operations = []

        async def call(name, args, **options):
            options["before_submit"]()
            operations.append(options["call_identity"])
            if len(operations) == 1:
                return {"isError": True, "_meta": {"inkbox/error": {"code": "temporarily_unavailable"}}}
            if len(operations) == 2:
                raise TimeoutError()
            return {"structuredContent": {"id": "sent", "direction": "outbound", "to_addresses": ["me@example.test"]}}

        remote.call = call
        async def reply():
            return await send(remote, client, "example", bound, {"text": "Hello", "audience": "sender"}, path, lambda: None)

        await reply()
        assert blocked(remote, bound, path)
        with pytest.raises(TimeoutError):
            await reply()
        await reply()
        assert operations[0] != operations[1] == operations[2]

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["email", "sms"])
@pytest.mark.parametrize("state", ["accepted", "pending", "sender_rejected", "rejected", "unavailable", "different_source"])
def test_final_delivery_counts_only_confirmed_replies(tmp_path, monkeypatch, mode, state):
    from unittest.mock import AsyncMock

    from gateway.platforms.base import BasePlatformAdapter
    from inkbox_plugin import terminal_reply
    from inkbox_plugin.adapter import InkboxAdapter

    path = tmp_path / "terminal.sqlite"
    remote = RemoteMcp(api_key="synthetic", base_url="https://inkbox.ai", identity="example", journal_path=path)
    journal = remote.terminal_replies(journal_path=path)
    route = {"mode": mode, "chat_id": "chat", "message_id": "event", "stored_message_id": "original"}
    key = terminal_reply.source_hash(terminal_reply.route_source(route))
    operation = "reply:sender" if state == "sender_rejected" else "reply"
    journal.reserve(key, operation, "a" * 64)
    if state not in {"rejected", "sender_rejected"}:
        journal.mark_submitted(key, operation)
    if state in {"accepted", "different_source"}:
        journal.accept(key, operation, "confirmed")
    if state == "different_source":
        route["stored_message_id"] = "next"
    if state in {"rejected", "sender_rejected"}:
        journal.reject(key, operation)
    monkeypatch.setattr(terminal_reply, "journal_path", lambda _: tmp_path if state == "unavailable" else path)
    fallback = AsyncMock()
    monkeypatch.setattr(BasePlatformAdapter, "_send_final_text", fallback, raising=False)
    adapter = object.__new__(InkboxAdapter)
    adapter._identity_id = "example"
    adapter._base_url = "https://inkbox.ai"
    event = SimpleNamespace(source=SimpleNamespace(chat_id="chat"), message_id="event",
                            metadata={"inkbox_reply_route": route}, _inkbox_producer_execution=True)
    results = []
    args = (event, "session", "[SILENT]", {}, False, 0)
    if mode == "email":
        asyncio.run(adapter._send_final_text(*args, results.append))
    else:
        asyncio.run(adapter._send_final_text(*args, record_delivery=results.append))
    assert fallback.await_count == int(state in {"rejected", "different_source"})
    assert [(result.success, result.message_id) for result in results] == ([(True, "confirmed")] if state == "accepted" else [])
    assert getattr(event, "_inkbox_delivery_results", []) == ([True] if state == "accepted" else [])
