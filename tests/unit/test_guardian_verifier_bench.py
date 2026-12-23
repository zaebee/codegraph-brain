"""Tests for the offline execution-verifier benchmark (#786)."""

import asyncio
import contextlib
import json
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "scripts"))

import guardian_verifier_bench as gvb

from cgis.guardian.bench import GroundTruth
from cgis.guardian.evidence import CommandEvidence, EnvironmentIdentity, Evidence


def _truth() -> GroundTruth:
    """A tiny fixture with one ground-truth finding."""
    return GroundTruth.model_validate(
        {
            "pr": 900,
            "base": "base",
            "head": "head",
            "findings": [
                {
                    "id": "gt-1",
                    "file": "a.py",
                    "lines": [1, 2],
                    "severity": "major",
                    "category": "logic",
                    "summary": "real bug",
                    "source": "human",
                }
            ],
        }
    )


def _finding(**overrides: object) -> dict[str, object]:
    """A recorded finding dict."""
    base: dict[str, object] = {
        "file": "a.py",
        "line": 1,
        "severity": "major",
        "category": "logic",
        "title": "bug",
        "evidence": "x = 1",
        "problem": "wrong",
        "fix": "change it",
        "confidence": 80,
        "verdict": "confirmed",
    }
    base.update(overrides)
    return base


def _row(**overrides: object) -> dict[str, object]:
    """A minimal recorded results row."""
    base: dict[str, object] = {
        "pr": 900,
        "run": 0,
        "model": "m",
        "skeptic_model": None,
        "findings": [_finding()],
    }
    base.update(overrides)
    return base


def _evidence(outcome: str = "ran_failed") -> Evidence:
    """Evidence with one test command covering a.py."""
    record = CommandEvidence(
        ref="ev1",
        kind="test",
        argv=("pytest", "tests/test_a.py"),
        command="pytest tests/test_a.py",
        outcome=outcome,  # type: ignore[arg-type]
        exit_code=1 if outcome == "ran_failed" else 0,
        stdout="FAILED",
        duration_s=0.1,
        files=("a.py",),
    )
    return Evidence(
        results=(record,),
        status=outcome,  # type: ignore[arg-type]
        environment=EnvironmentIdentity(backend="fake", identity="env"),
    )


def test_evaluate_row_scores_before_and_after_annotation() -> None:
    """A failing targeted test annotates the matching finding and raises confidence."""
    truth = _truth()
    evaluated = gvb.evaluate_row(_row(), truth, _evidence())
    assert evaluated["before"]["recall"] == 1.0  # type: ignore[index]
    assert evaluated["after"]["recall"] == 1.0  # type: ignore[index]
    assert evaluated["evidence_kinds"] == {"test": 1}
    assert evaluated["confidence_raised"] == 1


def test_evaluate_row_clean_evidence_leaves_finding_static() -> None:
    """A clean run backs nothing; the finding is static and score unchanged."""
    evaluated = gvb.evaluate_row(_row(), _truth(), _evidence("ran_clean"))
    assert evaluated["evidence_kinds"] == {"static": 1}
    assert evaluated["confidence_raised"] == 0


def test_reconstruct_findings_skips_malformed_entries() -> None:
    """A malformed recorded finding does not abort the benchmark."""
    findings = gvb.reconstruct_findings(_row(findings=[_finding(), {"bad": "shape"}]))
    assert len(findings) == 1


def test_summarize_rows_aggregates_before_and_after() -> None:
    """Totals combine matched/noise/ambiguous and name changed rows."""
    truth = _truth()
    rows = [
        gvb.evaluate_row(_row(), truth, _evidence()),
        gvb.evaluate_row(_row(run=1), truth, _evidence("ran_clean")),
    ]
    summary = gvb.summarize_rows(rows, {900: truth})
    assert summary["rows"] == 2
    assert summary["ground_truth_entries"] == 2
    assert summary["before"]["noise"] == 0  # type: ignore[index]
    assert summary["after"]["recall"] == 1.0  # type: ignore[index]
    assert summary["changed_rows"] == []


