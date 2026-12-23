"""Generic OpenAI-compatible provider for Guardian.

One concrete implementation of `OpenAICompatibleProvider` that sends the
standard chat-completions request to a configurable ``base_url`` with a Bearer
key. It covers any OpenAI-compatible endpoint (vLLM, Qwen/DashScope compatible
mode, a private gateway) without adding a bespoke provider for each vendor.

Structured output uses ``response_format={"type": "json_object"}`` rather than
strict ``json_schema``: it is the form the broadest set of compatible servers
accept, and Guardian's prompts state the exact JSON shape. Callers still parse
and validate the reply defensively.
"""

from typing import Any, ClassVar, Final, override

from cgis.guardian.providers.openai_compatible import (
    OpenAICompatibleProvider,
    OpenAICompatibleQuotaError,
)

#: Standard OpenAI-compatible base URL; override with OPENAI_BASE_URL.
DEFAULT_OPENAI_BASE_URL: Final = "https://api.openai.com/v1"

#: Wall-clock budget for one call; large finder/skeptic prompts can take time.
DEFAULT_REQUEST_TIMEOUT: Final = 300.0

#: Completion budget for one call. A cap is not a reservation, and a truncated
#: reply is raised rather than returned as if it were a verdict.
DEFAULT_MAX_TOKENS: Final = 32000


class OpenAIQuotaError(OpenAICompatibleQuotaError):
    """Raised on HTTP 429 from an OpenAI-compatible endpoint.

    Never swallowed into "no verdict": a spent quota must be visible as a
    failed run, not read back as an empty review.
    """


class OpenAIProvider(OpenAICompatibleProvider):
    """A model reached through an OpenAI-shaped chat-completions API."""

    name: ClassVar[str] = "openai"
    _provider_label: ClassVar[str] = "OpenAI"
    _quota_error_cls: ClassVar[type[RuntimeError]] = OpenAIQuotaError
    _json_object_mode: ClassVar[bool] = True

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
    async def _post(self, payload: dict[str, Any]) -> str:
        """One completion call; return the message content or raise a named error."""
        return await self._post_chat_completion(payload, base_url=self._base_url)
