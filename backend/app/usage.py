"""Model-call accounting: the gateway writes one row per answered call.

Why this module exists
----------------------

Usage has one correct unit — the **call** — and the business tables cannot
express it:

* ``event_analysis`` happens to hold one row per call, so summing it works;
* ``reply_candidates`` does **not**: one generation call stores up to three
  candidates and every one of them carries the *whole* call's
  ``input_tokens``/``output_tokens``. A naive ``SUM`` over the table reports
  3x for that call (a reviewed example: one 23-token call producing three
  candidates sums to 69).
* persona distillation (five provider calls per build: four dimensions plus
  one conflict pass) stored its token counts nowhere.

So accounting lives at the single funnel every call already goes through:
:meth:`app.model_gateway.Gateway.generate` calls :func:`record_call` once per
provider response that carries usage, before the content is validated. That
makes the count structurally independent of how many rows a workflow writes
(three candidates still prove one call) and covers workflows that store no
token columns at all.

Who is paying
-------------

The gateway does not know the user or the task type, so a workflow declares
them with :func:`record_model_calls` around its model calls::

    with usage.record_model_calls(event.user_id, "event_analysis"):
        result = model_gateway.generate(system, user)

A call made outside that context is not recorded (it would have no owner);
that is logged at debug level rather than being attributed to the wrong
user. ``task_type`` is the task's ``task_type`` string, so the usage report's
breakdown is interpretable without a mapping table.

Failure policy
--------------

Recording must never break a working model call: a database failure while
inserting the accounting row is logged at ERROR and swallowed. The model
result still returns. That is the only place an accounting error is allowed
to be non-fatal — losing one row is better than failing a generation the user
already paid for.

But an under-count must not be *silent*: every swallowed failure increments
:func:`recording_stats`' ``recording_failures``, and a model call made with no
usage context (a workflow that forgot ``record_model_calls``) logs a WARNING
and increments ``uncounted_calls``. ``GET /api/usage`` reports both counters,
so a total that is too low is visibly flagged instead of looking fine. The
counters are process-local by design (no extra table): a worker process's
failures are in its logs, and the API response reflects the process serving
it.

Accounting starts at migration ``0007`` (``model_calls``). Business rows
written before that migration are not reflected here; ``model_calls`` is the
billing source of truth, while the business rows remain each workflow's own
record.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Failures and unattributed calls since process start (see the docstring).
#: A lock, not a bare ``+=``: the gateway may be called from several threads.
_stats_lock = threading.Lock()
_recording_failures = 0
_uncounted_calls = 0


def recording_stats() -> dict[str, int]:
    """How many calls this process could not count, and why.

    ``recording_failures`` — the accounting insert failed (money spent, row
    missing). ``uncounted_calls`` — the call was made outside a usage context,
    so it had no owner to bill.
    """
    with _stats_lock:
        return {
            "recording_failures": _recording_failures,
            "uncounted_calls": _uncounted_calls,
        }


def reset_stats() -> None:
    """Zero the counters. Test support; never called by application code."""
    global _recording_failures, _uncounted_calls
    with _stats_lock:
        _recording_failures = 0
        _uncounted_calls = 0


def _note_recording_failure() -> int:
    global _recording_failures
    with _stats_lock:
        _recording_failures += 1
        return _recording_failures


def _note_uncounted_call() -> int:
    global _uncounted_calls
    with _stats_lock:
        _uncounted_calls += 1
        return _uncounted_calls


@dataclass(frozen=True)
class UsageContext:
    """Who is paying for the calls made inside this context."""

    user_id: int
    task_type: str


_current: ContextVar[UsageContext | None] = ContextVar(
    "model_call_usage_context", default=None
)


@contextmanager
def record_model_calls(user_id: int, task_type: str) -> Iterator[None]:
    """Attribute the model calls made inside this block to ``(user_id, task_type)``.

    Nests safely: the previous context is restored on exit, so a workflow
    cannot leak its identity into the next task in the same worker thread.
    """
    token = _current.set(UsageContext(user_id=user_id, task_type=task_type))
    try:
        yield
    finally:
        _current.reset(token)


def record_call(
    *, provider: str, model: str, input_tokens: int, output_tokens: int
) -> None:
    """Write one ``model_calls`` row if a usage context is active.

    Called by the gateway for every provider response carrying usage — one
    call, one row, regardless of how many business rows the caller writes.
    """
    context = _current.get()
    if context is None:
        # A workflow forgot record_model_calls: the call is real but has no
        # owner. Count it so the under-count is visible, not just debug noise.
        count = _note_uncounted_call()
        logger.warning(
            "model call outside a usage context; not recorded provider=%s "
            "model=%s uncounted_calls=%d",
            provider,
            model,
            count,
        )
        return
    try:
        _persist(context, provider, model, input_tokens, output_tokens)
    except Exception:  # pragma: no cover - exercised by the failure test
        # Never fail a successful model call because accounting failed — but
        # make the loss observable: the counter surfaces via /api/usage.
        count = _note_recording_failure()
        logger.exception(
            "could not record model call usage user_id=%s task_type=%s "
            "recording_failures=%d",
            context.user_id,
            context.task_type,
            count,
        )


def _persist(
    context: UsageContext,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
) -> None:
    """Insert the row in its own short transaction.

    A separate session is deliberate: the caller's transaction belongs to the
    worker (which may roll it back on a later workflow error), and a call that
    really happened must be counted even when the workflow result is discarded.
    """
    from app.db import SessionLocal
    from app.models.model_call import ModelCall

    with SessionLocal() as session:
        session.add(
            ModelCall(
                user_id=context.user_id,
                task_type=context.task_type,
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        )
        session.commit()
