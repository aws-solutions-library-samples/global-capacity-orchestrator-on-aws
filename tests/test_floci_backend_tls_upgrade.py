"""Floci layer: the backend TLS certificate manager across ``gco upgrade``, release by release.

The manager (``lambda/tls-certificate-manager/handler.py``) keeps state that
outlives a release: the root CA in Secrets Manager, one leaf certificate per
Region in ACM, and the registry and trust-bundle parameters in SSM. A
``gco upgrade`` creates that state with one release's manager and updates it
with the next one's, and a failed update rolls back with the old properties.
Here the released managers, read from their git tags, and this commit's run in
process against the emulator, each handed the custom-resource event
CloudFormation would send it.

Floci keeps ACM strongly consistent and lenient where real ACM is neither, so
three AWS behaviors are modeled on top of it (docs/FLOCI_TESTING.md, gap 8):
the listing keeps naming a deleted certificate for a while, a reimport cannot
change a certificate's key type, and a certificate a listener uses cannot be
deleted. Floci refuses that last delete itself when an ALB listener holds the
certificate; the model marks certificates in use instead, because the test
creates no load balancers. The first stopped ``gco upgrade`` from v9.9.0 in
v9.10.0 and v9.10.1, and the first test proves the model reproduces that
failure.

Covered: the v9.10.1 manager failing that upgrade; an upgrade from the last
P-256 release replacing each unused leaf with a P-384 one under a new ARN
while the root keeps its P-256 key; an in-place deploy over running listeners
keeping the P-256 leaves; a failed upgrade, rolled back by either release's
manager, converging on the retry; an upgrade from the previous release
changing nothing; this commit's schedule renewing the previous release's
three-week-old leaves into the same ARNs on the same curve; this commit's
delete removing everything the previous release created; and the reimport
model itself.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import boto3
import pytest
from botocore.exceptions import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from gco import __version__
from gco.stacks.constants import (
    backend_tls_certificate_parameter_prefix,
    backend_tls_root_ca_parameter_name,
    backend_tls_root_secret_name,
    backend_tls_server_name,
)
from tests._aws import client_error
from tests._floci import floci_test_markers, unique_name
from tests._lambda_imports import load_lambda_module
from tests._released_code import (
    LAST_P256_RELEASE,
    TLS_LISTING_LAG_RELEASE,
    load_released_module,
    previous_release,
)

pytestmark = floci_test_markers()

HANDLER = "lambda/tls-certificate-manager/handler.py"
CERTIFICATE_REGIONS = ("us-east-1", "us-west-2")
#: The API Gateway stack's Region, where the manager runs and keeps its registry.
REGISTRY_REGION = "us-east-2"
#: This commit's release, as the stack passes it in the ``Release`` property.
CANDIDATE = f"v{__version__}"
P256 = "EC-prime256v1"
P384 = "EC-secp384r1"
#: How long the modeled ACM listing keeps naming a deleted certificate. Real
#: ACM was seen listing one in the same second its delete returned.
LISTING_LAG_SECONDS = 30.0


# ---------------------------------------------------------------------------
# AWS behaviors the emulator does not reproduce
# ---------------------------------------------------------------------------


def _key_type(certificate_pem: bytes | str) -> str:
    """ACM's name for a certificate's key type, as DescribeCertificate spells it."""
    data = certificate_pem.encode("ascii") if isinstance(certificate_pem, str) else certificate_pem
    key = x509.load_pem_x509_certificate(data).public_key()
    assert isinstance(key, ec.EllipticCurvePublicKey)
    return {"secp256r1": P256, "secp384r1": P384}[key.curve.name]


@dataclass
class AcmBehaviors:
    """Real ACM behaviors, registered on the session the managers' clients come from.

    ``lagging`` maps a deleted certificate to the time the listing stops
    naming it; ``in_use`` holds the certificates a load balancer uses.
    """

    session: boto3.Session
    lagging: dict[str, float] = field(default_factory=dict)
    in_use: set[str] = field(default_factory=set)

    def register(self) -> None:
        events = self.session.events
        events.register("before-parameter-build.acm.DeleteCertificate", self._before_delete)
        events.register("after-call.acm.DeleteCertificate", self._after_delete)
        events.register("after-call.acm.ListCertificates", self._list)
        events.register("before-parameter-build.acm.ImportCertificate", self._before_import)

    def catch_up(self) -> None:
        """The listing stops naming every deleted certificate."""
        self.lagging.clear()

    def _before_delete(self, params: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        arn = params["CertificateArn"]
        if arn in self.in_use:
            raise client_error(
                "ResourceInUseException",
                message=f"Certificate {arn} in use",
                operation="DeleteCertificate",
            )
        context["gco_deleted_certificate"] = arn

    def _after_delete(self, http_response: Any, context: dict[str, Any], **_: Any) -> None:
        arn = context.get("gco_deleted_certificate")
        if arn and http_response.status_code == 200:
            self.lagging[arn] = time.monotonic() + LISTING_LAG_SECONDS

    def _list(self, parsed: dict[str, Any], context: dict[str, Any], **_: Any) -> None:
        now = time.monotonic()
        listed = parsed.setdefault("CertificateSummaryList", [])
        names = {summary["CertificateArn"] for summary in listed}
        for arn, until in self.lagging.items():
            in_region = arn.split(":")[3] == context.get("client_region")
            if in_region and until > now and arn not in names:
                listed.append({"CertificateArn": arn, "Type": "IMPORTED"})

    def _before_import(self, params: dict[str, Any], **_: Any) -> None:
        arn = params.get("CertificateArn")
        if not arn:
            return
        # A session of its own: this one's handlers must not see the call.
        current = (
            boto3.Session()
            .client("acm", region_name=arn.split(":")[3])
            .describe_certificate(CertificateArn=arn)["Certificate"]["KeyAlgorithm"]
        )
        new = _key_type(params["Certificate"])
        if new != current:
            raise client_error(
                "ValidationException",
                message=f"The new certificate's key type {new} differs from {current}",
                operation="ImportCertificate",
            )


# ---------------------------------------------------------------------------
# One deployment's backend TLS state, as the API Gateway stack sets it up
# ---------------------------------------------------------------------------

_SETTINGS = json.loads((Path(__file__).resolve().parents[1] / "cdk.json").read_text())["context"][
    "backend_tls"
]
_POLICY = {
    "RootGeneration": "root_generation",
    "RootValidityDays": "root_validity_days",
    "RootRotateBeforeDays": "root_rotate_before_days",
    "RootActivationDelayHours": "root_activation_delay_hours",
    "RootOverlapDays": "root_overlap_days",
    "LeafValidityDays": "leaf_validity_days",
    "LeafRotateBeforeDays": "leaf_rotate_before_days",
}


@dataclass
class Deployment:
    """The custom resource's inputs, and a view of the state the managers keep."""

    project: str
    behaviors: AcmBehaviors
    #: A session without the modeled behaviors: what AWS actually holds.
    state: boto3.Session = field(default_factory=boto3.Session)

    def properties(self, release: str) -> dict[str, Any]:
        """``ResourceProperties`` as CloudFormation sends them: every scalar a string."""
        return {
            "ProjectName": self.project,
            "RegistryRegion": REGISTRY_REGION,
            "Regions": list(CERTIFICATE_REGIONS),
            "ServerName": backend_tls_server_name(self.project),
            "RootCaParameterName": backend_tls_root_ca_parameter_name(self.project),
            "CertificateParameterPrefix": backend_tls_certificate_parameter_prefix(self.project),
            **{name: str(_SETTINGS[key]) for name, key in _POLICY.items()},
            # The stack passes its release, so every release's deploy is an Update.
            "Release": release,
        }

    def event(self, request_type: str, release: str, *, old: str | None = None) -> dict[str, Any]:
        """The provider event for ``BackendTlsCertificates`` with ``release``'s properties.

        ``old`` names the release whose properties an Update replaces.
        """
        event: dict[str, Any] = {
            "RequestType": request_type,
            "ResourceProperties": self.properties(release),
            "PhysicalResourceId": f"{self.project}-backend-tls-certificates",
        }
        if old is not None:
            event["OldResourceProperties"] = self.properties(old)
        return event

    def registered(self, region: str) -> str | None:
        """The leaf ARN the registry names for ``region``."""
        ssm = self.state.client("ssm", region_name=REGISTRY_REGION)
        name = f"{backend_tls_certificate_parameter_prefix(self.project)}{region}"
        try:
            return str(ssm.get_parameter(Name=name)["Parameter"]["Value"])
        except ssm.exceptions.ParameterNotFound:
            return None

    def managed(self, region: str) -> dict[str, str]:
        """Every certificate in ``region`` tagged with this project: ARN to key type."""
        acm = self.state.client("acm", region_name=region)
        found = {}
        for page in acm.get_paginator("list_certificates").paginate(
            Includes={"keyTypes": ["EC_prime256v1", "EC_secp384r1"]}
        ):
            for summary in page["CertificateSummaryList"]:
                arn = summary["CertificateArn"]
                tags = acm.list_tags_for_certificate(CertificateArn=arn)["Tags"]
                if {"Key": "Project", "Value": self.project} in tags:
                    found[arn] = _key_type(acm.get_certificate(CertificateArn=arn)["Certificate"])
        return found

    def leaf(self, region: str) -> x509.Certificate:
        """The certificate behind the registered ARN."""
        arn = self.registered(region)
        assert arn is not None, f"no leaf is registered for {region}"
        acm = self.state.client("acm", region_name=region)
        pem = acm.get_certificate(CertificateArn=arn)["Certificate"]
        return x509.load_pem_x509_certificate(pem.encode("ascii"))

    def root(self) -> x509.Certificate:
        """The current root certificate the secret holds."""
        secret = self.state.client("secretsmanager", region_name=REGISTRY_REGION).get_secret_value(
            SecretId=backend_tls_root_secret_name(self.project)
        )
        pem = json.loads(secret["SecretString"])["current"]["certificate_pem"]
        return x509.load_pem_x509_certificate(pem.encode("ascii"))

    def trust_bundle(self) -> list[x509.Certificate] | None:
        """The root certificates the public trust-bundle parameter holds."""
        ssm = self.state.client("ssm", region_name=REGISTRY_REGION)
        try:
            value = ssm.get_parameter(Name=backend_tls_root_ca_parameter_name(self.project))
        except ssm.exceptions.ParameterNotFound:
            return None
        return x509.load_pem_x509_certificates(value["Parameter"]["Value"].encode("ascii"))


