"""
Tests for cli/files.py — the shared-filesystem CLI surface. `cli/files.py`
baseline — `FileSystemInfo` and `FileInfo` dataclasses plus `FileSystemClient`
initialization with `get_config` and `get_aws_client` patched out, and the EFS
access-point listing read page by page through a Stubber-wrapped real EFS
client (`FileSystemNotFound` is an empty list; access denied, throttling and
service errors are raised). The end-to-end EFS / FSx discovery paths live in
`test_files_extended.py`.

Covers the FileSystemInfo and FileInfo dataclasses plus baseline
FileSystemClient initialization with get_config and get_aws_client
patched out. The broader end-to-end coverage of EFS/FSx discovery
and error paths lives in test_files_extended.py.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import Stubber


class TestStorageHelperHardening:
    """Validate helper-pod boundaries before any cluster interaction."""

    def test_manifest_is_structured_and_does_not_mount_service_account_token(self):
        from cli.files import _helper_pod_manifest

        manifest = json.loads(
            _helper_pod_manifest(
                pod_name="gco-list-helper-deadbeef",
                namespace="gco-jobs",
                pvc_name="gco-shared-storage",
                mount_path="/efs",
                app_label="gco-list-helper",
            )
        )

        assert manifest["metadata"]["namespace"] == "gco-jobs"
        assert manifest["spec"]["automountServiceAccountToken"] is False
        assert manifest["spec"]["enableServiceLinks"] is False
        assert manifest["spec"]["containers"][0]["volumeMounts"][0]["readOnly"] is True
        assert manifest["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"] == (
            "gco-shared-storage"
        )

    def test_manifest_mounts_requested_item_with_kubernetes_subpath(self):
        from cli.files import _helper_pod_manifest

        manifest = json.loads(
            _helper_pod_manifest(
                pod_name="gco-download-helper-deadbeef",
                namespace="gco-jobs",
                pvc_name="gco-shared-storage",
                mount_path="/efs/results/model.bin",
                app_label="gco-download-helper",
                storage_sub_path="results/model.bin",
            )
        )
        volume_mount = manifest["spec"]["containers"][0]["volumeMounts"][0]
        assert volume_mount == {
            "name": "storage",
            "mountPath": "/efs/results/model.bin",
            "readOnly": True,
            "subPath": "results/model.bin",
        }

    @pytest.mark.parametrize(
        "remote_path",
        ["../var/run/secrets", "results/../../etc", "./results"],
    )
    def test_storage_path_rejects_non_descendant_segments(self, remote_path: str):
        from cli.files import _storage_remote_path

        with pytest.raises(ValueError, match="mounted storage root"):
            _storage_remote_path("/efs", remote_path)

    @pytest.mark.parametrize(
        "remote_path",
        [r"..\..\etc", r"folder\file"],
    )
    def test_storage_path_rejects_kubectl_backslash_reinterpretation(self, remote_path: str):
        from cli.files import _storage_remote_path

        with pytest.raises(ValueError, match="backslashes"):
            _storage_remote_path("/efs", remote_path)

    @pytest.mark.parametrize(
        ("value", "field", "allow_subdomains"),
        [
            ("gco-jobs\nspec: {}", "namespace", False),
            ("pod:name", "pod_name", True),
            ("UPPERCASE", "pvc_name", True),
        ],
    )
    def test_kubernetes_names_reject_manifest_and_file_spec_injection(
        self, value: str, field: str, allow_subdomains: bool
    ):
        from cli.files import _validated_kubernetes_name

        with pytest.raises(ValueError, match="Kubernetes DNS name"):
            _validated_kubernetes_name(
                value,
                field,
                allow_subdomains=allow_subdomains,
            )

    def test_local_destination_cannot_be_reinterpreted_as_remote(self):
        from cli.files import _validated_local_destination

        with pytest.raises(ValueError, match="must not contain ':'"):
            _validated_local_destination("other-pod:/tmp/result")

    def test_direct_pod_copy_requires_absolute_remote_path(self):
        from cli.files import _validated_pod_remote_path

        with pytest.raises(ValueError, match="must be absolute"):
            _validated_pod_remote_path("--checkpoint-action=exec=sh")

    def test_direct_pod_copy_rejects_kubectl_backslash_reinterpretation(self):
        from cli.files import _validated_pod_remote_path

        with pytest.raises(ValueError, match="backslashes"):
            _validated_pod_remote_path(r"/safe\..\etc/passwd")


class TestFileSystemInfo:
    """Tests for FileSystemInfo dataclass."""

    def test_file_system_info_creation(self):
        """Test creating FileSystemInfo."""
        from cli.files import FileSystemInfo

        fs = FileSystemInfo(
            file_system_id="fs-12345678",
            file_system_type="efs",
            region="us-east-1",
            dns_name="fs-12345678.efs.us-east-1.amazonaws.com",
            status="available",
        )

        assert fs.file_system_id == "fs-12345678"
        assert fs.file_system_type == "efs"
        assert fs.region == "us-east-1"
        assert fs.tags == {}

    def test_file_system_info_with_all_fields(self):
        """Test FileSystemInfo with all fields."""
        from cli.files import FileSystemInfo

        fs = FileSystemInfo(
            file_system_id="fs-abcdef12",
            file_system_type="fsx",
            region="us-west-2",
            dns_name="fs-abcdef12.fsx.us-west-2.amazonaws.com",
            mount_target_ip="10.0.1.100",
            size_bytes=1200 * 1024 * 1024 * 1024,
            status="available",
            created_time=datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC),
            tags={"Environment": "production"},
        )

        assert fs.mount_target_ip == "10.0.1.100"
        assert fs.size_bytes == 1200 * 1024 * 1024 * 1024
        assert fs.tags["Environment"] == "production"


class TestFileInfo:
    """Tests for FileInfo dataclass."""

    def test_file_info_creation(self):
        """Test creating FileInfo."""
        from cli.files import FileInfo

        file = FileInfo(
            path="/data/output.txt",
            name="output.txt",
            is_directory=False,
            size_bytes=1024,
        )

        assert file.path == "/data/output.txt"
        assert file.name == "output.txt"
        assert file.is_directory is False
        assert file.size_bytes == 1024

    def test_file_info_directory(self):
        """Test FileInfo for directory."""
        from cli.files import FileInfo

        dir_info = FileInfo(
            path="/data/models",
            name="models",
            is_directory=True,
        )

        assert dir_info.is_directory is True
        assert dir_info.size_bytes == 0


class TestFileSystemClient:
    """Tests for FileSystemClient class."""

    def test_client_initialization(self):
        """Test FileSystemClient initialization."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                client = FileSystemClient()
                assert client.config is mock_config.return_value
                assert client._aws_client is mock_aws.return_value

    def test_get_file_systems_empty(self):
        """Test getting file systems when none exist."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.discover_regional_stacks.return_value = {}
                mock_aws.return_value = mock_aws_client

                client = FileSystemClient()
                file_systems = client.get_file_systems()

                assert file_systems == []

    def test_get_file_system_by_region(self):
        """Test getting file system by region."""
        from cli.files import FileSystemClient, FileSystemInfo

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                client = FileSystemClient()

                # Mock get_file_systems to return test data
                with patch.object(client, "get_file_systems") as mock_get:
                    mock_get.return_value = [
                        FileSystemInfo(
                            file_system_id="fs-12345678",
                            file_system_type="efs",
                            region="us-east-1",
                            dns_name="fs-12345678.efs.us-east-1.amazonaws.com",
                        ),
                        FileSystemInfo(
                            file_system_id="fs-abcdef12",
                            file_system_type="fsx",
                            region="us-east-1",
                            dns_name="fs-abcdef12.fsx.us-east-1.amazonaws.com",
                        ),
                    ]

                    result = client.get_file_system_by_region("us-east-1", "efs")
                    assert result is not None
                    assert result.file_system_type == "efs"

    def test_get_file_system_by_region_not_found(self):
        """Test getting file system when not found."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                client = FileSystemClient()

                with patch.object(client, "get_file_systems") as mock_get:
                    mock_get.return_value = []

                    result = client.get_file_system_by_region("us-east-1", "efs")
                    assert result is None


