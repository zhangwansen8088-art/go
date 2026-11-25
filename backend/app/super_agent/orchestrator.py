"""Task orchestrator: the one place ``task.task_type`` becomes a workflow.

The worker calls :func:`run` with a claimed task; this module looks the
handler up **by data** (the task type) and returns a :class:`Result`. It is a
pure function of ``(session, task)``: no loop, no commit, no background
thread (design §3, rule 1). The worker owns the transaction.

``mark_started`` and ``on_failure`` are the event-state hooks the worker needs
around the handler:

* ``mark_started`` runs in the *claim's* transaction, so ``received`` →
  ``analyzing`` survives a handler rollback. That is what keeps an event
  ``analyzing`` while its task is ``retrying`` (design §7, rule 1).
* ``on_failure`` runs only when the task has actually reached ``failed``;
  it moves the event to ``analysis_failed`` (rule 2).

Both are dispatched by ``task_type`` too, so the worker stays generic: it
never needs to know that an ``event_analysis`` task has an event at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType
from typing import Any

from sqlalchemy.orm import Session

from app.model_gateway import PermanentTaskError
from app.models.task import Task
from app.super_agent.workflows import (
    analyze_event,
    auto_reply,
    daily_digest,
    daily_tidy,
    distill_persona,
    generate_reply,
    inbound_notice,
    propose_memory,
)


@dataclass(frozen=True)
class Result:
    """What a workflow produced, in the form the worker stores."""

    task_type: str
    result_ref: str | None
    details: Any = None


#: task_type → workflow module. Registering a type here is the whole dispatch.
WORKFLOWS: dict[str, ModuleType] = {
    "event_analysis": analyze_event,
    "reply_generation": generate_reply,
    "memory_proposal": propose_memory,
    "persona_distillation": distill_persona,
    "daily_digest": daily_digest,
    "daily_tidy": daily_tidy,
    "auto_reply": auto_reply,
    "inbound_notice": inbound_notice,
}


def _workflow_for(task: Task) -> ModuleType:
    workflow = WORKFLOWS.get(task.task_type)
    if workflow is None:
        # An unknown type cannot be fixed by retrying: fail it immediately.
        raise PermanentTaskError(
            f"no workflow is registered for task type {task.task_type!r}"
        )
    return workflow


def run(session: Session, task: Task) -> Result:
    """Dispatch ``task`` to its workflow; does not commit."""
    workflow = _workflow_for(task)
    outcome = workflow.run(session, task)
    return Result(
        task_type=task.task_type,
        result_ref=outcome.result_ref,
        details=outcome,
    )


def mark_started(session: Session, task: Task) -> None:
    """Give the workflow a chance to record "work has begun"; does not commit.

    Called by the worker in the same transaction as the claim.
    """
    workflow = WORKFLOWS.get(task.task_type)
    hook = getattr(workflow, "mark_started", None)
    if hook is not None:
        hook(session, task)


def on_failure(session: Session, task: Task) -> None:
    """Record a terminal task failure on whatever the workflow owns; no commit."""
    workflow = WORKFLOWS.get(task.task_type)
    hook = getattr(workflow, "on_failure", None)
    if hook is not None:
        hook(session, task)
