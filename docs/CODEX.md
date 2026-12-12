# Codex reviewer

CrewForeman can use the OpenAI Codex CLI (`codex`, verified with codex-cli
0.171.0) as an independent reviewer. Codex counts as a different vendor from
MiMo, Muse and DeepSeek, so it satisfies the cross-vendor review rule. Access
is subscription-based (ChatGPT subscription); no API key variable is needed.

## Setup

1. Install the Codex CLI from the vendor distribution.
2. Log in once: `codex login` (ChatGPT subscription; the CLI reports being
   logged in using ChatGPT and stores the grant in `auth.json` under the
   Codex config directory).
3. Do the login on the machine that runs the connector, in the same user
   context the connector process starts from; a login done in another user
   context is not visible to the connector.

No key variable is configured: unlike API reviewers there is no `*_API_KEY`
entry for Codex.

## Routing

Select Codex per job or in the config. Both keys are required: the reviewer
candidate is only built when a model is set, so a provider without a model
never selects Codex (same contract as the other reviewer providers,
`docs/REVIEWER.md`):

```json
{"reviewer_provider": "codex", "reviewer_model": "gpt-5.1-codex"}
```

`reviewer_model` is passed as `-m <model>` to the CLI.

## Models

Discovery reads the bounded `$CODEX_HOME/models_cache.json` file
(`~/.codex` by default) and uses `models[].slug` only where supported and
visible. No subprocess runs for discovery and no `codex models list`
command is assumed. The file is re-read automatically when it changes
(mtime/size signature), so a refreshed cache is picked up without a
restart; a missing or unreadable file serves no stale ids. In that case
the catalog is the static known models only. Limitation: the cache is
written by `codex` itself; CrewForeman never writes it.

## Command and sandbox guarantee

The connector runs (workspace path shown as a placeholder):

```text
codex exec --json --sandbox read-only --cd /srv/workspace [-m <model>] "<review brief>"
```

`--sandbox read-only` is always passed for reviews and is the read-only
guarantee: the reviewer can read the workspace but cannot write it. Verified
against codex-cli 0.171.0: a review run that attempted to create a file in the
workspace had the write denied and still returned a correct review. The
full-auto mode and the approvals-and-sandbox bypass flag are never passed for
reviews.

The adapter pins the `--cd <workspace>` spelling for the working directory.
It can also capture the final review text via `-o` (`--output-last-message`)
`FILE` when called directly with an output file; the harness review path
relies on the event stream instead.

Outside a git checkout the adapter adds `--skip-git-repo-check` (documented
by `codex exec --help` on codex-cli 0.171.0 for non-git workspaces);
read-only mode is unchanged. Every `codex exec` runs with
`stdin=DEVNULL` (plus a timeout): with an open pipe as stdin the CLI waits
on "Reading additional input from stdin..." forever. Telemetry is switched
off as far as the CLI exposes: `-c analytics.enabled=false` plus explicit
OTLP exporter disables (`-c otel.exporter="none"`,
`-c otel.trace_exporter="none"`, `-c otel.metrics_exporter="none"`) are
passed on every argv, and no `OTEL_*` exporter variables reach the child
environment. The `[otel]` keys and the `"none"` variant are the CLI's own
(verified against codex-cli 0.171.0: unknown keys/variants are rejected,
including for `-c` under `--strict-config`), so TOML-configured OTLP
exporters are overridden per invocation. codex-cli 0.171.0 silently accepts
misspelled `-c` keys, so acceptance of a flag does not by itself prove the
CLI honours it; the provable part is that validated flags are present in
the argv and the child environment carries no OTEL exporter (see the module
docstring for the provable-vs-unverified split).

Sandbox modes are role-based (spellings verified against
`codex exec --help` on codex-cli 0.171.0): reviewer, audit and probe roles
run `--sandbox read-only`; builders and mixed workers run
`--sandbox workspace-write` so they can write their own workspace.
`danger-full-access` is never emitted.

## Review report

The adapter parses the JSONL event stream into the same review report shape as
the other reviewers: score 0-10, blocking defects, fix list. Events seen in
the real fixture: `thread.started` (carries `thread_id`), `turn.started`,
`item.started`, `item.completed` (agent messages, tool calls, command
executions), `turn.completed` (carries `usage`). The exact header is
`Reviewed by: OpenAI (Codex)/<model>`.

## Subscription usage semantics

`turn.completed` usage carries `input_tokens`, `cached_input_tokens`,
`cache_write_input_tokens`, `output_tokens` and `reasoning_output_tokens`;
the connector records all of them per vendor and model (cached tokens are
recorded, never re-priced). Dollar cost for Codex
is subscription-based: the record carries the literal string
`"subscription"` as its cost with cost source `subscription` (a
subscription reviewer has no per-token price row, so no fake price is
ever computed and nothing blocks on an unknown cost; it is never the
number 0), and the
run record and job status show the Codex token split with the subscription
cost label (`cost: subscription`).

## Preflight

Selection runs after the deterministic gate and before any paid review. The
connector runs the READY ping in configured order and uses the first
cross-vendor candidate that answers `READY`. A Codex candidate that is not
logged in or whose subscription is exhausted fails preflight immediately and
the connector moves to the next candidate; quota and auth failures never
consume a paid review attempt. `review_preflight` defaults to true, and
selection still performs its own READY ping even when the redundant round
preflight is disabled.

## Error remedies

| Symptom | Meaning | Remedy |
|---|---|---|
| Not-logged-in or auth error naming the login command | No Codex grant in this user context | Run `codex login` in the connector user context, then resume |
| Subscription exhausted, quota or billing error | ChatGPT subscription needs renewal | Renew the subscription, then resume; the run stays resumable |
| Reviewer write denied under the read-only sandbox | Expected: the sandbox holds | Not an error; the review still completes |
| `codex` binary missing | CLI not installed or not on PATH | Install the Codex CLI where the connector process can see it, then retry |
| Turn completed with no review text | The review carries no score | Retry the review or resume the job; the run stays resumable |

## Verify

Send a small job with `reviewer_provider: "codex"` and `reviewer_model`
set; the run record header reads `Reviewed by: OpenAI (Codex)/<model>` and
the per-vendor usage split names the codex vendor with the subscription cost
label. The same-vendor rule and candidate selection are in `docs/REVIEWER.md`;
Codex as an MCP client is in `docs/CLIENTS.md`.
