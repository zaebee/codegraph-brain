"""Disposable, credential-free execution boundary for Guardian (#786).

The execution verifier runs the reviewed repository's own checkers and tests,
which is code the PR author controls. Running that beside provider keys, a
GitHub token or the host home directory is what kept `GUARDIAN_EVIDENCE` off
for foreign PRs after #730.

This module is the boundary around those commands. It runs each command inside
a fresh Linux user, network, mount and PID namespace with a chroot over a
disposable copy of the project, a scrubbed environment, and CPU/memory/file
limits. Nothing runs until :meth:`NamespaceSandbox.prove` has verified that the
isolation is real: a host-home marker is invisible, there is no network route,
the workspace is a copy, the environment is only the allowlist, and the limits
are active. When any check fails the caller must proceed without execution
evidence rather than run unisolated.

**This is not a C-3 host boundary.** It is a best-effort local sandbox for
running one review's checks without exposing credentials or host state; it is
not a hardened multi-tenant or kernel-isolation boundary and must not be used
to host mutually adversarial tenants. See ``docs/GUARDIAN_EXECUTION_VERIFIER.md``.
"""

import contextlib
import hashlib
import json
import os
import platform
import secrets
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Protocol, cast

import structlog
from pydantic import BaseModel, Field

log = structlog.getLogger(__name__)

#: The workspace copy budget. A repository much larger than this is not copied
#: because a copy that can exhaust the disk is worse than "could not run".
DEFAULT_MAX_WORKSPACE_BYTES = 512 * 1024 * 1024
#: Captured bytes per stream. The rest is drained and discarded (never left in a
#: pipe to deadlock the child), and `RawRun.truncated` records the loss.
DEFAULT_MAX_OUTPUT_CHARS = 32_768
#: Paths never copied into the disposable workspace. `.venv` is mounted
#: read-only instead; VCS history and caches are host state the sandbox has no
#: use for.
_COPY_IGNORE = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        "htmlcov",
        "graph.db",
        "graph.db-wal",
        "graph.db-shm",
    }
)

#: The only environment the sandbox receives. Built from scratch — never from
#: `os.environ` — so tokens and provider keys cannot leak in by inheritance.
_SANDBOX_ENV: dict[str, str] = {
    "PATH": "/work/.venv/bin:/usr/local/bin:/usr/bin:/bin",
    "HOME": "/home/sandbox",
    "TMPDIR": "/home/sandbox/tmp",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONPATH": "/work/src:/work",
    "UV_CACHE_DIR": "/cache/uv",
}
_SANDBOX_ENV_KEYS = frozenset(_SANDBOX_ENV)

#: The probe reports these conditions; `prove` checks every one is true.
_PROBE_SCRIPT = """\
import json, os, resource, socket, sys
try:
    raw_routes = open("/proc/net/route", encoding="utf-8").read().splitlines()[1:]
    routes = [line for line in raw_routes if line.strip()]
except OSError:
    routes = ["unreadable"]
blocked = False
try:
    s = socket.create_connection(("1.1.1.1", 80), timeout=0.25)
except OSError:
    blocked = True
else:
    s.close()
cfg = json.load(open("/work/.guardian_probe.json", encoding="utf-8"))
try:
    with open("/work/" + cfg["workspace_marker"], "w", encoding="utf-8") as fh:
        fh.write("probe")
    wrote = True
except OSError:
    wrote = False
def lim(name):
    try:
        a, b = resource.getrlimit(name)
        return [a, b]
    except (OSError, ValueError):
        return [-1, -1]
try:
    uid_map = open("/proc/self/uid_map", encoding="utf-8").read().strip()
except OSError:
    uid_map = ""
status = {}
try:
    for line in open("/proc/self/status", encoding="utf-8").read().splitlines():
        key, _, value = line.partition(":")
        if key.startswith(("Cap", "NoNewPrivs")):
            status[key] = value.strip()
except OSError:
    pass
def fs_total(path):
    try:
        st = os.statvfs(path)
        return st.f_frsize * st.f_blocks
    except OSError:
        return -1
fs_bytes = {p: fs_total(p) for p in ("/", "/home", "/work")}
sys.stdout.write("PROBE:" + json.dumps({
    "pid": os.getpid(),
    "uid": os.getuid(),
    "uid_map": uid_map,
    "home_env": os.environ.get("HOME"),
    "env_keys": sorted(os.environ),
    "home_marker_visible": os.path.exists(cfg["home_marker"]),
    "outside_marker_visible": os.path.exists(cfg["outside_marker"]),
    "network_blocked": blocked and not routes,
    "routes": routes,
    "workspace_writable": wrote,
    "cpu_rlimit": lim(resource.RLIMIT_CPU),
    "as_rlimit": lim(resource.RLIMIT_AS),
    "fsize_rlimit": lim(resource.RLIMIT_FSIZE),
    "nproc_rlimit": lim(resource.RLIMIT_NPROC),
    "python_version": sys.version.split()[0],
    "cap_inh": status.get("CapInh", "?"),
    "cap_prm": status.get("CapPrm", "?"),
    "cap_eff": status.get("CapEff", "?"),
    "cap_bnd": status.get("CapBnd", "?"),
    "cap_amb": status.get("CapAmb", "?"),
    "no_new_privs": status.get("NoNewPrivs", "?"),
    "fs_bytes": fs_bytes,
}) + "\\n")
"""


