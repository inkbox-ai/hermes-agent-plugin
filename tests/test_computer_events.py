import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pkg = types.ModuleType("inkbox_plugin")
pkg.__path__ = [str(ROOT)]
sys.modules.setdefault("inkbox_plugin", pkg)

from inkbox_plugin import adapter as adapter_mod
from inkbox_plugin.adapter import COMPUTER_EVENT_DIRECTIVE, InkboxAdapter

COMPUTER_A = "3f1c2a8e-0000-4000-8000-00000000000a"
COMPUTER_B = "3f1c2a8e-0000-4000-8000-00000000000b"


class _FakeRequest:
    def __init__(self, body, *, request_id):
        self._body = body
        self.headers = {"X-Inkbox-Request-Id": request_id, "X-Inkbox-Signature": "sha256=unchecked"}
        self.url = "https://agent.example/webhook"

    async def read(self):
        return self._body


@pytest.fixture(autouse=True)
def fake_web(monkeypatch):
    monkeypatch.setattr(
        adapter_mod, "web",
        types.SimpleNamespace(Response=lambda **kwargs: types.SimpleNamespace(**kwargs)),
    )


def _adapter():
    adapter = object.__new__(InkboxAdapter)
    adapter._require_signature = False
    adapter._external_events_enabled = False
    adapter._seen_request_ids = {}
    adapter._inflight_request_ids = {}
    adapter.platform = "inkbox"
    adapter._enqueued = []

    async def _capture(event):
        adapter._enqueued.append(event)

    adapter._enqueue = _capture
    return adapter


def _body(event_type, computer_id, *, event_id, state, failure=None):
    data = {"computer_id": computer_id, "identity_id": "id-1", "agent_handle": "agent", "state": state}
    if failure:
        data["failure_category"] = failure
    return json.dumps({
        "id": event_id, "event_type": event_type, "timestamp": "2026-12-04T10:00:00Z", "data": data,
    }).encode()


def _deliver(adapter, body, request_id):
    return asyncio.run(adapter._handle_webhook(_FakeRequest(body, request_id=request_id)))


def test_computer_event_runs_a_turn_without_the_external_flag():
    adapter = _adapter()

    resp = _deliver(adapter, _body("computer.failed", COMPUTER_A, event_id="evt-1", state="failed",
                                   failure="disk_full"), "r-1")

    assert resp.status == 200
    [event] = adapter._enqueued
    assert event.internal is True
    assert event.source.chat_id == f"computer:{COMPUTER_A}"
    assert getattr(event.source, "thread_id", None) is None
    assert event.channel_prompt == COMPUTER_EVENT_DIRECTIVE
    assert event.text.splitlines() == [
        f"[inkbox:computer event=computer.failed computer={COMPUTER_A}]",
        "Event: computer.failed",
        f"Computer: {COMPUTER_A}",
        "State: failed",
        "Failure category: disk_full",
        "At: 2026-12-04T10:00:00Z",
    ]


def test_events_share_one_session_per_computer():
    adapter = _adapter()

    _deliver(adapter, _body("computer.started", COMPUTER_A, event_id="evt-1", state="running"), "r-1")
    _deliver(adapter, _body("computer.stopped", COMPUTER_A, event_id="evt-2", state="stopped"), "r-2")
    _deliver(adapter, _body("computer.started", COMPUTER_B, event_id="evt-3", state="running"), "r-3")

    chats = [event.source.chat_id for event in adapter._enqueued]
    assert chats == [f"computer:{COMPUTER_A}", f"computer:{COMPUTER_A}", f"computer:{COMPUTER_B}"]
    assert all(event.source.user_id == event.source.chat_id for event in adapter._enqueued)
    assert "Failure category" not in adapter._enqueued[0].text


def test_redelivered_event_runs_once():
    adapter = _adapter()
    body = _body("computer.deleted", COMPUTER_A, event_id="evt-1", state="deleted")

    _deliver(adapter, body, "r-1")
    assert _deliver(adapter, body, "r-2").text == "duplicate"
    assert len(adapter._enqueued) == 1


def test_event_without_computer_id_is_ignored():
    adapter = _adapter()

    resp = asyncio.run(adapter._route_inkbox_event(
        "computer.started", {"id": "evt-1", "event_type": "computer.started", "data": {}}))

    assert resp.text == "ignored"
    assert adapter._enqueued == []


def test_hosted_delivery_routes_to_the_computer_session():
    adapter = _adapter()
    envelope = json.loads(_body("computer.paused", COMPUTER_B, event_id="evt-1", state="paused"))

    asyncio.run(adapter._route_inkbox_event(envelope["event_type"], envelope))

    assert adapter._enqueued[0].source.chat_id == f"computer:{COMPUTER_B}"


def test_computer_session_reply_is_not_delivered():
    adapter = object.__new__(InkboxAdapter)
    adapter._home_channel = "sms:+15550100"

    result = asyncio.run(adapter.send(f"computer:{COMPUTER_A}", "Noted."))

    assert result.success is True
    assert result.message_id == "computer-event-noreply"
