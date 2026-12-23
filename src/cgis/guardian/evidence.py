"""Sandboxed execution evidence for Guardian's execution verifier (#401, #786).

The skeptic refutes a finding only on "concrete evidence that it is wrong".
That bar is deliberate — it protects the recall the finder is tuned for — but
for a long time the skeptic had no way to *obtain* such evidence, so "could not
disprove" did the work of "is true". This module runs allowlisted commands in a
disposable, credential-free sandbox and turns what they report into structured
evidence, which is then used both by the skeptic prompt and by evidence-gated
finding fields.

Scope, stated rather than implied: the default command set is Python-only
(pyrefly, ruff, pytest). A repository without the toolchain gets
`could_not_run`, never "clean". `guardian_review.py --repo-root` used to refuse
`GUARDIAN_EVIDENCE` for a foreign checkout because `uv run` executed the PR's
own toolchain beside provider keys (#730); the sandbox in `sandbox.py` now
enforces the boundary instead: no credentials, no host home, disposable copy,
no network, resource limits, and execution only after an isolation probe passes.

Every failure is absence, never a verdict. A missing toolchain, a crashing
checker, a timeout, cancellation and a path outside the repository all produce
a non-`ran_clean` outcome. Only `ran_clean` means the scheduled command ran and
exited zero; `ran_failed` means it ran and reported findings. `could_not_run`,
`timeout` and `cancelled` are explicitly never a clean result.
"""

import asyncio
import hashlib
import math
import os
import re
import shlex
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

import structlog
from pydantic import BaseModel, Field, model_validator

from cgis.core.paths import is_excluded_dir, is_test_path
from cgis.guardian.findings import (
    EvidenceKind,
    Finding,
    ReviewResult,
    VerifierStatus,
)
from cgis.guardian.sandbox import (
    RawRun,
    Sandbox,
    SandboxFactory,
    SandboxLimits,
    open_sandbox,
)
from cgis.query.targeted_tests import graph_test_links

if TYPE_CHECKING:  # pragma: no cover
    from cgis.guardian.collector import SourceCollector

log = structlog.getLogger(__name__)

#: Cap on the rendered evidence handed to the skeptic. A checker over a large
#: diff can outrun the context window, and a silently truncated verdict whose
#: visible prefix happens to be clean reads as "no errors".
MAX_EVIDENCE_CHARS = 12_000

#: Wall-clock budget for all verifier commands together. They run once per
#: review, not once per finding, so this is bounded by the review rather than by
#: its size.
EVIDENCE_TIMEOUT_S = 120

#: Confidence added when a failing targeted test or a successful reproduction
#: backs a finding (#786). Capped by the Finding field's 0-100 bound.
EVIDENCE_CONFIDENCE_BONUS = 15

#: Ships inert, like `impact_threshold` (#246 §3.5): the effect on noise and
#: recall is measured by `scripts/guardian_verifier_bench.py`; set to "1" to
#: enable.
EVIDENCE_FLAG = "GUARDIAN_EVIDENCE"
#: Opt-in full-suite test run (the targeted selection is always tried first).
FULL_SUITE_FLAG = "GUARDIAN_VERIFIER_FULL_SUITE"
#: Trusted reproduction command, argv-split with shlex and checked against the
#: executable allowlist — never read from PR text or model output.
REPRO_COMMAND_FLAG = "GUARDIAN_VERIFIER_REPRO_COMMAND"
#: Optional numeric override for the verifier's shared wall-clock budget.
TIMEOUT_FLAG = "GUARDIAN_VERIFIER_TIMEOUT_S"

Outcome = Literal["ran_clean", "ran_failed", "could_not_run", "timeout", "cancelled"]
CommandKind = Literal["typecheck", "lint", "test", "repro"]

#: Executables allowed to appear as argv[0] of a trusted verifier command. The
#: allowlist is checked at config construction, not at execution time, so a
#: malformed/unsafe command is refused before any sandbox is even built.
DEFAULT_ALLOWED_EXECUTABLES: frozenset[str] = frozenset(
    {
        ".venv/bin/python",
        "uv",
        "python",
        "python3",
        "/usr/bin/python3",
        "pytest",
    }
)

_DEFAULT_PYTHON = ".venv/bin/python"
_FILES_PLACEHOLDER = "{files}"
_TESTS_PLACEHOLDER = "{tests}"
#: Bound on reading a fallback test file; the scan is a heuristic, not a parser.
_MAX_TEST_READ_BYTES = 262_144
#: Bound on the whole name/import scan (before the sandbox starts, so no
#: sandbox timeout covers it). A repository larger than this is scanned only up
#: to the budget, with a warning rather than unbounded host I/O.
_MAX_NAME_SCAN_BYTES = 64 * 1024 * 1024
#: Output signatures of a test runner/reproduction that never started (missing
#: module, bad invocation) rather than a test that ran and failed.
_STARTUP_FAILURE = re.compile(
    r"(?i)(?:No module named\b|ModuleNotFoundError|can't open file|"
    r"unrecognized arguments|usage: pytest|pytest: error:|error: file or directory not found)"
)
#: A pytest banner proves the runner started. Once one is present, a startup
#: signature anywhere in the output is test output, not a failed launch.
_PYTEST_RAN = re.compile(
    r"(?m)^=+\s+(?:test session starts|FAILURES|ERRORS|short test summary info)\s+=+$"
)
_TRACEBACK_HEADER = "Traceback (most recent call last):"


class EnvironmentIdentity(BaseModel, frozen=True):
    """Names the execution environment that produced evidence (#786)."""

    backend: str
    identity: str
    checks: tuple[str, ...] = ()


class CommandEvidence(BaseModel, frozen=True):
    """One verifier command: what ran, how it ended, and what it printed.

    Both halves travel together on purpose. Output alone is an assertion; output
    beside the command that produced it is something a reader can re-run. The
    skeptic is being asked to treat this as evidence, so it has to be able to
    say where the evidence came from — including environment identity.
    """

    ref: str
    kind: CommandKind
    argv: tuple[str, ...]
    command: str
    outcome: Outcome
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    truncated: bool = False
    reason: str | None = None
    #: Repository-relative source files this command covered, used to tie a
    #: failing test/reproduction to findings on the code it exercised.
    files: tuple[str, ...] = ()

    @property
    def evidence_kind(self) -> EvidenceKind:
        """Map the internal command kind onto the public Finding vocabulary."""
        return "typecheck" if self.kind in ("typecheck", "lint") else self.kind

    @property
    def is_verdict(self) -> bool:
        """Only a command that ran and exited 0/1 produced a runnable verdict."""
        return self.outcome in ("ran_clean", "ran_failed")


