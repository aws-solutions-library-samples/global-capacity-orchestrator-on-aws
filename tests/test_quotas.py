"""`cli/quotas.py`: the EC2 and Bedrock quotas GCO uses, read and raised against an in-memory AWS.

The EC2 catalog is held to the NodePool manifests (every instance family a
GCO pool launches has an alias whose pools include that pool), instance types
map to their class's quota, and Bedrock model ids to the names Service Quotas
gives their tokens-per-minute quotas. :class:`cli.quotas.QuotaService` runs
against ``tests/_quotas_fakes.py``: the reads (applied value, AWS's default,
usage, open requests), the per-Region listing cache, the plan of an increase
(ready, already sufficient, not adjustable, an open request, not found,
failed), the submission and each refusal's advice, and the request history.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError

from cli import quotas
from cli.quotas import (
    BEDROCK,
    EC2,
    INSTANCE_QUOTAS,
    INSTANCE_QUOTAS_BY_ALIAS,
    BedrockUse,
    QuotaError,
    QuotaRequest,
    QuotaService,
    QuotaTarget,
)
from tests._aws import client_error
from tests._quotas_fakes import (
    GPT,
    GPT_QUOTA,
    KIMI,
    KIMI_QUOTA,
    OPUS,
    TITAN,
    FakeQuotaAws,
    add_bedrock_quotas,
    add_instance_quotas,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = REPO_ROOT / "lambda" / "kubectl-applier-simple" / "manifests"

#: EKS Auto Mode's own NodePools, which have no manifest in the repo.
_AUTO_MODE_POOLS = {"system", "general-purpose"}


def _ec2_aws(region: str = "us-east-1") -> FakeQuotaAws:
    """Every EC2 quota of the catalog in ``region``: applied 64, AWS's default 0."""
    aws = FakeQuotaAws()
    add_instance_quotas(aws, region)
    return aws


def _bedrock_aws(region: str = "us-east-1") -> FakeQuotaAws:
    """Opus and GPT applied, Kimi K3 at AWS's default only, Titan fixed."""
    aws = FakeQuotaAws()
    add_bedrock_quotas(aws, region)
    return aws


def _node_pool_families() -> dict[str, list[str]]:
    """Each NodePool manifest's name -> the instance families (or categories) it launches."""
    pools: dict[str, list[str]] = {}
    for path in sorted(MANIFESTS.glob("4*-nodepool-*.yaml")):
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not document or document.get("kind") != "NodePool":
                continue
            requirements = document["spec"]["template"]["spec"]["requirements"]
            values: list[str] = []
            for requirement in requirements:
                if requirement["key"] == "eks.amazonaws.com/instance-family":
                    values += requirement["values"]
                elif requirement["key"] == "eks.amazonaws.com/instance-category":
                    values += [f"{category}7" for category in requirement["values"]]
            pools[document["metadata"]["name"]] = values
    return pools


