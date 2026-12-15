# Test Fixtures

This directory contains deterministic input and response data used by automated
validation without contacting live services.

## Table of Contents

- [Fixture Sets](#fixture-sets)
- [Maintenance Rules](#maintenance-rules)

## Fixture Sets

- [`cdk_json/`](cdk_json/README.md) contains the `cdk.json` files earlier
  releases shipped, which the current configuration validation must still
  accept.
- [`scaffold_responses/`](scaffold_responses/README.md) contains captured model
  responses replayed through the Mission scaffolder pipeline.
- `demo_cast_passes.json` pins what the demo recorders' cast passes
  (`sanitize_cast`, `verify_cast_sanitized`, `strip_emoji_from_cast` in
  `demo/lib_demo.py`, and the autopilot recorder's TUI-artifact pass and
  live-recording contract in `demo/record_autopilot.py`) must output for
  crafted adversarial casts. The expected outputs were generated from the
  earlier Bash implementation, so `tests/test_demo_cast_passes.py` holds the
  Python passes to byte-identical results. Every value in it is a placeholder:
  example account IDs, access-key IDs built from AWS's documented example key
  or marked `FAKE`, and a `/home/recording-user` home directory.

## Maintenance Rules

Fixtures must be stable, reviewable, free of credentials and personal data, and
paired with documentation in their nearest directory. Record provenance and
refresh procedures beside captures whose upstream format can evolve.