class Evidence(BaseModel, frozen=True):
    """Commands that were run (or could not run), and what they printed.

    `status` aggregates the per-command outcomes; `results` carries the full
    record (command, exit code, stdout/stderr, duration, truncation marker and
    environment identity). Legacy construction with only `commands`/`output` is
    kept for the prompt tests and older callers: it renders exactly as before.
    """

    commands: tuple[str, ...] = ()
    output: str = ""
    results: tuple[CommandEvidence, ...] = ()
    status: Outcome | None = None
    environment: EnvironmentIdentity | None = None
    reason: str | None = None

    def has_verdict(self) -> bool:
        """Whether any command actually ran to a clean/failing verdict."""
        if self.results:
            return any(result.is_verdict for result in self.results)
        return bool(self.commands or self.output.strip())

    def effective_status(self) -> Outcome:
        """The aggregate outcome, deriving it for legacy hand-built evidence."""
        if self.status is not None:
            return self.status
        if self.results:
            return aggregate_outcome(self.results)
        return "could_not_run"

    def _render_result(self, result: CommandEvidence) -> str:
        """Render one command record with outcome, exit code, duration, output."""
        meta: list[str] = [result.outcome]
        if result.exit_code is not None:
            meta.append(f"exit code {result.exit_code}")
        meta.append(f"{result.duration_s:.2f}s")
        if result.reason:
            meta.append(result.reason)
        if result.truncated:
            meta.append("output truncated")
        body = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
        if result.outcome == "ran_clean":
            body = body or "(no output — the command reported nothing)"
        elif result.outcome in ("could_not_run", "timeout", "cancelled"):
            body = (
                body or "(no usable output)"
            ) + "\n(no verdict — absence of evidence, not a clean result)"
        elif body == "":
            body = "(no output)"
        header = f"$ {result.command}\n[{', '.join(meta)}]"
        if len(body) > MAX_EVIDENCE_CHARS:
            body = body[:MAX_EVIDENCE_CHARS] + "\n… (truncated)"
        return f"{header}\n{body}"

    def render(self) -> str:
        """The prompt section, truncated with a notice rather than silently."""
        if self.results:
            sections = [self._render_result(result) for result in self.results]
            if self.environment is not None:
                sections.insert(
                    0,
                    f"Environment: {self.environment.backend} "
                    f"({self.environment.identity}); checks: "
                    f"{', '.join(self.environment.checks) or 'none'}",
                )
            text = "\n\n".join(sections)
            if not self.has_verdict():
                text += (
                    "\n\nNo checker produced a verdict; absence of evidence is not a clean result."
                )
            if len(text) > MAX_EVIDENCE_CHARS:
                text = text[:MAX_EVIDENCE_CHARS] + "\n… (truncated, not a clean result)"
            return text
        if not self.commands and not self.output:
            status = self.status or "could_not_run"
            detail = f": {self.reason}" if self.reason else ""
            return (
                f"Execution verifier outcome: {status}{detail}. "
                "This is absence of evidence, never a clean result."
            )
        body = self.output.strip() or "(no output — the checkers reported nothing)"
        if len(body) > MAX_EVIDENCE_CHARS:
            body = body[:MAX_EVIDENCE_CHARS] + "\n… (truncated)"
        listed = "\n".join(f"$ {c}" for c in self.commands)
        return f"{listed}\n\n{body}"


class TrustedCommand(BaseModel, frozen=True):
    """One allowlisted command template from trusted verifier configuration.

    `{files}` expands to the validated changed files and `{tests}` to the
    selected targeted test files. No shell is involved: argv is exec'd directly,
    so metacharacters in a path are data rather than syntax.
    """

    kind: CommandKind
    argv: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_argv(self) -> "TrustedCommand":
        """Reject empty/NUL argv tokens before they can reach a subprocess."""
        if any(not token or "\x00" in token for token in self.argv):
            _msg = "a verifier command must contain non-empty argv tokens without NUL bytes"
            raise ValueError(_msg)
        return self


#: Default allowlist for explicit test commands that do not customize it.
class VerifierConfig(BaseModel, frozen=True):
    """Trusted execution-verifier configuration.

    Built by Guardian from code constants and trusted operator environment, not
    from PR text or model output. `commands` overrides the default Python
    checkers/tests entirely — used by unit tests and by a repository that wants
    a different allowlisted command set.
    """

    timeout_s: float = Field(default=float(EVIDENCE_TIMEOUT_S), gt=0)
    full_suite: bool = False
    max_test_files: int = Field(default=25, ge=1)
    python: str = _DEFAULT_PYTHON
    file_suffixes: tuple[str, ...] = (".py",)
    commands: tuple[TrustedCommand, ...] | None = None
    repro_command: tuple[str, ...] | None = None
    allowed_executables: frozenset[str] = DEFAULT_ALLOWED_EXECUTABLES
    limits: SandboxLimits = Field(default_factory=SandboxLimits)

    @model_validator(mode="after")
    def _validate_commands(self) -> "VerifierConfig":
        """Check every command's executable against the trusted allowlist."""
        if self.commands is None and self.python not in self.allowed_executables:
            _msg = (
                f"verifier python {self.python!r} is not in allowed_executables "
                f"{sorted(self.allowed_executables)}"
            )
            raise ValueError(_msg)
        templates = list(self.commands or ())
        if self.repro_command is not None:
            templates.append(TrustedCommand(kind="repro", argv=self.repro_command))
        for command in templates:
            executable = command.argv[0]
            if executable not in self.allowed_executables:
                _msg = (
                    f"verifier executable {executable!r} is not in the trusted allowlist "
                    f"{sorted(self.allowed_executables)}"
                )
                raise ValueError(_msg)
            if "\n" in executable or "\r" in executable:
                _msg = "verifier executable contains a newline"
                raise ValueError(_msg)
        if self.repro_command is not None and self.commands is not None:
            # Explicit commands already define the full set; an extra repro
            # command beside them is ambiguous about ordering/budget.
            _msg = "set either commands or repro_command, not both"
            raise ValueError(_msg)
        return self