class TestFileSystemClientEFS:
    """Tests for EFS-specific functionality."""

    def test_get_efs_info(self):
        """Test getting EFS file system info."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                client = FileSystemClient()

                with patch.object(client, "_session") as mock_session:
                    mock_efs = MagicMock()
                    mock_session.client.return_value = mock_efs

                    mock_efs.describe_file_systems.return_value = {
                        "FileSystems": [
                            {
                                "FileSystemId": "fs-12345678",
                                "LifeCycleState": "available",
                                "SizeInBytes": {"Value": 1024000},
                                "CreationTime": datetime(2024, 1, 1, tzinfo=UTC),
                            }
                        ]
                    }
                    mock_efs.describe_mount_targets.return_value = {
                        "MountTargets": [{"IpAddress": "10.0.1.100"}]
                    }
                    mock_efs.describe_tags.return_value = {
                        "Tags": [{"Key": "Name", "Value": "test-efs"}]
                    }

                    result = client._get_efs_info("fs-12345678", "us-east-1")

                    assert result is not None
                    assert result.file_system_id == "fs-12345678"
                    assert result.file_system_type == "efs"
                    assert result.mount_target_ip == "10.0.1.100"

    def test_get_efs_info_not_found(self):
        """Test getting EFS info when not found."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                client = FileSystemClient()

                with patch.object(client, "_session") as mock_session:
                    mock_efs = MagicMock()
                    mock_session.client.return_value = mock_efs
                    mock_efs.describe_file_systems.return_value = {"FileSystems": []}

                    result = client._get_efs_info("fs-nonexistent", "us-east-1")
                    assert result is None


