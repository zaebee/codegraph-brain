"""Testable orchestration for the guardian review script."""

import asyncio
import math
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal

import structlog

from cgis.guardian.chunked import run_review_routed
from cgis.guardian.collector import ContextCollector
from cgis.guardian.diff_index import diff_line_content
from cgis.guardian.findings import ReviewResult
from cgis.guardian.github_poster import post_inline_review
from cgis.guardian.metrics import ReviewStatus, SkepticRecord, record_review
from cgis.guardian.providers.anthropic import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_EFFORT,
    AnthropicProvider,
)
from cgis.guardian.providers.base import BaseProvider, ProviderUsage
from cgis.guardian.providers.gemini import GeminiProvider
from cgis.guardian.providers.mistral import MistralProvider
from cgis.guardian.providers.ollama import (
    DEFAULT_OLLAMA_NUM_CTX,
    DEFAULT_OLLAMA_NUM_PREDICT,
    OllamaProvider,
)
from cgis.guardian.providers.openai import DEFAULT_OPENAI_BASE_URL, OpenAIProvider
from cgis.guardian.providers.opencode import (
    DEFAULT_OPENCODE_BASE_URL,
    DEFAULT_OPENCODE_EFFORT,
    DEFAULT_OPENCODE_MODEL,
    OpenCodeProvider,
)
from cgis.guardian.providers.openrouter import OpenRouterProvider
from cgis.guardian.providers.zai import DEFAULT_ZAI_BASE_URL, ZAIProvider
from cgis.guardian.recording import save_finder_recording
from cgis.guardian.render import render_report

log = structlog.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_MISTRAL_MODEL = "mistral-medium-latest"


def _ollama_host(env: Mapping[str, str]) -> str | None:
    """GUARDIAN_OLLAMA_HOST, or None so the ollama client uses localhost:11434.

    Collapses empty/whitespace-only values to None at the boundary so a blank
    env var never reaches the client as an invalid host.
    """
    return (env.get("GUARDIAN_OLLAMA_HOST") or "").strip() or None


def impact_threshold(env: Mapping[str, str]) -> int:
    """GUARDIAN_IMPACT_THRESHOLD clamped to 0-10; 0 (nothing hidden) on absence or garbage.

    Ships inert on purpose (#246 §3.5): the threshold is chosen from the
    benchmark's score distribution, not guessed. A garbage value must not
    silently hide findings, so it degrades to "hide nothing".
    """
    raw = (env.get("GUARDIAN_IMPACT_THRESHOLD") or "").strip()
    if not raw:
        return 0
    try:
        return max(0, min(10, int(raw)))
    except ValueError:
        log.warning("Invalid GUARDIAN_IMPACT_THRESHOLD; hiding nothing.", value=raw)
        return 0


def _ollama_num_ctx(env: Mapping[str, str]) -> int:
    """GUARDIAN_OLLAMA_NUM_CTX as an int, or the provider default (avoids silent truncation)."""
    raw = (env.get("GUARDIAN_OLLAMA_NUM_CTX") or "").strip()
    if not raw:
        return DEFAULT_OLLAMA_NUM_CTX
    try:
        return int(raw)
    except ValueError:
        log.warning("Invalid GUARDIAN_OLLAMA_NUM_CTX; using default.", value=raw)
        return DEFAULT_OLLAMA_NUM_CTX


#: How a run's sampling temperature came to be what it was (#393).
#:
#: Declared here rather than beside the field it types in `martian.py`, which is
#: where a reader would look first. `runner` is a seed of the review-fingerprint
#: closure and `martian` is outside it, so importing the type the natural
#: direction — runner from martian — would pull `martian` and everything it
#: reaches into the digest and stale every fingerprint in the corpora. The
#: import therefore goes the other way, and this comment is the signpost.
TemperatureSource = Literal["explicit", "provider_default"]


