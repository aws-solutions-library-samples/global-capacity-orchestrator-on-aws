"""The botocore ``ClientError`` a failed AWS call raises, built in one place.

Test modules used to define their own ``_client_error`` helper, each writing
out the same ``{"Error": {"Code": ..., "Message": ...}}`` response with its own
placeholder message and operation name. :func:`client_error` builds that
response for every test. Pass ``message`` or ``operation`` when the code under
test shows them (it prints the message, or the test compares ``str(error)``);
otherwise the defaults stand in.

Usage::

    from tests._aws import client_error

    s3.head_object.side_effect = client_error("404", http_status=404)
    raise client_error("ThrottlingException", operation="StartQuery")
"""

from __future__ import annotations

import enum
from typing import Any, Final

from botocore.exceptions import ClientError


class _Default(enum.Enum):
    """Marks a ``message`` the caller did not pass, which ``None`` cannot do."""

    MESSAGE = enum.auto()


_SAME_AS_CODE: Final = _Default.MESSAGE


def client_error(
    code: str | None,
    *,
    message: str | _Default | None = _SAME_AS_CODE,
    operation: str = "Operation",
    http_status: int | None = None,
) -> ClientError:
    """Return the ``ClientError`` botocore raises when ``operation`` fails with ``code``.

    ``message`` defaults to the code. ``message=None`` leaves ``Message`` out of
    the error and ``code=None`` leaves out ``Code``, the shapes that exercise a
    caller's fallback for a missing field (``client_error(None)`` is an empty
    ``Error``). ``http_status`` adds ``ResponseMetadata.HTTPStatusCode``, which
    some callers read instead of the code (S3 ``HeadObject`` reports a missing
    key as code ``404``).
    """
    error: dict[str, str] = {}
    if code is not None:
        error["Code"] = code
    text = code if message is _SAME_AS_CODE else message
    if text is not None:
        error["Message"] = text
    response: dict[str, Any] = {"Error": error}
    if http_status is not None:
        response["ResponseMetadata"] = {"HTTPStatusCode": http_status}
    return ClientError(response, operation)