class SandboxLimits(BaseModel, frozen=True):
    """Resource bounds applied to every command inside the sandbox."""

    timeout_s: float = Field(default=120.0, gt=0)
    cpu_s: int = Field(default=120, ge=1)
    #: Per-process RLIMIT_AS, and the threshold for the sampled aggregate RSS
    #: monitor. Aggregate enforcement is best-effort between samples; it is not
    #: a cgroup hard cap.
    memory_mb: int = Field(default=2048, ge=64)
    disk_mb: int = Field(default=1024, ge=1)
    max_output_chars: int = Field(default=DEFAULT_MAX_OUTPUT_CHARS, ge=256)
    max_workspace_bytes: int = Field(default=DEFAULT_MAX_WORKSPACE_BYTES, ge=1024)
    #: Process-tree cap: RLIMIT_NPROC in the sandbox namespace plus a sampled
    #: host-side descendant-count check (best-effort between samples); also
    #: bounds the number of memory allocations.
    max_processes: int = Field(default=64, ge=2)


class IsolationProof(BaseModel, frozen=True):
    """What the probe verified before any allowed command was run."""

    proven: bool
    backend: str
    identity: str
    checks: tuple[str, ...] = ()
    reason: str | None = None


class RawRun(BaseModel, frozen=True):
    """One command launch's raw result, before outcome classification."""

    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    truncated: bool = False
    timed_out: bool = False
    cancelled: bool = False
    started: bool = True
    error: str | None = None


class Sandbox(Protocol):
    """The interface the execution verifier runs commands through."""

    def prove(self) -> IsolationProof:
        """Prove isolation is real; never assume it from configuration."""
        ...

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float | None = None,
        cancel: threading.Event | None = None,
    ) -> RawRun:
        """Run one argv in a fresh disposable workspace inside the sandbox."""
        ...


class SandboxFactory(Protocol):
    """Builds a sandbox for one review's project root and limits."""

    def __call__(
        self, project_root: Path, limits: SandboxLimits
    ) -> contextlib.AbstractContextManager[Sandbox]:
        """Return the sandbox context manager."""
        ...


def _ignore_copy(_directory: str, names: list[str]) -> set[str]:
    """Names excluded from the disposable workspace copy."""
    return {name for name in names if name in _COPY_IGNORE}


def _copy_entry(src: Path, dst: Path, used: int, max_bytes: int) -> int:
    """Copy one file/symlink and return the updated byte total."""
    if src.is_symlink():
        dst.symlink_to(src.readlink())
        return used
    if not src.is_file():
        return used
    size = src.stat().st_size
    if used + size > max_bytes:
        _msg = f"workspace copy exceeds {max_bytes} bytes"
        raise OSError(_msg)
    shutil.copy2(src, dst)
    return used + size


def _symlink_subdirs(root: str, target_dir: Path, dirs: list[str]) -> None:
    """Replace symlinked directories with links and stop walking into them."""
    link_dirs = [name for name in dirs if (Path(root) / name).is_symlink()]
    for name in link_dirs:
        dirs.remove(name)
        (target_dir / name).symlink_to((Path(root) / name).readlink())


def _copy_tree(source: Path, destination: Path, *, max_bytes: int) -> None:
    """Copy a project tree into a disposable workspace, bounded by `max_bytes`.

    Symlinks are copied as links: inside the chroot they resolve against the
    sandbox root, never the host. Special files are skipped.
    """
    destination.mkdir(parents=True, exist_ok=True)
    used = 0
    for root, dirs, files in os.walk(source, topdown=True, followlinks=False):
        dirs[:] = [d for d in dirs if d not in _COPY_IGNORE]
        rel = Path(root).relative_to(source)
        target_dir = destination / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            used = _copy_entry(Path(root) / name, target_dir / name, used, max_bytes)
        _symlink_subdirs(root, target_dir, dirs)


class UntrustedToolchainError(ValueError):
    """A configured toolchain resolves to host paths outside approved trees."""


