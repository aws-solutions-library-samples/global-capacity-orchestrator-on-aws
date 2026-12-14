# Classify Changes Action

This composite action is the step behind every gated workflow's `changes` job: it runs [`classify_changes.py`](../../scripts/classify_changes.py) for the current event and exposes what the change touches as three outputs, which the workflow's other jobs read to decide whether to run.

## Table of Contents

- [Behavior](#behavior)
- [Outputs](#outputs)
- [Usage](#usage)

## Behavior

On a pull request the action fetches the base commit, at depth 1, and diffs it against the head commit; a rename counts as a deletion and an addition.
The job must therefore have checked out the pull request's head commit first, and a depth-1 checkout of `github.event.pull_request.head.sha` is enough, because both sides are single commits.

Any other event gets every output `"true"` without a diff, so pushes and dispatched runs run every filtered job.

The script also writes the verdicts, and the paths behind them, to the step summary.
The action takes no inputs.

## Outputs

Each output is the string `"true"` or `"false"`.

| Output | Meaning |
|---|---|
| `code` | `"false"` only when every changed path is documentation: Markdown outside `lambda/`, or a picture under `images/` |
| `deps` | `"true"` when `pyproject.toml`, `requirements-lock.txt` or `.github/workflows/unit-tests.yml` changed |
| `images` | `"true"` when an image input or the image scans' configuration changed |

The docstring of `classify_changes.py` defines each category path by path.

## Usage

After the checkout of the head commit, the `changes` job runs the action and republishes its outputs as job outputs:

```yaml
- id: classify
  uses: ./.github/actions/classify-changes
```

See [`action.yml`](action.yml) for the two steps, [`../README.md`](../README.md#classify-changes) for a whole `changes` job, and [Path filters](../../CI.md#path-filters) for which jobs read which output.
