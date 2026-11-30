"""Floci emulator layer: `cli.pcs_login` over the wire, which finds the managed
PCS cluster's login node without the PCS API — `stack_outputs` reading a
CloudFormation stack's `Pcs*` outputs and an absent stack as `{}`;
`find_login_node` picking the newest running instance carrying the node group
tag (launched under a stand-in key, since Floci refuses caller-set `aws:` keys
and models no PCS to stamp `aws:pcs:compute-node-group-id`;
docs/FLOCI_TESTING.md gap 9) while a stopped predecessor and another group's
instance are ignored, and naming each undeployed shape's remedy (no PCS, an
operator-run `pcs.mode existing` cluster, a managed cluster whose login group
is off, a node not running yet); `read_file` giving up at its deadline against
an `AWS-RunShellScript` command the emulator registers but never runs, with the
command it sent (quoted reader, 30 s timeout floor, comment) read back from
SSM.

``gco slurm login/output --backend pcs`` finds the managed PCS cluster's
login node through three AWS reads the PCS API has no part in — the regional
stack's ``Pcs*`` outputs (CloudFormation), the instance PCS tagged with the
login node group's id (EC2) and a one-shot ``AWS-RunShellScript`` run for a
file read (SSM) — so all of it runs here against real responses: a stack
whose outputs carry the published ids, instances tagged the way PCS tags them
in every state the finder has to tell apart, and an SSM command the emulator
registers but never executes, which is exactly the shape the read's deadline
exists for. The PCS API itself is absent from Floci (docs/FLOCI_TESTING.md,
gap 8), and so is the tag it stamps: PCS writes
``aws:pcs:compute-node-group-id`` as a system tag, which no caller can set
(EC2 and Floci alike answer ``InvalidParameterValue: Tag keys starting with
'aws:' are reserved for internal use``), so this module launches its instances
under a stand-in key and points the finder's filter at it (gap 9). The
``aws ssm start-session`` argv builders are pure and stay in the unit suite.
"""

from __future__ import annotations

import json
import time

import boto3
import pytest

from gco.pcs_config import (
    PCS_OUTPUT_CLUSTER_ID,
    PCS_OUTPUT_LOGIN_NODE_GROUP_ID,
    PCS_OUTPUT_MODE,
)
from tests._floci import floci_test_markers, unique_name

pytestmark = floci_test_markers()

REGION = "us-east-1"

#: Stands in for ``gco.pcs_config.PCS_NODE_GROUP_INSTANCE_TAG`` on the
#: emulator. Floci models no PCS, so nothing there stamps the real key on an
#: instance, and since 2.3 it refuses caller-set ``aws:`` keys the way EC2
#: does. The production spelling stays pinned by tests/test_pcs_login.py; what
#: runs for real here is the finder's filter, state and ordering logic.
_STAND_IN_NODE_GROUP_TAG = "gco-floci:pcs:compute-node-group-id"


@pytest.fixture(autouse=True)
def _finder_filters_on_the_stand_in_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cli.pcs_login.PCS_NODE_GROUP_INSTANCE_TAG", _STAND_IN_NODE_GROUP_TAG)


#: The emulator finishes a stack or an instance transition at once (EC2 runs
#: in its metadata-only mock mode, see docs/FLOCI_TESTING.md); botocore's
#: default waiter delays (30 s and 15 s between polls) would only add minutes.
_FAST_WAIT = {"Delay": 1, "MaxAttempts": 120}


def _deploy_stack_with_outputs(stack_name: str, outputs: dict[str, str]) -> None:
    """A CloudFormation stack publishing ``outputs`` the way the regional stack does."""
    cloudformation = boto3.client("cloudformation", region_name=REGION)
    cloudformation.create_stack(
        StackName=stack_name,
        TemplateBody=json.dumps(
            {
                "AWSTemplateFormatVersion": "2010-09-09",
                "Resources": {
                    "Marker": {
                        "Type": "AWS::SSM::Parameter",
                        "Properties": {
                            "Name": f"/{stack_name}/marker",
                            "Type": "String",
                            "Value": "present",
                        },
                    }
                },
                "Outputs": {key: {"Value": value} for key, value in outputs.items()},
            }
        ),
    )
    cloudformation.get_waiter("stack_create_complete").wait(
        StackName=stack_name, WaiterConfig=_FAST_WAIT
    )


