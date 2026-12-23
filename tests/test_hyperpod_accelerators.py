"""`gco/hyperpod_accelerators.py`: the `gco.aws/accelerator` label of SageMaker
HyperPod nodes, valued from the accelerator catalog's families (every catalog
family as its accelerator, CPU-only families and unknown ones as `none`, the
family parsed out of `ml.` and EC2 type names), the catalog's accelerators
limited to `nvidia` and `neuron`, every refusal of an unusable catalog by
name, an agent DaemonSet per value, and the instance types botocore's
SageMaker model offers HyperPod (each one classified; a model without the
values refused)

The catalog is read through :data:`hyperpod_accelerators.ACCELERATOR_CATALOG_PATH`
and cached; the refusal tests point the path at a temporary file and clear the
cache around each test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import botocore.session
import pytest

from gco import hyperpod_accelerators as ha
from gco import hyperpod_config as hp

_CATALOG = Path(__file__).resolve().parents[1] / "gco" / "config" / "accelerator_catalog.json"


@pytest.fixture(autouse=True)
def _fresh_caches() -> Iterator[None]:
    ha.catalog_families.cache_clear()
    ha.hyperpod_instance_types.cache_clear()
    yield
    ha.catalog_families.cache_clear()
    ha.hyperpod_instance_types.cache_clear()


def _families() -> dict[str, Any]:
    families: dict[str, Any] = json.loads(_CATALOG.read_text(encoding="utf-8"))["families"]
    return families


class TestClassification:
    def test_every_catalog_family_classifies_as_its_accelerator(self) -> None:
        families = _families()
        assert families
        for family, policy in families.items():
            for instance_type in (f"ml.{family}.48xlarge", f"{family}.xlarge"):
                assert ha.accelerator_class(instance_type) == policy["accelerator"], instance_type

    def test_the_catalog_names_only_the_two_accelerators_the_label_has_values_for(self) -> None:
        assert {policy["accelerator"] for policy in _families().values()} == {"nvidia", "neuron"}
        assert dict(ha.catalog_families()) == {
            family: policy["accelerator"] for family, policy in _families().items()
        }

    @pytest.mark.parametrize(
        "instance_type", ["ml.m5.xlarge", "ml.c5.2xlarge", "ml.t3.medium", "ml.unknown.xlarge", ""]
    )
    def test_cpu_only_and_unknown_families_are_none(self, instance_type: str) -> None:
        assert ha.accelerator_class(instance_type) == "none"

    @pytest.mark.parametrize(
        ("instance_type", "family"),
        [
            ("ml.g5.8xlarge", "g5"),
            ("ml.p6-b200.48xlarge", "p6-b200"),
            ("ml.p6e-gb200.36xlarge", "p6e-gb200"),
            ("p7-rubin.144xlarge", "p7-rubin"),
            ("ml.trn2.3xlarge", "trn2"),
            ("ml.inf2", "inf2"),
        ],
    )
    def test_the_family_is_everything_before_the_first_dot_after_ml(
        self, instance_type: str, family: str
    ) -> None:
        assert ha.instance_family(instance_type) == family

    def test_hyphenated_catalog_families_classify(self) -> None:
        assert ha.accelerator_class("ml.p6-b200.48xlarge") == "nvidia"
        assert ha.accelerator_class("ml.p6e-gb200.36xlarge") == "nvidia"
        assert ha.accelerator_class("ml.trn1n.32xlarge") == "neuron"

    def test_every_value_has_one_agent_daemonset(self) -> None:
        assert tuple(ha.AGENT_DAEMONSETS) == ha.ACCELERATOR_VALUES == ("nvidia", "neuron", "none")
        assert len(set(ha.AGENT_DAEMONSETS.values())) == 3
        assert all(
            name.startswith("health-monitoring-agent") for name in ha.AGENT_DAEMONSETS.values()
        )

    def test_node_labels_carry_the_class_of_the_groups_type(self) -> None:
        for instance_type, accelerator in (
            ("ml.g5.8xlarge", "nvidia"),
            ("ml.trn1.32xlarge", "neuron"),
            ("ml.m5.xlarge", "none"),
        ):
            assert hp.node_labels("group", instance_type)[ha.ACCELERATOR_LABEL] == accelerator


class TestCatalogRefusals:
    @pytest.mark.parametrize(
        ("text", "message"),
        [
            (None, "cannot read accelerator_catalog.json"),
            ("{not json", "cannot read accelerator_catalog.json"),
            ("[]", "accelerator_catalog.json has no families"),
            ('{"families": {}}', "accelerator_catalog.json has no families"),
            ('{"families": []}', "accelerator_catalog.json has no families"),
            (
                '{"families": {"g5": {"accelerator": "nvidia"}, "mi300": {"accelerator": "amd"}}}',
                "accelerator_catalog.json: family 'mi300' has accelerator 'amd'; "
                "gco.aws/accelerator takes nvidia or neuron",
            ),
            (
                '{"families": {"g5": "nvidia"}}',
                "accelerator_catalog.json: family 'g5' has accelerator None",
            ),
        ],
    )
    def test_an_unusable_catalog_is_refused_by_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str | None, message: str
    ) -> None:
        catalog = tmp_path / "accelerator_catalog.json"
        if text is not None:
            catalog.write_text(text, encoding="utf-8")
        monkeypatch.setattr(ha, "ACCELERATOR_CATALOG_PATH", catalog)
        with pytest.raises(ha.AcceleratorCatalogError, match="^" + re.escape(message)):
            ha.accelerator_class("ml.g5.xlarge")

    def test_the_catalog_is_read_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        catalog = tmp_path / "accelerator_catalog.json"
        catalog.write_text('{"families": {"g5": {"accelerator": "nvidia"}}}', encoding="utf-8")
        monkeypatch.setattr(ha, "ACCELERATOR_CATALOG_PATH", catalog)
        assert ha.accelerator_class("ml.g5.xlarge") == "nvidia"
        catalog.unlink()
        assert ha.accelerator_class("ml.g5.2xlarge") == "nvidia"
        with pytest.raises(TypeError):
            cast(dict[str, str], ha.catalog_families())["p5"] = "nvidia"


class TestHyperpodInstanceTypes:
    def test_every_type_botocore_offers_hyperpod_gets_a_value(self) -> None:
        offered = ha.hyperpod_instance_types()
        assert "ml.g5.8xlarge" in offered and "ml.m5.xlarge" in offered
        classes = {ha.accelerator_class(instance_type) for instance_type in offered}
        assert classes == {"nvidia", "neuron", "none"}
        for instance_type in offered:
            assert hp.INSTANCE_TYPE_PATTERN.fullmatch(instance_type), instance_type
            assert ha.accelerator_class(instance_type) in ha.ACCELERATOR_VALUES

    def test_the_model_is_read_once(self) -> None:
        assert ha.hyperpod_instance_types() is ha.hyperpod_instance_types()

    @pytest.mark.parametrize("shape", [SimpleNamespace(enum=[]), SimpleNamespace()])
    def test_a_model_without_the_values_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, shape: SimpleNamespace
    ) -> None:
        model = SimpleNamespace(shape_for=lambda name: shape)
        session = SimpleNamespace(get_service_model=lambda service: model)
        monkeypatch.setattr(botocore.session, "get_session", lambda: session)
        with pytest.raises(ValueError, match="lists no ClusterInstanceType values"):
            ha.hyperpod_instance_types()
