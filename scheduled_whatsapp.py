"""Bind a scheduled text result to its persisted WhatsApp conversation and execution."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import wraps
import hashlib
import json
import re
from uuid import UUID

from .whatsapp_groups import check_destination, field, is_group


@dataclass(frozen=True)
class _WhatsAppRoute:
    job: str
    execution: str
    chat: str


def install() -> None:
    """Keep execution provenance across Hermes's live text delivery boundary."""
    try:
        from cron import scheduler_delivery
    except ImportError:
        return
    original = getattr(scheduler_delivery, "_live_route_metadata", None)
    if not callable(original) or getattr(original, "_inkbox_whatsapp_route", False):
        return

    # Hermes normally drops execution_id here. job_id alone would deduplicate
    # every future occurrence, and a timestamp would duplicate a retried send.
    @wraps(original)
    def metadata(t):
        thread, text, media = original(t)
        if t.platform_name == "inkbox" and t.job.get("execution_id"):
            text = {**text, "_inkbox_execution": t.job["execution_id"]}
        if (t.platform_name == "inkbox" and t.origin_target and t.job.get("deliver") == "origin"
                and str(t.chat_id).startswith("whatsapp:") and t.chat_id == thread
                and t.origin.get("chat_id") == thread == t.origin.get("thread_id")
                and t.origin.get("platform") == "inkbox"):
            text = {**text, "_inkbox_whatsapp_route": _WhatsAppRoute(t.job["id"], t.job.get("execution_id"), thread)}
        return thread, text, media

    metadata._inkbox_whatsapp_route = True
    scheduler_delivery._live_route_metadata = metadata


def whatsapp_route(chat, thread):
    return any(str(value).removeprefix("inkbox:").startswith("whatsapp:") for value in (chat, thread))


async def send(adapter, chat, content, metadata):
    """Return a receipt only after the current identity and destination pass authorization."""
    from gateway.platforms.base import SendResult

    def rejected(error):
        return SendResult(success=False, error=error, raw_response={"inkbox_no_retry": True})

    route = metadata.get("_inkbox_whatsapp_route")
    if (not isinstance(route, _WhatsAppRoute) or not route.job or route.job != metadata.get("job_id")
            or chat != route.chat or metadata.get("thread_id") != chat
            or not isinstance(route.execution, str) or not re.fullmatch("[0-9a-f]{32}", route.execution)
            or metadata.get("mode") not in (None, "", "whatsapp")):
        return rejected("Scheduled WhatsApp origin could not be verified")
    identity = getattr(adapter, "_reply_identity", None)
    if identity is None or str(identity.id) != str(getattr(adapter, "_identity_id", None)):
        return rejected("Scheduled WhatsApp identity unavailable")
    conversation = chat.removeprefix("whatsapp:")
    try:
        if str(UUID(conversation)) != conversation:
            raise ValueError()
        destination = await asyncio.to_thread(check_destination, adapter, identity, conversation)
        # check_destination checks every group participant. For a DM use the
        # same chat and alternate sender identifiers as inbound authorization.
        if not is_group(destination):
            from .whatsapp import direct_destination

            remote = field(destination, "remote_number")
            if not direct_destination(destination) or remote == field(destination, "local_number"):
                raise ValueError()
            owner = getattr(adapter, "gateway_runner", None) or getattr(adapter._message_handler, "__self__", None)
            source = adapter.build_source(chat_id=chat, chat_type="dm", user_id=chat,
                                          user_id_alt=remote, user_name=remote, thread_id=chat)
            if not owner._is_user_authorized(source):
                raise PermissionError()
    except Exception:
        return rejected("Scheduled WhatsApp unavailable or unauthorized")

    key = hashlib.sha256(json.dumps([str(identity.id), route.job, route.execution]).encode()).hexdigest()
    try:
        result = await asyncio.to_thread(identity.send_whatsapp, conversation_id=conversation, text=content,
                                         idempotency_key="hermes-wa-schedule:" + key)
        if (str(field(result, "conversation_id")) != conversation or not field(result, "id")
                or str(field(result, "agent_identity_id")) != str(identity.id)
                or field(result, "status") not in {"queued", "sending", "sent", "delivered"}):
            return rejected("Scheduled WhatsApp send unconfirmed")
        return SendResult(success=True, message_id=str(field(result, "id")))
    except Exception as exc:
        from .whatsapp import public_quota_error
        quota = public_quota_error(exc)
        if quota.get("error") == "whatsapp_unanswered_message_limit":
            configured = quota.get("retry_condition") == "configuration"
            error = ("WhatsApp delivery blocked by the current configuration" if configured
                     else "WhatsApp delivery requires a recipient reply")
            return SendResult(success=False, error=error, raw_response={
                "inkbox_no_retry": True, "inkbox_rejected": True, "error": quota["error"],
                "retry_condition": "configuration" if configured else "recipient_reply",
            })
        return rejected("Scheduled WhatsApp send unconfirmed")
