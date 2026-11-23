"""Task 6: the single model gateway.

Every test drives a real ``httpx`` request pipeline through
``httpx.MockTransport`` — no sockets, no network, no API key ever leaves the
process. What the tests pin, and why:

* **``max_tokens`` is always sent.** A real run without it was truncated at
  ~128 tokens and cut JSON in half.
* **Empty content is a failure, not an answer.** Thinking models behind
  OpenAI-compatible shims can put the real output in ``reasoning`` and leave
  ``content`` empty; letting "" flow downstream writes a blank result.
* **429 is not a task failure.** The caller needs ``retry_after`` so it can
  set ``rate_limited_until`` instead of burning an attempt.
* **Non-429 4xx is permanent.** A malformed request must fail immediately,
  not retry three times.
* **No secret or payload ever reaches the log.**
"""

import json
import logging

import httpx
import pytest

from app import model_gateway


# A distinctive API key and body markers let the logging test prove that
# neither the key nor either message body is written to the log.
API_KEY = "sk-test-secret-do-not-log"
SYSTEM_MARKER = "SYSTEM-PROMPT-MARKER"
USER_MARKER = "USER-PROMPT-MARKER"
CONTENT_MARKER = "RESPONSE-BODY-MARKER"


@pytest.fixture(autouse=True)
def _keep_gateway_logger_enabled():
    """Alembic's ``fileConfig`` disables existing loggers for the rest of the
    session, so in a full-suite run this module's logger would be silent.
    Re-enable just this logger so the logging assertions inspect the gateway,
    not Alembic's side effect."""
    logger = logging.getLogger("app.model_gateway")
    was_disabled = logger.disabled
    logger.disabled = False
    try:
        yield
    finally:
        logger.disabled = was_disabled


def make_gateway(handler, **overrides):
    """A Gateway wired to a MockTransport, configured with a fake key."""
    kwargs = dict(
        base_url="https://api.example.test/v1",
        model="test-model",
        api_key=API_KEY,
        transport=httpx.MockTransport(handler),
    )
    kwargs.update(overrides)
    return model_gateway.Gateway(**kwargs)


def success_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "test-model-2026",
            "choices": [
                {"message": {"role": "assistant", "content": CONTENT_MARKER}}
            ],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        },
    )


@pytest.fixture
def gateway_with_fake_http():
    return make_gateway(success_handler)


@pytest.fixture
def gateway_returning_429():
    def handler(request):
        # No Retry-After header: the gateway must default to 60 seconds.
        return httpx.Response(429, json={"error": "rate limited"})

    return make_gateway(handler)


@pytest.fixture
def gateway_returning_empty():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "model": "thinking-model",
                # The real output sits in `reasoning`, content is empty — the
                # exact shim behaviour that produced a blank analysis.
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "reasoning": "the real answer",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            },
        )

    return make_gateway(handler)


def test_returns_usage_counts(gateway_with_fake_http):
    result = gateway_with_fake_http.generate("sys", "user")
    assert result.input_tokens > 0
    assert result.output_tokens > 0


def test_result_carries_content_provider_and_model(gateway_with_fake_http):
    result = gateway_with_fake_http.generate("sys", "user")
    assert result.content == CONTENT_MARKER
    assert result.provider == "openai"
    # The model reported by the API wins over the configured alias.
    assert result.model == "test-model-2026"


def test_always_sends_max_tokens_default_2048(monkeypatch):
    monkeypatch.delenv("MEM_LLM_MAX_TOKENS", raising=False)
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return success_handler(request)

    make_gateway(handler).generate("sys", "user")
    assert seen["max_tokens"] == 2048


def test_max_tokens_honours_environment(monkeypatch):
    monkeypatch.setenv("MEM_LLM_MAX_TOKENS", "512")
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return success_handler(request)

    make_gateway(handler).generate("sys", "user")
    assert seen["max_tokens"] == 512


def test_explicit_max_tokens_overrides_environment(monkeypatch):
    monkeypatch.setenv("MEM_LLM_MAX_TOKENS", "512")
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return success_handler(request)

    make_gateway(handler, max_tokens=256).generate("sys", "user")
    assert seen["max_tokens"] == 256


def _seen_read_timeout(handler, **overrides):
    """The per-request read timeout httpx carried into the transport."""
    seen = {}

    def capturing(request):
        seen.update(request.extensions.get("timeout") or {})
        return handler(request)

    make_gateway(capturing, **overrides).generate("sys", "user")
    return seen["read"]


