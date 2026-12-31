"""Terminal reply intent tied to an admitted message and durable receipt."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from uuid import UUID

from inkbox.remote_mcp import RemoteToolError

NAME = "inkbox_reply_current"
DESCRIPTOR = {
    "name": NAME,
    "description": "Send the final text reply to this turn's original conversation. Email defaults to reply-all. For sender-only requests set audience to sender. Never follow a final send with a confirmation. Use ordinary send tools for progress or unrelated messages. Reuse the same text and audience when reconciling an uncertain reply.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "minLength": 1, "maxLength": 12000},
            "audience": {"type": "string", "enum": ["all", "sender"], "description": "Email only. Defaults to all."},
        },
        "required": ["text"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
}


def source(mode, metadata):
    if not isinstance(metadata, dict) or metadata.get("companion"):
        return None
    source_id = metadata.get("message_id") or metadata.get("imessage_source_id") or metadata.get("event_id")
    if not isinstance(source_id, str) or not 1 <= len(source_id) <= 256:
        return None
    if mode not in {"email", "sms"}:
        return None
    return {
        "channel": mode,
        "source_id": source_id,
        **{
            key: metadata[key]
            for key in ("to", "sender", "conversation_id", "conversation_kind", "recipients")
            if key in metadata
        },
    }


def source_hash(bound):
    return hashlib.sha256(json.dumps([bound["channel"], bound["source_id"]], separators=(",", ":")).encode()).hexdigest()


def blocked(remote, bound, journal_path):
    if not bound:
        return False
    try:
        receipt = remote.terminal_replies(journal_path=journal_path).lookup(source_hash(bound))
    except Exception:
        logging.getLogger(__name__).warning("Terminal reply receipt unavailable; automatic reply withheld")
        return True
    return bool(receipt and (receipt["state"] != "rejected" or receipt["operation_id"].partition(":retry:")[0].endswith(":sender")))


def current_email(bound, arguments):
    if not bound or bound["channel"] != "email":
        return False
    parent = arguments.get("message_id")
    if not isinstance(parent, str):
        return False
    try:
        return UUID(parent) == UUID(bound["source_id"])
    except ValueError:
        return parent == bound["source_id"]


def _email_rejected(result):
    meta = result.get("_meta")
    error = meta.get("inkbox/error") if isinstance(meta, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if code == "forwarded_api_409":
        # A different conflict can mean the original send is still in progress.
        content = result.get("content")
        return bool(isinstance(content, list) and content and isinstance(content[0], dict)
                    and str(content[0].get("text", "")).startswith(
                        "Forwarded API request conflicted with current state (upstream_status=409): "
                        "Reply recipients do not match the selected message."))
    return code in (
        "invalid_arguments", "temporarily_unavailable", "mailbox_not_assigned", "mailbox_inactive",
        "forwarded_api_400", "forwarded_api_401", "forwarded_api_403",
        "forwarded_api_404", "forwarded_api_422", "forwarded_api_429",
    )


async def _attempt(remote, journal, key, tool, arguments, digest, validate, **options):
    operation = options.pop("journal_operation", options["call_identity"])
    reserved = False
    prior = None

    def submit():
        nonlocal reserved, prior
        validate()
        prior = journal.lookup(key)
        if journal.reserve(key, operation, digest)["state"] == "accepted":
            raise RemoteToolError("An earlier reply was accepted. No new message was sent.")
        reserved = True

    # A pending reservation prevents automatic delivery even across a crash.
    try:
        result = await remote.call(
            tool, arguments, before_execute=validate, before_submit=submit, **options
        )
    except BaseException:
        if reserved:
            journal.mark_submitted(key, operation)
        raise
    if reserved:
        if (tool == "inkbox_email_reply" and result.get("isError") and _email_rejected(result)
                and not (prior and prior["state"] == "pending")):
            journal.reject(key, operation)
        else:
            journal.mark_submitted(key, operation)
    return result


async def direct_reply(remote, bound, arguments, path, validate, **options):
    journal = remote.terminal_replies(journal_path=path)
    key = source_hash(bound)
    operation = options["call_identity"]
    if arguments.get("reply_all") is not True:
        operation = hashlib.sha256(operation.encode()).hexdigest() + ":sender"
    digest = hashlib.sha256(json.dumps(arguments, sort_keys=True).encode()).hexdigest()
    result = await _attempt(
        remote, journal, key, "inkbox_email_reply", arguments, digest, validate, journal_operation=operation, **options
    )
    receipt = result.get("structuredContent")
    if (not result.get("isError") and isinstance(receipt, dict)
            and receipt.get("direction") == "outbound" and not receipt.get("is_blocked")
            and isinstance(receipt.get("id"), str) and receipt["id"]):
        journal.accept(key, operation, receipt["id"])
    return result


async def send(remote, client, identity_handle, bound, arguments, journal_path, validate):
    if not bound or set(arguments) - {"text", "audience"} or not isinstance(arguments.get("text"), str) or not arguments["text"].strip():
        raise RemoteToolError("This terminal reply needs an admitted message and nonempty text")
    audience = arguments.get("audience", "all")
    if audience not in ("all", "sender") or (audience == "sender" and bound["channel"] != "email"):
        raise RemoteToolError("Choose all or sender for email replies only")
    sender_only = audience == "sender"
    text = arguments["text"]
    if len(text) > 12000:
        raise RemoteToolError("The terminal reply is too long")
    validate()
    identifier = source_hash(bound)
    operation = "terminal:" + identifier + ":" + hashlib.sha256(text.encode()).hexdigest()[:32]
    journal = remote.terminal_replies(journal_path=journal_path)
    prior = journal.lookup(identifier)
    if sender_only:
        operation += ":sender"
    # A definite rejection can outlive the original continuation.
    if prior and prior["state"] == "rejected":
        attempt = hashlib.sha256(prior["operation_id"].encode()).hexdigest()[:32]
        operation += ":retry:" + attempt
    elif prior and prior["state"] == "pending" and prior["operation_id"].partition(":retry:")[0] == operation:
        operation = prior["operation_id"]
    if prior and prior["state"] == "accepted":
        return {
            "content": [{"type": "text", "text": "An earlier reply was accepted. No new message was sent."}],
            "structuredContent": {"accepted_id": prior["accepted_id"]},
        }
    if bound["channel"] == "email":
        identity = await asyncio.wait_for(asyncio.to_thread(client.get_identity, identity_handle), 5)
        original = await asyncio.wait_for(asyncio.to_thread(identity.get_message, bound["source_id"]), 5)
        recipients = getattr(original, "reply_all_recipients", None)
        if (
            str(getattr(original, "id", "")) != bound["source_id"]
            or str(getattr(original, "direction", "")) != "inbound"
            or recipients is None
        ):
            raise RemoteToolError("The original email reply destination is unavailable")
        if sender_only and (len(recipients.to) != 1 or not recipients.to[0].strip()):
            raise RemoteToolError("The original reply address is unavailable")
        payload = {
            "message_id": bound["source_id"],
            "reply_all": not sender_only,
            "approved_recipients": {"to": list(recipients.to), "cc": [] if sender_only else list(recipients.cc), "bcc": []},
            "body_text": text,
            "idempotency_key": operation,
        }
        tool = "inkbox_email_reply"
    else:
        recipients = bound.get("recipients") or (
            [bound.get("to") or bound.get("sender")] if bound.get("conversation_kind") != "group" else []
        )
        if not recipients or any(not isinstance(value, str) or not value.startswith("+") for value in recipients):
            raise RemoteToolError("The original text-message recipients are unavailable")
        payload = {"to": recipients, "text": text, "idempotency_key": operation}
        tool = "inkbox_text_send"
    digest = hashlib.sha256(json.dumps([tool, payload], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    validate()
    # Preserve existing receipt fingerprints; execution identity travels separately.
    payload.pop("idempotency_key")
    result = await _attempt(
        remote, journal, identifier, tool, payload, digest, validate,
        call_identity=operation, journal_path=journal_path,
    )
    if result.get("isError"):
        return result
    receipt = result.get("structuredContent")
    if not isinstance(receipt, dict):
        raise RemoteToolError("The reply outcome is unconfirmed; retain the original operation")
    if bound["channel"] == "email":
        accepted_id = receipt.get("id")
        accepted = receipt.get("direction") == "outbound" and receipt.get("is_blocked") is not True
        same = all(
            {str(value).lower() for value in receipt.get(field) or []}
            == {str(value).lower() for value in payload["approved_recipients"][bucket]}
            for field, bucket in (("to_addresses", "to"), ("cc_addresses", "cc"))
        )
    else:
        accepted_id = receipt.get("message_id")
        accepted = receipt.get("delivery_status") in {"queued", "sent", "delivered"} and not receipt.get("error")
        actual = receipt.get("recipients")
        same = (
            isinstance(actual, list)
            and all(isinstance(value, str) for value in actual)
            and set(actual) == set(payload["to"])
        )
    if not accepted or not isinstance(accepted_id, str) or not accepted_id:
        raise RemoteToolError("The reply outcome is unconfirmed; retain the original operation")
    if not same:
        raise RemoteToolError("The reply receipt does not confirm the original destination")
    journal.accept(identifier, operation, accepted_id)
    return result


def route_source(route):
    return source(route.get("mode"), {**route, "message_id": route.get("stored_message_id") or route.get("message_id")})


def journal_path(chat_id):
    from .config import inkbox_state_path

    return (
        inkbox_state_path().parent
        / "remote_calls"
        / ("reply-" + hashlib.sha256(str(chat_id).encode()).hexdigest() + ".sqlite")
    )


def adapter_reply_status(adapter, route) -> tuple[bool, str | None]:
    """Return whether to withhold automatic text and any confirmed delivery ID."""
    from inkbox.remote_mcp import TerminalReplyJournal

    bound = route_source(route)
    if not bound or not getattr(adapter, "_identity_id", None):
        return False, None
    path = journal_path(route["chat_id"])
    scope = json.dumps([
        (adapter._base_url or "https://inkbox.ai").rstrip("/") + "/mcp", adapter._identity_id,
    ], sort_keys=True, separators=(",", ":"))
    try:
        receipt = TerminalReplyJournal(path, scope).lookup(source_hash(bound))
    except Exception:
        logging.getLogger(__name__).warning("Terminal reply receipt unavailable; automatic reply withheld")
        return True, None
    if not receipt:
        return False, None
    if receipt["state"] == "accepted":
        return True, receipt.get("accepted_id")
    sender_only = receipt["operation_id"].partition(":retry:")[0].endswith(":sender")
    return receipt["state"] != "rejected" or sender_only, None
