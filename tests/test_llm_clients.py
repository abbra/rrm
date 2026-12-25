"""LLM clients send optional credentials without blocking unauthenticated endpoints."""

import io
import json
import secrets
import urllib.error

import pytest

from rrm import urlguard
from rrm.llm.anthropic_client import AnthropicClient
from rrm.llm.openai_client import OpenAIClient


@pytest.mark.parametrize(
    "client, env, header, response",
    [
        (OpenAIClient, "OPENAI_API_KEY", "Authorization", {"choices": [{"message": {"content": "ok"}}]}),
        (AnthropicClient, "ANTHROPIC_API_KEY", "X-api-key", {"content": [{"type": "text", "text": "ok"}]}),
    ],
)
@pytest.mark.parametrize("custom_url", [False, True])
@pytest.mark.parametrize("credential", ["none", "explicit", "environment"])
def test_optional_api_key(monkeypatch, client, env, header, response, custom_url, credential):
    explicit_key, env_key = secrets.token_hex(16), secrets.token_hex(16)
    monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    if credential == "environment":
        monkeypatch.setenv(env, env_key)
    kwargs = {}
    if custom_url:
        kwargs["base_url"] = "http://model.test/v1"
    if credential == "explicit":
        kwargs["api_key"] = explicit_key
    requests = []

    def urlopen(req, timeout, private):
        requests.append(req)
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(urlguard, "urlopen", urlopen)
    result = client(**kwargs).chat([{"role": "user", "content": "hello"}])
    assert result.content == "ok"
    assert len(requests) == 1
    expected_key = {"none": None, "explicit": explicit_key, "environment": env_key}[credential]
    expected_header = (f"Bearer {expected_key}" if client is OpenAIClient and expected_key else expected_key)
    assert requests[0].get_header(header) == expected_header
    assert requests[0].get_header("Content-type") == "application/json"
    if client is AnthropicClient:
        assert requests[0].get_header("Anthropic-version") == "2023-06-01"


@pytest.mark.parametrize("client, env", [(OpenAIClient, "OPENAI_API_KEY"), (AnthropicClient, "ANTHROPIC_API_KEY")])
def test_unauthenticated_endpoint_error_propagates(monkeypatch, client, env):
    monkeypatch.delenv(env, raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    def reject(req, timeout, private):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(urlguard, "urlopen", reject)
    with pytest.raises(urllib.error.HTTPError) as error:
        client().chat([{"role": "user", "content": "hello"}])
    assert error.value.code == 401
