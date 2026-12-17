"""FSx for Lustre data repository associations (`fsx_lustre.data_repository_associations`):
the list's validation (`gco/fsx_data_repository_associations.resolve_data_repository_associations`
and the config loader's checks against the rest of the block), the
`AWS::FSx::DataRepositoryAssociation` resources the regional stack creates, and
`gco stacks fsx enable` and `status` keeping and showing the list.

Every rule FSx for Lustre states for an association is checked at synth: the
8-association limit, the required paths, the events, the chunk size, `/` only
alone, no two overlapping directories or S3 prefixes, and no association with
an `import_path`, on `SCRATCH_1` or on Lustre 2.10. A Region's overlay replaces
the global list. The stack test synthesizes a regional stack and checks each
association's properties and that its logical ID follows its directory, not
its place in the list.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
import pytest
from aws_cdk import assertions
from click.testing import CliRunner

from cli.main import cli
from gco.config.config_loader import ConfigLoader, ConfigValidationError
from gco.fsx_data_repository_associations import (
    FSX_DRA_DEFAULTS,
    FSX_DRA_KEYS,
    FsxConfigError,
    resolve_data_repository_associations,
)
from gco.stacks import regional_stack as rs
from gco.stacks.regional.file_systems import data_repository_association_id
from tests._cdk_app_builder import load_context
from tests._cdk_config_matrix import CONFIGS
from tests._config_fakes import ContextApp
from tests._minimal_cdk_context import minimal_context
from tests.test_regional_stack import MockConfigLoader
from tests.test_regional_stack import TestRegionalStackFsxConfigurations as _FsxStackFixtures

PATH = "fsx_lustre.data_repository_associations"


def _association(file_system_path: str, data_repository_path: str, **keys: Any) -> dict[str, Any]:
    """One list entry as cdk.json holds it."""
    return {
        "file_system_path": file_system_path,
        "data_repository_path": data_repository_path,
        **keys,
    }


def _resolved(file_system_path: str, data_repository_path: str, **keys: Any) -> dict[str, Any]:
    """The entry the resolver returns: every key, the defaults filled in."""
    return {
        "file_system_path": file_system_path,
        "data_repository_path": data_repository_path,
        "auto_import": ["NEW", "CHANGED", "DELETED"],
        "auto_export": [],
        "batch_import_metadata_on_create": True,
        "imported_file_chunk_size_mib": None,
        **keys,
    }


def _loader(**blocks: Any) -> ConfigLoader:
    """A loader for two workload Regions, with ``blocks`` set over the minimal context."""
    context = minimal_context(**blocks)
    context["deployment_regions"]["regional"] = ["us-east-1", "us-west-2"]
    return ConfigLoader(ContextApp(context))


TWO_ASSOCIATIONS = [
    _association("/datasets", "s3://datasets-bucket/training"),
    _association(
        "/results",
        "s3://results-bucket/runs",
        auto_import=[],
        auto_export=["NEW", "CHANGED", "DELETED"],
        batch_import_metadata_on_create=False,
    ),
]


# =============================================================================
# The list on its own: gco.fsx_data_repository_associations.resolve_data_repository_associations
# =============================================================================


class TestResolveDataRepositoryAssociations:
    """Each entry's shape, values and defaults, and the rules across entries."""

    @pytest.mark.parametrize("value", [None, []])
    def test_absent_null_or_empty_is_no_association(self, value: object) -> None:
        assert resolve_data_repository_associations(value, PATH) == []

    def test_an_entry_gets_every_default(self) -> None:
        resolved = resolve_data_repository_associations(
            [_association("/datasets", "s3://datasets-bucket/training/")], PATH
        )
        assert resolved == [_resolved("/datasets", "s3://datasets-bucket/training/")]
        assert set(resolved[0]) == FSX_DRA_KEYS
        assert {key: resolved[0][key] for key in FSX_DRA_DEFAULTS} == FSX_DRA_DEFAULTS

    def test_paths_and_events_are_normalized(self) -> None:
        """A path written with or without its trailing slash gives the same association."""
        resolved = resolve_data_repository_associations(
            [
                _association(
                    "/datasets/",
                    "s3://datasets-bucket",
                    auto_import=["DELETED", "NEW"],
                    auto_export=["CHANGED"],
                    imported_file_chunk_size_mib=2048,
                    _comment="training data",
                ),
                _association("/results/runs", "s3://results-bucket/runs"),
            ],
            PATH,
        )
        assert resolved == [
            _resolved(
                "/datasets",
                "s3://datasets-bucket/",
                auto_import=["NEW", "DELETED"],
                auto_export=["CHANGED"],
                imported_file_chunk_size_mib=2048,
            ),
            _resolved("/results/runs", "s3://results-bucket/runs/"),
        ]

    def test_the_whole_file_system_may_be_the_only_association(self) -> None:
        resolved = resolve_data_repository_associations([_association("/", "s3://b")], PATH)
        assert resolved == [_resolved("/", "s3://b/")]

    def test_eight_associations_and_the_largest_values_are_accepted(self) -> None:
        longest_directory = "/" + "d" * 4095
        longest_prefix = "s3://b/" + "p" * 4349
        entries = [_association(f"/ns{index}", f"s3://b/ns{index}") for index in range(6)]
        entries.append(_association(longest_directory, "s3://other-bucket"))
        entries.append(_association("/chunks", longest_prefix, imported_file_chunk_size_mib=512000))
        resolved = resolve_data_repository_associations(entries, PATH)
        assert len(resolved) == 8
        assert resolved[6]["file_system_path"] == longest_directory
        assert len(resolved[7]["data_repository_path"]) == 4357
        assert resolved[7]["imported_file_chunk_size_mib"] == 512000

    def test_names_that_share_only_a_leading_string_do_not_overlap(self) -> None:
        """``/ns1`` does not contain ``/ns10``, nor ``s3://b/data`` ``s3://b/data2``."""
        entries = [
            _association("/ns1", "s3://b/data"),
            _association("/ns10", "s3://b/data2"),
            _association("/ns2", "s3://bb"),
            _association("/ns3", "s3://b-other"),
        ]
        assert len(resolve_data_repository_associations(entries, PATH)) == 4

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ("on", rf"{re.escape(PATH)} must be a list of objects, got str"),
            ({"file_system_path": "/a"}, r"must be a list of objects, got dict"),
            ([1], rf"{re.escape(PATH)}\[0\] must be an object, got int"),
            (
                [_association(f"/ns{index}", f"s3://b/ns{index}") for index in range(9)],
                r"lists 9 associations; FSx for Lustre allows at most 8 on a file system",
            ),
            (
                [_association("/a", "s3://b/a"), _association("/c", "s3://b/c", foo=1)],
                rf"{re.escape(PATH)}\[1\] contains unknown key\(s\): "
                rf"{re.escape(PATH)}\[1\]\.foo; allowed keys: ",
            ),
            (
                [{"data_repository_path": "s3://b/a"}],
                rf"{re.escape(PATH)}\[0\]\.file_system_path is required",
            ),
            (
                [{"file_system_path": "/a"}],
                rf"{re.escape(PATH)}\[0\]\.data_repository_path is required",
            ),
        ],
    )
    def test_a_malformed_list_fails_with_the_entry_path(self, value: object, message: str) -> None:
        with pytest.raises(FsxConfigError, match=message):
            resolve_data_repository_associations(value, PATH)

    @pytest.mark.parametrize(
        ("keys", "message"),
        [
            ({"file_system_path": "datasets"}, r"\.file_system_path must be an absolute path"),
            ({"file_system_path": 5}, r"\.file_system_path must be an absolute path"),
            ({"file_system_path": "/" + "d" * 4096}, r"at most 4096 characters"),
            ({"file_system_path": "/data\nsets"}, r"without line breaks"),
            ({"file_system_path": "/a//b"}, r"with no empty, '\.' or '\.\.' part"),
            ({"file_system_path": "//"}, r"with no empty, '\.' or '\.\.' part"),
            ({"file_system_path": "/a/../b"}, r"with no empty, '\.' or '\.\.' part"),
            ({"file_system_path": "/./a"}, r"with no empty, '\.' or '\.\.' part"),
            ({"data_repository_path": "my-bucket/data"}, r"\.data_repository_path must be an S3"),
            ({"data_repository_path": "s3://"}, r"\.data_repository_path must be an S3 URI"),
            ({"data_repository_path": "s3:///data"}, r"\.data_repository_path must be an S3"),
            ({"data_repository_path": "s3://my bucket"}, r"\.data_repository_path must be an S3"),
            ({"data_repository_path": "S3://bucket"}, r"\.data_repository_path must be an S3"),
            ({"data_repository_path": ["s3://b"]}, r"\.data_repository_path must be an S3"),
            ({"data_repository_path": "s3://b/a\rb"}, r"\.data_repository_path must be an S3"),
            # 4357 characters, and 4358 with the slash FSx would add.
            ({"data_repository_path": "s3://b/" + "p" * 4350}, r"at most 4357 characters"),
            ({"auto_import": "NEW"}, r"\.auto_import must be a list of distinct events"),
            ({"auto_import": ["new"]}, r"\.auto_import must be a list of distinct events"),
            ({"auto_import": ["NEW", "NEW"]}, r"\.auto_import must be a list of distinct"),
            ({"auto_export": [{"NEW": True}]}, r"\.auto_export must be a list of distinct"),
            ({"auto_export": None}, r"\.auto_export must be a list of distinct events"),
            (
                {"batch_import_metadata_on_create": "true"},
                r"\.batch_import_metadata_on_create must be a boolean, got 'true'",
            ),
            (
                {"imported_file_chunk_size_mib": 0},
                r"\.imported_file_chunk_size_mib must be an integer between 1 and 512000",
            ),
            ({"imported_file_chunk_size_mib": 512001}, r"between 1 and 512000, got 512001"),
            ({"imported_file_chunk_size_mib": True}, r"between 1 and 512000, got True"),
            ({"imported_file_chunk_size_mib": "1024"}, r"between 1 and 512000, got '1024'"),
        ],
    )
    def test_a_bad_value_fails_with_its_key_path(self, keys: dict[str, Any], message: str) -> None:
        entry = {**_association("/datasets", "s3://datasets-bucket/training"), **keys}
        with pytest.raises(FsxConfigError, match=rf"^{re.escape(PATH)}\[0\]") as raised:
            resolve_data_repository_associations([entry], PATH)
        assert re.search(message, str(raised.value)), str(raised.value)

    def test_the_whole_file_system_cannot_share_the_list(self) -> None:
        entries = [_association("/datasets", "s3://b/datasets"), _association("/", "s3://c")]
        with pytest.raises(
            FsxConfigError,
            match=rf"{re.escape(PATH)}\[1\]\.file_system_path is /, which FSx for Lustre allows "
            r"only for a file system's only association",
        ):
            resolve_data_repository_associations(entries, PATH)

    @pytest.mark.parametrize(
        ("first", "second", "key"),
        [
            (("/ns1", "s3://b/one"), ("/ns1/sub", "s3://b/two"), "file_system_path"),
            (("/ns1/sub", "s3://b/one"), ("/ns1", "s3://b/two"), "file_system_path"),
            (("/ns1", "s3://b/one"), ("/ns1/", "s3://b/two"), "file_system_path"),
            (("/ns1", "s3://b/data"), ("/ns2", "s3://b/data/sub"), "data_repository_path"),
            (("/ns1", "s3://b"), ("/ns2", "s3://b/data"), "data_repository_path"),
            (("/ns1", "s3://b/data/"), ("/ns2", "s3://b/data"), "data_repository_path"),
        ],
    )
    def test_overlapping_directories_or_prefixes_are_refused(
        self, first: tuple[str, str], second: tuple[str, str], key: str
    ) -> None:
        """The second entry names the first, whichever of the two contains the other."""
        entries = [_association(*first), _association(*second)]
        with pytest.raises(
            FsxConfigError,
            match=rf"{re.escape(PATH)}\[1\]\.{key} .* overlaps {re.escape(PATH)}\[0\]\.{key} ",
        ):
            resolve_data_repository_associations(entries, PATH)


