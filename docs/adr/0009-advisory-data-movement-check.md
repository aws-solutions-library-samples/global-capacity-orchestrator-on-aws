# 0009. An advisory check of where input data may move

- **Status:** Proposed
- **Date:** 2026-12-28
- **Deciders:** pending review
- **Supersedes:** none
- **Superseded by:** none

## Context

GCO ranks the deployed Regions on capacity and can weigh what moving a job's input data would cost.
Some data may not move to some Regions, and the rank said nothing about it.
The rule that keeps data in place is enforced by the operator's AWS controls (SCPs, RCPs, bucket and key policies), which GCO does not own and whose combined effect is not practical to evaluate from a CLI.
A user still wants to know, before moving data to where there is capacity, which Regions are worth considering.

Tenet 2 asks for a precise unknown over a confident fiction: a tag that cannot be read says nothing about where the data may go.

## Decision

We will add an opt-in, CLI-side check to the capacity ranking and to `stay-or-move`, configured by the cdk.json block `data_movement_check`. The operator names one S3 bucket tag key and, for each value, the Regions data with that value may move to. For each Region and input the check answers `viable`, `may not move` or `unknown`, and only `may not move` removes a Region from a recommendation.

The check advises. It is not server-side admission, an IAM control or a data residency guarantee, and we do not add one here. GCO reads no SCP, RCP or bucket policy to derive the answer, and no deployed role gains permissions for it.

The list of Regions is written by the operator, opt-in and empty by default. This keeps the North Star's rule that GCO avoids arbitrary Region allowlists: GCO ships none.

## Consequences

### Positive

- A Region the data may not move to is no longer recommended, and the reason is shown.
- Where GCO cannot tell, it says so instead of guessing either way.

### Negative

- The block can drift from the controls that enforce movement; the operator keeps them in step.
- Anyone who can edit cdk.json or a bucket's tags (`s3:PutBucketTagging`, or `s3:TagResource` with ABAC) can change the answer. A caller can ignore it with `--region`.
- A CLI run without the project's cdk.json sees no check.
- A cdk.json that cannot be parsed, or a malformed block even with `enabled: false`, fails the commands that read the policy; output is unchanged only when the file parses and the block is absent or well-formed and disabled.
- A block under a name close to `data_movement_check` is refused; an unrelated name cannot be recognised and reads as no block.

### Neutral

- Under the MCP server role the tags are unreadable, so the answer is `unknown`.

## Alternatives considered

### Treat unknown as "may not move"

- **Summary:** leave out every Region whose answer cannot be told.
- **Why not:** it turns a missing permission or tag into a claim about the data, and a checker that enforces nothing gains no safety from it.

### Server-side admission in the manifest processor

- **Summary:** reject jobs whose inputs may not be in the Region.
- **Why not:** a job names its data in arbitrary code and environment, so the API cannot tell what it reads, and it would duplicate AWS controls that already see every request.

### Derive the answer from SCPs, RCPs and bucket policies

- **Summary:** read the enforcing policies instead of a second list.
- **Why not:** it needs organization-level read access and an evaluation of IAM policy semantics that GCO would have to keep correct.

## References

- [Data Movement Check](../CUSTOMIZATION.md#data-movement-check)
- [ADR-0006](0006-runai-read-only-capacity-source.md), a read-only source of capacity facts
