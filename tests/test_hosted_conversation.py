"""Synthetic conversation turns. The native checks run with Hermes installed."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from inkbox_plugin import hosted_conversation as hosted

pytest.importorskip("inkbox.conversation")


def event(mode="ephemeral", channel="imessage"):
    history = [dict(id=f"prior-{i}", revision="1", at=f"2026-01-01T10:0{i}:00Z",
                    direction="inbound", speaker=name, text=text)
               for i, (name, text) in enumerate([("First", "Meet Friday?"), ("Second", "Three?"), ("Third", "Yes.")])]
    bundle = dict(version=1, mode=mode, channel=channel, organization_id="org", identity_id="identity",
                  activation_id=str(uuid4()), execution_id=str(uuid4()), scope_revision="scope",
                  conversation_id="thread", trigger_id="evt_" + "1" * 64, live_ids=["live"], history=history,
                  facts=["FACT"], memories=["MEMORY"], recent=[dict(channel="call", id="OTHER", at=history[0]["at"])],
                  truncated=False)
    return dict(id=bundle["trigger_id"], event_type="imessage.received", data={"message": {"id": "live", "conversation_id": "thread", "text": "Book?"}},
                hosted_delivery=dict(version=1, event_id=bundle["trigger_id"], activation_id=bundle["activation_id"],
                                     starts_agent=True, conversation=bundle))


def bindings(envelope):
    b = envelope["hosted_delivery"]["conversation"]
    return {key: b[key] for key in ("organization_id", "identity_id", "activation_id", "execution_id", "scope_revision")}


def test_execution_must_match_before_catalog_or_turn():
    envelope = event()
    for key in bindings(envelope):
        broker = AsyncMock()
        with pytest.raises(ValueError):
            asyncio.run(hosted.run_isolated(envelope, **{**bindings(envelope), key: "wrong"},
                                            broker=broker, run_turn=AsyncMock()))
        broker.assert_not_called()
    for kind in ("a2a.sent_task.updated", "schedule.fired", "inbound.received"):
        envelope["event_type"] = kind
        with pytest.raises(ValueError):
            asyncio.run(hosted.run_isolated(envelope, **bindings(envelope), broker=AsyncMock(), run_turn=AsyncMock()))


@pytest.mark.parametrize("kind,channel", [
    ("imessage.delivered", "imessage"),
    ("imessage.delivery_failed", "imessage"),
    ("imessage.reaction_received", "imessage"),
    ("message.bounced", "email"),
    ("message.failed", "email"),
    ("text.delivery_failed", "sms"),
    ("slack.message_send_failed", "slack"),
    ("whatsapp.delivery_failed", "whatsapp"),
])
def test_feedback_binds_original_message_before_tool_discovery(kind, channel):
    envelope = event(channel=channel)
    bundle = envelope["hosted_delivery"]["conversation"]
    bundle["history"] = []
    feedback = {"message_id": "live", "conversation_id": "thread"}
    if kind == "imessage.reaction_received":
        feedback.update(reaction_id="reaction", reactor="Alex", reaction="like")
    envelope.update(event_type=kind, data={"feedback": feedback})
    broker = AsyncMock(return_value={"tools": [{"name": "reply"}, {"name": "task_reply"}]})
    run_turn = AsyncMock()
    asyncio.run(hosted.run_isolated(envelope, **bindings(envelope), broker=broker, run_turn=run_turn))
    request = run_turn.await_args.args[0]
    assert request["live"] == {"id": envelope["id"], "event_type": kind, "data": envelope["data"]}
    assert request["tools"] == ["reply"]
    for patch in ({"live_ids": ["other"]}, {"conversation_id": "other"}, {"channel": "call"},
                  {"mode": "persistent"}, {"scope_revision": "other"}):
        mismatched = deepcopy(envelope)
        mismatched["hosted_delivery"]["conversation"].update(patch)
        with pytest.raises(ValueError):
            asyncio.run(hosted.run_isolated(mismatched, **bindings(envelope), broker=broker, run_turn=run_turn))
    broker.assert_awaited_once()
    run_turn.assert_awaited_once()


def test_task_operations_are_bound_and_stable():
    envelope = event(channel="a2a")
    envelope.update(event_type="a2a.task.message", data={"task_id": "thread"})
    envelope["hosted_delivery"]["conversation"]["history"] = []
    broker = AsyncMock(return_value={"tools": [{"name": name} for name in (
        "task_reply", "task_read", "task_create", "reply", "mcp_extra", "schedule")]})

    async def run(request, invoke):
        assert request["tools"] == ["task_read", "task_reply"]
        for name, args in [("task_create", {}), ("task_read", {"task_id": "sibling"}), ("schedule", {})]:
            with pytest.raises(PermissionError):
                await invoke("call", name, args)
        await invoke("progress", "task_reply", {"task_id": "thread", "state": "working", "text": "Checking"})
    for _ in range(2):
        asyncio.run(hosted.run_isolated(envelope, **bindings(envelope), broker=broker, run_turn=run))
    assert broker.await_count == 4
    assert broker.await_args_list[1] == broker.await_args_list[3]


def test_isolated_limited_catalog_and_budget():
    envelope = event()
    broker = AsyncMock(return_value={"tools": [{"name": name} for name in (
        "history", "mcp_calendar", "schedule", "private_reply", "task_reply", "mcp", "contact_edit")]})

    async def run(request, invoke):
        assert request["tools"] == ["history", "mcp_calendar", "private_reply"]
        with pytest.raises(PermissionError):
            await invoke("bad", "schedule", {})
        assert "omitted" in request["context"]
        assert "Friday" not in request["context"]
        assert request["live"]["data"] == envelope["data"]
        await invoke("a", "mcp_calendar", {"query": "week"})
        assert broker.await_args.args[1:] == ("mcp", {"name": "mcp_calendar", "arguments": {"query": "week"}})
    asyncio.run(hosted.run_isolated(envelope, **bindings(envelope), broker=broker, run_turn=run, budget=1))


def test_native_reopen_recovery_and_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db_type = pytest.importorskip("hermes_state").SessionDB
    envelope = event()
    bundle = envelope["hosted_delivery"]["conversation"]
    prepared = hosted._prepare(bundle)
    sid = "inkbox-" + prepared["session_key"]
    db = db_type(db_path=tmp_path / "state.db")
    try:
        hosted._native_history(db, {**prepared, "history": prepared["history"][:1]})
    finally:
        db.close()
    monkeypatch.setattr("hermes_state.SessionDB", lambda: db_type(db_path=tmp_path / "state.db"))
    runs = []
    async def run(request, invoke):
        runs.append(request)
    for _ in range(2):
        asyncio.run(hosted.run_isolated(envelope, **bindings(envelope), broker=AsyncMock(return_value={"tools": []}),
                                        run_turn=run))
    db = db_type(db_path=tmp_path / "state.db")
    try:
        rows = db.get_messages_as_conversation(sid)
        assert [row["message_id"] for row in rows] == ["prior-0", "prior-1", "prior-2"]
        assert all(row["observed"] and row["role"] == "user" for row in rows)
        assert [json.loads(row["content"]) for row in rows] == bundle["history"]
        assert all(hint not in json.dumps(rows) for hint in ("FACT", "MEMORY", "OTHER", "Book?"))
        assert runs[0]["context"].count("Meet Friday?") == 1
        assert "OTHER" in runs[0]["context"] and "Book?" not in runs[0]["context"]
        bundle["scope_revision"] = "changed"
        assert not db.get_messages_as_conversation("inkbox-" + hosted._prepare(bundle)["session_key"])
    finally:
        db.close()


@pytest.mark.parametrize("known_count", [0, 1, 3])
def test_persistent_provider_copy_only(known_count, monkeypatch):
    middleware = pytest.importorskip("hermes_cli.middleware")
    plugins = pytest.importorskip("hermes_cli.plugins")
    manager = NS(_middleware={"llm_execution": [hosted.inject_context]})
    monkeypatch.setattr(plugins, "_delivery_manager", lambda: manager)
    envelope = event("persistent")
    bundle = envelope["hosted_delivery"]["conversation"]
    adapter = NS(_identity_id="identity", _managed_receiver=NS(inbox=NS(activation_id=bundle["activation_id"])))
    with hosted.delivery(adapter, envelope) as live:
        msg = NS(raw_message=live, source=NS(chat_type="dm"), metadata={})
        hosted.attach(adapter, msg)
    assert all(value not in json.dumps(vars(msg), default=str) for value in ("FACT", "OTHER", "MEMORY", "Friday"))
    rows = [{"role": "user", "message_id": item["id"], "content": item["text"]}
            for item in bundle["history"][:known_count]]
    wire = {"messages": [*rows, {"role": "user", "content": "Book?"}]}
    original = deepcopy(wire)
    def submit(turn="turn"):
        return middleware.run_llm_execution_middleware(wire, lambda request: request, session_id="session", turn_id=turn)
    refresh = AsyncMock(return_value=bundle)
    monkeypatch.setattr(hosted, "_refresh", refresh)

    async def run():
        async with hosted.model_turn(adapter, msg):
            hosted.begin_model_turn("session", turn_id="turn", conversation_history=rows)
            sent = await asyncio.to_thread(submit)
            text = json.dumps(sent)
            assert text.index("Friday") < text.index("Three?") < text.index("Yes.") < text.index("Book?")
            assert all(text.count(value) == 1 for value in ("Friday", "Three?", "Yes.", "FACT", "OTHER", "MEMORY", "Book?"))
            assert submit("other") == original
            async with hosted.model_turn(adapter, msg):
                assert await asyncio.to_thread(submit) == sent
        assert submit() == wire == original
    asyncio.run(run())
    assert refresh.await_count == 3


def test_active_session_only_and_confirmed_outbound():
    envelope = event("persistent")
    bundle = envelope["hosted_delivery"]["conversation"]
    first, echo, other = bundle["history"]
    echo["direction"] = "outbound"
    record = {"session_id": "active", "id": first["id"], "sent": {"content": echo["text"], "message_id": echo["id"]}}
    adapter = NS(_native_turns=NS(rows={"r": {"chat_id": "chat", "turns": [record]}}))
    msg = NS(source=NS(chat_id="chat"))
    rows = [{"role": "user", "message_id": first["id"], "content": "[inkbox:imessage]\n" + first["text"]},
            {"role": "assistant", "content": echo["text"]},
            {"role": "user", "message_id": other["id"], "content": "edited " + other["text"]}]
    for sid, expected in [("active", [other]), ("rotated", [echo, other])]:
        active = hosted._with_receipts(adapter, msg, sid, rows)
        assert hosted._prepare(bundle, known=hosted._known(bundle, active))["history"] == expected
    assert "message_id" not in rows[1]
    record["native_admission"] = {"receipt": {"session_id": record.pop("session_id")}}
    assert hosted._with_receipts(adapter, msg, "active", rows)[1]["message_id"] == echo["id"]
    retired = {first["id"]}
    hosted._with_receipts(adapter, msg, "active", [], retired=retired)
    assert retired == {first["id"], echo["id"]}


def test_managed_inbox_reopen_without_optional_context(tmp_path):
    from inkbox.managed_inbox import ManagedInbox

    envelope = event("persistent")
    envelope["data"]["contacts"] = [{"memories": ["private fact"]}]
    bundle = envelope["hosted_delivery"]["conversation"]
    path = tmp_path / "inbox.db"
    inbox = ManagedInbox(path, bundle["activation_id"])
    try:
        adapter = NS(_managed_receiver=NS(inbox=inbox))
        receipt = hosted.admit(adapter, envelope)
        assert hosted.admit(adapter, envelope) == receipt
        assert not hasattr(adapter, "_conversation_hints")
    finally:
        inbox.close()
    inbox = ManagedInbox(path, bundle["activation_id"])
    try:
        _, claimed = inbox.claim()
        text = json.dumps(claimed)
        assert "Meet Friday?" not in text
        assert all(item not in text for item in ("FACT", "MEMORY", "OTHER", "private fact"))
    finally:
        inbox.close()


def test_late_invocation_after_return_and_unknown_events():
    envelope = event()
    bundle = envelope["hosted_delivery"]["conversation"]
    bundle["history"] = []
    closures = []
    async def run(request, invoke):
        closures.append(invoke)
    broker = AsyncMock(return_value={"tools": [{"name": "reply"}]})
    asyncio.run(hosted.run_isolated(envelope, **bindings(envelope), broker=broker, run_turn=run))
    with pytest.raises(PermissionError):
        asyncio.run(closures[0]("call", "reply", {"text": "late"}))
    for kind in ("owner.chat", "a2a.task.created", "message.received", "imessage.reaction_received"):
        with pytest.raises(ValueError):
            asyncio.run(hosted.run_isolated({**envelope, "event_type": kind}, **bindings(envelope), broker=broker, run_turn=run))
    assert broker.await_count == 1


@pytest.mark.parametrize("removed", ["compaction", "deletion"])
def test_observations_never_revive_removed_messages(tmp_path, monkeypatch, removed):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db_type = pytest.importorskip("hermes_state").SessionDB
    db = db_type(db_path=tmp_path / "state.db")
    prepared = hosted._prepare(event()["hosted_delivery"]["conversation"])
    sid = "inkbox-" + prepared["session_key"]
    try:
        hosted._native_history(db, prepared)
        if removed == "compaction":
            db.archive_and_compact(sid, [{"role": "user", "content": "A meeting was discussed."}])
            expected = []
        else:
            db.deactivate_message(sid, db.get_messages(sid)[0]["id"])
            expected = prepared["history"][1:]
        assert hosted._native_history(db, prepared) == expected
        assert "Friday" not in json.dumps(db.get_messages_as_conversation(sid))
    finally:
        db.close()


def test_verified_ingress_checks_identity_source_and_runtime(tmp_path, monkeypatch):
    from inkbox_plugin import adapter as module
    from inkbox_plugin.managed_ingress import ManagedIngress

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    envelope = event("persistent")
    binding = bindings(envelope)
    adapter = object.__new__(module.InkboxAdapter)
    adapter._require_signature = False
    adapter._provider_secret = lambda _: "synthetic"
    adapter._base_url = "https://api.example.test"
    adapter._identity_id = binding["identity_id"]
    adapter._managed_receiver = receiver = ManagedIngress(adapter, binding["activation_id"])
    provider = NS(name="inkbox", verify=lambda **_: False)
    monkeypatch.setattr(module, "match_provider", lambda _: provider)

    async def accept(payload):
        request = NS(read=AsyncMock(return_value=json.dumps(payload).encode()), headers={}, url="https://receiver.example.test")
        return (await adapter._accept_webhook(request)).status

    try:
        assert asyncio.run(accept(envelope)) == 401
        provider.verify = lambda **_: True
        assert asyncio.run(accept(envelope)) == 503
        adapter._conversation_middleware = True
        for key in ("identity_id", "mode", "live_ids", "trigger_id", "conversation_id", "channel"):
            altered = deepcopy(envelope)
            altered["hosted_delivery"]["conversation"][key] = ["sibling"] if key == "live_ids" else "wrong"
            assert asyncio.run(accept(altered)) == 409
        assert receiver.inbox.claim() is None
        assert asyncio.run(accept(envelope)) == 202
        identifier, claimed = receiver.inbox.claim()
        assert identifier == envelope["id"]
        assert "Friday" not in json.dumps(claimed)
        with hosted.delivery(adapter, claimed) as live:
            msg = NS(raw_message=live, source=NS(chat_type="dm"), metadata={})
            hosted.attach(adapter, msg)
        assert "Friday" not in json.dumps(msg.metadata)
        monkeypatch.setattr(hosted, "_refresh", AsyncMock(side_effect=RuntimeError("Unavailable")))

        async def attempt():
            async with hosted.model_turn(adapter, msg):
                pytest.fail("Missing history reached the model")
        with pytest.raises(RuntimeError, match="Unavailable"):
            asyncio.run(attempt())
    finally:
        receiver.inbox.close()

@pytest.mark.parametrize("field", ["organization_id", "identity_id", "activation_id", "scope_revision",
                                   "channel", "conversation_id"])
def test_native_session_scope(field):
    bundle = event("persistent")["hosted_delivery"]["conversation"]

    def thread(**changes):
        msg = NS(metadata={"inkbox_history": {**bundle, **changes}}, source=NS(thread_id="original"))
        hosted.scope_thread(msg)
        return msg.source.thread_id

    assert thread() == thread(live_ids=["later"], execution_id="other", trigger_id="later")
    assert thread() != thread(**{field: "other"})


def test_non_trigger_and_unknown_routes_rejected():
    envelope = event("persistent")
    for altered in [
        {**envelope, "event_type": "unknown"},
        {**envelope, "hosted_delivery": {**envelope["hosted_delivery"], "starts_agent": False}},
        {**envelope, "data": {"message": {"id": "live"}}},
    ]:
        with pytest.raises(ValueError):
            hosted.verified_bundle(altered, mode="persistent", identity_id="identity",
                                   activation_id=envelope["hosted_delivery"]["activation_id"])


def test_persistent_transcription_binds_the_retained_message():
    envelope = event("persistent")
    envelope["event_type"] = "message.transcription_finished"
    envelope["data"].update(channel="imessage", message_id="live")
    meta = envelope["hosted_delivery"]

    def validate():
        return hosted.verified_bundle(envelope, mode="persistent", identity_id="identity",
                                      activation_id=meta["activation_id"])

    assert validate() == meta["conversation"]
    envelope["data"]["message"]["conversation_id"] = "other"
    with pytest.raises(ValueError):
        validate()


def test_refresh_rechecks_the_whole_binding_and_never_follows_redirects(monkeypatch):
    import aiohttp

    async def run():
        original = event("persistent")
        bundle = original["hosted_delivery"]["conversation"]
        reference = hosted._reference(bundle)
        adapter = NS(_managed_receiver=NS(inbox=NS(activation_id=bundle["activation_id"])),
                     _identity_id="identity", _api_key="synthetic", _identity_handle="agent",
                     _base_url="https://example.invalid/")
        changed = deepcopy(original)
        changed["hosted_delivery"]["conversation"].update(history=[], truncated=True, facts=["Updated"])
        responses = []

        class Response:
            async def __aenter__(self):
                self.status, self.body = responses.pop(0)
                return self

            async def __aexit__(self, *args):
                pass

            async def json(self):
                if self.body is None:
                    raise ValueError("malformed")
                return self.body

        def post(client, url, *, headers, json, allow_redirects):
            assert url == adapter._base_url + "api/v1/identities/agent/hosting/conversation-context"
            assert headers == {"X-API-Key": "synthetic"} and allow_redirects is False
            assert json == {"event_id": original["id"], "activation_id": bundle["activation_id"]}
            return Response()

        monkeypatch.setattr(aiohttp.ClientSession, "post", post)
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        responses.extend([(503, None), (200, changed)])
        assert await hosted._refresh(adapter, reference) == changed["hosted_delivery"]["conversation"]
        responses.extend([(503, None), (200, changed)])
        assert (await hosted._refresh(adapter, reference, provider_call=True))["facts"] == ["Updated"]
        responses.extend([(503, None), (503, None)])
        with pytest.raises(hosted.ContextUnavailable):
            await hosted._refresh(adapter, reference, provider_call=True)
        responses.append((410, None))
        with pytest.raises(hosted.ContextUnavailable):
            await hosted._refresh(adapter, reference, provider_call=True)
        assert not responses
        for status in (302, 401, 410, 200):
            responses.append((status, None))
            with pytest.raises(hosted.ContextUnavailable):
                await hosted._refresh(adapter, reference)
        moved = deepcopy(original)
        moved["hosted_delivery"]["conversation"]["scope_revision"] = "changed"
        responses.append((200, moved))
        assert (await hosted._refresh(adapter, reference, pending=True))["scope_revision"] == "changed"
        for key in ("organization_id", "scope_revision", "execution_id"):
            invalid = deepcopy(original)
            invalid["hosted_delivery"]["conversation"][key] = "other"
            if key != "scope_revision":
                responses.append((200, invalid))
                with pytest.raises(hosted.ContextUnavailable):
                    await hosted._refresh(adapter, reference, pending=True)
            responses.append((200, invalid))
            with pytest.raises(hosted.ContextUnavailable):
                await hosted._refresh(adapter, reference)
        responses.extend([(503, None)] * 4)
        with pytest.raises(hosted.ContextRetryable):
            await hosted._refresh(adapter, reference, pending=True)
        responses.extend([(503, None), (404, None), (404, None), (200, changed)])
        assert await hosted._refresh(adapter, reference, pending=True) == changed["hosted_delivery"]["conversation"]
        responses.extend([(404, None)] * 4)
        with pytest.raises(hosted.ContextUnavailable) as missing:
            await hosted._refresh(adapter, reference, pending=True)
        assert not isinstance(missing.value, hosted.ContextRetryable)
        assert not responses
        responses.append((503, None))
        with pytest.raises(hosted.ContextRetryable):
            await hosted._refresh(adapter, reference, pending=True, final_attempt=True)
        assert not responses
        for response in ((410, None), (200, None), (200, invalid)):
            responses.extend([(503, None), response])
            with pytest.raises(hosted.ContextUnavailable) as error:
                await hosted._refresh(adapter, reference, pending=True)
            assert not isinstance(error.value, hosted.ContextRetryable)
        responses.extend([(404, None)] * 4)
        with pytest.raises(hosted.ContextUnavailable):
            await hosted._refresh(adapter, reference)
        assert not responses
    asyncio.run(run())

def test_recovered_shared_session_stops_before_refresh(monkeypatch):
    bundle = event("persistent")["hosted_delivery"]["conversation"]
    adapter = NS(_identity_id=bundle["identity_id"], _managed_receiver=NS(inbox=NS(activation_id=bundle["activation_id"])))
    msg = NS(metadata={"inkbox_prepared": True, "inkbox_history": hosted._reference(bundle)},
             source=NS(thread_id="legacy", chat_type="dm"))
    refresh = AsyncMock(return_value=bundle)
    monkeypatch.setattr(hosted, "_refresh", refresh)

    async def run():
        with pytest.raises(hosted.ContextUnavailable):
            async with hosted.model_turn(adapter, msg):
                pytest.fail("A shared transcript reached the model")
        assert msg._inkbox_context_unavailable
    asyncio.run(run())
    refresh.assert_not_awaited()


def test_provider_rechecks_memory_after_tool_call(monkeypatch):
    bundle = event("persistent")["hosted_delivery"]["conversation"]
    adapter = NS(_identity_id="identity", _managed_receiver=NS(inbox=NS(activation_id=bundle["activation_id"])))
    msg = NS(metadata={"inkbox_history": hosted._reference(bundle)}, source=NS(chat_type="dm"))
    refresh = AsyncMock(side_effect=[bundle, bundle, {**bundle, "facts": [], "memories": []}, hosted.ContextUnavailable()])
    monkeypatch.setattr(hosted, "_refresh", refresh)
    request = {"input": [{"role": "user", "content": "Book?"}]}

    async def submit():
        return await asyncio.to_thread(hosted.inject_context, request=request, session_id="sid", turn_id="turn",
                                       next_call=lambda wire: json.dumps(wire))

    async def run():
        async with hosted.model_turn(adapter, msg):
            hosted.begin_model_turn("sid", turn_id="turn")
            assert "MEMORY" in await submit()
            later = await submit()
            assert "Friday" in later and "MEMORY" not in later and "FACT" not in later
            assert await submit() == json.dumps(request)
            assert refresh.await_args.kwargs == {"provider_call": True}
    asyncio.run(run())


def test_pending_rotation_preserves_source_and_strips_hints(monkeypatch):
    bundle = event("persistent")["hosted_delivery"]["conversation"]
    adapter = NS(_identity_id="identity", _managed_receiver=NS(inbox=NS(activation_id=bundle["activation_id"])))
    msg = NS(metadata={"inkbox_history": hosted._reference(bundle), "inkbox_prepared": True,
                       "inkbox_reply_route": {"thread_id": "original"}}, source=NS(chat_type="dm"))
    hosted.scope_thread(msg)
    old = msg.source.thread_id
    monkeypatch.setattr(hosted, "_refresh", AsyncMock(return_value={**bundle, "scope_revision": "unlinked"}))
    assert asyncio.run(hosted.refresh_pending(adapter, msg))
    assert msg.source.thread_id != old
    assert msg.metadata["inkbox_reply_route"]["thread_id"] == "original"
    assert "MEMORY" not in json.dumps(msg.metadata)


@pytest.mark.parametrize("group", [False, True])
def test_restart_replays_only_before_admission(tmp_path, monkeypatch, group):
    import sqlite3

    from aiohttp import web
    from inkbox.managed_inbox import ManagedInbox
    from inkbox_plugin import native_envelope
    from inkbox_plugin.adapter import InkboxAdapter
    from inkbox_plugin.managed_ingress import ManagedIngress
    from inkbox_plugin.managed_work import begin_admission

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(native_envelope, "eligible", lambda *_: True)

    async def scenario():
        adapter = object.__new__(InkboxAdapter)
        adapter._seen_request_ids, adapter._inflight_request_ids = {}, {}
        adapter._base_url, adapter._identity_id = "https://example.invalid", "identity"
        value = event("persistent", "sms")
        value.update(event_type="text.received", data={"text_message": value["data"]["message"]})
        activation = value["hosted_delivery"]["activation_id"]
        event_id = value["id"]
        adapter._active_sessions = {"session": object()}
        adapter._background_tasks = set()
        busy, refreshing, dispatching, admitted = (asyncio.Event() for _ in range(4))
        tasks = []

        def session_key(_):
            if not group:
                busy.set()
            return "session"

        async def wait_group(key):
            if key in adapter._active_sessions:
                busy.set()
                await asyncio.Event().wait()

        async def refresh(*_):
            refreshing.set()
            await release.wait()
            return False

        async def dispatch(*_):
            dispatching.set()
            await submit.wait()
            begin_admission()
            admitted.set()
            await finish.wait()

        async def route(_kind, payload):
            assert not adapter._dedup_begin(event_id)
            msg = NS(metadata={"inkbox_prepared": True, "inkbox_reply_route": {"mode": "sms"}},
                     source=NS(chat_type="group" if group else "dm", chat_id="thread"),
                     message_id="live", raw_message=payload)
            tasks.append(await adapter._enqueue(msg))
            adapter._dedup_commit(event_id)
            return web.Response(status=200)

        adapter._event_session_key = session_key
        adapter._wait_group_session_idle = wait_group
        adapter._interrupt_normal_group_turn = AsyncMock(return_value=True)
        adapter._route_inkbox_event = route
        adapter._record_companion_delivery_failure = lambda _: None
        monkeypatch.setattr(hosted, "refresh_pending", refresh)
        monkeypatch.setattr(native_envelope, "dispatch", dispatch)
        release, submit, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
        for stage in (busy, refreshing, dispatching, admitted):
            receiver = adapter._managed_receiver = ManagedIngress(adapter, activation)
            try:
                if stage is busy:
                    hosted.admit(adapter, value)
                else:
                    assert receiver.inbox.summary()["pending"] == 1
                receiver.start()
                await asyncio.wait_for(stage.wait(), 2)
                assert receiver.inbox.claim() is None
                # Reopen a crash image, without running ingress shutdown handlers.
                snapshot = tmp_path / f"snapshot-{len(tasks)}.db"
                db = sqlite3.connect(snapshot)
                try:
                    receiver.inbox.db.backup(db)
                finally:
                    db.close()
                snapshot.chmod(0o600)
                recovered = ManagedInbox(snapshot, activation)
                try:
                    claim = recovered.claim()
                    if stage is admitted:
                        assert claim is None
                    else:
                        assert claim[0] == event_id
                finally:
                    recovered.close()
            finally:
                await receiver.close()
            if stage is busy:
                adapter._active_sessions.clear()
            if stage is refreshing:
                release.set()
            if stage is dispatching:
                submit.set()
            if stage is not admitted:
                assert tasks[-1].cancelled()
        finish.set()
        await tasks[-1]
        assert len(tasks) == 4
        assert adapter._interrupt_normal_group_turn.await_count == (4 if group else 0)
        receiver = ManagedIngress(adapter, activation)
        try:
            assert receiver.inbox.claim() is None
            assert receiver.inbox.accept(value)["state"] == "unknown"
        finally:
            await receiver.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("authorized", [False, True])
def test_group_refresh_failure_retries_only_for_authorized_input(tmp_path, monkeypatch, authorized):
    from aiohttp import web
    from inkbox_plugin import managed_ingress, native_envelope
    from inkbox_plugin.adapter import InkboxAdapter
    from inkbox_plugin.managed_work import begin_admission

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(managed_ingress, "RETRY_DELAYS", (0,))
    monkeypatch.setattr(native_envelope, "eligible", lambda *_: True)
    refresh = AsyncMock(side_effect=[hosted.ContextUnavailable(), False])
    monkeypatch.setattr(hosted, "refresh_pending", refresh)

    async def scenario():
        adapter = object.__new__(InkboxAdapter)
        adapter._seen_request_ids, adapter._inflight_request_ids = {}, {}
        adapter._base_url, adapter._identity_id = "https://example.invalid", "identity"
        adapter._active_sessions, adapter._background_tasks = {}, set()
        adapter._event_session_key = lambda _: "session"
        adapter._interrupt_normal_group_turn = AsyncMock(return_value=authorized)
        adapter._record_companion_delivery_failure = lambda _: None
        value = event("persistent", "sms")
        value.update(event_type="text.received", data={"text_message": value["data"]["message"]})
        event_id = value["id"]
        submitted, cancelled = asyncio.Event(), asyncio.Event()

        if not authorized:
            async def waiting(_key):
                await asyncio.Event().wait()
            adapter._wait_group_session_idle = waiting

        async def dispatch(*_):
            begin_admission()
            submitted.set()

        async def route(_kind, payload):
            assert not adapter._dedup_begin(event_id)
            msg = NS(metadata={"inkbox_prepared": True, "inkbox_reply_route": {"mode": "sms"}},
                     source=NS(chat_type="group", chat_id="thread"), message_id="live", raw_message=payload)
            task = await adapter._enqueue(msg)
            task.add_done_callback(lambda done: done.cancelled() and cancelled.set())
            adapter._dedup_commit(event_id)
            return web.Response(status=200)

        producer = AsyncMock(side_effect=dispatch)
        monkeypatch.setattr(native_envelope, "dispatch", producer)
        adapter._route_inkbox_event = route
        receiver = adapter._managed_receiver = managed_ingress.ManagedIngress(adapter, value["hosted_delivery"]["activation_id"])
        try:
            hosted.admit(adapter, value)
            receiver.start()
            await asyncio.wait_for((submitted if authorized else cancelled).wait(), 3)
            for _ in range(10):
                await asyncio.sleep(0)
            if not authorized:
                assert receiver.inbox.accept(value)["state"] == "unknown"
                assert receiver.inbox.claim() is None
                refresh.assert_not_awaited()
                producer.assert_not_awaited()
                adapter._interrupt_normal_group_turn.assert_awaited_once()
                return
            assert receiver.inbox.accept(value)["state"] == "completed"
            assert receiver.inbox.diagnostics(event_id)["admitted"] is False
            assert refresh.await_count == adapter._interrupt_normal_group_turn.await_count == 2
            producer.assert_awaited_once()
        finally:
            await receiver.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["unwritten", "admitted", "retired", "same_owner", "hook", "shutdown", "late_commit"])
def test_restart_inside_native_producer(tmp_path, monkeypatch, outcome):
    import sqlite3
    import sys
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from inkbox_plugin import managed_work, native_envelope
    from inkbox_plugin.adapter import InkboxAdapter
    from inkbox_plugin.conversation import ConversationState
    from inkbox_plugin.managed_ingress import ManagedIngress

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    ledger = sqlite3.connect(tmp_path / "ledger.db", isolation_level=None)
    ledger.executescript("""
        CREATE TABLE session_admissions(seq INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT);
        CREATE TABLE runtime_epoch(singleton INTEGER PRIMARY KEY, epoch INTEGER);
        INSERT INTO runtime_epoch VALUES(1, 1);
    """)
    db = NS(_read_one=lambda sql, args=(): ledger.execute(sql, args).fetchone())
    authority = NS(db=db, profile_id="profile", epoch=1)

    @asynccontextmanager
    async def producer_scope(*_):
        yield authority

    entered = asyncio.Event()

    async def producer(_adapter, msg):
        assert msg.metadata == {} and msg.raw_message is None
        ledger.execute("INSERT INTO session_admissions(request_id) VALUES('unrelated')")
        if outcome in ("admitted", "retired"):
            ledger.execute("INSERT INTO session_admissions(request_id) VALUES(?)", (msg.message_id,))
        if outcome == "retired":
            ledger.execute("DELETE FROM session_admissions WHERE request_id=?", (msg.message_id,))
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setitem(sys.modules, "gateway.platforms.webhook_ingress",
                        NS(producer_scope=producer_scope, admit_producer=producer))
    monkeypatch.setitem(sys.modules, "gateway.session_authorities",
                        NS(authority_for_profile_id=lambda _, profile: authority if profile == "profile" else None))
    monkeypatch.setitem(sys.modules, "hermes_cli.lifecycle", NS(has_hook=lambda _: outcome == "hook"))

    class Message(NS):
        pass

    def gateway():
        adapter = object.__new__(InkboxAdapter)
        adapter._identity_id, adapter._identity_handle = "identity", "sample"
        adapter._base_url = "https://example.invalid"
        adapter.gateway_runner = NS()
        adapter._conversation_journal = ConversationState(tmp_path / "routes")
        adapter._hosted_call_processing_data = lambda _: None
        adapter._read_hosted_call_registry = lambda: {}
        return adapter

    async def scenario():
        adapter = gateway()
        value = event("persistent")
        activation, event_id = value["hosted_delivery"]["activation_id"], value["id"]
        receiver = adapter._managed_receiver = ManagedIngress(adapter, activation)
        try:
            hosted.admit(adapter, value)
            reference = hosted._reference(value["hosted_delivery"]["conversation"])
            msg = Message(message_id="live", text="Book?", media_urls=[], media_types=[],
                          source=NS(chat_id="thread", is_bot=False, to_dict=lambda: {"chat_id": "thread"}),
                          raw_message=value, channel_prompt=None, auto_skill=None, allow_gateway_control=False,
                          timestamp=datetime.now(timezone.utc), metadata={"inkbox_history": reference,
                          "inkbox_prepared": True, "inkbox_reply_route": {"chat_id": "thread"}})
            adapter._conversation_state().remember("thread", "live", msg.metadata["inkbox_reply_route"])

            async def dispatch():
                with managed_work.preparing(event_id):
                    await native_envelope.dispatch(adapter, msg)

            if outcome in ("shutdown", "late_commit"):
                async def route(*_):
                    managed_work.spawn(dispatch(), admitted=lambda: False)
                    return NS(status=200)
                adapter._route_inkbox_event = route
                adapter._record_companion_delivery_failure = lambda _: None
                receiver.start()
                await asyncio.wait_for(entered.wait(), 2)
            else:
                # Simulate process loss without running ingress shutdown.
                assert receiver.inbox.claim()[0] == event_id
                work = managed_work.DeliveryWork(receiver.inbox, event_id)
                with managed_work.scope((work,)):
                    task = managed_work.spawn(dispatch(), admitted=lambda: False)
                await asyncio.wait_for(entered.wait(), 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert work.preparing is None
        finally:
            await receiver.close()

        if outcome == "late_commit":
            ledger.execute("INSERT INTO session_admissions(request_id) VALUES('live')")
        if outcome != "same_owner":
            authority.epoch = 2
            ledger.execute("UPDATE runtime_epoch SET epoch=2")
        adapter = gateway()
        receiver = ManagedIngress(adapter, activation)
        try:
            claim = receiver.inbox.claim()
            records = adapter._conversation_state().row("thread")["native_admissions"]
            if outcome in ("unwritten", "shutdown"):
                assert claim[0] == event_id and "live" not in records
            else:
                assert claim is None and "live" in records
                assert receiver.inbox.accept(value)["state"] == "unknown"
        finally:
            await receiver.close()

    try:
        asyncio.run(scenario())
    finally:
        ledger.close()


def test_history_preserves_tool_results(monkeypatch):
    bundle = event("persistent")["hosted_delivery"]["conversation"]
    adapter = NS(_identity_id="identity", _managed_receiver=NS(inbox=NS(activation_id=bundle["activation_id"])))
    msg = NS(metadata={"inkbox_history": hosted._reference(bundle)}, source=NS(chat_type="dm"))
    monkeypatch.setattr(hosted, "_refresh", AsyncMock(return_value=bundle))
    messages = [{"role": "user", "content": "Book?"}]
    for ids in (["a", "b"], ["c"]):
        messages.extend([
            {"role": "assistant", "content": [{"type": "tool_use", "id": i} for i in ids]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": i} for i in ids]},
        ])

    async def run():
        async with hosted.model_turn(adapter, msg):
            hosted.begin_model_turn("sid", turn_id="turn")
            for history in (messages, messages[1:]):
                wire = await asyncio.to_thread(hosted.inject_context, request={"messages": history},
                                               session_id="sid", turn_id="turn", next_call=lambda x: x)
                assert wire["messages"][-4:] == messages[1:]
                assert ("MEMORY" in str(wire)) == (history == messages)
    asyncio.run(run())
