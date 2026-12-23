"""Z.ai (GLM) provider — OpenAI-compatible API for standard and Coding Plan keys.

Z.ai exposes chat completions at ``/chat/completions`` with a Bearer API key.
The standard API lives under ``https://api.z.ai/api/paas/v4``;
GLM Coding Plan subscribers must use ``https://api.z.ai/api/coding/paas/v4``
(https://docs.z.ai/devpack/quick-start). The Coding Plan endpoint is the
default because that is the plan this provider was added for, and
``GUARDIAN_ZAI_BASE_URL`` overrides it for standard API keys or a gateway.

Structured output: Z.ai documents JSON mode as
``response_format={"type": "json_object"}`` with the expected shape described
in the prompt
(https://docs.z.ai/guides/capabilities/struct-output), so this provider always
uses that form rather than the strict ``json_schema`` shape some OpenAI
implementations accept. Guardian's finder and skeptic prompts already state the
exact JSON shape, and `skeptic.py` parses and validates the reply defensively.
"""

from typing import Any, ClassVar, Final, override

import httpx
from pydantic import BaseModel

from cgis.guardian.providers.base import ProviderUsage
from cgis.guardian.providers.openai_compatible import OpenAICompatibleProvider

#: GLM Coding Plan's OpenAI-compatible base (the standard API is
#: https://api.z.ai/api/paas/v4).
DEFAULT_ZAI_BASE_URL: Final = "https://api.z.ai/api/coding/paas/v4"

#: Wall-clock budget for one call; the finder and the skeptic send large prompts
#: and reasoning models can spend a long time before returning content.
DEFAULT_REQUEST_TIMEOUT: Final = 300.0

#: Completion budget for one call. A cap is not a reservation — it only bounds
#: a runaway or truncated reply; a cut-off reply is raised rather than returned.
DEFAULT_MAX_TOKENS: Final = 32000

_TOO_MANY_REQUESTS: Final = 429


class ZAIQuotaError(RuntimeError):
    """Raised on HTTP 429 from Z.ai.

    Never swallowed into "no verdict": a spent quota must be visible as a
    failed run, not read back as a skeptic that refuted nothing.
    """


class ZAIProvider(OpenAICompatibleProvider):
    """A GLM model reached through Z.ai's OpenAI-compatible chat API."""

    name: ClassVar[str] = "zai"

    def __init__(
        self,
        api_key: str,
        model_name: str,
        base_url: str = DEFAULT_ZAI_BASE_URL,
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
        # trailing slash is removed so url building is one expression.
        self._base_url = (base_url or "").strip().rstrip("/") or DEFAULT_ZAI_BASE_URL

    @override
    def _payload(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """The request body: the shared chat-completions fields."""
        return self._shared_payload(system_prompt, user_prompt)

    @override
    def _response_format(self, schema: type[BaseModel]) -> dict[str, Any]:
        """Z.ai's documented JSON mode; the schema is already in the prompt."""
        del schema
        return {"type": "json_object"}

    @override
    async def _post(self, payload: dict[str, Any]) -> str:
        """One completion call; return the message content or raise a named error."""
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                f"{self._base_url}/chat/completions", headers=headers, json=payload
            )
        if response.status_code == _TOO_MANY_REQUESTS:
            _msg = (
                f"Z.ai returned 429 for {self._model_name}: "
                f"{response.text.strip()[:400] or '(empty body)'}. "
                f"A run that continued would record unanswered findings, which is "
                f"indistinguishable from a skeptic that refutes nothing."
            )
            raise ZAIQuotaError(_msg)
        if response.is_error:
            _msg = (
                f"Z.ai returned HTTP {response.status_code} for {self._model_name}: "
                f"{response.text.strip()[:400] or '(empty body)'}"
            )
            raise RuntimeError(_msg)
        body = response.json()
        if not body.get("choices"):
            _msg = f"Z.ai returned no choices for {self._model_name}: {body}"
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
