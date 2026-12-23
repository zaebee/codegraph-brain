"""Tests for the guardian script runner (provider selection + orchestration)."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from guardian_stubs import FINDING_JSON, StubProvider
from pydantic import BaseModel

from cgis.guardian import runner
from cgis.guardian.collector import ContextCollector
from cgis.guardian.findings import ReviewResult
from cgis.guardian.providers.base import BaseProvider, ProviderUsage
from cgis.guardian.providers.mistral import MistralProvider
from cgis.guardian.providers.ollama import OllamaProvider
from cgis.guardian.providers.openai import DEFAULT_OPENAI_BASE_URL, OpenAIProvider
from cgis.guardian.providers.opencode import DEFAULT_OPENCODE_MODEL, OpenCodeProvider
from cgis.guardian.providers.zai import DEFAULT_ZAI_BASE_URL, ZAIProvider
from cgis.guardian.recording import load_finder_recording
from cgis.guardian.runner import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_MISTRAL_MODEL,
    build_footer,
    build_provider,
    build_skeptic_provider,
    impact_threshold,
    is_lgtm,
    run_guardian,
)

_VALID_JSON = '{"findings": [], "summary": "all good"}'

_FP = "test-fp-0000"  # a stand-in review_fingerprint; run_guardian requires one (#375)


class _FakeProvider(BaseProvider):
    """Returns canned structured JSON."""

    name: ClassVar[str] = "gemini"

    def __init__(self, response: str = _VALID_JSON, effort: str | None = None) -> None:
        """Store the canned response and optional effort."""
        super().__init__()
        self._response = response
        self._effort = effort

    @property
    def effort(self) -> str | None:
        """The effort this stand-in reports, as a real provider would."""
        return self._effort

    async def generate_content(
        self,
        system_prompt: str,  # noqa: ARG002
        user_prompt: str,  # noqa: ARG002
    ) -> str:
        """Return the canned response."""
        return self._response

    async def generate_structured(
        self,
        system_prompt: str,  # noqa: ARG002
        user_prompt: str,  # noqa: ARG002
        schema: type[BaseModel],  # noqa: ARG002
    ) -> str:
        """Return the canned response."""
        return self._response


def test_build_provider_requires_a_key() -> None:
    """No API keys in env → RuntimeError with guidance."""
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        build_provider({})


def test_build_provider_prefers_explicit_provider() -> None:
    """GUARDIAN_PROVIDER=mistral wins even when both keys are present."""
    _provider, model = build_provider(
        {"GUARDIAN_PROVIDER": "mistral", "MISTRAL_API_KEY": "k", "GEMINI_API_KEY": "g"}
    )
    assert model == "mistral-medium-latest"


def test_build_provider_model_override() -> None:
    """GUARDIAN_MODEL overrides the per-provider default."""
    _, model = build_provider({"GEMINI_API_KEY": "g", "GUARDIAN_MODEL": "gemini-x"})
    assert model == "gemini-x"


def test_build_provider_explicit_gemini_requires_its_key() -> None:
    """GUARDIAN_PROVIDER=gemini with only a mistral key is an explicit error."""
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY must be set"):
        build_provider({"GUARDIAN_PROVIDER": "gemini", "MISTRAL_API_KEY": "k"})


def test_build_provider_rejects_unknown_provider() -> None:
    """A typo in GUARDIAN_PROVIDER fails loudly, not with the generic key error."""
    with pytest.raises(RuntimeError, match="Unknown GUARDIAN_PROVIDER"):
        build_provider({"GUARDIAN_PROVIDER": "cohere", "GEMINI_API_KEY": "g"})


def test_build_provider_explicit_gemini_with_key() -> None:
    """GUARDIAN_PROVIDER=gemini selects gemini even when both keys are present."""
    _, model = build_provider(
        {"GUARDIAN_PROVIDER": "gemini", "GEMINI_API_KEY": "g", "MISTRAL_API_KEY": "k"}
    )
    assert model == "gemini-2.5-flash"


def test_build_footer_includes_model_and_tokens() -> None:
    """Footer lists model, token counts, and graph coverage."""
    footer = build_footer(
        model="m1",
        usage=ProviderUsage(prompt_tokens=10, completion_tokens=2),
        stats={"total": 4, "with_graph": 2},
    )
    assert "m1" in footer
    assert "12" in footer
    assert "2/4" in footer


def test_build_footer_shows_effort_when_the_provider_has_one() -> None:
    """A provider's effort is part of which reviewer ran (#728)."""
    footer = build_footer(
        model="claude-haiku-5-5",
        effort="medium",
        usage=ProviderUsage(prompt_tokens=10, completion_tokens=2),
        stats={},
    )
    assert "effort medium" in footer


def test_build_footer_omits_effort_when_the_provider_has_none() -> None:
    """Providers without an effort knob keep the previous footer."""
    footer = build_footer(
        model="gemini-2.5-flash",
        usage=ProviderUsage(prompt_tokens=10, completion_tokens=2),
        stats={},
    )
    assert "effort" not in footer


def test_build_skeptic_provider_default_is_other_provider() -> None:
    """Primary gemini -> skeptic mistral by default (spec §5.5), when its key exists."""
    env = {"GEMINI_API_KEY": "g", "MISTRAL_API_KEY": "m"}
    built = build_skeptic_provider(env, primary="gemini")
    assert built is not None
    _provider, model = built
    assert model == DEFAULT_MISTRAL_MODEL


