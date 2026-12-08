"""Tests for the regional stack's Local Zone resources (gco/stacks/regional/local_zones.py).

Synthesizes the regional stack twice, with an opted-in Local Zone in CDK's
Availability Zone lookup: without ``local_zones`` the VPC keeps exactly its
Availability Zone subnets and CIDRs (opting in changes nothing), and with the
zone configured the stack adds its private subnet (outside the VPC's subnet
groups, routed to the Region's first NAT gateway and joined to the gateway
endpoints), orders the cluster and the zone's drain resource around it, and
renders the zone's NodeClass and NodePools into the convergence replacements.
Also covers the credentialed preflight (the zone exists, the account is opted
in, and the gp3 dry run, which fails the synth on a zone without gp3 and only
warns when EC2 cannot answer), the CIDR overlap check and the optional config
accessor without synthesizing.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
import pytest
from aws_cdk import assertions
from botocore.exceptions import ClientError

from gco.local_zones import LOCAL_ZONE_LABEL, LOCAL_ZONE_NODE_POOLS_PLACEHOLDER
from gco.stacks.regional.base import RegionalStackBase
from gco.stacks.regional.local_zones import LocalZonesMixin
from tests.test_regional_stack import MockConfigLoader

REGION = "us-east-1"
ZONE = "us-east-1-atl-2a"
SIX_AZS = [f"{REGION}{suffix}" for suffix in "abcdef"]
LOCAL_ZONES = {"enabled": True, "zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]}


def _mock_helm_installer(stack: Any) -> None:
    stack.helm_installer_lambda = MagicMock()
    stack.helm_installer_provider = MagicMock()
    stack.helm_installer_provider.service_token = (
        "arn:aws:lambda:us-east-1:123456789012:function:mock"  # nosec B106 - test fixture ARN
    )


def _build(local_zones: dict[str, Any] | None) -> Any:
    from gco.stacks.regional_stack import GCORegionalStack

    context: dict[str, Any] = {
        # The lookup as CDK caches it once the account is opted in to the zone.
        f"availability-zones:account=123456789012:region={REGION}": [*SIX_AZS, ZONE],
    }
    if local_zones is not None:
        context["local_zones"] = local_zones
    app = cdk.App(context=context)
    with (
        patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as mock_docker,
        patch.object(GCORegionalStack, "_create_helm_installer_lambda", _mock_helm_installer),
        patch.object(GCORegionalStack, "_resolve_unsupported_az_names", return_value=[]),
    ):
        mock_docker.return_value.image_uri = "123456789012.dkr.ecr.us-east-1.amazonaws.com/t:1"
        return GCORegionalStack(
            app,
            "test-regional-local-zones",
            config=MockConfigLoader(app),
            region=REGION,
            auth_secret_arn="arn:aws:secretsmanager:us-east-1:123456789012:secret:t",  # nosec B106
            env=cdk.Environment(account="123456789012", region=REGION),
        )


@pytest.fixture(scope="module")
def with_zone() -> tuple[Any, assertions.Template]:
    stack = _build(LOCAL_ZONES)
    return stack, assertions.Template.from_stack(stack)


@pytest.fixture(scope="module")
def without_zone() -> tuple[Any, assertions.Template]:
    stack = _build(None)
    return stack, assertions.Template.from_stack(stack)


def _zone_subnet(template: assertions.Template) -> tuple[str, dict[str, Any]]:
    subnets = template.find_resources(
        "AWS::EC2::Subnet", {"Properties": {"AvailabilityZone": ZONE}}
    )
    assert len(subnets) == 1, subnets
    return next(iter(subnets.items()))


def _replacements(template: assertions.Template) -> dict[str, Any]:
    for resource in template.to_json()["Resources"].values():
        properties = resource.get("Properties", {})
        if "ImageReplacements" in properties:
            return properties["ImageReplacements"]
    raise AssertionError("no convergence trigger with ImageReplacements")


class TestOptingInChangesNothing:
    def test_the_vpc_keeps_its_availability_zone_subnets(self, without_zone) -> None:
        stack, template = without_zone
        assert [s.availability_zone for s in stack.vpc.private_subnets] == SIX_AZS
        assert [s.ipv4_cidr_block for s in stack.vpc.public_subnets] == [
            f"10.0.{index}.0/24" for index in range(6)
        ]
        assert [s.ipv4_cidr_block for s in stack.vpc.private_subnets] == [
            f"10.0.{index}.0/24" for index in range(6, 12)
        ]
        assert (
            template.find_resources("AWS::EC2::Subnet", {"Properties": {"AvailabilityZone": ZONE}})
            == {}
        )
        assert stack.local_zone_subnets == {}

    def test_no_drain_and_no_replacement_without_the_block(self, without_zone) -> None:
        _, template = without_zone
        assert "LocalZoneDrain" not in json.dumps(template.to_json())
        assert LOCAL_ZONE_NODE_POOLS_PLACEHOLDER not in _replacements(template)


class TestZoneResources:
    def test_the_zone_subnet_sits_outside_the_vpc_subnet_groups(self, with_zone) -> None:
        stack, template = with_zone
        _, subnet = _zone_subnet(template)
        assert subnet["Properties"]["CidrBlock"] == "10.0.240.0/20"
        assert subnet["Properties"]["MapPublicIpOnLaunch"] is False
        assert {"Key": LOCAL_ZONE_LABEL, "Value": ZONE} in subnet["Properties"]["Tags"]
        assert [s.availability_zone for s in stack.vpc.private_subnets] == SIX_AZS
        assert ZONE not in {s.availability_zone for s in stack.eks_control_plane_subnets}
        assert set(stack.local_zone_subnets) == {ZONE}

    def test_internet_traffic_leaves_through_the_regions_nat_gateway(self, with_zone) -> None:
        stack, template = with_zone
        route_table = stack.local_zone_subnets[ZONE].route_table.route_table_id
        routes = template.find_resources(
            "AWS::EC2::Route",
            {
                "Properties": {
                    "DestinationCidrBlock": "0.0.0.0/0",
                    "RouteTableId": stack.resolve(route_table),
                }
            },
        )
        assert len(routes) == 1
        (route,) = routes.values()
        first_gateway = stack.nat_gateway_provider.configured_gateways[0].gateway_id
        assert route["Properties"]["NatGatewayId"] == stack.resolve(first_gateway)

    def test_the_gateway_endpoints_route_the_zone_too(self, with_zone) -> None:
        stack, template = with_zone
        route_table = stack.resolve(stack.local_zone_subnets[ZONE].route_table.route_table_id)
        endpoints = template.find_resources(
            "AWS::EC2::VPCEndpoint", {"Properties": {"VpcEndpointType": "Gateway"}}
        )
        assert len(endpoints) == 2
        for endpoint in endpoints.values():
            assert route_table in endpoint["Properties"]["RouteTableIds"]

    def test_the_cluster_and_the_drain_are_ordered_around_the_subnet(self, with_zone) -> None:
        stack, template = with_zone
        subnet_id, _ = _zone_subnet(template)
        clusters = template.find_resources("AWS::EKS::Cluster")
        (cluster,) = clusters.values()
        assert subnet_id in cluster["DependsOn"]
        assert {"Ref": subnet_id} not in cluster["Properties"]["ResourcesVpcConfig"]["SubnetIds"]
        drains = {
            logical_id: resource
            for logical_id, resource in template.to_json()["Resources"].items()
            if logical_id.startswith("LocalZoneDrain")
        }
        assert len(drains) == 1
        (drain,) = drains.values()
        assert drain["Properties"]["LocalZone"] == ZONE
        assert subnet_id in drain["DependsOn"]
        kubectl = stack.resolve(stack.kubectl_lambda.function_arn)
        assert drain["Properties"]["ServiceToken"] == kubectl

    def test_the_zone_node_pools_render_into_the_replacements(self, with_zone) -> None:
        _, template = with_zone
        rendered = json.dumps(_replacements(template)[LOCAL_ZONE_NODE_POOLS_PLACEHOLDER])
        subnet_id, _ = _zone_subnet(template)
        for fragment in (
            "kind: NodeClass",
            f"local-zone-{ZONE}-cpu",
            f"local-zone-{ZONE}-gpu",
            subnet_id,
            "Fn::Split",
            "ClusterSecurityGroupId",
        ):
            assert fragment in rendered, fragment


class _Subnet(SimpleNamespace):
    pass


class TestWithoutSynthesis:
    def test_a_zone_cidr_overlapping_an_availability_zone_subnet_is_refused(self) -> None:
        stack = SimpleNamespace(
            vpc=SimpleNamespace(
                public_subnets=[_Subnet(ipv4_cidr_block="10.0.0.0/24", availability_zone="a")],
                private_subnets=[_Subnet(ipv4_cidr_block="10.0.128.0/24", availability_zone="b")],
            )
        )
        LocalZonesMixin._check_local_zone_cidrs(stack, [{"zone": ZONE, "cidr": "10.0.240.0/20"}])
        with pytest.raises(
            ValueError, match=re.escape("overlaps the VPC's b subnet 10.0.128.0/24")
        ):
            LocalZonesMixin._check_local_zone_cidrs(
                stack, [{"zone": ZONE, "cidr": "10.0.128.0/20"}]
            )

    @staticmethod
    def _preflight(
        monkeypatch,
        zones: list[dict[str, Any]] | Exception,
        gp3_answer: str = "DryRunOperation",
        stack: Any = None,
    ) -> MagicMock:
        monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", "123456789012")
        client = MagicMock()
        if isinstance(zones, Exception):
            client.describe_availability_zones.side_effect = zones
        else:
            client.describe_availability_zones.return_value = {"AvailabilityZones": zones}
        client.create_volume.side_effect = ClientError(
            {"Error": {"Code": gp3_answer, "Message": "dry run"}}, "CreateVolume"
        )
        with patch("boto3.client", return_value=client):
            LocalZonesMixin._preflight_local_zones(
                stack or SimpleNamespace(deployment_region=REGION), [ZONE]
            )
        client.describe_availability_zones.assert_called_once_with(
            AllAvailabilityZones=True, Filters=[{"Name": "zone-name", "Values": [ZONE]}]
        )
        return client

    OPTED_IN = {"ZoneName": ZONE, "ZoneType": "local-zone", "OptInStatus": "opted-in"}

    def test_the_preflight_passes_an_opted_in_local_zone_with_gp3(self, monkeypatch) -> None:
        client = self._preflight(monkeypatch, [self.OPTED_IN, "not a zone"])
        client.create_volume.assert_called_once_with(
            AvailabilityZone=ZONE, VolumeType="gp3", Size=1, DryRun=True
        )

    def test_the_preflight_refuses_a_zone_without_gp3(self, monkeypatch) -> None:
        with pytest.raises(RuntimeError, match=re.escape(f"{ZONE} offers no gp3 EBS volumes")):
            self._preflight(monkeypatch, [self.OPTED_IN], "VolumeTypeNotAvailableInZone")

    def test_an_unanswered_gp3_dry_run_only_warns(self, monkeypatch) -> None:
        stack = SimpleNamespace(deployment_region=REGION)
        with patch("gco.stacks.regional.local_zones.Annotations") as annotations:
            self._preflight(monkeypatch, [self.OPTED_IN], "UnauthorizedOperation", stack)
        annotations.of.assert_called_once_with(stack)
        (warning,) = annotations.of.return_value.add_warning.call_args.args
        assert f"could not check that {ZONE} offers gp3" in warning

    @pytest.mark.parametrize(
        ("zones", "message"),
        [
            (RuntimeError("throttled"), "Unable to look up the Local Zones"),
            ([], f"{ZONE} is not a zone of {REGION}"),
            ([{"ZoneName": ZONE, "ZoneType": "wavelength-zone"}], "is a wavelength-zone"),
            (
                [
                    {
                        "ZoneName": ZONE,
                        "ZoneType": "local-zone",
                        "OptInStatus": "not-opted-in",
                        "GroupName": "us-east-1-atl-2",
                    }
                ],
                "not opted in to us-east-1-atl-2a; run 'gco stacks local-zones add",
            ),
        ],
    )
    def test_the_preflight_refuses(self, monkeypatch, zones: Any, message: str) -> None:
        with pytest.raises(RuntimeError, match=message):
            self._preflight(monkeypatch, zones)

    def test_no_account_means_no_aws_call(self, monkeypatch) -> None:
        monkeypatch.delenv("CDK_DEFAULT_ACCOUNT", raising=False)
        with patch("boto3.client", side_effect=AssertionError("no AWS call")):
            LocalZonesMixin._preflight_local_zones(
                SimpleNamespace(deployment_region=REGION), [ZONE]
            )

    def test_the_config_accessor_prefers_the_loader_and_falls_back_to_context(self) -> None:
        zones = [{"zone": ZONE, "cidr": "10.0.240.0/20"}]
        loader = SimpleNamespace(get_local_zones_config=lambda: {"enabled": True, "zones": zones})
        stack = SimpleNamespace(config=loader, deployment_region=REGION)
        assert RegionalStackBase._local_zones(stack) == zones  # type: ignore[arg-type]
        node = SimpleNamespace(try_get_context=lambda key: LOCAL_ZONES)
        for config in (SimpleNamespace(), SimpleNamespace(get_local_zones_config=MagicMock())):
            stack = SimpleNamespace(config=config, deployment_region=REGION, node=node)
            assert RegionalStackBase._local_zones(stack) == zones  # type: ignore[arg-type]