#: Host trees whose Python installations are approved for read-only mounting.
_SYSTEM_PYTHON_ROOTS = (Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"))


def _uv_python_root() -> Path:
    """The only approved non-system Python installation tree (uv-managed)."""
    return (Path.home() / ".local" / "share" / "uv" / "python").resolve()


def _python_mount_root(venv: Path) -> Path | None:
    """The approved host tree a trusted toolchain's interpreter needs mounted.

    The interpreter symlink comes from the toolchain checkout, so it is only
    trusted when it resolves into a system Python tree (already mounted), the
    fixed uv-managed Python tree, or the interpreter Guardian itself runs under.
    Any other host target is refused rather than bound into the sandbox: a
    reviewed `.venv/bin/python` pointing at a private directory must not expose
    that directory. When a uv Python is approved the mount is always the fixed
    uv root, never a directory derived from the symlink.
    """
    python = venv / "bin" / "python"
    if not python.exists():
        return None
    raw = python.readlink() if python.is_symlink() else python
    if not raw.is_absolute():
        raw = python.parent / raw
    try:
        resolved = raw.resolve()
    except OSError as exc:
        _msg = f"cannot resolve interpreter target: {exc}"
        raise UntrustedToolchainError(_msg) from exc
    if not resolved.exists():
        return None
    for system_root in _SYSTEM_PYTHON_ROOTS:
        if resolved.is_relative_to(system_root):
            return None
    venv_root = venv.resolve()
    if resolved.is_relative_to(venv_root) and raw.is_relative_to(venv_root):
        return None
    uv_root = _uv_python_root()
    if (
        uv_root.exists()
        and resolved.is_relative_to(uv_root)
        and raw.resolve().is_relative_to(uv_root)
        and raw.parts[: len(uv_root.parts)] == uv_root.parts
    ):
        return uv_root
    # The interpreter Guardian itself runs under is trusted toolchain too; this
    # covers installs outside /usr and the uv tree (e.g. GitHub's
    # /opt/hostedtoolcache Python). Never bind an ancestor of the host home.
    base_prefix = Path(sys.base_prefix).resolve()
    home = Path.home().resolve()
    if (
        base_prefix not in (Path("/"), home)
        and not home.is_relative_to(base_prefix)
        and resolved.is_relative_to(base_prefix)
    ):
        return base_prefix
    _msg = f"refusing interpreter target outside approved trees: {resolved}"
    raise UntrustedToolchainError(_msg)


def _trusted_uv_cache() -> Path | None:
    """The host uv cache to mount read-only, or None when it is unsafe.

    ``~/.cache/uv`` is bind-mounted into the sandbox. A symlink in either
    ``~/.cache`` or ``~/.cache/uv`` (for example ``~/.cache -> $HOME``) would
    make the cache mount a route to host files the probe only checks at their
    original paths. Resolve the home directory itself, reject a symlink at
    either component, and require the final resolved directory to stay under
    the real ``~/.cache`` and not be the home directory.
    """
    home = Path.home().resolve()
    if home == Path("/"):
        return None
    cache_parent = home / ".cache"
    cache = cache_parent / "uv"
    for component in (cache_parent, cache):
        if component.is_symlink() or not component.is_dir():
            return None
    resolved = cache.resolve()
    if resolved != cache or resolved == home or not resolved.is_relative_to(cache_parent):
        return None
    return cache


def _drain_event(
    selector: selectors.BaseSelector,
    buffers: dict[str, bytearray],
    limit: int,
    key: selectors.SelectorKey,
) -> bool:
    """Read one ready stream, append up to the cap and return whether it overflowed."""
    fileobj = cast("IO[bytes]", key.fileobj)
    stream = str(key.data)
    try:
        chunk = os.read(fileobj.fileno(), 4096)
    except OSError:
        chunk = b""
    if not chunk:
        selector.unregister(fileobj)
        return False
    buf = buffers[stream]
    room = limit - len(buf)
    if room > 0:
        buf.extend(chunk[:room])
    return len(chunk) > room


def _stop_state(deadline: float, cancel: threading.Event | None) -> str | None:
    """Return "cancelled"/"timeout" once a limit is hit, else None."""
    if cancel is not None and cancel.is_set():
        return "cancelled"
    if deadline - time.monotonic() <= 0:
        return "timeout"
    return None


def _child_pids(pid: int) -> list[int]:
    """Direct child PIDs of `pid`, read from procfs."""
    try:
        raw = Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="utf-8")
    except OSError:
        return []
    return [int(part) for part in raw.split() if part.isdigit()]


def _descendant_pids(root_pid: int) -> list[int]:
    """All descendants of `root_pid` (best-effort, bounded)."""
    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        stack.extend(_child_pids(pid))
    return list(seen)


def _tree_usage(root_pid: int) -> tuple[int, int]:
    """(total RSS bytes, process count) of `root_pid` and its descendants."""
    pids = _descendant_pids(root_pid)
    total = 0
    for pid in pids:
        try:
            status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        except OSError:
            continue
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total += int(parts[1]) * 1024
                break
    return total, len(pids)


def _process_monitor_available() -> bool:
    """Whether procfs exposes the children interface used by the tree monitor."""
    try:
        Path(f"/proc/{os.getpid()}/task/{os.getpid()}/children").read_text(encoding="utf-8")
    except OSError:
        return False
    return True


