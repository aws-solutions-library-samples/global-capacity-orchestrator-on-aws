"""Round-trip and atomic-write tests for `FilesystemBackend` — `save_session` →
`load_session` is byte-identical, schema-version mismatches log a single
warning and return `None`, the `tempfile` → `flush` → `fsync` → `os.replace`
write path leaves the prior on-disk version intact when `os.fsync` raises
mid-write, POSIX 0o700/0o600 mode tightening, status-filtered listing, atomic
deletion of the session and its sibling `.report.json`, plus a skip-marked
DynamoDB placeholder so the deferred coverage shows in `pytest -v`. The
DynamoDB backend's `list_sessions` follows `LastEvaluatedKey` through every
`scan` page and every `status-index` `query` page (empty pages included)
against a paged fake table.

The Mission state backend persists every ``SessionState`` as a JSON file
under ``~/.gco/missions/`` (overridable via the constructor's ``root``
argument). Two invariants drive the bulk of these tests:

1. **Round-trip fidelity.** ``save_session`` followed by ``load_session``
   on the same ``session_id`` returns a dict equal to the input — the
   filesystem backend is not allowed to silently rewrite, drop, or
   reorder fields. The schema-version guard rejects on-disk records
   tagged with anything other than the current ``SCHEMA_VERSION``,
   logging a single warning and returning ``None``.

2. **Atomic-write durability.** The save path goes through
   ``tempfile.NamedTemporaryFile`` → ``json.dump`` → ``flush`` →
   ``os.fsync`` → ``os.replace``. A crash mid-write (modeled here by
   patching ``os.fsync`` to raise) must leave the prior on-disk version
   intact: the temp file may be left behind, but the final path is
   never touched. This is the property that lets a Mission session
   survive engine crashes without the operator losing state.

The remaining tests cover POSIX permission tightening, status-filtered
listing, and atomic deletion of the session and its sibling
``.report.json``. The DynamoDB backend's number conversions are pinned
here; the backend itself runs against the Floci emulator in
``tests/test_floci_mission_state.py``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from gco_mcp.mission import SCHEMA_VERSION
from gco_mcp.mission.state import FilesystemBackend

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def backend(tmp_path: Path) -> FilesystemBackend:
    """A fresh ``FilesystemBackend`` rooted at ``tmp_path``.

    Each test gets an isolated directory so listing and deletion tests
    cannot leak state across cases.
    """
    return FilesystemBackend(root=tmp_path)


def _make_session(session_id: str = "sess-001", status: str = "running") -> dict[str, Any]:
    """Return a minimally-populated ``SessionState`` dict for round-trip tests.

    The dict includes the required keys from
    ``gco_mcp/mission/types.py::SessionState`` plus a sprinkling of nested
    structures (criteria, iterations) so the round-trip assertion
    actually exercises non-trivial JSON paths rather than a flat
    payload.
    """
    return {
        "version": SCHEMA_VERSION,
        "session_id": session_id,
        "directive_text": f"Drive {session_id} to a stable state.",
        "criteria": [
            {
                "criterion_id": "c1",
                "kind": "metric_threshold",
                "required": True,
                "metric": "latency_p95_ms",
                "op": "<",
                "target": 250.0,
            }
        ],
        "budget": {"max_iterations": 10, "max_wall_clock_seconds": 600},
        "tool_allowlist": ["list_jobs", "get_model_uri"],
        "checkpoint_cadence": {"kind": "every_iteration"},
        "stagnation_threshold": 3,
        "use_sampling": False,
        "allow_scripted_strategies": False,
        "status": status,
        "created_at": "2025-01-01T00:00:00Z",
        "iterations": [],
        "no_progress_counter": 0,
    }


# ---------------------------------------------------------------------------
# Round-trip
# ---------------------------------------------------------------------------


def test_save_load_round_trip(backend: FilesystemBackend) -> None:
    """``save_session`` followed by ``load_session`` returns the exact dict."""
    session = _make_session()
    backend.save_session(session)

    loaded = backend.load_session("sess-001")

    assert loaded == session


# ---------------------------------------------------------------------------
# Atomic write durability
# ---------------------------------------------------------------------------


def test_atomic_write_survives_mid_write_crash(
    backend: FilesystemBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Patching ``os.fsync`` to raise leaves the prior on-disk version intact.

    Sequence:

    1. The first ``save_session`` lands a known-good payload on disk.
    2. ``os.fsync`` is then patched to raise ``OSError`` so the second
       ``save_session`` aborts mid-write — after ``json.dump`` returns
       but before ``os.replace`` runs.
    3. The original ``session_id`` is reloaded; the assertion checks the
       original payload is still the one on disk.

    The patched ``fsync`` must raise in a way that lets the temp file's
    cleanup ``finally`` block run, otherwise we'd be testing a leaked
    file handle rather than the atomic-write invariant. A plain
    ``OSError`` raised inside the inner ``try`` does the right thing:
    the outer ``finally`` runs ``tmp.close()`` before the exception
    propagates.
    """
    original = _make_session(session_id="sess-atomic", status="running")
    backend.save_session(original)
    assert backend.load_session("sess-atomic") == original

    def _raise_oserror(*args: Any, **kwargs: Any) -> None:
        raise OSError("simulated mid-write fsync failure")

    monkeypatch.setattr(os, "fsync", _raise_oserror)

    # The would-be "next" version that should never be written.
    next_version = _make_session(session_id="sess-atomic", status="completed")
    next_version["no_progress_counter"] = 99

    with pytest.raises(OSError, match="simulated mid-write fsync failure"):
        backend.save_session(next_version)

    # Drop the patch before reload so ``load_session`` runs unaffected.
    monkeypatch.undo()

    reloaded = backend.load_session("sess-atomic")
    assert reloaded == original
    assert reloaded != next_version


