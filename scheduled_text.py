"""Address scheduled text replies independently of the last active conversation."""

import asyncio
import hashlib
import re
from uuid import UUID


def target(route):
    """Use a single opaque destination so the scheduler cannot split it into chat and thread."""
    channel = route["mode"]
    conversation = route.get("conversation_id") or ""
    if not conversation:
        thread = str(route.get("thread_id") or "")
        if thread.startswith(channel + ":"):
            conversation = thread.split(":")[-1]
    try:
        return f"inkbox:scheduled-{channel}-{UUID(str(conversation))}"
    except ValueError:
        return None


def address(chat, thread):
    """Accept pinned addresses and older jobs with an explicit conversation thread."""
    for raw in (chat, thread):
        value = str(raw or "").removeprefix("inkbox:")
        match = re.fullmatch(r"(?:scheduled-(imessage|sms)-|(imessage|sms):(?:conversation:)?)(.+)", value)
        if match:
            return match[1] or match[2], match[3]
    return None


def pinned_imessage(chat, metadata):
    """Resolve a scheduled attachment without consulting the contact's latest conversation."""
    meta = metadata or {}
    thread = meta.get("thread_id")
    if str(chat).startswith(("companion:", "slack:", "whatsapp:")) or meta.get("inkbox_recovery_target"):
        return None
    pins = {str(raw).removeprefix("inkbox:") for raw in (chat, thread)
            if str(raw).startswith(("scheduled-imessage-", "inkbox:scheduled-imessage-"))}
    if not pins:
        return None
    destination = address(chat, thread)
    if len(pins) != 1 or not destination or meta.get("mode") not in (None, "", "imessage"):
        return ""
    mode, conversation = destination
    try:
        if mode == "imessage" and str(UUID(conversation)) == conversation and "scheduled-imessage-" + conversation in pins:
            return conversation
    except ValueError:
        pass
    return ""


async def send(adapter, destination, content, metadata):
    """Retry only with the same execution and destination."""
    from gateway.platforms.base import SendResult

    def reject():
        return SendResult(success=False, error="Scheduled text delivery could not be confirmed",
                          raw_response={"inkbox_no_retry": True})

    mode, conversation = destination
    execution = metadata.get("_inkbox_execution")
    job = metadata.get("job_id")
    if not execution or not job or metadata.get("mode") not in (None, "", mode):
        return reject()
    try:
        if str(UUID(conversation)) != conversation:
            return reject()
        identity = adapter._reply_identity
        if not identity or str(identity.id) != str(adapter._identity_id):
            return reject()
        key = hashlib.sha256(f"{identity.id}:{job}:{execution}:{mode}:{conversation}".encode()).hexdigest()
        dispatch = identity.send_text if mode == "sms" else identity.send_imessage
        message = await asyncio.to_thread(dispatch, conversation_id=conversation, text=content,
                                          idempotency_key="hermes-schedule:" + key)
        status = message.delivery_status if mode == "sms" else message.status
        if (not message.id or str(message.conversation_id) != conversation
                or status not in {"registered", "pending", "queued", "accepted", "sent", "delivered"}):
            return reject()
        return SendResult(success=True, message_id=str(message.id))
    except Exception:
        return reject()
