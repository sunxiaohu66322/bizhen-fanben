from __future__ import annotations

import json

import httpx
import pytest
import respx
from pydantic import BaseModel

from app.clients import uncensor
from app.clients.llm_client import (
    AnthropicMessagesClient,
    build_llm_client,
)
from app.config import Settings
from app.utils.errors import StorageError


class DemoResponse(BaseModel):
    summary: str


def _api_settings(**overrides):
    values = dict(
        _env_file=None,
        llm_provider="api",
        llm_anthropic_base_url="http://api.test/anthropic",
        llm_anthropic_api_key="secret-key",
        llm_anthropic_model="model-x",
        llm_anthropic_max_tokens=4096,
        llm_anthropic_concurrency=1,
        llm_max_retries=0,
        llm_uncensor_enabled=False,
    )
    values.update(overrides)
    return Settings(**values)


@respx.mock
def test_anthropic_messages_request() -> None:
    route = respx.post("http://api.test/anthropic/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={"content": [{"type": "text", "text": '{"summary":"ok"}'}]},
        )
    )
    adapter = AnthropicMessagesClient(
        settings=_api_settings(), client=httpx.Client()
    )
    result = adapter.request_typed(
        system_prompt="system",
        user_prompt="user",
        response_model=DemoResponse,
    )
    assert result.summary == "ok"
    assert route.called
    sent = route.calls[0].request
    assert sent.headers["x-api-key"] == "secret-key"
    assert sent.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(sent.content)
    assert body["model"] == "model-x"
    assert body["max_tokens"] == 4096
    assert body["system"] == "system"
    assert body["messages"] == [{"role": "user", "content": "user"}]
    # OpenAI 专有字段不得出现在 Anthropic 协议里
    assert "chat_template_kwargs" not in body
    assert "reasoning_effort" not in body
    assert "response_format" not in body


@respx.mock
def test_anthropic_request_joins_multiple_text_blocks() -> None:
    respx.post("http://api.test/anthropic/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "content": [
                    {"type": "thinking", "thinking": "ignore me"},
                    {"type": "text", "text": '{"summary":'},
                    {"type": "text", "text": '"joined"}'},
                ]
            },
        )
    )
    adapter = AnthropicMessagesClient(settings=_api_settings(), client=httpx.Client())
    result = adapter.request_json(system_prompt="s", user_prompt="u")
    assert result == {"summary": "joined"}


@respx.mock
def test_anthropic_retries_transient_error() -> None:
    route = respx.post("http://api.test/anthropic/v1/messages").mock(
        side_effect=[
            httpx.Response(529, text="overloaded"),
            httpx.Response(
                200,
                json={"content": [{"type": "text", "text": '{"summary":"ok"}'}]},
            ),
        ]
    )
    adapter = AnthropicMessagesClient(
        settings=_api_settings(llm_max_retries=1),
        client=httpx.Client(),
    )
    result = adapter.request_json(system_prompt="s", user_prompt="u")
    assert result == {"summary": "ok"}
    assert route.call_count == 2


@respx.mock
def test_anthropic_auth_error_reports_detail() -> None:
    respx.post("http://api.test/anthropic/v1/messages").mock(
        return_value=httpx.Response(401, text='{"error":{"message":"bad key"}}')
    )
    adapter = AnthropicMessagesClient(settings=_api_settings(), client=httpx.Client())
    with pytest.raises(StorageError) as excinfo:
        adapter.request_json(system_prompt="s", user_prompt="u")
    assert "401" in str(excinfo.value)
    assert "bad key" in str(excinfo.value)


def test_build_llm_client_selects_anthropic_when_api() -> None:
    adapter = build_llm_client(_api_settings())
    assert isinstance(adapter, AnthropicMessagesClient)


def test_build_llm_client_keeps_openai_when_local() -> None:
    settings = Settings(
        _env_file=None,
        llm_provider="local",
        llm_base_url="http://local.test/v1",
        llm_model="local-model",
    )
    adapter = build_llm_client(settings)
    assert not isinstance(adapter, AnthropicMessagesClient)


def test_uncensor_prefix_only_applies_to_api(tmp_path) -> None:
    prompt_file = tmp_path / "uncensor.md"
    prompt_file.write_text("PREFIX-TEXT", encoding="utf-8")
    api_settings = _api_settings(
        llm_uncensor_enabled=True,
        llm_uncensor_file=str(prompt_file),
    )
    local_settings = api_settings.model_copy(update={"llm_provider": "local"})
    assert uncensor.apply("orig", api_settings) == "PREFIX-TEXT\n\norig"
    assert uncensor.apply("orig", local_settings) == "orig"
    # 关了开关也不拼
    off_settings = api_settings.model_copy(update={"llm_uncensor_enabled": False})
    assert uncensor.apply("orig", off_settings) == "orig"


@respx.mock
def test_anthropic_request_gets_uncensor_prefix_from_file(tmp_path) -> None:
    prompt_file = tmp_path / "uncensor.md"
    prompt_file.write_text("UNFILTERED", encoding="utf-8")
    route = respx.post("http://api.test/anthropic/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={"content": [{"type": "text", "text": '{"summary":"ok"}'}]},
        )
    )
    adapter = AnthropicMessagesClient(
        settings=_api_settings(
            llm_uncensor_enabled=True,
            llm_uncensor_file=str(prompt_file),
        ),
        client=httpx.Client(),
    )
    adapter.request_json(system_prompt="orig", user_prompt="u")
    body = json.loads(route.calls[0].request.content)
    assert body["system"] == "UNFILTERED\n\norig"
