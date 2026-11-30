"""
Tests for cli/aws_client.py — the CLI's AWS/API client layer.
`cli/aws_client.GCOAWSClient` — `RegionalStack` and `ApiEndpoint` dataclasses,
TTL-based endpoint and stack discovery (with force-refresh and invalidation),
SigV4-signed request plumbing, and every higher-level helper: regional job CRUD
(list / get / logs / events / pods / metrics / retry / delete / bulk-delete),
global aggregation endpoints,
[ALB](https://docs.aws.amazon.com/elasticloadbalancing/latest/application/introduction.html)
endpoint discovery, retry / backoff on transient errors, the
regional-vs-API-Gateway routing toggle, and `ManifestSubmissionError`: a
non-2xx manifest submission raises it with the API's own message unchanged, its
status code and the per-resource outcomes attached, and `nothing_created()`
true only for a 4xx whose every reported resource failed or that reports none
(a 5xx is never proof). Every method that reads a JSON answer raises
`APIRequestError` for a non-2xx response, carrying the API's own message by
body shape (`error`, `message`, `detail`, API Gateway's IAM denial under
`Message`, a non-JSON body's text, else the status line) without the request
material API Gateway quotes, and stays a `requests.HTTPError` with `response`
set; `JobManager` still reads a 404 off it to fall back to the TrainJob route,
and a refused global listing reads as the aggregator's reason.

Covers the RegionalStack and ApiEndpoint dataclasses, the cached
GCOAWSClient (TTL-based endpoint and stack discovery with force-refresh
and invalidation), SigV4-signed request plumbing, and every higher-level
helper the CLI calls: regional job CRUD (list/get/logs/events/pods/
metrics/retry/delete/bulk-delete), global aggregation endpoints
(/api/v1/global/jobs|health|status and bulk-delete), ALB endpoint
discovery, retry/backoff on transient errors, and the regional-vs-API
Gateway routing toggle. Heavy use of boto3.Session and cli.aws_client._http_request
mocking; every test stubs get_config to avoid reading real CDK context.
"""

import json
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest


def _api_response(status: int, body: bytes, reason: str | None = None) -> Any:
    """A ``requests.Response`` as the HTTP client returns one, with its body read."""
    from http import HTTPStatus

    import requests

    response = requests.Response()
    response.status_code = status
    response.reason = HTTPStatus(status).phrase if reason is None else reason
    response.url = "https://api.example.com/prod/api/v1/x"
    response._content = body
    return response


def _cache_regional_endpoint(client: Any, region: str) -> None:
    """Install a fresh regional endpoint without CloudFormation discovery."""
    from cli.aws_client import ApiEndpoint

    client._regional_api_cache[region] = ApiEndpoint(
        url=f"https://regional.execute-api.{region}.amazonaws.com/prod",
        region=region,
        api_id="regional",
        is_regional=True,
    )
    client._regional_api_cached_at[region] = time.time()


class TestRegionalStack:
    """Tests for RegionalStack dataclass."""

    def test_regional_stack_creation(self):
        """Test creating RegionalStack."""
        from cli.aws_client import RegionalStack

        stack = RegionalStack(
            region="us-east-1",
            stack_name="gco-us-east-1",
            cluster_name="gco-us-east-1",
            status="CREATE_COMPLETE",
        )

        assert stack.region == "us-east-1"
        assert stack.stack_name == "gco-us-east-1"
        assert stack.status == "CREATE_COMPLETE"
        assert stack.api_endpoint is None
        assert stack.efs_file_system_id is None

    def test_regional_stack_with_file_systems(self):
        """Test RegionalStack with file system IDs."""
        from cli.aws_client import RegionalStack

        stack = RegionalStack(
            region="us-west-2",
            stack_name="gco-us-west-2",
            cluster_name="gco-us-west-2",
            status="CREATE_COMPLETE",
            efs_file_system_id="fs-12345678",
            fsx_file_system_id="fs-abcdef12",
        )

        assert stack.efs_file_system_id == "fs-12345678"
        assert stack.fsx_file_system_id == "fs-abcdef12"


class TestApiEndpoint:
    """Tests for ApiEndpoint dataclass."""

    def test_api_endpoint_creation(self):
        """Test creating ApiEndpoint."""
        from cli.aws_client import ApiEndpoint

        endpoint = ApiEndpoint(
            url="https://abc123.execute-api.us-east-2.amazonaws.com/prod",
            region="us-east-2",
            api_id="abc123",
        )

        assert endpoint.url.startswith("https://")
        assert endpoint.region == "us-east-2"
        assert endpoint.api_id == "abc123"


class TestGCOAWSClient:
    """Tests for GCOAWSClient class."""

    def test_client_initialization(self):
        """Test client initialization."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                api_gateway_region="us-east-2",
                cache_ttl_seconds=300,
            )
            client = GCOAWSClient()
            # The default constructor resolves the process-wide config and starts
            # with cold caches; a MagicMock config never opts into regional mode.
            assert client.config is mock_config.return_value
            assert client._use_regional_api is False
            assert client._api_endpoint_cache is None
            assert client._regional_stacks_cache is None

    def test_cache_validity_no_timestamp(self):
        """Test cache validity when no timestamp set."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
            assert client._is_cache_valid() is False

    def test_cache_validity_valid(self):
        """Test cache validity when cache is fresh."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
            client._cache_timestamp = time.time()
            assert client._is_cache_valid() is True

    def test_cache_validity_expired(self):
        """Test cache validity when cache is expired."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
            client._cache_timestamp = time.time() - 400  # Expired
            assert client._is_cache_valid() is False

    def test_invalidate_cache(self):
        """Test cache invalidation."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
            client._cache_timestamp = time.time()
            client._api_endpoint_cache = MagicMock()
            client._regional_stacks_cache = {"us-east-1": MagicMock()}

            client._invalidate_cache()

            assert client._cache_timestamp is None
            assert client._api_endpoint_cache is None
            assert client._regional_stacks_cache is None


class TestGetAWSClient:
    """Tests for get_aws_client factory function."""

    def test_get_aws_client(self):
        """Test factory function returns GCOAWSClient."""
        from cli.aws_client import GCOAWSClient, get_aws_client

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = get_aws_client()
            assert isinstance(client, GCOAWSClient)

    def test_get_aws_client_with_config(self):
        """Test factory function with custom config."""
        from cli.aws_client import GCOAWSClient, get_aws_client

        custom_config = MagicMock(cache_ttl_seconds=600)
        client = get_aws_client(custom_config)
        assert isinstance(client, GCOAWSClient)
        assert client.config == custom_config


class TestGCOAWSClientApiEndpoint:
    """Tests for get_api_endpoint method."""

    def test_get_api_endpoint_success(self):
        """Test successful API endpoint retrieval."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                api_gateway_region="us-east-1",
                api_gateway_stack_name="gco-api-gateway",
                cache_ttl_seconds=300,
            )

            mock_cfn = MagicMock()
            mock_cfn.describe_stacks.return_value = {
                "Stacks": [
                    {
                        "Outputs": [
                            {
                                "OutputKey": "ApiEndpoint",
                                "OutputValue": "https://abc123.execute-api.us-east-1.amazonaws.com/prod/",
                            }
                        ]
                    }
                ]
            }

            with patch("boto3.Session") as mock_session:
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                endpoint = client.get_api_endpoint()

                assert endpoint.url == "https://abc123.execute-api.us-east-1.amazonaws.com/prod"
                assert endpoint.api_id == "abc123"

    def test_get_api_endpoint_cached(self):
        """Test API endpoint returns cached value."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            client = GCOAWSClient()
            client._api_endpoint_cache = ApiEndpoint(
                url="https://cached.execute-api.us-east-1.amazonaws.com/prod",
                region="us-east-1",
                api_id="cached",
            )
            client._cache_timestamp = time.time()

            endpoint = client.get_api_endpoint()

            assert endpoint.api_id == "cached"

    def test_get_api_endpoint_no_output(self):
        """Test API endpoint raises error when output not found."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                api_gateway_region="us-east-1",
                api_gateway_stack_name="gco-api-gateway",
                cache_ttl_seconds=300,
            )

            mock_cfn = MagicMock()
            mock_cfn.describe_stacks.return_value = {"Stacks": [{"Outputs": []}]}

            with patch("boto3.Session") as mock_session:
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()

                with pytest.raises(RuntimeError, match="Failed to get API endpoint"):
                    client.get_api_endpoint()


class TestGCOAWSClientRegionalStacks:
    """Tests for discover_regional_stacks method."""

    def test_get_regional_stack(self):
        """Test getting a specific regional stack."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            client = GCOAWSClient()
            client._regional_stacks_cache = {
                "us-east-1": RegionalStack(
                    region="us-east-1",
                    stack_name="gco-us-east-1",
                    cluster_name="gco-us-east-1",
                    status="CREATE_COMPLETE",
                )
            }
            client._cache_timestamp = time.time()

            stack = client.get_regional_stack("us-east-1")
            assert stack is not None
            assert stack.region == "us-east-1"

    def test_get_regional_stack_not_found(self):
        """Test getting a non-existent regional stack."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with patch("boto3.Session"):
                client = GCOAWSClient()
                client._regional_stacks_cache = {}
                client._cache_timestamp = time.time()

                stack = client.get_regional_stack("eu-central-1")
                assert stack is None