# ---------------------------------------------------------------------------
# Schema version guard
# ---------------------------------------------------------------------------


def test_load_rejects_unknown_schema_version(
    backend: FilesystemBackend,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A file with ``version: 999`` returns ``None`` and emits a warning.

    The session is written with raw ``json.dumps`` rather than through
    ``save_session`` so we actually exercise the loader's version check
    (the writer would correctly stamp ``SCHEMA_VERSION``).
    """
    # Force the root directory to exist so the loader actually runs the
    # read path; ``FilesystemBackend`` defers ``mkdir`` to first save.
    tmp_path.mkdir(parents=True, exist_ok=True)
    bad_payload = _make_session(session_id="sess-future")
    bad_payload["version"] = 999

    (tmp_path / "sess-future.json").write_text(json.dumps(bad_payload), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="gco_mcp.mission.state"):
        result = backend.load_session("sess-future")

    assert result is None
    assert any(
        "unsupported schema version" in record.getMessage() and "sess-future" in record.getMessage()
        for record in caplog.records
    ), f"expected warning about unsupported schema version, got: {caplog.text!r}"


# ---------------------------------------------------------------------------
# POSIX permissions
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission model only")
def test_posix_permissions_set_on_save(backend: FilesystemBackend, tmp_path: Path) -> None:
    """File mode ``0o600`` and directory mode ``0o700`` after the first save."""
    backend.save_session(_make_session(session_id="sess-perms"))

    session_path = tmp_path / "sess-perms.json"
    assert session_path.exists()

    file_mode = os.stat(session_path).st_mode & 0o777
    dir_mode = os.stat(tmp_path).st_mode & 0o777

    assert file_mode == 0o600, f"expected file mode 0o600, got {oct(file_mode)}"
    assert dir_mode == 0o700, f"expected directory mode 0o700, got {oct(dir_mode)}"


# ---------------------------------------------------------------------------
# Listing with status filter
# ---------------------------------------------------------------------------


def test_list_sessions_returns_summaries(backend: FilesystemBackend) -> None:
    """``list_sessions(filter={"status": "running"})`` returns only the running ones.

    Three sessions with mixed statuses (``running``, ``completed``,
    ``running``) are saved; the filter must select exactly the two
    ``running`` records and the summary must carry the documented keys.
    """
    backend.save_session(_make_session(session_id="r1", status="running"))
    backend.save_session(_make_session(session_id="c1", status="completed"))
    backend.save_session(_make_session(session_id="r2", status="running"))

    running = backend.list_sessions(filter={"status": "running"})

    ids = sorted(entry["session_id"] for entry in running)
    assert ids == ["r1", "r2"]
    for entry in running:
        assert entry["status"] == "running"
        assert "created_at" in entry
        assert "iteration_count" in entry


# ---------------------------------------------------------------------------
# Deletion (session + sibling report)
# ---------------------------------------------------------------------------


def test_delete_session_removes_session_and_report(
    backend: FilesystemBackend, tmp_path: Path
) -> None:
    """``delete_session`` removes both the session JSON and ``.report.json``."""
    session = _make_session(session_id="sess-done", status="completed")
    backend.save_session(session)

    session_path = tmp_path / "sess-done.json"
    report_path = tmp_path / "sess-done.report.json"
    report_path.write_text(json.dumps({"session_id": "sess-done", "verdict": "complete"}))

    assert session_path.exists()
    assert report_path.exists()

    deleted = backend.delete_session("sess-done")

    assert deleted is True
    assert not session_path.exists()
    assert not report_path.exists()


# ---------------------------------------------------------------------------
# DynamoDB backend: the wire conversions (the backend itself runs for real in
# tests/test_floci_mission_state.py against the Floci emulator)
# ---------------------------------------------------------------------------


def test_dynamodb_item_conversion_round_trips_a_session_with_floats() -> None:
    """Floats become Decimals on the way in and come back as floats.

    The boto3 resource API rejects ``float`` outright, and a session
    carries floats in criterion targets and observed metrics; the first
    DynamoDB save of a real session used to fail with ``TypeError: Float
    types are not supported``. Integral numbers must come back as ``int``
    (``version`` is compared against an ``int`` schema constant) and
    booleans must never be mistaken for numbers.
    """
    from decimal import Decimal

    from gco_mcp.mission.state import _from_dynamodb_item, _to_dynamodb_item

    session = _make_session()
    session["iterations"] = [
        {"iteration": 1, "observed": {"latency_p95_ms": 312.5, "healthy": True, "errors": 0}}
    ]

    stored = _to_dynamodb_item(session)

    assert stored["criteria"][0]["target"] == Decimal("250.0")
    assert isinstance(stored["criteria"][0]["target"], Decimal)
    assert stored["iterations"][0]["observed"]["latency_p95_ms"] == Decimal("312.5")
    assert stored["iterations"][0]["observed"]["healthy"] is True
    assert stored["version"] == SCHEMA_VERSION and isinstance(stored["version"], int)
    assert stored["use_sampling"] is False

    # What the resource API hands back: through boto3's own (de)serializer,
    # every number — integral or not — is a Decimal.
    from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

    from_wire = TypeDeserializer().deserialize(TypeSerializer().serialize(stored))
    assert isinstance(from_wire["version"], Decimal)
    restored = _from_dynamodb_item(from_wire)

    assert restored == session
    assert isinstance(restored["version"], int)
    # Integral numbers come back as int whatever they were written as (250.0
    # reads as 250, which compares and serializes identically); anything with
    # a fractional part is a float again — never a Decimal either way.
    assert type(restored["criteria"][0]["target"]) is int
    assert type(restored["iterations"][0]["observed"]["latency_p95_ms"]) is float
    assert isinstance(restored["iterations"][0]["observed"]["errors"], int)
    assert restored["iterations"][0]["observed"]["healthy"] is True
    json.dumps(restored)  # a loaded session must serialize like a filesystem one


def test_dynamodb_item_conversion_leaves_non_numeric_values_alone() -> None:
    from gco_mcp.mission.state import _from_dynamodb_item, _to_dynamodb_item

    payload = {"text": "unchanged", "none": None, "nested": [{"deep": ("tuple", 1)}]}
    assert _to_dynamodb_item(payload) == payload
    assert _from_dynamodb_item(payload) == payload


# ---------------------------------------------------------------------------
# Defense-in-depth: persistence layer strips _parsed_ast
# ---------------------------------------------------------------------------


class _PagedTable:
    """A boto3 Table stand-in that answers ``query`` / ``scan`` in pages.

    Each call returns the next page and a ``LastEvaluatedKey`` until the last
    page; the request a caller sent is recorded so the test can check that
    ``ExclusiveStartKey`` carried the previous page's key.
    """

    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self._pages = pages
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def _page(self, operation: str, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append((operation, dict(request)))
        index = int(request.get("ExclusiveStartKey", {}).get("page", 0))
        response: dict[str, Any] = {"Items": self._pages[index]}
        if index + 1 < len(self._pages):
            response["LastEvaluatedKey"] = {"page": index + 1}
        return response

    def query(self, **request: Any) -> dict[str, Any]:
        return self._page("query", request)

    def scan(self, **request: Any) -> dict[str, Any]:
        return self._page("scan", request)


def _dynamodb_item(session_id: str, status: str = "running") -> dict[str, Any]:
    return {
        "session_id": session_id,
        "status": status,
        "created_at": "2025-01-01T00:00:00+00:00",
        "iterations": [{"iteration_index": 0}],
    }


@pytest.mark.parametrize(
    ("list_filter", "operation"),
    [(None, "scan"), ({"status": "running"}, "query")],
    ids=["scan", "status-index-query"],
)
def test_dynamodb_list_sessions_reads_every_page(
    list_filter: dict[str, Any] | None, operation: str
) -> None:
    from gco_mcp.mission.state import DynamoDBBackend

    table = _PagedTable(
        [
            [_dynamodb_item("sess-a"), _dynamodb_item("sess-b")],
            [_dynamodb_item("sess-c")],
            [],  # DynamoDB may return an empty page before the last key
            [_dynamodb_item("sess-d")],
        ]
    )
    backend = DynamoDBBackend(table_name="missions")
    backend._table = table

    summaries = backend.list_sessions(list_filter)

    assert [s["session_id"] for s in summaries] == ["sess-a", "sess-b", "sess-c", "sess-d"]
    assert {s["iteration_count"] for s in summaries} == {1}
    assert [op for op, _ in table.requests] == [operation] * 4
    starts = [request.get("ExclusiveStartKey") for _, request in table.requests]
    assert starts == [None, {"page": 1}, {"page": 2}, {"page": 3}]
    if operation == "query":
        assert all(request["IndexName"] == "status-index" for _, request in table.requests)


def test_save_session_strips_parsed_ast_defensively(backend: FilesystemBackend) -> None:
    """``save_session`` must succeed on a session that still carries cached AST.

    Pin the persistence-layer's defense-in-depth strip. The validators
    in ``gco_mcp/mission/validation.py`` attach a cached
    :class:`ast.Expression` under ``_parsed_ast`` on every
    ``predicate`` criterion. Earlier slices required every caller to
    strip those keys before hand-off; a single missed callsite caused
    a real production bug where ``mission_start`` raised
    ``TypeError('Object of type Expression is not JSON serializable')``
    on every predicate criterion.

    The fix moved the strip to ``FilesystemBackend.save_session`` so
    every callsite is correct by construction. This test pins that
    contract: a session whose criteria still carry ``_parsed_ast``
    must round-trip without any caller-side intervention.
    """
    from gco_mcp.mission.predicate import parse_predicate

    session = _make_session(session_id="sess-with-cached-ast")
    # Replace the metric_threshold criterion with a predicate carrying
    # the parser-attached ast.Expression cache. ``parse_predicate``
    # returns the same shape ``validate_criteria`` would attach.
    parsed_ast = parse_predicate("len(obs['tool_results']) > 0")
    session["criteria"] = [
        {
            "criterion_id": "predicate_with_cached_ast",
            "kind": "predicate",
            "required": True,
            "expression": "len(obs['tool_results']) > 0",
            "_parsed_ast": parsed_ast,
        }
    ]

    # The save would have raised TypeError pre-fix because
    # json.dump can't serialize ast.Expression. Post-fix the strip
    # at save_session time keeps the call correct.
    backend.save_session(session)  # type: ignore[arg-type]

    # Round-trip — the loaded session has the criteria minus the
    # private cache. The expression string is preserved so the engine
    # re-parses on demand.
    loaded = backend.load_session("sess-with-cached-ast")
    assert loaded is not None
    crits = loaded["criteria"]
    assert len(crits) == 1
    crit = crits[0]
    assert crit["criterion_id"] == "predicate_with_cached_ast"
    assert crit["expression"] == "len(obs['tool_results']) > 0"
    # The cached AST is gone — that's the whole point.
    assert "_parsed_ast" not in crit


def test_save_session_strips_parsed_ast_from_iteration_history(
    backend: FilesystemBackend,
) -> None:
    """Iteration history's ``criteria_evaluation`` shape is also stripped.

    When the engine writes an iteration record after an Evaluate_Phase
    that ran predicate criteria, the ``criteria_evaluation`` entries
    can carry the same ``_parsed_ast`` cache. The strip walks both
    ``criteria`` and ``iterations`` so the on-disk JSON is fully
    portable regardless of which path produced the in-memory shape.
    """
    from gco_mcp.mission.predicate import parse_predicate

    parsed_ast = parse_predicate("True")
    session = _make_session(session_id="sess-iter-history-strip")
    session["iterations"] = [
        {
            "iteration_index": 0,
            "started_at": "2025-01-01T00:00:00Z",
            "ended_at": "2025-01-01T00:00:01Z",
            "phases": [],
            "strategy": {},
            "observation": {},
            "criteria_evaluation": [
                {
                    "criterion_id": "p1",
                    "status": "met",
                    "evidence": True,
                    "_parsed_ast": parsed_ast,
                }
            ],
            "verdict": "complete",
            "verdict_reason": "criteria_met",
            "checkpoint_evaluated": True,
        }
    ]

    backend.save_session(session)  # type: ignore[arg-type]

    loaded = backend.load_session("sess-iter-history-strip")
    assert loaded is not None
    iterations = loaded.get("iterations") or []
    assert len(iterations) == 1
    eval_entries = iterations[0].get("criteria_evaluation") or []
    assert len(eval_entries) == 1
    assert eval_entries[0]["criterion_id"] == "p1"
    assert eval_entries[0]["status"] == "met"
    # The cached AST in the iteration evaluation is gone too.
    assert "_parsed_ast" not in eval_entries[0]
