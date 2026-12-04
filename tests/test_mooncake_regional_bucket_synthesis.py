"""Synthesis checks for the always-on general-purpose regional bucket.

The regional stack provisions one general-purpose S3 bucket named
one CloudFormation-named general-purpose regional bucket per region, publishes three
discovery parameters under ``/gco/regional-shared-bucket`` (``/name``,
``/arn``, ``/region``), and grants the in-region pod role
(``gco-service-account``) read/write on that bucket plus use of its KMS key —
and nothing else.

These tests synthesize the regional CloudFormation template and assert the
concrete shape of those resources:

* exactly one bucket carrying the ``gco-regional-shared-`` name prefix,
  encrypted with a customer-managed KMS key, with public access fully blocked
  and insecure transport denied;
* a lifecycle that keeps objects and versions and only aborts incomplete
  multipart uploads, and an access-logs bucket that expires logs and then
  their noncurrent versions;
* exactly the three discovery parameters under the
  ``/gco/regional-shared-bucket`` namespace;
* the pod role's S3 grant points at only that one bucket (its ARN and its
  object-key space) and its KMS grant points at only that bucket's key — no
  other bucket or key is reachable through the regional grant;
* the pod role's only SSM read is ``ssm:GetParameter`` on the ``/name``
  discovery parameter, which the inference monitor resolves the cold-tier
  bucket from.

The Docker + helm-installer patching pattern is borrowed from
``tests/test_regional_stack.py`` so the synth needs no Docker daemon, and the
synthesized template is cached so every assertion reuses one synth.
"""

from __future__ import annotations

import json
from functools import cache
from typing import Any
from unittest.mock import MagicMock, patch

import aws_cdk as cdk
from aws_cdk import assertions

from gco.stacks.constants import regional_shared_ssm_parameter_prefix
from gco.stacks.regional_stack import GCORegionalStack

# Reuse the MockConfigLoader + helm-installer patch helpers from the regional
# stack tests rather than re-implementing a synth fixture.
from tests.test_regional_stack import MockConfigLoader
from tests.test_regional_stack import TestRegionalStackSynthesis as _RegionalStackSynthesisFixtures

# Physical-name prefixes the regional stack derives from ``project_name`` (#139).
# MockConfigLoader.get_project_name() returns "gco-test", so scope to that name.
_PROJECT_NAME = "gco-test"
#: The bucket has a CloudFormation-generated physical name; the construct
#: logical id is how the template identifies it.
REGIONAL_SHARED_BUCKET_LOGICAL_PREFIX = "RegionalSharedBucket"
REGIONAL_SHARED_SSM_PARAMETER_PREFIX = regional_shared_ssm_parameter_prefix(_PROJECT_NAME)

_ACCOUNT = "123456789012"
_REGION = "us-east-1"

# The S3 object/bucket-level actions the pod role is granted on the regional
# bucket — read, write, delete, and the list/location actions needed to use it.
_EXPECTED_S3_ACTIONS = {
    "s3:GetObject",
    "s3:PutObject",
    "s3:DeleteObject",
    "s3:ListBucket",
    "s3:GetBucketLocation",
}

# The KMS actions the pod role is granted on the regional bucket's key.
_EXPECTED_KMS_ACTIONS = {
    "kms:Decrypt",
    "kms:Encrypt",
    "kms:GenerateDataKey",
    "kms:DescribeKey",
}


@cache
def _regional_template_json() -> dict[str, Any]:
    """Synthesize the regional stack once and return its template JSON.

    Mirrors the Docker + helm-installer patching from
    ``tests/test_regional_stack.py`` so no real Docker daemon is needed.
    """
    app = cdk.App()
    config = MockConfigLoader(app)

    with (
        patch("gco.stacks.regional.images.ecr_assets.DockerImageAsset") as mock_docker,
        patch.object(
            GCORegionalStack,
            "_create_helm_installer_lambda",
            _RegionalStackSynthesisFixtures._mock_helm_installer,
        ),
    ):
        mock_image = MagicMock()
        mock_image.image_uri = f"{_ACCOUNT}.dkr.ecr.{_REGION}.amazonaws.com/test:latest"
        mock_docker.return_value = mock_image

        stack = GCORegionalStack(
            app,
            "test-regional-shared-synthesis",
            config=config,
            region=_REGION,
            auth_secret_arn=f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:test-secret",  # nosec B106
            env=cdk.Environment(account=_ACCOUNT, region=_REGION),
        )
        return assertions.Template.from_stack(stack).to_json()


