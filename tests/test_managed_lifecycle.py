import asyncio
from types import SimpleNamespace

from inkbox_plugin.managed_lifecycle import status


def test_idle_daemon_and_future_jobs_are_not_active():
    adapter = SimpleNamespace(is_connected=True)
    assert status(adapter) == {"ready": True, "active": 0, "unknown": False, "unsettled": 0, "review_required": 0}


def test_conversation_quarantine_does_not_disable_transport():
    receiver = SimpleNamespace(tasks={}, outbound=set(), rows={"contact": {"turns": [{"state": "uncertain"}]}})
    adapter = SimpleNamespace(is_connected=True, _native_turns=receiver)
    assert status(adapter) == {"ready": True, "active": 0, "unknown": True, "unsettled": 0, "review_required": 0,
                               "unknown_reasons": ["native_turn"]}
    adapter._managed_draining = True
    assert not status(adapter)["ready"]


def test_unknown_reasons_are_independent_and_clear_on_recovery():
    from inkbox_plugin.adapter import InkboxAdapter

    inbox = SimpleNamespace(summary=lambda: dict(pending=0, active=0, unsettled=0, review_required=0),
                            latest_failure=lambda: None, last_completed_unix_ms=lambda: 0)
    receiver = SimpleNamespace(inbox=inbox, tasks=[SimpleNamespace(done=lambda: True)])
    turn = {"state": "submitting", "text": "private text"}
    companion = SimpleNamespace(tasks={}, outbound=set(), rows={"private id": turn})
    chat = SimpleNamespace(activity=lambda: {"active": 0, "unknown": True}, last_completed_unix_ms=lambda: 0)
    adapter = SimpleNamespace(is_connected=True, _managed_receiver=receiver, _companion=companion,
                              _managed_chat=SimpleNamespace(journal=chat))
    result = InkboxAdapter.managed_status(adapter)
    assert result["unknown"] and result["unknown_reasons"] == ["inbox_loop_stopped", "companion_turn", "chat_children"]
    receiver.tasks.clear()
    turn["fenced"] = True
    assert InkboxAdapter.managed_status(adapter)["unknown_reasons"] == ["chat_children"]
    chat.activity = lambda: {"active": 0, "unknown": False}
    result = InkboxAdapter.managed_status(adapter)
    assert not result["unknown"] and "unknown_reasons" not in result


def test_ingress_and_delivery_remain_active_until_finished():
    async def scenario():
        gate = asyncio.Event()
        task = asyncio.create_task(gate.wait())
        receiver = SimpleNamespace(tasks={}, outbound={task}, rows={})
        adapter = SimpleNamespace(is_connected=True, _managed_ingress=1, _companion=receiver)
        assert status(adapter)["active"] == 2
        gate.set()
        await task
        adapter._managed_ingress = 0
        assert status(adapter)["active"] == 0
    asyncio.run(scenario())


def test_fenced_or_previous_boot_unknown_does_not_pin_unrelated_work(monkeypatch):
    from inkbox_plugin import managed_inbox
    monkeypatch.setattr(managed_inbox, 'boot_id', lambda: 'current-boot')
    turn = {'state': 'uncertain', 'execution_boot_id': 'old-boot'}
    receiver = SimpleNamespace(tasks={}, outbound=set(), rows={'contact': {'turns': [turn]}})
    adapter = SimpleNamespace(is_connected=True, _native_turns=receiver)
    assert status(adapter)['unknown'] is False
    assert turn['state'] == 'uncertain'
    turn['execution_boot_id'] = 'current-boot'
    assert status(adapter)['unknown'] is True
    turn['fenced'] = True
    assert status(adapter)['unknown'] is False


def test_plain_turn_refusal_is_published_when_newest():
    receiver = SimpleNamespace(tasks={}, outbound=set(), rows={"contact": {"turns": [
        {"state": "failed", "error_code": "model_auth_failed", "rejected_unix_ms": 10, "fenced": True}]}})
    adapter = SimpleNamespace(is_connected=True, _native_turns=receiver,
                              _ordinary_delivery_failure={"event_id": None, "code": "model_quota_exceeded", "finished_unix_ms": 20})
    assert status(adapter)["last_delivery_failure"]["code"] == "model_quota_exceeded"
    adapter._ordinary_delivery_failure["finished_unix_ms"] = 5
    assert status(adapter)["last_delivery_failure"]["code"] == "model_auth_failed"


