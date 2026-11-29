"""The deep merge the cdk.json block readers share.

The config loader (``gco/config/config_loader.py``), the block validators
(``gco/argocd_config.py``, ``gco/eks_capabilities_config.py``,
``gco/hyperpod_config.py``, ``gco/pcs_config.py``, ``gco/slurm_config.py``)
and the CLI preflights (``cli/pcs_preflight.py``, ``cli/hyperpod_preflight.py``)
merge blocks through this module instead of keeping a copy each.
It imports only the standard library, so the CLI can use it without the AWS
CDK (the ``cdk`` extra) and without importing the config loader.

The Helm installer Lambda keeps its own ``deep_merge``
(``lambda/helm-installer/handler.py``) because its image carries no ``gco``
package. That one copies only the top level, so the values it does not merge
stay shared with its inputs, and ``None`` replaces like any other value.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any


def deep_merge(
    base: Mapping[str, Any], overlay: Mapping[str, Any], *, none_keeps_mapping: bool
) -> dict[str, Any]:
    """Return ``overlay`` merged over a deep copy of ``base``, one nested mapping at a time.

    A mapping in ``overlay`` is merged into the mapping ``base`` holds at the
    same key; any other value (a list, a scalar, or a mapping over something
    that is not one) replaces what ``base`` holds. Neither argument is
    changed, and the result shares no mutable object with either.

    ``none_keeps_mapping`` is the rule for ``None`` (JSON ``null``) in
    ``overlay``, and every caller states it:

    - ``False``: ``None`` replaces whatever ``base`` holds, like any other
      scalar. The config loader's run-scoped overrides and per-Region
      overlays, the ``eks_capabilities`` validator and the CLI preflights'
      per-Region overlays merge this way.
    - ``True``: ``None`` over a mapping keeps the mapping, so a ``null``
      sub-block reads as an absent one and keeps its defaults; over anything
      else it replaces. The ``helm.argocd``, ``helm.slurm``, ``pcs`` and
      ``hyperpod`` validators merge their blocks over their defaults, and
      their run-scoped overrides over their blocks, this way.
    """
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        current = merged.get(key)
        if value is None and none_keeps_mapping and isinstance(current, Mapping):
            continue
        if isinstance(value, Mapping) and isinstance(current, Mapping):
            merged[key] = deep_merge(current, value, none_keeps_mapping=none_keeps_mapping)
        else:
            merged[key] = copy.deepcopy(value)
    return merged
