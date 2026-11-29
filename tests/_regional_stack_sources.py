"""The source files of `GCORegionalStack`, for tests that check what its code says.

The regional stack is ``gco/stacks/regional_stack.py`` and the mixins it is
built from in ``gco/stacks/regional/``. A test that looks for something in the
stack's code (a replacement token it renders, a helper it must call, a value it
must not hard-code) reads all of them, so the check holds wherever in those
modules the code lives.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

#: ``gco/stacks/regional_stack.py``, then the modules of ``gco/stacks/regional/``
#: in name order.
REGIONAL_STACK_SOURCES: tuple[Path, ...] = (
    REPO_ROOT / "gco" / "stacks" / "regional_stack.py",
    *sorted((REPO_ROOT / "gco" / "stacks" / "regional").glob("*.py")),
)


def regional_stack_source() -> str:
    """The text of every file in :data:`REGIONAL_STACK_SOURCES`, joined by newlines."""
    return "\n".join(path.read_text(encoding="utf-8") for path in REGIONAL_STACK_SOURCES)
