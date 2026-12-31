"""Remote tool registrations bound to native turn lifetimes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from copy import deepcopy

from .config import inkbox_client_kwargs, inkbox_state_path, read_runtime_config
from .remote_compat import COMPATIBILITY_NAMES, compatibility_arguments

logger = logging.getLogger(__name__)


def excluded_tools():
    """Remote tool names withheld by ``INKBOX_REMOTE_TOOLS_EXCLUDE`` (comma-separated)."""
    return frozenset(name.strip() for name in os.getenv("INKBOX_REMOTE_TOOLS_EXCLUDE", "").split(",") if name.strip())


class RemoteTools:
    def __init__(self, ctx):
        self.ctx = ctx
        self.handles = {}
        self.compatibility = {}
        self.remote = None
        self.catalog = []
        self.turns = {}
        self.native_only_turns = set()
        self.schedule_warnings = set()
        self.refreshed_at = 0.0
        self.lock = threading.RLock()

    async def discover(self):
        from inkbox import Inkbox
        from inkbox.remote_mcp import RemoteMcp

        cfg = read_runtime_config()
        if not cfg.api_key or not cfg.identity:
            return None, []
        client = Inkbox(**inkbox_client_kwargs(cfg.api_key, cfg.base_url))
        try:
            account = await asyncio.wait_for(asyncio.to_thread(client.whoami), 5)
            if account.auth_subtype in {"api_key.admin_scoped", "api_key.agent_scoped.unclaimed"}:
                return None, []
            if account.auth_subtype != "api_key.agent_scoped.claimed":
                raise RuntimeError("This credential type does not support remote tools")
            identity = await asyncio.wait_for(asyncio.to_thread(client.get_identity, cfg.identity), 5)
            remote = RemoteMcp(
                api_key=cfg.api_key,
                base_url=client._base_url,
                identity=str(identity.id),
                journal_path=inkbox_state_path().parent / "remote_calls" / "catalog.sqlite",
            )
            return remote, await remote.refresh()
        finally:
            client.close()

    def publish(self, remote, catalog):
        from tools.registry import registry

        from . import terminal_reply

        excluded = excluded_tools()
        catalog = [tool for tool in catalog if tool["name"] not in excluded]
        if not self.compatibility:
            self.compatibility = {
                name: registry.get_entry(name) for name in COMPATIBILITY_NAMES if registry.get_entry(name) is not None
            }
        names = {tool["name"] for tool in catalog}
        if terminal_reply.NAME in names:
            raise RuntimeError("A remote tool conflicts with a delivery helper")
        if names & {"inkbox_email_reply", "inkbox_text_send"}:
            catalog = [*catalog, terminal_reply.DESCRIPTOR]
        for name in {tool["name"] for tool in catalog}:
            if name not in self.handles and registry.get_entry(name) is not None:
                raise RuntimeError("A remote tool conflicts with an existing tool")
        staged = {}
        try:
            for tool in catalog:
                name = tool["name"]
                schema = {"name": name, "description": tool.get("description", ""), "parameters": tool["inputSchema"]}
                if "annotations" in tool:
                    schema["annotations"] = tool["annotations"]
                if "outputSchema" in tool:
                    schema["outputSchema"] = tool["outputSchema"]
                handle = self.ctx.register_tool(name, "inkbox", schema, self.handler(name))
                if handle is None:
                    raise RuntimeError("The native host could not register a remote tool")
                staged[name] = handle
            if remote is not None:
                for name, entry in self.compatibility.items():
                    if COMPATIBILITY_NAMES[name] not in names:
                        continue
                    schema = {
                        **entry.schema,
                        "description": entry.schema.get("description", "")
                        + f" Compatibility name for {COMPATIBILITY_NAMES[name]}.",
                    }
                    handle = self.ctx.register_tool(name, "inkbox", schema, self.handler(name))
                    if handle is None:
                        raise RuntimeError("The native host could not register a compatibility tool")
                    staged[name] = handle
        except BaseException:
            for handle in reversed(list(staged.values())):
                handle.dispose()
            raise
        previous = self.handles
        self.handles, self.remote, self.catalog = staged, remote, catalog
        for handle in reversed(list(previous.values())):
            handle.dispose()
        self.refreshed_at = time.monotonic()

    def begin(self, session_id="", turn_id="", platform="", **kwargs):
        from .conversation import reply_route

        if not session_id or not turn_id:
            return {"context": "Inkbox remote tools require a native host with turn identifiers."}
        key = (str(session_id), str(turn_id))
        with self.lock:
            if key in self.turns or key in self.native_only_turns:
                return None
            if len(self.turns) >= 512:
                # Native cron needs no remote catalog on non-email turns. Retain
                # only their live IDs, never a route, client or remote authority.
                if os.getenv("INKBOX_HOSTED_ACTIVATION_ID") and platform:
                    mode = (reply_route.get() or {}).get("mode")
                    if platform != "inkbox" or (mode and mode != "email"):
                        self.native_only_turns.add(key)
                return {"context": "Inkbox remote tools are unavailable until active turns finish."}
            warning = None
            if not self.refreshed_at or time.monotonic() - self.refreshed_at >= 300:
                try:
                    self.publish(*asyncio.run(self.discover()))
                except Exception:
                    logger.warning("Inkbox remote tool discovery unavailable")
                    warning = {
                        "context": "Inkbox remote tool discovery is unavailable. Existing remote calls still require current authorization."
                    }
            names = {tool["name"] for tool in self.catalog}
            if self.remote is not None:
                names.update(name for name in self.compatibility if COMPATIBILITY_NAMES[name] in names)
            self.turns[key] = (self.remote, frozenset(names), str(platform), deepcopy(reply_route.get() or {}))
        try:
            from .capabilities import refresh_host_tools

            refresh_host_tools(session_id=str(session_id), current_session_only=True)
        except Exception:
            logger.warning("Inkbox native tool catalog refresh unavailable")
            warning = {"context": "Inkbox tools changed, but this session could not refresh its tool catalog."}
        if os.getenv("INKBOX_HOSTED_ACTIVATION_ID"):
            from .scheduled_email import guidance

            advice = guidance(str(platform), reply_route.get() or {})
            if advice:
                return {"context": "\n".join(filter(None, [(warning or {}).get("context"), advice]))}
        return warning

    def end(self, session_id="", turn_id="", **kwargs):
        with self.lock:
            key = (str(session_id), str(turn_id))
            self.turns.pop(key, None)
            self.native_only_turns.discard(key)
            self.schedule_warnings = {op for op in self.schedule_warnings if op[:2] != key}

    def approve(self, tool_name="", session_id="", turn_id="", **kwargs):
        if os.getenv("INKBOX_HOSTED_ACTIVATION_ID") and tool_name == "cronjob_manage":
            from . import schedule_hook

            args = kwargs.get("args")
            if isinstance(args, dict) and str(args.get("action", "")).strip().lower() in ("create", "update"):
                return schedule_hook.modify(self, (str(session_id), str(turn_id)), kwargs.get("tool_call_id"), args)
        turn = self.turns.get((str(session_id), str(turn_id)))
        if turn is None or tool_name not in turn[1]:
            return None
        if turn[2] == "inkbox":
            return None
        return {"action": "approve", "message": "Run this Inkbox tool?"}

    def handler(self, name):
        from . import terminal_reply
        def call(arguments, **kwargs):
            try:
                from tools.approval_context import _approval_session_id, _approval_tool_call_id, _approval_turn_id

                values = [_approval_session_id.get(), _approval_turn_id.get(), _approval_tool_call_id.get()]
                if not all(isinstance(value, str) and 1 <= len(value) <= 256 for value in values):
                    raise RuntimeError("The native host did not supply a stable tool-call identity")
                key = tuple(values[:2])
                turn = self.turns.get(key)
                if (turn is None or turn[0] is None or name not in turn[1]
                        or COMPATIBILITY_NAMES.get(name, name) in excluded_tools()):
                    raise RuntimeError("The tool is unavailable for this native turn")

                def validate():
                    if self.turns.get(key) is not turn:
                        raise RuntimeError("The native turn ended before this tool operation")

                operation = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
                journal = (
                    inkbox_state_path().parent
                    / "remote_calls"
                    / (hashlib.sha256(values[0].encode()).hexdigest() + ".sqlite")
                )
                from model_tools import _run_async

                if name == terminal_reply.NAME:

                    async def reply():
                        from inkbox import Inkbox

                        cfg = read_runtime_config()
                        client = Inkbox(**inkbox_client_kwargs(cfg.api_key, cfg.base_url))
                        try:
                            return await terminal_reply.send(
                                turn[0],
                                client,
                                cfg.identity,
                                terminal_reply.route_source(turn[3]),
                                arguments,
                                terminal_reply.journal_path(turn[3].get("chat_id", "")),
                                validate,
                            )
                        finally:
                            client.close()

                    return json.dumps(_run_async(reply()), separators=(",", ":"))
                if name == "inkbox_email_reply" and turn[3]:
                    bound = terminal_reply.route_source(turn[3])
                    if terminal_reply.current_email(bound, arguments):
                        result = _run_async(terminal_reply.direct_reply(
                            turn[0], bound, arguments, terminal_reply.journal_path(turn[3]["chat_id"]),
                            validate, call_identity=operation, journal_path=journal,
                        ))
                        return json.dumps(result, separators=(",", ":"))
                result = _run_async(
                    turn[0].call(
                        COMPATIBILITY_NAMES.get(name, name),
                        compatibility_arguments(name, arguments),
                        call_identity=operation,
                        before_execute=validate,
                        journal_path=journal,
                    )
                )
                return json.dumps(result, separators=(",", ":"))
            except Exception:
                message = "Inkbox tool unavailable or no longer authorized"
                if name in (terminal_reply.NAME, "inkbox_email_reply"):
                    message = "A reply may already have been sent. Do not send another message."
                return json.dumps(
                    {
                        "isError": True,
                        "content": [{"type": "text", "text": message}],
                    }
                )

        return call


def register(ctx):
    remote = RemoteTools(ctx)
    ctx.register_hook("pre_llm_call", remote.begin)
    ctx.register_hook("post_llm_call", remote.end)
    ctx.register_hook("pre_tool_call", remote.approve)
    if os.getenv("INKBOX_HOSTED_ACTIVATION_ID"):
        from functools import partial
        from .schedule_hook import execute

        ctx.register_middleware("tool_execution", partial(execute, remote))
