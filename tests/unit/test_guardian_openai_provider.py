"""The generic OpenAI-compatible provider, with the network stubbed.

It is the concrete endpoint behind any OpenAI-compatible base URL; the Z.ai
tests cover the inherited request/response branches in detail. These pin the
standard default, the configurable base URL and the named quota failure.
"""

from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from cgis.guardian.providers import openai as mod
from cgis.guardian.providers.openai import OpenAIProvider, OpenAIQuotaError


class _Finding(BaseModel):
    verdict: str


def _reply(
    content: str = '{"verdict": "confirmed"}',
    *,
    status: int = 200,
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    payload = body or {
        "choices": [
            {"message": {"content": content}, "finish_reason": "stop"},
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }
    return httpx.Response(
        status,
        json=payload,
        request=httpx.Request("POST", f"{mod.DEFAULT_OPENAI_BASE_URL}/chat/completions"),
    )


def _serve(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    class _Client:
        def __init__(self, **_kw: object) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> httpx.Response:
            sent.append({"url": url, "headers": kwargs["headers"], "json": kwargs["json"]})
            return response

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return sent


@pytest.mark.asyncio
async def test_default_endpoint_and_bearer_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _serve(monkeypatch, _reply())
    provider = OpenAIProvider(api_key="k", model_name="gpt-test")
    assert await provider.generate_content("sys", "usr") == '{"verdict": "confirmed"}'
    assert sent[0]["url"] == "https://api.openai.com/v1/chat/completions"
    assert sent[0]["headers"]["Authorization"] == "Bearer k"
    assert sent[0]["json"]["model"] == "gpt-test"


@pytest.mark.asyncio
async def test_custom_base_url_and_json_object_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _serve(monkeypatch, _reply())
    provider = OpenAIProvider(
        api_key="k",
        model_name="qwen3.8-max",
        base_url="https://dashscope.example/compatible-mode/v1/",
    )
    await provider.generate_structured("sys", "usr", _Finding)
    assert sent[0]["url"] == "https://dashscope.example/compatible-mode/v1/chat/completions"
    assert sent[0]["json"]["response_format"] == {"type": "json_object"}


def test_empty_base_url_falls_back_to_the_default() -> None:
    provider = OpenAIProvider(api_key="k", model_name="m", base_url="  ")
    assert provider._base_url == mod.DEFAULT_OPENAI_BASE_URL  # noqa: SLF001


@pytest.mark.asyncio
async def test_429_raises_named_quota_error(monkeypatch: pytest.MonkeyPatch) -> None:
    response = httpx.Response(
        429,
        text="quota exhausted",
        request=httpx.Request("POST", f"{mod.DEFAULT_OPENAI_BASE_URL}/chat/completions"),
    )
    _serve(monkeypatch, response)
    provider = OpenAIProvider(api_key="k", model_name="m")
    with pytest.raises(OpenAIQuotaError, match="quota exhausted"):
        await provider.generate_content("s", "u")


@pytest.mark.asyncio
async def test_http_error_names_the_provider_and_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = httpx.Response(
        400,
        text="bad request body",
        request=httpx.Request("POST", f"{mod.DEFAULT_OPENAI_BASE_URL}/chat/completions"),
    )
    _serve(monkeypatch, response)
    provider = OpenAIProvider(api_key="k", model_name="m")
    with pytest.raises(RuntimeError, match=r"OpenAI returned HTTP 400.*bad request body"):
        await provider.generate_content("s", "u")


@pytest.mark.asyncio
async def test_non_object_json_body_reports_no_choices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway returning a JSON array must fail clearly, not with AttributeError."""
    _serve(monkeypatch, _reply(body=["unexpected"]))
    provider = OpenAIProvider(api_key="k", model_name="m")
    with pytest.raises(RuntimeError, match="no choices"):
        await provider.generate_content("s", "u")
