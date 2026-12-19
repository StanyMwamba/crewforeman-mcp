# How the agent team works

This page describes the team the lead can use. Team sizes are derived from the host (see [Automatic capacity](#automatic-capacity)); there are no fixed shipped subagent counts. `crewforeman-mcp --capacity` prints the resolved values for this host offline.

## The lead

The lead is the main builder session. It reads the brief, chooses the parts, reads a compact summary of each wave, merges the best candidate, runs the checks, and drives revisions. The lead reads wave summaries, not every draft.

## Team size

New MCP jobs fill the first wave up to the estimated host and worker limits. CrewForeman checks available RAM on Windows, macOS, Linux and other hosts with available-page counters and shares capacity among active jobs. Mixed teams share one budget. A builder may launch fewer agents than requested. Detected accelerators are reported separately because remote builders run inference elsewhere.

The operator sets `team_sizing_policy` in server configuration or `CREWFOREMAN_TEAM_SIZING_POLICY` in the environment. The default `automatic` ignores caller counts, including zero and per-worker counts. `advisory` records the suggestion without limiting the first wave. `manual` honours any positive explicit count N; it runs in `ceil(N / concurrency)` waves. Resume keeps the saved plan.

### Any number of agents

With manual sizing, `subagents` may be any positive integer (50, 200 and so on). Agents run in `ceil(N / concurrency)` waves: the number running at once stays capped at host concurrency (CPUs minus 2, or the RAM bound, lowered by any worker limit), and the rest run in later waves. The job deadline and cost caps still apply to the whole run.

- Set `CREWFOREMAN_TEAM_SIZING_POLICY=manual` (or `team_sizing_policy: manual` in config). `max_waves` (default 4) only sets the automatic total (`host_concurrency x max_waves`, 36 on a 9-slot host); `max_explicit_subagents_ceiling`, when set, still tightens explicit caps.
- Example call: `subagents=50`, `crosscheck_crews=5`, `crosscheck_crew_size=10`.

### Automatic capacity

When a sizing key is `auto`, CrewForeman derives it from the host instead of a fixed number. `crewforeman_mcp/resources.py` detects effective CPUs without logging host identifiers (process affinity where available, the cgroup CPU quota on Linux, otherwise `os.cpu_count()`) and total RAM (`/proc/meminfo` and cgroup limits on Linux, `sysctl` on macOS/BSD, `GlobalMemoryStatusEx` via ctypes on Windows, `os.sysconf` elsewhere); each dimension is labelled measured or fallback. `crewforeman_mcp/capacity.py` then applies one shared heuristic:

- Reserve 2 CPUs (`CPU_RESERVE`) and 1 GiB RAM; budget 768 MiB per concurrent agent (`RAM_PER_AGENT_BYTES`). CPU bound `max(1, cpus - 2)` and RAM bound `max(1, (ram - 1 GiB) // 768 MiB)`; `concurrency` is the smaller known bound.
- `total_capacity = concurrency × max_waves` (default 4 waves; `max_waves` accepts any positive int); an explicit `max_explicit_subagents` may raise the total only up to `max_explicit_subagents_ceiling` (any positive int, no fixed cap) when set. Manual explicit `subagents` N is any positive int, run in `ceil(N / concurrency)` waves with at-once capped at host concurrency. Both `subagent_soft_cap` and `max_explicit_subagents` resolve to `total_capacity`; `default_subagents` resolves to `min(total_capacity, 2 × concurrency)`.
- Small hosts scale down and large hosts scale up: 1 CPU / 2 GiB gives concurrency 1 and total 4; 32 CPUs / 64 GiB gives 30 and 120. If neither CPUs nor RAM can be determined, the fallback is concurrency 2 and total 8.
- Labels stay honest: detected CPUs/RAM are measured or fallback, but the arithmetic is always `inferred` (or `fallback` when unknown), never measured. An explicit config value is labelled `config`; a vendor-supplied limit keeps its own label (config, documented, or probe), and vendor readers with no known real limit fall back to the derived concurrency as `inferred_capacity`.
- Explicit values only tighten: a positive int in config (or the `DSH_*` env equivalents such as `DSH_MAX_EXPLICIT_SUBAGENTS`) takes `min(derived, explicit)` and can never raise a derived cap. `0` disables automatic sizing for `default_subagents` and `subagent_soft_cap`. A vendor concurrency limit tightens only the per-wave concurrency, not the total.
- Nothing here spends money to learn the host: detection reads OS counters and local config only, and `crewforeman-mcp --capacity` prints detected resources, resolved caps, sources, and reasons offline with no paid probes. Set a positive int to cap a large host down, or `0` to turn automatic subagents off.
- `max_concurrency` (config `max_concurrency` or env `CREWFOREMAN_MAX_CONCURRENCY`) sets an explicit concurrency override; it is clamped to the RAM bound so it can never promise more agents than the reserved RAM budget allows. The RAM-per-agent budget (`ram_per_agent_bytes`, default 768 MiB), the RAM reserve (`ram_reserve_bytes`, default 1 GiB), and the CPU reserve (`cpu_reserve`, default 2) are each configurable, and the derived bounds follow the configured values.
- Remote-model workers mostly wait on the network while inference runs elsewhere, so CPU is often not the binding limit in practice; the CPU bound nevertheless stays the safe default, and operators who know their workers are network-bound can raise `max_concurrency` up to the RAM bound.
- `crewforeman-mcp --capacity` prints, for each setting, the resolved value together with its source (for example measured, fallback, inferred, or config), so an operator can see why a limit has the value it has.


## Waves

A wave is a group of agents working at the same time. `_wave_sizes` fills each wave up to the detected Harness child concurrency, so a team of 10 at concurrency 4 runs as 4 + 4 + 2. It never starts more children than Harness allows. `max_harness_jobs` (default 4) separately caps concurrent Harness jobs and queues the rest in order.

## Splitting the work and choosing candidates

Each subagent takes a different approach or a separate part of the task and writes a candidate file first. A wave saves its results to `wave-<n>-results.md`. A sub-leader then writes `wave-<n>-summary.md` with the best candidate path, strengths, defects, discarded approaches and a seed for the next wave. The lead compares those summaries and combines the best work into one final answer. Later waves are seeded with the best candidate and its defect list, not started from scratch.

## Live scaling

When a wave's candidates score below `live_scaling_threshold` (default 7.0), CrewForeman can add a new wave with different approaches. It adds at most `live_scaling_max_extra_waves` waves (default 2), needs at least 120 seconds left, and, when a job budget is set, needs at least 10 percent of it unspent. An unknown cost is treated as over budget. A strong wave adds nothing.

## Rescue team

If the builder stalls or hits its time limit but has left usable output files, a short rescue finisher can complete the work. It gets at most 8 minutes and 12 tool calls and never extends the whole-job deadline. It is reported as a rescue, not as a normal completion.

## Loop guard (new in 3.14.1)

While a builder or finisher runs, the connector watches the raw Harness event
stream and the workspace digest for four deterministic signs: the same failing
command with the same error, edits that alternate between the same two
contents on one file or hunk, a run of tool calls with no workspace change, and
the same test-failure signature. Thresholds are configurable:
`loop_guard_repeat_command` (3), `loop_guard_edit_pingpong` (3),
`loop_guard_nochange_calls` (40) and `loop_guard_same_test_failure` (3).

Only when a threshold fires can the optional cheap DeepSeek confirmation run
(`loop_guard_confirm`, off by default); a veto keeps the agent running and is
recorded, and a missing key keeps the deterministic decision. The response
ladder is: a nudge writes `LOOP_GUARD_NUDGE.md`, emits a progress line, and
(because a headless child has no live message channel) restarts the builder
once with the nudge and the evidence in its task when budget allows; then a
re-plan stops the looping attempt and hands the work to a fresh finisher;
then a hard stop that ends the attempt and skips the review. Escalation needs
another full threshold of evidence, so one transient repeat cannot stop a
healthy run. The run record stores
`loops_caught`, the actions and an approximate tokens-saved estimate, and the
same block is appended to `WASTE_REPORT.md`. The idea is credited to
TokenEconomizer (Apache-2.0) in `CREDITS.md`; no source code is copied.

## Revision loop

After the build, the independent reviewer scores the result and lists blocking defects. The target is 8.5/10 with zero blocking defects. `quality_rounds` (default 3) caps the revisions. Each later review re-checks the flagged defects and the new changes, using test results the connector signed itself. The reviewer is read-only by default; `allow_writing_reviewer` is an operator-only escape hatch.

`quality_convergence` defaults to `observe`, which records a would-stop convergence decision but keeps the normal loop. `auto` stops the loop and asks one question when the score stops improving.

### Review scope and follow-up tags

Pre-existing issues in untouched code go under `## Follow-ups (pre-existing,
non-blocking)`. Every follow-up line starts with exactly one tag: `[security]`
or `[data-loss]` (blocking) or `[minor]` (non-blocking regardless of wording).
An untagged follow-up containing a security or data-loss keyword is treated as
blocking (fail safe), so a double negation cannot hide a real finding. See
[REVIEWER.md](REVIEWER.md) for the parser mapping and examples.

## Resumable reviews and pre-flight (new in 3.9.2)

A review checkpoints its completed areas, findings and test reruns to `REVIEW.partial.md` and `REVIEW.partial.json`. If the connector stops, a resume checks only the remaining areas and merges carried findings under their original severity. Before a paid review, a short READY ping through the same reviewer path checks credit, auth and reachability. `review_preflight` defaults to `true`; `review_preflight_timeout` defaults to 45 seconds.

## Multi-agent efficiency (new in 3.10.0)

### Project map

When a workspace has a `PROJECT_MAP.md`, the connector stores a private
per-project record under the connector state directory, keyed by
a hash of the workspace path (`project-maps/<hash>.json`, owner-only
permissions); it holds the bounded map body and the fingerprint and is never
copied into the repository, a run record or a result. The fingerprint is the git
HEAD plus the working-tree status when git is available, otherwise the tracked
file list and mtimes. The map text is bounded at 12,000 characters.

Before the next builder starts, the connector compares the saved fingerprint with
the current one and offers the map in one of three states: `new` (map present, no
saved record), `reuse` (fingerprints match, with "Reuse this map; verify only what
you change."), or `stale` (fingerprints differ, with "This map is stale; refresh
PROJECT_MAP.md before you finish."). The run record keeps only the compact
summary - state, presence, bytes, version and a short fingerprint - never the
workspace path or the map body.

### Slice overlap warnings

Before a wave, the builder writes `SLICES.md`: each wave, then each slice, then a
`Writes:` line naming the files that slice may touch. The connector parses the
file and compares write-sets inside the same wave. Two slices in one wave that
share a file produce an overlap warning. The warning is deliberate: warn, not
block. It appears in the run record, in the result header and in the run metrics,
so the lead can reassign the file or accept the overlap. A file used by slices in
different waves is not an overlap.

### Waste report and team sizing

At the end of a multi-agent run the builder writes `WASTE_REPORT.md` with
`Agents launched`, `Agents used` and `Agents discarded` (a compact
`N launched / M used / K discarded` line also parses). The connector stores the
counts and the waste ratio in the run record. An explicit `Waste ratio:` is
clamped to 0..1 and still requires a launched count; otherwise the ratio is
discarded divided by launched, with discarded derived from launched minus used.
No launched count (or zero launched) means no ratio.

Team sizing reads the mean waste ratio from comparable history. When it is at or
above `WASTE_NUDGE_THRESHOLD` (0.35), the automatic start is reduced by up to
`WASTE_NUDGE_STEP` (2 agents), bounded by the configured floor, and the sizing
reason names the nudge. A lower or absent ratio changes nothing, and an explicit
`subagents` count is never nudged.

## Mixed models and competing candidates (new in 3.12.0)

`builder_model` / `builder_provider` set the parent builder. Empty values
inherit `dsh_model` / `dsh_provider`, so the default stays DeepSeek. A per-job
`builder_model` / `builder_provider` argument wins for that job only. The
connector writes a workspace-local 0600 provider/model overlay, passes it as
`--patch`, keeps the key in the environment, and deletes the overlay in a
`finally` block. No overlay is generated for the default target, so the 3.11.0
argv is byte-identical.

`slice_models` maps a slice name to `"provider/model"` or
`{provider, model}`; the connector validates every entry, caps the map at
`builder_model_max_slices` (8), and injects a deterministic `## Model plan`
section. Each child agent sets `provider` and `model` explicitly. The builder
writes `MODEL_AUDIT.json`; the connector cross-checks requested pairs, observed
models and existing files. A missing or ignored audit is `unverified`, never
`verified`; `model_plan_enforcement="warn"` marks the run degraded and
`strict` stops it before review.

`model_candidates` maps a slice to 2..N model specs. Each candidate is a child
on that model and writes `candidates/<slice>--<tag>.<ext>`. The connector
scores the files with the existing candidate scorer, picks the highest score
(lower known cost, then configured order on a tie), copies the winner over the
slice's first `Writes:` path from `SLICES.md`, and records
`model_competition`. The cap is `model_candidates_max` (3 extra candidates per
job). A competition without a whole-job cost ceiling records
`budget_warning="no_whole_job_ceiling"`; the connector cannot kill one child
inside the parent workflow, so `model_plan.midflight_kill=false` is recorded.

## Backup builder model (new in 3.12.0)

`backup_builder_model` (empty disables) names a second builder model. It uses
the same `dsh_bin` and the normal model overlay; no separate binary or wrapper
is needed. `backup_builder_provider` is optional, and
`backup_builder_max_cost_usd` is uncapped by default (`None`); an explicit
positive value is its own independent ceiling (`0` disables the backup
phase), and the whole-job ceiling can only make it smaller. There is no
default dollar cap.

The switch table is deliberately narrow: credit/budget and auth switch
immediately; service unavailable (5xx) and dropped streams switch only after
`backup_builder_min_attempts` (2) and a RetryPolicy allowance; stalls,
timeouts, cancellations, low or missing scores and gate/review/revision
outcomes never switch. A builder that already wrote files is skipped with
`reason="side_effects"` because rerunning would mix partial artifacts. The
backup is never recursive and never switches twice.

The result header says
`| backup builder: <vendor>/<model> (main failed: <reason class>)`, and
`run["backup_builder"]` records status, class, redacted main error, attempts,
ceiling and settlement. The switch is not sticky: later waves and revisions
use the configured main builder again. The backup builder's vendor joins the
reviewer's builder-vendor set because it may have built the job.

## MiMo Code workers (new in 3.15.0)

MiMo Code (`mimo`, v0.1.17) is a second-vendor worker. Any seat can be
MiMo: the parent builder (`builder_provider: "mimo"`), the independent
reviewer (`reviewer_provider: "mimo"`), a crosscheck builder or checker
crew (`crosscheck_crew_provider`), or a backup builder/reviewer when
DeepSeek is quarantined or failing. The default model is
`xiaomi/mimo-v2.6-pro` (`mimo_default_model`) for build, review and
crosscheck work; probes and readiness pings use `xiaomi/mimo-v2.6-flash`
(`mimo_probe_model`). A MiMo reviewer is cross-vendor against DeepSeek
builders, so the "never grade your own work" rule keeps holding, and the
`READY` preflight ping works for MiMo candidates too.

The adapter runs `mimo run "<task>" --format json --dir <folder> -m
<provider/model>` and maps the live event stream to the normal progress,
events and run record. Since 3.15.1 `mimo` children run inside the same OS boundary as `dsh` children when `os_sandbox` is enabled; the per-run `mimocode.jsonc` permissions stay a second layer and run records report the real state. Parallel MiMo agents can share one `mimo serve`
server (`mimo_use_serve`) with `mimo run --attach <url>`. Every child gets
a per-run `mimocode.jsonc` mapped from the sandbox preset (a read-only
reviewer cannot edit or run mutating commands) and never a blanket
`--dangerously-skip-permissions`; that flag is only behind the documented
`mimo_skip_permissions` opt-in. MiMo child concurrency comes from
`workflow.maxConcurrentAgents` in the mimocode configuration (see
[OPERATIONS.md](OPERATIONS.md)), and per-vendor token and cost rows appear
in the run record and the spend reports.

## Pipelined builds (new in 3.11.0)

A job may declare a `write_set` (repo-relative prefixes or globs) or a `slice`
name from `SLICES.md`. When the queue is full and a running base job is in its
review phase, one disjoint job may start in its own git worktree, with its own
patch and its own reviewer. Unknown or absent write-sets overlap everything, so
a job that does not declare one stays serial. Plan widening defers further
starts until that job is done.

The connector never merges patches before install. In FIFO order it proves the
whole accepted set applies with `git apply --check` in a throwaway worktree;
any conflict applies nothing to the canonical tree and reports
`install_conflict`. A manual patch at the head is a drain point: later patches
stay pending until an operator installs or discards it. The lead still owns the
shared files; pipelining is a scheduling feature, not a second integrator.

The deterministic gate runs before the first reviewer call. Failure revises the
builder without spending a reviewer call, and after `gate_max_revisions` the
run ends `gate_failed` rather than pretending the work was reviewed. Failure
notes from previous runs of the same task type are advisory: they add a short
pre-flight list to the next builder prompt and never change the score.

## Settings

| Setting | Default | Effect |
|---|---:|---|
| `default_subagents` | auto (host-derived) | Ceiling for the automatic start; positive int only tightens, `0` disables automatic sizing |
| `subagent_soft_cap` | auto (host-derived) | Soft cap on automatic sizing (= total capacity); positive int only tightens, `0` disables |
| `max_explicit_subagents` | auto (host-derived) | Hard ceiling on a caller count (= total capacity); positive int only tightens |
| `max_harness_jobs` | 4 | Concurrent Harness jobs; 0 disables the cap |
| `quality_max_rounds` | 3 | Default revision limit |
| `quality_convergence` | observe | `auto` asks instead of looping |
| `live_scaling` | true | Enable extra waves for weak candidates |
| `live_scaling_threshold` | 7.0 | Weak-candidate score |
| `live_scaling_max_extra_waves` | 2 | Extra-wave limit |
| `review_preflight` | true | READY ping before a paid review |
| `review_preflight_timeout` | 45 | Pre-flight timeout in seconds |
| `independent_review` | true | Independent review for real work |
| `builder_model` | "" | Parent builder model; empty inherits `dsh_model` |
| `builder_provider` | "" | Parent builder provider; empty inherits `dsh_provider` |
| `slice_models` | {} | Per-slice model map, capped at 8 |
| `model_candidates` (tool) | {} | Competing candidates per slice, capped at 3 extras |
| `model_plan_enforcement` | warn | `warn` degrades, `strict` stops on an unverified plan |
| `backup_builder_model` | "" | Backup builder model; empty disables |
| `backup_builder_max_cost_usd` | None (uncapped) | Backup phase's own ceiling; explicit positive only, 0 disables |
| `reviewers` | [] | Ordered reviewer candidates; empty keeps the legacy wrapper |
| `reviewer_same_vendor_policy` | ask | `ask` offers same-vendor choices; `never` removes them |

The score target is 8.5/10. A reviewer is a model: its score is judgement, not proof.

## Constants

| Constant | Value | Effect |
|---|---:|---|
| `project_map.MAX_MAP_CHARS` | 12000 | Bounded map offered to the next builder |
| `project_map.MAX_FILES` | 2000 | File-list fingerprint bound |
| `slices.MAX_TEXT` | 20000 | Bounded slice plan read per wave |
| `waste_report.MAX_TEXT` | 20000 | Bounded waste report read at the end |
| `WASTE_NUDGE_THRESHOLD` | 0.35 | Mean waste ratio that nudges the start down |
| `WASTE_NUDGE_STEP` | 2 | Agents removed by one waste nudge |