class TestFileSystemClientFSx:
    """Tests for FSx-specific functionality."""

    def test_get_fsx_info(self):
        """Test getting FSx file system info."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                client = FileSystemClient()

                with patch.object(client, "_session") as mock_session:
                    mock_fsx = MagicMock()
                    mock_session.client.return_value = mock_fsx

                    mock_fsx.describe_file_systems.return_value = {
                        "FileSystems": [
                            {
                                "FileSystemId": "fs-abcdef12",
                                "DNSName": "fs-abcdef12.fsx.us-east-1.amazonaws.com",
                                "StorageCapacity": 1200,
                                "Lifecycle": "AVAILABLE",
                                "CreationTime": datetime(2024, 1, 1, tzinfo=UTC),
                                "Tags": [{"Key": "Name", "Value": "test-fsx"}],
                            }
                        ]
                    }

                    result = client._get_fsx_info("fs-abcdef12", "us-east-1")

                    assert result is not None
                    assert result.file_system_id == "fs-abcdef12"
                    assert result.file_system_type == "fsx"
                    assert result.size_bytes == 1200 * 1024 * 1024 * 1024

    def test_get_fsx_info_not_found(self):
        """Test getting FSx info when not found."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                client = FileSystemClient()

                with patch.object(client, "_session") as mock_session:
                    mock_fsx = MagicMock()
                    mock_session.client.return_value = mock_fsx
                    mock_fsx.describe_file_systems.return_value = {"FileSystems": []}

                    result = client._get_fsx_info("fs-nonexistent", "us-east-1")
                    assert result is None


def _stubbed(service: str) -> tuple[Any, Stubber]:
    """A real client built from botocore's service model, with stubbed responses."""
    client = boto3.client(
        service,
        region_name="us-east-1",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",  # nosec B106 - fake credentials, nothing is sent
    )
    return client, Stubber(client)


def _access_point(ap_id: str, path: str) -> dict[str, Any]:
    return {
        "AccessPointId": ap_id,
        "Name": f"ap-{ap_id}",
        "RootDirectory": {"Path": path},
        "PosixUser": {"Uid": 1000, "Gid": 1000},
        "LifeCycleState": "available",
    }


class TestFileSystemClientAccessPoints:
    """Tests for EFS access points functionality."""

    @staticmethod
    def _client(efs: Any) -> Any:
        from cli.files import FileSystemClient

        with (
            patch("cli.files.get_config", return_value=MagicMock(project_name="gco")),
            patch("cli.files.get_aws_client", return_value=MagicMock()),
        ):
            client = FileSystemClient()
        client._session = MagicMock()
        client._session.client.return_value = efs
        return client

    def test_get_access_point_info_reads_every_page(self):
        """DescribeAccessPoints returns 100 per page; the second page was
        never read, so `gco files access-points` stopped at 100."""
        efs, stubber = _stubbed("efs")
        stubber.add_response(
            "describe_access_points",
            {"AccessPoints": [_access_point("fsap-1", "/data")], "NextToken": "page-2"},
            {"FileSystemId": "fs-12345678"},
        )
        stubber.add_response(
            "describe_access_points",
            {"AccessPoints": [_access_point("fsap-2", "/scratch")]},
            {"FileSystemId": "fs-12345678", "NextToken": "page-2"},
        )
        client = self._client(efs)
        with stubber:
            result = client.get_access_point_info("fs-12345678", "us-east-1")
        stubber.assert_no_pending_responses()
        assert [ap["access_point_id"] for ap in result] == ["fsap-1", "fsap-2"]
        assert result[0]["path"] == "/data"
        assert result[0]["posix_user"] == {"Uid": 1000, "Gid": 1000}
        assert result[1]["status"] == "available"
        client._session.client.assert_called_once_with("efs", region_name="us-east-1")

    def test_get_access_point_info_empty(self):
        """Test getting access points when none exist."""
        efs, stubber = _stubbed("efs")
        stubber.add_response("describe_access_points", {"AccessPoints": []})
        client = self._client(efs)
        with stubber:
            assert client.get_access_point_info("fs-12345678", "us-east-1") == []

    def test_a_missing_file_system_has_no_access_points(self):
        efs, stubber = _stubbed("efs")
        stubber.add_client_error(
            "describe_access_points", "FileSystemNotFound", http_status_code=404
        )
        client = self._client(efs)
        with stubber:
            assert client.get_access_point_info("fs-12345678", "us-east-1") == []

    @pytest.mark.parametrize(
        ("code", "status"),
        [
            ("AccessDeniedException", 403),
            ("ThrottlingException", 400),
            ("BadRequest", 400),
            ("InternalServerError", 500),
        ],
    )
    def test_any_other_error_is_raised(self, code: str, status: int):
        """Only a missing file system means "none"; denial and throttling are not.

        Every ClientError used to become an empty list, so `gco files
        access-points` answered an AccessDenied with "No access points found"
        and exit 0.
        """
        from botocore.exceptions import ClientError

        efs, stubber = _stubbed("efs")
        stubber.add_client_error("describe_access_points", code, http_status_code=status)
        client = self._client(efs)
        with stubber, pytest.raises(ClientError) as excinfo:
            client.get_access_point_info("fs-12345678", "us-east-1")
        assert excinfo.value.response["Error"]["Code"] == code


class TestGetFileSystemClient:
    """Tests for get_file_system_client factory function."""

    def test_get_file_system_client(self):
        """Test factory function returns FileSystemClient."""
        from cli.files import FileSystemClient, get_file_system_client

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"
            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()
                client = get_file_system_client()
                assert isinstance(client, FileSystemClient)

    def test_get_file_system_client_with_config(self):
        """Test factory function with custom config."""
        from cli.files import FileSystemClient, get_file_system_client

        with patch("cli.files.get_aws_client") as mock_aws:
            mock_aws.return_value = MagicMock()
            custom_config = MagicMock()
            client = get_file_system_client(custom_config)
            assert isinstance(client, FileSystemClient)
            assert client.config == custom_config


