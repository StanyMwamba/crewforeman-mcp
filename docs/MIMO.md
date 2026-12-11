# MiMo Code worker

CrewForeman drives two equal workers: MiMo Code (`mimo`) and DeepSeek
Harness (`dsh`). This page is the MiMo-side reference - install and login,
models and routing, concurrency, permissions, the optional serve/attach
listener, pricing, and the OS sandbox state. DeepSeek Harness details live
in [INSTALL.md](INSTALL.md) and [OPERATIONS.md](OPERATIONS.md); running both
vendors at once is in [PARALLEL.md](PARALLEL.md).

Verified against `mimo` v0.1.17. MiMo Code is not bundled with this package.

## Install and login

Install the MiMo Code CLI separately, then log its `xiaomi` provider in:

```sh
mimo providers login
```

That stores the provider credential inside MiMo's own configuration and is
the primary and verified authentication path. The alternative is a key in
the process environment: `MIMO_API_KEY` (or whichever variable a provider
entry names in `api_key_env`) is read only when `mimo providers login` has no
stored credential. As with every other provider, CrewForeman resolves the
variable **name** and never copies the value into a run record, checkpoint
or trace. This project documents no key formats and no base URLs.

Point CrewForeman at the binary with `mimo_bin` (env `MIMO_BIN` /
`DSH_MIMO_BIN` / `DEEPSEEK_MIMO_BIN`); the default is `mimo` on `PATH`.

## Models and routing

| Model | Role | Config key |
| --- | --- | --- |
| `xiaomi/mimo-v2.6-pro` | build, review and crosscheck default | `mimo_default_model` |
| `xiaomi/mimo-v2.6-flash` | probe and readiness ping | `mimo_probe_model` |

Routing to MiMo is per seat, never global: `builder_provider: "mimo"` sends
the build, `reviewer_provider: "mimo"` sends the independent reviewer, and
`crosscheck_crew_provider` / `crosscheck_crew_model` select the crosscheck
checker crew (same-vendor by default; see [CROSSCHECK.md](CROSSCHECK.md)).
The `workers` job field splits one job's team across MiMo and `dsh` at once
(see [PARALLEL.md](PARALLEL.md)). An empty value inherits the next level,
so a mixed setup can keep DeepSeek defaults and name `mimo` only where
wanted.

Model discovery runs exactly `mimo models --pure` (one `provider/model`
per line); no `list` subcommand or `--format` flag is assumed. Banner and
header lines are rejected. A `--refresh` retry runs only when the pure
listing is empty **and** the operator opted in (`mimo_models_refresh` /
`CREWFOREMAN_MIMO_MODELS_REFRESH=1`) **and** the online gates pass
(offline/CI/test environments block it). Results, failures included, are
cached for 300s. Operators list the catalog with
`crewforeman-mcp --list-models mimo`.

## Concurrency

MiMo caps parallel agents with `workflow.maxConcurrentAgents` in
`mimocode.jsonc`. The connector reads (never writes) the global
`~/.config/mimocode/mimocode.jsonc` and the project `mimocode.jsonc`; when
both set a positive value the larger wins. When neither does, MiMo's
documented default applies: **min(16, 2 x CPU cores)**. The CrewForeman
override `mimo_max_concurrent_agents` wins over all of them (`0` means
auto-detect). After a limit or 429 error the connector records a backoff
event and suggests half the effective limit.

## Permissions

Each MiMo child gets a per-run allow+deny permission map delivered through
the `MIMOCODE_CONFIG_CONTENT` environment variable: a JSON document the real
CLI merges over the project's own `mimocode.jsonc`, where it wins (verified
via `mimo debug config`). Nothing is written into the workspace on the
normal path, and `--dangerously-skip-permissions` is never passed unless the
documented `mimo_skip_permissions` opt-in is set.

The map is rendered from the run's sandbox preset:

