"""Classify a tool's return payload as a success or an application-level error.

GCO tools report most failures as data rather than as exceptions. A
``gco`` subprocess that exits non-zero comes back as
``{"error": <stderr>, "exit_code": N}`` (``cli_runner._failure_envelope``),
a rejected path argument as ``{"error": ..., "code": "path_outside_project_root"}``,
and the metric readers, the semantic-progress judge, the Mission and Swarm
tools and the swarm supervisor tools return ``{"code": ..., "details": {...}}``.
FastMCP sets ``is_error`` only when a tool raises, so none of these reach
the engine as an exception. Without this module the engine recorded every
such call with ``status="ok"``: a ``tool_call_succeeded`` criterion counted
the failure as a success, the Observation's ``errors`` list stayed empty,
and the decide-phase heuristic that reacts to new errors never fired.

:func:`error_envelope_message` is the one place that recognises those
shapes. :meth:`MissionEngine._dispatch_one_call` and the sandbox's tool
wrapper consult it after a dispatcher returns and record a matching call
as ``failed`` with the message. The function is pure (no I/O, no clock),
so the same payload always yields the same message and the heuristic that
compares ``errors`` entries across iterations sees a stable value.
"""

from __future__ import annotations

import json
from typing import Any

__all__ = ["error_envelope_message"]


def error_envelope_message(payload: Any) -> str | None:
    """Return a stable error message when ``payload`` is an error envelope, else ``None``.

    Recognised shapes, checked in this order on a dict payload:

    * ``_status`` equal to ``"failed"`` — a tool's own call-level marker.
    * A truthy top-level ``error`` — the CLI runner's failure envelope and
      the path-rejection envelope. ``code`` and ``exit_code`` are appended
      to the message when present.
    * A string ``code`` beside a ``details`` dict, with no ``metrics`` key —
      the reader, judge, Mission and Swarm envelopes. A payload carrying
      ``metrics`` is a successful read whatever else it holds.

    FastMCP wraps a ``str``-returning tool's output as ``{"result": text}``;
    when ``text`` parses as a JSON object, that object is classified instead.
    A non-dict payload (``None``, a list, plain text) is never an envelope.
    """
    envelope = _unwrap(payload)
    if not isinstance(envelope, dict):
        return None
    if envelope.get("_status") == "failed":
        detail = envelope.get("error_message") or envelope.get("error")
        suffix = f": {_text(detail)}" if detail else ""
        return f"tool_error: _status=failed{suffix}"
    error = envelope.get("error")
    if error:
        message = f"tool_error: {_text(error)}"
        code = envelope.get("code")
        if isinstance(code, str) and code:
            message += f" (code={code})"
        exit_code = envelope.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            message += f" (exit_code={exit_code})"
        return message
    code = envelope.get("code")
    details = envelope.get("details")
    if isinstance(code, str) and code and isinstance(details, dict) and "metrics" not in envelope:
        return f"tool_error: code={code} details={_text(details)}"
    return None


def _unwrap(payload: Any) -> Any:
    """Return the JSON object inside FastMCP's ``{"result": text}`` wrapper, else ``payload``."""
    if (
        isinstance(payload, dict)
        and set(payload) == {"result"}
        and isinstance(payload["result"], str)
    ):
        try:
            parsed = json.loads(payload["result"])
        except ValueError:
            return payload
        if isinstance(parsed, dict):
            return parsed
    return payload


def _text(value: Any) -> str:
    """Render ``value`` for a message: strings verbatim, anything else as sorted JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, default=str)
