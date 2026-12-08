"""EC2 lookups and the account opt-in behind ``gco stacks local-zones`` (docs/LOCAL_ZONES.md).

``list`` reads every Local Zone of a Region with its zone group and opt-in
status, and for an opted-in zone the instance families it offers; ``add``
opts the account in to a zone's group. Opting in is account-wide and AWS
Support must be asked to undo it, so the command confirms first.
"""

from __future__ import annotations

from typing import Any

import boto3


def describe_local_zones(region: str, zones: list[str] | None = None) -> list[dict[str, Any]]:
    """The Local Zones of ``region`` (or just ``zones``), opted in or not, sorted by name.

    Each is ``{"zone", "group", "opt_in_status", "type"}``. With ``zones``,
    the filter is by name, so a Wavelength Zone or Availability Zone named
    there comes back too, with its own ``type``.
    """
    ec2 = boto3.client("ec2", region_name=region)
    filters = (
        [{"Name": "zone-name", "Values": list(zones)}]
        if zones
        else [{"Name": "zone-type", "Values": ["local-zone"]}]
    )
    response = ec2.describe_availability_zones(AllAvailabilityZones=True, Filters=filters)
    return sorted(
        (
            {
                "zone": str(zone["ZoneName"]),
                "group": str(zone.get("GroupName", "")),
                "opt_in_status": str(zone.get("OptInStatus", "")),
                "type": str(zone.get("ZoneType", "")),
            }
            for zone in response.get("AvailabilityZones", [])
            if zone.get("ZoneName")
        ),
        key=lambda zone: zone["zone"],
    )


def instance_families(region: str, zone: str) -> list[str]:
    """The instance families EC2 offers in ``zone`` (none for a zone not opted in)."""
    ec2 = boto3.client("ec2", region_name=region)
    families: set[str] = set()
    paginator = ec2.get_paginator("describe_instance_type_offerings")
    for page in paginator.paginate(
        LocationType="availability-zone",
        Filters=[{"Name": "location", "Values": [zone]}],
    ):
        for offering in page.get("InstanceTypeOfferings", []):
            instance_type = str(offering.get("InstanceType", ""))
            if "." in instance_type:
                families.add(instance_type.split(".", 1)[0])
    return sorted(families)


def opt_in_zone_group(region: str, group: str) -> None:
    """Opt the account in to a Local Zone group (every zone of the group)."""
    boto3.client("ec2", region_name=region).modify_availability_zone_group(
        GroupName=group, OptInStatus="opted-in"
    )