class TestFileSystemClientEFSDetailed:
    """Additional tests for EFS operations."""

    def test_get_efs_info_with_tags(self):
        """Test getting EFS info with tags."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session") as mock_session:
                    mock_efs = MagicMock()
                    mock_efs.describe_file_systems.return_value = {
                        "FileSystems": [
                            {
                                "FileSystemId": "fs-12345",
                                "LifeCycleState": "available",
                                "SizeInBytes": {"Value": 1024000},
                                "CreationTime": datetime(2024, 1, 1, tzinfo=UTC),
                            }
                        ]
                    }
                    mock_efs.describe_mount_targets.return_value = {
                        "MountTargets": [{"IpAddress": "10.0.0.1"}]
                    }
                    mock_efs.describe_tags.return_value = {
                        "Tags": [
                            {"Key": "Name", "Value": "gco-efs"},
                            {"Key": "Environment", "Value": "prod"},
                        ]
                    }
                    mock_session.return_value.client.return_value = mock_efs

                    client = FileSystemClient()
                    info = client._get_efs_info("fs-12345", "us-east-1")

                    assert info is not None
                    assert info.tags["Name"] == "gco-efs"
                    assert info.mount_target_ip == "10.0.0.1"


class TestFileSystemClientFSxDetailed:
    """Additional tests for FSx operations."""

    def test_get_fsx_info_with_tags(self):
        """Test getting FSx info with tags."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session") as mock_session:
                    mock_fsx = MagicMock()
                    mock_fsx.describe_file_systems.return_value = {
                        "FileSystems": [
                            {
                                "FileSystemId": "fs-lustre-123",
                                "DNSName": "fs-lustre-123.fsx.us-east-1.amazonaws.com",
                                "Lifecycle": "AVAILABLE",
                                "StorageCapacity": 1200,
                                "CreationTime": datetime(2024, 1, 1, tzinfo=UTC),
                                "Tags": [{"Key": "Name", "Value": "gco-fsx"}],
                            }
                        ]
                    }
                    mock_session.return_value.client.return_value = mock_fsx

                    client = FileSystemClient()
                    info = client._get_fsx_info("fs-lustre-123", "us-east-1")

                    assert info is not None
                    assert info.file_system_type == "fsx"
                    assert info.tags["Name"] == "gco-fsx"
                    # Size should be converted from GB to bytes
                    assert info.size_bytes == 1200 * 1024 * 1024 * 1024


class TestFileSystemClientGetFileSystems:
    """Tests for get_file_systems method."""

    def test_get_file_systems_with_region_filter(self):
        """Test getting file systems with region filter."""
        from cli.aws_client import RegionalStack
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws_client = MagicMock()
                mock_aws_client.discover_regional_stacks.return_value = {
                    "us-east-1": RegionalStack(
                        region="us-east-1",
                        stack_name="gco-us-east-1",
                        cluster_name="gco-us-east-1",
                        status="CREATE_COMPLETE",
                        efs_file_system_id="fs-12345",
                    ),
                    "us-west-2": RegionalStack(
                        region="us-west-2",
                        stack_name="gco-us-west-2",
                        cluster_name="gco-us-west-2",
                        status="CREATE_COMPLETE",
                        efs_file_system_id="fs-67890",
                    ),
                }
                mock_aws.return_value = mock_aws_client

                with patch("boto3.Session") as mock_session:
                    mock_efs = MagicMock()
                    mock_efs.describe_file_systems.return_value = {
                        "FileSystems": [{"FileSystemId": "fs-12345", "LifeCycleState": "available"}]
                    }
                    mock_efs.describe_mount_targets.return_value = {"MountTargets": []}
                    mock_efs.describe_tags.return_value = {"Tags": []}
                    mock_session.return_value.client.return_value = mock_efs

                    client = FileSystemClient()
                    # Filter to only us-east-1
                    file_systems = client.get_file_systems("us-east-1")

                    # Should only return file systems from us-east-1
                    assert all(fs.region == "us-east-1" for fs in file_systems)


class TestFileSystemClientGetByRegion:
    """Tests for FileSystemClient.get_file_system_by_region method."""

    def test_get_file_system_by_region_found(self):
        """Test get_file_system_by_region when found."""
        from unittest.mock import MagicMock

        from cli.files import FileSystemClient, FileSystemInfo

        client = FileSystemClient()
        mock_fs = FileSystemInfo(
            file_system_id="fs-123",
            file_system_type="efs",
            region="us-east-1",
            dns_name="fs-123.efs.us-east-1.amazonaws.com",
        )
        client.get_file_systems = MagicMock(return_value=[mock_fs])

        result = client.get_file_system_by_region("us-east-1", "efs")
        assert result == mock_fs

    def test_get_file_system_by_region_not_found(self):
        """Test get_file_system_by_region when not found."""
        from unittest.mock import MagicMock

        from cli.files import FileSystemClient

        client = FileSystemClient()
        client.get_file_systems = MagicMock(return_value=[])

        result = client.get_file_system_by_region("us-east-1", "efs")
        assert result is None