def test_build_skeptic_provider_off() -> None:
    """GUARDIAN_SKEPTIC=off disables the pass."""
    env = {"GUARDIAN_SKEPTIC": "off", "GEMINI_API_KEY": "g", "MISTRAL_API_KEY": "m"}
    assert build_skeptic_provider(env, primary="gemini") is None


def test_build_skeptic_provider_same_provider_model_override() -> None:
    """GUARDIAN_SKEPTIC=gemini + GUARDIAN_SKEPTIC_MODEL allows a gemini+gemini pair."""
    env = {
        "GUARDIAN_SKEPTIC": "gemini",
        "GUARDIAN_SKEPTIC_MODEL": "gemini-2.5-flash",
        "GEMINI_API_KEY": "g",
    }
    built = build_skeptic_provider(env, primary="gemini")
    assert built is not None
    _, model = built
    assert model == "gemini-2.5-flash"


def test_build_skeptic_provider_mistral_primary_defaults_to_gemini() -> None:
    """Primary mistral -> skeptic gemini by default (spec §5.5), when its key exists."""
    env = {"GEMINI_API_KEY": "g", "MISTRAL_API_KEY": "m"}
    built = build_skeptic_provider(env, primary="mistral")
    assert built is not None
    _provider, model = built
    assert model == DEFAULT_GEMINI_MODEL


def test_build_skeptic_provider_unknown_value_disabled() -> None:
    """GUARDIAN_SKEPTIC=<unknown> returns None (graceful single-pass), not an error."""
    env = {"GUARDIAN_SKEPTIC": "claude", "GEMINI_API_KEY": "g", "MISTRAL_API_KEY": "m"}
    assert build_skeptic_provider(env, primary="gemini") is None


def test_build_skeptic_provider_missing_key_degrades_to_none() -> None:
    """No API key for the chosen skeptic → None (graceful single-pass), not an error."""
    env = {"GEMINI_API_KEY": "g"}  # default skeptic for gemini primary is mistral — no key
    assert build_skeptic_provider(env, primary="gemini") is None


# ---------------------------------------------------------------------------
# Ollama provider (local/colab inference, no API key) — issue #255
# ---------------------------------------------------------------------------


def test_build_provider_ollama_requires_a_model() -> None:
    """GUARDIAN_PROVIDER=ollama without GUARDIAN_MODEL is an explicit error."""
    with pytest.raises(RuntimeError, match="GUARDIAN_MODEL must name an Ollama model"):
        build_provider({"GUARDIAN_PROVIDER": "ollama"})


def test_build_provider_ollama_selects_model_and_host() -> None:
    """ollama needs no API key; model + host come from env (no key required)."""
    provider, model = build_provider(
        {
            "GUARDIAN_PROVIDER": "ollama",
            "GUARDIAN_MODEL": "qwen2.5-coder:14b",
            "GUARDIAN_OLLAMA_HOST": "http://localhost:11435",
        }
    )
    assert model == "qwen2.5-coder:14b"
    assert isinstance(provider, OllamaProvider)
    assert provider._host == "http://localhost:11435"  # noqa: SLF001  # white-box: host wiring


def test_build_provider_ollama_num_ctx_from_env() -> None:
    """GUARDIAN_OLLAMA_NUM_CTX overrides the default context window (VRAM/length tuning)."""
    provider, _ = build_provider(
        {"GUARDIAN_PROVIDER": "ollama", "GUARDIAN_MODEL": "m", "GUARDIAN_OLLAMA_NUM_CTX": "8192"}
    )
    assert isinstance(provider, OllamaProvider)
    assert provider._num_ctx == 8192  # noqa: SLF001  # white-box: ctx wiring


def test_build_provider_opencode_go_needs_only_its_own_key() -> None:
    """`opencode-go` must not require ANTHROPIC_API_KEY — that is the point of #775."""
    provider, model = build_provider({"GUARDIAN_PROVIDER": "opencode-go", "OPENCODE_API_KEY": "k"})
    assert isinstance(provider, OpenCodeProvider)
    assert model == DEFAULT_OPENCODE_MODEL
    assert provider.effort == "low"


def test_build_provider_opencode_go_requires_its_key() -> None:
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        build_provider({"GUARDIAN_PROVIDER": "opencode-go"})


def test_build_provider_accepts_the_bare_opencode_alias() -> None:
    """The provider's own `name` is `opencode`; selecting by it must work too (#775)."""
    provider, _ = build_provider({"GUARDIAN_PROVIDER": "opencode", "OPENCODE_API_KEY": "k"})
    assert isinstance(provider, OpenCodeProvider)


def test_build_provider_opencode_reads_the_run_settings() -> None:
    """Model, effort, endpoint and temperature all come from the environment."""
    provider, model = build_provider(
        {
            "GUARDIAN_PROVIDER": "opencode-go",
            "OPENCODE_API_KEY": "k",
            "GUARDIAN_MODEL": "deepseek-v4-pro",
            "GUARDIAN_OPENCODE_EFFORT": "high",
            "GUARDIAN_OPENCODE_BASE_URL": "https://gateway.example/v1/",
            "GUARDIAN_TEMPERATURE": "0.2",
        }
    )
    assert isinstance(provider, OpenCodeProvider)
    assert model == "deepseek-v4-pro"
    assert provider.effort == "high"
    assert provider._effort == "high"  # noqa: SLF001  # white-box: env wiring
    assert provider._base_url == "https://gateway.example/v1"  # noqa: SLF001
    assert provider._temperature == 0.2  # noqa: SLF001  # white-box: temperature wiring


