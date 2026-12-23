"""Measure execution evidence on curated Guardian fixtures (#786).

This is the offline, deterministic half of the benchmark requested by #786. It
replays the **recorded** reviews in ``benchmarks/guardian/results.jsonl``,
collects real execution evidence at each fixture's reviewed commit, applies the
evidence-gated annotation to the same findings, and reports precision / recall /
noise before and after. No model call is made, so the run is reproducible with
no API keys.

The live half — re-judging frozen finder passes with the execution evidence in
the skeptic prompt — is a skeptic arm like ``guardian_replay_skeptic.py`` and
needs a provider call per finding; it is deliberately not pretended here. The
README beside the generated rows states that limitation explicitly.

Usage:
    uv run python scripts/guardian_verifier_bench.py
    uv run python scripts/guardian_verifier_bench.py --pr 140 --pr 141
"""

import argparse
import asyncio
import json
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import structlog

import cgis
from cgis.guardian.bench import (
    BenchScore,
    GroundTruth,
    load_ground_truth,
    match_findings,
    score,
)
from cgis.guardian.evidence import (
    Evidence,
    VerifierConfig,
    annotate_findings,
    collect_evidence,
)
from cgis.guardian.findings import Finding
from cgis.guardian.sandbox import SandboxLimits
from cgis.guardian.skeptic import visible_findings

sys.path.insert(0, str(Path(__file__).resolve().parent))

from guardian_replay_skeptic import worktree_at

log = structlog.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FIXTURE_DIR = _REPO_ROOT / "benchmarks" / "guardian"
_DEFAULT_OUT = _FIXTURE_DIR / "experiments" / "786-execution-verifier" / "offline-results.json"


def _git(*args: str, cwd: Path = _REPO_ROOT) -> str:
    """Run one git command, returning stdout."""
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout


def changed_files(truth: GroundTruth) -> tuple[str, ...]:
    """Repository-relative files changed in the fixture's reviewed range."""
    output = _git("diff", f"{truth.base}...{truth.head}", "--name-only")
    return tuple(line for line in output.splitlines() if line.strip())


def load_results(
    results_path: Path,
    truths: dict[int, GroundTruth],
) -> list[dict[str, object]]:
    """Read scored result rows that carry findings for selected fixtures."""
    rows: list[dict[str, object]] = []
    for line in results_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if "error" in row or not isinstance(row.get("findings"), list):
            continue
        if row.get("pr") not in truths:
            continue
        rows.append(row)
    return rows


def reconstruct_findings(row: dict[str, object]) -> list[Finding]:
    """Rebuild the recorded findings of one benchmark row."""
    raw_findings = row.get("findings")
    if not isinstance(raw_findings, list):
        return []
    findings: list[Finding] = []
    for item in raw_findings:
        try:
            findings.append(Finding.model_validate(item))
        except Exception:
            log.warning("Skipping malformed recorded finding.", pr=row.get("pr"))
    return findings


def score_findings(findings: list[Finding], truth: GroundTruth) -> BenchScore:
    """Score the visible part of a finding list against one fixture."""
    return score(match_findings(visible_findings(findings), truth), truth)


def _score_dict(bench_score: BenchScore) -> dict[str, object]:
    """JSON-safe view of a BenchScore."""
    return {
        "recall": bench_score.recall,
        "precision": bench_score.precision,
        "noise": bench_score.noise,
        "ambiguous_hits": bench_score.ambiguous_hits,
        "missed": list(bench_score.missed),
    }


def evaluate_row(
    row: dict[str, object], truth: GroundTruth, evidence: Evidence
) -> dict[str, object]:
    """Score one recorded review before and after execution-evidence annotation."""
    findings = reconstruct_findings(row)
    annotated = annotate_findings(findings, evidence)
    before = score_findings(findings, truth)
    after = score_findings(annotated, truth)
    kinds = Counter(f.evidence_kind or "none" for f in annotated)
    return {
        "pr": row.get("pr"),
        "run": row.get("run"),
        "model": row.get("model"),
        "skeptic_model": row.get("skeptic_model"),
        "findings": len(findings),
        "visible": len(visible_findings(findings)),
        "before": _score_dict(before),
        "after": _score_dict(after),
        "evidence_kinds": dict(sorted(kinds.items())),
        "confidence_raised": sum(
            1
            for old, new in zip(findings, annotated, strict=True)
            if new.confidence != old.confidence
        ),
    }


