"""Where the gco CLI and the MCP server look for the deployment's ``cdk.json``.

``gco`` reads the ``cdk.json`` in its working directory. Run from a GCO
checkout's root, that is the checkout's; run outside any checkout (an
installed CLI in a home directory), there is none and the defaults apply. A
directory below a checkout's root that holds no ``cdk.json`` of its own is
neither, so there every command refuses before doing any work and names the
root to run from; a help page, which reads no configuration, still answers
(``gco --help``, ``gco --version``, ``gco <command> --help``). The rule is
here:

- :func:`is_checkout_root`: what marks a GCO checkout's root, ``cdk.json``
  beside ``app.py`` and the ``gco`` package (:data:`CHECKOUT_ROOT_FILES`),
  so an unrelated project's ``cdk.json`` higher up does not count.
- :func:`enclosing_checkout_root`: the checkout a directory without a
  ``cdk.json`` is below, and :func:`run_from_checkout_root`, the one-line
  refusal. ``gco``'s group callback (``cli.config.refuse_below_checkout_root``),
  ``gco upgrade`` (``cli.upgrade.find_checkout_root``) and the release
  harnesses (``scripts/live_release_validation/cli_args.py``) apply it;
  ``gco release`` and ``gco examples`` (``cli/commands/release_cmd.py``)
  validate the working directory's checkout. The ``gco`` function
  ``scripts/install-cli-container.sh`` writes checks the same files in shell
  before it starts the CLI container, which runs the CLI from the directory
  it mounts: it refuses anywhere but a checkout's root, naming the root
  below one. The MCP server (``gco_mcp/cli_runner.py``) takes a
  ``GCO_PROJECT_ROOT`` below a checkout's root to mean that root, so its
  ``gco`` children run there.

Two lookups are shared here:

- :func:`working_directory_cdk_json`: an explicit path, else ``cdk.json`` in
  the working directory. The status commands, the preflights, the offline
  job policy check, the stack manager and the commands that edit cdk.json
  read it this way.
- :func:`nearest_cdk_json`: the first ``cdk.json`` in a directory or one of
  its parents. Only the MCP server's project root (``gco_mcp/cli_runner.py``)
  is found this way; its ``gco`` children run from that directory.

Other lookups differ on purpose and stay with their callers:
``cli/config.py`` reads the directory the MCP server names, else the working
directory; ``gco/bedrock.py`` reads the canonical file of the checkout or the
installed package; ``cli/_image_mirror.py`` reads ``cli/config.py``'s file,
falling back to the one next to its own code; and ``gco vector ingest --demo``
(``cli/vector_store.py``) also checks the git top level and
``pyproject.toml`` of the working directory. This module imports only the
standard library.
"""

from __future__ import annotations

from pathlib import Path

#: The file name the CDK CLI reads its app and context from.
CDK_JSON = "cdk.json"

#: The files a GCO checkout's root holds: its ``cdk.json``, the CDK app's entry
#: point beside it, and the ``gco`` package that app imports.
CHECKOUT_ROOT_FILES = (CDK_JSON, "app.py", "gco/__init__.py")


def working_directory_cdk_json(explicit: Path | None = None) -> Path:
    """``explicit``, else ``cdk.json`` in the working directory; the file need not exist."""
    return explicit or Path.cwd() / CDK_JSON


def nearest_cdk_json(start: Path | None = None) -> Path | None:
    """The first ``cdk.json`` in ``start`` (default: the working directory) or a parent of it.

    ``None`` when no directory up to the root holds one.
    """
    current = Path.cwd() if start is None else start
    for directory in (current, *current.parents):
        candidate = directory / CDK_JSON
        if candidate.exists():
            return candidate
    return None


def is_checkout_root(directory: Path) -> bool:
    """Whether ``directory`` is a GCO checkout's root: it holds every :data:`CHECKOUT_ROOT_FILES`."""
    return all((directory / name).is_file() for name in CHECKOUT_ROOT_FILES)


def enclosing_checkout_root(directory: Path | None = None) -> Path | None:
    """The root of the GCO checkout ``directory`` (default: the working directory) is below.

    ``None`` when ``directory`` holds a ``cdk.json`` of its own (any entry by
    that name, as for the lookups above) or no parent of it is a checkout's
    root (:func:`is_checkout_root`). Of nested checkouts, the nearest counts.
    """
    current = Path.cwd() if directory is None else directory
    if (current / CDK_JSON).exists():
        return None
    return next((parent for parent in current.parents if is_checkout_root(parent)), None)


def run_from_checkout_root(directory: Path, root: Path, program: str = "gco") -> str:
    """The one-line refusal for ``program`` run in ``directory``, below the checkout at ``root``."""
    return (
        f"{directory} is inside the GCO checkout at {root}; "
        f"run {program} from {root}, where its cdk.json is."
    )