def test_build_provider_autodetects_opencode_go_before_the_other_keys() -> None:
    """With no GUARDIAN_PROVIDER, the new provider is preferred when its key is present."""
    provider, model = build_provider({"OPENCODE_API_KEY": "k", "MISTRAL_API_KEY": "m"})
    assert isinstance(provider, OpenCodeProvider)
    assert model == DEFAULT_OPENCODE_MODEL


def test_build_provider_unknown_lists_every_provider_there_is() -> None:
    """A typo in GUARDIAN_PROVIDER names the valid ones — all of them.

    The message is built from the builder table rather than written out, so it
    cannot list three providers while four exist. This test used to assert the
    literal `'mistral', 'gemini', or 'ollama'` and went stale the moment
    openrouter arrived (#246), which is the failure mode the derivation closes.
    """
    with pytest.raises(RuntimeError) as raised:
        build_provider({"GUARDIAN_PROVIDER": "cohere", "GEMINI_API_KEY": "g"})
    message = str(raised.value)
    for name in (
        "mistral",
        "gemini",
        "ollama",
        "openrouter",
        "anthropic",
        "opencode-go",
        "opencode",
        "zai",
        "openai",
    ):
        assert name in message


def test_build_provider_zai_requires_key_and_explicit_model() -> None:
    """Z.ai has no default model and is never auto-selected by a stray key."""
    with pytest.raises(RuntimeError, match="ZAI_API_KEY"):
        build_provider({"GUARDIAN_PROVIDER": "zai", "GUARDIAN_MODEL": "glm-5.3-flash"})
    with pytest.raises(RuntimeError, match=r"GUARDIAN_MODEL must name a Z.ai model"):
        build_provider({"GUARDIAN_PROVIDER": "zai", "ZAI_API_KEY": "k"})
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        build_provider({"ZAI_API_KEY": "k", "GUARDIAN_MODEL": "glm-5.3-flash"})


def test_build_provider_zai_reads_endpoint_model_and_temperature() -> None:
    """Coding Plan is the default endpoint; GUARDIAN_ZAI_BASE_URL overrides it."""
    provider, model = build_provider(
        {
            "GUARDIAN_PROVIDER": "zai",
            "ZAI_API_KEY": "k",
            "GUARDIAN_MODEL": "glm-5.4",
            "GUARDIAN_ZAI_BASE_URL": "https://api.z.ai/api/paas/v4/",
            "GUARDIAN_TEMPERATURE": "0.2",
        }
    )
    assert isinstance(provider, ZAIProvider)
    assert model == "glm-5.4"
    assert provider._base_url == "https://api.z.ai/api/paas/v4"  # noqa: SLF001
    assert provider._temperature == 0.2  # noqa: SLF001

    default_provider, _ = build_provider(
        {"GUARDIAN_PROVIDER": "zai", "ZAI_API_KEY": "k", "GUARDIAN_MODEL": "glm-5.3-flash"}
    )
    assert isinstance(default_provider, ZAIProvider)
    assert default_provider._base_url == DEFAULT_ZAI_BASE_URL  # noqa: SLF001


def test_build_skeptic_provider_zai() -> None:
    """A Z.ai skeptic needs both its key and GUARDIAN_SKEPTIC_MODEL."""
    env = {
        "GUARDIAN_SKEPTIC": "zai",
        "GUARDIAN_SKEPTIC_MODEL": "glm-5.3-flash",
        "ZAI_API_KEY": "k",
    }
    built = build_skeptic_provider(env, primary="gemini")
    assert built is not None
    provider, model = built
    assert isinstance(provider, ZAIProvider)
    assert model == "glm-5.3-flash"
    assert provider._base_url == DEFAULT_ZAI_BASE_URL  # noqa: SLF001
    assert build_skeptic_provider({"GUARDIAN_SKEPTIC": "zai"}, primary="gemini") is None
    assert (
        build_skeptic_provider({"GUARDIAN_SKEPTIC": "zai", "ZAI_API_KEY": "k"}, primary="gemini")
        is None
    )


def test_build_provider_openai_reads_endpoint_and_model() -> None:
    """The generic OpenAI-compatible provider requires a key, model and optional base URL."""
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        build_provider({"GUARDIAN_PROVIDER": "openai", "GUARDIAN_MODEL": "m"})
    with pytest.raises(RuntimeError, match="GUARDIAN_MODEL must name a model"):
        build_provider({"GUARDIAN_PROVIDER": "openai", "OPENAI_API_KEY": "k"})
    provider, model = build_provider(
        {
            "GUARDIAN_PROVIDER": "openai",
            "OPENAI_API_KEY": "k",
            "GUARDIAN_MODEL": "qwen3.8-max",
            "OPENAI_BASE_URL": "https://dashscope.example/compatible-mode/v1/",
            "GUARDIAN_TEMPERATURE": "0.2",
        }
    )
    assert isinstance(provider, OpenAIProvider)
    assert model == "qwen3.8-max"
    assert provider._base_url == "https://dashscope.example/compatible-mode/v1"  # noqa: SLF001
    assert provider._temperature == 0.2  # noqa: SLF001
    default_provider, _ = build_provider(
        {"GUARDIAN_PROVIDER": "openai", "OPENAI_API_KEY": "k", "GUARDIAN_MODEL": "m"}
    )
    assert isinstance(default_provider, OpenAIProvider)
    assert default_provider._base_url == DEFAULT_OPENAI_BASE_URL  # noqa: SLF001


