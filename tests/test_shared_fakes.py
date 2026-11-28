"""Contract tests for the shared test fakes in ``tests/_aws.py`` and ``tests/_config_fakes.py``.

``client_error`` must build the error response botocore builds, including the
shapes without a ``Code`` or ``Message`` that callers' fallbacks are tested
with. ``ContextApp`` must answer ``ConfigLoader`` the way an ``aws_cdk.App``
does, so a real loader built on it validates and warns as in a deployment.
``GlobalStackConfigLoader`` must keep its getters consistent with each other.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from botocore.exceptions import ClientError

from gco.config.config_loader import ConfigLoader
from tests._aws import client_error
from tests._config_fakes import ContextApp, GlobalStackConfigLoader
from tests._minimal_cdk_context import minimal_context


def _loader(context: dict[str, Any]) -> ConfigLoader:
    """A real loader over ``context``; ``ContextApp`` stands in for the ``aws_cdk.App`` it takes."""
    return ConfigLoader(cast(Any, ContextApp(context)))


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


class TestContextApp:
    def test_the_node_answers_from_the_context_it_was_given(self) -> None:
        context = {"project_name": "gco", "tags": {"Team": "ml"}}
        app = ContextApp(context)
        assert app.node.try_get_context("project_name") == "gco"
        assert app.node.try_get_context("absent") is None
        assert app.node.get_all_context() is context

    def test_a_change_to_the_context_is_seen_later(self) -> None:
        context = {"project_name": "gco"}
        app = ContextApp(context)
        context["project_name"] = "research"
        assert app.node.try_get_context("project_name") == "research"

    def test_a_real_loader_reads_and_validates_through_it(self) -> None:
        loader = _loader(minimal_context(project_name="research"))
        assert loader.get_project_name() == "research"
        assert loader.get_kubernetes_version() == "1.37"
        assert loader.warnings == []

    def test_the_loader_sees_every_top_level_key(self) -> None:
        context = minimal_context()
        context["cluster_observabilty"] = {}
        loader = _loader(context)
        assert any("cluster_observabilty is not a GCO cdk.json key" in w for w in loader.warnings)


class TestGlobalStackConfigLoader:
    def test_it_takes_the_app_a_real_loader_takes(self) -> None:
        assert GlobalStackConfigLoader(object()).get_project_name() == "gco-test"
        assert GlobalStackConfigLoader().get_project_name() == "gco-test"

    def test_the_project_deploys_one_region_away_from_its_global_region(self) -> None:
        loader = GlobalStackConfigLoader()
        assert loader.get_regions() == ["us-east-1"]
        assert loader.get_global_region() == "us-east-2"
        assert loader.get_monitoring_region() == "us-east-2"
        assert loader.get_tags() == {"Environment": "test", "Project": "gco"}
        assert loader.get_global_accelerator_config()["name"] == "gco-test-accelerator"

    def test_every_optional_feature_is_off_in_both_its_flag_and_its_block(self) -> None:
        loader = GlobalStackConfigLoader()
        for enabled, block in (
            (loader.get_capacity_history_enabled(), loader.get_capacity_history_config()),
            (loader.get_mission_memory_enabled(), loader.get_mission_memory_config()),
            (loader.get_vector_store_enabled(), loader.get_vector_store_config()),
        ):
            assert enabled is False
            assert block["enabled"] is False
        assert loader.get_regional_persistent_bucket_config()["enabled"] is False

    def test_vector_store_replicas_are_the_regions_other_than_the_global_one(self) -> None:
        assert GlobalStackConfigLoader().get_vector_store_replica_regions() == ["us-east-1"]
