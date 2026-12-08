"""Tests for gco/local_zones.py, the rules behind opt-in Local Zone capacity.

Covers Local Zone names and the Availability Zone filter both VPCs use, the
cdk.json ``local_zones`` validator (every refusal and the normalized result),
CIDR allocation, the NodeClass and CPU and GPU NodePools each zone renders
(labels, taints, requirements, disruption), how ``--local-zone`` and
``--allow-local-zones`` place a submission's pods, and the Region a
``--local-zone`` submission goes to. Also covers which of a zone's NodePools
launches an EC2 instance type (read from the requirements the pools render)
and the gp3 ``CreateVolume`` dry run, and keeps the sample the CI manifest
validator renders equal to tests/_local_zone_manifests.py.
"""

from __future__ import annotations

import copy
import importlib.util
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from botocore.exceptions import ClientError

from gco import local_zones as lz
from tests._local_zone_manifests import LOCAL_ZONE_TEMPLATE, SAMPLE, render_local_zone_template

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = ROOT / "lambda" / "kubectl-applier-simple" / "manifests"
ZONE = "us-west-2-lax-1a"


def _job(**pod_spec: Any) -> dict[str, Any]:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "train"},
        "spec": {"template": {"spec": {"containers": [{"name": "c", "image": "i"}], **pod_spec}}},
    }


def _pod_spec(manifest: dict[str, Any]) -> dict[str, Any]:
    return manifest["spec"]["template"]["spec"]


class TestZoneNames:
    @pytest.mark.parametrize(
        ("zone", "region"),
        [
            ("us-west-2-lax-1a", "us-west-2"),
            ("us-east-1-atl-2a", "us-east-1"),
            ("eu-central-1-ham-1a", "eu-central-1"),
            ("ap-southeast-1-bkk-1a", "ap-southeast-1"),
        ],
    )
    def test_a_local_zone_names_its_region(self, zone: str, region: str) -> None:
        assert lz.parent_region(zone) == region
        assert lz.is_local_zone(zone)

    @pytest.mark.parametrize(
        "zone", ["us-west-2a", "us-east-1-wl1-bos-wlz-1", "us-west-2-lax", "", None, 5]
    )
    def test_anything_else_names_no_region(self, zone: object) -> None:
        assert lz.parent_region(zone) is None
        assert not lz.is_local_zone(zone)

    def test_the_vpc_filter_keeps_availability_zones_tokens_and_placeholders(self) -> None:
        zones = [
            "us-west-2a",
            "us-west-2-lax-1a",
            "us-west-2b",
            "us-west-2-wl1-las-wlz-1",
            "${Token[TOKEN.1]}",
            "dummy1a",
        ]
        assert lz.regular_availability_zones(zones, "us-west-2") == [
            "us-west-2a",
            "us-west-2b",
            "${Token[TOKEN.1]}",
            "dummy1a",
        ]


