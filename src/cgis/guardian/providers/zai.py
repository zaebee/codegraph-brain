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

from cgis.guardian.providers.openai_compatible import (
    OpenAICompatibleProvider,
    OpenAICompatibleQuotaError,
)

#: GLM Coding Plan's OpenAI-compatible base (the standard API is
#: https://api.z.ai/api/paas/v4).
DEFAULT_ZAI_BASE_URL: Final = "https://api.z.ai/api/coding/paas/v4"

#: Wall-clock budget for one call; the finder and the skeptic send large prompts
#: and reasoning models can spend a long time before returning content.
DEFAULT_REQUEST_TIMEOUT: Final = 300.0

#: Completion budget for one call. A cap is not a reservation — it only bounds
#: a runaway or truncated reply; a cut-off reply is raised rather than returned.
DEFAULT_MAX_TOKENS: Final = 32000


class ZAIQuotaError(OpenAICompatibleQuotaError):
    """Raised on HTTP 429 from Z.ai.

    Never swallowed into "no verdict": a spent quota must be visible as a
    failed run, not read back as a skeptic that refuted nothing.
    """


class ZAIProvider(OpenAICompatibleProvider):
    """A GLM model reached through Z.ai's OpenAI-compatible chat API."""

    name: ClassVar[str] = "zai"
    _provider_label: ClassVar[str] = "Z.ai"
    _quota_error_cls: ClassVar[type[RuntimeError]] = ZAIQuotaError
    _json_object_mode: ClassVar[bool] = True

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
        # trailing slash is removed so URL building is one expression.
        self._base_url = (base_url or "").strip().rstrip("/") or DEFAULT_ZAI_BASE_URL

    @override
    async def _post(self, payload: dict[str, Any]) -> str:
        """One completion call; return the message content or raise a named error."""
        return await self._post_chat_completion(payload, base_url=self._base_url)