def _regional_bucket_logical_id(template: dict[str, Any]) -> str:
    """Logical ID of the single general-purpose regional bucket.

    The bucket carries a CloudFormation-generated physical name (a fixed
    project/account/region name is a collision hazard in S3's global
    namespace), so the construct logical id is the only stable handle.
    """
    resources = template.get("Resources", {})
    matches = [
        logical_id
        for logical_id, res in resources.items()
        if res.get("Type") == "AWS::S3::Bucket"
        and logical_id.startswith(REGIONAL_SHARED_BUCKET_LOGICAL_PREFIX)
    ]
    assert len(matches) == 1, (
        f"expected exactly one {REGIONAL_SHARED_BUCKET_LOGICAL_PREFIX}* bucket, "
        f"found logical IDs: {matches}"
    )
    return matches[0]


def _regional_key_logical_id(template: dict[str, Any], bucket_logical_id: str) -> str:
    """Logical ID of the KMS key that encrypts the regional bucket.

    Read off the bucket's own encryption configuration so the test does not
    depend on the construct's hashed logical-ID suffix.
    """
    bucket = template["Resources"][bucket_logical_id]
    encryption = bucket["Properties"]["BucketEncryption"]
    by_default = encryption["ServerSideEncryptionConfiguration"][0]["ServerSideEncryptionByDefault"]
    key_ref = by_default["KMSMasterKeyID"]
    assert isinstance(key_ref, dict) and "Fn::GetAtt" in key_ref, (
        f"regional bucket must be encrypted with a customer-managed key reference, got {key_ref!r}"
    )
    return key_ref["Fn::GetAtt"][0]


def _references_logical_id(obj: Any, logical_id: str) -> bool:
    """True iff ``obj`` contains an ``Fn::GetAtt`` or ``Ref`` to ``logical_id`` anywhere."""
    if isinstance(obj, dict):
        getatt = obj.get("Fn::GetAtt")
        if isinstance(getatt, list) and getatt and getatt[0] == logical_id:
            return True
        if obj.get("Ref") == logical_id:
            return True
        return any(_references_logical_id(v, logical_id) for v in obj.values())
    if isinstance(obj, list):
        return any(_references_logical_id(item, logical_id) for item in obj)
    return False


def _pod_role_statements(
    template: dict[str, Any], role_prefix: str = "ServiceAccountRole"
) -> list[dict[str, Any]]:
    """Every policy statement attached to the ``gco-service-account`` pod role.

    Finds the role by its construct ID prefix (``ServiceAccountRole``), then
    gathers the statements from every ``AWS::IAM::Policy`` bound to that role.
    """
    resources = template.get("Resources", {})
    role_ids = {
        logical_id
        for logical_id, res in resources.items()
        if res.get("Type") == "AWS::IAM::Role" and logical_id.startswith(role_prefix)
    }
    assert role_ids, f"could not locate the {role_prefix} role in the template"

    statements: list[dict[str, Any]] = []
    for res in resources.values():
        if res.get("Type") != "AWS::IAM::Policy":
            continue
        roles = res.get("Properties", {}).get("Roles", [])
        bound = any(isinstance(ref, dict) and ref.get("Ref") in role_ids for ref in roles)
        if not bound:
            continue
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        statements.extend(doc.get("Statement", []))
    return statements


def _as_action_set(action: Any) -> set[str]:
    if isinstance(action, str):
        return {action}
    return set(action)


def _as_resource_list(resource: Any) -> list[Any]:
    if isinstance(resource, list):
        return resource
    return [resource]