class TestValidateLocalZonesConfig:
    def test_an_absent_block_is_off(self) -> None:
        assert lz.validate_local_zones_config(None) == {"enabled": False, "zones": []}

    def test_a_valid_block_is_normalized(self) -> None:
        raw = {
            "_comment": "kept out of the result",
            "enabled": True,
            "zones": [
                {"zone": ZONE, "cidr": "10.0.240.0/20", "_comment_zone": "fine"},
                {"zone": "us-east-1-atl-2a", "cidr": "10.0.224.0/20"},
            ],
        }
        assert lz.validate_local_zones_config(raw, regions=["us-west-2", "us-east-1"]) == {
            "enabled": True,
            "zones": [
                {"zone": ZONE, "cidr": "10.0.240.0/20"},
                {"zone": "us-east-1-atl-2a", "cidr": "10.0.224.0/20"},
            ],
        }

    def test_without_regions_any_zone_validates(self) -> None:
        raw = {"zones": [{"zone": "ap-south-1-del-1a", "cidr": "10.0.128.0/24"}]}
        assert lz.validate_local_zones_config(raw)["zones"][0]["zone"] == "ap-south-1-del-1a"

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            ([], "must be an object"),
            ({"zone": ZONE}, "local_zones.zone is not a local_zones key"),
            ({"enabled": "yes"}, "enabled must be true or false"),
            ({"zones": {}}, "zones must be a list"),
            ({"zones": ["us-west-2-lax-1a"]}, "zones[0] must be an object"),
            ({"zones": [{"zone": ZONE, "cidr": "10.0.240.0/20", "az": 1}]}, "zones[0].az"),
            ({"zones": [{"zone": "us-west-2a", "cidr": "10.0.240.0/20"}]}, "Local Zone name"),
            (
                {
                    "zones": [
                        {"zone": ZONE, "cidr": "10.0.240.0/20"},
                        {"zone": ZONE, "cidr": "10.0.224.0/20"},
                    ]
                },
                "listed twice",
            ),
            ({"zones": [{"zone": "eu-west-2-lon-1a", "cidr": "10.0.240.0/20"}]}, "eu-west-2"),
            ({"zones": [{"zone": ZONE}]}, "zones[0].cidr is required"),
            ({"zones": [{"zone": ZONE, "cidr": 10}]}, "IPv4 CIDR string"),
            ({"zones": [{"zone": ZONE, "cidr": "10.0.240.1/20"}]}, "not an IPv4 network"),
            ({"zones": [{"zone": ZONE, "cidr": "10.0.0.0/16"}]}, "/17 to /28"),
            ({"zones": [{"zone": ZONE, "cidr": "10.0.240.0/29"}]}, "/17 to /28"),
            ({"zones": [{"zone": ZONE, "cidr": "10.0.4.0/24"}]}, "must sit inside"),
            (
                {
                    "zones": [
                        {"zone": ZONE, "cidr": "10.0.240.0/20"},
                        {"zone": "us-west-2-lax-1b", "cidr": "10.0.241.0/24"},
                    ]
                },
                "overlaps 10.0.240.0/20 of us-west-2-lax-1a",
            ),
        ],
    )
    def test_a_malformed_block_is_refused_by_path(self, raw: object, message: str) -> None:
        with pytest.raises(lz.LocalZonesConfigError) as excinfo:
            lz.validate_local_zones_config(raw, regions=["us-west-2"])
        assert message in str(excinfo.value)

    def test_one_regions_zones_and_none_while_off(self) -> None:
        config = {
            "enabled": True,
            "zones": [
                {"zone": ZONE, "cidr": "10.0.240.0/20"},
                {"zone": "us-east-1-atl-2a", "cidr": "10.0.224.0/20"},
            ],
        }
        assert lz.local_zones_for_region(config, "us-west-2") == [config["zones"][0]]
        assert lz.local_zones_for_region({**config, "enabled": False}, "us-west-2") == []


class TestAllocateLocalZoneCidr:
    def test_allocation_runs_down_from_the_top_of_the_range(self) -> None:
        assert lz.allocate_local_zone_cidr([]) == "10.0.240.0/20"
        assert lz.allocate_local_zone_cidr(["10.0.240.0/20"]) == "10.0.224.0/20"
        assert lz.allocate_local_zone_cidr(["10.0.255.0/24"], prefix_length=24) == "10.0.254.0/24"

    def test_a_partly_used_block_is_skipped(self) -> None:
        assert lz.allocate_local_zone_cidr(["10.0.250.0/24"]) == "10.0.224.0/20"

    def test_bad_prefix_lengths_and_a_full_range_are_refused(self) -> None:
        with pytest.raises(ValueError, match="prefix length"):
            lz.allocate_local_zone_cidr([], prefix_length=16)
        with pytest.raises(ValueError, match="no free /17"):
            lz.allocate_local_zone_cidr(["10.0.128.0/17"], prefix_length=17)


