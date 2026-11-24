"""Gateway construction from settings.

The .env.example promises that MODEL_API_KEY may stay empty when the gateway
needs no auth (Ollama), so an empty key must not read as "not configured".
"""

from types import SimpleNamespace

import pytest

from app import model_gateway


def _settings(**over):
    base = {
        "model_base_url": "http://127.0.0.1:11434/v1",
        "model_name": "some-model",
        "model_api_key": None,
    }
    base.update(over)
    return SimpleNamespace(**base)


def test_gateway_builds_without_an_api_key():
    gateway = model_gateway.Gateway.from_settings(_settings(model_api_key=""))
    gateway.close()


def test_gateway_requires_base_url_and_model():
    with pytest.raises(RuntimeError):
        model_gateway.Gateway.from_settings(
            _settings(model_base_url=None, model_name=None)
        )
