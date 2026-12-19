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
    "crewforeman": {
      "command": "crewforeman-mcp"
    }
  }
}
```

Submit a brief and workspace with `crewforeman`. Track the run with `crewforeman_status` and answer pending questions with `crewforeman_resume`.

## Run any number of agents

With manual sizing, `subagents` may be any positive integer N (50, 200, ...).
Agents run in waves of `ceil(N / concurrency)` waves; simultaneous
(running-at-once) agents are still capped at host concurrency (CPUs-2 / RAM
bound, lowered by any worker limit), and the extras run in later waves. The
job deadline and cost caps still apply to the whole run.

- Env/config: `CREWFOREMAN_TEAM_SIZING_POLICY=manual` (or
  `team_sizing_policy: manual`). No fixed ceiling or wave-count cap applies;
  `max_waves` (default 4) only derives the automatic total
  (`host_concurrency x max_waves`, 36 on a 9-slot host), and an explicit
  `max_explicit_subagents_ceiling` when set still tightens automatic/explicit
  config caps.
- Call params (any size): `subagents=50`, `crosscheck_crews=5`,
  `crosscheck_crew_size=10`.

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