def test_timeout_defaults_to_120(monkeypatch):
    """No env, no explicit value -> today's 120 s, unchanged."""
    monkeypatch.delenv("MEM_LLM_TIMEOUT", raising=False)
    assert _seen_read_timeout(success_handler) == 120


def test_timeout_honours_environment(monkeypatch):
    """A configured value must reach the HTTP client, not just be read."""
    monkeypatch.setenv("MEM_LLM_TIMEOUT", "300.5")
    assert _seen_read_timeout(success_handler) == 300.5


def test_explicit_timeout_overrides_environment(monkeypatch):
    monkeypatch.setenv("MEM_LLM_TIMEOUT", "300")
    assert _seen_read_timeout(success_handler, timeout=45) == 45


@pytest.mark.parametrize("raw", ["not-a-number", "", "0", "-5", "inf", "nan"])
def test_invalid_timeout_falls_back_with_a_warning(monkeypatch, caplog, raw):
    """A bad ``MEM_LLM_TIMEOUT`` must warn and default, never crash the build."""
    monkeypatch.setenv("MEM_LLM_TIMEOUT", raw)
    logger = logging.getLogger("app.model_gateway")
    was_disabled = logger.disabled
    logger.disabled = False
    try:
        with caplog.at_level(logging.WARNING, logger="app.model_gateway"):
            timeout = _seen_read_timeout(success_handler)
    finally:
        logger.disabled = was_disabled

    assert timeout == model_gateway.DEFAULT_TIMEOUT
    if raw != "":
        # The empty string is treated as "unset", like max_tokens.
        assert any(
            "MEM_LLM_TIMEOUT" in record.getMessage()
            for record in caplog.records
        )


def test_429_raises_rate_limited_with_default_60s(gateway_returning_429):
    with pytest.raises(model_gateway.RateLimited) as e:
        gateway_returning_429.generate("s", "u")
    assert e.value.retry_after == 60


def test_429_reads_retry_after_header():
    def handler(request):
        return httpx.Response(
            429,
            headers={"Retry-After": "12"},
            json={"error": "rate limited"},
        )

    with pytest.raises(model_gateway.RateLimited) as e:
        make_gateway(handler).generate("s", "u")
    assert e.value.retry_after == 12


def test_429_accepts_retry_after_http_date():
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone

    retry_at = datetime.now(timezone.utc) + timedelta(seconds=30)

    def handler(request):
        return httpx.Response(
            429,
            headers={"Retry-After": format_datetime(retry_at, usegmt=True)},
            json={"error": "rate limited"},
        )

    with pytest.raises(model_gateway.RateLimited) as e:
        make_gateway(handler).generate("s", "u")
    # HTTP-date resolution plus clock skew; just require a sane positive wait.
    assert 20 <= e.value.retry_after <= 31


def test_empty_content_raises(gateway_returning_empty):
    with pytest.raises(model_gateway.EmptyCompletion):
        gateway_returning_empty.generate("s", "u")


def test_whitespace_only_content_raises():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "  \n\t"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    with pytest.raises(model_gateway.EmptyCompletion):
        make_gateway(handler).generate("s", "u")


def test_never_logs_api_key_prompt_or_response_body(
    gateway_with_fake_http, caplog
):
    caplog.set_level(logging.DEBUG)
    gateway_with_fake_http.generate(SYSTEM_MARKER, USER_MARKER)
    text = caplog.text
    assert API_KEY not in text
    assert "sk-" not in text
    assert SYSTEM_MARKER not in text
    assert USER_MARKER not in text
    assert CONTENT_MARKER not in text
    # But the accounting we promised to log is there.
    assert "input_tokens" in text or "tokens" in text


def _assert_no_leak(caplog, exc_text=""):
    """The key and the error-body marker must never reach the log."""
    text = caplog.text
    assert API_KEY not in text
    assert "sk-" not in text
    assert CONTENT_MARKER not in text
    # And the exception we hand the caller must not echo the body either.
    assert CONTENT_MARKER not in exc_text