# =============================================================================
# In the fsx_lustre block: ConfigLoader.get_fsx_lustre_config
# =============================================================================


class TestLoaderResolvesTheAssociations:
    """The resolved block carries the normalized list; the rest of the block must allow it."""

    def test_no_list_resolves_to_none(self) -> None:
        assert _loader().get_fsx_lustre_config()["data_repository_associations"] == []

    def test_a_persistent_2_file_system_takes_two_associations(self) -> None:
        loader = _loader(
            fsx_lustre={
                "enabled": True,
                "deployment_type": "PERSISTENT_2",
                "data_repository_associations": TWO_ASSOCIATIONS,
            }
        )
        assert loader.get_fsx_lustre_config("us-east-1")["data_repository_associations"] == [
            _resolved("/datasets", "s3://datasets-bucket/training/"),
            _resolved(
                "/results",
                "s3://results-bucket/runs/",
                auto_import=[],
                auto_export=["NEW", "CHANGED", "DELETED"],
                batch_import_metadata_on_create=False,
            ),
        ]

    @pytest.mark.parametrize("deployment_type", ["SCRATCH_2", "PERSISTENT_1", "PERSISTENT_2"])
    @pytest.mark.parametrize("version", ["2.12", "2.15"])
    def test_every_type_and_version_fsx_links_this_way_is_accepted(
        self, deployment_type: str, version: str
    ) -> None:
        block = {
            "deployment_type": deployment_type,
            "file_system_type_version": version,
            "data_repository_associations": TWO_ASSOCIATIONS[:1],
        }
        resolved = _loader(fsx_lustre=block).get_fsx_lustre_config()
        assert len(resolved["data_repository_associations"]) == 1

    def test_an_empty_list_goes_with_an_import_path(self) -> None:
        block = {"import_path": "s3://data-bucket/in", "data_repository_associations": []}
        resolved = _loader(fsx_lustre=block).get_fsx_lustre_config()
        assert resolved["import_path"] == "s3://data-bucket/in"
        assert resolved["data_repository_associations"] == []

    @pytest.mark.parametrize(
        ("block", "message"),
        [
            (
                {"import_path": "s3://data-bucket/in"},
                r"fsx_lustre\.data_repository_associations cannot be used with "
                r"fsx_lustre\.import_path: a file system links to S3 through its own import and "
                r"export paths or through data repository associations, not both",
            ),
            (
                {
                    "import_path": "s3://data-bucket/in",
                    "export_path": "s3://data-bucket/out",
                    "deployment_type": "PERSISTENT_1",
                },
                r"cannot be used with fsx_lustre\.import_path",
            ),
            (
                {"deployment_type": "SCRATCH_1"},
                r"fsx_lustre\.data_repository_associations cannot be used with "
                r"fsx_lustre\.deployment_type SCRATCH_1: FSx for Lustre creates data repository "
                r"associations on SCRATCH_2, PERSISTENT_1, PERSISTENT_2 file systems only",
            ),
            (
                {"file_system_type_version": "2.10"},
                r"fsx_lustre\.data_repository_associations cannot be used with "
                r"fsx_lustre\.file_system_type_version 2\.10: FSx for Lustre creates data "
                r"repository associations on Lustre 2\.12 and 2\.15 only",
            ),
            (
                {"enabled": False, "deployment_type": "SCRATCH_1"},
                r"cannot be used with fsx_lustre\.deployment_type SCRATCH_1",
            ),
        ],
    )
    def test_the_block_must_allow_associations(self, block: dict[str, Any], message: str) -> None:
        """Synth refuses the combinations FSx refuses, named by their full paths, enabled or not."""
        block = {**block, "data_repository_associations": TWO_ASSOCIATIONS[:1]}
        with pytest.raises(ConfigValidationError, match=message):
            _loader(fsx_lustre=block)

    def test_a_list_error_names_the_block_it_came_from(self) -> None:
        with pytest.raises(
            ConfigValidationError,
            match=r"^fsx_lustre_regions\.us-west-2\.data_repository_associations\[0\]\."
            r"file_system_path must be an absolute path",
        ):
            _loader(
                fsx_lustre_regions={
                    "us-west-2": {
                        "data_repository_associations": [_association("data", "s3://b/data")]
                    }
                }
            )

    def test_a_conflict_names_the_block_of_each_value(self) -> None:
        """A global list on a type a Region's overlay sets: each value's own path."""
        with pytest.raises(
            ConfigValidationError,
            match=r"fsx_lustre\.data_repository_associations cannot be used with "
            r"fsx_lustre_regions\.us-west-2\.deployment_type SCRATCH_1",
        ):
            _loader(
                fsx_lustre={"data_repository_associations": TWO_ASSOCIATIONS},
                fsx_lustre_regions={"us-west-2": {"deployment_type": "SCRATCH_1"}},
            )

    def test_a_region_overlay_replaces_the_global_list(self) -> None:
        """The overlay's list is the Region's whole list, and ``[]`` links nothing there."""
        loader = _loader(
            fsx_lustre={"enabled": True, "data_repository_associations": TWO_ASSOCIATIONS},
            fsx_lustre_regions={
                "us-west-2": {
                    "data_repository_associations": [
                        _association("/datasets", "s3://datasets-bucket-us-west-2/training")
                    ]
                },
                "eu-west-1": {"data_repository_associations": []},
            },
        )

        def directories(region: str) -> list[tuple[str, str]]:
            return [
                (entry["file_system_path"], entry["data_repository_path"])
                for entry in loader.get_fsx_lustre_config(region)["data_repository_associations"]
            ]

        assert directories("us-east-1") == [
            ("/datasets", "s3://datasets-bucket/training/"),
            ("/results", "s3://results-bucket/runs/"),
        ]
        assert directories("us-west-2") == [
            ("/datasets", "s3://datasets-bucket-us-west-2/training/")
        ]
        assert directories("eu-west-1") == []

    def test_two_regions_importing_from_one_bucket_draw_a_warning(self) -> None:
        """A global list with FSx on in both Regions: one of them is not the bucket's Region."""
        loader = _loader(
            fsx_lustre={"enabled": True, "data_repository_associations": TWO_ASSOCIATIONS}
        )
        (warning,) = [message for message in loader.warnings if "import automatically" in message]
        assert warning.startswith(
            "FSx for Lustre file systems in us-east-1, us-west-2 import automatically from "
            "s3://datasets-bucket, but automatic import needs the bucket in the file system's "
            "own Region"
        )
        assert "fsx_lustre_regions.<region>.data_repository_associations" in warning

    @pytest.mark.parametrize(
        "blocks",
        [
            pytest.param(
                {
                    "fsx_lustre": {"enabled": True},
                    "fsx_lustre_regions": {
                        "us-east-1": {
                            "data_repository_associations": [
                                _association("/datasets", "s3://datasets-us-east-1/training")
                            ]
                        },
                        "us-west-2": {
                            "data_repository_associations": [
                                _association("/datasets", "s3://datasets-us-west-2/training")
                            ]
                        },
                    },
                },
                id="a-bucket-per-region",
            ),
            pytest.param(
                {
                    "fsx_lustre": {
                        "enabled": True,
                        "data_repository_associations": TWO_ASSOCIATIONS[1:],
                    }
                },
                id="export-only",
            ),
            pytest.param(
                {
                    "fsx_lustre": {
                        "enabled": True,
                        "data_repository_associations": TWO_ASSOCIATIONS,
                    },
                    "fsx_lustre_regions": {"us-west-2": {"enabled": False}},
                },
                id="fsx-off-in-the-other-region",
            ),
            pytest.param(
                {"fsx_lustre": {"data_repository_associations": TWO_ASSOCIATIONS}},
                id="fsx-off",
            ),
        ],
    )
    def test_no_warning_while_one_region_at_most_imports_from_a_bucket(
        self, blocks: dict[str, Any]
    ) -> None:
        loader = _loader(**blocks)
        assert not [message for message in loader.warnings if "import automatically" in message]

    def test_the_persistent_2_import_path_refusal_points_to_the_associations(self) -> None:
        with pytest.raises(
            ConfigValidationError,
            match=r"fsx_lustre\.import_path cannot be used with fsx_lustre\.deployment_type "
            r"PERSISTENT_2: .* Remove import_path and export_path and list the links in "
            r"fsx_lustre\.data_repository_associations instead",
        ):
            _loader(fsx_lustre={"deployment_type": "PERSISTENT_2", "import_path": "s3://b/in"})