def test_build_skeptic_provider_openai() -> None:
    """A generic OpenAI-compatible skeptic needs its key and an explicit model."""
    built = build_skeptic_provider(
        {
            "GUARDIAN_SKEPTIC": "openai",
            "GUARDIAN_SKEPTIC_MODEL": "qwen3.8-max",
            "OPENAI_API_KEY": "k",
        },
        primary="gemini",
    )
    assert built is not None
    provider, model = built
    assert isinstance(provider, OpenAIProvider)
    assert model == "qwen3.8-max"
    assert build_skeptic_provider({"GUARDIAN_SKEPTIC": "openai"}, primary="gemini") is None


def test_build_skeptic_provider_ollama_cross_model() -> None:
    """A distinct ollama skeptic model = free cross-model skeptic (#246)."""
    env = {
        "GUARDIAN_SKEPTIC": "ollama",
        "GUARDIAN_SKEPTIC_MODEL": "llama3.1:8b",
        "GUARDIAN_MODEL": "qwen2.5-coder:14b",
    }
    built = build_skeptic_provider(env, primary="ollama")
    assert built is not None
    provider, model = built
    assert isinstance(provider, OllamaProvider)
    assert model == "llama3.1:8b"  # skeptic model override wins over GUARDIAN_MODEL


def test_build_skeptic_provider_ollama_falls_back_to_finder_model() -> None:
    """Without GUARDIAN_SKEPTIC_MODEL the skeptic reuses GUARDIAN_MODEL."""
    env = {"GUARDIAN_SKEPTIC": "ollama", "GUARDIAN_MODEL": "qwen2.5-coder:14b"}
    built = build_skeptic_provider(env, primary="ollama")
    assert built is not None
    _provider, model = built
    assert model == "qwen2.5-coder:14b"


def test_build_skeptic_provider_ollama_needs_a_model() -> None:
    """No model for an ollama skeptic → None (graceful single-pass), not an error."""
    assert build_skeptic_provider({"GUARDIAN_SKEPTIC": "ollama"}, primary="ollama") is None


def _fake_ollama_client(resp: object) -> AsyncMock:
    """An AsyncMock usable as `async with AsyncClient(...) as client` whose chat returns resp."""
    client = AsyncMock()
    client.chat = AsyncMock(return_value=resp)
    client.__aenter__.return_value = client  # `async with` yields the client itself
    client.__aexit__.return_value = False
    return client


@pytest.mark.asyncio
async def test_ollama_provider_structured_uses_json_format_and_records_usage() -> None:
    """generate_structured sends format='json' and maps eval counts to usage."""
    pytest.importorskip("ollama")  # optional guardian-group dep

    class _Schema(BaseModel):
        x: int

    resp = SimpleNamespace(
        message=SimpleNamespace(content='{"x": 1}'),
        prompt_eval_count=11,
        eval_count=4,
    )
    fake_client = _fake_ollama_client(resp)
    provider = OllamaProvider(model_name="m", host="http://localhost:11435")
    with patch("ollama.AsyncClient", return_value=fake_client):
        out = await provider.generate_structured("sys", "usr", schema=_Schema)
    assert out == '{"x": 1}'
    kwargs = fake_client.chat.call_args.kwargs
    # schema-constrained decoding (not plain "json") → conformant object from small models
    assert kwargs["format"]["title"] == "_Schema"  # schema dict, not the literal "json"
    assert kwargs["options"]["num_ctx"] == 32768  # explicit window → no silent truncation
    assert provider.cumulative_usage.prompt_tokens == 11
    assert provider.cumulative_usage.completion_tokens == 4


@pytest.mark.asyncio
async def test_ollama_provider_content_uses_no_json_format() -> None:
    """generate_content sends an empty format (free text), not JSON mode."""
    pytest.importorskip("ollama")  # optional guardian-group dep
    resp = SimpleNamespace(
        message=SimpleNamespace(content="plain text"),
        prompt_eval_count=None,  # some responses omit counts → default to 0
        eval_count=None,
    )
    fake_client = _fake_ollama_client(resp)
    provider = OllamaProvider(model_name="m")
    with patch("ollama.AsyncClient", return_value=fake_client):
        out = await provider.generate_content("sys", "usr")
    assert out == "plain text"
    assert fake_client.chat.call_args.kwargs["format"] == ""
    assert provider.cumulative_usage.total_tokens == 0


async def test_run_guardian_smoke(tmp_path: Path) -> None:
    """End-to-end with a fake provider: review → render → metrics line.

    ContextCollector.collect_all() gracefully handles a non-git tmp_path:
    get_git_diff() returns an error string (no exception), and read_file()
    returns "" for missing CONTRIBUTING.md / ontology.yaml (so those prompt
    sections are simply omitted).  The FakeProvider ignores the prompt content
    and always returns valid JSON, so no mock of collect_all() is needed.
    """
    metrics = tmp_path / "m.jsonl"
    collector = ContextCollector(project_root=tmp_path)
    report, posted_inline = await run_guardian(
        provider=_FakeProvider(),
        model="fake-model",
        collector=collector,
        pr=152,
        metrics_path=metrics,
        review_fingerprint=_FP,
    )
    assert report.startswith("LGTM — no defects found in this diff.")
    assert metrics.exists()
    assert posted_inline is False