def summarize_rows(
    rows: list[dict[str, object]], truths: dict[int, GroundTruth]
) -> dict[str, object]:
    """Aggregate before/after metrics over evaluated rows."""
    if not rows:
        _msg = "no benchmark rows were evaluated; refusing to report an empty comparison"
        raise ValueError(_msg)

    def total(section: str, field: str) -> float:
        return sum(float(row[section][field]) for row in rows)  # type: ignore[index]

    def mean(section: str, field: str) -> float:
        return total(section, field) / len(rows)

    matched = {
        "before": sum(
            len(truths[row["pr"]].findings) - len(row["before"]["missed"])  # type: ignore[index]
            for row in rows
        ),
        "after": sum(
            len(truths[row["pr"]].findings) - len(row["after"]["missed"])  # type: ignore[index]
            for row in rows
        ),
    }
    gt_total = sum(len(truths[row["pr"]].findings) for row in rows)  # type: ignore[index]
    kind_counts: Counter[str] = Counter()
    for row in rows:
        kind_counts.update(dict(row["evidence_kinds"]))  # type: ignore[arg-type]
    changed_rows = [
        {"pr": row["pr"], "run": row["run"]} for row in rows if row["before"] != row["after"]
    ]
    summary: dict[str, object] = {
        "rows": len(rows),
        "ground_truth_entries": gt_total,
        "changed_rows": changed_rows,
        "evidence_kinds": dict(sorted(kind_counts.items())),
        "confidence_raised": sum(int(row["confidence_raised"]) for row in rows),  # type: ignore[arg-type]
    }
    for arm in ("before", "after"):
        denom = matched[arm] + total(arm, "noise") + total(arm, "ambiguous_hits")
        summary[arm] = {
            "recall": matched[arm] / gt_total if gt_total else 1.0,
            "precision": matched[arm] / denom if denom else 1.0,
            "noise": int(total(arm, "noise")),
            "ambiguous_hits": int(total(arm, "ambiguous_hits")),
            "matched": matched[arm],
            "mean_recall": mean(arm, "recall"),
            "mean_precision": mean(arm, "precision"),
            "mean_noise": mean(arm, "noise"),
        }
    return summary


def collect_fixture_evidence(
    truth: GroundTruth,
    repo_root: Path,
    *,
    timeout_s: float,
    max_test_files: int,
) -> Evidence:
    """Collect real execution evidence in a worktree at the reviewed commit."""
    files = changed_files(truth)
    with worktree_at(truth.head, repo_root) as tree:
        config = VerifierConfig(
            timeout_s=timeout_s,
            max_test_files=max_test_files,
            limits=SandboxLimits(
                timeout_s=timeout_s,
                cpu_s=max(int(timeout_s), 1),
                memory_mb=1536,
                disk_mb=512,
            ),
        )
        return collect_evidence(
            tree,
            files,
            config=config,
            source_root="src",
            toolchain_root=repo_root,
        )


def fixture_record(truth: GroundTruth, evidence: Evidence) -> dict[str, object]:
    """JSON-safe record of one fixture's verifier outcome."""
    return {
        "pr": truth.pr,
        "head": truth.head,
        "base": truth.base,
        "status": evidence.status,
        "reason": evidence.reason,
        "environment": (
            {
                "backend": evidence.environment.backend,
                "identity": evidence.environment.identity,
                "checks": list(evidence.environment.checks),
            }
            if evidence.environment is not None
            else None
        ),
        "commands": [
            {
                "kind": record.kind,
                "outcome": record.outcome,
                "exit_code": record.exit_code,
                "duration_s": record.duration_s,
                "truncated": record.truncated,
                "command": record.command,
                "reason": record.reason,
                "files": len(record.files),
            }
            for record in evidence.results
        ],
    }