class TestInstanceQuotaCatalog:
    """The EC2 quotas GCO's NodePools draw on, and the quota an instance type counts against."""

    def test_each_class_has_an_on_demand_and_a_spot_quota(self) -> None:
        aliases = [quota.alias for quota in INSTANCE_QUOTAS]
        assert aliases == [
            "p",
            "p-spot",
            "g",
            "g-spot",
            "trn",
            "trn-spot",
            "inf",
            "inf-spot",
            "standard",
            "standard-spot",
        ]
        assert len({quota.quota_code for quota in INSTANCE_QUOTAS}) == len(INSTANCE_QUOTAS)
        for quota in INSTANCE_QUOTAS:
            assert quota.spot is quota.alias.endswith("-spot")
            assert ("Spot" in quota.quota_name) is quota.spot
            assert INSTANCE_QUOTAS_BY_ALIAS[quota.alias] is quota

    def test_every_family_a_node_pool_launches_has_an_alias_naming_that_pool(self) -> None:
        pools = _node_pool_families()
        assert {"gpu-x86-pool", "gpu-efa-pool", "neuron-pool", "cpu-general-pool"} <= set(pools)
        for pool, families in pools.items():
            assert families, pool
            for family in families:
                for spot in (False, True):
                    quota = quotas.instance_quota_for_type(f"{family}.xlarge", spot=spot)
                    assert pool in quota.node_pools, (pool, family, quota.alias)

    def test_the_cli_reference_lists_the_catalog(self) -> None:
        """docs/CLI.md's alias table has each quota's alias, name, code and NodePools, in order."""
        lines = (REPO_ROOT / "docs" / "CLI.md").read_text(encoding="utf-8").splitlines()
        start = lines.index("| Alias | Quota | Code | NodePools |")
        rows = []
        for line in lines[start + 2 :]:
            if not line.startswith("|"):
                break
            rows.append([cell.strip() for cell in line.strip("|").split("|")])
        assert rows == [
            [
                f"`{quota.alias}`",
                quota.quota_name,
                f"`{quota.quota_code}`",
                ", ".join(f"`{pool}`" for pool in quota.node_pools),
            ]
            for quota in INSTANCE_QUOTAS
        ]

    def test_every_pool_the_catalog_names_exists(self) -> None:
        named = {pool for quota in INSTANCE_QUOTAS for pool in quota.node_pools}
        assert named == set(_node_pool_families()) | _AUTO_MODE_POOLS

    @pytest.mark.parametrize(
        ("instance_type", "alias"),
        [
            ("p5.48xlarge", "p"),
            ("P4D.24XLARGE", "p"),
            ("p6-b200.48xlarge", "p"),
            ("p6e-gb200.36xlarge", "p"),
            ("g6e.12xlarge", "g"),
            ("g5g.xlarge", "g"),
            ("gr6.4xlarge", "g"),
            ("vt1.3xlarge", "g"),
            ("trn2.48xlarge", "trn"),
            ("trn1n.32xlarge", "trn"),
            ("inf2.xlarge", "inf"),
            (" m7i.large ", "standard"),
            ("m7i-flex.large", "standard"),
            ("c7gn.xlarge", "standard"),
            ("im4gn.large", "standard"),
            ("is4gen.xlarge", "standard"),
            ("i4i.large", "standard"),
            ("r8g.large", "standard"),
            ("t4g.nano", "standard"),
            ("z1d.large", "standard"),
            ("d3en.xlarge", "standard"),
            ("h1.2xlarge", "standard"),
            ("a1.medium", "standard"),
        ],
    )
    def test_an_instance_type_counts_against_its_class(
        self, instance_type: str, alias: str
    ) -> None:
        assert quotas.instance_quota_for_type(instance_type).alias == alias
        assert quotas.instance_quota_for_type(instance_type, spot=True).alias == f"{alias}-spot"

    @pytest.mark.parametrize(
        "instance_type",
        [
            "x2idn.16xlarge",
            "dl1.24xlarge",
            "mac2.metal",
            "u-6tb1.metal",
            "f2.6xlarge",
            "hpc7g.4xlarge",
        ],
    )
    def test_a_class_no_node_pool_launches_is_refused(self, instance_type: str) -> None:
        with pytest.raises(QuotaError, match="--service-code ec2"):
            quotas.instance_quota_for_type(instance_type)


class TestBedrockQuotaNames:
    """The tokens-per-minute quota a Bedrock model id names, by how the model is called."""

    @pytest.mark.parametrize(
        ("model_id", "base", "prefix"),
        [
            (OPUS, "anthropic.claude-opus-5-5", "Global cross-region model inference"),
            (
                "us.anthropic.claude-opus-5-5",
                "anthropic.claude-opus-5-5",
                "Cross-region model inference",
            ),
            ("eu.amazon.nova-pro-v1:0", "amazon.nova-pro-v1:0", "Cross-region model inference"),
            ("us-gov.anthropic.claude-x", "anthropic.claude-x", "Cross-region model inference"),
            ("apac.moonshotai.kimi-k3", "moonshotai.kimi-k3", "Cross-region model inference"),
            (TITAN, TITAN, "On-demand model inference"),
        ],
    )
    def test_the_call_scope_comes_from_the_profile_prefix(
        self, model_id: str, base: str, prefix: str
    ) -> None:
        assert quotas.bedrock_call_scope(model_id) == (base, prefix)

    def test_an_arn_is_refused(self) -> None:
        with pytest.raises(QuotaError, match="is an ARN"):
            quotas.bedrock_call_scope("arn:aws:bedrock:us-east-1:123456789012:inference-profile/x")

    def test_names_with_and_without_the_provider_are_candidates(self) -> None:
        assert quotas.bedrock_quota_names("On-demand model inference", "OpenAI", "GPT-6.2 Sol") == (
            "On-demand model inference tokens per minute for OpenAI GPT-6.2 Sol",
            "On-demand model inference tokens per minute for GPT-6.2 Sol",
        )

    def test_a_missing_provider_name_gives_one_candidate(self) -> None:
        assert quotas.bedrock_quota_names("P", "", " Kimi K3 ") == (
            "P tokens per minute for Kimi K3",
        )

    @pytest.mark.parametrize(
        ("value", "expected"),
        [(OPUS, True), (TITAN, True), ("g", False), ("L-DB2E81BA", False), ("arn:aws:x.y", False)],
    )
    def test_model_ids_are_dotted(self, value: str, expected: bool) -> None:
        assert quotas.is_bedrock_model_id(value) is expected


