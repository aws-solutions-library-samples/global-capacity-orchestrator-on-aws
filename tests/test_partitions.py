"""Tests for gco/partitions.py and how a deployment's partition shapes its configuration.

Covers the partition and gap tables (every supported SDK partition, sources for
every gap, lookups that refuse an unknown feature), the cdk.json
``deployment_regions`` block each partition's synthesis uses, ``ConfigLoader``
turning tracing and mission memory off where the partition lacks what they need
(with a warning) and refusing every opt-in setting a gap rules out (with the
source in the message), the Session Manager warning, ``app.py``'s Lambda tracing
aspect, the CLI's ``--via-ssm`` refusal and guidance, and docs/PARTITIONS.md's
table, which must list exactly :data:`gco.partitions.GAPS`. The synthesized
templates are checked per partition by tests/test_partition_synthesis.py.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
import boto3
import pytest
from aws_cdk import assertions, aws_lambda

from gco import partitions
from gco.config.config_loader import ConfigLoader, ConfigValidationError
from gco.partitions import GAPS, PARTITIONS, describe_gap, gap_for, gaps_of, partition_of

ROOT = Path(__file__).resolve().parents[1]
CONTEXT = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]


def _loader(partition: str, **blocks: Any) -> ConfigLoader:
    """The shipped cdk.json deployed to ``partition``, each of ``blocks`` merged over its block."""
    context = {**CONTEXT, "deployment_regions": PARTITIONS[partition].deployment_regions()}
    for key, value in blocks.items():
        current = context.get(key)
        context[key] = {**current, **value} if isinstance(current, dict) else value
    return ConfigLoader.from_context(context)


class TestTables:
    def test_every_partition_is_one_the_sdk_knows_with_its_own_regions(self) -> None:
        session = boto3.Session()
        assert set(PARTITIONS) == {"aws", "aws-cn", "aws-us-gov", "aws-eusc"}
        assert set(PARTITIONS) <= set(session.get_available_partitions())
        for name, partition in PARTITIONS.items():
            assert partition.name == name
            assert partition.regions
            assert {partition_of(region) for region in partition.regions} == {name}
            assert partition.guide.startswith("https://") or name == "aws"

    def test_deployment_regions_put_the_control_plane_first(self) -> None:
        assert PARTITIONS["aws"].deployment_regions() == {
            "global": "us-east-2",
            "api_gateway": "us-east-2",
            "monitoring": "us-east-2",
            "regional": ["us-east-1"],
        }
        assert PARTITIONS["aws-eusc"].deployment_regions()["regional"] == ["eusc-de-east-1"]

    def test_every_gap_has_a_source_for_each_partition_it_names(self) -> None:
        features = [gap.feature for gap in GAPS]
        assert len(features) == len(set(features))
        for gap in GAPS:
            assert gap.partitions and gap.partitions <= set(PARTITIONS) - {"aws"}
            assert all(url.startswith("https://") for url in gap.sources.values())
            assert gap.lacking[0].islower() or gap.lacking[0].isupper()
            assert gap.effect.endswith(".")

    def test_lookups(self) -> None:
        assert gap_for("aws", "lambda_xray") is None
        lambda_xray = gap_for("aws-eusc", "lambda_xray")
        assert lambda_xray is not None and lambda_xray.feature == "lambda_xray"
        assert gaps_of("aws") == ()
        assert [gap.feature for gap in gaps_of("aws-us-gov")] == [
            "global_accelerator",
            "transaction_search",
            "aurora_scale_to_zero",
        ]
        with pytest.raises(KeyError):
            gap_for("aws-eusc", "no_such_feature")
        assert describe_gap(lambda_xray, "aws-eusc") == (
            "the AWS European Sovereign Cloud does not offer X-Ray tracing of Lambda functions "
            "(https://docs.aws.eu/esc/latest/userguide/lambda.html)"
        )

    def test_a_region_names_its_partition(self) -> None:
        assert partition_of("eusc-de-east-1") == "aws-eusc"
        assert partition_of("cn-north-1") == "aws-cn"
        with patch.object(boto3, "Session", side_effect=RuntimeError("no metadata")):
            assert partition_of("us-east-1") is None


class TestDefaultsTurnedOff:
    def test_the_commercial_partition_keeps_every_default(self) -> None:
        loader = _loader("aws")
        assert loader.get_tracing_config()["enabled"] is True
        assert loader.get_transaction_search_enabled() is True
        assert loader.get_mission_memory_enabled() is True
        assert loader.supports_global_accelerator() is True
        assert loader.partition_gap("lambda_xray") is None
        assert loader.warnings == []

    @pytest.mark.parametrize("partition", ["aws-us-gov", "aws-eusc"])
    def test_tracing_is_off_without_transaction_search(self, partition: str) -> None:
        loader = _loader(partition)
        tracing = loader.get_tracing_config()
        assert (tracing["enabled"], tracing["enable_transaction_search"]) == (False, False)
        assert tracing["sample_ratio"] == CONTEXT["tracing"]["sample_ratio"]
        assert loader.get_transaction_search_enabled() is False
        (warning,) = [w for w in loader.warnings if w.startswith("tracing")]
        assert "does not offer CloudWatch Transaction Search" in warning
        assert PARTITIONS[partition].title in warning

    @pytest.mark.parametrize(
        ("partition", "lacking"),
        [("aws-eusc", "DynamoDB vector indexes"), ("aws-cn", "Amazon Bedrock")],
    )
    def test_mission_memory_is_off_without_vector_indexes_or_bedrock(
        self, partition: str, lacking: str
    ) -> None:
        loader = _loader(partition)
        assert loader.get_mission_memory_enabled() is False
        assert loader.get_mission_memory_config()["top_k"] == CONTEXT["mission_memory"]["top_k"]
        (warning,) = [w for w in loader.warnings if w.startswith("mission_memory")]
        assert f"does not offer {lacking}" in warning

    def test_nothing_warns_when_cdk_json_already_turns_it_off(self) -> None:
        loader = _loader(
            "aws-eusc",
            tracing={"enabled": False},
            mission_memory={"enabled": False},
            eks_cluster={
                "endpoint_access": "PUBLIC_AND_PRIVATE",
                "public_access_cidrs": ["203.0.113.0/24"],
            },
        )
        assert loader.warnings == []

    def test_a_private_endpoint_warns_without_session_manager(self) -> None:
        (warning,) = [w for w in _loader("aws-eusc").warnings if w.startswith("eks_cluster")]
        assert "does not offer Systems Manager Session Manager" in warning
        assert "PUBLIC_AND_PRIVATE" in warning
        assert not [w for w in _loader("aws-us-gov").warnings if w.startswith("eks_cluster")]


_PCS_EXISTING = {
    "enabled": True,
    "mode": "existing",
    "cluster_id": "pcs_0123456789abcdef",
    "endpoint_cidr": "10.42.0.0/16",
    "identity": {"name": "hpc", "uid": 2000, "gid": 2000, "dir": "/shared/hpc"},
}


class TestRefusals:
    @pytest.mark.parametrize(
        ("partition", "blocks", "message"),
        [
            ("aws-eusc", {"valkey": {"enabled": True}}, "valkey.enabled is true, but"),
            (
                "aws-us-gov",
                {"aurora_pgvector": {"enabled": True, "min_acu": 0}},
                "aurora_pgvector.min_acu is 0, but",
            ),
            (
                "aws-cn",
                {"analytics_environment": {"enabled": True}},
                "analytics_environment.enabled is true, but AWS China does not offer Amazon "
                "Cognito user pools",
            ),
            (
                "aws-eusc",
                {"analytics_environment": {"enabled": True}},
                "does not offer PrivateLink endpoints for Amazon ECR",
            ),
            ("aws-eusc", {"vector_store": {"enabled": True}}, "vector_store.enabled is true, but"),
            ("aws-cn", {"vector_store": {"enabled": True}}, "does not offer Amazon Bedrock"),
            (
                "aws-cn",
                {"fsx_lustre": {"enabled": True, "deployment_type": "SCRATCH_1"}},
                "fsx_lustre deploys SCRATCH_1 in cn-north-1, but",
            ),
            ("aws-eusc", {"pcs": _PCS_EXISTING}, "pcs is enabled in eusc-de-east-1, but"),
            (
                "aws-eusc",
                {"vpc_endpoints": {"interface": ["sts", "ecr.dkr"]}},
                "vpc_endpoints.interface lists ecr.dkr, but",
            ),
            ("aws-eusc", {"vpc_endpoints": {"interface": ["sqs"]}}, "Amazon SQS"),
            (
                "aws-cn",
                {"vpc_endpoints": {"interface": ["bedrock-runtime"]}},
                "does not offer Amazon Bedrock",
            ),
        ],
    )
    def test_an_opt_in_the_partition_lacks_is_refused_with_its_source(
        self, partition: str, blocks: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(ConfigValidationError) as raised:
            _loader(partition, **blocks)
        text = str(raised.value)
        assert message in text
        assert re.search(r"\(https://[^)]+\)", text), text
        assert text.endswith("(see docs/PARTITIONS.md)")

    @pytest.mark.parametrize(
        ("partition", "blocks"),
        [
            ("aws-us-gov", {"aurora_pgvector": {"enabled": True, "min_acu": 0.5}}),
            ("aws-us-gov", {"vector_store": {"enabled": True}}),
            ("aws-us-gov", {"pcs": _PCS_EXISTING}),
            ("aws-cn", {"fsx_lustre": {"enabled": True, "deployment_type": "PERSISTENT_2"}}),
            ("aws-cn", {"valkey": {"enabled": True}}),
            ("aws-eusc", {"vpc_endpoints": {"interface": ["sts", "logs"]}}),
            ("aws-eusc", {"aurora_pgvector": {"enabled": True, "min_acu": 0}}),
            ("aws", {"fsx_lustre": {"enabled": True}, "valkey": {"enabled": True}}),
        ],
    )
    def test_what_the_partition_offers_is_accepted(
        self, partition: str, blocks: dict[str, Any]
    ) -> None:
        _loader(partition, **blocks)

    def test_a_scratch_file_system_in_one_regions_overlay_is_refused_by_region(self) -> None:
        with pytest.raises(ConfigValidationError, match="SCRATCH_2 in cn-north-1"):
            _loader("aws-cn", fsx_lustre_regions={"cn-north-1": {"enabled": True}})


class TestLambdaTracingAspect:
    def test_without_lambda_xray_functions_pass_through_with_an_acknowledgment(self) -> None:
        import app as app_module

        stack = cdk.Stack(cdk.App(), "s")
        function = aws_lambda.CfnFunction(
            stack, "Fn", code={"zip_file": "pass"}, role="arn:aws:iam::123456789012:role/r"
        )
        app_module.LambdaTracingAspect("the partition does not offer it (https://x)").visit(
            function
        )
        assertions.Template.from_stack(stack).has_resource_properties(
            "AWS::Lambda::Function", {"TracingConfig": {"Mode": "PassThrough"}}
        )
        (entry,) = [
            m.data
            for m in function.node.metadata
            if "Serverless-LambdaTracing" in json.dumps(m.data)
        ]
        assert "PassThrough" in entry["Serverless-LambdaTracing"]
        assert entry["Serverless-LambdaTracing"].startswith("the partition does not offer it")

    @pytest.mark.parametrize(("partition", "reason"), [("aws", None), ("aws-eusc", "lambda.html")])
    def test_the_app_aspect_follows_the_partition(self, partition: str, reason: str | None) -> None:
        import app as app_module

        app = cdk.App()
        app_module.add_app_aspects(app, _loader(partition))
        (aspect,) = [
            applied
            for applied in cdk.Aspects.of(app).all
            if isinstance(applied, app_module.LambdaTracingAspect)
        ]
        passthrough_reason = aspect.passthrough_reason
        if reason is None:
            assert passthrough_reason is None
        else:
            assert passthrough_reason.endswith(f"/{reason})")


class TestViaSsm:
    def test_guidance_without_session_manager_drops_the_tunnel(self) -> None:
        from cli import cluster_tunnel

        guidance = cluster_tunnel.private_endpoint_guidance("gco-eusc-de-east-1", "eusc-de-east-1")
        assert "--via-ssm cannot tunnel to it" in guidance
        assert "re-run with `--via-ssm" not in guidance
        assert "VPN or AWS Direct Connect" in guidance
        commercial = cluster_tunnel.private_endpoint_guidance("gco-us-east-1", "us-east-1")
        assert "re-run with `--via-ssm auto`" in commercial
        assert cluster_tunnel.session_manager_gap("us-east-1") is None
        with patch.object(cluster_tunnel, "partition_of", return_value=None):
            assert cluster_tunnel.session_manager_gap("xx-unknown-1") is None

    def test_via_ssm_is_refused_before_anything_is_provisioned(self) -> None:
        from cli import cluster_tunnel

        formatter = MagicMock()
        with (
            patch.object(cluster_tunnel, "resolve_tunnel_plan") as plan,
            patch.object(cluster_tunnel, "provision_bastion") as provision,
            pytest.raises(RuntimeError, match="opens a Session Manager tunnel, but the AWS"),
            cluster_tunnel.open_api_server_tunnel(
                formatter, cluster="gco-eusc-de-east-1", region="eusc-de-east-1", via_ssm="auto"
            ),
        ):
            pass  # pragma: no cover - the context manager raises on entry
        plan.assert_not_called()
        provision.assert_not_called()

    def test_the_harness_fallback_routes_as_if_via_ssm_was_not_given(self) -> None:
        from cli import cluster_tunnel

        formatter = MagicMock()
        public = cluster_tunnel.TunnelPlan(
            cluster="gco-eusc-de-east-1",
            region="eusc-de-east-1",
            endpoint="https://example.eks.eusc-de-east-1.amazonaws.eu",
            public=True,
            private=True,
            local_port=8443,
        )
        with (
            patch.object(cluster_tunnel, "resolve_tunnel_plan", return_value=public),
            patch.object(cluster_tunnel, "provision_bastion") as provision,
            cluster_tunnel.open_api_server_tunnel(
                formatter,
                cluster="gco-eusc-de-east-1",
                region="eusc-de-east-1",
                via_ssm="auto",
                allow_public_fallback=True,
            ) as session,
        ):
            assert session.route == cluster_tunnel.ROUTE_DIRECT
        provision.assert_not_called()
        assert "Ignoring --via-ssm auto" in formatter.print_warning.call_args_list[0].args[0]


class TestDocs:
    def test_the_partitions_doc_lists_exactly_the_gaps(self) -> None:
        """Each row of docs/PARTITIONS.md's gap table is one gap: its id and its partitions."""
        text = (ROOT / "docs" / "PARTITIONS.md").read_text(encoding="utf-8")
        table = text.split("## Gaps by partition", 1)[1].split("\n## ", 1)[0]
        rows: dict[str, set[str]] = {}
        for line in table.splitlines():
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if len(cells) < 3 or not cells[0].startswith("`"):
                continue
            rows[cells[0].strip("`")] = set(re.findall(r"`(aws-[a-z-]+)`", cells[1]))
        assert rows == {gap.feature: set(gap.partitions) for gap in GAPS}
        for gap in GAPS:
            for url in gap.sources.values():
                assert url in text, f"docs/PARTITIONS.md does not link {url} ({gap.feature})"

    def test_the_doc_names_every_partition_and_its_guide(self) -> None:
        text = (ROOT / "docs" / "PARTITIONS.md").read_text(encoding="utf-8")
        for partition in PARTITIONS.values():
            assert f"`{partition.name}`" in text
            assert partition.guide in text
        assert "unit:cdk:partitions" in text
        assert partitions.__doc__ is not None and "docs/PARTITIONS.md" in partitions.__doc__
