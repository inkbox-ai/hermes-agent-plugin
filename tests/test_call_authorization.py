"""Inbound calls honor INKBOX_ALLOWED_USERS through Hermes's own authorization."""
import asyncio
import json
import os
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pkg = types.ModuleType("inkbox_plugin")
pkg.__path__ = [str(ROOT)]
sys.modules.setdefault("inkbox_plugin", pkg)

from inkbox_plugin import adapter as adapter_mod
from inkbox_plugin.adapter import InkboxAdapter
from inkbox_plugin.realtime import RealtimeCallMeta, RealtimeConfig

ALLOWED_PHONE = "+15555550101"
OTHER_PHONE = "+15555550199"


def host_check(source):
    # Same order as Hermes: allow-all flag, adapter-verified role, then user_id in the allowlist.
    if os.getenv("INKBOX_ALLOW_ALL_USERS", "").lower() in {"true", "1", "yes"}:
        return True
    if getattr(source, "role_authorized", False) is True:
        return True
    allowed = {item.strip() for item in os.getenv("INKBOX_ALLOWED_USERS", "").split(",") if item.strip()}
    return source.user_id in allowed


class Stop(Exception):
    pass


class FakeWebSocket:
    prepared = []

    def __init__(self):
        self.headers = {}
        self.closed = False

    async def prepare(self, _request):
        FakeWebSocket.prepared.append(self)
        raise Stop()

    async def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def fake_web(monkeypatch):
    FakeWebSocket.prepared = []
    monkeypatch.setattr(adapter_mod, "web", types.SimpleNamespace(
        Response=lambda **kwargs: types.SimpleNamespace(**kwargs),
        json_response=lambda body: types.SimpleNamespace(status=200, body=body),
        WebSocketResponse=FakeWebSocket,
    ))
    monkeypatch.delenv("INKBOX_ALLOW_ALL_USERS", raising=False)
    monkeypatch.delenv("INKBOX_ALLOWED_USERS", raising=False)


def _adapter(monkeypatch, *, realtime, contact=None, direction="inbound", remote=OTHER_PHONE, check=host_check):
    bridges, enqueued = [], []

    class FakeBridge:
        async def run(self, **_kwargs):
            return None

        async def close(self):
            return None

    async def open_bridge(*, config, meta):
        bridges.append(meta)
        return FakeBridge()

    monkeypatch.setattr(adapter_mod, "open_inkbox_realtime_bridge", open_bridge)
    adapter = object.__new__(InkboxAdapter)
    adapter.platform = types.SimpleNamespace(value="inkbox")
    adapter.config = types.SimpleNamespace(extra={})
    adapter._contact_memories_enabled = True
    adapter._require_signature = False
    adapter._call_ws_meta = {}
    adapter._inkbox = types.SimpleNamespace(
        calls=types.SimpleNamespace(get=lambda _call_id: types.SimpleNamespace(direction=direction, remote_phone_number=remote)),
        get_identity=lambda _handle: types.SimpleNamespace(),
    )
    adapter._identity_handle = "agent"
    adapter._realtime_config = RealtimeConfig(enabled=realtime, api_key="test")
    adapter._active_call_ws = {}
    adapter._last_inbound_modality = {}
    adapter._voice_recently_closed = {}
    adapter.gateway_runner = types.SimpleNamespace(_is_user_authorized=check)

    async def resolve_contact(**_kwargs):
        return contact

    async def enqueue(event):
        enqueued.append(event)

    adapter._resolve_contact_full = resolve_contact
    adapter._enqueue = enqueue
    return adapter, bridges, enqueued


def _call(adapter, remote=OTHER_PHONE):
    request = types.SimpleNamespace(query={"call_id": "call-1"},
                                    headers={"x-call-context": json.dumps({"call_id": "call-1", "remote_phone_number": remote})})
    try:
        response = asyncio.run(adapter._handle_call_ws(request))
    except Stop:
        response = None
    # The realtime path reports its own errors, so being served shows as a prepared WebSocket.
    return "served" if FakeWebSocket.prepared else response


@pytest.mark.parametrize("realtime", [True, False])
def test_disallowed_inbound_caller_is_refused_before_anything_starts(monkeypatch, realtime):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, bridges, enqueued = _adapter(monkeypatch, realtime=realtime)
    response = _call(adapter)
    assert response.status == 403
    assert (bridges, enqueued, FakeWebSocket.prepared) == ([], [], [])
    assert adapter._active_call_ws == {} and adapter._last_inbound_modality == {}


