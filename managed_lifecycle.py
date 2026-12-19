"""Activity and admission fences for a supervised plugin."""
from .managed_work import _MODEL_FAILURES


def _uncertain(value):
    if isinstance(value, dict):
        from .managed_inbox import execution_stopped
        if execution_stopped(value.get("execution_boot_id"), value.get("execution_owner_id")):
            return False
        if value.get("fenced"):
            return False
        return value.get("state") in {"uncertain", "submitting", "control_submitting"} or any(_uncertain(v) for v in value.values())
    return isinstance(value, list) and any(_uncertain(v) for v in value)


def status(adapter):
    active = int(getattr(adapter, "_managed_ingress", 0))
    reasons = []
    unsettled = review_required = 0
    failure = None
    receiver = getattr(adapter, "_managed_receiver", None)
    if receiver is not None:
        summary = receiver.inbox.summary()
        failure = receiver.inbox.latest_failure()
        active += summary["pending"] + summary["active"]
        # Finished deliveries with an unknown outcome are reported apart from `unknown`; they cannot keep the agent busy.
        unsettled, review_required = summary["unsettled"], summary["review_required"]
        if any(task.done() for task in receiver.tasks):
            reasons.append("inbox_loop_stopped")
    for name in ("_pending_sms_text_batch_tasks", "_a2a_admission_tasks"):
        tasks = getattr(adapter, name, {})
        if isinstance(tasks, dict):
            tasks = tasks.values()
        active += sum(not task.done() for task in tasks)
    active += sum(getattr(adapter, "_hosted_post_call_active_chats", {}).values())
    inbound = getattr(adapter, "_inbound_events", None)
    if inbound is not None:
        active += inbound.pending()
    for name in ("_companion", "_native_turns"):
        receiver = getattr(adapter, name, None)
        if receiver is None:
            continue
        active += sum(not task.done() for task in receiver.tasks.values())
        active += sum(not task.done() for task in receiver.outbound)
        if _uncertain(list(receiver.rows.values())):
            reasons.append("companion_turn" if name == "_companion" else "native_turn")
        from .managed_inbox import FAILURE_CODES
        for row in receiver.rows.values():
            for turn in row.get("turns", []):
                if (turn.get("error_code") in FAILURE_CODES
                        and turn.get("rejected_unix_ms", 0) > (failure or {}).get("finished_unix_ms", 0)):
                    failure = {"event_id": None, "code": turn["error_code"], "finished_unix_ms": turn["rejected_unix_ms"]}
    ordinary = getattr(adapter, "_ordinary_delivery_failure", None)
    if ordinary and ordinary["finished_unix_ms"] > (failure or {}).get("finished_unix_ms", 0):
        failure = ordinary
    # A later successful agent turn means the agent has recovered from a model refusal; a sender
    # rejection stays until it is dismissed.
    if (failure and failure["code"] in set(_MODEL_FAILURES.values())
            and getattr(adapter, "_last_turn_success_unix_ms", 0) > failure["finished_unix_ms"]):
        failure = None
    return {"ready": bool(adapter.is_connected) and not getattr(adapter, "_managed_draining", False),
            "active": active, "unknown": bool(reasons), "unsettled": unsettled, "review_required": review_required,
            **({"unknown_reasons": reasons} if reasons else {}),
            **({"last_delivery_failure": failure} if failure else {})}
