"""Durable native Hermes admission, answer checkpoint, and source routing."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from gateway.platforms.base import MessageEvent, MessageType

from tests import test_companion as base_harness
from tests.test_companion import uid

factory = base_harness.factory
from inkbox_plugin.native_turns import NativeTurns
from inkbox_plugin.slack_activity import SlackActivity


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))


def receipt(number=1, *, mode="imessage", sender="+15555550101", thread=None, media=False):
    source = NS(chat_id="imessage:conversation", chat_type="group", thread_id="imessage:conversation",
                user_id=sender, user_id_alt=sender, user_name=sender, chat_name="Conversation")
    route = {"mode": mode, "chat_id": source.chat_id, "message_id": uid(number), "author": sender,
             "conversation_id": uid(30), "imessage_reply_target": uid(number), "raw_text": f"question {number}",
             "imessage_event_ids": [uid(number)], "imessage_sources": [{"id": uid(number)}],
             "reply_to_message_id": thread, "thread_id": thread, "thread_root_message_id": thread}
    if mode == "slack":
        route.update(connection_id=uid(40), conversation_id="C123", workspace_id="T123", actor_id="U123",
                     message_ts=f"1234567890.{number:06}", thread_ts=thread, source_event_id=uid(number))
    return MessageEvent(text=f"question {number}", message_type=MessageType.TEXT, source=source,
                        message_id=uid(number), metadata={"inkbox_prepared": True, "inkbox_reply_route": route},
                        media_urls=["https://example.com/picture.png"] if media else [])


async def harness(factory, tmp_path, *, gate=None, failure=None, mode="imessage"):
    base = factory("imessage")
    adapter = base.adapter
    adapter._reply_identity = base.identity
    adapter._native_turns = queue = NativeTurns(adapter, tmp_path / "native")
    adapter._slack_enabled = True
    adapter._imessage_threaded_replies = True
    adapter._inkbox.slack = Mock()
    adapter._inkbox.slack.list_connections.return_value = NS(connections=[NS(id=uid(40), identity_id=uid(100), workspace_id="T123", status="connected")])
    adapter._inkbox.slack.send_message.return_value = NS(id=uid(70), status="sent")
    queue.quiet_seconds = .015
    queue.max_burst_seconds = .04
    queue.completion_timeout = 2
    queue.retry_delay = .01
    adapter._slack_activity = SlackActivity(adapter._inkbox.slack, tmp_path / "activity.json")
    for name in ("set_processing_status", "add_reaction", "remove_reaction"):
        getattr(adapter._inkbox.slack, name).return_value = NS(status="succeeded")
    inputs = []
    async def handle(event):
        event._gateway_accepted = True
        inputs.append(event)
        await adapter.on_processing_start(event)
        if gate:
            await gate.wait()
        if failure in {"model", "model_quota"}:
            if failure == "model_quota":
                event._inkbox_failure_code = "model_quota_exceeded"
            await adapter.on_processing_complete(event, "failure")
            return
        response = f"answer {event.message_id}"
        queue.capture_result(event, response)
        if failure == "send":
            adapter._reply_identity.send_imessage.side_effect = TimeoutError("unknown")
        result = await adapter.send(event.source.chat_id, response, reply_to=event.message_id)
        await adapter.on_processing_complete(event, "success" if result.success else "failure")
    adapter.handle_message = handle
    await queue.start()
    return NS(base=base, adapter=adapter, queue=queue, inputs=inputs)


async def settle(queue):
    for _ in range(300):
        if not queue.tasks:
            return
        await asyncio.sleep(.01)
    raise AssertionError("native queue did not settle")


async def started(value, count=1):
    for _ in range(100):
        if len(value.inputs) == count:
            return
        await asyncio.sleep(.01)
    raise AssertionError("native host input missing")


def test_preflight_read_retry_delivers_saved_answer_without_second_model(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path)
        identity = value.adapter._reply_identity
        identity.get_imessage_thread.side_effect = [TimeoutError("read unavailable"), NS(conversation_id=uid(30))]
        await value.queue.accept(receipt(1))
        await settle(value.queue)
        assert len(value.inputs) == 1
        assert identity.get_imessage_thread.call_count == 2
        identity.send_imessage.assert_called_once()
        row = next(iter(value.queue.rows.values()))
        assert row["turns"][0]["state"] == "done"
        assert not row.get("blocked")
        await value.queue.close()
    asyncio.run(run())


def test_permanent_preflight_blocks_without_unknown_send_and_restart_recovers_answer(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path)
        identity = value.adapter._reply_identity
        identity.get_imessage_thread.return_value = NS(conversation_id=uid(999))
        await value.queue.accept(receipt(1))
        await settle(value.queue)
        row = next(iter(value.queue.rows.values()))
        assert row["blocked"] and row["turns"][0]["state"] == "answer_ready"
        identity.send_imessage.assert_not_called()
        await value.queue.close()
        identity.get_imessage_thread.return_value = NS(conversation_id=uid(30))
        recovered = NativeTurns(value.adapter, tmp_path / "native")
        await recovered.start()
        await settle(recovered)
        assert len(value.inputs) == 1
        identity.send_imessage.assert_called_once()
        assert next(iter(recovered.rows.values()))["turns"][0]["state"] == "done"
        await recovered.close()
    asyncio.run(run())


def test_media_preflight_rejects_before_upload(factory, tmp_path):
    async def run():
        from inkbox_plugin.conversation import reply_route
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate)
        identity = value.adapter._reply_identity
        identity.upload_imessage_media = Mock()
        await value.queue.accept(receipt(1))
        await started(value)
        row = next(iter(value.queue.rows.values()))
        turn = row["turns"][0]
        identity.get_imessage_thread.return_value = NS(conversation_id=uid(999))
        token = reply_route.set(turn["route"])
        try:
            result = await value.adapter._send_imessage_media(row["chat_id"], caption="Photo", metadata=None, local_path=str(tmp_path / "photo.png"))
            assert not result.success and result.raw_response["inkbox_preflight_failure"] is True
            identity.upload_imessage_media.assert_not_called()
            identity.send_imessage.assert_not_called()
        finally:
            reply_route.reset(token)
            gate.set()
            await settle(value.queue)
            await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("companion", [False, True])
def test_late_stop_before_executor_send_is_not_an_unknown_delivery(factory, tmp_path, monkeypatch, companion):
    async def run():
        original_to_thread = asyncio.to_thread
        stopped = []
        async def stop_before_dispatch(function, *args, **kwargs):
            if getattr(function, "__name__", "") == ("send_checked" if companion else "checked_imessage_send"):
                turn["state"] = "cancelled"
                stopped.append(True)
            return await original_to_thread(function, *args, **kwargs)
        if companion:
            value = factory("imessage")
            value.adapter._imessage_threaded_replies = True
            await value.receiver.accept(base_harness.event("imessage"))
            await base_harness.idle(value)
            event = value.inputs[0]
            row = next(iter(value.receiver.rows.values()))
            turn = row["turns"][0]
            monkeypatch.setattr(asyncio, "to_thread", stop_before_dispatch)
            result = await value.adapter.send(event.source.chat_id, "Answer", reply_to=event.message_id)
            assert not result.success and turn["delivery"]["state"] == "pending"
            value.identity.send_imessage.assert_not_called()
            await value.receiver.close()
        else:
            gate = asyncio.Event()
            value = await harness(factory, tmp_path, gate=gate)
            await value.queue.accept(receipt(1))
            await started(value)
            row = next(iter(value.queue.rows.values()))
            turn = row["turns"][0]
            monkeypatch.setattr(asyncio, "to_thread", stop_before_dispatch)
            gate.set()
            await settle(value.queue)
            value.adapter._reply_identity.send_imessage.assert_not_called()
            await value.queue.close()
        assert stopped == [True]
        assert turn["state"] == "cancelled"
        assert turn["preflight_failure"]["retryable"] is False
    asyncio.run(run())


def test_batch_first_source_and_followups_do_not_interrupt(factory, tmp_path, monkeypatch):
    async def run():
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate)
        # Durable fsync admissions can exceed the fixture's 15ms quiet / 40ms burst windows
        # on a loaded runner. Admit this burst before allowing its worker to
        # batch; the independent model gate still proves no interruption.
        admitted = asyncio.Event()
        original_batch = value.queue._batch
        async def batch_after_admission(*args, **kwargs):
            await admitted.wait()
            return await original_batch(*args, **kwargs)
        monkeypatch.setattr(value.queue, "_batch", batch_after_admission)
        # Model the two receipts as arriving together, independently of the
        # filesystem latency spent durably accepting them.
        import inkbox_plugin.native_turns as native_module
        received_at = native_module.time.time()
        with monkeypatch.context() as patch:
            patch.setattr(native_module, "time", NS(time=lambda: received_at))
            await value.queue.accept(receipt(1))
            await value.queue.accept(receipt(2))
        admitted.set()
        await started(value)
        assert value.inputs[0].text == "question 1\nquestion 2"
        await value.queue.accept(receipt(3))
        await asyncio.sleep(.05)
        assert len(value.inputs) == 1
        gate.set()
        await settle(value.queue)
        assert len(value.inputs) == 2
        calls = value.adapter._reply_identity.send_imessage.call_args_list
        assert [call.kwargs["reply_to_message_id"] for call in calls] == [uid(1), uid(3)]
        assert all(call.kwargs["plain_reply_fallback"] is True for call in calls)
        assert value.inputs[0].source.thread_id == value.inputs[1].source.thread_id
        assert [turn["state"] for row in value.queue.rows.values() for turn in row["turns"]] == ["done", "done"]
        await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("different", ["sender", "thread", "media"])
def test_incompatible_fragments_never_batch(factory, tmp_path, different):
    async def run():
        value = await harness(factory, tmp_path)
        value.base.host._is_user_authorized = lambda source: True
        first, second = receipt(1), receipt(2)
        if different == "sender":
            second = receipt(2, sender="+15555550102")
        elif different == "thread":
            second = receipt(2, thread=uid(99))
        else:
            second = receipt(2, media=True)
        await value.queue.accept(first)
        await value.queue.accept(second)
        await settle(value.queue)
        assert len(value.inputs) == 2
        await value.queue.close()
    asyncio.run(run())


def test_receipt_persisted_before_ack_and_duplicate_no_second_model(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path)
        await value.queue.accept(receipt())
        row = json.loads(next(value.queue.root.glob("*.json")).read_text())
        assert row["turns"][0]["state"] == "pending"
        await value.queue.accept(receipt())
        await settle(value.queue)
        await value.queue.accept(receipt())
        assert len(value.inputs) == 1
        assert value.adapter._reply_identity.send_imessage.call_count == 1
        await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("failure", ["model", "send"])
def test_uncertain_never_replays_or_falls_back_plainly(factory, tmp_path, failure):
    async def run():
        value = await harness(factory, tmp_path, failure=failure)
        await value.queue.accept(receipt())
        await settle(value.queue)
        assert next(iter(value.queue.rows.values()))["turns"][0]["state"] == "uncertain"
        await value.queue.close()
        recovered = NativeTurns(value.adapter, tmp_path / "native")
        await recovered.start()
        await settle(recovered)
        assert len(value.inputs) == 1
        assert value.adapter._reply_identity.send_imessage.call_count == (1 if failure == "send" else 0)
        await recovered.close()
    asyncio.run(run())


def test_classified_model_failure_settles_without_replay_and_is_published(factory, tmp_path):
    from inkbox_plugin.managed_lifecycle import status

    async def run():
        value = await harness(factory, tmp_path, failure="model_quota")
        value.adapter._running = True
        await value.queue.accept(receipt())
        await settle(value.queue)
        turn = next(iter(value.queue.rows.values()))["turns"][0]
        assert turn["error_code"] == "model_quota_exceeded" and turn["fenced"]
        observation = status(value.adapter)
        assert observation["unknown"] is False
        assert observation["last_delivery_failure"]["code"] == "model_quota_exceeded"
        await value.queue.close()
        recovered = NativeTurns(value.adapter, tmp_path / "native")
        await recovered.start()
        await settle(recovered)
        assert len(value.inputs) == 1
        await recovered.close()
    asyncio.run(run())


def test_completed_answer_is_saved_before_sdk_send(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path)
        def sending(**kwargs):
            saved = json.loads(next(value.queue.root.glob("*.json")).read_text())["turns"][0]
            assert saved["answer"] == "answer " + uid(1)
            assert saved["state"] == "sending"
            assert saved["route"]["imessage_reply_target"] == uid(1)
            return NS(id=uid(80))
        value.adapter._reply_identity.send_imessage.side_effect = sending
        await value.queue.accept(receipt())
        await settle(value.queue)
        await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("thread", [None, "1234567890.000001"])
def test_slack_activity_tracks_native_outgoing_route(factory, tmp_path, thread):
    async def run():
        value = await harness(factory, tmp_path, mode="slack")
        await value.queue.accept(receipt(mode="slack", thread=thread))
        await settle(value.queue)
        await value.adapter._slack_activity.flush()
        sdk = value.adapter._inkbox.slack
        if thread:
            assert [call.args[3] for call in sdk.set_processing_status.call_args_list] == ["processing", "active"]
            sdk.add_reaction.assert_not_called()
        else:
            assert [call.args[3] for call in sdk.add_reaction.call_args_list] == ["eyes"]
            sdk.set_processing_status.assert_not_called()
        assert sdk.send_message.call_args.kwargs["thread_ts"] == thread
        await value.queue.close()
        await value.adapter._slack_activity.close()
    asyncio.run(run())


def test_native_media_keeps_original_target_and_deduplicates(factory, tmp_path):
    async def run():
        from inkbox_plugin.conversation import reply_route
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate)
        await value.queue.accept(receipt(1))
        await started(value)
        row = next(iter(value.queue.rows.values()))
        turn = row["turns"][0]
        token = reply_route.set(turn["route"])
        try:
            assert value.queue.media_owner(row["chat_id"]) == (row, turn)
            payload = {"conversation_id": uid(999), "text": "Picture", "media_urls": ["https://example.com/photo.png"]}
            first = await value.queue.send_media(row, turn, value.adapter._reply_identity, payload, "local-photo.png")
            second = await value.queue.send_media(row, turn, value.adapter._reply_identity, payload, "local-photo.png")
            assert first.success and second.message_id == first.message_id
            assert value.adapter._reply_identity.send_imessage.call_count == 1
            sent = value.adapter._reply_identity.send_imessage.call_args.kwargs
            assert sent["conversation_id"] == uid(30)
            assert sent["reply_to_message_id"] == uid(1)
            assert sent["plain_reply_fallback"] is True
            assert sent["idempotency_key"].startswith("hermes:media:")
            turn["state"] = "cancelled"
            with pytest.raises(RuntimeError):
                value.queue.check_media_authority(row, turn)
        finally:
            reply_route.reset(token)
            gate.set()
            await settle(value.queue)
            await value.queue.close()
    asyncio.run(run())


def test_native_controls_are_actor_and_thread_bound_and_consumed_once(factory, tmp_path):
    async def run():
        from unittest.mock import AsyncMock
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate, mode="slack")
        value.base.host._is_user_authorized = lambda source: True
        await value.queue.accept(receipt(1, mode="slack", thread="1234567890.000001"))
        await started(value)
        value.adapter._pending_conversation_control = lambda _: True
        value.adapter._conversation_prompt_reply = lambda _, text: "allow_once" if text == "yes" else None
        value.queue._forward_control = AsyncMock()
        right = receipt(2, mode="slack", thread="1234567890.000001")
        right.metadata["inkbox_reply_route"]["raw_text"] = "yes"
        await value.queue.accept(right)
        await value.queue.accept(right)
        assert value.queue._forward_control.await_count == 1
        assert value.queue._forward_control.call_args.args[1] == "allow_once"
        wrong = receipt(3, mode="slack", thread="1234567890.000009")
        wrong.metadata["inkbox_reply_route"]["raw_text"] = "yes"
        await value.queue.accept(wrong)
        assert value.queue._forward_control.await_count == 1
        value.adapter._pending_conversation_control = lambda _: False
        gate.set()
        await settle(value.queue)
        assert len(value.inputs) == 2  # wrong-thread answer was ordinary queued input, not permission
        await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("proved", [False, True])
def test_fresh_instruction_cancels_only_pending_permission_and_requires_fence(factory, tmp_path, monkeypatch, proved):
    async def run():
        from unittest.mock import AsyncMock
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate)
        await value.queue.accept(receipt(1))
        await started(value)
        value.adapter._pending_conversation_control = lambda _: True
        value.adapter._conversation_prompt_reply = lambda *_: None
        cancel = AsyncMock()
        fence = AsyncMock(return_value=proved)
        monkeypatch.setattr("inkbox_plugin.host_fencing.cancel_pending_permissions", cancel)
        monkeypatch.setattr("inkbox_plugin.host_fencing.fence_turn", fence)
        await value.queue.accept(receipt(2))
        row = next(iter(value.queue.rows.values()))
        cancel.assert_awaited_once()
        fence.assert_awaited_once()
        assert row["turns"][1]["state"] == "pending"
        assert bool(row.get("blocked")) is not proved
        assert row["turns"][0]["state"] == ("cancelled" if proved else "running")
        value.adapter._pending_conversation_control = lambda _: False
        gate.set()
        await settle(value.queue)
        await value.queue.close()
    asyncio.run(run())


def test_repeated_restart_never_releases_successor_of_uncertain_turn(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path, failure="send")
        await value.queue.accept(receipt(1))
        await settle(value.queue)
        await value.queue.accept(receipt(2))
        assert len(value.inputs) == 1
        await value.queue.close()
        for _ in range(2):
            recovered = NativeTurns(value.adapter, tmp_path / "native")
            await recovered.start()
            await asyncio.sleep(.02)
            row = next(iter(recovered.rows.values()))
            assert row["blocked"]
            assert [turn["state"] for turn in row["turns"]] == ["uncertain", "pending"]
            assert len(value.inputs) == 1
            await recovered.close()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["sources", "characters"])
def test_text_burst_has_source_and_character_caps(factory, tmp_path, kind, monkeypatch):
    async def run():
        value = await harness(factory, tmp_path)
        count = 9 if kind == "sources" else 2
        # Exercise a queued burst independently of disk/fsync speed. The quiet
        # window is covered separately; all these receipts precede dispatch.
        with monkeypatch.context() as patch:
            patch.setattr(value.queue, "_kick", lambda row: None)
            for number in range(1, count + 1):
                event = receipt(number)
                if kind == "characters":
                    event.text = "x" * 2500
                await value.queue.accept(event)
        row = next(iter(value.queue.rows.values()))
        first_at = row["turns"][0]["first_at"]
        for turn in row["turns"]:
            turn["first_at"] = turn["last_at"] = first_at
        value.queue._save(row)
        value.queue._kick(row)
        await settle(value.queue)
        turns = next(iter(value.queue.rows.values()))["turns"]
        assert len(turns) == 2
        assert len(turns[0]["source_ids"]) == (8 if kind == "sources" else 1)
        assert turns[0]["route"]["imessage_reply_target"] == uid(1)
        assert turns[1]["route"]["imessage_reply_target"] == uid(count)
        await value.queue.close()
    asyncio.run(run())


def test_slack_connection_revoked_while_working_blocks_reply(factory, tmp_path):
    async def run():
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate, mode="slack")
        await value.queue.accept(receipt(1, mode="slack"))
        await started(value)
        value.adapter._inkbox.slack.list_connections.return_value = NS(connections=[])
        gate.set()
        await settle(value.queue)
        value.adapter._inkbox.slack.send_message.assert_not_called()
        await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("companion", [False, True])
def test_previous_positive_fence_does_not_block_fencing_later_turn(factory, tmp_path, monkeypatch, companion):
    async def run():
        from unittest.mock import AsyncMock
        value = await harness(factory, tmp_path)
        with monkeypatch.context() as patch:
            patch.setattr(value.queue, "_kick", lambda row: None)
            await value.queue.accept(receipt(1))
            await value.queue.accept(receipt(2))
        row = next(iter(value.queue.rows.values()))
        first, second = row["turns"]
        first.update(state="uncertain", fenced=True, delivery={"state": "uncertain"})
        second.update(state="uncertain", author="+15555550101")
        row["blocked"] = True
        fence = AsyncMock(return_value=True)
        monkeypatch.setattr("inkbox_plugin.host_fencing.fence_turn", fence)
        if companion:
            receiver = value.base.receiver
            receiver._acquire()
            row["meta"] = {}
            receiver._authorized_source = AsyncMock(return_value=receipt(2).source)
            assert await receiver._recover_fenced(row)
            receiver._authorized_source.assert_awaited_once_with(row, second)
            await receiver.close()
        else:
            assert await value.queue._recover_fenced_native(row)
            assert not row.get("blocked")
        # Re-fencing the old native source is impossible once its slot cleared;
        # its retained positive proof must not impede the later exact owner.
        fence.assert_awaited_once()
        assert fence.call_args.args[2] == uid(2)
        assert first["state"] == "uncertain"
        assert second["state"] == "quarantined" and second["fenced"]
        await value.queue.close()
    asyncio.run(run())


def test_managed_receipt_waits_for_its_queued_turn(factory, tmp_path, monkeypatch):
    from inkbox_plugin import hosted_conversation, managed_work

    async def run():
        gate = asyncio.Event()
        value = await harness(factory, tmp_path, gate=gate)
        try:
            msg = receipt(1)
            msg.metadata["inkbox_history"] = {"scope_revision": "scope"}
            async def refresh(adapter, reference, *, pending, final_attempt):
                assert pending and not final_attempt
                return {**reference, "scope_revision": "rotated", "facts": ["private"]}
            monkeypatch.setattr(hosted_conversation, "_refresh", refresh)
            monkeypatch.setattr(hosted_conversation, "_thread_id", lambda reference: reference["scope_revision"])
            work = managed_work.DeliveryWork()
            with managed_work.scope((work,)):
                assert await value.queue.accept(msg)
            work.seal()
            await started(value)
            assert not work.done.done()
            assert value.inputs[0].source.thread_id == "rotated"
            assert "private" not in json.dumps(value.queue.rows)
            assert value.inputs[0].metadata["inkbox_reply_route"]["thread_id"] is None
            gate.set()
            await settle(value.queue)
            assert await asyncio.wait_for(work.done, 1)
            assert not value.queue._managed_turns
        finally:
            gate.set()
            await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("failure, attempts", [("conflict", 1), ("transient", 6)])
def test_failed_admission_is_bounded_and_releases_following_input(factory, tmp_path, failure, attempts, caplog):
    from inkbox_plugin.native_envelope import AdmissionConflict

    async def run():
        value = await harness(factory, tmp_path)
        handle = value.adapter.handle_message
        calls = []

        async def fail_first(event):
            if event.message_id == uid(1):
                calls.append(event.message_id)
                if failure == "conflict":
                    raise AdmissionConflict("input changed")
                raise TimeoutError
            await handle(event)

        value.adapter.handle_message = fail_first
        await value.queue.accept(receipt(1, media=True))
        await value.queue.accept(receipt(2))
        await settle(value.queue)
        row = json.loads(next(value.queue.root.glob("*.json")).read_text())
        first, second = row["turns"]
        assert first["state"] == "quarantined"
        assert first["admission_failures"] == len(calls) == attempts
        assert "Native admission stopped" in caplog.text
        assert first["error_code"] == "native_dispatch_failed"
        assert second["state"] == "done"
        assert len(value.inputs) == 1
        await value.queue.close()
    asyncio.run(run())


def test_parked_profile_retry_deadline_survives_restart(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path)
        value.queue.retry_delay = .4
        parked = asyncio.Event()

        async def refuse(event):
            parked.set()
            raise TimeoutError

        value.adapter.handle_message = refuse
        await value.queue.accept(receipt(1, media=True))
        await asyncio.wait_for(parked.wait(), timeout=1)
        await asyncio.sleep(.02)
        await value.queue.close()
        row = json.loads(next(value.queue.root.glob("*.json")).read_text())
        assert row["turns"][0]["admission_retry_at"] > 0
        recovered = await harness(factory, tmp_path)
        await asyncio.sleep(.02)
        assert not recovered.inputs
        await settle(recovered.queue)
        assert len(recovered.inputs) == 1
        await recovered.queue.close()
    asyncio.run(run())


def test_parked_profile_recovers_after_three_refusals(factory, tmp_path):
    async def run():
        value = await harness(factory, tmp_path)
        handle = value.adapter.handle_message
        attempts = 0

        async def parked(event):
            nonlocal attempts
            attempts += 1
            if attempts <= 3:
                raise RuntimeError("runtime_draining")
            await handle(event)

        value.adapter.handle_message = parked
        await value.queue.accept(receipt(1, media=True))
        await settle(value.queue)
        assert attempts == 4 and len(value.inputs) == 1
        assert next(iter(value.queue.rows.values()))["turns"][0]["state"] == "done"
        await value.queue.close()
    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["recover", "exhaust", "denied"])
def test_pending_context_retry_is_bounded_and_ordered(factory, tmp_path, monkeypatch, outcome):
    from inkbox_plugin import hosted_conversation as hosted

    async def run():
        value = await harness(factory, tmp_path)
        attempts = []

        async def refresh(adapter, event, *, final_attempt):
            attempts.append(event.message_id)
            if event.message_id == uid(1):
                assert final_attempt == (len(attempts) == 2)
                if outcome == "denied":
                    raise hosted.ContextUnavailable()
                if outcome == "exhaust" or len(attempts) < 2:
                    raise hosted.ContextRetryable()
            return False

        monkeypatch.setattr(hosted, "refresh_pending", refresh)
        await value.queue.accept(receipt(1, media=True))
        await value.queue.accept(receipt(2))
        await settle(value.queue)
        first, second = next(iter(value.queue.rows.values()))["turns"]
        assert attempts == [uid(1)] * (1 if outcome == "denied" else 2) + [uid(2)]
        assert [event.message_id for event in value.inputs] == ([uid(1), uid(2)] if outcome == "recover" else [uid(2)])
        assert second["state"] == "done"
        if outcome != "recover":
            assert first["state"] == "cancelled" and first["fenced"]
        await value.queue.close()
    asyncio.run(run())


def test_context_retry_budget_survives_restart(factory, tmp_path, monkeypatch):
    from inkbox_plugin import hosted_conversation as hosted

    async def run():
        value = await harness(factory, tmp_path)
        value.queue.retry_delay = .3
        failed = asyncio.Event()
        attempts = []

        async def refresh(adapter, event, *, final_attempt):
            attempts.append(event.message_id)
            failed.set()
            raise hosted.ContextRetryable()

        monkeypatch.setattr(hosted, "refresh_pending", refresh)
        await value.queue.accept(receipt(1, media=True))
        await asyncio.wait_for(failed.wait(), 1)
        await value.queue.close()
        recovered = await harness(factory, tmp_path)
        await asyncio.sleep(.02)
        assert len(attempts) == 1
        await settle(recovered.queue)
        assert len(attempts) == 2 and not recovered.inputs
        await recovered.queue.close()
    asyncio.run(run())


def test_stop_interrupts_context_backoff(factory, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from inkbox_plugin import hosted_conversation as hosted

    async def run():
        value = await harness(factory, tmp_path)
        value.queue.retry_delay = 60
        value.queue._forward_control = AsyncMock()
        refresh = AsyncMock(side_effect=[hosted.ContextRetryable(), False])
        monkeypatch.setattr(hosted, "refresh_pending", refresh)
        try:
            await value.queue.accept(receipt(1, media=True))
            await asyncio.wait_for(wait_for_retry(value.queue), 1)
            stop = receipt(2)
            stop.metadata["inkbox_reply_route"]["raw_text"] = stop.text = "/stop"
            await value.queue.accept(stop)
            await value.queue.accept(receipt(3, media=True))
            await asyncio.wait_for(settle(value.queue), 1)
            assert [event.message_id for event in value.inputs] == [uid(3)]
            assert refresh.await_count == 2
        finally:
            await value.queue.close()

    async def wait_for_retry(queue):
        while not next(iter(queue.rows.values()))["turns"][0].get("admission_retry_at"):
            await asyncio.sleep(.01)

    asyncio.run(run())


def test_successful_context_refresh_resets_budget_before_admission_retry(factory, tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from inkbox_plugin import hosted_conversation as hosted

    async def run():
        value = await harness(factory, tmp_path)
        refresh = AsyncMock(side_effect=[hosted.ContextRetryable(), False, hosted.ContextRetryable(), False])
        monkeypatch.setattr(hosted, "refresh_pending", refresh)
        handle = value.adapter.handle_message

        async def refuse_once(event):
            value.adapter.handle_message = handle
            raise TimeoutError

        value.adapter.handle_message = refuse_once
        try:
            await value.queue.accept(receipt(1, media=True))
            await settle(value.queue)
            assert [call.kwargs["final_attempt"] for call in refresh.await_args_list] == [False, True, False, True]
            assert [event.message_id for event in value.inputs] == [uid(1)]
        finally:
            await value.queue.close()

    asyncio.run(run())
