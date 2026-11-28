"""Contract tests for the shared test fake in ``tests/_aws.py``.

``client_error`` must build the error response botocore builds, including the
shapes without a ``Code`` or ``Message`` that callers' fallbacks are tested
with.
"""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError

from tests._aws import client_error


class TestClientError:
    def test_the_message_defaults_to_the_code(self) -> None:
        error = client_error("ThrottlingException")
        assert isinstance(error, ClientError)
        assert error.response == {
            "Error": {"Code": "ThrottlingException", "Message": "ThrottlingException"}
        }
        assert error.operation_name == "Operation"
        assert str(error) == (
            "An error occurred (ThrottlingException) when calling the Operation operation: "
            "ThrottlingException"
        )

    def test_message_and_operation_are_used_as_given(self) -> None:
        error = client_error(
            "ValidationError", message="Stack with id x does not exist", operation="DescribeStacks"
        )
        assert error.response == {
            "Error": {"Code": "ValidationError", "Message": "Stack with id x does not exist"}
        }
        assert error.operation_name == "DescribeStacks"

    def test_an_empty_message_is_kept(self) -> None:
        assert client_error("AccessDenied", message="").response == {
            "Error": {"Code": "AccessDenied", "Message": ""}
        }

    def test_a_none_message_is_left_out(self) -> None:
        error = client_error("CodeMismatchException", message=None)
        assert error.response == {"Error": {"Code": "CodeMismatchException"}}
        # botocore's own fallback for a missing message.
        assert str(error).endswith("operation: Unknown")

    def test_a_none_code_leaves_an_empty_error(self) -> None:
        assert client_error(None).response == {"Error": {}}
        assert client_error(None, message="no code").response == {"Error": {"Message": "no code"}}

    def test_http_status_adds_response_metadata(self) -> None:
        error = client_error("404", message="Not Found", operation="HeadObject", http_status=404)
        assert error.response == {
            "Error": {"Code": "404", "Message": "Not Found"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        }

    def test_message_and_operation_are_keyword_only(self) -> None:
        with pytest.raises(TypeError, match="positional argument"):
            client_error("AccessDenied", "denied")  # type: ignore[call-arg]