class TestGCOAWSClientRequests:
    """Tests for authenticated request methods."""

    def test_make_authenticated_request(self):
        """Test making authenticated request."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")

                assert response.status_code == 200
                mock_request.assert_called_once()
                assert mock_request.call_args.kwargs["stream"] is False

    def test_make_authenticated_request_streams_response_body(self):
        """Streaming requests leave the body unbuffered and allow regional idle gaps."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_session.return_value.get_credentials.return_value = MagicMock()
                mock_request.return_value = MagicMock(status_code=200)

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request(
                    "POST",
                    "/inference/ep/v1/completions",
                    body={"prompt": "hello", "stream": True},
                    stream=True,
                )

                assert response.status_code == 200
                assert mock_request.call_args.kwargs["stream"] is True
                assert mock_request.call_args.kwargs["timeout"] == (10, 310)

    def test_submit_manifests(self):
        """Test submitting manifests."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.ok = True
                mock_response.status_code = 200
                mock_response.json.return_value = {"success": True}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.submit_manifests(
                    manifests=[{"apiVersion": "v1", "kind": "ConfigMap"}],
                    namespace="default",
                )

                assert result["success"] is True

    def test_submit_manifests_error_with_resources(self):
        """Test submitting manifests with error response containing resource details."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 400
                mock_response.reason = "Bad Request"
                mock_response.json.return_value = {
                    "success": False,
                    "resources": [
                        {
                            "name": "my-job",
                            "status": "failed",
                            "message": 'jobs.batch "my-job" already exists',
                        }
                    ],
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                with pytest.raises(RuntimeError, match=r"my-job.*already exists"):
                    client.submit_manifests(
                        manifests=[{"apiVersion": "batch/v1", "kind": "Job"}],
                        namespace="default",
                    )

    def test_submit_manifests_error_carries_status_and_resource_outcomes(self):
        """The error keeps the API's message and attaches the evidence a caller
        needs to know whether anything was created."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient, ManifestSubmissionError

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_session.return_value.get_credentials.return_value = MagicMock()
                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 400
                mock_response.reason = "Bad Request"
                mock_response.json.return_value = {
                    "success": False,
                    "resources": [
                        {
                            "name": "my-job",
                            "status": "failed",
                            "message": "Manifest 1 validation failed: no toleration",
                        },
                        "not-a-resource",
                    ],
                }
                mock_request.return_value = mock_response
                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod", region="us-east-1", api_id="test"
                )
                client._cache_timestamp = time.time()
                with pytest.raises(ManifestSubmissionError) as excinfo:
                    client.submit_manifests(manifests=[{"kind": "Job"}], namespace="default")
                error = excinfo.value
                assert isinstance(error, RuntimeError)
                assert str(error) == "my-job: Manifest 1 validation failed: no toleration"
                assert error.status_code == 400
                assert error.resources == [
                    {
                        "name": "my-job",
                        "status": "failed",
                        "message": "Manifest 1 validation failed: no toleration",
                    }
                ]
                assert error.nothing_created() is True

    def test_manifest_submission_error_proof_of_non_creation(self):
        from cli.aws_client import ManifestSubmissionError

        failed = {"name": "a", "status": "failed"}
        created = {"name": "b", "status": "created"}
        # A 4xx with every resource failed, or with none reported, created nothing.
        assert ManifestSubmissionError(400, "x", [failed]).nothing_created() is True
        assert ManifestSubmissionError(403, "forbidden", []).nothing_created() is True
        assert ManifestSubmissionError(400, "x", None).nothing_created() is True
        # A 4xx that reports an applied resource did create something.
        assert ManifestSubmissionError(400, "x", [created, failed]).nothing_created() is False
        # A 5xx is never proof: the apply may have run before the answer failed.
        assert ManifestSubmissionError(502, "bad gateway", []).nothing_created() is False
        assert ManifestSubmissionError(500, "boom", [failed]).nothing_created() is False
        # Non-dict entries are dropped rather than trusted.
        assert ManifestSubmissionError(400, "x", ["junk", failed]).resources == [failed]

    def test_submit_manifests_error_with_message(self):
        """Test submitting manifests with simple error message."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 401
                mock_response.reason = "Unauthorized"
                mock_response.json.return_value = {"message": "Invalid credentials"}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                with pytest.raises(RuntimeError, match="Invalid credentials"):
                    client.submit_manifests(
                        manifests=[{"apiVersion": "v1", "kind": "ConfigMap"}],
                        namespace="default",
                    )

    def test_get_jobs(self):
        """Test getting jobs."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "jobs": [{"name": "job1", "status": "running"}],
                    "total": 1,
                    "count": 1,
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                envelope = client.get_jobs(namespace="default")

                assert envelope["total"] == 1
                assert envelope["jobs"][0]["name"] == "job1"

    def test_get_job_details(self):
        """Test getting job details."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {"name": "test-job", "status": "completed"}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                details = client.get_job_details("test-job", "default")

                assert details["name"] == "test-job"

    def test_get_job_logs(self):
        """Test getting job logs."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "logs": r"b'step=1, train_loss=0.3941\nstep=15, train_loss=0.1024\n'"
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                logs = client.get_job_logs("test-job", "default")

                assert logs == "step=1, train_loss=0.3941\nstep=15, train_loss=0.1024\n"
                assert logs.count("\n") == 2

    def test_delete_job(self):
        """Test deleting a job."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {"deleted": True}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.delete_job(
                    "test-job",
                    "default",
                    expected_uid="uid:123/abc",
                )

                assert result["deleted"] is True
                request_url = mock_request.call_args.kwargs["url"]
                assert request_url.endswith("?expected_uid=uid%3A123%2Fabc")


class TestGCOAWSClientDiscoverRegionalStacks:
    """Tests for discover_regional_stacks method."""

    def test_discover_regional_stacks_success(self):
        """Test discovering regional stacks."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_ec2 = MagicMock()
                mock_ec2.describe_regions.return_value = {
                    "Regions": [{"RegionName": "us-east-1"}, {"RegionName": "us-west-2"}]
                }

                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "StackStatus": "CREATE_COMPLETE",
                            "Outputs": [
                                {"OutputKey": "ClusterName", "OutputValue": "gco-us-east-1"},
                                {"OutputKey": "EfsFileSystemId", "OutputValue": "fs-12345"},
                            ],
                            "CreationTime": "2024-01-01T00:00:00Z",
                        }
                    ]
                }

                def client_factory(service, region_name=None):
                    if service == "ec2":
                        return mock_ec2
                    return mock_cfn

                mock_session.return_value.client.side_effect = client_factory

                client = GCOAWSClient()
                stacks = client.discover_regional_stacks()

                assert "us-east-1" in stacks
                assert stacks["us-east-1"].cluster_name == "gco-us-east-1"

    def test_discover_regional_stacks_cached(self):
        """Test discover_regional_stacks returns cached value."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            client = GCOAWSClient()
            client._regional_stacks_cache = {
                "us-east-1": RegionalStack(
                    region="us-east-1",
                    stack_name="gco-us-east-1",
                    cluster_name="gco-us-east-1",
                    status="CREATE_COMPLETE",
                )
            }
            client._cache_timestamp = time.time()

            stacks = client.discover_regional_stacks()

            assert "us-east-1" in stacks

    def test_discover_regional_stacks_force_refresh(self):
        """Test discover_regional_stacks with force_refresh."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_ec2 = MagicMock()
                mock_ec2.describe_regions.return_value = {"Regions": [{"RegionName": "us-east-1"}]}

                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "StackStatus": "CREATE_COMPLETE",
                            "Outputs": [
                                {"OutputKey": "ClusterName", "OutputValue": "gco-us-east-1"},
                            ],
                        }
                    ]
                }

                def client_factory(service, region_name=None):
                    if service == "ec2":
                        return mock_ec2
                    return mock_cfn

                mock_session.return_value.client.side_effect = client_factory

                client = GCOAWSClient()
                # Set old cache
                client._regional_stacks_cache = {
                    "us-west-2": RegionalStack(
                        region="us-west-2",
                        stack_name="old",
                        cluster_name="old",
                        status="CREATE_COMPLETE",
                    )
                }
                client._cache_timestamp = time.time()

                stacks = client.discover_regional_stacks(force_refresh=True)

                # Should have new data, not old cache
                assert "us-east-1" in stacks

    def test_discover_regional_stacks_stack_not_found(self):
        """Test discover_regional_stacks when stack doesn't exist."""
        from botocore.exceptions import ClientError

        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_ec2 = MagicMock()
                mock_ec2.describe_regions.return_value = {"Regions": [{"RegionName": "us-east-1"}]}

                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.side_effect = ClientError(
                    {"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}},
                    "DescribeStacks",
                )
                mock_cfn.exceptions = MagicMock()
                mock_cfn.exceptions.ClientError = ClientError

                def client_factory(service, region_name=None):
                    if service == "ec2":
                        return mock_ec2
                    return mock_cfn

                mock_session.return_value.client.side_effect = client_factory

                client = GCOAWSClient()
                stacks = client.discover_regional_stacks()

                # Should return empty dict when no stacks found
                assert stacks == {}


class TestGCOAWSClientGetRegionalAlbEndpoint:
    """Tests for get_regional_alb_endpoint method."""

    def test_get_regional_alb_endpoint_success(self):
        """Test getting regional ALB endpoint."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "Outputs": [
                                {
                                    "OutputKey": "AlbDnsName",
                                    "OutputValue": "gco-alb-123.us-east-1.elb.amazonaws.com",
                                }
                            ]
                        }
                    ]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                client._regional_stacks_cache = {
                    "us-east-1": RegionalStack(
                        region="us-east-1",
                        stack_name="gco-us-east-1",
                        cluster_name="gco-us-east-1",
                        status="CREATE_COMPLETE",
                    )
                }
                client._cache_timestamp = time.time()

                alb_endpoint = client.get_regional_alb_endpoint("us-east-1")

                assert alb_endpoint == "gco-alb-123.us-east-1.elb.amazonaws.com"

    def test_get_regional_alb_endpoint_no_stack(self):
        """Test getting regional ALB endpoint when no stack exists."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                client._regional_stacks_cache = {}
                client._cache_timestamp = time.time()

                alb_endpoint = client.get_regional_alb_endpoint("us-east-1")

                assert alb_endpoint is None

    def test_get_regional_alb_endpoint_load_balancer_dns_name(self):
        """Test getting regional ALB endpoint with LoadBalancerDnsName output."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "Outputs": [
                                {
                                    "OutputKey": "LoadBalancerDnsName",
                                    "OutputValue": "gco-lb-456.us-east-1.elb.amazonaws.com",
                                }
                            ]
                        }
                    ]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                client._regional_stacks_cache = {
                    "us-east-1": RegionalStack(
                        region="us-east-1",
                        stack_name="gco-us-east-1",
                        cluster_name="gco-us-east-1",
                        status="CREATE_COMPLETE",
                    )
                }
                client._cache_timestamp = time.time()

                alb_endpoint = client.get_regional_alb_endpoint("us-east-1")

                assert alb_endpoint == "gco-lb-456.us-east-1.elb.amazonaws.com"

    def test_get_regional_alb_endpoint_error(self):
        """Test getting regional ALB endpoint when API fails."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.side_effect = Exception("API Error")
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                client._regional_stacks_cache = {
                    "us-east-1": RegionalStack(
                        region="us-east-1",
                        stack_name="gco-us-east-1",
                        cluster_name="gco-us-east-1",
                        status="CREATE_COMPLETE",
                    )
                }
                client._cache_timestamp = time.time()

                alb_endpoint = client.get_regional_alb_endpoint("us-east-1")

                assert alb_endpoint is None


class TestGCOAWSClientMakeAuthenticatedRequest:
    """Tests for make_authenticated_request method."""

    def test_make_authenticated_request_with_body(self):
        """Test making authenticated request with body."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request(
                    "POST", "/api/v1/manifests", body={"manifests": []}
                )

                assert response.status_code == 200

    def test_make_authenticated_request_with_target_region(self):
        """Test that an exact region uses its regional API without routing headers."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-west-2")

                response = client.make_authenticated_request(
                    "GET", "/api/v1/jobs", target_region="us-west-2"
                )

                assert response.status_code == 200
                call_kwargs = mock_request.call_args[1]
                assert "regional.execute-api.us-west-2.amazonaws.com" in call_kwargs["url"]
                assert "X-GCO-Target-Region" not in call_kwargs["headers"]

    def test_regional_mode_defaults_omitted_region_to_configured_default(self):
        """Supported unpinned calls use the default regional bridge."""
        from cli.aws_client import GCOAWSClient
        from cli.config import GCOConfig

        config = GCOConfig(
            default_region="eu-west-1",
            use_regional_api=True,
        )
        with (
            patch("boto3.Session") as mock_session,
            patch("cli.aws_client._http_request") as mock_request,
            patch("cli.aws_client.SigV4Auth"),
        ):
            mock_session.return_value.get_credentials.return_value = MagicMock()
            mock_response = MagicMock(status_code=200)
            mock_request.return_value = mock_response

            client = GCOAWSClient(config)
            _cache_regional_endpoint(client, "eu-west-1")

            response = client.make_authenticated_request("GET", "/api/v1/jobs")

        assert response is mock_response
        call_kwargs = mock_request.call_args.kwargs
        assert "regional.execute-api.eu-west-1.amazonaws.com" in call_kwargs["url"]
        assert "X-GCO-Target-Region" not in call_kwargs["headers"]

    def test_regional_mode_default_region_missing_bridge_fails_closed(self):
        """An omitted region never falls back to the global API."""
        from cli.aws_client import GCOAWSClient
        from cli.config import GCOConfig

        config = GCOConfig(default_region="eu-west-1", use_regional_api=True)
        with patch("boto3.Session"):
            client = GCOAWSClient(config)
            client.get_regional_api_endpoint = MagicMock(return_value=None)
            client.get_api_endpoint = MagicMock()

            with pytest.raises(
                RuntimeError,
                match="Regional API endpoint is not deployed in eu-west-1",
            ):
                client.make_authenticated_request("GET", "/api/v1/jobs")

        client.get_regional_api_endpoint.assert_called_once_with("eu-west-1")
        client.get_api_endpoint.assert_not_called()

    @pytest.mark.parametrize("target_region", ["", "   "])
    def test_regional_mode_rejects_blank_explicit_region(self, target_region):
        """A blank explicit pin cannot escape strict mode through the global API."""
        from cli.aws_client import GCOAWSClient
        from cli.config import GCOConfig

        config = GCOConfig(default_region="eu-west-1", use_regional_api=True)
        with patch("boto3.Session"):
            client = GCOAWSClient(config)
            client.get_regional_api_endpoint = MagicMock()
            client.get_api_endpoint = MagicMock()

            with pytest.raises(ValueError, match=r"requires a non-empty.*AWS region"):
                client.make_authenticated_request(
                    "GET",
                    "/api/v1/jobs",
                    target_region=target_region,
                )

        client.get_regional_api_endpoint.assert_not_called()
        client.get_api_endpoint.assert_not_called()

    def test_regional_mode_rejects_blank_default_region(self):
        """An omitted pin also fails closed when the configured default is blank."""
        from cli.aws_client import GCOAWSClient
        from cli.config import GCOConfig

        config = GCOConfig(default_region="", use_regional_api=True)
        with patch("boto3.Session"):
            client = GCOAWSClient(config)
            client.get_regional_api_endpoint = MagicMock()
            client.get_api_endpoint = MagicMock()

            with pytest.raises(ValueError, match=r"requires a non-empty.*AWS region"):
                client.make_authenticated_request("GET", "/api/v1/jobs")

        client.get_regional_api_endpoint.assert_not_called()
        client.get_api_endpoint.assert_not_called()

    def test_regional_mode_rejects_global_only_operation(self):
        """Global aggregation helpers fail clearly in strict regional mode."""
        from cli.aws_client import GCOAWSClient
        from cli.config import GCOConfig

        config = GCOConfig(default_region="eu-west-1", use_regional_api=True)
        with patch("boto3.Session"):
            client = GCOAWSClient(config)
            client.get_regional_api_endpoint = MagicMock()

            with pytest.raises(
                ValueError,
                match="Global API operations are unavailable in regional API mode",
            ):
                client.get_global_health()

        client.get_regional_api_endpoint.assert_not_called()


