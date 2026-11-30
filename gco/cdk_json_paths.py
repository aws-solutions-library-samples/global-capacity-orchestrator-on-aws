"""Where the gco CLI and the MCP server look for the deployment's ``cdk.json``.

Two lookups are shared here, and each caller says which one it uses:

- :func:`working_directory_cdk_json`: an explicit path, else ``cdk.json`` in
  the working directory. The status commands, the preflights and the offline
  job policy check read cdk.json this way.
- :func:`nearest_cdk_json`: the first ``cdk.json`` in a directory (the working
  directory by default) or one of its parents. The commands that edit
  cdk.json, the stack manager that runs the CDK, and the MCP server's project
  root find it this way.

Other lookups differ on purpose and stay with their callers:
``cli/config.py`` reads the directory the MCP server names (else the working
directory), ``cli/upgrade.py`` wants the git checkout (``cdk.json`` next to
``.git``), ``gco/bedrock.py`` reads the canonical file of the checkout or the
installed package, and ``cli/_image_mirror.py`` reads ``cli/config.py``'s file,
falling back to the one next to its own code. This module imports only the
standard library.
"""

from __future__ import annotations

from pathlib import Path

#: The file name the CDK CLI reads its app and context from.
CDK_JSON = "cdk.json"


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
