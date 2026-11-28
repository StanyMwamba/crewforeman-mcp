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
`muse-spark-1.2[-contributor]`); provider `meta`.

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
`--prompt-file` for long prompts (never a huge argv). Approval and the OS
sandbox stay ON: `--yolo`, `--disable-sandbox` and `--disable-approval`
are never passed. Delegation needs a trusted workspace
(`--trust-workspace`, the builder default); without it the CLI reports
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

No dollar cost appears in the JSONL events: cost is priced from the
configurable Muse price table (`muse_prices` overrides any row; unknown
models stay unpriced - unknown cost, never a false zero). Run records and
status carry per-vendor token and cost rows.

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
