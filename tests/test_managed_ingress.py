import asyncio
from types import SimpleNamespace
from uuid import uuid4

from aiohttp import web

from inkbox_plugin.managed_ingress import ManagedIngress
from inkbox_plugin.managed_work import spawn


def envelope(activation):
    event = 'evt_' + 'a' * 64
    return {'id': event, 'event_type': 'message.received', 'data': {}, 'hosted_delivery': {
        'version': 1, 'activation_id': activation, 'event_id': event, 'starts_agent': True,
    }}


def test_receipt_waits_for_background_native_admission(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    async def scenario():
        admitted, release = asyncio.Event(), asyncio.Event()
        async def native_admit():
            admitted.set()
            await release.wait()
        async def route(*_):
            spawn(native_admit())
            return web.Response(status=200)
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example', _route_inkbox_event=route)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        try:
            receiver.inbox.accept(envelope(activation))
            receiver.start()
            await asyncio.wait_for(admitted.wait(), 2)
            assert receiver.inbox.summary()['active'] == 1
            release.set()
            for _ in range(10):
                await asyncio.sleep(0)
            assert receiver.inbox.accept(envelope(activation))['state'] == 'completed'
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_failed_native_admission_is_not_reported_as_complete(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    async def scenario():
        async def native_admit():
            raise RuntimeError('Synthetic admission failure')
        async def route(*_):
            spawn(native_admit())
            return web.Response(status=200)
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example', _route_inkbox_event=route)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        try:
            receiver.inbox.accept(envelope(activation))
            receiver.start()
            for _ in range(10):
                await asyncio.sleep(0)
            assert receiver.inbox.accept(envelope(activation))['state'] == 'unknown'
            assert receiver.inbox.claim() is None
        finally:
            await receiver.close()
    asyncio.run(scenario())


async def _cancelled_progress_indicator_does_not_fail_delivery():
    from inkbox_plugin.managed_work import DeliveryWork, background, scope, spawn

    work = DeliveryWork()
    async def progress():
        # Even descendants of the progress task must not inherit delivery ownership.
        await spawn(asyncio.sleep(60))
    with scope((work,)):
        task = background(progress())
    await asyncio.sleep(0)
    work.seal()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert await work.done


def test_cancelled_progress_indicator_does_not_fail_delivery():
    asyncio.run(_cancelled_progress_indicator_does_not_fail_delivery())


def test_hosted_legacy_subscription_is_ignored_only_after_signature_check(monkeypatch):
    import json
    from unittest.mock import AsyncMock
    import inkbox_plugin.adapter as module
    monkeypatch.setenv('INKBOX_HOSTED_ACTIVATION_ID', str(uuid4()))
    async def scenario():
        adapter = object.__new__(module.InkboxAdapter)
        adapter._require_signature = False
        adapter._provider_secret = lambda _: 'synthetic'
        adapter._route_inkbox_event = AsyncMock()
        provider = SimpleNamespace(name='inkbox', verify=lambda **_: True)
        monkeypatch.setattr(module, 'match_provider', lambda _: provider)
        request = SimpleNamespace(read=AsyncMock(return_value=b'{"event_type":"message.received"}'), headers={}, url='https://receiver.example.test/webhook')
        response = await adapter._accept_webhook(request)
        assert json.loads(response.body)['ignored'] == 'managed-delivery-required'
        adapter._route_inkbox_event.assert_not_awaited()
        provider.verify = lambda **_: False
        assert (await adapter._accept_webhook(request)).status == 401
    asyncio.run(scenario())


def test_proven_pre_execution_denial_settles_without_replay_or_drain_pin(tmp_path, monkeypatch):
    from inkbox_plugin.managed_work import AdmissionRejected
    from inkbox_plugin.managed_lifecycle import status
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    async def scenario():
        calls = []
        async def native_admit():
            calls.append('denied')
            raise AdmissionRejected('native_sender_not_authorized')
        async def route(*_):
            spawn(native_admit())
            return web.Response(status=200)
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example',
            _route_inkbox_event=route, is_connected=True)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        adapter._managed_receiver = receiver
        try:
            value = envelope(activation)
            receiver.inbox.accept(value)
            receiver.start()
            for _ in range(20):
                await asyncio.sleep(0)
            assert receiver.inbox.summary() == {'pending': 0, 'active': 0, 'in_flight': 0, 'unsettled': 0, 'unknown': 0, 'review_required': 0}
            observation = status(adapter)
            assert observation['active'] == 0 and observation['unknown'] is False
            assert observation['last_delivery_failure']['code'] == 'native_sender_not_authorized'
            assert observation['last_delivery_failure']['event_id'] == value['id']
            assert receiver.inbox.accept(value)['state'] == 'unknown'
            assert receiver.inbox.claim() is None
            assert calls == ['denied']
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_classified_model_failure_settles_and_publishes_its_code(tmp_path, monkeypatch):
    from inkbox_plugin.managed_work import DeliveryFailed
    from inkbox_plugin.managed_lifecycle import status
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    async def scenario():
        async def turn():
            raise DeliveryFailed('model_quota_exceeded')
        async def route(*_):
            spawn(turn())
            return web.Response(status=200)
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example',
            _route_inkbox_event=route, is_connected=True)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        adapter._managed_receiver = receiver
        try:
            value = envelope(activation)
            receiver.inbox.accept(value)
            receiver.start()
            for _ in range(20):
                await asyncio.sleep(0)
            summary = receiver.inbox.summary()
            assert (summary['in_flight'], summary['unsettled'], summary['unknown']) == (0, 0, 0)
            observation = status(adapter)
            assert observation['unknown'] is False
            assert observation['last_delivery_failure']['code'] == 'model_quota_exceeded'
            assert receiver.inbox.claim() is None
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_unclassified_failure_is_reported_unsettled_not_unknown(tmp_path, monkeypatch):
    from inkbox_plugin.managed_lifecycle import status
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    async def scenario():
        async def turn():
            raise RuntimeError('turn ended without a classified cause')
        async def route(*_):
            spawn(turn())
            return web.Response(status=200)
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example',
            _route_inkbox_event=route, is_connected=True)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        adapter._managed_receiver = receiver
        try:
            receiver.inbox.accept(envelope(activation))
            receiver.start()
            for _ in range(20):
                await asyncio.sleep(0)
            observation = status(adapter)
            assert (observation['unknown'], observation['active']) == (False, 0)
            assert (observation['unsettled'], observation['review_required']) == (1, 0)
            assert 'last_delivery_failure' not in observation
        finally:
            await receiver.close()
    asyncio.run(scenario())


