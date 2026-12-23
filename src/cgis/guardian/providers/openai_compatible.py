"""Shared request plumbing for OpenAI-compatible providers (#246, #775).

OpenRouter and OpenCode Go speak the same chat-completions shape, so the
prompt, budget, temperature and schema handling live here once. A change to
that contract moves both providers; only the endpoint, headers, error handling
and the reasoning knob remain provider-specific.
"""

from abc import ABC, abstractmethod
from typing import Any, ClassVar

import httpx
from pydantic import BaseModel

from cgis.guardian.providers.base import BaseProvider, ProviderUsage

_TOO_MANY_REQUESTS = 429


class OpenAICompatibleQuotaError(RuntimeError):
    """Raised on HTTP 429 from an OpenAI-compatible endpoint.

    Never swallowed into "no verdict": a spent quota must be visible as a
    failed run, not read back as a skeptic that refuted nothing.
    """


class OpenAICompatibleProvider(BaseProvider, ABC):
    """A model reached through an OpenAI-shaped chat-completions API."""

    #: Concrete subclasses declare their own `name`; this intermediate stays
    #: abstract (`_post` and `_payload` are still unimplemented), so
    #: `BaseProvider.__init_subclass__` does not demand one here.
    name: ClassVar[str]

    #: Human-readable name used in transport error messages.
    _provider_label: ClassVar[str] = "OpenAI-compatible"

    #: Exception class raised on HTTP 429, overridable per provider.
    _quota_error_cls: ClassVar[type[RuntimeError]] = OpenAICompatibleQuotaError

    #: Use the broadly accepted JSON object mode instead of strict `json_schema`.
    _json_object_mode: ClassVar[bool] = False

    def __init__(
        self,
        api_key: str,
        model_name: str,
        timeout: float,
        max_tokens: int,
        temperature: float | None,
    ) -> None:
        """Store the settings every OpenAI-compatible provider sends.

        `temperature` is None by default and then not sent at all, leaving the
        model's own value in place — the rule every sampled provider here
        follows, so an unset knob never becomes a value this project invented
        and could not describe afterwards.
        """
        super().__init__()
        self._api_key = api_key
        self._model_name = model_name
        self._timeout = timeout
        self._max_tokens = max_tokens
        self._temperature = temperature

    @abstractmethod
    async def _post(self, payload: dict[str, Any]) -> str:
        """Send one completion; return the message content or raise."""

    def _payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """The full request body; subclasses may add their own reasoning knob."""
        return self._shared_payload(system_prompt, user_prompt)

    def _shared_payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """The fields both providers send: model, prompt, budget, temperature."""
        payload: dict[str, Any] = {
            "model": self._model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": self._max_tokens,
        }
        # `is not None`, not truthiness: 0.0 is the one temperature that states
        # something, and a falsy test would drop exactly that value.
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        return payload

    def _response_format(self, schema: type[BaseModel]) -> dict[str, Any]:
        """The `response_format` body that asks for `schema`.

        Built in one place so the base pass and a provider's prompt-only
        fallback (opencode-go, #781) describe the same schema. Providers that
        use plain JSON-object mode (Z.ai, generic OpenAI-compatible) set
        `_json_object_mode` and let the prompt carry the shape.
        """
        if self._json_object_mode:
            return {"type": "json_object"}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "strict": True,
                "schema": schema.model_json_schema(),
            },
        }

    async def _post_chat_completion(self, payload: dict[str, Any], *, base_url: str) -> str:
        """POST one chat-completions request and validate its reply.

        Shared by concrete OpenAI-compatible providers so the endpoint path,
        error text, usage accounting and truncation/empty-content handling do
        not drift between them.
        """
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        url = f"{base_url.rstrip('/')}/chat/completions"
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, headers=headers, json=payload)
        if response.status_code == _TOO_MANY_REQUESTS:
            _msg = (
                f"{self._provider_label} returned 429 for {self._model_name}: "
                f"{response.text.strip()[:400] or '(empty body)'}. "
                f"A run that continued would record unanswered findings, which is "
                f"indistinguishable from a skeptic that refutes nothing."
            )
            raise self._quota_error_cls(_msg)
        if response.is_error:
            _msg = (
                f"{self._provider_label} returned HTTP {response.status_code} for "
                f"{self._model_name}: {response.text.strip()[:400] or '(empty body)'}"
            )
            raise RuntimeError(_msg)
        body = response.json()
        if not isinstance(body, dict) or not body.get("choices"):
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

    async def generate_content(self, system_prompt: str, user_prompt: str) -> str:
        """Free-text generation."""
        return await self._retry(lambda: self._post(self._payload(system_prompt, user_prompt)))

    async def generate_structured(
        self, system_prompt: str, user_prompt: str, schema: type[BaseModel]
    ) -> str:
        """Generation asked to conform to `schema`; returns raw JSON text."""
        payload = self._payload(system_prompt, user_prompt)
        payload["response_format"] = self._response_format(schema)
        return await self._retry(lambda: self._post(payload))
