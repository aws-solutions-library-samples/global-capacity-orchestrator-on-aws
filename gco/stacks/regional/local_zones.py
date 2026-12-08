"""Local Zone subnets, their drain resources and NodeClass inputs (cdk.json ``local_zones``).

For each Local Zone of this Region (:mod:`gco.local_zones`) the stack creates
a private subnet. It sits outside the VPC's subnet groups, so no
``PRIVATE_WITH_EGRESS`` selection can pick it up: not the EKS control plane,
which refuses Local Zone subnets, nor the in-VPC Lambdas, file systems or
databases, which Local Zones do not host. Its route table sends internet
traffic to the Region's first NAT gateway (most Local Zones offer none) and
carries the VPC's gateway endpoints, so S3 and DynamoDB traffic skips NAT.

A drain resource per zone, served by the kubectl-applier Lambda, deletes the
zone's NodePools and NodeClass and waits for their nodes when the zone leaves
cdk.json or the stack is deleted. CloudFormation deletes it before the subnet
(it depends on the subnet), so the subnet is never deleted under running
nodes; the convergence pipeline that applies the NodePools runs after the
CloudFormation update, too late to do that itself.
"""

from __future__ import annotations

import ipaddress
import os
from typing import Any, cast

from aws_cdk import Annotations, CfnResource, CustomResource, Fn, Tags
from aws_cdk import aws_ec2 as ec2

from gco.local_zones import (
    LOCAL_ZONE_LABEL,
    LOCAL_ZONE_NODE_POOLS_PLACEHOLDER,
    LocalZoneNodeClass,
    probe_gp3,
    render_local_zone_manifests,
)
from gco.stacks.regional.base import RegionalStackBase


