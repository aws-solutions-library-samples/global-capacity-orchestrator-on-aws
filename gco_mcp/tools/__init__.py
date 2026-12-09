"""
MCP tool modules — each file registers tools against the shared ``mcp`` server.

Import ``register_all_tools()`` to register every tool group at once.
"""


def register_all_tools() -> None:
    """Import all tool modules so their @mcp.tool() decorators fire."""
    # Intentionally unused — each submodule registers @mcp.tool() handlers
    # at import time. The noqa silences F401.
    from . import (  # noqa: F401
        analytics,
        capacity,
        cluster,
        config,
        costs,
        crossplane,
        dag,
        deps,
        docs,
        examples,
        gitops,
        images,
        inference,
        jobs,
        metrics,
        mission,
        models,
        monitoring,
        nodepools,
        queue,
        quotas,
        semantic_progress,
        slurm,
        stacks,
        status,
        storage,
        tasks,
        templates,
        webhooks,
    )