def _kill_tree(root_pid: int) -> None:
    """Kill the descendant tree and its process group (timeout/limit enforcement)."""
    for pid in sorted(_descendant_pids(root_pid), reverse=True):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(root_pid, signal.SIGKILL)


def _resource_violation(root_pid: int, limits: SandboxLimits) -> str | None:
    """Return a concrete reason when the process tree exceeds memory/PID limits."""
    rss, count = _tree_usage(root_pid)
    if count > limits.max_processes:
        return f"process limit exceeded ({count} > {limits.max_processes})"
    memory = limits.memory_mb * 1024 * 1024
    if rss > memory:
        return (
            f"aggregate memory limit exceeded ({rss // (1024 * 1024)} MiB > {limits.memory_mb} MiB)"
        )
    return None


def _poll_streams(
    selector: selectors.BaseSelector,
    buffers: dict[str, bytearray],
    deadline: float,
    limit: int,
) -> tuple[bool, bool]:
    """Select ready streams once; return (overflowed, had_events)."""
    remaining = max(0.0, deadline - time.monotonic())
    events = selector.select(timeout=min(0.05, remaining))
    overflow = False
    for key, _mask in events:
        overflow = _drain_event(selector, buffers, limit, key) or overflow
    return overflow, bool(events)


def _wait_step(
    proc: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    buffers: dict[str, bytearray],
    deadline: float,
    cancel: threading.Event | None,
    limit: int,
    limits: SandboxLimits,
) -> tuple[str | None, str | None, bool]:
    """One polling iteration: stop state, resource violation, overflow flag."""
    state = _stop_state(deadline, cancel)
    if state is not None:
        return state, None, False
    violation = _resource_violation(proc.pid, limits)
    if violation is not None:
        return None, violation, False
    if selector.get_map():
        overflow, active = _poll_streams(selector, buffers, deadline, limit)
        return ("poll" if active else None), None, overflow
    if proc.poll() is not None:
        return "exited", None, False
    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    return "sleep", None, False


def _pump_streams(
    proc: subprocess.Popen[bytes],
    selector: selectors.BaseSelector,
    buffers: dict[str, bytearray],
    deadline: float,
    cancel: threading.Event | None,
    limit: int,
    limits: SandboxLimits,
) -> tuple[bool, bool, bool, str | None]:
    """Drain pipes and enforce time/cancel/process-tree limits until the child exits."""
    truncated = False
    while True:
        state, violation, overflow = _wait_step(
            proc, selector, buffers, deadline, cancel, limit, limits
        )
        truncated = truncated or overflow
        if violation is not None:
            return truncated, False, False, violation
        if state in ("timeout", "cancelled"):
            return truncated, state == "timeout", state == "cancelled", None
        if state == "exited" or (proc.poll() is not None and not selector.get_map()):
            return truncated, False, False, None


def _collect_process(
    proc: subprocess.Popen[bytes],
    started: float,
    timeout_s: float,
    cancel: threading.Event | None,
    output_limit: int | None,
    limit: int,
    limits: SandboxLimits,
) -> RawRun:
    """Read capped output and enforce timeout, cancellation and process-tree limits."""
    assert proc.stdout is not None
    assert proc.stderr is not None
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
    buffers: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = started + timeout_s
    try:
        truncated, timed_out, cancelled, violation = _pump_streams(
            proc,
            selector,
            buffers,
            deadline,
            cancel,
            output_limit if output_limit is not None else limit,
            limits,
        )
    finally:
        selector.close()
    if timed_out or cancelled or violation is not None:
        _kill_tree(proc.pid)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=5)
    elif proc.poll() is None:
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        with contextlib.suppress(OSError):
            stream.close()
    stopped = timed_out or cancelled or violation is not None
    return RawRun(
        exit_code=None if stopped else proc.returncode,
        stdout=buffers["stdout"].decode("utf-8", errors="replace"),
        stderr=buffers["stderr"].decode("utf-8", errors="replace"),
        duration_s=round(time.monotonic() - started, 4),
        truncated=truncated,
        timed_out=timed_out,
        cancelled=cancelled,
        started=True,
        error=violation,
    )


def _write_trusted_file(path: Path, content: str) -> None:
    """Create/replace a probe file without following symlinks from PR data.

    The disposable workspace is a copy of a checkout whose author can commit
    symlinks named `.guardian_probe.py` pointing at host files. Writing these
    files before entering a namespace would otherwise follow such a link and
    overwrite a host file. Remove any existing entry (a directory is refused),
    then create exclusively with `O_NOFOLLOW`.
    """
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)


def _within_limit(value: object, limit: int) -> bool:
    """Whether a reported filesystem total is positive and within `limit` (+ rounding)."""
    try:
        size = int(str(value))
    except (TypeError, ValueError):
        return False
    return 0 < size <= limit + 64 * 1024