@pytest.mark.parametrize("realtime", [True, False])
def test_allowed_inbound_caller_is_served(monkeypatch, realtime):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, bridges, _ = _adapter(monkeypatch, realtime=realtime, remote=ALLOWED_PHONE)
    result = _call(adapter, ALLOWED_PHONE)
    assert result == "served" and len(FakeWebSocket.prepared) == 1
    assert len(bridges) == (1 if realtime else 0)


def test_allowlisted_phone_admits_a_caller_known_as_a_contact(monkeypatch):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    contact = {"id": "contact-1", "name": "Sample", "emails": [], "phones": [ALLOWED_PHONE]}
    adapter, bridges, _ = _adapter(monkeypatch, realtime=True, contact=contact, remote=ALLOWED_PHONE)
    assert _call(adapter, ALLOWED_PHONE) == "served"
    assert bridges[0].contact_id == "contact-1"


def test_allowlisted_contact_id_admits_the_caller(monkeypatch):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", "contact-1")
    contact = {"id": "contact-1", "name": "Sample", "emails": [], "phones": [OTHER_PHONE]}
    adapter, _, _ = _adapter(monkeypatch, realtime=False, contact=contact)
    assert _call(adapter) == "served"


@pytest.mark.parametrize("realtime", [True, False])
def test_outbound_call_is_served_even_when_the_callee_is_not_allowed(monkeypatch, realtime):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, _, _ = _adapter(monkeypatch, realtime=realtime, direction="outbound")
    assert _call(adapter) == "served"


@pytest.mark.parametrize("allow_all", [True, False])
def test_allow_all_or_no_allowlist_serves_every_caller(monkeypatch, allow_all):
    checked = []

    def deny_everyone(source):
        checked.append(source)
        return host_check(source)

    if allow_all:
        monkeypatch.setenv("INKBOX_ALLOW_ALL_USERS", "true")
        monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, _, _ = _adapter(monkeypatch, realtime=False, check=deny_everyone)
    assert _call(adapter) == "served"
    assert bool(checked) is allow_all


def test_unreachable_host_authorization_keeps_answering(monkeypatch):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, _, _ = _adapter(monkeypatch, realtime=False)
    adapter.gateway_runner = None
    adapter._message_handler = None
    assert _call(adapter) == "served"

    def broken(_source):
        raise RuntimeError("unavailable")

    FakeWebSocket.prepared = []
    adapter.gateway_runner = types.SimpleNamespace(_is_user_authorized=broken)
    assert _call(adapter) == "served"


def _meta(direction="inbound", remote=OTHER_PHONE, contact_id=None):
    return RealtimeCallMeta(call_id="call-1", contact_id=contact_id or remote, contact_name="Sample",
                            remote_phone_number=remote, direction=direction, agent_identity_handle="agent")


@pytest.mark.parametrize(("meta", "allowed"), [
    (_meta(), False),
    (_meta(remote=ALLOWED_PHONE), True),
    (_meta(contact_id="contact-1", remote=ALLOWED_PHONE), True),
    (_meta(direction="outbound"), True),
])
def test_agent_consult_requires_an_allowed_caller(monkeypatch, meta, allowed):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, _, _ = _adapter(monkeypatch, realtime=True)
    spawned = []

    async def fake_exec(*args, **_kwargs):
        spawned.append(args)
        raise FileNotFoundError()

    monkeypatch.setattr(adapter_mod.asyncio, "create_subprocess_exec", fake_exec)
    reply = asyncio.run(adapter._realtime_agent_consult(meta, "What is on my calendar?", []))
    assert bool(spawned) is allowed
    if not allowed:
        assert reply == "You can't look that up for this caller. Apologize briefly and end the call."


@pytest.mark.parametrize(("remote", "action"), [(OTHER_PHONE, "reject"), (ALLOWED_PHONE, "answer")])
def test_incoming_call_webhook_rejects_a_disallowed_caller(monkeypatch, remote, action):
    monkeypatch.setenv("INKBOX_ALLOWED_USERS", ALLOWED_PHONE)
    adapter, _, _ = _adapter(monkeypatch, realtime=False)
    adapter._public_host = "agent.example"
    adapter._ws_path = "/phone/media/ws"
    response = asyncio.run(adapter._on_incoming_call({"id": "call-1", "remote_phone_number": remote}))
    assert response.body["action"] == action
    assert (hash("call-1") in adapter._call_ws_meta) is (action == "answer")


def test_incoming_call_webhook_answers_everyone_without_an_allowlist(monkeypatch):
    adapter, _, _ = _adapter(monkeypatch, realtime=False)
    adapter._public_host = "agent.example"
    adapter._ws_path = "/phone/media/ws"
    response = asyncio.run(adapter._on_incoming_call({"id": "call-1", "remote_phone_number": OTHER_PHONE}))
    assert response.body["action"] == "answer"
