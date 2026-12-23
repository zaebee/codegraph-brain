"""Both arms over one frozen pass, with the model calls stubbed (#246).

The experiment itself needs two providers; these tests need none. What they
cover is everything that decides whether the numbers mean anything: which
skeptic each arm builds, that neither arm can inherit the other's model, and
that a same/cross classification is derived from the finder rather than assumed.
"""

import contextlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from guardian_stubs import StubProvider

from cgis.guardian.bench import load_ground_truth
from cgis.guardian.evidence import Evidence
from cgis.guardian.providers.base import ProviderUsage

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

import skeptic_arms
from run_budget import Budget, Price, parse_prices
from semantic_match import Labels
from skeptic_arms import (
    DEFAULT_ARMS,
    NoArmError,
    _vendor,
    arm_provider,
    finder_models,
    judge_one,
    report,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
BENCH_DIR = REPO_ROOT / "benchmarks" / "guardian"


class TestBuildingAnArm:
    """Which provider each arm gets, and what it must not inherit."""

    def test_a_missing_provider_refuses_before_any_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Half an experiment costs the same as none and reads like a result.

        This refusal is not hypothetical: it is what stopped the first real run
        after 2 calls instead of 135, when the mistral key returned HTTP 402.
        """
        monkeypatch.setattr(skeptic_arms, "build_skeptic_provider", lambda _e, **_k: None)
        with pytest.raises(NoArmError, match="answers nothing this experiment asks"):
            arm_provider("mistral", {})

    def test_the_arm_name_is_what_selects_the_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []

        def _capture(env: dict[str, str], **_kw: object) -> tuple[StubProvider, str]:
            seen.append(env["GUARDIAN_SKEPTIC"])
            return StubProvider([]), "m"

        monkeypatch.setattr(skeptic_arms, "build_skeptic_provider", _capture)
        for name in DEFAULT_ARMS.split(","):
            arm_provider(name, {})
        assert seen == DEFAULT_ARMS.split(",")

    def test_a_skeptic_model_in_the_environment_reaches_neither_arm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cross-arm contamination that would have run one arm on a fake model.

        `build_skeptic_provider` applies `GUARDIAN_SKEPTIC_MODEL` to whichever
        provider it builds. An environment holding the production value
        (`gemini-2.5-flash`) would hand that name to the mistral arm, so one arm
        would run a model that does not exist while the other ran the intended
        one — and the comparison would be between a working skeptic and a broken
        one, reported as a comparison between vendors.
        """
        envs: list[dict[str, str]] = []

        def _capture(env: dict[str, str], **_kw: object) -> tuple[StubProvider, str]:
            envs.append(dict(env))
            return StubProvider([]), "m"

        monkeypatch.setattr(skeptic_arms, "build_skeptic_provider", _capture)
        arm_provider("mistral", {"GUARDIAN_SKEPTIC_MODEL": "gemini-2.5-flash", "X": "keep"})
        assert "GUARDIAN_SKEPTIC_MODEL" not in envs[0]
        assert envs[0]["X"] == "keep"

    def test_an_arms_own_model_replaces_the_environments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Per arm, because one arm may need a model the other cannot use.

        `openrouter` has no default model by design — it fronts hundreds — so it
        must be told one, and telling it through the environment would tell the
        other arm too.
        """
        envs: list[dict[str, str]] = []

        def _capture(env: dict[str, str], **_kw: object) -> tuple[StubProvider, str]:
            envs.append(dict(env))
            return StubProvider([]), "m"

        monkeypatch.setattr(skeptic_arms, "build_skeptic_provider", _capture)
        arm_provider("openrouter", {"GUARDIAN_SKEPTIC_MODEL": "gemini-2.5-flash"}, "vendor/m:free")
        assert envs[0]["GUARDIAN_SKEPTIC_MODEL"] == "vendor/m:free"

    @pytest.mark.parametrize(
        ("spec", "expected"),
        [
            ("gemini,mistral", {"gemini": None, "mistral": None}),
            ("gemini,openrouter=vendor/m:free", {"gemini": None, "openrouter": "vendor/m:free"}),
            (" gemini , mistral ", {"gemini": None, "mistral": None}),
            ("gemini,", {"gemini": None}),
        ],
    )
    def test_the_arm_spec_parses(self, spec: str, expected: dict[str, str | None]) -> None:
        """A model may carry `/` and `:` — the split is on the first `=` only."""
        assert skeptic_arms.parse_arms(spec) == expected


class TestTheVendorSplit:
    """Both orientations are in the corpus, and that is what the split rests on."""

    @pytest.mark.parametrize(
        ("model", "vendor"),
        [
            ("gemini-2.5-flash", "gemini"),
            ("gemini-3.5-flash", "gemini"),
            ("mistral-medium-latest", "mistral"),
            # Mistral families whose names do not contain "mistral". codestral
            # was the arm proposed in #246's first draft, so this is not
            # hypothetical. Raised in review of #411.
            ("codestral-latest", "mistral"),
            ("ministral-8b-latest", "mistral"),
            ("Gemini-2.5-Flash", "gemini"),
            ("claude-haiku-5-5", "anthropic"),
            ("glm-5.3-flash", "zai"),
            ("glm-5.4", "zai"),
            ("gpt-5", "unknown"),
            ("", "unknown"),
        ],
    )
    def test_a_model_name_maps_to_its_vendor(self, model: str, vendor: str) -> None:
        assert _vendor(model) == vendor

    def test_the_corpus_really_carries_both_orientations(self) -> None:
        """The premise of the whole design, asserted rather than assumed.

        If every frozen pass came from one vendor there would be one
        orientation, and the experiment could not tell "cross-vendor refutes
        more" from "gemini refutes more" — which is the distinction #246's
        original single-orientation design could not make.
        """
        vendors = {_vendor(m) for m in finder_models(BENCH_DIR / "results.jsonl").values()}
        assert {"gemini", "mistral"} <= vendors

    def test_only_frozen_passes_are_mapped(self, tmp_path: Path) -> None:
        """A judged row's findings carry rewritten confidences (#279), so it is not a pass."""
        rows = [
            {
                "pr": 1,
                "timestamp": "t1",
                "matched": [],
                "precision": 1.0,
                "model": "m",
                "findings": [],
            },
            {"pr": 2, "timestamp": "t2", "matched": [], "precision": 1.0, "skeptic_model": "s"},
        ]
        path = tmp_path / "results.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        assert finder_models(path) == {"1@t1": "m"}


@pytest.mark.asyncio
async def test_judge_one_scores_a_pass_and_reports_what_the_skeptic_killed(
    tmp_path: Path,
) -> None:
    """The row a single (pass, arm) produces, including the recall guard.

    `killed_gt` is carried because `missed` cannot tell "the finder never found
    it" from "the finder found it and the skeptic hid it" (#270), and only the
    second is something an arm did.
    """
    recording = json.loads(
        (BENCH_DIR / "experiments" / "401-evidence" / "pr-399-recording.json").read_text(
            encoding="utf-8"
        )
    )
    findings = recording["result"]["findings"][:2]
    for finding in findings:
        finding.pop("verdict", None)
        finding.pop("skeptic_note", None)
    path = tmp_path / "rec.json"
    path.write_text(
        json.dumps({"result": {"findings": findings, "summary": ""}, "diff": recording["diff"]}),
        encoding="utf-8",
    )
    truth = load_ground_truth(BENCH_DIR / "pr-143.yaml")
    provider = StubProvider(
        ['{"verdict": "refuted", "impact_score": 0, "rationale": "r"}'] * len(findings)
    )

    row = await judge_one(provider, path, truth, None)

    assert row["findings"] == len(findings)
    assert row["refuted"] == len(findings)
    assert row["confirmed"] == 0
    assert isinstance(row["killed_gt"], list)


class _Rec:
    """A recording stand-in: findings and the diff they were found in."""

    def __init__(self, findings: list[object]) -> None:
        self.result = type("R", (), {"findings": findings})()
        self.diff = "diff --git a/x.py b/x.py\n"


class TestTheRunItself:
    """Orchestration, with every call stubbed: what runs, how often, and on what."""

    def _wire(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        passes: list[str],
        prompt_per_call: tuple[int, ...] = (1000,),
    ) -> list[str]:
        """Stub every outside edge; return the list evidence collection appends to."""
        paths = [tmp_path / f"{name}.json" for name in passes]
        for path in paths:
            path.write_text("{}", encoding="utf-8")
        collected: list[str] = []
        monkeypatch.setattr(
            skeptic_arms,
            "arm_provider",
            lambda name, _env, _model=None: (StubProvider([]), f"{name}-model"),
        )
        monkeypatch.setattr(skeptic_arms, "finder_models", lambda _p: {})
        monkeypatch.setattr(skeptic_arms, "build", lambda *_a: paths)
        monkeypatch.setattr(skeptic_arms, "load_finder_recording", lambda _p: _Rec(["f"]))
        monkeypatch.setattr(skeptic_arms, "load_ground_truth", lambda _p: object())

        def _evidence(_truth: object, _diff: str, _root: Path) -> object:
            collected.append("once")
            return object()

        monkeypatch.setattr(skeptic_arms, "evidence_for_pr", _evidence)

        async def _judge(provider: StubProvider, *_a: object, **_k: object) -> dict[str, Any]:
            # What a real judgement does to the provider's counters.
            for prompt in prompt_per_call:
                usage = ProviderUsage(prompt_tokens=prompt, completion_tokens=100)
                provider._record_usage(usage)  # noqa: SLF001
            return {"findings": 1, "refuted": 0, "killed_gt": []}

        monkeypatch.setattr(skeptic_arms, "judge_one", _judge)
        return collected

    @pytest.mark.asyncio
    async def test_evidence_is_collected_once_per_pr_not_once_per_pass(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Three passes of one PR share a diff, so the checkers would say the same thing.

        Per pass it would be three worktrees and three `uv sync`s for one answer.
        Asserted by counting, because a per-pass version returns identical rows
        and differs only in how long it takes — invisible in the output.
        """
        collected = self._wire(monkeypatch, tmp_path, ["143@a", "143@b", "143@c"])
        rows = await skeptic_arms.collect_rows(
            REPO_ROOT, None, skeptic_arms.parse_arms(DEFAULT_ARMS)
        )
        assert len(collected) == 1
        assert len(rows) == 3 * 2

    @pytest.mark.asyncio
    async def test_each_pass_is_judged_by_every_arm(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Pairing is the whole design: the same findings, both skeptics."""
        self._wire(monkeypatch, tmp_path, ["143@a", "144@b"])
        rows = await skeptic_arms.collect_rows(
            REPO_ROOT, None, skeptic_arms.parse_arms(DEFAULT_ARMS)
        )
        by_pass: dict[str, set[str]] = {}
        for row in rows:
            by_pass.setdefault(str(row["pass"]), set()).add(str(row["arm"]))
        assert by_pass == {"143@a": {"gemini", "mistral"}, "144@b": {"gemini", "mistral"}}

    @pytest.mark.asyncio
    async def test_limit_trims_the_work_before_a_worktree_is_built(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`--limit` is the smoke run; it must cost one PR, not all of them."""
        collected = self._wire(monkeypatch, tmp_path, ["143@a", "144@b"])
        rows = await skeptic_arms.collect_rows(REPO_ROOT, 1, skeptic_arms.parse_arms(DEFAULT_ARMS))
        assert len(collected) == 1
        assert len(rows) == 2

    @pytest.mark.asyncio
    async def test_a_pass_with_no_findings_is_dropped_before_any_worktree(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Nothing to judge means nothing to compare, and a worktree costs a uv sync."""
        self._wire(monkeypatch, tmp_path, ["143@a"])
        monkeypatch.setattr(skeptic_arms, "load_finder_recording", lambda _p: _Rec([]))
        collected: list[str] = []
        monkeypatch.setattr(
            skeptic_arms, "evidence_for_pr", lambda *_a: collected.append("x") or object()
        )
        rows = await skeptic_arms.collect_rows(
            REPO_ROOT, None, skeptic_arms.parse_arms(DEFAULT_ARMS)
        )
        assert rows == []
        assert collected == []


_ARMS = skeptic_arms.parse_arms(DEFAULT_ARMS)
_FLAT = Price(1.0, 10.0)


class TestTheBudget:
    """Tokens per row, and a hard stop at the cap (#246 pre-registration)."""

    @pytest.mark.asyncio
    async def test_each_row_carries_the_tokens_its_own_judging_spent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A delta, not the provider's running total: the second row must not repeat the first."""
        TestTheRunItself()._wire(monkeypatch, tmp_path, ["143@a", "143@b"])  # noqa: SLF001
        rows = await skeptic_arms.collect_rows(
            REPO_ROOT, None, skeptic_arms.parse_arms(DEFAULT_ARMS)
        )
        assert [r["skeptic_prompt_tokens"] for r in rows] == [1000] * 4
        assert [r["skeptic_completion_tokens"] for r in rows] == [100] * 4

    @pytest.mark.asyncio
    async def test_the_run_stops_at_the_budget_and_says_so(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Each stubbed row costs 1000 x $1 + 100 x $10 per MTok = $0.002."""
        TestTheRunItself()._wire(monkeypatch, tmp_path, ["143@a", "143@b", "143@c"])  # noqa: SLF001
        budget = Budget(cap_usd=0.003, prices=dict.fromkeys(_ARMS, _FLAT))
        rows = await skeptic_arms.collect_rows(REPO_ROOT, None, _ARMS, budget)
        assert len(rows) == 2
        assert budget.stopped
        assert budget.spent_usd == pytest.approx(0.004)

    @pytest.mark.asyncio
    async def test_each_arm_is_charged_at_its_own_price(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """One shared price would under-count the dearer arm and let the cap pass."""
        TestTheRunItself()._wire(monkeypatch, tmp_path, ["143@a"])  # noqa: SLF001
        budget = Budget(
            cap_usd=1.0,
            prices={"gemini": _FLAT, "mistral": Price(2.0, 20.0)},
        )
        await skeptic_arms.collect_rows(REPO_ROOT, None, _ARMS, budget)
        assert budget.spent_usd == pytest.approx(0.002 + 0.004)

    @pytest.mark.asyncio
    async def test_reaching_the_cap_on_the_last_row_is_a_complete_run(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Nothing was skipped, so nothing may be reported as stopped."""
        TestTheRunItself()._wire(monkeypatch, tmp_path, ["143@a"])  # noqa: SLF001
        budget = Budget(cap_usd=0.004, prices=dict.fromkeys(_ARMS, _FLAT))
        rows = await skeptic_arms.collect_rows(REPO_ROOT, None, _ARMS, budget)
        assert len(rows) == 2
        assert budget.exhausted
        assert not budget.stopped

    @pytest.mark.asyncio
    async def test_a_call_above_the_threshold_is_priced_whole_at_the_long_rate(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Haiku 5.5 bills a prompt over 100K at 5x; a row total cannot see that, a call can.

        One row makes two calls: 1000 in (short rate) and 150_000 in (long rate).
        The row's total, 151_000, would be priced short by a flat counter.
        """
        TestTheRunItself()._wire(monkeypatch, tmp_path, ["143@a"], (1000, 150_000))  # noqa: SLF001
        tiered = Price(1.0, 10.0, above=100_000, long_in=5.0, long_out=50.0)
        budget = Budget(cap_usd=10.0, prices={"gemini": tiered, "mistral": _FLAT})
        rows = await skeptic_arms.collect_rows(REPO_ROOT, None, _ARMS, budget)
        short = (1000 * 1.0 + 100 * 10.0) / 1e6
        long = (150_000 * 5.0 + 100 * 50.0) / 1e6
        flat_row = (151_000 * 1.0 + 200 * 10.0) / 1e6
        assert budget.spent_usd == pytest.approx(short + long + flat_row)
        assert [r["skeptic_max_call_prompt_tokens"] for r in rows] == [150_000, 150_000]

    @pytest.mark.parametrize(
        ("item", "expected"),
        [
            ("anthropic=0.1:0.5", ("anthropic", Price(0.1, 0.5))),
            (
                "anthropic=0.1:0.5;100000=0.5:2.5",
                ("anthropic", Price(0.1, 0.5, 100_000, 0.5, 2.5)),
            ),
        ],
    )
    def test_a_price_parses_with_and_without_a_long_tier(
        self, item: str, expected: tuple[str, Price]
    ) -> None:
        assert parse_prices([item]) == dict([expected])

    def test_main_exits_3_and_prints_no_comparison_when_the_budget_stopped_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A stopped run is a result about the budget, never a partial comparison."""

        async def _rows(
            _root: Path,
            _limit: int | None,
            _arms: dict[str, str | None],
            budget: Budget | None = None,
            **_kw: object,
        ) -> list[dict[str, Any]]:
            assert budget is not None
            budget.stopped = True
            return [{"arm": "anthropic", "findings": 1, "unruled": 0, "finder_model": "x"}]

        out = tmp_path / "arms.jsonl"
        monkeypatch.setattr(skeptic_arms, "collect_rows", _rows)
        argv = ["skeptic_arms.py", "--out", str(out), "--arms", "anthropic"]
        argv += ["--budget-usd", "1", "--price", "anthropic=0.1:0.5"]
        monkeypatch.setattr(sys, "argv", argv)
        assert skeptic_arms.main() == 3
        captured = capsys.readouterr()
        assert "Stopped at the budget" in captured.err
        assert "(pass, arm) results" not in captured.out
        assert out.read_text(encoding="utf-8").strip()

    def test_a_budget_that_never_trips_still_reaches_the_comparison(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        async def _rows(
            _root: Path,
            _limit: int | None,
            _arms: dict[str, str | None],
            **_kw: object,
        ) -> list[dict[str, Any]]:
            row = {"finder_model": "mistral-medium-latest", "arm": "anthropic"}
            return [{**row, "refuted": 1, "findings": 2, "unruled": 0, "killed_gt": []}]

        monkeypatch.setattr(skeptic_arms, "collect_rows", _rows)
        argv = ["skeptic_arms.py", "--out", str(tmp_path / "a.jsonl"), "--arms", "anthropic"]
        argv += ["--budget-usd", "1", "--price", "anthropic=0.1:0.5"]
        monkeypatch.setattr(sys, "argv", argv)
        assert skeptic_arms.main() == 0
        captured = capsys.readouterr()
        assert "(pass, arm) results" in captured.out
        assert "Spent $0.0000 of $1.00" in captured.err

    def test_the_spend_is_printed_even_when_the_run_crashes(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        async def _rows(*_a: object, **_k: object) -> list[dict[str, Any]]:
            _msg = "worktree failed"
            raise RuntimeError(_msg)

        monkeypatch.setattr(skeptic_arms, "collect_rows", _rows)
        argv = ["skeptic_arms.py", "--arms", "anthropic"]
        argv += ["--budget-usd", "1", "--price", "anthropic=0.1:0.5"]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(RuntimeError, match="worktree failed"):
            skeptic_arms.main()
        assert "Spent $" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["--budget-usd", "1"], "missing: ['gemini', 'mistral']"),
            (["--budget-usd", "1", "--price", "gemini=0.1:0.5"], "missing: ['mistral']"),
            (["--price", "gemini=0.1:0.5"], "only means something with --budget-usd"),
            (["--budget-usd", "1", "--price", "gemini=0.1"], "expected ARM=IN:OUT"),
            (["--budget-usd", "1", "--price", "gemini=0.1:0.5;x=1:2"], "expected ARM=IN:OUT"),
        ],
    )
    def test_an_unpriceable_cap_is_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        argv: list[str],
        message: str,
    ) -> None:
        """A cap that cannot price every arm's tokens would not trip on that arm."""
        monkeypatch.setattr(sys, "argv", ["skeptic_arms.py", *argv])
        with pytest.raises(SystemExit) as raised:
            skeptic_arms.main()
        assert raised.value.code == 2
        assert message in capsys.readouterr().err


class TestTheValidityGate:
    """The only thing between a broken arm and a confirmed hypothesis."""

    def test_a_quiet_arm_is_reported_as_a_problem(self) -> None:
        """`judge_finding` turns every provider error into `unruled`.

        A spent quota, an upstream 429 and a model that cannot emit JSON all
        arrive as the same row shape as a skeptic that declined to refute — and
        "refutes nothing" is what #246 predicts for a same-vendor skeptic. So a
        broken arm would *confirm* the hypothesis if this did not fire.
        """
        rows: list[dict[str, Any]] = [
            {"arm": "openrouter", "findings": 10, "unruled": 4},
            {"arm": "gemini", "findings": 10, "unruled": 0},
        ]
        problems = skeptic_arms.validity_problems(rows)
        assert len(problems) == 1
        assert "openrouter" in problems[0]
        assert "4 of 10" in problems[0]

    def test_a_healthy_pair_of_arms_raises_nothing(self) -> None:
        rows: list[dict[str, Any]] = [
            {"arm": "openrouter", "findings": 100, "unruled": 2},
            {"arm": "gemini", "findings": 100, "unruled": 0},
        ]
        assert skeptic_arms.validity_problems(rows) == []

    def test_main_refuses_to_print_a_comparison_it_cannot_read(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Exit 2 and no table — and the rows are still written.

        Refused rather than footnoted: a caveat under a table does not stop the
        table being read, and this table's whole content is how much each arm
        refuted. The rows are kept because a refused run nobody can diagnose is
        a second failure.
        """

        async def _rows(
            _root: Path,
            _limit: int | None,
            _arms: dict[str, str | None],
            **_kw: object,
        ) -> list[dict[str, Any]]:
            return [{"arm": "openrouter", "findings": 10, "unruled": 9, "finder_model": "x"}]

        out = tmp_path / "arms.jsonl"
        monkeypatch.setattr(skeptic_arms, "collect_rows", _rows)
        monkeypatch.setattr(sys, "argv", ["skeptic_arms.py", "--out", str(out)])
        assert skeptic_arms.main() == 2
        captured = capsys.readouterr()
        assert "may be silence" in captured.err
        assert "(pass, arm) results" not in captured.out
        assert out.read_text(encoding="utf-8").strip()


def test_main_writes_the_rows_it_collected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI wiring, and the reason the write is not inside the coroutine.

    `collect_rows` returns rows and `main` writes them, so the blocking file
    write never happens on the event loop — the same rule the worktree
    collection follows with `to_thread`.
    """
    row = {
        "finder_model": "gemini-2.5-flash",
        "arm": "mistral",
        "refuted": 1,
        "findings": 2,
        "killed_gt": [],
    }

    async def _rows(
        _root: Path,
        _limit: int | None,
        _arms: dict[str, str | None],
        **_kw: object,
    ) -> list[dict[str, Any]]:
        return [row]

    out = tmp_path / "nested" / "arms.jsonl"
    monkeypatch.setattr(skeptic_arms, "collect_rows", _rows)
    monkeypatch.setattr(sys, "argv", ["skeptic_arms.py", "--out", str(out)])
    assert skeptic_arms.main() == 0
    assert [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()] == [row]
    assert "cross" in capsys.readouterr().out


def test_report_labels_same_and_cross_from_the_finder(capsys: pytest.CaptureFixture[str]) -> None:
    """The label is derived, not stored — an arm is 'same' only against its own vendor."""
    rows: list[dict[str, Any]] = [
        {
            "finder_model": "mistral-medium-latest",
            "arm": "gemini",
            "refuted": 3,
            "findings": 5,
            "killed_gt": [],
        },
        {
            "finder_model": "mistral-medium-latest",
            "arm": "mistral",
            "refuted": 0,
            "findings": 5,
            "killed_gt": ["a"],
        },
    ]
    report(rows)
    out = capsys.readouterr().out
    assert "cross" in out
    assert "same" in out


@pytest.mark.parametrize(
    ("finder", "arm", "kind"),
    [
        ("gemini", "gemini", "same"),
        ("mistral", "mistral", "same"),
        ("gemini", "mistral", "cross"),
        ("mistral", "gemini", "cross"),
        # Both orderings, because `unknown` must not depend on which arm it met.
        ("unknown", "gemini", "unknown"),
        ("unknown", "mistral", "unknown"),
    ],
)
def test_the_independent_variable_is_classified_on_its_own(
    finder: str, arm: str, kind: str
) -> None:
    """same / cross / unknown, read and checked apart from the report that prints it."""
    assert skeptic_arms.pairing_kind(finder, arm) == kind


def test_an_unattributed_finder_is_never_reported_as_cross(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The silent failure behind the codestral case, and the general answer to it.

    An unrecognised model used to become "other"; "other" equals no arm name, so
    every one of its rows read `cross` — in the exact variable this experiment
    measures. A new vendor would not have raised anything; it would have
    produced a wrong answer shaped like the expected one. So `unknown` is its
    own kind and the model is named, because the fix is a one-line marker and
    nobody can apply it to a number they never saw.
    """
    rows: list[dict[str, Any]] = [
        {"finder_model": "gpt-5", "arm": "gemini", "refuted": 1, "findings": 4, "killed_gt": []}
    ]
    report(rows)
    out = capsys.readouterr().out
    # The table row, not the whole blob: the sentence naming the omission says
    # "same/cross split", so a substring check over the output would pass on the
    # explanation while the row said `cross`.
    row_line = next(line for line in out.splitlines() if line.startswith("unknown"))
    assert row_line.split()[:3] == ["unknown", "gemini", "unknown"]
    assert "gpt-5" in out
    assert "_VENDOR_MARKERS" in out


@pytest.mark.asyncio
async def test_judge_one_records_each_verdict_and_scores_semantically(tmp_path: Path) -> None:
    """#246 E: per-finding verdicts are kept, and labels replace file-level crediting."""
    recording = json.loads(
        (BENCH_DIR / "experiments" / "401-evidence" / "pr-399-recording.json").read_text(
            encoding="utf-8"
        )
    )
    findings = recording["result"]["findings"][:2]
    for finding in findings:
        finding.pop("verdict", None)
        finding.pop("skeptic_note", None)
        finding["file"] = "src/cgis/query/drift.py"
    path = tmp_path / "143@x.json"
    path.write_text(
        json.dumps({"result": {"findings": findings, "summary": ""}, "diff": recording["diff"]}),
        encoding="utf-8",
    )
    truth = load_ground_truth(BENCH_DIR / "pr-143.yaml")
    in_file = [e.id for e in truth.findings if e.file == "src/cgis/query/drift.py"]
    gt = in_file[0]
    # Finding 0 is the real match by both judges; finding 1 sits in the same file and
    # only j2 calls it a match, so the two rules disagree on it. Every other same-file
    # pair is labelled "no" by both, so the labels cover the pass.
    no = {"j1": False, "j2": False}
    verdicts = {("143@x", i, g): dict(no) for i in (0, 1) for g in in_file}
    verdicts[("143@x", 0, gt)] = {"j1": True, "j2": True}
    verdicts[("143@x", 1, gt)] = {"j1": False, "j2": True}
    labels = Labels(judges=("j1", "j2"), verdicts=verdicts)
    provider = StubProvider(
        [
            '{"verdict": "refuted", "impact_score": 0, "rationale": "misreads"}',
            '{"verdict": "confirmed", "impact_score": 6, "rationale": "ok"}',
        ]
    )

    row = await judge_one(provider, path, truth, None, labels)

    assert [v["verdict"] for v in row["verdicts"]] == ["refuted", "confirmed"]
    assert row["verdicts"][0]["rationale"] == "misreads"
    semantic = row["semantic"]
    assert semantic["judges"] == ["j1", "j2"]
    assert semantic["unlabelled_pairs"] == 0
    # Under "all" only finding 0 matched, and it was refuted: killed.
    assert semantic["all"] == {"noise": 1, "matched": [], "killed_gt": [gt]}
    # Under "any" finding 1 also matches, survives, and keeps the entry alive.
    assert semantic["any"] == {"noise": 0, "matched": [gt], "killed_gt": []}


@pytest.mark.asyncio
async def test_a_pair_the_labels_never_covered_is_counted_not_scored_as_no(
    tmp_path: Path,
) -> None:
    """Review of #723: a stopped or foreign labels file must not read as "no match"."""
    recording = json.loads(
        (BENCH_DIR / "experiments" / "401-evidence" / "pr-399-recording.json").read_text(
            encoding="utf-8"
        )
    )
    findings = recording["result"]["findings"][:1]
    findings[0]["file"] = "src/cgis/query/drift.py"
    path = tmp_path / "143@y.json"
    path.write_text(
        json.dumps({"result": {"findings": findings, "summary": ""}, "diff": recording["diff"]}),
        encoding="utf-8",
    )
    truth = load_ground_truth(BENCH_DIR / "pr-143.yaml")
    in_file = [e.id for e in truth.findings if e.file == "src/cgis/query/drift.py"]
    labels = Labels(judges=("j1",), verdicts={("143@y", 0, in_file[0]): {"j1": None}})
    provider = StubProvider(['{"verdict": "confirmed", "impact_score": 6, "rationale": "ok"}'])

    row = await judge_one(provider, path, truth, None, labels)

    assert row["semantic"]["unlabelled_pairs"] == len(in_file)  # one failed, the rest absent
    problems = skeptic_arms.validity_problems([{**row, "arm": "anthropic"}])
    assert any("unlabelled" in p for p in problems)


@pytest.mark.asyncio
async def test_the_misdirected_variant_is_asked_for_and_recorded(tmp_path: Path) -> None:
    """#246 F: the flag reaches the skeptic, and each row says which variant judged it."""
    recording = json.loads(
        (BENCH_DIR / "experiments" / "401-evidence" / "pr-399-recording.json").read_text(
            encoding="utf-8"
        )
    )
    findings = recording["result"]["findings"][:1]
    findings[0].pop("verdict", None)
    path = tmp_path / "143@z.json"
    path.write_text(
        json.dumps({"result": {"findings": findings, "summary": ""}, "diff": recording["diff"]}),
        encoding="utf-8",
    )
    truth = load_ground_truth(BENCH_DIR / "pr-143.yaml")
    provider = StubProvider(['{"verdict": "misdirected", "impact_score": 4, "rationale": "r"}'])

    row = await judge_one(provider, path, truth, None, misdirected=True)

    assert row["skeptic_variant"] == "misdirected"
    assert row["misdirected"] == 1
    assert row["verdicts"][0]["verdict"] == "misdirected"
    assert row["refuted"] == 0
    assert row["uncertain"] == 1  # kept, as an uncertain finding is


def test_evidence_for_pr_treats_no_verdict_as_no_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """collect_evidence always returns Evidence; a no-verdict one is normalised to None."""

    @contextlib.contextmanager
    def _worktree(*_args: object, **_kwargs: object) -> Iterator[Path]:
        yield tmp_path

    monkeypatch.setattr(skeptic_arms, "worktree_at", _worktree)
    monkeypatch.setattr(skeptic_arms, "changed_files", lambda _diff: ("a.py",))
    monkeypatch.setattr(
        skeptic_arms,
        "collect_evidence",
        lambda *_args, **_kwargs: Evidence(status="could_not_run", reason="no verdict"),
    )
    truth = SimpleNamespace(head="HEAD")
    assert skeptic_arms.evidence_for_pr(truth, "", tmp_path) is None  # type: ignore[arg-type]
    monkeypatch.setattr(
        skeptic_arms,
        "collect_evidence",
        lambda *_args, **_kwargs: Evidence(commands=("run_ran_clean",), output="ok"),
    )
    assert skeptic_arms.evidence_for_pr(truth, "", tmp_path) is not None  # type: ignore[arg-type]