class TestRenderedManifests:
    def test_the_node_class_launches_into_the_zone_subnet_only(self) -> None:
        node_class = lz.local_zone_node_class(SAMPLE)
        assert node_class["apiVersion"] == "eks.amazonaws.com/v1"
        assert node_class["kind"] == "NodeClass"
        assert node_class["metadata"] == {
            "name": f"local-zone-{ZONE}",
            "labels": {"app.kubernetes.io/part-of": "gco", lz.LOCAL_ZONE_LABEL: ZONE},
        }
        assert node_class["spec"] == {
            "role": SAMPLE.role,
            "subnetSelectorTerms": [{"id": SAMPLE.subnet_id}],
            "securityGroupSelectorTerms": [{"id": SAMPLE.security_group_id}],
        }

    def test_each_zone_gets_a_tainted_cpu_and_gpu_pool(self) -> None:
        cpu, gpu = lz.local_zone_node_pools(ZONE)
        assert [cpu["metadata"]["name"], gpu["metadata"]["name"]] == [
            f"local-zone-{ZONE}-cpu",
            f"local-zone-{ZONE}-gpu",
        ]
        for pool in (cpu, gpu):
            template = pool["spec"]["template"]
            assert template["metadata"]["labels"][lz.LOCAL_ZONE_LABEL] == ZONE
            assert template["spec"]["nodeClassRef"] == {
                "group": "eks.amazonaws.com",
                "kind": "NodeClass",
                "name": f"local-zone-{ZONE}",
            }
            requirements = template["spec"]["requirements"]
            assert requirements[0] == {"key": lz.ZONE_LABEL, "operator": "In", "values": [ZONE]}
            assert lz.local_zone_taint(ZONE) in template["spec"]["taints"]
            assert pool["spec"]["disruption"]["consolidationPolicy"] == "WhenEmpty"
        assert cpu["spec"]["template"]["metadata"]["labels"]["workload-type"] == "cpu"
        assert cpu["spec"]["template"]["spec"]["taints"] == [lz.local_zone_taint(ZONE)]
        assert gpu["spec"]["template"]["metadata"]["labels"]["workload-type"] == "gpu"
        assert {"key": "nvidia.com/gpu", "value": "true", "effect": "NoSchedule"} in gpu["spec"][
            "template"
        ]["spec"]["taints"]

    def test_the_replacement_ends_the_comment_and_holds_every_zone(self) -> None:
        other = lz.LocalZoneNodeClass("us-west-2-lax-1b", "role", "subnet-2", "sg-1")
        text = lz.render_local_zone_manifests([SAMPLE, other])
        assert text.startswith("\n")
        documents = list(yaml.safe_load_all(text))
        assert [(d["kind"], d["metadata"]["name"]) for d in documents] == [
            ("NodeClass", f"local-zone-{ZONE}"),
            ("NodePool", f"local-zone-{ZONE}-cpu"),
            ("NodePool", f"local-zone-{ZONE}-gpu"),
            ("NodeClass", "local-zone-us-west-2-lax-1b"),
            ("NodePool", "local-zone-us-west-2-lax-1b-cpu"),
            ("NodePool", "local-zone-us-west-2-lax-1b-gpu"),
        ]

    def test_the_template_renders_to_valid_documents_and_is_gated_without(self) -> None:
        text = (MANIFESTS / LOCAL_ZONE_TEMPLATE).read_text(encoding="utf-8")
        assert lz.LOCAL_ZONE_NODE_POOLS_PLACEHOLDER in text
        assert [d for d in yaml.safe_load_all(text) if d] == []
        rendered = [d for d in yaml.safe_load_all(render_local_zone_template(text)) if d]
        assert [d["kind"] for d in rendered] == ["NodeClass", "NodePool", "NodePool"]

    def test_the_ci_validator_renders_the_same_sample(self) -> None:
        path = ROOT / ".github" / "scripts" / "validate_k8s_manifests.py"
        spec = importlib.util.spec_from_file_location("validate_k8s_manifests_lz", path)
        assert spec is not None and spec.loader is not None
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)
        assert {
            "zone": SAMPLE.zone,
            "role": SAMPLE.role,
            "subnet_id": SAMPLE.subnet_id,
            "security_group_id": SAMPLE.security_group_id,
        } == validator.LOCAL_ZONE_SAMPLE
        assert validator.LOCAL_ZONE_TEMPLATE_PLACEHOLDER == lz.LOCAL_ZONE_NODE_POOLS_PLACEHOLDER
        text = (MANIFESTS / LOCAL_ZONE_TEMPLATE).read_text(encoding="utf-8")
        assert validator.render_placeholders(text) == render_local_zone_template(text)


