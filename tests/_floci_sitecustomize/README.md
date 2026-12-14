# Floci Shims for Harness Subprocesses

A `sitecustomize` module that gives the live validation harness, when it runs as a subprocess of the Floci end-to-end test, the same emulator-gap shims the in-process tests get.

## Table of Contents

- [Files](#files)
- [How It Is Loaded](#how-it-is-loaded)
- [Why It Cannot Leak](#why-it-cannot-leak)
- [When to Delete It](#when-to-delete-it)

## Files

| File | Description |
|------|-------------|
| `sitecustomize.py` | Registers the Floci gap shims of [`tests/_floci_gap_shims.py`](../_floci_gap_shims.py) on every botocore session the child interpreter creates. |

## How It Is Loaded

[`tests/test_floci_live_validation_e2e.py`](../test_floci_live_validation_e2e.py) runs the real harness through `gco release validate`.
That child interpreter builds its own boto3 sessions, out of reach of the test's fixtures, so the test prepends this directory to the child's `PYTHONPATH`.
Python imports a module named `sitecustomize` at startup, which is why the file has to be alone in a directory of its own and keep that name.

## Why It Cannot Leak

- The directory only enters `PYTHONPATH` when the end-to-end test builds the subprocess environment.
- The module does nothing unless `GCO_LIVE_VALIDATION_EMULATOR` is set.
- The shims answer read-only operations with fixed local responses and change nothing.

## When to Delete It

Remove this directory, and the shims in `tests/_floci_gap_shims.py`, once Floci closes every gap that module's docstring lists.
[`docs/FLOCI_TESTING.md`](../../docs/FLOCI_TESTING.md) describes the emulator tests and how to re-probe the gaps after a Floci upgrade.
