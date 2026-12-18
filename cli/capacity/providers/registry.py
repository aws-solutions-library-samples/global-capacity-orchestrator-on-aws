"""Finding and loading capacity providers: GCO's own and those installed packages register.

A package adds a provider with an entry point in the ``gco.capacity_providers``
group. The entry point is named for the provider and names its class, or a
factory that takes no arguments; GCO calls it once to create the provider::

    [project.entry-points."gco.capacity_providers"]
    acme = "acme_capacity.provider:AcmeProvider"

GCO's own providers (:data:`BUILT_IN_PROVIDERS`) are registered here, in code,
the same way. Listing (:func:`discover`) reads entry-point and distribution
metadata only and imports no provider, so a package's provider is described by
its distribution's summary. Loading (:func:`load`) imports the one provider
asked for. An import error, an attribute that does not exist, an object that
is not a class or factory, a factory that raises and an object without the
provider members each become a :class:`ProviderError` that names the package
and the entry point, never a traceback.

A name is lowercase letters and digits, with single hyphens between them. A
package cannot take a built-in name: its provider is listed as ``shadowed`` and
ignored. A name that more than one entry point registers is listed as
``duplicate`` for each and runs for none until all but one are uninstalled, so
which code runs never depends on installation order. A name that breaks the
rule is listed as ``invalid-name`` and ignored.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from importlib import metadata
from types import MappingProxyType
from typing import Any, cast

from .base import (
    CapacityProvider,
    ProviderError,
    ProviderReport,
    provider_problems,
    report_problems,
)

ENTRY_POINT_GROUP = "gco.capacity_providers"
#: The ``source`` of a provider GCO ships.
BUILT_IN = "built-in"
#: The ``source`` of an entry point whose package metadata cannot be read.
UNKNOWN_PACKAGE = "unknown"

AVAILABLE = "available"
SHADOWED = "shadowed"
DUPLICATE = "duplicate"
INVALID_NAME = "invalid-name"

NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
NAME_RULE = "a provider name is lowercase letters and digits, with single hyphens between them"

#: The providers GCO ships, as ``(name, target, description)``. The target is
#: what an entry point's value would be (``module:attribute``); the
#: description is the provider's own, repeated here so listing imports nothing.
BUILT_IN_PROVIDERS: tuple[tuple[str, str, str], ...] = (
    (
        "runai",
        "cli.capacity.providers.runai_provider:RunAIProvider",
        "GPU capacity of the node pools of an NVIDIA Run:ai control plane",
    ),
)


@dataclass(frozen=True)
class ProviderEntry:
    """One registered provider as the listing knows it, before anything is imported."""

    name: str
    #: ``built-in``, or the name and version of the package that registers it.
    source: str
    description: str
    entry_point: metadata.EntryPoint = field(repr=False, compare=False)
    status: str = AVAILABLE
    #: Why the provider is ignored; empty when it is available.
    note: str = ""

    @property
    def available(self) -> bool:
        return self.status == AVAILABLE

    @property
    def origin(self) -> str:
        """The entry point and where it comes from, as error messages name them."""
        where = "built into GCO" if self.source == BUILT_IN else f"package {self.source}"
        return f"entry point '{self.entry_point.name} = {self.entry_point.value}' ({where})"

    def to_dict(self) -> dict[str, str]:
        """The entry as ``gco capacity providers`` shows it."""
        return {
            "name": self.name,
            "source": self.source,
            "status": self.status,
            "description": self.description,
            "target": self.entry_point.value,
            "note": self.note,
        }


@dataclass(frozen=True)
class Discovery:
    """Every registered provider, and what kept the listing from being complete."""

    entries: tuple[ProviderEntry, ...]
    #: Problems with the listing as a whole, such as entry points that could not be read.
    problems: tuple[str, ...] = ()

    def warnings(self) -> list[str]:
        """The listing's problems, then one sentence for each ignored provider."""
        return [
            *self.problems,
            *(
                f"capacity provider {entry.name!r} of package {entry.source} is ignored "
                f"({entry.status}): {entry.note}"
                for entry in self.entries
                if not entry.available
            ),
        ]

    def find(self, name: str) -> ProviderEntry:
        """The available provider named ``name``; a :class:`ProviderError` says why there is none."""
        matches = [entry for entry in self.entries if entry.name == name]
        for entry in matches:
            if entry.available:
                return entry
        if matches:
            raise ProviderError(
                "; ".join(
                    f"capacity provider {name!r} of package {entry.source} is ignored: {entry.note}"
                    for entry in matches
                )
            )
        available = ", ".join(entry.name for entry in self.entries if entry.available)
        raise ProviderError(
            "; ".join(
                [
                    f"no capacity provider is named {name!r}; the available ones are "
                    f"{available} ('gco capacity providers' lists them)",
                    *self.problems,
                ]
            )
        )


