# Execution verifier benchmark (#786)

## What is measured

`scripts/guardian_verifier_bench.py` evaluates execution evidence on the
curated Guardian fixtures (`benchmarks/guardian/pr-*.yaml`) using the committed
recorded reviews (`benchmarks/guardian/results.jsonl`). For each fixture it
creates a detached worktree at the reviewed head, passes the trusted
repository `.venv` as the sandbox's read-only toolchain root, runs the new
sandboxed verifier on the fixture's changed files, and applies `annotate_findings` to every recorded
finding of that fixture. The same `bench.score` matcher then scores the findings
before and after annotation.

This is the deterministic offline arm: no model call is made, so it is
reproducible without an API key. The live arm — re-judging frozen finder passes
with execution evidence in the skeptic prompt, paired against the same passes
without evidence — needs a provider key per finding and is not run here.

## Results

Command:

```bash
uv run --frozen python scripts/guardian_verifier_bench.py \
  --out benchmarks/guardian/experiments/786-execution-verifier/offline-results.json
```

Recorded corpus: 118 scored rows over 6 fixtures, 760 ground-truth entries
(fixtures pr-122 and pr-142 contribute `could_not_run` with no changed eligible
`.py` file: pr-122 changes TypeScript/UI files and pr-142 changes docs only;
pr-140 ran `typecheck` failed while lint and targeted tests ran clean;
pr-141/143/144 ran typecheck, lint and every targeted pytest target clean, with
the number of pytest targets varying by fixture).

| arm | recall | precision | noise | matched |
|---|---:|---:|---:|---:|
| before (recorded, no execution evidence) | 0.0855 | 0.2305 | 188 | 65 |
| after (execution-evidence annotation) | 0.0855 | 0.2305 | 188 | 65 |

Evidence kinds over the 348 annotated recorded findings: `static` 347,
`typecheck` 1; 0 `test`/`repro`; 0 confidence raises. No recorded row changed
score.

## Interpretation and limitation

The measured offline effect on the recorded corpus is **zero** for
precision/recall/noise: execution evidence in this stage annotates findings and
raises confidence for failing targeted tests/reproductions; it never drops a
finding or changes a recorded skeptic verdict. The curated fixtures' recorded
findings were mostly already filtered by the skeptic and were not backed by a
failing targeted test at their reviewed heads (the historical PRs' own tests did
not cover the defects). `offline-results.json` records aggregate evidence kinds
(`static` 347, `typecheck` 1); it does not list the individual typecheck-backed
finding, so that annotation is not inspectable from the committed artifact alone.

Therefore this artifact measures evidence coverage and the deterministic
re-scoring stage, **not** the LLM skeptic's response to execution evidence. A
measured precision/recall/noise change from the model requires the live replay
arm (below) with a provider key; no provider key was available in the
implementation environment, so no live numbers are claimed.

## Live replay arm (requires a provider key)

`scripts/guardian_replay_skeptic.py` already performs paired per-finding replay
and its `_evidence_at` path calls the new `collect_evidence` (so the evidence
shown is execution evidence collected at the reviewed commit in the sandbox):

```bash
# record/freeze a finder pass if needed (guardian_bench --record-finder ...)
scripts/guardian_replay_skeptic.py --recording <recording.json> --control --out control.jsonl
scripts/guardian_replay_skeptic.py --recording <recording.json> --at <reviewed-head> --out treatment.jsonl
```

Requires `GUARDIAN_SKEPTIC` / model and the matching provider key. The paired
rows plus `bench.score` give the before/after precision, recall and noise for
the same frozen findings.
