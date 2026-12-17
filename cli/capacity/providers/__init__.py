"""Capacity providers: read-only capacity sources behind one interface.

``base`` is the contract (:class:`CapacityProvider`, :class:`ProviderReport`,
:class:`ProviderError`) and the table rendering, ``registry`` finds and loads
the providers (GCO's own, and those installed packages register in the
``gco.capacity_providers`` entry-point group), and ``runai_provider`` is the
built-in ``runai``. ``gco capacity providers`` lists them and
``gco capacity provider NAME`` runs one. Importing this package imports no
provider.
"""

from .base import (
    CapacityProvider,
    ProviderError,
    ProviderReport,
    Scalar,
    iso_timestamp,
    render_table,
)
from .registry import (
    ENTRY_POINT_GROUP,
    Discovery,
    ProviderEntry,
    ProviderRun,
    discover,
    load,
    run,
)

__all__ = [
    "ENTRY_POINT_GROUP",
    "CapacityProvider",
    "Discovery",
    "ProviderEntry",
    "ProviderError",
    "ProviderReport",
    "ProviderRun",
    "Scalar",
    "discover",
    "iso_timestamp",
    "load",
    "render_table",
    "run",
]
