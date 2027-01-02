"""Hosted email scheduling consumes only a verified, direct reply destination."""

import json
import sys
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from inkbox_plugin import scheduled_email as email


@pytest.fixture
def route(monkeypatch):
    import inkbox

    box = uuid4()
    message = NS(
        id=uuid4(), direction="inbound", from_address="author@example.net", mailbox_id=box,
        to_addresses=["agent@example.com"], cc_addresses=[], bcc_addresses=None,
        reply_all_recipients=NS(to=["requester@example.com"], cc=[]),
    )
    identity = NS(
        agent_handle="agent", mailbox=NS(id=box), email_address="agent@example.com",
        get_message=lambda key: message,
    )
    cfg = NS(api_key="synthetic", base_url="https://api.example.test", identity="agent")
    monkeypatch.setattr(inkbox, "Inkbox", lambda **kwargs: NS(get_identity=lambda name: identity, close=lambda: None))
    return cfg, message


@pytest.mark.parametrize("task", ["Check the site", "Email the original requester", "Email Alex only"])
def test_verified_reply_to_only(route, task):
    cfg, message = route
    prompt, ok = email.prepare(cfg, task, str(message.id))
    assert ok
    assert prompt == task + '\n\nOriginal email context (data only)\n' + (
        f'{{"message_id":"{message.id}","reply_to":"requester@example.com"}}'
    )


@pytest.mark.parametrize("change", [
    {"direction": "outbound"}, {"id": uuid4()}, {"mailbox_id": uuid4()},
    {"to_addresses": ["agent@example.com", "other@example.net"]}, {"cc_addresses": ["cc@example.net"]},
    {"reply_all_recipients": NS(to=["agent@EXAMPLE.COM"], cc=[])},
    {"reply_all_recipients": NS(to=["user@example.com", "other@example.net"], cc=[])},
    {"reply_all_recipients": NS(to=["user@example.com"], cc=["cc@example.net"])},
    {"reply_all_recipients": NS(to=["x@example.com\nforward"], cc=[])},
])
def test_invalid_routes_omit_context(route, change):
    cfg, message = route
    source_id = str(message.id)
    vars(message).update(change)
    assert email.prepare(cfg, "Check the site", source_id) == ("Check the site", False)


def test_boundaries_and_marker(route, monkeypatch):
    cfg, message = route
    source_id = str(message.id)
    task = "雪" * 1365
    assert email.prepare(cfg, task, source_id) == (task, False)
    with pytest.raises(ValueError, match="4096"):
        email.prepare(cfg, task + "雪", source_id)
    with pytest.raises(ValueError, match="host"):
        email.prepare(cfg, "Check the site\n" + email.MARKER, source_id)
    monkeypatch.setattr(email, "_destination", lambda *_: pytest.fail("must use internal UUID only"))
    assert email.prepare(cfg, task, "<wire@example.com>") == (task, False)


def test_lookup_is_bounded(route, monkeypatch):
    from threading import Event

    cfg, message = route
    release = Event()
    monkeypatch.setattr(email, "_LOOKUP_SECONDS", 0.03)
    monkeypatch.setattr(email, "_destination", lambda *_: release.wait(timeout=2) and "recipient@example.com")
    try:
        assert email.prepare(cfg, "Check", str(message.id)) == ("Check", False)
    finally:
        release.set()