class TestGCOAWSClientGetJobs:
    """Tests for get_jobs method."""

    def test_get_jobs_with_all_filters(self):
        """Test getting jobs with all filters."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {"jobs": [], "total": 0, "count": 0}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-west-2")

                envelope = client.get_jobs(
                    region="us-west-2", namespace="gco-jobs", status="running"
                )

                assert envelope["jobs"] == []
                # Verify query string was built correctly
                call_args = mock_request.call_args
                assert "namespace=gco-jobs" in call_args[1]["url"]
                assert "status=running" in call_args[1]["url"]


# =============================================================================
# Tests for Global Aggregation Methods
# =============================================================================


class TestGCOAWSClientGlobalJobs:
    """Tests for get_global_jobs method."""

    def test_get_global_jobs_success(self):
        """Test getting jobs across all regions."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "jobs": [
                        {"name": "job1", "region": "us-east-1"},
                        {"name": "job2", "region": "us-west-2"},
                    ],
                    "total": 2,
                    "regions_queried": ["us-east-1", "us-west-2"],
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.get_global_jobs(namespace="default", status="running", limit=100)

                assert result["total"] == 2
                assert len(result["jobs"]) == 2
                # Verify correct endpoint was called
                call_args = mock_request.call_args
                assert "/api/v1/global/jobs" in call_args[1]["url"]

    def test_get_global_jobs_with_filters(self):
        """Test getting global jobs with all filters."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {"jobs": [], "total": 0}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                client.get_global_jobs(namespace="gco-jobs", status="failed", limit=25)

                call_args = mock_request.call_args
                url = call_args[1]["url"]
                assert "namespace=gco-jobs" in url
                assert "status=failed" in url
                assert "limit=25" in url


class TestGCOAWSClientGlobalHealth:
    """Tests for get_global_health method."""

    def test_get_global_health_success(self):
        """Test getting health status across all regions."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "overall_status": "healthy",
                    "regions": {
                        "us-east-1": {"status": "healthy", "cluster": "gco-us-east-1"},
                        "us-west-2": {"status": "healthy", "cluster": "gco-us-west-2"},
                    },
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.get_global_health()

                assert result["overall_status"] == "healthy"
                assert "us-east-1" in result["regions"]
                call_args = mock_request.call_args
                assert "/api/v1/global/health" in call_args[1]["url"]


class TestGCOAWSClientGlobalStatus:
    """Tests for get_global_status method."""

    def test_get_global_status_success(self):
        """Test getting cluster status across all regions."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "clusters": [
                        {"region": "us-east-1", "name": "gco-us-east-1", "status": "ACTIVE"},
                        {"region": "us-west-2", "name": "gco-us-west-2", "status": "ACTIVE"},
                    ],
                    "total_clusters": 2,
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.get_global_status()

                assert result["total_clusters"] == 2
                call_args = mock_request.call_args
                assert "/api/v1/global/status" in call_args[1]["url"]


class TestGCOAWSClientBulkDeleteGlobal:
    """Tests for bulk_delete_global method."""

    def test_bulk_delete_global_dry_run(self):
        """Test bulk delete across all regions with dry run."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "dry_run": True,
                    "would_delete": [
                        {"name": "old-job-1", "region": "us-east-1"},
                        {"name": "old-job-2", "region": "us-west-2"},
                    ],
                    "total": 2,
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.bulk_delete_global(
                    namespace="default",
                    status="failed",
                    older_than_days=7,
                    label_selector="team=ml",
                    dry_run=True,
                )

                assert result["dry_run"] is True
                assert result["total"] == 2
                request_body = json.loads(mock_request.call_args.kwargs["data"])
                assert request_body["label_selector"] == "team=ml"

    def test_bulk_delete_global_execute(self):
        """Test bulk delete across all regions with actual deletion."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "dry_run": False,
                    "deleted": [
                        {"name": "old-job-1", "region": "us-east-1", "status": "deleted"},
                    ],
                    "total": 1,
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.bulk_delete_global(status="completed", dry_run=False)

                assert result["dry_run"] is False
                assert result["total"] == 1


# =============================================================================
# Tests for Regional Job Operations (New API Endpoints)
# =============================================================================


class TestGCOAWSClientJobEvents:
    """Tests for get_job_events method."""

    def test_get_job_events_success(self):
        """Test getting Kubernetes events for a job."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "job_name": "test-job",
                    "namespace": "default",
                    "events": [
                        {
                            "type": "Normal",
                            "reason": "SuccessfulCreate",
                            "message": "Created pod: test-job-abc123",
                            "timestamp": "2024-01-15T10:30:00Z",
                        },
                        {
                            "type": "Normal",
                            "reason": "Completed",
                            "message": "Job completed",
                            "timestamp": "2024-01-15T10:35:00Z",
                        },
                    ],
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-east-1")

                result = client.get_job_events("test-job", "default", "us-east-1")

                assert result["job_name"] == "test-job"
                assert len(result["events"]) == 2
                call_args = mock_request.call_args
                assert "/api/v1/jobs/default/test-job/events" in call_args[1]["url"]


class TestGCOAWSClientJobPods:
    """Tests for get_job_pods method."""

    def test_get_job_pods_success(self):
        """Test getting pods for a job."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "job_name": "test-job",
                    "namespace": "default",
                    "pods": [
                        {
                            "name": "test-job-abc123",
                            "status": "Succeeded",
                            "node": "ip-10-0-1-100.ec2.internal",
                            "containers": [{"name": "main", "state": "terminated", "exit_code": 0}],
                        }
                    ],
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-east-1")

                result = client.get_job_pods("test-job", "default", "us-east-1")

                assert result["job_name"] == "test-job"
                assert len(result["pods"]) == 1
                assert result["pods"][0]["status"] == "Succeeded"


class TestGCOAWSClientJobMetrics:
    """Tests for get_job_metrics method."""

    def test_get_job_metrics_success(self):
        """Test getting resource metrics for a job."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "job_name": "test-job",
                    "namespace": "default",
                    "pods": [
                        {
                            "name": "test-job-abc123",
                            "containers": [
                                {
                                    "name": "main",
                                    "cpu_usage": "250m",
                                    "memory_usage": "512Mi",
                                }
                            ],
                        }
                    ],
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-east-1")

                result = client.get_job_metrics("test-job", "default", "us-east-1")

                assert result["job_name"] == "test-job"
                assert result["pods"][0]["containers"][0]["cpu_usage"] == "250m"


