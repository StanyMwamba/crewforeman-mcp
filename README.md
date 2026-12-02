# CrewForeman [![CI](https://github.com/StanyMwamba/crewforeman-mcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/StanyMwamba/crewforeman-mcp/actions/workflows/ci.yml)

CrewForeman is a local MCP server that coordinates supervised crews of coding agents. Give it a brief and a workspace. A lead builder splits the work, crews build their assigned parts, and CrewForeman runs project checks and sends the combined result to an independent reviewer.

[Install](#install)

## Roles

| Role | Who | Responsibility |
|---|---|---|
| Builder | `mimo`, `muse`, `dsh`, or `codex` | The lead plans the work, combines crew results, and directs fixes. |
| Crosscheck crew | A different crew, using the same vendor by default | Checks assignments built by another crew when crosscheck is enabled. |
| Independent reviewer | A separate reviewer, from a different vendor by default | Reviews the combined changes, scores the work, and flags blocking defects. |
| MCP client | The app you use to submit the job | Sends the brief, answers questions, and retrieves the result. |

## Method

CrewForeman schedules independent assignments in parallel when capacity allows. In crosscheck mode, a separate crew checks each assignment before final review.

```mermaid
flowchart LR
    A[Brief and workspace] --> B[Lead assigns work]
    B --> C[Crews build their parts]
    C --> D{Crosscheck enabled?}
    D -- yes --> E[Other crews check each part]
    D -- no --> F[Combine the changes]
    E --> F
    F --> G[Project checks and final review]
```

[Crew coordination in the architecture guide](ARCHITECTURE.md#3-crews-delegation-and-waves)

## Outcomes

A successful review requires at least 8.5/10 and zero blocking defects. CrewForeman can attempt a rescue when a stalled builder leaves usable work.

```mermaid
flowchart LR
    A[Builder runs] -- build ready --> G{Project checks pass?}
    A -- stalled --> X[Attempt rescue]
    X -- usable result --> G
    X -- no usable result --> GF([Return status])
    G -- yes --> R{Review passes?}
    G -- no --> T{Revisions left?}
    R -- yes --> OK([Accepted])
    R -- changes needed --> T
    R -- unavailable --> U([Review incomplete])
    T -- yes --> F[Builder revises] --> G
    T -- no --> GF
    classDef good fill:#e6f4ea,stroke:#1a7f37,color:#0f3d1e;
    classDef warn fill:#fff4e5,stroke:#9a6700,color:#4d3300;
    classDef step fill:#f6f8fa,stroke:#57606a,color:#1f2328;
    classDef rescue fill:#ddf4ff,stroke:#0969da,color:#0a3069;
    class OK good;
    class GF,U warn;
    class A,G,R,T,F step;
    class X rescue;
```

Check the run’s review status before using the changes. When the run reports `needs_input`, answer its question and resume it. [Status reference](docs/STATUS.md)

[Quality control in the architecture guide](ARCHITECTURE.md#6-quality-control)

## Install

Use Python 3.9 or later. Set up a worker ([MiMo Code](docs/MIMO.md#install-and-login), [Muse Code](docs/MUSE.md#install-and-login), [`dsh`](docs/INSTALL.md), or [Codex](docs/CODEX.md#setup)) and [configure a reviewer](docs/REVIEWER.md).

From the cloned repository, install with [pipx](docs/INSTALL.md#install). The installation guide also covers virtual environments.

```sh
pipx install .
crewforeman-mcp --help
```

Register the command in your [MCP client](docs/CLIENTS.md).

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

## Documentation

| Page | Contents | Page | Contents |
|---|---|---|---|
| [Install](docs/INSTALL.md) | Setup | [Teams](docs/TEAMS.md) | Wave sizing |
| [Reviewer](docs/REVIEWER.md) | Vendor choice | [Crosscheck](docs/CROSSCHECK.md) | Crew check |
| [Parallel](docs/PARALLEL.md) | Mixed jobs | [Operations](docs/OPERATIONS.md) | Config & budgets |
| [`dsh`](docs/INSTALL.md) / [MiMo](docs/MIMO.md) / [Muse](docs/MUSE.md) / [Codex](docs/CODEX.md) | Workers | [Status](docs/STATUS.md) | Status values |
| [Skills](docs/skills.md) | Auto-skills | [Limitations](docs/LIMITATIONS.md) | Boundaries |
| [Clients](docs/CLIENTS.md) | Examples | [Architecture](ARCHITECTURE.md) | System design and diagrams |

## License

[MIT](LICENSE).
