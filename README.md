# CrewForeman [![CI](https://github.com/StanyMwamba/crewforeman-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/StanyMwamba/crewforeman-mcp/actions/workflows/ci.yml)

CrewForeman 3.15.1 is a local stdio MCP server that runs supervised agent teams — MiMo Code (`mimo`), Muse Code (`muse`), DeepSeek Harness (`dsh`), and Codex (`codex`), alone or in mixed teams — with automatic wave sizing, pre-review gates, crosscheck, and cross-vendor review.

## Roles
| Role | Who | What it does |
|---|---|---|
| Builder | `mimo`, `muse`, `dsh`, or `codex` | Auto-sizes waves to the worker's limit, builds, and revises on notes. |
| Crosscheck crew | Same worker (`mode="crosscheck"`) | Second crew in the same environment cross-checks each part. |
| Independent reviewer | Another vendor (`anthropic`, `codex`, `mimo`, `muse`, `dsh`) | Read-only session scores 0–10 and lists blocking defects. |
| Client / coordinator | Your MCP client (Claude, Cursor, VS Code) | Calls `crewforeman`, answers `needs_input` pauses, reads the result. |

**Using a reviewer from a different vendor means a model never grades its own work.**
Configure a second-vendor `reviewer_provider` (otherwise `reviewer_same_vendor_policy="ask"` pauses in `needs_input`) - see [docs/REVIEWER.md](docs/REVIEWER.md).
The lead sizes waves from each worker's detected limit and merges candidates - see [docs/TEAMS.md](docs/TEAMS.md).
Opt-in `mode="crosscheck"` checks parts inside each worker environment ([docs/CROSSCHECK.md](docs/CROSSCHECK.md)); disjoint write sets or mixed `workers` run in parallel ([docs/PARALLEL.md](docs/PARALLEL.md)).

## Method
CrewForeman creates one work item per brief, deduplicates active runs, auto-sizes waves up to the worker's detected concurrency, and runs an automatic gate before any paid review.
```mermaid
flowchart LR
    A[Request<br/>idempotency_key] --> B{Admit + work_id<br/>active duplicate?}
    B -- yes --> R[Return existing run]
    B -- no --> D[PLAN.json + auto waves<br/>loop guard]
    D --> G1{Auto pre-review gate<br/>secrets · detected lint & tests}
    G1 -- fail --> G[Revise<br/>quality_rounds]
    G1 -- pass --> E[Cross-vendor review<br/>round 2+: delta only]
    E --> F{Score ≥ 8.5<br/>0 blocking?}
    F -- no --> G --> D
    F -- yes --> H[Journal + result.json<br/>MCP task completes]
```
## Outcomes
```mermaid
flowchart LR
    A[Team builds<br/>+ loop guard] -- done --> G{Auto gate:<br/>secrets · lint · tests}
    A -- stalls --> X[Rescue team] --> G
    A -- loop / cap / quota --> S([stopped · budget_exceeded<br/>deadline_exceeded · no_balance])
    G -- cap hit --> GF([gate_failed])
    G -- pass --> R{Review<br/>score ≥ 8.5?}
    R -- pass --> OK([ok / ok_rescued])
    R -- review error --> U([ok_unreviewed])
    R -- no --> T{Tries left?}
    T -- yes --> F[Fix with<br/>reviewer notes] --> G
    T -- no --> N([ok_below_gate])
    classDef good fill:#e6f4ea,stroke:#1a7f37,color:#0f3d1e;
    classDef warn fill:#fff4e5,stroke:#9a6700,color:#4d3300;
    classDef step fill:#f6f8fa,stroke:#57606a,color:#1f2328;
    classDef rescue fill:#ddf4ff,stroke:#0969da,color:#0a3069;
    class OK good; class N,U,GF,S warn; class A,G,R,T,F step; class X rescue;
```
`ok`, `ok_rescued`, `ok_below_gate`, and `ok_unreviewed` produce usable output; `gate_failed`, `stopped`, `budget_exceeded`, `deadline_exceeded`, `no_balance`, `crosscheck_below_threshold`, and `error` are failures; `needs_input` pauses for an answer. See [docs/STATUS.md](docs/STATUS.md).

