"""``run_distill`` keeps the signature its callers rely on.

Written after a change threaded the account id through every model call: the
distillation gateway needed it too, and the one call site is easy to miss
because it is behind mem-persona's ``LLMClient`` interface. If this fails, the
worker's persona task is probably failing with a TypeError.
"""

import inspect


def test_run_distill_keeps_its_signature():
    from app.super_agent.workflows import distill_persona

    params = inspect.signature(distill_persona.run_distill).parameters
    assert list(params)[:2] == ["session", "user_id"]
    assert params["gateway"].default is None
    assert params["task"].kind is inspect.Parameter.KEYWORD_ONLY


def test_the_clients_wrapper_carries_the_account():
    """The adapter must remember whose material it is distilling, or the call
    falls back to the deployment's model instead of the account's."""
    from app.super_agent.workflows.distill_persona import GatewayLLMClient

    client = GatewayLLMClient(42)
    assert client._user_id == 42


def test_mem_personas_client_protocol_is_still_satisfied():
    """The interface mem-persona calls: ``complete(system, user) -> str``."""
    from app.super_agent.workflows.distill_persona import GatewayLLMClient

    params = inspect.signature(GatewayLLMClient.complete).parameters
    assert list(params) == ["self", "system", "user"]