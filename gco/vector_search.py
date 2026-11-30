"""The limit on one DynamoDB vector search, shared by Mission memory and the vector store.

A ``SearchVectors`` request returns at most :data:`SEARCH_VECTORS_MAX_TOP_K`
results, and the service rejects a larger ``TopK`` with a
``ValidationException``, the error it also answers while a vector index is
still backfilling. Mission memory and the vector store read that error as an
index that is not ready yet, so every count is checked against the limit
before a search is sent: ``mission_memory.top_k`` in cdk.json
(``gco/config/config_loader.py``), the value the global stack publishes from
it and a count a caller passes (``gco_mcp/mission/memory.py``),
``gco mission memory search --top-k`` (``cli/commands/mission_cmd.py``), the
``mission_memory_search`` MCP tool's ``top_k`` (``gco_mcp/tools/mission.py``)
and ``gco vector search --top-k`` (``cli/commands/vector_cmd.py``,
``cli/vector_store.py``).

This module imports nothing, so the config loader, the CLI and the MCP server
can all import it. ``gco upgrade`` loads the config loader, and with it this
module, from the release it upgrades to while the previous release's modules
stay in memory (CONTRIBUTING.md, "Code the Previous Release Loads During an
Upgrade"); the previous release has no module by this name, so this one is
read from the new release's files.
"""

from __future__ import annotations

#: The most results one DynamoDB ``SearchVectors`` request returns: the largest
#: ``TopK`` it accepts. It is a service quota that cannot be raised ("Maximum
#: TopK per SearchVectors request", 100, not adjustable:
#: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ServiceQuotas.html#limits-vector-indexes).
SEARCH_VECTORS_MAX_TOP_K = 100