- `read-only` - inspection only; `edit` denied, `bash` limited to a
  non-mutating allowlist behind a deny catch-all.
- `workspace-write` - normal builder preset; read/write inside the
  workspace, `bash` allowed but denied the documented mutating or escaping
  globs (`git push*`, `sudo *`, `rm -rf /*`, and similar).
- `danger-full-access` - everything allowed; documented opt-in only.

`external_directory` is scoped to the workspace in the first two presets.
MiMo's own built-in delete prompt (`permission requested: bash_delete ...;
auto-rejecting`) cannot be overridden by any permission key; treat a
reported permission error as such and re-run with the documented remedy.

## serve and attach

Optional shared-server mode (`mimo_use_serve`) starts `mimo serve` on a
loopback-only listener (`mimo_serve_host` default `127.0.0.1`,
`mimo_serve_port` `0` = OS-assigned) and runs `mimo run --attach <url>`
against it. A random per-server password is handed to the child only through
the `MIMOCODE_SERVER_PASSWORD` environment variable (never argv, never
logged); attach requests authenticate with HTTP basic auth (user
`mimocode`). Because attached tools execute inside the serve process, the
permission map is bound into the server environment at start, and a run may
only attach to a server whose preset matches its own. The connector itself
is stdio-only and opens no port of its own.

## Cost

Prices are USD per 1M tokens, from the pinned MiMo price table
(`mimo_prices` overrides any row; unknown models stay unpriced):

| Model | Input | Cache hit | Output |
| --- | ---: | ---: | ---: |
| `xiaomi/mimo-v2.6-pro` | $0.435 | $0.0036 | $0.87 |
| `xiaomi/mimo-v2.6-flash` | $0.14 | $0.0036 | $0.28 |

Cost prefers the genuine CLI-reported step cost, including a valid zero
(`cost_source: "vendor"`), else operator/catalog/built-in token pricing
(`cost_source: "price_table"`), else is reported unknown - never a false
zero and never blocking an uncapped job. MiMo jobs are priced from MiMo tables, never from DeepSeek
rates; run records and status carry per-vendor token and cost rows, and
reasoning tokens count as output unless a price says otherwise.

## OS sandbox state

`mimo_os_sandbox` governs the OS boundary around MiMo children
(`auto` | `require` | `off`, default `auto`). It is independent of
`os_sandbox`, which governs `dsh` children and may legitimately be `off`
where the two sandboxes cannot nest (macOS Seatbelt inside Seatbelt).

- `auto` - enforce the boundary where the platform supports it and record
  `UNSANDBOXED` honestly when it does not.
- `require` - refuse to run without an enforced boundary
  (`sandbox_unavailable: OS sandbox required but not enforced`).
- `off` - no OS boundary.

When the boundary is enforced, MiMo's own state directories
(`~/.local/share/mimocode`, `~/.local/state/mimocode`, `~/.cache/mimocode`,
`~/.config/mimocode`; resolve them from `mimo debug paths` when possible)
are granted as extra write paths so the CLI can maintain its state, while
writes outside the workspace stay blocked. The run record's `os_sandbox`
block reports the real enforced state, never an optimistic one.
`MIMOCODE_AUTO_APPROVE_DELETE=1` (which makes MiMo approve its delete
prompt) is set only when the process runs inside an enforced OS sandbox -
without it a delete can reach outside the workspace. The `mimocode.jsonc`
permission map remains the second layer inside whatever the OS boundary
allows.

## See also

- [INSTALL.md](INSTALL.md) - install, keys, model choice.
- [OPERATIONS.md](OPERATIONS.md) - full MiMo config key table and state paths.
- [PARALLEL.md](PARALLEL.md) - MiMo and dsh in parallel, mixed teams.
- [CROSSCHECK.md](CROSSCHECK.md) - same-vendor crosscheck, opt-in cross-vendor.
- [LIMITATIONS.md](LIMITATIONS.md) - per-OS boundary limits.
