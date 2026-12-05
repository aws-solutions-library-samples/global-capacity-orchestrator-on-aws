"""Stand-ins for the CDK app a ``ConfigLoader`` reads, and for the loader itself.

``ConfigLoader`` reads cdk.json context through ``app.node.try_get_context``,
and lists it through ``app.node.get_all_context`` to warn about top-level keys
GCO does not read. :class:`ContextApp` answers both from a dict, so a test
builds a real loader without an ``aws_cdk.App``::

    from tests._config_fakes import ContextApp

    loader = ConfigLoader(ContextApp({"project_name": "gco", ...}))

``ConfigLoader.from_context(context)`` also builds a loader on a dict, reading
it once and the way an App returns it (``null`` members dropped, ``80.0`` read
as ``80``). :class:`ContextApp` hands each value back as it is and reads the
dict on every call, which the tests that change the context after building
the loader rely on.

:class:`GlobalStackConfigLoader` replaces the loader itself for tests that
synthesize ``GCOGlobalStack`` without a cdk.json.
"""

from __future__ import annotations

from typing import Any


class ContextNode:
    """``app.node`` as ``ConfigLoader`` reads it, answering from a dict.

    The dict is kept, not copied, so a test may change the context after
    building the loader (``app.node._context[key] = ...``).
    """

    def __init__(self, context: dict[str, Any]) -> None:
        self._context = context

    def try_get_context(self, key: str) -> Any:
        """Return the context value for ``key``, or ``None`` when it is absent, as CDK does."""
        return self._context.get(key)

    def get_all_context(self) -> dict[str, Any]:
        """Return the whole context, which ``ConfigLoader`` checks for unknown keys."""
        return self._context


class ContextApp:
    """An ``aws_cdk.App`` stand-in whose ``node`` is a :class:`ContextNode` over ``context``."""

    def __init__(self, context: dict[str, Any]) -> None:
        self.node = ContextNode(context)


class GlobalStackConfigLoader:
    """The ``ConfigLoader`` getters ``GCOGlobalStack`` calls, for a one-Region ``gco-test`` project.

    The project deploys ``us-east-1`` with its global and monitoring Region in
    ``us-east-2``. The optional features the global stack checks (capacity
    history, Mission memory, the vector store, the regional persistent bucket)
    are off, as for a cdk.json without those blocks.
    """

    def __init__(self, app: object = None) -> None:
        """Take the ``app`` a real loader takes; no answer depends on it."""

    def get_regional_persistent_bucket_config(self) -> dict[str, Any]:
        """Off, as for a cdk.json without the block, so templates match the stack's own tests."""
        return {"enabled": False, "expiration_days": None}

    def get_project_name(self) -> str:
        return "gco-test"

    def get_regions(self) -> list[str]:
        return ["us-east-1"]

    def get_global_region(self) -> str:
        return "us-east-2"

    def get_monitoring_region(self) -> str:
        return "us-east-2"

    def get_tags(self) -> dict[str, str]:
        return {"Environment": "test", "Project": "gco"}

    def get_global_accelerator_config(self) -> dict[str, Any]:
        return {
            "name": "gco-test-accelerator",
            "health_check_grace_period": 30,
            "health_check_interval": 30,
            "health_check_timeout": 5,
            "health_check_path": "/api/v1/health",
        }

    def get_capacity_history_enabled(self) -> bool:
        return False

    def get_capacity_history_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "retention_days": 90,
            "poll_interval_minutes": 15,
            "watch_instance_types": ["g5.xlarge", "p5.48xlarge"],
            "enabled_regions": [],
        }

    def get_mission_memory_enabled(self) -> bool:
        return False

    def get_mission_memory_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "retention_days": 365,
            "distance_function": "COSINE",
            "top_k": 3,
        }

    def get_mission_state_config(self) -> dict[str, Any]:
        return {"retention_days": 90}

    def get_vector_store_enabled(self) -> bool:
        return False

    def get_vector_store_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "dimensions": 1024,
            "distance_function": "COSINE",
            "embedding_model_id": "amazon.titan-embed-text-v2:0",
            "replica_regions": [],
            "corpus_prefix": "vector-corpus/",
        }

    def get_vector_store_replica_regions(self) -> list[str]:
        return [region for region in self.get_regions() if region != self.get_global_region()]
