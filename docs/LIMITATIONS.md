# Known limitations and failure modes (3.15.0)

Only limitations that remain in this version are listed here.

## Platform boundaries (3.15.0)

Every sentence below is tied to the boundary evidence for that OS. If a gate is
red, or a claim has not been run yet, the claim is narrowed, never widened.

- **macOS:** CrewForeman runs builders under a Seatbelt profile when
  `sandbox-exec` passes the probe. The boundary suite proves that creating,
  modifying, truncating, renaming and deleting files outside the workspace is
  refused, and that `..` and resolved-symlink escapes are refused. Reads are not
  restricted, and network access is not restricted.
- **Linux:** CrewForeman runs builders under a Landlock ruleset applied by an
  unprivileged launcher when the kernel reports Landlock ABI 3 or newer. The
  same file-write, rename and delete claims apply, and the boundary suite runs
  on `ubuntu-24.04` (CI pins that runner because `ubuntu-latest` is Ubuntu
  26.04, where `actions/setup-python` has no Python 3.9 build). With `linux_sandbox` set to `landlock`, ABI 1-2 kernels run degraded and do not claim the truncate protection they cannot provide; the default `auto` falls back to `bwrap`, else the run is `UNSANDBOXED`. Network access is not
  restricted.
- **Windows:** CrewForeman runs builders with a write-restricted token and an
  ACE for the restricting SID on the workspace and its temp directory. The
  first real `windows-2025` run (GitHub run 42629362611, 3.13.2) failed in the
  sandbox probe with `AttributeError`, `logon_sid=None`, `admin=False` and
  `usable=false`; CI stopped with "no enforced OS sandbox on this host" before
  the suite or the boundary. 3.13.3 fixed the probe; run 42648360100 then
  proved it (`usable=true`, `write_restricted=true` on both Pythons) but the
  suite was red and the membership query failed (`WinError 1309`). 3.13.9
  addresses the 3.13.3 suite failures; the next GitHub run is the only
  Windows evidence. The hosted runner account is an Administrators member, but the failed probe's
  `admin=False` was produced before a reliable elevation check and is not
  evidence that the token is unelevated; `admin` (process-token elevation) and
  `admin_member` (account group) are recorded separately and membership is not
  claimed while the query errors. Until the next run is green no Windows
  boundary is claimed.
  If that run reaches the boundary, the suite requires create, modify, append
  and truncate denials outside the workspace; delete and rename outside are
  recorded and stay `delete_outside=unverified` unless the run proves them. The
  boundary child is a minimal native helper: Python 3.15.2 itself exits
  `0xC0000142` at DLL init under the write-restricted token on windows-2025
  (CPython treats that status as a desktop-heap startup failure), so the test
  exercises the ACL policy with a native process. This does not prove that a
  Python child starts under the token; the product's real child is `dsh`, and
  its startup under the restricted token is still unproven until a run shows
  it. A `0xC0000142` from any spawned child is recorded as unverified, never as
  a denial. The
  standard-user path is not proven by CI: the user's Windows 11 arm64 VM run
  (WINDOWS_TEST.md in the VM test package) remains the only standard-user
  evidence, and it must be re-run after this change. No no-admin claim is made.
  Network and UNC writes are not blocked.
- **When no boundary is available:** `os_sandbox=require` refuses to start the
  builder. `os_sandbox=auto` starts it only with `degraded=true`, and the run
  header prints `UNSANDBOXED`. A run record never reports `enforcement=enforced`
  unless the probe and the canary both passed.
### Child shutdown and the Windows stop path

- **The stdout read end is never closed under a live writer.**  The connector
  gives the child's stdout to one pump thread, which closes the stream only
  after a real EOF.  A deliberate stop keeps draining while the captured
  process group is alive, then escalates SIGTERM to SIGKILL; the retry/degrade
  path (`flush on a closed handle` -> one fresh retry, then `ok_unreviewed`)
  remains as a backstop.  On POSIX a regression test proves that a grandchild
  writing 2.5 s after the direct child exits is still captured.
- **Windows has no SIGTERM grace on a deliberate stop.**  `platforms.terminate_tree`
  uses `taskkill /T /F`, so the force-stopped child cannot run a post-stop
  session-log flush; the connector still keeps the pipe open to EOF and never
  closes it from the waiter, but a final flush *after* a forced Windows kill is
  not guaranteed.  A normal Windows exit still drains inherited stdout to EOF
  up to `EXIT_GROUP_DRAIN_SECONDS`; the closed-handle retry/degrade is the
  backstop for the forced-stop case.