class TestTarget(BaseModel, frozen=True):
    """One test group and the changed sources that group's tests exercise."""

    tests: tuple[str, ...] = ()
    covered: tuple[str, ...] = ()


class TestSelection(BaseModel, frozen=True):
    """Which targeted tests were selected and which changed files they cover."""

    files: tuple[str, ...] = ()
    covered_files: tuple[str, ...] = ()
    #: Per-group attribution so a failing command upgrades only its own sources.
    targets: tuple[TestTarget, ...] = ()
    reason: Literal["changed-tests", "import-graph", "name-match", "full-suite", "none"] = "none"


@dataclass(frozen=True)
class _Plan:
    """One concrete command to run, with its scope and any pre-run refusal."""

    kind: CommandKind
    argv: tuple[str, ...]
    files: tuple[str, ...]
    missing_reason: str | None = None


def _files_inside(
    project_root: Path, changed_files: Sequence[str], suffixes: Sequence[str]
) -> list[str]:
    """The changed paths that really live under `project_root`.

    The list comes from `git diff --name-only` on a branch the PR author wrote,
    and these strings become argv for the checkers. A path that resolves outside
    the repository is dropped rather than refused: one bad entry should not cost
    the rest. A path component starting with `-` is dropped too, because it would
    reach a checker as a flag; the `--` terminator in every template is the belt
    to this suspenders.
    """
    root = project_root.resolve()
    inside: list[str] = []
    for name in changed_files:
        if not name.endswith(tuple(suffixes)):
            continue
        try:
            resolved = (root / name).resolve()
        except (OSError, RuntimeError):
            continue
        if not (resolved.is_relative_to(root) and resolved.is_file()):
            continue
        relative = resolved.relative_to(root)
        if any(part.startswith("-") for part in relative.parts):
            log.warning("Dropping a changed file whose path could be read as a flag.", path=name)
            continue
        inside.append(relative.as_posix())
    return inside


def _is_pytest_file(path: str) -> bool:
    """Whether a path is a runnable pytest module (not conftest/helpers)."""
    name = Path(path).name
    return name.startswith("test_") or name.endswith("_test.py")


def _discover_test_files(project_root: Path) -> list[str]:
    """Repository-relative test modules, skipping excluded/hidden/VCS trees."""
    found: list[str] = []
    root = project_root.resolve()
    for current, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not is_excluded_dir(d))
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            relative = (Path(current) / name).relative_to(root).as_posix()
            if is_test_path(relative) and _is_pytest_file(relative):
                found.append(relative)
        if len(found) > 5000:
            break
    return sorted(found)


def _module_stem(path: str) -> str:
    """Searchable module stem; a package's ``__init__.py`` names its package."""
    stem = Path(path).stem
    return Path(path).parent.name if stem == "__init__" else stem


def _module_terms(path: str, source_root: str) -> set[str]:
    """Searchable stem and dotted module names for one changed file."""
    stem = _module_stem(path)
    dotted = path[: -len(".py")] if path.endswith(".py") else path
    if source_root and dotted.startswith(f"{source_root}/"):
        dotted = dotted[len(source_root) + 1 :]
    if dotted.endswith(".__init__"):
        dotted = dotted[: -len(".__init__")]
    dotted = dotted.replace("/", ".")
    return {term for term in (stem, dotted) if len(term) >= 3 and term != "__init__"}


def _stem_tokens(stem: str) -> set[str]:
    """Searchable stem tokens, ignoring pytest's own prefixes.

    Tokens are compared whole, not as substrings, so a short name like ``a``
    matches ``test_a`` but not ``test_alpha`` or ``test_data``.
    """
    return {
        token
        for token in re.split(r"[^a-z0-9]+", stem.lower())
        if token and token not in {"test", "tests"}
    }


def _changed_terms(changed: list[str], source_root: str) -> dict[str, set[str]]:
    """Map each changed non-test file to its module/name search terms."""
    root = source_root.strip("/")
    return {path: _module_terms(path, root) for path in changed if not is_test_path(path)}


def _test_matches_changed(test_file: str, changed_path: str, terms: set[str], text: str) -> bool:
    """Whether a test file's name or imports mention one changed module.

    Name matching is token-based, not substring-based: a changed ``a.py`` must
    not select ``test_alpha.py`` and ``test_a.py`` must not select ``data.py``.
    """
    if _stem_tokens(_module_stem(changed_path)) & _stem_tokens(Path(test_file).stem):
        return True
    return any(term in text and re.search(rf"\b{re.escape(term)}\b", text) for term in terms)


def _read_test_text(project_root: Path, test_file: str) -> str | None:
    """Read a confined regular test file up to a bounded size, or None.

    Test paths are discovered from the checkout, which the PR author controls:
    a symlink to `/dev/zero` or a host file must not be read (and must not
    happen before the sandbox limits apply). Resolve and confine first, require
    a regular file, then read at most `_MAX_TEST_READ_BYTES` bytes.
    """
    try:
        root = project_root.resolve()
        path = (root / test_file).resolve()
    except (OSError, RuntimeError):
        return None
    if not path.is_relative_to(root) or not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            data = handle.read(_MAX_TEST_READ_BYTES)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def _name_based_test_selection(
    project_root: Path,
    changed: list[str],
    discovered_tests: list[str],
    *,
    source_root: str,
) -> dict[str, set[str]]:
    """Bounded fallback: test files whose name/import mentions a changed module."""
    terms = _changed_terms(changed, source_root)
    if not terms:
        return {}
    linked: dict[str, set[str]] = {}
    remaining = _MAX_NAME_SCAN_BYTES
    for test_file in discovered_tests:
        if remaining <= 0:
            log.warning(
                "Name/import test-scan budget exhausted; remaining tests not scanned.",
                budget_bytes=_MAX_NAME_SCAN_BYTES,
            )
            break
        if test_file in changed:
            linked.setdefault(test_file, set()).add(test_file)
        text = _read_test_text(project_root, test_file)
        if text is None:
            continue
        remaining -= len(text.encode("utf-8", "replace"))
        for changed_path, changed_terms in terms.items():
            if _test_matches_changed(test_file, changed_path, changed_terms, text):
                linked.setdefault(test_file, set()).add(changed_path)
    return linked