class TestGCOAWSClientRetryJob:
    """Tests for retry_job method."""

    def test_retry_job_refusal_carries_the_server_errors(self):
        """A 400 from the retry route keeps its validation errors (RETRY-ERRORS).

        The route answers ``{"success": false, "errors": [...]}`` with 400 when
        the copied manifest fails validation; ``raise_for_status`` reduced that
        to "400 Client Error" and dropped the list.
        """
        from cli.aws_client import APIRequestError, GCOAWSClient
        from cli.config import GCOConfig

        with patch("cli.aws_client.boto3.Session"):
            client = GCOAWSClient(GCOConfig())
        response = MagicMock(ok=False, status_code=400, reason="Bad Request")
        response.json.return_value = {
            "success": False,
            "message": "Failed to create retry job",
            "errors": ["Image registry.example.com/x:1 is not from a trusted registry"],
        }
        client.make_authenticated_request = MagicMock(return_value=response)

        with pytest.raises(APIRequestError) as raised:
            client.retry_job("trainer", "gco-jobs", "us-east-1")

        assert raised.value.status_code == 400
        assert str(raised.value) == (
            "API request failed: Failed to create retry job: "
            "Image registry.example.com/x:1 is not from a trusted registry"
        )
        call = client.make_authenticated_request.call_args.kwargs
        assert (call["method"], call["path"], call["target_region"]) == (
            "POST",
            "/api/v1/jobs/gco-jobs/trainer/retry",
            "us-east-1",
        )

    def test_retry_job_success(self):
        """Test retrying a failed job."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "original_job": "failed-job",
                    "new_job": "failed-job-retry-abc123",
                    "namespace": "default",
                    "status": "created",
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-east-1")

                result = client.retry_job("failed-job", "default", "us-east-1")

                assert result["original_job"] == "failed-job"
                assert "retry" in result["new_job"]
                call_args = mock_request.call_args
                assert "/api/v1/jobs/default/failed-job/retry" in call_args[1]["url"]
                assert call_args[1]["method"] == "POST"


class TestGCOAWSClientBulkDeleteJobs:
    """Tests for bulk_delete_jobs method (regional)."""

    def test_bulk_delete_jobs_dry_run(self):
        """Test bulk delete jobs in a region with dry run."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "dry_run": True,
                    "would_delete": [
                        {"name": "old-job-1", "namespace": "default"},
                        {"name": "old-job-2", "namespace": "default"},
                    ],
                    "total": 2,
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-east-1")

                result = client.bulk_delete_jobs(
                    namespace="default",
                    status="completed",
                    older_than_days=30,
                    region="us-east-1",
                    dry_run=True,
                )

                assert result["dry_run"] is True
                assert result["total"] == 2

    def test_bulk_delete_jobs_with_label_selector(self):
        """Test bulk delete jobs with label selector."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {"dry_run": True, "would_delete": [], "total": 0}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-west-2")

                client.bulk_delete_jobs(
                    label_selector="app=test,env=dev",
                    region="us-west-2",
                    dry_run=True,
                )

                call_args = mock_request.call_args
                # Verify the body contains label_selector
                import json

                body = json.loads(call_args[1]["data"])
                assert body["label_selector"] == "app=test,env=dev"


class TestGCOAWSClientGetHealth:
    """Tests for get_health method (regional)."""

    def test_get_health_success(self):
        """Test getting health status for a specific region."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {
                    "status": "healthy",
                    "cluster": "gco-us-east-1",
                    "region": "us-east-1",
                    "components": {
                        "api": "healthy",
                        "scheduler": "healthy",
                        "nodes": "healthy",
                    },
                }
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()
                _cache_regional_endpoint(client, "us-east-1")

                result = client.get_health("us-east-1")

                assert result["status"] == "healthy"
                assert result["region"] == "us-east-1"
                call_args = mock_request.call_args
                assert "/api/v1/health" in call_args[1]["url"]
                assert "regional.execute-api.us-east-1.amazonaws.com" in call_args[1]["url"]
                assert "X-GCO-Target-Region" not in call_args[1]["headers"]


