"""`.github/config/dependency-holds.yaml`: every deliberate hold of the dependency scan is well formed.

Only what the calendar cannot change is checked: the schema the scan parses
the file with (``parse_dependency_holds`` in
``.github/scripts/lib_dependency_scan.py``), a ``review_by`` that is an ISO
date, a surface the scan reports and whose rows offer a version, and a
``docs`` link whose file and anchor exist. Whether a hold is past its review
date is the monthly scan's finding, never this test's, so ``main`` cannot
turn red by itself on the day a hold expires.
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest

from tests._ci_scripts import REPO_ROOT, load_ci_script
from tests.test_markdown_links import anchors_in

lib = load_ci_script("lib_dependency_scan")
driver = load_ci_script("dependency_scan")

REGISTRY = REPO_ROOT / lib.DEPENDENCY_HOLDS


def _holds() -> list[Any]:
    holds, problems = lib.load_dependency_holds(REGISTRY)
    assert problems == [], problems
    return list(holds)


def test_the_registry_exists_and_every_entry_is_a_hold() -> None:
    assert REGISTRY.is_file()
    assert _holds(), "an empty registry is fine, but this one is expected to hold something"


@pytest.mark.parametrize("hold", _holds(), ids=lambda hold: f"{hold.surface}:{hold.subject}")
def test_each_hold_names_a_holdable_surface_an_iso_date_and_a_resolvable_docs_link(
    hold: Any,
) -> None:
    assert hold.surface in driver.REPORT_ORDER, hold.surface
    assert hold.surface in driver.HOLDABLE_SURFACES, (
        f"{hold.surface} rows offer no version a hold could cover"
    )
    # The format only: comparing the date with today is the scan's job.
    datetime.date.fromisoformat(hold.review_by)
    if hold.docs:
        relative, _, anchor = hold.docs.partition("#")
        target = REPO_ROOT / relative
        assert target.is_file(), hold.docs
        assert anchor in anchors_in(target), f"{hold.docs}: no heading or anchor {anchor!r}"
