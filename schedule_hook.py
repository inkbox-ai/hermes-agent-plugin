"""Bind scheduled replies to their conversation and protect email creation from replay."""

from __future__ import annotations

import hashlib
import json
import os

from . import scheduled_email
from .config import inkbox_state_path, read_runtime_config


def is_create(tool_name, args):
    return (
        tool_name == "cronjob_manage" and isinstance(args, dict)
        and str(args.get("action", "")).strip().lower() == "create"
    )


def email_route(turn):
    if turn and turn[2] == "inkbox" and turn[3].get("mode") == "email" and not turn[3].get("companion"):
        return turn[3]
    return None


def _original_text_job(reference, source):
    # A job can be edited from a different chat, even by the same contact.
    try:
        from cron.jobs import resolve_job_ref

        job = resolve_job_ref(reference) or {}
        origin = job.get("origin") or {}
        thread = source.get("session_thread_id") or source.get("thread_id")
        if (thread and source.get("chat_id") and origin.get("platform") == "inkbox"
                and origin.get("chat_id") == source["chat_id"] and origin.get("thread_id") == thread):
            return job.get("id")
    except Exception:
        return None
    return None


def modify(owner, key, tool_call_id, args):
    """Apply the default and requester block before Hermes checks approval."""
    update = str(args.get("action", "")).strip().lower() == "update"
    deliver = args.get("deliver") or ""
    parts = deliver if isinstance(deliver, (list, tuple)) else [deliver]
    targets = {target.strip().lower() for part in parts for target in str(part).split(",") if target.strip()}
    origin = bool(targets & {"origin", "inkbox"})
    if update and not origin:
        return None
    if tool_call_id and key in owner.native_only_turns:
        return None
    turn = owner.turns.get(key)
    if turn is None or not tool_call_id:
        return {"action": "block", "message": "An active native turn is required to change this schedule."}
    source = turn[3]
    if turn[2] != "inkbox" or source.get("companion") or source.get("mode") not in ("email", "imessage", "sms"):
        return None
    if origin and targets - {"origin", "inkbox"}:
        return {"action": "block", "message": "Schedule the original conversation separately from other destinations."}
    if source.get("mode") in ("imessage", "sms") and (not targets or origin):
        from .scheduled_text import target

        destination = target(source)
        if not destination:
            return {"action": "block", "message": "No verified text conversation for this schedule."}
        changes = {"deliver": destination}
        if update:
            job_id = _original_text_job(args.get("job_id"), source)
            if not job_id or owner.turns.get(key) is not turn:
                return {"action": "block", "message": "Edit this schedule in its original text conversation or recreate it."}
            changes["job_id"] = job_id
        return {"action": "modify", "args": changes}
    route = email_route(turn)
    if route is None:
        return None
    if update or args.get("no_agent") or not args.get("prompt"):
        if origin or not targets:
            return {"action": "block", "message": "To reply to this email, create a new schedule with a prompt and agent enabled."}
        return None
    source_id = route.get("stored_message_id") if route.get("conversation_kind") != "group" else None
    try:
        task = args["prompt"]
        if origin:
            task += "\nEmail the final result to the original requester once, using the original email context."
        prompt, attached = scheduled_email.prepare(read_runtime_config(), task, source_id)
        if origin and not attached:
            return {"action": "block", "message": "No verified email conversation for this schedule."}
    except ValueError as error:
        return {"action": "block", "message": str(error)}
    except Exception:
        # Hermes otherwise logs a failed approval hook and runs the tool anyway.
        return {"action": "block", "message": "Could not prepare the email schedule safely."}
    with owner.lock:
        if owner.turns.get(key) is not turn:
            return {"action": "block", "message": "The email turn ended before scheduling."}
        if not attached:
            owner.schedule_warnings.add((*key, tool_call_id))
    changes = {"prompt": prompt}
    if not targets or origin:
        changes["deliver"] = "local"
    return {"action": "modify", "args": changes}


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _error(message):
    return json.dumps({"success": False, "error": message})


def execute(owner, tool_name, args, original_args, next_call, session_id="", turn_id="", tool_call_id="", **kwargs):
    """A native create is local. Never dispatch it again after losing its receipt."""
    if not is_create(tool_name, args) or args.get("no_agent") or not args.get("prompt"):
        return next_call(args)
    key = (session_id, turn_id)
    if tool_call_id and key in owner.native_only_turns:
        return next_call(args)
    turn = owner.turns.get(key)
    if turn is None or not tool_call_id:
        return _error("The schedule has no current native turn.")
    route = email_route(turn)
    if route is None:
        return next_call(args)

    # In the agent loop middleware wraps pre_tool_call. Direct native dispatch
    # applies it first, so use original_args for a stable request identity.
    operation = (*key, tool_call_id)
    try:
        digest = _digest([os.environ["INKBOX_HOSTED_ACTIVATION_ID"], *operation])
        request = _digest([route.get("stored_message_id"), original_args])
        folder = inkbox_state_path().parent / "remote_calls" / "cron"
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        path = folder / digest
        if owner.turns.get(key) is not turn:
            return _error("The email turn ended before scheduling.")
        try:
            receipt = path.open("x", encoding="utf-8")
        except FileExistsError:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["request"] != request:
                return _error("Conflicting schedule retry. Inspect existing jobs before proceeding.")
            return json.dumps(saved["result"])
        with receipt:
            # Persist the reservation before a possible side effect. An empty or
            # incomplete file means a human must reconcile the native job list.
            directory = os.open(folder, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            if owner.turns.get(key) is not turn:
                return _error("The email turn ended before scheduling.")
            result = json.loads(next_call(args))
            if operation in owner.schedule_warnings:
                result["requester_warning"] = scheduled_email.WARNING
            # Do not copy the prompt or message details to the replay journal.
            replay = {k: result[k] for k in ("success", "job_id", "requester_warning") if k in result}
            replay["notice"] = "This create was already attempted. Check the job's registration before confirming."
            json.dump({"request": request, "result": replay}, receipt)
            receipt.flush()
            os.fsync(receipt.fileno())
            return json.dumps(result)
    except Exception:
        # Hermes falls through to the real tool if middleware raises.
        return _error("Unconfirmed schedule. Check the native job list before retrying.")