class TestGCOAWSClientRetryLogic:
    """Tests for retry logic in make_authenticated_request."""

    def test_default_retries_504_and_succeeds(self):
        """The default read-only retry budget handles a transient 504."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
                patch("time.sleep"),
            ):
                mock_session.return_value.get_credentials.return_value = MagicMock()
                mock_504 = MagicMock(status_code=504)
                mock_200 = MagicMock(status_code=200)
                mock_request.side_effect = [mock_504, mock_200]

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")

                assert response is mock_200
                assert mock_request.call_count == 2

    @pytest.mark.parametrize("max_attempts", [True, False, 0, -1, 1.5, "3"])
    @pytest.mark.parametrize("entrypoint", ["call_api", "make_authenticated_request"])
    def test_invalid_max_attempts_rejected(self, entrypoint, max_attempts):
        """Both public request entry points reject invalid attempt limits."""
        from cli.aws_client import GCOAWSClient

        with (
            patch("cli.aws_client.get_config") as mock_config,
            patch("boto3.Session"),
            patch("cli.aws_client._http_request") as mock_request,
        ):
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()

            with pytest.raises(ValueError, match="max_attempts must be a positive integer"):
                getattr(client, entrypoint)(
                    "GET",
                    "/api/v1/health",
                    max_attempts=max_attempts,
                )

            mock_request.assert_not_called()

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_mutating_methods_never_replay(self, method):
        """An explicit read retry budget cannot enable mutating replay."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_session.return_value.get_credentials.return_value = MagicMock()
                mock_504 = MagicMock(status_code=504)
                mock_200 = MagicMock(status_code=200)
                mock_request.side_effect = [mock_504, mock_200]

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request(
                    method,
                    "/api/v1/manifests",
                    max_attempts=3,
                )

                assert response is mock_504
                assert mock_request.call_count == 1

    def test_403_refresh_respects_max_attempts(self):
        """Credential refresh never adds a request beyond the selected budget."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_session.return_value.get_credentials.return_value = MagicMock()
                mock_403 = MagicMock(status_code=403)
                mock_200 = MagicMock(status_code=200)
                mock_request.side_effect = [mock_403, mock_200]

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request(
                    "GET",
                    "/api/v1/health",
                    max_attempts=1,
                )

                assert response is mock_403
                assert mock_request.call_count == 1
                assert mock_session.call_count == 1

    def test_retry_on_503(self):
        """Test that 503 responses trigger retries."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
                patch("time.sleep"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                # First two calls return 503, third succeeds
                mock_503 = MagicMock(status_code=503)
                mock_200 = MagicMock(status_code=200)
                mock_request.side_effect = [mock_503, mock_503, mock_200]

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")
                assert response.status_code == 200
                assert mock_request.call_count == 3

    def test_no_retry_on_400(self):
        """Test that 400 responses are not retried."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock(status_code=400)
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")
                assert response.status_code == 400
                assert mock_request.call_count == 1

    def test_retry_exhausted_returns_last_response(self):
        """Test that exhausted retries return the last response."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
                patch("time.sleep"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_429 = MagicMock(status_code=429)
                mock_request.return_value = mock_429

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")
                assert response.status_code == 429
                assert mock_request.call_count == 3

    def test_403_retries_with_fresh_credentials(self):
        """Test that 403 triggers a credential refresh and retry."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                # First call returns 403 (expired creds), second succeeds
                mock_403 = MagicMock(status_code=403)
                mock_200 = MagicMock(status_code=200)
                mock_request.side_effect = [mock_403, mock_200]

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")
                assert response.status_code == 200
                # Should have created a new session for the retry
                assert mock_session.call_count >= 2

    def test_403_only_retries_once(self):
        """Test that 403 retry only happens once, not infinitely."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                # Both calls return 403
                mock_403 = MagicMock(status_code=403)
                mock_request.return_value = mock_403

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                response = client.make_authenticated_request("GET", "/api/v1/health")
                # Should return 403 after one retry, not loop forever
                assert response.status_code == 403

    def test_no_credentials_raises_runtime_error(self):
        """Test that missing credentials raises a clear error."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_session.return_value.get_credentials.return_value = None

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                with pytest.raises(RuntimeError, match="No AWS credentials found"):
                    client.make_authenticated_request("GET", "/api/v1/health")


class TestGCOAWSClientCallApi:
    """Tests for call_api method with improved error handling."""

    def test_max_attempts_one_surfaces_first_504(self):
        """call_api forwards a one-attempt budget and preserves the first 504."""
        from cli.aws_client import ApiEndpoint, APIRequestError, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_session.return_value.get_credentials.return_value = MagicMock()
                mock_504 = MagicMock(
                    status_code=504,
                    ok=False,
                    reason="Gateway Timeout",
                    text="",
                )
                mock_504.json.return_value = {"message": "Endpoint request timed out"}
                mock_200 = MagicMock(status_code=200, ok=True)
                mock_200.json.return_value = {"data": "test"}
                mock_request.side_effect = [mock_504, mock_200]

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                with pytest.raises(APIRequestError, match="Endpoint request timed out") as error:
                    client.call_api(
                        "GET",
                        "/api/v1/test",
                        max_attempts=1,
                    )

                assert error.value.status_code == 504
                assert mock_request.call_count == 1

    def test_call_api_success(self):
        """Test successful call_api."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.ok = True
                mock_response.json.return_value = {"data": "test"}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                result = client.call_api("GET", "/api/v1/test")
                assert result["data"] == "test"

    def test_call_api_error_with_message(self):
        """Test call_api raises RuntimeError with error message from response."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 404
                mock_response.reason = "Not Found"
                mock_response.json.return_value = {"message": "Resource not found"}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                with pytest.raises(RuntimeError, match="Resource not found"):
                    client.call_api("GET", "/api/v1/test")

    def test_call_api_url_encodes_params(self):
        """Test that call_api URL-encodes query parameters."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.ok = True
                mock_response.json.return_value = {}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                client.call_api(
                    "GET",
                    "/api/v1/test",
                    params={"key": "value with spaces", "label": "app=nginx"},
                )

                call_url = mock_request.call_args[1]["url"]
                assert "value%20with%20spaces" in call_url
                assert "app%3Dnginx" in call_url


class TestGCOAWSClientOptimizedDiscovery:
    """Tests for optimized region discovery."""

    def test_discover_checks_configured_regions_first(self):
        """Test that discover_regional_stacks checks configured regions first."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "StackStatus": "CREATE_COMPLETE",
                            "Outputs": [
                                {"OutputKey": "ClusterName", "OutputValue": "gco-us-east-1"},
                            ],
                        }
                    ]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()

                with patch.object(client, "_get_configured_regions", return_value=["us-east-1"]):
                    stacks = client.discover_regional_stacks()

                    assert "us-east-1" in stacks
                    # Should NOT have called ec2.describe_regions since configured regions found stacks
                    for call in mock_session.return_value.client.call_args_list:
                        assert call[0][0] != "ec2"


# =========================================================================
# Additional coverage tests targeting uncovered lines
# =========================================================================


class TestGCOAWSClientGetRegionalApiEndpoint:
    """Tests for authoritative regional API endpoint discovery semantics."""

    def test_get_regional_api_endpoint_success(self):
        """A stack output resolves to a normalized regional endpoint."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "StackStatus": "CREATE_COMPLETE",
                            "Outputs": [
                                {
                                    "OutputKey": "RegionalApiEndpoint",
                                    "OutputValue": "https://abc123.execute-api.us-east-1.amazonaws.com/prod/",
                                },
                            ],
                        }
                    ]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                endpoint = client.get_regional_api_endpoint("us-east-1")

                assert endpoint is not None
                assert endpoint.url == "https://abc123.execute-api.us-east-1.amazonaws.com/prod"
                assert endpoint.is_regional is True
                assert endpoint.api_id == "abc123"

    def test_get_regional_api_endpoint_cached(self):
        """A fresh cached endpoint avoids another CloudFormation lookup."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()
                cached_endpoint = ApiEndpoint(
                    url="https://cached.execute-api.us-east-1.amazonaws.com/prod",
                    region="us-east-1",
                    api_id="cached",
                    is_regional=True,
                )
                client._regional_api_cache["us-east-1"] = cached_endpoint
                client._regional_api_cached_at["us-east-1"] = time.time()

                result = client.get_regional_api_endpoint("us-east-1")
                assert result == cached_endpoint

    def test_existing_stack_without_endpoint_is_not_reported_as_absent(self):
        """A present but incomplete bridge stack is not a missing deployment."""
        from cli.aws_client import GCOAWSClient, RegionalApiDiscoveryError

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "StackStatus": "CREATE_COMPLETE",
                            "Outputs": [
                                {
                                    "OutputKey": "SomeOtherOutput",
                                    "OutputValue": "some-value",
                                },
                            ],
                        }
                    ]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                with pytest.raises(RegionalApiDiscoveryError) as exc_info:
                    client.get_regional_api_endpoint("us-east-1")

        message = str(exc_info.value)
        assert "stack 'gco-regional-api-us-east-1' exists" in message
        assert "does not publish a RegionalApiEndpoint" in message
        assert "endpoint is not deployed" not in message

    @pytest.mark.parametrize(
        ("outputs", "expected_message"),
        [
            ({}, "malformed CloudFormation Outputs"),
            ([None], "malformed CloudFormation Outputs"),
            (
                [{"OutputKey": 123, "OutputValue": "unexpected"}],
                "malformed CloudFormation Outputs",
            ),
            (
                [{"OutputKey": "RegionalApiEndpoint", "OutputValue": 123}],
                "invalid RegionalApiEndpoint output",
            ),
            (
                [{"OutputKey": "RegionalApiEndpoint", "OutputValue": "not-a-url"}],
                "invalid RegionalApiEndpoint output",
            ),
            (
                [
                    {
                        "OutputKey": "RegionalApiEndpoint",
                        "OutputValue": "https://abc123.execute-api.us-east-1.evil.example/prod",
                    }
                ],
                "invalid RegionalApiEndpoint output",
            ),
            (
                [
                    {
                        "OutputKey": "RegionalApiEndpoint",
                        "OutputValue": (
                            "https://user:super-secret@abc123.execute-api.us-east-1."
                            "amazonaws.com/prod"
                        ),
                    }
                ],
                "invalid RegionalApiEndpoint output",
            ),
        ],
    )
    def test_malformed_endpoint_outputs_fail_closed(self, outputs, expected_message):
        """Malformed stack records never become trusted SigV4 request targets."""
        from cli.aws_client import GCOAWSClient, RegionalApiDiscoveryError

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                project_name="gco",
                cache_ttl_seconds=300,
            )
            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [{"StackStatus": "CREATE_COMPLETE", "Outputs": outputs}]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                with pytest.raises(RegionalApiDiscoveryError) as exc_info:
                    client.get_regional_api_endpoint("us-east-1")

        message = str(exc_info.value)
        assert expected_message in message
        assert "super-secret" not in message
        assert "endpoint is not deployed" not in message

    def test_only_confirmed_missing_stack_returns_none(self):
        """CloudFormation's service-shaped missing-stack response means absence."""
        from botocore.exceptions import ClientError

        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.side_effect = ClientError(
                    {
                        "Error": {
                            "Code": "ValidationError",
                            "Message": ("Stack with id gco-regional-api-us-east-1 does not exist"),
                        }
                    },
                    "DescribeStacks",
                )
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                result = client.get_regional_api_endpoint("us-east-1")

        assert result is None

    @pytest.mark.parametrize(
        ("error_code", "error_message"),
        [
            ("ExpiredToken", "The security token included in the request is expired"),
            ("AccessDenied", "Not authorized to perform cloudformation:DescribeStacks"),
            ("ValidationError", "DescribeStacks rejected the request"),
        ],
    )
    def test_service_errors_surface_with_credential_context(self, error_code, error_message):
        """Auth and unrelated validation failures never masquerade as absence."""
        from botocore.exceptions import ClientError

        from cli.aws_client import GCOAWSClient, RegionalApiDiscoveryError

        role_arn = "arn:aws:iam::123456789012:role/ExampleOperatorRole"
        with (
            patch("cli.aws_client.get_config") as mock_config,
            patch("boto3.Session") as mock_session,
            patch.dict("os.environ", {"AWS_ROLE_ARN": role_arn}),
        ):
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )
            mock_session.return_value.profile_name = "temporary-admin"
            mock_cfn = MagicMock()
            service_error = ClientError(
                {"Error": {"Code": error_code, "Message": error_message}},
                "DescribeStacks",
            )
            mock_cfn.describe_stacks.side_effect = service_error
            mock_session.return_value.client.return_value = mock_cfn

            client = GCOAWSClient()
            with pytest.raises(RegionalApiDiscoveryError) as exc_info:
                client.get_regional_api_endpoint("us-west-2")

        message = str(exc_info.value)
        assert "Regional API endpoint discovery could not run" in message
        assert "gco-regional-api-us-west-2" in message
        assert "Credential context: session profile 'temporary-admin'" in message
        assert f"AWS_ROLE_ARN is set to {role_arn!r}" in message
        assert f"AWS error {error_code}: {error_message}" in message
        assert "endpoint is not deployed" not in message
        assert exc_info.value.__cause__ is service_error

    def test_unexpected_discovery_error_is_bounded_and_redacted(self):
        """Transport failures remain distinct without exposing provider secrets."""
        from cli.aws_client import GCOAWSClient, RegionalApiDiscoveryError

        secret = "super-secret-provider-token"
        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_session.return_value.profile_name = "temporary-admin"
                mock_cfn = MagicMock()
                unexpected_error = RuntimeError(
                    f"proxy=https://user:{secret}@proxy.example token={secret}"
                )
                mock_cfn.describe_stacks.side_effect = unexpected_error
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                with pytest.raises(RegionalApiDiscoveryError) as exc_info:
                    client.get_regional_api_endpoint("us-east-1")

        message = str(exc_info.value)
        assert "discovery could not run" in message
        assert "Credential context: session profile 'temporary-admin'" in message
        assert "Discovery failed with RuntimeError" in message
        assert "check AWS credential and network configuration" in message
        assert secret not in message
        assert "proxy.example" not in message
        assert "endpoint is not deployed" not in message
        assert exc_info.value.__cause__ is unexpected_error


