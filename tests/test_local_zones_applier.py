"""Tests for the kubectl applier's Local Zone drain (lambda/kubectl-applier-simple/handler.py).

Each Local Zone's ``LocalZoneDrain-<zone>`` custom resource is served by the
applier Lambda: Create and Update do nothing, and Delete deletes the zone's
NodePools, waits (bounded) for their NodeClaims to go, then deletes the zone's
NodeClass, so CloudFormation never deletes the subnet under running nodes.
Covers the label the drain selects on (kept equal to gco/local_zones.py), the
listing and deleting helpers' 404 handling, the wait and its timeout, and the
custom-resource responses, including the forced success on a failed Delete.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from gco.local_zones import LOCAL_ZONE_LABEL

ZONE = "us-west-2-lax-1a"


@pytest.fixture
def handler_module():
    """Import the kubectl-applier handler with mocked dependencies."""
    handler_path = str(Path(__file__).parent.parent / "lambda" / "kubectl-applier-simple")
    sys.path.insert(0, handler_path)
    try:
        sys.modules.pop("handler", None)
        import handler

        yield handler
    finally:
        sys.path.pop(0)
        sys.modules.pop("handler", None)


def _api_exception(handler: Any, status: int) -> Exception:
    return handler.ApiException(status=status, reason="test")


def _listing(*names: str) -> dict[str, Any]:
    return {"items": [{"metadata": {"name": name}} for name in names] + ["not-an-object"]}


def test_the_drain_label_is_the_one_the_stack_renders(handler_module) -> None:
    assert handler_module.LOCAL_ZONE_LABEL == LOCAL_ZONE_LABEL


class TestClusterObjects:
    def test_lists_matching_names_and_ignores_malformed_items(self, handler_module) -> None:
        api = MagicMock()
        api.list_cluster_custom_object.return_value = _listing("a", "b")
        assert handler_module._cluster_objects(api, "karpenter.sh", "nodepools", "x=y") == [
            "a",
            "b",
        ]
        api.list_cluster_custom_object.assert_called_once_with(
            "karpenter.sh", "v1", "nodepools", label_selector="x=y"
        )

    def test_a_missing_crd_lists_nothing_and_other_errors_raise(self, handler_module) -> None:
        api = MagicMock()
        api.list_cluster_custom_object.side_effect = _api_exception(handler_module, 404)
        assert handler_module._cluster_objects(api, "g", "p", "s") == []
        api.list_cluster_custom_object.side_effect = _api_exception(handler_module, 500)
        with pytest.raises(handler_module.ApiException):
            handler_module._cluster_objects(api, "g", "p", "s")

    def test_delete_ignores_objects_already_gone_and_raises_otherwise(self, handler_module) -> None:
        api = MagicMock()
        api.delete_cluster_custom_object.side_effect = [
            None,
            _api_exception(handler_module, 404),
        ]
        handler_module._delete_cluster_objects(api, "g", "p", ["a", "b"])
        assert api.delete_cluster_custom_object.call_count == 2
        api.delete_cluster_custom_object.side_effect = _api_exception(handler_module, 403)
        with pytest.raises(handler_module.ApiException):
            handler_module._delete_cluster_objects(api, "g", "p", ["c"])


class TestDrainLocalZone:
    @staticmethod
    def _drain(handler: Any, api: MagicMock, **kwargs: Any) -> dict[str, list[str]]:
        with (
            patch.object(handler, "configure_k8s_client") as configure,
            patch.object(handler.client, "CustomObjectsApi", return_value=api),
            patch.object(handler.time, "sleep") as sleep,
        ):
            result = handler.drain_local_zone("gco-us-west-2", "us-west-2", ZONE, **kwargs)
        configure.assert_called_once_with("gco-us-west-2", "us-west-2")
        result["_sleeps"] = [str(call.args[0]) for call in sleep.call_args_list]
        return result

    def test_deletes_pools_waits_for_their_claims_then_deletes_the_class(
        self, handler_module
    ) -> None:
        api = MagicMock()
        api.list_cluster_custom_object.side_effect = [
            _listing(f"local-zone-{ZONE}-cpu", f"local-zone-{ZONE}-gpu"),
            _listing("claim-1"),
            _listing(),
            _listing(f"local-zone-{ZONE}"),
        ]
        result = self._drain(handler_module, api, poll_seconds=5)
        assert result == {
            "NodePools": [f"local-zone-{ZONE}-cpu", f"local-zone-{ZONE}-gpu"],
            "NodeClasses": [f"local-zone-{ZONE}"],
            "RemainingNodeClaims": [],
            "_sleeps": ["5"],
        }
        selectors = [
            call.kwargs["label_selector"] for call in api.list_cluster_custom_object.call_args_list
        ]
        zone_selector = f"{LOCAL_ZONE_LABEL}={ZONE},app.kubernetes.io/part-of=gco"
        claims = f"karpenter.sh/nodepool in (local-zone-{ZONE}-cpu,local-zone-{ZONE}-gpu)"
        assert selectors == [zone_selector, claims, claims, zone_selector]
        deleted = [call.args[2:] for call in api.delete_cluster_custom_object.call_args_list]
        assert deleted == [
            ("nodepools", f"local-zone-{ZONE}-cpu"),
            ("nodepools", f"local-zone-{ZONE}-gpu"),
            ("nodeclasses", f"local-zone-{ZONE}"),
        ]

    def test_stops_waiting_at_the_timeout(self, handler_module) -> None:
        api = MagicMock()
        api.list_cluster_custom_object.side_effect = [
            _listing("pool"),
            _listing("claim-1"),
            _listing(),
        ]
        result = self._drain(handler_module, api, timeout_seconds=0)
        assert result["RemainingNodeClaims"] == ["claim-1"]
        assert result["_sleeps"] == []

    def test_a_zone_without_pools_skips_the_wait(self, handler_module) -> None:
        api = MagicMock()
        api.list_cluster_custom_object.side_effect = [_listing(), _listing()]
        result = self._drain(handler_module, api)
        assert result == {
            "NodePools": [],
            "NodeClasses": [],
            "RemainingNodeClaims": [],
            "_sleeps": [],
        }
        api.delete_cluster_custom_object.assert_not_called()


class TestDrainCustomResource:
    @staticmethod
    def _event(request_type: str) -> dict[str, Any]:
        return {
            "RequestType": request_type,
            "LogicalResourceId": "LocalZoneDrain",
            "StackId": "stack",
            "RequestId": "request",
            "ResponseURL": "https://example.invalid/response",
            "ResourceProperties": {
                "ClusterName": "gco-us-west-2",
                "Region": "us-west-2",
                "LocalZone": ZONE,
            },
        }

    def _invoke(self, handler: Any, request_type: str, drained: Any = None) -> MagicMock:
        with (
            patch.object(handler, "send_response") as send,
            patch.object(handler, "drain_local_zone", side_effect=drained) as drain,
            patch.object(handler, "apply_manifests") as apply,
        ):
            handler.lambda_handler(self._event(request_type), MagicMock())
        apply.assert_not_called()
        send.drain = drain
        return send

    @pytest.mark.parametrize("request_type", ["Create", "Update"])
    def test_create_and_update_do_nothing(self, handler_module, request_type: str) -> None:
        send = self._invoke(handler_module, request_type)
        send.drain.assert_not_called()
        assert send.call_args.args[2] == handler_module.SUCCESS
        assert send.call_args.args[3] == {"LocalZone": ZONE}

    def test_delete_drains_the_zone(self, handler_module) -> None:
        drained = {"NodePools": ["a", "b"], "NodeClasses": ["c"], "RemainingNodeClaims": []}
        send = self._invoke(handler_module, "Delete", drained=lambda *args: drained)
        send.drain.assert_called_once_with("gco-us-west-2", "us-west-2", ZONE)
        assert send.call_args.args[3] == {
            "LocalZone": ZONE,
            "NodePools": "a,b",
            "NodeClasses": "c",
            "RemainingNodeClaims": "",
        }

    def test_a_failed_delete_still_succeeds(self, handler_module) -> None:
        send = self._invoke(handler_module, "Delete", drained=RuntimeError("API unreachable"))
        assert send.call_args.args[2] == handler_module.SUCCESS
        assert send.call_args.args[3] == {"Status": "Forced success on delete"}

    def test_an_unknown_request_type_fails(self, handler_module) -> None:
        send = self._invoke(handler_module, "Replace")
        assert send.call_args.args[2] == handler_module.FAILED
        assert "Unsupported RequestType" in send.call_args.args[5]
