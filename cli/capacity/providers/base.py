"""The contract of a capacity provider, a read-only source of capacity observations.

A capacity provider reports capacity that GCO does not schedule (a partner's
scheduler, an on-premises cluster, another cloud), so ``gco capacity provider
NAME`` can show it next to GCO's own AWS capacity views. Any object with these
three members is a provider; it does not have to subclass anything:

* ``name``: the name it is registered and run under (lowercase letters, digits
  and hyphens);
* ``description``: one line saying what it reads;
* ``read(options)``: read the source once and return a :class:`ProviderReport`.
  ``options`` holds the command's ``--option KEY=VALUE`` pairs, values as
  strings, read-only; each provider documents and checks its own.

Rows are observations only. Nothing in the contract submits or changes work,
and no row reaches the AWS Region ranking (``recommend-region``), the capacity
scoring or a job path: only the ``gco capacity providers`` and ``gco capacity
provider`` commands import this package (``tests/test_capacity_providers.py``
guards it; docs/adr/0007-capacity-provider-interface.md records why). A value
the source did not report is ``None``, never 0.

A failure the user can act on (missing configuration, a refused credential, an
unreachable source) is raised as :class:`ProviderError`, and the CLI prints its
message as the error. Any other exception from ``read()`` is a bug in the
provider and ends in a traceback.
"""

from __future__ import annotations

import datetime
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeIs

#: What one field of a row may hold: a value a table cell and a JSON scalar can
#: both show. ``None`` means the source did not report it.
type Scalar = str | int | float | bool | None

_SCALAR_TYPES = (str, int, float, bool)


class ProviderError(RuntimeError):
    """A provider could not report. The message is safe to show, and the CLI shows it."""


class CapacityProvider(Protocol):
    """A read-only capacity source: what ``gco capacity provider NAME`` runs."""

    @property
    def name(self) -> str:
        """The registry name: lowercase letters, digits and hyphens."""

    @property
    def description(self) -> str:
        """One line saying what the provider reads."""

    def read(self, options: Mapping[str, str]) -> ProviderReport:
        """Read the source once; raise :class:`ProviderError` for a failure to show."""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def iso_timestamp(moment: datetime.datetime) -> str:
    """``moment`` in UTC to the second, as ``2026-11-09T12:00:00Z``."""
    return moment.astimezone(datetime.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class ProviderReport:
    """What one read of a provider returns.

    ``rows`` are flat: each maps a field name to a :data:`Scalar`. ``columns``
    names the fields the terminal table shows, in order; JSON output carries
    every field of every row. ``warnings`` are sentences for the operator (a
    partial read, a value that may be stale), printed on stderr.
    ``generated_at`` is when the report was built, and must carry a time zone.
    """

    provider: str
    rows: Sequence[Mapping[str, Scalar]]
    columns: Sequence[str]
    warnings: Sequence[str] = ()
    generated_at: datetime.datetime = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        """The report as JSON shows it."""
        return {
            "provider": self.provider,
            "generated_at": iso_timestamp(self.generated_at),
            "columns": list(self.columns),
            "rows": [dict(row) for row in self.rows],
            "warnings": list(self.warnings),
        }


def provider_problems(provider: object, name: str) -> list[str]:
    """Why ``provider`` is not a capacity provider registered as ``name``; empty when it is."""
    problems: list[str] = []
    provider_name = getattr(provider, "name", None)
    if not isinstance(provider_name, str):
        problems.append("it has no name string")
    elif provider_name != name:
        problems.append(
            f"its name is {provider_name!r}, not {name!r}, the name it is registered as"
        )
    if not isinstance(getattr(provider, "description", None), str):
        problems.append("it has no description string")
    if not callable(getattr(provider, "read", None)):
        problems.append("it has no read() method")
    return problems


def _is_list_of_text(value: object) -> TypeIs[list[str] | tuple[str, ...]]:
    return isinstance(value, list | tuple) and all(isinstance(item, str) for item in value)


def _row_problem(index: int, row: object) -> str | None:
    if not isinstance(row, Mapping):
        return f"row {index} is a {type(row).__name__}, not a dict"
    for key, value in row.items():
        if not isinstance(key, str):
            return f"row {index} has the field name {key!r}, which is not a string"
        if value is not None and not isinstance(value, _SCALAR_TYPES):
            return (
                f"row {index} field {key!r} is a {type(value).__name__}; a row holds only "
                "strings, numbers, booleans and None"
            )
        if isinstance(value, float) and not math.isfinite(value):
            return f"row {index} field {key!r} is {value}; report a value you do not have as None"
    return None


def report_problems(report: object, name: str) -> list[str]:
    """Why ``report`` cannot be shown as the report of provider ``name``; empty when it can.

    Rows are checked in order and only the first bad row is named, so a
    report of thousands of rows gives a short message.
    """
    if not isinstance(report, ProviderReport):
        return [f"read() returned a {type(report).__name__}, not a ProviderReport"]
    problems: list[str] = []
    if report.provider != name:
        problems.append(f"the report names the provider {report.provider!r}, not {name!r}")
    columns: object = report.columns
    if not _is_list_of_text(columns) or not columns or not all(columns):
        problems.append("columns must be a non-empty list of field names")
    elif len(set(report.columns)) != len(report.columns):
        problems.append("columns names a field twice")
    if not _is_list_of_text(report.warnings):
        problems.append("warnings must be a list of strings")
    generated_at: object = report.generated_at
    if not isinstance(generated_at, datetime.datetime) or generated_at.tzinfo is None:
        problems.append("generated_at must be a datetime with a time zone")
    rows: object = report.rows
    if not isinstance(rows, list | tuple):
        problems.append("rows must be a list of dicts")
        return problems
    for index, row in enumerate(rows):
        problem = _row_problem(index, row)
        if problem is not None:
            problems.append(problem)
            break
    return problems


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _cell(value: object) -> str:
    if value is None:
        return "?"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value) or "-"


def render_table(report: ProviderReport, heading: str) -> str:
    """The report as the terminal shows it, under ``heading``.

    One column per entry of ``columns``, as wide as its longest value; numbers
    are right-aligned, everything else left. ``None`` (and a field a row does
    not have) shows as ``?``, a boolean as yes/no and an empty string as ``-``.
    """
    columns = list(report.columns)
    body = [[_cell(row.get(column)) for column in columns] for row in report.rows]
    right = [
        all(_is_number(row.get(column)) for row in report.rows if row.get(column) is not None)
        for column in columns
    ]
    headers = [column.upper() for column in columns]
    widths = [
        max([len(header), *(len(cells[index]) for cells in body)])
        for index, header in enumerate(headers)
    ]

    def line(cells: Sequence[str]) -> str:
        return (
            "  "
            + "  ".join(
                f"{cell:>{width}}" if aligned else f"{cell:<{width}}"
                for cell, width, aligned in zip(cells, widths, right, strict=True)
            )
        ).rstrip()

    table = [line(headers), *(line(cells) for cells in body)]
    lines = [
        f"\n  {heading}",
        f"  Read-only; not ranked with AWS Regions. Generated {iso_timestamp(report.generated_at)}",
        "  " + "-" * (max(len(text) for text in table) - 2),
        *table,
    ]
    if not body:
        lines.append("  (no rows)")
    if any(row.get(column) is None for row in report.rows for column in columns):
        lines.extend(["", "  ? = not reported (never 0)."])
    return "\n".join(lines)