def run_benchmark(
    *,
    fixtures_dir: Path,
    results_path: Path,
    repo_root: Path,
    selected_prs: set[int] | None,
    timeout_s: float,
    max_test_files: int,
) -> dict[str, object]:
    """Collect evidence per fixture and compare recorded scores before/after."""
    fixture_paths = sorted(fixtures_dir.glob("pr-*.yaml"))
    truths_list = [load_ground_truth(path) for path in fixture_paths]
    if selected_prs:
        truths_list = [truth for truth in truths_list if truth.pr in selected_prs]
    truths = {truth.pr: truth for truth in truths_list}
    if not truths:
        _msg = "no ground-truth fixtures selected"
        raise ValueError(_msg)
    rows = load_results(results_path, truths)
    if not rows:
        _msg = f"no recorded scored rows in {results_path} for selected fixtures"
        raise ValueError(_msg)
    rows_by_pr: dict[int, list[dict[str, object]]] = {}
    for row in rows:
        rows_by_pr.setdefault(int(row["pr"]), []).append(row)

    fixtures: list[dict[str, object]] = []
    evaluated: list[dict[str, object]] = []
    for truth in truths_list:
        if truth.pr not in rows_by_pr:
            continue
        log.info("Collecting execution evidence.", pr=truth.pr, head=truth.head[:10])
        try:
            evidence = collect_fixture_evidence(
                truth,
                repo_root,
                timeout_s=timeout_s,
                max_test_files=max_test_files,
            )
        except Exception as exc:
            log.warning("Fixture evidence failed.", pr=truth.pr, error=str(exc))
            evidence = Evidence(status="could_not_run", reason=f"fixture evidence failed: {exc}")
        fixtures.append(fixture_record(truth, evidence))
        evaluated.extend(evaluate_row(row, truth, evidence) for row in rows_by_pr[truth.pr])

    summary = summarize_rows(evaluated, truths)
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "fixtures": fixtures,
        "rows": evaluated,
        "summary": summary,
    }


def _print_summary(payload: dict[str, object]) -> None:
    """Print the compact before/after table."""
    summary = payload["summary"]
    assert isinstance(summary, dict)
    before = summary["before"]
    after = summary["after"]
    assert isinstance(before, dict)
    assert isinstance(after, dict)
    print(f"rows: {summary['rows']}  ground truth: {summary['ground_truth_entries']}")
    print(f"{'':8} {'recall':>8} {'precision':>10} {'noise':>7} {'matched':>8}")
    for name, arm in (("before", before), ("after", after)):
        print(
            f"{name:8} {arm['recall']:8.4f} {arm['precision']:10.4f} "
            f"{arm['noise']:7d} {arm['matched']:8d}"
        )
    print(f"evidence kinds: {summary['evidence_kinds']}")
    print(f"changed rows: {summary['changed_rows']}")


async def main() -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures-dir", type=Path, default=_FIXTURE_DIR)
    parser.add_argument("--results", type=Path, default=_FIXTURE_DIR / "results.jsonl")
    parser.add_argument("--repo-root", type=Path, default=_REPO_ROOT)
    parser.add_argument("--pr", type=int, action="append", default=None)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--max-test-files", type=int, default=5)
    parser.add_argument("--out", type=Path, default=_DEFAULT_OUT)
    args = parser.parse_args()

    payload = await asyncio.to_thread(
        run_benchmark,
        fixtures_dir=args.fixtures_dir,
        results_path=args.results,
        repo_root=args.repo_root.resolve(),
        selected_prs=set(args.pr) if args.pr else None,
        timeout_s=args.timeout,
        max_test_files=args.max_test_files,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    _print_summary(payload)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    cgis.log_to_stderr()
    raise SystemExit(asyncio.run(main()))