def _filesystems_bounded(report: Mapping[str, object], limits: SandboxLimits) -> bool:
    """Check every writable tmpfs/workspace filesystem stayed within its size bound."""
    raw = report.get("fs_bytes")
    if not isinstance(raw, Mapping):
        return False
    mb = 1024 * 1024
    scratch_limit = min(limits.disk_mb, 64) * mb
    work_limit = limits.disk_mb * mb
    return all(
        _within_limit(raw.get(mount), limit)
        for mount, limit in (
            ("/", scratch_limit),
            ("/home", scratch_limit),
            ("/work", work_limit),
        )
    )


def _process_limit_active(report: Mapping[str, object], limits: SandboxLimits) -> bool:
    """Check RLIMIT_NPROC was set within the configured process cap."""
    raw = report.get("nproc_rlimit")
    if not isinstance(raw, list) or len(raw) != 2:
        return False
    try:
        soft = int(str(raw[0]))
    except (TypeError, ValueError):
        return False
    return 0 < soft <= limits.max_processes


def _uid_map_is_unprivileged(raw: object) -> bool:
    """Whether uid 0 inside the namespace maps to a non-zero host uid.

    ``uid_map = "0 0 1"`` means Guardian itself runs as root and the sandbox
    root is host root (owner-read on root-only files in the read-only system
    mounts), so it must never pass as an unprivileged mapping.
    """
    for line in str(raw or "").strip().splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[0] != "0":
            continue
        return parts[2] == "1" and parts[1].isdigit() and int(parts[1]) != 0
    return False


def _trusted_venv(toolchain_root: Path) -> Path | None:
    """Resolved `.venv` directory inside an explicitly trusted toolchain root."""
    venv = toolchain_root / ".venv"
    if venv.exists() and not venv.is_dir():
        _msg = f"trusted toolchain .venv is not a directory: {venv}"
        raise UntrustedToolchainError(_msg)
    if not venv.is_dir():
        return None
    resolved = venv.resolve()
    if not resolved.is_relative_to(toolchain_root):
        _msg = f"trusted toolchain .venv resolves outside its root: {resolved}"
        raise UntrustedToolchainError(_msg)
    return resolved


