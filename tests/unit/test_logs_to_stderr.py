"""Logs go to stderr at the entry points; stdout carries only what a command prints (#619).

structlog's default logger writes to stdout, which nothing configured: `cgis
ingest`'s info lines landed among its own output, and the MCP server relied on
the SDK diverting fd 1 during a stdio session to keep JSON-RPC clean.
"""

import ast
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
import structlog

from cgis import log_to_stderr


def _run(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)


def test_cgis_ingest_logs_to_stderr(tmp_path: Path) -> None:
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
    argv = ["cgis", "ingest", str(tmp_path / "w"), "--output", str(tmp_path / "g.db")]
    result = _run(f"import sys\nfrom cgis.cli import app\nsys.argv = {argv!r}\napp()\n")
    assert result.returncode == 0, result.stderr
    assert "Resolution complete" in result.stderr
    assert "Resolution complete" not in result.stdout
    assert "[info" not in result.stdout


def test_the_mcp_server_logs_to_stderr_without_the_sdk() -> None:
    """Outside a stdio session — at import, or under an SDK that does not divert fd 1."""
    result = _run(
        "import structlog\n"
        "import cgis.api.mcp_server\n"
        "structlog.get_logger('probe').info('probe-line')\n"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "probe-line" in result.stderr


def test_importing_cgis_as_a_library_leaves_logging_alone() -> None:
    """A host that imports cgis keeps its own logging: only the entry points configure it."""
    result = _run(
        "import structlog\n"
        "import cgis.pipeline, cgis.languages\n"
        "structlog.get_logger('probe').info('probe-line')\n"
    )
    assert result.returncode == 0, result.stderr
    assert "probe-line" in result.stdout  # structlog's own default, untouched


def test_logs_follow_stderr_as_it_is_when_they_are_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bound at configure time, a later sys.stderr swap (a closed capture) broke logging."""
    log_to_stderr()
    try:
        swapped = io.StringIO()
        monkeypatch.setattr(sys, "stderr", swapped)
        structlog.get_logger("probe").info("late-line")
        assert "late-line" in swapped.getvalue()
    finally:
        structlog.reset_defaults()


def test_log_colours_follow_stderr_not_stdout() -> None:
    """#622 review: structlog picks colours from stdout; with logs on stderr that put ANSI
    escapes into `cgis ingest 2>ingest.log` run from a terminal. Here stdout is a terminal
    and stderr a pipe: no escapes."""
    import os  # noqa: PLC0415

    pty = pytest.importorskip("pty")  # no pty on Windows

    leader, follower = pty.openpty()
    env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "NO_COLOR")}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import cgis, structlog\n"
            "cgis.log_to_stderr()\n"
            "structlog.get_logger('p').info('line')\n",
        ],
        stdout=follower,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        check=False,
    )
    os.close(follower)
    os.close(leader)
    assert result.returncode == 0, result.stderr
    assert "line" in result.stderr
    assert "\x1b[" not in result.stderr


def test_a_snapshot_on_stdout_is_json() -> None:
    """#622 review: `graph_identity.py snapshot` without --out mixed JSON with pipeline logs."""
    repo = Path(__file__).resolve().parent.parent.parent
    corpus = repo / "tests" / "fixtures" / "graph_identity_go" / "corpus"
    script = repo / "scripts" / "graph_identity.py"
    result = subprocess.run(
        [sys.executable, str(script), "snapshot", str(corpus), "--root", "go=."],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "go" in json.loads(result.stdout)


def test_a_logger_made_before_the_swap_follows_it_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gemini on #622: a module-level `structlog.getLogger(__name__)` made at import.

    It is a lazy proxy and loggers are not cached, so the factory — and with it
    sys.stderr — is read again on every call.
    """
    log_to_stderr()
    try:
        made_at_import = structlog.getLogger("probe")
        made_at_import.info("before-swap")  # a cached logger would keep this stream
        swapped = io.StringIO()
        monkeypatch.setattr(sys, "stderr", swapped)
        made_at_import.info("after-swap")
        assert "after-swap" in swapped.getvalue()
    finally:
        structlog.reset_defaults()


def _imports_cgis(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            alias.name == "cgis" or alias.name.startswith("cgis.") for alias in node.names
        ):
            return True
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and (node.module == "cgis" or node.module.startswith("cgis."))
        ):
            return True
    return False


def _is_main_guard(node: ast.AST) -> bool:
    if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
        return False
    if len(node.test.ops) != 1 or not isinstance(node.test.ops[0], ast.Eq):
        return False
    sides = [node.test.left, *node.test.comparators]
    return any(isinstance(side, ast.Name) and side.id == "__name__" for side in sides) and any(
        isinstance(side, ast.Constant) and side.value == "__main__" for side in sides
    )


def _configures_logging_first(body: list[ast.stmt]) -> bool:
    if not body or not isinstance(first := body[0], ast.Expr):
        return False
    call = first.value
    if not isinstance(call, ast.Call):
        return False
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "cgis"
        and func.attr == "log_to_stderr"
        and not call.args
        and not call.keywords
    )


def _scripts_missing_entry_point_logging(scripts: Path) -> list[str]:
    missing: list[str] = []
    for path in sorted(scripts.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if not _imports_cgis(tree):
            continue
        guards = [node for node in ast.walk(tree) if _is_main_guard(node)]
        if guards and not all(_configures_logging_first(guard.body) for guard in guards):
            missing.append(path.name)
    return missing


def test_a_comment_or_late_call_does_not_satisfy_the_entry_point_check(
    tmp_path: Path,
) -> None:
    (tmp_path / "comment.py").write_text(
        'import cgis\nif __name__ == "__main__":\n    # cgis.log_to_stderr()\n    main()\n',
        encoding="utf-8",
    )
    (tmp_path / "late.py").write_text(
        'import cgis\nif __name__ == "__main__":\n    main()\n    cgis.log_to_stderr()\n',
        encoding="utf-8",
    )
    (tmp_path / "ok.py").write_text(
        'import cgis\nif __name__ == "__main__":\n    cgis.log_to_stderr()\n    main()\n',
        encoding="utf-8",
    )
    (tmp_path / "no_cgis.py").write_text(
        'if __name__ == "__main__":\n    main()\n', encoding="utf-8"
    )
    assert _scripts_missing_entry_point_logging(tmp_path) == ["comment.py", "late.py"]


def test_every_script_entry_point_logs_to_stderr() -> None:
    """#622/#623 review: the same bug in a third script (guardian_review prints its review to
    stdout, where guardian logs landed). Made structural: a script that runs as a program
    and imports cgis configures logging as the first statement of its `__main__` guard,
    so a comment or a late call cannot satisfy it."""
    scripts = Path(__file__).resolve().parent.parent.parent / "scripts"
    missing = _scripts_missing_entry_point_logging(scripts)
    assert not missing, f"scripts that print while cgis logs to stdout: {missing}"


def test_with_no_stderr_logs_never_reach_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gemini on #622: pythonw has no stderr, and `PrintLogger(None)` writes to stdout."""
    log_to_stderr()
    try:
        monkeypatch.setattr(sys, "stderr", None)
        captured = io.StringIO()
        monkeypatch.setattr(sys, "stdout", captured)
        structlog.get_logger("probe").info("no-stderr-line")
        assert "no-stderr-line" not in captured.getvalue()
    finally:
        structlog.reset_defaults()