def _instance(
    name: str, architectures: list[str] | None, gpus: tuple[str, ...] = ()
) -> dict[str, Any]:
    """An ``ec2:DescribeInstanceTypes`` record with only the fields the pools read."""
    record: dict[str, Any] = {"InstanceType": name}
    if architectures is not None:
        record["ProcessorInfo"] = {"SupportedArchitectures": architectures}
    if gpus:
        record["GpuInfo"] = {"Gpus": [{"Manufacturer": maker, "Count": 1} for maker in gpus]}
    return record


class TestWhatAZoneLaunches:
    @pytest.mark.parametrize(
        ("instance_type", "category"),
        [
            ("g5.xlarge", "g"),
            ("m7i-flex.large", "m"),
            ("x2iedn.xlarge", "x"),
            ("u-6tb1.metal", "u"),
            ("c5", "c"),
            ("", ""),
            ("5x.large", ""),
        ],
    )
    def test_the_instance_category_is_the_familys_leading_letters(
        self, instance_type: str, category: str
    ) -> None:
        assert lz.instance_category(instance_type) == category

    @pytest.mark.parametrize(
        ("record", "pool"),
        [
            (_instance("g5.4xlarge", ["x86_64"], ("NVIDIA",)), "gpu"),
            (_instance("g7e.4xlarge", ["i386", "x86_64"], ("nvidia",)), "gpu"),
            (_instance("g5g.xlarge", ["arm64"], ("NVIDIA",)), None),
            (_instance("g4ad.xlarge", ["x86_64"], ("AMD",)), None),
            (_instance("g5.xlarge", None, ("NVIDIA",)), None),
            (_instance("c5.large", ["x86_64"]), "cpu"),
            (_instance("m7g.large", ["arm64"]), "cpu"),
            (_instance("r5d.large", ["i386", "x86_64"]), "cpu"),
            (_instance("t3.medium", ["x86_64"]), None),
            (_instance("i3en.large", ["x86_64"]), None),
            (_instance("m5.large", ["i386"]), None),
            (_instance("m5.large", None), None),
            ({**_instance("c5.large", ["x86_64"]), "GpuInfo": {"Gpus": []}}, "cpu"),
        ],
    )
    def test_the_pool_that_launches_an_instance_type(
        self, record: dict[str, Any], pool: str | None
    ) -> None:
        assert lz.local_zone_pool_for(record) == pool

    def test_the_check_reads_the_requirements_the_pools_render(self) -> None:
        cpu, gpu = lz.local_zone_node_pools(ZONE)

        def values(pool: dict[str, Any], key: str) -> list[str]:
            (requirement,) = [
                r for r in pool["spec"]["template"]["spec"]["requirements"] if r["key"] == key
            ]
            return requirement["values"]

        assert values(cpu, "eks.amazonaws.com/instance-category") == list(
            lz.LOCAL_ZONE_CPU_CATEGORIES
        )
        assert values(cpu, "kubernetes.io/arch") == list(lz.LOCAL_ZONE_CPU_ARCHITECTURES)
        assert values(gpu, "eks.amazonaws.com/instance-gpu-manufacturer") == [
            lz.LOCAL_ZONE_GPU_MANUFACTURER
        ]
        assert values(gpu, "kubernetes.io/arch") == list(lz.LOCAL_ZONE_GPU_ARCHITECTURES)

    @pytest.mark.parametrize(
        ("answer", "gp3"),
        [
            ("DryRunOperation", True),
            ("VolumeTypeNotAvailableInZone", False),
            ("InvalidZone.NotFound", None),
            ("UnauthorizedOperation", None),
        ],
    )
    def test_the_gp3_dry_run(self, answer: str, gp3: bool | None) -> None:
        ec2 = MagicMock()
        ec2.create_volume.side_effect = ClientError(
            {"Error": {"Code": answer, "Message": "m"}}, "CreateVolume"
        )
        assert lz.probe_gp3(ec2, ZONE) is gp3
        ec2.create_volume.assert_called_once_with(
            AvailabilityZone=ZONE, VolumeType="gp3", Size=1, DryRun=True
        )

    def test_a_dry_run_without_an_error_code_is_unknown(self) -> None:
        unreachable = MagicMock()
        unreachable.create_volume.side_effect = OSError("endpoint unreachable")
        assert lz.probe_gp3(unreachable, ZONE) is None
        answered = MagicMock()
        answered.create_volume.return_value = {"VolumeId": "vol-1"}
        assert lz.probe_gp3(answered, ZONE) is None


