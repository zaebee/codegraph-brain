"""Sandboxed execution evidence and evidence-gated findings (#401, #786).

The skeptic refutes a finding only on "concrete evidence that it is wrong".
This suite pins the verifier seam that supplies that evidence: trusted command
configuration, disposable-sandbox delegation, distinct outcomes where a failed
verifier is never "clean", security filtering of paths/commands, evidence-gated
finding annotation, and the prompt/report contracts around each outcome.
"""

import asyncio
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from cgis.core.models import Edge, EdgeType, Node, NodeType
from cgis.core.paths import is_test_path
from cgis.guardian.evidence import (
    EVIDENCE_CONFIDENCE_BONUS,
    EVIDENCE_FLAG,
    EVIDENCE_TIMEOUT_S,
    FULL_SUITE_FLAG,
    MAX_EVIDENCE_CHARS,
    REPRO_COMMAND_FLAG,
    TIMEOUT_FLAG,
    CommandEvidence,
    EnvironmentIdentity,
    Evidence,
    TrustedCommand,
    VerifierConfig,
    aggregate_outcome,
    annotate_findings,
    apply_evidence,
    collect_evidence,
    evidence_for,
    evidence_for_context,
    select_tests,
    verifier_config_from_env,
)
from cgis.guardian.findings import Finding, ReviewResult
from cgis.guardian.render import render_finding, render_report
from cgis.guardian.sandbox import IsolationProof, RawRun, SandboxLimits
from cgis.guardian.skeptic import build_judgement_prompt
from cgis.query.targeted_tests import graph_test_links
from cgis.storage.sqlite_store import SQLiteStore

_FINDING = Finding(
    file="a.py",
    line=1,
    severity="major",
    category="logic",
    title="off-by-one",
    evidence="x = 1",
    problem="wrong value.",
    fix="use x = 2.",
    confidence=80,
)


def _proof(
    proven: bool = True,
    *,
    reason: str | None = None,
    identity: str = "fake-env-1",
) -> IsolationProof:
    """A fake isolation proof, proven or explicitly refused."""
    return IsolationProof(
        proven=proven,
        backend="fake-sandbox",
        identity=identity if proven else "",
        checks=("probe",) if proven else (),
        reason=reason,
    )


class _FakeSandbox:
    """Records argv/timeouts and returns scripted RawRuns."""

    def __init__(
        self,
        runs: object = None,
        *,
        proof: IsolationProof | None = None,
        error: Exception | None = None,
    ) -> None:
        """Store scripted runs (list, single RawRun, or callable) and proof."""
        self.runs = runs
        self.proof = proof or _proof()
        self.error = error
        self.calls: list[tuple[str, ...]] = []
        self.timeouts: list[float | None] = []
        self.env_limits: list[SandboxLimits] = []

    def prove(self) -> IsolationProof:
        """Return the configured proof."""
        return self.proof

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float | None = None,
        cancel: threading.Event | None = None,
    ) -> RawRun:
        """Record the call and return the next scripted result."""
        del cancel
        self.calls.append(tuple(argv))
        self.timeouts.append(timeout_s)
        if self.error is not None:
            raise self.error
        if callable(self.runs):
            return self.runs(argv)
        if self.runs is None:
            return RawRun(exit_code=0, stdout="Success: no issues", stderr="", duration_s=0.01)
        if isinstance(self.runs, list):
            if not self.runs:
                _msg = "unexpected sandbox command"
                raise AssertionError(_msg)
            return self.runs.pop(0)
        return self.runs


class _FakeFactory:
    """Context-manager factory returning one _FakeSandbox."""

    def __init__(self, sandbox: _FakeSandbox) -> None:
        """Remember the sandbox to yield."""
        self.sandbox = sandbox
        self.entered = 0
        self.limits: list[SandboxLimits] = []
        self.roots: list[Path] = []

    def __call__(self, project_root: Path, limits: SandboxLimits) -> "_FakeFactory":
        """Record factory arguments and return self as context manager."""
        self.roots.append(project_root)
        self.limits.append(limits)
        return self

    def __enter__(self) -> _FakeSandbox:
        """Enter the fake sandbox."""
        self.entered += 1
        return self.sandbox

    def __exit__(self, *_exc: object) -> None:
        """Nothing to clean up."""


def _repo(
    tmp_path: Path,
    *,
    toolchain: bool = True,
    pyproject: bool = True,
    test_files: tuple[str, ...] = (),
) -> Path:
    """A minimal repository with (optionally) a dummy venv and changed a.py."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    if pyproject:
        (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    if toolchain:
        python = tmp_path / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("#!/bin/sh\n", encoding="utf-8")
        python.chmod(0o755)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    for name in test_files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    return tmp_path


def _collect(
    repo: Path,
    changed: tuple[str, ...] = ("a.py",),
    *,
    runs: object = None,
    config: VerifierConfig | None = None,
    proof: IsolationProof | None = None,
    error: Exception | None = None,
    graph_db: Path | None = None,
    source_root: str = "src",
    cancel: threading.Event | None = None,
) -> tuple[Evidence, _FakeSandbox, _FakeFactory]:
    """Run collect_evidence against a fake sandbox and return evidence + fakes."""
    sandbox = _FakeSandbox(runs, proof=proof, error=error)
    factory = _FakeFactory(sandbox)
    evidence = collect_evidence(
        repo,
        changed,
        config=config,
        graph_db=graph_db,
        source_root=source_root,
        sandbox_factory=factory,
        cancel=cancel,
        toolchain_root=repo,
    )
    return evidence, sandbox, factory


class TestToolchainAndSelectionRefusals:
    """What the verifier refuses to claim it knows."""

    def test_a_repo_with_no_pyproject_cannot_run(self, tmp_path: Path) -> None:
        """No pyproject means no default checker command; that is absence."""
        evidence, sandbox, factory = _collect(_repo(tmp_path, pyproject=False), ("a.py",), runs=[])
        assert evidence.status == "could_not_run"
        assert "pyproject" in (evidence.reason or "")
        assert evidence.results == ()
        assert sandbox.calls == []
        assert factory.entered == 0

    def test_a_non_python_change_cannot_run(self, tmp_path: Path) -> None:
        """The default verbs are Python-only; non-Python files are not checked."""
        evidence, _sandbox, _factory = _collect(
            _repo(tmp_path), ("src/app.ts", "README.md"), runs=[]
        )
        assert evidence.status == "could_not_run"
        assert "no changed eligible file" in (evidence.reason or "")

    def test_no_changed_files_cannot_run(self, tmp_path: Path) -> None:
        """Empty input is absence, not clean."""
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), (), runs=[])
        assert evidence.status == "could_not_run"
        assert evidence.has_verdict() is False

    def test_missing_toolchain_is_distinct_could_not_run(self, tmp_path: Path) -> None:
        """A missing `.venv/bin/python` is recorded as could_not_run per command."""
        repo = _repo(tmp_path, toolchain=False)
        evidence, sandbox, factory = _collect(repo, ("a.py",), runs=[])
        assert evidence.status == "could_not_run"
        assert all(r.outcome == "could_not_run" for r in evidence.results)
        assert any("toolchain missing" in (r.reason or "") for r in evidence.results)
        assert sandbox.calls == []
        assert factory.entered == 0


class TestRunnerStartupFailures:
    """A runner that never started must not back a finding as a failing test."""

    def test_missing_pytest_module_is_could_not_run_not_test_evidence(self, tmp_path: Path) -> None:
        """`python -m pytest` exiting 1 for a missing module is setup failure."""
        repo = _repo(tmp_path, test_files=("tests/test_widget.py",))
        (repo / "widget.py").write_text("x = 1\n", encoding="utf-8")
        runs = [
            RawRun(exit_code=0, stdout="Success: no issues", duration_s=0.01),
            RawRun(exit_code=0, stdout="All checks passed!", duration_s=0.01),
            RawRun(
                exit_code=1,
                stdout="",
                stderr="/work/.venv/bin/python: No module named pytest",
                duration_s=0.01,
            ),
        ]
        evidence, _sandbox, _factory = _collect(repo, ("widget.py",), runs=runs)
        assert evidence.status == "could_not_run"
        assert evidence.results[-1].outcome == "could_not_run"
        assert "failed to start" in (evidence.results[-1].reason or "")
        annotated = annotate_findings([_FINDING], evidence)[0]
        assert annotated.evidence_kind == "static"
        assert annotated.confidence == _FINDING.confidence


class TestTrustedToolchainRoot:
    """A reviewed checkout without its own venv can use trusted tooling."""

    def test_untrusted_interpreter_target_is_refused_before_execution(self, tmp_path: Path) -> None:
        """A malicious symlink in a checkout passed as toolchain_root is refused."""
        project = _repo(tmp_path / "project", toolchain=False)
        private = tmp_path / "private"
        private.mkdir()
        target = private / "python"
        target.write_text("#!/bin/sh\n", encoding="utf-8")
        venv_bin = project / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").symlink_to(target)
        evidence = collect_evidence(project, ("a.py",), toolchain_root=project)
        assert evidence.status == "could_not_run"
        assert "outside approved trees" in (evidence.reason or "")

    def test_omitted_toolchain_root_is_not_trusted(self, tmp_path: Path) -> None:
        """The reviewed checkout's own `.venv` is not a trusted toolchain source."""
        project = _repo(tmp_path / "project", toolchain=True)
        sandbox = _FakeSandbox([])
        factory = _FakeFactory(sandbox)
        evidence = collect_evidence(project, ("a.py",), sandbox_factory=factory)
        assert evidence.status == "could_not_run"
        assert any(
            "trusted toolchain_root not provided" in (record.reason or "")
            for record in evidence.results
        )
        assert factory.entered == 0

    def test_toolchain_root_supplies_default_commands(self, tmp_path: Path) -> None:
        """The toolchain path may live outside the disposable workspace."""
        project = _repo(tmp_path / "project", toolchain=False)
        toolchain = tmp_path / "tooling"
        venv_python = toolchain / ".venv" / "bin" / "python"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
        clean = RawRun(exit_code=0, stdout="ok", duration_s=0.01)
        sandbox = _FakeSandbox([clean, clean])
        factory = _FakeFactory(sandbox)
        evidence = collect_evidence(
            project,
            ("a.py",),
            sandbox_factory=factory,
            toolchain_root=toolchain,
        )
        assert evidence.status == "ran_clean"
        assert len(sandbox.calls) == 2
        assert all(".venv/bin/python" in c for c in sandbox.calls)