async def test_run_guardian_forwards_the_fingerprint_to_the_metrics_row(tmp_path: Path) -> None:
    """A live review is attributable to a reviewer version, not just a commit (#375).

    `review_fingerprint` is keyword-required precisely so this forwarding
    cannot be silently deleted from `run_guardian` without every caller (and
    mypy strict) noticing. This test guards the other half: that the value
    which does arrive actually reaches the metrics row `record_review` writes,
    rather than merely being accepted and dropped.
    """
    metrics = tmp_path / "m.jsonl"
    collector = ContextCollector(project_root=tmp_path)
    await run_guardian(
        provider=_FakeProvider(),
        model="fake-model",
        collector=collector,
        pr=152,
        metrics_path=metrics,
        review_fingerprint=_FP,
    )
    entry = json.loads(metrics.read_text().splitlines()[0])
    assert entry["review_fingerprint"] == _FP


async def test_run_guardian_records_the_provider_effort_in_the_metrics_and_footer(
    tmp_path: Path,
) -> None:
    """Two runs of the same model at different efforts must not look identical (#728)."""
    metrics = tmp_path / "m.jsonl"
    collector = ContextCollector(project_root=tmp_path)
    report, _posted = await run_guardian(
        provider=_FakeProvider(effort="medium"),
        model="claude-haiku-5-5",
        collector=collector,
        pr=152,
        metrics_path=metrics,
        review_fingerprint=_FP,
    )
    entry = json.loads(metrics.read_text().splitlines()[0])
    assert entry["effort"] == "medium"
    assert "effort medium" in report


# ---------------------------------------------------------------------------
# Inline review path tests (spec §6.5, §8)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_guardian_posts_inline_and_reports_success(tmp_path: Path) -> None:
    """Smoke test (spec §8): canned JSON → ReviewResult → inline post; posted=True."""
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(
            collector.source,
            "get_git_diff",
            return_value="diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1,1 @@\n+x = 1\n",
        ),
        patch("cgis.guardian.runner.post_inline_review") as mock_post,
    ):
        report, posted = await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=153,
            metrics_path=tmp_path / "m.jsonl",
            inline_repo="zaebee/codegraph-brain",
            review_fingerprint=_FP,
        )
    assert posted is True
    mock_post.assert_called_once()
    assert "**[Logic Bug]" in report  # report still rendered for the artifact


@pytest.mark.asyncio
async def test_run_guardian_inline_failure_falls_back(tmp_path: Path) -> None:
    """API rejection → posted=False, report intact (peter-evans fallback, spec §6.5)."""
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(collector.source, "get_git_diff", return_value=""),
        patch(
            "cgis.guardian.runner.post_inline_review",
            side_effect=subprocess.CalledProcessError(1, "gh"),
        ),
    ):
        report, posted = await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=153,
            metrics_path=tmp_path / "m.jsonl",
            inline_repo="zaebee/codegraph-brain",
            review_fingerprint=_FP,
        )
    assert posted is False
    assert "**[Logic Bug]" in report


@pytest.mark.asyncio
async def test_run_guardian_no_inline_repo_skips_posting(tmp_path: Path) -> None:
    """inline_repo=None (local runs, bench) → no posting attempted, posted=False."""
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch("cgis.guardian.runner.post_inline_review") as mock_post,
    ):
        _, posted = await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=None,
            metrics_path=tmp_path / "m.jsonl",
            review_fingerprint=_FP,
        )
    assert posted is False
    mock_post.assert_not_called()


def test_impact_threshold_defaults_to_zero_and_reads_env() -> None:
    """Ships inert: the knob only moves once the benchmark shows the distribution."""
    assert impact_threshold({}) == 0
    assert impact_threshold({"GUARDIAN_IMPACT_THRESHOLD": "4"}) == 4
    assert impact_threshold({"GUARDIAN_IMPACT_THRESHOLD": "nonsense"}) == 0
    assert impact_threshold({"GUARDIAN_IMPACT_THRESHOLD": "-3"}) == 0
    assert impact_threshold({"GUARDIAN_IMPACT_THRESHOLD": "99"}) == 10


async def test_run_guardian_records_the_finder_pass(tmp_path: Path) -> None:
    """The artifact that makes a review re-scorable offline (#279)."""
    recording_path = tmp_path / "finder.json"
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(collector.source, "get_git_diff", return_value="the-diff"),
    ):
        await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=1,
            metrics_path=tmp_path / "m.jsonl",
            record_finder=recording_path,
            review_fingerprint=_FP,
        )

    loaded = load_finder_recording(recording_path)
    assert loaded.diff == "the-diff"
    assert [f.file for f in loaded.result.findings] == ["a.py"]


async def test_run_guardian_records_nothing_without_the_flag(tmp_path: Path) -> None:
    recording_path = tmp_path / "finder.json"
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(collector.source, "get_git_diff", return_value="the-diff"),
    ):
        await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=1,
            metrics_path=tmp_path / "m.jsonl",
            review_fingerprint=_FP,
        )

    assert not recording_path.exists()


async def test_refuted_findings_survive_into_the_recording(tmp_path: Path) -> None:
    """The regression test for the whole 'post-skeptic recording is safe' argument.

    apply_judgements annotates rather than drops (tests/unit/test_guardian_skeptic.py
    guards that directly); this asserts the end-to-end consequence — a refuted
    finding still reaches the file, and loads back unjudged.
    """
    recording_path = tmp_path / "finder.json"
    provider = StubProvider([FINDING_JSON])
    skeptic = StubProvider(['{"verdict": "refuted", "impact_score": 0, "rationale": "b"}'])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(collector.source, "get_git_diff", return_value="the-diff"),
    ):
        await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=1,
            metrics_path=tmp_path / "m.jsonl",
            skeptic=(skeptic, "stub-skeptic"),
            record_finder=recording_path,
            review_fingerprint=_FP,
        )

    loaded = load_finder_recording(recording_path)
    assert len(loaded.result.findings) == 1
    assert loaded.result.findings[0].verdict is None