def temperature_setting(env: Mapping[str, str]) -> tuple[float | None, TemperatureSource]:
    """The sampling temperature and *how it came to be that*, together (#393).

    Returned as one value because the two answers must agree and reading the
    same environment variable twice is how they stop agreeing. `temperature`
    below delegates here, so there is one parse and one decision.

    `("provider_default")` covers both the unset case and an unparseable value,
    and that is not a shortcut: on a typo the warning fires and the run really
    does proceed on the provider's default, so the record would be wrong to
    claim anything else. An unparseable value warns and falls back rather than
    raising — the same policy as GUARDIAN_OLLAMA_NUM_CTX, and a typo should not
    abort a run that costs money partway through.

    Why the source cannot be inferred from the float alone: `None` in a
    `float | None` field is written by an absent key *and* by an explicit null,
    and `ReviewRecord` renders both identically — verified, the round-tripped
    JSON is byte-identical. So "ran on the provider's default" and "nothing was
    recorded" are indistinguishable in every row written before #393, and no
    convention about the float's value can separate them after the fact.
    """
    raw = (env.get("GUARDIAN_TEMPERATURE") or "").strip()
    if not raw:
        return None, "provider_default"
    try:
        parsed = float(raw)
    except ValueError:
        log.warning("Invalid GUARDIAN_TEMPERATURE; using the provider default.", value=raw)
        return None, "provider_default"
    # `float()` accepts more than a temperature can be. Negative is invalid
    # sampling everywhere and would fail at the API, losing the run. The
    # non-finite cases are worse and are the reason this is `isfinite` rather
    # than `>= 0`: `float("nan")`, `float("inf")` and an overflowing literal
    # like "1e400" all parse, and none of them is caught by a sign test — NaN
    # and inf are not less than zero. A NaN would then be *recorded*, and
    # `json.dumps` writes it as the bare token `NaN`, which is not valid JSON:
    # Python reads it back as an extension, a strict reader downstream cannot
    # read the line at all. A bad environment variable must not be able to
    # produce a corpus row nobody else can parse.
    #
    # No upper bound. Providers disagree on their maxima and change them, so a
    # number here would be invented rather than known — and being wrong in that
    # direction refuses a setting that would have worked.
    if not math.isfinite(parsed) or parsed < 0:
        log.warning(
            "GUARDIAN_TEMPERATURE is not a usable temperature; using the provider default.",
            value=raw,
        )
        return None, "provider_default"
    return parsed, "explicit"


def temperature(env: Mapping[str, str]) -> float | None:
    """GUARDIAN_TEMPERATURE as a float, or None to leave the API's own default.

    None rather than an invented default, because Phases 1 and 2 of #342 ran on
    provider defaults and the spec keeps that frozen; only a phase that
    registered a value before spending sets one.

    This is what the providers need — the value to send, or nothing to send.
    A caller writing a *record* wants `temperature_setting`, which also says
    whether the None was chosen or inherited.
    """
    return temperature_setting(env)[0]


def _ollama_num_predict(env: Mapping[str, str]) -> int:
    """GUARDIAN_OLLAMA_NUM_PREDICT as an int, or the provider default.

    Warns and falls back on a typo rather than raising: the same policy as
    GUARDIAN_OLLAMA_NUM_CTX, and a bad value should not abort a run that has
    already spent an hour.
    """
    raw = (env.get("GUARDIAN_OLLAMA_NUM_PREDICT") or "").strip()
    if not raw:
        return DEFAULT_OLLAMA_NUM_PREDICT
    try:
        return int(raw)
    except ValueError:
        log.warning("Invalid GUARDIAN_OLLAMA_NUM_PREDICT; using default.", value=raw)
        return DEFAULT_OLLAMA_NUM_PREDICT


