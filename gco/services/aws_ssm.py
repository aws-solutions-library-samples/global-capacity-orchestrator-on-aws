"""
SSM Parameter Store helpers shared across ``cli/``, ``gco_mcp/`` and ``gco/services/``.

Three free functions cover every shape callers in the tree reach for:

* :func:`get_ssm_parameter` — fetch a value, propagate errors verbatim.
  Use when the parameter is required and a missing parameter is a hard
  failure. The :class:`botocore.exceptions.ClientError` raised by the
  underlying ``ssm:GetParameter`` carries a ``ParameterNotFound`` code
  that callers can match if they need to map missing into a friendlier
  domain error.
* :func:`get_ssm_parameter_optional` — fetch a value, return ``None`` on
  the specific ``ParameterNotFound`` case while still propagating any
  other error (permission denied, throttled, etc.). Use when a missing
  parameter is a non-fatal "absent" signal but real errors should
  surface.
* :func:`check_ssm_parameter` — return ``(True, "")`` iff the parameter
  exists, or ``(False, str(exc))`` on any error including
  ``ParameterNotFound``. Use for diagnostics-style "is this thing here?"
  checks where a transport error is treated the same as absent.

Architectural rationale. ``gco_mcp/`` is forbidden from importing ``cli/``
directly (the runtime tool surface shells out via subprocess instead),
but ``gco_mcp/`` already imports ``gco/services/...`` for shared service
helpers. Putting these helpers under ``gco/services/`` lets the CLI
(:class:`cli.models.ModelManager`, :class:`cli.models.RegionalBucketManager`,
:mod:`cli.storage`, :mod:`cli.vector_store`, and the analytics checks in
:mod:`cli.analytics_user_mgmt`), the inference monitor's bucket lookup in
:mod:`gco.services.inference_monitor_mooncake`,
:class:`gco_mcp.mission.state.DynamoDBBackend` and
:class:`gco_mcp.mission.memory.MissionMemoryStore` share one implementation
without re-introducing the ``gco_mcp -> cli`` import edge.

Client settings. :func:`get_ssm_parameter` and
:func:`get_ssm_parameter_optional` take an optional ``config``, a botocore
``Config`` from :mod:`gco.aws_client_config`, for the client they create.
The CLI and the MCP server pass none and keep botocore's defaults. An
in-cluster caller passes a bounded setting: the inference monitor's bucket
lookup runs inside a reconcile pass, which botocore's 60-second timeouts and
five legacy attempts would hold for five minutes on an unreachable endpoint,
so it passes :func:`gco.aws_client_config.in_cluster_lookup_config`.

Each function lazy-imports ``boto3`` so the helper module's import
surface stays free of SDK dependencies; tests that don't exercise SSM
can monkeypatch ``boto3.client`` without dragging the whole CLI in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from botocore.config import Config

__all__ = [
    "check_ssm_parameter",
    "get_ssm_parameter",
    "get_ssm_parameter_optional",
]


def _ssm_client(region: str | None, config: Config | None = None) -> Any:
    """Construct a fresh ``ssm`` boto3 client.

    ``boto3`` is imported inside the function so a caller that monkey-
    patches ``boto3.client`` for a test never has to also intercept a
    module-level cached client. The fresh client is also free of
    cross-test leakage: a permission-denied response in one test does
    not poison the credential cache for the next.

    ``region`` and ``config`` reach ``boto3.client`` only when they are
    given, so a call without them builds the client it always built.
    """
    import boto3

    options: dict[str, Any] = {}
    if region is not None:
        options["region_name"] = region
    if config is not None:
        options["config"] = config
    return boto3.client("ssm", **options)


def get_ssm_parameter(name: str, *, region: str | None = None, config: Config | None = None) -> str:
    """Fetch an SSM parameter value; propagate errors verbatim.

    Args:
        name: Fully-qualified parameter name (e.g. ``"/gco/foo"``).
        region: Optional AWS region. ``None`` lets boto3's default
            chain (env var, config file, instance metadata) decide.
        config: Optional botocore settings for the client, from
            :mod:`gco.aws_client_config`. ``None`` leaves botocore's
            defaults.

    Returns:
        The parameter's ``Value`` field as a string.

    Raises:
        botocore.exceptions.ClientError: ``ParameterNotFound`` when the
            parameter is missing, plus any other boto3 client error
            (throttled, access denied, etc.).
        botocore.exceptions.BotoCoreError: For transport / credential
            failures.

    The function does not catch any exception — errors carry the
    underlying ``Code`` field that callers wanting domain-specific
    messages can match on.
    """
    response = _ssm_client(region, config).get_parameter(Name=name)
    return str(response["Parameter"]["Value"])


def get_ssm_parameter_optional(
    name: str, *, region: str | None = None, config: Config | None = None
) -> str | None:
    """Fetch an SSM parameter value or return ``None`` if absent.

    Distinguishes the ``ParameterNotFound`` case (returns ``None``)
    from every other error (re-raised verbatim): a missing value is not
    an error, but a permission denied or a throttle is.

    Args:
        name: Fully-qualified parameter name.
        region: Optional AWS region.
        config: Optional botocore settings for the client, as for
            :func:`get_ssm_parameter`.

    Returns:
        The parameter's ``Value`` as a string, or ``None`` if the
        parameter does not exist.

    Raises:
        botocore.exceptions.ClientError: Any error other than
            ``ParameterNotFound``.
        botocore.exceptions.BotoCoreError: Transport / credential
            failures.
    """
    from botocore.exceptions import ClientError

    client = _ssm_client(region, config)
    try:
        response = client.get_parameter(Name=name)
    except ClientError as exc:
        # ``ParameterNotFound`` is the only error this helper translates
        # to ``None``; every other code propagates so the caller sees
        # the real failure.
        if exc.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise
    return str(response["Parameter"]["Value"])


def check_ssm_parameter(name: str, *, region: str | None = None) -> tuple[bool, str]:
    """Return ``(True, "")`` iff the parameter exists, ``(False, error)`` otherwise.

    Diagnostic-style helper that flattens every kind of failure
    (missing, throttled, denied, transport error) into a single
    boolean. The returned error string is the underlying exception's
    ``str()`` so a caller logging the result has the original message.

    Args:
        name: Fully-qualified parameter name.
        region: Optional AWS region.

    Returns:
        ``(True, "")`` when the parameter resolves; ``(False, str(exc))``
        on any error including ``ParameterNotFound``.
    """
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        _ssm_client(region).get_parameter(Name=name)
    except (ClientError, BotoCoreError) as exc:
        return False, str(exc)
    return True, ""