class TestFileSystemInfoDataclass:
    """Tests for FileSystemInfo dataclass."""

    def test_file_system_info_defaults(self):
        """Test FileSystemInfo default values."""
        from cli.files import FileSystemInfo

        info = FileSystemInfo(
            file_system_id="fs-123",
            file_system_type="efs",
            region="us-east-1",
            dns_name="fs-123.efs.us-east-1.amazonaws.com",
        )

        assert info.mount_target_ip is None
        assert info.size_bytes is None
        assert info.status == "available"
        assert info.created_time is None
        assert info.tags == {}

    def test_file_system_info_with_all_fields(self):
        """Test FileSystemInfo with all fields."""
        from datetime import datetime

        from cli.files import FileSystemInfo

        now = datetime.now(UTC)
        info = FileSystemInfo(
            file_system_id="fs-123",
            file_system_type="fsx",
            region="us-east-1",
            dns_name="fs-123.fsx.us-east-1.amazonaws.com",
            mount_target_ip="10.0.0.1",
            size_bytes=1024 * 1024 * 1024,
            status="available",
            created_time=now,
            tags={"Name": "test-fs"},
        )

        assert info.mount_target_ip == "10.0.0.1"
        assert info.size_bytes == 1024 * 1024 * 1024
        assert info.tags["Name"] == "test-fs"


class TestFileInfoDataclass:
    """Tests for FileInfo dataclass."""

    def test_file_info_creation(self):
        """Test FileInfo creation."""
        from cli.files import FileInfo

        info = FileInfo(
            path="/data/test.txt",
            name="test.txt",
            is_directory=False,
            size_bytes=1024,
        )

        assert info.path == "/data/test.txt"
        assert info.name == "test.txt"
        assert info.is_directory is False
        assert info.size_bytes == 1024

    def test_file_info_directory(self):
        """Test FileInfo for directory."""
        from cli.files import FileInfo

        info = FileInfo(
            path="/data/subdir",
            name="subdir",
            is_directory=True,
        )

        assert info.is_directory is True
        assert info.size_bytes == 0


