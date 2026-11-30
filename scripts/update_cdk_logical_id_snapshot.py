#!/usr/bin/env python3
"""Regenerate the CDK logical-ID snapshot, tests/snapshots/cdk_logical_ids.json.

The snapshot records every stack's logical IDs and resource types for each
configuration ``tests/_cdk_logical_ids.SNAPSHOT_CONFIGS`` names, and the tests
compare a fresh synthesis with it: CloudFormation deletes the resource of a
logical ID that disappears (see "CDK Logical IDs" in CONTRIBUTING.md).

Run it after a change that adds, removes, renames or moves a resource on
purpose, and commit the result with the change::

    python scripts/update_cdk_logical_id_snapshot.py                # every configuration
    python scripts/update_cdk_logical_id_snapshot.py --config NAME  # one; repeatable
    python scripts/update_cdk_logical_id_snapshot.py --check        # compare, write nothing

Each configuration is one in-process synthesis of the whole app, offline and
without Docker, the same one the tests run. Every difference from the recorded
snapshot is printed, stateful resources first.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Put the repository root on sys.path so the test helpers import when this runs
# as ``python scripts/update_cdk_logical_id_snapshot.py`` from any directory.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._cdk_config_matrix import CONFIGS  # noqa: E402
from tests._cdk_logical_ids import (  # noqa: E402
    BASE_CONFIG,
    SNAPSHOT_CONFIGS,
    SNAPSHOT_DISPLAY_PATH,
    SNAPSHOT_PATH,
    UPDATE_SCRIPT,
    diff_report,
    load_snapshot,
    render_snapshot,
    synthesize_logical_ids,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--config",
        action="append",
        choices=SNAPSHOT_CONFIGS,
        metavar="NAME",
        help="Regenerate only this configuration (repeatable). Default: every one.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; exit 1 if the snapshot is not what regeneration would write.",
    )
    args = parser.parse_args(argv)
    recorded = load_snapshot(SNAPSHOT_PATH) if SNAPSHOT_PATH.is_file() else {}
    selected = set(args.config or SNAPSHOT_CONFIGS)
    # Every other configuration is written as its difference from the base.
    if BASE_CONFIG not in recorded:
        selected.add(BASE_CONFIG)

    # The CDK CLI exports CDK_DEFAULT_ACCOUNT for a deploy, and the regional
    # stack then asks EC2 about the Region's Availability Zones. The snapshot
    # is environment-agnostic, so a shell that exports it must not reach AWS.
    os.environ.pop("CDK_DEFAULT_ACCOUNT", None)

    overrides = dict(CONFIGS)
    configurations = {name: recorded[name] for name in SNAPSHOT_CONFIGS if name in recorded}
    for name in SNAPSHOT_CONFIGS:
        if name not in selected:
            continue
        print(f"Synthesizing {name} ...", flush=True)
        actual = synthesize_logical_ids(overrides[name])
        if name not in recorded:
            print(f"{name}: not recorded yet")
        else:
            report = diff_report(name, recorded[name], actual, advice=False)
            if report is not None:
                print(report)
        configurations[name] = actual

    rendered = render_snapshot(configurations, BASE_CONFIG)
    current = SNAPSHOT_PATH.read_text(encoding="utf-8") if SNAPSHOT_PATH.is_file() else None
    if args.check:
        if rendered != current:
            print(
                f"{SNAPSHOT_DISPLAY_PATH} is out of date. If the change is intended, "
                f"regenerate it with: python {UPDATE_SCRIPT}",
                file=sys.stderr,
            )
            return 1
        print(f"{SNAPSHOT_DISPLAY_PATH} is up to date.")
        return 0
    if rendered == current:
        print(f"{SNAPSHOT_DISPLAY_PATH}: unchanged")
    else:
        SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_PATH.write_text(rendered, encoding="utf-8")
        print(f"{SNAPSHOT_DISPLAY_PATH}: written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