- **No-pgid path.**  When Windows (or an unusual POSIX leader) has no pgid, the
  group is considered gone only when the stdout pump reaches a real EOF.  A
  grandchild that redirects stdout away from the inherited pipe is therefore
  invisible; cleanup is deferred and `stream_abandoned`/`cleanup_deferred`
  are recorded only when EOF never arrives.  No claim is made that such a
  redirected child has exited.
- **Scope:** this is a file-write boundary, not a container, VM, network
  firewall or malware sandbox. It does not protect against kernel or sandbox
  exploits, a compromised `dsh` install, a different same-user process, or
  secret exfiltration over the network. Run records are plaintext.
- **Reviewer:** the reviewer is a model. Its score is judgement, not proof of
  correctness.
- **Restart:** restarting Claude Desktop is best-effort and OS-specific. macOS
  uses Automation (`osascript`), Windows uses `taskkill`/`start`, and Linux is
  best-effort against the beta client whose desktop-entry name varies; use the
  explicit command override when resolution fails.

## Team size (any-number manual sizing)

Manual `subagents`/`crosscheck_crews`/`crosscheck_crew_size` accept any
positive size; there is no fixed total, wave-count, or schema maximum. The
limit that remains is at-once execution: each wave is capped at host
concurrency (CPUs-2 / RAM bound, lowered by worker limits), with
`ceil(N / concurrency)` waves, under the job deadline and cost caps.

## MiMo worker (3.15.0)

- **Real `mimo` is never exercised in CI.** The suite drives fake `mimo`
  programs only (recorded JSONL event streams, auth/limit/network errors,
  slow and silent runs, serve/attach) on macOS, Ubuntu and Windows under
  Python 3.9 and 3.15. The event schema, serve/attach CLI and health facts
  below were verified by hand against real `mimo` v0.1.17 and the fakes
  reproduce them; anything not listed there is not proven by CI and needs
  an adapter update first.
- **Event schema (verified on `mimo` v0.1.17).** `mimo run --format json`
  emits JSONL events with top-level `type`, `timestamp` (ms), `sessionID`
  and a `part` payload (except `error`): `text` carries `part.text`,
  `step_start` is `part.type == "step-start"`, `step_finish` carries
  `part.reason`, `part.tokens` (`{total, input, output, reasoning, cache:
  {read, write}}` - the cache field is a dict) and `part.cost` (the CLI's
  own USD for that step); `tool_use` carries `part.tool`, `part.callID`
  and `part.state.{status, input, output, metadata, title}` (subagents
  appear as `tool == "actor"` with a spawn operation); `error` carries
  `error.name` and `error.data.{message, statusCode, isRetryable,
  metadata}`. Recorded, sanitized samples live in `tests/fixtures/mimo/`
  and are replayed by both the parser tests and the fake programs. Cost
  prefers the CLI-reported `part.cost` sum (`cost_source: "vendor"`),
  falls back to the price table (`"price_table"`), and is unknown - never
  zero-filled - when neither exists. Legacy `data`-shaped events remain
  accepted as a tolerant fallback only.
- **Serve/attach contract (verified on `mimo` v0.1.17).** `mimo serve`
  takes `--hostname <h>` (default 127.0.0.1) and `--port <n>` (0 =
  OS-assigned) - there is no `--host` flag - and prints
  `mimocode server listening on http://127.0.0.1:<port>` on stdout;
  readiness is `GET /global/health` returning 2xx (`/healthz` answers
  503 and is not a ready check). The server is unsecured unless
  `MIMOCODE_SERVER_PASSWORD` is in its environment; CrewForeman generates
  a per-server password, passes it only via that env var to `mimo serve`
  and to every `mimo run --attach <url>` (never in argv, never recorded),
  and sends HTTP basic auth on health probes. `--dir` stays the absolute
  workspace path (it is the path on the remote server when attaching).
  Attached runs speak the same JSONL event stream as a direct run
  (verified).
- **`mimocode.jsonc` is MiMo's permission system, not an OS sandbox. Since 3.15.1 the connector wraps `mimo` in the same OS boundary used for `dsh` when `os_sandbox` is enabled (Seatbelt / Landlock / write-restricted token); the permission rules stay a second layer, and the run record reports the real state of both layers - never an enforced boundary that was not applied.
  under Platform boundaries. The skip-permissions opt-in disables even the
  MiMo-side checks and is dangerous. In attach mode one server is bound to
  one preset; a mismatched attach is refused.
- **Unknown MiMo prices stay unknown.** A model with no `mimo_prices` row
  and no built-in price records `cost_known=false` and a `null` cost; it is
  never zero-filled.