## Convergence
Recorded runs, not a benchmark. One representative job, round by round in its accepted run.

| Round | What the reviewer checked | Review length | Score | Blocking defects |
|---:|---|---|---:|---:|
| 1 | Full review | Long | 7.5 | 1 |
| 2 | Flagged defects + new changes | Shorter | 8.5 | 0 |

**Skills that learn (`auto_skills` = `auto` | `propose` | `off`):** Recurring tasks draft a checklist reviewed at 8.5/10 and promote after five uses (≥3 scored, median within 0.3 of baseline, blocking-rate rise ≤0.05) - see [docs/skills.md](docs/skills.md).

## Install
Python 3.9+ and at least one worker CLI (`mimo`, `muse`, `dsh`, or `codex`) - see [docs/INSTALL.md](docs/INSTALL.md).
```sh
python3 -m pip install .
crewforeman-mcp --help
```
Add to your MCP client ([docs/CLIENTS.md](docs/CLIENTS.md)) and call `crewforeman` (poll with `crewforeman_status`, resume with `crewforeman_resume`):
```json
{"mcpServers": {"crewforeman-mcp": {"command": "crewforeman-mcp",
  "env": {"DEEPSEEK_API_KEY": "...", "DSH_BIN": "/path/to/dsh"}}}}
```
CrewForeman uses its configured state directory even if it starts in a protected folder. Each job uses the workspace you select.

## MiMo Code worker

Use `builder_provider: "mimo"` with a model listed in your MiMo configuration. See the [MiMo guide](docs/MIMO.md) for setup and team limits.

## Guarantees
- Local stdio JSON-RPC; no hosted service (optional `mimo serve` runs on `127.0.0.1` only).
- Automatic per-worker concurrency probing and whole-job time/cost budgets tracked per vendor and model.
- Pre-review gate runs secrets plus auto-detected lint and tests (skipped when undetected or no code changed).
- `PLAN.json` diff verification (warns by default) and deterministic loop guard (`stopped` on ping-pong/no-change).
- Preflight probes catch quota/auth failures with the exact vendor remedy; configured backup builder and backup reviewer can take over.
- Decaying failure notes, worktree pipelining (`git apply --check`), and every run is saved as Markdown and JSON with token usage, estimated cost and the review trail in `~/DeepSeek-MCP/runs/`.
## Limits
- **macOS:** Seatbelt denies writes outside the workspace (`os_sandbox` / `mimo_os_sandbox="auto"`); reads and network are unrestricted.
- **Linux:** Landlock ABI 3+ (or `bwrap`); `UNSANDBOXED` when no boundary exists, `require` refuses, ABI 1-2 degraded.
- **Windows:** write-restricted token plus workspace/temp ACE; `delete_outside=unverified` unless proven.
- **Reviewer & data:** Model score is judgement, not proof; local records and journals are plaintext on disk.

## Documentation
| Page | Contents | Page | Contents |
|---|---|---|---|
| [Install](docs/INSTALL.md) | Setup | [Teams](docs/TEAMS.md) | Wave sizing |
| [Reviewer](docs/REVIEWER.md) | Vendor choice | [Crosscheck](docs/CROSSCHECK.md) | Crew check |
| [Parallel](docs/PARALLEL.md) | Mixed jobs | [Operations](docs/OPERATIONS.md) | Config & budgets |
| [MiMo](docs/MIMO.md) / [Muse](docs/MUSE.md) | Workers | [Codex](docs/CODEX.md) | Codex builder and reviewer |
| [Skills](docs/skills.md) | Auto-skills | [Status](docs/STATUS.md) | Status values |
| [Clients](docs/CLIENTS.md) | Examples | [Limitations](docs/LIMITATIONS.md) | Boundaries |

## License
MIT. See [LICENSE](LICENSE).