def _merge_links(linked: dict[str, set[str]], additions: Mapping[str, set[str]]) -> None:
    """Merge `{test: sources}` maps in place."""
    for test_file, sources in additions.items():
        linked.setdefault(test_file, set()).update(sources)


def _linked_tests(
    project_root: Path,
    changed: list[str],
    discovered: list[str],
    *,
    graph_db: Path | None,
    source_root: str,
) -> tuple[dict[str, set[str]], bool, bool]:
    """Collect targeted test links; also report whether any test was changed."""
    changed_tests = [f for f in changed if is_test_path(f) and _is_pytest_file(f)]
    linked: dict[str, set[str]] = {}
    for test_file in changed_tests:
        linked.setdefault(test_file, set()).add(test_file)
    graph_linked = graph_test_links(
        changed,
        graph_db=graph_db,
        source_root=source_root,
        discovered_tests=set(discovered),
    )
    if graph_linked:
        _merge_links(linked, graph_linked)
    # Always merge the name/import scan for non-test changed files: `_changed_terms`
    # already excludes tests, so a changed test must not suppress tests linked to
    # a changed source in the same PR.
    _merge_links(
        linked,
        _name_based_test_selection(project_root, changed, discovered, source_root=source_root),
    )
    return linked, bool(changed_tests), bool(graph_linked)


def select_tests(
    project_root: Path,
    changed: list[str],
    *,
    graph_db: Path | None,
    source_root: str,
    full_suite: bool,
    max_test_files: int,
) -> TestSelection:
    """Select targeted test files, full suite only when explicitly opted in."""
    changed = _files_inside(project_root, changed, (".py",))
    discovered = _files_inside(project_root, _discover_test_files(project_root), (".py",))
    if full_suite:
        covered_full = tuple(f for f in changed if not is_test_path(f)) or tuple(changed)
        return TestSelection(files=(), covered_files=covered_full, reason="full-suite")
    linked, has_changed_tests, graph_used = _linked_tests(
        project_root,
        changed,
        discovered,
        graph_db=graph_db,
        source_root=source_root,
    )
    if not linked:
        return TestSelection(reason="none")
    selected = sorted(linked)[:max_test_files]
    if len(linked) > max_test_files:
        log.warning(
            "Targeted test selection capped; run the rest via full-suite opt-in.",
            selected=len(selected),
            discovered=len(linked),
            cap=max_test_files,
        )
    covered_set: set[str] = set()
    groups: dict[tuple[str, ...], list[str]] = {}
    for test_file in selected:
        covered_set.update(linked[test_file])
        covered_set.add(test_file)
        scope = tuple(sorted(linked[test_file] | {test_file}))
        groups.setdefault(scope, []).append(test_file)
    targets = tuple(
        TestTarget(tests=tuple(sorted(group_tests)), covered=scope)
        for scope, group_tests in sorted(groups.items())
    )
    reason: Literal["changed-tests", "import-graph", "name-match"] = "changed-tests"
    if not has_changed_tests:
        reason = "import-graph" if graph_used else "name-match"
    return TestSelection(
        files=tuple(selected),
        covered_files=tuple(sorted(covered_set)),
        targets=targets,
        reason=reason,
    )


def _expand_argv(
    argv: Sequence[str], files: Sequence[str], tests: TestSelection
) -> tuple[str, ...] | None:
    """Expand `{files}` / `{tests}` placeholders; None means skip the command."""
    has_tests_placeholder = any(token == _TESTS_PLACEHOLDER for token in argv)
    if has_tests_placeholder and not tests.files and tests.reason != "full-suite":
        return None
    expanded: list[str] = []
    for token in argv:
        if token == _FILES_PLACEHOLDER:
            expanded.extend(files)
        elif token == _TESTS_PLACEHOLDER:
            if tests.reason != "full-suite":
                expanded.extend(tests.files)
        else:
            expanded.append(token)
    if not expanded:
        return None
    return tuple(expanded)


def _target_selections(tests: TestSelection) -> list[TestSelection]:
    """One selection per test group, or the selection itself when ungrouped."""
    if not tests.targets:
        return [tests]
    return [
        TestSelection(
            files=target.tests,
            covered_files=target.covered,
            reason=tests.reason,
        )
        for target in tests.targets
    ]


def _command_selections(command: TrustedCommand, tests: TestSelection) -> list[TestSelection]:
    """Test selections one explicit command template expands over."""
    if _TESTS_PLACEHOLDER not in command.argv:
        return [tests]
    return _target_selections(tests)


def _explicit_plan_for(
    command: TrustedCommand,
    files: list[str],
    tests: TestSelection,
    selection: TestSelection,
) -> _Plan | None:
    """One concrete plan for a template/selection pair, or None to skip it."""
    argv = _expand_argv(command.argv, files, selection)
    if argv is None:
        return None
    if command.kind != "test":
        scope = tuple(files)
    elif tests.reason == "full-suite":
        scope = ()
    else:
        scope = selection.covered_files or tuple(files)
    return _Plan(kind=command.kind, argv=argv, files=scope)


def _plan_explicit(
    config: VerifierConfig, files: list[str], tests: TestSelection
) -> tuple[list[_Plan], str | None]:
    """Expand explicit trusted command templates into concrete plans."""
    plans: list[_Plan] = []
    for command in config.commands or ():
        for selection in _command_selections(command, tests):
            plan = _explicit_plan_for(command, files, tests, selection)
            if plan is not None:
                plans.append(plan)
    if not plans:
        return [], "no verifier command applies to the changed files"
    return plans, None