| Area | Limitation | Behaviour / workaround |
| --- | --- | --- |
| Packaging | `pip install .` uses a small in-tree PEP 517 backend so it works offline; that backend does not implement editable installs (PEP 660). | Install into a venv with `pip install .`, or run `python -m crewforeman_mcp` from the repository root for a source-linked development loop. |
| Path matching | Plan, write-set and record matching folds case on Windows only. macOS is matched case-sensitively: APFS can be formatted case-sensitive, so the host-wide "every Mac ignores case" assumption would merge `A.py` and `a.py` into one plan entry on such a volume. | Declare each file with its on-disk spelling; on a case-insensitive Mac volume a differently-cased declaration is not treated as the same file. |
| Sandbox | The OS boundary is a file-write boundary only, and it differs per platform: macOS Seatbelt, Linux Landlock at ABI 3 or newer, Windows write-restricted token. ABI 1-2 Linux and hosts without a usable wrapper run degraded or `UNSANDBOXED`, never as an enforced boundary. | Read the run's `os_sandbox` object and header, and the per-OS limits below. Review the workspace before accepting output. |
| Windows | The first real `windows-2025` run (42629362611) failed in the sandbox probe before the suite or boundary ran (`AttributeError`, `logon_sid=None`, `admin=False`, `usable=false`). 3.13.3 fixed the probe; run 42648360100 proved it (`usable=true`, `write_restricted=true` on both Pythons) but the suite was red (82 failures + 141 errors on 3.9; 83 + 139 on 3.15) and `admin_member` errored (`WinError 1309`). 3.13.9 was green in run 42697229851; 3.14.3 is green on both Windows Pythons in run 43453684037 (head a2c0ada, 6/6 jobs). The runner account is an Administrators member, but the failed probe's elevation value is not evidence; `admin` (token elevation) and `admin_member` (account group) are recorded separately. In the green 3.14.3 run the boundary required create/modify/append/truncate denials outside the workspace; delete/rename outside is recorded and stays `delete_outside=unverified` unless the run proves it. The token blocks file writes only; network and UNC writes are not blocked. The standard-user path is still established only by the user's Windows 11 VM run. | Process-tree termination uses `taskkill /T /F`; paths use `%APPDATA%`/`%LOCALAPPDATA%`. Run as a standard user; no no-admin claim is made. Report a failing case with the run id. |
| Resume | Resume can only continue from a checkpoint boundary. Work done by a DSH process killed mid-tool-call is repeated. | Skeleton and checkpoints are written before each phase; finished revisions are reused. |
| Live scaling | The candidate score is a deterministic heuristic, not a model review. It can misjudge unusually formatted output. | Threshold, max extra waves and the whole-job budget are configurable; set `live_scaling=false` to disable. |
| Reviewer | The reviewer is a fresh Harness process; `reviewer_model`/`reviewers` can put it on another vendor, but a legacy `dsh_bin` wrapper that does not set a vendor label is fail-closed and pauses once. | Configure `reviewers` (see `docs/REVIEWER.md`); the same-vendor question is explicit and labelled. |
| Mixed models | A child model override inside the parent `workflow` cannot be enforced or killed mid-flight by the connector. `MODEL_AUDIT.json` evidence is cross-checked, but unsupported overrides degrade to `unverified`, never `verified`. | Use `model_plan_enforcement="strict"` to stop rather than degrade; pin the whole-job cost ceiling. |
| Model prices | A model with no `model_prices`/`reviewer_prices` row and no built-in price has unknown cost. | Record the price row; the run keeps `cost_known=false` and never fabricates a number. |
| Model discovery (dsh) | `dsh` has no model-list command; the catalog is config-declared, plus an optional probe (see below). | Add a `providers[]` entry, or set `builder_allow_unlisted_models=true` for a new `dsh` model. |
| Model discovery (Codex) | The catalog comes from the bounded `$CODEX_HOME/models_cache.json` file Codex itself writes, re-read automatically when it changes (mtime/size); no subprocess runs. A missing or unreadable file serves no stale ids. | Falls back to the static allow-list. |
| Model discovery (MiMo) | Discovery reads one model id per line from `mimo models --pure` output only (banner/header lines rejected); a `--refresh` retry runs only when the pure listing is empty and the operator opted in. | Falls back to the static allow-list when the command fails. |
| Backup builder | One switch per run, never recursive; a backup cannot start after the failed builder wrote files. | Inspect `run["backup_builder"]`; the header names the class and model. |
| Default dollar caps | There are no default dollar caps: `job_max_cost_usd`/`daily_*` stay unset and `backup_builder_max_cost_usd` is uncapped by default (`None`). Only explicit user caps enforce. | Set an explicit cap to bound spend; `0` disables the backup phase. |
| Traces | Export is optional and best effort. A broken OTLP/Langfuse endpoint is logged; it never fails the run. | Traces and timelines remain on disk under the state directory. |
| Retention | Cleanup is off by default (`retention_days=0`) and never removes the newest `keep_runs`/`keep_jobs`. | Use `crewforeman_maintenance` with `dry_run` first. |
| Browser | `take_screenshot` needs an installed Chrome/Edge or an OS screenshot helper and, on macOS, Screen Recording permission. | Returns `unsupported` with the missing dependency; it does not install anything. |
| Transport | The connector itself is stdio-only and opens no port; optional `mimo serve` mode starts a loopback-only server bound to 127.0.0.1 with a per-server password (`MIMOCODE_SERVER_PASSWORD`). There is no authentication layer or multi-user mode. | Run one server process per client; use the client's own access control. |
| Keys | Direct API tools require `DEEPSEEK_API_KEY` in the server environment (or the Harness credentials file); CLI builders use native auth. Key values are never written to run records. | Configure the key in the MCP client's `env` block, not in prompts. Default client snippets stay keyless. |