def _ollama_penalties(env: Mapping[str, str]) -> Mapping[str, float] | None:
    """None for this project's extraction defaults, {} for the model's own.

    A switch rather than a decision, because the decision is unmeasured.
    Neutralising the repetition penalties was argued from the shape of the task
    — the finder's JSON repeats its keys by construction — and the run after it
    did not terminate. The fixtures differed, so that neither confirms nor
    refutes it, which is precisely why it belongs behind a flag that an
    experiment can flip and report.
    """
    if (env.get("GUARDIAN_OLLAMA_PENALTIES") or "").strip().lower() == "model":
        return {}
    return None


def _build_mistral(env: Mapping[str, str], model_override: str | None) -> tuple[BaseProvider, str]:
    """Construct a MistralProvider; MISTRAL_API_KEY is required."""
    key = env.get("MISTRAL_API_KEY")
    if not key:
        _msg = "MISTRAL_API_KEY must be set when GUARDIAN_PROVIDER=mistral"
        raise RuntimeError(_msg)
    model = model_override or DEFAULT_MISTRAL_MODEL
    provider = MistralProvider(api_key=key, model_name=model, temperature=temperature(env))
    return provider, model


def _build_gemini(env: Mapping[str, str], model_override: str | None) -> tuple[BaseProvider, str]:
    """Construct a GeminiProvider; GEMINI_API_KEY is required."""
    key = env.get("GEMINI_API_KEY")
    if not key:
        _msg = "GEMINI_API_KEY must be set when GUARDIAN_PROVIDER=gemini"
        raise RuntimeError(_msg)
    model = model_override or DEFAULT_GEMINI_MODEL
    return GeminiProvider(api_key=key, model_name=model), model


def _build_openrouter(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str]:
    """Construct an OpenRouterProvider; OPENROUTER_API_KEY and a model are required.

    No default model on purpose. OpenRouter fronts hundreds of models whose
    availability and cost differ by orders of magnitude, and a default would
    silently pick one nobody chose — the opposite of what this provider exists
    for, which is naming a third vendor explicitly (#246).
    """
    key = env.get("OPENROUTER_API_KEY")
    if not key:
        _msg = "OPENROUTER_API_KEY must be set when GUARDIAN_PROVIDER=openrouter"
        raise RuntimeError(_msg)
    if not model_override:
        _msg = (
            "GUARDIAN_MODEL must name an OpenRouter model (e.g. "
            "'nvidia/nemotron-3-super-120b-a12b:free'); there is no default."
        )
        raise RuntimeError(_msg)
    return (
        OpenRouterProvider(api_key=key, model_name=model_override, temperature=temperature(env)),
        model_override,
    )


def _openai_base_url(env: Mapping[str, str]) -> str:
    """OPENAI_BASE_URL, or OpenAI's public API when unset/blank."""
    return (env.get("OPENAI_BASE_URL") or "").strip() or DEFAULT_OPENAI_BASE_URL


def _build_openai(env: Mapping[str, str], model_override: str | None) -> tuple[BaseProvider, str]:
    """Construct a generic OpenAI-compatible provider; key and model are required."""
    key = env.get("OPENAI_API_KEY")
    if not key:
        _msg = "OPENAI_API_KEY must be set when GUARDIAN_PROVIDER=openai"
        raise RuntimeError(_msg)
    if not model_override:
        _msg = (
            "GUARDIAN_MODEL must name a model when GUARDIAN_PROVIDER=openai; there is no default."
        )
        raise RuntimeError(_msg)
    provider = OpenAIProvider(
        api_key=key,
        model_name=model_override,
        base_url=_openai_base_url(env),
        temperature=temperature(env),
    )
    return provider, model_override


def _zai_base_url(env: Mapping[str, str]) -> str:
    """GUARDIAN_ZAI_BASE_URL, or the GLM Coding Plan endpoint when unset/blank."""
    return (env.get("GUARDIAN_ZAI_BASE_URL") or "").strip() or DEFAULT_ZAI_BASE_URL


