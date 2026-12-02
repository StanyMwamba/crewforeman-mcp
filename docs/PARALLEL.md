# Automatic parallel jobs (3.15.0)

Parallelism is automatic, not declared. When a Harness job is submitted
without `write_set`, the connector infers one from the brief, `PLAN.json` and
`SLICES.md`. A declared `write_set` or slice is trusted at confidence 1.0, and
a `PLAN.json` set at 0.93 is eligible. The job runs in parallel only when its
set is confident and disjoint from every running job in the same repo.
Otherwise it stays serial, exactly as before.

## Inference

`crewforeman_mcp/writesets.py` performs a cheap, deterministic pass. There is no
model call and no git subprocess in the inference path.

Signals, in precedence order:

1. `PLAN.json` top-level `write_set` (confidence 0.93), then part/slice write
   sets or `files_expected` (0.90).
2. `SLICES.md` `Writes:` lines (0.88).
3. Explicit brief lines such as `Files:`, `Write set:`, `Touching:`,
   `Modify:`, `Create:` or `Change:` (0.90).
4. Backticked paths in the brief (0.90).
5. Bare paths containing a slash or a known file extension (0.78).

Agreement between two or more independent sources adds 0.03. A brief that
asks for the whole repo (`entire repo`, `all files`, `everywhere`) is marked
wide, loses 0.20, and always stays serial. More than 40 inferred entries also
loses 0.10. Unknown or prose-only paths are not confident enough to parallel.

Only repo-relative forward-slash paths are stored. Absolute paths, `..`
escapes, `.git`, URLs, `PLAN.json`, `SLICES.md` and `CROSSCHECK.json` are
dropped. On Windows, comparisons use a case-folded key; git pathspecs are
always passed after `--`.

## Admission rule

For a queued job in a workspace that already has a running pipeline job:

| Situation | Result |
|---|---|
| `auto_parallel=false` | serial, reason `auto_parallel_disabled` |
| no inferred/declared write set | serial, reason `no_write_set` |
| confidence below `auto_parallel_min_confidence` (default 0.85) | serial, reason `low_confidence` |
| wide brief | serial, reason `wide_task` |
| inferred set overlaps a running job in the same repo | serial, reason `write_set_overlap` |
| a running peer has no/low-confidence set | serial, reason `peer_unknown_write_set` or `peer_low_confidence` |
| disjoint and confident | parallel, reason `disjoint_confident` |

Different workspaces are independent: the overlap and serial-peer tests only
compare jobs with the same canonical workspace. An ineligible active job in
another workspace neither blocks nor forces this job serial; a same-workspace
ineligible peer still keeps the safe serial path.

Each parallel job runs in its own detached git worktree based on the queue
base commit. The canonical tree is never written by the builder.

## Diff containment and re-integration

When a parallel job finishes, the connector captures its patch and compares
the actual changed files with the inferred write set.

- The patch is installed only when every changed file is inside the set and
  `git apply --check` (or the normal queue proof) succeeds.
- A file outside the set marks the patch `serial_reintegration` with the stray
  file list. It is not merged blindly. The connector re-runs that job's
  integration serially on the current canonical tree: a clean `git apply`
  first, then a three-way apply as a rebase. The paths and index state are
  snapshotted first, so a failed rebase is rolled back and never leaves
  conflict markers or unmerged entries. The resolution (`apply_clean` or
  `rebase_3way`) and the reason are recorded.
- If neither applies, the patch is retained as `manual`, the worktree is
  retained, and the run reports the conflict; the canonical tree is unchanged.
- A failed `git apply --check` follows the same serial path.
- An empty write set is never installed: it is treated as no proof and
  serialised. Overlap is case-insensitive (Windows/macOS safe), and
  traversal or absolute wildcard globs are rejected rather than widened.
  An absolute path inside the job workspace is normalised to repo-relative.

The run's `pipeline` block records the inferred write set, confidence, source,
parallel/serial decision and reason, peers, stray files, integration
resolution and any conflict.

## Configuration

| Key | Default | Meaning |
|---|---:|---|
| `auto_parallel` | `true` | Infer a set when none is declared and allow disjoint parallel jobs |
| `auto_parallel_min_confidence` | `0.85` | Minimum confidence for parallel eligibility |
| `pipeline_enabled` | `true` | Worktree/patch machinery must be enabled |
| `pipeline_isolation` | `worktree` | Only a worktree is supported |
| `pipeline_install` | `auto` | `auto`, `manual` or `off` |
| `pipeline_min_remaining_usd` | `1.0` | Budget headroom before an extra slot is used |
| `pipeline_max_pending_patches` | `8` | Bounded patch backlog |

