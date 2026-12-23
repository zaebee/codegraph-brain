"""Tests for the offline execution-verifier benchmark (#786)."""

import json
import sys
from pathlib import Path

import pytest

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