class TestConfiguredBedrockUses:
    """The model each Bedrock feature calls by default, and the Region it calls from."""

    @pytest.fixture(autouse=True)
    def _no_region_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", quotas.MISSION_BEDROCK_REGION_ENV):
            monkeypatch.delenv(name, raising=False)

    def test_the_models_are_the_cdk_json_defaults(self) -> None:
        from gco import bedrock

        uses = {use.feature: use for use in quotas.configured_bedrock_uses("eu-central-1")}
        assert uses["Mission"].model_id == bedrock.get_default_mission_model_id()
        assert uses["Mission memory"].model_id == bedrock.get_default_embedding_model_id()
        assert uses["capacity advisor"].model_id == bedrock.get_default_capacity_advisor_model_id()
        assert (
            uses["autopilot (Claude Code)"].model_id == bedrock.get_default_claude_code_model_id()
        )
        assert uses["autopilot (Codex)"].model_id == bedrock.get_default_codex_model_id()
        assert uses["autopilot (OpenCode)"].model_id == bedrock.get_default_opencode_model_id()

    def test_with_no_region_set_each_feature_uses_its_default(self) -> None:
        regions = {
            use.feature: use.region for use in quotas.configured_bedrock_uses("eu-central-1")
        }
        assert regions == {
            "Mission": "us-east-1",
            "Mission memory": "eu-central-1",
            "capacity advisor": "eu-central-1",
            "autopilot (Claude Code)": "eu-central-1",
            "autopilot (Codex)": "eu-central-1",
            "autopilot (OpenCode)": "eu-central-1",
        }

    def test_the_environment_moves_each_feature(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(quotas.MISSION_BEDROCK_REGION_ENV, "us-west-2")
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
        regions = {
            use.feature: use.region for use in quotas.configured_bedrock_uses("eu-central-1")
        }
        # The SDK reads AWS_DEFAULT_REGION; the advisor and autopilot prefer AWS_REGION.
        assert regions["Mission"] == "us-west-2"
        assert regions["Mission memory"] == "ap-south-1"
        assert regions["capacity advisor"] == regions["autopilot (Codex)"] == "eu-west-1"

    def test_the_mission_region_matches_mission_sampling(self) -> None:
        import gco_mcp.mission.sampling as sampling

        assert quotas.MISSION_BEDROCK_REGION == sampling.DEFAULT_BEDROCK_REGION
        assert quotas.MISSION_BEDROCK_REGION_ENV == sampling.ENV_BEDROCK_REGION

    def test_the_call_region_prefers_aws_region(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert quotas.bedrock_call_region("eu-central-1") == "eu-central-1"
        monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
        assert quotas.bedrock_call_region("eu-central-1") == "ap-south-1"
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        assert quotas.bedrock_call_region("eu-central-1") == "eu-west-1"

    def test_uses_group_by_the_region_they_call_from(self) -> None:
        uses = [
            BedrockUse("Mission", OPUS, "us-east-1"),
            BedrockUse("capacity advisor", OPUS, "us-east-1"),
            BedrockUse("Mission memory", TITAN, "us-east-2"),
        ]
        assert quotas.bedrock_models_by_region(uses) == {
            "us-east-1": {OPUS: ["Mission", "capacity advisor"]},
            "us-east-2": {TITAN: ["Mission memory"]},
        }
        assert quotas.bedrock_models_by_region(uses, ["eu-west-1"]) == {
            "eu-west-1": {OPUS: ["Mission", "capacity advisor"], TITAN: ["Mission memory"]},
        }


class TestResolveTarget:
    """What ``gco quotas request`` was asked to raise."""

    def test_an_alias_names_its_ec2_quota(self) -> None:
        assert quotas.resolve_target(" G-Spot ") == QuotaTarget(EC2, "L-3819A6DF", label="g-spot")
        assert quotas.resolve_target("p", service_code="ec2").quota_code == "L-417A185B"

    def test_an_instance_type_names_its_class_quota(self) -> None:
        assert quotas.resolve_target(None, instance_type="p5.48xlarge") == QuotaTarget(
            EC2, "L-417A185B", label="p"
        )
        assert quotas.resolve_target(None, instance_type="g6e.xlarge", spot=True).label == "g-spot"

    def test_a_model_id_is_looked_up_per_region(self) -> None:
        assert quotas.resolve_target(KIMI) == QuotaTarget(BEDROCK, model_id=KIMI, label=KIMI)
        assert quotas.resolve_target(KIMI, service_code="bedrock").model_id == KIMI

    def test_a_quota_code_needs_its_service_code(self) -> None:
        assert quotas.resolve_target("L-0263D0A3", service_code="ec2") == QuotaTarget(
            EC2, "L-0263D0A3", label="L-0263D0A3"
        )
        with pytest.raises(QuotaError, match="is not a quota GCO knows: use one of p, p-spot"):
            quotas.resolve_target("L-0263D0A3")

    @pytest.mark.parametrize(
        ("quota", "options", "message"),
        [
            ("g", {"instance_type": "g5.xlarge"}, "not both"),
            (None, {"service_code": "ec2", "instance_type": "g5.xlarge"}, "not both"),
            ("g", {"spot": True}, "--spot goes with --instance-type"),
            (None, {}, "name the quota to raise"),
            ("g", {"service_code": "eks"}, "is an EC2 quota alias"),
            (KIMI, {"service_code": "ec2"}, "is a Bedrock model id"),
            ("L-1", {"service_code": "e c2"}, "is not a Service Quotas service code"),
            ("L 1", {"service_code": "ec2"}, "is not a Service Quotas quota code"),
        ],
    )
    def test_conflicting_or_malformed_names_are_refused(
        self, quota: str | None, options: dict[str, Any], message: str
    ) -> None:
        with pytest.raises(QuotaError, match=message):
            quotas.resolve_target(quota, **options)


class TestInstanceQuotaReads:
    """``QuotaService.instance_quotas``: ten quotas read by code, with usage and open requests."""

    def test_each_quota_has_its_value_default_usage_and_pools(self) -> None:
        aws = _ec2_aws()
        aws.usage[("us-east-1", "G/OnDemand")] = 48.0
        rows = QuotaService(aws.factory).instance_quotas("us-east-1")
        assert [row.alias for row in rows] == [quota.alias for quota in INSTANCE_QUOTAS]
        g = next(row for row in rows if row.alias == "g")
        assert (g.value, g.default_value, g.in_use, g.unit, g.adjustable) == (
            64.0,
            0.0,
            48.0,
            "vCPUs",
            True,
        )
        assert g.used_by == list(INSTANCE_QUOTAS_BY_ALIAS["g"].node_pools)
        assert next(row for row in rows if row.alias == "p").in_use is None
        # Read by code, and all ten usage figures in one CloudWatch call.
        assert "ListServiceQuotas" not in aws.operations()
        assert aws.operations().count("GetMetricData") == 1

    def test_a_quota_never_changed_reads_as_aws_default(self) -> None:
        aws = _ec2_aws()
        del aws.applied[("us-east-1", EC2, "L-417A185B")]
        p = QuotaService(aws.factory).instance_quotas("us-east-1")[0]
        assert (p.alias, p.value, p.default_value) == ("p", 0.0, 0.0)

    def test_a_quota_the_region_lacks_is_an_error_row(self) -> None:
        aws = _ec2_aws()
        del aws.applied[("us-east-1", EC2, "L-2C3B7624")]
        del aws.defaults[("us-east-1", EC2, "L-2C3B7624")]
        trn = QuotaService(aws.factory).instance_quotas("us-east-1")[4]
        assert trn.alias == "trn"
        assert trn.value is None
        assert trn.error == "Service Quotas has no L-2C3B7624 in us-east-1"

    def test_an_applied_quota_without_a_default_has_no_default_value(self) -> None:
        aws = _ec2_aws()
        del aws.defaults[("us-east-1", EC2, "L-417A185B")]
        p = QuotaService(aws.factory).instance_quotas("us-east-1")[0]
        assert (p.value, p.default_value) == (64.0, None)

    def test_the_newest_undecided_request_is_the_open_one(self) -> None:
        aws = _ec2_aws()
        aws.add_request("us-east-1", EC2, "L-DB2E81BA", 128, "PENDING", hours_ago=5)
        newest = aws.add_request(
            "us-east-1", EC2, "L-DB2E81BA", 256, "CASE_OPENED", hours_ago=1, case_id="1234"
        )
        aws.add_request("us-east-1", EC2, "L-417A185B", 512, "APPROVED")
        rows = {row.alias: row for row in QuotaService(aws.factory).instance_quotas("us-east-1")}
        assert rows["g"].open_request == {
            "id": newest,
            "status": "CASE_OPENED",
            "desired_value": 256,
            "case_id": "1234",
            "created": aws.requests["us-east-1"][1]["Created"],
        }
        assert rows["p"].open_request is None

    def test_usage_it_cannot_read_leaves_the_quotas(self) -> None:
        aws = _ec2_aws()
        aws.fail("GetMetricData", "AccessDenied")
        rows = QuotaService(aws.factory).instance_quotas("us-east-1")
        assert [row.value for row in rows] == [64.0] * 10
        assert {row.in_use for row in rows} == {None}

    def test_quotas_without_a_usage_metric_skip_cloudwatch(self) -> None:
        aws = _ec2_aws()
        for record in [*aws.applied.values(), *aws.defaults.values()]:
            record.pop("UsageMetric")
        QuotaService(aws.factory).instance_quotas("us-east-1")
        assert "GetMetricData" not in aws.operations()

    @pytest.mark.parametrize("operation", ["GetServiceQuota", "GetAWSDefaultServiceQuota"])
    def test_a_read_that_fails_otherwise_raises(self, operation: str) -> None:
        aws = _ec2_aws()
        aws.fail(operation, "AccessDeniedException")
        with pytest.raises(ClientError):
            QuotaService(aws.factory).instance_quotas("us-east-1")


class TestBedrockQuotaReads:
    """``QuotaService.bedrock_quotas``: each model's quota found by name, the listing read once."""

    MODELS = {
        OPUS: ["Mission", "capacity advisor"],
        GPT: ["autopilot (Codex)"],
        KIMI: ["autopilot (OpenCode)"],
        TITAN: ["Mission memory"],
    }

    def test_each_model_has_its_quota(self) -> None:
        aws = _bedrock_aws()
        aws.add_request("us-east-1", BEDROCK, "L-KIMI", 20_000_000, "PENDING")
        rows = {
            row.alias: row
            for row in QuotaService(aws.factory).bedrock_quotas("us-east-1", self.MODELS)
        }
        assert (rows[OPUS].quota_code, rows[OPUS].value, rows[OPUS].used_by) == (
            "L-OPUS",
            30_000_000.0,
            ["Mission", "capacity advisor"],
        )
        # OpenAI's quotas name the model alone.
        assert rows[GPT].quota_name == GPT_QUOTA
        # A quota with no applied value comes from AWS's defaults.
        assert (rows[KIMI].value, rows[KIMI].default_value) == (10_000_000.0, 10_000_000.0)
        assert rows[KIMI].open_request is not None
        assert rows[KIMI].open_request["desired_value"] == 20_000_000
        assert rows[TITAN].adjustable is False
        assert {row.unit for row in rows.values()} == {"tokens/min"}

    def test_the_listings_are_read_once_per_region(self) -> None:
        aws = _bedrock_aws()
        service = QuotaService(aws.factory)
        service.bedrock_quotas("us-east-1", self.MODELS)
        service.bedrock_model_quota(KIMI, "us-east-1")
        assert aws.operations().count("ListServiceQuotas") == 1
        assert aws.operations().count("ListAWSDefaultServiceQuotas") == 1
        # Model names are cached too: one lookup per model.
        assert aws.operations().count("GetFoundationModel") == 4

    def test_a_model_bedrock_cannot_describe_is_an_error_row(self) -> None:
        aws = _bedrock_aws()
        [row] = QuotaService(aws.factory).bedrock_quotas("us-east-1", {"acme.model-1": ["x"]})
        assert row.alias == "acme.model-1"
        assert row.value is None
        assert "Bedrock could not describe acme.model-1 in us-east-1" in str(row.error)

    def test_a_model_with_no_quota_by_that_name_points_at_search(self) -> None:
        aws = _bedrock_aws()
        aws.models["acme.model-1"] = ("Acme", "Model One")
        [row] = QuotaService(aws.factory).bedrock_quotas("us-east-1", {"us.acme.model-1": ["x"]})
        assert row.error == (
            "Service Quotas has no 'Cross-region model inference tokens per minute' quota for "
            'Acme Model One in us-east-1; find it with: gco quotas search bedrock "Model One" '
            "-r us-east-1"
        )


class TestSearchAndHistory:
    """``QuotaService.search`` and ``QuotaService.history``."""

    def test_search_matches_names_across_applied_and_default_quotas(self) -> None:
        aws = _bedrock_aws()
        rows = QuotaService(aws.factory).search(BEDROCK, "GLOBAL CROSS-REGION", "us-east-1")
        assert [row.quota_code for row in rows] == ["L-OPUS", "L-GPT", "L-KIMI"]
        kimi = rows[2]
        assert (kimi.value, kimi.default_value, kimi.unit) == (
            10_000_000.0,
            10_000_000.0,
            "tokens/min",
        )

    def test_search_reports_each_quota_s_unit(self) -> None:
        aws = _ec2_aws()
        aws.add_quota("us-east-1", EC2, "L-0263D0A3", "EC2-VPC Elastic IPs", 5, default=5)
        aws.add_quota("us-east-1", EC2, "L-GB", "Storage for gp3 volumes, in TiB", 50, default=50)
        aws.applied[("us-east-1", EC2, "L-GB")]["Unit"] = "Tebibytes"
        units = {
            row.quota_code: row.unit
            for row in QuotaService(aws.factory).search(EC2, "", "us-east-1")
        }
        assert units["L-0263D0A3"] == ""
        assert units["L-GB"] == "Tebibytes"
        assert units["L-DB2E81BA"] == "vCPUs"

    def test_search_finds_a_quota_only_aws_defaults_list(self) -> None:
        aws = FakeQuotaAws()
        aws.add_quota("us-east-1", "eks", "L-1194D53C", "Clusters", None, default=100)
        [row] = QuotaService(aws.factory).search("eks", "cluster", "us-east-1")
        assert (row.value, row.default_value) == (100.0, 100.0)

    def test_history_is_newest_first_and_filtered(self) -> None:
        aws = FakeQuotaAws()
        old = aws.add_request(
            "us-east-1", EC2, "L-DB2E81BA", 128, "APPROVED", hours_ago=9, name="G"
        )
        new = aws.add_request(
            "us-east-1", BEDROCK, "L-KIMI", 1e7, "CASE_OPENED", hours_ago=1, case_id="9"
        )
        pending = aws.add_request("us-east-1", EC2, "L-417A185B", 384, "PENDING", hours_ago=3)
        service = QuotaService(aws.factory)
        assert [r["request_id"] for r in service.history("us-east-1")] == [new, pending, old]
        assert [r["request_id"] for r in service.history("us-east-1", service_code=EC2)] == [
            pending,
            old,
        ]
        statuses = ["PENDING", "CASE_OPENED", "PENDING"]
        assert [r["request_id"] for r in service.history("us-east-1", statuses=statuses)] == [
            new,
            pending,
        ]
        assert aws.operations().count("ListRequestedServiceQuotaChangeHistory") == 4
        record = service.history("us-east-1", statuses=["APPROVED"])[0]
        assert record == {
            "region": "us-east-1",
            "request_id": old,
            "service_code": EC2,
            "quota_code": "L-DB2E81BA",
            "quota_name": "G",
            "desired_value": 128,
            "status": "APPROVED",
            "case_id": None,
            "created": aws.requests["us-east-1"][0]["Created"],
            "last_updated": aws.requests["us-east-1"][0]["LastUpdated"],
        }


G = QuotaTarget(EC2, "L-DB2E81BA", label="g")


class TestPlanIncrease:
    """``QuotaService.plan_increase``: what a request would do in each Region, sending nothing."""

    def test_a_quota_below_the_value_is_ready(self) -> None:
        aws = _ec2_aws()
        [plan] = QuotaService(aws.factory).plan_increase(G, 1024, ["us-east-1"])
        assert plan.to_dict() == {
            "region": "us-east-1",
            "service_code": EC2,
            "quota_code": "L-DB2E81BA",
            "quota_name": "Running On-Demand G and VT instances",
            "desired_value": 1024,
            "current_value": 64.0,
            "unit": "vCPUs",
            "outcome": "ready",
            "request_id": None,
            "status": None,
            "case_id": None,
            "message": None,
        }
        assert "RequestServiceQuotaIncrease" not in aws.operations()

    def test_a_quota_already_that_high_needs_nothing(self) -> None:
        [plan] = QuotaService(_ec2_aws().factory).plan_increase(G, 64, ["us-east-1"])
        assert (plan.outcome, plan.message) == ("already-sufficient", "the quota is already 64")

    def test_a_fixed_quota_is_not_adjustable(self) -> None:
        aws = _bedrock_aws()
        target = QuotaTarget(BEDROCK, model_id=TITAN, label=TITAN)
        [plan] = QuotaService(aws.factory).plan_increase(target, 600_000, ["us-east-1"])
        assert (plan.outcome, plan.quota_code, plan.unit) == (
            "not-adjustable",
            "L-TITAN",
            "tokens/min",
        )

    def test_an_undecided_request_holds_a_new_one(self) -> None:
        aws = _ec2_aws()
        aws.add_request("us-east-1", EC2, "L-DB2E81BA", 512, "APPROVED", hours_ago=9)
        request_id = aws.add_request(
            "us-east-1", EC2, "L-DB2E81BA", 768, "CASE_OPENED", case_id="7"
        )
        [plan] = QuotaService(aws.factory).plan_increase(G, 1024, ["us-east-1"])
        assert (plan.outcome, plan.request_id, plan.status, plan.case_id) == (
            "open-request",
            request_id,
            "CASE_OPENED",
            "7",
        )
        assert plan.message == f"AWS has not decided request {request_id} for 768 yet"

    def test_a_bedrock_model_is_found_in_each_region(self) -> None:
        aws = _bedrock_aws("us-east-1")
        aws.add_quota("eu-west-1", BEDROCK, "L-KIMI", KIMI_QUOTA, 0, default=10_000_000)
        target = QuotaTarget(BEDROCK, model_id=KIMI, label=KIMI)
        plans = QuotaService(aws.factory).plan_increase(
            target, 5_000_000, ["us-east-1", "eu-west-1"]
        )
        assert [(p.region, p.outcome, p.current_value) for p in plans] == [
            ("us-east-1", "already-sufficient", 10_000_000.0),
            ("eu-west-1", "ready", 0.0),
        ]

    def test_what_cannot_be_found_or_read_is_reported_per_region(self) -> None:
        aws = _ec2_aws("us-east-1")
        aws.fail("GetServiceQuota", "AccessDeniedException", region="us-west-2")
        plans = QuotaService(aws.factory).plan_increase(
            G, 1024, ["us-east-1", "eu-west-1", "us-west-2"]
        )
        assert [(p.region, p.outcome) for p in plans] == [
            ("us-east-1", "ready"),
            ("eu-west-1", "not-found"),
            ("us-west-2", "failed"),
        ]
        assert plans[1].message == "NoSuchResourceException: NoSuchResourceException"
        assert plans[2].message == "AccessDeniedException: AccessDeniedException"

    def test_a_model_with_no_quota_is_not_found(self) -> None:
        target = QuotaTarget(BEDROCK, model_id="acme.model-1", label="acme.model-1")
        [plan] = QuotaService(_bedrock_aws().factory).plan_increase(target, 5, ["us-east-1"])
        assert plan.outcome == "not-found"
        assert "Bedrock could not describe acme.model-1" in str(plan.message)

    def test_a_connection_failure_is_a_failed_plan(self) -> None:
        aws = _ec2_aws()
        aws.failures[("*", "GetServiceQuota")] = EndpointConnectionError(
            endpoint_url="https://servicequotas.us-east-1.amazonaws.com"
        )
        [plan] = QuotaService(aws.factory).plan_increase(G, 1024, ["us-east-1"])
        assert plan.outcome == "failed"
        assert "Could not connect to the endpoint URL" in str(plan.message)

    def test_an_open_request_lookup_that_fails_is_a_failed_plan(self) -> None:
        aws = _ec2_aws()
        aws.fail("ListRequestedServiceQuotaChangeHistoryByQuota", "TooManyRequestsException")
        [plan] = QuotaService(aws.factory).plan_increase(G, 1024, ["us-east-1"])
        assert (plan.outcome, plan.message) == (
            "failed",
            "TooManyRequestsException: TooManyRequestsException",
        )


def _ready(region: str = "us-east-1") -> QuotaRequest:
    return QuotaRequest(region, EC2, "L-DB2E81BA", "Running On-Demand G and VT instances", 1024)


class TestSubmit:
    """``QuotaService.submit``: AWS's answer, or why it refused and what to do."""

    def test_a_submitted_request_has_its_id_and_status(self) -> None:
        aws = _ec2_aws()
        request = QuotaService(aws.factory).submit(_ready())
        assert (request.outcome, request.status, request.case_id) == ("submitted", "PENDING", None)
        assert request.request_id == aws.requests["us-east-1"][-1]["Id"]
        [call] = [c for c in aws.calls if c.operation == "RequestServiceQuotaIncrease"]
        assert call.params == {"ServiceCode": EC2, "QuotaCode": "L-DB2E81BA", "DesiredValue": 1024}

    @pytest.mark.parametrize(
        ("code", "outcome", "advice"),
        [
            (
                "ResourceAlreadyExistsException",
                "open-request",
                "see it with: gco quotas history -r us-east-1",
            ),
            ("AccessDeniedException", "failed", "iam:CreateServiceLinkedRole"),
            ("DependencyAccessDeniedException", "failed", "ServiceQuotasFullAccess"),
            ("QuotaExceededException", "failed", "wait for one to be decided"),
            ("IllegalArgumentException", "failed", "IllegalArgumentException: bad value"),
        ],
    )
    def test_a_refusal_says_what_to_do(self, code: str, outcome: str, advice: str) -> None:
        aws = _ec2_aws()
        aws.fail("RequestServiceQuotaIncrease", code, message="bad value")
        request = QuotaService(aws.factory).submit(_ready())
        assert request.outcome == outcome
        assert request.message is not None
        assert request.message.startswith(f"{code}: bad value")
        assert advice in request.message

    def test_a_connection_failure_says_to_check_the_history(self) -> None:
        aws = _ec2_aws()
        aws.failures[("*", "RequestServiceQuotaIncrease")] = EndpointConnectionError(
            endpoint_url="https://servicequotas.us-east-1.amazonaws.com"
        )
        request = QuotaService(aws.factory).submit(_ready())
        assert request.outcome == "failed"
        assert str(request.message).endswith(
            "see whether AWS received it with: gco quotas history -r us-east-1"
        )


class TestInstanceVcpus:
    def test_the_first_region_that_offers_the_type_answers(self) -> None:
        aws = FakeQuotaAws()
        aws.vcpus[("us-west-2", "p5.48xlarge")] = 192
        service = QuotaService(aws.factory)
        assert service.instance_vcpus("p5.48xlarge", ["us-east-1", "us-west-2"]) == 192

    def test_a_type_no_region_offers_is_refused(self) -> None:
        with pytest.raises(
            QuotaError, match=re.escape("EC2 offers no p9.48xlarge in us-east-1, us-west-2")
        ):
            QuotaService(FakeQuotaAws().factory).instance_vcpus(
                "p9.48xlarge", ["us-east-1", "us-west-2"]
            )

    def test_an_empty_answer_is_not_an_offer(self) -> None:
        ec2 = MagicMock()
        ec2.describe_instance_types.return_value = {"InstanceTypes": []}
        with pytest.raises(QuotaError, match=re.escape("EC2 offers no p5.48xlarge in us-east-1")):
            QuotaService(lambda service, region: ec2).instance_vcpus("p5.48xlarge", ["us-east-1"])

    def test_another_error_raises(self) -> None:
        aws = FakeQuotaAws()
        aws.fail("DescribeInstanceTypes", "UnauthorizedOperation")
        with pytest.raises(ClientError):
            QuotaService(aws.factory).instance_vcpus("p5.48xlarge", ["us-east-1"])


class TestHelpers:
    @pytest.mark.parametrize(
        ("value", "text"), [(None, "-"), (768.0, "768"), (2.5, "2.5"), (30_000_000, "30,000,000")]
    )
    def test_format_number(self, value: float | None, text: str) -> None:
        assert quotas.format_number(value) == text

    def test_describe_error(self) -> None:
        assert (
            quotas.describe_error(client_error("Throttling", message="slow")) == "Throttling: slow"
        )
        assert quotas.describe_error(QuotaError("plain")) == "plain"

    def test_each_at_once_keeps_the_order(self) -> None:
        assert quotas.each_at_once([], str) == []
        assert quotas.each_at_once([3], str) == ["3"]
        assert quotas.each_at_once(list(range(20)), lambda n: n * n) == [n * n for n in range(20)]

    def test_service_quotas_clients_retry_adaptively(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import boto3

        built: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            boto3,
            "client",
            lambda service, **kwargs: built.append((service, kwargs)) or MagicMock(),
        )
        quotas._default_client("service-quotas", "us-east-1")
        quotas._default_client("bedrock", "us-east-1")
        (sq, sq_kwargs), (bedrock, bedrock_kwargs) = built
        assert (sq, sq_kwargs["region_name"]) == ("service-quotas", "us-east-1")
        assert sq_kwargs["config"].retries == {"max_attempts": 10, "mode": "adaptive"}
        assert (bedrock, bedrock_kwargs) == ("bedrock", {"region_name": "us-east-1"})

    def test_the_default_service_builds_one_client_per_service_and_region(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        built: list[tuple[str, str]] = []
        monkeypatch.setattr(
            quotas,
            "_default_client",
            lambda service, region: built.append((service, region)) or object(),
        )
        service = QuotaService()
        first = service._client("service-quotas", "us-east-1")
        assert service._client("service-quotas", "us-east-1") is first
        service._client("service-quotas", "eu-west-1")
        assert built == [("service-quotas", "us-east-1"), ("service-quotas", "eu-west-1")]