class TestTolerates:
    @pytest.mark.parametrize(
        ("tolerations", "zone", "expected"),
        [
            (None, None, False),
            (["not a mapping"], None, False),
            ([{"key": lz.LOCAL_ZONE_LABEL, "operator": "Exists"}], None, True),
            ([{"operator": "Exists"}], ZONE, True),
            ([{"key": "", "operator": "Exists"}], ZONE, True),
            (
                [{"key": lz.LOCAL_ZONE_LABEL, "operator": "Exists", "effect": "NoExecute"}],
                ZONE,
                False,
            ),
            ([{"key": lz.LOCAL_ZONE_LABEL, "value": ZONE}], ZONE, True),
            ([{"key": lz.LOCAL_ZONE_LABEL, "value": ZONE}], None, False),
            ([{"key": lz.LOCAL_ZONE_LABEL, "value": "us-west-2-lax-1b"}], ZONE, False),
            ([{"key": "nvidia.com/gpu", "operator": "Exists"}], ZONE, False),
        ],
    )
    def test_matching(self, tolerations: object, zone: str | None, expected: bool) -> None:
        assert lz.tolerates_local_zone(tolerations, zone) is expected


class TestApplyLocalZone:
    def test_pins_every_pod_to_the_zone(self) -> None:
        manifests = [
            _job(nodeSelector={"workload-type": "gpu"}),
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "cfg"}},
        ]
        lz.apply_local_zone(manifests, ZONE)
        spec = _pod_spec(manifests[0])
        assert spec["nodeSelector"] == {"workload-type": "gpu", lz.ZONE_LABEL: ZONE}
        assert spec["tolerations"] == [{**lz.local_zone_taint(ZONE), "operator": "Equal"}]
        assert manifests[1] == {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "cfg"},
        }

    def test_is_idempotent(self) -> None:
        manifests = [_job()]
        lz.apply_local_zone(manifests, ZONE)
        once = copy.deepcopy(manifests)
        lz.apply_local_zone(manifests, ZONE)
        assert manifests == once

    @pytest.mark.parametrize(
        ("manifest", "message"),
        [
            (_job(nodeSelector={lz.ZONE_LABEL: "us-west-2a"}), "selects topology"),
            (_job(nodeSelector={lz.LOCAL_ZONE_LABEL: "us-west-2-lax-1b"}), "gco.aws/local-zone"),
            (_job(nodeSelector=["x"]), "nodeSelector must be a dict"),
            (_job(tolerations={"key": "x"}), "tolerations must be a list"),
            ({"kind": "TrainJob", "metadata": {"name": "t"}, "spec": {}}, "podTemplateOverrides"),
            ({"kind": "Secret", "metadata": {"name": "s"}}, "applies to Pod, Job"),
            ({"kind": "Job", "metadata": {}, "spec": {"template": "x"}}, "Job ?: --local-zone"),
        ],
    )
    def test_refuses_what_it_cannot_place(self, manifest: dict[str, Any], message: str) -> None:
        with pytest.raises(ValueError, match=re.escape(message)):
            lz.apply_local_zone([manifest], ZONE)

    def test_refuses_a_name_that_is_not_a_local_zone_and_nothing_to_place(self) -> None:
        with pytest.raises(ValueError, match="Local Zone name"):
            lz.apply_local_zone([_job()], "us-west-2a")
        with pytest.raises(ValueError, match="nothing to place"):
            lz.apply_local_zone([{"kind": "Service", "metadata": {"name": "s"}}], ZONE)