class NamespaceSandbox:
    """Linux namespace + chroot sandbox backed by `unshare` (stdlib only).

    `unshare --user --map-root-user --mount --net --pid --fork` creates the
    namespaces; a trusted launcher script (never PR-controlled) constructs a
    tmpfs root, mounts the system trees and a disposable workspace read-only
    or read-write as appropriate, and chroots into it. The running process is
    uid 0 inside the namespace, which maps to the invoking unprivileged user on
    the host, not a host root.
    """

    backend = "linux-user-namespace-chroot"

    def __init__(
        self,
        project_root: Path,
        limits: SandboxLimits | None = None,
        *,
        toolchain_root: Path | None = None,
    ) -> None:
        """Prepare paths; no host tree is copied until `__enter__`."""
        self.project_root = project_root.resolve()
        self.toolchain_root = toolchain_root.resolve() if toolchain_root is not None else None
        self.limits = limits or SandboxLimits()
        self._temp: Path | None = None
        self._base: Path | None = None
        self._launcher: Path | None = None
        self._venv: Path | None = None
        self._python_root: Path | None = None
        self._cache: Path | None = None
        self._counter = 0
        self._proven = False

    def __enter__(self) -> "NamespaceSandbox":
        """Create a private temp base and copy the project once.

        `__exit__` is not called when `__enter__` raises, so a partial copy
        (e.g. one refused by `max_workspace_bytes`) must be removed here.
        """
        temp = Path(tempfile.mkdtemp(prefix="guardian-sandbox-"))
        self._temp = temp
        try:
            self._base = temp / "base"
            _copy_tree(
                self.project_root,
                self._base,
                max_bytes=self.limits.max_workspace_bytes,
            )
            self._launcher = temp / "launcher.sh"
            self._launcher.write_text(_LAUNCHER, encoding="utf-8")
            self._launcher.chmod(0o700)
            if self.toolchain_root is not None:
                self._venv = _trusted_venv(self.toolchain_root)
                self._python_root = (
                    _python_mount_root(self._venv) if self._venv is not None else None
                )
            else:
                self._venv = None
                self._python_root = None
            self._cache = _trusted_uv_cache()
        except Exception:
            shutil.rmtree(temp, ignore_errors=True)
            self._temp = None
            self._base = None
            self._launcher = None
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        """Delete the temporary workspace and launcher."""
        if self._temp is not None:
            shutil.rmtree(self._temp, ignore_errors=True)
        self._temp = None
        self._base = None
        self._launcher = None

    def _next_workspace(self) -> tuple[Path, Path]:
        """Create a fresh clone of the base copy for one command."""
        if self._temp is None or self._base is None:
            _msg = "NamespaceSandbox must be used as a context manager"
            raise RuntimeError(_msg)
        self._counter += 1
        work = self._temp / f"work-{self._counter}"
        _copy_tree(self._base, work, max_bytes=self.limits.max_workspace_bytes)
        root = self._temp / f"root-{self._counter}"
        root.mkdir()
        return work, root

    def _unshare_argv(self, work: Path, root: Path, workdir: str, argv: Sequence[str]) -> list[str]:
        """Build the unshare invocation for one command."""
        if self._launcher is None:
            _msg = "NamespaceSandbox must be used as a context manager"
            raise RuntimeError(_msg)
        venv = str(self._venv) if self._venv is not None else ""
        python_root = str(self._python_root) if self._python_root is not None else ""
        cache = str(self._cache) if self._cache is not None else ""
        work_mb = max(1, self.limits.disk_mb)
        scratch_mb = max(1, min(self.limits.disk_mb, 64))
        return [
            "unshare",
            "--user",
            "--map-root-user",
            "--mount",
            "--net",
            "--ipc",
            "--pid",
            "--fork",
            "--kill-child",
            "/bin/sh",
            str(self._launcher),
            str(root),
            str(work),
            venv,
            python_root,
            cache,
            str(work_mb),
            str(scratch_mb),
            str(scratch_mb),
            str(self.limits.max_processes),
            workdir,
            *argv,
        ]

    def prove(self) -> IsolationProof:
        """Run the probe in a fresh sandbox and evaluate every isolation check.

        Any unshare/probe failure makes `proven` False with a concrete reason;
        the caller then runs no command at all.
        """
        self._proven = False
        if self._temp is None:
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity="",
                reason="sandbox was not entered",
            )
        token = secrets.token_hex(8)
        outside_marker = self._temp / f"outside-marker-{token}"
        outside_marker.write_text("host", encoding="utf-8")
        host_home = Path.home()
        marker_in_home = host_home / f".guardian-sandbox-probe-{token}"
        if not host_home.is_dir():
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity="",
                reason="host home directory is unavailable for the isolation probe",
            )
        workspace_marker = f".guardian_probe_marker_{token}"
        probe_payload = {
            "home_marker": str(marker_in_home),
            "outside_marker": str(outside_marker),
            "workspace_marker": workspace_marker,
        }
        marker_placed = False
        try:
            work, root = self._next_workspace()
            _write_trusted_file(work / ".guardian_probe.json", json.dumps(probe_payload))
            _write_trusted_file(work / ".guardian_probe.py", _PROBE_SCRIPT)
            try:
                marker_in_home.write_text("host", encoding="utf-8")
            except OSError as exc:
                return IsolationProof(
                    proven=False,
                    backend=self.backend,
                    identity="",
                    reason=f"cannot place host-home probe marker: {exc}",
                )
            marker_placed = True
            python = "/usr/bin/python3"
            raw = self._run_unshare(
                work,
                root,
                ".",
                [python, "-I", "-S", "/work/.guardian_probe.py"],
                timeout_s=min(self.limits.timeout_s, 30.0),
                cancel=None,
                output_limit=65_536,
            )
        except Exception as exc:  # setup failure is unproven isolation
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity="",
                reason=f"sandbox preparation failed: {type(exc).__name__}: {exc}",
            )
        finally:
            if marker_placed:
                with contextlib.suppress(OSError):
                    marker_in_home.unlink()
        marker_in_project = self.project_root / workspace_marker
        marker_leaked = marker_in_project.exists()
        if raw.started is False or raw.timed_out or raw.cancelled:
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity="",
                reason=raw.error or "sandbox probe did not complete",
            )
        prefix = "PROBE:"
        line = next(
            (ln for ln in raw.stdout.splitlines() if ln.startswith(prefix)),
            None,
        )
        if line is None:
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity="",
                reason=(
                    f"sandbox probe produced no report (exit {raw.exit_code}): "
                    f"{(raw.stderr or raw.stdout)[-300:]}"
                ),
            )
        try:
            report = json.loads(line[len(prefix) :])
        except ValueError as exc:
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity="",
                reason=f"sandbox probe report unreadable: {exc}",
            )
        memory_bytes = self.limits.memory_mb * 1024 * 1024
        disk_bytes = self.limits.disk_mb * 1024 * 1024
        checks = {
            "fresh_pid_namespace": report.get("pid") == 1,
            "uid_mapped_not_host_root": _uid_map_is_unprivileged(report.get("uid_map")),
            "host_home_marker_hidden": not report.get("home_marker_visible", True),
            "host_outside_marker_hidden": not report.get("outside_marker_visible", True),
            "network_namespace_isolated": bool(report.get("network_blocked")),
            "workspace_is_disposable_copy": (
                bool(report.get("workspace_writable")) and not marker_leaked
            ),
            "environment_scrubbed": set(report.get("env_keys", [])) == _SANDBOX_ENV_KEYS,
            "cpu_limit_active": 0 < int(report["cpu_rlimit"][0]) <= self.limits.cpu_s,
            "memory_limit_active": 0 < int(report["as_rlimit"][0]) <= memory_bytes,
            "disk_limit_active": 0 < int(report["fsize_rlimit"][0]) <= disk_bytes,
            "capabilities_dropped": all(
                str(report.get(key)) == "0000000000000000"
                for key in ("cap_inh", "cap_prm", "cap_eff", "cap_bnd", "cap_amb")
            ),
            "no_new_privs": str(report.get("no_new_privs")) == "1",
            "filesystem_quotas_active": _filesystems_bounded(report, self.limits),
            "process_limit_active": _process_limit_active(report, self.limits),
            "process_monitor_available": _process_monitor_available(),
        }
        passed = tuple(name for name, ok in checks.items() if ok)
        failed = [name for name, ok in checks.items() if not ok]
        identity_payload = {
            "backend": self.backend,
            "kernel": platform.release(),
            "machine": platform.machine(),
            "checks": list(passed),
            "limits": self.limits.model_dump(),
            "python": report.get("python_version"),
            "uid_map": report.get("uid_map"),
        }
        identity = hashlib.sha256(
            json.dumps(identity_payload, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        if failed:
            return IsolationProof(
                proven=False,
                backend=self.backend,
                identity=identity,
                checks=passed,
                reason="isolation probe failed: " + ", ".join(failed),
            )
        self._proven = True
        return IsolationProof(
            proven=True,
            backend=self.backend,
            identity=identity,
            checks=passed,
        )

    def _run_unshare(
        self,
        work: Path,
        root: Path,
        workdir: str,
        argv: Sequence[str],
        *,
        timeout_s: float,
        cancel: threading.Event | None,
        output_limit: int | None = None,
    ) -> RawRun:
        """Execute the unshare launcher with rlimits, output cap and cancellation."""
        full_argv = self._unshare_argv(work, root, workdir, argv)
        env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "GUARDIAN_LIMIT_CPU": str(self.limits.cpu_s),
            "GUARDIAN_LIMIT_AS": str(self.limits.memory_mb * 1024 * 1024),
            "GUARDIAN_LIMIT_FSIZE": str(self.limits.disk_mb * 1024 * 1024),
        }
        command = argv
        wrapped = [sys.executable, "-c", _LIMITS_WRAPPER, *full_argv]
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                wrapped,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                cwd=str(self._temp),
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            return RawRun(
                duration_s=round(time.monotonic() - started, 4),
                started=False,
                error=f"{command[0] if command else 'command'}: {exc}",
            )
        return _collect_process(
            proc,
            started,
            timeout_s,
            cancel,
            output_limit,
            self.limits.max_output_chars,
            self.limits,
        )

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float | None = None,
        cancel: threading.Event | None = None,
    ) -> RawRun:
        """Run one argv inside a fresh namespace and disposable copy."""
        if not argv:
            return RawRun(started=False, error="empty command")
        if not self._proven:
            return RawRun(started=False, error="sandbox isolation has not been proven")
        if cancel is not None and cancel.is_set():
            return RawRun(cancelled=True)
        try:
            work, root = self._next_workspace()
        except OSError as exc:
            return RawRun(started=False, error=f"workspace copy failed: {exc}")
        budget = timeout_s if timeout_s is not None else self.limits.timeout_s
        raw = self._run_unshare(work, root, ".", argv, timeout_s=budget, cancel=cancel)
        # The workspace is discarded with the context; removing per-run keeps the
        # next command from seeing what this one wrote.
        with contextlib.suppress(OSError):
            shutil.rmtree(work, ignore_errors=True)
        with contextlib.suppress(OSError):
            shutil.rmtree(root, ignore_errors=True)
        return raw