# =============================================================================
# The regional stack: one AWS::FSx::DataRepositoryAssociation per entry
# =============================================================================

_ACCOUNT = "123456789012"
_REGION = "us-east-1"

#: One association per shape of its S3 property: import only (the defaults),
#: export only, both, and neither (no S3 property at all).
STACK_ASSOCIATIONS = [
    _association("/datasets", "s3://datasets-bucket/training"),
    _association(
        "/results",
        "s3://results-bucket/runs",
        auto_import=[],
        auto_export=["NEW", "CHANGED", "DELETED"],
        batch_import_metadata_on_create=False,
    ),
    _association(
        "/shared/",
        "s3://shared-bucket",
        auto_import=["NEW"],
        auto_export=["DELETED", "NEW"],
        imported_file_chunk_size_mib=2048,
    ),
    _association("/archive", "s3://archive-bucket/2026", auto_import=[]),
]


class _AssociationsConfig(MockConfigLoader):
    """The regional stack's config double with a PERSISTENT_2 file system and ``associations``."""

    def __init__(self, associations: list[dict[str, Any]]) -> None:
        super().__init__(fsx_enabled=True)
        self._associations = associations

    def get_fsx_lustre_config(self, region: str | None = None) -> dict[str, Any]:
        return {
            "enabled": True,
            "storage_capacity_gib": 2400,
            "deployment_type": "PERSISTENT_2",
            "file_system_type_version": "2.15",
            "per_unit_storage_throughput": 250,
            "data_compression_type": "LZ4",
            "import_path": None,
            "export_path": None,
            "auto_import_policy": "NEW_CHANGED_DELETED",
            "data_repository_associations": resolve_data_repository_associations(
                self._associations, PATH
            ),
        }


