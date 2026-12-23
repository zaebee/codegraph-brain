# Guardian execution verifier and evidence-gated findings

Issue: [#786](https://github.com/zaebee/codegraph-brain/issues/786).

Guardian used to review a diff as data and never run the reviewed code. The
optional `GUARDIAN_EVIDENCE` stage ran `pyrefly`/`ruff` only for Guardian's own
checkout; on a foreign PR it was deliberately refused because running that
checkout's toolchain beside provider keys was unsafe (#730). The skeptic could
therefore settle a finding only from static reasoning, and a checker that failed
to start was indistinguishable from "clean".

This feature adds an optional, sandboxed **execution verifier** stage and
evidence-gated finding fields, extending the existing
`cgis.guardian.evidence.collect_evidence` seam rather than adding a parallel
reviewer.

```text
finder (LLM, recall-first)
  → execution verifier (no credentials, proven isolation)
       - typecheck / lint
       - targeted tests (changed files/import graph first)
       - opt-in full suite under a hard budget
       - allowlisted reproduction command
  → skeptic (LLM, precision; sees verifier evidence)
  → findings with evidence_kind, repro_command, evidence_ref
```

## Execution boundary — not a C-3 host boundary

**The verifier's execution boundary is not a C-3 host boundary.** It is a
best-effort local sandbox intended to run one review's checkers/tests without
exposing credentials or host home state. It is not a hardened multi-tenant or
kernel-isolation boundary, and it is not a substitute for a container/VM or the
DSH runtime adapter (tracked separately). Do not rely on it to isolate mutually
adversarial tenants or to host arbitrary untrusted services.

What the boundary does enforce (`src/cgis/guardian/sandbox.py`):

| property | implementation |
|---|---|
| namespaces | Linux `unshare --user --map-root-user --mount --net --ipc --pid --fork --kill-child` |
| filesystem | chroot over a tmpfs root; system trees mounted read-only; only a disposable copy of the repository at `/work`; host home hidden; fresh `/tmp`, `/proc` |
| credentials | environment built from scratch (`env -i`), never inherited; no GitHub token, provider key, DSH token or host home |
| toolchain trust | `.venv` is excluded from the disposable copy and mounted read-only only from an explicitly trusted `toolchain_root`; it must resolve inside that root. Its interpreter symlink must resolve to system Python (already mounted), the fixed uv Python tree, the interpreter Guardian runs under, or stay inside that trusted `.venv`; any other target is refused instead of bound. Reviewed checkouts' own `.venv` is never a host mount by default |
| probe isolation | the probe runs `/usr/bin/python3 -I -S` from outside the cwd on the sys.path, so reviewed `sitecustomize`/`json`/`socket`/`resource` modules cannot run or forge the proof |
| privileges | launcher chroots then drops all capabilities with `setpriv --no-new-privs --securebits=+noroot --bounding-set=-all --inh-caps=-all --ambient-caps=-all` before reviewed code runs; it cannot remount the read-only toolchain or regain caps |
| network | new network namespace, no routes/interfaces; only a read-only package cache mount is available, and only when both `~/.cache` and `~/.cache/uv` are real directories (no symlink component) resolving under the home directory and `~/.cache/uv` is not the home directory itself |
| CPU / memory / disk / processes | `RLIMIT_CPU`, `RLIMIT_AS`, `RLIMIT_FSIZE` applied before `unshare`, and `RLIMIT_NPROC` applied inside the user namespace via `prlimit` before the command; workspace is a size-bounded tmpfs (`disk_mb`, default 1024 MiB) copied from the disposable copy; `/` (including `/tmp`) and `/home` are bounded tmpfs mounts (`min(disk_mb, 64)` MiB each); workspace copy bounded by `max_workspace_bytes`; a refused initial copy removes its temp dir. Because `RLIMIT_AS` is per-process, the host-side collector also samples the whole descendant tree's RSS and process count (a roughly 50 ms poll) and kills it on an aggregate memory (`memory_mb`) or process (`max_processes`) violation. Aggregate enforcement is best-effort monitoring, not a hard cap: the tree can overshoot between samples; only cgroup v2 (`memory.max`/`pids.max`) would make it hard, while per-process `RLIMIT_AS` remains a hard per-process limit. |
| wall clock | one shared timeout budget across all commands, cancellation kills the process group |
| output | capped per stream (drained, not left to deadlock); truncation is marked |
| probe integrity | probe files are created exclusively with `O_NOFOLLOW` after unlinking any PR-planted entry; a symlink in the checkout cannot redirect them to a host file |
| proof | `NamespaceSandbox.prove()` runs a probe *inside* the sandbox and only proceeds when every check passes; the uid map must map namespace uid 0 to a non-zero host uid, so running Guardian as host root fails closed |

The probe records an **environment identity** (backend, kernel, machine,
limits, sandbox python, uid map, passed checks) on every evidence run that
reaches the sandbox. The proof checks: fresh PID namespace, uid map maps namespace uid 0 to a non-zero host uid, host-home marker invisible,
host temp marker invisible, no network route/connection, workspace writable
only as a disposable copy and host project unmodified, environment key set equal
to the allowlist, CPU/memory/disk limits active, process limit active
(`RLIMIT_NPROC`), writable filesystem totals bounded (`statvfs` for `/`,
`/home`, `/work`), all capability sets empty, `NoNewPrivs` set, and the procfs
children interface for the aggregate tree monitor available. If any check fails
(including a kernel without that procfs interface), `collect_evidence` returns
`could_not_run`; no command runs.

`NamespaceSandbox` is only used after its proof, but it is **not** a C-3 host
boundary: see the warning above.

## Execution policy

- **Commands come from trusted allowlist/config**, never from PR text or model
  output. `GUARDIAN_VERIFIER_REPRO_COMMAND` is parsed with `shlex.split`, and
  every command's `argv[0]` is checked against `allowed_executables` when the
  `VerifierConfig` is constructed.
- **Default commands** (Python, run with `-I -B` so PR modules cannot shadow the
  trusted checkers): `.venv/bin/python -I -B -m pyrefly check -- <files>`,
  `.venv/bin/python -I -B -m ruff check -- <files>`, and a targeted
  `.venv/bin/python -I -B -m pytest -q -o "pythonpath=/work/src /work" -- <tests>`
  when tests are selected. The trusted `toolchain_root` is required for these
  defaults; without it every command is `could_not_run` ("toolchain missing"), not
  clean.
- **Test selection follows changed files/import graph first**: changed test
  files, graph edges (when `graph.db` is passed) from test nodes to changed
  nodes, and a bounded name/import scan (per-file and total read budget) for changed non-test files. A changed
  test file does not suppress the scan, and a graph edge whose two endpoints are
  both changed still links the test. Selection is capped (`max_test_files`,
  default 25); a full-suite failure has no per-file scope and does not back
  individual findings.
- **Full suite is opt-in** (`GUARDIAN_VERIFIER_FULL_SUITE=1` /
  `VerifierConfig.full_suite=True`) and runs inside the same shared hard
  timeout budget; it is never the default.
- **No package installation from an untrusted lockfile**: `.venv` is not copied
  from the reviewed checkout; it is mounted read-only from the trusted
  `toolchain_root`, and the sandbox has no network. A trusted config may name an
  allowlisted `uv` command explicitly, but the sandbox policy has no network and
  no write access to the interpreter mount.
- **Paths are confined**: changed paths resolving outside the repo, or with any
  component starting `-`, are dropped; `--` terminates option parsing.
- **Model calls stay outside the verifier**: no provider SDK/client is imported
  or reachable from the sandbox; the skeptic only sees rendered evidence.

## Finding schema

`Finding` gained three verifier-owned fields:

```python
evidence_kind: Literal["static", "typecheck", "test", "repro"] | None
repro_command: str | None
evidence_ref: str | None
```

The finder/recording loaders reset them, so only the sandboxed verifier can
claim an execution-backed kind. `annotate_findings` uses priority
`repro > test > typecheck/lint > static`:

- Only a command with outcome `ran_failed` backs a finding. A test or
  reproduction that exits non-zero with a runner startup failure signature
  (missing module, bad invocation) is `could_not_run`, never test-backed evidence.
- A failing targeted test or successful reproduction (non-zero reproduction
  exit) sets `evidence_kind` to `test`/`repro`, records the exact command in
  `repro_command`, links `evidence_ref` to the command record's deterministic
  reference, and raises confidence by `EVIDENCE_CONFIDENCE_BONUS` (15, capped at
  100). A reproduction over several changed files only backs findings whose file
  its output names.
- Typecheck/lint output backs a finding only when its diagnostics name that
  finding's file (and line if present); no confidence boost is applied.
- `ran_clean`, `could_not_run`, `timeout` and `cancelled` never back a finding;
  the finding becomes `static` and is never dropped. No verifier outcome
  refutes a finding.

Finder prompt rule 7 asks for static-only critical/major (P1/P2) findings only
when the defect is unambiguous from the diff; the skeptic prompt states the
outcome rules and that flaky/environment failures must not refute a finding.

## Outcomes and rendering

`Outcome = Literal["ran_clean", "ran_failed", "could_not_run", "timeout", "cancelled"]`.
Every `CommandEvidence` records command/argv, kind, outcome, exit code,
stdout/stderr (capped), duration, truncation flag, reason, covered files and
`ref`; the run's `Evidence.environment` carries the environment identity.
Aggregate precedence is
`cancelled > timeout > could_not_run > ran_failed > ran_clean`.

- `ran_clean` is the only outcome meaning every scheduled command ran and
  exited zero.
- `ran_failed` means a command ran and reported a failure.
- `could_not_run`, `timeout` and `cancelled` are absence of evidence, never a
  clean result. The report renders them as "not verified clean"; an empty
  finding list with such a status is not rendered as the clean LGTM line.
- Metrics rows carry `verifier_status`; the report footer names it; a failed
  verifier cannot make a review look clean.

## Enabling

```bash
export GUARDIAN_EVIDENCE=1                  # enable the optional stage
# optional trusted overrides:
export GUARDIAN_VERIFIER_FULL_SUITE=1       # opt in to full pytest suite
export GUARDIAN_VERIFIER_TIMEOUT_S=120      # shared wall-clock budget
export GUARDIAN_VERIFIER_REPRO_COMMAND=".venv/bin/python repro.py"
```

In Python, callers/tests may pass `VerifierConfig` (`commands`, `repro_command`,
`limits`, `allowed_executables`) to `collect_evidence`, and `toolchain_root` to
mount a trusted checkout's `.venv` read-only; the default Python commands require
it. The review script passes its own tooling checkout as `toolchain_root`, so a
foreign PR checkout without a `.venv` can still be checked with trusted
`pyrefly`/`ruff`/`pytest` inside the sandbox (PR code is executed only there). `guardian_review.py
--repo-root` now allows `GUARDIAN_EVIDENCE=1` because the sandbox is the
boundary (when isolation cannot be proven, the review continues with
`could_not_run` and says so).

## Benchmark

`scripts/guardian_verifier_bench.py` measures execution evidence on the curated
fixtures in `benchmarks/guardian/pr-*.yaml`:

- It replays the recorded reviews in `benchmarks/guardian/results.jsonl`,
  collects real execution evidence at each fixture's reviewed commit (a
  detached worktree with the toolchain linked), applies evidence-gated
  annotation to the same findings, and re-scores with `bench.score`.
- Output: `benchmarks/guardian/experiments/786-execution-verifier/offline-results.json`;
  the companion README records the measured before/after table and the
  limitations.

The **live** skeptic effect (re-judging frozen finder passes with execution
evidence in the prompt, using a provider) is the same paired-replay arm as
`scripts/guardian_replay_skeptic.py` and requires a provider API key. This
checkout has no provider key, so the committed artifact measures the
deterministic offline annotation/completion stage; it does not claim a model
verdict change. The command to run a live arm once a key is available is in
`benchmarks/guardian/experiments/786-execution-verifier/README.md`.

<!-- START_CGIS_RELATED -->
**Code:** [`src/cgis/guardian/`](../src/cgis/guardian/) · [`scripts/guardian_verifier_bench.py`](../scripts/guardian_verifier_bench.py) · [`scripts/guardian_replay_skeptic.py`](../scripts/guardian_replay_skeptic.py)

<!-- END_CGIS_RELATED -->