def _delete_stack(stack_name: str) -> None:
    cloudformation = boto3.client("cloudformation", region_name=REGION)
    cloudformation.delete_stack(StackName=stack_name)
    cloudformation.get_waiter("stack_delete_complete").wait(
        StackName=stack_name, WaiterConfig=_FAST_WAIT
    )


@pytest.fixture(scope="module")
def network(verified_floci_endpoint):
    """A VPC and subnet for the login-node instances; removed with the module."""
    ec2 = boto3.client("ec2", region_name=REGION)
    vpc_id = ec2.create_vpc(CidrBlock="10.77.0.0/16")["Vpc"]["VpcId"]
    subnet_id = ec2.create_subnet(
        VpcId=vpc_id, CidrBlock="10.77.1.0/24", AvailabilityZone=f"{REGION}a"
    )["Subnet"]["SubnetId"]
    yield {"vpc_id": vpc_id, "subnet_id": subnet_id}
    ec2.delete_subnet(SubnetId=subnet_id)
    ec2.delete_vpc(VpcId=vpc_id)


def _terminate(instance_ids: list[str]) -> None:
    if instance_ids:
        boto3.client("ec2", region_name=REGION).terminate_instances(InstanceIds=instance_ids)


def _launch_login_instance(subnet_id: str, node_group_id: str) -> str:
    """An instance carrying the (stand-in) tag PCS puts on every node group member."""
    ec2 = boto3.client("ec2", region_name=REGION)
    return ec2.run_instances(
        ImageId="ami-0123456789abcdef0",
        InstanceType="c6i.large",
        MinCount=1,
        MaxCount=1,
        SubnetId=subnet_id,
        TagSpecifications=[
            {
                "ResourceType": "instance",
                "Tags": [{"Key": _STAND_IN_NODE_GROUP_TAG, "Value": node_group_id}],
            }
        ],
    )["Instances"][0]["InstanceId"]


class TestStackOutputs:
    def test_published_outputs_are_read_and_an_absent_stack_is_empty(self, verified_floci_endpoint):
        from cli.pcs_login import stack_outputs

        stack_name = unique_name("gcopcslogin").replace("-", "")[:20]
        assert stack_outputs(REGION, stack_name) == {}, (
            "a Region without the PCS stack must read as not deployed, not as an error"
        )
        _deploy_stack_with_outputs(
            stack_name,
            {
                PCS_OUTPUT_CLUSTER_ID: "pcs_abc123def456",
                PCS_OUTPUT_MODE: "managed",
                PCS_OUTPUT_LOGIN_NODE_GROUP_ID: "pcs_login0000001",
            },
        )
        try:
            outputs = stack_outputs(REGION, stack_name)
        finally:
            _delete_stack(stack_name)
        assert outputs == {
            PCS_OUTPUT_CLUSTER_ID: "pcs_abc123def456",
            PCS_OUTPUT_MODE: "managed",
            PCS_OUTPUT_LOGIN_NODE_GROUP_ID: "pcs_login0000001",
        }


