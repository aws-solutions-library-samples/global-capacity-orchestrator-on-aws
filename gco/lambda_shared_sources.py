"""Dependency-light inventory of canonical Lambda sources and checked-in copies.

This module deliberately imports only the standard library. Deploy packaging,
diagram marker synchronization, and commit-time guards all consume this one map
without forcing code-only tooling to import the AWS CDK stack manager.

Each Lambda is packaged from its own directory, so a module that several of them
import has a checked-in copy in each one, byte-identical to its canonical file.
Edit the canonical file, then refresh the copies from a checkout::

    python -m gco.lambda_shared_sources --check   # list copies out of step; exit 1 if any
    python -m gco.lambda_shared_sources --write   # copy each canonical file over its copies

``gco stacks deploy`` also refreshes them (``StackManager._sync_lambda_sources``),
but a commit must already carry them in step: ``tests/test_lambda_shared_sources.py``
fails otherwise.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

#: The root of the checkout this module belongs to.
REPO_ROOT = Path(__file__).resolve().parents[1]

LAMBDA_SHARED_SOURCE_TARGETS: dict[str, tuple[str, ...]] = {
    # The CLI imports this one from the gco package (cli/nodepools.py).
    "gco/eks_bearer_token.py": (
        "lambda/ga-registration/eks_bearer_token.py",
        "lambda/helm-installer/eks_bearer_token.py",
        "lambda/kubectl-applier-simple/eks_bearer_token.py",
    ),
    "lambda/proxy-shared/proxy_utils.py": (
        "lambda/api-gateway-proxy/proxy_utils.py",
        "lambda/regional-api-proxy/proxy_utils.py",
    ),
    "lambda/tls-shared/backend_tls.py": (
        "lambda/proxy-shared/backend_tls.py",
        "lambda/api-gateway-proxy/backend_tls.py",
        "lambda/regional-api-proxy/backend_tls.py",
    ),
    # Not a module: the OpenSSL settings the Python Lambdas on the request
    # path start with (OPENSSL_CONF=/var/task/openssl.cnf), which put a
    # post-quantum key exchange group first. It ships beside each handler
    # like the modules do.
    "lambda/tls-shared/openssl.cnf": (
        "lambda/api-gateway-proxy/openssl.cnf",
        "lambda/cross-region-aggregator/openssl.cnf",
        "lambda/regional-api-proxy/openssl.cnf",
    ),
}


def copies_out_of_step(project_root: Path) -> list[tuple[str, str]]:
    """Return ``(canonical, copy)`` for every copy that is missing or differs.

    Raises ``OSError`` when a canonical file cannot be read.
    """
    stale: list[tuple[str, str]] = []
    for source_rel, target_rels in LAMBDA_SHARED_SOURCE_TARGETS.items():
        source_bytes = (project_root / source_rel).read_bytes()
        for target_rel in target_rels:
            target = project_root / target_rel
            if not target.is_file() or target.read_bytes() != source_bytes:
                stale.append((source_rel, target_rel))
    return stale


def write_copies(project_root: Path) -> list[tuple[str, str]]:
    """Copy each canonical file over its copies that are out of step; return those.

    Each copy is replaced through a temporary file in its directory, as the
    deploy path replaces it, so a reader never sees a partial file. Raises
    ``OSError`` when a file cannot be read or written, for example when a
    copy's Lambda directory does not exist.
    """
    stale = copies_out_of_step(project_root)
    for source_rel, target_rel in stale:
        target = project_root / target_rel
        temporary = target.with_name(f".{target.name}.tmp-{uuid.uuid4().hex}")
        try:
            shutil.copy2(project_root / source_rel, temporary)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    return stale


def main(argv: Sequence[str] | None = None) -> int:
    """Check or refresh the copies. Exit 0 in step, 1 out of step (``--check``), 2 on error."""
    parser = argparse.ArgumentParser(
        prog="python -m gco.lambda_shared_sources",
        description="Check or refresh the checked-in copies of shared Lambda sources.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check", action="store_true", help="list copies out of step and exit 1 if any"
    )
    mode.add_argument(
        "--write", action="store_true", help="copy each canonical file over its copies"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="repository root (default: the checkout this module belongs to)",
    )
    args = parser.parse_args(argv)
    try:
        stale = write_copies(args.root) if args.write else copies_out_of_step(args.root)
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for source_rel, target_rel in stale:
        if args.write:
            print(f"updated {target_rel} from {source_rel}")
        elif (args.root / target_rel).is_file():
            print(f"{target_rel} differs from {source_rel}")
        else:
            print(f"{target_rel} is missing (a copy of {source_rel})")
    if stale and not args.write:
        print(
            f"Out of step: {len(stale)}. Run python -m gco.lambda_shared_sources --write "
            "and commit the result.",
            file=sys.stderr,
        )
        return 1
    if not stale:
        print("Every shared Lambda source copy matches its canonical file.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