def _adapter_with_dedup():
    from inkbox_plugin.adapter import InkboxAdapter
    adapter = object.__new__(InkboxAdapter)
    adapter._seen_request_ids, adapter._inflight_request_ids = {}, {}
    adapter._base_url, adapter._identity_id = 'https://api.example.test', 'example'
    return adapter


async def _settle(receiver, event_id, predicate):
    for _ in range(400):
        await asyncio.sleep(0.01)
        if predicate():
            return
    raise AssertionError(f'delivery {event_id} did not settle: {receiver.inbox.diagnostics(event_id)}')


def test_pre_admission_failure_is_retried_then_settles_as_dispatch_failed(tmp_path, monkeypatch):
    from inkbox_plugin import managed_ingress
    from inkbox_plugin.managed_lifecycle import status
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(managed_ingress, 'RETRY_DELAYS', (0, 0, 0, 0))
    async def scenario():
        dedup = _adapter_with_dedup()
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example', is_connected=True,
                                  _dedup_begin=dedup._dedup_begin, _dedup_commit=dedup._dedup_commit,
                                  _dedup_rollback=dedup._dedup_rollback)
        calls = []
        async def handler():
            raise OSError('handler unavailable for sample@example.com')
        async def route(_kind, payload):
            key = 'imessage:sample'
            if adapter._dedup_begin(key):
                calls.append('duplicate')
                return web.Response(status=200, text='duplicate')
            calls.append('routed')
            spawn(handler(), admitted=lambda: False)
            adapter._dedup_commit(key)
            return web.Response(status=200)
        adapter._route_inkbox_event = route
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        adapter._managed_receiver = receiver
        value = envelope(activation)
        try:
            receiver.inbox.accept(value)
            receiver.start()
            await _settle(receiver, value['id'], lambda: receiver.inbox.summary()['unsettled'] == 0 and len(calls) >= 5)
            assert calls == ['routed'] * 5
            diagnostics = receiver.inbox.diagnostics(value['id'])
            assert diagnostics['attempt'] == 5 and diagnostics['admitted'] is False
            assert diagnostics['stage'] == 'handler' and diagnostics['http_status'] == 200
            assert diagnostics['error']['type'] == 'OSError'
            assert 'example.com' not in diagnostics['error']['message']
            assert status(adapter)['last_delivery_failure']['code'] == 'native_dispatch_failed'
            assert receiver.inbox.claim() is None
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_pre_admission_failure_waits_for_its_retry_delay(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    async def scenario():
        calls = []
        async def route(*_):
            calls.append('routed')
            raise ConnectionError('receiver not ready')
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example', _route_inkbox_event=route)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        value = envelope(activation)
        try:
            receiver.inbox.accept(value)
            receiver.start()
            await _settle(receiver, value['id'], lambda: receiver.inbox.diagnostics(value['id']) is not None)
            await asyncio.sleep(0.3)
            assert calls == ['routed']
            assert receiver.inbox.summary()['pending'] == 1
            assert receiver.inbox.diagnostics(value['id'])['stage'] == 'route'
            assert receiver.inbox.claim() is None
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_post_admission_failure_stays_unknown(tmp_path, monkeypatch):
    from inkbox_plugin import managed_ingress
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(managed_ingress, 'RETRY_DELAYS', (0, 0, 0, 0))
    async def scenario():
        calls = []
        async def turn():
            raise RuntimeError('model call failed')
        async def route(*_):
            calls.append('routed')
            spawn(turn(), admitted=lambda: True)
            return web.Response(status=200)
        adapter = SimpleNamespace(_base_url='https://api.example.test', _identity_id='example',
                                  _route_inkbox_event=route, is_connected=True)
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        value = envelope(activation)
        try:
            receiver.inbox.accept(value)
            receiver.start()
            await _settle(receiver, value['id'], lambda: receiver.inbox.diagnostics(value['id']) is not None)
            await asyncio.sleep(0.05)
            assert calls == ['routed']
            assert receiver.inbox.accept(value)['state'] == 'unknown'
            diagnostics = receiver.inbox.diagnostics(value['id'])
            assert (diagnostics['admitted'], diagnostics['attempt'], diagnostics['error']['type']) == (True, 1, 'RuntimeError')
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_receiver_starting_is_retried_not_answered_as_duplicate(tmp_path, monkeypatch):
    from inkbox_plugin import managed_ingress
    from inkbox_plugin.transcription import receiver_starting
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(managed_ingress, 'RETRY_DELAYS', (0, 0, 0, 0))
    async def scenario():
        adapter = _adapter_with_dedup()
        adapter._native_turns = None
        adapter._voice_note_waiting = lambda _: False
        responses = [receiver_starting('Native iMessage receiver is not ready'), web.Response(status=200, text='ok')]
        seen = []
        async def once(_envelope):
            seen.append('handled')
            return responses.pop(0)
        adapter._on_imessage_received_once = once
        async def route(_kind, payload):
            response = await adapter._on_imessage_received(payload)
            seen.append(response.text)
            return response
        adapter._route_inkbox_event = route
        activation = str(uuid4())
        receiver = ManagedIngress(adapter, activation)
        value = {**envelope(activation), 'event_type': 'imessage.received', 'data': {'message': {'id': 'sample-message'}}}
        try:
            receiver.inbox.accept(value)
            receiver.start()
            await _settle(receiver, value['id'], lambda: receiver.inbox.summary()['unsettled'] == 0 and not responses)
            assert seen == ['handled', 'Native iMessage receiver is not ready', 'handled', 'ok']
            assert receiver.inbox.accept(value)['state'] == 'completed'
            assert receiver.inbox.diagnostics(value['id'])['http_status'] == 503
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_imessage_route_does_not_commit_a_receiver_starting_refusal():
    from inkbox_plugin.transcription import receiver_starting
    async def scenario():
        adapter = _adapter_with_dedup()
        adapter._native_turns = None
        adapter._voice_note_waiting = lambda _: False
        responses = [receiver_starting('Native iMessage receiver is not ready'), web.Response(status=200, text='ok')]
        async def once(_envelope):
            return responses.pop(0)
        adapter._on_imessage_received_once = once
        value = {'event_type': 'imessage.received', 'data': {'message': {'id': 'sample-message'}}}
        assert (await adapter._on_imessage_received(value)).status == 503
        assert (await adapter._on_imessage_received(value)).text == 'ok'
        assert (await adapter._on_imessage_received(value)).text == 'duplicate'
    asyncio.run(scenario())


def test_enqueued_turn_reports_host_admission_to_its_delivery():
    from inkbox_plugin.managed_work import DeliveryWork, scope
    async def scenario():
        adapter = _adapter_with_dedup()
        adapter._background_tasks = set()
        adapter._prepare_conversation_event = lambda _event: True
        async def handle(event):
            event._gateway_accepted = event.message_id == 'accepted'
            raise RuntimeError('host failure')
        adapter.handle_message = handle
        outcomes = {}
        for message_id in ('accepted', 'refused'):
            work = DeliveryWork()
            event = SimpleNamespace(metadata={}, raw_message={}, message_id=message_id,
                                    source=SimpleNamespace(chat_type='dm', chat_id='sample'))
            with scope((work,)):
                task = await adapter._enqueue(event)
            work.seal()
            await asyncio.gather(task, return_exceptions=True)
            assert await work.done is False
            outcomes[message_id] = work.admitted
        assert outcomes == {'accepted': True, 'refused': False}
    asyncio.run(scenario())


def test_sms_consent_is_settled_without_retry_or_health_failure(tmp_path, monkeypatch):
    from inkbox_plugin.managed_inbox import FAILURE_CODES
    from inkbox_plugin.adapter import _sms_send_failure
    from inkbox_plugin.native_envelope import complete, delivery_callback, _wait_for_delivery
    from inkbox_plugin.managed_lifecycle import status

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def scenario():
        calls = []

        async def turn():
            event = SimpleNamespace(_inkbox_producer_execution=True, metadata={},
                                    _inkbox_conversation_finished=asyncio.get_running_loop().create_future())
            error = Exception("synthetic refusal")
            error.status_code = 403
            error.detail = {"detail": {"error": "recipient_not_opted_in"}}
            refusal = _sms_send_failure(error, to_number="+15555550101")
            delivery_callback(event, calls.append)(refusal)
            await complete(adapter, event, "failure")
            await _wait_for_delivery(event, event._inkbox_conversation_finished)

        async def route(*_):
            spawn(turn())
            return web.Response(status=200)

        async def done(*_):
            pass

        adapter = SimpleNamespace(_base_url="https://api.example.test", _identity_id="example",
                                  _route_inkbox_event=route, is_connected=True, on_processing_complete=done)
        activation = str(uuid4())
        receiver = adapter._managed_receiver = ManagedIngress(adapter, activation)
        try:
            value = envelope(activation)
            value["event_type"] = "text.received"
            receiver.inbox.accept(value)
            receiver.start()
            for _ in range(20):
                await asyncio.sleep(0)
            assert len(calls) == 1 and calls[0].raw_response["inkbox_no_retry"]
            assert receiver.inbox.accept(value)["state"] == "unknown"
            assert receiver.inbox.claim() is None
            supported = "recipient_not_opted_in" in FAILURE_CODES
            assert receiver.inbox.summary()["unsettled"] == (0 if supported else 1)
            assert "last_delivery_failure" not in status(adapter)
            code, = receiver.inbox.db.execute("SELECT failure_code FROM deliveries").fetchone()
            assert code == ("recipient_not_opted_in" if supported else None)
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_sms_consent_does_not_mask_mixed_delivery_or_interruption(monkeypatch):
    from unittest.mock import AsyncMock
    import pytest
    from inkbox_plugin import native_envelope
    from inkbox_plugin.managed_work import DeliveryFailed

    async def scenario():
        adapter = SimpleNamespace(on_processing_complete=AsyncMock())
        refusal = SimpleNamespace(success=False, raw_response={
            "platform": "inkbox", "mode": "sms", "status_code": 403,
            "inkbox_no_retry": True, "error_code": "recipient_opted_out",
        })
        for case in ("mixed", "interrupted", "model", "context"):
            finished = asyncio.get_running_loop().create_future()
            event = SimpleNamespace(_inkbox_producer_execution=True, _inkbox_conversation_finished=finished,
                                    metadata={"inkbox_interrupted": case == "interrupted"},
                                    _inkbox_context_unavailable=case == "context")
            record = native_envelope.delivery_callback(event, lambda result: None)
            record(refusal)
            if case == "mixed":
                record(SimpleNamespace(success=False))
            monkeypatch.setattr(native_envelope, "_model_failure",
                                lambda *_args, cause=case: "model_auth_failed" if cause == "model" else None)
            await native_envelope.complete(adapter, event, "failure")
            if case == "context":
                with pytest.raises(DeliveryFailed, match="native_dispatch_failed"):
                    await native_envelope._wait_for_delivery(event, finished)
            else:
                with pytest.raises(RuntimeError, match="Conversation turn did not complete"):
                    await native_envelope._wait_for_delivery(event, finished)
    asyncio.run(scenario())
