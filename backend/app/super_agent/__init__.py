"""The Super-agent: pure workflow modules the worker calls (design §3).

Nothing here owns a transaction or runs a loop. The worker claims a task,
calls :func:`app.super_agent.orchestrator.run`, and owns the commit.

**Deliberate exception —** :mod:`app.super_agent.workflows.distill_persona`
commits directly (nine times, by design), so the "workflows never commit" rule
below does *not* apply to it: distillation interleaves minutes-long model calls
with short writes, and holding one transaction across those calls would lock
rows other requests need (see that module's "Transaction shape"). It is the
only workflow allowed to commit; a new workflow should follow the rule, not
copy it.
"""
