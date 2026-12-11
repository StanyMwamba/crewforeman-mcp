# Muse Code worker

CrewForeman drives two equal workers: Muse Code (`muse`) and DeepSeek
Harness (`dsh`). This page is the Muse-side reference - install and login,
models and routing, concurrency, permissions, pricing, and the sandbox
state. DeepSeek Harness details live in [INSTALL.md](INSTALL.md) and
[OPERATIONS.md](OPERATIONS.md); running both vendors at once is in
[PARALLEL.md](PARALLEL.md).

Verified against Muse Code 1.4.24. Muse Code is not bundled with this package.

## Install and login

Install the Muse Code CLI separately (binary `muse`, e.g.
`~/.local/bin/muse`), then authenticate out of band:

```sh
muse login
```

`muse auth set --provider ... --api-key-stdin` also works. CrewForeman
never passes keys on argv. Point CrewForeman at the binary with
`muse_bin` (env `MUSE_BIN`); the default is `muse` on `PATH`.

## Models and routing

| Model | Role | Config key |
| --- | --- | --- |
| `muse-spark-1.3` | build, review and crosscheck default | `muse_default_model` |
| `muse-spark-1.3` | probe and readiness ping | `muse_probe_model` |

`muse exec --list-models` lists what the CLI knows (`muse-wonder-1.0`,
`muse-ember-1.0`, `muse-spark-1.3[-contributor]`,
`muse-spark-1.2[-contributor]`); provider `meta`. Banner/header lines in
the output are rejected; only validated model ids are kept. Operators can
list the same catalog through the connector:
`crewforeman-mcp --list-models muse` (discovery runs
`muse exec --list-models`).

Routing to Muse is per seat, never global: `builder_provider: "muse"`
sends the build, `reviewer_provider: "muse"` sends the independent
reviewer, and `crosscheck_crew_provider` / `crosscheck_crew_model` select
the crosscheck checker crew (same-vendor by default; see
[CROSSCHECK.md](CROSSCHECK.md)). The `workers` job field splits one job's
team across Muse and `dsh` at once (see [PARALLEL.md](PARALLEL.md)).

## Concurrency

Muse caps parallel agents; the connector detects the limit and uses the
max. The CrewForeman override `muse_max_concurrent_agents` wins over the
default (`min(16, 2 x CPU)`); `0` means auto-detect. After a quota or 429
error the connector records a backoff event and suggests half the
effective limit.

## Permissions

Headless runs use `muse exec --json --workspace <dir> --model <id>` with
`--prompt-file` for long prompts (never a huge argv). The default
approval mode is `on-request` with the approval judge on; an explicit
`muse_approval_mode` may set `--approval-mode` instead. Approval and the
OS sandbox stay ON: CrewForeman never passes `--yolo`,
`--disable-sandbox` or `--disable-approval`. `--trust-workspace` (the
builder default) loads local workspace rules so delegation can run; it
does not disable approvals or the sandbox. Without it the CLI reports
"Agent delegation: auto unavailable: workspace is untrusted".

- `read-only` (reviewer default) - inspection only: `--disable-write` plus
  `--disable-shell`, so no mutating shell runs.
- `workspace-write` (builder default) - read/write inside the workspace
  with `--trust-workspace` for agent delegation.

Resume passes `--session-id` whenever a session id is recorded.
A stopped session is absent from `muse sessions --json` (running only)
yet `muse exec --session-id` continues it transparently (verified on
1.4.24: same stream id, first envelope at sequence 2; see
`tests/fixtures/muse/muse-1.4.24-stopped-continue.jsonl`); an unknown
id is adopted fresh under the requested id (exit 0). There is no
`muse resume <ref>` headless probe -- `resume` opens the interactive
session and never exits 0 without a terminal. The record labels the
observed outcome (`resumed` / `adopted` / `failed`). A read-only connector policy pins `--disable-write` /
`--disable-shell` (and drops `--trust-workspace`) even on builder-role
runs; the record reports the effective flags, not the role default.
Cancel kills the whole process tree (`platforms.kill_tree` over a
pre-signal `descendant_pids` snapshot, so a `setsid` grandchild is
reaped too; `terminate_tree` on Windows).

## Cost

No dollar cost appears in the JSONL events: a genuine native reported
charge wins first (including a valid zero), then `muse_prices` overrides,
then a fresh exact catalog row, then the built-in table (see
[PRICES.md](PRICES.md)). There is no `muse-ember-1.1` exclusion: it is
priced only by a fresh exact row, never prefix-derived, and unknown
models stay unpriced - unknown cost, never a false zero, and never
blocking an uncapped job. Run records and status carry per-vendor token
and cost rows.

Repeated `run.usage` events are treated as cumulative snapshots and are
never summed twice. The cost cap is enforced at the first usage event
whose cumulative priced total crosses it. Honest limit: `muse` emits
`run.usage` at run end, so mid-run enforcement depends on an event
arriving early; subsequent phases are refused once settled spend crosses
the cap.

## Privacy

`-contributor` models may share prompts with Meta. They are refused by
default and run only with an explicit opt-in (`muse_contributor_ok: true`
per job or config, with a clear refusal message naming the switch).
Leave the switch off for private repositories. `meta` is accepted as an
alias of the `muse` provider.

## See also

- [INSTALL.md](INSTALL.md) - install, keys, model choice.
- [OPERATIONS.md](OPERATIONS.md) - full Muse config key table.
- [PARALLEL.md](PARALLEL.md) - Muse and dsh in parallel, mixed teams.
- [CROSSCHECK.md](CROSSCHECK.md) - same-vendor crosscheck, opt-in cross-vendor.
- [LIMITATIONS.md](LIMITATIONS.md) - per-OS boundary limits.