The tool arguments `auto_parallel` and `auto_parallel_min_confidence`
override the config for one job. The effective values are frozen into the
job's `pipeline` block (`auto_parallel`, `auto_parallel_min_confidence`) and
the admission queue item, so a per-job argument still wins after the job is
queued or the live config changes. `write_set` and SLICES precedence are
unchanged; an explicit declaration always wins over inference. A per-job
`auto_parallel=false` keeps the job serial, but it still starts when no
same-repository peer is running.

MiMo children are not sized by the Harness probe: their ceiling is
`workflow.maxConcurrentAgents` from the mimocode configuration (else
`min(16, 2 x CPU cores)`), with limit backoff recorded - see
[OPERATIONS.md](OPERATIONS.md).

## Parallel MiMo + dsh (3.15.1)

3.15.1 runs both vendors at once, on top of the write-set rules above.
MiMo Code (`mimo`) and DeepSeek Harness (`dsh`) are equal workers; each is
documented in [MIMO.md](MIMO.md) and [OPERATIONS.md](OPERATIONS.md).

### Per-vendor running slots

MiMo and `dsh` jobs draw from separate running-slot budgets: a running MiMo
job never blocks a `dsh` job and a running `dsh` job never blocks a MiMo
job. Each vendor is capped only by its own detected limit - MiMo's
`workflow.maxConcurrentAgents` (MiMo's documented default is min(16, 2 x
CPU cores) when unset; see [MIMO.md](MIMO.md)), `dsh`'s detected agent
limit - with overrides `mimo_max_concurrent_agents` and
`dsh_max_concurrent_agents`. Same-vendor caps still apply unchanged, and
limit backoff is tracked per vendor.

### Cross-vendor parallel worktrees

Same-repo jobs with disjoint write sets run in parallel git worktrees
whatever the vendor: a MiMo job and a `dsh` job in one repo follow the same
admission table as two jobs from one vendor - confidence, overlap and
serial-peer checks, diff containment, and re-integration all behave exactly
as described above. The write-set decision itself stays vendor-blind.

### Mixed-team jobs (`workers`)

`workers` splits one job's team across vendors, which run simultaneously on
disjoint `PLAN.json` slices:

```json
{"workers": [{"provider": "mimo", "agents": 8},
             {"provider": "deepseek", "agents": 8}]}
```

Each entry is `{"provider": ..., "agents": ...}` and nothing else. Providers
are alias-normalised (`mimo`/`xiaomi` to `mimo`; `deepseek`/`dsh`/`harness`
to `deepseek`; `muse`/`muse_code`/`muse-code`/`meta` to `muse`;
`codex` to `codex`); each vendor may appear once and `agents` is a
non-negative integer. Every phase (planner, builder, crews, finisher,
rescue, revision, crosscheck) runs the selected worker: there is no
silent fallback to another vendor, and builder quarantine is tracked per
vendor. A job without `workers` is the unchanged single-vendor job. Slices
are distributed round-robin so the two vendor groups never touch the same
write set. Crosscheck runs inside each vendor environment at the same time:
MiMo crews build and cross-check the MiMo parts and `dsh` crews build and
cross-check the `dsh` parts, a checker never leaving its own vendor (see
[CROSSCHECK.md](CROSSCHECK.md)). Then ONE independent final review covers
the combined result - the configured reviewer, never switched per file;
a reviewer from a contributing vendor requires explicit consent.
Workers and scoped crosscheck sessions receive the working files and fresh, private Git metadata for each repository and submodule. Workspace history, remotes, and hooks stay in the source checkout.

### Dual-vendor lifecycle

Status shows each worker's vendor, agent count and last tool (persisted
durably while workers run, so `crewforeman_status` exposes
`workers_status` / `worker_resume` / `unfinished_slices` mid-run, not
only after the join). Cancel stops both process trees. Resume restores
each unfinished worker with its ORIGINAL slice assignment and its own
checkpoint/session (MiMo resumes with `-s <session>`); finished workers
are dropped, so an unfinished slice never changes vendor and no worker
is ever left empty. One failing worker
does not kill the other: the combined status is `partial` when at least one
vendor succeeded and `error` only when every vendor failed; the surviving
vendor keeps its slice.

### Per-vendor usage and cost

Run records and status carry per-vendor token and cost rows (MiMo priced
from MiMo tables, `dsh` from its own); concurrency limits and backoff are
tracked per vendor.

## Troubleshooting

- Job stayed serial: inspect `pipeline.unavailable_reason` or
  `pipeline.parallel_reason` in the run record.
- Confidence too low: name the files or directories in the brief, or add a
  `PLAN.json` `write_set`; prose-only sets are deliberately serial.
- Overlap: split the two jobs or declare narrower, disjoint prefixes.
- Install conflict: read `pipeline.integration` and `pipeline.install`; the
  worktree is retained when the patch could not be re-integrated.
- Do not run two jobs in the same non-git workspace in parallel; a git
  worktree is required for isolation.
