"""Generic OpenAI-compatible provider for Guardian.

One concrete implementation of `OpenAICompatibleProvider` that sends the
standard chat-completions request to a configurable ``base_url`` with a Bearer
key. It covers any OpenAI-compatible endpoint (vLLM, Qwen/DashScope compatible
mode, a private gateway) without adding a bespoke provider for each vendor.
Z.ai is a thin subclass with its Coding Plan endpoint as the default.

Structured output uses ``response_format={"type": "json_object"}`` rather than
strict ``json_schema``: it is the form the broadest set of compatible servers
accept, and Guardian's prompts state the exact JSON shape. Callers still parse
and validate the reply defensively.
"""

from typing import Any, ClassVar, Final, override

import httpx
from pydantic import BaseModel

from cgis.guardian.providers.base import ProviderUsage
from cgis.guardian.providers.openai_compatible import OpenAICompatibleProvider

#: Standard OpenAI-compatible base URL; override with OPENAI_BASE_URL.
DEFAULT_OPENAI_BASE_URL: Final = "https://api.openai.com/v1"

#: Wall-clock budget for one call; large finder/skeptic prompts can take time.
DEFAULT_REQUEST_TIMEOUT: Final = 300.0

#: Completion budget for one call. A cap is not a reservation, and a truncated
#: reply is raised rather than returned as if it were a verdict.
DEFAULT_MAX_TOKENS: Final = 32000

_TOO_MANY_REQUESTS: Final = 429


class OpenAIQuotaError(RuntimeError):
    """Raised on HTTP 429 from an OpenAI-compatible endpoint.

    Never swallowed into "no verdict": a spent quota must be visible as a
    failed run, not read back as an empty review.
    """


class OpenAIProvider(OpenAICompatibleProvider):
    """A model reached through an OpenAI-shaped chat-completions API."""

    name: ClassVar[str] = "openai"
    _provider_label: ClassVar[str] = "OpenAI"

    def __init__(
        self,
        api_key: str,
        model_name: str,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        temperature: float | None = None,
    ) -> None:
        """Store the key, model, endpoint and generation settings.

        `temperature` is None by default and then not sent at all, matching the
        other sampled providers: an unset knob leaves the model's own value in
        place instead of inventing one.
        """
        super().__init__(api_key, model_name, timeout, max_tokens, temperature)
        # Empty or whitespace-only values collapse to the default, and a
        # trailing slash is removed so URL building is one expression.
        self._base_url = (base_url or "").strip().rstrip("/") or DEFAULT_OPENAI_BASE_URL

    @override
    def _payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """The request body: the shared chat-completions fields."""
        return self._shared_payload(system_prompt, user_prompt)

    @override
    def _response_format(self, schema: type[BaseModel]) -> dict[str, Any]:
        """Broadly accepted JSON mode; the schema is already in Guardian's prompts."""
        del schema
        return {"type": "json_object"}

    def _quota_message(self, response: httpx.Response) -> str:
        """The 429 message, carrying the provider's response body."""
        return (
            f"{self._provider_label} returned 429 for {self._model_name}: "
            f"{response.text.strip()[:400] or '(empty body)'}. "
            f"A run that continued would record unanswered findings, which is "
            f"indistinguishable from a skeptic that refutes nothing."
        )

    def _quota_error(self, response: httpx.Response) -> RuntimeError:
        """The named exception raised for a 429."""
        return OpenAIQuotaError(self._quota_message(response))

    @override
    async def _post(self, payload: dict[str, Any]) -> str:
        """One completion call; return the message content or raise a named error."""
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"{self._base_url}/chat/completions", headers=headers, json=payload
            )
        if response.status_code == _TOO_MANY_REQUESTS:
            raise self._quota_error(response)
        if response.is_error:
            _msg = (
                f"{self._provider_label} returned HTTP {response.status_code} for "
                f"{self._model_name}: {response.text.strip()[:400] or '(empty body)'}"
            )
            raise RuntimeError(_msg)
        body = response.json()
        if not body.get("choices"):
            _msg = f"{self._provider_label} returned no choices for {self._model_name}: {body}"
            raise RuntimeError(_msg)
        choice = body["choices"][0]
        usage = body.get("usage") or {}
        self._record_usage(
            ProviderUsage(
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
            )
        )
        message = choice.get("message") or {}
        content = str(message.get("content") or "")
        reasoning = str(message.get("reasoning_content") or "")
        if choice.get("finish_reason") == "length":
            _msg = (
                f"{self._model_name} hit the {self._max_tokens}-token budget before finishing. "
                f"Raise max_tokens; the reply so far is reasoning, not an answer."
            )
            raise RuntimeError(_msg)
        if not content.strip() and reasoning.strip():
            _msg = (
                f"{self._model_name} returned reasoning but no content. "
                f"The answer was cut off before it reached `content`; the "
                f"reasoning alone is not a verdict."
            )
            raise RuntimeError(_msg)
        return content
