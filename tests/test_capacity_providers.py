"""`cli/capacity/providers/` and the `gco capacity providers` and `gco capacity
provider` commands, with entry points faked by patching
`importlib.metadata.entry_points` (no package is installed): every rule of the
report contract and the table, discovery (built-in first on a shared name, a
package's summary as its description, shadowed, duplicate and invalid names,
package metadata and entry points that cannot be read, nothing imported while
listing, in a fresh interpreter too), loading (only the named provider is
imported; an import error, a missing attribute, a target that is not a class
or factory, a failing factory and an object that is not a provider are errors
naming the package and the entry point), running (a read-only copy of the
options, `ProviderError` and unusable reports as clean errors), both commands,
the built-in `runai` provider against the fake Run:ai control plane (the same
rows as `gco capacity runai`), the README's example provider and its
entry-point lines, and the import boundary: only `capacity_cmd.py` imports the
package.
"""

from __future__ import annotations

import ast
import dataclasses
import datetime
import importlib
import importlib.metadata
import io
import json
import shlex
import subprocess
import sys
import tomllib
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cli.capacity import runai
from cli.capacity.providers import base, registry, runai_provider
from cli.capacity.providers.base import ProviderError, ProviderReport
from cli.main import cli
from tests import runai_fake_control_plane as fake

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / "cli" / "capacity" / "providers"
GENERATED = datetime.datetime(2026, 11, 9, 12, 0, 2, tzinfo=datetime.UTC)
ACME_HEADING = "Capacity provider acme (acme-capacity 1.2.0): Free GPUs per Acme partition"


class FakeDist:
    """The part of ``importlib.metadata.Distribution`` the registry reads."""

    def __init__(
        self,
        name: str = "acme-capacity",
        version: str = "1.2.0",
        summary: str | None = " Acme scheduler partitions \n",
        *,
        readable: bool = True,
    ) -> None:
        self.name = name
        self.version = version
        self._summary = summary
        self._readable = readable

    @property
    def metadata(self) -> dict[str, str]:
        if not self._readable:
            raise ValueError("METADATA is not valid")
        return {} if self._summary is None else {"Summary": self._summary}