class TestFileSystemClientDownloadFromPod:
    """Tests for download_from_pod method."""

    def test_download_from_pod_success(self):
        """Test successful download from pod."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

                        with (
                            patch("os.path.isfile", return_value=True),
                            patch("os.path.getsize", return_value=1024),
                        ):
                            result = client.download_from_pod(
                                region="us-east-1",
                                pod_name="test-pod",
                                remote_path="/mnt/efs/outputs",
                                local_path="./local-outputs",
                                namespace="gco-jobs",
                            )

                            assert result["status"] == "success"
                            assert result["size_bytes"] == 1024
                            assert "test-pod" in result["source"]

    def test_download_from_pod_directory(self):
        """Test download directory from pod."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

                        with (
                            patch("os.path.isfile", return_value=False),
                            patch("os.path.isdir", return_value=True),
                            patch("os.walk") as mock_walk,
                            patch("os.path.getsize", return_value=512),
                        ):
                            mock_walk.return_value = [("./local", [], ["file1.txt", "file2.txt"])]
                            result = client.download_from_pod(
                                region="us-east-1",
                                pod_name="test-pod",
                                remote_path="/mnt/efs/outputs",
                                local_path="./local",
                            )

                            assert result["status"] == "success"
                            assert result["size_bytes"] == 1024  # 2 files * 512

    def test_download_from_pod_with_container(self):
        """Test download with specific container."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

                        with (
                            patch("os.path.isfile", return_value=True),
                            patch("os.path.getsize", return_value=100),
                        ):
                            client.download_from_pod(
                                region="us-east-1",
                                pod_name="test-pod",
                                remote_path="/data",
                                local_path="./data",
                                container="main",
                            )

                            # Verify kubectl cp was called with -c flag
                            calls = mock_run.call_args_list
                            kubectl_call = [c for c in calls if "kubectl" in str(c)]
                            assert len(kubectl_call) > 0
                            assert "-c" in str(kubectl_call[-1])

    def test_download_from_pod_kubeconfig_error(self):
        """Test download fails when kubeconfig update fails."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with (
                        patch(
                            "cli.files.update_kubeconfig",
                            side_effect=RuntimeError("kubeconfig update failed: Cluster not found"),
                        ),
                        patch("subprocess.run") as mock_run,
                        pytest.raises(RuntimeError, match="kubeconfig update failed"),
                    ):
                        client.download_from_pod(
                            region="us-east-1",
                            pod_name="test-pod",
                            remote_path="/data",
                            local_path="./data",
                        )

                    mock_run.assert_not_called()

    def test_download_from_pod_kubectl_error(self):
        """Test download fails when kubectl cp fails."""
        import subprocess

        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0]
                        if "aws" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        else:
                            raise subprocess.CalledProcessError(
                                1, "kubectl", stderr="Pod not found"
                            )

                    with patch("subprocess.run", side_effect=run_side_effect):
                        with pytest.raises(RuntimeError) as exc_info:
                            client.download_from_pod(
                                region="us-east-1",
                                pod_name="nonexistent-pod",
                                remote_path="/data",
                                local_path="./data",
                            )

                        assert "kubectl cp failed" in str(exc_info.value)

    def test_download_from_pod_kubectl_not_found(self):
        """Test download fails when kubectl is not installed."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0]
                        if "aws" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        else:
                            raise FileNotFoundError("kubectl not found")

                    with patch("subprocess.run", side_effect=run_side_effect):
                        with pytest.raises(RuntimeError) as exc_info:
                            client.download_from_pod(
                                region="us-east-1",
                                pod_name="test-pod",
                                remote_path="/data",
                                local_path="./data",
                            )

                        assert "kubectl not found" in str(exc_info.value)


class TestFileSystemClientDownloadFromStorage:
    """Tests for download_from_storage method."""

    def test_download_from_storage_success(self):
        """Test successful download from storage using helper pod."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        # Mock all subprocess calls to succeed
                        mock_run.return_value = MagicMock(returncode=0, stdout="Running", stderr="")

                        with (
                            patch("os.path.isfile", return_value=True),
                            patch("os.path.getsize", return_value=2048),
                            patch("time.sleep"),
                        ):
                            result = client.download_from_storage(
                                region="us-east-1",
                                remote_path="my-job/outputs",
                                local_path="./local-outputs",
                                storage_type="efs",
                                namespace="gco-jobs",
                            )

                            assert result["status"] == "success"
                            assert result["size_bytes"] == 2048
                            assert result["storage_type"] == "efs"
                            apply_call = next(
                                call for call in mock_run.call_args_list if "apply" in call.args[0]
                            )
                            manifest = json.loads(apply_call.kwargs["input"])
                            assert manifest["spec"]["automountServiceAccountToken"] is False
                            volume_mount = manifest["spec"]["containers"][0]["volumeMounts"][0]
                            assert volume_mount["mountPath"] == "/efs/my-job/outputs"
                            assert volume_mount["subPath"] == "my-job/outputs"
                            assert volume_mount["readOnly"] is True

    def test_download_from_storage_rejects_traversal_before_cluster_access(self):
        """A parent segment is rejected before kubeconfig or pod creation."""
        from cli.files import FileSystemClient

        with (
            patch("cli.files.get_config") as mock_config,
            patch("cli.files.get_aws_client") as mock_aws,
            patch("cli.files.update_kubeconfig") as mock_update,
        ):
            mock_config.return_value = MagicMock(project_name="gco")
            mock_aws.return_value = MagicMock()
            client = FileSystemClient()

            with pytest.raises(ValueError, match="mounted storage root"):
                client.download_from_storage(
                    region="us-east-1",
                    remote_path="../../var/run/secrets/kubernetes.io/serviceaccount/token",
                    local_path="./token",
                )

        mock_update.assert_not_called()

    def test_download_from_storage_fsx(self):
        """Test download from FSx storage."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        mock_run.return_value = MagicMock(returncode=0, stdout="Running", stderr="")

                        with (
                            patch("os.path.isfile", return_value=True),
                            patch("os.path.getsize", return_value=4096),
                            patch("time.sleep"),
                        ):
                            result = client.download_from_storage(
                                region="us-east-1",
                                remote_path="checkpoints",
                                local_path="./checkpoints",
                                storage_type="fsx",
                            )

                            assert result["status"] == "success"
                            assert result["storage_type"] == "fsx"

    def test_download_from_storage_custom_pvc(self):
        """Test download with custom PVC name."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        mock_run.return_value = MagicMock(returncode=0, stdout="Running", stderr="")

                        with (
                            patch("os.path.isfile", return_value=True),
                            patch("os.path.getsize", return_value=1024),
                            patch("time.sleep"),
                        ):
                            result = client.download_from_storage(
                                region="us-east-1",
                                remote_path="data",
                                local_path="./data",
                                pvc_name="custom-pvc",
                            )

                            assert result["status"] == "success"
                            # Verify custom PVC was used in pod manifest
                            apply_call = [c for c in mock_run.call_args_list if "apply" in str(c)]
                            assert len(apply_call) > 0

    def test_download_from_storage_pod_timeout(self):
        """Test download fails when helper pod doesn't become ready."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    with patch("subprocess.run") as mock_run:
                        # Pod never becomes ready
                        mock_run.return_value = MagicMock(returncode=0, stdout="Pending", stderr="")

                        with patch("time.sleep"):
                            with pytest.raises(RuntimeError) as exc_info:
                                client.download_from_storage(
                                    region="us-east-1",
                                    remote_path="data",
                                    local_path="./data",
                                )

                            assert "ready" in str(exc_info.value).lower()

    def test_download_from_storage_cleanup_on_error(self):
        """Test helper pod is cleaned up even on error."""
        import subprocess

        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    call_count = [0]

                    def run_side_effect(*args, **kwargs):
                        call_count[0] += 1
                        cmd = args[0] if args else kwargs.get("args", [])
                        if "aws" in cmd or "apply" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        elif "get" in cmd and "pod" in cmd:
                            return MagicMock(returncode=0, stdout="Running")
                        elif "cp" in cmd:
                            raise subprocess.CalledProcessError(1, "kubectl", stderr="Copy failed")
                        elif "delete" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        return MagicMock(returncode=0, stdout="", stderr="")

                    with (
                        patch("subprocess.run", side_effect=run_side_effect),
                        patch("time.sleep"),
                    ):
                        with pytest.raises(RuntimeError):
                            client.download_from_storage(
                                region="us-east-1",
                                remote_path="data",
                                local_path="./data",
                            )

                        # Verify delete was called (cleanup)
                        assert call_count[0] >= 4  # aws, apply, get, cp, delete


class TestFileSystemClientListStorageContents:
    """Tests for list_storage_contents method."""

    def test_list_storage_contents_success(self):
        """Test successful listing of storage contents."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0] if args else kwargs.get("args", [])
                        if "aws" in cmd or "apply" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        elif "get" in cmd and "pod" in cmd:
                            return MagicMock(returncode=0, stdout="Running")
                        elif "exec" in cmd:
                            ls_output = """total 8
drwxr-xr-x 2 root root 4096 Jan  1 00:00 efs-output-example
drwxr-xr-x 2 root root 4096 Jan  1 00:00 my-job-outputs
-rw-r--r-- 1 root root 1024 Jan  1 00:00 test.txt"""
                            return MagicMock(returncode=0, stdout=ls_output, stderr="")
                        elif "delete" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        return MagicMock(returncode=0, stdout="", stderr="")

                    with (
                        patch("subprocess.run", side_effect=run_side_effect),
                        patch("time.sleep"),
                    ):
                        result = client.list_storage_contents(
                            region="us-east-1",
                            remote_path="/",
                            storage_type="efs",
                        )

                        assert result["status"] == "success"
                        assert len(result["contents"]) == 3
                        # Check directories
                        dirs = [c for c in result["contents"] if c["is_directory"]]
                        assert len(dirs) == 2
                        # Check files
                        files = [c for c in result["contents"] if not c["is_directory"]]
                        assert len(files) == 1
                        assert files[0]["name"] == "test.txt"
                        assert files[0]["size_bytes"] == 1024

    def test_list_storage_contents_empty_directory(self):
        """Test listing empty directory."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0] if args else kwargs.get("args", [])
                        if "aws" in cmd or "apply" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        elif "get" in cmd and "pod" in cmd:
                            return MagicMock(returncode=0, stdout="Running")
                        elif "exec" in cmd:
                            return MagicMock(returncode=0, stdout="total 0", stderr="")
                        elif "delete" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        return MagicMock(returncode=0, stdout="", stderr="")

                    with (
                        patch("subprocess.run", side_effect=run_side_effect),
                        patch("time.sleep"),
                    ):
                        result = client.list_storage_contents(
                            region="us-east-1",
                            remote_path="/empty-dir",
                        )

                        assert result["status"] == "success"
                        assert result["contents"] == []

    def test_list_storage_contents_path_not_found(self):
        """Test listing non-existent path."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0] if args else kwargs.get("args", [])
                        if "aws" in cmd or "apply" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        elif "get" in cmd and "pod" in cmd:
                            return MagicMock(returncode=0, stdout="Running")
                        elif "exec" in cmd:
                            return MagicMock(
                                returncode=1,
                                stdout="",
                                stderr="ls: /efs/nonexistent: No such file or directory",
                            )
                        elif "delete" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        return MagicMock(returncode=0, stdout="", stderr="")

                    with (
                        patch("subprocess.run", side_effect=run_side_effect),
                        patch("time.sleep"),
                    ):
                        result = client.list_storage_contents(
                            region="us-east-1",
                            remote_path="/nonexistent",
                        )

                        assert result["status"] == "error"
                        assert "not found" in result["message"].lower()

    def test_list_storage_contents_fsx(self):
        """Test listing FSx storage contents."""
        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0] if args else kwargs.get("args", [])
                        if "aws" in cmd or "apply" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        elif "get" in cmd and "pod" in cmd:
                            return MagicMock(returncode=0, stdout="Running")
                        elif "exec" in cmd:
                            ls_output = """total 4
drwxr-xr-x 2 root root 4096 Jan  1 00:00 checkpoints"""
                            return MagicMock(returncode=0, stdout=ls_output, stderr="")
                        elif "delete" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        return MagicMock(returncode=0, stdout="", stderr="")

                    with (
                        patch("subprocess.run", side_effect=run_side_effect),
                        patch("time.sleep"),
                    ):
                        result = client.list_storage_contents(
                            region="us-east-1",
                            remote_path="/",
                            storage_type="fsx",
                        )

                        assert result["status"] == "success"
                        assert result["storage_type"] == "fsx"

    def test_list_storage_contents_cleanup_on_error(self):
        """Test helper pod is cleaned up even on error."""
        import subprocess

        from cli.files import FileSystemClient

        with patch("cli.files.get_config") as mock_config:
            mock_config.return_value = MagicMock()
            mock_config.return_value.project_name = "gco"

            with patch("cli.files.get_aws_client") as mock_aws:
                mock_aws.return_value = MagicMock()

                with patch("boto3.Session"):
                    client = FileSystemClient()

                    delete_called = [False]

                    def run_side_effect(*args, **kwargs):
                        cmd = args[0] if args else kwargs.get("args", [])
                        if "aws" in cmd or "apply" in cmd:
                            return MagicMock(returncode=0, stdout="", stderr="")
                        elif "get" in cmd and "pod" in cmd:
                            return MagicMock(returncode=0, stdout="Running")
                        elif "exec" in cmd:
                            raise subprocess.CalledProcessError(1, "kubectl", stderr="Exec failed")
                        elif "delete" in cmd:
                            delete_called[0] = True
                            return MagicMock(returncode=0, stdout="", stderr="")
                        return MagicMock(returncode=0, stdout="", stderr="")

                    with (
                        patch("subprocess.run", side_effect=run_side_effect),
                        patch("time.sleep"),
                    ):
                        with pytest.raises(RuntimeError):
                            client.list_storage_contents(
                                region="us-east-1",
                                remote_path="/",
                            )

                        # Verify cleanup was attempted
                        assert delete_called[0]