def _built_ins() -> tuple[ProviderEntry, ...]:
    return tuple(
        ProviderEntry(
            name=name,
            source=BUILT_IN,
            description=description,
            entry_point=metadata.EntryPoint(name=name, value=target, group=ENTRY_POINT_GROUP),
        )
        for name, target, description in BUILT_IN_PROVIDERS
    )


def _package(entry_point: metadata.EntryPoint) -> tuple[str, str]:
    """``name version`` of the package that registers ``entry_point``, and its summary."""
    dist = entry_point.dist
    if dist is None:
        return UNKNOWN_PACKAGE, ""
    try:
        name, version, summary = dist.name, dist.version, dist.metadata.get("Summary")
    except Exception:
        # A package with unreadable metadata must not stop the listing; loading
        # its provider reports whatever else is wrong with it.
        return UNKNOWN_PACKAGE, ""
    return f"{name} {version}", summary.strip() if isinstance(summary, str) else ""


def _classify(
    found: Sequence[metadata.EntryPoint], built_in_names: set[str]
) -> list[ProviderEntry]:
    packages = [_package(entry_point) for entry_point in found]
    claims: dict[str, list[str]] = {}
    for entry_point, (source, _summary) in zip(found, packages, strict=True):
        claims.setdefault(entry_point.name, []).append(source)
    entries: list[ProviderEntry] = []
    for entry_point, (source, summary) in zip(found, packages, strict=True):
        name = entry_point.name
        status, note = AVAILABLE, ""
        if not NAME_PATTERN.fullmatch(name):
            status, note = INVALID_NAME, NAME_RULE
        elif name in built_in_names:
            status, note = SHADOWED, f"GCO's built-in provider {name!r} runs instead"
        elif len(claims[name]) > 1:
            status, note = (
                DUPLICATE,
                f"{len(claims[name])} entry points register the name "
                f"({', '.join(sorted(claims[name]))}); uninstall all but one to run it",
            )
        entries.append(ProviderEntry(name, source, summary, entry_point, status, note))
    return entries


def discover() -> Discovery:
    """Every registered provider, built-in first on a shared name; imports no provider."""
    built_ins = _built_ins()
    try:
        found = tuple(metadata.entry_points(group=ENTRY_POINT_GROUP))
    except Exception as exc:
        # One broken installation must not take the built-in providers with it.
        return Discovery(
            built_ins,
            (
                f"the {ENTRY_POINT_GROUP} entry points of the installed packages could not "
                f"be read ({type(exc).__name__}: {exc}), so only the built-in providers "
                "are listed",
            ),
        )
    entries = [*built_ins, *_classify(found, {entry.name for entry in built_ins})]
    return Discovery(
        tuple(
            sorted(entries, key=lambda entry: (entry.name, entry.source != BUILT_IN, entry.source))
        )
    )


def load(entry: ProviderEntry) -> CapacityProvider:
    """Import and create the provider ``entry`` registers; nothing else is imported."""
    try:
        target = entry.entry_point.load()
    except Exception as exc:
        raise ProviderError(
            f"capacity provider {entry.name!r} could not be imported from {entry.origin}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if not callable(target):
        raise ProviderError(
            f"{entry.origin} names a {type(target).__name__}, not a class or a factory, so "
            f"capacity provider {entry.name!r} cannot be created"
        )
    try:
        provider: object = target()
    except Exception as exc:
        raise ProviderError(
            f"capacity provider {entry.name!r} could not be created by {entry.origin}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    problems = provider_problems(provider, entry.name)
    if problems:
        raise ProviderError(
            f"{entry.origin} did not create a capacity provider: {'; '.join(problems)}"
        )
    return cast(CapacityProvider, provider)


@dataclass(frozen=True)
class ProviderRun:
    """One run of a provider: which one, its own description, and its report."""

    entry: ProviderEntry
    description: str
    report: ProviderReport

    def to_dict(self) -> dict[str, Any]:
        """The run as JSON shows it: the report, with where the provider comes from."""
        report = self.report.to_dict()
        return {
            "provider": report.pop("provider"),
            "source": self.entry.source,
            "description": self.description,
            **report,
        }


def run(name: str, options: Mapping[str, str], discovery: Discovery | None = None) -> ProviderRun:
    """Load provider ``name``, read it once with ``options`` and check its report.

    The provider gets a read-only copy of ``options``. A :class:`ProviderError`
    it raises comes back naming the provider and its source; a report that
    breaks the contract is refused with what is wrong with it.
    """
    entry = (discover() if discovery is None else discovery).find(name)
    provider = load(entry)
    try:
        report = provider.read(MappingProxyType(dict(options)))
    except ProviderError as exc:
        raise ProviderError(f"capacity provider {name!r} ({entry.source}): {exc}") from exc
    problems = report_problems(report, entry.name)
    if problems:
        raise ProviderError(
            f"capacity provider {name!r} ({entry.source}) returned a report GCO cannot show: "
            + "; ".join(problems)
        )
    return ProviderRun(entry, provider.description, report)
