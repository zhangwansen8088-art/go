"""The Super-agent: pure workflow modules the worker calls (design §3).

Nothing here owns a transaction or runs a loop. The worker claims a task,
calls :func:`app.super_agent.orchestrator.run`, and owns the commit.
"""