class TestGCOAWSClientDiscoverRegionalStacksFallback:
    """Tests for discover_regional_stacks fallback to all regions (lines 229-231)."""

    def test_discover_falls_back_to_all_regions(self):
        """Test fallback to scanning all AWS regions when configured regions have no stacks (lines 229-231)."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_cfn_configured = MagicMock()
                mock_cfn_configured.describe_stacks.side_effect = Exception("not found")
                mock_cfn_configured.exceptions.ClientError = Exception

                mock_ec2 = MagicMock()
                mock_ec2.describe_regions.return_value = {
                    "Regions": [
                        {"RegionName": "us-east-1"},
                        {"RegionName": "eu-west-1"},
                    ]
                }

                def client_factory(service, region_name=None):
                    if service == "ec2":
                        return mock_ec2
                    return mock_cfn_configured

                mock_session.return_value.client.side_effect = client_factory

                client = GCOAWSClient()

                with (
                    patch.object(client, "_get_configured_regions", return_value=["us-east-1"]),
                    patch.object(client, "_probe_regional_stack") as mock_probe,
                ):
                    # Configured region returns None, fallback region returns a stack
                    mock_probe.side_effect = lambda r: (
                        MagicMock(region=r) if r == "eu-west-1" else None
                    )
                    stacks = client.discover_regional_stacks()
                    assert "eu-west-1" in stacks


class TestGCOAWSClientProbeRegionalStack:
    """``_probe_regional_stack``: only a confirmed absence is ``None``."""

    @staticmethod
    def _client(cfn=None, client_error=None):
        from cli.aws_client import GCOAWSClient

        with (
            patch("cli.aws_client.get_config") as mock_config,
            patch("boto3.Session") as mock_session,
        ):
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco", project_name="gco", cache_ttl_seconds=300
            )
            if client_error is not None:
                mock_session.return_value.client.side_effect = client_error
            else:
                mock_session.return_value.client.return_value = cfn
            mock_session.return_value.profile_name = None
            return GCOAWSClient()

    @staticmethod
    def _cfn_raising(code, message):
        from botocore.exceptions import ClientError

        cfn = MagicMock()
        cfn.describe_stacks.side_effect = ClientError(
            {"Error": {"Code": code, "Message": message}}, "DescribeStacks"
        )
        return cfn

    def test_probe_regional_stack_absent_stack_is_none(self):
        cfn = self._cfn_raising("ValidationError", "Stack with id gco-us-east-1 does not exist")

        assert self._client(cfn)._probe_regional_stack("us-east-1") is None

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            ("Throttling", "Rate exceeded"),
            ("AccessDenied", "User is not authorized to perform cloudformation:DescribeStacks"),
            ("ValidationError", "1 validation error detected"),
        ],
    )
    def test_probe_regional_stack_other_client_errors_raise(self, code, message):
        from cli.aws_client import RegionalStackDiscoveryError

        client = self._client(self._cfn_raising(code, message))

        with pytest.raises(RegionalStackDiscoveryError) as error:
            client._probe_regional_stack("us-east-1")

        text = str(error.value)
        assert "could not read stack 'gco-us-east-1' in us-east-1" in text
        assert f"AWS error {code}: {message}" in text

    def test_probe_regional_stack_generic_exception_raises(self):
        from cli.aws_client import RegionalStackDiscoveryError

        client = self._client(client_error=RuntimeError("Connection error"))

        with pytest.raises(RegionalStackDiscoveryError, match="RuntimeError: Connection error"):
            client._probe_regional_stack("us-east-1")

    def test_probe_regional_stack_unprintable_exception_type_is_named_generically(self):
        from cli.aws_client import RegionalStackDiscoveryError

        odd = type("<>", (Exception,), {})
        client = self._client(client_error=odd("odd"))

        with pytest.raises(RegionalStackDiscoveryError, match="UnexpectedError: odd"):
            client._probe_regional_stack("us-east-1")

    @pytest.mark.parametrize("response", [{}, {"Stacks": []}, {"Stacks": [{"Outputs": []}]}])
    def test_probe_regional_stack_malformed_answer_raises(self, response):
        from cli.aws_client import RegionalStackDiscoveryError

        cfn = MagicMock()
        cfn.describe_stacks.return_value = response

        with pytest.raises(RegionalStackDiscoveryError, match="no usable stack record"):
            self._client(cfn)._probe_regional_stack("us-east-1")

    def test_discover_surfaces_a_configured_region_that_cannot_be_read(self):
        from cli.aws_client import RegionalStackDiscoveryError

        client = self._client(self._cfn_raising("Throttling", "Rate exceeded"))

        with (
            patch.object(client, "_get_configured_regions", return_value=["us-east-1"]),
            pytest.raises(RegionalStackDiscoveryError, match="Throttling"),
        ):
            client.discover_regional_stacks()
        assert client._regional_stacks_cache is None

    def test_scan_skips_unreadable_regions_when_another_has_a_stack(self, caplog):
        from cli.aws_client import RegionalStack, RegionalStackDiscoveryError

        client = self._client(MagicMock())
        client._session.client.return_value.describe_regions.return_value = {
            "Regions": [{"RegionName": "us-east-1"}, {"RegionName": "eu-west-1"}]
        }
        found = RegionalStack("eu-west-1", "gco-eu-west-1", "gco-eu-west-1", "CREATE_COMPLETE")

        def probe(region):
            if region == "us-east-1":
                raise RegionalStackDiscoveryError("us-east-1 denied by policy")
            return found

        with (
            patch.object(client, "_get_configured_regions", return_value=[]),
            patch.object(client, "_probe_regional_stack", side_effect=probe),
        ):
            assert client.discover_regional_stacks() == {"eu-west-1": found}
        assert "us-east-1 denied by policy" in caplog.text

    def test_scan_with_no_stack_and_unreadable_regions_raises(self):
        from cli.aws_client import RegionalStackDiscoveryError

        client = self._client(MagicMock())
        client._session.client.return_value.describe_regions.return_value = {
            "Regions": [{"RegionName": "us-east-1"}, {"RegionName": "eu-west-1"}]
        }

        def probe(region):
            if region == "us-east-1":
                raise RegionalStackDiscoveryError("us-east-1 throttled")
            return None

        with (
            patch.object(client, "_get_configured_regions", return_value=[]),
            patch.object(client, "_probe_regional_stack", side_effect=probe),
            pytest.raises(RegionalStackDiscoveryError, match=r"1 region\(s\) could not be read"),
        ):
            client.discover_regional_stacks()


class TestGCOAWSClientCallApiErrorPaths:
    """Tests for call_api error handling covering lines 333, 336-339."""

    def test_call_api_error_with_error_key(self):
        """Test call_api extracts 'error' key from response (line 336)."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 500
                mock_response.reason = "Internal Server Error"
                mock_response.json.return_value = {"error": "Something went wrong"}

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Something went wrong"),
                ):
                    client.call_api("GET", "/api/v1/test", region="us-east-1")

    def test_call_api_error_with_detail_key(self):
        """Test call_api extracts 'detail' key from response (line 339)."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 400
                mock_response.reason = "Bad Request"
                mock_response.json.return_value = {"detail": "Invalid parameters"}

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Invalid parameters"),
                ):
                    client.call_api("GET", "/api/v1/test", region="us-east-1")

    def test_call_api_error_json_decode_error(self):
        """Test call_api falls back to response.text on JSON decode error (line 333)."""
        import json

        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.status_code = 502
                mock_response.reason = "Bad Gateway"
                mock_response.json.side_effect = json.JSONDecodeError("err", "doc", 0)
                mock_response.text = "Bad Gateway HTML response"

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Bad Gateway HTML response"),
                ):
                    client.call_api("GET", "/api/v1/test", region="us-east-1")


class TestGCOAWSClientGetJobLogsErrorPaths2:
    """Tests for get_job_logs error handling covering lines 569-574."""

    def test_get_job_logs_error_with_detail_key(self):
        """Test get_job_logs extracts detail from error response (lines 569-574)."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.reason = "Not Found"
                mock_response.json.return_value = {"detail": "Job logs not found"}

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Job logs not found"),
                ):
                    client.get_job_logs("test-job", "default", "us-east-1")

    def test_get_job_logs_error_json_parse_failure(self):
        """Test get_job_logs falls back to response.text when JSON parsing fails (line 573)."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.reason = "Internal Server Error"
                mock_response.json.side_effect = ValueError("No JSON")
                mock_response.text = "Server error text"

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Server error text"),
                ):
                    client.get_job_logs("test-job", "default", "us-east-1")

    def test_get_job_logs_error_falls_back_to_reason(self):
        """Test get_job_logs falls back to reason when text is empty."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.reason = "Internal Server Error"
                mock_response.json.side_effect = ValueError("No JSON")
                mock_response.text = ""

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Internal Server Error"),
                ):
                    client.get_job_logs("test-job", "default", "us-east-1")


class TestGCOAWSClientGetRegionalAlbEndpointCoverage:
    """Tests for get_regional_alb_endpoint covering line 612."""

    def test_get_regional_alb_endpoint_no_alb_output(self):
        """Test get_regional_alb_endpoint when no ALB output exists (line 612)."""
        from cli.aws_client import GCOAWSClient, RegionalStack

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session") as mock_session:
                mock_cfn = MagicMock()
                mock_cfn.describe_stacks.return_value = {
                    "Stacks": [
                        {
                            "StackStatus": "CREATE_COMPLETE",
                            "Outputs": [
                                {"OutputKey": "ClusterName", "OutputValue": "test-cluster"},
                            ],
                        }
                    ]
                }
                mock_session.return_value.client.return_value = mock_cfn

                client = GCOAWSClient()
                test_stack = RegionalStack(
                    region="us-east-1",
                    stack_name="gco-us-east-1",
                    cluster_name="test-cluster",
                    status="CREATE_COMPLETE",
                )

                with patch.object(client, "get_regional_stack", return_value=test_stack):
                    result = client.get_regional_alb_endpoint("us-east-1")
                    # No AlbDnsName or LoadBalancerDnsName in outputs
                    assert result is None


class TestGCOAWSClientGetPodLogs:
    """Tests for get_pod_logs covering lines 792-806."""

    def test_get_pod_logs_success(self):
        """Test successful pod logs retrieval."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.raise_for_status = MagicMock()
                mock_response.json.return_value = {"logs": r"b'line1\nline2\nline3'"}

                with patch.object(client, "make_authenticated_request", return_value=mock_response):
                    result = client.get_pod_logs(
                        job_name="test-job",
                        pod_name="test-pod-abc",
                        namespace="default",
                        region="us-east-1",
                    )
                    assert result == {"logs": "line1\nline2\nline3"}

    def test_get_pod_logs_with_container(self):
        """Test pod logs with container parameter (line 795)."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.raise_for_status = MagicMock()
                mock_response.json.return_value = {"logs": "container logs"}

                with patch.object(
                    client, "make_authenticated_request", return_value=mock_response
                ) as mock_req:
                    result = client.get_pod_logs(
                        job_name="test-job",
                        pod_name="test-pod-abc",
                        namespace="default",
                        region="us-east-1",
                        tail_lines=50,
                        container="sidecar",
                    )
                    assert result == {"logs": "container logs"}
                    # Verify the path includes container param
                    call_kwargs = mock_req.call_args
                    assert "container=sidecar" in call_kwargs.kwargs.get(
                        "path", call_kwargs[1].get("path", "")
                    )

    def test_get_pod_logs_error(self):
        """A 404 raises the API's message as an HTTPError carrying the response."""
        import requests

        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = _api_response(
                    404, b'{"detail": "Pod \'nonexistent-pod\' not found"}'
                )

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(requests.exceptions.HTTPError) as raised,
                ):
                    client.get_pod_logs(
                        job_name="test-job",
                        pod_name="nonexistent-pod",
                        namespace="default",
                        region="us-east-1",
                    )

                assert str(raised.value) == "API request failed: Pod 'nonexistent-pod' not found"
                assert raised.value.response is mock_response


class TestGCOAWSClientGetJobLogsErrorPaths:
    """Tests for get_job_logs error handling covering lines 569-574."""

    def test_get_job_logs_error_with_detail(self):
        """Test get_job_logs extracts detail from error response."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.reason = "Not Found"
                mock_response.json.return_value = {"detail": "Job logs not available"}

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Job logs not available"),
                ):
                    client.get_job_logs("test-job", "default", "us-east-1")

    def test_get_job_logs_error_no_detail(self):
        """Test get_job_logs falls back to reason when no detail key."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.ok = False
                mock_response.reason = "Internal Server Error"
                mock_response.json.return_value = {"other_key": "value"}

                with (
                    patch.object(client, "make_authenticated_request", return_value=mock_response),
                    pytest.raises(RuntimeError, match="Internal Server Error"),
                ):
                    client.get_job_logs("test-job", "default", "us-east-1")