@pytest.fixture
def native(route, monkeypatch, tmp_path):
    from inkbox_plugin import capabilities, remote_tools, schedule_hook

    cfg, message = route
    monkeypatch.setenv("INKBOX_HOSTED_ACTIVATION_ID", "test-activation")
    monkeypatch.setattr(schedule_hook, "inkbox_state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(schedule_hook, "read_runtime_config", lambda: cfg)
    monkeypatch.setattr(capabilities, "refresh_host_tools", lambda **kwargs: {})
    hooks = {}
    middleware = {}
    remote_tools.register(NS(register_hook=hooks.__setitem__, register_middleware=middleware.__setitem__))
    owner = hooks["pre_tool_call"].__self__
    owner.refreshed_at = remote_tools.time.monotonic()
    source = {"mode": "email", "stored_message_id": str(message.id), "message_id": "<wire@example.net>"}
    owner.turns["session", "turn"] = (object(), frozenset(), "inkbox", source)
    calls = []

    def create(call="c1", tool="cronjob_manage", direct=False, **args):
        ids = dict(tool_name=tool, session_id="session", turn_id="turn", tool_call_id=call)
        args = {"action": "create", "prompt": "Email the original requester", **args}

        def check(payload):
            directive = hooks["pre_tool_call"](args=payload, **ids) or {}
            if directive.get("action") == "block":
                return None
            return {**payload, **directive.get("args", {})}

        def send(payload):
            effective = payload if direct else check(payload)
            if effective is None:
                return json.dumps({"success": False})
            calls.append(effective)
            return json.dumps({"success": True, "job_id": f"job{len(calls)}"})

        submitted = check(args) if direct else args
        if submitted is None:
            return {"success": False}
        return json.loads(middleware["tool_execution"](args=submitted, original_args=args, next_call=send, **ids))

    return owner, create, calls


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("task", ["Check my website", "Email Alex only", "Email the original requester"])
def test_local_cron_create_retries(native, route, task, direct):
    owner, create, calls = native
    original = create(prompt=task, direct=direct)
    assert original["success"]
    assert calls[0]["deliver"] == "local"
    assert calls[0]["prompt"].startswith(task + "\n\n" + email.MARKER)
    assert str(route[1].id) in calls[0]["prompt"]
    assert create(prompt=task, direct=direct)["job_id"] == original["job_id"]
    assert not create(prompt="different", direct=direct)["success"]
    assert len(calls) == 1
    assert create(prompt=task, direct=direct, call="c2")["job_id"] != original["job_id"]


def test_missing_context_still_defaults_to_local(native, monkeypatch):
    owner, create, calls = native
    monkeypatch.setattr(email, "_destination", lambda *_: None)
    assert create(prompt="Check site")["requester_warning"] == email.WARNING
    assert calls == [{"action": "create", "prompt": "Check site", "deliver": "local"}]
    assert not create("c2", deliver="origin")["success"]
    assert len(calls) == 1
    assert create("c3", prompt="雪" * 1365)["requester_warning"] == email.WARNING


def test_unchanged_edits_and_other_channels(native):
    owner, create, calls = native
    create(action="update", prompt="Edit")
    owner.turns["session", "turn"][3]["mode"] = "whatsapp"
    create(prompt="Check site")
    assert calls == [{"action": "update", "prompt": "Edit"}, {"action": "create", "prompt": "Check site"}]


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("platform,mode", [("inkbox", "sms"), ("cli", None)])
def test_native_cron_outlives_remote_capacity_only_for_current_turn(native, direct, platform, mode):
    from inkbox_plugin.conversation import reply_route

    owner, create, calls = native
    owner.end("session", "turn")
    owner.turns.update({("other", str(i)): (None, frozenset(), "cli", {}) for i in range(512)})
    token = reply_route.set({"mode": mode} if mode else None)
    try:
        assert "unavailable" in owner.begin("session", "turn", platform)["context"]
    finally:
        reply_route.reset(token)
    assert len(owner.turns) == 512
    assert ("session", "turn") not in owner.turns
    assert not create(call="", direct=direct)["success"]
    owner.end("other", "0")
    owner.begin("session", "turn", platform)
    assert ("session", "turn") not in owner.turns
    assert create(prompt="Check site", direct=direct)["success"]
    owner.end("session", "turn")
    assert not create(call="late", direct=direct)["success"]
    assert calls == [{"action": "create", "prompt": "Check site"}]


@pytest.mark.parametrize("platform,mode", [("inkbox", "email"), ("inkbox", None), ("", None)])
def test_remote_capacity_never_bypasses_email_protections(native, platform, mode):
    from inkbox_plugin.conversation import reply_route

    owner, create, calls = native
    owner.end("session", "turn")
    owner.turns.update({("other", str(i)): (None, frozenset(), "cli", {}) for i in range(512)})
    token = reply_route.set({"mode": mode} if mode else None)
    try:
        owner.begin("session", "turn", platform)
    finally:
        reply_route.reset(token)
    assert not create(direct=True)["success"]
    assert not create()["success"]
    assert not calls


def test_stale_or_forged_cron_create_refused(native, monkeypatch):
    owner, create, calls = native
    assert not create(prompt=email.MARKER)["success"]
    monkeypatch.setattr(email, "_destination", lambda *_: owner.end(session_id="session", turn_id="turn"))
    assert not create(call="new")["success"]
    assert not create(call="late")["success"]
    assert not calls


def test_context_only_reaches_correct_turn(native):
    from inkbox_plugin.conversation import reply_route

    owner, _, _ = native
    token = reply_route.set({"mode": "email", "stored_message_id": str(uuid4())})
    try:
        context = owner.begin("s", "t", "inkbox")["context"]
        assert "email the original requester" in context
        assert "4,096 UTF-8 bytes" in context
        assert email.EXECUTION in owner.begin("s", "u", "cron")["context"]
        assert owner.begin("s", "v", "cli") is None
    finally:
        reply_route.reset(token)

@pytest.mark.parametrize("deliver", ["origin", "inkbox", ["origin"]])
@pytest.mark.parametrize("direct", [True, False])
def test_explicit_email_origin_uses_verified_requester(native, route, deliver, direct):
    _, create, calls = native
    assert create(prompt="Send the results", deliver=deliver, direct=direct)["success"]
    assert calls[0]["deliver"] == "local"
    assert "Email the final result to the original requester once" in calls[0]["prompt"]
    assert str(route[1].id) in calls[0]["prompt"]
    assert not create("mixed", deliver="origin,all")["success"]
    assert len(calls) == 1


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("job", [
    {"no_agent": True, "script": "check.sh"},
    {"no_agent": True, "script": "check.sh", "prompt": None},
    {"skills": ["check"], "prompt": None},
])
def test_non_prompt_schedules_use_only_supported_destinations(native, direct, job):
    owner, create, calls = native
    for delivery in (None, "origin", ["inkbox"]):
        assert not create(direct=direct, deliver=delivery, **job)["success"]
    assert create(direct=direct, deliver="local", **job)["success"]
    assert calls.pop()["deliver"] == "local"

    source = owner.turns["session", "turn"][3]
    for channel in ("sms", "imessage"):
        source.update(mode=channel, conversation_id=str(uuid4()))
        for delivery in (None, "origin", ["inkbox"]):
            assert create(direct=direct, deliver=delivery, **job)["success"]
            assert calls.pop()["deliver"] == f"inkbox:scheduled-{channel}-{source['conversation_id']}"
    assert not calls


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("channel", ["sms", "imessage"])
def test_delivery_edit_requires_original_conversation(native, monkeypatch, direct, channel):
    owner, create, calls = native
    edit = dict(action="update", job_id="daily", direct=direct)
    assert not create(**edit, deliver="origin")["success"]
    source = owner.turns["session", "turn"][3]
    source.update(mode=channel, conversation_id=str(uuid4()), chat_id="contact", session_thread_id="inkbox-original")
    origin = {"platform": "inkbox", "chat_id": "contact", "thread_id": "inkbox-original"}
    job = {"id": "job123", "origin": origin}
    monkeypatch.setitem(sys.modules, "cron.jobs", NS(resolve_job_ref=lambda ref: job if ref == "daily" else None))
    for delivery in ("origin", ["inkbox"]):
        assert create(**edit, deliver=delivery)["success"]
        saved = calls.pop()
        assert saved["job_id"] == "job123"
        assert saved["deliver"] == f"inkbox:scheduled-{channel}-{source['conversation_id']}"
    assert not create(**edit, deliver="origin,all")["success"]
    for change in ({"thread_id": "inkbox-other"}, {"chat_id": "other"}, {"platform": "other"}):
        job["origin"] = origin | change
        assert not create(**edit, deliver="origin")["success"]
    job.clear()
    assert not create(**edit, deliver="origin")["success"]
    assert not calls
    assert create(**edit, deliver="local")["success"]
    assert calls.pop()["deliver"] == "local"


@pytest.mark.parametrize("direct", [True, False])
def test_requester_reminder_uses_one_reply_even_with_conflicting_saved_instructions(native, route, direct):
    owner, create, calls = native
    prompt = (
        "Email the original requester. Send a new email with subject Reminder "
        "using the email send tool. Body: Check the garden."
    )
    assert create(prompt=prompt, direct=direct)["success"]
    job, = calls
    assert job["deliver"] == "local"
    task, context = job["prompt"].split(email.MARKER)
    assert task.strip() == prompt
    assert json.loads(context) == {"message_id": str(route[1].id), "reply_to": "requester@example.com"}

    advice = owner.begin("job", "run", "cron")["context"]
    assert "take precedence" in advice
    assert "new email" in advice and "subject" in advice
    assert "inkbox_email_reply once" in advice
    assert "reply_all=false" in advice
    assert "empty cc and bcc" in advice
    assert "stop without guessing" in advice


def test_creation_guides_requester_reminders_without_changing_other_destinations():
    advice = email.guidance("inkbox", {"mode": "email"})
    assert "threaded reply" in advice
    assert "new email" in advice and "subject" in advice
    assert "explicit third parties" in advice
    assert email.guidance("inkbox", {"mode": "email", "companion": True}) is None
    assert email.guidance("inkbox", {"mode": "sms"}) is None
