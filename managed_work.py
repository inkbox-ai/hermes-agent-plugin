"""Associate asynchronous turns with their durable delivery receipt."""
from __future__ import annotations

import asyncio
import os
import re
import traceback
from contextlib import contextmanager
from contextvars import ContextVar
from weakref import WeakKeyDictionary

_current = ContextVar('managed_deliveries', default=())
_owners = WeakKeyDictionary()


# Hermes turn failure reasons with a definite, provider-side cause.
_MODEL_FAILURES = {
    'billing': 'model_quota_exceeded',
    'auth': 'model_auth_failed',
    'auth_permanent': 'model_auth_failed',
    'model_entitlement': 'model_auth_failed',
    'model_not_found': 'model_auth_failed',
    'rate_limit': 'model_unavailable',
    'upstream_rate_limit': 'model_unavailable',
    'overloaded': 'model_unavailable',
    'server_error': 'model_unavailable',
}


def model_failure(result):
    """The failure code for a failed turn result whose model provider refused it."""
    if not isinstance(result, dict) or not result.get('failed'):
        return None
    code = _MODEL_FAILURES.get(result.get('failure_reason'))
    if code is None:
        from inkbox.model_refusals import refusal_reason
        reason = refusal_reason(str(result.get('error') or ''))
        if reason:
            code = 'model_auth_failed' if reason == 'customer_model_key_rejected' else 'model_quota_exceeded'
    return code


class DeliveryFailed(RuntimeError):
    """A turn that ended with a known error; nothing is still running."""

    def __init__(self, code):
        from .managed_inbox import FAILURE_CODES
        if code not in FAILURE_CODES:
            raise ValueError('Unknown delivery failure')
        super().__init__(code)
        self.code = code


class AdmissionRejected(DeliveryFailed):
    """A typed native refusal before any execution was admitted."""

    code = 'native_sender_not_authorized'


# Exception text can quote message content or contact details; keep only its shape.
_SCRUB = re.compile(r"""'[^']*'|"[^"]*"|\S+@\S+|\w+://\S+|\+?\d[\d\s().-]{5,}\d|[A-Za-z0-9_\-]{24,}""")


def describe(error):
    """A bounded description of an exception that carries no message content."""
    frames = traceback.extract_tb(error.__traceback__)
    message = ' '.join(_SCRUB.sub('<redacted>', str(error)).split())
    detail = {'type': type(error).__name__, 'message': message[:200]}
    if frames:
        detail['frame'] = f'{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}'
    return detail


class DeliveryWork:
    def __init__(self, inbox=None, event_id=None):
        self.inbox = inbox
        self.event_id = event_id
        self.preparing = None
        self.preparation_token = None
        self.admitting = None
        self.stopped = False
        self.parts = set()
        self.spawned = 0
        self.failed = False
        self.uncertain = False
        self.rejection = None
        self.admitted = False
        self.error = None
        self.keys = set()
        self.sealed = False
        self.done = asyncio.get_running_loop().create_future()

    def add(self, part):
        if self.done.done():
            raise RuntimeError('Delivery work was already completed')
        self.parts.add(part)
        self.spawned += 1

    def finish(self, part, *, success, rejection=None, admitted=True, error=None):
        self.failed |= not success
        self.uncertain |= not success and rejection is None
        self.rejection = rejection or self.rejection
        self.admitted |= admitted
        if error is not None and self.error is None:
            self.error = describe(error)
        self.parts.discard(part)
        self.check()

    def seal(self):
        self.sealed = True
        self.check()

    def check(self):
        if self.sealed and not self.parts and not self.done.done():
            self.done.set_result(not self.failed)


@contextmanager
def scope(work):
    token = _current.set(tuple(work))
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def preparing(event_id):
    """Fence a sole handler from the first lane wait through producer setup."""
    owners = _current.get()
    task = asyncio.current_task()
    if len(owners) != 1 or owners[0].inbox is None:
        yield
        return
    work = owners[0]
    if work.stopped:
        raise asyncio.CancelledError
    if (work.event_id != event_id or work.admitted or work.parts != {task}
            or work.preparing is task):
        # The group lane may already own this handler's preparation.
        yield
        return
    work.preparation_token = work.inbox.begin_preparation(event_id)
    work.preparing = task
    try:
        yield
    except asyncio.CancelledError:
        # Shutdown invalidates the token before cancelling the handler.
        raise
    except Exception:
        work.preparing = None
        raise
    if work.preparing is task:
        begin_admission()


def begin_admission(checkpoint=None):
    """Consume the waiter's token before the first potentially effective call."""
    for work in _current.get():
        if work.stopped:
            raise asyncio.CancelledError
        if work.preparing is not asyncio.current_task():
            continue
        saved = checkpoint() if checkpoint and hasattr(work.inbox, "begin_admission") else None
        if saved is None:
            work.inbox.end_preparation(work.event_id, work.preparation_token)
        else:
            work.inbox.begin_admission(work.event_id, work.preparation_token, saved)
            work.admitting = work.preparing
        work.preparing = None
        # An ambiguous producer exception must never trigger an in-process retry.
        work.admitted = True
        return work


def cancel_queued(task):
    """A stop or authorization refusal is final, unlike gateway shutdown."""
    for work in _owners.get(task, ()):
        work.stopped = True
        if work.preparing is task:
            work.inbox.end_preparation(work.event_id, work.preparation_token)
            work.preparing = None
    task.cancel()


def remember(key):
    """Record a dedupe key committed for the current deliveries, so a retry can release it."""
    for work in _current.get():
        work.keys.add(key)


def spawn(coroutine, *, admitted=None, **kwargs):
    """Track a task on the current deliveries.

    ``admitted`` reports whether the native agent accepted the event; without
    it, a finished part is assumed admitted, so its failure is never retried.
    """
    task = asyncio.create_task(coroutine, **kwargs)
    owners = list(_current.get())
    _owners[task] = owners
    for work in owners:
        work.add(task)
    def finished(done):
        _owners.pop(done, None)
        error = None if done.cancelled() else done.exception()
        success = not done.cancelled() and error is None
        rejection = error.code if isinstance(error, DeliveryFailed) else None
        accepted = done.cancelled() or admitted is None or bool(admitted())
        for work in owners:
            work.finish(done, success=success, rejection=rejection, admitted=accepted, error=error)
    if owners:
        task.add_done_callback(finished)
    return task


def background(coroutine, **kwargs):
    with scope(()):
        return asyncio.create_task(coroutine, **kwargs)


def _take(task):
    if task is None:
        return ()
    owners = _owners.pop(task, [])
    transferred = tuple(owners)
    owners.clear()
    for work in transferred:
        work.parts.discard(task)
    return transferred


def replace(coroutine, previous, *, admitted=None):
    owners = tuple(dict.fromkeys((*_current.get(), *_take(previous))))
    with scope(owners):
        task = spawn(coroutine, admitted=admitted)
    if previous is not None and not previous.done():
        previous.cancel()
    return task


@contextmanager
def adopt(previous):
    if previous is asyncio.current_task():
        yield
        return
    owners = tuple(dict.fromkeys((*_current.get(), *_take(previous))))
    part = object()
    for work in owners:
        work.add(part)
    success = False
    rejection = None
    failure = None
    try:
        with scope(owners):
            yield
        success = True
    except DeliveryFailed as error:
        rejection = error.code
        raise
    except Exception as error:
        failure = error
        raise
    finally:
        # Work here only prepares a turn; the turn it starts is tracked as its own part.
        for work in owners:
            work.finish(part, success=success, rejection=rejection, admitted=False, error=failure)