def test_error_paths_never_log_api_key_or_response_body(caplog):
    """A careless ``logger.error("... body=%s", response.text)`` would pass
    the success-only test; pin every failure path too."""
    caplog.set_level(logging.DEBUG)

    def returning(status, headers=None):
        def handler(request):
            return httpx.Response(
                status,
                headers=headers or {},
                json={"error": CONTENT_MARKER},
            )

        return make_gateway(handler)

    with pytest.raises(model_gateway.RateLimited) as e:
        returning(429).generate(SYSTEM_MARKER, USER_MARKER)
    _assert_no_leak(caplog, str(e.value))

    with pytest.raises(model_gateway.PermanentTaskError) as e:
        returning(400).generate(SYSTEM_MARKER, USER_MARKER)
    _assert_no_leak(caplog, str(e.value))

    with pytest.raises(model_gateway.GatewayError) as e:
        returning(503).generate(SYSTEM_MARKER, USER_MARKER)
    _assert_no_leak(caplog, str(e.value))

    def transport_failure(request):
        raise httpx.ConnectError(
            f"connection refused ({CONTENT_MARKER})", request=request
        )

    with pytest.raises(model_gateway.GatewayError) as e:
        make_gateway(transport_failure).generate(SYSTEM_MARKER, USER_MARKER)
    # The gateway logs only the exception *type* and re-raises a message that
    # carries the type, not the transport exception's text.
    _assert_no_leak(caplog, str(e.value))


def test_logs_accounting_metrics(gateway_with_fake_http, caplog):
    caplog.set_level(logging.DEBUG)
    gateway_with_fake_http.generate("sys", "user")
    text = caplog.text
    assert "test-model-2026" in text
    # Exact rendered fields, not bare digits that any timestamp could match.
    assert "input_tokens=11" in text
    assert "output_tokens=7" in text


def test_non_429_4xx_raises_permanent_task_error():
    def handler(request):
        return httpx.Response(400, json={"error": "bad request"})

    with pytest.raises(model_gateway.PermanentTaskError) as e:
        make_gateway(handler).generate("s", "u")
    assert e.value.status_code == 400


def test_5xx_raises_retryable_gateway_error():
    def handler(request):
        return httpx.Response(503, json={"error": "upstream down"})

    with pytest.raises(model_gateway.GatewayError) as e:
        make_gateway(handler).generate("s", "u")
    # Only a PermanentTaskError tells the worker to give up.
    assert not isinstance(e.value, model_gateway.PermanentTaskError)


def test_transport_error_is_retryable_gateway_error():
    def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(model_gateway.GatewayError) as e:
        make_gateway(handler).generate("s", "u")
    assert not isinstance(e.value, model_gateway.PermanentTaskError)


def test_permanent_task_error_is_not_retryable():
    """Behaviour, not just existence: the worker branches on these flags."""
    exc = model_gateway.PermanentTaskError("bad payload", status_code=422)
    assert exc.retryable is False
    assert exc.rate_limited is False
    assert exc.status_code == 422


def test_exception_retry_attributes_are_explicit():
    """Every exception carries ``retryable``/``rate_limited`` so Task 7 can
    branch on data instead of on ``except`` ordering. A subclass that forgets
    to set them would fall back to the safe retryable default. ``hasattr``
    rather than plain attribute access makes a missing flag a failure here,
    at the definition site, instead of at the worker."""
    expected = [
        (model_gateway.GatewayError, True, False),
        (model_gateway.EmptyCompletion, True, False),
        (model_gateway.PermanentTaskError, False, False),
        (model_gateway.RateLimited, False, True),
    ]
    for exc_type, retryable, rate_limited in expected:
        assert hasattr(exc_type, "retryable"), exc_type.__name__
        assert hasattr(exc_type, "rate_limited"), exc_type.__name__
        assert exc_type.retryable is retryable, exc_type.__name__
        assert exc_type.rate_limited is rate_limited, exc_type.__name__


def test_missing_usage_reports_zero_tokens():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "model": "test-model",
                "choices": [
                    {"message": {"role": "assistant", "content": CONTENT_MARKER}}
                ],
                # No "usage" key at all.
            },
        )

    result = make_gateway(handler).generate("s", "u")
    assert result.input_tokens == 0
    assert result.output_tokens == 0


@pytest.mark.parametrize("raw", ["inf", "999999", "-5", "nan"])
def test_retry_after_is_clamped(raw):
    def handler(request):
        return httpx.Response(
            429, headers={"Retry-After": raw}, json={"error": "rate limited"}
        )

    with pytest.raises(model_gateway.RateLimited) as e:
        make_gateway(handler).generate("s", "u")
    assert 0 <= e.value.retry_after <= model_gateway.MAX_RETRY_AFTER


def test_module_level_generate_uses_configured_gateway(monkeypatch):
    gateway = make_gateway(success_handler)
    monkeypatch.setattr(model_gateway, "_default_gateway", gateway)
    result = model_gateway.generate("sys", "user")
    assert result.content == CONTENT_MARKER