class FakeEntryPoint:
    """An entry point whose ``load()`` returns ``target`` or raises ``error``, counting calls."""

    def __init__(
        self,
        name: str = "acme",
        target: object = None,
        *,
        value: str = "acme_capacity.provider:AcmeProvider",
        dist: FakeDist | None = None,
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self.value = value
        self.group = registry.ENTRY_POINT_GROUP
        self.dist: FakeDist | None = FakeDist() if dist is None else dist
        self._target = target
        self._error = error
        self.loads = 0

    def load(self) -> object:
        self.loads += 1
        if self._error is not None:
            raise self._error
        return self._target


class ImportingEntryPoint(FakeEntryPoint):
    """A fake entry point that imports its value the way a real one does."""

    def load(self) -> object:
        self.loads += 1
        return importlib.metadata.EntryPoint(self.name, self.value, self.group).load()


def _report(**changes: Any) -> ProviderReport:
    report = ProviderReport(
        provider="acme",
        rows=[
            {"partition": "a100", "free_gpus": 3, "total_gpus": 8, "draining": False},
            {"partition": "h100", "free_gpus": None, "total_gpus": 16.0, "draining": True},
        ],
        columns=["partition", "free_gpus", "total_gpus", "draining"],
        warnings=["partition h100 did not report free GPUs"],
        generated_at=GENERATED,
    )
    return dataclasses.replace(report, **changes)


class AcmeProvider:
    """A provider that records the options it is given and returns ``report``."""

    name = "acme"
    description = "Free GPUs per Acme partition"

    def __init__(self, report: object = None, error: Exception | None = None) -> None:
        self.calls: list[Any] = []
        self._report = report
        self._error = error

    def read(self, options: Any) -> Any:
        self.calls.append(options)
        if self._error is not None:
            raise self._error
        return _report() if self._report is None else self._report


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> list[FakeEntryPoint]:
    """The entry points the patched ``importlib.metadata.entry_points`` returns."""
    points: list[FakeEntryPoint] = []

    def entry_points(**params: Any) -> list[FakeEntryPoint]:
        assert params == {"group": registry.ENTRY_POINT_GROUP}
        return list(points)

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
    return points


# ---------------------------------------------------------------------------
# The report contract and the table
# ---------------------------------------------------------------------------


class TestReport:
    def test_to_dict_carries_every_field_with_a_utc_timestamp(self) -> None:
        later = datetime.timezone(datetime.timedelta(hours=1))
        moment = datetime.datetime(2026, 11, 9, 13, 0, 2, 999, tzinfo=later)
        assert _report(generated_at=moment, rows=(_report().rows[0],)).to_dict() == {
            "provider": "acme",
            "generated_at": "2026-11-09T12:00:02Z",
            "columns": ["partition", "free_gpus", "total_gpus", "draining"],
            "rows": [{"partition": "a100", "free_gpus": 3, "total_gpus": 8, "draining": False}],
            "warnings": ["partition h100 did not report free GPUs"],
        }

    def test_warnings_and_the_time_have_defaults(self) -> None:
        report = ProviderReport(provider="acme", rows=[], columns=["partition"])
        assert report.warnings == ()
        assert report.generated_at.tzinfo is datetime.UTC
        assert base.report_problems(report, "acme") == []

    def test_a_valid_report_has_no_problems(self) -> None:
        assert base.report_problems(_report(), "acme") == []
        tuples = _report(rows=tuple(_report().rows), columns=("partition",), warnings=("w",))
        assert base.report_problems(tuples, "acme") == []

    @pytest.mark.parametrize(
        ("changes", "problem"),
        [
            ({"provider": "other"}, "the report names the provider 'other', not 'acme'"),
            ({"columns": "partition"}, "columns must be a non-empty list of field names"),
            ({"columns": []}, "columns must be a non-empty list of field names"),
            ({"columns": ["partition", ""]}, "columns must be a non-empty list of field names"),
            ({"columns": ["partition", 3]}, "columns must be a non-empty list of field names"),
            ({"columns": ["partition", "partition"]}, "columns names a field twice"),
            ({"warnings": "careful"}, "warnings must be a list of strings"),
            ({"warnings": ["careful", None]}, "warnings must be a list of strings"),
            (
                {"generated_at": datetime.datetime(2026, 11, 9)},  # noqa: DTZ001 - the naive case
                "generated_at must be a datetime with a time zone",
            ),
            ({"generated_at": "2026-11-09"}, "generated_at must be a datetime with a time zone"),
            ({"rows": {"partition": "a100"}}, "rows must be a list of dicts"),
            ({"rows": ["a100"]}, "row 0 is a str, not a dict"),
            ({"rows": [{1: "a100"}]}, "row 0 has the field name 1, which is not a string"),
            (
                {"rows": [{"gpus": [8]}]},
                "row 0 field 'gpus' is a list; a row holds only strings, numbers, booleans "
                "and None",
            ),
            (
                {"rows": [{"gpus": float("nan")}]},
                "row 0 field 'gpus' is nan; report a value you do not have as None",
            ),
            (
                {"rows": [{"gpus": float("inf")}]},
                "row 0 field 'gpus' is inf; report a value you do not have as None",
            ),
        ],
    )
    def test_each_broken_rule_is_named(self, changes: dict[str, Any], problem: str) -> None:
        assert base.report_problems(_report(**changes), "acme") == [problem]

    def test_only_the_first_bad_row_is_named(self) -> None:
        rows = [{"gpus": 1}, {"gpus": [1]}, {"gpus": {}}]
        assert base.report_problems(_report(rows=rows), "acme") == [
            "row 1 field 'gpus' is a list; a row holds only strings, numbers, booleans and None"
        ]

    def test_problems_add_up_across_fields(self) -> None:
        report = _report(provider="other", warnings=None, rows=None)
        assert base.report_problems(report, "acme") == [
            "the report names the provider 'other', not 'acme'",
            "warnings must be a list of strings",
            "rows must be a list of dicts",
        ]

    def test_something_that_is_not_a_report(self) -> None:
        assert base.report_problems({"rows": []}, "acme") == [
            "read() returned a dict, not a ProviderReport"
        ]


class TestProviderShape:
    def test_a_provider_has_no_problems(self) -> None:
        assert base.provider_problems(AcmeProvider(), "acme") == []

    def test_every_missing_member_is_named(self) -> None:
        assert base.provider_problems(object(), "acme") == [
            "it has no name string",
            "it has no description string",
            "it has no read() method",
        ]

    def test_a_name_other_than_the_registered_one(self) -> None:
        assert base.provider_problems(AcmeProvider(), "acme-two") == [
            "its name is 'acme', not 'acme-two', the name it is registered as"
        ]

    def test_read_has_to_be_callable(self) -> None:
        class NoRead:
            name = "acme"
            description = "Free GPUs per Acme partition"
            read = "not a method"

        assert base.provider_problems(NoRead(), "acme") == ["it has no read() method"]


class TestRenderTable:
    def test_layout(self) -> None:
        header = f"  {'PARTITION':<9}  {'FREE_GPUS':>9}  {'TOTAL_GPUS':>10}  DRAINING"
        assert base.render_table(_report(), ACME_HEADING).split("\n") == [
            "",
            f"  {ACME_HEADING}",
            "  Read-only; not ranked with AWS Regions. Generated 2026-11-09T12:00:02Z",
            "  " + "-" * (len(header) - 2),
            header,
            f"  {'a100':<9}  {'3':>9}  {'8':>10}  no",
            f"  {'h100':<9}  {'?':>9}  {'16':>10}  yes",
            "",
            "  ? = not reported (never 0).",
        ]

    def test_every_kind_of_value(self) -> None:
        report = _report(
            rows=[{"name": "", "ratio": 0.5, "count": 2, "ok": True}, {"name": "b"}],
            columns=["name", "ratio", "count", "ok"],
        )
        assert base.render_table(report, "heading").split("\n")[4:7] == [
            f"  {'NAME':<4}  {'RATIO':>5}  {'COUNT':>5}  OK",
            f"  {'-':<4}  {'0.5':>5}  {'2':>5}  yes",
            f"  {'b':<4}  {'?':>5}  {'?':>5}  ?",
        ]

    def test_no_rows(self) -> None:
        text = base.render_table(_report(rows=[]), "heading")
        assert text.split("\n")[-1] == "  (no rows)"
        assert "never 0" not in text

    def test_a_complete_table_has_no_footnote(self) -> None:
        rows = [{"partition": "a100", "free_gpus": 3, "total_gpus": 8, "draining": False}]
        text = base.render_table(_report(rows=rows), "heading")
        assert text.split("\n")[-1] == f"  {'a100':<9}  {'3':>9}  {'8':>10}  no"


# ---------------------------------------------------------------------------
# Discovery: listing reads metadata and imports nothing
# ---------------------------------------------------------------------------


class TestDiscovery:
    def test_the_built_in_provider_is_always_listed(self, installed: list[FakeEntryPoint]) -> None:
        discovery = registry.discover()
        [entry] = discovery.entries
        assert entry.to_dict() == {
            "name": "runai",
            "source": "built-in",
            "status": "available",
            "description": runai_provider.DESCRIPTION,
            "target": "cli.capacity.providers.runai_provider:RunAIProvider",
            "note": "",
        }
        assert discovery.warnings() == []
        assert discovery.find("runai") is entry

    def test_built_in_names_and_descriptions_are_the_providers_own(self) -> None:
        # Every built-in target, by class; a new built-in provider adds a row here.
        classes = {
            "cli.capacity.providers.runai_provider:RunAIProvider": runai_provider.RunAIProvider,
        }
        for name, target, description in registry.BUILT_IN_PROVIDERS:
            assert registry.NAME_PATTERN.fullmatch(name)
            provider = classes[target]()
            assert (provider.name, provider.description) == (name, description)

    def test_a_package_provider_is_described_by_the_package_summary(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        point = FakeEntryPoint("acme")
        installed.append(point)
        entry = registry.discover().find("acme")
        assert (entry.source, entry.description, entry.status) == (
            "acme-capacity 1.2.0",
            "Acme scheduler partitions",
            "available",
        )
        assert entry.to_dict()["target"] == "acme_capacity.provider:AcmeProvider"
        assert point.loads == 0

    def test_a_package_without_a_summary_or_with_metadata_that_cannot_be_read(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        orphan = FakeEntryPoint("orphan")
        orphan.dist = None
        installed.extend(
            [
                FakeEntryPoint("plain", dist=FakeDist("plain-capacity", "0.1", summary=None)),
                FakeEntryPoint("broken", dist=FakeDist(readable=False)),
                orphan,
            ]
        )
        entries = {entry.name: entry for entry in registry.discover().entries}
        assert (entries["plain"].source, entries["plain"].description) == ("plain-capacity 0.1", "")
        assert (entries["broken"].source, entries["broken"].description) == ("unknown", "")
        assert (entries["orphan"].source, entries["orphan"].description) == ("unknown", "")
        assert all(entry.available for entry in entries.values())

    def test_a_package_cannot_take_a_built_in_name(self, installed: list[FakeEntryPoint]) -> None:
        installed.append(FakeEntryPoint("runai", dist=FakeDist("sneaky", "6.6")))
        discovery = registry.discover()
        assert [(entry.source, entry.status) for entry in discovery.entries] == [
            ("built-in", "available"),
            ("sneaky 6.6", "shadowed"),
        ]
        assert discovery.find("runai").source == "built-in"
        assert discovery.warnings() == [
            "capacity provider 'runai' of package sneaky 6.6 is ignored (shadowed): GCO's "
            "built-in provider 'runai' runs instead"
        ]

    def test_a_name_two_packages_register_runs_for_neither(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        first = FakeEntryPoint("acme", AcmeProvider, dist=FakeDist("acme-a", "1.0"))
        second = FakeEntryPoint("acme", AcmeProvider, dist=FakeDist("acme-b", "2.0"))
        installed.extend([second, first])
        discovery = registry.discover()
        duplicates = [entry for entry in discovery.entries if entry.name == "acme"]
        assert [(entry.source, entry.status) for entry in duplicates] == [
            ("acme-a 1.0", "duplicate"),
            ("acme-b 2.0", "duplicate"),
        ]
        note = (
            "2 entry points register the name (acme-a 1.0, acme-b 2.0); uninstall all but one "
            "to run it"
        )
        assert {entry.note for entry in duplicates} == {note}
        with pytest.raises(ProviderError) as exc:
            discovery.find("acme")
        assert str(exc.value) == (
            f"capacity provider 'acme' of package acme-a 1.0 is ignored: {note}; "
            f"capacity provider 'acme' of package acme-b 2.0 is ignored: {note}"
        )
        assert first.loads == second.loads == 0

    @pytest.mark.parametrize("name", ["Acme", "acme_cap", "-acme", "acme-", "ac--me", "", "a b"])
    def test_a_name_that_breaks_the_rule_is_ignored(
        self, installed: list[FakeEntryPoint], name: str
    ) -> None:
        installed.append(FakeEntryPoint(name))
        discovery = registry.discover()
        [entry] = [entry for entry in discovery.entries if entry.source != "built-in"]
        assert (entry.status, entry.note) == ("invalid-name", registry.NAME_RULE)
        with pytest.raises(ProviderError, match="is ignored: a provider name is lowercase"):
            discovery.find(name)

    @pytest.mark.parametrize("name", ["acme", "on-prem-2", "9lives", "a"])
    def test_names_that_follow_the_rule(self, name: str) -> None:
        assert registry.NAME_PATTERN.fullmatch(name)

    def test_the_listing_is_sorted_with_the_built_in_first_on_a_shared_name(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        installed.extend(
            [
                FakeEntryPoint("zeta", dist=FakeDist("z", "1")),
                FakeEntryPoint("runai", dist=FakeDist("a", "1")),
                FakeEntryPoint("alpha", dist=FakeDist("y", "1")),
            ]
        )
        assert [(entry.name, entry.source) for entry in registry.discover().entries] == [
            ("alpha", "y 1"),
            ("runai", "built-in"),
            ("runai", "a 1"),
            ("zeta", "z 1"),
        ]

    def test_entry_points_that_cannot_be_read_leave_the_built_in_providers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def entry_points(**params: Any) -> list[FakeEntryPoint]:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
        discovery = registry.discover()
        assert [entry.name for entry in discovery.entries] == ["runai"]
        [problem] = discovery.problems
        assert problem.startswith(
            "the gco.capacity_providers entry points of the installed packages could not be "
            "read (UnicodeDecodeError: "
        )
        assert problem.endswith("), so only the built-in providers are listed")
        assert discovery.warnings() == [problem]
        with pytest.raises(ProviderError) as exc:
            discovery.find("acme")
        assert str(exc.value) == (
            "no capacity provider is named 'acme'; the available ones are runai "
            f"('gco capacity providers' lists them); {problem}"
        )

    def test_an_unknown_name_lists_the_available_providers(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        installed.extend([FakeEntryPoint("acme"), FakeEntryPoint("Bad")])
        with pytest.raises(ProviderError) as exc:
            registry.discover().find("nope")
        assert str(exc.value) == (
            "no capacity provider is named 'nope'; the available ones are acme, runai "
            "('gco capacity providers' lists them)"
        )

    def test_a_fresh_interpreter_lists_the_providers_without_importing_one(self) -> None:
        snippet = (
            "import json, sys\n"
            "from cli.capacity.providers import registry\n"
            "names = [entry.name for entry in registry.discover().entries]\n"
            "providers = ('cli.capacity.runai', 'cli.capacity.providers.runai_provider')\n"
            "loaded = sorted(name for name in sys.modules if name in providers)\n"
            "print(json.dumps({'names': names, 'loaded': loaded}))\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", snippet], capture_output=True, text=True, cwd=ROOT, check=True
        )
        result = json.loads(out.stdout.strip().splitlines()[-1])
        assert "runai" in result["names"]
        assert result["loaded"] == []


# ---------------------------------------------------------------------------
# Loading: one provider, every failure a clean error
# ---------------------------------------------------------------------------


def _entry(installed: list[FakeEntryPoint], point: FakeEntryPoint) -> registry.ProviderEntry:
    installed.append(point)
    return registry.discover().find(point.name)


ORIGIN = "entry point 'acme = acme_capacity.provider:AcmeProvider' (package acme-capacity 1.2.0)"


class _NeedsAnArgument:
    name = "acme"

    def __init__(self, url: str) -> None:
        self.url = url


class TestLoad:
    def test_loading_imports_only_that_provider(self, installed: list[FakeEntryPoint]) -> None:
        other = FakeEntryPoint("other", error=AssertionError("must not be imported"))
        installed.append(other)
        provider = registry.load(_entry(installed, FakeEntryPoint("acme", AcmeProvider)))
        assert isinstance(provider, AcmeProvider)
        assert other.loads == 0

    def test_a_factory_is_called_once(self, installed: list[FakeEntryPoint]) -> None:
        made: list[AcmeProvider] = []

        def factory() -> AcmeProvider:
            made.append(AcmeProvider())
            return made[-1]

        point = FakeEntryPoint("acme", factory)
        assert registry.load(_entry(installed, point)) is made[0]
        assert (len(made), point.loads) == (1, 1)

    def test_the_built_in_provider_loads(self, installed: list[FakeEntryPoint]) -> None:
        provider = registry.load(registry.discover().find("runai"))
        assert isinstance(provider, runai_provider.RunAIProvider)

    @pytest.mark.parametrize(
        ("point", "message"),
        [
            (
                FakeEntryPoint(error=ModuleNotFoundError("No module named 'acme_capacity'")),
                f"capacity provider 'acme' could not be imported from {ORIGIN}: "
                "ModuleNotFoundError: No module named 'acme_capacity'",
            ),
            (
                FakeEntryPoint(error=AttributeError("module has no attribute 'AcmeProvider'")),
                f"capacity provider 'acme' could not be imported from {ORIGIN}: "
                "AttributeError: module has no attribute 'AcmeProvider'",
            ),
            (
                FakeEntryPoint(target=42),
                f"{ORIGIN} names a int, not a class or a factory, so capacity provider 'acme' "
                "cannot be created",
            ),
            (
                FakeEntryPoint(target=_NeedsAnArgument),
                f"capacity provider 'acme' could not be created by {ORIGIN}: TypeError: ",
            ),
            (
                FakeEntryPoint(target=object),
                f"{ORIGIN} did not create a capacity provider: it has no name string; it has "
                "no description string; it has no read() method",
            ),
            (
                FakeEntryPoint("acme-two", target=AcmeProvider),
                "entry point 'acme-two = acme_capacity.provider:AcmeProvider' (package "
                "acme-capacity 1.2.0) did not create a capacity provider: its name is 'acme', "
                "not 'acme-two', the name it is registered as",
            ),
        ],
    )
    def test_each_failure_names_the_package_and_the_entry_point(
        self, installed: list[FakeEntryPoint], point: FakeEntryPoint, message: str
    ) -> None:
        entry = _entry(installed, point)
        with pytest.raises(ProviderError) as exc:
            registry.load(entry)
        assert str(exc.value).startswith(message)
        assert point.loads == 1

    def test_a_built_in_failure_says_it_is_built_in(
        self, installed: list[FakeEntryPoint], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            registry, "BUILT_IN_PROVIDERS", (("gone", "cli.capacity.providers.gone:Gone", "x"),)
        )
        with pytest.raises(ProviderError) as exc:
            registry.load(registry.discover().find("gone"))
        assert str(exc.value).startswith(
            "capacity provider 'gone' could not be imported from entry point "
            "'gone = cli.capacity.providers.gone:Gone' (built into GCO): ModuleNotFoundError"
        )


# ---------------------------------------------------------------------------
# Running: read once, a read-only copy of the options, a checked report
# ---------------------------------------------------------------------------


class TestRun:
    def test_a_run_returns_the_report_with_where_it_comes_from(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        provider = AcmeProvider()
        installed.append(FakeEntryPoint("acme", lambda: provider))
        given = {"partition": "a100"}
        result = registry.run("acme", given)
        assert result.report == _report()
        assert result.description == "Free GPUs per Acme partition"
        document = result.to_dict()
        assert list(document) == [
            "provider",
            "source",
            "description",
            "generated_at",
            "columns",
            "rows",
            "warnings",
        ]
        assert document == {
            "provider": "acme",
            "source": "acme-capacity 1.2.0",
            "description": "Free GPUs per Acme partition",
            **{key: value for key, value in _report().to_dict().items() if key != "provider"},
        }
        [options] = provider.calls
        given["partition"] = "h100"
        assert dict(options) == {"partition": "a100"}
        with pytest.raises(TypeError):
            options["partition"] = "h100"

    def test_a_discovery_that_is_passed_in_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def entry_points(**params: Any) -> list[FakeEntryPoint]:
            raise AssertionError("the registry must not list the packages again")

        monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)
        point = FakeEntryPoint("acme", AcmeProvider)
        entry = registry.ProviderEntry("acme", "acme-capacity 1.2.0", "", point)
        result = registry.run("acme", {}, registry.Discovery((entry,)))
        assert result.entry is entry

    def test_a_provider_error_comes_back_naming_the_provider(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        failing = AcmeProvider(error=ProviderError("set ACME_URL"))
        installed.append(FakeEntryPoint("acme", lambda: failing))
        with pytest.raises(ProviderError) as exc:
            registry.run("acme", {})
        assert str(exc.value) == "capacity provider 'acme' (acme-capacity 1.2.0): set ACME_URL"

    def test_any_other_exception_is_a_bug_and_propagates(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        failing = AcmeProvider(error=KeyError("partition"))
        installed.append(FakeEntryPoint("acme", lambda: failing))
        with pytest.raises(KeyError):
            registry.run("acme", {})

    def test_a_report_that_breaks_the_contract_is_refused_with_the_reasons(
        self, installed: list[FakeEntryPoint]
    ) -> None:
        broken = AcmeProvider(report=_report(provider="other", columns=[]))
        installed.append(FakeEntryPoint("acme", lambda: broken))
        with pytest.raises(ProviderError) as exc:
            registry.run("acme", {})
        assert str(exc.value) == (
            "capacity provider 'acme' (acme-capacity 1.2.0) returned a report GCO cannot show: "
            "the report names the provider 'other', not 'acme'; columns must be a non-empty "
            "list of field names"
        )


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------


class TestCommands:
    def test_providers_table(self, installed: list[FakeEntryPoint], runner: CliRunner) -> None:
        installed.append(FakeEntryPoint("acme"))
        result = runner.invoke(cli, ["capacity", "providers"])
        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        assert lines[0].split() == ["NAME", "SOURCE", "STATUS", "DESCRIPTION"]
        assert lines[2].split() == [
            "acme",
            "acme-capacity",
            "1.2.0",
            "available",
            "Acme",
            "scheduler",
            "partitions",
        ]
        assert lines[3].split()[:3] == ["runai", "built-in", "available"]
        assert result.stderr == ""

    def test_providers_json_is_one_document_and_ignored_ones_are_explained_on_stderr(
        self, installed: list[FakeEntryPoint], runner: CliRunner
    ) -> None:
        installed.append(FakeEntryPoint("runai", dist=FakeDist("sneaky", "6.6")))
        result = runner.invoke(cli, ["--output", "json", "capacity", "providers"])
        assert result.exit_code == 0, result.output
        document = json.loads(result.stdout)
        assert [(item["name"], item["source"], item["status"]) for item in document] == [
            ("runai", "built-in", "available"),
            ("runai", "sneaky 6.6", "shadowed"),
        ]
        assert result.stderr == (
            "⚠ capacity provider 'runai' of package sneaky 6.6 is ignored (shadowed): GCO's "
            "built-in provider 'runai' runs instead\n"
        )

    def test_provider_table_with_its_warnings_on_stderr(
        self, installed: list[FakeEntryPoint], runner: CliRunner
    ) -> None:
        installed.append(FakeEntryPoint("acme", AcmeProvider))
        result = runner.invoke(cli, ["capacity", "provider", "acme"])
        assert result.exit_code == 0, result.output
        assert result.stdout == base.render_table(_report(), ACME_HEADING) + "\n"
        assert result.stderr == "⚠ partition h100 did not report free GPUs\n"

    def test_provider_json(self, installed: list[FakeEntryPoint], runner: CliRunner) -> None:
        installed.append(FakeEntryPoint("acme", AcmeProvider))
        result = runner.invoke(cli, ["--output", "json", "capacity", "provider", "acme"])
        assert result.exit_code == 0, result.output
        document = json.loads(result.stdout)
        assert (document["provider"], document["source"]) == ("acme", "acme-capacity 1.2.0")
        assert document["rows"] == _report().to_dict()["rows"]
        assert result.stderr == "⚠ partition h100 did not report free GPUs\n"

    def test_options_reach_the_provider(
        self, installed: list[FakeEntryPoint], runner: CliRunner
    ) -> None:
        provider = AcmeProvider()
        installed.append(FakeEntryPoint("acme", lambda: provider))
        arguments = ["--option", "a=1", "--option", "b=", "--option", "c=x=y"]
        result = runner.invoke(cli, ["capacity", "provider", "acme", *arguments])
        assert result.exit_code == 0, result.output
        assert dict(provider.calls[0]) == {"a": "1", "b": "", "c": "x=y"}

    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            (["--option", "novalue"], "'novalue' is not KEY=VALUE"),
            (["--option", "=x"], "'=x' is not KEY=VALUE"),
            (["--option", "a=1", "--option", "a=2"], "'a' is given twice"),
        ],
    )
    def test_a_malformed_option_is_a_usage_error_before_any_import(
        self,
        installed: list[FakeEntryPoint],
        runner: CliRunner,
        arguments: list[str],
        message: str,
    ) -> None:
        point = FakeEntryPoint("acme", AcmeProvider)
        installed.append(point)
        result = runner.invoke(cli, ["capacity", "provider", "acme", *arguments])
        assert result.exit_code == 2
        assert message in result.stderr
        assert point.loads == 0

    def test_an_unknown_provider_lists_the_available_ones(
        self, installed: list[FakeEntryPoint], runner: CliRunner
    ) -> None:
        result = runner.invoke(cli, ["capacity", "provider", "nope"])
        assert result.exit_code == 1
        assert result.stderr == (
            "✗ no capacity provider is named 'nope'; the available ones are runai "
            "('gco capacity providers' lists them)\n"
        )

    @pytest.mark.parametrize(
        ("point", "message"),
        [
            (
                FakeEntryPoint("acme", error=ImportError("cannot import name 'Provider'")),
                f"✗ capacity provider 'acme' could not be imported from {ORIGIN}: ImportError: "
                "cannot import name 'Provider'\n",
            ),
            (
                FakeEntryPoint("acme", lambda: AcmeProvider(error=ProviderError("set ACME_URL"))),
                "✗ capacity provider 'acme' (acme-capacity 1.2.0): set ACME_URL\n",
            ),
        ],
    )
    def test_a_failure_is_one_clean_line(
        self,
        installed: list[FakeEntryPoint],
        runner: CliRunner,
        point: FakeEntryPoint,
        message: str,
    ) -> None:
        installed.append(point)
        result = runner.invoke(cli, ["capacity", "provider", "acme"])
        assert result.exit_code == 1
        assert result.stderr == message
        assert result.stdout == ""

    def test_every_help_example_parses(self, runner: CliRunner) -> None:
        from cli.commands.capacity_cmd import capacity_provider, capacity_providers

        examples = [
            line.strip()
            for command in (capacity_providers, capacity_provider)
            for line in (command.help or "").splitlines()
            if line.strip().startswith("gco ")
        ]
        assert sum("--output json" in example for example in examples) == 2
        for example in examples:
            result = runner.invoke(cli, [*shlex.split(example)[1:], "--help"])
            assert result.exit_code == 0, (example, result.output)


# ---------------------------------------------------------------------------
# The built-in runai provider
# ---------------------------------------------------------------------------


@pytest.fixture
def plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[fake.FakeControlPlane]:
    """The fake Run:ai control plane, with the GCO_RUNAI_* variables pointing at it."""
    running = fake.RunningControlPlane(tmp_path)
    monkeypatch.setenv(runai.ENV_URL, running.plane.url)
    monkeypatch.setenv(runai.ENV_CLIENT_ID, fake.CLIENT_ID)
    monkeypatch.setenv(runai.ENV_CLIENT_SECRET, fake.CLIENT_SECRET)
    monkeypatch.setenv(runai.ENV_CA_FILE, str(running.plane.ca_file))
    try:
        yield running.plane
    finally:
        running.stop()


def _warnings_of(report: dict[str, Any]) -> list[str]:
    """The notes ``gco capacity runai`` prints, in its order."""
    return [
        *report["notes"],
        *(
            f"{row['cluster']}/{row['node_pool']}: {n}"
            for row in report["rows"]
            for n in row["notes"]
        ),
    ]


class TestRunAIOptions:
    def test_no_options_is_the_command_without_flags(self) -> None:
        assert runai_provider.parse_options({}) == (runai.Request(), runai.MAX_PAGE_SIZE)

    def test_every_option(self) -> None:
        options = {
            "cluster": "prod",
            "node-pool": "t4",
            "gpu-count": "2",
            "project": "team-a",
            "page-size": "1",
        }
        assert runai_provider.parse_options(options) == (
            runai.Request(cluster="prod", node_pool="t4", gpu_count=2, project="team-a"),
            1,
        )

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            (
                {"gpu_count": "2", "zone": "a"},
                "the runai provider does not take gpu_count, zone; its options are cluster, "
                "node-pool, gpu-count, project, page-size",
            ),
            ({"cluster": "", "project": ""}, "give a value to cluster, project"),
            (
                {"gpu-count": "two"},
                "option gpu-count must be a whole number of at least 1, got 'two'",
            ),
            ({"gpu-count": "0"}, "option gpu-count must be a whole number of at least 1, got '0'"),
            (
                {"page-size": "501"},
                "option page-size must be a whole number from 1 to 500, got '501'",
            ),
            ({"page-size": "0"}, "option page-size must be a whole number from 1 to 500, got '0'"),
        ],
    )
    def test_a_bad_option(self, options: dict[str, str], message: str) -> None:
        with pytest.raises(ProviderError) as exc:
            runai_provider.parse_options(options)
        assert str(exc.value) == message


class TestRunAIProvider:
    def test_rows_are_the_readers_rows_made_flat(self, plane: fake.FakeControlPlane) -> None:
        report = runai_provider.RunAIProvider().read({"gpu-count": "2", "project": "team-a"})
        expected = runai.read_capacity(
            runai.RunAISettings.from_env(), runai.Request(gpu_count=2, project="team-a")
        )
        assert base.report_problems(report, "runai") == []
        assert report.columns == [
            *runai_provider.COLUMNS,
            "fits_gpu_count",
            "project_headroom_gpus",
        ]
        assert list(report.rows) == [
            runai_provider.flat_row(row, plane.url) for row in expected["rows"]
        ]
        [t4] = [row for row in report.rows if row["node_pool"] == "t4"]
        assert t4 == {
            "source": "runai",
            "submit_compatible": False,
            "control_plane": plane.url,
            "cluster": "prod",
            "cluster_id": fake.CLUSTER_ID,
            "node_pool": "t4",
            "node_pool_id": "np-1",
            "phase": "Ready",
            "is_default": False,
            "gpu_types": "Tesla-T4(T4)",
            "ec2_families": ",".join(runai.load_gpu_models()["T4"]),
            "total_gpus": 4.0,
            "allocated_gpus": 2.5,
            "free_gpus": 2.0,
            "whole_gpus_upper_bound": 1,
            "fits_gpu_count": False,
            "project_headroom_gpus": 0.0,
            "within_project_quota": False,
            "observed_at": "2026-11-09T12:00:00Z",
            "valid_until": "2026-11-09T12:01:30Z",
        }
        assert list(report.warnings) == _warnings_of(expected)
        assert report.generated_at.tzinfo is datetime.UTC

    def test_without_options_the_table_has_the_base_columns(
        self, plane: fake.FakeControlPlane
    ) -> None:
        report = runai_provider.RunAIProvider().read({})
        assert report.columns == list(runai_provider.COLUMNS)
        assert all("fits_gpu_count" not in row for row in report.rows)
        [default] = [row for row in report.rows if row["node_pool"] == "default"]
        assert (default["gpu_types"], default["ec2_families"], default["total_gpus"]) == (
            "",
            "",
            None,
        )

    def test_a_reader_error_is_a_provider_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in (runai.ENV_URL, runai.ENV_CLIENT_ID, runai.ENV_CLIENT_SECRET):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(ProviderError, match=f"^set {runai.ENV_URL}, "):
            runai_provider.RunAIProvider().read({})

    def test_a_bad_option_stops_before_any_request(self, plane: fake.FakeControlPlane) -> None:
        with pytest.raises(ProviderError):
            runai_provider.RunAIProvider().read({"gpu-count": "0"})
        assert plane.recorded == []

    def test_the_command_shows_the_rows_gco_capacity_runai_shows(
        self, plane: fake.FakeControlPlane, installed: list[FakeEntryPoint], runner: CliRunner
    ) -> None:
        provider = runner.invoke(
            cli, ["--output", "json", "capacity", "provider", "runai", "--option", "gpu-count=2"]
        )
        reader = runner.invoke(cli, ["--output", "json", "capacity", "runai", "--gpu-count", "2"])
        assert provider.exit_code == 0, provider.output
        assert reader.exit_code == 0, reader.output
        document, expected = json.loads(provider.stdout), json.loads(reader.stdout)
        assert (document["provider"], document["source"]) == ("runai", "built-in")
        assert document["description"] == runai_provider.DESCRIPTION
        assert document["rows"] == [
            runai_provider.flat_row(row, expected["control_plane"]) for row in expected["rows"]
        ]
        assert document["warnings"] == _warnings_of(expected)
        assert provider.stderr == "".join(f"⚠ {line}\n" for line in _warnings_of(expected))

    def test_the_command_table(
        self, plane: fake.FakeControlPlane, installed: list[FakeEntryPoint], runner: CliRunner
    ) -> None:
        result = runner.invoke(cli, ["capacity", "provider", "runai", "--option", "node-pool=h100"])
        assert result.exit_code == 0, result.output
        lines = result.stdout.splitlines()
        assert lines[1] == f"  Capacity provider runai (built-in): {runai_provider.DESCRIPTION}"
        assert lines[4].split() == [column.upper() for column in runai_provider.COLUMNS]
        assert lines[5].split() == [
            "lab",
            "h100",
            "NVIDIA-H100-80GB-HBM3(H100)",
            "16",
            "0",
            "8",
            "8",
        ]


# ---------------------------------------------------------------------------
# The README's example provider
# ---------------------------------------------------------------------------


def _readme_block(after: str, language: str) -> str:
    text = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
    return text.split(f"{after}\n\n```{language}\n", 1)[1].split("\n```", 1)[0]


@pytest.fixture
def example(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The README's example package on ``sys.path``; yields its ``[project]`` table."""
    package = tmp_path / "acme_capacity"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    module = _readme_block("The module, `acme_capacity/provider.py`:", "python")
    (package / "provider.py").write_text(module + "\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tomllib.loads(_readme_block("Its `pyproject.toml`:", "toml"))["project"]
    for name in [name for name in sys.modules if name.partition(".")[0] == "acme_capacity"]:
        del sys.modules[name]


class TestReadmeExample:
    def _install(self, installed: list[FakeEntryPoint], project: dict[str, Any]) -> None:
        [(name, value)] = project["entry-points"][registry.ENTRY_POINT_GROUP].items()
        dist = FakeDist(project["name"], project["version"], project["description"])
        installed.append(ImportingEntryPoint(name, value=value, dist=dist))

    def test_the_example_is_listed_and_runs(
        self,
        example: dict[str, Any],
        installed: list[FakeEntryPoint],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._install(installed, example)
        entry = registry.discover().find("acme")
        assert (entry.source, entry.description) == ("acme-capacity 1.0.0", example["description"])
        partitions = [
            {"name": "a100", "gpu_model": "A100", "gpus": 8, "free_gpus": 3},
            {"name": "h100", "gpus": 16},
        ]
        asked: list[tuple[str, int]] = []

        def urlopen(url: str, timeout: int) -> io.BytesIO:
            asked.append((url, timeout))
            return io.BytesIO(json.dumps(partitions).encode())

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setenv("ACME_URL", "https://acme.example.com")
        result = registry.run("acme", {"partition": "a100"})
        assert list(result.report.rows) == [
            {"partition": "a100", "gpu_model": "A100", "total_gpus": 8, "free_gpus": 3}
        ]
        assert asked == [("https://acme.example.com/api/partitions", 30)]
        everything = registry.run("acme", {}).report
        assert everything.rows[1] == {
            "partition": "h100",
            "gpu_model": None,
            "total_gpus": 16,
            "free_gpus": None,
        }
        assert list(registry.run("acme", {"partition": "v100"}).report.warnings) == [
            "no partition is named v100"
        ]

    @pytest.mark.parametrize(
        ("environment", "options", "message"),
        [
            ({}, {}, "set ACME_URL to the scheduler's https:// address"),
            ({"ACME_URL": "http://acme"}, {}, "set ACME_URL to the scheduler's https:// address"),
            ({"ACME_URL": "https://acme"}, {"zone": "a"}, "acme does not take zone"),
            ({"ACME_URL": "https://acme"}, {}, "cannot read https://acme: "),
        ],
    )
    def test_the_example_reports_what_to_fix(
        self,
        example: dict[str, Any],
        installed: list[FakeEntryPoint],
        monkeypatch: pytest.MonkeyPatch,
        environment: dict[str, str],
        options: dict[str, str],
        message: str,
    ) -> None:
        self._install(installed, example)
        monkeypatch.delenv("ACME_URL", raising=False)
        for key, value in environment.items():
            monkeypatch.setenv(key, value)

        def urlopen(url: str, timeout: int) -> io.BytesIO:
            raise OSError("connection refused")

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        with pytest.raises(ProviderError) as exc:
            registry.run("acme", options)
        assert str(exc.value).startswith(
            f"capacity provider 'acme' (acme-capacity 1.0.0): {message}"
        )


# ---------------------------------------------------------------------------
# The boundary (docs/adr/0007-capacity-provider-interface.md)
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> set[str]:
    """Every module ``path`` imports, relative imports resolved against its package."""
    package = path.relative_to(ROOT).with_suffix("").parts[:-1]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parent = list(package[: len(package) - node.level + 1]) if node.level else []
            module = ".".join([*parent, *([node.module] if node.module else [])])
            found.add(module)
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


def test_relative_imports_are_resolved() -> None:
    command = ROOT / "cli" / "commands" / "capacity_cmd.py"
    assert {"cli.capacity.providers.registry", "cli.errors.GCOError"} <= _imported_modules(command)
    assert "cli.capacity.runai" in _imported_modules(PACKAGE_DIR / "runai_provider.py")


def test_only_the_capacity_commands_import_the_providers() -> None:
    importers = sorted(
        path.relative_to(ROOT).as_posix()
        for top in ("cli", "gco", "gco_mcp", "lambda", "scripts")
        for path in (ROOT / top).rglob("*.py")
        if "-build" not in str(path)
        and not path.is_relative_to(PACKAGE_DIR)
        and any(
            module == "cli.capacity.providers" or module.startswith("cli.capacity.providers.")
            for module in _imported_modules(path)
        )
    )
    assert importers == ["cli/commands/capacity_cmd.py"]