def _build_zai(env: Mapping[str, str], model_override: str | None) -> tuple[BaseProvider, str]:
    """Construct a ZAIProvider; ZAI_API_KEY and an explicit model are required."""
    key = env.get("ZAI_API_KEY")
    if not key:
        _msg = "ZAI_API_KEY must be set when GUARDIAN_PROVIDER=zai"
        raise RuntimeError(_msg)
    if not model_override:
        _msg = (
            "GUARDIAN_MODEL must name a Z.ai model (e.g. 'glm-5.3-flash' or "
            "'glm-5.4'); there is no default."
        )
        raise RuntimeError(_msg)
    provider = ZAIProvider(
        api_key=key,
        model_name=model_override,
        base_url=_zai_base_url(env),
        temperature=temperature(env),
    )
    return provider, model_override


def _opencode_base_url(env: Mapping[str, str]) -> str:
    """GUARDIAN_OPENCODE_BASE_URL, or the gateway's default when unset or blank.

    Collapses an empty/whitespace-only value to the default at the boundary, so
    a blank GitHub variable pins nothing rather than producing a URL with no
    host. A trailing slash is the provider's to remove.
    """
    return (env.get("GUARDIAN_OPENCODE_BASE_URL") or "").strip() or DEFAULT_OPENCODE_BASE_URL


def _build_opencode(env: Mapping[str, str], model_override: str | None) -> tuple[BaseProvider, str]:
    """Construct an OpenCodeProvider; OPENCODE_API_KEY is required.

    Unlike OpenRouter there is one default model: the gateway is not a catalog
    of hundreds, and `deepseek-v4.1-flash` is the measured cheap model this
    provider exists for. GUARDIAN_MODEL still overrides it.
    """
    key = env.get("OPENCODE_API_KEY")
    if not key:
        _msg = "OPENCODE_API_KEY must be set when GUARDIAN_PROVIDER=opencode-go"
        raise RuntimeError(_msg)
    model = model_override or DEFAULT_OPENCODE_MODEL
    effort = (env.get("GUARDIAN_OPENCODE_EFFORT") or "").strip() or DEFAULT_OPENCODE_EFFORT
    provider = OpenCodeProvider(
        api_key=key,
        model_name=model,
        base_url=_opencode_base_url(env),
        effort=effort,
        temperature=temperature(env),
    )
    return provider, model


def _anthropic(env: Mapping[str, str], model: str) -> AnthropicProvider:
    """An AnthropicProvider on ANTHROPIC_API_KEY, refusing a set GUARDIAN_TEMPERATURE.

    Refused rather than dropped: current Claude models answer a sampling value
    with a 400, and a run that registered a temperature and quietly ran without
    one would record a setting it never had. Depth is GUARDIAN_ANTHROPIC_EFFORT.
    """
    key = env.get("ANTHROPIC_API_KEY")
    if not key:
        _msg = "ANTHROPIC_API_KEY must be set for an anthropic finder or skeptic"
        raise RuntimeError(_msg)
    if temperature(env) is not None:
        _msg = (
            "GUARDIAN_TEMPERATURE is set, and Claude models reject a sampling value. "
            "Unset it; set GUARDIAN_ANTHROPIC_EFFORT to change how hard the model thinks."
        )
        raise RuntimeError(_msg)
    effort = (env.get("GUARDIAN_ANTHROPIC_EFFORT") or "").strip() or DEFAULT_EFFORT
    return AnthropicProvider(api_key=key, model_name=model, effort=effort)


def _build_anthropic(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str]:
    """Construct an AnthropicProvider; never auto-selected, so a stray key spends nothing."""
    model = model_override or DEFAULT_ANTHROPIC_MODEL
    return _anthropic(env, model), model


def _build_ollama(env: Mapping[str, str], model_override: str | None) -> tuple[BaseProvider, str]:
    """Construct an OllamaProvider; GUARDIAN_MODEL names the model (no API key)."""
    if not model_override:
        _msg = "GUARDIAN_MODEL must name an Ollama model when GUARDIAN_PROVIDER=ollama"
        raise RuntimeError(_msg)
    provider = OllamaProvider(
        model_name=model_override,
        host=_ollama_host(env),
        num_ctx=_ollama_num_ctx(env),
        temperature=temperature(env),
        penalties=_ollama_penalties(env),
        num_predict=_ollama_num_predict(env),
    )
    return provider, model_override


