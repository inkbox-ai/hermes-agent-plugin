import sys
import types
from types import SimpleNamespace

from inkbox_plugin import remote_tools
from inkbox_plugin.remote_tools import RemoteTools


def _publish(monkeypatch, catalog):
    registry = SimpleNamespace(get_entry=lambda name: None)
    package = types.ModuleType("tools")
    package.__path__ = []
    module = types.ModuleType("tools.registry")
    module.registry = registry
    monkeypatch.setitem(sys.modules, "tools", package)
    monkeypatch.setitem(sys.modules, "tools.registry", module)
    registered = []
    ctx = SimpleNamespace(register_tool=lambda name, *_: registered.append(name) or SimpleNamespace(dispose=lambda: None))
    owner = RemoteTools(ctx)
    owner.publish(object(), catalog)
    return owner, registered


def _tool(name):
    return {"name": name, "description": "Synthetic", "inputSchema": {"type": "object"}}


def test_excluded_remote_tools_are_not_published(monkeypatch):
    monkeypatch.setenv("INKBOX_REMOTE_TOOLS_EXCLUDE", " inkbox_text_send, inkbox_notes_list ,,")
    catalog = [_tool("inkbox_text_send"), _tool("inkbox_notes_list"), _tool("inkbox_contacts_list")]
    owner, registered = _publish(monkeypatch, catalog)
    assert registered == ["inkbox_contacts_list"]
    assert [tool["name"] for tool in owner.catalog] == ["inkbox_contacts_list"]


def test_unset_or_empty_exclusion_publishes_everything(monkeypatch):
    for value in (None, "", " , "):
        if value is None:
            monkeypatch.delenv("INKBOX_REMOTE_TOOLS_EXCLUDE", raising=False)
        else:
            monkeypatch.setenv("INKBOX_REMOTE_TOOLS_EXCLUDE", value)
        assert remote_tools.excluded_tools() == frozenset()
        _owner, registered = _publish(monkeypatch, [_tool("inkbox_contacts_list"), _tool("inkbox_notes_list")])
        assert registered == ["inkbox_contacts_list", "inkbox_notes_list"]


def test_excluded_tool_call_is_refused(monkeypatch, tmp_path):
    import asyncio
    import json
    approval = types.ModuleType("tools.approval_context")
    for name, value in (("_approval_session_id", "session"), ("_approval_turn_id", "turn"), ("_approval_tool_call_id", "call")):
        setattr(approval, name, SimpleNamespace(get=lambda value=value: value))
    runner = types.ModuleType("model_tools")
    runner._run_async = asyncio.run
    monkeypatch.setitem(sys.modules, "tools.approval_context", approval)
    monkeypatch.setitem(sys.modules, "model_tools", runner)
    monkeypatch.setattr(remote_tools, "inkbox_state_path", lambda: tmp_path / "state.json")
    calls = []
    async def call(name, arguments, **kwargs):
        calls.append(name)
        return {"content": []}
    owner, _ = _publish(monkeypatch, [_tool("inkbox_notes_list")])
    owner.turns[("session", "turn")] = (SimpleNamespace(call=call), frozenset({"inkbox_notes_list"}), "inkbox", {})
    assert json.loads(owner.handler("inkbox_notes_list")({})) == {"content": []}
    monkeypatch.setenv("INKBOX_REMOTE_TOOLS_EXCLUDE", "inkbox_notes_list")
    assert json.loads(owner.handler("inkbox_notes_list")({}))["isError"] is True
    assert calls == ["inkbox_notes_list"]


def test_reply_failure_does_not_invite_fallback(monkeypatch):
    import json

    monkeypatch.setitem(sys.modules, "tools.approval_context", None)
    for name in ("inkbox_reply_current", "inkbox_email_reply"):
        result = json.loads(RemoteTools(None).handler(name)({}))
        assert result["isError"] and "Do not send another" in result["content"][0]["text"]