async def test_a_failed_recording_does_not_lose_the_review(tmp_path: Path) -> None:
    """The recording is diagnostic; a failed write must not cost the report (#279).

    Found by review: the sibling post_inline_review call is guarded for the same
    reason, and an unguarded write here would drop report, comment and metrics
    for a review that had already completed.
    """
    metrics = tmp_path / "m.jsonl"
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(collector.source, "get_git_diff", return_value="the-diff"),
        patch(
            "cgis.guardian.runner.save_finder_recording",
            side_effect=OSError("disk full"),
        ),
    ):
        report, _posted = await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=1,
            metrics_path=metrics,
            record_finder=tmp_path / "finder.json",
            review_fingerprint=_FP,
        )

    assert "**[Logic Bug]" in report
    assert metrics.exists()


async def test_a_bad_recording_path_fails_loudly(tmp_path: Path) -> None:
    """A config error must not be swallowed like an environment failure (#279).

    The write is guarded against OSError so a full disk cannot cost a completed
    review — but a mistyped --record-finder suffix raises ValueError from the
    validator, and silently warning about that every run would leave a pipeline
    producing no recordings at all.
    """
    provider = StubProvider([FINDING_JSON])
    collector = ContextCollector(project_root=tmp_path)
    with (
        patch.object(collector, "collect_all", return_value={"diff": "d"}),
        patch.object(collector.source, "get_git_diff", return_value="the-diff"),
        pytest.raises(ValueError, match=r"must be a \.json file"),
    ):
        await run_guardian(
            provider=provider,
            model="m",
            collector=collector,
            pr=1,
            metrics_path=tmp_path / "m.jsonl",
            record_finder=tmp_path / "finder.txt",
            review_fingerprint=_FP,
        )


class TestTemperatureFromEnv:
    """GUARDIAN_TEMPERATURE, so a registered sampling value is a run-time input.

    Phase 3 (#342) registers a temperature before spending. It has to arrive
    from configuration rather than a literal, or the spec and the run drift
    apart with nothing to notice.
    """

    def test_the_value_reaches_the_provider(self) -> None:
        env = {"MISTRAL_API_KEY": "k", "GUARDIAN_TEMPERATURE": "0.7"}

        provider, _ = build_provider(env)

        assert isinstance(provider, MistralProvider)
        assert provider._temperature == 0.7  # noqa: SLF001  # white-box: sampling wiring

    def test_absent_means_the_api_default_rather_than_an_invented_one(self) -> None:
        """Phases 1 and 2 ran on provider defaults, and that is left untouched."""
        provider, _ = build_provider({"MISTRAL_API_KEY": "k"})

        assert isinstance(provider, MistralProvider)
        assert provider._temperature is None  # noqa: SLF001  # white-box: sampling wiring

    def test_zero_survives_the_parse(self) -> None:
        """0.0 is falsy and would be lost by a truthiness check on the raw string."""
        provider, _ = build_provider({"MISTRAL_API_KEY": "k", "GUARDIAN_TEMPERATURE": "0"})

        assert isinstance(provider, MistralProvider)
        assert provider._temperature == 0.0  # noqa: SLF001  # white-box: sampling wiring

    def test_an_unparseable_value_warns_and_falls_back(self) -> None:
        """Mirrors GUARDIAN_OLLAMA_NUM_CTX: a typo must not abort a paid run."""
        provider, _ = build_provider({"MISTRAL_API_KEY": "k", "GUARDIAN_TEMPERATURE": "warm"})

        assert isinstance(provider, MistralProvider)
        assert provider._temperature is None  # noqa: SLF001  # white-box: sampling wiring

    def test_the_skeptic_gets_the_same_temperature(self) -> None:
        """One registered sampling setting, not one per pass."""
        env = {
            "MISTRAL_API_KEY": "k",
            "GUARDIAN_SKEPTIC": "mistral",
            "GUARDIAN_TEMPERATURE": "0.7",
        }

        built = build_skeptic_provider(env, primary="mistral")

        assert built is not None
        provider, _ = built
        assert isinstance(provider, MistralProvider)
        assert provider._temperature == 0.7  # noqa: SLF001  # white-box: sampling wiring


@pytest.mark.parametrize("raw", ["gemini-2.5-flash ", " gemini-2.5-flash", "\tgemini-2.5-flash"])
def test_build_provider_refuses_an_unstripped_model(raw: str) -> None:
    """A padded model name is a different reviewer, and an invisible one.

    `"gemini-2.5-flash "` renders identically to the correct value in every log,
    diff and terminal, and is recorded verbatim into the field a downstream
    consumer hashes into a permanent identity. Refused rather than trimmed:
    silently repairing it lets the bad variable survive to do something else
    later (#382).
    """
    with pytest.raises(RuntimeError, match="whitespace"):
        build_provider(
            {"GUARDIAN_PROVIDER": "gemini", "GEMINI_API_KEY": "g", "GUARDIAN_MODEL": raw}
        )