class TestApplyLocalZoneOverflow:
    def test_tolerates_every_zone_and_prefers_the_region(self) -> None:
        manifests = [_job(affinity={"podAntiAffinity": {}})]
        lz.apply_local_zone_overflow(manifests)
        spec = _pod_spec(manifests[0])
        assert spec["tolerations"] == [lz.LOCAL_ZONE_ANY_TOLERATION]
        assert spec["affinity"] == {
            "podAntiAffinity": {},
            "nodeAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    lz.LOCAL_ZONE_OVERFLOW_PREFERENCE
                ]
            },
        }

    def test_is_idempotent(self) -> None:
        manifests = [_job(tolerations=[{"operator": "Exists"}])]
        lz.apply_local_zone_overflow(manifests)
        once = copy.deepcopy(manifests)
        lz.apply_local_zone_overflow(manifests)
        assert manifests == once
        assert _pod_spec(manifests[0])["tolerations"] == [{"operator": "Exists"}]

    @pytest.mark.parametrize(
        ("pod_spec", "message"),
        [
            ({"nodeSelector": {lz.ZONE_LABEL: ZONE}}, "cannot overflow"),
            ({"affinity": "x"}, "affinity.nodeAffinity must be a mapping"),
            ({"affinity": {"nodeAffinity": []}}, "affinity.nodeAffinity must be a mapping"),
            (
                {
                    "affinity": {
                        "nodeAffinity": {"preferredDuringSchedulingIgnoredDuringExecution": {}}
                    }
                },
                "must be a list",
            ),
        ],
    )
    def test_refuses_what_cannot_overflow(self, pod_spec: dict[str, Any], message: str) -> None:
        with pytest.raises(ValueError, match=re.escape(message)):
            lz.apply_local_zone_overflow([_job(**pod_spec)])


class TestPlacementAndRegion:
    def test_one_option_at_a_time(self) -> None:
        with pytest.raises(ValueError, match="use one of them"):
            lz.apply_local_zone_placement([_job()], local_zone=ZONE, allow_local_zones=True)

    def test_each_option_and_neither(self) -> None:
        pinned, overflow, untouched = _job(), _job(), _job()
        lz.apply_local_zone_placement([pinned], local_zone=ZONE, allow_local_zones=False)
        lz.apply_local_zone_placement([overflow], local_zone=None, allow_local_zones=True)
        lz.apply_local_zone_placement([untouched], local_zone=None, allow_local_zones=False)
        assert _pod_spec(pinned)["nodeSelector"] == {lz.ZONE_LABEL: ZONE}
        assert _pod_spec(overflow)["tolerations"] == [lz.LOCAL_ZONE_ANY_TOLERATION]
        assert untouched == _job()

    def test_the_zone_names_the_region(self) -> None:
        assert lz.local_zone_submit_region(None, "us-east-1") == "us-east-1"
        assert lz.local_zone_submit_region(None, None) is None
        assert lz.local_zone_submit_region(ZONE, None) == "us-west-2"
        assert lz.local_zone_submit_region(ZONE, "us-west-2") == "us-west-2"
        with pytest.raises(ValueError, match="not of us-east-1"):
            lz.local_zone_submit_region(ZONE, "us-east-1")
        with pytest.raises(ValueError, match="Local Zone name"):
            lz.local_zone_submit_region("us-west-2a", None)


class TestConfigLoader:
    """The shipped cdk.json deploys one workload Region, us-east-1."""

    @staticmethod
    def _context(local_zones: object) -> dict[str, Any]:
        import json

        context = json.loads((ROOT / "cdk.json").read_text(encoding="utf-8"))["context"]
        return {**context, "local_zones": local_zones}

    def test_the_shipped_block_is_off(self) -> None:
        from gco.config.config_loader import ConfigLoader

        loader = ConfigLoader.from_context(self._context({"enabled": False, "zones": []}))
        assert loader.get_local_zones_config() == {"enabled": False, "zones": []}

    def test_the_loader_validates_the_block_against_the_regions(self) -> None:
        from gco.config.config_loader import ConfigLoader, ConfigValidationError

        zone = {"zone": "us-east-1-atl-2a", "cidr": "10.0.240.0/20"}
        loader = ConfigLoader.from_context(self._context({"enabled": True, "zones": [zone]}))
        assert loader.get_local_zones_config()["zones"] == [zone]
        with pytest.raises(ConfigValidationError, match="belongs to us-west-2"):
            ConfigLoader.from_context(
                self._context({"zones": [{"zone": ZONE, "cidr": "10.0.240.0/20"}]})
            )
