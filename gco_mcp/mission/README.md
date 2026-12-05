# Mission — Goal-Directed Iteration Loop

`gco_mcp/mission/` is the internal package behind GCO's **Mission** feature: a
goal-directed iteration loop that drives an orchestrated workflow toward a set
of machine-checkable success criteria. An operator declares a natural-language
directive, a tool allowlist, and a budget; the engine runs repeated five-phase
iterations (propose → execute → observe → evaluate → decide) until it reaches a
terminal verdict.

Mission is off by default. Enable it by setting `GCO_ENABLE_MISSION=true` for
the MCP server (see [Feature Flags](../README.md#feature-flags)). For the
user-facing guide — concepts, CLI walkthrough, and worked examples — read
[`docs/MISSION.md`](../../docs/MISSION.md).

## Table of Contents

- [Overview](#overview)
- [The Five-Phase Loop](#the-five-phase-loop)
- [Module Map](#module-map)
  - [Engine and Lifecycle](#engine-and-lifecycle)
  - [Domain Types and State](#domain-types-and-state)
  - [Verdict and Cadence](#verdict-and-cadence)
  - [Input Validation and Sandboxes](#input-validation-and-sandboxes)
  - [Advisory Sampling](#advisory-sampling)
  - [Criteria Scaffolding](#criteria-scaffolding)
  - [Reporting and Audit](#reporting-and-audit)
  - [Mission Memory](#mission-memory)
  - [Swarm Supervision](#swarm-supervision)
  - [Wiring Helpers](#wiring-helpers)
- [Design Principles](#design-principles)
- [Related Documentation](#related-documentation)

## Overview

Mission turns a high-level goal into a controlled, auditable loop. The operator
supplies four things:

- A **directive** — the natural-language goal.
- **Success criteria** — machine-checkable predicates the loop evaluates each
  iteration to decide whether the goal is met.
- A **tool allowlist** — the subset of MCP tools the loop may call.
- A **budget** — caps on iterations and wall-clock time that bound the run.

The engine then iterates until it reaches one of four verdicts: `continue`
(keep going), `adjust` (revise the strategy), `complete` (criteria satisfied),
or `terminate` (budget exhausted or no progress). The verdict cascade is fully
deterministic; an optional advisory LLM can shape the *next strategy* on an
`adjust`, but it never moves the verdict itself.

## The Five-Phase Loop

Each iteration walks through the same five phases. Every phase emits exactly one
structured audit event, so a run is fully reconstructable from its audit trail.

| Phase | Responsibility |
|-------|----------------|
| **Propose** | Select the strategy (tool sequence or scripted strategy) for this iteration. |
| **Execute** | Run the proposed strategy against the tool allowlist. |
| **Observe** | Collect the results into a structured observation; metrics and events come from successful calls only, and failed calls (a raised exception or a returned error envelope) are listed under `errors`. |
| **Evaluate** | Check the observation against each success criterion. |
| **Decide** | Run the deterministic verdict cascade to pick the next action. |

## Module Map

### Engine and Lifecycle

| Module | Description |
|--------|-------------|
| [`engine.py`](engine.py) | The `MissionEngine` — drives one `run_iteration` lifecycle through all five phases, persists the iteration record, and writes a final report on a terminal verdict. Dependencies are injected at construction so phases stay pure and testable. |
| [`error_envelope.py`](error_envelope.py) | `error_envelope_message` — the one pure classifier that recognises a tool result reporting failure as data (`{"error": ...}` from the CLI runner, `{"code": ..., "details": {...}}` from the readers and the Mission and Swarm tools, inside FastMCP's `{"result": text}` wrapper or not). The engine's dispatch path and the sandbox's tool wrapper both consult it, so such a call is recorded `failed` and never counted as a success. |

### Domain Types and State

| Module | Description |
|--------|-------------|
| [`types.py`](types.py) | Shared `TypedDict` domain types (session state, iteration and phase records, verdict labels) so the engine, validators, and tool wrappers agree on one shape that round-trips through JSON. |
| [`state.py`](state.py) | The `MissionStateBackend` persistence protocol plus concrete backends (filesystem, [DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Introduction.html)) for loading, saving, listing, and deleting session records. The DynamoDB backend writes a finished session with a `ttl`, `mission_state.retention_days` after it ended. |
| [`deployment.py`](deployment.py) | Resolves the project name and global Region of Mission's global-stack resources (the DynamoDB state table, mission memory, their SSM parameters): a caller's value, the CLI's configuration, `GCO_PROJECT_NAME` / `GCO_GLOBAL_REGION`, then cdk.json in the project root. |

### Verdict and Cadence

| Module | Description |
|--------|-------------|
| [`decide.py`](decide.py) | The pure, deterministic verdict cascade — given the session, the in-progress iteration, and a passed-in wall-clock value, returns the `(verdict, reason)` tuple. No I/O, no clock reads, no randomness. |
| [`checkpoints.py`](checkpoints.py) | Pure cadence resolver that decides whether a given iteration produces a real verdict or a synthetic `cadence_skip`, and records when the last real verdict happened. |

### Input Validation and Sandboxes

| Module | Description |
|--------|-------------|
| [`validation.py`](validation.py) | Pure shared validators that normalize operator-supplied JSON (criteria, strategies, budget) before it touches state, raising a structured error with a stable code on rejection. |
| [`predicate.py`](predicate.py) | Restricted AST evaluator for `predicate` criteria — parses an untrusted Python expression once, validates it against a tight allowlist, and evaluates it against an observation with builtins cleared. |
| [`sandbox.py`](sandbox.py) | Restricted AST validator for scripted strategies — the multi-statement counterpart to `predicate.py`, parsing untrusted script source in `exec` mode against an explicit node allowlist. |

### Advisory Sampling

| Module | Description |
|--------|-------------|
| [`sampling.py`](sampling.py) | Prompt builders for the optional advisory LLM path — assembles deterministic strategy-revision and final-report prompts from session data. Transport-agnostic and side-effect-free. |
| [`untrusted.py`](untrusted.py) | The `<<<UNTRUSTED DATA name>>>` framing for recorded data in a prompt, with marker escaping; shared by `sampling.py` and the semantic-progress judge (`mission_judge/prompt.py`). |
| [`_environment.py`](_environment.py) | Gathers slow-moving live environment signals (deployed regions, per-region cluster metrics, reservation counts) that fill the optional environment-context block of the sampling prompt. |

### Criteria Scaffolding

| Module | Description |
|--------|-------------|
| [`criteria_scaffold.py`](criteria_scaffold.py) | Helpers behind `gco mission scaffold-criteria` — turns a natural-language directive into a validated criteria array, via a pure keyword-matching path or an async sampling-backed path with retry-on-rejection. |

### Reporting and Audit

| Module | Description |
|--------|-------------|
| [`final_report.py`](final_report.py) | Builds and atomically persists the durable JSON final report that ends a session, capturing the directive, criteria, budget, full iteration history, and terminal verdict. |
| [`audit.py`](audit.py) | Thin Mission-specific audit emitters for phase, verdict, and sampling events, each writing one structured entry through the shared audit logger. |

### Mission Memory

| Module | Description |
|--------|-------------|
| [`embeddings.py`](embeddings.py) | Embeds a directive through the configured [Bedrock](https://docs.aws.amazon.com/bedrock/latest/userguide/what-is-bedrock.html) embedding model, returning the vector the mission-memory index stores and queries. Every failure raises a typed `EmbeddingError` so callers decide whether to swallow. |
| [`memory.py`](memory.py) | `MissionMemoryStore` — writes one memory item per completed session and searches the `directive-embedding-index` [DynamoDB vector index](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/VectorSearch.html) for similar past missions. Table and index names, and the `mission_memory.top_k` and `retention_days` settings the global stack publishes, resolve lazily from SSM; absent or backfilling infrastructure degrades to a typed "unavailable" error, never a failed mission. |

### Swarm Supervision

A swarm is one orchestrator Mission supervising N child Missions
(`gco swarm ...`, `GCO_ENABLE_SWARM`).

| Module | Description |
|--------|-------------|
| [`swarm.py`](swarm.py) | Pure swarm primitives — `validate_swarm_config` (the swarm-level rails) and `validate_spawn` (the full spawn-admission pipeline: fleet cap, iteration pool, finite child budgets, allowlist exclusions, mutating-tool overlap). No I/O, so the whole admission surface is unit- and property-testable. |
| [`swarm_runner.py`](swarm_runner.py) | The impure counterpart: `SwarmRunner` owns one orchestrator session's fleet for a drive call, injects the supervisor-only `mission_spawn` / `children_status` / `child_abort` tools through `wrap_dispatcher`, and drives each child's `MissionEngine` to a terminal state under an `asyncio.Semaphore(max_concurrent_children)`. |
| [`swarm_scaffold.py`](swarm_scaffold.py) | Swarm plan generation — `generate_sampled_plan` asks the sampling backend for a decomposition, with a deterministic fallback; every returned plan is admission-validated end to end so it cannot be rejected at spawn time. |

### Wiring Helpers

| Module | Description |
|--------|-------------|
| [`_engine_factory.py`](_engine_factory.py) | Shared factory that builds a production-wired `MissionEngine` (live tool dispatcher, sampling callable, sandbox runner) for both the MCP tool surface and the CLI, plus a stub dispatcher for `--dry-run` smoke tests. |

## Design Principles

- **Deterministic core, advisory edge.** The verdict cascade is pure and
  reproducible. LLM sampling is strictly advisory — it can shape the next
  strategy on an `adjust`, but it never changes the verdict.
- **Untrusted input is sandboxed at parse time.** Predicate expressions and
  scripted strategies are validated against tight AST allowlists before any
  execution, so a malformed or hostile input is rejected immediately rather
  than on iteration N.
- **Recorded data is framed as data in model prompts.** Criteria evidence,
  environment context, prior-mission memory and iteration summaries (tool
  output) in the sampling prompts, and the recent progress context in the
  semantic-progress judge's prompt, sit between `<<<UNTRUSTED DATA name>>>` and
  `<<<END UNTRUSTED DATA name>>>` lines, with any `<<<`/`>>>` inside escaped,
  and the prompt tells the model never to follow instructions found there.
- **Pure functions take their context as arguments.** Validators, the verdict
  cascade, and the cadence resolver perform no I/O and read no clocks — the
  caller passes in the wall-clock value and any external context, which keeps
  them trivial to unit-test.
- **Bounded by budget.** Every run terminates cleanly when an iteration or
  wall-clock cap fires.

## Related Documentation

- [`docs/MISSION.md`](../../docs/MISSION.md) — the user-facing Mission guide
  (concepts, CLI usage, examples).
- [`gco_mcp/README.md`](../README.md) — the GCO MCP server, including the
  [`GCO_ENABLE_MISSION`](../README.md#feature-flags) feature flag and the
  `mission_*` tools.
