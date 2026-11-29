"""What the cdk.json block readers share: one deep merge and the shape checks.

:func:`deep_merge` is the one merge of the config loader
(``gco/config/config_loader.py``), the block validators
(``gco/argocd_config.py``, ``gco/eks_capabilities_config.py``,
``gco/hyperpod_config.py``, ``gco/pcs_config.py``, ``gco/slurm_config.py``)
and the CLI preflights (``cli/pcs_preflight.py``, ``cli/hyperpod_preflight.py``).
:class:`BlockChecks` holds the checks the block validators had copied word
for word. The module imports only the standard library, so the CLI can use it
without the AWS CDK (the ``cdk`` extra) and without importing the config
loader.

The Helm installer Lambda keeps its own ``deep_merge``
(``lambda/helm-installer/handler.py``) because its image carries no ``gco``
package. That one copies only the top level, so the values it does not merge
stay shared with its inputs, and ``None`` replaces like any other value.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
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


class BlockChecks:
    """The shape checks of one block validator, raising that validator's error type.

    A ``gco/*_config.py`` module builds one for its error class and binds the
    checks it uses to its own private names, so each message and exception
    type stays the module's own::

        _checks = BlockChecks(PcsConfigError)
        _require_bool = _checks.require_bool

    ``path`` is the value's full cdk.json path (``pcs.managed.accounting.enabled``),
    which every message names. Checks that differ between modules on purpose
    (an optional sub-block, a list that may not repeat a value, a quantity
    that may or may not be zero) stay in the module that needs them.
    """

    def __init__(self, error: type[Exception]) -> None:
        self.error = error

    def reject_unknown_keys(
        self, block: Mapping[str, Any], allowed: Iterable[str], path: str
    ) -> None:
        """Raise if ``block`` holds a key outside ``allowed``, naming each unknown and allowed key."""
        allowed_set = set(allowed)
        unknown = sorted(str(key) for key in block if key not in allowed_set)
        if unknown:
            raise self.error(
                f"{path} contains unknown key(s): {', '.join(unknown)}; "
                f"allowed keys: {', '.join(sorted(allowed_set))}"
            )

    def require_object(self, value: object, path: str) -> Mapping[str, Any]:
        """Return ``value`` if it is an object (a mapping)."""
        if not isinstance(value, Mapping):
            raise self.error(f"{path} must be an object, got {value!r}")
        return value

    def require_bool(self, value: object, path: str) -> bool:
        """Return ``value`` if it is a JSON boolean (no string or number reads as one)."""
        if type(value) is not bool:
            raise self.error(f"{path} must be a boolean, got {value!r}")
        return value

    def require_int(self, value: object, bounds: tuple[int, int], path: str) -> int:
        """An exact integer (``bool`` rejected) inside the inclusive ``bounds``."""
        low, high = bounds
        if type(value) is not int or not low <= value <= high:
            raise self.error(f"{path} must be an integer between {low} and {high}, got {value!r}")
        return value

    def require_choice(self, value: object, choices: Iterable[str], path: str) -> str:
        """Return ``value`` if it is one of the (case-sensitive) ``choices``, listed in order."""
        options = tuple(choices)
        if not isinstance(value, str) or value not in options:
            raise self.error(f"{path} must be one of {', '.join(options)}, got {value!r}")
        return value

    def require_nonempty_string(self, value: object, path: str) -> str:
        """Return ``value`` stripped, if it is a string with a non-blank character."""
        if not isinstance(value, str) or not value.strip():
            raise self.error(f"{path} must be a non-empty string, got {value!r}")
        return value.strip()