def test_build_skeptic_provider_refuses_an_unstripped_model() -> None:
    """The skeptic degrades on a *missing* model; a malformed one is different.

    `build_skeptic_provider` returns None when a key or model is absent, so a
    review never fails for want of a skeptic. Absence is a legitimate
    configuration; surrounding whitespace is a typo that would mint a duplicate
    identity, so it refuses instead of degrading (#382, deliberate narrowing).
    """
    env = {
        "GUARDIAN_SKEPTIC": "mistral",
        "MISTRAL_API_KEY": "m",
        "GUARDIAN_SKEPTIC_MODEL": "mistral-medium-latest ",
    }
    with pytest.raises(RuntimeError, match="whitespace"):
        build_skeptic_provider(env, primary="gemini")


def test_build_skeptic_provider_refuses_an_unstripped_fallback_model() -> None:
    """An ollama skeptic falls back to GUARDIAN_MODEL — the same string, same rule."""
    env = {"GUARDIAN_SKEPTIC": "ollama", "GUARDIAN_MODEL": "codellama:13b "}
    with pytest.raises(RuntimeError, match="whitespace"):
        build_skeptic_provider(env, primary="gemini")


def test_build_provider_accepts_a_mixed_case_model() -> None:
    """Casing is deliberately NOT normalised, and this pins that.

    A model name is an identifier, not a label: Ollama tags are case-sensitive
    in principle, so lowercasing for storage is lossy and refusing mixed case
    would break a legitimate name. Whitespace is different in kind — never part
    of an identifier — which is why one is refused and the other left alone
    (#382). Without this test a future tidy-up adds `.lower()` in good faith and
    re-mints every downstream identity.
    """
    _provider, model = build_provider(
        {"GUARDIAN_PROVIDER": "gemini", "GEMINI_API_KEY": "g", "GUARDIAN_MODEL": "Gemini-2.5-Flash"}
    )
    assert model == "Gemini-2.5-Flash"


class TestTemperatureSetting:
    """The value and its provenance, from one read of the environment (#393)."""

    def test_an_explicit_value_is_labelled_explicit(self) -> None:
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "0.7"}) == (0.7, "explicit")

    def test_zero_is_explicit_not_absent(self) -> None:
        """0.0 is the one temperature that is falsy and real.

        A truthiness test here would label a deliberately registered
        `temperature = 0` run as running on the provider's default — which is
        the precise claim the run was configured to refute.
        """
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "0"}) == (0.0, "explicit")

    def test_an_unset_variable_is_provider_default(self) -> None:
        assert runner.temperature_setting({}) == (None, "provider_default")

    def test_whitespace_is_not_a_setting(self) -> None:
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "   "}) == (
            None,
            "provider_default",
        )

    def test_an_unparseable_value_is_provider_default_because_that_is_what_ran(self) -> None:
        """A typo warns and falls back, so the provider really did choose.

        Labelling it `explicit` would record a temperature nobody supplied; the
        label has to describe what happened, not what was intended.
        """
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "warm"}) == (
            None,
            "provider_default",
        )

    def test_temperature_delegates_so_the_two_cannot_disagree(self) -> None:
        """`temperature` is the first half of `temperature_setting`, not a second read.

        Two functions parsing the same variable is how a record ends up claiming
        a source that contradicts its value. Asserted across every shape rather
        than one, since the failure would be per-branch.
        """
        for raw in ("0.7", "0", "", "   ", "warm"):
            env = {"GUARDIAN_TEMPERATURE": raw}
            assert runner.temperature(env) == runner.temperature_setting(env)[0]


class TestTemperatureRejectsWhatIsNotATemperature:
    """`float()` accepts more than a sampling temperature can be (#395 review)."""

    def test_a_negative_value_falls_back(self) -> None:
        """Invalid sampling everywhere; it would fail at the API and lose the run."""
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "-1"}) == (
            None,
            "provider_default",
        )

    @pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "1e400", "NaN", "Infinity"])
    def test_non_finite_values_fall_back(self, raw: str) -> None:
        """The cases a sign test misses: NaN and inf are not less than zero.

        `1e400` is included because it is a plain-looking decimal literal that
        overflows to `inf` — nothing about it reads as non-finite at the call
        site.
        """
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": raw}) == (
            None,
            "provider_default",
        )

    def test_a_nan_would_have_written_an_unparseable_corpus_row(self) -> None:
        """Why this is `isfinite` and not `>= 0`: NaN is not merely a bad run.

        `json.dumps` renders it as the bare token `NaN`, which is not valid
        JSON. Python reads it back as an extension, so the damage is invisible
        here; a strict reader downstream cannot read the line at all. Asserted
        rather than described, because the whole argument for widening the guard
        rests on it.
        """
        rendered = json.dumps({"temperature": float("nan")})
        assert rendered == '{"temperature": NaN}'

        def reject(token: str) -> float:
            """Stand in for a strict reader, which has no NaN token to give back."""
            _msg = f"rejected {token}"
            raise ValueError(_msg)

        # `reject` is hoisted out of the block so the only call inside it is the
        # one under test (python:S5778) — caught by this repository's own
        # checker, which is the point of having it.
        with pytest.raises(ValueError, match="rejected"):
            json.loads(rendered, parse_constant=reject)

    def test_zero_and_a_normal_value_still_pass(self) -> None:
        """The guard must not cost the settings it exists to protect."""
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "0"}) == (0.0, "explicit")
        assert runner.temperature_setting({"GUARDIAN_TEMPERATURE": "0.7"}) == (0.7, "explicit")


