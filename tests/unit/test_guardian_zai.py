"""The Z.ai provider, with the network stubbed.

The provider exists so a GLM Coding Plan key can drive both Guardian passes.
The tests pin the endpoint/headers, the JSON-mode shape Z.ai documents, and the
failure modes that would otherwise read as an empty verdict.
"""

from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from cgis.guardian.providers import zai as mod
from cgis.guardian.providers.zai import ZAIProvider, ZAIQuotaError


class _Finding(BaseModel):
    verdict: str


def _reply(
    content: str = '{"verdict": "confirmed"}',
    *,
    status: int = 200,
    finish: str = "stop",
    usage: dict[str, int] | None = None,
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    payload = body or {
        "choices": [{"message": {"content": content}, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7},
    }
    return httpx.Response(
        status,
        json=payload,
        request=httpx.Request("POST", f"{mod.DEFAULT_ZAI_BASE_URL}/chat/completions"),
    )


def _serve(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> list[dict[str, Any]]:
    """Route every POST to `response`; return captured url/headers/body triples."""
    sent: list[dict[str, Any]] = []

    class _Client:
        def __init__(self, **_kw: object) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> httpx.Response:
            sent.append(
                {
                    "url": url,
                    "headers": kwargs["headers"],
                    "json": kwargs["json"],
                }
            )
            return response

    monkeypatch.setattr(mod.httpx, "AsyncClient", _Client)
    return sent


def _provider(
    *,
    base_url: str = mod.DEFAULT_ZAI_BASE_URL,
    temperature: float | None = None,
) -> ZAIProvider:
    return ZAIProvider(
        api_key="k",
        model_name="glm-5.3-flash",
        base_url=base_url,
        temperature=temperature,
    )


class TestZAIRequestShape:
    """The endpoint and body must match what Z.ai documents."""

    @pytest.mark.asyncio
    async def test_uses_coding_plan_endpoint_with_bearer_auth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = _serve(monkeypatch, _reply())
        out = await _provider().generate_content("sys", "usr")
        assert out == '{"verdict": "confirmed"}'
        assert sent[0]["url"] == f"{mod.DEFAULT_ZAI_BASE_URL}/chat/completions"
        assert sent[0]["headers"]["Authorization"] == "Bearer k"
        payload = sent[0]["json"]
        assert payload["model"] == "glm-5.3-flash"
        assert payload["messages"] == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "usr"},
        ]
        assert "temperature" not in payload

    @pytest.mark.asyncio
    async def test_base_url_trailing_slash_and_standard_api_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = _serve(monkeypatch, _reply())
        provider = _provider(base_url="https://api.z.ai/api/paas/v4/")
        await provider.generate_content("s", "u")
        assert sent[0]["url"] == "https://api.z.ai/api/paas/v4/chat/completions"

    @pytest.mark.asyncio
    async def test_temperature_is_sent_when_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sent = _serve(monkeypatch, _reply())
        await _provider(temperature=0.2).generate_content("s", "u")
        assert sent[0]["json"]["temperature"] == 0.2

    @pytest.mark.asyncio
    async def test_structured_output_uses_json_object_not_json_schema(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Z.ai documents JSON mode plus the schema in the prompt, not strict json_schema."""
        sent = _serve(monkeypatch, _reply())
        await _provider().generate_structured("s", "u", _Finding)
        assert sent[0]["json"]["response_format"] == {"type": "json_object"}

    @pytest.mark.asyncio
    async def test_usage_is_recorded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _serve(
            monkeypatch,
            _reply(usage={"prompt_tokens": 100, "completion_tokens": 20}),
        )
        provider = _provider()
        await provider.generate_content("s", "u")
        assert provider.cumulative_usage.prompt_tokens == 100
        assert provider.cumulative_usage.completion_tokens == 20


class TestZAIFailures:
    """Each failure must raise with the provider's own reason, never empty output."""

    @pytest.mark.asyncio
    async def test_429_raises_named_quota_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = httpx.Response(
            429,
            text="rate limit exceeded",
            request=httpx.Request("POST", f"{mod.DEFAULT_ZAI_BASE_URL}/chat/completions"),
        )
        _serve(monkeypatch, response)
        provider = _provider()
        with pytest.raises(ZAIQuotaError, match="rate limit exceeded"):
            await provider.generate_content("s", "u")

    @pytest.mark.asyncio
    async def test_http_error_carries_status_and_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = httpx.Response(
            500,
            text="upstream exploded",
            request=httpx.Request("POST", f"{mod.DEFAULT_ZAI_BASE_URL}/chat/completions"),
        )
        _serve(monkeypatch, response)
        provider = _provider()
        with pytest.raises(RuntimeError, match=r"HTTP 500.*upstream exploded"):
            await provider.generate_content("s", "u")

    @pytest.mark.asyncio
    async def test_no_choices_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _serve(monkeypatch, _reply(body={"error": {"message": "model unavailable"}}))
        provider = _provider()
        with pytest.raises(RuntimeError, match="no choices"):
            await provider.generate_content("s", "u")

    @pytest.mark.asyncio
    async def test_length_finish_is_reported_not_returned(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(monkeypatch, _reply(content="partial reasoning", finish="length"))
        provider = _provider()
        with pytest.raises(RuntimeError, match="reasoning, not an answer"):
            await provider.generate_content("s", "u")

    @pytest.mark.asyncio
    async def test_reasoning_without_content_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        body = {
            "choices": [
                {
                    "message": {"content": "", "reasoning_content": "still thinking"},
                    "finish_reason": "stop",
                }
            ]
        }
        _serve(monkeypatch, _reply(body=body))
        provider = _provider()
        with pytest.raises(RuntimeError, match="reasoning but no content"):
            await provider.generate_content("s", "u")
