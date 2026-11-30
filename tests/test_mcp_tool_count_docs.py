"""The MCP tool counts the docs quote match the registry: the default and
all-flags counts in `README.md`, `QUICKSTART.md`, `gco_mcp/README.md` and
`gco_mcp/tools/README.md`, and the per-module counts in the latter's Files
table, as `scripts/generate_doc_indexes.py` renders them (`mcp-counts`).

The headline counts had silently drifted once (the README said 98/130 while the
server registered 109/144) because nothing checked them. The generator now owns
every one of them: it lists the registry in two fresh interpreters (every
``GCO_ENABLE_*`` flag cleared for the default count, ``GCO_ENABLE_ALL_TOOLS``
set for the ceiling, so the import-time registration the other MCP tests rely
on is not perturbed), and ``--write mcp-counts`` rewrites the numbers. A doc
that drops or rewords its count sentence fails here too, naming the pattern
to restore. The exact tool set is pinned by ``tests/test_mcp_server.py``, so
adding a tool means updating that set and rerunning the generator, never
editing a number in this file.
"""

from __future__ import annotations

from pathlib import Path

from scripts import generate_doc_indexes

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_docs_quote_the_registry_tool_counts() -> None:
    problems = generate_doc_indexes.check(PROJECT_ROOT, ["mcp-counts"])
    assert not problems, (
        "\n\n".join(problems)
        + f"\n\nRegenerate with: {generate_doc_indexes.command('write', ['mcp-counts'])}"
    )


def test_registry_listing_is_plausible() -> None:
    """A broken listing must not make the count check vacuous."""
    default = generate_doc_indexes.mcp_tool_modules(PROJECT_ROOT, all_flags=False)
    every = generate_doc_indexes.mcp_tool_modules(PROJECT_ROOT, all_flags=True)
    assert len(default) >= 50, f"suspiciously low default tool count: {len(default)}"
    assert set(default) < set(every), "the all-flags registry must extend the default one"
    assert all(module.endswith(".py") and module != ".py" for module in every.values())