#: Trusted host-side wrapper: set rlimits, then exec `unshare` (which inherits
#: them). A wrapper replaces `preexec_fn`, which ruff flags as unsafe in a
#: process that runs worker threads, and makes the limits apply to everything
#: the sandbox launcher starts.
_LIMITS_WRAPPER = """\
import os, resource, sys
cpu = int(os.environ.pop("GUARDIAN_LIMIT_CPU"))
mem = int(os.environ.pop("GUARDIAN_LIMIT_AS"))
fsize = int(os.environ.pop("GUARDIAN_LIMIT_FSIZE"))
resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
os.execvp(sys.argv[1], sys.argv[1:])
"""


#: Trusted launcher: mounts a tmpfs root, binds system trees read-only, a fresh
#: `/tmp` and `/home`, the disposable workspace read-write, and the interpreter
#: mounts read-only; then chroots and execs the allowlisted argv with `env -i`.
_LAUNCHER = r"""#!/bin/sh
set -eu
root="$1"; work="$2"; venv="$3"; pyroot="$4"; cache="$5"
work_mb="$6"; root_mb="$7"; home_mb="$8"; procs="$9"; workdir="${10}"; shift 10
mount_ro() {
  src="$1"; dst="$2"
  mkdir -p "$dst"
  mount --rbind "$src" "$dst"
  # --rbind preserves submounts (e.g. Docker's /etc/hosts, /etc/resolv.conf);
  # remount every bind below the target read-only, deepest first.
  awk -v root="$dst" '$5 == root || index($5, root "/") == 1 { print $5 }' /proc/self/mountinfo \
    | awk '{ print length, $0 }' | sort -rn | cut -d' ' -f2- \
    | while IFS= read -r mp; do mount -o remount,ro,bind "$mp" || exit 1; done
}
mount --make-rprivate /
mount -t tmpfs -o size="${root_mb}m" tmpfs "$root"
mkdir -p "$root/usr" "$root/bin" "$root/lib" "$root/etc" "$root/proc" "$root/dev" \
         "$root/tmp" "$root/work" "$root/home"
if [ -d /lib64 ]; then
  mount_ro /lib64 "$root/lib64"
fi
mount_ro /usr "$root/usr"
mount_ro /bin "$root/bin"
mount_ro /lib "$root/lib"
mount_ro /etc "$root/etc"
mount -t proc proc "$root/proc"
for d in null zero urandom random; do
  if [ -e "/dev/$d" ]; then
    touch "$root/dev/$d"
    mount --bind "/dev/$d" "$root/dev/$d"
  fi
done
mount -t tmpfs -o size="${home_mb}m" tmpfs "$root/home"
mkdir -p "$root/home/sandbox/tmp"
mount -t tmpfs -o size="${work_mb}m" tmpfs "$root/work"
cp -a "$work/." "$root/work/"
if [ -n "$venv" ] && [ -d "$venv" ]; then
  mkdir -p "$root/work/.venv"
  mount --bind "$venv" "$root/work/.venv"
  mount -o remount,ro,bind "$root/work/.venv"
fi
if [ -n "$pyroot" ] && [ -d "$pyroot" ]; then
  mkdir -p "$root$pyroot"
  mount --bind "$pyroot" "$root$pyroot"
  mount -o remount,ro,bind "$root$pyroot"
fi
if [ -n "$cache" ] && [ -d "$cache" ]; then
  mkdir -p "$root/cache/uv"
  mount --bind "$cache" "$root/cache/uv"
  mount -o remount,ro,bind "$root/cache/uv"
fi
chroot_bin="$(command -v chroot || true)"
if [ -z "$chroot_bin" ]; then
  for candidate in /usr/sbin/chroot /usr/bin/chroot /sbin/chroot /bin/chroot; do
    if [ -x "$candidate" ]; then chroot_bin="$candidate"; break; fi
  done
fi
if [ -z "$chroot_bin" ]; then
  echo "chroot executable not found" >&2
  exit 127
fi
prlimit_bin="$(command -v prlimit || echo /usr/bin/prlimit)"
setpriv_bin="$(command -v setpriv || echo /usr/bin/setpriv)"
exec "$chroot_bin" "$root" "$prlimit_bin" --nproc="${procs}" -- \
  "$setpriv_bin" \
  --no-new-privs --securebits=+noroot \
  --bounding-set=-all --inh-caps=-all --ambient-caps=-all \
  /bin/sh -c '
  cd "$1" || exit 1
  shift
  exec /usr/bin/env -i \
    PATH=/work/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    HOME=/home/sandbox TMPDIR=/home/sandbox/tmp LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/work/src:/work \
    UV_CACHE_DIR=/cache/uv "$@"
' sh "/work/$workdir" "$@"
"""