def test_build_provider_openrouter_requires_an_explicit_model() -> None:
    """No default model, on purpose: OpenRouter fronts hundreds of them.

    A default would silently pick one nobody chose, which is the opposite of
    what this provider is for — naming a third vendor explicitly (#246).
    """
    with pytest.raises(RuntimeError, match="GUARDIAN_MODEL must name an OpenRouter model"):
        build_provider({"GUARDIAN_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "k"})


def test_build_provider_openrouter_requires_a_key() -> None:
    env = {"GUARDIAN_PROVIDER": "openrouter", "GUARDIAN_MODEL": "vendor/m:free"}
    with pytest.raises(RuntimeError, match="OPENROUTER_API_KEY must be set"):
        build_provider(env)


def test_build_provider_openrouter_builds() -> None:
    provider, model = build_provider(
        {
            "GUARDIAN_PROVIDER": "openrouter",
            "OPENROUTER_API_KEY": "k",
            "GUARDIAN_MODEL": "vendor/m:free",
        }
    )
    assert provider.name == "openrouter"
    assert model == "vendor/m:free"


def test_build_skeptic_openrouter_needs_both_key_and_model() -> None:
    """Degrades to None rather than raising: a review never fails on the skeptic."""
    assert (
        build_skeptic_provider(
            {"GUARDIAN_SKEPTIC": "openrouter", "OPENROUTER_API_KEY": "k"}, primary="mistral"
        )
        is None
    )
    assert (
        build_skeptic_provider(
            {"GUARDIAN_SKEPTIC": "openrouter", "GUARDIAN_SKEPTIC_MODEL": "v/m"}, primary="mistral"
        )
        is None
    )


def test_build_skeptic_openrouter_builds() -> None:
    built = build_skeptic_provider(
        {
            "GUARDIAN_SKEPTIC": "openrouter",
            "OPENROUTER_API_KEY": "k",
            "GUARDIAN_SKEPTIC_MODEL": "vendor/m:free",
        },
        primary="mistral",
    )
    assert built is not None
    assert built[0].name == "openrouter"
    assert built[1] == "vendor/m:free"


def test_build_provider_anthropic_requires_a_key() -> None:
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY must be set"):
        build_provider({"GUARDIAN_PROVIDER": "anthropic"})


def test_build_provider_anthropic_defaults_to_the_cheap_model_at_low_effort() -> None:
    provider, model = build_provider({"GUARDIAN_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "k"})
    assert provider.name == "anthropic"
    assert model == "claude-haiku-5-5"
    assert provider._effort == "low"  # noqa: SLF001  # white-box: effort wiring


def test_build_provider_anthropic_reads_the_effort() -> None:
    env = {
        "GUARDIAN_PROVIDER": "anthropic",
        "ANTHROPIC_API_KEY": "k",
        "GUARDIAN_MODEL": "claude-sonnet-5-5",
        "GUARDIAN_ANTHROPIC_EFFORT": "medium",
    }
    provider, model = build_provider(env)
    assert model == "claude-sonnet-5-5"
    assert provider._effort == "medium"  # noqa: SLF001  # white-box: effort wiring


def test_build_provider_anthropic_refuses_a_temperature() -> None:
    """Current Claude models answer a sampling value with a 400.

    Refused at build time rather than dropped: a run that registered a
    temperature and silently ran without one would record a setting it never had.
    """
    env = {
        "GUARDIAN_PROVIDER": "anthropic",
        "ANTHROPIC_API_KEY": "k",
        "GUARDIAN_TEMPERATURE": "0.7",
    }
    with pytest.raises(RuntimeError, match="GUARDIAN_TEMPERATURE"):
        build_provider(env)


def test_anthropic_is_never_autodetected_from_its_key() -> None:
    """ANTHROPIC_API_KEY is set in many shells for other tools; it must not start spending."""
    with pytest.raises(RuntimeError, match="Set OPENCODE_API_KEY, MISTRAL_API_KEY"):
        build_provider({"ANTHROPIC_API_KEY": "k"})


def test_build_skeptic_anthropic_degrades_without_a_key() -> None:
    assert build_skeptic_provider({"GUARDIAN_SKEPTIC": "anthropic"}, primary="mistral") is None


def test_build_skeptic_anthropic_builds_with_the_default_model() -> None:
    built = build_skeptic_provider(
        {"GUARDIAN_SKEPTIC": "anthropic", "ANTHROPIC_API_KEY": "k"}, primary="mistral"
    )
    assert built is not None
    assert built[0].name == "anthropic"
    assert built[1] == "claude-haiku-5-5"


def test_build_skeptic_anthropic_with_a_temperature_stops_the_run() -> None:
    """Not a quiet degrade: reviews without their skeptic read as a lenient skeptic (#246)."""
    env = {"GUARDIAN_SKEPTIC": "anthropic", "ANTHROPIC_API_KEY": "k", "GUARDIAN_TEMPERATURE": "0.7"}
    with pytest.raises(RuntimeError, match="GUARDIAN_TEMPERATURE"):
        build_skeptic_provider(env, primary="mistral")


def test_is_lgtm_requires_no_findings_and_a_clean_or_disabled_verifier() -> None:
    """A failed/absent verifier cannot make an empty review count as clean."""
    assert is_lgtm(ReviewResult(findings=[], summary="s"))
    assert is_lgtm(ReviewResult(findings=[], summary="s", verifier_status="ran_clean"))
    for status in ("could_not_run", "timeout", "cancelled", "ran_failed"):
        result = ReviewResult(findings=[], summary="s", verifier_status=status)
        assert is_lgtm(result) is False
    assert is_lgtm(ReviewResult(findings=[], summary="s", parse_failed=True)) is False
