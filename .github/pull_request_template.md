<!--
Thanks for contributing to Global Capacity Orchestrator (GCO)! Please fill out the sections below.
Delete any sections that don't apply.
-->

## Summary

<!-- Brief description of what this PR does and why -->

## Type of change

<!-- Tick the one box that fits (more than one is allowed for a mixed PR).
The PR Type Label workflow syncs a label of the same name to whatever is
ticked, and generated release notes are grouped by those labels — so this is
the changelog entry, not just a note to reviewers. Edit the checkbox to change
the label; no label needs applying by hand. -->

- [ ] `feat:` New feature (non-breaking)
- [ ] `fix:` Bug fix (non-breaking)
- [ ] `docs:` Documentation only
- [ ] `refactor:` Code refactor (no behavior change)
- [ ] `perf:` Performance improvement
- [ ] `test:` Test-only change
- [ ] `ci:` CI / tooling change
- [ ] `chore:` Maintenance (dep bumps, etc.)
- [ ] `breaking:` Breaking change (major version bump)

## Testing

<!-- How was this change verified? -->

- [ ] `pytest tests/` passes locally
- [ ] `cdk synth` succeeds (if CDK code changed)
- [ ] New tests added for new behavior
- [ ] If a charted function changed (see `diagrams/code_diagrams/_targets.py`): its charts were regenerated in this PR with `python diagrams/generate.py --code-only`
- [ ] Ran the change against a real AWS account (describe below)
- [ ] If `examples/` changed: `gco examples validate --static-only` passes, and a live `gco examples validate --examples <changed>` run backs any behavior change (sanitized summary below; see docs/EXAMPLE_VALIDATION.md)
- [ ] If the change can affect upgrading from the previous release: a `gco release validate-upgrade` run for this SHA backs it (sanitized summary below; see docs/UPGRADE_VALIDATION.md)

<!-- If deployed to a real account, note what was verified. -->

## Live release validation

<!--
Select one decision and explain it. Live validation is normally required for
changes to deployed infrastructure/lifecycle or real AWS runtime integration.
It is usually not required for isolated, quickly validated CLI behavior;
CI/test-tooling-only changes; routine dependency bumps with no deployed effect;
docs/test-only changes; and behavior-preserving refactors. These are risk-based
categories: live-resource CLI changes and runtime-affecting dependency bumps can
still require validation. See ../docs/LIVE_RELEASE_VALIDATION.md.
-->

- [ ] Not required (explain the applicability decision below)
- [ ] Required and completed locally with `--actions all` for this exact SHA; a sanitized `PASSED` summary comment (run ID, SHA, per-action statuses) was posted on the pull request
- [ ] Required but pending explicit validation-account and KMS-deletion authorization

**Applicability rationale:**

**Sanitized validation summary or comment link (never post the full reports or `checkpoint.json`; they carry account IDs, ARNs, and endpoint URLs):**

## Checklist

- [ ] Documentation updated (README, `docs/`, inline docstrings) as needed
- [ ] No secrets, credentials, or customer data committed
- [ ] `requirements-lock.txt` regenerated if `pyproject.toml` changed
- [ ] Changes align with the architecture described in `docs/ARCHITECTURE.md`

## Related issues

<!-- Link any related issues: "Fixes #123" or "Related to #456" -->