class TestPathsAndCommandsAreConfined:
    """Changed paths come from PR data; commands come from trusted config only."""

    @pytest.mark.parametrize(
        "path", ["/etc/passwd", "../outside.py", "src/../../escape.py", "C:\\windows\\a.py"]
    )
    def test_a_path_outside_the_repo_is_dropped(self, tmp_path: Path, path: str) -> None:
        """Traversal paths never reach argv; nothing survives means could_not_run."""
        evidence, sandbox, _factory = _collect(_repo(tmp_path), (path,), runs=[])
        assert evidence.status == "could_not_run"
        assert sandbox.calls == []

    @pytest.mark.parametrize("name", ["-dash.py", "--config=evil.py", "sub/-x.py"])
    def test_a_path_component_starting_with_a_dash_is_dropped(
        self, tmp_path: Path, name: str
    ) -> None:
        """A legal filename that looks like an option is dropped before argv."""
        repo = _repo(tmp_path)
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x = 1\n", encoding="utf-8")
        evidence, sandbox, _factory = _collect(repo, (name,), runs=[])
        assert evidence.status == "could_not_run"
        assert sandbox.calls == []

    def test_default_commands_have_terminators_and_valid_paths(self, tmp_path: Path) -> None:
        """Every default checker command carries `--` and the confined path."""
        repo = _repo(tmp_path)
        clean = RawRun(exit_code=0, stdout="Success: no issues", duration_s=0.1)
        evidence, sandbox, _factory = _collect(repo, ("a.py",), runs=[clean, clean])
        assert evidence.status == "ran_clean"
        assert len(sandbox.calls) == 2
        assert all("pyrefly" in " ".join(c) or "ruff" in " ".join(c) for c in sandbox.calls)
        assert all(" -- " in f" {' '.join(c)} " for c in sandbox.calls)
        assert all("a.py" in c for c in sandbox.calls)

    def test_an_untrusted_command_is_rejected_by_config_validation(self) -> None:
        """Arbitrary executables are refused at config construction."""
        command = TrustedCommand(kind="test", argv=("evil-binary", "--go"))
        allowlist = frozenset({"python3"})
        with pytest.raises(ValidationError, match="trusted allowlist"):
            VerifierConfig(commands=(command,), allowed_executables=allowlist)

    def test_a_malicious_repro_environment_value_is_refused_safely(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shell command from env is not allowlisted; the review degrades, not crashes."""
        monkeypatch.setenv(REPRO_COMMAND_FLAG, "/bin/sh -c id")

        class _Collector:
            project_root = _repo(tmp_path)

            def get_changed_source_files(self) -> list[str]:
                return ["a.py"]

        evidence = asyncio.run(
            evidence_for(
                _Collector(),
                {EVIDENCE_FLAG: "1", REPRO_COMMAND_FLAG: "/bin/sh -c id"},
                sandbox_factory=_FakeFactory(_FakeSandbox()),
            )
        )
        assert evidence is not None
        assert evidence.status == "could_not_run"
        assert "configuration refused" in (evidence.reason or "")


class TestOutcomesAndRecordedEvidence:
    """Every outcome is distinct and every command record carries its evidence."""

    def test_clean_run_records_command_exit_duration_and_environment(self, tmp_path: Path) -> None:
        """The verifier interface records everything a reader needs to re-run it."""
        repo = _repo(tmp_path)
        clean = RawRun(exit_code=0, stdout="All checks passed!", stderr="", duration_s=0.25)
        evidence, _sandbox, _factory = _collect(repo, runs=[clean, clean])
        assert evidence.status == "ran_clean"
        record = evidence.results[0]
        assert record.command
        assert record.exit_code == 0
        assert record.duration_s == 0.25
        assert record.truncated is False
        assert record.outcome == "ran_clean"
        assert evidence.environment is not None
        assert evidence.environment.identity == "fake-env-1"
        rendered = evidence.render()
        assert record.command in rendered
        assert "ran_clean" in rendered
        assert "fake-env-1" in rendered

    def test_failed_checker_output_is_kept_as_a_verdict(self, tmp_path: Path) -> None:
        """Exit 1 with stdout diagnostics is ran_failed, not a startup failure."""
        raw = RawRun(
            exit_code=1,
            stdout="a.py:1: error: Incompatible types",
            stderr="",
            duration_s=0.2,
        )
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert evidence.status == "ran_failed"
        assert "Incompatible types" in evidence.output
        assert evidence.results[0].outcome == "ran_failed"
        assert evidence.has_verdict()

    def test_exit_one_with_empty_stdout_is_could_not_run(self, tmp_path: Path) -> None:
        """Measured on pyrefly: fatal config errors exit 1 with stderr only."""
        raw = RawRun(exit_code=1, stdout="", stderr="Fatal configuration error")
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert evidence.status == "could_not_run"
        assert not evidence.has_verdict()

    def test_exit_two_is_could_not_run(self, tmp_path: Path) -> None:
        """A launcher/tool crash is absence, not a failing checker verdict."""
        raw = RawRun(exit_code=2, stdout="", stderr="error: Failed to spawn `pyrefly`")
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert evidence.status == "could_not_run"

    def test_timeout_is_distinct_and_never_clean(self, tmp_path: Path) -> None:
        """Timed-out commands carry no exit code and render as absence."""
        raw = RawRun(exit_code=None, timed_out=True, duration_s=0.4)
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert evidence.status == "timeout"
        assert evidence.results[0].outcome == "timeout"
        assert evidence.results[0].exit_code is None
        assert "timeout" in evidence.render()
        assert "not a clean result" in evidence.render()
        assert evidence.has_verdict() is False

    def test_cancelled_is_distinct_and_never_clean(self, tmp_path: Path) -> None:
        """Cancellation is tracked separately from timeout and could_not_run."""
        raw = RawRun(exit_code=None, cancelled=True)
        evidence, sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert evidence.status == "cancelled"
        assert evidence.results[0].outcome == "cancelled"
        assert "cancelled" in evidence.render()
        assert "not a clean result" in evidence.render()
        assert len(sandbox.calls) == 2
        # A pre-set cancel event prevents even invoking the sandbox.
        cancel = threading.Event()
        cancel.set()
        pre, pre_sandbox, _factory = _collect(_repo(tmp_path / "pre"), runs=[], cancel=cancel)
        assert pre.status == "cancelled"
        assert pre_sandbox.calls == []
        assert len(pre.results) == 2
        assert all(r.outcome == "cancelled" for r in pre.results)

    def test_all_five_outcomes_aggregate_with_non_clean_precedence(self) -> None:
        """cancelled > timeout > could_not_run > ran_failed > ran_clean."""

        def rec(outcome: str) -> CommandEvidence:
            return CommandEvidence(
                ref="r",
                kind="test",
                argv=("x",),
                command="x",
                outcome=outcome,  # type: ignore[arg-type]
            )

        assert aggregate_outcome([rec("ran_clean"), rec("ran_failed")]) == "ran_failed"
        assert aggregate_outcome([rec("ran_failed"), rec("could_not_run")]) == "could_not_run"
        assert aggregate_outcome([rec("could_not_run"), rec("timeout")]) == "timeout"
        assert aggregate_outcome([rec("timeout"), rec("cancelled")]) == "cancelled"
        assert aggregate_outcome([rec("ran_clean")]) == "ran_clean"
        assert aggregate_outcome([]) == "could_not_run"

    def test_isolation_not_proven_returns_could_not_run_without_commands(
        self, tmp_path: Path
    ) -> None:
        """A verifier runs only when isolation is proven; otherwise it says so."""
        evidence, sandbox, factory = _collect(
            _repo(tmp_path),
            runs=[],
            proof=_proof(False, reason="unshare unavailable"),
        )
        assert factory.entered == 1
        assert sandbox.calls == []
        assert evidence.status == "could_not_run"
        assert "isolation not proven" in (evidence.reason or "")
        assert evidence.environment is not None
        assert evidence.environment.backend == "fake-sandbox"

    def test_a_sandbox_exception_is_could_not_run_not_crash(self, tmp_path: Path) -> None:
        """An environment failure must not take down the review."""
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=None, error=OSError("boom"))
        assert evidence.status == "could_not_run"
        assert "sandbox unavailable" in (evidence.reason or "")

    def test_aggregate_resource_limit_is_could_not_run(self, tmp_path: Path) -> None:
        """A tree memory/process kill is absence of evidence, not a verdict."""
        raw = RawRun(exit_code=None, error="aggregate memory limit exceeded")
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert evidence.status == "could_not_run"
        assert any(
            "aggregate memory limit exceeded" in (record.reason or "")
            for record in evidence.results
        )

    def test_output_truncation_is_marked(self, tmp_path: Path) -> None:
        """Truncated output is marked, never silently presented as the whole verdict."""
        huge = "e" * 40_000
        raw = RawRun(exit_code=1, stdout=huge, duration_s=0.1)
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), runs=[raw, raw])
        assert any(r.truncated for r in evidence.results)
        rendered = evidence.render()
        assert "truncated" in rendered.lower()
        assert len(rendered) < len(huge)

        legacy = Evidence(commands=("check a.py",), output=huge)
        assert "truncated" in legacy.render().lower()

    def test_one_shared_timeout_budget_for_all_commands(self, tmp_path: Path) -> None:
        """The budget declines after each command instead of restarting per command."""
        clean = RawRun(exit_code=0, stdout="ok", duration_s=0.01)
        _evidence, sandbox, _factory = _collect(_repo(tmp_path), runs=[clean, clean])
        assert len(sandbox.timeouts) == 2
        first, second = sandbox.timeouts
        assert first is not None
        assert second is not None
        assert 0 < second <= first <= EVIDENCE_TIMEOUT_S

    def test_custom_repro_command_is_run_and_recorded(self, tmp_path: Path) -> None:
        """An explicit repro command from trusted config is allowlisted and run."""
        config = VerifierConfig(
            commands=(
                TrustedCommand(
                    kind="repro",
                    argv=("/usr/bin/python3", "-c", "raise SystemExit(1)"),
                ),
            ),
        )
        raw = RawRun(exit_code=1, stdout="reproduced", stderr="", duration_s=0.1)
        evidence, sandbox, _factory = _collect(_repo(tmp_path), runs=[raw], config=config)
        assert sandbox.calls[0][0] == "/usr/bin/python3"
        assert evidence.status == "ran_failed"
        assert evidence.results[0].kind == "repro"

    def test_full_suite_is_opt_in_and_runs_without_selected_tests(self, tmp_path: Path) -> None:
        """Default selection is targeted; full suite needs the explicit opt-in."""
        repo = _repo(tmp_path, test_files=("tests/test_widget.py",))
        (repo / "widget.py").write_text("x = 1\n", encoding="utf-8")
        raw = RawRun(exit_code=0, stdout="ok")
        default_config = VerifierConfig()
        evidence, sandbox, _factory = _collect(
            repo, ("widget.py",), runs=[raw, raw, raw], config=default_config
        )
        assert any("tests/test_widget.py" in c for c in sandbox.calls)
        assert evidence.status == "ran_clean"

        full_config = VerifierConfig(full_suite=True)
        evidence_full, sandbox_full, _factory = _collect(
            repo, ("widget.py",), runs=[raw, raw, raw], config=full_config
        )
        test_call = next(c for c in sandbox_full.calls if "pytest" in c)
        assert "tests/test_widget.py" not in test_call
        assert "--" not in test_call or test_call[-1] == "-q"
        assert evidence_full.status == "ran_clean"
        assert all("--" in c or "pytest" in c for c in sandbox_full.calls)

    def test_env_config_parses_full_suite_timeout_and_repro(self) -> None:
        """Trusted operator env is parsed into config; bad values degrade safely."""
        config = verifier_config_from_env(
            {
                FULL_SUITE_FLAG: "1",
                TIMEOUT_FLAG: "5",
                REPRO_COMMAND_FLAG: "python3 -c 'print(1)'",
            }
        )
        assert config.full_suite is True
        assert config.timeout_s == 5.0
        assert config.repro_command == ("python3", "-c", "print(1)")
        default = verifier_config_from_env({TIMEOUT_FLAG: "nope"})
        assert default.timeout_s == float(EVIDENCE_TIMEOUT_S)
        assert default.full_suite is False


class TestEvidenceForFlag:
    """The optional stage is off unless explicitly enabled."""

    @pytest.mark.asyncio
    async def test_absent_flag_yields_none(self, tmp_path: Path) -> None:
        """Default behaviour is unchanged: no stage, no evidence."""
        assert await evidence_for(_Collector(tmp_path), {}) is None

    @pytest.mark.parametrize("value", ["", "0", "true", "yes", " ", "on"])
    @pytest.mark.asyncio
    async def test_only_the_literal_1_enables_it(self, tmp_path: Path, value: str) -> None:
        """A near-miss must not half-enable it."""
        assert await evidence_for(_Collector(tmp_path), {EVIDENCE_FLAG: value}) is None

    @pytest.mark.asyncio
    async def test_flag_on_reaches_the_collector_and_returns_evidence(self, tmp_path: Path) -> None:
        """With the flag on, even a could_not_run is Evidence, not None."""
        repo = _repo(tmp_path, toolchain=False)
        factory = _FakeFactory(_FakeSandbox())
        evidence = await evidence_for(
            _Collector(repo), {EVIDENCE_FLAG: "1"}, sandbox_factory=factory
        )
        assert evidence is not None
        assert evidence.status == "could_not_run"

    @pytest.mark.asyncio
    async def test_flag_on_runs_with_fake_sandbox(self, tmp_path: Path) -> None:
        """The async seam delegates to the verifier and returns structured evidence."""
        clean = RawRun(exit_code=0, stdout="Success", duration_s=0.01)
        repo = _repo(tmp_path)
        evidence = await evidence_for(
            _Collector(repo),
            {EVIDENCE_FLAG: "1"},
            sandbox_factory=_FakeFactory(_FakeSandbox([clean, clean])),
            toolchain_root=repo,
        )
        assert evidence is not None
        assert evidence.status == "ran_clean"
        assert any("pyrefly" in c for c in evidence.commands)


class _Collector:
    """Minimal SourceCollector stand-in for `evidence_for`."""

    def __init__(self, project_root: Path, changed: tuple[str, ...] = ("a.py",)) -> None:
        """Set root and changed-file list."""
        self.project_root = project_root
        self._changed = changed

    def get_changed_source_files(self) -> list[str]:
        """Return the configured changed files."""
        return list(self._changed)


class TestTestSelection:
    """Test selection follows changed files and the import graph first."""

    def test_changed_test_file_is_selected(self, tmp_path: Path) -> None:
        """A changed test file is run directly."""
        repo = _repo(tmp_path, test_files=("tests/test_a.py",))
        selection = select_tests(
            repo,
            ["tests/test_a.py"],
            graph_db=None,
            source_root="src",
            full_suite=False,
            max_test_files=10,
        )
        assert selection.files == ("tests/test_a.py",)
        assert selection.reason == "changed-tests"

    def test_name_and_import_scan_selects_linked_tests(self, tmp_path: Path) -> None:
        """Without a graph, a test whose name/import mentions the module is selected."""
        repo = tmp_path
        (repo / "src").mkdir()
        (repo / "src/foo.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests/test_foo.py").write_text(
            "from src.foo import f\n\ndef test_f():\n    assert f() == 1\n",
            encoding="utf-8",
        )
        (repo / "tests/test_unrelated.py").write_text(
            "def test_x():\n    assert True\n", encoding="utf-8"
        )
        selection = select_tests(
            repo,
            ["src/foo.py"],
            graph_db=None,
            source_root="src",
            full_suite=False,
            max_test_files=10,
        )
        assert "tests/test_foo.py" in selection.files
        assert "tests/test_unrelated.py" not in selection.files
        assert "src/foo.py" in selection.covered_files
        assert selection.reason == "name-match"

    def test_graph_edges_select_importing_tests(self, tmp_path: Path) -> None:
        """A graph.db edge from a test node to a changed node drives selection."""
        repo = _repo(tmp_path)
        db = tmp_path / "graph.db"
        source = Node(
            id="app.f",
            type=NodeType.FUNCTION,
            name="f",
            file_path="a.py",
            start_line=1,
            end_line=2,
        )
        test = Node(
            id="tests.test_app.test_f",
            type=NodeType.FUNCTION,
            name="test_f",
            file_path="tests/test_app.py",
            start_line=1,
            end_line=2,
            is_test=True,
        )
        edge = Edge(
            id="e1",
            source=test.id,
            target=source.id,
            type=EdgeType.IMPORTS,
        )
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests/test_app.py").write_text(
            "def test_f():\n    assert True\n", encoding="utf-8"
        )
        with SQLiteStore(str(db)) as store:
            store.save_graph([source, test], [edge])
        selection = select_tests(
            repo,
            ["a.py"],
            graph_db=db,
            source_root="",
            full_suite=False,
            max_test_files=10,
        )
        assert selection.files == ("tests/test_app.py",)
        assert selection.reason == "import-graph"
        assert "a.py" in selection.covered_files

    def test_no_targeted_tests_is_none_and_full_suite_is_explicit(self, tmp_path: Path) -> None:
        """No matching test is a distinct selection reason, not a full run."""
        repo = _repo(tmp_path)
        none = select_tests(
            repo,
            ["a.py"],
            graph_db=None,
            source_root="src",
            full_suite=False,
            max_test_files=10,
        )
        assert none.reason == "none"
        assert none.files == ()
        full = select_tests(
            repo,
            ["a.py"],
            graph_db=None,
            source_root="src",
            full_suite=True,
            max_test_files=10,
        )
        assert full.reason == "full-suite"
        assert full.files == ()
        assert full.covered_files == ("a.py",)

    def test_dashed_test_path_is_filtered_before_pytest(self, tmp_path: Path) -> None:
        """A discovered test path beginning with `-` is dropped, not passed as an option."""
        repo = tmp_path
        (repo / "src").mkdir()
        (repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        dashed = repo / "--ignore=tests"
        dashed.mkdir()
        (dashed / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
        selection = select_tests(
            repo,
            ["src/a.py"],
            graph_db=None,
            source_root="",
            full_suite=False,
            max_test_files=10,
        )
        assert selection.files == ()
        assert selection.reason == "none"

    def test_fallback_never_reads_symlink_to_host_or_past_the_limit(self, tmp_path: Path) -> None:
        """Test discovery from PR data is confined to regular files and bounded."""
        repo = _repo(tmp_path, test_files=())
        (repo / "src").mkdir()
        (repo / "src" / "widget.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_zero.py").symlink_to("/dev/zero")
        (repo / "tests" / "test_unrelated.py").write_text(
            "x" * 300_000 + "\nimport widget\n", encoding="utf-8"
        )
        selection = select_tests(
            repo,
            ["src/widget.py"],
            graph_db=None,
            source_root="",
            full_suite=False,
            max_test_files=10,
        )
        assert selection.files == ()
        assert selection.reason == "none"

    def test_graph_links_ignore_unrelated_edges_and_map_source_root(self, tmp_path: Path) -> None:
        """Only edges between a discovered test node and a changed node count."""
        repo = tmp_path
        (repo / "src" / "tests").mkdir(parents=True)
        (repo / "src/a.py").write_text("x = 1\n", encoding="utf-8")
        (repo / "src/tests/test_app.py").write_text(
            "def test_x():\n    assert True\n", encoding="utf-8"
        )
        db = repo / "graph.db"
        source = Node(
            id="app",
            type=NodeType.FUNCTION,
            name="app",
            file_path="a.py",
            start_line=1,
            end_line=2,
        )
        test = Node(
            id="tests.test_app.test_x",
            type=NodeType.FUNCTION,
            name="test_x",
            file_path="tests/test_app.py",
            start_line=1,
            end_line=2,
            is_test=True,
        )
        missing_test = Node(
            id="tests.test_other.test_y",
            type=NodeType.FUNCTION,
            name="test_y",
            file_path="tests/test_other.py",
            start_line=1,
            end_line=2,
            is_test=True,
        )
        helper = Node(
            id="helper",
            type=NodeType.FUNCTION,
            name="helper",
            file_path="a.py",
            start_line=1,
            end_line=2,
        )
        edges = [
            Edge(id="e1", source=test.id, target=source.id, type=EdgeType.IMPORTS),
            Edge(id="e2", source=missing_test.id, target=source.id, type=EdgeType.CALLS),
            Edge(id="e3", source=source.id, target=helper.id, type=EdgeType.CALLS),
            Edge(
                id="e4",
                source=helper.id,
                target=missing_test.id,
                type=EdgeType.CALLS,  # neither endpoint is changed
            ),
        ]
        with SQLiteStore(str(db)) as store:
            store.save_graph([source, test, missing_test, helper], edges)
        linked = graph_test_links(
            ("src/a.py",),
            graph_db=db,
            source_root="src",
            discovered_tests={"src/tests/test_app.py"},
        )
        assert linked == {"src/tests/test_app.py": {"src/a.py"}}
        assert (
            graph_test_links(
                ("src/a.py",),
                graph_db=db,
                source_root="src",
                discovered_tests=set(),
            )
            == {}
        )

    def test_a_corrupt_graph_db_falls_back_without_crashing(self, tmp_path: Path) -> None:
        """An unreadable graph DB is absence of graph links, not a failed review."""
        repo = _repo(tmp_path, test_files=("tests/test_widget.py",))
        (repo / "widget.py").write_text("x = 1\n", encoding="utf-8")
        bad_db = repo / "graph.db"
        bad_db.write_text("not a sqlite database", encoding="utf-8")
        selection = select_tests(
            repo,
            ["widget.py"],
            graph_db=bad_db,
            source_root="",
            full_suite=False,
            max_test_files=10,
        )
        assert selection.reason == "name-match"
        assert "tests/test_widget.py" in selection.files

    def test_targeted_selection_is_capped(self, tmp_path: Path) -> None:
        """The targeted set is bounded; the rest needs the full-suite opt-in."""
        for index in range(4):
            (tmp_path / f"test_mod_{index}.py").write_text(
                "def test_x():\n    assert True\n", encoding="utf-8"
            )
        (tmp_path / "mod.py").write_text("def x():\n    return 1\n", encoding="utf-8")
        selection = select_tests(
            tmp_path,
            ["mod.py"],
            graph_db=None,
            source_root="",
            full_suite=False,
            max_test_files=2,
        )
        assert len(selection.files) == 2


class TestMultiSourceTestAttribution:
    """One failing test command must not back findings on another source."""

    def test_failure_scope_is_per_test_target(self, tmp_path: Path) -> None:
        """Separate test targets get separate pytest commands and scopes."""
        repo = tmp_path
        (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        python = repo / ".venv" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\n", encoding="utf-8")
        (repo / "alpha.py").write_text("a = 1\n", encoding="utf-8")
        (repo / "beta.py").write_text("b = 2\n", encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_alpha.py").write_text(
            "def test_alpha():\n    assert True\n", encoding="utf-8"
        )
        (repo / "tests" / "test_beta.py").write_text(
            "def test_beta():\n    assert True\n", encoding="utf-8"
        )
        runs = [
            RawRun(exit_code=0, stdout="Success: no issues", duration_s=0.01),
            RawRun(exit_code=0, stdout="All checks passed!", duration_s=0.01),
            RawRun(exit_code=1, stdout="FAILED tests/test_alpha.py", duration_s=0.01),
            RawRun(exit_code=0, stdout="1 passed", duration_s=0.01),
        ]
        evidence, sandbox, _factory = _collect(repo, ("alpha.py", "beta.py"), runs=runs)
        assert evidence.status == "ran_failed"
        test_calls = [call for call in sandbox.calls if "pytest" in call]
        assert len(test_calls) == 2
        assert test_calls[0][-2:] == ("--", "tests/test_alpha.py")
        assert test_calls[1][-2:] == ("--", "tests/test_beta.py")
        findings = [
            _FINDING.model_copy(update={"file": "alpha.py"}),
            _FINDING.model_copy(update={"file": "beta.py"}),
        ]
        annotated = annotate_findings(findings, evidence)
        assert annotated[0].evidence_kind == "test"
        assert annotated[0].confidence == min(100, _FINDING.confidence + EVIDENCE_CONFIDENCE_BONUS)
        assert annotated[1].evidence_kind == "static"
        assert annotated[1].confidence == _FINDING.confidence
        assert annotated[1].repro_command is None


class TestEvidenceGatedFindings:
    """Findings carry evidence_kind/repro_command/evidence_ref and confidence gates."""

    def _record(self, **overrides: object) -> CommandEvidence:
        base: dict[str, object] = {
            "ref": "ev-ref-1",
            "kind": "test",
            "argv": ("python", "-m", "pytest", "tests/test_a.py"),
            "command": "python -m pytest tests/test_a.py",
            "outcome": "ran_failed",
            "exit_code": 1,
            "stdout": "FAILED tests/test_a.py",
            "duration_s": 0.2,
            "files": ("a.py",),
        }
        base.update(overrides)
        return CommandEvidence(**base)

    def test_failing_targeted_test_raises_confidence_and_annotates(self) -> None:
        """A failing targeted test backs a finding and raises confidence (capped)."""
        evidence = Evidence(
            commands=(self._record().command,),
            results=(self._record(),),
            status="ran_failed",
            environment=EnvironmentIdentity(backend="fake", identity="id"),
        )
        annotated = annotate_findings([_FINDING], evidence)
        assert annotated[0].evidence_kind == "test"
        assert annotated[0].repro_command == self._record().command
        assert annotated[0].evidence_ref == "ev-ref-1"
        assert annotated[0].confidence == min(100, _FINDING.confidence + EVIDENCE_CONFIDENCE_BONUS)
        high = _FINDING.model_copy(update={"confidence": 99})
        assert annotate_findings([high], evidence)[0].confidence == 100

    def test_reproduction_takes_priority_over_test(self) -> None:
        """Explicit reproduction outranks a targeted test for the same finding."""
        test_rec = self._record(ref="test-ref")
        repro_rec = self._record(ref="repro-ref", kind="repro", command="python repro.py")
        evidence = Evidence(results=(test_rec, repro_rec), status="ran_failed")
        annotated = annotate_findings([_FINDING], evidence)
        assert annotated[0].evidence_kind == "repro"
        assert annotated[0].repro_command == "python repro.py"
        assert annotated[0].evidence_ref == "repro-ref"

    def test_typecheck_matches_complete_path_and_line_token(self) -> None:
        """`a.py:10` must not back line 1, and `extra.py` must not back `a.py`."""
        record = self._record(
            kind="typecheck",
            ref="tc-ref",
            command="pyrefly check -- a.py",
            stdout="a.py:10:5: F401 unused import",
            files=("a.py",),
        )
        evidence = Evidence(results=(record,), status="ran_failed")
        assert annotate_findings([_FINDING], evidence)[0].evidence_kind == "static"
        line10 = _FINDING.model_copy(update={"line": 10})
        matched = annotate_findings([line10], evidence)[0]
        assert matched.evidence_kind == "typecheck"
        assert matched.evidence_ref == "tc-ref"
        other = record.model_copy(update={"stdout": "extra.py:10:5: F401 unused import"})
        evidence_other = Evidence(results=(other,), status="ran_failed")
        assert annotate_findings([line10], evidence_other)[0].evidence_kind == "static"

    def test_typecheck_evidence_requires_matching_output_and_no_boost(self) -> None:
        """Typecheck/lint output backs only a finding its diagnostics name."""
        record = self._record(
            kind="typecheck",
            ref="tc-ref",
            command="pyrefly check -- a.py",
            stdout="a.py:1: error: Incompatible types",
            files=("a.py",),
        )
        evidence = Evidence(results=(record,), status="ran_failed")
        annotated = annotate_findings([_FINDING], evidence)[0]
        assert annotated.evidence_kind == "typecheck"
        assert annotated.evidence_ref == "tc-ref"
        assert annotated.confidence == _FINDING.confidence
        mismatch = _FINDING.model_copy(update={"file": "b.py"})
        assert annotate_findings([mismatch], evidence)[0].evidence_kind == "static"

    def test_clean_timeout_and_could_not_run_never_back_a_finding(self) -> None:
        """Non-failing outcomes leave findings static and are never dropped."""
        for outcome in ("ran_clean", "could_not_run", "timeout", "cancelled"):
            record = self._record(outcome=outcome, exit_code=0 if outcome == "ran_clean" else None)
            evidence = Evidence(results=(record,), status=outcome)  # type: ignore[arg-type]
            finding = _FINDING
            annotated = annotate_findings([finding], evidence)
            assert len(annotated) == 1
            assert annotated[0].evidence_kind == "static"
            assert annotated[0].repro_command is None
            assert annotated[0].evidence_ref is None
            assert annotated[0].confidence == finding.confidence

    def test_finding_on_other_file_is_static(self) -> None:
        """A failing test covering a.py does not back a finding on b.py."""
        evidence = Evidence(results=(self._record(),), status="ran_failed")
        other = _FINDING.model_copy(update={"file": "b.py"})
        assert annotate_findings([other], evidence)[0].evidence_kind == "static"

    def test_apply_evidence_sets_status_and_note(self) -> None:
        """apply_evidence carries verifier status and absence reason into the result."""
        failed = Evidence(results=(self._record(),), status="ran_failed", environment=None)
        result = apply_evidence(ReviewResult(findings=[_FINDING], summary="s"), failed)
        assert result.verifier_status == "ran_failed"
        assert result.findings[0].evidence_kind == "test"

        could_not = Evidence(status="could_not_run", reason="isolation not proven")
        result2 = apply_evidence(ReviewResult(findings=[_FINDING], summary="s"), could_not)
        assert result2.verifier_status == "could_not_run"
        assert result2.verifier_note == "isolation not proven"
        assert result2.findings[0].evidence_kind == "static"
        assert apply_evidence(ReviewResult(findings=[], summary="s"), None).verifier_status == "off"

    def test_render_shows_evidence_fields_without_changing_static_defaults(self) -> None:
        """Only annotated findings add an Evidence line; old findings render unchanged."""
        annotated = _FINDING.model_copy(
            update={
                "evidence_kind": "test",
                "repro_command": "pytest tests/test_a.py",
                "evidence_ref": "ev-ref-1",
            }
        )
        text = render_finding(annotated)
        assert "Evidence: test" in text
        assert "pytest tests/test_a.py" in text
        assert "ev-ref-1" in text
        assert "Evidence:" not in render_finding(_FINDING)


class TestPromptAndRenderOutcomes:
    """The skeptic and report must distinguish absence from a clean verdict."""

    def test_could_not_run_evidence_is_presented_as_absence_not_clean(self) -> None:
        """A verifier that could not run uses the no-evidence verdict directive."""
        evidence = Evidence(
            status="could_not_run",
            reason="isolation not proven",
            environment=EnvironmentIdentity(backend="fake", identity="x"),
        )
        prompt = build_judgement_prompt(_FINDING, "@@ -1 +1 @@\n+x", evidence=evidence)
        assert "NO CHECKER OUTPUT IS AVAILABLE" in prompt
        assert "PRODUCED NO VERDICT" in prompt
        assert "Mark it 'uncertain'." in " ".join(prompt.split())
        assert "never a clean result" in prompt
        assert "WHAT THIS REPOSITORY'S OWN CHECKERS REPORT" not in prompt

    def test_timeout_evidence_is_not_presented_as_a_checker_verdict(self) -> None:
        """Timeout/cancelled also take the no-verdict branch."""
        for status in ("timeout", "cancelled"):
            evidence = Evidence(status=status, reason="timed out")  # type: ignore[arg-type]
            prompt = build_judgement_prompt(_FINDING, "", evidence=evidence)
            assert "PRODUCED NO VERDICT" in prompt
            assert "never a clean result" in prompt

    def test_verdict_evidence_carries_status_rules(self) -> None:
        """A command record renders its outcome and states the non-refutation rules."""
        record = CommandEvidence(
            ref="r",
            kind="test",
            argv=("pytest", "tests/test_a.py"),
            command="pytest tests/test_a.py",
            outcome="ran_failed",
            exit_code=1,
            stdout="FAILED tests/test_a.py::test_x",
            duration_s=0.1,
            files=("a.py",),
        )
        evidence = Evidence(
            results=(record,),
            status="ran_failed",
            environment=EnvironmentIdentity(backend="fake", identity="env1"),
        )
        prompt = build_judgement_prompt(_FINDING, "", evidence=evidence)
        assert "ran_failed" in prompt
        assert "pytest tests/test_a.py" in prompt
        flat = " ".join(prompt.split()).lower()
        assert "failing targeted test" in flat
        assert "flaky" in flat
        assert "not a clean result" in prompt.lower()
        assert "only" in prompt.lower()

    def test_evidence_render_has_truncation_marker_and_environment(self) -> None:
        """Rendering never silently truncates and names environment identity."""
        record = CommandEvidence(
            ref="r",
            kind="typecheck",
            argv=("pyrefly",),
            command="pyrefly check -- a.py",
            outcome="ran_failed",
            exit_code=1,
            stdout="x" * (MAX_EVIDENCE_CHARS + 50),
            duration_s=0.2,
            truncated=True,
        )
        evidence = Evidence(
            results=(record,),
            status="ran_failed",
            environment=EnvironmentIdentity(backend="fake", identity="env1"),
        )
        rendered = evidence.render()
        assert "truncated" in rendered.lower()
        assert "env1" in rendered
        assert "pyrefly check -- a.py" in rendered

    def test_report_does_not_render_failed_verifier_as_clean_lgtm(self) -> None:
        """Empty findings + non-clean verifier status is never the clean LGTM line."""
        for status in ("could_not_run", "timeout", "cancelled"):
            result = ReviewResult(
                findings=[],
                summary="checked",
                verifier_status=status,  # type: ignore[arg-type]
                verifier_note="reason",
            )
            text = render_report(result)
            assert "LGTM" not in text
            assert "not a verified-clean result" in text
            assert status in text
        failed = ReviewResult(findings=[], summary="checked", verifier_status="ran_failed")
        failed_text = render_report(failed)
        assert "LGTM" not in failed_text
        assert "not a clean result" in failed_text
        clean = ReviewResult(findings=[], summary="checked", verifier_status="ran_clean")
        assert render_report(clean).startswith("LGTM — no defects found in this diff.")
        assert "Execution verifier ran its scheduled commands clean." in render_report(clean)


def test_the_logging_names_each_outcome(tmp_path: Path) -> None:
    """Activation and refusal are logged, not silent."""
    with capture_logs() as logs:
        collect_evidence(_repo(tmp_path, pyproject=False), ("a.py",))
    text = " ".join(str(v) for entry in logs for v in entry.values()).lower()
    assert "pyproject" in text

    with capture_logs() as logs:
        collect_evidence(_repo(tmp_path / "x", toolchain=False), ("a.py",))
    text = " ".join(str(v) for entry in logs for v in entry.values()).lower()
    assert "could not run" in text or "toolchain missing" in text


class TestReviewVerificationRegressions:
    """Regressions from the #791 review: selection, classification and attribution."""

    def test_changed_test_does_not_suppress_name_scan_for_changed_source(
        self, tmp_path: Path
    ) -> None:
        """A changed test beside a changed source must not hide the source's tests."""
        repo = tmp_path
        (repo / "src").mkdir()
        (repo / "tests").mkdir()
        (repo / "src/widget.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        (repo / "tests/test_widget.py").write_text(
            "from src.widget import f\n\ndef test_f():\n    assert f() == 1\n",
            encoding="utf-8",
        )
        (repo / "tests/test_other.py").write_text(
            "def test_x():\n    assert True\n", encoding="utf-8"
        )
        selection = select_tests(
            repo,
            ["src/widget.py", "tests/test_other.py"],
            graph_db=None,
            source_root="src",
            full_suite=False,
            max_test_files=10,
        )
        assert "tests/test_widget.py" in selection.files
        assert "tests/test_other.py" in selection.files
        assert "src/widget.py" in selection.covered_files

        both_changed = select_tests(
            repo,
            ["src/widget.py", "tests/test_widget.py"],
            graph_db=None,
            source_root="src",
            full_suite=False,
            max_test_files=10,
        )
        assert "src/widget.py" in both_changed.covered_files
        assert "tests/test_widget.py" in both_changed.files

    def test_short_stems_do_not_match_unrelated_tests(self, tmp_path: Path) -> None:
        """One-character/substring stems must not select unrelated tests."""
        first = tmp_path / "first"
        (first / "src").mkdir(parents=True)
        (first / "tests").mkdir()
        (first / "src/a.py").write_text("x = 1\n", encoding="utf-8")
        for name in ("test_alpha.py", "test_data.py", "test_zebra.py"):
            (first / "tests" / name).write_text(
                "def test_x():\n    assert True\n", encoding="utf-8"
            )
        assert (
            select_tests(
                first,
                ["src/a.py"],
                graph_db=None,
                source_root="src",
                full_suite=False,
                max_test_files=10,
            ).files
            == ()
        )

        second = tmp_path / "second"
        (second / "src").mkdir(parents=True)
        (second / "tests").mkdir()
        (second / "src/data.py").write_text("x = 1\n", encoding="utf-8")
        (second / "tests/test_a.py").write_text(
            "def test_x():\n    assert True\n", encoding="utf-8"
        )
        assert (
            select_tests(
                second,
                ["src/data.py"],
                graph_db=None,
                source_root="src",
                full_suite=False,
                max_test_files=10,
            ).files
            == ()
        )

    def test_graph_links_both_changed_test_and_source(self, tmp_path: Path) -> None:
        """Changing source + its test must still link the test to the source."""
        db = tmp_path / "graph.db"
        source = Node(
            id="app.f",
            type=NodeType.FUNCTION,
            name="f",
            file_path="a.py",
            start_line=1,
            end_line=2,
        )
        test = Node(
            id="tests.test_app.test_f",
            type=NodeType.FUNCTION,
            name="test_f",
            file_path="tests/test_app.py",
            start_line=1,
            end_line=2,
            is_test=True,
        )
        edge = Edge(id="e1", source=test.id, target=source.id, type=EdgeType.IMPORTS)
        with SQLiteStore(str(db)) as store:
            store.save_graph([source, test], [edge])
        linked = graph_test_links(
            ["a.py", "tests/test_app.py"],
            graph_db=db,
            source_root="",
            discovered_tests={"tests/test_app.py"},
        )
        assert linked == {"tests/test_app.py": {"a.py", "tests/test_app.py"}}

    def test_graph_links_map_repo_relative_test_paths(self, tmp_path: Path) -> None:
        """A graph ingested from the repo root keeps tests/ outside src/."""
        db = tmp_path / "graph.db"
        source = Node(
            id="pkg.f",
            type=NodeType.FUNCTION,
            name="f",
            file_path="src/a.py",
            start_line=1,
            end_line=2,
        )
        test = Node(
            id="tests.test_app.test_f",
            type=NodeType.FUNCTION,
            name="test_f",
            file_path="tests/test_app.py",
            start_line=1,
            end_line=2,
            is_test=True,
        )
        edge = Edge(id="e1", source=test.id, target=source.id, type=EdgeType.IMPORTS)
        with SQLiteStore(str(db)) as store:
            store.save_graph([source, test], [edge])
        linked = graph_test_links(
            ["src/a.py"],
            graph_db=db,
            source_root="src",
            discovered_tests={"tests/test_app.py"},
        )
        assert linked == {"tests/test_app.py": {"src/a.py"}}

    def test_failing_pytest_output_with_module_not_found_is_ran_failed(
        self, tmp_path: Path
    ) -> None:
        """A test whose failure output mentions ModuleNotFoundError still ran."""
        repo = _repo(tmp_path, test_files=("tests/test_widget.py",))
        (repo / "widget.py").write_text("x = 1\n", encoding="utf-8")
        pytest_output = (
            "F                                                                        [100%]\n"
            "=================================== FAILURES ===================================\n"
            "E   ModuleNotFoundError: No module named 'missing_dep'\n"
        )
        runs = [
            RawRun(exit_code=0, stdout="Success: no issues", duration_s=0.01),
            RawRun(exit_code=0, stdout="All checks passed!", duration_s=0.01),
            RawRun(exit_code=1, stdout=pytest_output, stderr="", duration_s=0.01),
        ]
        evidence, _sandbox, _factory = _collect(repo, ("widget.py",), runs=runs)
        assert evidence.results[-1].outcome == "ran_failed"

    def test_repro_import_traceback_is_ran_failed(self, tmp_path: Path) -> None:
        """A reproduction that fails with an import traceback is a verdict."""
        config = VerifierConfig(
            commands=(
                TrustedCommand(
                    kind="repro",
                    argv=("/usr/bin/python3", "-c", "import missing"),
                ),
            )
        )
        raw = RawRun(
            exit_code=1,
            stdout="",
            stderr=(
                "Traceback (most recent call last):\n"
                '  File "repro.py", line 1, in <module>\n'
                "ModuleNotFoundError: No module named 'missing'\n"
            ),
            duration_s=0.1,
        )
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), config=config, runs=[raw])
        assert evidence.results[0].outcome == "ran_failed"

    def test_repro_non_zero_exit_other_than_one_is_ran_failed(self, tmp_path: Path) -> None:
        """A trusted reproduction may use any non-zero exit to signal the defect."""
        config = VerifierConfig(
            commands=(
                TrustedCommand(
                    kind="repro",
                    argv=("/usr/bin/python3", "-c", "raise SystemExit(2)"),
                ),
            )
        )
        raw = RawRun(exit_code=2, stdout="reproduced", stderr="", duration_s=0.1)
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), config=config, runs=[raw])
        assert evidence.results[0].outcome == "ran_failed"

    def test_repro_with_multiple_files_only_backs_mentioned_file(self) -> None:
        """One repro failure over a multi-file PR must not claim every file."""
        record = CommandEvidence(
            ref="r",
            kind="repro",
            argv=("python", "repro.py"),
            command="python repro.py",
            outcome="ran_failed",
            exit_code=1,
            stdout="a.py:1: AssertionError",
            duration_s=0.1,
            files=("a.py", "b.py"),
        )
        evidence = Evidence(results=(record,), status="ran_failed")
        findings = [
            _FINDING.model_copy(update={"file": "a.py"}),
            _FINDING.model_copy(update={"file": "b.py"}),
        ]
        annotated = annotate_findings(findings, evidence)
        assert annotated[0].evidence_kind == "repro"
        assert annotated[1].evidence_kind == "static"
        assert annotated[1].confidence == _FINDING.confidence

    def test_full_suite_failure_does_not_back_unrelated_findings(self, tmp_path: Path) -> None:
        """A full-suite failure has no per-file scope, so it backs no finding."""
        repo = _repo(tmp_path, test_files=("tests/test_widget.py",))
        (repo / "widget.py").write_text("x = 1\n", encoding="utf-8")
        runs = [
            RawRun(exit_code=0, stdout="Success: no issues", duration_s=0.01),
            RawRun(exit_code=0, stdout="All checks passed!", duration_s=0.01),
            RawRun(exit_code=1, stdout="FAILED tests/test_widget.py", duration_s=0.01),
        ]
        evidence, _sandbox, _factory = _collect(
            repo, ("widget.py",), runs=runs, config=VerifierConfig(full_suite=True)
        )
        assert evidence.status == "ran_failed"
        finding = _FINDING.model_copy(update={"file": "widget.py"})
        annotated = annotate_findings([finding], evidence)[0]
        assert annotated.evidence_kind == "static"
        assert annotated.confidence == finding.confidence

    def test_apply_evidence_none_resets_stale_verifier_fields(self) -> None:
        """A stale result must not keep an execution-backed claim when evidence is None."""
        stale_finding = _FINDING.model_copy(
            update={
                "evidence_kind": "test",
                "repro_command": "pytest tests/test_a.py",
                "evidence_ref": "stale",
            }
        )
        stale = ReviewResult(
            findings=[stale_finding],
            summary="s",
            verifier_status="ran_clean",
            verifier_note="stale note",
        )
        reset = apply_evidence(stale, None)
        assert reset.verifier_status == "off"
        assert reset.verifier_note is None
        assert reset.findings[0].evidence_kind is None
        assert reset.findings[0].repro_command is None
        assert reset.findings[0].evidence_ref is None

    def test_env_timeout_rejects_infinity_and_malformed_repro_is_refused(self) -> None:
        """Non-finite timeout and malformed repro cannot silently disable the budget."""
        config = verifier_config_from_env({TIMEOUT_FLAG: "inf"})
        assert config.timeout_s == float(EVIDENCE_TIMEOUT_S)
        with pytest.raises(ValueError, match=REPRO_COMMAND_FLAG):
            verifier_config_from_env({REPRO_COMMAND_FLAG: ".venv/bin/python 'unterminated"})

    def test_default_commands_isolate_trusted_checkers_from_pr_modules(
        self, tmp_path: Path
    ) -> None:
        """-I and pytest's pythonpath option keep /work/pytest.py from shadowing."""
        repo = _repo(tmp_path, test_files=("tests/test_widget.py",))
        (repo / "widget.py").write_text("x = 1\n", encoding="utf-8")
        clean = RawRun(exit_code=0, stdout="ok", duration_s=0.01)
        evidence, sandbox, _factory = _collect(repo, ("widget.py",), runs=[clean, clean, clean])
        assert evidence.status == "ran_clean"
        assert all("-I" in call and "-B" in call for call in sandbox.calls)
        test_call = next(call for call in sandbox.calls if "pytest" in call)
        index = test_call.index("-o")
        assert test_call[index + 1] == "pythonpath=/work/src /work"

    def test_evidence_for_context_is_absence_when_flag_on_and_collector_is_bad(self) -> None:
        """An enabled verifier never collapses to None/off because the collector is wrong."""
        evidence = asyncio.run(evidence_for_context(object(), {EVIDENCE_FLAG: "1"}))
        assert evidence is not None
        assert evidence.status == "could_not_run"

    def test_repro_toolchain_exit_is_could_not_run(self, tmp_path: Path) -> None:
        """Permission/signal-style exits are toolchain absence, not a repro verdict."""
        config = VerifierConfig(
            commands=(
                TrustedCommand(
                    kind="repro",
                    argv=("/usr/bin/python3", "-c", "raise SystemExit(2)"),
                ),
            )
        )
        raw = RawRun(exit_code=126, stdout="", stderr="Permission denied", duration_s=0.1)
        evidence, _sandbox, _factory = _collect(_repo(tmp_path), config=config, runs=[raw])
        assert evidence.results[0].outcome == "could_not_run"

    def test_targeted_tests_helper_is_not_classified_as_a_test(self) -> None:
        """A production module under src/ must not match the test-file pattern."""
        assert is_test_path("src/cgis/query/targeted_tests.py") is False

    def test_absolute_work_path_matches_and_other_path_suffix_does_not(self) -> None:
        """A diagnostic under /work/a.py matches a.py; /other/a.py does not."""
        record = CommandEvidence(
            ref="r",
            kind="typecheck",
            argv=("pyrefly",),
            command="pyrefly check -- /work/a.py",
            outcome="ran_failed",
            exit_code=1,
            stdout="/work/a.py:1: error: Incompatible types",
            duration_s=0.1,
            files=("a.py",),
        )
        evidence = Evidence(results=(record,), status="ran_failed")
        assert annotate_findings([_FINDING], evidence)[0].evidence_kind == "typecheck"
        other = record.model_copy(update={"stdout": "/other/a.py:1: error: Incompatible types"})
        assert (
            annotate_findings([_FINDING], Evidence(results=(other,), status="ran_failed"))[
                0
            ].evidence_kind
            == "static"
        )

    def test_shared_test_covering_two_sources_does_not_back_unmentioned_source(self) -> None:
        """A test covering A and B cannot mark both when its output names neither."""
        record = CommandEvidence(
            ref="r",
            kind="test",
            argv=("python", "-m", "pytest", "tests/test_ab.py"),
            command="python -m pytest tests/test_ab.py",
            outcome="ran_failed",
            exit_code=1,
            stdout="FAILED tests/test_ab.py::test_ab",
            duration_s=0.1,
            files=("src/a.py", "src/b.py", "tests/test_ab.py"),
        )
        evidence = Evidence(results=(record,), status="ran_failed")
        findings = [
            _FINDING.model_copy(update={"file": "src/a.py"}),
            _FINDING.model_copy(update={"file": "src/b.py"}),
        ]
        annotated = annotate_findings(findings, evidence)
        assert [f.evidence_kind for f in annotated] == ["static", "static"]
        assert [f.confidence for f in annotated] == [
            _FINDING.confidence,
            _FINDING.confidence,
        ]

        named = record.model_copy(update={"stdout": "src/a.py:1: AssertionError"})
        annotated_named = annotate_findings(
            findings, Evidence(results=(named,), status="ran_failed")
        )
        assert [f.evidence_kind for f in annotated_named] == ["test", "static"]