def default_sandbox(
    project_root: Path, limits: SandboxLimits
) -> contextlib.AbstractContextManager[Sandbox]:
    """Return the production sandbox for one verification run."""
    return NamespaceSandbox(project_root, limits)


def _safe_extra_env(extra: Mapping[str, str]) -> dict[str, str]:
    """Reject secret-looking names from extra environment, if ever supplied.

    The sandbox currently accepts no caller environment at all; this helper is
    kept as the single guard for any future non-secret additions (e.g. a test
    knob) and refuses credential-shaped names outright.
    """
    forbidden_fragments = ("TOKEN", "KEY", "SECRET", "PASSWORD", "AUTH", "COOKIE", "CREDENTIAL")
    for name in extra:
        if any(fragment in name.upper() for fragment in forbidden_fragments):
            _msg = f"refusing credential-shaped environment variable in sandbox: {name}"
            raise ValueError(_msg)
    return {name: value for name, value in extra.items() if name in _SANDBOX_ENV_KEYS}


@contextlib.contextmanager
def open_sandbox(
    project_root: Path,
    limits: SandboxLimits,
    factory: SandboxFactory | None = None,
    *,
    toolchain_root: Path | None = None,
) -> Iterator[Sandbox]:
    """Context manager around the configured sandbox factory."""
    if factory is not None:
        with factory(project_root, limits) as sandbox:
            yield sandbox
        return
    with NamespaceSandbox(project_root, limits, toolchain_root=toolchain_root) as sandbox:
        yield sandbox