def test_later_successful_turn_clears_the_failure_and_a_later_failure_shows():
    adapter = SimpleNamespace(is_connected=True,
                              _ordinary_delivery_failure={"event_id": None, "code": "model_quota_exceeded", "finished_unix_ms": 20})
    adapter._last_turn_success_unix_ms = 30
    assert "last_delivery_failure" not in status(adapter)
    adapter._last_turn_success_unix_ms = 10
    assert status(adapter)["last_delivery_failure"]["code"] == "model_quota_exceeded"


def test_a_sender_rejection_is_not_cleared_by_a_later_success():
    receiver = SimpleNamespace(tasks={}, outbound=set(), rows={"contact": {"turns": [
        {"state": "failed", "error_code": "native_sender_not_authorized", "rejected_unix_ms": 10, "fenced": True}]}})
    adapter = SimpleNamespace(is_connected=True, _native_turns=receiver, _last_turn_success_unix_ms=30)
    assert status(adapter)["last_delivery_failure"]["code"] == "native_sender_not_authorized"


def test_turn_outcomes_survive_a_restart(tmp_path):
    from inkbox_plugin.adapter import InkboxAdapter, _load_turn_outcomes

    path = tmp_path / "inkbox_turn_outcomes.json"
    assert _load_turn_outcomes(path) == (0, None)
    adapter = object.__new__(InkboxAdapter)
    adapter._managed_receiver, adapter._turn_outcomes_path = object(), path
    adapter._ordinary_delivery_failure = {"event_id": None, "code": "model_quota_exceeded", "finished_unix_ms": 20}
    adapter._last_turn_success_unix_ms = 30
    adapter._save_turn_outcomes()
    success, failure = _load_turn_outcomes(path)
    assert (success, failure["code"]) == (30, "model_quota_exceeded")
    # The cleared warning stays cleared, and a refusal newer than the last success still shows.
    assert "last_delivery_failure" not in status(SimpleNamespace(
        is_connected=True, _last_turn_success_unix_ms=success, _ordinary_delivery_failure=failure))
    restarted = SimpleNamespace(is_connected=True, _last_turn_success_unix_ms=10, _ordinary_delivery_failure=failure)
    assert status(restarted)["last_delivery_failure"]["code"] == "model_quota_exceeded"
    path.write_text("not json")
    assert _load_turn_outcomes(path) == (0, None)


def test_only_a_turn_without_a_failure_code_counts_as_success(monkeypatch):
    from inkbox_plugin import adapter as adapter_module
    from inkbox_plugin.adapter import InkboxAdapter

    adapter = object.__new__(InkboxAdapter)
    adapter._running = True
    adapter._companion = adapter._native_turns = None
    adapter._hosted_call_processing_data = lambda _event: None
    monkeypatch.setattr("inkbox_plugin.native_envelope.route_for", lambda *_args: None)
    clock = iter([1.0, 2.0, 3.0, 4.0])
    monkeypatch.setattr(adapter_module.time, "time", lambda: next(clock))

    def event(code=None):
        value = SimpleNamespace(source=SimpleNamespace(chat_id="email:thread"), message_id="m", raw_message={}, metadata={})
        if code:
            value._inkbox_failure_code = code
        return value

    async def scenario():
        # The refused turn's apology was delivered, so the host reports success.
        await adapter.on_processing_complete(event("model_quota_exceeded"), "success")
        assert status_of(adapter)["code"] == "model_quota_exceeded"
        await adapter.on_processing_complete(event(), "success")
        assert status_of(adapter) is None
        await adapter.on_processing_complete(event("model_auth_failed"), "failure")
        assert status_of(adapter)["code"] == "model_auth_failed"

    def status_of(value):
        return status(value).get("last_delivery_failure")

    asyncio.run(scenario())
