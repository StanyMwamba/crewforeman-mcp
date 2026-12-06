# CrewForeman MCP architecture

CrewForeman is a local MCP server that coordinates coding crews, supervises their execution, and checks their results. The MCP process handles client requests and starts detached jobs. Those jobs plan repository work, run external coding tools, record evidence, and route eligible results to an independent reviewer.

This reference was validated against the source at `b386427`. Availability of a worker or reviewer depends on the local configuration, installed tools, authentication, and available capacity.

## 1. System overview

![User and MCP client, local server, detached job, worker runtimes, verification, and result](docs/architecture/01-general.svg)

The client submits a brief and workspace. The server returns a run handle or an optional MCP task handle. A detached job runs the workflow, and the client can check its status, answer a question, or read the saved result. Direct text calls use a separate HTTP API path.

Source — [server dispatch](crewforeman_mcp/server.py#L2229), [job startup](crewforeman_mcp/jobs.py#L1995), [direct API tools](crewforeman_mcp/api.py).

## 2. Technical architecture

![Python entry points, MCP dispatch, detached jobs, harness, and supporting modules](docs/architecture/02-technical.svg)

The root launcher and package entry point call the server. The job layer owns admission and process lifecycle. `run_harness()` and `resume_harness()` coordinate planning, execution, gates, and review. Supporting modules handle file authority, runtime adapters, scheduling, and persistence. The server package uses the Python standard library. Coding runtimes are installed separately.

Source — [launcher](crewforeman_mcp.py), [package entry point](crewforeman_mcp/__main__.py), [server](crewforeman_mcp/server.py#L2468), [harness](crewforeman_mcp/harness.py#L11613), [resume](crewforeman_mcp/harness.py#L18189).

## 3. Crews, delegation, and waves

### Method

CrewForeman schedules independent assignments in parallel when capacity allows. In [crosscheck mode](#5-crosscheck), peer crews check the assignments before final review.

![The lead builder delegates disjoint assignments, collects results, and verifies integration](docs/architecture/03-crews.svg)

The lead builder can delegate through its runtime’s native capabilities. A mixed job specifies a set of vendor workers, with an agent count per vendor. CrewForeman partitions the writable work, starts each vendor worker in its own thread, then joins the threads. MiMo, Muse, dsh, and Codex can participate in one mixed job when all four are eligible and each has a valid disjoint assignment. Agent counts, crosscheck crew count, and scheduler job slots govern different levels of concurrency. Additional waves depend on progress and available capacity.

Source — [worker contract](crewforeman_mcp/plan_contract.py#L1143), [mixed dispatch](crewforeman_mcp/harness.py#L10321), [parallel start](crewforeman_mcp/harness.py#L11391), [slice planning](crewforeman_mcp/slices.py).

## 4. Providers and reviewer routing

![CrewForeman connects to MiMo, Muse, dsh, and Codex, followed by validation and a separate reviewer route](docs/architecture/04-providers.svg)

The client speaks MCP over stdio. Repository jobs use configured coding runtimes. dsh supports headless CLI execution and an SDK transport. MiMo defaults to its CLI, with a configurable serve mode. Muse and Codex expose structured CLI output. API routes obtain scoped credentials through the configured lookup. CLI routes use the corresponding runtime’s authentication. The repository implements specific transports and adapters. Generic ACP routing is unimplemented.

The reviewer router evaluates configured candidates, builder-vendor overlap, and readiness. It can pause for a decision when a candidate requires an operator choice. A four-vendor build can require an eligible reviewer outside the set of contributing vendors, depending on policy.

Source — [transport](crewforeman_mcp/transport.py), [MiMo](crewforeman_mcp/mimo_worker.py), [Muse](crewforeman_mcp/muse_worker.py), [Codex](crewforeman_mcp/codex_worker.py), [model policy](crewforeman_mcp/model_policy.py), [reviewer selection](crewforeman_mcp/reviewer_vendor.py#L864), [credentials](crewforeman_mcp/credentials.py).

## 5. Crosscheck

![Peer crews check other crews’ work, then defects go through correction and recheck](docs/architecture/05-crosscheck.svg)

Crosscheck mode adds peer verification between crews. The diagram illustrates three crews. Configuration defaults to two. The evaluator gives credit against requirements, tests, findings, and confirmation evidence. Corrections and rescues can trigger rechecks within the configured limits. The gate can stop a run before final review. Peer crosscheck and final independent review serve separate purposes.

Source — [crosscheck evaluation](crewforeman_mcp/crosscheck.py#L1350), [defaults](crewforeman_mcp/config.py#L374), [workflow](crewforeman_mcp/harness.py).

## 6. Quality control

### Outcomes

![Project checks precede independent review, scoring, and bounded revision](docs/architecture/06-quality.svg)

The deterministic gate applies the checks it can resolve for the workspace, including secret scanning and applicable lint and test commands. The review phase evaluates scoped changes and evidence in a separate session. Acceptance requires the configured score threshold, which defaults to 8.5/10, and zero blocking defects. When revisions are allowed, the builder can correct the result and repeat checks. Read `review_passed` alongside the run status to distinguish accepted work from a run with an incomplete or unsuccessful review. If the run reports `needs_input`, answer the pending question and resume. [Status reference](docs/STATUS.md)

Source — [deterministic gate](crewforeman_mcp/gate.py#L1316), [quality policy](crewforeman_mcp/quality.py), [review scope](crewforeman_mcp/review_scope.py), [final scoring](crewforeman_mcp/score_report.py).

## 7. Supervision and capacity

![Two illustrative running job slots, a queued job, and supervision controls](docs/architecture/07-supervision.svg)

The diagram uses a two-slot example. The shipped maximum setting is four jobs. Admission also evaluates detected capacity, vendor limits, budget, workspace conflicts, and eligibility for extra pipeline work. The supervisor tracks progress and can back off, quarantine, or replan. When the selected path supports rescue, the supervisor can attempt it if a stalled builder leaves usable work. These are bounded policies whose actions depend on configuration and evidence.

Source — [job limit](crewforeman_mcp/config.py#L155), [admission](crewforeman_mcp/admission.py#L90), [vendor capacity](crewforeman_mcp/admission.py#L343), [pipeline](crewforeman_mcp/pipeline.py), [loop guard](crewforeman_mcp/loop_guard.py#L177), [budgets](crewforeman_mcp/budget.py), [health](crewforeman_mcp/health.py).

## 8. State and recovery

![Local work journals, queue state, checkpoints, run history, and native sessions](docs/architecture/08-data.svg)

Job specs, queue leases, events, attempts, checkpoints, and run outcomes are file-backed. Run and work IDs link client requests to successive attempts. Checkpoints retain phase and session references so eligible work can resume. Native CLI sessions have their own lifecycle and recovery rules. Status and result tools read saved evidence. Retention and optional exports are controlled locally.

Source — [work journal](crewforeman_mcp/work.py), [jobs](crewforeman_mcp/jobs.py), [checkpoints](crewforeman_mcp/checkpoints.py#L105), [events](crewforeman_mcp/events.py), [MCP tasks](crewforeman_mcp/tasks.py), [retention](crewforeman_mcp/retention.py).

## 9. Security and trust boundaries

![Local authority, credentials, worker isolation, and the external provider boundary](docs/architecture/09-security.svg)

CrewForeman resolves the requested workspace and checks write authority. It scopes worker environments and selects isolation based on the runtime, platform, and policy. Worker sandboxing and the execution of repository test commands have distinct trust boundaries. A worker may send selected code and context to its external provider. The operator is responsible for workspace trust, provider authorization, permitted data handling, and applicable account terms and limits. Availability or compliance cannot be inferred from successful authentication.

Source — [workspace authority](crewforeman_mcp/authority.py#L335), [sandbox policy](crewforeman_mcp/safety.py), [worker environment](crewforeman_mcp/worker_env.py), [credentials](crewforeman_mcp/credentials.py), [test gate](crewforeman_mcp/gate.py#L1316).

## 10. Request lifecycle

![A request is admitted or queued, executed, verified, recorded, and read by the client](docs/architecture/10-sequence.svg)

The server validates the request and starts or queues a job. Once admitted, the job plans, delegates, runs checks, and routes eligible output for review. The client can poll while the job runs and can respond to prompts, request cancellation, or resume where the current state permits it. The terminal record includes the status and available artifacts.

Source — [MCP dispatch](crewforeman_mcp/server.py#L2229), [start job](crewforeman_mcp/jobs.py#L1995), [run job](crewforeman_mcp/jobs.py#L1261), [orchestration](crewforeman_mcp/harness.py#L11613), [status](crewforeman_mcp/status.py).

## Architectural assessment

Local stdio keeps deployment simple. Detached execution and checkpoints improve recovery from client disconnects. Deterministic checks, peer crosscheck, and independent review supply different kinds of evidence. Vendor adapters make the system extensible, and disjoint work makes parallel execution useful when the project can be partitioned. Wall-clock time and spend still depend on provider limits, test cost, retries, and how much work can proceed concurrently. The size of the harness module and differences between the native runtimes make changes to orchestration and cancellation harder to verify.

| Priority | Proposed improvement | Impact | Effort |
| --- | --- | --- | --- |
| High | Establish a documented containment policy for repository checks and test it across supported platforms. | Clearer execution boundary for untrusted workspaces. | Medium–high |
| High | Add a credential-free four-vendor concurrency fixture and crash/recovery tests around checkpoint writes and leases. | Stronger evidence for mixed execution, cancellation, and recovery. | Medium |
| Medium | Move orchestration phase transitions behind explicit interfaces inside the harness. | Lower coupling and easier adapter and recovery tests. | High |
| Medium | Expose admission reasons and phase-level wait time, runtime, and spend together. | Easier diagnosis of queue delays, rate limits, and budget pressure. | Medium |

The source audit establishes the four-vendor dispatch path. Existing local fixtures exercise MiMo and dsh overlap. A live run with all four providers was outside the audit.