@pytest.fixture
def deployment(
    verified_floci_endpoint: str, floci_account: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Deployment]:
    """A fresh project: the root secret as CloudFormation creates it, and the manager's env."""
    del verified_floci_endpoint
    project = unique_name("gcotls")
    # The manager runs in the registry Region, and its Secrets Manager and
    # CloudWatch clients take the Lambda's own Region.
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGISTRY_REGION)
    monkeypatch.setenv("AWS_REGION", REGISTRY_REGION)
    # The secret's template and generated key, as the stack declares them.
    secret_arn = boto3.client("secretsmanager", region_name=REGISTRY_REGION).create_secret(
        Name=backend_tls_root_secret_name(project),
        SecretString=json.dumps({"state": "UNINITIALIZED", "bootstrap_nonce": unique_name("n")}),
    )["ARN"]
    environment = {
        "ROOT_SECRET_ARN": secret_arn,
        "AWS_PARTITION": "aws",
        "AWS_ACCOUNT_ID": floci_account,
        "PROJECT_NAME": project,
        "REGISTRY_REGION": REGISTRY_REGION,
        "CERTIFICATE_REGIONS": json.dumps(list(CERTIFICATE_REGIONS)),
        "BACKEND_TLS_SERVER_NAME": backend_tls_server_name(project),
        "ROOT_CA_PARAMETER_NAME": backend_tls_root_ca_parameter_name(project),
        "CERTIFICATE_PARAMETER_PREFIX": backend_tls_certificate_parameter_prefix(project),
        **{key.upper(): str(_SETTINGS[key]) for key in _POLICY.values()},
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    # The managers build their clients with boto3.client(), which uses the
    # default session: make it one that carries the modeled ACM behaviors.
    session = boto3.Session()
    behaviors = AcmBehaviors(session)
    behaviors.register()
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", session)
    deployed = Deployment(project, behaviors)
    yield deployed
    _remove(deployed, secret_arn)


def _remove(deployment: Deployment, secret_arn: str) -> None:
    """Leave the session's emulator account as the test found it.

    The harness inventory tests in the same session require an account
    without GCO resources.
    """
    for region in CERTIFICATE_REGIONS:
        acm = deployment.state.client("acm", region_name=region)
        for arn in deployment.managed(region):
            acm.delete_certificate(CertificateArn=arn)
    ssm = deployment.state.client("ssm", region_name=REGISTRY_REGION)
    for page in ssm.get_paginator("get_parameters_by_path").paginate(
        Path=f"/{deployment.project}/", Recursive=True
    ):
        for parameter in page["Parameters"]:
            ssm.delete_parameter(Name=parameter["Name"])
    deployment.state.client("secretsmanager", region_name=REGISTRY_REGION).delete_secret(
        SecretId=secret_arn, ForceDeleteWithoutRecovery=True
    )


@pytest.fixture(scope="module")
def released(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """The manager as a release shipped it: ``released("v9.9.0")``."""
    directory = tmp_path_factory.mktemp("released-tls-manager")

    def load(tag: str) -> ModuleType:
        return load_released_module(tag, HANDLER, directory)

    return load


@pytest.fixture(scope="module")
def candidate() -> ModuleType:
    """This commit's manager."""
    return load_lambda_module("tls-certificate-manager")


def _leaf_arns(deployment: Deployment) -> dict[str, str | None]:
    return {region: deployment.registered(region) for region in CERTIFICATE_REGIONS}


# ---------------------------------------------------------------------------
# Upgrades from the last P-256 release
# ---------------------------------------------------------------------------


def test_the_model_reproduces_the_v9_10_1_upgrade_failure(deployment, released):
    """Without this, the passing upgrades below would prove nothing about the listing lag."""
    released(LAST_P256_RELEASE).lambda_handler(deployment.event("Create", LAST_P256_RELEASE), None)
    with pytest.raises(
        RuntimeError,
        match=r"ResourceNotFoundException\) when calling the ListTagsForCertificate operation",
    ):
        released(TLS_LISTING_LAG_RELEASE).lambda_handler(
            deployment.event("Update", TLS_LISTING_LAG_RELEASE, old=LAST_P256_RELEASE), None
        )


def test_an_upgrade_from_the_last_p256_release_moves_each_unused_leaf_to_p384(
    deployment, released, candidate
):
    released(LAST_P256_RELEASE).lambda_handler(deployment.event("Create", LAST_P256_RELEASE), None)
    before = _leaf_arns(deployment)
    root = deployment.root()
    assert {region: deployment.managed(region) for region in CERTIFICATE_REGIONS} == {
        region: {before[region]: P256} for region in CERTIFICATE_REGIONS
    }

    # `gco upgrade` destroyed the regional stacks first: no listener holds a leaf.
    candidate.lambda_handler(deployment.event("Update", CANDIDATE, old=LAST_P256_RELEASE), None)

    for region in CERTIFICATE_REGIONS:
        arn = deployment.registered(region)
        assert arn is not None and arn != before[region]
        assert deployment.managed(region) == {arn: P384}
    # The root keeps its P-256 key, and the bundle still holds only that root.
    assert deployment.root() == root
    assert isinstance(root.public_key(), ec.EllipticCurvePublicKey)
    assert root.public_key().curve.name == "secp256r1"
    assert deployment.trust_bundle() == [root]


def test_an_in_place_deploy_over_running_listeners_keeps_the_p256_leaves(
    deployment, released, candidate
):
    released(LAST_P256_RELEASE).lambda_handler(deployment.event("Create", LAST_P256_RELEASE), None)
    before = _leaf_arns(deployment)
    deployment.behaviors.in_use.update(arn for arn in before.values() if arn)

    candidate.lambda_handler(deployment.event("Update", CANDIDATE, old=LAST_P256_RELEASE), None)

    assert _leaf_arns(deployment) == before
    for region in CERTIFICATE_REGIONS:
        assert deployment.managed(region) == {before[region]: P256}


@pytest.mark.parametrize("rollback", [LAST_P256_RELEASE, TLS_LISTING_LAG_RELEASE])
def test_a_failed_upgrade_rolled_back_by_either_release_converges_on_the_retry(
    deployment, released, candidate, rollback
):
    """The way a deployment went through v9.10.1, which this commit's upgrade must finish.

    CloudFormation rolls the custom resource back with an Update carrying the
    old properties. Which release's manager receives it depends on the order
    CloudFormation rolls the resources back in, so both are covered.
    """
    released(LAST_P256_RELEASE).lambda_handler(deployment.event("Create", LAST_P256_RELEASE), None)
    with pytest.raises(RuntimeError, match="ListTagsForCertificate"):
        released(TLS_LISTING_LAG_RELEASE).lambda_handler(
            deployment.event("Update", TLS_LISTING_LAG_RELEASE, old=LAST_P256_RELEASE), None
        )
    # The live run's rollback came after the listing caught up, and it
    # registered a new leaf in each Region.
    deployment.behaviors.catch_up()
    released(rollback).lambda_handler(
        deployment.event("Update", LAST_P256_RELEASE, old=TLS_LISTING_LAG_RELEASE), None
    )
    assert all(_leaf_arns(deployment).values())

    candidate.lambda_handler(deployment.event("Update", CANDIDATE, old=LAST_P256_RELEASE), None)

    for region in CERTIFICATE_REGIONS:
        arn = deployment.registered(region)
        assert arn is not None
        assert deployment.managed(region) == {arn: P384}


# ---------------------------------------------------------------------------
# Upgrades from the previous release, renewals and deletes
# ---------------------------------------------------------------------------


def test_an_upgrade_from_the_previous_release_changes_nothing(deployment, released, candidate):
    previous = previous_release()
    released(previous).lambda_handler(deployment.event("Create", previous), None)
    arns = _leaf_arns(deployment)
    leaves = {region: deployment.leaf(region) for region in CERTIFICATE_REGIONS}
    root = deployment.root()

    candidate.lambda_handler(deployment.event("Update", CANDIDATE, old=previous), None)

    assert _leaf_arns(deployment) == arns
    assert {region: deployment.leaf(region) for region in CERTIFICATE_REGIONS} == leaves
    assert deployment.root() == root


def test_this_commits_schedule_renews_the_previous_releases_leaves_in_place(
    deployment, released, candidate, monkeypatch
):
    """The first scheduled run after the upgrade, three weeks after the leaves were issued.

    ACM refuses a certificate that is not valid yet, as Floci does, so the
    previous release issues the leaves in the past rather than this commit
    renewing them in the future.
    """
    previous = previous_release()
    manager = released(previous)
    issued = datetime.now(UTC) - timedelta(days=21)
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_now", lambda: issued)
        manager.lambda_handler(deployment.event("Create", previous), None)
    arns = _leaf_arns(deployment)
    leaves = {region: deployment.leaf(region) for region in CERTIFICATE_REGIONS}
    root = deployment.root()

    result = candidate.lambda_handler({"Action": "Rotate"}, None)

    assert sorted(result["RotatedRegions"]) == sorted(CERTIFICATE_REGIONS)
    assert _leaf_arns(deployment) == arns
    assert deployment.root() == root
    for region in CERTIFICATE_REGIONS:
        renewed = deployment.leaf(region)
        assert renewed.serial_number != leaves[region].serial_number
        assert renewed.not_valid_after_utc > leaves[region].not_valid_after_utc
        assert deployment.managed(region) == {arns[region]: _key_type_of(leaves[region])}


def _key_type_of(certificate: x509.Certificate) -> str:
    return _key_type(certificate.public_bytes(serialization.Encoding.PEM))


def test_this_commits_delete_removes_everything_the_previous_release_created(
    deployment, released, candidate
):
    previous = previous_release()
    released(previous).lambda_handler(deployment.event("Create", previous), None)
    arns = _leaf_arns(deployment)
    assert all(arns.values()) and deployment.trust_bundle()

    candidate.lambda_handler(deployment.event("Delete", previous), None)

    for region, arn in arns.items():
        assert deployment.registered(region) is None
        assert deployment.managed(region) == {}
        with pytest.raises(ClientError, match="ResourceNotFoundException"):
            deployment.state.client("acm", region_name=region).describe_certificate(
                CertificateArn=arn
            )
    assert deployment.trust_bundle() is None


# ---------------------------------------------------------------------------
# The models themselves
# ---------------------------------------------------------------------------


def _self_signed(curve: ec.EllipticCurve) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(curve)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "model.gco.internal")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return (
        certificate.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


def test_the_modeled_acm_refuses_a_reimport_that_changes_the_key_type(deployment):
    """Real ACM keeps a certificate's key type for life; Floci would accept the change."""
    acm = boto3.client("acm", region_name=CERTIFICATE_REGIONS[0])
    certificate, key = _self_signed(ec.SECP256R1())
    arn = acm.import_certificate(
        Certificate=certificate,
        PrivateKey=key,
        Tags=[{"Key": "Project", "Value": deployment.project}],
    )["CertificateArn"]
    renewed, renewed_key = _self_signed(ec.SECP256R1())
    acm.import_certificate(CertificateArn=arn, Certificate=renewed, PrivateKey=renewed_key)

    moved, moved_key = _self_signed(ec.SECP384R1())
    with pytest.raises(ClientError, match="ValidationException"):
        acm.import_certificate(CertificateArn=arn, Certificate=moved, PrivateKey=moved_key)
    assert deployment.managed(CERTIFICATE_REGIONS[0]) == {arn: P256}