def test_summarize_rows_refuses_an_empty_comparison() -> None:
    """An empty evaluation must not return a vacuous perfect score."""
    with pytest.raises(ValueError, match="no benchmark rows"):
        gvb.summarize_rows([], {})


def test_load_results_filters_errors_and_unselected_prs(tmp_path: Path) -> None:
    """Only scored rows for selected fixtures are loaded."""
    path = tmp_path / "results.jsonl"
    rows = [
        {"pr": 900, "findings": [_finding()]},
        {"pr": 901, "findings": [_finding()]},
        {"pr": 900, "error": "429"},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    loaded = gvb.load_results(path, {900: _truth()})
    assert len(loaded) == 1
    assert loaded[0]["pr"] == 900


def test_fixture_record_names_outcomes_and_environment() -> None:
    """The fixture artifact records command outcome, exit, timing and identity."""
    record = gvb.fixture_record(_truth(), _evidence())
    assert record["status"] == "ran_failed"
    assert record["environment"]["identity"] == "env"  # type: ignore[index]
    commands = record["commands"]
    assert isinstance(commands, list)
    assert commands[0]["kind"] == "test"
    assert commands[0]["outcome"] == "ran_failed"
    assert commands[0]["exit_code"] == 1


def test_git_and_changed_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """`changed_files` asks git for the fixture range and filters blank lines."""
    seen: list[list[str]] = []

    class _Result:
        stdout = "a.py\n\nb.py\n"

    def fake_run(cmd: list[str], **kwargs: object) -> _Result:
        seen.append(cmd)
        assert kwargs["cwd"] is not None
        return _Result()

    monkeypatch.setattr(gvb.subprocess, "run", fake_run)
    assert gvb.changed_files(_truth()) == ("a.py", "b.py")
    assert seen
    assert seen[0][:3] == ["git", "diff", "base...head"]


def test_reconstruct_findings_without_a_list() -> None:
    """A row whose findings field is missing/not a list yields no findings."""
    assert gvb.reconstruct_findings(_row(findings="not-a-list")) == []


def test_load_results_skips_blank_lines(tmp_path: Path) -> None:
    """Blank lines in a JSONL corpus are ignored."""
    path = tmp_path / "results.jsonl"
    path.write_text("\n" + json.dumps(_row()) + "\n\n", encoding="utf-8")
    assert len(gvb.load_results(path, {900: _truth()})) == 1


def test_collect_fixture_evidence_uses_worktree_and_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The helper runs collect_evidence in the fixture worktree with repo tooling."""
    seen: dict[str, object] = {}
    tree = tmp_path / "tree"
    tree.mkdir()

    @contextlib.contextmanager
    def fake_worktree(ref: str, repo_root: Path) -> Iterator[Path]:
        seen["ref"] = ref
        seen["repo"] = repo_root
        yield tree

    def fake_collect(tree_path: Path, files: tuple[str, ...], **kwargs: object) -> Evidence:
        seen["tree"] = tree_path
        seen["files"] = files
        seen["kwargs"] = kwargs
        return _evidence("ran_clean")

    monkeypatch.setattr(gvb, "worktree_at", fake_worktree)
    monkeypatch.setattr(gvb, "changed_files", lambda _truth: ("a.py",))
    monkeypatch.setattr(gvb, "collect_evidence", fake_collect)
    evidence = gvb.collect_fixture_evidence(_truth(), tmp_path, timeout_s=12.0, max_test_files=3)
    assert evidence.status == "ran_clean"
    assert seen["tree"] == tree
    assert seen["ref"] == "head"
    kwargs = seen["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["toolchain_root"] == tmp_path
    assert kwargs["source_root"] == "src"
    config = kwargs["config"]
    assert config.timeout_s == 12.0  # type: ignore[union-attr]
    assert config.max_test_files == 3  # type: ignore[union-attr]


def _write_fixture(directory: Path) -> None:
    """Write one minimal curated fixture YAML."""
    payload = {
        "pr": 900,
        "base": "base",
        "head": "head",
        "findings": [
            {
                "id": "gt-1",
                "file": "a.py",
                "lines": [1, 2],
                "severity": "major",
                "category": "logic",
                "summary": "real bug",
                "source": "human",
            }
        ],
    }
    (directory / "pr-900.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")


def test_run_benchmark_evaluates_fixtures_and_error_path(tmp_path: Path) -> None:
    """run_benchmark records both evidence success and evidence failure."""
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    _write_fixture(fixtures)
    results = tmp_path / "results.jsonl"
    results.write_text(json.dumps(_row()) + "\n" + json.dumps(_row(run=1)) + "\n")
    calls = {"n": 0}

    def fake_collect(*_args: object, **_kwargs: object) -> Evidence:
        calls["n"] += 1
        if calls["n"] == 1:
            return _evidence("ran_failed")
        _msg = "boom"
        raise RuntimeError(_msg)

    old_collect = gvb.collect_fixture_evidence
    gvb.collect_fixture_evidence = fake_collect  # type: ignore[assignment]
    try:
        payload = gvb.run_benchmark(
            fixtures_dir=fixtures,
            results_path=results,
            repo_root=tmp_path,
            selected_prs={900},
            timeout_s=5.0,
            max_test_files=2,
        )
        failed = gvb.run_benchmark(
            fixtures_dir=fixtures,
            results_path=results,
            repo_root=tmp_path,
            selected_prs=None,
            timeout_s=5.0,
            max_test_files=2,
        )
    finally:
        gvb.collect_fixture_evidence = old_collect
    assert payload["summary"]["rows"] == 2  # type: ignore[index]
    assert len(payload["fixtures"]) == 1  # type: ignore[arg-type]
    assert failed["summary"]["rows"] == 2  # type: ignore[index]
    assert any(
        fixture["status"] == "could_not_run"
        for fixture in failed["fixtures"]  # type: ignore[union-attr]
    )


def test_run_benchmark_refuses_no_fixtures_and_no_rows(tmp_path: Path) -> None:
    """Empty selections fail loudly instead of reporting a vacuous result."""
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    results = tmp_path / "results.jsonl"
    results.write_text("", encoding="utf-8")
    with pytest.raises(ValueError, match="no ground-truth fixtures"):
        gvb.run_benchmark(
            fixtures_dir=fixtures,
            results_path=results,
            repo_root=tmp_path,
            selected_prs=None,
            timeout_s=5.0,
            max_test_files=2,
        )
    _write_fixture(fixtures)
    with pytest.raises(ValueError, match="no recorded scored rows"):
        gvb.run_benchmark(
            fixtures_dir=fixtures,
            results_path=results,
            repo_root=tmp_path,
            selected_prs=None,
            timeout_s=5.0,
            max_test_files=2,
        )


def test_print_summary_and_main_write_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The CLI writes the JSON artifact and prints the compact before/after table."""
    payload = {
        "summary": {
            "rows": 1,
            "ground_truth_entries": 1,
            "before": {"recall": 1.0, "precision": 1.0, "noise": 0, "matched": 1},
            "after": {"recall": 1.0, "precision": 1.0, "noise": 0, "matched": 1},
            "evidence_kinds": {"static": 1},
            "changed_rows": [],
        }
    }
    gvb.print_summary(payload)
    out = capsys.readouterr().out
    assert "before" in out
    assert "evidence kinds" in out

    out_path = tmp_path / "out.json"
    monkeypatch.setattr(gvb, "run_benchmark", lambda **_kwargs: payload)
    monkeypatch.setattr(
        gvb.sys,
        "argv",
        ["guardian_verifier_bench.py", "--out", str(out_path), "--pr", "900"],
    )
    assert asyncio.run(gvb.main()) == 0
    assert json.loads(out_path.read_text(encoding="utf-8")) == payload