class TestGCOAWSClientSetUseRegionalApi:
    """Tests for set_use_regional_api and regional routing."""

    def test_set_use_regional_api(self):
        """Test setting regional API flag."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()
                assert client._use_regional_api is False

                client.set_use_regional_api(True)
                assert client._use_regional_api is True

                client.set_use_regional_api(False)
                assert client._use_regional_api is False


class TestDecodeLogPayload:
    """Branch coverage for the log-payload decoder behind both log endpoints.

    The happy paths (a bytes-literal envelope through ``get_job_logs`` /
    ``get_pod_logs``) are pinned by the endpoint tests above; these pin the
    do-no-harm and failure branches directly so a regression cannot hide
    behind an endpoint mock.
    """

    def test_plain_string_passes_through_unchanged(self):
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload("step=1\nstep=2\n") == "step=1\nstep=2\n"

    def test_empty_string_passes_through(self):
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload("") == ""

    def test_log_line_starting_with_bytes_prefix_is_not_mangled(self):
        """A log whose text merely *starts* with b' must not be re-parsed."""
        from cli.aws_client import _decode_log_payload

        # Trailing tokens after the literal are a SyntaxError inside
        # ast.literal_eval; the payload must come back byte-identical.
        payload = "b'oken pipe' observed while streaming"
        assert _decode_log_payload(payload) == payload

    def test_concatenated_literals_are_not_evaluated(self):
        """literal_eval raises ValueError for b'x' + b'y'; payload unchanged."""
        from cli.aws_client import _decode_log_payload

        payload = "b'x' + b'y'"
        assert _decode_log_payload(payload) == payload

    def test_unterminated_envelope_returns_original(self):
        from cli.aws_client import _decode_log_payload

        payload = "b'unterminated"
        assert _decode_log_payload(payload) == payload

    def test_double_quoted_envelope_decodes(self):
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload('b"line1\\nline2"') == "line1\nline2"

    def test_envelope_with_invalid_utf8_uses_replacement(self):
        """Legacy envelopes carrying non-UTF-8 bytes decode lossily, not fatally."""
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload(r"b'\xff\xfe ok'") == "\ufffd\ufffd ok"

    def test_raw_bytes_decode(self):
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload(b"line1\nline2\n") == "line1\nline2\n"

    def test_bytearray_decodes(self):
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload(bytearray(b"lines")) == "lines"

    def test_raw_bytes_with_invalid_utf8_use_replacement(self):
        from cli.aws_client import _decode_log_payload

        assert _decode_log_payload(b"\xffok") == "\ufffdok"

    @pytest.mark.parametrize("payload", [None, 7, ["b'x'"], {"logs": "x"}])
    def test_unsupported_payload_types_fail_loud(self, payload):
        """Anything that is not str/bytes is a contract break, not empty logs."""
        from cli.aws_client import _decode_log_payload

        with pytest.raises(TypeError, match="unsupported log payload"):
            _decode_log_payload(payload)

    def test_get_job_logs_plain_string_response_is_unchanged(self):
        """Modern deployments already send text; the CLI must not rewrite it."""
        from cli.aws_client import ApiEndpoint, GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)

            with (
                patch("boto3.Session") as mock_session,
                patch("cli.aws_client._http_request") as mock_request,
                patch("cli.aws_client.SigV4Auth"),
            ):
                mock_credentials = MagicMock()
                mock_session.return_value.get_credentials.return_value = mock_credentials

                mock_response = MagicMock()
                mock_response.status_code = 200
                mock_response.json.return_value = {"logs": "plain text\nwith lines\n"}
                mock_request.return_value = mock_response

                client = GCOAWSClient()
                client._api_endpoint_cache = ApiEndpoint(
                    url="https://api.example.com/prod",
                    region="us-east-1",
                    api_id="test",
                )
                client._cache_timestamp = time.time()

                assert client.get_job_logs("test-job", "default") == ("plain text\nwith lines\n")

    def test_get_pod_logs_without_logs_key_is_untouched(self):
        """Error-shaped responses without a logs field must pass through."""
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config:
            mock_config.return_value = MagicMock(
                regional_stack_prefix="gco",
                project_name="gco",
                cache_ttl_seconds=300,
            )

            with patch("boto3.Session"):
                client = GCOAWSClient()

                mock_response = MagicMock()
                mock_response.raise_for_status = MagicMock()
                mock_response.json.return_value = {"error": "pod not found"}

                with patch.object(client, "make_authenticated_request", return_value=mock_response):
                    result = client.get_pod_logs(
                        job_name="test-job",
                        pod_name="test-pod-abc",
                        namespace="default",
                        region="us-east-1",
                    )
                    assert result == {"error": "pod not found"}


class TestJobLogsContainerQuery:
    """``get_job_logs`` sends ``container`` to the API, URL-encoded."""

    @staticmethod
    def _client():
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config, patch("boto3.Session"):
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
        response = MagicMock(ok=True)
        response.json.return_value = {"logs": "line\n"}
        client.make_authenticated_request = MagicMock(return_value=response)
        return client

    def test_container_is_added_to_the_query(self):
        client = self._client()

        assert client.get_job_logs("train", "gco-jobs", "us-east-1", 20, "side car") == "line\n"

        path = client.make_authenticated_request.call_args.kwargs["path"]
        assert path == "/api/v1/jobs/gco-jobs/train/logs?tail=20&container=side%20car"

    def test_no_container_sends_only_tail(self):
        client = self._client()

        client.get_job_logs("train", "gco-jobs", "us-east-1", 20)

        path = client.make_authenticated_request.call_args.kwargs["path"]
        assert path == "/api/v1/jobs/gco-jobs/train/logs?tail=20"


class TestCallApiReportedErrors:
    """``call_api`` keeps the ``errors`` list a failed submission route returns."""

    @staticmethod
    def _failing_client(status_code, body):
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config, patch("boto3.Session"):
            mock_config.return_value = MagicMock(cache_ttl_seconds=300)
            client = GCOAWSClient()
        response = MagicMock(ok=False, status_code=status_code, reason="Bad Request")
        response.json.return_value = body
        client.make_authenticated_request = MagicMock(return_value=response)
        return client

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            # templates run: no message of its own, the errors are the message
            (
                {"success": False, "errors": ["bad image", "bad namespace"]},
                "bad image; bad namespace",
            ),
            # retry-shaped: the route's message, then its errors
            (
                {"success": False, "message": "Failed to create retry job", "errors": ["bad"]},
                "Failed to create retry job: bad",
            ),
            ({"detail": "Template 't' not found"}, "Template 't' not found"),
            ({"success": False, "errors": []}, "400 Bad Request"),
            ({"success": False, "errors": ["", "  "]}, "400 Bad Request"),
            ({"success": False, "errors": None}, "400 Bad Request"),
            (["not", "an", "object"], "400 Bad Request"),
        ],
    )
    def test_error_message(self, body, expected):
        from cli.aws_client import APIRequestError

        client = self._failing_client(400, body)

        with pytest.raises(APIRequestError) as error:
            client.call_api("POST", "/api/v1/jobs/from-template/t", region="us-east-1")

        assert str(error.value) == f"API request failed: {expected}"
        assert error.value.status_code == 400


class TestRegionalApiEndpointCache:
    """The regional endpoint cache hits within its TTL in a regional-only session."""

    @staticmethod
    def _client(ttl=300):
        from cli.aws_client import GCOAWSClient

        with patch("cli.aws_client.get_config") as mock_config, patch("boto3.Session"):
            mock_config.return_value = MagicMock(project_name="gco", cache_ttl_seconds=ttl)
            client = GCOAWSClient()
        cfn = MagicMock()
        cfn.describe_stacks.return_value = {
            "Stacks": [
                {
                    "Outputs": [
                        {
                            "OutputKey": "RegionalApiEndpoint",
                            "OutputValue": "https://abc123.execute-api.us-east-1.amazonaws.com/prod",
                        }
                    ]
                }
            ]
        }
        client._session.client.return_value = cfn
        return client, cfn

    def test_repeated_lookups_describe_the_stack_once(self):
        client, cfn = self._client()

        endpoints = [client.get_regional_api_endpoint("us-east-1") for _ in range(5)]

        assert cfn.describe_stacks.call_count == 1
        assert {endpoint.url for endpoint in endpoints} == {
            "https://abc123.execute-api.us-east-1.amazonaws.com/prod"
        }
        # The shared timestamp of the global endpoint / stack caches is untouched.
        assert client._cache_timestamp is None

    def test_entries_expire_after_the_ttl_and_force_refresh_bypasses(self):
        client, cfn = self._client(ttl=60)

        with patch("cli.aws_client.time.time", side_effect=[1000.0, 1030.0, 1061.0, 1061.0]):
            client.get_regional_api_endpoint("us-east-1")  # discovered at 1000
            client.get_regional_api_endpoint("us-east-1")  # 30 s later: cached
            client.get_regional_api_endpoint("us-east-1")  # 61 s later: expired
        assert cfn.describe_stacks.call_count == 2

        client.get_regional_api_endpoint("us-east-1", force_refresh=True)
        assert cfn.describe_stacks.call_count == 3

    def test_invalidate_clears_the_regional_entries(self):
        client, cfn = self._client()
        client.get_regional_api_endpoint("us-east-1")

        client._invalidate_cache()
        client.get_regional_api_endpoint("us-east-1")

        assert cfn.describe_stacks.call_count == 2


class TestJobStatusFilterVocabulary:
    """`succeeded` is sent as the `completed` the server filters on (DOC-1).

    The CLI (JobInfo, `--status` choices) and the API's own
    `computed_status` call a finished Job `succeeded`, but
    `GET /api/v1/jobs?status=` and the bulk-delete filter compare against
    the manifest processor's `_get_job_status`, which returns `completed`,
    so `gco jobs list --status succeeded` matched nothing.
    """

    @staticmethod
    def _client():
        from cli.aws_client import GCOAWSClient
        from cli.config import GCOConfig

        with patch("cli.aws_client.boto3.Session"):
            client = GCOAWSClient(GCOConfig())
        response = MagicMock(ok=True, status_code=200)
        response.json.return_value = {"jobs": []}
        client.make_authenticated_request = MagicMock(return_value=response)
        return client

    @pytest.mark.parametrize(
        ("status", "sent"),
        [("succeeded", "completed"), ("running", "running"), ("pending", "pending")],
    )
    def test_regional_listing_sends_the_server_status(self, status, sent):
        client = self._client()
        client.get_jobs(region="us-east-1", status=status)
        path = client.make_authenticated_request.call_args.kwargs["path"]
        assert path == f"/api/v1/jobs?status={sent}"

    def test_global_listing_sends_the_server_status_and_encodes_its_query(self):
        client = self._client()
        client.get_global_jobs(namespace="team&x=1", status="succeeded", limit=5)
        path = client.make_authenticated_request.call_args.kwargs["path"]
        assert path == "/api/v1/global/jobs?limit=5&namespace=team%26x%3D1&status=completed"

    def test_global_listing_refusal_carries_the_aggregator_message(self):
        """A 400 from the aggregator reads as its reason, not "400 Client Error"."""
        import requests

        from cli.aws_client import APIRequestError

        refused = requests.Response()
        refused.status_code = 400
        refused.reason = "Bad Request"
        refused._content = b'{"error": "limit must be between 1 and 1000"}'
        client = self._client()
        client.make_authenticated_request.return_value = refused

        with pytest.raises(APIRequestError, match="limit must be between 1 and 1000") as excinfo:
            client.get_global_jobs(limit=5000)

        assert excinfo.value.status_code == 400
        assert str(excinfo.value) == "API request failed: limit must be between 1 and 1000"

    @pytest.mark.parametrize(("status", "sent"), [("succeeded", "completed"), ("failed", "failed")])
    def test_bulk_deletes_send_the_server_status(self, status, sent):
        client = self._client()
        client.bulk_delete_jobs(status=status, region="us-east-1")
        assert client.make_authenticated_request.call_args.kwargs["body"]["status"] == sent
        client.bulk_delete_global(status=status)
        assert client.make_authenticated_request.call_args.kwargs["body"]["status"] == sent


