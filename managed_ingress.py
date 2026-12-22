"""Dispatch durable managed deliveries through the existing channel handlers."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path

from .managed_inbox import ManagedInbox
from .hosted_conversation import delivery
from .managed_work import DeliveryWork, describe, scope

logger = logging.getLogger(__name__)

# Delays before attempts 2-5 of a delivery that failed before the agent accepted it.
RETRY_DELAYS = (5, 15, 30, 60)


class ManagedIngress:
    def __init__(self, gateway, activation):
        self.gateway = gateway
        key = hashlib.sha256(f'{gateway._base_url}|{gateway._identity_id}'.encode()).hexdigest()
        root = Path(os.getenv('HERMES_HOME') or Path.home() / '.hermes') / 'inkbox'
        options = {}
        if hasattr(ManagedInbox, 'begin_admission'):
            from .native_envelope import confirm_unadmitted
            options['confirm_unadmitted'] = lambda event_id, check: confirm_unadmitted(gateway, event_id, check)
        self.inbox = ManagedInbox(root / 'managed' / key / 'events.sqlite3', activation, **options)
        self.tasks = []

    def start(self):
        self.tasks = [asyncio.create_task(self.loop()) for _ in range(4)]
        self.tasks.append(asyncio.create_task(self.loop(protocol_only=True)))

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.inbox.close()

    async def loop(self, *, protocol_only=False):
        while True:
            claimed = self.inbox.claim(protocol_only=protocol_only)
            if claimed is None:
                await asyncio.sleep(0.25)
                continue
            event_id, payload = claimed
            meta = payload.get("hosted_delivery") or {}
            if "conversation" in meta:
                # Discard any snapshot journaled by an earlier version.
                meta["conversation"]["history"] = []
            completed = False
            rejection = None
            work = None
            status = None
            failure = None
            retry = False
            closing = False
            try:
                async with asyncio.timeout(86400):
                    failure_handler = getattr(self.gateway, '_record_companion_delivery_failure', None)
                    recorded = failure_handler(payload) if failure_handler else None
                    if recorded is not None:
                        status = recorded.status
                        completed = 200 <= status < 300
                    elif payload.get('companion') is not None:
                        # Companion owns its snapshot boundary and reply coordinates.
                        with delivery(self.gateway, payload) as live:
                            await self.gateway._companion.accept(live)
                        completed = True
                    else:
                        work = DeliveryWork(self.inbox, event_id)
                        with scope((work,)), delivery(self.gateway, payload) as live:
                            response = await self.gateway._route_inkbox_event(live['event_type'], live)
                        work.seal()
                        status = response.status
                        if 200 <= status < 300:
                            completed = await work.done
                            retry = not completed and work.uncertain and not work.admitted and work.rejection is None
                        else:
                            # Nothing was handed to the agent, so the delivery can run again.
                            retry = not work.spawned
                        if not completed and not work.uncertain:
                            rejection = work.rejection
            except asyncio.CancelledError:
                closing = True
                raise
            except Exception as error:  # noqa: BLE001
                failure = error
                completed = False
                retry = work is not None and not work.parts and not work.admitted and work.rejection is None
            finally:
                if work is not None and work.preparing is not None:
                    # Invalidate the waiter before yielding. Even if cancellation
                    # is suppressed, its token can no longer admit a turn.
                    waiter = work.preparing
                    self.inbox.defer(event_id, delay_seconds=0)
                    for key in work.keys:
                        self.gateway._dedup_rollback(key)
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                elif closing and work is not None and work.admitting is not None and not work.stopped:
                    # The host may finish a shielded write after cancellation.
                    # Leave the checkpoint for a newer ledger owner to verify.
                    producer = work.admitting
                    producer.cancel()
                    await asyncio.gather(producer, return_exceptions=True)
                elif completed:
                    self.inbox.finish(event_id, completed=True)
                else:
                    self.settle(event_id, work, status, failure, rejection, retry)

    def settle(self, event_id, work, status, failure, rejection, retry):
        attempt = int((self.inbox.diagnostics(event_id) or {}).get('attempt') or 0) + 1
        diagnostics = {'attempt': attempt, 'admitted': bool(work and work.admitted)}
        if status is not None:
            diagnostics['http_status'] = status
        error = describe(failure) if failure is not None else work and work.error
        if error:
            diagnostics['stage'] = 'route' if failure is not None else 'handler'
            diagnostics['error'] = error
        elif status is not None and not 200 <= status < 300:
            diagnostics['stage'] = 'route'
        if rejection is None:
            logger.warning("[Inkbox] Managed delivery %s failed (%s; status %s, admitted %s, attempt %d)",
                           event_id, _summary(error), status, diagnostics['admitted'], attempt)
        if retry and attempt <= len(RETRY_DELAYS):
            for key in work.keys:
                self.gateway._dedup_rollback(key)
            self.inbox.defer(event_id, delay_seconds=RETRY_DELAYS[attempt - 1], diagnostics=diagnostics)
        elif retry:
            self.inbox.finish(event_id, completed=False, failure='native_dispatch_failed', diagnostics=diagnostics)
        else:
            self.inbox.finish(event_id, completed=False, failure=rejection, diagnostics=diagnostics)


def _summary(error):
    if not error:
        return 'no error'
    return f"{error['type']}: {error['message']} at {error.get('frame', 'unknown')}"
