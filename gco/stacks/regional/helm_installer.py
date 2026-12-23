"""The Helm installer Lambda and the state machines that converge and tear down the cluster.

The convergence state machine applies the base manifests, installs the Helm
charts in ``lambda/helm-installer/charts.yaml`` order, applies the post-Helm
manifests and publishes the Gateway ALB (registering it with Global
Accelerator where that is enabled). The teardown state machine uninstalls the
charts in reverse order when the stack is deleted, before the cluster's
authentication goes away.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import aws_cdk.aws_eks_v2 as eks
import yaml
from aws_cdk import CustomResource, Duration, RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as sfn_tasks
from aws_cdk import custom_resources as cr

from gco.slurm_config import SLURM_CLUSTER_CHART_NAME
from gco.stacks.constants import LAMBDA_PYTHON_RUNTIME
from gco.stacks.lambda_assets import lambda_source_code
from gco.stacks.regional.base import RegionalStackBase

#: Stack-delete Helm uninstall task budgets (minutes) for the charts whose
#: installer deletes their custom resources before ``helm uninstall``
#: (``CHART_CUSTOM_RESOURCE_API_GROUPS`` in lambda/helm-installer/handler.py).
#: Every other chart but the LBC gets two minutes, which covers the 75-second
#: Helm process cap. A budget covers the handler's sequence with every call at
#: its own timeout: the 10 s release lookup, one 10 s discovery call per API
#: group and scope (namespaced and cluster-scoped, or the release namespace
#: alone for Argo CD), one 55 s delete per pass (a scope's last-deleted types
#: get a pass of their own) and the Helm uninstall's process cap. A pass whose
#: delete stalls goes on to strip finalizers and delete again, which can take
#: longer; the task then times out and the stack delete is retried.
#: tests/test_platform_addon_charts.py recomputes each sum from the handler.
_UNINSTALL_TIMEOUT_MINUTES: dict[str, int] = {
    # 10 + 4 x 10 + 2 x 55 + 195 = 355 s: KEDA also gets a dedicated
    # three-minute Helm deadline (195 s cap), as the last chart in the chain
    # whose Helm wait covers finalizing its CRDs (KEDA_UNINSTALL_TIMEOUT).
    "keda": 6,
    # 10 + 2 x 10 + 2 x 55 + 75 = 215 s.
    "kueue": 4,
    # 10 + 1 x 10 + 2 x 55 + 75 = 205 s (release namespace only; AppProjects
    # in a pass after the Applications).
    "argocd": 4,
    # 10 + 8 x 10 + 4 x 55 + 75 = 385 s (four API groups; packages in a pass
    # after the definitions and Compositions, in both scopes).
    "crossplane": 7,
    # 10 + 2 x 10 + 2 x 55 + 75 = 215 s. The Slinky cluster's NodeSets drain
    # their Slurm nodes and carry job-protection PDBs; the installer deletes
    # every slinky.slurm.net resource before `helm uninstall` so the
    # controller is still there to clear the finalizers.
    SLURM_CLUSTER_CHART_NAME: 4,
    # 10 + 1 x 10 + 1 x 55 + 75 = 150 s (release namespace only). The
    # Prometheus Operator holds a status-cleanup finalizer on GCO's
    # Prometheus and Alertmanager, so they go while it still runs.
    "kube-prometheus-stack": 3,
}


#: How the state machines wait for Global Accelerator to deploy this Region's
#: endpoint change: they retry the GA Lambda's AcceleratorNotDeployedError
#: every 30 seconds instead of having a Lambda wait in place. Another Region's
#: change in the same accelerator can stretch the wait past what one 15-minute
#: invocation allows. On live runs one Region's removal deployed in about 30
#: seconds, but two Regions removing theirs at once (``destroy-all
#: --parallel``) took 12 to 13 minutes, and in a ``deploy-all -p`` us-east-1's
#: registration waited 11.3 minutes because us-west-2 registered 4 minutes
#: after it.
#:
#: Teardown polls the removal for up to 20 minutes, which keeps the teardown
#: inside its 56-minute cap. Convergence polls the registration for up to 30
#: minutes; its state machine has two hours.
_GA_DEPLOYED_POLL_INTERVAL_SECONDS = 30


_GA_REMOVAL_POLL_ATTEMPTS = 40


_GA_REGISTRATION_POLL_ATTEMPTS = 60


def _load_helm_chart_order() -> list[str]:
    """Return helm chart names in their canonical install order.

    Reads ``lambda/helm-installer/charts.yaml`` (the source of truth, in file
    order) so the Step Functions state machine has exactly one task per chart,
    in the same order every deploy — kueue stays last because its mutating
    webhook intercepts every Job/Deployment. Missing or malformed chart data
    aborts synthesis rather than silently omitting every Helm install/uninstall.
    """
    charts_path = Path(__file__).resolve().parents[3] / "lambda" / "helm-installer" / "charts.yaml"
    try:
        with open(charts_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(f"Unable to load Helm chart order from {charts_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Helm chart config {charts_path} must be an object")
    charts = data.get("charts")
    if not isinstance(charts, dict) or not charts:
        raise RuntimeError(
            f"Helm chart config {charts_path} must contain a non-empty charts object"
        )
    if any(not isinstance(name, str) or not name for name in charts):
        raise RuntimeError(f"Helm chart config {charts_path} contains an invalid chart name")
    return list(charts)


class HelmInstallerMixin(RegionalStackBase):
    """The Helm installer Lambda, the convergence state machine and the Helm teardown."""

    def _create_helm_installer_lambda(self) -> None:
        """Create Lambda function to install Helm charts (KEDA, NVIDIA DRA, etc.).

        This Lambda uses Helm to install charts that require complex setup
        (TLS certificates, CRDs, etc.) that are difficult to manage via raw manifests.

        Charts installed:
        - KEDA: Kubernetes Event-Driven Autoscaling (mandatory, always installed)
        - Volcano, KubeRay, Kueue, cert-manager, and other schedulers (toggle via cdk.json)
        """
        project_name = self.config.get_project_name()

        # Create IAM role for Helm installer Lambda
        helm_lambda_role = iam.Role(
            self,
            "HelmInstallerLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaVPCAccessExecutionRole"
                ),
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # DescribeCluster (endpoint and CA for the kubeconfig) is the
        # handler's only EKS call; Kubernetes rights come from the access
        # entry below and the token is a presigned sts:GetCallerIdentity URL.
        helm_lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["eks:DescribeCluster"],
                resources=[self.cluster.cluster_arn],
            )
        )

        # Create security group for Helm installer Lambda
        helm_lambda_sg = ec2.SecurityGroup(
            self,
            "HelmInstallerLambdaSG",
            vpc=self.vpc,
            description="Security group for Helm installer Lambda to access EKS cluster",
            security_group_name=f"{project_name}-helm-lambda-sg-{self.deployment_region}",
            allow_all_outbound=True,
        )

        # Allow Lambda to access EKS cluster API
        self.cluster.cluster_security_group.add_ingress_rule(
            peer=helm_lambda_sg,
            connection=ec2.Port.tcp(443),
            description="Allow Helm installer Lambda to access EKS API",
        )

        # Build Docker image for Helm installer Lambda
        # Points at helm-installer-build/ which is rebuilt fresh every deploy
        # by _build_helm_installer_lambda() in cli/stacks/asset_builds.py
        ecr_assets.DockerImageAsset(
            self,
            "HelmInstallerImage",
            directory="lambda/helm-installer-build",
            platform=ecr_assets.Platform.LINUX_AMD64,
        )

        # Create Lambda function using Docker image
        # Store function name as string attribute for cross-stack references
        # This avoids CDK cross-environment resolution issues when account is unresolved
        self.helm_installer_lambda_function_name = f"{project_name}-helm-{self.deployment_region}"
        self.helm_installer_lambda = lambda_.DockerImageFunction(
            self,
            "HelmInstallerFunction",
            function_name=self.helm_installer_lambda_function_name,
            code=lambda_.DockerImageCode.from_image_asset(
                directory="lambda/helm-installer-build",
                platform=ecr_assets.Platform.LINUX_AMD64,
            ),
            timeout=Duration.minutes(15),
            memory_size=1024,
            architecture=lambda_.Architecture.X86_64,
            role=helm_lambda_role,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            security_groups=[helm_lambda_sg],
            environment={
                "CLUSTER_NAME": self.cluster.cluster_name,
                "REGION": self.deployment_region,
                "PROJECT_NAME": project_name,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Allow the installer to record per-chart add-on status to SSM so the
        # add-on layer's health is observable out-of-band (decoupled from the
        # CloudFormation rollback path). Read back via `gco stacks addons-status`.
        helm_lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{project_name}/addons/*"
                ],
            )
        )

        # Add EKS access entry for the Lambda role
        self.helm_installer_access_entry = eks.AccessEntry(
            self,
            "HelmInstallerLambdaAccessEntry",
            cluster=self.cluster,  # type: ignore[arg-type]
            principal=helm_lambda_role.role_arn,
            access_policies=[
                eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy", access_scope_type=eks.AccessScopeType.CLUSTER
                )
            ],
        )

        # ------------------------------------------------------------------
        # Step Functions state machine: one task per chart, in charts.yaml
        # order. Each chart gets its own retry + Step Functions console
        # visibility, and — critically — no single Lambda invocation is bound
        # by the 15-minute Lambda limit, so a slow operator (e.g. a cold NVIDIA
        # image pull) just costs extra retries instead of failing the deploy.
        # ------------------------------------------------------------------
        chart_order = _load_helm_chart_order()

        def _chart_task(chart_name: str) -> sfn_tasks.LambdaInvoke:
            task = sfn_tasks.LambdaInvoke(
                self,
                f"HelmChart-{chart_name}",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "install_chart",
                        "Chart": chart_name,
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "EnabledCharts": sfn.JsonPath.list_at("$.EnabledCharts"),
                        "Charts": sfn.JsonPath.object_at("$.Charts"),
                        "KedaOperatorRoleArn": sfn.JsonPath.string_at("$.KedaOperatorRoleArn"),
                    }
                ),
                payload_response_only=True,
                # Keep the execution input intact so the next chart task can
                # still read $.ClusterName, $.EnabledCharts, etc.
                result_path="$.lastChart",
                task_timeout=sfn.Timeout.duration(Duration.minutes(16)),
            )
            # Per-chart retry with backoff. A cold image pull or a webhook race
            # clears on a later attempt; only after exhausting these does the
            # chart (and the deploy) fail.
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=4,
                interval=Duration.seconds(30),
                backoff_rate=2.0,
                max_delay=Duration.minutes(5),
            )
            return task

        def _kubectl_task(task_id: str, *, post_helm: bool) -> sfn_tasks.LambdaInvoke:
            """One kubectl-apply pass (base or post-Helm) as a state-machine task.

            Reads ClusterName / Region / ImageReplacements from the execution
            input; the handler raises on any manifest failure so the task's
            Retry/Catch can react.
            """
            task = sfn_tasks.LambdaInvoke(
                self,
                task_id,
                lambda_function=self.kubectl_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "apply_manifests",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "ImageReplacements": sfn.JsonPath.object_at("$.ImageReplacements"),
                        "PostHelm": "true" if post_helm else "false",
                    }
                ),
                payload_response_only=True,
                # Keep the execution input intact so later tasks still read
                # $.ClusterName, $.ImageReplacements, $.EndpointGroupArn, etc.
                result_path="$.lastApply",
                task_timeout=sfn.Timeout.duration(Duration.minutes(15)),
            )
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=3,
                interval=Duration.seconds(30),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        def _manifest_validation_task() -> sfn_tasks.LambdaInvoke:
            """Require every effective raw manifest object to exist and be ready."""
            task = sfn_tasks.LambdaInvoke(
                self,
                "ValidateKubernetesManifests",
                lambda_function=self.kubectl_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "validate_manifests",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "ImageReplacements": sfn.JsonPath.object_at("$.ImageReplacements"),
                        "DeploymentToken": sfn.JsonPath.string_at("$.DeploymentToken"),
                    }
                ),
                payload_response_only=True,
                result_path="$.manifestValidation",
                task_timeout=sfn.Timeout.duration(Duration.minutes(15)),
            )
            # Cold EKS Auto Mode clusters can need more than the original
            # ~9-minute retry schedule for node capacity, cert-manager Secrets,
            # PDBs, and EndpointSlices to converge. Validation is read-only;
            # eight retries sample through ~21 minutes without replaying apply.
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=8,
                interval=Duration.minutes(1),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        def _helm_validation_task() -> sfn_tasks.LambdaInvoke:
            """Require every configured Helm release and rendered object to be ready."""
            task = sfn_tasks.LambdaInvoke(
                self,
                "ValidateHelmReleases",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "validate_releases",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "EnabledCharts": sfn.JsonPath.list_at("$.EnabledCharts"),
                        "Charts": sfn.JsonPath.object_at("$.Charts"),
                        "DeploymentToken": sfn.JsonPath.string_at("$.DeploymentToken"),
                    }
                ),
                payload_response_only=True,
                result_path="$.helmValidation",
                task_timeout=sfn.Timeout.duration(Duration.minutes(16)),
            )
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=4,
                interval=Duration.minutes(1),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        def _endpoint_publication_task() -> sfn_tasks.LambdaInvoke:
            """Publish the exact Gateway ALB and optionally register it with GA."""
            payload: dict[str, Any] = {
                "Action": "publish_gateway_endpoint",
                "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                "Region": sfn.JsonPath.string_at("$.Region"),
                "RegistryRegion": sfn.JsonPath.string_at("$.RegistryRegion"),
                "ProjectName": sfn.JsonPath.string_at("$.ProjectName"),
            }
            if self.global_accelerator_enabled:
                payload["EndpointGroupArn"] = sfn.JsonPath.string_at("$.EndpointGroupArn")
                # The configured health-check contract is a synth-time
                # constant, so it is baked into the task payload as literals
                # rather than threaded through the execution input: replayed
                # pre-upgrade inputs (`gco stacks addons install`) carry no
                # such keys, and a JsonPath reference to an absent input key
                # would fail the whole convergence pipeline. The handler's
                # defaults match the values it historically hardcoded.
                ga_config = self.config.get_global_accelerator_config()
                payload["GaHealthCheckPath"] = ga_config.get("health_check_path", "/api/v1/health")
                payload["GaHealthCheckInterval"] = ga_config.get("health_check_interval", 30)
                payload["GaHealthCheckThreshold"] = ga_config.get("health_check_threshold", 3)

            task = sfn_tasks.LambdaInvoke(
                self,
                "PublishGatewayEndpoint",
                lambda_function=self.ga_registration_lambda,
                payload=sfn.TaskInput.from_object(payload),
                payload_response_only=True,
                result_path="$.endpointPublication",
                task_timeout=sfn.Timeout.duration(Duration.minutes(16)),
            )
            if self.global_accelerator_enabled:
                # The handler registers the ALB, then raises this until the
                # accelerator has deployed the change; only then does it
                # publish the registry parameter. Every step is idempotent, so
                # each retry re-checks the same registration.
                task.add_retry(
                    errors=["AcceleratorNotDeployedError"],
                    interval=Duration.seconds(_GA_DEPLOYED_POLL_INTERVAL_SECONDS),
                    max_attempts=_GA_REGISTRATION_POLL_ATTEMPTS,
                    backoff_rate=1.0,
                )
            task.add_retry(
                errors=["States.ALL"],
                max_attempts=3,
                interval=Duration.seconds(30),
                backoff_rate=2.0,
                max_delay=Duration.minutes(3),
            )
            return task

        chart_tasks = [_chart_task(name) for name in chart_order]

        # The state machine owns the full convergence pipeline:
        #   base apply -> Helm charts -> post-Helm apply -> exhaustive raw
        #   manifest validation -> exhaustive Helm/rendered-object validation
        #   -> unconditional Gateway endpoint publication, with optional Global
        #      Accelerator registration.
        #
        # Individual chart failures still continue so every release gets an
        # install attempt and diagnostic. The terminal validators then make the
        # overall execution fail unless every expected object and release is
        # present and ready. Post-Helm apply, both validators, and endpoint
        # publication deliberately have no catch-to-success path: topology may
        # trust only an exact SUCCEEDED execution for the current deployment
        # token.
        done = sfn.Succeed(self, "HelmInstallComplete")
        base_apply = _kubectl_task("ApplyBaseManifests", post_helm=False)
        post_apply = _kubectl_task("ApplyPostHelmManifests", post_helm=True)
        manifest_validation = _manifest_validation_task()
        helm_validation = _helm_validation_task()

        endpoint_publication = _endpoint_publication_task()
        post_apply.next(manifest_validation)
        manifest_validation.next(helm_validation)
        helm_validation.next(endpoint_publication)
        endpoint_publication.next(done)

        if chart_tasks:
            for i, task in enumerate(chart_tasks):
                next_state: sfn.IChainable = (
                    chart_tasks[i + 1] if i + 1 < len(chart_tasks) else post_apply
                )
                task.add_catch(
                    next_state,
                    errors=["States.ALL"],
                    result_path="$.lastChartError",
                )
                task.next(next_state)
            base_apply.next(chart_tasks[0])
        else:  # pragma: no cover - charts.yaml is always present in the repo
            base_apply.next(post_apply)

        # base apply has NO catch on purpose: a persistent base-manifest failure
        # fails the execution rather than converging onto an incomplete base.
        start_state: sfn.IChainable = base_apply

        helm_sm_log_group = logs.LogGroup(
            self,
            "HelmInstallStateMachineLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.helm_install_state_machine = sfn.StateMachine(
            self,
            "HelmInstallStateMachine",
            definition_body=sfn.DefinitionBody.from_chainable(start_state),
            state_machine_type=sfn.StateMachineType.STANDARD,
            timeout=Duration.hours(2),
            tracing_enabled=True,
            logs=sfn.LogOptions(destination=helm_sm_log_group, level=sfn.LogLevel.ALL),
        )

        # Thin fire-and-forget provider: onEvent starts the execution and
        # returns immediately. It does no Helm/Kubernetes work, so it never
        # approaches the Lambda timeout — all the heavy lifting lives in the
        # state machine, which converges charts in the background.
        helm_orchestrator_on_event = lambda_.Function(
            self,
            "HelmOrchestratorOnEvent",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.on_event",
            code=lambda_source_code("lambda/helm-orchestrator"),
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )
        self.helm_install_state_machine.grant_start_execution(helm_orchestrator_on_event)
        self.helm_install_state_machine.grant_execution(
            helm_orchestrator_on_event,
            "states:StopExecution",
            "states:DescribeExecution",
        )

        # Let on_event persist the execution input to SSM so the add-on install
        # can be replayed out-of-band (gco stacks addons install) without the
        # CLI reconstructing chart config or the KEDA role ARN.
        helm_orchestrator_on_event.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "ssm:PutParameter",
                    "ssm:GetParameter",
                    "ssm:DeleteParameter",
                ],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{project_name}/addons/*"
                ],
            )
        )

        # HelmInstallCharts depends on this explicit bounded-retention group,
        # forcing the trigger's final provider invocation to finish before
        # CloudFormation removes the group.
        self.helm_installer_provider = cr.Provider(
            self,
            "HelmInstallerProvider",
            on_event_handler=helm_orchestrator_on_event,
            log_group=self.helm_installer_provider_log_group,
        )

        # Unlike create/update convergence, stack deletion must be synchronous:
        # Helm releases can own admission webhooks, load balancers, and CRs that
        # have to disappear while the Kubernetes API and installer AccessEntry
        # still exist. A delete-only provider waits on a reverse-order state
        # machine and fails CloudFormation if any real uninstall fails.
        self._create_helm_teardown(chart_order)

        # cdk-nag suppressions for the install path.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            helm_lambda_role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The only Resource:* statement is xray:PutTraceSegments and "
                        "xray:PutTelemetryRecords, which CDK adds for active Lambda "
                        "tracing and X-Ray grants only on Resource:*. EKS access is "
                        "DescribeCluster on this cluster's ARN, SSM writes are limited "
                        "to /<project>/addons/*, and the Kubernetes permissions the "
                        "charts need come from the cluster access entry rather than IAM."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
        # The state machine role (auto-generated) invokes the worker Lambda
        # across versions using the AWS-standard ``:*`` qualifier that cannot be
        # enumerated at synth time.
        acknowledge_nag_findings(
            self.helm_install_state_machine,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The state machine invokes the helm worker Lambda; CDK grants "
                        "lambda:InvokeFunction with the :* version qualifier, which is the "
                        "standard form and cannot be narrowed at synth time."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
        acknowledge_nag_findings(
            helm_orchestrator_on_event,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Lambda active tracing requires X-Ray write APIs against "
                        "Resource::*, as X-Ray does not expose resource-level "
                        "permissions for these telemetry calls."
                    ),
                    "appliesTo": ["Resource::*"],
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "If execution metadata persistence fails, the orchestrator must "
                        "stop the just-started convergence execution before CloudFormation "
                        "can roll back. This grant is limited to executions of the single "
                        "regional Helm install state machine."
                    ),
                    "appliesTo": [
                        "Resource::arn:<AWS::Partition>:states:<AWS::Region>:"
                        "<AWS::AccountId>:execution:"
                        '{"Fn::Select":[6,{"Fn::Split":[":",'
                        '{"Ref":"HelmInstallStateMachine7DB71CDC"}]}]}:*'
                    ],
                },
            ],
        )

        # The cr.Provider framework auto-generates a framework-onEvent Lambda and
        # its role (and, were an is_complete_handler set, a waiter state machine —
        # which this fire-and-forget provider does NOT create). None of these are
        # configurable by us: the framework role invokes our handler Lambda via
        # the standard ``<lambda-arn>:*`` version qualifier that cannot be narrowed
        # at synth time. Suppress the relevant rules across the whole provider
        # subtree; appliesTo is omitted because the findings are granted on
        # CDK-managed resources we do not author. The SF1/SF2/X-Ray entries are
        # retained defensively to cover any helper state machine the framework may
        # emit across CDK versions; they are harmless no-ops when none exists.
        acknowledge_nag_findings(
            self.helm_installer_provider,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "CDK custom-resource provider framework roles invoke the "
                        "orchestrator Lambdas via the standard '<lambda-arn>:*' version "
                        "qualifier, which cannot be enumerated at synth time."
                    ),
                    "appliesTo": [
                        "Resource::<HelmOrchestratorOnEventD0D51D9B.Arn>:*",
                    ],
                },
                {
                    "id": "AwsSolutions-SF1",
                    "reason": (
                        "The waiter state machine is auto-generated by the CDK "
                        "cr.Provider framework and does not expose log configuration; "
                        "ALL-event logging cannot be enabled on it."
                    ),
                },
                {
                    "id": "AwsSolutions-SF2",
                    "reason": (
                        "The waiter state machine is auto-generated by the CDK "
                        "cr.Provider framework and does not expose tracing "
                        "configuration; X-Ray cannot be enabled on it."
                    ),
                },
                {
                    "id": "Serverless-StepFunctionStateMachineXray",
                    "reason": (
                        "The waiter state machine is auto-generated by the CDK "
                        "cr.Provider framework and does not expose tracing "
                        "configuration; X-Ray cannot be enabled on it."
                    ),
                },
            ],
        )

    def _create_helm_teardown(self, chart_order: list[str]) -> None:
        """Create the synchronous, reverse-order Helm stack-delete path.

        Create/update remain fire-and-forget through ``HelmInstallCharts``. This
        separate custom resource is a no-op for those events, but on Delete it
        starts a state machine whose per-chart tasks call ``uninstall_chart`` in
        reverse install order. The provider polls to terminal state, so a failed
        release blocks deletion before EKS authentication or the API disappears.
        """

        lbc_chart = "aws-load-balancer-controller"
        if not chart_order or chart_order[0] != lbc_chart:
            raise RuntimeError(
                "aws-load-balancer-controller must be the first Helm chart for safe teardown"
            )

        provider_code = lambda_source_code("lambda/helm-installer")
        drain_checker = lambda_.Function(
            self,
            "HelmTeardownDrainChecker",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="teardown_provider.drain_install_executions",
            code=provider_code,
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "INSTALL_STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        def _uninstall_task(chart_name: str) -> sfn_tasks.LambdaInvoke:
            timeout_minutes = (
                5 if chart_name == lbc_chart else _UNINSTALL_TIMEOUT_MINUTES.get(chart_name, 2)
            )
            task = sfn_tasks.LambdaInvoke(
                self,
                f"HelmUninstallChart-{chart_name}",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "uninstall_chart",
                        "Chart": chart_name,
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                        "EnabledCharts": sfn.JsonPath.list_at("$.EnabledCharts"),
                        "Charts": sfn.JsonPath.object_at("$.Charts"),
                        "KedaOperatorRoleArn": sfn.JsonPath.string_at("$.KedaOperatorRoleArn"),
                    }
                ),
                payload_response_only=True,
                result_path="$.lastChart",
                task_timeout=sfn.Timeout.duration(Duration.minutes(timeout_minutes)),
            )
            return task

        def _drain_check_task() -> sfn_tasks.LambdaInvoke:
            return sfn_tasks.LambdaInvoke(
                self,
                "CheckRunningConvergence",
                lambda_function=drain_checker,
                payload=sfn.TaskInput.from_object({}),
                payload_response_only=True,
                result_path="$.drainCheck",
                task_timeout=sfn.Timeout.duration(Duration.minutes(1)),
            )

        def _quiesce_task() -> sfn_tasks.LambdaInvoke:
            task = sfn_tasks.LambdaInvoke(
                self,
                "QuiesceHealthMonitor",
                lambda_function=self.helm_installer_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "quiesce_health_monitor",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                    }
                ),
                payload_response_only=True,
                result_path="$.healthMonitorQuiesce",
                task_timeout=sfn.Timeout.duration(Duration.minutes(3)),
            )
            return task

        def _endpoint_cleanup_branch() -> sfn.IChainable:
            """Fence SSM/GA publication after all endpoint writers are quiesced.

            The cleanup task deletes the registry parameter and submits the GA
            endpoint removal. With Global Accelerator the branch then polls
            until the accelerator has deployed that removal, so the Gateway's
            ALB is not deleted while GA can still route to it.
            """
            payload: dict[str, Any] = {
                "Action": "cleanup_gateway_endpoint",
                "Region": sfn.JsonPath.string_at("$.Region"),
                "RegistryRegion": sfn.JsonPath.string_at("$.RegistryRegion"),
                "ProjectName": sfn.JsonPath.string_at("$.ProjectName"),
            }
            if self.global_accelerator_enabled:
                payload["EndpointGroupArn"] = sfn.JsonPath.string_at("$.EndpointGroupArn")
            cleanup = sfn_tasks.LambdaInvoke(
                self,
                "CleanupGatewayEndpoint",
                lambda_function=self.ga_registration_lambda,
                payload=sfn.TaskInput.from_object(payload),
                payload_response_only=True,
                result_path="$.endpointCleanup",
                task_timeout=sfn.Timeout.duration(Duration.minutes(2)),
            )
            if not self.global_accelerator_enabled:
                return cleanup
            confirm = sfn_tasks.LambdaInvoke(
                self,
                "ConfirmAcceleratorDeployed",
                lambda_function=self.ga_registration_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "check_accelerator_deployed",
                        "EndpointGroupArn": sfn.JsonPath.string_at("$.EndpointGroupArn"),
                    }
                ),
                payload_response_only=True,
                result_path="$.acceleratorDeployed",
                task_timeout=sfn.Timeout.duration(Duration.minutes(1)),
            )
            # Only the handler's not-yet-deployed signal is retried. A describe
            # failure such as AccessDenied fails the teardown as itself.
            confirm.add_retry(
                errors=["AcceleratorNotDeployedError"],
                interval=Duration.seconds(_GA_DEPLOYED_POLL_INTERVAL_SECONDS),
                max_attempts=_GA_REMOVAL_POLL_ATTEMPTS,
                backoff_rate=1.0,
            )
            return cleanup.next(confirm)

        def _gateway_cleanup_task() -> sfn_tasks.LambdaInvoke:
            return sfn_tasks.LambdaInvoke(
                self,
                "DeleteGatewayResources",
                lambda_function=self.kubectl_lambda,
                payload=sfn.TaskInput.from_object(
                    {
                        "Action": "delete_gateway_resources",
                        "ClusterName": sfn.JsonPath.string_at("$.ClusterName"),
                        "Region": sfn.JsonPath.string_at("$.Region"),
                    }
                ),
                payload_response_only=True,
                result_path="$.gatewayCleanup",
                task_timeout=sfn.Timeout.duration(Duration.minutes(5)),
            )

        non_lbc_tasks = [
            _uninstall_task(name) for name in reversed(chart_order) if name != lbc_chart
        ]
        endpoint_cleanup = _endpoint_cleanup_branch()
        pre_gateway_cleanup = sfn.Parallel(
            self,
            "CleanupEndpointAndCharts",
            result_path="$.preGatewayCleanup",
        )
        pre_gateway_cleanup.branch(endpoint_cleanup)
        if non_lbc_tasks:
            for index, task in enumerate(non_lbc_tasks[:-1]):
                task.next(non_lbc_tasks[index + 1])
            pre_gateway_cleanup.branch(non_lbc_tasks[0])

        lbc_uninstall = _uninstall_task(lbc_chart)
        gateway_cleanup = _gateway_cleanup_task()
        done = sfn.Succeed(self, "HelmTeardownComplete")
        quiesce = _quiesce_task()

        quiesce.next(pre_gateway_cleanup)
        pre_gateway_cleanup.next(gateway_cleanup)
        gateway_cleanup.next(lbc_uninstall)
        lbc_uninstall.next(done)

        # StopExecution cannot cancel a Lambda invocation already in flight,
        # and ListExecutions is eventually consistent. The provider stops the
        # initially visible executions before this unconditional 16-minute
        # drain. The checker then stops any late-visible work and loops through
        # another complete drain interval before quiescence. The SSM teardown
        # fence blocks supported convergence entrypoints from creating new work.
        drain_in_flight = sfn.Wait(
            self,
            "DrainInFlightConvergence",
            time=sfn.WaitTime.seconds_path("$.WaitForInFlightSeconds"),
        )
        drain_check = _drain_check_task()
        late_work = sfn.Choice(self, "LateConvergenceFound")
        drain_in_flight.next(drain_check)
        drain_check.next(late_work)
        late_work.when(
            sfn.Condition.number_greater_than("$.drainCheck.StoppedExecutions", 0),
            drain_in_flight,
        ).otherwise(quiesce)
        start_state: sfn.IChainable = drain_in_flight

        teardown_log_group = logs.LogGroup(
            self,
            "HelmTeardownStateMachineLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.helm_teardown_state_machine = sfn.StateMachine(
            self,
            "HelmTeardownStateMachine",
            definition_body=sfn.DefinitionBody.from_chainable(start_state),
            state_machine_type=sfn.StateMachineType.STANDARD,
            # 16m drain + 1m drain check + 3m quiesce + max(2m endpoint cleanup
            # + 20m accelerator poll, the ordinary chart chain) + 5m Gateway
            # deletion + 5m LBC uninstall = 52m. The chain's per-chart task
            # timeouts (2m; _UNINSTALL_TIMEOUT_MINUTES for charts whose custom
            # resources are deleted first) are ceilings for a stalled release,
            # not expected durations: a chart that is not installed returns in
            # seconds, so the chain's real length is set by the installed
            # charts. The 56m cap leaves three minutes for the provider's final
            # poll inside CloudFormation's one-hour ceiling.
            timeout=Duration.minutes(56),
            tracing_enabled=True,
            logs=sfn.LogOptions(destination=teardown_log_group, level=sfn.LogLevel.ALL),
        )

        teardown_on_event = lambda_.Function(
            self,
            "HelmTeardownOnEvent",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="teardown_provider.on_event",
            code=provider_code,
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "TEARDOWN_STATE_MACHINE_ARN": self.helm_teardown_state_machine.state_machine_arn,
                "INSTALL_STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )
        teardown_is_complete = lambda_.Function(
            self,
            "HelmTeardownIsComplete",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="teardown_provider.is_complete",
            code=provider_code,
            timeout=Duration.minutes(1),
            memory_size=256,
            environment={
                "TEARDOWN_STATE_MACHINE_ARN": self.helm_teardown_state_machine.state_machine_arn,
                "INSTALL_STATE_MACHINE_ARN": self.helm_install_state_machine.state_machine_arn,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )
        self.helm_teardown_state_machine.grant_start_execution(teardown_on_event)
        self.helm_teardown_state_machine.grant_read(teardown_is_complete)
        install_execution_detail = (
            "Resource::arn:<AWS::Partition>:states:<AWS::Region>:<AWS::AccountId>:execution:"
            '{"Fn::Select":[6,{"Fn::Split":[":",'
            '{"Ref":"HelmInstallStateMachine7DB71CDC"}]}]}:*'
        )
        teardown_execution_detail = (
            "Resource::arn:<AWS::Partition>:states:<AWS::Region>:<AWS::AccountId>:execution:"
            '{"Fn::Select":[6,{"Fn::Split":[":",'
            '{"Ref":"HelmTeardownStateMachine1C15895F"}]}]}:*'
        )
        for handler in (teardown_on_event, drain_checker):
            self.helm_install_state_machine.grant(
                handler,
                "states:ListExecutions",
            )
            self.helm_install_state_machine.grant_execution(
                handler,
                "states:StopExecution",
                "states:DescribeExecution",
            )
        teardown_on_event.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.deployment_region}:{self.account}:"
                    f"parameter/{self.config.get_project_name()}/addons/"
                    f"{self.deployment_region}/_teardown"
                ],
            )
        )

        # Strict live validation preserves this generation until exact
        # post-stack cleanup. Ordinary deployments retain DESTROY semantics.
        provider_log_group = logs.LogGroup(
            self,
            "HelmTeardownProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )
        self.helm_teardown_provider = cr.Provider(
            self,
            "HelmTeardownProvider",
            on_event_handler=teardown_on_event,
            is_complete_handler=teardown_is_complete,
            query_interval=Duration.seconds(15),
            total_timeout=Duration.minutes(59),
            log_group=provider_log_group,
        )
        teardown_properties: dict[str, Any] = {
            "ClusterName": self.cluster.cluster_name,
            "Region": self.deployment_region,
            "RegistryRegion": self.config.get_global_region(),
            "ProjectName": self.config.get_project_name(),
            "EnabledCharts": self._get_enabled_helm_charts(),
            "Charts": self._helm_chart_value_overrides_json(),
            "KedaOperatorRoleArn": self.keda_operator_role.role_arn,
        }
        if self.endpoint_group_arn is not None:
            teardown_properties["EndpointGroupArn"] = self.endpoint_group_arn
        self.helm_teardown_resource = CustomResource(
            self,
            "HelmTeardown",
            service_token=self.helm_teardown_provider.service_token,
            properties=teardown_properties,
        )
        self.helm_teardown_resource.node.add_dependency(self.cluster)
        self.helm_teardown_resource.node.add_dependency(self.helm_installer_access_entry)
        self.helm_teardown_resource.node.add_dependency(self.kubectl_lambda_access_entry)
        self.helm_teardown_resource.node.add_dependency(self.helm_install_state_machine)
        self.helm_teardown_resource.node.add_dependency(self.aws_load_balancer_controller_policy)
        self.helm_teardown_resource.node.add_dependency(provider_log_group)

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.helm_teardown_state_machine,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The teardown state machine's X-Ray integration requires "
                        "Resource::*, and its Lambda task grants use CDK's required :* "
                        "version qualifier. The drain-checker detail names the single "
                        "dedicated function created by this stack."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Resource::<HelmTeardownDrainCheckerCCF8D9D1.Arn>:*",
                    ],
                },
            ],
        )
        acknowledge_nag_findings(
            drain_checker,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The drain checker uses X-Ray Resource::* APIs and stops only "
                        "runtime-generated executions of the single regional Helm install "
                        "state machine before Kubernetes teardown."
                    ),
                    "appliesTo": ["Resource::*", install_execution_detail],
                }
            ],
        )
        for handler in (teardown_on_event, teardown_is_complete):
            acknowledge_nag_findings(
                handler,
                [
                    {
                        "id": "AwsSolutions-IAM5",
                        "reason": (
                            "X-Ray write APIs require Resource::*. StopExecution and "
                            "DescribeExecution are otherwise limited to runtime-generated "
                            "execution ARNs belonging to the two regional Helm state machines."
                        ),
                        "appliesTo": [
                            "Resource::*",
                            install_execution_detail,
                            teardown_execution_detail,
                        ],
                    }
                ],
            )
        acknowledge_nag_findings(
            self.helm_teardown_provider,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The CDK provider framework invokes only versioned onEvent/isComplete "
                        "handlers and its generated waiter invokes only its versioned timeout "
                        "and completion handlers; every wildcard is a Lambda qualifier."
                    ),
                    "appliesTo": [
                        "Resource::<HelmTeardownIsComplete5ECB4605.Arn>:*",
                        "Resource::<HelmTeardownOnEvent3DB6F756.Arn>:*",
                        ("Resource::<HelmTeardownProviderframeworkisComplete3D7339F4.Arn>:*"),
                        ("Resource::<HelmTeardownProviderframeworkonTimeout3415E5E9.Arn>:*"),
                    ],
                },
                {
                    "id": "AwsSolutions-SF1",
                    "reason": (
                        "The provider waiter state machine is generated by CDK and does not "
                        "expose logging configuration."
                    ),
                },
                {
                    "id": "AwsSolutions-SF2",
                    "reason": (
                        "The provider waiter state machine is generated by CDK and does not "
                        "expose tracing configuration."
                    ),
                },
                {
                    "id": "Serverless-StepFunctionStateMachineXray",
                    "reason": (
                        "The provider waiter state machine is generated by CDK and does not "
                        "expose tracing configuration."
                    ),
                },
            ],
        )