def _model_from_env(env: Mapping[str, str], key: str) -> str | None:
    """The model named by `key`, refused when it carries surrounding whitespace.

    Refused rather than trimmed. A model name is recorded verbatim on every
    review record and, downstream, is hashed into a permanent reviewer
    identity — so `"gemini-2.5-flash "` and `"gemini-2.5-flash"` are two
    reviewers, and the first renders identically to the second in every log,
    diff and terminal anyone will look at. Trimming here would repair the
    symptom and leave the misconfigured variable alive to do something else
    later; refusing kills the run at the mistake (#382). Same reasoning as
    `reject_metrics_path` (#350) and `mcp_server._reject_db_path` (#315).

    Casing is deliberately left alone. A model name is an identifier, not a
    label: Ollama tags are case-sensitive in principle, so lowercasing for
    storage would be lossy and refusing mixed case would break a legitimate
    name. Whitespace is different in kind — never part of an identifier — so
    removing it loses nothing and keeping it costs an entity.

    An empty value stays falsy and is treated as absent by the callers, exactly
    as before.
    """
    value = env.get(key)
    if value is not None and value != value.strip():
        _msg = (
            f"{key}={value!r} has surrounding whitespace. The model name is recorded "
            f"verbatim and identifies the reviewer, so this and {value.strip()!r} would "
            f"be two different reviewers. Fix the variable rather than have it trimmed here."
        )
        raise RuntimeError(_msg)
    return value


def build_provider(env: Mapping[str, str]) -> tuple[BaseProvider, str]:
    """Return (provider, model_name) from GUARDIAN_PROVIDER / available API keys.

    With no explicit GUARDIAN_PROVIDER, auto-select: opencode-go if its key is
    set, else mistral if its key is set, else gemini if its key is set, else an
    error.
    """
    model_override = _model_from_env(env, "GUARDIAN_MODEL")
    provider_name = env.get("GUARDIAN_PROVIDER", "").lower() or _autodetect_provider(env)

    builders = {
        "mistral": _build_mistral,
        "gemini": _build_gemini,
        "ollama": _build_ollama,
        "openrouter": _build_openrouter,
        "anthropic": _build_anthropic,
        "zai": _build_zai,
        "openai": _build_openai,
        # The issue's canonical selector is `opencode-go`, but the provider's
        # own `name` must stay `opencode` — the fingerprint derives its module
        # path from the name, and a hyphen would name `providers/opencode-go.py`
        # (#775). Both spellings therefore select it.
        "opencode-go": _build_opencode,
        "opencode": _build_opencode,
    }
    builder = builders.get(provider_name)
    if builder is None:
        _msg = (
            f"Unknown GUARDIAN_PROVIDER={provider_name!r}. "
            f"Use one of: {', '.join(sorted(builders))}."
        )
        raise RuntimeError(_msg)
    return builder(env, model_override)


def _autodetect_provider(env: Mapping[str, str]) -> str:
    """Pick a provider from available API keys when GUARDIAN_PROVIDER is unset."""
    if env.get("OPENCODE_API_KEY"):
        return "opencode-go"
    if env.get("MISTRAL_API_KEY"):
        return "mistral"
    if env.get("GEMINI_API_KEY"):
        return "gemini"
    _msg = "Set OPENCODE_API_KEY, MISTRAL_API_KEY or GEMINI_API_KEY to run Guardian."
    raise RuntimeError(_msg)