class TestFindLoginNode:
    def test_the_newest_running_tagged_instance_is_the_login_node(
        self, verified_floci_endpoint, network
    ):
        from cli.pcs_login import LoginNode, PcsLoginError, find_login_node

        stack_name = unique_name("gcopcsnode").replace("-", "")[:20]
        node_group_id = unique_name("pcs_login").replace("-", "")[:20]
        ec2 = boto3.client("ec2", region_name=REGION)
        _deploy_stack_with_outputs(
            stack_name,
            {
                PCS_OUTPUT_CLUSTER_ID: "pcs_abc123def456",
                PCS_OUTPUT_MODE: "managed",
                PCS_OUTPUT_LOGIN_NODE_GROUP_ID: node_group_id,
            },
        )
        instances: list[str] = []
        try:
            # Outputs published, no instance yet: PCS launches the node after
            # the deploy, and the finder has to say so rather than fail oddly.
            with pytest.raises(PcsLoginError, match="is not running yet"):
                find_login_node(REGION, stack_name)

            # A node PCS is replacing: the old one stopped, a newer one running
            # beside it, and an unrelated running instance from another group.
            replaced = _launch_login_instance(network["subnet_id"], node_group_id)
            other_group = _launch_login_instance(network["subnet_id"], f"{node_group_id}x")
            instances.extend([replaced, other_group])
            ec2.stop_instances(InstanceIds=[replaced])
            time.sleep(1.1)  # LaunchTime is what ranks the survivors
            current = _launch_login_instance(network["subnet_id"], node_group_id)
            instances.append(current)
            ec2.get_waiter("instance_running").wait(
                InstanceIds=[current, other_group], WaiterConfig=_FAST_WAIT
            )
            ec2.get_waiter("instance_stopped").wait(InstanceIds=[replaced], WaiterConfig=_FAST_WAIT)

            node = find_login_node(REGION, stack_name)
            assert node == LoginNode(
                region=REGION,
                cluster_id="pcs_abc123def456",
                node_group_id=node_group_id,
                instance_id=current,
            )
        finally:
            _terminate(instances)
            _delete_stack(stack_name)

    def test_each_undeployed_shape_is_named_by_its_remedy(self, verified_floci_endpoint):
        from cli.pcs_login import PcsLoginError, find_login_node

        stack_name = unique_name("gcopcsmode").replace("-", "")[:20]
        with pytest.raises(PcsLoginError, match="AWS PCS is not deployed in us-east-1"):
            find_login_node(REGION, stack_name)

        # An operator-run cluster: the stack publishes the cluster but GCO
        # manages no login node for it.
        _deploy_stack_with_outputs(
            stack_name, {PCS_OUTPUT_CLUSTER_ID: "pcs_existing00001", PCS_OUTPUT_MODE: "existing"}
        )
        try:
            with pytest.raises(PcsLoginError, match=r"operator-run \(pcs\.mode existing\)"):
                find_login_node(REGION, stack_name)
        finally:
            _delete_stack(stack_name)

        # A managed cluster deployed with the login node group turned off.
        _deploy_stack_with_outputs(
            stack_name, {PCS_OUTPUT_CLUSTER_ID: "pcs_managed000001", PCS_OUTPUT_MODE: "managed"}
        )
        try:
            with pytest.raises(PcsLoginError, match="has no login node"):
                find_login_node(REGION, stack_name)
        finally:
            _delete_stack(stack_name)


class TestReadFile:
    def test_a_command_the_node_never_finishes_fails_at_the_deadline(
        self, verified_floci_endpoint, network
    ):
        """The emulator registers the command but runs nothing: Pending forever.

        That is the shape a stopped SSM agent produces on a real node, and the
        read must give up at its deadline naming the instance and the command
        rather than poll indefinitely.
        """
        from cli.pcs_login import LoginNode, PcsLoginError, read_file

        node_group_id = unique_name("pcs_login").replace("-", "")[:20]
        instance_id = _launch_login_instance(network["subnet_id"], node_group_id)
        ssm = boto3.client("ssm", region_name=REGION)
        node = LoginNode(
            region=REGION,
            cluster_id="pcs_abc123def456",
            node_group_id=node_group_id,
            instance_id=instance_id,
        )
        try:
            with pytest.raises(PcsLoginError) as excinfo:
                read_file(node, ["cat", "/home/gco-slurm/job.out"], timeout=1.0, poll_interval=0.2)
            message = str(excinfo.value)
            assert message.startswith("timed out after 1s waiting for cat on the PCS login node")
            assert instance_id in message
            command_id = message.rsplit("SSM command ", 1)[-1].rstrip(")")
            # The command the read sent is the one the emulator holds: the
            # reader quoted as one shell line, the floor on the SSM timeout.
            command = ssm.list_commands(CommandId=command_id)["Commands"][0]
            assert command["DocumentName"] == "AWS-RunShellScript"
            assert command["InstanceIds"] == [instance_id]
            assert command["Parameters"]["commands"] == ["cat /home/gco-slurm/job.out"]
            assert command["TimeoutSeconds"] == 30
            assert command["Comment"] == "gco slurm output (PCS login node)"
        finally:
            _terminate([instance_id])