def _synth(associations: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """The resources of a regional stack synthesized with ``associations``."""
    app = cdk.App()
    with (
        patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as mock_docker,
        patch.object(
            rs.GCORegionalStack,
            "_create_helm_installer_lambda",
            _FsxStackFixtures._mock_helm_installer,
        ),
    ):
        mock_docker.return_value = MagicMock(
            image_uri=f"{_ACCOUNT}.dkr.ecr.{_REGION}.amazonaws.com/test:latest"
        )
        stack = rs.GCORegionalStack(
            app,
            name,
            config=_AssociationsConfig(associations),
            region=_REGION,
            auth_secret_arn=(
                f"arn:aws:secretsmanager:us-east-2:{_ACCOUNT}:secret:gco-test/api-gateway-auth-token"
            ),
            env=cdk.Environment(account=_ACCOUNT, region=_REGION),
        )
    resources: dict[str, Any] = assertions.Template.from_stack(stack).to_json()["Resources"]
    return resources


def _associations_of(resources: dict[str, Any]) -> dict[str, Any]:
    """The association resources among ``resources``, by logical ID."""
    return {
        logical_id: resource
        for logical_id, resource in resources.items()
        if resource["Type"] == "AWS::FSx::DataRepositoryAssociation"
    }


@pytest.fixture(scope="module")
def synthesized() -> dict[str, Any]:
    """One regional stack with :data:`STACK_ASSOCIATIONS`, shared by the tests below."""
    return _synth(STACK_ASSOCIATIONS, "test-fsx-data-repository-associations")


class TestRegionalStackAssociations:
    """What CloudFormation creates, and the logical IDs that keep it from replacing anything."""

    def test_each_entry_becomes_an_association_of_the_file_system(
        self, synthesized: dict[str, Any]
    ) -> None:
        file_systems = [
            logical_id
            for logical_id, resource in synthesized.items()
            if resource["Type"] == "AWS::FSx::FileSystem"
        ]
        assert file_systems == ["GCOFsxLustre"]
        by_path = {
            resource["Properties"]["FileSystemPath"]: resource["Properties"]
            for resource in _associations_of(synthesized).values()
        }
        common = {
            "FileSystemId": {"Ref": "GCOFsxLustre"},
            "Tags": [{"Key": "Project", "Value": "gco"}],
        }
        assert by_path == {
            "/datasets": {
                **common,
                "FileSystemPath": "/datasets",
                "DataRepositoryPath": "s3://datasets-bucket/training/",
                "BatchImportMetaDataOnCreate": True,
                "S3": {"AutoImportPolicy": {"Events": ["NEW", "CHANGED", "DELETED"]}},
            },
            "/results": {
                **common,
                "FileSystemPath": "/results",
                "DataRepositoryPath": "s3://results-bucket/runs/",
                "BatchImportMetaDataOnCreate": False,
                "S3": {"AutoExportPolicy": {"Events": ["NEW", "CHANGED", "DELETED"]}},
            },
            "/shared": {
                **common,
                "FileSystemPath": "/shared",
                "DataRepositoryPath": "s3://shared-bucket/",
                "BatchImportMetaDataOnCreate": True,
                "ImportedFileChunkSize": 2048,
                "S3": {
                    "AutoImportPolicy": {"Events": ["NEW"]},
                    "AutoExportPolicy": {"Events": ["NEW", "DELETED"]},
                },
            },
            "/archive": {
                **common,
                "FileSystemPath": "/archive",
                "DataRepositoryPath": "s3://archive-bucket/2026/",
                "BatchImportMetaDataOnCreate": True,
            },
        }

    def test_each_logical_id_is_a_hash_of_the_directory(self, synthesized: dict[str, Any]) -> None:
        """Pinned: a change to these names would replace every deployed association."""
        logical_ids = {
            resource["Properties"]["FileSystemPath"]: logical_id
            for logical_id, resource in _associations_of(synthesized).items()
        }
        assert logical_ids == {
            "/datasets": "FsxDataRepositoryAssociationcb6de1dbe4",
            "/results": "FsxDataRepositoryAssociation6e59d036a8",
            "/shared": "FsxDataRepositoryAssociationc39bdf6073",
            "/archive": "FsxDataRepositoryAssociation81c619711b",
        }
        assert data_repository_association_id("/") == "FsxDataRepositoryAssociation8a5edab282"

    def test_drift_detection_can_read_the_associations(self, synthesized: dict[str, Any]) -> None:
        """CloudFormation reads each resource with the drift Lambda's own credentials."""
        (policy,) = [
            resource
            for logical_id, resource in synthesized.items()
            if logical_id.startswith("DriftDetectionReadPolicy")
        ]
        actions: set[str] = set()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            granted = statement["Action"]
            actions.update([granted] if isinstance(granted, str) else granted)
        assert "fsx:DescribeDataRepositoryAssociations" in actions

    def test_reordering_the_list_changes_nothing(self, synthesized: dict[str, Any]) -> None:
        reordered = _synth(list(reversed(STACK_ASSOCIATIONS)), "test-fsx-dra-reordered")
        assert _associations_of(reordered) == _associations_of(synthesized)

    def test_the_synthesis_matrix_overlay_is_a_valid_configuration(self) -> None:
        """CI synthesizes this overlay of ``tests/_cdk_config_matrix.py`` for the whole app."""
        overrides = dict(CONFIGS)["fsx-persistent-2-data-repository-associations"]
        loader = ConfigLoader.from_context(load_context(overrides))
        for region in loader.get_regions():
            resolved = loader.get_fsx_lustre_config(region)
            assert resolved["deployment_type"] == "PERSISTENT_2"
            assert [
                entry["file_system_path"] for entry in resolved["data_repository_associations"]
            ] == [
                "/datasets",
                "/results",
            ]


# =============================================================================
# gco stacks fsx enable and status
# =============================================================================


def _cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context: dict[str, Any], *args: str):
    """Run ``gco <args>`` in a checkout whose cdk.json holds ``context``."""
    (tmp_path / "cdk.json").write_text(json.dumps({"context": context}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return CliRunner().invoke(cli, list(args))


def _written(tmp_path: Path) -> dict[str, Any]:
    context: dict[str, Any] = json.loads((tmp_path / "cdk.json").read_text(encoding="utf-8"))[
        "context"
    ]
    return context


class TestFsxCommands:
    """``enable`` keeps the list it has no option for; ``status`` shows it as it deploys."""

    def test_enable_keeps_the_list_and_drops_the_options_left_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        block = {
            "enabled": False,
            "deployment_type": "PERSISTENT_1",
            "per_unit_storage_throughput": 100,
            "data_repository_associations": TWO_ASSOCIATIONS,
        }
        result = _cli(
            tmp_path,
            monkeypatch,
            {"fsx_lustre": block},
            *("stacks", "fsx", "enable", "-y", "-d", "PERSISTENT_2", "-s", "2400"),
        )
        assert result.exit_code == 0, result.output
        written = _written(tmp_path)["fsx_lustre"]
        assert written == {
            "enabled": True,
            "storage_capacity_gib": 2400,
            "deployment_type": "PERSISTENT_2",
            "per_unit_storage_throughput": 250,
            "data_compression_type": "LZ4",
            "data_repository_associations": TWO_ASSOCIATIONS,
        }
        resolved = _loader(fsx_lustre=written).get_fsx_lustre_config()
        assert len(resolved["data_repository_associations"]) == 2

    def test_enable_for_a_region_keeps_that_regions_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = {
            "fsx_lustre": {"enabled": False, "data_repository_associations": TWO_ASSOCIATIONS},
            "fsx_lustre_regions": {
                "us-west-2": {"data_repository_associations": TWO_ASSOCIATIONS[1:]}
            },
        }
        result = _cli(
            tmp_path,
            monkeypatch,
            context,
            *("stacks", "fsx", "enable", "-y", "-r", "us-west-2", "-d", "PERSISTENT_2"),
        )
        assert result.exit_code == 0, result.output
        written = _written(tmp_path)
        assert written["fsx_lustre"] == context["fsx_lustre"]
        assert written["fsx_lustre_regions"]["us-west-2"]["enabled"] is True
        assert (
            written["fsx_lustre_regions"]["us-west-2"]["data_repository_associations"]
            == (TWO_ASSOCIATIONS[1:])
        )

    def test_enable_refuses_an_s3_link_on_persistent_2_and_names_the_associations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = _cli(
            tmp_path,
            monkeypatch,
            {"fsx_lustre": {"enabled": False}},
            *("stacks", "fsx", "enable", "-y", "-d", "PERSISTENT_2", "--import-path", "s3://b/in"),
        )
        assert result.exit_code == 1, result.output
        assert "list the links under data_repository_associations in cdk.json" in result.output
        assert _written(tmp_path)["fsx_lustre"] == {"enabled": False}

    def test_status_shows_the_list_as_the_loader_resolves_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        block = {
            "enabled": True,
            "deployment_type": "PERSISTENT_2",
            "data_repository_associations": TWO_ASSOCIATIONS,
        }
        result = _cli(
            tmp_path, monkeypatch, {"fsx_lustre": block}, "-o", "json", "stacks", "fsx", "status"
        )
        assert result.exit_code == 0, result.output
        shown = json.loads(result.stdout)["data_repository_associations"]
        resolved = _loader(fsx_lustre=block).get_fsx_lustre_config()
        assert shown == resolved["data_repository_associations"]

    def test_status_shows_a_regions_own_list(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = {
            "fsx_lustre": {"data_repository_associations": TWO_ASSOCIATIONS},
            "fsx_lustre_regions": {"us-west-2": {"data_repository_associations": []}},
        }
        result = _cli(
            tmp_path,
            monkeypatch,
            context,
            "-o",
            "json",
            "stacks",
            "fsx",
            "status",
            "-r",
            "us-west-2",
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["data_repository_associations"] == []

    def test_status_tables_each_association(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        block = {
            "deployment_type": "PERSISTENT_2",
            "data_repository_associations": [
                {**TWO_ASSOCIATIONS[0], "imported_file_chunk_size_mib": 2048},
                TWO_ASSOCIATIONS[1],
            ],
        }
        result = _cli(tmp_path, monkeypatch, {"fsx_lustre": block}, "stacks", "fsx", "status")
        assert result.exit_code == 0, result.output
        configuration, associations = result.output.split("Data repository associations (2):\n", 1)
        header, _, row = configuration.splitlines()[1:4]
        assert (
            dict(zip(header.split(), row.split(), strict=True))["DATA_REPOSITORY_ASSOCIATIONS"]
            == "2"
        )
        table = associations.splitlines()
        assert table[0].split() == [
            "FILE_SYSTEM_PATH",
            "DATA_REPOSITORY_PATH",
            "AUTO_IMPORT",
            "AUTO_EXPORT",
            "BATCH_IMPORT_METADATA_ON_CREATE",
            "IMPORTED_FILE_CHUNK_SIZE_MIB",
        ]
        assert table[2].split() == [
            "/datasets",
            "s3://datasets-bucket/training/",
            "NEW,",
            "CHANGED,",
            "DELETED",
            "off",
            "Yes",
            "2048",
        ]
        assert table[3].split() == [
            "/results",
            "s3://results-bucket/runs/",
            "off",
            "NEW,",
            "CHANGED,",
            "DELETED",
            "No",
            "-",
        ]

    def test_status_without_associations_has_no_association_table(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = _cli(
            tmp_path, monkeypatch, {"fsx_lustre": {"enabled": True}}, "stacks", "fsx", "status"
        )
        assert result.exit_code == 0, result.output
        assert "Data repository associations" not in result.output

    def test_status_reports_a_list_synth_would_refuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        block = {"data_repository_associations": [{"file_system_path": "/datasets"}]}
        result = _cli(tmp_path, monkeypatch, {"fsx_lustre": block}, "stacks", "fsx", "status")
        assert result.exit_code == 1, result.output
        assert (
            "Failed to get FSx config: data_repository_associations[0].data_repository_path "
            "is required"
        ) in result.output
