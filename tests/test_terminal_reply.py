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
        replies = iter([{"isError": True}, {"structuredContent": {"direction": "outbound", "id": "sent"}}])

        async def call(name, arguments, **kwargs):
            kwargs["before_execute"]()
            kwargs["before_submit"]()
            return next(replies)

        remote.call = call
        for state in ("pending", "accepted"):
            await direct_reply(remote, bound, args, path, lambda: None, call_identity="call")
            entry = journal.lookup(source_hash(bound))
            assert entry["submitted"] and entry["state"] == state
        with pytest.raises(RemoteToolError):
            await direct_reply(remote, bound, args, path, lambda: None, call_identity="another")

    asyncio.run(run())