- MiMo Code 0.1.17 itself adds a `"$schema"` key to an existing project `mimocode.jsonc` when it loads it (observed with plain `mimo debug config`). CrewForeman never writes that file; the settings are kept, only the key is added by the CLI.

## Price catalog (4.1.0)

- **Base rates only.** Only `cost.input`, `cost.cache_read`, and
  `cost.output` (plus optional `reasoning`) are used. Tiered and
  context-over-200k rates are ignored, so long-context actuals can differ.
- **Stale means unknown.** A catalog older than `price_catalog_ttl_seconds`
  (default 30 days), corrupt, disabled, or with a rejected row serves no
  catalog price. Unknown cost never blocks an uncapped job and never
  invents a rate; it fails closed only under a user-configured cap.
- **Auto-refresh and parse cache.** A missing or stale catalog refreshes
  automatically on real builder use from the fixed
  `https://models.dev/api.json` (no credentials/secrets, no redirects,
  5s timeout, private atomic cache), under the same offline/CI/test
  gates - never in tests, CI, or offline runs;
  `price_catalog_auto_refresh=false`, the offline environment, or an
  explicit `price_catalog_path` turn it off, and the legacy
  `CREWFOREMAN_PRICE_CATALOG_REFRESH=1` still forces it on
  (`=off` forces it off). Attempts are throttled to one per 300s. The
  parsed catalog is cached by (path, mtime, size): an unchanged file is
  not re-parsed, a changed local file reloads immediately.
- **The local file may be absent.** With no models.dev file, pricing falls
  back to built-in tables, then unknown. See `docs/PRICES.md`.

## Model discovery probes

- **DeepSeek/dsh (official endpoint only, wired into discovery).** The
  probe is wired only into `dsh`/`deepseek` model discovery and listing;
  other builders never call it, and callers need no key (no key means
  local catalog only). When listing models or
  resolving an unknown DeepSeek model on the official default endpoint
  (`https://api.deepseek.com`) with an existing `DEEPSEEK_API_KEY`
  (`credentials.resolve_key`), CrewForeman may `GET
  https://api.deepseek.com/models` (`data[].id`) automatically. It is
  never required: no key means the local catalog only, with no error. A
  custom provider endpoint is never probed and custom credentials are
  never sent there; the `dsh` CLI itself is never invoked for discovery.
  Probes are disabled via `CREWFOREMAN_OFFLINE`, in CI, during tests,
  with `deepseek_models_enabled=false`, or with
  `CREWFOREMAN_DEEPSEEK_MODELS_REFRESH=off`. No redirects are followed,
  with a 5s timeout and a 256KiB cap; positive results cache for 3600s
  (`deepseek_models_ttl_seconds`), failed probes are throttled for 300s
  and fall back to the last cached/local ids. The cache holds ids and
  timestamps only, never keys.
- **MiMo.** `mimo models --pure` is the listing; `--refresh` retries only
  when the pure listing is empty **and** the operator opted in
  (`mimo_models_refresh` / `CREWFOREMAN_MIMO_MODELS_REFRESH=1`) **and**
  the online gates pass. Banner/header lines are rejected.
- **Codex.** The bounded `$CODEX_HOME/models_cache.json` is re-read
  automatically when the file changes (mtime/size); no subprocess runs.
- **Muse.** Discovery runs `muse exec --list-models` with banner/header
  rejection. Repeated `run.usage` events are cumulative snapshots (never
  summed twice); the cost cap is enforced at the first usage event whose
  cumulative priced total crosses it. Honest limit: `muse` emits
  `run.usage` at run end, so mid-run enforcement depends on an event
  arriving early; subsequent phases are refused once settled spend
  crosses the cap.