def _test_plans(
    config: VerifierConfig,
    files: list[str],
    tests: TestSelection,
    missing_reason: str | None,
) -> list[_Plan]:
    """Build one test plan per attribution target (or one full-suite plan)."""
    if tests.reason == "full-suite":
        # No concrete covered source: one failing test in a full run cannot be
        # tied to every changed file, so it must not back per-file findings.
        return [
            _Plan(
                kind="test",
                argv=(
                    config.python,
                    "-I",
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "-o",
                    "pythonpath=/work/src /work",
                ),
                files=(),
                missing_reason=missing_reason,
            )
        ]
    template = (
        config.python,
        "-I",
        "-B",
        "-m",
        "pytest",
        "-q",
        "-o",
        "pythonpath=/work/src /work",
        "--",
        _TESTS_PLACEHOLDER,
    )
    plans: list[_Plan] = []
    for selection in _target_selections(tests):
        test_argv = _expand_argv(template, files, selection)
        if test_argv is None:
            continue
        plans.append(
            _Plan(
                kind="test",
                argv=test_argv,
                files=selection.covered_files or tuple(files),
                missing_reason=missing_reason,
            )
        )
    return plans


def _default_plans(
    config: VerifierConfig,
    files: list[str],
    tests: TestSelection,
    *,
    missing_reason: str | None,
) -> list[_Plan]:
    """Build the default pyrefly/ruff/targeted-or-full test/repro plans."""
    plans: list[_Plan] = []
    checker_templates: tuple[tuple[CommandKind, tuple[str, ...]], ...] = (
        (
            "typecheck",
            (config.python, "-I", "-B", "-m", "pyrefly", "check", "--", _FILES_PLACEHOLDER),
        ),
        ("lint", (config.python, "-I", "-B", "-m", "ruff", "check", "--", _FILES_PLACEHOLDER)),
    )
    for kind, template in checker_templates:
        argv = _expand_argv(template, files, tests)
        if argv is not None:
            plans.append(
                _Plan(
                    kind=kind,
                    argv=argv,
                    files=tuple(files),
                    missing_reason=missing_reason,
                )
            )
    plans.extend(_test_plans(config, files, tests, missing_reason))
    if config.repro_command is not None:
        repro_argv = _expand_argv(config.repro_command, files, tests)
        if repro_argv is not None:
            plans.append(
                _Plan(
                    kind="repro",
                    argv=repro_argv,
                    files=tuple(files),
                    missing_reason=missing_reason,
                )
            )
    return plans


def _plan_commands(
    config: VerifierConfig,
    project_root: Path,
    files: list[str],
    tests: TestSelection,
    *,
    toolchain_root: Path | None = None,
) -> tuple[list[_Plan], str | None]:
    """Turn trusted config into concrete argv plans, or a refusal reason."""
    if config.commands is not None:
        return _plan_explicit(config, files, tests)
    if not (project_root / "pyproject.toml").is_file():
        return [], "no pyproject.toml"
    missing_reason: str | None = None
    if config.python not in ("python", "python3"):
        if toolchain_root is None:
            missing_reason = "toolchain missing: trusted toolchain_root not provided"
        elif not (toolchain_root / config.python).is_file():
            missing_reason = f"toolchain missing: {config.python}"
    plans = _default_plans(config, files, tests, missing_reason=missing_reason)
    return plans, None


def _aggregate_status(results: Sequence[CommandEvidence]) -> Outcome:
    """Combine per-command outcomes, letting absence/failure dominate clean.

    Precedence: cancelled > timeout > could_not_run > ran_failed > ran_clean.
    A mixed clean+could_not_run run is `could_not_run`, never `ran_clean`: the
    verification was incomplete.
    """
    outcomes = {result.outcome for result in results}
    for status in ("cancelled", "timeout", "could_not_run", "ran_failed"):
        if status in outcomes:
            return status  # type: ignore[return-value]
    return "ran_clean" if outcomes else "could_not_run"


def aggregate_outcome(results: Sequence[CommandEvidence]) -> Outcome:
    """Public aggregate of per-command outcomes for callers/tests."""
    return _aggregate_status(results)


def _looks_like_startup_failure(text: str) -> bool:
    """Whether non-zero output looks like a runner that never started.

    A pytest banner or a Python traceback proves code actually ran: a failing
    test whose output mentions ``ModuleNotFoundError`` is a test failure, not a
    missing runner. Otherwise only the leading unprefixed lines are inspected,
    so a startup signature quoted deep in output cannot flip the verdict.
    """
    if _PYTEST_RAN.search(text) or _TRACEBACK_HEADER in text:
        return False
    lines = [line for line in text.splitlines() if line.strip()][:5]
    return any(
        not line[:1].isspace()
        and not line.startswith(("E ", "=", "_"))
        and _STARTUP_FAILURE.search(line) is not None
        for line in lines
    )


def _classify_native_output(raw: RawRun, kind: CommandKind) -> tuple[Outcome, str | None]:
    """Classify output of a command that ran and exited non-zero."""
    if kind in ("typecheck", "lint"):
        # Measured on pyrefly: a broken config and a vanished path exit 1 with
        # stderr-only text, while a real diagnostic goes to stdout.
        if raw.stdout.strip():
            return "ran_failed", None
        return "could_not_run", "command exited non-zero with no stdout (failed to run)"
    if _looks_like_startup_failure(f"{raw.stdout}\n{raw.stderr}"):
        return "could_not_run", "test runner or reproduction failed to start"
    if raw.stdout.strip() or raw.stderr.strip():
        return "ran_failed", None
    return "could_not_run", "command exited non-zero with no output (failed to run)"


def _classify(raw: RawRun, kind: CommandKind) -> tuple[Outcome, str | None]:
    """Classify one raw run into an outcome plus an optional human reason."""
    if raw.cancelled:
        return "cancelled", "cancelled before completion"
    if raw.timed_out:
        return "timeout", "timed out"
    if not raw.started:
        return "could_not_run", raw.error or "command could not start"
    code = raw.exit_code
    if code is None:
        return "could_not_run", raw.error or "command produced no exit code"
    if code == 0:
        return "ran_clean", None
    if code == 127:
        return "could_not_run", "executable not found"
    if code == 1 or (kind == "repro" and 0 < code < 126):
        # A trusted reproduction signals the defect with a non-zero exit; the
        # startup check still keeps a runner that never began as absence, and
        # 126/127 and signal-style codes stay toolchain failures.
        return _classify_native_output(raw, kind)
    return "could_not_run", f"command could not run (exit code {code})"