class TestRegionalSharedBucketSynthesis:
    """The regional stack synthesizes exactly one hardened regional bucket,
    its three discovery parameters, and a pod-role grant scoped to only that
    bucket and its key.
    """

    def test_exactly_one_general_purpose_regional_bucket(self) -> None:
        """One and only one regional-shared bucket, and no bucket names itself."""
        template = _regional_template_json()
        resources = template.get("Resources", {})
        buckets = {
            logical_id: res
            for logical_id, res in resources.items()
            if res.get("Type") == "AWS::S3::Bucket"
        }
        regional = [
            logical_id
            for logical_id in buckets
            if logical_id.startswith(REGIONAL_SHARED_BUCKET_LOGICAL_PREFIX)
        ]
        assert len(regional) == 1, f"expected exactly one regional-shared bucket, found {regional}"
        # S3 bucket names are a global namespace and a deleted name is not
        # reliably reusable, so every bucket is CloudFormation-named.
        explicitly_named = [
            logical_id for logical_id, res in buckets.items() if "BucketName" in res["Properties"]
        ]
        assert explicitly_named == [], f"buckets with explicit names: {explicitly_named}"

    def test_regional_bucket_uses_kms_encryption(self) -> None:
        """The regional bucket is encrypted server-side with a KMS key."""
        template = _regional_template_json()
        bucket_id = _regional_bucket_logical_id(template)
        encryption = template["Resources"][bucket_id]["Properties"]["BucketEncryption"]
        by_default = encryption["ServerSideEncryptionConfiguration"][0][
            "ServerSideEncryptionByDefault"
        ]

        assert by_default["SSEAlgorithm"] == "aws:kms"
        # The key is a concrete customer-managed key in this stack, referenced
        # by ARN rather than the AWS-managed alias.
        assert isinstance(by_default.get("KMSMasterKeyID"), dict)

    def test_regional_bucket_blocks_public_access(self) -> None:
        """Public access is fully blocked on the regional bucket."""
        template = _regional_template_json()
        bucket_id = _regional_bucket_logical_id(template)
        bpa = template["Resources"][bucket_id]["Properties"]["PublicAccessBlockConfiguration"]

        assert bpa == {
            "BlockPublicAcls": True,
            "BlockPublicPolicy": True,
            "IgnorePublicAcls": True,
            "RestrictPublicBuckets": True,
        }

    def test_regional_bucket_keeps_data_and_aborts_abandoned_uploads(self) -> None:
        """Objects and their versions stay until someone deletes them, the
        Mooncake cold tier's ``mooncake-kv/`` uploads included: the bucket
        aborts multipart uploads that never completed, and expires only the
        Slurm accounting dumps (on in this configuration). Its access-logs
        bucket expires logs after 90 days and deletes each expired version a
        day later.
        """
        template = _regional_template_json()
        resources = template["Resources"]
        bucket = resources[_regional_bucket_logical_id(template)]["Properties"]
        abort = {
            "Id": "AbortIncompleteUploads",
            "Status": "Enabled",
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7},
        }
        assert bucket["LifecycleConfiguration"]["Rules"] == [
            abort,
            {
                "Id": "ExpireSlurmAccountingBackups",
                "Status": "Enabled",
                "Prefix": "slurm/accounting-backups/",
                "ExpirationInDays": 30,
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
            },
        ]
        logs = resources[bucket["LoggingConfiguration"]["DestinationBucketName"]["Ref"]]
        assert logs["Properties"]["LifecycleConfiguration"]["Rules"] == [
            {"Id": "ExpireAccessLogs", "Status": "Enabled", "ExpirationInDays": 90},
            {
                "Id": "ExpireNoncurrentVersions",
                "Status": "Enabled",
                "NoncurrentVersionExpiration": {"NoncurrentDays": 1},
                "ExpiredObjectDeleteMarker": True,
            },
            abort,
        ]

    def test_regional_bucket_denies_insecure_transport(self) -> None:
        """A bucket policy denies any request that is not over TLS."""
        template = _regional_template_json()
        bucket_id = _regional_bucket_logical_id(template)
        resources = template.get("Resources", {})

        deny_statements: list[dict[str, Any]] = []
        for res in resources.values():
            if res.get("Type") != "AWS::S3::BucketPolicy":
                continue
            bucket_ref = res.get("Properties", {}).get("Bucket")
            if not (isinstance(bucket_ref, dict) and bucket_ref.get("Ref") == bucket_id):
                continue
            for stmt in res["Properties"]["PolicyDocument"].get("Statement", []):
                condition = stmt.get("Condition", {})
                secure = condition.get("Bool", {}).get("aws:SecureTransport")
                if stmt.get("Effect") == "Deny" and secure in ("false", False):
                    deny_statements.append(stmt)

        assert deny_statements, (
            "regional bucket policy must deny requests with "
            "aws:SecureTransport=false (TLS enforcement)"
        )

    def test_three_discovery_parameters_published(self) -> None:
        """Exactly name/arn/region are published under the discovery prefix."""
        template = _regional_template_json()
        resources = template.get("Resources", {})

        param_names = [
            res["Properties"]["Name"]
            for res in resources.values()
            if res.get("Type") == "AWS::SSM::Parameter"
            and isinstance(res.get("Properties", {}).get("Name"), str)
            and res["Properties"]["Name"].startswith(REGIONAL_SHARED_SSM_PARAMETER_PREFIX)
        ]

        assert set(param_names) == {
            f"{REGIONAL_SHARED_SSM_PARAMETER_PREFIX}/name",
            f"{REGIONAL_SHARED_SSM_PARAMETER_PREFIX}/arn",
            f"{REGIONAL_SHARED_SSM_PARAMETER_PREFIX}/region",
        }, f"unexpected discovery parameter set: {sorted(param_names)}"

    def test_pod_role_s3_grant_targets_only_the_regional_bucket(self) -> None:
        """The pod role's regional S3 grant reaches only this one bucket."""
        template = _regional_template_json()
        bucket_id = _regional_bucket_logical_id(template)
        statements = _pod_role_statements(template)

        s3_grants = [
            stmt
            for stmt in statements
            if stmt.get("Effect") == "Allow"
            and "s3:PutObject" in _as_action_set(stmt.get("Action", []))
            and _references_logical_id(stmt.get("Resource"), bucket_id)
        ]

        assert len(s3_grants) == 1, (
            f"expected exactly one regional-bucket S3 grant, found {len(s3_grants)}"
        )
        grant = s3_grants[0]
        assert _as_action_set(grant["Action"]) == _EXPECTED_S3_ACTIONS

        # The grant covers the bucket itself and its object-key space, and
        # every resource entry resolves back to this one bucket — no other
        # bucket and no bare "*" wildcard appears.
        resource_entries = _as_resource_list(grant["Resource"])
        assert len(resource_entries) == 2
        for entry in resource_entries:
            assert entry != "*"
            assert _references_logical_id(entry, bucket_id), (
                f"regional S3 grant resource {entry!r} must reference only the regional bucket"
            )

    def test_pod_role_kms_grant_targets_only_the_regional_key(self) -> None:
        """The pod role's regional KMS grant reaches only this bucket's key."""
        template = _regional_template_json()
        bucket_id = _regional_bucket_logical_id(template)
        key_id = _regional_key_logical_id(template, bucket_id)
        statements = _pod_role_statements(template)

        kms_grants = [
            stmt
            for stmt in statements
            if stmt.get("Effect") == "Allow"
            and "kms:Encrypt" in _as_action_set(stmt.get("Action", []))
            and _references_logical_id(stmt.get("Resource"), key_id)
        ]

        assert len(kms_grants) == 1, (
            f"expected exactly one regional-key KMS grant, found {len(kms_grants)}"
        )
        grant = kms_grants[0]
        assert _as_action_set(grant["Action"]) == _EXPECTED_KMS_ACTIONS

        resource_entries = _as_resource_list(grant["Resource"])
        assert len(resource_entries) == 1
        assert resource_entries[0] != "*"
        assert _references_logical_id(resource_entries[0], key_id), (
            "regional KMS grant must reference only the regional bucket's key"
        )

    def test_monitor_role_can_read_only_the_bucket_name_parameter(self) -> None:
        """The inference monitor's role may read the ``/name`` parameter, by literal ARN.

        The inference monitor resolves the Mooncake cold-tier bucket from
        ``/<project>/regional-shared-bucket/name`` at reconcile time. It runs
        under its own role (``InferenceMonitorRole``); job and model pods share
        the pod role, which holds no SSM grant. Live validation showed the read denied (the role had S3
        and KMS on the bucket but no SSM grant), which dropped the cold tier on
        every pass. The grant is one ``ssm:GetParameter`` statement whose only
        resource is that parameter's ARN — no wildcard and no other parameter.
        """
        template = _regional_template_json()

        def ssm_grants_of(role_prefix: str) -> list[dict[str, Any]]:
            return [
                stmt
                for stmt in _pod_role_statements(template, role_prefix)
                if stmt.get("Effect") == "Allow"
                and _as_action_set(stmt.get("Action", [])) & {"ssm:GetParameter", "ssm:*"}
            ]

        assert ssm_grants_of("ServiceAccountRole") == [], "the pod role must hold no SSM grant"
        ssm_grants = ssm_grants_of("InferenceMonitorRole")
        assert len(ssm_grants) == 1, (
            f"expected exactly one SSM read grant on the monitor role, found {len(ssm_grants)}"
        )
        grant = ssm_grants[0]
        assert _as_action_set(grant["Action"]) == {"ssm:GetParameter"}

        name_parameter_ids = [
            logical_id
            for logical_id, res in template.get("Resources", {}).items()
            if res.get("Type") == "AWS::SSM::Parameter"
            and res.get("Properties", {}).get("Name")
            == f"{REGIONAL_SHARED_SSM_PARAMETER_PREFIX}/name"
        ]
        assert len(name_parameter_ids) == 1

        resource_entries = _as_resource_list(grant["Resource"])
        assert len(resource_entries) == 1
        rendered = json.dumps(resource_entries[0])
        assert "*" not in rendered
        # The ARN is assembled around a Ref to the parameter construct itself
        # (Ref on an SSM parameter yields its name), so the grant is bound to
        # exactly the parameter this stack publishes.
        assert _references_logical_id(resource_entries[0], name_parameter_ids[0]), (
            f"monitor-role SSM grant must reference the /name discovery parameter, got {rendered}"
        )
