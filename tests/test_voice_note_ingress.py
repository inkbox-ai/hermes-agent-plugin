"""Ordinary HTTP ACK, private receipt recovery, and one-poll voice-note admission."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import web

from inkbox_plugin import adapter as adapter_module
from inkbox_plugin import voice_note_ingress as ingress_module
from inkbox_plugin.adapter import InkboxAdapter
from inkbox_plugin.transcription import VoiceNoteGate
from tests.test_transcription import message


class Request:
    def __init__(self, envelope):
        self.body = json.dumps(envelope).encode()
        self.headers = {"X-Inkbox-Signature": "sha256=synthetic"}
        self.url = "https://example.com/webhook"

    async def read(self):
        return self.body


def original():
    return {"id": "original-event", "event_type": "text.received", "data": {"text_message": message()}}


def completed():
    value = original()
    value["event_type"] = "message.transcription_finished"
    value["data"].update(channel="text", message_id=value["data"]["text_message"]["id"])
    value["data"]["text_message"]["media"][0]["transcription"] = {"status": "completed", "text": "Move the review to Thursday."}
    return value


def receiver(tmp_path, monkeypatch):
    monkeypatch.delenv("INKBOX_HOSTED_ACTIVATION_ID", raising=False)
    monkeypatch.setattr(adapter_module, "_inkbox_state_path", lambda: tmp_path / "identity.json")
    provider = SimpleNamespace(name="inkbox", verify=Mock(return_value=True))
    monkeypatch.setattr(adapter_module, "match_provider", lambda _: provider)
    adapter = object.__new__(InkboxAdapter)
    adapter._base_url = "https://example.com"
    adapter._identity_id = "synthetic-agent"
    adapter._signing_key = "whsec_synthetic"
    adapter._require_signature = True
    adapter._message_handler = AsyncMock()
    adapter._companion = None
    rows = []
    delivered = asyncio.Event()

    async def route(event_type, envelope, headers=None, **kwargs):
        rows.append(deepcopy(envelope))
        delivered.set()
        return web.Response(status=200)

    adapter._route_inkbox_event = route
    ingress = adapter._ordinary_voice_note_receiver()
    return adapter, ingress, provider, rows, delivered


async def close(adapter, ingress):
    await ingress.close()
    await adapter._voice_note_receiver().close()


def test_real_ordinary_handler_acknowledges_saved_original_promptly_and_recovers_after_restart(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, _, rows, _ = receiver(tmp_path, monkeypatch)
        ingress.start()
        response = await asyncio.wait_for(adapter._handle_webhook(Request(original())), timeout=1)
        assert response.status == 202
        assert not rows
        assert ingress.db.execute("SELECT state FROM deliveries").fetchone()[0] == "pending"
        deadline = ingress.db.execute("SELECT deadline FROM voice_note_resolution").fetchone()[0]
        await close(adapter, ingress)

        recovered, inbox, _, restored, delivered = receiver(tmp_path, monkeypatch)
        inbox.start()
        assert inbox.db.execute("SELECT deadline FROM voice_note_resolution").fetchone()[0] == deadline
        response = await asyncio.wait_for(recovered._handle_webhook(Request(completed())), timeout=1)
        assert response.status == 202
        await asyncio.wait_for(delivered.wait(), timeout=1)
        assert len(restored) == 1
        assert restored[0]["data"]["text_message"]["content"] == "/original"
        assert restored[0]["data"]["text_message"]["media"][0]["transcription"]["text"] == "Move the review to Thursday."
        assert inbox.db.execute("SELECT state FROM deliveries").fetchone()[0] == "completed"
        await recovered._handle_webhook(Request(original()))
        refreshed = original()
        refreshed["data"]["text_message"]["media"] = []
        assert (await recovered._handle_webhook(Request(refreshed))).status == 202
        await recovered._handle_webhook(Request(completed()))
        await asyncio.sleep(0)
        assert len(restored) == 1
        await close(recovered, inbox)
    asyncio.run(scenario())


def test_rejected_signature_never_saves_or_schedules_a_voice_note(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, provider, rows, _ = receiver(tmp_path, monkeypatch)
        provider.verify.return_value = False
        response = await adapter._handle_webhook(Request(original()))
        assert response.status == 401
        assert not rows
        assert ingress.db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 0
        await close(adapter, ingress)
    asyncio.run(scenario())


def test_storage_failure_is_not_acknowledged_as_saved(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, _, rows, _ = receiver(tmp_path, monkeypatch)
        monkeypatch.setattr(ingress, "accept", Mock(side_effect=OSError("disk full")))
        response = await adapter._handle_webhook(Request(original()))
        assert response.status == 503
        assert not rows
        await close(adapter, ingress)
    asyncio.run(scenario())


def test_restart_during_timeout_read_does_not_poll_again_or_drop_fallback(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, _, _, _ = receiver(tmp_path, monkeypatch)
        adapter._voice_notes = VoiceNoteGate(wait_seconds=0)
        started = asyncio.Event()
        async def poll(*_):
            started.set()
            await asyncio.Event().wait()
        read = AsyncMock(side_effect=poll)
        monkeypatch.setattr(ingress_module, "poll_message", read)
        ingress.start()
        await adapter._handle_webhook(Request(original()))
        await asyncio.wait_for(started.wait(), timeout=1)
        await close(adapter, ingress)
        read.assert_awaited_once()

        recovered, inbox, _, rows, delivered = receiver(tmp_path, monkeypatch)
        recovered._voice_notes = VoiceNoteGate(wait_seconds=0)
        inbox.start()
        await asyncio.wait_for(delivered.wait(), timeout=1)
        read.assert_awaited_once()
        assert rows[0]["data"]["text_message"] == message()
        await close(recovered, inbox)
    asyncio.run(scenario())


def test_out_of_order_completion_is_saved_across_restart_without_waking_alone(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, _, rows, _ = receiver(tmp_path, monkeypatch)
        ingress.start()
        await adapter._handle_webhook(Request(completed()))
        assert not rows and not ingress.tasks
        await close(adapter, ingress)
        recovered, inbox, _, rows, delivered = receiver(tmp_path, monkeypatch)
        inbox.start()
        await recovered._handle_webhook(Request(original()))
        await asyncio.wait_for(delivered.wait(), timeout=1)
        assert len(rows) == 1
        await close(recovered, inbox)
    asyncio.run(scenario())


def test_missing_handler_defers_resolved_receipt_across_restart(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, _, rows, _ = receiver(tmp_path, monkeypatch)
        adapter._message_handler = None
        ingress.start()
        await adapter._handle_webhook(Request(completed()))
        await adapter._handle_webhook(Request(original()))
        async def deferred():
            while not ingress.db.execute("SELECT retry_at FROM voice_note_resolution").fetchone()[0]:
                await asyncio.sleep(0)
        await asyncio.wait_for(deferred(), 1)
        result, retry_at = ingress.db.execute("SELECT result,retry_at FROM voice_note_resolution").fetchone()
        assert result and retry_at and not rows
        await close(adapter, ingress)
        recovered, inbox, _, restored, delivered = receiver(tmp_path, monkeypatch)
        inbox.db.execute("UPDATE voice_note_resolution SET retry_at=0")
        inbox.start()
        await asyncio.wait_for(delivered.wait(), 1)
        assert restored[0]["data"]["text_message"] == json.loads(result)
        await close(recovered, inbox)
    asyncio.run(scenario())


def test_native_whatsapp_startup_refusal_is_recoverable_without_repoll(tmp_path, monkeypatch):
    from tests.test_whatsapp import inbound

    async def scenario():
        adapter, ingress, _, _, _ = receiver(tmp_path, monkeypatch)
        del adapter._route_inkbox_event
        event = inbound(media=message()["media"], agent_identity_id=adapter._identity_id)
        adapter._voice_notes = VoiceNoteGate(wait_seconds=0)
        read = AsyncMock(return_value=event["data"]["message"])
        monkeypatch.setattr(ingress_module, "poll_message", read)
        ingress.start()
        await adapter._handle_webhook(Request(event))

        async def deferred():
            while not ingress.db.execute("SELECT retry_at FROM voice_note_resolution").fetchone()[0]:
                await asyncio.sleep(0)
        await asyncio.wait_for(deferred(), 1)
        await close(adapter, ingress)
        recovered, inbox, _, _, _ = receiver(tmp_path, monkeypatch)
        del recovered._route_inkbox_event
        recovered._native_turns = Mock()
        recovered._native_turns.acknowledge_control.return_value = False
        recovered._native_turns.acknowledge_source.return_value = True
        inbox.db.execute("UPDATE voice_note_resolution SET retry_at=0")
        inbox.start()
        await asyncio.wait_for(asyncio.gather(*inbox.tasks.values()), 1)
        recovered._native_turns.acknowledge_source.assert_called_once_with(event["data"]["message"]["id"])
        assert inbox.db.execute("SELECT state FROM deliveries").fetchone() == ("completed",)
        read.assert_awaited_once()
        await close(recovered, inbox)
    asyncio.run(scenario())


def test_diagnostics_identify_only_unconfirmed_originals(tmp_path, monkeypatch):
    async def scenario():
        adapter, ingress, _, _, _ = receiver(tmp_path, monkeypatch)
        path = ingress_module.inbox_path(tmp_path, adapter._base_url, adapter._identity_id)
        ingress.accept(original())
        assert ingress_module.unconfirmed_ids(path) == []
        ingress.db.execute("UPDATE deliveries SET state='unknown'")
        assert ingress_module.unconfirmed_ids(path) == [f"text:{message()['id']}"]
        assert ingress.db.execute("SELECT state FROM deliveries").fetchone() == ("unknown",)
        await close(adapter, ingress)
    asyncio.run(scenario())


def test_startup_flags_only_unsettled_unknown_outcomes(tmp_path, monkeypatch, caplog):
    async def scenario():
        adapter, ingress, _, _, _ = receiver(tmp_path, monkeypatch)
        ingress.accept(original())
        ingress.db.execute("UPDATE deliveries SET state='unknown',settled_at=1,failure_code='model_quota_exceeded'")
        with caplog.at_level("ERROR", logger=ingress_module.logger.name):
            ingress.start()
        assert "requires review before replay" not in caplog.text
        ingress.db.execute("UPDATE deliveries SET settled_at=NULL,failure_code=NULL")
        with caplog.at_level("ERROR", logger=ingress_module.logger.name):
            ingress.start()
        assert "requires review before replay" in caplog.text
        await close(adapter, ingress)
    asyncio.run(scenario())
