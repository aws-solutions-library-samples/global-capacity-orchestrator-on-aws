"""The execution role every ``cr.AwsCustomResource`` of the regional stack runs as.

The role is created before any custom resource that uses it (see
``_create_aws_custom_resource_role`` for the IAM propagation race this avoids),
and each SSM reader adds a read of exactly its parameter. The backend TLS
certificate ARN of this Region is the first such read.
"""

from __future__ import annotations

from aws_cdk import aws_iam as iam
from aws_cdk import custom_resources as cr

from gco.stacks.constants import backend_tls_certificate_arn_parameter_name
from gco.stacks.regional.base import RegionalStackBase


class CustomResourceRoleMixin(RegionalStackBase):
    """The shared custom-resource role, its SSM read grants and the backend TLS ARN read."""

    def _create_aws_custom_resource_role(self) -> None:
        """Pre-create the execution role shared by every ``AwsCustomResource``.

        CDK's ``cr.AwsCustomResource`` defaults to auto-generating a per-
        construct Lambda execution role from the ``policy=`` parameter.
        Internally, CDK deduplicates those auto-generated roles onto a
        single *singleton* provider Lambda (logical id prefix
        ``AWS679f53fac002430cb0da5b7982bd22872``), and merges each custom
        resource's policy statements onto that Lambda's role at stack
        create time. On cold deploys, CloudFormation invokes the Lambda
        within 2-3 seconds of attaching a new policy statement, which is
        faster than IAM's global propagation window. The symptom is a
        ``iam:PassRole NOT authorized`` failure on whichever addon role
        update happens to run right after its ``iam:PassRole`` policy
        statement was attached but before it had replicated.

        The fix is to create the role up front, attach every policy
        statement the stack will need during stack creation, and pass
        ``role=self.aws_custom_resource_role`` to every
        ``AwsCustomResource`` instead of ``policy=``. Because the role
        already exists — and its inline policy has had minutes to
        replicate by the time any ``AwsCustomResource`` actually fires —
        the race disappears entirely.

        This method creates the role with the one statement we can compute
        without a cluster reference (EKS ``UpdateAddon`` / ``DescribeAddon``
        scoped to this cluster). Every other statement is appended next to
        the custom resource that needs it, each on an exact ARN: an
        ``ssm:GetParameter`` per global-region parameter a reader resolves
        (``_grant_custom_resource_parameter_read``), and the ``iam:PassRole``
        statements for individual addon roles (EFS CSI, FSx CSI, CloudWatch
        Observability), appended by each ``_create_*_addon`` method after the
        corresponding IRSA role has been created.
        """
        self.aws_custom_resource_role = iam.Role(
            self,
            "AwsCustomResourceRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description=(
                "Shared execution role for every cr.AwsCustomResource in this "
                "stack. Pre-created to avoid the IAM policy propagation race "
                "that occurs when CDK auto-generates per-CR roles and the "
                "singleton provider Lambda fires before the freshly-attached "
                "policy has replicated globally."
            ),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # EKS UpdateAddon / DescribeAddon — used by the three updateAddon
        # custom resources (EFS CSI, FSx CSI, CloudWatch Observability).
        # Scoped to this cluster's addons by ARN.
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["eks:UpdateAddon", "eks:DescribeAddon"],
                resources=[
                    f"arn:{self.partition}:eks:{self.deployment_region}:{self.account}"
                    f":addon/{self.cluster_config.cluster_name}/*"
                ],
            )
        )

        # cdk-nag: the ``eks:UpdateAddon`` / ``eks:DescribeAddon`` statement
        # uses ``addon/<cluster>/*`` as its resource because the same shared
        # role is consumed by three different updateAddon custom resources
        # (EFS CSI, FSx CSI, CloudWatch Observability). Each addon has its
        # own ARN and we'd otherwise need three separate statements that each
        # grant access to a known addon name. The wildcard is scoped to a
        # single cluster in a single region in a single account — it cannot
        # be used against any addon belonging to a different cluster or a
        # different service.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.aws_custom_resource_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Scoped to a single EKS cluster's addons "
                        "(addon/<cluster>/*): the three updateAddon custom "
                        "resources share this role and the addons are created "
                        "later in the same stack. Every SSM read on the role "
                        "names its exact parameter ARN. The shared role pattern "
                        "itself is deliberate — see "
                        "_create_aws_custom_resource_role docstring for why "
                        "we pre-create instead of letting CDK auto-generate "
                        "per-CR roles."
                    ),
                    "appliesTo": [
                        f"Resource::arn:<AWS::Partition>:eks:{self.deployment_region}"
                        f":<AWS::AccountId>:addon/{self.cluster_config.cluster_name}/*",
                    ],
                },
            ],
        )

    def _grant_custom_resource_parameter_read(self, parameter_name: str) -> None:
        """Let the shared custom-resource role read one global-region parameter.

        Every ``AwsCustomResource`` that calls ``SSM getParameter`` runs as
        ``aws_custom_resource_role`` and reads a parameter another stack
        publishes in the global region under a name known at synthesis, so
        each reader grants itself exactly that ARN instead of the role
        holding a wildcard over the project's (or every) parameter.
        """
        self.aws_custom_resource_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.config.get_global_region()}:"
                    f"{self.account}:parameter{parameter_name}"
                ],
            )
        )

    def _resolve_backend_tls_certificate_arn(self) -> str:
        """Read this region's stable imported ACM ARN from global-region SSM.

        The certificate manager publishes one fixed ARN per workload region.
        The regional Ingress consumes the token directly, which creates a
        CloudFormation dependency ensuring the certificate exists before the
        HTTPS listener is reconciled. The shared custom-resource role reads
        exactly this parameter.
        """
        project_name = self.config.get_project_name()
        parameter_name = backend_tls_certificate_arn_parameter_name(
            project_name, self.deployment_region
        )
        self._grant_custom_resource_parameter_read(parameter_name)
        reader = cr.AwsCustomResource(
            self,
            "GetBackendTlsCertificateArn",
            on_create=cr.AwsSdkCall(
                service="SSM",
                action="getParameter",
                parameters={"Name": parameter_name},
                region=self.config.get_global_region(),
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{project_name}-backend-tls-certificate-{self.deployment_region}"
                ),
            ),
            on_update=cr.AwsSdkCall(
                service="SSM",
                action="getParameter",
                parameters={"Name": parameter_name},
                region=self.config.get_global_region(),
            ),
            role=self.aws_custom_resource_role,
        )
        reader.node.add_dependency(self.aws_custom_resource_role)
        return str(reader.get_response_field("Parameter.Value"))