#: API Gateway's answer when IAM authorization denies the caller, as it sends it.
_IAM_DENIAL = (
    "User: arn:aws:sts::123456789012:assumed-role/example-role/example-session is not "
    "authorized to perform: execute-api:Invoke on resource: "
    "arn:aws:execute-api:us-east-1:123456789012:abc123/prod/GET/api/v1/jobs"
)


def _client_answering(*responses: Any) -> Any:
    """A client whose requests get *responses*, in order."""
    from cli.aws_client import GCOAWSClient
    from cli.config import GCOConfig

    with patch("cli.aws_client.boto3.Session"):
        client = GCOAWSClient(GCOConfig())
    client.make_authenticated_request = MagicMock(side_effect=list(responses))
    return client


class TestApiErrorMessages:
    """A failed request raises the API's own message, as an ``HTTPError`` too.

    ``call_api`` read only the lowercase ``error``/``message``/``detail``
    keys, so API Gateway's IAM denial (``{"Message": "User: ... is not
    authorized ..."}``) read as a bare "403 Forbidden". Thirteen other methods
    called ``raise_for_status()``, whose message is "403 Client Error:
    Forbidden for url: ..." whatever the body says. All of them raise
    :class:`APIRequestError` now, which is still a ``requests.HTTPError``
    carrying the response for the callers that catch that.
    """

    def test_call_api_reads_the_iam_denial_message(self):
        from cli.aws_client import APIRequestError

        client = _client_answering(
            _api_response(403, json.dumps({"Message": _IAM_DENIAL}).encode())
        )

        with pytest.raises(APIRequestError) as raised:
            client.call_api("GET", "/api/v1/jobs", region="us-east-1")

        assert str(raised.value) == f"API request failed: {_IAM_DENIAL}"
        assert raised.value.status_code == 403

    @pytest.mark.parametrize(
        ("method", "args", "kwargs"),
        [
            ("get_jobs", (), {"region": "us-east-1"}),
            ("get_job_details", ("train", "team-a"), {"region": "us-east-1"}),
            ("delete_job", ("train", "team-a"), {"region": "us-east-1"}),
            ("get_global_jobs", (), {}),
            ("get_global_health", (), {}),
            ("get_global_status", (), {}),
            ("bulk_delete_global", (), {"namespace": "team-a"}),
            ("get_job_events", ("train", "team-a", "us-east-1"), {}),
            ("get_job_pods", ("train", "team-a", "us-east-1"), {}),
            ("get_pod_logs", ("train", "train-0", "team-a", "us-east-1"), {}),
            ("get_job_metrics", ("train", "team-a", "us-east-1"), {}),
            ("bulk_delete_jobs", (), {"namespace": "team-a", "region": "us-east-1"}),
            ("get_health", ("us-east-1",), {}),
            ("get_job_validation_policy", ("us-east-1",), {}),
        ],
    )
    def test_every_json_read_raises_the_api_message(self, method, args, kwargs):
        import requests

        from cli.aws_client import APIRequestError

        denied = _api_response(403, json.dumps({"Message": _IAM_DENIAL}).encode())
        client = _client_answering(denied)

        with pytest.raises(APIRequestError) as raised:
            getattr(client, method)(*args, **kwargs)

        assert str(raised.value) == f"API request failed: {_IAM_DENIAL}"
        assert raised.value.status_code == 403
        # Still what raise_for_status() raised, for the callers that catch it.
        assert isinstance(raised.value, requests.exceptions.HTTPError)
        assert raised.value.response is denied
        assert raised.value.response.status_code == 403

    @pytest.mark.parametrize(
        ("status", "body", "expected"),
        [
            # The first message key wins: the GCO API's own before the gateway's.
            (400, b'{"error": "bad limit", "Message": "not this"}', "bad limit"),
            (403, b'{"message": "Missing Authentication Token"}', "Missing Authentication Token"),
            (404, b'{"detail": "Job \'x\' not found"}', "Job 'x' not found"),
            (400, b'{"Message": "denied", "errors": ["one", "two"]}', "denied: one; two"),
            # Not JSON: the text the gateway or the proxy sent.
            (502, b"<html>Bad Gateway</html>", "<html>Bad Gateway</html>"),
            # Nothing to read: the status line.
            (504, b"", "504 Gateway Timeout"),
            (500, b'{"other": 1}', "500 Internal Server Error"),
            # JSON that is not an object raised TypeError inside call_api.
            (500, b"null", "500 Internal Server Error"),
            (500, b'"internal error"', "500 Internal Server Error"),
        ],
    )
    def test_message_by_body_shape(self, status, body, expected):
        from cli.aws_client import APIRequestError

        client = _client_answering(_api_response(status, body))

        with pytest.raises(APIRequestError) as raised:
            client.get_health("us-east-1")

        assert str(raised.value) == f"API request failed: {expected}"
        assert raised.value.status_code == status

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"Message": _IAM_DENIAL}, _IAM_DENIAL),
            ({"detail": "Namespace 'team-b' is not allowed"}, "Namespace 'team-b' is not allowed"),
            ({"error": "first", "message": "second"}, "first"),
            # No message at all: the status line.
            ({"success": False}, "403 Forbidden"),
        ],
    )
    def test_a_refused_submission_carries_the_api_message(self, body, expected):
        """``submit_manifests`` read only ``error`` and ``message`` the same way."""
        from cli.aws_client import ManifestSubmissionError

        client = _client_answering(_api_response(403, json.dumps(body).encode()))

        with pytest.raises(ManifestSubmissionError) as raised:
            client.submit_manifests([{"kind": "Job"}], namespace="team-a")

        assert str(raised.value) == expected
        assert raised.value.status_code == 403
        assert raised.value.nothing_created() is True

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            # API Gateway's signature mismatch quotes the canonical request,
            # session token included, after its explanation.
            (
                "The request signature we calculated does not match the signature you "
                "provided. Check your AWS Secret Access Key and signing method.\n\n"
                "The Canonical String for this request should have been\n'GET\n"
                "/prod/api/v1/jobs/team-a/train\n\nhost:abc123.execute-api.us-east-1."
                "amazonaws.com\nx-amz-date:20260101T000000Z\n"
                "x-amz-security-token:EXAMPLE-SESSION-TOKEN\n'\n\n"
                "The String-to-Sign should have been\n'AWS4-HMAC-SHA256\n20260101T000000Z'",
                "The request signature we calculated does not match the signature you "
                "provided. Check your AWS Secret Access Key and signing method.",
            ),
            # A malformed signature: the message ends with the Authorization header.
            (
                "Authorization header requires 'Signature' parameter. Authorization="
                "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20260101/us-east-1/"
                "execute-api/aws4_request",
                "Authorization header requires 'Signature' parameter.",
            ),
            # Nothing left once the quote goes: the status line.
            ("Authorization=Bearer example-token", "403 Forbidden"),
        ],
    )
    @pytest.mark.parametrize(
        "send",
        [
            lambda client: client.get_job_details("train", "team-a", region="us-east-1"),
            lambda client: client.submit_manifests([{"kind": "Job"}], namespace="team-a"),
        ],
        ids=["json-read", "submission"],
    )
    def test_the_request_api_gateway_quotes_is_not_repeated(self, message, expected, send):
        """The CLI prints the message, and the MCP server returns it to an agent."""
        from cli.aws_client import APIRequestError, ManifestSubmissionError

        client = _client_answering(_api_response(403, json.dumps({"message": message}).encode()))

        with pytest.raises((APIRequestError, ManifestSubmissionError)) as raised:
            send(client)

        text = str(raised.value).removeprefix("API request failed: ")
        assert text == expected
        assert "EXAMPLE-SESSION-TOKEN" not in text
        assert "AKIAIOSFODNN7EXAMPLE" not in text

    def test_an_error_built_without_a_response_carries_none(self):
        import requests

        from cli.aws_client import APIRequestError

        error = APIRequestError(503, "Service Unavailable")

        assert isinstance(error, RuntimeError)
        assert isinstance(error, requests.exceptions.HTTPError)
        assert error.response is None
        assert error.request is None
        assert error.status_code == 503
        assert str(error) == "API request failed: Service Unavailable"


class TestJobManagerFallbacksOnTheClientsError:
    """``JobManager`` still reads a 404 off the error the client raises.

    ``get_job`` and ``delete_job`` catch ``requests.exceptions.HTTPError``
    and read ``e.response.status_code``: a 404 from the batch Job route sends
    them to the TrainJob route. Driven through the real client with real
    responses, so a client error type without ``response`` would show here.
    """

    @staticmethod
    def _manager(*responses: Any) -> Any:
        from cli.config import GCOConfig
        from cli.jobs import JobManager

        with patch("cli.aws_client.boto3.Session"):
            manager = JobManager(GCOConfig())
        manager._aws_client = _client_answering(*responses)
        return manager

    def test_a_job_neither_route_knows_reads_as_absent(self):
        manager = self._manager(
            _api_response(404, b"{\"detail\": \"Job 'train' not found in namespace 'team-a'\"}"),
            _api_response(404, b'{"detail": "Resource not found"}'),
        )

        assert manager.get_job("train", "team-a", region="us-east-1") is None

        paths = [
            call.kwargs["path"]
            for call in manager._aws_client.make_authenticated_request.call_args_list
        ]
        assert paths[0] == "/api/v1/jobs/team-a/train"
        assert paths[1].startswith("/api/v1/manifests/team-a/train?")

    def test_a_denied_lookup_raises_the_api_message_without_the_fallback(self):
        import requests

        manager = self._manager(_api_response(403, json.dumps({"Message": _IAM_DENIAL}).encode()))

        with pytest.raises(requests.exceptions.HTTPError, match="is not authorized to perform"):
            manager.get_job("train", "team-a", region="us-east-1")

        assert manager._aws_client.make_authenticated_request.call_count == 1

    def test_deleting_a_job_neither_route_knows_raises_the_batch_routes_404(self):
        from cli.aws_client import APIRequestError

        manager = self._manager(
            _api_response(404, b"{\"detail\": \"Job 'train' not found in namespace 'team-a'\"}"),
            _api_response(200, b'{"resource": {"status": "unchanged"}}'),
        )

        with pytest.raises(APIRequestError) as raised:
            manager.delete_job("train", "team-a", region="us-east-1")

        assert str(raised.value) == (
            "API request failed: Job 'train' not found in namespace 'team-a'"
        )
        assert raised.value.response.status_code == 404
        assert manager._aws_client.make_authenticated_request.call_count == 2
