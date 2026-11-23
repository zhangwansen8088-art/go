"""Optional embedding backend for memory retrieval.

Off unless ``EMBEDDING_BASE_URL`` and ``EMBEDDING_MODEL`` are both set: an
OpenAI-compatible ``/embeddings`` endpoint. Retrieval works without it (the
lexical fallback in :mod:`app.super_agent.workflows.generate_reply`), so a
deployment that has no embedding model running is fully functional — it just
matches on word form instead of meaning.

Every entry point returns ``None`` on any failure (disabled, network, bad
payload, wrong vector count) and logs a line; callers treat ``None`` as "use
the lexical path". Retrieval must never fail reply generation because an
embedding service is down.
"""

from __future__ import annotations

import logging
import math

import httpx

logger = logging.getLogger(__name__)

#: Settings are read lazily: ``app.config`` builds its Settings object at
#: import time, and a test that only wants to monkeypatch these functions must
#: not need a full environment.
_TIMEOUT_SECONDS = 15.0


def _settings():
    from app.config import settings

    return settings


def is_enabled() -> bool:
    settings = _settings()
    return bool(settings.embedding_base_url and settings.embedding_model)


def current_model() -> str | None:
    """The model id vectors are tagged with, so a model change re-embeds."""
    settings = _settings()
    return settings.embedding_model if is_enabled() else None


def embed(texts: list[str]) -> list[list[float]] | None:
    """Embed ``texts`` in one request; ``None`` means "use the fallback"."""
    if not texts:
        return []
    if not is_enabled():
        return None

    settings = _settings()
    headers = {"Content-Type": "application/json"}
    if settings.embedding_api_key:
        headers["Authorization"] = f"Bearer {settings.embedding_api_key}"
    payload = {"model": settings.embedding_model, "input": texts}
    url = settings.embedding_base_url.rstrip("/") + "/embeddings"
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS) as client:
            response = client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("embedding request failed: %s", exc)
        return None

    if response.status_code >= 400:
        logger.warning(
            "embedding request returned %s: %s",
            response.status_code,
            response.text[:200],
        )
        return None

    try:
        data = response.json()["data"]
        vectors = [item["embedding"] for item in data]
    except (KeyError, TypeError, ValueError):
        logger.warning("embedding response was not the expected shape")
        return None

    if len(vectors) != len(texts) or any(not v for v in vectors):
        logger.warning(
            "embedding response had %d vectors for %d texts",
            len(vectors),
            len(texts),
        )
        return None
    return [[float(x) for x in vector] for vector in vectors]


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity; 0.0 for mismatched or empty vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)