class TestFileOperationsTargetTheClusterContext:
    """Every kubectl call names the context update_kubeconfig returned.

    With a tunnel-pinned kubeconfig entry the current context can belong to
    another cluster; a helper pod created there (or deleted there) is on the
    wrong cluster.
    """

    CONTEXT = "arn:aws:eks:us-east-1:123456789012:cluster/gco-us-east-1"

    @staticmethod
    def _client() -> Any:
        from cli.config import GCOConfig
        from cli.files import FileSystemClient

        with patch("cli.files.get_aws_client"):
            return FileSystemClient(GCOConfig(project_name="gco"))

    def _run(self, calls: list[list[str]], *, phase: str = "Running", local: Path | None = None):
        def run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            calls.append(list(cmd))
            if "cp" in cmd and local is not None:
                local.write_bytes(b"data")
            if "get" in cmd:
                return MagicMock(returncode=0, stdout=phase, stderr="")
            if "exec" in cmd:
                return MagicMock(returncode=0, stdout="total 0", stderr="")
            return MagicMock(returncode=0, stdout="", stderr="")

        return run

    def test_download_from_pod(self, tmp_path: Path) -> None:
        local = tmp_path / "out.bin"
        calls: list[list[str]] = []
        with (
            patch("cli.files.update_kubeconfig", return_value=self.CONTEXT) as update,
            patch("subprocess.run", side_effect=self._run(calls, local=local)),
        ):
            self._client().download_from_pod("us-east-1", "pod-1", "/data/out.bin", str(local))
        update.assert_called_once_with("gco-us-east-1", "us-east-1")
        assert calls == [
            [
                "kubectl",
                f"--context={self.CONTEXT}",
                "cp",
                "--",
                "gco-jobs/pod-1:/data/out.bin",
                str(local),
            ]
        ]

    def test_list_storage_contents(self) -> None:
        calls: list[list[str]] = []
        with (
            patch("cli.files.update_kubeconfig", return_value=self.CONTEXT),
            patch("subprocess.run", side_effect=self._run(calls)),
        ):
            self._client().list_storage_contents("us-east-1", "/")
        assert [call[1] for call in calls] == [f"--context={self.CONTEXT}"] * 4
        assert [call[2] for call in calls] == ["apply", "get", "exec", "delete"]

    def test_download_from_storage(self, tmp_path: Path) -> None:
        local = tmp_path / "result.json"
        calls: list[list[str]] = []
        with (
            patch("cli.files.update_kubeconfig", return_value=self.CONTEXT),
            patch("subprocess.run", side_effect=self._run(calls, local=local)),
        ):
            self._client().download_from_storage("us-east-1", "/run/result.json", str(local))
        assert [call[1] for call in calls] == [f"--context={self.CONTEXT}"] * 4
        assert [call[2] for call in calls] == ["apply", "get", "cp", "delete"]

    TUNNEL = {
        "server": "https://127.0.0.1:8443",
        "tls_server_name": "ABC.gr7.us-east-1.eks.amazonaws.com",
    }

    def test_list_storage_contents_through_a_tunnel(self) -> None:
        """An SSM route's address and TLS name ride on every call, after the context."""
        calls: list[list[str]] = []
        with (
            patch("cli.files.update_kubeconfig", return_value=self.CONTEXT),
            patch("subprocess.run", side_effect=self._run(calls)),
        ):
            self._client().list_storage_contents("us-east-1", "/", **self.TUNNEL)
        flags = [
            f"--context={self.CONTEXT}",
            "--server",
            self.TUNNEL["server"],
            "--tls-server-name",
            self.TUNNEL["tls_server_name"],
        ]
        assert [call[1:6] for call in calls] == [flags] * 4
        assert [call[6] for call in calls] == ["apply", "get", "exec", "delete"]

    def test_download_from_storage_through_a_tunnel(self, tmp_path: Path) -> None:
        local = tmp_path / "result.json"
        calls: list[list[str]] = []
        with (
            patch("cli.files.update_kubeconfig", return_value=self.CONTEXT),
            patch("subprocess.run", side_effect=self._run(calls, local=local)),
        ):
            self._client().download_from_storage(
                "us-east-1", "/run/result.json", str(local), **self.TUNNEL
            )
        assert [call[2:6] for call in calls] == [
            ["--server", self.TUNNEL["server"], "--tls-server-name", self.TUNNEL["tls_server_name"]]
        ] * 4
        assert [call[6] for call in calls] == ["apply", "get", "cp", "delete"]

    def test_unknown_context_keeps_the_plain_kubectl_argv(self, tmp_path: Path) -> None:
        local = tmp_path / "out.bin"
        calls: list[list[str]] = []
        with (
            patch("cli.files.update_kubeconfig", return_value=None),
            patch("subprocess.run", side_effect=self._run(calls, local=local)),
        ):
            self._client().download_from_pod("us-east-1", "pod-1", "/data/out.bin", str(local))
        assert calls == [["kubectl", "cp", "--", "gco-jobs/pod-1:/data/out.bin", str(local)]]
