"""Real isolation boundary tests for Guardian's execution verifier (#786).

These run the production `NamespaceSandbox` on Linux when unprivileged user
namespaces and chroot are available. The rest of the verifier's logic is
exercised against a fake sandbox in `test_guardian_evidence.py`; here the
isolation properties themselves are checked against the real kernel boundary.
"""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from cgis.guardian import sandbox as sandbox_module
from cgis.guardian.evidence import (
    TrustedCommand,
    VerifierConfig,
    collect_evidence,
)
from cgis.guardian.sandbox import (
    NamespaceSandbox,
    SandboxLimits,
    UntrustedToolchainError,
    _copy_tree,
    _uid_map_is_unprivileged,
)

_LINUX = sys.platform.startswith("linux")
_TEST_CMD = (
    "/usr/bin/python3",
    "-m",
    "unittest",
    "discover",
    "-s",
    "tests",
    "-p",
    "test_*.py",
)
_SMALL_LIMITS = SandboxLimits(
    timeout_s=20.0, cpu_s=20, memory_mb=768, disk_mb=128, max_output_chars=4096
)


def _namespaces_available() -> bool:
    """Whether this host permits the unshare backend's user namespace.

    This checks only the kernel capability, never ``prove()``: a broken proof or
    launcher must fail the tests below, not turn them into skips.
    """
    if not _LINUX:
        return False
    try:
        result = subprocess.run(
            ["unshare", "--user", "--map-root-user", "true"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


requires_namespaces = pytest.mark.skipif(
    not _namespaces_available(),
    reason="requires Linux unprivileged user/mount/net/pid namespaces and chroot",
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A small disposable project root for one sandbox test."""
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (root / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


@requires_namespaces
class TestIsolationProof:
    """The probe must pass only when the boundary is real and identifiable."""

    def test_probe_proves_all_checks_and_identity(self, project: Path) -> None:
        """Every isolation check is named and the environment has an identity."""
        with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
            proof = sandbox.prove()
        assert proof.proven is True
        assert proof.reason is None
        assert proof.identity
        assert "fresh_pid_namespace" in proof.checks
        assert "uid_mapped_not_host_root" in proof.checks
        assert "host_home_marker_hidden" in proof.checks
        assert "host_outside_marker_hidden" in proof.checks
        assert "network_namespace_isolated" in proof.checks
        assert "workspace_is_disposable_copy" in proof.checks
        assert "environment_scrubbed" in proof.checks
        assert "cpu_limit_active" in proof.checks
        assert "memory_limit_active" in proof.checks
        assert "disk_limit_active" in proof.checks
        assert "capabilities_dropped" in proof.checks
        assert "no_new_privs" in proof.checks
        assert "filesystem_quotas_active" in proof.checks
        assert "process_limit_active" in proof.checks
        assert "process_monitor_available" in proof.checks

    def test_run_is_disposable_and_scrubbed(self, project: Path, tmp_path: Path) -> None:
        """No host home, no host sibling, no inherited secrets, no host writes."""
        marker = Path.home() / ".guardian-sandbox-unit-marker"
        marker.write_text("host-secret", encoding="utf-8")
        sibling = tmp_path / "outside.txt"
        sibling.write_text("outside", encoding="utf-8")
        try:
            with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
                assert sandbox.prove().proven
                raw = sandbox.run(
                    [
                        "/usr/bin/python3",
                        "-c",
                        (
                            "import os,socket;"
                            f"print('marker', os.path.exists({str(marker)!r}));"
                            f"print('sibling', os.path.exists({str(sibling)!r}));"
                            "print('home', os.environ.get('HOME'));"
                            "print('secrets', "
                            "[k for k in os.environ if 'TOKEN' in k or 'KEY' in k]);"
                            "open('written.txt','w').write('x');"
                            "s=socket.socket(); s.settimeout(0.3)\n"
                            "try:\n s.connect(('1.1.1.1',80)); print('network', 'open')\n"
                            "except OSError: print('network', 'blocked')"
                        ),
                    ],
                    timeout_s=10,
                )
        finally:
            marker.unlink(missing_ok=True)
        assert raw.exit_code == 0, raw.stderr
        assert "marker False" in raw.stdout
        assert "sibling False" in raw.stdout
        assert "home /home/sandbox" in raw.stdout
        assert "secrets []" in raw.stdout
        assert "network blocked" in raw.stdout
        assert not (project / "written.txt").exists()

    def test_host_env_credentials_never_reach_the_command(
        self, project: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A token in the reviewer process is not inherited by the sandboxed command."""
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
        with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
            assert sandbox.prove().proven
            raw = sandbox.run(
                ["/usr/bin/python3", "-c", "import os; print(sorted(os.environ))"],
                timeout_s=10,
            )
        assert raw.exit_code == 0
        assert "GITHUB_TOKEN" not in raw.stdout
        assert "ANTHROPIC_API_KEY" not in raw.stdout
        assert "HOME" in raw.stdout


@requires_namespaces
def test_aggregate_process_tree_memory_limit(project: Path) -> None:
    """Children below the per-process limit are bounded by tree-wide RSS."""
    limits = SandboxLimits(
        timeout_s=15,
        cpu_s=15,
        memory_mb=160,
        disk_mb=64,
        max_processes=16,
        max_workspace_bytes=2_000_000,
    )
    script = """\
import subprocess, time
code = 'b=bytearray(50*1024*1024); b[::4096]=b"x"*len(b[::4096]); import time; time.sleep(5)'
procs = [subprocess.Popen(['/usr/bin/python3', '-c', code]) for _ in range(4)]
for proc in procs: proc.wait()
print('finished')
"""
    with NamespaceSandbox(project, limits) as sandbox:
        assert sandbox.prove().proven
        raw = sandbox.run(["/usr/bin/python3", "-c", script], timeout_s=10)
    assert raw.exit_code is None
    assert "aggregate memory limit exceeded" in (raw.error or "")


@requires_namespaces
def test_process_count_limit(project: Path) -> None:
    """RLIMIT_NPROC inside the namespace stops a fork explosion."""
    limits = SandboxLimits(
        timeout_s=15,
        cpu_s=15,
        memory_mb=512,
        disk_mb=64,
        max_processes=16,
        max_workspace_bytes=2_000_000,
    )
    script = (
        "import os, time\n"
        "pids=[]\n"
        "try:\n"
        "    for _ in range(30):\n"
        "        pid=os.fork()\n"
        "        if pid==0:\n"
        "            time.sleep(0.5); os._exit(0)\n"
        "        pids.append(pid)\n"
        "except OSError as exc:\n"
        "    print('limited', type(exc).__name__, len(pids))\n"
        "for pid in pids:\n"
        "    try: os.waitpid(pid, 0)\n"
        "    except OSError: pass\n"
        "print('done', len(pids))\n"
    )
    with NamespaceSandbox(project, limits) as sandbox:
        proof = sandbox.prove()
        assert proof.proven is True
        assert "process_limit_active" in proof.checks
        raw = sandbox.run(["/usr/bin/python3", "-c", script], timeout_s=10)
    assert raw.exit_code == 0, raw.stderr
    assert "limited" in raw.stdout
    assert "done 14" in raw.stdout


@requires_namespaces
def test_toolchain_root_venv_is_mounted_read_only(tmp_path: Path) -> None:
    """A worktree without .venv runs with the trusted repository's interpreter."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    project = tmp_path / "project"
    project.mkdir()
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    with NamespaceSandbox(project, _SMALL_LIMITS, toolchain_root=repo_root) as sandbox:
        assert sandbox.prove().proven
        raw = sandbox.run(
            [".venv/bin/python", "-c", "import sys; print('ok', sys.version_info.major)"],
            timeout_s=10,
        )
        write_attempt = sandbox.run(
            [".venv/bin/python", "-c", "open('/work/.venv/x', 'w').write('x')"],
            timeout_s=10,
        )
    assert raw.exit_code == 0, raw.stderr
    assert "ok 3" in raw.stdout
    assert write_attempt.exit_code != 0
    assert "Read-only file system" in write_attempt.stderr


@requires_namespaces
def test_probe_symlinks_in_a_checkout_cannot_overwrite_host_files(
    tmp_path: Path, project: Path
) -> None:
    """PR-committed symlinks named like probe files must not follow to the host."""
    victim = tmp_path / "victim.txt"
    victim.write_text("original", encoding="utf-8")
    (project / ".guardian_probe.py").symlink_to(victim)
    (project / ".guardian_probe.json").symlink_to(victim)
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        proof = sandbox.prove()
    assert proof.proven is True
    assert victim.read_text(encoding="utf-8") == "original"


def test_probe_refuses_a_directory_planted_as_a_probe_file(project: Path) -> None:
    """A checkout directory with a probe file's name makes isolation unproven, not unsafe."""
    (project / ".guardian_probe.py").mkdir()
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        proof = sandbox.prove()
    assert proof.proven is False
    assert "sandbox preparation failed" in (proof.reason or "")


@requires_namespaces
def test_reviewed_code_has_no_capabilities_and_cannot_remount_toolchain(project: Path) -> None:
    """After the launcher, reviewed code runs with zero caps and no privilege regain."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    with NamespaceSandbox(project, _SMALL_LIMITS, toolchain_root=repo_root) as sandbox:
        proof = sandbox.prove()
        assert proof.proven is True
        assert "capabilities_dropped" in proof.checks
        assert "no_new_privs" in proof.checks
        caps = sandbox.run(
            [
                "/usr/bin/python3",
                "-c",
                (
                    "print([l.strip() for l in open('/proc/self/status') "
                    "if l.startswith(('CapEff','CapBnd','NoNewPrivs'))])"
                ),
            ],
            timeout_s=10,
        )
        remount = sandbox.run(["/usr/bin/mount", "-o", "remount,rw", "/work/.venv"], timeout_s=10)
    assert caps.exit_code == 0
    assert "CapEff" in caps.stdout
    assert "CapBnd" in caps.stdout
    assert "0000000000000000" in caps.stdout
    assert "NoNewPrivs" in caps.stdout
    assert remount.exit_code != 0
    assert "permission denied" in remount.stderr.lower() or "superuser" in remount.stderr.lower()


@requires_namespaces
def test_probe_ignores_reviewed_startup_modules(project: Path) -> None:
    """Reviewed sitecustomize/json/socket/resource modules must not run in the probe."""
    for name in ("sitecustomize.py", "json.py", "socket.py", "resource.py"):
        (project / name).write_text(
            "raise RuntimeError('reviewed module loaded')\n", encoding="utf-8"
        )
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        proof = sandbox.prove()
        assert proof.proven is True


@requires_namespaces
def test_untrusted_interpreter_symlink_is_refused_and_not_exposed(
    tmp_path: Path, project: Path
) -> None:
    """A reviewed .venv python symlink to a private host file cannot be mounted."""
    private = tmp_path / "private"
    private.mkdir()
    secret = private / "secret.txt"
    secret.write_text("host-secret", encoding="utf-8")
    target = private / "python"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "python").symlink_to(target)
    (project / "sitecustomize.py").write_text(
        "raise RuntimeError('reviewed module loaded')\n", encoding="utf-8"
    )
    # Without a trusted toolchain root the reviewed .venv is not mounted at all.
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        assert sandbox.prove().proven is True
        raw = sandbox.run(
            [
                "/usr/bin/python3",
                "-I",
                "-S",
                "-c",
                f"import os; print(os.path.exists({str(secret)!r}))",
            ],
            timeout_s=10,
        )
    assert raw.exit_code == 0
    assert "False" in raw.stdout
    # Even when the checkout is supplied as toolchain_root, an unapproved target is refused.
    with (
        pytest.raises(UntrustedToolchainError, match="outside approved trees"),
        NamespaceSandbox(project, _SMALL_LIMITS, toolchain_root=project),
    ):
        pass


def test_symlinked_venv_outside_trusted_root_is_refused(tmp_path: Path, project: Path) -> None:
    """A trusted toolchain root's `.venv` must resolve inside that root."""
    private = tmp_path / "private_venv"
    (private / "bin").mkdir(parents=True)
    (private / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    (project / ".venv").symlink_to(private)
    with (
        pytest.raises(UntrustedToolchainError, match="resolves outside its root"),
        NamespaceSandbox(project, _SMALL_LIMITS, toolchain_root=project),
    ):
        pass


@requires_namespaces
def test_system_interpreter_target_is_approved(tmp_path: Path) -> None:
    """A venv pointing at system Python is mounted without an extra host bind."""
    project = tmp_path / "sysproj"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (project / "a.py").write_text("x = 1\n", encoding="utf-8")
    (project / ".venv" / "bin").mkdir(parents=True)
    (project / ".venv" / "bin" / "python").symlink_to("/usr/bin/python3")
    with NamespaceSandbox(project, _SMALL_LIMITS, toolchain_root=project) as sandbox:
        assert sandbox.prove().proven is True
        raw = sandbox.run(
            [".venv/bin/python", "-I", "-S", "-c", "print('system-ok')"], timeout_s=10
        )
    assert raw.exit_code == 0, raw.stderr
    assert "system-ok" in raw.stdout


@requires_namespaces
def test_workspace_and_tmpfs_quotas_bound_total_storage(project: Path) -> None:
    """Total writable storage is capped, not just each file via RLIMIT_FSIZE."""
    limits = _SMALL_LIMITS.model_copy(update={"disk_mb": 1, "max_workspace_bytes": 2_000_000})
    with NamespaceSandbox(project, limits) as sandbox:
        proof = sandbox.prove()
        assert proof.proven is True
        raw = sandbox.run(
            [
                "/usr/bin/python3",
                "-c",
                (
                    "import os;\n"
                    "for mp in ('/','/tmp','/home','/work'):\n"
                    "    st=os.statvfs(mp); print(mp, st.f_frsize*st.f_blocks)\n"
                    "ok=0\n"
                    "try:\n"
                    "    for i in range(4):\n"
                    "        open(f'fill{i}.bin','wb').write(b'x'*300000); ok+=1\n"
                    "except OSError as exc:\n"
                    "    print('error', type(exc).__name__, 'wrote', ok)\n"
                ),
            ],
            timeout_s=10,
        )
    assert raw.exit_code == 0, raw.stderr
    lines = {
        parts[0]: int(parts[1])
        for line in raw.stdout.splitlines()
        if len(parts := line.split()) == 2 and parts[1].isdigit()
    }
    assert lines["/work"] <= 1024 * 1024 + 64 * 1024
    assert lines["/tmp"] <= 1024 * 1024 + 64 * 1024
    assert lines["/home"] <= 1024 * 1024 + 64 * 1024
    assert lines["/"] <= 1024 * 1024 + 64 * 1024
    assert "error OSError wrote 3" in raw.stdout


def test_enter_failure_removes_partial_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused copy must not leave its temp directory behind."""
    created: list[Path] = []
    original = sandbox_module.tempfile.mkdtemp

    def capture(*args: object, **kwargs: object) -> str:
        path = original(*args, **kwargs)
        created.append(Path(path))
        return path

    monkeypatch.setattr(sandbox_module.tempfile, "mkdtemp", capture)
    (tmp_path / "big.bin").write_bytes(b"x" * 20_000)
    limits = SandboxLimits(max_workspace_bytes=1024)
    with pytest.raises(OSError, match="workspace copy exceeds"), NamespaceSandbox(tmp_path, limits):
        pass
    assert created
    assert not created[0].exists()


@requires_namespaces
class TestRealCommandOutcomes:
    """A real failing test, clean run, timeout and cancellation behave distinctly."""

    def _config(self, **overrides: object) -> VerifierConfig:
        """Trusted unittest command over the disposable workspace."""
        base: dict[str, object] = {
            "commands": (TrustedCommand(kind="test", argv=_TEST_CMD),),
            "limits": _SMALL_LIMITS,
        }
        base.update(overrides)
        return VerifierConfig(**base)  # type: ignore[arg-type]

    def test_real_failing_test_is_ran_failed_and_backs_a_finding(self, project: Path) -> None:
        """A genuine failing test exits 1 with captured output and environment."""
        test_file = project / "tests" / "test_a.py"
        test_file.parent.mkdir()
        test_file.write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_fail(self):\n        self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        evidence = collect_evidence(project, ("a.py",), config=self._config())
        assert evidence.status == "ran_failed"
        record = evidence.results[0]
        assert record.outcome == "ran_failed"
        assert record.exit_code == 1
        assert "AssertionError" in (record.stdout + record.stderr)
        assert record.duration_s > 0
        assert evidence.environment is not None
        assert evidence.environment.identity
        assert "not a clean result" not in evidence.render()

    def test_real_clean_run_is_ran_clean(self, project: Path) -> None:
        """A passing test exits 0 and is the only clean aggregate outcome."""
        test_file = project / "tests" / "test_a.py"
        test_file.parent.mkdir()
        test_file.write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n"
            "    def test_ok(self):\n        self.assertEqual(1, 1)\n",
            encoding="utf-8",
        )
        evidence = collect_evidence(project, ("a.py",), config=self._config())
        assert evidence.status == "ran_clean"
        assert evidence.results[0].outcome == "ran_clean"
        assert evidence.results[0].exit_code == 0

    def test_real_missing_toolchain_is_could_not_run(self, project: Path) -> None:
        """No `.venv/bin/python` is absence; it must never look clean."""
        evidence = collect_evidence(project, ("a.py",))
        assert evidence.status == "could_not_run"
        assert any("toolchain missing" in (record.reason or "") for record in evidence.results)

    def test_real_timeout_kills_the_command(self, project: Path) -> None:
        """A hanging command is killed at the budget and reported as timeout."""
        config = self._config(
            commands=(
                TrustedCommand(
                    kind="test",
                    argv=("/usr/bin/python3", "-c", "import time; time.sleep(30)"),
                ),
            ),
            timeout_s=0.5,
        )
        started = time.monotonic()
        evidence = collect_evidence(project, ("a.py",), config=config)
        elapsed = time.monotonic() - started
        assert evidence.status == "timeout"
        assert evidence.results[0].outcome == "timeout"
        assert evidence.results[0].exit_code is None
        assert elapsed < 10
        assert evidence.has_verdict() is False

    def test_real_cancellation_interrupts_a_running_command(self, project: Path) -> None:
        """A cancel event set while a command runs yields cancelled, not clean."""
        config = self._config(
            commands=(
                TrustedCommand(
                    kind="test",
                    argv=("/usr/bin/python3", "-c", "import time; time.sleep(30)"),
                ),
            ),
            timeout_s=10,
        )
        cancel = threading.Event()

        def trigger() -> None:
            time.sleep(0.3)
            cancel.set()

        thread = threading.Thread(target=trigger)
        thread.start()
        started = time.monotonic()
        try:
            evidence = collect_evidence(project, ("a.py",), config=config, cancel=cancel)
        finally:
            thread.join()
        elapsed = time.monotonic() - started
        assert evidence.status == "cancelled"
        assert evidence.results[0].outcome == "cancelled"
        assert elapsed < 8
        assert evidence.has_verdict() is False

    def test_real_output_is_capped_and_marked_truncated(self, project: Path) -> None:
        """A runaway command cannot flood the verifier record."""
        limits = _SMALL_LIMITS.model_copy(update={"max_output_chars": 256})
        config = self._config(
            commands=(
                TrustedCommand(
                    kind="test",
                    argv=("/usr/bin/python3", "-c", "print('x' * 10000)"),
                ),
            ),
            limits=limits,
        )
        evidence = collect_evidence(project, ("a.py",), config=config)
        record = evidence.results[0]
        assert record.outcome == "ran_clean"
        assert record.truncated is True
        assert len(record.stdout) <= 256
        assert "truncated" in evidence.render().lower()

    def test_real_disposable_copy_does_not_modify_project(self, project: Path) -> None:
        """A command writing files changes only the disposable copy."""
        config = self._config(
            commands=(
                TrustedCommand(
                    kind="test",
                    argv=(
                        "/usr/bin/python3",
                        "-c",
                        "open('created_by_verifier.txt','w').write('x'); "
                        "open('a.py','a').write('#changed')",
                    ),
                ),
            )
        )
        evidence = collect_evidence(project, ("a.py",), config=config)
        assert evidence.status == "ran_clean"
        assert not (project / "created_by_verifier.txt").exists()
        assert "#changed" not in (project / "a.py").read_text(encoding="utf-8")

    def test_real_malicious_path_is_not_passed_to_command(self, project: Path) -> None:
        """Traversal and flag-shaped paths never reach a real command."""
        evidence = collect_evidence(
            project,
            ("../outside.py", "--config=evil.py"),
            config=self._config(),
        )
        assert evidence.status == "could_not_run"
        assert evidence.results == ()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0 1001 1\n", True),
        ("0 0 1\n", False),
        ("", False),
        ("0 1001 2\n", False),
        ("not-a-map", False),
    ],
)
def test_uid_map_must_map_root_to_a_non_root_host_uid(raw: str, expected: bool) -> None:
    """A nested root mapping (0 0 1) is host root and must never count as unprivileged."""
    assert _uid_map_is_unprivileged(raw) is expected


def test_current_interpreter_prefix_is_approved_as_a_toolchain_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Installs outside /usr and the uv tree (e.g. CI toolcache) stay trusted."""
    prefix = tmp_path / "custom-python"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(prefix / "bin" / "python")
    monkeypatch.setattr(sandbox_module.sys, "base_prefix", str(prefix))
    assert sandbox_module._python_mount_root(venv) == prefix.resolve()  # noqa: SLF001


def test_run_refuses_before_proof(project: Path) -> None:
    """NamespaceSandbox.run() cannot execute anything until prove() has succeeded."""
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        raw = sandbox.run(["/usr/bin/python3", "-c", "print('must not run')"])
    assert raw.started is False
    assert "not been proven" in (raw.error or "")
    assert raw.stdout == ""


def test_unshare_isolates_ipc_namespace(project: Path) -> None:
    """The sandbox argv includes IPC namespace isolation (SysV/POSIX mqueue)."""
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        argv = sandbox._unshare_argv(project, project, ".", ["/bin/true"])  # noqa: SLF001
    assert "--ipc" in argv


def test_launcher_uses_recursive_bind_mounts() -> None:
    """Containerised hosts expose submounts (/etc/hosts etc.); plain --bind fails."""
    assert "mount --rbind" in sandbox_module._LAUNCHER  # noqa: SLF001


def test_copy_tree_is_bounded(tmp_path: Path) -> None:
    """A project larger than the copy budget is refused before execution."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "big.bin").write_bytes(b"x" * 5000)
    target = tmp_path / "dst"
    with pytest.raises(OSError, match="workspace copy exceeds"):
        _copy_tree(source, target, max_bytes=1000)


def test_copy_tree_preserves_symlinks_without_following(tmp_path: Path) -> None:
    """Symlinks are copied as links, not dereferenced into host content."""
    source = tmp_path / "src"
    source.mkdir()
    (source / "link").symlink_to("/etc/passwd")
    target = tmp_path / "dst"
    _copy_tree(source, target, max_bytes=1_000_000)
    assert (target / "link").is_symlink()
    assert (target / "link").readlink() == Path("/etc/passwd")


def test_symlinked_uv_cache_is_not_mounted(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ~/.cache/uv symlink must not become a route to arbitrary host files."""
    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "marker").write_text("host-secret", encoding="utf-8")
    (home / ".cache" / "uv").symlink_to(secret)
    monkeypatch.setenv("HOME", str(home))

    assert sandbox_module._trusted_uv_cache() is None  # noqa: SLF001
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        assert sandbox._cache is None  # noqa: SLF001

    (home / ".cache" / "uv").unlink()
    (home / ".cache" / "uv").mkdir()
    assert sandbox_module._trusted_uv_cache() == home / ".cache" / "uv"  # noqa: SLF001


def test_symlinked_cache_parent_is_not_mounted(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ~/.cache symlink to $HOME must not mount ~/uv (or the home directory)."""
    home = tmp_path / "home"
    (home / "uv").mkdir(parents=True)
    (home / "uv" / "secret").write_text("host-secret", encoding="utf-8")
    (home / ".cache").symlink_to(home)
    monkeypatch.setenv("HOME", str(home))

    assert sandbox_module._trusted_uv_cache() is None  # noqa: SLF001
    with NamespaceSandbox(project, _SMALL_LIMITS) as sandbox:
        assert sandbox._cache is None  # noqa: SLF001
