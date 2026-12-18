# 0008. A provider interface for read-only capacity sources

- **Status:** Accepted
- **Date:** 2026-12-17
- **Deciders:** GCO maintainers
- **Supersedes:** none
- **Superseded by:** none

## Context

[ADR 0006](0006-runai-read-only-capacity-source.md) added NVIDIA Run:ai as GCO's first capacity source outside AWS: `gco capacity runai` reads a Run:ai control plane and shows its GPUs next to GCO's own AWS capacity views, read-only and outside the Region ranking.
That source is wired into GCO: one module, one command, one MCP tool.
Teams that run GPU work on AWS also run other schedulers, on-premises clusters and other clouds, and each of those sources would need a change to GCO, or a fork, to be seen the same way.

The forces:

- **Truth** ([tenet 2](../../TENETS.md#2-tell-the-truth-about-state-and-capacity)): capacity from another system arrives with that system's meaning (telemetry snapshots, quotas, its own units) and with no AWS Region, price or reservation.
  Whatever the interface, a source's rows must stay observations that are never scored against AWS Regions, and an unreported value must stay unknown rather than 0.
- **One scheduler per GPU**: ADR 0006's reason for not submitting work to Run:ai applies to every source that has its own scheduler.
- **Security** ([tenet 3](../../TENETS.md#3-secure-every-boundary-by-default)): code that reads another system runs where `gco` runs, with the operator's AWS credentials and everything else in that environment.
  GCO cannot review code it does not ship.
- **Maintenance** ([tenet 10](../../TENETS.md#10-leave-the-project-easier-to-understand-and-maintain)): GCO cannot test against, or follow the API versions of, every partner's system.
  The people who run a source are the ones who can keep its reader working.

## Decision

We will define a provider interface for read-only capacity sources, load providers from installed Python packages through the `gco.capacity_providers` entry-point group, and make Run:ai the first, built-in provider.

- **The contract** (`cli/capacity/providers/base.py`): a provider has a `name`, a `description` and `read(options)`, which returns a `ProviderReport` of flat rows (strings, numbers, booleans and `None`), the columns the table shows, warnings and a timezone-aware `generated_at`.
  A failure the user can act on is a `ProviderError`, shown as a clean CLI error.
  GCO checks every report before it shows one.
- **Observation only.** `gco capacity providers` lists the providers and `gco capacity provider NAME` runs one; those two commands are the only code that imports the package, and a test enforces it.
  The contract has no way to submit work or to feed a placement signal, and no row reaches `recommend-region`, the capacity scoring or a job path.
- **Discovery imports nothing; loading imports one.** Listing reads entry-point and package metadata only, so a package's provider is described by its package summary.
  Running a provider imports only that provider.
  An import error, a missing attribute, a target that is not a class or factory, a factory that raises and an object that is not a provider are errors that name the package and the entry point, never a traceback.
- **Names.** A name is lowercase letters and digits with single hyphens between them.
  A package cannot take a built-in name: its provider is shadowed and ignored.
  A name that more than one package registers runs for none of them until all but one are uninstalled, so which code runs never depends on installation order.
- **Run:ai is built in.** The `runai` provider is a thin adapter over the ADR 0006 reader, registered in code rather than through GCO's own packaging metadata.
  `gco capacity runai` and its MCP tool do not change.

Out of scope: placement signals from providers (a provider cannot change the Region ranking), submitting work through a provider, an MCP tool that runs providers, providers polled by the deployed control plane, a declared schema for provider options, and running providers outside the `gco` process.

## Consequences

### Positive

- A new capacity source needs a Python package, not a change to GCO, and its maintainers own its release cycle.
- Every source shares one listing, one table and one JSON shape, with its provenance (`source`, `generated_at`) on every report.
- A broken or misconfigured package fails with an error that names it, and cannot hide the built-in providers.

### Negative

- Third-party code runs in the `gco` process with the operator's AWS credentials, the Run:ai secret and everything else in that environment.
  Only install providers you trust; GCO checks the shape of their reports, not their numbers.
- The contract (`cli.capacity.providers`) is a Python API that providers depend on, so changing it now breaks code outside this repository.
- Flat rows cannot carry nested detail: the Run:ai provider leaves out the per-project quota list, which `gco capacity runai` keeps.

### Neutral

- A provider is found in the Python environment `gco` runs in; one installed on the host is not visible to the CLI container.
- The MCP server gives agents no way to run a provider, because no MCP tool runs one; the `runai_capacity` tool still reads Run:ai.

## Alternatives considered

### Option B — one built-in command per source

- **Summary:** keep the ADR 0006 pattern and add a module and a command to GCO for each new source.
- **Why not:** every source becomes GCO's to review, test and keep current against an API GCO cannot run, and a team with a private scheduler has to fork.

### Option C — providers as separate executables

- **Summary:** run a provider as a program on `PATH` (`gco-capacity-<name>`) that prints JSON, the way `git` and `kubectl` find plugins.
- **Why not:** it adds a wire format and process handling for no isolation gain, because the child inherits the same environment and credentials.
  A Python entry point gives a typed contract, errors that name the package, and a listing that runs nothing.
  A provider can still run a program inside `read()`.

### Option D — providers that feed `recommend-region`

- **Summary:** let a provider's rows score alongside AWS Regions.
- **Why not:** the reasons of ADR 0006 Option B apply to every source: the rows have no Region, price or reservation to score, and recommending capacity GCO cannot place work on would make GCO a second scheduler.

## References

- [cli/capacity/providers/README.md](../../cli/capacity/providers/README.md): the contract, an example provider, installing one, how errors surface
- [ADR 0006](0006-runai-read-only-capacity-source.md) and [docs/RUNAI.md](../RUNAI.md)
- [Entry points specification](https://packaging.python.org/en/latest/specifications/entry-points/) and [`importlib.metadata` entry points](https://docs.python.org/3/library/importlib.metadata.html#entry-points)
