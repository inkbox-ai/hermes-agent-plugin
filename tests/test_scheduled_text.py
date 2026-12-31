import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest

from inkbox_plugin import schedule_hook
from inkbox_plugin.adapter import InkboxAdapter, send_inkbox_direct


@pytest.mark.parametrize("mode", ["sms", "imessage"])
def test_text_reminder_after_restart(mode):
    cid = str(uuid4())
    route = {"mode": mode, "conversation_id": cid}
    owner = NS(turns={"key": (None, None, "inkbox", route)}, native_only_turns=set())
    assert schedule_hook.modify(owner, "key", "call", {"deliver": "local"}) is None
    deliver = schedule_hook.modify(owner, "key", "call", {"deliver": "origin"})["args"]["deliver"]
    assert deliver == schedule_hook.modify(owner, "key", "call", {})["args"]["deliver"]
    chat = deliver.removeprefix("inkbox:")
    send = Mock(return_value=NS(id="out", conversation_id=cid, status="queued", delivery_status="queued"))
    identity = NS(id="agent", **{"send_text" if mode == "sms" else "send_imessage": send})
    adapter = object.__new__(InkboxAdapter)
    adapter._reply_identity = identity
    adapter._identity_id = "agent"
    adapter._last_inbound_modality = {chat: "email"}
    for execution in ("one", "one", "two"):
        meta = {"job_id": "job", "_inkbox_execution": execution}
        assert asyncio.run(adapter.send(chat, "Reminder", metadata=meta)).success
    a, b, c = send.call_args_list
    assert a == b and b != c and a.kwargs["conversation_id"] == cid
    assert "error" in asyncio.run(send_inkbox_direct({}, chat, "Reminder"))
    assert not asyncio.run(adapter.send("contact", "Reminder", metadata={"job_id": "job", "thread_id": "inkbox-old"})).success
    send.return_value.status = "declined"
    send.return_value.delivery_status = "sending_failed"
    assert not asyncio.run(adapter.send(chat, "Reminder", metadata=meta)).success
    route.clear()
    route["mode"] = mode
    assert schedule_hook.modify(owner, "key", "call", {})["action"] == "block"
