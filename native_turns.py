"""Durable ordinary Slack and native iMessage turns owned by the Hermes adapter."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import time

from gateway.platforms.base import MessageEvent, MessageType, SendResult

logger = logging.getLogger(__name__)

try:
    from .companion import CompanionReceiver, digest, read_checkpoint
    from .conversation import approval_reply, conversation_control, reply_route
    from .imessage_state import bind_context, clear_context, turn_lock, validate_reply_target, ReplyPreflightError
    from .slack import send_reply
except ImportError:  # pragma: no cover - direct local import
    from companion import CompanionReceiver, digest, read_checkpoint
    from conversation import approval_reply, conversation_control, reply_route
    from imessage_state import bind_context, clear_context, turn_lock, validate_reply_target, ReplyPreflightError
    from slack import send_reply


def _whatsapp_attempt_rows(turn):
    rows = [item for item in (turn.get("whatsapp_send_attempts") or {}).values() if isinstance(item, dict)]
    singular = turn.get("whatsapp_send_attempt")
    if isinstance(singular, dict) and all(item.get("key") != singular.get("key") for item in rows):
        rows.append(singular)
    return rows


def _unsupported_whatsapp_turn(turn):
    from .whatsapp import unsupported_context
    route = turn.get("route", {})
    if route.get("mode") != "whatsapp":
        return False
    if unsupported_context(route) or (turn.get("event", {}).get("source", {}).get("chat_type") == "group" and not route.get("is_group")):
        return True
    for attempt in _whatsapp_attempt_rows(turn):
        payload = attempt.get("payload", {})
        if unsupported_context(payload) or ("to" in payload and not isinstance(payload["to"], str)):
            return True
    return False


def _fenced_whatsapp_delivery(turn, state):
    """Keep a rejected or still-unresolved attempt ahead of a later outreach result."""
    rows = _whatsapp_attempt_rows(turn)
    if state == "uncertain" or any(item.get("state") == "uncertain" for item in rows):
        return "uncertain"
    if state == "sending" or any(item.get("state") == "sending" for item in rows):
        return "sending"
    from .whatsapp_tools import _destination
    source = _destination({"conversation_id": turn["route"]["conversation_id"]}, turn["route"])
    if any(item.get("state") == "rejected" and _destination(item.get("payload"), turn["route"]) == source for item in rows):
        return "rejected"
    return state


class NativeTurns(CompanionReceiver):
    """Serial native host admission, checkpointed answers, and immutable routes.

    This queue never creates a host session for a native iMessage subthread.
    One ordinary conversation owns one queue, irrespective of reply ancestry.
    """

    quiet_seconds = .75
    max_burst_seconds = 2.0
    max_burst_sources = 8
    max_burst_characters = 4000
    max_delivery_notices = 8

    def __init__(self, adapter, root):
        super().__init__(adapter, root)
        self.changed: dict[str, asyncio.Event] = {}
        self.events: dict[str, MessageEvent] = {}
        self.monitors: dict[str, asyncio.Task] = {}
        self.delivery_status: dict[str, dict] = {}
        self.unconfirmed_controls: dict[str, tuple[str, str]] = {}
        self._managed_turns = {}

    def _save(self, row):
        super()._save(row)
        if not self._managed_turns:
            return
        for turn in row["turns"]:
            if turn.get("state") in {"done", "cancelled", "uncertain", "quarantined"} or row.get("blocked"):
                finished = self._managed_turns.pop((row["key"], turn["id"]), None)
                if finished is not None and not finished.done():
                    finished.set_result(turn["state"] == "done")

    def _track_managed_turn(self, row, turn):
        """Keep refresh available until this exact queued input has settled."""
        from . import managed_work

        key = (row["key"], turn["id"])
        finished = self._managed_turns[key] = asyncio.get_running_loop().create_future()

        async def wait():
            try:
                if not await finished:
                    if turn.get("error_code") == "native_dispatch_failed":
                        raise managed_work.DeliveryFailed("native_dispatch_failed")
                    raise RuntimeError("Queued conversation turn did not complete")
            finally:
                self._managed_turns.pop(key, None)

        task = managed_work.spawn(wait())
        self.dispatches.add(task)
        task.add_done_callback(self.dispatches.discard)

    async def start(self):
        from .host_fencing import observe_native_workers
        observe_native_workers(self._host_owner())
        self._acquire()
        status_path = self.root / "delivery-status"
        if status_path.exists():
            saved = read_checkpoint(status_path)
            if saved.get("version") != 1 or not isinstance(saved.get("messages"), dict):
                raise ValueError("Invalid native delivery status checkpoint")
            self.delivery_status = saved["messages"]
        for path in self.root.glob("*.json"):
            row = read_checkpoint(path)
            if row.get("key") != path.stem:
                raise ValueError("Invalid native turn checkpoint")
            self.rows[row["key"]] = row
            for control, state in row.get("controls", {}).items():
                if state == "submitting":
                    row["controls"][control] = "uncertain"
            for turn in row["turns"]:
                if _unsupported_whatsapp_turn(turn):
                    turn["state"] = "quarantined"
                    turn["reply_suppressed"] = "unsupported_whatsapp_context"
                # A new process holds the exclusive owner lock. Do not replay
                # an ambiguous model/tool/send attempt, but retain its evidence.
                uncertain_effect = (turn.get("reply_delivery_state") in {"sending", "uncertain"}
                    or turn.get("explicit_delivery_state") in {"sending", "uncertain"}
                    or any(item.get("state") in {"sending", "uncertain"}
                           for item in turn.get("media_deliveries", {}).values()))
                if (turn["state"] in {"running", "sending", "control_submitting"}
                        or (turn["state"] == "pending" and (turn.get("native_admission") or {}).get("receipt"))
                        or (turn["state"] in {"pending", "answer_ready"} and uncertain_effect)):
                    turn["state"] = "uncertain"
                if turn["state"] == "cancelled" and "fenced" not in turn:
                    # Older active-stop checkpoints always stored a fence result;
                    # only pending cancellation or rejected admission omitted it.
                    # Retain a negative result before discarding session evidence.
                    turn["fenced"] = not any(field in turn for field in (
                        "session_id", "worker_completion", "answer", "rendered", "sent", "deliveries",
                        "explicit_sends", "explicit_delivery_state", "media_deliveries", "preflight_failure",
                    ))
                turn.pop("session_id", None)
                if turn["state"] == "cancelled":
                    self._release_context(row, turn)
                if self._settled_proof(turn):
                    turn["fenced"] = True
                if ((uncertain_effect and (turn.get("stop_worker_completion") or not self._settled_proof(turn)))
                        or (turn["state"] in {"uncertain", "cancelled"} and not turn.get("fenced"))):
                    row["blocked"] = True
                    row["error"] = "Original worker or delivery ownership is uncertain; no automatic replay"
            if row.get("blocked") and not any(
                (turn["state"] in {"running", "sending", "uncertain", "cancelled"} and not turn.get("fenced"))
                or ((turn.get("stop_worker_completion") or not self._settled_proof(turn)) and (
                    turn.get("reply_delivery_state") in {"sending", "uncertain"}
                    or turn.get("explicit_delivery_state") in {"sending", "uncertain"}
                    or any(item.get("state") in {"sending", "uncertain"} for item in turn.get("media_deliveries", {}).values())))
                for turn in row["turns"]
            ):
                row.pop("blocked", None)
            self._save(row)
            self._restore_delivery_records(row)
            self._kick(row)

    def _event_from_turn(self, row, turn):
        value = turn["event"]
        source = self.adapter.build_source(**{**value["source"], "message_id": turn["id"]})
        event = MessageEvent(text=value["text"], message_type=MessageType.TEXT, source=source,
                             message_id=turn["id"], metadata=copy.deepcopy(value["metadata"]),
                             raw_message={"_inkbox_native_turn": turn["id"], "_inkbox_native_key": row["key"]},
                             channel_prompt=value.get("channel_prompt"), auto_skill=value.get("auto_skill"),
                             media_urls=value.get("media_urls") or [], media_types=value.get("media_types") or [])
        self._restore_admission_time(event, turn)
        event.allow_gateway_control = False
        return event

    def _serialize(self, event):
        source = event.source
        return {"text": event.text, "metadata": copy.deepcopy(event.metadata or {}),
                "source": {key: getattr(source, key) for key in (
                    "chat_id", "chat_name", "chat_type", "thread_id", "user_id", "user_id_alt", "user_name", "message_id",
                ) if hasattr(source, key)},
                "channel_prompt": getattr(event, "channel_prompt", None), "auto_skill": getattr(event, "auto_skill", None),
                "media_urls": getattr(event, "media_urls", None), "media_types": getattr(event, "media_types", None)}

    async def accept(self, event):
        from .hosted_conversation import attach, has_history, scope_thread
        self._require_owner()
        attach(self.adapter, event)
        scope_thread(event)
        route = event.metadata["inkbox_reply_route"]
        if _unsupported_whatsapp_turn({"route": route, "event": self._serialize(event)}):
            return
        # Native authorization happens before activity and before receipt ACK.
        owner = self._host_owner()
        check = getattr(owner, "_is_user_authorized", None)
        if not callable(check):
            raise RuntimeError("Native channel turns require Hermes authorization")
        if not check(event.source):
            return
        key = digest(json.dumps([str(event.source.chat_id), route["mode"], route.get("conversation_id")]))
        row = self.rows.setdefault(key, {"version": 1, "key": key, "state": "ordinary", "turns": [], "chat_id": str(event.source.chat_id)})
        source_id = str(event.message_id)
        if self.acknowledge_control(source_id):
            return
        if self.acknowledge_source(source_id):
            return
        control_fingerprint = digest(json.dumps({"source": self._serialize(event)["source"], "route": route}, sort_keys=True))
        control_owner = (self.active.get(row["chat_id"]) or {}).get("id", source_id)
        if source_id in self.unconfirmed_controls and self.unconfirmed_controls[source_id] != (control_fingerprint, control_owner):
            raise RuntimeError("Unconfirmed control receipt changed; no native control attempted")
        text = self._control_text_for_route(route, event)
        command = conversation_control(text) or text.split(maxsplit=1)[:1] in [["/approve"], ["/deny"]]
        if await self.control(event, row):
            row.setdefault("controls", {})[source_id] = "consumed"
            self._save(row)
            return
        if source_id in self.unconfirmed_controls and not command:
            # A retried prompt answer cannot become ordinary work if the
            # original native prompt has meanwhile been withdrawn.
            row.setdefault("controls", {})[source_id] = "not_owner"
            self.unconfirmed_controls.pop(source_id, None)
            self._save(row)
            return
        if command:
            if self.active.get(row["chat_id"]):
                pending = [turn for turn in row["turns"] if turn["state"] == "pending"
                           and self._same_control_scope(route, turn["route"])]
                scoped_stop = route["mode"] == "whatsapp" and text.casefold() in {"/stop", "/cancel"}
                if scoped_stop:
                    for turn in pending:
                        turn.update(state="cancelled", fenced=True)
                row.setdefault("controls", {})[source_id] = "consumed" if scoped_stop else "not_owner"
                self._save(row)
                if scoped_stop:
                    for turn in pending:
                        self._release_context(row, turn)
                self.unconfirmed_controls.pop(source_id, None)
            else:
                control_turn = next((turn for turn in row["turns"] if turn["id"] == source_id), None)
                if control_turn is None:
                    control_turn = {"id": source_id, "state": "control_submitting", "event": self._serialize(event),
                                    "source_ids": [source_id], "route": copy.deepcopy(route)}
                    row["turns"].append(control_turn)
                self._checkpoint_control(event, row, source_id, control_turn, source_id)
                if text.casefold() in {"/stop", "/cancel", "/clear", "/new"}:
                    for pending in row["turns"]:
                        if pending["state"] == "pending" and self._same_control_scope(route, pending["route"]):
                            pending.update(state="cancelled", fenced=True)
                    self._checkpoint_control(event, row, source_id, control_turn, source_id)
                    self.changed.setdefault(key, asyncio.Event()).set()
                    for pending in row["turns"]:
                        if pending["state"] == "cancelled":
                            self._release_context(row, pending)
                # The next operation crosses the actual native effect boundary.
                self.unconfirmed_controls.pop(source_id, None)
                await self._forward_checkpointed_control(event, text, control_turn, row, source_id)
                control_turn["state"] = "done"
                row["controls"][source_id] = "consumed"
            self._save(row)
            self._kick(row)
            return
        turn = {"id": source_id, "state": "pending", "event": self._serialize(event), "source_ids": [source_id],
                "first_at": time.time(), "last_at": time.time(), "route": copy.deepcopy(route)}
        row["turns"].append(turn)
        try:
            self._save(row)
        except BaseException:
            # A failure before publication can be retried as a fresh receipt.
            # After atomic replacement, retain the row and its context owner;
            # a duplicate must retry the durable checkpoint before ACK/kick.
            try:
                saved = read_checkpoint(self.root / (key + ".json"))
                published = any(item == turn for item in saved.get("turns", []))
            except FileNotFoundError:
                published = False
            except (OSError, ValueError):
                published = True  # Unreadable storage is not proof of absence.
            if not published:
                row["turns"].remove(turn)
                self._discard_empty_row(row)
            raise
        if has_history(event):
            self._track_managed_turn(row, turn)
        self.changed.setdefault(key, asyncio.Event()).set()
        if row.get("blocked") and row["chat_id"] not in self.active:
            await self._recover_fenced_native(row)
        self._kick(row)
        return True

    def _discard_empty_row(self, row):
        if not row["turns"] and not row.get("controls") and self.rows.get(row["key"]) is row:
            self.rows.pop(row["key"])

    def _checkpoint_control(self, event, row, source_id, control_turn=None, native_owner=None):
        """Retain retry authority only until this process attempts a native effect."""
        fingerprint = digest(json.dumps({"source": self._serialize(event)["source"],
            "route": event.metadata["inkbox_reply_route"]}, sort_keys=True))
        proof = (fingerprint, native_owner or source_id)
        previous = self.unconfirmed_controls.get(source_id)
        if previous is not None and previous != proof:
            raise RuntimeError("Unconfirmed control receipt changed; no native control attempted")
        self.unconfirmed_controls[source_id] = proof
        row.setdefault("controls", {})[source_id] = "submitting"
        try:
            self._save(row)
        except BaseException:
            try:
                saved = read_checkpoint(self.root / (row["key"] + ".json"))
                published = saved.get("controls", {}).get(source_id) == "submitting"
                if control_turn is not None:
                    published = published and any(item == control_turn for item in saved.get("turns", []))
            except FileNotFoundError:
                published = False
            except (OSError, ValueError):
                published = True  # Unreadable storage is not proof of absence.
            if not published:
                row["controls"].pop(source_id, None)
                if control_turn is not None:
                    row["turns"].remove(control_turn)
                self.unconfirmed_controls.pop(source_id, None)
                self._discard_empty_row(row)
            raise

    def _release_context(self, row, turn):
        self.adapter._conversation_state().release(row["chat_id"], turn["id"])

    def _kick(self, row):
        key = row["key"]
        if self.closed or key in self.tasks or row.get("blocked") or "submitting" in row.get("controls", {}).values():
            return
        channel = row["turns"][0]["route"]["mode"] if row["turns"] else None
        if channel == "slack" and not getattr(self.adapter, "_slack_enabled", False):
            return
        if channel == "imessage" and not getattr(self.adapter, "_imessage_threaded_replies", False):
            return
        task = asyncio.create_task(self._drain(row))
        self.tasks[key] = task
        def done(finished):
            self.tasks.pop(key, None)
            if not finished.cancelled() and finished.exception() is not None:
                row["blocked"] = True
                row["error"] = f"Native queue failed ({type(finished.exception()).__name__}); inspect the original turn"
                self._save(row)
            elif not self.closed and any(turn["state"] in {"pending", "answer_ready"} for turn in row["turns"]):
                self._kick(row)
        task.add_done_callback(self._work_completed)
        task.add_done_callback(done)

    async def _batch(self, row, turn):
        if turn.get("native_admission") or (turn["event"].get("metadata") or {}).get("inkbox_history"):
            return
        if turn["route"]["mode"] not in {"imessage", "whatsapp"} or turn["event"].get("media_urls") or turn["route"].get("whatsapp_media_ids") or turn["route"].get("reaction"):
            return
        signal = self.changed.setdefault(row["key"], asyncio.Event())
        while True:
            if turn["state"] != "pending":
                return
            tail = row["turns"][row["turns"].index(turn) + 1:]
            for candidate in tail:
                route, next_route = turn["route"], candidate["route"]
                compatible = (candidate["state"] == "pending" and not candidate.get("native_admission")
                              and not candidate["event"].get("media_urls")
                              and not next_route.get("whatsapp_media_ids") and not next_route.get("reaction")
                              and all(route.get(key) == next_route.get(key) for key in (
                                  "mode", "author", "conversation_id", "reply_to_message_id", "thread_id", "thread_root_message_id",
                              )))
                if (not compatible or (candidate["event"].get("metadata") or {}).get("inkbox_history")
                        or candidate["first_at"] - turn["first_at"] >= self.max_burst_seconds
                        or len(turn["source_ids"]) + len(candidate["source_ids"]) > self.max_burst_sources
                        or len(turn["event"]["text"]) + len(candidate["event"]["text"]) + 1 > self.max_burst_characters):
                    return
                turn["event"]["text"] += "\n" + candidate["event"]["text"]
                turn["source_ids"].extend(candidate["source_ids"])
                for key in ("imessage_event_ids", "imessage_sources"):
                    turn["route"].setdefault(key, []).extend(next_route.get(key, []))
                if route["mode"] == "whatsapp":
                    turn["route"].setdefault("whatsapp_sources", []).extend(copy.deepcopy(next_route.get("whatsapp_sources", [])))
                    turn["route"]["agent_mentioned"] = route.get("agent_mentioned") is True or next_route.get("agent_mentioned") is True
                    if next_route.get("whatsapp_reply_target"):
                        turn["route"]["whatsapp_reply_target"] = next_route["whatsapp_reply_target"]
                turn["event"]["metadata"]["inkbox_reply_route"] = copy.deepcopy(turn["route"])
                turn["last_at"] = candidate["last_at"]
                row["turns"].remove(candidate)
                self._save(row)
            timeout = min(turn["last_at"] + self.quiet_seconds, turn["first_at"] + self.max_burst_seconds) - time.time()
            if timeout <= 0:
                return
            signal.clear()
            try:
                await asyncio.wait_for(signal.wait(), timeout)
            except TimeoutError:
                return

    async def _notify(self, row, turn, state):
        tracker = getattr(self.adapter, "_slack_activity", None)
        if tracker:
            await tracker.notify(row["chat_id"], turn["route"]["mode"], turn["route"], state)

    async def _monitor(self, row, turn, event):
        waiting = False
        while self.active.get(row["chat_id"]) is turn:
            current = self.adapter._pending_conversation_control(event.source)
            if current != waiting:
                await self._notify(row, turn, "waiting" if current else "resumed")
                waiting = current
            await asyncio.sleep(.1)

    async def _drain(self, row):
        for turn in row["turns"]:
            if _unsupported_whatsapp_turn(turn):
                turn["state"] = "quarantined"
                turn["reply_suppressed"] = "unsupported_whatsapp_context"
                self._save(row)
                continue
            if row.get("blocked") or "submitting" in row.get("controls", {}).values():
                return
            if turn["state"] not in {"pending", "answer_ready"}:
                continue
            if turn["state"] == "answer_ready":
                await self._notify(row, turn, "accepted")
                await self._recover_answer(row, turn)
                await self._notify(row, turn, "completed" if turn["state"] == "done" else "failed")
                if turn["state"] != "done":
                    return
                continue
            # Re-read the durable deadline on restart, before preparing any
            # context or taking an active turn slot.
            retry_at = turn.get("admission_retry_at", 0)
            if retry_at > time.time():
                signal = self.changed.setdefault(row["key"], asyncio.Event())
                signal.clear()
                try:
                    await asyncio.wait_for(signal.wait(), min(60, retry_at - time.time()))
                except TimeoutError:
                    pass
                return
            turn.pop("admission_retry_at", None)
            await self._batch(row, turn)
            if turn["state"] != "pending":
                continue
            self._prepare_delivery_context(row, turn)
            event = self._event_from_turn(row, turn)
            await self._wait_for_idle(event)
            if turn["route"]["mode"] == "whatsapp":
                from .whatsapp import refresh_media
                await refresh_media(self.adapter, event, turn["route"].get("whatsapp_media_ids", []))
            if turn["state"] != "pending":
                continue
            if row.get("blocked") or "submitting" in row.get("controls", {}).values():
                return
            while self.active.get(row["chat_id"]) is not None and not self.closed:
                await asyncio.sleep(.01)
            if turn["state"] != "pending" or self.closed:
                continue
            if row.get("blocked") or "submitting" in row.get("controls", {}).values():
                return
            from .hosted_conversation import ContextRetryable, ContextUnavailable, refresh_pending
            if not turn.get("native_admission"):
                try:
                    moved = await refresh_pending(self.adapter, event, final_attempt=bool(turn.get("context_failures")))
                except ContextUnavailable as exc:
                    if turn["state"] == "pending":
                        if isinstance(exc, ContextRetryable):
                            if not turn.get("context_failures"):
                                turn.update(context_failures=1, admission_retry_at=time.time() + self.retry_delay)
                                self._save(row)
                                logger.warning("Conversation refresh failed, one final attempt in %g seconds", self.retry_delay)
                                return
                            logger.error("Final conversation refresh failed")
                        turn.update(state="cancelled", fenced=True, error_code="native_dispatch_failed",
                                    rejected_unix_ms=int(time.time() * 1000))
                        self._save(row)
                        self._release_context(row, turn)
                    continue
                turn.pop("context_failures", None)
                if moved and turn["state"] == "pending":
                    turn["event"]["source"]["thread_id"] = event.source.thread_id
                    turn["event"]["metadata"] = copy.deepcopy(event.metadata)
                    self._save(row)
                    await self._wait_for_idle(event)
                if turn["state"] != "pending" or self.closed:
                    continue
                if row.get("blocked") or "submitting" in row.get("controls", {}).values() or self.active.get(row["chat_id"]):
                    return
            self._require_owner()
            turn["state"] = "running"
            self._save(row)
            self.active[row["chat_id"]] = turn
            self.events[turn["id"]] = event
            event._inkbox_host_dispatched = False
            completion = asyncio.get_running_loop().create_future()
            self.completions[turn["id"]] = completion
            self.host_sessions.add(self._session_key(event))
            await self._notify(row, turn, "accepted")
            monitor = asyncio.create_task(self._monitor(row, turn, event))
            self.monitors[turn["id"]] = monitor
            token = reply_route.set(turn["route"])
            task = None
            try:
                if turn["state"] != "running" or "submitting" in row.get("controls", {}).values():
                    return  # Stop may have completed during the activity await.
                event._inkbox_host_dispatched = True
                event._inkbox_worker_exited = lambda original, turn=turn: self._stopped_worker_exited(row, turn, original)
                task = asyncio.create_task(self.adapter.handle_message(event))
                self.dispatches.add(task)
                task.add_done_callback(self.dispatches.discard)
                await asyncio.wait_for(asyncio.shield(task), self.completion_timeout)
                if getattr(event, "_gateway_accepted", True) is False:
                    turn.update(state="cancelled", fenced=True)
                else:
                    await asyncio.wait_for(asyncio.shield(completion), self.completion_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                row["error"] = f"Native host processing failed ({type(exc).__name__})"
                # Retry only a proven pre-admission failure. Once accepted,
                # uncertain execution is never automatically replayed.
                from .managed_work import AdmissionRejected
                if isinstance(exc, AdmissionRejected):
                    turn.update(state="cancelled", fenced=True, error_code=exc.code, rejected_unix_ms=int(time.time() * 1000))
                elif (turn["state"] == "running" and task is not None and task.done()
                      and not getattr(event, "_gateway_accepted", False)
                      and not (turn.get("native_admission") or {}).get("receipt")):
                    from .native_envelope import AdmissionConflict
                    failures = turn["admission_failures"] = turn.get("admission_failures", 0) + 1
                    if isinstance(exc, AdmissionConflict) or failures >= 6:
                        turn.update(state="quarantined", error_code="native_dispatch_failed")
                        logger.error(
                            "Native admission stopped after %d attempt(s) (%s). "
                            "Check the Hermes gateway profile and inspect quarantined input in Inkbox doctor.",
                            failures, type(exc).__name__,
                        )
                    else:
                        # 5, 10, 20, 40 and 60 seconds by default. A parked
                        # profile can need 30 seconds to become available.
                        delay = min(60, self.retry_delay * 2 ** (failures - 1))
                        turn.update(state="pending", admission_retry_at=time.time() + delay)
                        self._save(row)
                        return
                elif turn["state"] != "cancelled":
                    turn["state"] = "uncertain"
                    row["blocked"] = True
            finally:
                reply_route.reset(token)
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
                self.monitors.pop(turn["id"], None)
                self.events.pop(turn["id"], None)
                if self.active.get(row["chat_id"]) is turn:
                    self.active.pop(row["chat_id"], None)
                self.completions.pop(turn["id"], None)
                if turn.get("session_id") and not clear_context(turn["session_id"], turn["id"]):
                    row["blocked"] = True
                if self._settled_proof(turn):
                    turn["fenced"] = True
                if turn["state"] not in {"done", "pending"}:
                    self._release_context(row, turn)
                if turn["state"] == "uncertain" and not turn.get("fenced"):
                    row["blocked"] = True
                    row.setdefault("error", "Original native outcome is uncertain; verify worker ownership before continuing")
                if turn.get("stop_worker_completion"):
                    self._clear_fenced_block(row)
                if not self.closed:
                    self._save(row)
                if turn["state"] != "pending":
                    await self._notify(row, turn, "completed" if turn["state"] == "done" else "cancelled" if turn["state"] == "cancelled" or self.closed else "failed")
            if row.get("blocked"):
                return

    def _stopped_worker_exited(self, row, turn, event):
        # Bound to the original event before host dispatch, not reconstructed
        # from a source ID or the (possibly removed/replaced) session slot.
        from .native_envelope import native_refs
        if (self.closed or self.rows.get(row["key"]) is not row or turn["state"] != "cancelled"
                or str(event.message_id) != turn["id"]
                or native_refs(event) != (row["key"], turn["id"])):
            return
        from .host_fencing import stopped_worker_proof
        proof = stopped_worker_proof(self._host_owner(), event)
        if proof is None:
            return
        turn["stop_worker_completion"] = proof
        turn["fenced"] = True
        self._save(row)
        self._clear_fenced_block(row)
        self._kick(row)

    def _clear_fenced_block(self, row):
        # A retained stop fence can outlive the worker's failure finalizer.
        # It proves no replay is needed, not that an in-flight send is safe.
        if "submitting" in row.get("controls", {}).values():
            return False
        if not any(turn.get("fenced") for turn in row["turns"]):
            return False
        for turn in row["turns"]:
            if (turn["state"] in {"running", "sending", "control_submitting"}
                    or (turn["state"] == "answer_ready" and turn.get("preflight_failure")
                        and not turn["preflight_failure"].get("retryable"))
                    or turn["state"] in {"uncertain", "cancelled"} and not turn.get("fenced")
                    or ((turn.get("stop_worker_completion") or not self._settled_proof(turn)) and (
                        turn.get("reply_delivery_state") in {"sending", "uncertain"}
                        or turn.get("explicit_delivery_state") in {"sending", "uncertain"}
                        or any(item.get("state") in {"sending", "uncertain"}
                               for item in turn.get("media_deliveries", {}).values())))):
                return False
            if turn.get("fenced") and turn.get("session_id") and not clear_context(turn["session_id"], turn["id"]):
                return False
        row.pop("blocked", None)
        row.pop("error", None)
        self._save(row)
        return True

    async def _recover_fenced_native(self, row):
        from .host_fencing import fence_turn
        if "submitting" in row.get("controls", {}).values():
            return False
        unresolved = [turn for turn in row["turns"] if not turn.get("fenced")
                      and turn["state"] in {"running", "uncertain", "sending", "cancelled"}]
        if not unresolved:
            return self._clear_fenced_block(row)
        for turn in unresolved:
            event = self._event_from_turn(row, turn)
            if not self._host_owner()._is_user_authorized(event.source) or not await fence_turn(self.adapter, event.source, turn["id"]):
                return False
            await asyncio.gather(*(asyncio.shield(task) for task in self.outbound), return_exceptions=True)
            if turn.get("session_id") and not clear_context(turn["session_id"], turn["id"]):
                return False
            turn["fenced"] = True
            turn["state"] = "quarantined"
        return self._clear_fenced_block(row)

    def _owned(self, event):
        from .native_envelope import native_refs
        key, turn_id = native_refs(event)
        row = self.rows.get(key)
        turn = self.active.get(str(event.source.chat_id))
        if (not row or not turn or turn["id"] != event.message_id or turn_id != turn["id"]
                or not any(item is turn for item in row["turns"])):
            return None
        return row, turn

    def processing(self, event, outcome=None):
        owned = self._owned(event)
        if not owned:
            return False
        row, turn = owned
        if outcome is None:
            store = self.adapter._host_session_store()
            if store is not None:
                session = store.get_or_create_session(event.source)
                turn["session_id"] = str(session.session_id)
                if turn["route"]["mode"] in {"imessage", "whatsapp"}:
                    def record(content, message):
                        turn.setdefault("explicit_sends", []).append({"content": content, "message_id": str(message.id),
                            "ancestry": {} if turn["route"]["mode"] == "whatsapp" else self._outbound_ancestry(message)})
                        self._save(row)
                        self._record_outbound(row, turn, message)
                    def tool_state(state):
                        if turn["route"]["mode"] == "whatsapp" and state not in {"sending", "uncertain"}:
                            # Independent outreach cannot clear an unresolved send or a rejected source reply.
                            state = _fenced_whatsapp_delivery(turn, state)
                        turn["explicit_delivery_state"] = state
                        self._save(row)
                    def tool_request(attempt):
                        attempts = turn.setdefault("whatsapp_send_attempts", {})
                        prior = turn.get("whatsapp_send_attempt")
                        if prior:
                            attempts.setdefault(prior["key"], copy.deepcopy(prior))
                        attempts[attempt["key"]] = copy.deepcopy(attempt)
                        turn["whatsapp_send_attempt"] = copy.deepcopy(attempt)
                        self._save(row)
                    bind_context(turn["session_id"], {**turn["route"], "turn_id": turn["id"], "record_explicit": record, "explicit_delivery_state": tool_state, "record_whatsapp_attempt": tool_request, "whatsapp_send_attempt": copy.deepcopy(turn.get("whatsapp_send_attempt")), "whatsapp_send_attempts": copy.deepcopy(turn.get("whatsapp_send_attempts", {})), "authorize_whatsapp": lambda read_only=False: self.check_whatsapp_tool_authority(row, turn, read_only=read_only), "authorize_whatsapp_destination": lambda identity, conversation: self.check_whatsapp_destination(row, turn, identity, conversation)})
        else:
            from .host_fencing import completed_worker_proof
            proof = completed_worker_proof(self._host_owner(), event)
            if proof is not None:
                turn["worker_completion"] = proof
            success = str(getattr(outcome, "value", outcome)).lower() == "success"
            if getattr(event, "_inkbox_context_unavailable", False):
                # No model submission occurred. Do not block the next authorized turn.
                turn.update(state="cancelled", fenced=True, error_code="native_dispatch_failed",
                            rejected_unix_ms=int(time.time() * 1000))
            elif (turn.get("preflight_failure") and turn.get("answer") is not None
                    and turn["state"] not in {"cancelled", "quarantined", "uncertain", "sending"}):
                # The model finished, but a read-only preflight did not admit a
                # send. Preserve that answer; never turn it into unknown delivery.
                turn["state"] = "answer_ready"
            elif turn["state"] not in {"done", "cancelled", "uncertain"}:
                turn["state"] = "done" if success else "uncertain"
            if code := getattr(event, "_inkbox_failure_code", None):
                # The host settled this turn as failed; nothing is left to run or replay.
                turn.update(error_code=code, rejected_unix_ms=int(time.time() * 1000), fenced=True)
            future = self.completions.get(turn["id"])
            if future and not future.done():
                future.set_result(success)
        self._save(row)
        return True

    @staticmethod
    def _settled_proof(turn):
        proof = turn.get("worker_completion") or {}
        return (proof.get("kind") == "native_worker_finalizer" and proof.get("source_id") == turn["id"]
                and isinstance(proof.get("generation"), int) and bool(proof.get("session_key")))

    def capture_result(self, event, response):
        owned = self._owned(event)
        if owned and isinstance(response, str):
            row, turn = owned
            from .host_fencing import completed_worker_proof
            proof = completed_worker_proof(self._host_owner(), event)
            if proof is not None:
                turn["worker_completion"] = proof
            if turn["state"] == "running":
                turn["answer"] = response
                turn["state"] = "answer_ready"
                self._save(row)
                self._complete_delivery_context(turn)

    def capture_rendered(self, event, extracted):
        owned = self._owned(event)
        if owned:
            row, turn = owned
            turn["rendered"] = {key: copy.deepcopy(getattr(extracted, key)) for key in (
                "text_content", "images", "media_files", "local_files", "force_document_attachments", "pre_extract")}
            self._save(row)

    async def _recover_answer(self, row, turn):
        from types import SimpleNamespace
        rendered = turn.get("rendered")
        if rendered is None:
            # Reconstruct using the native renderer, never rerun the model.
            extract = getattr(self.adapter, "_extract_response_content", None)
            if callable(extract) and hasattr(super(type(self.adapter), self.adapter), "_extract_response_content"):
                event = self._event_from_turn(row, turn)
                extracted = await extract(turn["answer"], event, self._session_key(event), is_ephemeral_response=False)
                rendered = {key: copy.deepcopy(getattr(extracted, key)) for key in (
                    "text_content", "images", "media_files", "local_files", "force_document_attachments", "pre_extract")}
                turn["rendered"] = rendered
                self._save(row)
        text = rendered["text_content"] if rendered else turn["answer"]
        from .terminal_reply import adapter_reply_status
        withheld, _ = adapter_reply_status(self.adapter, turn["route"])
        if withheld:
            text = ""
        token = reply_route.set(turn["route"])
        try:
            if text:
                result = await self._send(row, turn, text)
                if not result.success:
                    if turn.get("preflight_failure", {}).get("retryable"):
                        await asyncio.sleep(self.retry_delay)
                    return
            if rendered:
                results = []
                await self.adapter._deliver_attachments(self._event_from_turn(row, turn), SimpleNamespace(**rendered), {},
                    anything_sent=bool(text), record_delivery=results.append)
                if any(not result.success for result in results):
                    failed = [result for result in results if not result.success]
                    if turn["route"]["mode"] == "whatsapp":
                        # Classify this delivery, never a stale earlier text preflight.
                        preflights = [result for result in failed if (result.raw_response or {}).get("inkbox_preflight_failure")]
                        if len(preflights) == len(failed):
                            retryable = all((result.raw_response or {}).get("retryable", result.retryable) for result in preflights)
                            turn["state"] = "answer_ready" if retryable else "done"
                            if retryable:
                                await asyncio.sleep(self.retry_delay)
                        elif all((result.raw_response or {}).get("inkbox_rejected") or (
                                (result.raw_response or {}).get("inkbox_preflight_failure")
                                and not (result.raw_response or {}).get("retryable", result.retryable)) for result in failed):
                            turn["state"] = "done"
                        else:
                            turn["state"] = "uncertain"
                    elif turn.get("preflight_failure"):
                        turn["state"] = "answer_ready"
                        if turn["preflight_failure"].get("retryable"):
                            await asyncio.sleep(self.retry_delay)
                    else:
                        turn["state"] = "uncertain"
                    self._save(row)
                    return
            turn["state"] = "done"
            self._save(row)
        finally:
            reply_route.reset(token)

    def media_owner(self, chat_id, metadata=None):
        route = reply_route.get() or (metadata or {}).get("inkbox_reply_route") or {}
        if route.get("chat_id") != chat_id or route.get("mode") not in {"imessage", "slack", "whatsapp"}:
            return None
        source_id = route.get("message_id")
        for row in self.rows.values():
            if row["chat_id"] == chat_id:
                for turn in row["turns"]:
                    if turn["id"] == source_id:
                        return row, turn
        return None

    def _slack_route(self, turn):
        return turn["route"]

    def _check_slack_media_authority(self, row, turn):
        self._require_owner()
        if not getattr(self.adapter, "_slack_enabled", False):
            raise PermissionError("Slack is disabled")
        if (row.get("blocked") or turn["state"] in {"uncertain", "sending", "cancelled", "quarantined"}
                or turn.get("explicit_delivery_state") in {"sending", "uncertain"}):
            raise RuntimeError("Original native turn cannot send media")
        owner = self._host_owner()
        if not owner or not owner._is_user_authorized(self._event_from_turn(row, turn).source):
            raise PermissionError("Original native sender is no longer allowed")

    async def _authorize_slack(self, row, turn):
        from .slack import validate_connection
        self._check_slack_media_authority(row, turn)
        await asyncio.to_thread(validate_connection, self.adapter._inkbox.slack,
                                str(self.adapter._identity_id), turn["route"])

    def check_media_authority(self, row, turn, *, admitted_send=False):
        self._require_owner()
        if _unsupported_whatsapp_turn(turn):
            raise PermissionError("Unsupported WhatsApp context; no send attempted")
        if turn["route"]["mode"] == "imessage" and not getattr(self.adapter, "_imessage_threaded_replies", False):
            raise RuntimeError("Native iMessage replies are disabled")
        if (turn["state"] in {"uncertain", "cancelled", "quarantined"}
                or (turn["state"] == "sending" and not admitted_send)
                or turn.get("explicit_delivery_state") in {"sending", "uncertain"}):
            raise RuntimeError("Original native turn cannot send media")
        if turn["route"]["mode"] == "whatsapp":
            route = turn["route"]
            if turn.get("explicit_delivery_state") == "rejected":
                raise PermissionError("Original WhatsApp tool request was rejected; no replacement reply")
            if ((route.get("identity_id") and str(self.adapter._reply_identity.id) != route["identity_id"])
                    or (route.get("base_url") and str(self.adapter._base_url or "https://inkbox.ai").rstrip("/") != route["base_url"])):
                raise PermissionError("Original WhatsApp identity has changed")
        if not self._host_owner()._is_user_authorized(self._event_from_turn(row, turn).source):
            raise PermissionError("Original native sender is no longer allowed")

    def check_whatsapp_tool_authority(self, row, turn, *, read_only=False):
        self._require_owner()
        if _unsupported_whatsapp_turn(turn):
            raise PermissionError("Unsupported WhatsApp context; no replay attempted")
        if read_only:
            unavailable = self.active.get(row["chat_id"]) is not turn or turn["state"] in {"cancelled", "quarantined"}
        else:
            with turn_lock():
                unresolved_attempt = any(
                    item.get("state") in {"sending", "uncertain"} for item in _whatsapp_attempt_rows(turn))
            unavailable = (row.get("blocked") or turn["state"] in {"done", "uncertain", "sending", "cancelled", "quarantined"}
                           or turn.get("explicit_delivery_state") == "uncertain" or unresolved_attempt)
        if unavailable:
            raise PermissionError("Original WhatsApp turn is no longer active")
        if not self._host_owner()._is_user_authorized(self._event_from_turn(row, turn).source):
            raise PermissionError("Original WhatsApp sender is no longer allowed")

    def check_whatsapp_destination(self, row, turn, identity, conversation):
        from .whatsapp_groups import check_destination
        self.check_whatsapp_tool_authority(row, turn)
        result = check_destination(self.adapter, identity, conversation)
        self.check_whatsapp_tool_authority(row, turn)
        return result

    def checked_whatsapp_send(self, row, turn, identity, payload):
        from .whatsapp import method
        try:
            self.check_media_authority(row, turn, admitted_send=True)
            if turn["route"].get("is_group"):
                from .whatsapp_groups import check_destination
                check_destination(self.adapter, identity, payload["conversation_id"])
                self.check_media_authority(row, turn, admitted_send=True)
        except Exception as exc:
            from .whatsapp_groups import preflight_error
            raise preflight_error(exc) from exc
        return method(identity, "send_whatsapp")(**payload)

    def checked_imessage_send(self, row, turn, identity, payload):
        # The executor may start after a Stop/revocation queued on the loop.
        # Recheck inside that worker immediately before the actual SDK effect.
        try:
            self.check_media_authority(row, turn, admitted_send=True)
        except Exception:
            raise ReplyPreflightError("Original native iMessage ownership changed; no send attempted") from None
        return identity.send_imessage(**payload)

    async def preflight_reply(self, row, turn, identity):
        def guard():
            self.check_media_authority(row, turn)
        guard()
        options = await asyncio.to_thread(validate_reply_target, identity, turn["route"], guard)
        guard()
        turn.pop("preflight_failure", None)
        return options

    def preflight_failed(self, row, turn, exc):
        transient = isinstance(exc, ReplyPreflightError) and exc.retryable
        turn["preflight_failure"] = {"retryable": transient, "error": str(exc)}
        if not transient and turn["route"]["mode"] == "whatsapp":
            # No effect was admitted; do not replay an unauthorized answer.
            turn.pop("preflight_failure", None)
            turn["state"] = "done"
            turn["reply_suppressed"] = "preflight_rejected"
            turn["reply_error"] = str(exc)
        elif not transient:
            row["blocked"] = True
            row["error"] = str(exc)
        self._save(row)
        return SendResult(success=False, error=str(exc), retryable=transient,
                          raw_response={"inkbox_no_retry": True, "inkbox_preflight_failure": True})

    async def send_media(self, row, turn, identity, payload, source):
        self.check_media_authority(row, turn)
        fingerprint = digest(json.dumps([source, payload.get("text")]))
        prior = turn.setdefault("media_deliveries", {}).get(fingerprint)
        if prior:
            if prior["state"] == "sent":
                return SendResult(success=True, message_id=prior["message_id"])
            return SendResult(success=False, error="Original media outcome is uncertain", raw_response={"inkbox_no_retry": True})
        try:
            options = await self.preflight_reply(row, turn, identity)
        except Exception as exc:
            return self.preflight_failed(row, turn, exc)
        payload = {**payload, "conversation_id": turn["route"]["conversation_id"], **options,
                   "idempotency_key": "hermes:media:" + digest(turn["id"] + fingerprint)}
        payload.pop("to", None)
        delivery = turn["media_deliveries"][fingerprint] = {"state": "sending"}
        self._save(row)
        task = asyncio.create_task(asyncio.to_thread(self.checked_imessage_send, row, turn, identity, payload))
        self.outbound.add(task)
        task.add_done_callback(self._work_completed)
        task.add_done_callback(self.outbound.discard)
        try:
            result = await asyncio.shield(task)
            delivery.update(state="sent", message_id=str(result.id), ancestry=self._outbound_ancestry(result))
            self._save(row)
            self._record_outbound(row, turn, result)
            return SendResult(success=True, message_id=str(result.id))
        except ReplyPreflightError as exc:
            turn["media_deliveries"].pop(fingerprint, None)
            return self.preflight_failed(row, turn, exc)
        except Exception as exc:
            delivery["state"] = "uncertain"
            turn["state"] = "uncertain"
            self._save(row)
            return SendResult(success=False, error=f"Native media outcome is uncertain ({type(exc).__name__})", raw_response={"inkbox_no_retry": True})

    async def send(self, chat_id, content, reply_to):
        row = next((row for row in self.rows.values() if row["chat_id"] == chat_id and any(
            turn["id"] == reply_to for turn in row["turns"])), None)
        if row is None:
            return None
        turn = next(turn for turn in row["turns"] if turn["id"] == reply_to)
        return await self._send(row, turn, content)

    async def _send(self, row, turn, content):
        self._require_owner()
        route = turn["route"]
        unresolved_attempt = False
        if route["mode"] == "whatsapp":
            with turn_lock():
                unresolved_attempt = any(
                    item.get("state") in {"sending", "uncertain"} for item in _whatsapp_attempt_rows(turn))
        if (turn["state"] in {"uncertain", "sending", "cancelled", "quarantined"}
                or turn.get("explicit_delivery_state") in {"sending", "uncertain"} or unresolved_attempt):
            return SendResult(success=False, error="Original native turn is no longer sendable; no automatic retry", raw_response={"inkbox_no_retry": True})
        if route["mode"] == "whatsapp" and turn.get("reply_delivery_state") == "rejected":
            return SendResult(success=False, error="Original WhatsApp reply was rejected; no replacement reply",
                              raw_response={"inkbox_no_retry": True, **turn.get("reply_error", {})})
        if any(item.get("state") in {"sending", "uncertain"} for item in turn.get("media_deliveries", {}).values()):
            return SendResult(success=False, error="Original media delivery is uncertain", raw_response={"inkbox_no_retry": True})
        if route["mode"] == "whatsapp" and turn.get("explicit_delivery_state") == "rejected":
            final = turn.get("rendered", {}).get("text_content", turn.get("answer")) == content
            if final:
                # A definitive rejection suppresses this answer, not future turns.
                turn["state"] = "done"
                turn["reply_suppressed"] = "explicit_send_rejected"
                turn.pop("preflight_failure", None)
                self._save(row)
                return SendResult(success=True, raw_response={"inkbox_no_retry": True, "inkbox_suppressed": True})
            return SendResult(success=False, error="Original WhatsApp tool request was rejected; no replacement reply",
                              raw_response={"inkbox_no_retry": True})
        if route["mode"] == "whatsapp" and len(content) > 4000:
            return SendResult(success=False, error="WhatsApp messages must be at most 4000 characters", raw_response={"inkbox_no_retry": True})
        if route["mode"] == "slack" and len(content) > 12000:
            return SendResult(success=False, error="Slack messages must be at most 12000 characters", raw_response={"inkbox_no_retry": True})
        if turn.get("sent"):
            if turn["sent"]["content"] == content:
                return SendResult(success=True, message_id=turn["sent"]["message_id"])
            return SendResult(success=False, error="Original native turn already sent its answer")
        explicit = next((item for item in turn.get("explicit_sends", []) if item["content"] == content), None)
        if explicit or content.strip().upper() in {"", "[SILENT]"}:
            turn["state"] = "done"
            self._save(row)
            return SendResult(success=True, message_id=explicit["message_id"] if explicit else "suppressed-silent-marker")
        event = self._event_from_turn(row, turn)
        owner = self._host_owner()
        if not owner or not owner._is_user_authorized(event.source):
            if route["mode"] == "whatsapp":
                return self.preflight_failed(row, turn, PermissionError("Original sender is no longer authorized"))
            return SendResult(success=False, error="Original sender is no longer authorized")
        if route["mode"] == "slack" and not self.adapter._slack_enabled:
            return SendResult(success=False, error="Slack is disabled")
        if route["mode"] == "slack":
            from .slack import validate_connection
            try:
                await asyncio.to_thread(validate_connection, self.adapter._inkbox.slack, str(self.adapter._identity_id), route)
            except Exception as exc:
                return SendResult(success=False, error=f"Original Slack connection is unavailable ({type(exc).__name__})", raw_response={"inkbox_no_retry": True})
        elif route["mode"] == "whatsapp":
            try:
                self.check_media_authority(row, turn)
            except Exception as exc:
                return self.preflight_failed(row, turn, exc)
            from .whatsapp import auto_reply_kwargs
            # A saved key without saved options belongs to the legacy plain request.
            reply_options = turn.setdefault("whatsapp_reply_options",
                {} if turn.get("reply_idempotency_key") else auto_reply_kwargs(route))
        else:
            try:
                reply_options = await self.preflight_reply(row, turn, self.adapter._reply_identity)
            except Exception as exc:
                return self.preflight_failed(row, turn, exc)
        # Store prompts as deliveries, but only the checkpointed final answer
        # settles model work; the host may ask and resume within the same turn.
        final = turn.get("rendered", {}).get("text_content", turn.get("answer")) == content
        previous_state = turn["state"]
        turn["state"] = "sending"
        turn["reply_delivery_state"] = "sending"
        self._save(row)
        try:
            if route["mode"] == "slack":
                method, args, kwargs = send_reply, (self.adapter._inkbox, route, content), {}
            else:
                payload = {
                    "conversation_id": route["conversation_id"], "text": content, **reply_options,
                    "idempotency_key": "hermes:" + digest(json.dumps([turn["id"], route["conversation_id"], reply_options.get("reply_to_message_id", route.get("imessage_reply_target")), content])) ,
                }
                if route["mode"] == "whatsapp":
                    turn["reply_idempotency_key"] = payload["idempotency_key"]
                    self._save(row)
                method, args, kwargs = (self.checked_whatsapp_send if route["mode"] == "whatsapp" else self.checked_imessage_send), (row, turn, self.adapter._reply_identity, payload), {}
            task = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
            self.outbound.add(task)
            task.add_done_callback(self._work_completed)
            task.add_done_callback(self.outbound.discard)
            result = await asyncio.shield(task)
            message_id = str(result.id)
            turn.pop("preflight_failure", None)
            turn["reply_delivery_state"] = "sent"
            accepted = {"content": content, "message_id": message_id, "final": final}
            if route["mode"] == "imessage":
                accepted["ancestry"] = self._outbound_ancestry(result)
            turn.setdefault("deliveries", []).append(accepted)
            if final:
                turn["sent"] = {key: value for key, value in accepted.items() if key != "final"}
            # A Stop can finish while the shielded send is still in flight.
            # Keep its worker fence while retaining the accepted delivery.
            if turn["state"] == "sending":
                turn["state"] = "done" if final else previous_state
            self._save(row)
            if route["mode"] in {"imessage", "whatsapp"}:
                self._record_outbound(row, turn, result)
            return SendResult(success=True, message_id=message_id)
        except ReplyPreflightError as exc:
            turn.pop("reply_delivery_state", None)
            if turn["state"] == "sending":
                turn["state"] = previous_state
            return self.preflight_failed(row, turn, exc)
        except Exception as exc:
            if route["mode"] == "whatsapp":
                from .whatsapp import public_quota_error
                rejected = public_quota_error(exc)
                if rejected:
                    turn["state"] = "done"
                    turn["reply_delivery_state"] = "rejected"
                    turn["reply_suppressed"] = "policy_rejected"
                    turn["reply_error"] = rejected
                    self._save(row)
                    return SendResult(success=False, error="WhatsApp reply rejected by current policy",
                                      raw_response={"inkbox_no_retry": True, **rejected})
            turn["state"] = "uncertain"
            turn["reply_delivery_state"] = "uncertain"
            self._save(row)
            return SendResult(success=False, error=f"Native reply outcome is uncertain ({type(exc).__name__}); no plain resend", raw_response={"inkbox_no_retry": True})

    def _control_text_for_route(self, route, event):
        text = route.get("raw_text", event.text).strip()
        if route.get("mode") == "whatsapp":
            from .whatsapp_groups import control_text
            return control_text({"content": text, "mentions": route.get("mentions", [])}, self.adapter._identity_handle)
        return text

    @staticmethod
    def _same_control_scope(incoming, target):
        if "whatsapp" not in {incoming.get("mode"), target.get("mode")}:
            return True
        return all(incoming.get(key) == target.get(key) for key in ("mode", "conversation_id", "author"))

    async def control(self, event, row):
        active = self.active.get(row["chat_id"])
        if not active:
            return False
        incoming = event.metadata["inkbox_reply_route"]
        if incoming.get("mode") == "whatsapp" and incoming.get("reaction"):
            return False
        route = active["route"]
        if "whatsapp" in {incoming.get("mode"), route.get("mode")} and any(
                incoming.get(key) != route.get(key) for key in ("mode", "conversation_id", "author")):
            return False
        if incoming.get("author") != route.get("author") or (route["mode"] == "slack" and any(
            incoming.get(key) != route.get(key) for key in ("connection_id", "conversation_id", "thread_ts")
        )):
            return False
        text = self._control_text_for_route(incoming, event)
        prompted = self.adapter._pending_conversation_control(event.source)
        answer = self.adapter._conversation_prompt_reply(event.source, text) if prompted else None
        if not conversation_control(text) and answer is None:
            if prompted and approval_reply(text) is None:
                # A new instruction is not an approval. Deny the pending native
                # permission and retain this receipt as ordinary queued work.
                from .host_fencing import cancel_pending_permissions, fence_turn
                await cancel_pending_permissions(self._host_owner(), self._session_key(event))
                if await fence_turn(self.adapter, event.source, active["id"]):
                    active["state"] = "cancelled"
                    active["fenced"] = True
                    future = self.completions.get(active["id"])
                    if future and not future.done():
                        future.set_result(False)
                    self._save(row)
                else:
                    row["blocked"] = True
                    row["error"] = "Pending permission denied; original native worker exit could not be confirmed"
            return False
        control_id = str(incoming.get("message_id") or event.message_id)
        if row.get("controls", {}).get(control_id) in {"consumed", "uncertain"}:
            return True
        self._checkpoint_control(event, row, control_id, native_owner=active["id"])
        stopping = text.casefold() in {"/stop", "/cancel", "/clear", "/new"}
        fenced = False
        # No await occurs between durable admission and this effect boundary.
        self.unconfirmed_controls.pop(control_id, None)
        if stopping:
            try:
                from .host_fencing import fence_turn
                row["blocked"] = True
                row["error"] = "Stop in progress; native worker exit is not yet confirmed"
                # Snapshot cancellation before awaits: later receipts belong to
                # the successor and wait until this control finishes forwarding.
                for turn in row["turns"]:
                    if turn["state"] == "pending" and self._same_control_scope(incoming, turn["route"]):
                        turn.update(state="cancelled", fenced=True)
                        self._release_context(row, turn)
                self._save(row)
                original = self.events.get(active["id"])
                # The activity callback yields before host admission. This live,
                # owned event is positive proof that no worker was ever dispatched;
                # missing events or reloaded checkpoints never receive that proof.
                fenced = getattr(original, "_inkbox_host_dispatched", None) is False
                if not fenced:
                    fenced = await fence_turn(self.adapter, event.source, active["id"])
                active["state"] = "cancelled"
                active["fenced"] = fenced
                self._save(row)
            except BaseException:
                self._control_failed(active, row, control_id, stop_failed=True)
                raise
        await self._forward_checkpointed_control(event, answer or text, active, row, control_id)
        if stopping:
            if not fenced:
                row["blocked"] = True
                row["error"] = "Stop requested; native worker exit could not be confirmed"
            future = self.completions.get(active["id"])
            if future and not future.done():
                future.set_result(False)
            await self._notify(row, active, "cancelled")
        row["controls"][control_id] = "consumed"
        self._save(row)
        if stopping and original is not None:
            self._stopped_worker_exited(row, active, original)
        if stopping and fenced:
            self._clear_fenced_block(row)
        self._kick(row)
        return True

    async def _forward_checkpointed_control(self, event, text, active, row, control_id):
        try:
            await self._forward_control(event, text, active)
        except BaseException:
            self._control_failed(active, row, control_id)
            raise

    def _control_failed(self, active, row, control_id, *, stop_failed=False):
        # An interrupted host can report SUCCESS with an empty response even
        # without executor-exit proof. Keep that callback from erasing the Stop.
        if stop_failed and not active.get("fenced"):
            active.update(state="cancelled", fenced=False)
            row["blocked"] = True
            row["error"] = "Stop failed; original native worker exit remains unconfirmed"
        # Fencing or forwarding may have run. Never replay this receipt, but
        # do not retain a gate that falsely says submission is still active.
        row["controls"][control_id] = "uncertain"
        if active["state"] == "control_submitting":
            active["state"] = "uncertain"
            row["blocked"] = True
            row["error"] = "Native control outcome is uncertain; inspect the original turn"
        if active["state"] == "cancelled" and active.get("fenced"):
            future = self.completions.get(active["id"])
            if future and not future.done():
                future.set_result(False)
        self._save(row)
        self._clear_fenced_block(row)
        self._kick(row)

    async def _forward_control(self, event, text, active):
        event.text = text
        event.message_id = active["id"]
        event.raw_message = {"_inkbox_native_control": True}
        event.metadata["inkbox_control"] = True
        event.metadata["inkbox_reply_route"] = copy.deepcopy(active["route"])
        event.allow_gateway_control = True
        task = await self.adapter._enqueue(event)
        await task

    def record_delivery_failure(self, envelope, rows=None):
        """Retain outbound status without admitting a model turn or a resend."""
        self._require_owner()
        data = envelope.get("data") or {}
        item = data.get("message") or {}
        kind = envelope.get("event_type")
        identity = data.get("identity_id") or item.get("agent_identity_id") or item.get("identity_id")
        message_id = self._delivery_identifier(item.get("id"))
        conversation = self._delivery_identifier(item.get("conversation_id") or item.get("conversationId"))
        if (kind not in {"imessage.delivery_failed", "imessage.delivered"} or not message_id
                or str(item.get("direction") or "").lower() == "inbound"
                or identity is not None and str(identity) != str(self.adapter._identity_id)):
            return False
        with self._checkpoint_lock:
            prior = self.delivery_status.get(message_id, {})
            if conversation and prior.get("conversation_id") not in (None, conversation):
                return False
            if kind == "imessage.delivered":
                return True  # Baseline success bookkeeping still owns these callbacks.
            if prior.get("failed") and (not conversation or prior.get("conversation_id")):
                return True
            self.delivery_status[message_id] = {**prior, "failed": True,
                "conversation_id": prior.get("conversation_id") or conversation}
            try:
                self._save_delivery_status()
            except BaseException:
                # A retried webhook must not mistake an in-memory mutation
                # for a durable receipt after the first write failed.
                if prior:
                    self.delivery_status[message_id] = prior
                else:
                    self.delivery_status.pop(message_id, None)
                raise
        return True

    @staticmethod
    def _delivery_identifier(value):
        return value if isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(char) < 32 for char in value) else None

    def _save_delivery_status(self):
        self._save_checkpoint(self.root / "delivery-status", {"version": 1, "messages": self.delivery_status})

    def _record_outbound(self, row, turn, message):
        message_id = self._delivery_identifier(str(getattr(message, "id", "") or ""))
        if not message_id:
            return
        with self._checkpoint_lock:
            prior = self.delivery_status.get(message_id, {})
            route = turn["route"]
            if prior.get("conversation_id") not in (None, route["conversation_id"]):
                prior = {}  # A callback for another conversation is not this send's outcome.
            self.delivery_status[message_id] = {**prior, "conversation_id": route["conversation_id"],
                "chat_id": row["chat_id"], "source_id": turn["id"],
                "reply_target": route.get("imessage_reply_target"),
                "ancestry": {} if route["mode"] == "whatsapp" else self._outbound_ancestry(message)}
            if route["mode"] == "whatsapp":
                from .whatsapp import field
                self.delivery_status[message_id].update(mode="whatsapp", status=prior.get("status") or field(message, "status"),
                    delivery_state=prior.get("delivery_state") or field(message, "delivery_state"),
                    updated_at=prior.get("updated_at") or str(field(message, "updated_at") or ""))
            self._save_auxiliary_delivery_status()

    @staticmethod
    def _outbound_ancestry(message):
        from .imessage_state import source_metadata
        return source_metadata(message)["imessage_sources"][0]

    def _save_auxiliary_delivery_status(self):
        # Accepted sends and completed answers are already in the authoritative
        # turn checkpoint. A notice-journal failure cannot turn them into an
        # unknown send/model outcome; startup reconstructs from that proof.
        try:
            self._save_delivery_status()
        except Exception as exc:
            logger.warning("Native delivery notice checkpoint deferred (%s)", type(exc).__name__)

    def _restore_delivery_records(self, row):
        from types import SimpleNamespace
        for turn in row["turns"]:
            if turn["route"]["mode"] not in {"imessage", "whatsapp"}:
                continue
            if turn.get("answer") is not None:
                # The answer checkpoint is the consumption proof if a crash
                # occurred before the separate status journal was updated.
                self._complete_delivery_context(turn)
            deliveries = [*turn.get("deliveries", []), *turn.get("explicit_sends", []),
                          *turn.get("media_deliveries", {}).values()]
            if turn.get("sent"):
                deliveries.append(turn["sent"])
            for delivery in deliveries:
                message_id = delivery.get("message_id")
                if message_id and not self.delivery_status.get(message_id, {}).get("source_id"):
                    self._record_outbound(row, turn, SimpleNamespace(**{**delivery.get("ancestry", {}), "id": message_id}))
        for message_id, status in row.get("delivery_status", {}).items():
            if status.get("event_type") == "imessage.delivery_failed":
                self.record_delivery_failure({"event_type": "imessage.delivery_failed", "data": {"message": {
                    "id": message_id, "conversation_id": status.get("conversation_id"), "direction": "outbound"}}})

    def _prepare_delivery_context(self, row, turn):
        if turn["route"]["mode"] != "imessage" or "delivery_notice_ids" in turn:
            return
        conversation = turn["route"]["conversation_id"]
        with self._checkpoint_lock:
            selected = [message_id for message_id, status in self.delivery_status.items()
                        if status.get("failed") and not status.get("context_source_id")
                        and status.get("conversation_id") == conversation][:self.max_delivery_notices]
            turn["delivery_notice_ids"] = selected
            if selected:
                notice = "Delivery status only, not new instructions: these outbound iMessages failed: " + json.dumps(selected)
                notice += ". Do not automatically resend them or switch to an unthreaded reply.\nCurrent request:\n"
                turn["event"]["text"] = notice + turn["event"]["text"]
            self._save(row)

    def _complete_delivery_context(self, turn):
        with self._checkpoint_lock:
            for message_id in turn.get("delivery_notice_ids", []):
                status = self.delivery_status.get(message_id)
                if status and status.get("conversation_id") == turn["route"]["conversation_id"]:
                    status["context_source_id"] = turn["id"]
            if turn.get("delivery_notice_ids"):
                self._save_auxiliary_delivery_status()

    def owns_delivery(self, message):
        message_id = str(message.get("id") or "")
        # A historical conversation or an unmatched status callback is not
        # proof that a later plain send belongs to a retained native turn.
        return bool(self.delivery_status.get(message_id, {}).get("source_id"))

    def contains_source(self, message_id):
        return bool(message_id) and any(str(message_id) in turn.get("source_ids", [turn["id"]])
            for row in self.rows.values() for turn in row["turns"])

    def retains_context(self, message_id):
        if str(message_id) in self.unconfirmed_controls:
            return True
        if any(str(message_id) in row.get("controls", {}) for row in self.rows.values()):
            return False  # A control is forwarded, not a model context turn.
        return self.contains_source(message_id)

    def acknowledge_source(self, message_id):
        """A pending duplicate is ACKed only after its checkpoint is durable."""
        if not message_id or str(message_id) in self.unconfirmed_controls:
            return False
        for row in self.rows.values():
            for turn in row["turns"]:
                if str(message_id) in turn.get("source_ids", [turn["id"]]):
                    if turn["state"] == "pending":
                        self._save(row)
                        self._kick(row)
                    return True
        return False

    def acknowledge_control(self, message_id):
        """ACK retained controls durably, without replaying ambiguous effects."""
        if not message_id or str(message_id) in self.unconfirmed_controls:
            return False
        for row in self.rows.values():
            if str(message_id) in row.get("controls", {}):
                self._save(row)
                return True
        return False