def _skeptic_ollama(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """A local ollama skeptic; the model must be named, there is no default."""
    model = model_override or _model_from_env(env, "GUARDIAN_MODEL")
    if not model:
        log.warning(
            "Skeptic disabled: set GUARDIAN_SKEPTIC_MODEL (or GUARDIAN_MODEL) "
            "for an ollama skeptic."
        )
        return None
    provider = OllamaProvider(
        model_name=model,
        host=_ollama_host(env),
        num_ctx=_ollama_num_ctx(env),
        temperature=temperature(env),
        penalties=_ollama_penalties(env),
        num_predict=_ollama_num_predict(env),
    )
    return provider, model


def _skeptic_openrouter(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """An OpenRouter skeptic; both the key and an explicit model are required."""
    key = env.get("OPENROUTER_API_KEY")
    if not key or not model_override:
        log.warning(
            "Skeptic disabled: an openrouter skeptic needs OPENROUTER_API_KEY and "
            "GUARDIAN_SKEPTIC_MODEL; there is no default model."
        )
        return None
    provider = OpenRouterProvider(
        api_key=key, model_name=model_override, temperature=temperature(env)
    )
    return provider, model_override


def _skeptic_mistral(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """A mistral skeptic, on the finder's temperature."""
    key = env.get("MISTRAL_API_KEY")
    if not key:
        log.warning("Skeptic disabled: MISTRAL_API_KEY not set.")
        return None
    model = model_override or DEFAULT_MISTRAL_MODEL
    # Same temperature as the finder: the run registers one sampling setting,
    # not one per pass.
    return MistralProvider(api_key=key, model_name=model, temperature=temperature(env)), model


def _skeptic_anthropic(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """An anthropic skeptic; a missing key disables it, a set temperature raises.

    The two are treated differently on purpose. A missing key is the ordinary
    "no skeptic configured" case every provider degrades on. A set temperature
    is a run registered with one setting for both passes — the Mistral finder
    runs of #342 used 0.7 — and a skeptic that dropped out over it would leave
    reviews that read as "the skeptic refuted nothing", the very result #246
    measures. That has to stop the run, not warn.
    """
    if not env.get("ANTHROPIC_API_KEY"):
        log.warning("Skeptic disabled: ANTHROPIC_API_KEY not set.")
        return None
    model = model_override or DEFAULT_ANTHROPIC_MODEL
    return _anthropic(env, model), model


def _skeptic_gemini(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """A gemini skeptic."""
    key = env.get("GEMINI_API_KEY")
    if not key:
        log.warning("Skeptic disabled: GEMINI_API_KEY not set.")
        return None
    model = model_override or DEFAULT_GEMINI_MODEL
    return GeminiProvider(api_key=key, model_name=model), model


def _skeptic_zai(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """A Z.ai skeptic; both the key and an explicit model are required."""
    key = env.get("ZAI_API_KEY")
    if not key or not model_override:
        log.warning(
            "Skeptic disabled: a zai skeptic needs ZAI_API_KEY and "
            "GUARDIAN_SKEPTIC_MODEL; there is no default model."
        )
        return None
    provider = ZAIProvider(
        api_key=key,
        model_name=model_override,
        base_url=_zai_base_url(env),
        temperature=temperature(env),
    )
    return provider, model_override


def _skeptic_openai(
    env: Mapping[str, str], model_override: str | None
) -> tuple[BaseProvider, str] | None:
    """A generic OpenAI-compatible skeptic; both the key and an explicit model are required."""
    key = env.get("OPENAI_API_KEY")
    if not key or not model_override:
        log.warning(
            "Skeptic disabled: an openai skeptic needs OPENAI_API_KEY and "
            "GUARDIAN_SKEPTIC_MODEL; there is no default model."
        )
        return None
    provider = OpenAIProvider(
        api_key=key,
        model_name=model_override,
        base_url=_openai_base_url(env),
        temperature=temperature(env),
    )
    return provider, model_override


#: One builder per skeptic provider. A table rather than a chain of `if name ==`
#: blocks: the chain reached cognitive complexity 18 against a limit of 15 when
#: openrouter joined it (SonarCloud on #412), and each arm's requirements — which
#: key, which default model, whether one exists at all — are per-provider facts
#: that belong beside that provider rather than interleaved with the others.
_SKEPTIC_BUILDERS: dict[
    str, Callable[[Mapping[str, str], str | None], tuple[BaseProvider, str] | None]
] = {
    "ollama": _skeptic_ollama,
    "openrouter": _skeptic_openrouter,
    "mistral": _skeptic_mistral,
    "gemini": _skeptic_gemini,
    "anthropic": _skeptic_anthropic,
    "zai": _skeptic_zai,
    "openai": _skeptic_openai,
}


def build_skeptic_provider(
    env: Mapping[str, str], *, primary: str
) -> tuple[BaseProvider, str] | None:
    """Return (skeptic_provider, model) or None for single-pass (spec §5.5).

    Default skeptic = the provider opposite to the primary; GUARDIAN_SKEPTIC
    overrides ('gemini'|'mistral'|'ollama'|'openrouter'|'anthropic'|'zai'|'openai'|'off');
    GUARDIAN_SKEPTIC_MODEL overrides the model, enabling
    same-provider/different-model pairs (incl. two distinct local Ollama models —
    a cross-model skeptic with no API cost). A missing API key / model degrades
    to None — a review never fails because of the skeptic.
    """
    choice = env.get("GUARDIAN_SKEPTIC", "").lower()
    if choice == "off":
        return None
    if choice and choice not in _SKEPTIC_BUILDERS:
        log.warning("Unknown GUARDIAN_SKEPTIC; skeptic disabled.", value=choice)
        return None
    name = choice or ("mistral" if primary == "gemini" else "gemini")
    return _SKEPTIC_BUILDERS[name](env, _model_from_env(env, "GUARDIAN_SKEPTIC_MODEL"))


def is_lgtm(result: ReviewResult) -> bool:
    """Whether a completed review may be counted as a clean LGTM (#786).

    A verifier that could not run, timed out, was cancelled or reported a
    failing command cannot make an empty finding list read back as clean.
    """
    return (
        not result.findings
        and not result.parse_failed
        and result.verifier_status in ("off", "ran_clean")
    )


def build_footer(
    *,
    model: str,
    usage: ProviderUsage,
    stats: dict[str, int],
    result: ReviewResult | None = None,
    effort: str | None = None,
) -> str:
    """Build the markdown footer with model, effort, usage, graph coverage and skeptic reach."""
    parts = [f"🤖 **{model}**"]
    if effort is not None:
        parts.append(f"effort {effort}")
    if usage.total_tokens > 0:
        parts.append(
            f"{usage.prompt_tokens:,} prompt + {usage.completion_tokens:,} completion"
            f" = **{usage.total_tokens:,} tokens**"
        )
    if stats.get("total", 0) > 0:
        pct = round(stats.get("with_graph", 0) / stats["total"] * 100)
        parts.append(f"graph {stats.get('with_graph', 0)}/{stats['total']} files ({pct}%)")
    if result is not None and result.skeptic_total:
        parts.append(f"skeptic {result.skeptic_judged}/{result.skeptic_total}")
    if result is not None and result.verifier_status != "off":
        parts.append(f"verifier {result.verifier_status}")
    return "\n\n---\n> " + " · ".join(parts)


async def run_guardian(
    *,
    provider: BaseProvider,
    model: str,
    collector: ContextCollector,
    pr: int | None,
    metrics_path: Path,
    skeptic: tuple[BaseProvider, str] | None = None,
    inline_repo: str | None = None,
    threshold: int = 0,
    record_finder: Path | None = None,
    review_fingerprint: str,
) -> tuple[str, bool]:
    """Run the review; try the inline path when configured.

    Returns (rendered report + footer, posted_inline). posted_inline=False
    covers both "not configured" and "API rejected" — the caller posts the
    big comment in either case (spec §6.5).

    ``review_fingerprint`` is opaque here — computed by the caller (never inside
    this module; see review_fingerprint.py's closure contract, #375) — and
    passed straight to ``record_review`` so a live review is attributable to a
    reviewer version, not just a commit. Keyword-required with no default (final
    review, #375): the forwarding line at the bottom of this function is easy to
    delete without breaking a single test, since every existing caller passed
    the value explicitly to `record_review`, not to this parameter — an omitted
    caller now fails mypy strict rather than silently shipping an
    unattributable live review. ``record_review`` itself keeps `str | None`,
    because it also reads old rows and must stay tolerant of rows that predate
    this field.

    ``record_finder`` writes the finder pass (findings + diff) to that path so
    the review can be re-scored offline against a benchmark entry (#279).
    """
    started = time.monotonic()
    routed = await run_review_routed(
        provider=provider,
        collector=collector,
        skeptic_provider=skeptic[0] if skeptic else None,
    )
    # monotonic, not time(): a wall-clock adjustment mid-review would otherwise
    # produce a negative or nonsense duration.
    duration_s = round(time.monotonic() - started, 2)
    result = routed.result
    if record_finder is not None:
        # Recorded AFTER the skeptic on purpose: load_finder_recording strips
        # verdicts on read, and refuted findings stay in result.findings — so a
        # replay still starts clean, with no second API call to pay for (#279).
        try:
            save_finder_recording(record_finder, result, collector.source.get_git_diff())
            log.info("Finder pass recorded.", path=str(record_finder))
        except OSError:
            # OSError only, and the narrowness is the point: an environment
            # failure (disk, permissions) must not cost a review that is already
            # done, but a bad --record-finder path raises ValueError from the
            # validator and MUST stay loud. Swallowing that would leave a
            # misconfigured pipeline silently producing no recordings — the very
            # failure this feature exists to prevent (#279).
            log.warning(
                "Finder recording failed; continuing without it.",
                path=str(record_finder),
                exc_info=True,
            )
    report = render_report(result, threshold)
    # Built BEFORE the inline attempt: a successful inline post skips the
    # fallback comment, so the footer must ride inside the review body too
    # (live finding on PR #157 — inline reviews arrived footerless).
    footer = build_footer(
        model=model,
        effort=provider.effort,
        usage=provider.cumulative_usage,
        stats=collector.graph_stats,
        result=result,
    )

    posted = False
    if inline_repo is not None and pr is not None:
        try:
            diff_text = collector.source.get_git_diff()
            content = diff_line_content(diff_text)
            await asyncio.to_thread(  # blocking HTTPS call — keep the loop responsive
                post_inline_review,
                repo=inline_repo,
                pr=pr,
                result=result,
                diff_index={path: set(lines) for path, lines in content.items()},
                skeptic_model=skeptic[1] if skeptic else None,
                footer=footer,
                diff_content=content,
                threshold=threshold,
            )
            posted = True
        except Exception:
            log.warning("Inline review failed; falling back to comment.", exc_info=True)

    record_review(
        model=model,
        effort=provider.effort,
        pr=pr,
        prompt_tokens=provider.cumulative_usage.prompt_tokens,
        completion_tokens=provider.cumulative_usage.completion_tokens,
        findings_total=len(result.findings),
        # lgtm counts pre-skeptic findings on purpose: all-refuted is "finder
        # flagged something, skeptic killed it" — not a clean LGTM. A verifier
        # that did not run clean cannot make the review look clean either.
        lgtm=is_lgtm(result),
        status=ReviewStatus(
            parse_failed=result.parse_failed,
            verifier_status=result.verifier_status,
        ),
        skeptic=SkepticRecord(
            model=skeptic[1] if skeptic else None,
            status=result.skeptic_status,
            judged=result.skeptic_judged,
            total=result.skeptic_total,
            impact_threshold=threshold,
        ),
        chunk_count=routed.chunk_count,
        duration_s=duration_s,
        review_fingerprint=review_fingerprint,
        metrics_path=metrics_path,
    )
    return report + footer, posted
