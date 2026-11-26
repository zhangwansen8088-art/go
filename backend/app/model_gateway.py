"""The single gateway every model call goes through.

Business code must not import ``httpx`` to call a model directly; everything
funnels through :func:`generate`. That keeps one place responsible for the
behaviour the pipeline depends on:

* **``max_tokens`` is always sent.** A real run without it was truncated at
  roughly 128 tokens and returned half a JSON object. The default is 2048;
  ``MEM_LLM_MAX_TOKENS`` overrides it, and an explicit constructor value wins
  over both.
* **The timeout is configurable.** One slow distillation pass took 95 s, so the
  120 s default leaves almost no margin. ``MEM_LLM_TIMEOUT`` (seconds, float)
  overrides it exactly the way ``MEM_LLM_MAX_TOKENS`` overrides the token cap:
  an explicit constructor value wins, an invalid value logs a warning and falls
  back to the default instead of crashing.
* **Empty content is an error.** Thinking models behind OpenAI-compatible
  shims sometimes put the real output in a separate ``reasoning`` field and
  leave ``content`` empty. Raising :class:`EmptyCompletion` stops an empty
  string being written downstream as if it were a valid answer; the workflow
  decides whether that retries.
* **429 is not a task failure.** The supplier's ``Retry-After`` (60 seconds
  when the header is absent) is surfaced as :class:`RateLimited` so the
  caller can set ``rate_limited_until`` instead of calling ``finish.fail``
  and burning the task's ``attempts`` budget.
* **Permanent failures are distinguishable.** Non-429 4xx responses raise
  :class:`PermanentTaskError`, and so do callers that detect a schema error.
  Without that split the worker retries a malformed payload three times and
  masks a programming error as transient.
* **Usage is accounted.** Every :class:`ModelResult` carries ``input_tokens``
  and ``output_tokens`` from the API response, and every answered call is
  written to ``model_calls`` through :mod:`app.usage` — one row per call, no
  matter how many business rows the caller writes. A workflow declares the
  paying user and task type with ``usage.record_model_calls(...)`` around its
  model calls.

Logging discipline: only provider, model, token counts and latency are
logged. The API key, the prompt bodies and the response body never are.

Tests inject an ``httpx`` transport (``httpx.MockTransport``) so no socket is
ever opened; production builds one from :mod:`app.config`.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app import usage

logger = logging.getLogger(__name__)

#: Sent on every request. Without it OpenAI-compatible backends fall back to
#: a small default and truncate the answer mid-JSON.
DEFAULT_MAX_TOKENS = 2048

#: Environment override for :data:`DEFAULT_MAX_TOKENS`.
MAX_TOKENS_ENV = "MEM_LLM_MAX_TOKENS"

#: Environment override for :data:`DEFAULT_TIMEOUT`, in seconds (float).
TIMEOUT_ENV = "MEM_LLM_TIMEOUT"

#: Used when a 429 carries no usable ``Retry-After`` header.
DEFAULT_RETRY_AFTER = 60.0

#: Ceiling for any retry wait. A supplier can send ``Retry-After: inf`` or a
#: far-future HTTP-date; handing that to ``now + timedelta(seconds=...)``
#: overflows. One hour is long enough to respect a real limit.
MAX_RETRY_AFTER = 3600.0

#: Connection/read timeout for a single completion. Model calls are slow but
#: bounded; a hung request must surface as a retryable error, not hang a
#: worker forever.
DEFAULT_TIMEOUT = 120.0


@dataclass(frozen=True)
class ModelResult:
    """One successful completion and the accounting for it."""

    content: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int


class GatewayError(RuntimeError):
    """A retryable model-call failure (5xx, timeout, transport error).

    ``retryable`` and ``rate_limited`` are attributes rather than a subclass
    hierarchy the caller must order correctly: the worker branches on
    ``getattr(exc, "retryable", True)``, so a newly added exception that
    forgets to set them still gets the safe (retry) default.
    """

    retryable = True
    rate_limited = False


class PermanentTaskError(RuntimeError):
    """A failure retrying cannot fix; the task must be failed immediately.

    Raised for non-429 4xx responses here, and by workflow code for malformed
    payloads or schema errors. Task 7 inspects ``retryable`` and calls
    ``finish.fail(..., retryable=False)``.
    """

    retryable = False
    rate_limited = False

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RateLimited(GatewayError):
    """The supplier returned 429; retry after ``retry_after`` seconds.

    Not a task failure: the caller should set ``rate_limited_until`` on the
    task and leave ``attempts`` untouched. ``retryable = False`` keeps a
    generic ``except GatewayError`` from recording it as a task failure;
    ``rate_limited = True`` tells the caller to use the rate-limit path.
    """

    retryable = False
    rate_limited = True

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"model provider rate limited; retry after {retry_after}s")
        self.retry_after = retry_after


class EmptyCompletion(GatewayError):
    """The provider returned an empty (or whitespace-only) ``content``.

    Transient: the same prompt can succeed on a later attempt.
    """

    retryable = True
    rate_limited = False


def _settings():
    from app.config import settings

    return settings


def _clamp_retry_after(seconds: float) -> float:
    """Bound a wait to ``[0, MAX_RETRY_AFTER]``.

    ``inf`` and ``nan`` (both parseable via ``float()``) must not escape: a
    caller doing ``now + timedelta(seconds=inf)`` would overflow.
    """
    if seconds != seconds:  # NaN
        return DEFAULT_RETRY_AFTER
    return min(max(0.0, seconds), MAX_RETRY_AFTER)


def _parse_retry_after(raw: str | None) -> float:
    """Seconds to wait from a ``Retry-After`` value.

    Accepts the two forms RFC 9110 allows: delay-seconds and an HTTP-date.
    Anything unparseable falls back to :data:`DEFAULT_RETRY_AFTER`, and the
    result is clamped to :data:`MAX_RETRY_AFTER`.
    """
    if raw is None:
        return DEFAULT_RETRY_AFTER
    raw = raw.strip()
    if not raw:
        return DEFAULT_RETRY_AFTER
    try:
        return _clamp_retry_after(float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER
    if when is None:
        return DEFAULT_RETRY_AFTER
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return _clamp_retry_after(
        (when - datetime.now(timezone.utc)).total_seconds()
    )


def _extract_content(message: dict[str, Any]) -> str:
    """Pull text out of an OpenAI-style message.

    ``content`` is normally a string, but some compatible backends return a
    list of content parts. Anything that is not text (including ``None``)
    yields ``""`` so the caller raises :class:`EmptyCompletion` rather than
    treating a non-string as an answer.
    """
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") in (None, "text")
        ]
        return "".join(part for part in parts if isinstance(part, str))
    return ""


class Gateway:
    """An OpenAI-compatible chat-completions client with the rules baked in.

    ``transport`` is the seam tests use; production passes ``None`` and a
    regular :class:`httpx.Client` is built.
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        provider: str = "openai",
        max_tokens: int | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.provider = provider
        self.api_key = api_key
        self._max_tokens = max_tokens
        self._timeout = timeout
        self._client = httpx.Client(
            transport=transport, timeout=self._resolve_timeout()
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "Gateway":
        """Build from :mod:`app.config`; a missing field fails loudly.

        ``model_api_key`` is deliberately not required: a local gateway such
        as Ollama needs none, and .env.example documents that it may stay
        empty. Requiring it turned every local run into "not configured".
        """
        missing = [
            name
            for name in ("model_base_url", "model_name")
            if not getattr(settings, name, None)
        ]
        if missing:
            raise RuntimeError(
                "model gateway is not configured; missing settings: "
                + ", ".join(missing)
            )
        return cls(
            base_url=settings.model_base_url,
            model=settings.model_name,
            api_key=settings.model_api_key or "",
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "Gateway":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _resolve_max_tokens(self) -> int:
        """Explicit value, then ``MEM_LLM_MAX_TOKENS``, then the default."""
        if self._max_tokens is not None:
            return self._max_tokens
        raw = os.environ.get(MAX_TOKENS_ENV)
        if raw:
            try:
                value = int(raw)
            except ValueError:
                logger.warning(
                    "ignoring %s=%r: not an integer", MAX_TOKENS_ENV, raw
                )
            else:
                if value > 0:
                    return value
                logger.warning(
                    "ignoring %s=%r: must be positive", MAX_TOKENS_ENV, raw
                )
        return DEFAULT_MAX_TOKENS

    def _resolve_timeout(self) -> float:
        """Explicit value, then ``MEM_LLM_TIMEOUT``, then the default.

        Mirrors :meth:`_resolve_max_tokens`: a configured value that parses but
        is unusable (zero, negative, ``nan`` or ``inf``) is logged and ignored
        rather than handed to ``httpx``, where it would mean "no timeout" or a
        nonsensical deadline. A bad value must never crash the whole build.
        """
        if self._timeout is not None:
            return self._timeout
        raw = os.environ.get(TIMEOUT_ENV)
        if raw:
            try:
                value = float(raw)
            except ValueError:
                logger.warning(
                    "ignoring %s=%r: not a number", TIMEOUT_ENV, raw
                )
            else:
                if math.isfinite(value) and value > 0:
                    return value
                logger.warning(
                    "ignoring %s=%r: must be a positive finite number",
                    TIMEOUT_ENV,
                    raw,
                )
        return DEFAULT_TIMEOUT

    def generate(self, system: str, user: str) -> ModelResult:
        """Run one completion; raise on rate limit, empty content or failure."""
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            # Never conditional: this is the fix for truncated answers.
            "max_tokens": self._resolve_max_tokens(),
        }

        started = time.monotonic()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            # A local gateway (Ollama) needs no key; sending "Bearer " with an
            # empty key is worse than sending no header at all.
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
        except httpx.HTTPError as exc:
            # Transport failures (timeouts, refused connections) are
            # transient; the exception text carries no prompt or key.
            logger.warning(
                "model call failed provider=%s model=%s error=%s",
                self.provider,
                self.model,
                type(exc).__name__,
            )
            raise GatewayError(
                f"model request failed: {type(exc).__name__}"
            ) from exc

        latency_ms = int((time.monotonic() - started) * 1000)

        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            logger.warning(
                "model rate limited provider=%s model=%s retry_after=%ss",
                self.provider,
                self.model,
                retry_after,
            )
            raise RateLimited(retry_after)

        if 400 <= response.status_code < 500:
            # A malformed request will fail identically on every retry.
            logger.error(
                "model request rejected provider=%s model=%s status=%s",
                self.provider,
                self.model,
                response.status_code,
            )
            raise PermanentTaskError(
                f"model request rejected with status {response.status_code}",
                status_code=response.status_code,
            )

        if response.status_code >= 500:
            logger.warning(
                "model upstream error provider=%s model=%s status=%s",
                self.provider,
                self.model,
                response.status_code,
            )
            raise GatewayError(
                f"model provider returned status {response.status_code}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            # The provider answered (and billed) but the body is unusable, so
            # usage is unknown: count the call with zero tokens rather than
            # letting it vanish from the report.
            usage.record_call(
                provider=self.provider,
                model=self.model,
                input_tokens=0,
                output_tokens=0,
            )
            raise GatewayError("model response was not valid JSON") from exc

        choices = body.get("choices") or []
        message = (
            choices[0].get("message", {})
            if choices and isinstance(choices[0], dict)
            else {}
        )
        content = _extract_content(message) if isinstance(message, dict) else ""

        usage_payload = body.get("usage") or {}
        input_tokens = int(usage_payload.get("prompt_tokens") or 0)
        output_tokens = int(usage_payload.get("completion_tokens") or 0)
        model = body.get("model") or self.model

        logger.info(
            "model call provider=%s model=%s input_tokens=%d "
            "output_tokens=%d latency_ms=%d",
            self.provider,
            model,
            input_tokens,
            output_tokens,
            latency_ms,
        )

        # Account the call before validating the content: the provider
        # answered and the tokens were spent even when the content turns out
        # to be empty and is rejected below. One call, one row.
        usage.record_call(
            provider=self.provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

        if not content.strip():
            # Do NOT log ``message``: it may hold reasoning or prompt-derived
            # text, and the whole point is that this content is unusable.
            raise EmptyCompletion(
                "model returned empty content; refusing to treat it as an answer"
            )

        return ModelResult(
            content=content,
            provider=self.provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )


#: Built on first module-level :func:`generate` call, from app settings.
_default_gateway: Gateway | None = None

#: Per-account gateways, keyed by user id. Built on first use and reused, so a
#: busy account does not rebuild an httpx client on every call. Cleared when a
#: console edit changes that account's configuration.
_user_gateways: dict[int, "Gateway"] = {}


def _get_default_gateway() -> Gateway:
    global _default_gateway
    if _default_gateway is None:
        _default_gateway = Gateway.from_settings(_settings())
    return _default_gateway


def _gateway_for(user_id: int | None) -> "Gateway":
    """The gateway a call by ``user_id`` should use.

    With no account, the deployment default — exactly the pre-existing
    behaviour. With one, that account's own row when it has configured a
    model; otherwise the same default. Building here (rather than at import)
    keeps a misconfigured endpoint from stopping the worker at startup.
    """
    if user_id is None:
        return _get_default_gateway()

    cached = _user_gateways.get(user_id)
    if cached is not None:
        return cached

    from app import models_registry
    from app.db import SessionLocal

    with SessionLocal() as session:
        effective = models_registry.effective(session, user_id)
        # The row is detached after the session closes; copy what is needed.
        kwargs = effective.as_gateway_kwargs()

    if effective.source != "database":
        return _get_default_gateway()

    gateway = Gateway(**kwargs)  # type: ignore[arg-type]
    _user_gateways[user_id] = gateway
    return gateway


def forget_user_gateway(user_id: int) -> None:
    """Drop a cached per-account gateway after its configuration changed."""
    gateway = _user_gateways.pop(user_id, None)
    if gateway is not None:
        gateway.close()


def generate(system: str, user: str, user_id: int | None = None) -> ModelResult:
    """Run one completion through the gateway for ``user_id`` (or the default).

    This is the interface business code imports. Passing ``user_id`` makes the
    call use that account's configured model; omitting it keeps the
    deployment-wide default, which is what every existing caller does.
    """
    return _gateway_for(user_id).generate(system, user)