def _cap_text(text: str, limit: int) -> tuple[str, bool]:
    """Cap one stream's text, reporting whether anything was discarded."""
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _command_ref(
    kind: CommandKind,
    command: str,
    outcome: Outcome,
    exit_code: int | None,
    stdout: str,
    stderr: str,
    environment: EnvironmentIdentity | None,
) -> str:
    """Deterministic short reference tying a finding to its evidence record."""
    payload = "\0".join(
        [
            kind,
            command,
            outcome,
            "" if exit_code is None else str(exit_code),
            stdout,
            stderr,
            "" if environment is None else f"{environment.backend}:{environment.identity}",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _verify_plans(
    plans: Sequence[_Plan],
    *,
    config: VerifierConfig,
    sandbox: Sandbox,
    cancel: threading.Event | None,
    environment: EnvironmentIdentity,
) -> tuple[list[CommandEvidence], Outcome]:
    """Run planned commands sequentially under one shared wall-clock budget."""
    records: list[CommandEvidence] = []
    deadline = time.monotonic() + config.timeout_s
    limit = config.limits.max_output_chars
    for plan in plans:
        command = shlex.join(plan.argv)
        if plan.missing_reason is not None:
            records.append(
                CommandEvidence(
                    ref=_command_ref(
                        plan.kind, command, "could_not_run", None, "", "", environment
                    ),
                    kind=plan.kind,
                    argv=plan.argv,
                    command=command,
                    outcome="could_not_run",
                    reason=plan.missing_reason,
                    files=plan.files,
                )
            )
            continue
        if cancel is not None and cancel.is_set():
            outcome = "cancelled"
            reason = "cancelled before completion"
            raw = RawRun(cancelled=True)
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                outcome = "timeout"
                reason = "wall-clock budget exhausted"
                raw = RawRun(timed_out=True)
            else:
                raw = sandbox.run(plan.argv, timeout_s=remaining, cancel=cancel)
                outcome, reason = _classify(raw, plan.kind)
        stdout, out_truncated = _cap_text(raw.stdout, limit)
        stderr, err_truncated = _cap_text(raw.stderr, limit)
        ref = _command_ref(plan.kind, command, outcome, raw.exit_code, stdout, stderr, environment)
        records.append(
            CommandEvidence(
                ref=ref,
                kind=plan.kind,
                argv=plan.argv,
                command=command,
                outcome=outcome,
                exit_code=raw.exit_code,
                stdout=stdout,
                stderr=stderr,
                duration_s=raw.duration_s,
                truncated=raw.truncated or out_truncated or err_truncated,
                reason=reason,
                files=plan.files,
            )
        )
    return records, _aggregate_status(records)


def _failure_evidence(
    *,
    status: Outcome,
    reason: str,
    environment: EnvironmentIdentity | None = None,
) -> Evidence:
    """Build a non-clean Evidence record for a verifier that could not run."""
    return Evidence(
        commands=(),
        output="",
        results=(),
        status=status,
        environment=environment,
        reason=reason,
    )


def _missing_toolchain_evidence(plans: Sequence[_Plan]) -> Evidence:
    """Evidence for commands refused because the configured toolchain is missing."""
    records = [
        CommandEvidence(
            ref=_command_ref(plan.kind, shlex.join(plan.argv), "could_not_run", None, "", "", None),
            kind=plan.kind,
            argv=plan.argv,
            command=shlex.join(plan.argv),
            outcome="could_not_run",
            reason=plan.missing_reason,
            files=plan.files,
        )
        for plan in plans
    ]
    return Evidence(
        commands=tuple(record.command for record in records),
        output="",
        results=tuple(records),
        status="could_not_run",
        reason=plans[0].missing_reason or "toolchain missing",
    )


def _combined_output(records: Sequence[CommandEvidence]) -> str:
    """Join command stdout/stderr for the legacy top-level output field."""
    return "\n\n".join(
        "\n".join(part for part in (record.stdout, record.stderr) if part.strip())
        for record in records
    )


def _non_clean_reason(records: Sequence[CommandEvidence], status: Outcome) -> str | None:
    """Return a concrete reason for a non-clean aggregate status, if any."""
    if status not in ("could_not_run", "timeout", "cancelled"):
        return None
    reasons = [record.reason for record in records if record.outcome == status and record.reason]
    return "; ".join(dict.fromkeys(reasons)) or f"verifier completed with {status}"


def _evidence_from_records(
    records: Sequence[CommandEvidence], status: Outcome, environment: EnvironmentIdentity
) -> Evidence:
    """Assemble final Evidence from verified command records and log the outcome."""
    return Evidence(
        commands=tuple(record.command for record in records),
        output=_combined_output(records),
        results=tuple(records),
        status=status,
        environment=environment,
        reason=_non_clean_reason(records, status),
    )


def _run_verified(
    project_root: Path,
    verifier_config: VerifierConfig,
    plans: Sequence[_Plan],
    *,
    sandbox_factory: SandboxFactory | None,
    cancel: threading.Event | None,
    toolchain_root: Path | None,
) -> Evidence:
    """Prove isolation, execute the planned commands and turn failures into absence."""
    try:
        with open_sandbox(
            project_root,
            verifier_config.limits,
            sandbox_factory,
            toolchain_root=toolchain_root,
        ) as sandbox:
            proof = sandbox.prove()
            environment = EnvironmentIdentity(
                backend=proof.backend,
                identity=proof.identity or "unavailable",
                checks=proof.checks,
            )
            if not proof.proven:
                reason = f"isolation not proven: {proof.reason or 'unknown failure'}"
                log.warning("Verifier did not run: %s.", reason)
                return _failure_evidence(
                    status="could_not_run", reason=reason, environment=environment
                )
            records, status = _verify_plans(
                plans,
                config=verifier_config,
                sandbox=sandbox,
                cancel=cancel,
                environment=environment,
            )
    except Exception as exc:
        log.warning("Sandbox failed; verifier did not run.", exc_info=True)
        return _failure_evidence(
            status="could_not_run",
            reason=f"sandbox unavailable: {type(exc).__name__}: {exc}",
        )
    if not records:  # pragma: no cover - plans is non-empty when called
        return _failure_evidence(status="could_not_run", reason="no command was run")
    evidence = _evidence_from_records(records, status, environment)
    log.info(
        "Execution verifier finished.",
        commands=len(records),
        status=status,
        environment=environment.identity,
    )
    return evidence


def collect_evidence(
    project_root: Path,
    changed_files: tuple[str, ...],
    *,
    config: VerifierConfig | None = None,
    graph_db: Path | None = None,
    source_root: str = "src",
    sandbox_factory: SandboxFactory | None = None,
    cancel: threading.Event | None = None,
    toolchain_root: Path | None = None,
) -> Evidence:
    """Run trusted checks/tests in a disposable sandbox and return structured evidence.

    None is never returned: absence of a runnable command or unproven isolation
    is `could_not_run`, an explicit non-clean outcome. The old API returned
    None for every failure, which callers could not distinguish from "the stage
    is disabled"; `evidence_for` keeps None for "disabled by flag".

    `toolchain_root` is the independently trusted checkout whose `.venv` may be
    mounted read-only; when omitted the reviewed checkout's own `.venv` is not
    trusted or mounted (default Python commands then report toolchain missing).
    An interpreter target outside approved system/uv Python trees is refused.
    """
    verifier_config = config or VerifierConfig()
    if not project_root.is_dir():
        log.info("No evidence: project root missing.", project_root=str(project_root))
        return _failure_evidence(status="could_not_run", reason="project root is missing")
    files = _files_inside(project_root, changed_files, verifier_config.file_suffixes)
    if not files:
        log.info(
            "No evidence: no changed eligible file inside the repository.",
            changed=len(changed_files),
        )
        return _failure_evidence(
            status="could_not_run", reason="no changed eligible file inside the repository"
        )
    tests = select_tests(
        project_root,
        files,
        graph_db=graph_db,
        source_root=source_root,
        full_suite=verifier_config.full_suite,
        max_test_files=verifier_config.max_test_files,
    )
    plans, refusal = _plan_commands(
        verifier_config,
        project_root,
        files,
        tests,
        toolchain_root=toolchain_root,
    )
    if refusal is not None or not plans:
        reason = refusal or "no verifier command applies to the changed files"
        log.info("No evidence: %s.", reason)
        return _failure_evidence(status="could_not_run", reason=reason)
    if all(plan.missing_reason is not None for plan in plans):
        evidence = _missing_toolchain_evidence(plans)
        log.warning("Verifier could not run: %s.", evidence.reason)
        return evidence
    return _run_verified(
        project_root,
        verifier_config,
        plans,
        sandbox_factory=sandbox_factory,
        cancel=cancel,
        toolchain_root=toolchain_root,
    )


def evidence_status_for(evidence: Evidence | None) -> VerifierStatus:
    """Map Evidence to the ReviewResult status vocabulary."""
    if evidence is None:
        return "off"
    return evidence.effective_status()


def _output_mentions_file(result: CommandEvidence, file_path: str) -> bool:
    """Whether a command's output names one complete repository-relative path.

    The path may appear either bare or as ``/work/<path>`` (the sandbox root),
    but never as a suffix of another path such as ``other/a.py``.
    """
    combined = f"{result.stdout}\n{result.stderr}"
    path = re.escape(file_path)
    pattern = rf"(?:(?<![\w./-])|(?<=/work/)){path}(?=:|\b)"
    return re.search(pattern, combined) is not None


def _output_mentions_finding(result: CommandEvidence, finding: Finding) -> bool:
    """Whether a checker's output names this complete finding path and line.

    A substring check matched `a.py` inside `extra.py` and `a.py:1` inside
    `a.py:10:5: F401`; match the complete path token and digits instead.
    """
    if finding.line is None:
        return _output_mentions_file(result, finding.file)
    combined = f"{result.stdout}\n{result.stderr}"
    path = re.escape(finding.file)
    pattern = rf"(?:(?<![\w./-])|(?<=/work/)){path}:{finding.line}(?!\d)"
    return re.search(pattern, combined) is not None


def _result_priority(result: CommandEvidence, finding: Finding) -> int | None:
    """Priority of a failed result as evidence for one finding (lower wins).

    A repro only backs a finding on one of its changed files; when the repro
    covers several changed files, the output must name that file so one file's
    failure cannot claim every finding in the PR.
    """
    if result.outcome != "ran_failed":
        return None
    if (
        result.kind == "repro"
        and finding.file in result.files
        and (len(result.files) == 1 or _output_mentions_file(result, finding.file))
    ):
        return 0
    if result.kind == "test" and finding.file in result.files:
        # One command may cover several changed sources when a test file (or a
        # scope group) references all of them. Membership alone cannot say
        # which source failed, so only boost an unmentioned source when the
        # target covers a single non-test source.
        sources = tuple(f for f in result.files if not is_test_path(f))
        if len(sources) <= 1 or _output_mentions_file(result, finding.file):
            return 1
    if result.kind in ("typecheck", "lint") and _output_mentions_finding(result, finding):
        return 2
    return None


def _best_evidence(finding: Finding, results: Sequence[CommandEvidence]) -> CommandEvidence | None:
    """The highest-priority command that backs one finding, if any."""
    matched = [
        (priority, result)
        for result in results
        if (priority := _result_priority(result, finding)) is not None
    ]
    if not matched:
        return None
    matched.sort(key=lambda item: item[0])  # type: ignore[arg-type,return-value]
    return matched[0][1]


def _finding_update(finding: Finding, result: CommandEvidence | None) -> dict[str, object]:
    """Verifier-owned fields and confidence update for one annotated finding."""
    if result is None:
        return {"evidence_kind": "static", "repro_command": None, "evidence_ref": None}
    update: dict[str, object] = {
        "evidence_kind": result.evidence_kind,
        "repro_command": result.command,
        "evidence_ref": result.ref,
    }
    if result.kind in ("test", "repro"):
        update["confidence"] = min(100, finding.confidence + EVIDENCE_CONFIDENCE_BONUS)
    return update


def annotate_findings(findings: Sequence[Finding], evidence: Evidence | None) -> list[Finding]:
    """Attach evidence_kind/repro_command/evidence_ref to every finding (#786).

    Priority is repro > targeted test > typecheck/lint > static. Only a command
    that actually ran and failed (exit 1) backs a finding; `could_not_run`,
    `timeout`, `cancelled` and `ran_clean` never count as confirming evidence.
    A failing targeted test or successful reproduction raises confidence;
    everything else is left as the finder/skeptic set it. No finding is dropped
    here — absence of evidence never refutes a claim.
    """
    results = evidence.results if evidence is not None else ()
    return [
        finding.model_copy(update=_finding_update(finding, _best_evidence(finding, results)))
        for finding in findings
    ]


def apply_evidence(result: ReviewResult, evidence: Evidence | None) -> ReviewResult:
    """Return a ReviewResult carrying verifier status and evidence-backed findings.

    With no evidence (`None`) the verifier-owned fields are reset rather than
    trusted from the input, so a stale result can never keep a claimed
    execution status or evidence kind.
    """
    if evidence is None:
        return result.model_copy(
            update={
                "findings": [
                    finding.model_copy(
                        update={
                            "evidence_kind": None,
                            "repro_command": None,
                            "evidence_ref": None,
                        }
                    )
                    for finding in result.findings
                ],
                "verifier_status": "off",
                "verifier_note": None,
            }
        )
    status = evidence_status_for(evidence)
    note = evidence.reason if status in ("could_not_run", "timeout", "cancelled") else None
    return result.model_copy(
        update={
            "findings": annotate_findings(result.findings, evidence),
            "verifier_status": status,
            "verifier_note": note,
        }
    )


def _env_timeout(raw: str) -> float:
    """Parse the optional wall-clock timeout override safely."""
    if not raw:
        return float(EVIDENCE_TIMEOUT_S)
    try:
        parsed = float(raw)
    except ValueError:
        log.warning("Invalid verifier timeout; using default.", value=raw)
        return float(EVIDENCE_TIMEOUT_S)
    if not math.isfinite(parsed) or parsed <= 0:
        log.warning("Non-finite or non-positive verifier timeout; using default.", value=raw)
        return float(EVIDENCE_TIMEOUT_S)
    return parsed


def _env_repro(raw: str) -> tuple[str, ...] | None:
    """Parse the optional trusted reproduction command into argv.

    Malformed quoting is a configuration error, not a silent drop: silently
    ignoring the repro would let a run report `ran_clean` while never running
    the command the operator asked for.
    """
    if not raw:
        return None
    try:
        argv = tuple(shlex.split(raw))
    except ValueError as exc:
        _msg = f"invalid {REPRO_COMMAND_FLAG}: {exc}"
        raise ValueError(_msg) from exc
    return argv or None


def verifier_config_from_env(env: Mapping[str, str]) -> VerifierConfig:
    """Build trusted verifier config from operator environment variables."""
    timeout_s = _env_timeout((env.get(TIMEOUT_FLAG) or "").strip())
    return VerifierConfig(
        timeout_s=timeout_s,
        full_suite=(env.get(FULL_SUITE_FLAG) or "").strip() == "1",
        repro_command=_env_repro((env.get(REPRO_COMMAND_FLAG) or "").strip()),
        limits=SandboxLimits(timeout_s=timeout_s, cpu_s=max(1, math.ceil(timeout_s))),
    )


async def evidence_for(
    collector: "SourceCollector",
    env: Mapping[str, str],
    *,
    graph_db: Path | None = None,
    source_root: str = "src",
    sandbox_factory: SandboxFactory | None = None,
    toolchain_root: Path | None = None,
) -> Evidence | None:
    """Evidence for a review, or None when the stage is switched off.

    The single seam every review path uses, so "is the flag on" is decided in
    one place rather than at four call sites that could drift. When on, it
    always returns Evidence (possibly with a non-clean status); None means the
    optional stage was disabled.

    Async, with the verifier on a worker thread. Every caller is inside the
    event loop, and `collect_evidence` blocks for up to the command budget —
    two minutes of a frozen loop, during which the concurrent skeptic calls this
    feature exists to improve would simply stop. Cancellation sets the
    cooperative cancel event and re-raises so the thread kills its child.
    """
    if (env.get(EVIDENCE_FLAG) or "").strip() != "1":
        log.info("Evidence disabled.", flag=EVIDENCE_FLAG)
        return None
    try:
        config = verifier_config_from_env(env)
    except ValueError as exc:
        log.warning("Verifier configuration refused; no execution evidence.", error=str(exc))
        return _failure_evidence(
            status="could_not_run", reason=f"verifier configuration refused: {exc}"
        )
    cancel = threading.Event()
    try:
        return await asyncio.to_thread(
            collect_evidence,
            collector.project_root,
            tuple(collector.get_changed_source_files()),
            config=config,
            graph_db=graph_db,
            source_root=source_root,
            sandbox_factory=sandbox_factory,
            cancel=cancel,
            toolchain_root=toolchain_root,
        )
    except asyncio.CancelledError:
        cancel.set()
        raise


async def evidence_for_context(collector: object, env: Mapping[str, str]) -> Evidence | None:
    """Collect evidence using an optional Collector's source and graph DB."""
    source = getattr(collector, "source", collector)
    graph = getattr(collector, "graph", None)
    graph_db: Path | None = None
    source_root = "src"
    if graph is not None:
        source_root = str(getattr(graph, "source_root", "src"))
        has_db = getattr(graph, "has_db", None)
        candidate = getattr(graph, "db_path", None)
        if callable(has_db) and has_db() and isinstance(candidate, Path):
            graph_db = candidate
    project_root = getattr(source, "project_root", None)
    changed = getattr(source, "get_changed_source_files", None)
    if not isinstance(project_root, Path) or not callable(changed):
        log.warning("Evidence skipped: collector lacks source attributes.")
        if (env.get(EVIDENCE_FLAG) or "").strip() == "1":
            return _failure_evidence(
                status="could_not_run", reason="collector lacks source attributes"
            )
        return None
    source_collector = cast("SourceCollector", source)
    toolchain_root = getattr(source, "toolchain_root", None)
    return await evidence_for(
        source_collector,
        env,
        graph_db=graph_db,
        source_root=source_root,
        toolchain_root=toolchain_root if isinstance(toolchain_root, Path) else None,
    )