class LocalZonesMixin(RegionalStackBase):
    """The subnets, drains and manifest replacement of this Region's Local Zones."""

    def _create_local_zone_subnets(self) -> None:
        """Create one private subnet per configured Local Zone of this Region."""
        self.local_zone_subnets: dict[str, ec2.PrivateSubnet] = {}
        zones = self._local_zones()
        if not zones:
            return
        self._preflight_local_zones([zone["zone"] for zone in zones])
        self._check_local_zone_cidrs(zones)
        # Most Local Zones have no NAT gateway; the Region's first one serves.
        nat_gateway_id = self.nat_gateway_provider.configured_gateways[0].gateway_id
        for entry in zones:
            zone = entry["zone"]
            subnet = ec2.PrivateSubnet(
                self,
                f"LocalZoneSubnet-{zone}",
                vpc_id=self.vpc.vpc_id,
                availability_zone=zone,
                cidr_block=entry["cidr"],
                map_public_ip_on_launch=False,
            )
            subnet.add_default_nat_route(nat_gateway_id)
            Tags.of(subnet).add("Name", f"{self.config.get_project_name()}-{zone}")
            Tags.of(subnet).add(LOCAL_ZONE_LABEL, zone)
            for endpoint in self.vpc_gateway_endpoints.values():
                cfn_endpoint = cast(ec2.CfnVPCEndpoint, endpoint.node.default_child)
                route_tables = list(cfn_endpoint.route_table_ids or [])
                cfn_endpoint.route_table_ids = [*route_tables, subnet.route_table.route_table_id]
            self.local_zone_subnets[zone] = subnet

    def _check_local_zone_cidrs(self, zones: list[dict[str, str]]) -> None:
        """Refuse a zone CIDR that overlaps a subnet of the VPC's own subnet groups."""
        vpc_subnets = [*self.vpc.public_subnets, *self.vpc.private_subnets]
        for entry in zones:
            network = ipaddress.IPv4Network(entry["cidr"])
            for subnet in vpc_subnets:
                # CDK allocates these CIDRs at synth, so they are plain strings.
                if network.overlaps(ipaddress.IPv4Network(subnet.ipv4_cidr_block)):
                    raise ValueError(
                        f"local_zones: {entry['zone']} subnet {network} overlaps the VPC's "
                        f"{subnet.availability_zone} subnet {subnet.ipv4_cidr_block}"
                    )

    def _preflight_local_zones(self, zones: list[str]) -> None:
        """Fail a credentialed synth when a zone is unknown, not opted in, or offers no gp3.

        CloudFormation would otherwise fail the subnet minutes into a deploy,
        and in a zone without gp3 EBS volumes EKS Auto Mode never launches a
        node (:func:`gco.local_zones.probe_gp3`; a dry run EC2 cannot answer,
        such as one without ``ec2:CreateVolume``, only warns).
        Only a credentialed, environment-specific synth calls EC2 (the CDK
        CLI exports ``CDK_DEFAULT_ACCOUNT``); unit tests and agnostic synth
        never do.
        """
        if not os.environ.get("CDK_DEFAULT_ACCOUNT"):
            return
        import boto3

        from gco.aws_client_config import synth_availability_zone_lookup_config

        client = boto3.client(
            "ec2",
            region_name=self.deployment_region,
            config=synth_availability_zone_lookup_config(),
        )
        try:
            response = client.describe_availability_zones(
                AllAvailabilityZones=True,
                Filters=[{"Name": "zone-name", "Values": list(zones)}],
            )
        except Exception as exc:
            raise RuntimeError(
                f"Unable to look up the Local Zones of {self.deployment_region}: {exc}"
            ) from exc
        found = {
            zone.get("ZoneName"): zone
            for zone in response.get("AvailabilityZones", [])
            if isinstance(zone, dict)
        }
        for name in zones:
            zone = found.get(name)
            if zone is None:
                raise RuntimeError(f"local_zones: {name} is not a zone of {self.deployment_region}")
            if zone.get("ZoneType") != "local-zone":
                raise RuntimeError(
                    f"local_zones: {name} is a {zone.get('ZoneType')}, not a Local Zone"
                )
            if zone.get("OptInStatus") != "opted-in":
                raise RuntimeError(
                    f"local_zones: the account is not opted in to {name}; run "
                    f"'gco stacks local-zones add {name}', or opt in to its zone group "
                    f"{zone.get('GroupName')} in the EC2 console"
                )
            gp3 = probe_gp3(client, name)
            if gp3 is False:
                raise RuntimeError(
                    f"local_zones: {name} offers no gp3 EBS volumes, and EKS Auto Mode gives "
                    "every node gp3 volumes, so no node could launch there; remove the zone "
                    f"('gco stacks local-zones check {name}' shows what it offers)"
                )
            if gp3 is None:
                Annotations.of(self).add_warning(
                    f"local_zones: could not check that {name} offers gp3 EBS volumes (the "
                    "CreateVolume dry run needs ec2:CreateVolume); EKS Auto Mode launches no "
                    "node in a zone without them"
                )

    def _create_local_zone_drains(self) -> None:
        """Order each zone's teardown: drain resource, then cluster, then subnet."""
        cluster = cast(CfnResource, self.cluster.node.default_child)
        for zone, subnet in self.local_zone_subnets.items():
            cfn_subnet = cast(CfnResource, subnet.node.default_child)
            # Deleting the cluster terminates its Auto Mode nodes, so the
            # subnet goes only after it.
            cluster.add_dependency(cfn_subnet)
            drain = CustomResource(
                self,
                f"LocalZoneDrain-{zone}",
                service_token=self.kubectl_lambda.function_arn,
                properties={
                    "ClusterName": self.cluster.cluster_name,
                    "Region": self.deployment_region,
                    "LocalZone": zone,
                },
            )
            drain.node.add_dependency(subnet)
            drain.node.add_dependency(self.cluster)
            drain.node.add_dependency(self.kubectl_lambda_access_entry)

    def _local_zone_manifest_replacements(self) -> dict[str, str]:
        """``{{LOCAL_ZONE_NODE_POOLS}}``: each zone's NodeClass and NodePools, when there is a zone."""
        subnets = getattr(self, "local_zone_subnets", {})
        if not subnets:
            return {}
        # The Auto Mode node role the Cluster construct creates, which already
        # has the access entry nodes join with. It has no path, so its name is
        # what follows the one "/" of arn:<partition>:iam::<account>:role/<name>.
        cluster = cast(Any, self.cluster.node.default_child)
        role_name = Fn.select(1, Fn.split("/", cluster.compute_config.node_role_arn))
        return {
            LOCAL_ZONE_NODE_POOLS_PLACEHOLDER: render_local_zone_manifests(
                [
                    LocalZoneNodeClass(
                        zone=zone,
                        role=role_name,
                        subnet_id=subnet.subnet_id,
                        security_group_id=self.cluster.cluster_security_group_id,
                    )
                    for zone, subnet in subnets.items()
                ]
            )
        }
