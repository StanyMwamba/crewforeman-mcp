# CrewForeman [![CI](https://github.com/StanyMwamba/crewforeman-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/StanyMwamba/crewforeman-mcp/actions/workflows/ci.yml)

CrewForeman is a local MCP server that coordinates coding agents. Give it a brief and a workspace. It assigns the work, runs project checks, and requests an independent review.

[Install](#install)

## Roles

| Role | Who | Responsibility |
|---|---|---|
| Builder | `mimo`, `muse`, `dsh`, or `codex` | Implements assigned changes and addresses review findings. |
| Crosscheck crew | A second team using the same worker | Checks individual assignments when crosscheck mode is enabled. |
| Independent reviewer | A review model from a different vendor than the builder | Examines the changes, scores the work, and identifies blocking defects. |
| Client / coordinator | The MCP client | Submits the brief, answers requests for input, and retrieves the result. |

## Method

CrewForeman reuses active jobs with the same key and schedules new work within each worker’s capacity. Acceptance requires a review score of at least 8.5/10 and zero blocking defects.

```mermaid
flowchart LR
    A[Request<br/>idempotency_key] --> B{Admit + work_id<br/>active duplicate?}
    B -- yes --> R[Return existing run]
    B -- no --> D[PLAN.json + waves<br/>loop guard]
    D --> G1{Pre-review gate<br/>secrets · lint · tests}
    G1 -- fail --> G[Revise<br/>quality_rounds]
    G1 -- pass --> E[Cross-vendor review<br/>round 2+: delta only]
    E --> F{Score ≥ 8.5<br/>0 blocking?}
    F -- no --> G --> D
    F -- yes --> H[Journal + result<br/>MCP task completes]
```

## Outcomes

```mermaid
flowchart LR
    A[Team builds<br/>+ loop guard] -- done --> G{Gate:<br/>secrets · lint · tests}
    A -- stalls --> X[Rescue team<br/>finishes the work] --> G
    G -- cap hit --> GF([gate_failed])
    G -- pass --> R{Cross-vendor review<br/>score ≥ 8.5 and 0 blockers?}
    R -- yes --> OK([Accepted])
    R -- no --> T{Tries left?}
    T -- yes --> F[Fix with<br/>reviewer notes] --> G
    T -- no --> N([Returned<br/>below gate])
    classDef good fill:#e6f4ea,stroke:#1a7f37,color:#0f3d1e;
    classDef warn fill:#fff4e5,stroke:#9a6700,color:#4d3300;
    classDef step fill:#f6f8fa,stroke:#57606a,color:#1f2328;
    classDef rescue fill:#ddf4ff,stroke:#0969da,color:#0a3069;
    class OK good; class N,GF warn; class A,G,R,T,F step; class X rescue;
```

Check the final status before using the changes. `ok_unreviewed` means review did not finish. Resume a `needs_input` run after answering its question. [Status reference](docs/STATUS.md)

## Review example

One recorded job reached acceptance after the builder fixed a blocking defect.

| Round | What the reviewer checked | Review length | Score | Blocking defects |
|---:|---|---|---:|---:|
| 1 | Full review | Long | 7.5 | 1 |
| 2 | Flagged defects + new changes | Shorter | 8.5 | 0 |

## Install

Configure a supported worker CLI. From the cloned repository, use Python 3.9 or later to install CrewForeman.

```sh
python3 -m pip install .
crewforeman-mcp --help
```

Register the command in your MCP client.

```json
{
  "mcpServers": {
    "crewforeman-mcp": {
      "command": "crewforeman-mcp"
    }
  }
}
```

Submit a brief and workspace with `crewforeman`. Track the run with `crewforeman_status` and answer pending questions with `crewforeman_resume`.

## Guarantees

CrewForeman tracks job budgets, checks for secrets, and runs detected lint and tests before review. Local run records include findings, token usage, and estimated cost.

## Limits

Workers and reviewers may send code to their model providers. Local run records are plaintext. Filesystem protections vary by platform. [Sandbox limits](docs/LIMITATIONS.md)

## Documentation

| Page | Contents | Page | Contents |
|---|---|---|---|
| [Install](docs/INSTALL.md) | Setup | [Teams](docs/TEAMS.md) | Wave sizing |
| [Reviewer](docs/REVIEWER.md) | Vendor choice | [Crosscheck](docs/CROSSCHECK.md) | Crew check |
| [Parallel](docs/PARALLEL.md) | Mixed jobs | [Operations](docs/OPERATIONS.md) | Config & budgets |
| [`dsh`](docs/INSTALL.md) / [MiMo](docs/MIMO.md) / [Muse](docs/MUSE.md) / [Codex](docs/CODEX.md) | Workers | [Status](docs/STATUS.md) | Status values |
| [Skills](docs/skills.md) | Auto-skills | [Limitations](docs/LIMITATIONS.md) | Boundaries |
| [Clients](docs/CLIENTS.md) | Examples | | |

## License

[MIT](LICENSE).
