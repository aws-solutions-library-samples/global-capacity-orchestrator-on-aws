"""
Global shared-resources stack with optional commercial-partition routing.

This stack always creates partition-wide shared state: SSM registries, DynamoDB
tables, ECR/S3 resources, backups, and optional capacity history. In the
commercial ``aws`` partition it also creates AWS Global Accelerator, its
TCP/443 listener, and one endpoint group per workload region. Other AWS
partitions omit those unavailable resources and use regional IAM APIs.

Regional ALB registration is performed separately by each regional stack only
when the accelerator topology exists.
"""

import json
from collections.abc import Iterable
from typing import Any

from aws_cdk import (
    CfnOutput,
    Duration,
    Fn,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_backup as backup
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_events as events
from aws_cdk import aws_globalaccelerator as ga
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from gco.bedrock import MISSION_MEMORY_EMBEDDING_DIMENSIONS
from gco.config.config_loader import ConfigLoader, read_block_flag
from gco.stacks.bucket_lifecycle import abort_incomplete_uploads_rule, access_logs_lifecycle_rules
from gco.stacks.constants import (
    LAMBDA_PYTHON_RUNTIME,
    cluster_shared_ssm_parameter_prefix,
)
from gco.stacks.control_plane_alarms import add_jobs_table_alarms, create_alert_topic
from gco.stacks.lambda_assets import lambda_source_code

# <pyflowchart-code-diagram> BEGIN - auto-inserted, do not edit
# Flowchart(s) generated from this file:
#   * ``GCOGlobalStack.__init__`` -> ``diagrams/code_diagrams/gco/stacks/global_stack.GCOGlobalStack___init__.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/global_stack.GCOGlobalStack___init__.png``)
#   * ``GCOGlobalStack._create_image_replication_rule`` -> ``diagrams/code_diagrams/gco/stacks/global_stack.GCOGlobalStack__create_image_replication_rule.html``
#     (PNG: ``diagrams/code_diagrams/gco/stacks/global_stack.GCOGlobalStack__create_image_replication_rule.png``)
# After changing one of these functions, run ``python diagrams/generate.py --code-only``.
# <pyflowchart-code-diagram> END


# Default values for the ``images`` cdk.json block: the global stack
# replicates the project's ``<project_name>/*`` ECR repositories to every
# deployed region. The block's ``removal_policy``, ``empty_on_delete`` and
# ``lifecycle`` keys are deprecated and ignored (see DEPRECATED_BLOCK_KEYS in
# gco/config/config_loader.py): no stack creates or deletes the repositories,
# which the gco CLI creates through the ECR API.
_IMAGES_DEFAULT_REPLICATION_ENABLED = True
_IMAGES_DEFAULT_REPLICATION_DESTINATIONS = "all_deployed_regions"


def _parse_images_config(cdk_context: dict[str, Any] | None) -> dict[str, Any]:
    """Parse the ``images`` block from cdk.json with defaults applied.

    Returns a normalized dict shape that the rest of the global stack
    can consume without re-parsing. Validates ``replication.destinations``
    against either the literal string ``"all_deployed_regions"`` or a
    ``list[str]``. The deprecated keys are not read.

    Args:
        cdk_context: The dict returned by ``self.node.try_get_context("images")``.
            ``None`` (the key being absent) is equivalent to an empty dict.

    Returns:
        A dict with the key ``replication`` (with ``enabled`` and
        ``destinations``).
    """
    raw = cdk_context or {}

    replication_raw = raw.get("replication") or {}
    if not isinstance(replication_raw, dict):
        raise ValueError(
            f"images.replication must be a mapping, got {type(replication_raw).__name__}"
        )
    # Strict, like every enabled flag: bool("false") is True, and earlier
    # releases read a quoted "false" here as on (see parse_block_flag).
    replication_enabled = read_block_flag(
        replication_raw, "images.replication.enabled", default=_IMAGES_DEFAULT_REPLICATION_ENABLED
    )
    destinations = replication_raw.get("destinations", _IMAGES_DEFAULT_REPLICATION_DESTINATIONS)
    if isinstance(destinations, str):
        if destinations != _IMAGES_DEFAULT_REPLICATION_DESTINATIONS:
            raise ValueError(
                "images.replication.destinations must be the string "
                f"{_IMAGES_DEFAULT_REPLICATION_DESTINATIONS!r} or a list of region names, "
                f"got {destinations!r}"
            )
    elif isinstance(destinations, list):
        if not all(isinstance(item, str) for item in destinations):
            raise ValueError(
                "images.replication.destinations list must contain only region name strings"
            )
    else:
        raise ValueError(
            "images.replication.destinations must be the string "
            f"{_IMAGES_DEFAULT_REPLICATION_DESTINATIONS!r} or a list of region names, "
            f"got {type(destinations).__name__}"
        )

    return {
        "replication": {
            "enabled": replication_enabled,
            "destinations": destinations,
        },
    }


def replication_destination_regions(
    destinations: str | list[str], *, regional_regions: Iterable[str], source_region: str
) -> list[str]:
    """The Regions the image replication rule copies the project's repositories to.

    ``destinations`` is ``images.replication.destinations`` as
    :func:`_parse_images_config` returns it: the literal
    ``"all_deployed_regions"`` stands for ``regional_regions``
    (``deployment_regions.regional``), and a list names the Regions itself.
    ``source_region``, the global stack's Region, is left out: ECR replication
    is point-to-point and rejects a destination in the rule's own Region. The
    global stack writes its rule to these Regions, and the regional stack of
    each one creates the repository creation template for the copies.
    """
    candidate_regions = (
        list(regional_regions) if isinstance(destinations, str) else list(destinations)
    )
    return [region for region in candidate_regions if region != source_region]


class GCOGlobalStack(Stack):
    """Global shared resources with optional AWS Global Accelerator.

    This stack must be deployed before regional stacks. In the commercial
    ``aws`` partition, regional stacks register their ALBs with endpoint groups
    created here. Other partitions omit the accelerator topology.

    Attributes:
        accelerator: Optional Global Accelerator resource.
        listener: Optional TCP/443 listener.
        endpoint_groups: Region-to-endpoint-group mapping; empty without GA.
        templates_table: DynamoDB table for job templates.
        webhooks_table: DynamoDB table for webhooks.
        missions_table: DynamoDB table for mission session state.
    """

    def __init__(
        self, scope: Construct, construct_id: str, config: ConfigLoader, **kwargs: Any
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.config = config
        self.endpoint_groups: dict[str, ga.EndpointGroup] = {}
        supports_global_accelerator = getattr(config, "supports_global_accelerator", None)
        self.global_accelerator_enabled = (
            bool(supports_global_accelerator()) if callable(supports_global_accelerator) else True
        )

        ga_config = self.config.get_global_accelerator_config()

        # Store the accelerator name for reference by other stacks. Defaults
        # to ``<project_name>-accelerator`` when not pinned in cdk.json so a
        # second deployment gets its own project-scoped name (#139); an explicit
        # ``global_accelerator.name`` still overrides.
        self.accelerator_name = (
            ga_config.get("name") or f"{self.config.get_project_name()}-accelerator"
        )

        # Create DynamoDB tables for templates and webhooks
        self._create_dynamodb_tables()

        # CloudWatch evaluates an alarm only in its own Region. When the
        # monitoring stack is in another Region, the jobs table's alarms live
        # here, with an alert topic of their own.
        if config.get_global_region() != config.get_monitoring_region():
            self._create_jobs_table_alarms()

        # Create S3 bucket for model weights
        self._create_model_bucket()

        # Create always-on Cluster_Shared_Bucket + KMS key + SSM parameters.
        # These run unconditionally (no feature toggle) — they are consumed by
        # every Regional_Stack and, when analytics is enabled, by GCOAnalyticsStack.
        self._create_cluster_shared_kms_key()
        self._create_cluster_shared_bucket()
        self._publish_cluster_shared_bucket_ssm_params()

        # Create AWS Backup plan for DynamoDB tables
        self._create_backup_plan()

        # Container image registry — parses the cdk.json ``images`` block and
        # provisions the optional ECR replication rule for the project's
        # ``<project_name>/*`` repos. The repositories themselves are not stack
        # resources: the gco CLI creates them through the ECR API, ECR
        # replication creates their copies (with the lifecycle policy of each
        # destination's regional stack's repository creation template), and
        # they survive a destroy. The lookup-or-create Lambda is provisioned
        # too, but no custom resource and no CLI command invokes it.
        self.images_config = _parse_images_config(self.node.try_get_context("images"))
        self._create_image_replication_rule()
        self._create_image_lookup_lambda()

        # Optional Historical Capacity Surface add-on (gated by historical.enabled
        # in cdk.json). Folded into the global stack rather than a separate stack
        # so it reuses the global DynamoDB/encryption conventions.
        if self.config.get_capacity_history_enabled():
            self._create_capacity_poller()

        # Mission memory add-on (gated by mission_memory.enabled in cdk.json,
        # ON by default): a DynamoDB table with a vector index over embedded
        # mission directives, giving the mission engine recall across sessions.
        if self.config.get_mission_memory_enabled():
            self._create_mission_memory()

        # Vector store add-on (gated by vector_store.enabled in cdk.json,
        # OFF by default): a globally replicated DynamoDB table with a vector
        # index over an S3-ingested document corpus, giving workloads in every
        # deployment region local-latency semantic search. The ingest Lambda
        # watches the cluster-shared bucket's corpus prefix and writes
        # embedded chunks to the table's primary replica.
        if self.config.get_vector_store_enabled():
            self._create_vector_store()
            self._create_vector_ingest()

        # Global Accelerator is available only in the commercial ``aws``
        # partition. Other coherent AWS partitions retain all shared resources
        # and use their IAM-authenticated regional API bridges directly rather
        # than synthesizing an unavailable global service.
        self.accelerator: ga.Accelerator | None = None
        self.listener: ga.Listener | None = None
        self.accelerator_id: str | None = None
        if self.global_accelerator_enabled:
            # There is deliberately no port-80 listener, so the backend path
            # cannot downgrade from authenticated TLS.
            self.accelerator = ga.Accelerator(
                self,
                "GCOAccelerator",
                accelerator_name=self.accelerator_name,
                enabled=True,
            )
            self.accelerator_id = Fn.select(
                1,
                Fn.split("/", self.accelerator.accelerator_arn),
            )
            self.listener = self.accelerator.add_listener(
                "GCOListener",
                port_ranges=[ga.PortRange(from_port=443, to_port=443)],
                protocol=ga.ConnectionProtocol.TCP,
                client_affinity=self._resolve_client_affinity(ga_config),
            )
            for region in self.config.get_regions():
                self._create_endpoint_group(region)
            self._create_outputs()

            # Optional capacity-driven traffic-dial controller, gated by
            # global_accelerator.traffic_dial.enabled (OFF by default). It
            # lives inside the accelerator guard on purpose: outside the
            # commercial partition there is nothing to dial.
            traffic_dial_config = ga_config.get("traffic_dial") or {}
            if bool(traffic_dial_config.get("enabled", False)):
                self._create_traffic_dial_controller(ga_config)

        # Apply cdk-nag suppressions
        self._apply_nag_suppressions()

    @staticmethod
    def _resolve_client_affinity(ga_config: dict[str, Any]) -> ga.ClientAffinity:
        """Map the ``client_affinity`` cdk.json knob to a CDK enum.

        Global Accelerator supports two client-affinity modes:

        - ``NONE`` (default): each new connection may be routed to any
          healthy endpoint, maximising even load distribution.
        - ``SOURCE_IP``: connections from the same source IP are pinned to
          the same endpoint, which is useful for workloads that keep
          per-client state on a single region.

        The value is validated up front by
        ``ConfigLoader._validate_global_accelerator_config`` so an unknown
        string never reaches this point; the fallback to ``NONE`` keeps the
        stack synthesizable even when the key is omitted entirely.
        """
        affinity = str(ga_config.get("client_affinity", "NONE")).upper()
        mapping = {
            "NONE": ga.ClientAffinity.NONE,
            "SOURCE_IP": ga.ClientAffinity.SOURCE_IP,
        }
        return mapping.get(affinity, ga.ClientAffinity.NONE)

    def _create_traffic_dial_controller(self, ga_config: dict[str, Any]) -> None:
        """Create the optional capacity-driven traffic-dial controller.

        An EventBridge-scheduled Lambda (commercial ``aws`` partition only,
        opt-in via ``global_accelerator.traffic_dial.enabled``) that reads
        each region's ``GCO/HealthMonitor`` ``ClusterHealthy`` signal and
        converges every endpoint group's TrafficDialPercentage toward the
        observed health of its region. ``monitor`` mode only publishes
        decisions (``GCO/TrafficDial`` CloudWatch metrics plus the
        ``/{project}/traffic-dial/state`` SSM parameter); ``enforce`` mode
        additionally applies them via UpdateEndpointGroup — and only
        ``enforce`` mode is granted that IAM action.

        The safety rails live in the handler: a configurable dial floor,
        per-run step limiting, a last-healthy-region guard that never leaves
        every endpoint group dialed below 100, a hold on missing telemetry
        (absent metrics must never look like ideal health), a skip while the
        accelerator is mid-deployment, and per-region manual overrides
        (``gco capacity traffic-dial set``) that the controller respects.

        This is deliberately a single writer next to the accelerator it
        manages: regional writers would need leader election and new
        cross-region IAM to mutate one global resource.
        """
        from aws_cdk import aws_events_targets as events_targets
        from aws_cdk import aws_sqs as sqs

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        if self.listener is None or self.accelerator is None:
            raise RuntimeError("Traffic-dial controller requires the Global Accelerator listener")

        project_name = self.config.get_project_name()
        dial_config = ga_config.get("traffic_dial") or {}
        mode = str(dial_config.get("mode", "monitor")).lower()
        interval_minutes = int(dial_config.get("interval_minutes", 5))
        lookback_minutes = int(dial_config.get("lookback_minutes", 15))
        min_dial_percentage = int(dial_config.get("min_dial_percentage", 10))
        max_step_percentage = int(dial_config.get("max_step_percentage", 20))
        full_health_percentage = int(dial_config.get("full_health_percentage", 95))

        controller_role = iam.Role(
            self,
            "TrafficDialControllerRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )

        # Each Global Accelerator action takes the resource it acts on (Service
        # Authorization Reference): DescribeAccelerator the accelerator,
        # ListEndpointGroups the listener, UpdateEndpointGroup an endpoint
        # group. UpdateEndpointGroup, the only mutating action, is granted
        # solely in enforce mode and only on this stack's endpoint groups;
        # monitor mode stays read-only against GA.
        controller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["globalaccelerator:DescribeAccelerator"],
                resources=[self.accelerator.accelerator_arn],
            )
        )
        controller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["globalaccelerator:ListEndpointGroups"],
                resources=[self.listener.listener_arn],
            )
        )
        if mode == "enforce" and self.endpoint_groups:
            controller_role.add_to_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    actions=["globalaccelerator:UpdateEndpointGroup"],
                    resources=[
                        group.endpoint_group_arn
                        for _, group in sorted(self.endpoint_groups.items())
                    ],
                )
            )
        # Cross-region read of each cluster's ClusterHealthy metric.
        # GetMetricData does not support resource-level permissions.
        controller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudwatch:GetMetricData"],
                resources=["*"],
            )
        )
        controller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": "GCO/TrafficDial"}},
            )
        )
        # State publication plus the manual-override parameters written by
        # `gco capacity traffic-dial set`, scoped to this project's dial tree.
        controller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["ssm:GetParameter", "ssm:GetParametersByPath", "ssm:PutParameter"],
                resources=[
                    f"arn:{self.partition}:ssm:{self.region}:{self.account}:"
                    f"parameter/{project_name}/traffic-dial",
                    f"arn:{self.partition}:ssm:{self.region}:{self.account}:"
                    f"parameter/{project_name}/traffic-dial/*",
                ],
            )
        )

        self.traffic_dial_lambda = lambda_.Function(
            self,
            "TrafficDialControllerFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/traffic-dial-controller"),
            timeout=Duration.minutes(5),
            memory_size=256,
            role=controller_role,
            environment={
                "LISTENER_ARN": self.listener.listener_arn,
                "PROJECT_NAME": project_name,
                "MODE": mode,
                "REGIONS": ",".join(self.config.get_regions()),
                "LOOKBACK_MINUTES": str(lookback_minutes),
                "MIN_DIAL_PERCENTAGE": str(min_dial_percentage),
                "MAX_STEP_PERCENTAGE": str(max_step_percentage),
                "FULL_HEALTH_PERCENTAGE": str(full_health_percentage),
            },
            tracing=lambda_.Tracing.ACTIVE,
            description=(
                "Capacity-driven Global Accelerator traffic-dial controller "
                f"({mode} mode): converges per-region TrafficDialPercentage "
                "toward each cluster's ClusterHealthy signal."
            ),
        )

        dial_dlq = sqs.Queue(
            self,
            "TrafficDialRuleDlq",
            retention_period=Duration.days(14),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )
        events.Rule(
            self,
            "TrafficDialSchedule",
            description=(
                f"Traffic-dial controller for {project_name} "
                f"({mode} mode, every {interval_minutes} min)"
            ),
            schedule=events.Schedule.rate(Duration.minutes(interval_minutes)),
            targets=[
                events_targets.LambdaFunction(
                    self.traffic_dial_lambda, dead_letter_queue=dial_dlq, retry_attempts=2
                )
            ],
        )

        acknowledge_nag_findings(
            controller_role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides the standard CloudWatch "
                        "Logs permissions every Lambda needs."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "CloudWatch GetMetricData and PutMetricData and the X-Ray tracing "
                        "actions support no resource-level permissions, so they take a "
                        "wildcard resource; PutMetricData is conditioned on the "
                        "GCO/TrafficDial namespace. The Global Accelerator actions name "
                        "the accelerator, its listener and this stack's endpoint groups, "
                        "and the SSM wildcard is scoped to this project's traffic-dial "
                        "parameter tree."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        f"Resource::arn:<AWS::Partition>:ssm:{self.region}:"
                        f"<AWS::AccountId>:parameter/{project_name}/traffic-dial/*",
                    ],
                },
            ],
        )
        acknowledge_nag_findings(
            dial_dlq,
            [
                {
                    "id": "AwsSolutions-SQS3",
                    "reason": (
                        "This queue is the dead-letter queue for the TrafficDialSchedule "
                        "EventBridge rule; a DLQ for a DLQ is circular."
                    ),
                },
                {
                    "id": "Serverless-SQSRedrivePolicy",
                    "reason": (
                        "This queue is itself the dead-letter queue for the "
                        "TrafficDialSchedule EventBridge rule, so it does not need its "
                        "own redrive policy; a DLQ for a DLQ is circular."
                    ),
                },
            ],
        )

    def _create_capacity_poller(self) -> None:
        """Create the optional Historical Capacity Surface add-on.

        This is an optional add-on to the global stack (not a separate stack),
        gated by ``historical.enabled`` in cdk.json. It provisions a DynamoDB
        time-series table plus an EventBridge-scheduled Lambda that snapshots
        capacity signals (spot score, spot price, AZ coverage, capacity-block
        availability and, with ``historical.launch_outcomes``, the account's
        launch outcomes from CloudTrail) for the watched instance types across
        the enabled regions, reusing this stack's DynamoDB/encryption
        conventions. ``historical.capacity_block_alerts`` adds the alert topic.
        """
        from aws_cdk import aws_events_targets as events_targets
        from aws_cdk import aws_sqs as sqs

        # Function-local on purpose: the capacity->metric-field naming rule and
        # the Spot Placement Score pool catalog each have exactly one source of
        # truth (cli/capacity/history.py and scripts/accelerator_catalog.py),
        # and the poller Lambda cannot import either, so this stack serializes
        # them into its environment at synth time. Synthesis always runs from a
        # repository checkout (the CDK app and Lambda assets require one), but
        # the installed wheel ships gco.stacks without scripts/, so a
        # module-level import would break mere importability of this module.
        from cli.capacity.history import metric_field_for_target_capacity
        from gco.stacks.nag_suppressions import acknowledge_nag_findings
        from scripts.accelerator_catalog import INSTANCE_POOLS

        project_name = self.config.get_project_name()
        historical = self.config.get_capacity_history_config()
        retention_days = int(historical["retention_days"])
        poll_interval_minutes = int(historical["poll_interval_minutes"])
        watch_instance_types = list(historical["watch_instance_types"])
        # enabled_regions, or every deployed Region when it is empty, then each
        # additional_regions entry the list does not hold yet, such as a Region
        # with no cluster.
        enabled_regions = list(
            dict.fromkeys(
                [
                    *(historical["enabled_regions"] or self.config.get_regions()),
                    *historical["additional_regions"],
                ]
            )
        )
        # Capacity Block probe durations. ``get_capacity_history_config`` always
        # supplies both keys (defaults merged in), so index directly like the
        # sibling fields above.
        block_duration_hours = int(historical["capacity_block_duration_hours"])
        long_block_duration_hours = int(historical["capacity_block_long_duration_hours"])
        # Capacity Block alerts, off unless enabled; the getter merges the
        # block's keys over their defaults too.
        alerts = historical["capacity_block_alerts"]
        # The account's launch outcomes, read from CloudTrail (on by default).
        launch_outcomes = bool(historical["launch_outcomes"])
        # Serialized with compact separators: Lambda caps the whole environment
        # at 4 KB, and the pool catalog plus the watch list are the two big
        # values (~2.9 KB total today). ``spot_score_target_capacities`` is
        # validated against the supported set at config load, so the naming
        # function cannot raise here for a config that passed validation.
        spot_score_target_capacities_env = json.dumps(
            [
                {
                    "target_capacity": capacity,
                    "metric_field": metric_field_for_target_capacity(capacity),
                }
                for capacity in historical["spot_score_target_capacities"]
            ],
            separators=(",", ":"),
        )
        instance_pools_env = json.dumps(
            [{"name": pool.name, "members": list(pool.members)} for pool in INSTANCE_POOLS],
            separators=(",", ":"),
        )

        self.capacity_history_table = dynamodb.Table(
            self,
            "CapacityHistoryTable",
            table_name=f"{project_name}-capacity-history",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="ttl",
        )
        self.capacity_history_table.add_global_secondary_index(
            index_name="by-timestamp",
            partition_key=dynamodb.Attribute(
                name="instance_type", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        poller_role = iam.Role(
            self,
            "CapacityPollerRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        poller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                # GetItem reads each Region's Capacity Block refusal record,
                # which the poller keeps in this table beside the snapshots.
                actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:BatchWriteItem"],
                resources=[
                    self.capacity_history_table.table_arn,
                    f"{self.capacity_history_table.table_arn}/index/*",
                ],
            )
        )
        poller_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "ec2:DescribeSpotPriceHistory",
                    "ec2:GetSpotPlacementScores",
                    "ec2:DescribeCapacityBlockOfferings",
                    "ec2:DescribeCapacityReservations",
                    "ec2:DescribeAvailabilityZones",
                    # The poller's region-enablement pre-check uses
                    # DescribeRegions(AllRegions=True, RegionNames=[region])
                    # from the Lambda's default-Region client. Discovered live:
                    # without this grant the probe fails with
                    # UnauthorizedOperation for every configured Region.
                    "ec2:DescribeRegions",
                ],
                resources=["*"],
            )
        )
        if launch_outcomes:
            poller_role.add_to_policy(
                iam.PolicyStatement(
                    effect=iam.Effect.ALLOW,
                    # The CreateFleet events of each polled Region, from
                    # CloudTrail's event history.
                    actions=["cloudtrail:LookupEvents"],
                    resources=["*"],
                )
            )
        alert_environment: dict[str, str] = {}
        if alerts["enabled"]:
            alert_topic = self._create_capacity_block_alert_topic()
            # sns:Publish on this topic only.
            alert_topic.grant_publish(poller_role)
            alert_environment = {
                "CAPACITY_BLOCK_ALERT_TOPIC_ARN": alert_topic.topic_arn,
                # Empty means every watched type.
                "CAPACITY_BLOCK_ALERT_INSTANCE_TYPES": ",".join(
                    dict.fromkeys(alerts["instance_types"])
                ),
            }

        self.capacity_poller_lambda = lambda_.Function(
            self,
            "CapacityPollerFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/capacity-poller"),
            timeout=Duration.minutes(14),
            # The poller probes every Region at once, so its CPU grows with
            # the Region count, and Lambda scales CPU with memory. A run waits
            # on EC2's pacing of Capacity Block calls more than it computes: 15
            # Regions took 6 s of CPU in a 72 s run (December 2026). So 32 MB
            # per Region, from 256 MB; Python's threads share one interpreter
            # lock, so nothing past 1,769 MB, the memory Lambda pairs with one
            # vCPU, would run faster.
            memory_size=min(1769, max(256, 32 * len(enabled_regions))),
            role=poller_role,
            environment={
                "CAPACITY_HISTORY_TABLE_NAME": self.capacity_history_table.table_name,
                "WATCH_INSTANCE_TYPES": ",".join(watch_instance_types),
                "ENABLED_REGIONS": ",".join(enabled_regions),
                "CAPACITY_HISTORY_RETENTION_DAYS": str(retention_days),
                "CAPACITY_BLOCK_DURATION_HOURS": str(block_duration_hours),
                "CAPACITY_BLOCK_LONG_DURATION_HOURS": str(long_block_duration_hours),
                "SPOT_SCORE_TARGET_CAPACITIES": spot_score_target_capacities_env,
                "INSTANCE_POOLS": instance_pools_env,
                # The launch-outcome window is one poll interval long.
                "CAPACITY_POLL_INTERVAL_MINUTES": str(poll_interval_minutes),
                "LAUNCH_OUTCOMES_ENABLED": "true" if launch_outcomes else "false",
                **alert_environment,
            },
            tracing=lambda_.Tracing.ACTIVE,
            description=(
                "Historical Capacity Surface poller (optional global-stack add-on): "
                "snapshots capacity signals into the capacity-history table."
            ),
        )

        poller_dlq = sqs.Queue(
            self,
            "CapacityPollerRuleDlq",
            retention_period=Duration.days(14),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )
        events.Rule(
            self,
            "CapacityPollerSchedule",
            description=(
                f"Capacity poller for {project_name} history surface "
                f"(every {poll_interval_minutes} min)"
            ),
            schedule=events.Schedule.rate(Duration.minutes(poll_interval_minutes)),
            targets=[
                events_targets.LambdaFunction(
                    self.capacity_poller_lambda, dead_letter_queue=poller_dlq, retry_attempts=2
                )
            ],
        )

        ssm.StringParameter(
            self,
            "CapacityHistoryTableNameParam",
            parameter_name=f"/{project_name}/capacity-history-table-name",
            string_value=self.capacity_history_table.table_name,
            description="DynamoDB table name for historical capacity snapshots",
        )
        CfnOutput(
            self,
            "CapacityHistoryTableName",
            value=self.capacity_history_table.table_name,
            description="DynamoDB table name for historical capacity snapshots",
            export_name=f"{project_name}-capacity-history-table-name",
        )
        CfnOutput(
            self,
            "CapacityHistoryTableArn",
            value=self.capacity_history_table.table_arn,
            description="DynamoDB table ARN for historical capacity snapshots",
            export_name=f"{project_name}-capacity-history-table-arn",
        )

        acknowledge_nag_findings(
            poller_role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides the standard CloudWatch "
                        "Logs permissions every Lambda needs."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The EC2 capacity describe/get APIs (DescribeSpotPriceHistory, "
                        "GetSpotPlacementScores, DescribeCapacityBlockOfferings, "
                        "DescribeCapacityReservations, DescribeAvailabilityZones, "
                        "DescribeRegions) and CloudTrail LookupEvents do not support "
                        "resource-level permissions and require a wildcard resource. "
                        "The DynamoDB index wildcard is scoped to this table's own "
                        "indexes."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Resource::<CapacityHistoryTable506A0FBA.Arn>/index/*",
                    ],
                },
            ],
        )
        acknowledge_nag_findings(
            poller_dlq,
            [
                {
                    "id": "AwsSolutions-SQS3",
                    "reason": (
                        "This queue is the dead-letter queue for the "
                        "CapacityPollerSchedule EventBridge rule; a DLQ for a DLQ is "
                        "circular."
                    ),
                },
                {
                    "id": "Serverless-SQSRedrivePolicy",
                    "reason": (
                        "This queue is itself the dead-letter queue for the "
                        "CapacityPollerSchedule EventBridge rule, so it does not need "
                        "its own redrive policy; a DLQ for a DLQ is circular."
                    ),
                },
            ],
        )
        acknowledge_nag_findings(
            self.capacity_history_table,
            [
                {
                    "id": "HIPAA.Security-DynamoDBInBackupPlan",
                    "reason": (
                        "The capacity-history table holds ephemeral, reconstructable "
                        "telemetry snapshots with a TTL (default 90 days) and "
                        "point-in-time recovery enabled. The poller re-collects this "
                        "data continuously, so an AWS Backup plan is unnecessary for "
                        "this optional add-on."
                    ),
                },
                {
                    "id": "NIST.800.53.R5-DynamoDBInBackupPlan",
                    "reason": (
                        "The capacity-history table holds ephemeral, reconstructable "
                        "telemetry snapshots with a TTL (default 90 days) and "
                        "point-in-time recovery enabled. The poller re-collects this "
                        "data continuously, so an AWS Backup plan is unnecessary for "
                        "this optional add-on."
                    ),
                },
            ],
        )

        supportability = historical.get("supportability", {})
        if supportability.get("enabled"):
            self._create_capacity_supportability(historical, enabled_regions)

    def _create_capacity_block_alert_topic(self) -> sns.Topic:
        """The topic the capacity poller notifies when Capacity Block offerings appear.

        Built like the control-plane alert topics
        (``gco/stacks/control_plane_alarms.py``): TLS-only, SNS without a
        customer managed key with the encryption findings acknowledged, and
        its ARN exported as the ``CapacityBlockAlertTopicArn`` output for
        operators to subscribe to.
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        topic = sns.Topic(
            self,
            "CapacityBlockAlertTopic",
            display_name="GCO (Global Capacity Orchestrator on AWS) Capacity Block Alerts",
            enforce_ssl=True,
        )
        reason = (
            "The topic carries Capacity Block offering notices: instance types, Regions, "
            "durations and offering counts that EC2 reports to any account, no workload "
            "data. It uses SNS without a customer managed key, like the control-plane "
            "alert topics."
        )
        acknowledge_nag_findings(
            topic,
            [
                {"id": "HIPAA.Security-SNSEncryptedKMS", "reason": reason},
                {"id": "NIST.800.53.R5-SNSEncryptedKMS", "reason": reason},
                {"id": "PCI.DSS.321-SNSEncryptedKMS", "reason": reason},
            ],
        )
        CfnOutput(
            self,
            "CapacityBlockAlertTopicArn",
            value=topic.topic_arn,
            description=(
                "SNS topic the capacity poller notifies when Capacity Block offerings appear "
                "for a watched instance type; subscribe an endpoint (email, chat, a queue) to it"
            ),
        )
        return topic

    def _create_capacity_supportability(
        self,
        historical: dict[str, Any],
        collection_regions: list[str],
    ) -> None:
        """Create the optional display-only Capacity Manager collector.

        The collector is deliberately separate from the 15-minute poller:
        its own role, SDK artifact, schedule, retry policy and failure domain
        keep the existing history surface unchanged.
        """
        from aws_cdk import aws_events_targets as events_targets
        from aws_cdk import aws_lambda_destinations as lambda_destinations
        from aws_cdk import aws_sqs as sqs

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        supportability = historical["supportability"]
        project_name = self.config.get_project_name()
        home_region = supportability["home_region"] or self.config.get_global_region()

        role = iam.Role(
            self,
            "CapacitySupportabilityRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "ec2:GetCapacityManagerSupportabilityScores",
                    "ec2:GetCapacityManagerAttributes",
                    "ec2:DescribeAvailabilityZones",
                    "ec2:DescribeRegions",
                ],
                # These EC2 APIs do not support resource-level permissions.
                resources=["*"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:Query", "dynamodb:PutItem", "dynamodb:BatchWriteItem"],
                # Query-only reads keep the MCP role's existing permissions
                # sufficient; no index grant is needed.
                resources=[self.capacity_history_table.table_arn],
            )
        )

        function = lambda_.Function(
            self,
            "CapacitySupportabilityFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset("lambda/capacity-supportability-build"),
            timeout=Duration.minutes(5),
            memory_size=256,
            role=role,
            environment={
                "CAPACITY_HISTORY_TABLE_NAME": self.capacity_history_table.table_name,
                "WATCH_INSTANCE_TYPES": ",".join(historical["watch_instance_types"]),
                "COLLECTION_REGIONS": ",".join(collection_regions),
                "HOME_REGION": home_region,
                "AMOUNTS": ",".join(str(amount) for amount in supportability["amounts"]),
                "MAX_CALLS_PER_HOUR": str(supportability["max_calls_per_hour"]),
                "POLL_INTERVAL_MINUTES": str(supportability["poll_interval_minutes"]),
                "RETENTION_DAYS": str(supportability["retention_days"]),
            },
            tracing=lambda_.Tracing.ACTIVE,
            description=(
                "Optional display-only EC2 Capacity Manager supportability "
                "collector for the historical capacity surface."
            ),
        )

        dlq = sqs.Queue(
            self,
            "CapacitySupportabilityRuleDlq",
            retention_period=Duration.days(14),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )
        events.Rule(
            self,
            "CapacitySupportabilitySchedule",
            description=(
                f"Capacity Manager supportability collector for {project_name} "
                f"(every {supportability['poll_interval_minutes']} min)"
            ),
            schedule=events.Schedule.rate(
                Duration.minutes(int(supportability["poll_interval_minutes"]))
            ),
            targets=[
                events_targets.LambdaFunction(
                    function,
                    dead_letter_queue=dlq,
                    retry_attempts=0,
                )
            ],
        )
        lambda_.EventInvokeConfig(
            self,
            "CapacitySupportabilityInvokeConfig",
            function=function,
            retry_attempts=0,
            on_failure=lambda_destinations.SqsDestination(dlq),
        )

        acknowledge_nag_findings(
            role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides the standard "
                        "CloudWatch Logs permissions every Lambda needs."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The Capacity Manager score/attributes and EC2 "
                        "DescribeAvailabilityZones/DescribeRegions APIs do not "
                        "support resource-level permissions. The DynamoDB grant "
                        "is scoped to the capacity-history table only."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
        acknowledge_nag_findings(
            dlq,
            [
                {
                    "id": "AwsSolutions-SQS3",
                    "reason": (
                        "This queue is itself the dead-letter queue for the "
                        "CapacitySupportabilitySchedule EventBridge rule; a DLQ "
                        "for a DLQ is circular."
                    ),
                },
                {
                    "id": "Serverless-SQSRedrivePolicy",
                    "reason": (
                        "This queue is itself the dead-letter queue for the "
                        "CapacitySupportabilitySchedule EventBridge rule, so it "
                        "does not need its own redrive policy."
                    ),
                },
            ],
        )

    def _create_mission_memory(self) -> None:
        """Create the mission-memory table and its directive vector index.

        Gated by ``mission_memory.enabled`` in cdk.json (ON by default).
        Completed missions write one memory item (the operator directive, its
        embedding, and the model-written lessons / recommended follow-ups);
        later missions retrieve the most similar past directives into their
        sampling prompts. Memory is shared institutional memory: items are
        keyed by session only, so every operator in the account sees every
        operator's mission lessons.

        The vector index CANNOT be expressed declaratively — CloudFormation's
        ``AWS::DynamoDB::Table`` has no vector-index property at all, and CDK
        has no L1/L2 support — so it is created by an ``AwsCustomResource``
        calling the DynamoDB ``UpdateTable`` control-plane API against the
        freshly created (and therefore empty — no backfill wait needed)
        table. ``UpdateTable`` returns before the index reaches ACTIVE;
        runtime consumers tolerate a not-yet-ready index as part of their
        best-effort posture. Index parameters (dimensions, distance function,
        the INCLUDE projection) are one-way doors: immutable after creation.

        SSM parameters publish the table and index names and the two
        settings Mission reads at run time, ``top_k`` and ``retention_days``.
        """
        from aws_cdk import custom_resources as cr

        project_name = self.config.get_project_name()
        memory_config = self.config.get_mission_memory_config()
        # The width Mission embeds at, not a setting: cdk.json's retired
        # mission_memory.dimensions is ignored.
        dimensions = MISSION_MEMORY_EMBEDDING_DIMENSIONS
        distance_function = str(memory_config["distance_function"])
        index_name = "directive-embedding-index"

        self.mission_memory_table = dynamodb.Table(
            self,
            "MissionMemoryTable",
            table_name=f"{project_name}-mission-memory",
            partition_key=dynamodb.Attribute(
                name="session_id",
                type=dynamodb.AttributeType.STRING,
            ),
            # Vector indexes require on-demand billing.
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="ttl",
        )

        # Shared, pre-created execution role for the singleton
        # AwsCustomResource Lambda; this feature contributes its own
        # table-scoped statement (see _vector_index_custom_resource_role).
        index_role = self._vector_index_custom_resource_role()
        index_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:UpdateTable", "dynamodb:DescribeTable"],
                resources=[self.mission_memory_table.table_arn],
            )
        )

        # CreateVectorIndexAction is FLAT — IndexName, VectorAttribute
        # ({AttributeName}), Dimensions, DistanceFunction, SearchSchema,
        # Projection all sit at the same level. Verified against the live
        # service (its validation names create.vectorAttribute /
        # create.dimensions / create.distanceFunction as the required
        # members) and against botocore's UpdateTable model; an earlier
        # nested "VectorConfiguration" draft shape deployed as nulls and
        # failed create. tests/test_mission_memory_stack.py pins this
        # payload against the botocore model.
        vector_index_updates = [
            {
                "Create": {
                    "IndexName": index_name,
                    "VectorAttribute": {"AttributeName": "directive_embedding"},
                    "Dimensions": dimensions,
                    "DistanceFunction": distance_function,
                    "SearchSchema": [
                        {
                            "AttributeName": "final_verdict",
                            "SearchSchemaElementType": "INLINE_FILTER",
                        }
                    ],
                    "Projection": {
                        "ProjectionType": "INCLUDE",
                        "NonKeyAttributes": [
                            "directive",
                            "lessons",
                            "recommended_followups",
                            "final_verdict",
                            "verdict_reason",
                            "iteration_count",
                            "completed_at",
                        ],
                    },
                }
            }
        ]
        vector_index = cr.AwsCustomResource(
            self,
            "MissionMemoryVectorIndex",
            on_create=cr.AwsSdkCall(
                service="DynamoDB",
                action="updateTable",
                parameters={
                    "TableName": self.mission_memory_table.table_name,
                    # Any attribute an index references must be declared in
                    # AttributeDefinitions, and for an index added through
                    # UpdateTable the declaration rides in the same call —
                    # the standard add-a-GSI pattern, verified live: without
                    # it the service rejects the SearchSchema with "One
                    # element in SearchSchema is not defined in attribute
                    # definitions". It cannot ride on CreateTable instead;
                    # CreateTable rejects definitions unused by key schemas.
                    "AttributeDefinitions": [
                        {"AttributeName": "final_verdict", "AttributeType": "S"}
                    ],
                    "VectorIndexUpdates": vector_index_updates,
                },
                physical_resource_id=cr.PhysicalResourceId.of(
                    f"{project_name}-mission-memory-vector-index"
                ),
            ),
            # DELIBERATELY NO on_delete, matching the vector store (see the
            # long comment on VectorStoreIndex for the live incident). The
            # table carries RemovalPolicy.DESTROY, so teardown deletes it and
            # the index goes with it — an explicit index delete only buys an
            # UPDATING window for the next resource to trip over. This table
            # is single-region today, so the replica-delete deadlock that
            # wedged the vector store cannot fire here; the hazard is latent,
            # not absent, and it would become live the day this table gains a
            # replica. Keeping both call sites identical means the fix cannot
            # be half-applied. tests/test_mission_memory_stack.py pins the
            # absence.
            # The Lambda behind AwsCustomResource ships the runtime's bundled
            # AWS SDK for JavaScript, which lags the API models: a bundled SDK
            # that predates vector indexes silently DROPS the unknown
            # VectorIndexUpdates member at serialization, and DynamoDB then
            # rejects the bare UpdateTable with "At least one of
            # ProvisionedThroughput, BillingMode, ... is required". boto3
            # having the API on the developer's machine says nothing about this Lambda's
            # SDK. install_latest_aws_sdk fetches a current SDK on first
            # invocation so the member survives. Verified live: the bundled
            # SDK reproduces the failure, the installed SDK creates the index.
            # The floating fetch is bounded risk: it runs only on stack
            # create/delete/update (never on a data path), and an npm failure
            # falls back to the bundled SDK with a logged warning. Revisit
            # once the bundled runtime SDK knows VectorIndexUpdates (drop the
            # flag for determinism), or if Phase 2 multiplies these custom
            # resources (a shared pinned provider Lambda becomes worth it).
            install_latest_aws_sdk=True,
            role=index_role,
        )
        # The table must be ACTIVE before UpdateTable can add an index.
        vector_index.node.add_dependency(self.mission_memory_table)
        vector_index.node.add_dependency(index_role)

        # SSM is the established runtime/cross-region discovery contract;
        # MissionMemoryStore resolves both names lazily the same way
        # DynamoDBBackend resolves the missions table.
        ssm.StringParameter(
            self,
            "MissionMemoryTableNameParam",
            parameter_name=f"/{project_name}/mission-memory-table-name",
            string_value=self.mission_memory_table.table_name,
            description="DynamoDB table name for mission memory items",
        )
        ssm.StringParameter(
            self,
            "MissionMemoryIndexNameParam",
            parameter_name=f"/{project_name}/mission-memory-index-name",
            string_value=index_name,
            description="Vector index name over embedded mission directives",
        )
        # The two settings Mission reads at run time are published the same
        # way. A global stack deployed by an earlier release has neither
        # parameter; MissionMemoryStore then uses 3 and 365, the values
        # Mission used before it read them.
        ssm.StringParameter(
            self,
            "MissionMemoryTopKParam",
            parameter_name=f"/{project_name}/mission-memory-top-k",
            string_value=str(int(memory_config["top_k"])),
            description="Past missions a mission memory search returns unless it asks for a count",
        )
        ssm.StringParameter(
            self,
            "MissionMemoryRetentionDaysParam",
            parameter_name=f"/{project_name}/mission-memory-retention-days",
            string_value=str(int(memory_config["retention_days"])),
            description="Days until DynamoDB expires a newly written mission memory item",
        )
        CfnOutput(
            self,
            "MissionMemoryTableName",
            value=self.mission_memory_table.table_name,
            description="DynamoDB table name for mission memory items",
            export_name=f"{project_name}-mission-memory-table-name",
        )
        CfnOutput(
            self,
            "MissionMemoryTableArn",
            value=self.mission_memory_table.table_arn,
            description="DynamoDB table ARN for mission memory items",
            export_name=f"{project_name}-mission-memory-table-arn",
        )

        # Backup coverage: join the existing DynamoDB backup plan rather than
        # acknowledging DynamoDBInBackupPlan twice. The plan is created by
        # _create_backup_plan earlier in __init__, so the selection exists.
        self.backup_plan.add_selection(
            "MissionMemoryTableSelection",
            resources=[backup.BackupResource.from_dynamo_db_table(self.mission_memory_table)],
        )

    def _vector_index_custom_resource_role(self) -> iam.Role:
        """Return the execution role shared by every vector-index custom resource.

        ``cr.AwsCustomResource`` Lambdas are a per-stack SINGLETON: every
        instance shares one provider function, and that function executes
        with the role of whichever instance is constructed *first*.
        Live-earned on the first vector-store deploy: with mission memory
        enabled, the vector-store index's ``UpdateTable`` ran under the
        mission-memory role and was denied on the vector-store table. One
        shared role — created lazily by the first feature to need it, with
        each feature adding only its own table-scoped statements — makes
        the composition explicit and order-independent, while a deployment
        with a single feature enabled still carries only that feature's
        grants. Pre-created (rather than CDK's ``policy=`` auto-role) for
        the same IAM-propagation reason as the regional stack's shared
        AwsCustomResource role.
        """
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        existing: iam.Role | None = getattr(self, "_index_custom_resource_role", None)
        if existing is not None:
            return existing

        role = iam.Role(
            self,
            "VectorIndexCustomResourceRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description=(
                "Shared execution role for the singleton AwsCustomResource "
                "Lambda that creates DynamoDB vector indexes (mission memory "
                "and the vector store); each enabled feature contributes only "
                "its own table-scoped UpdateTable/DescribeTable statement."
            ),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        acknowledge_nag_findings(
            role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides the standard CloudWatch "
                        "Logs permissions every Lambda needs."
                    ),
                },
            ],
        )
        self._index_custom_resource_role = role
        return role

    def _create_vector_store(self) -> None:
        """Create the globally replicated vector-store table and its index.

        Gated by ``vector_store.enabled`` in cdk.json (OFF by default — a
        replicated table carries real per-region storage and write cost).
        The S3-triggered ingest pipeline writes embedded document chunks to
        the primary table in this (global) region; DynamoDB global-table
        replication fans the items — and the vector index definition —
        out to every replica, so workloads query their own region.

        The table is a ``TableV2`` (``AWS::DynamoDB::GlobalTable``,
        2019.11.21 replication): replicas come from
        ``vector_store.replica_regions`` when set, otherwise they follow
        ``deployment_regions.regional`` minus this region (the primary is
        implicit and a global table cannot replicate into its own region).

        The vector index rides the same ``AwsCustomResource`` shape that
        mission memory live-earned, because CloudFormation still cannot
        express vector indexes (see ``_create_mission_memory``): flat
        ``CreateVectorIndexAction``, the INLINE_FILTER attribute declared in
        the same ``UpdateTable`` call, ``install_latest_aws_sdk`` so the
        member survives serialization, and delete-path error swallowing so
        teardown never wedges. Live spike findings for the global-table
        variant: the primary accepts the call with ACTIVE replicas, the
        index definition propagates to replicas on its own, and the index
        takes several minutes to reach ACTIVE — ``UpdateTable`` returns at
        call acceptance, so deploys are not blocked, but queries answer
        ValidationException until then (the CLI's unavailable-hint covers
        it). Index parameters (dimensions, distance function, the INCLUDE
        projection) are one-way doors: immutable after creation.

        SSM parameters in this region publish the table and index names and
        the ``corpus_prefix``, ``embedding_model_id`` and ``dimensions`` the
        ingest pipeline runs with, which ``gco vector`` reads.
        """
        from aws_cdk import custom_resources as cr

        project_name = self.config.get_project_name()
        store_config = self.config.get_vector_store_config()
        dimensions = int(store_config["dimensions"])
        distance_function = str(store_config["distance_function"])
        replica_regions = self.config.get_vector_store_replica_regions()
        index_name = "corpus-embedding-index"

        self.vector_store_table = dynamodb.TableV2(
            self,
            "VectorStoreTable",
            table_name=f"{project_name}-vector-store",
            partition_key=dynamodb.Attribute(
                name="doc_id",
                type=dynamodb.AttributeType.STRING,
            ),
            # Vector indexes require on-demand billing; a bursty ingest-then-
            # query corpus fits it anyway.
            billing=dynamodb.Billing.on_demand(),
            replicas=[dynamodb.ReplicaTableProps(region=region) for region in replica_regions],
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryptionV2.aws_managed_key(),
        )

        # Shared, pre-created execution role for the singleton
        # AwsCustomResource Lambda; this feature contributes its own
        # table-scoped statement (see _vector_index_custom_resource_role,
        # which documents the live-earned singleton-role failure).
        index_role = self._vector_index_custom_resource_role()
        index_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:UpdateTable", "dynamodb:DescribeTable"],
                resources=[self.vector_store_table.table_arn],
            )
        )

        vector_index_updates = [
            {
                "Create": {
                    "IndexName": index_name,
                    "VectorAttribute": {"AttributeName": "embedding"},
                    "Dimensions": dimensions,
                    "DistanceFunction": distance_function,
                    "SearchSchema": [
                        {
                            "AttributeName": "source",
                            "SearchSchemaElementType": "INLINE_FILTER",
                        }
                    ],
                    "Projection": {
                        "ProjectionType": "INCLUDE",
                        "NonKeyAttributes": [
                            "text",
                            "source",
                            "chunk_index",
                            "title",
                            "embedding_model_id",
                        ],
                    },
                }
            }
        ]
        vector_index = cr.AwsCustomResource(
            self,
            "VectorStoreIndex",
            on_create=cr.AwsSdkCall(
                service="DynamoDB",
                action="updateTable",
                parameters={
                    "TableName": self.vector_store_table.table_name,
                    # The INLINE_FILTER attribute must be declared in the same
                    # UpdateTable call (live-verified on the mission-memory
                    # index; re-verified against a 2019.11.21 global table in
                    # the Phase 2 spike).
                    "AttributeDefinitions": [{"AttributeName": "source", "AttributeType": "S"}],
                    "VectorIndexUpdates": vector_index_updates,
                },
                physical_resource_id=cr.PhysicalResourceId.of(f"{project_name}-vector-store-index"),
            ),
            # DELIBERATELY NO on_delete. Deleting the index at teardown is
            # both unnecessary and actively harmful here.
            #
            # Unnecessary: the table carries RemovalPolicy.DESTROY, so stack
            # teardown deletes the table, and deleting a table removes its
            # indexes with it. There is no path where this custom resource
            # goes away while the table survives.
            #
            # Harmful: UpdateTable{VectorIndexUpdates:[Delete]} returns as
            # soon as the call is ACCEPTED and parks the table in UPDATING
            # for as long as the service needs. CFN then moves to the next
            # resource in reverse-dependency order — the GlobalTable — whose
            # first act is UpdateTable{ReplicaUpdates:[Delete <replica>]}.
            # That call requires the table to be ACTIVE, so it fails with
            # ResourceInUseException, and CFN retries it on a fixed interval
            # with no backoff and no give-up. Caught live 2026-08-14: index
            # delete accepted at 17:50:23Z, replica delete first refused at
            # 17:50:31Z, ~130 consecutive refusals, table still UPDATING
            # (index still ACTIVE on the primary, absent on the replica)
            # 2.5h later, gco-global DELETE_FAILED, and every manual
            # recovery path — update-table replica delete, delete-table in
            # either region — refused as well. The prior mitigation here
            # (ignore_error_codes_matching on this call) could not help: the
            # failure surfaces in CFN's own GlobalTable handler, not in this
            # custom resource. Removing the call removes the UPDATING window
            # altogether, which is the only reliable fix available to an
            # AwsCustomResource (it has no isComplete poller to wait for
            # ACTIVE). tests/test_vector_store_stack.py pins the absence.
            # Same live-earned requirement as mission memory: the runtime's
            # bundled SDK silently drops the VectorIndexUpdates member.
            install_latest_aws_sdk=True,
            role=index_role,
        )
        # The table (and its replicas) must be ACTIVE before UpdateTable can
        # add an index; the spike confirmed the call is accepted the moment
        # the GlobalTable resource completes.
        vector_index.node.add_dependency(self.vector_store_table)
        vector_index.node.add_dependency(index_role)

        # SSM is the established runtime/cross-region discovery contract.
        # Regional readers resolve the SSM parameters from the global region
        # and then query their LOCAL replica.
        ssm.StringParameter(
            self,
            "VectorStoreTableNameParam",
            parameter_name=f"/{project_name}/vector-store-table-name",
            string_value=self.vector_store_table.table_name,
            description="DynamoDB global-table name for the workload vector store",
        )
        ssm.StringParameter(
            self,
            "VectorStoreIndexNameParam",
            parameter_name=f"/{project_name}/vector-store-index-name",
            string_value=index_name,
            description="Vector index name over embedded corpus documents",
        )
        # The settings the ingest Lambda runs with (_create_vector_ingest reads
        # the same block). `gco vector` (cli/vector_store.py) reads them back,
        # so it uploads under the prefix the Lambda watches and embeds queries
        # with the corpus's model at the index width: the deployed values, not
        # those of whatever cdk.json the operator's checkout holds.
        ssm.StringParameter(
            self,
            "VectorStoreCorpusPrefixParam",
            parameter_name=f"/{project_name}/vector-store-corpus-prefix",
            string_value=str(store_config["corpus_prefix"]),
            description="Cluster-shared bucket key prefix the vector-store ingest Lambda watches",
        )
        ssm.StringParameter(
            self,
            "VectorStoreEmbeddingModelIdParam",
            parameter_name=f"/{project_name}/vector-store-embedding-model-id",
            string_value=str(store_config["embedding_model_id"]),
            description="Bedrock model that embeds the vector-store corpus and its queries",
        )
        ssm.StringParameter(
            self,
            "VectorStoreDimensionsParam",
            parameter_name=f"/{project_name}/vector-store-dimensions",
            string_value=str(dimensions),
            description="Embedding width of the vector-store index",
        )
        CfnOutput(
            self,
            "VectorStoreTableName",
            value=self.vector_store_table.table_name,
            description="DynamoDB global-table name for the workload vector store",
            export_name=f"{project_name}-vector-store-table-name",
        )
        CfnOutput(
            self,
            "VectorStoreTableArn",
            value=self.vector_store_table.table_arn,
            description="DynamoDB global-table ARN for the workload vector store",
            export_name=f"{project_name}-vector-store-table-arn",
        )

        # Backup coverage: join the existing DynamoDB backup plan (covers the
        # primary replica; corpus data is re-derivable from S3 by re-ingest,
        # so replicas need no independent backups).
        self.backup_plan.add_selection(
            "VectorStoreTableSelection",
            resources=[backup.BackupResource.from_dynamo_db_table(self.vector_store_table)],
        )

    def _create_vector_ingest(self) -> None:
        """Create the S3-triggered ingest Lambda for the vector store.

        Objects dropped under ``vector_store.corpus_prefix`` on the always-on
        cluster-shared bucket invoke the ``lambda/vector-ingest`` handler
        asynchronously; it chunks, embeds (Bedrock), and writes items to the
        vector-store table created by :meth:`_create_vector_store`. Uploading
        a corpus is therefore a plain S3 write — ``gco vector ingest`` wraps
        it, but any S3 client works.

        The bucket notification is additive: it synthesizes a separate
        ``Custom::S3BucketNotifications`` resource (plus CDK's singleton
        handler Lambda), so the disabled path leaves the cluster-shared
        bucket's own template byte-identical. The execution role carries the
        pipeline's write-only identity — object reads under the corpus
        prefix, ``PutItem`` on the table, and ``InvokeModel`` on the
        configured embedding model; the read path (``SearchVectors``)
        belongs to the regional workload role and the CLI, never to ingest.
        """
        from aws_cdk import aws_s3_notifications as s3_notifications
        from aws_cdk import aws_sqs as sqs

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        store_config = self.config.get_vector_store_config()
        corpus_prefix = str(store_config["corpus_prefix"])
        embedding_model_id = str(store_config["embedding_model_id"])
        dimensions = int(store_config["dimensions"])

        ingest_role = iam.Role(
            self,
            "VectorIngestRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description=(
                "Execution role for the vector-store ingest Lambda: corpus-prefix "
                "object reads, vector-store PutItem, and embedding-model InvokeModel."
            ),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )
        ingest_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["s3:GetObject"],
                resources=[f"{self.cluster_shared_bucket.bucket_arn}/{corpus_prefix}*"],
            )
        )
        # The bucket is KMS-encrypted with the cluster-shared key; GetObject
        # needs Decrypt on it.
        ingest_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["kms:Decrypt"],
                resources=[self.cluster_shared_kms_key.key_arn],
            )
        )
        ingest_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:PutItem"],
                resources=[self.vector_store_table.table_arn],
            )
        )
        # The embedding model is a foundation model (account-less ARN) in
        # this (global) region — the same region the table's primary replica
        # and this Lambda live in.
        ingest_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["bedrock:InvokeModel"],
                resources=[
                    f"arn:{self.partition}:bedrock:{self.region}::foundation-model/"
                    f"{embedding_model_id}"
                ],
            )
        )

        # Async-invoke failures (after Lambda's built-in retries) land here
        # rather than vanishing; the DLQ message carries the original S3
        # event for replay.
        ingest_dlq = sqs.Queue(
            self,
            "VectorIngestDlq",
            retention_period=Duration.days(14),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.vector_ingest_lambda = lambda_.Function(
            self,
            "VectorIngestFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/vector-ingest"),
            timeout=Duration.minutes(5),
            memory_size=512,
            role=ingest_role,
            dead_letter_queue=ingest_dlq,
            environment={
                "VECTOR_STORE_TABLE_NAME": self.vector_store_table.table_name,
                "EMBEDDING_MODEL_ID": embedding_model_id,
                "EMBEDDING_DIMENSIONS": str(dimensions),
                "CORPUS_PREFIX": corpus_prefix,
            },
            tracing=lambda_.Tracing.ACTIVE,
            description=(
                "Vector-store ingest (opt-in global-stack add-on): chunks and embeds "
                "corpus objects from the cluster-shared bucket into the vector store."
            ),
        )

        self.cluster_shared_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            s3_notifications.LambdaDestination(self.vector_ingest_lambda),
            s3.NotificationKeyFilter(prefix=corpus_prefix),
        )

        acknowledge_nag_findings(
            ingest_role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides the standard CloudWatch "
                        "Logs permissions every Lambda needs."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The object-read grant is scoped to the vector corpus prefix "
                        "of the cluster-shared bucket; ingest must read every object "
                        "dropped under it, and S3 object grants require a key wildcard."
                    ),
                    "appliesTo": [
                        f"Resource::<ClusterSharedBucket45D6691E.Arn>/{corpus_prefix}*",
                    ],
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Active X-Ray tracing requires xray:PutTraceSegments and "
                        "xray:PutTelemetryRecords on Resource::* because those APIs do not "
                        "support resource-level IAM constraints."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
        acknowledge_nag_findings(
            ingest_dlq,
            [
                {
                    "id": "AwsSolutions-SQS3",
                    "reason": (
                        "This queue is the dead-letter queue for the ingest Lambda's "
                        "async invocations; a DLQ for a DLQ is circular."
                    ),
                },
                {
                    "id": "Serverless-SQSRedrivePolicy",
                    "reason": (
                        "This queue is itself the dead-letter queue for the ingest "
                        "Lambda's async invocations, so it does not need its own "
                        "redrive policy; a DLQ for a DLQ is circular."
                    ),
                },
            ],
        )
        # CDK's bucket-notification wiring synthesizes a singleton handler
        # Lambda whose auto-generated role needs s3:PutBucketNotification on
        # every bucket it manages — the API supports no resource scoping.
        notifications_handler = self.node.try_find_child(
            "BucketNotificationsHandler050a0587b7544547bf325f094a3db834"
        )
        if notifications_handler is not None:
            acknowledge_nag_findings(
                notifications_handler,
                [
                    {
                        "id": "AwsSolutions-IAM4",
                        "reason": (
                            "CDK's singleton S3 bucket-notifications handler attaches "
                            "AWSLambdaBasicExecutionRole for CloudWatch Logs."
                        ),
                    },
                    {
                        "id": "AwsSolutions-IAM5",
                        "reason": (
                            "s3:PutBucketNotification supports no resource-level "
                            "scoping; CDK's singleton notifications handler requires "
                            "the wildcard to manage bucket notification configuration."
                        ),
                        "appliesTo": ["Resource::*"],
                    },
                ],
            )

    def _create_outputs(self) -> None:
        """Create CloudFormation outputs for cross-stack references."""
        if self.accelerator is None or self.listener is None:
            raise RuntimeError("Global Accelerator outputs require the commercial AWS partition")
        project_name = self.config.get_project_name()

        CfnOutput(
            self,
            "GlobalAcceleratorDnsName",
            value=self.accelerator.dns_name,
            description="Global Accelerator DNS name for global endpoint",
            export_name=f"{project_name}-global-accelerator-dns",
        )

        CfnOutput(
            self,
            "GlobalAcceleratorArn",
            value=self.accelerator.accelerator_arn,
            description="Global Accelerator ARN",
            export_name=f"{project_name}-global-accelerator-arn",
        )

        CfnOutput(
            self,
            "GlobalAcceleratorListenerArn",
            value=self.listener.listener_arn,
            description="Global Accelerator Listener ARN",
            export_name=f"{project_name}-global-accelerator-listener-arn",
        )

    def _apply_nag_suppressions(self) -> None:
        """Apply cdk-nag suppressions for this stack."""
        from gco.stacks.nag_suppressions import apply_all_suppressions

        apply_all_suppressions(
            self, stack_type="global", project_name=self.config.get_project_name()
        )

    def _create_endpoint_group(self, region: str) -> None:
        """
        Create an endpoint group for a specific region.

        Configures an HTTPS/443 health-check contract matching the ALB's only
        listener. Global Accelerator derives ALB endpoint health from the ALB
        target groups, but keeping the endpoint-group settings aligned prevents
        an accidental plaintext fallback if the endpoint type changes later.

        Also stores the endpoint group ARN in SSM Parameter Store for
        cross-region access by regional stacks.

        Args:
            region: AWS region name (e.g., 'us-east-1')
        """
        if self.listener is None:
            raise RuntimeError(
                "Global Accelerator endpoint groups are unavailable in this partition"
            )
        project_name = self.config.get_project_name()
        region_id = region.replace("-", "").title()
        ga_config = self.config.get_global_accelerator_config()

        # Keep the endpoint-group contract aligned with the HTTPS-only ALB.
        # For ALB endpoints GA uses target-group health rather than actively
        # applying these probe settings, but 443/HTTPS remains the safe default
        # if an endpoint type is changed in a future deployment.
        endpoint_group = self.listener.add_endpoint_group(
            f"EndpointGroup{region_id}",
            region=region,
            health_check_port=443,
            health_check_protocol=ga.HealthCheckProtocol.HTTPS,
            health_check_path=ga_config.get("health_check_path", "/api/v1/health"),
            health_check_interval=Duration.seconds(ga_config.get("health_check_interval", 30)),
            health_check_threshold=ga_config.get("health_check_threshold", 3),
        )

        self.endpoint_groups[region] = endpoint_group

        # Export endpoint group ARN for regional stacks
        CfnOutput(
            self,
            f"EndpointGroup{region_id}Arn",
            value=endpoint_group.endpoint_group_arn,
            description=f"Endpoint group ARN for {region}",
            export_name=f"{project_name}-endpoint-group-{region}-arn",
        )

        # Store endpoint group ARN in SSM Parameter Store for cross-region access
        # Regional stacks read this to register their ALBs with Global Accelerator
        ssm.StringParameter(
            self,
            f"EndpointGroup{region_id}ArnParam",
            parameter_name=f"/{project_name}/endpoint-group-{region}-arn",
            string_value=endpoint_group.endpoint_group_arn,
            description=f"Global Accelerator endpoint group ARN for {region}",
        )

    def get_accelerator_dns_name(self) -> str | None:
        """Return the Global Accelerator DNS name when this partition supports it."""
        return str(self.accelerator.dns_name) if self.accelerator is not None else None

    def get_accelerator_arn(self) -> str:
        """Get the Global Accelerator ARN."""
        if self.accelerator is None:
            raise RuntimeError("Global Accelerator is unavailable in this partition")
        return str(self.accelerator.accelerator_arn)

    def get_listener_arn(self) -> str:
        """Get the Global Accelerator Listener ARN."""
        if self.listener is None:
            raise RuntimeError("Global Accelerator is unavailable in this partition")
        return str(self.listener.listener_arn)

    def get_endpoint_group_arn(self, region: str) -> str:
        """Get the endpoint group ARN for a specific region"""
        if region in self.endpoint_groups:
            return str(self.endpoint_groups[region].endpoint_group_arn)
        raise ValueError(f"No endpoint group found for region: {region}")

    def _create_jobs_table_alarms(self) -> None:
        """Create the jobs table's alarms and their alert topic in this Region.

        Used when ``deployment_regions.global`` is not the monitoring Region;
        otherwise the monitoring stack creates the same alarms and they notify
        its topic (``gco/stacks/control_plane_alarms.py``).
        """
        topic = create_alert_topic(
            self,
            "AlertTopic",
            display_name="GCO (Global Capacity Orchestrator on AWS) Global Stack Alerts",
            output_id="GlobalAlertTopicArn",
        )
        add_jobs_table_alarms(
            self,
            table_name=self.jobs_table.table_name,
            region=self.config.get_global_region(),
            topic=topic,
        )

    def _create_dynamodb_tables(self) -> None:
        """Create DynamoDB tables for templates, webhooks, jobs, inference endpoints, and missions."""
        project_name = self.config.get_project_name()

        # Job Templates table - stores reusable job templates
        self.templates_table = dynamodb.Table(
            self,
            "JobTemplatesTable",
            table_name=f"{project_name}-job-templates",
            partition_key=dynamodb.Attribute(
                name="template_name",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )

        # Webhooks table - stores webhook registrations
        self.webhooks_table = dynamodb.Table(
            self,
            "WebhooksTable",
            table_name=f"{project_name}-webhooks",
            partition_key=dynamodb.Attribute(
                name="webhook_id",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )

        # Add GSI for querying webhooks by namespace
        self.webhooks_table.add_global_secondary_index(
            index_name="namespace-index",
            partition_key=dynamodb.Attribute(
                name="namespace",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Jobs table - centralized job tracking and queue
        # This enables global job submission with regional pickup
        self.jobs_table = dynamodb.Table(
            self,
            "JobsTable",
            table_name=f"{project_name}-jobs",
            partition_key=dynamodb.Attribute(
                name="job_id",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            # Every write that finishes a record sets ``ttl``, the finish time
            # plus manifest_processor.central_queue_record_retention_days, and
            # the regional queue workers backfill records finished before
            # that (gco/services/template_store.py). Queued and running
            # records carry none.
            time_to_live_attribute="ttl",
        )

        # Legacy GSI retained for compatibility with existing deployments and
        # ad-hoc operational queries.
        self.jobs_table.add_global_secondary_index(
            index_name="region-status-index",
            partition_key=dynamodb.Attribute(
                name="target_region",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="status",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # ``work_sort`` is priority/FIFO for queued records and lease expiry for
        # claimed or applying records. This unified worker index is the only GSI
        # added by this release because DynamoDB permits only one GSI creation or
        # deletion per table update. Workers repeatedly backfill legacy rows
        # through the retained region-status-index during mixed-version rollouts.
        self.jobs_table.add_global_secondary_index(
            index_name="region-status-work-index",
            partition_key=dynamodb.Attribute(
                name="region_status",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="work_sort",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # GSI for querying jobs by namespace
        self.jobs_table.add_global_secondary_index(
            index_name="namespace-index",
            partition_key=dynamodb.Attribute(
                name="namespace",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="submitted_at",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # GSI for querying jobs by status globally
        self.jobs_table.add_global_secondary_index(
            index_name="status-index",
            partition_key=dynamodb.Attribute(
                name="status",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="submitted_at",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Export table names and ARNs for regional stacks
        CfnOutput(
            self,
            "TemplatesTableName",
            value=self.templates_table.table_name,
            description="DynamoDB table name for job templates",
            export_name=f"{project_name}-templates-table-name",
        )

        CfnOutput(
            self,
            "TemplatesTableArn",
            value=self.templates_table.table_arn,
            description="DynamoDB table ARN for job templates",
            export_name=f"{project_name}-templates-table-arn",
        )

        CfnOutput(
            self,
            "WebhooksTableName",
            value=self.webhooks_table.table_name,
            description="DynamoDB table name for webhooks",
            export_name=f"{project_name}-webhooks-table-name",
        )

        CfnOutput(
            self,
            "WebhooksTableArn",
            value=self.webhooks_table.table_arn,
            description="DynamoDB table ARN for webhooks",
            export_name=f"{project_name}-webhooks-table-arn",
        )

        CfnOutput(
            self,
            "JobsTableName",
            value=self.jobs_table.table_name,
            description="DynamoDB table name for centralized job tracking",
            export_name=f"{project_name}-jobs-table-name",
        )

        CfnOutput(
            self,
            "JobsTableArn",
            value=self.jobs_table.table_arn,
            description="DynamoDB table ARN for centralized job tracking",
            export_name=f"{project_name}-jobs-table-arn",
        )

        # Inference Endpoints table - stores desired state for inference deployments
        # The inference_monitor in each regional cluster polls this table
        self.inference_endpoints_table = dynamodb.Table(
            self,
            "InferenceEndpointsTable",
            table_name=f"{project_name}-inference-endpoints",
            partition_key=dynamodb.Attribute(
                name="endpoint_name",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )

        CfnOutput(
            self,
            "InferenceEndpointsTableName",
            value=self.inference_endpoints_table.table_name,
            description="DynamoDB table name for inference endpoint state",
            export_name=f"{project_name}-inference-endpoints-table-name",
        )

        CfnOutput(
            self,
            "InferenceEndpointsTableArn",
            value=self.inference_endpoints_table.table_arn,
            description="DynamoDB table ARN for inference endpoint state",
            export_name=f"{project_name}-inference-endpoints-table-arn",
        )

        # Missions table - persists goal-directed iteration session state
        # Partition by session_id; the status-index GSI supports paginated
        # listing by status (e.g. running, completed, terminated, failed).
        # A session saved in a finished status carries ``ttl``,
        # mission_state.retention_days after it ended (gco_mcp/mission/state.py);
        # running and paused sessions carry none. Enabling TTL on an existing
        # table is an in-place update.
        self.missions_table = dynamodb.Table(
            self,
            "MissionsTable",
            table_name=f"{project_name}-missions",
            partition_key=dynamodb.Attribute(
                name="session_id",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="ttl",
        )

        # GSI for paginating sessions by status (sorted by creation time)
        self.missions_table.add_global_secondary_index(
            index_name="status-index",
            partition_key=dynamodb.Attribute(
                name="status",
                type=dynamodb.AttributeType.STRING,
            ),
            sort_key=dynamodb.Attribute(
                name="created_at",
                type=dynamodb.AttributeType.STRING,
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        CfnOutput(
            self,
            "MissionsTableName",
            value=self.missions_table.table_name,
            description="DynamoDB table name for mission session state",
            export_name=f"{project_name}-missions-table-name",
        )

        CfnOutput(
            self,
            "MissionsTableArn",
            value=self.missions_table.table_arn,
            description="DynamoDB table ARN for mission session state",
            export_name=f"{project_name}-missions-table-arn",
        )

        # Store table names in SSM for cross-region access
        ssm.StringParameter(
            self,
            "TemplatesTableNameParam",
            parameter_name=f"/{project_name}/templates-table-name",
            string_value=self.templates_table.table_name,
            description="DynamoDB table name for job templates",
        )

        ssm.StringParameter(
            self,
            "WebhooksTableNameParam",
            parameter_name=f"/{project_name}/webhooks-table-name",
            string_value=self.webhooks_table.table_name,
            description="DynamoDB table name for webhooks",
        )

        ssm.StringParameter(
            self,
            "JobsTableNameParam",
            parameter_name=f"/{project_name}/jobs-table-name",
            string_value=self.jobs_table.table_name,
            description="DynamoDB table name for centralized job tracking",
        )

        ssm.StringParameter(
            self,
            "InferenceEndpointsTableNameParam",
            parameter_name=f"/{project_name}/inference-endpoints-table-name",
            string_value=self.inference_endpoints_table.table_name,
            description="DynamoDB table name for inference endpoint state",
        )

        ssm.StringParameter(
            self,
            "MissionsTableNameParam",
            parameter_name=f"/{project_name}/missions-table-name",
            string_value=self.missions_table.table_name,
            description="DynamoDB table name for mission session state",
        )
        # Read by the DynamoDB state backend when it saves a finished session,
        # the way mission memory reads its settings. A global stack deployed
        # by an earlier release has no such parameter; the backend then uses
        # 90 days, the config loader's default.
        ssm.StringParameter(
            self,
            "MissionStateRetentionDaysParam",
            parameter_name=f"/{project_name}/mission-state-retention-days",
            string_value=str(int(self.config.get_mission_state_config()["retention_days"])),
            description="Days until DynamoDB expires a finished mission session",
        )

    def _create_model_bucket(self) -> None:
        """Create S3 bucket for model weights.

        This bucket serves as the central model registry. Users upload model
        weights here once, and the inference_monitor's init containers sync
        them to each region's local EFS at pod startup.

        The bucket name is auto-generated by CDK to avoid naming collisions.
        It's exported via CfnOutput and SSM for CLI discovery.
        """
        project_name = self.config.get_project_name()

        # KMS key for model bucket encryption
        self.model_bucket_key = kms.Key(
            self,
            "ModelBucketKey",
            description="KMS key for GCO model weights bucket",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Access logs bucket (required for compliance)
        # Retention is configurable via cdk.json context field `s3_access_logs.retention_days`
        # (default: 90 days). Logs older than the configured retention are expired, and
        # the versions their expiry leaves behind are deleted a day later.
        s3_access_logs_ctx = self.node.try_get_context("s3_access_logs") or {}
        access_logs_retention_days = int(s3_access_logs_ctx.get("retention_days", 90))

        self.model_bucket_access_logs = s3.Bucket(
            self,
            "ModelWeightsAccessLogsBucket",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            lifecycle_rules=access_logs_lifecycle_rules(access_logs_retention_days),
        )

        # Model weights bucket. Weights and their versions stay until someone
        # deletes them; the one lifecycle rule aborts the multipart uploads an
        # interrupted `gco models upload` (or any other client) never completed.
        self.model_bucket = s3.Bucket(
            self,
            "ModelWeightsBucket",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=self.model_bucket_key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            server_access_logs_bucket=self.model_bucket_access_logs,
            server_access_logs_prefix="model-bucket-logs/",
            lifecycle_rules=[abort_incomplete_uploads_rule()],
        )

        # CDK-nag suppressions — only replication (not needed for model weights)
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        replication_reason = (
            "Model weights are user-uploaded artifacts that can be re-uploaded. "
            "Cross-region replication is not required; the inference_monitor "
            "syncs models from S3 to each region's EFS at pod startup."
        )

        acknowledge_nag_findings(
            self.model_bucket,
            [
                {
                    "id": "HIPAA.Security-S3BucketReplicationEnabled",
                    "reason": replication_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketReplicationEnabled",
                    "reason": replication_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketReplicationEnabled",
                    "reason": replication_reason,
                },
            ],
        )

        logs_reason = "This is the server access logs destination bucket."
        acknowledge_nag_findings(
            self.model_bucket_access_logs,
            [
                {"id": "AwsSolutions-S1", "reason": logs_reason},
                {"id": "HIPAA.Security-S3BucketLoggingEnabled", "reason": logs_reason},
                {
                    "id": "HIPAA.Security-S3BucketReplicationEnabled",
                    "reason": "Access logs do not require replication.",
                },
                {
                    "id": "HIPAA.Security-S3DefaultEncryptionKMS",
                    "reason": "SSE-S3 is sufficient for access logs.",
                },
                {"id": "NIST.800.53.R5-S3BucketLoggingEnabled", "reason": logs_reason},
                {
                    "id": "NIST.800.53.R5-S3BucketReplicationEnabled",
                    "reason": "Access logs do not require replication.",
                },
                {
                    "id": "NIST.800.53.R5-S3DefaultEncryptionKMS",
                    "reason": "SSE-S3 is sufficient for access logs.",
                },
                {"id": "PCI.DSS.321-S3BucketLoggingEnabled", "reason": logs_reason},
                {
                    "id": "PCI.DSS.321-S3BucketReplicationEnabled",
                    "reason": "Access logs do not require replication.",
                },
                {
                    "id": "PCI.DSS.321-S3DefaultEncryptionKMS",
                    "reason": "SSE-S3 is sufficient for access logs.",
                },
            ],
        )

        CfnOutput(
            self,
            "ModelBucketName",
            value=self.model_bucket.bucket_name,
            description="S3 bucket for model weights",
            export_name=f"{project_name}-model-bucket-name",
        )

        CfnOutput(
            self,
            "ModelBucketArn",
            value=self.model_bucket.bucket_arn,
            description="S3 bucket ARN for model weights",
            export_name=f"{project_name}-model-bucket-arn",
        )

        ssm.StringParameter(
            self,
            "ModelBucketNameParam",
            parameter_name=f"/{project_name}/model-bucket-name",
            string_value=self.model_bucket.bucket_name,
            description="S3 bucket name for model weights",
        )

    def _create_backup_plan(self) -> None:
        """Create AWS Backup plan for DynamoDB tables.

        Creates a backup plan with:
        - Daily backups retained for 35 days
        - Weekly backups retained for 90 days
        - All DynamoDB tables added to the backup selection

        Point-in-time recovery for the tables comes from each table's own
        ``point_in_time_recovery_specification``, not from this plan: AWS
        Backup's continuous backup covers S3, RDS/Aurora and SAP HANA, not
        DynamoDB, so both rules take snapshot backups of the tables.
        """
        # Create backup vault for storing backups
        self.backup_vault = backup.BackupVault(
            self,
            "DynamoDBBackupVault",
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Create backup plan with daily and weekly rules
        self.backup_plan = backup.BackupPlan(
            self,
            "DynamoDBBackupPlan",
            backup_plan_rules=[
                # Daily backup - retained for 35 days
                backup.BackupPlanRule(
                    rule_name="DailyBackup",
                    backup_vault=self.backup_vault,
                    schedule_expression=events.Schedule.cron(
                        hour="3",
                        minute="0",
                    ),
                    delete_after=Duration.days(35),
                    # No effect on DynamoDB, the only type in the selection
                    # (see the docstring); the tables enable their own PITR.
                    enable_continuous_backup=True,
                ),
                # Weekly backup - retained for 90 days
                backup.BackupPlanRule(
                    rule_name="WeeklyBackup",
                    backup_vault=self.backup_vault,
                    schedule_expression=events.Schedule.cron(
                        hour="4",
                        minute="0",
                        week_day="SUN",
                    ),
                    delete_after=Duration.days(90),
                ),
            ],
        )

        # Add all DynamoDB tables to the backup selection
        self.backup_plan.add_selection(
            "DynamoDBTablesSelection",
            resources=[
                backup.BackupResource.from_dynamo_db_table(self.templates_table),
                backup.BackupResource.from_dynamo_db_table(self.webhooks_table),
                backup.BackupResource.from_dynamo_db_table(self.jobs_table),
                backup.BackupResource.from_dynamo_db_table(self.inference_endpoints_table),
                backup.BackupResource.from_dynamo_db_table(self.missions_table),
            ],
        )

        # Export backup plan ARN
        project_name = self.config.get_project_name()
        CfnOutput(
            self,
            "BackupPlanArn",
            value=self.backup_plan.backup_plan_arn,
            description="AWS Backup plan ARN for DynamoDB tables",
            export_name=f"{project_name}-backup-plan-arn",
        )

        CfnOutput(
            self,
            "BackupVaultArn",
            value=self.backup_vault.backup_vault_arn,
            description="AWS Backup vault ARN for DynamoDB backups",
            export_name=f"{project_name}-backup-vault-arn",
        )

    def _create_cluster_shared_kms_key(self) -> None:
        """Create the always-on customer-managed KMS key for ``Cluster_Shared_Bucket``.

        The key:
        - Enables automatic annual rotation.
        - Uses a 7-day pending window on destroy — the AWS minimum, matching the
          destroy-by-default iteration-loop posture of the analytics-environment
          feature while still providing a safety net against accidental deletion.
        - Uses ``RemovalPolicy.DESTROY`` so a ``cdk destroy gco-global`` cleans up
          the key without operator intervention (iteration-loop posture).
        - Keeps CDK's default key policy (the account statement that lets IAM
          policies grant use of the key) and names no service principal: S3
          calls KMS for SSE-KMS with the permissions of the principal that
          reads or writes an object, the access-logs bucket is SSE-S3, and no
          CloudWatch log group, trail or other service encrypts with this key.

        The key is exposed as ``self.cluster_shared_kms_key`` for tests and for
        ``_create_cluster_shared_bucket`` to reference. Role-side usage grants
        (``kms:Decrypt`` / ``kms:GenerateDataKey``) are attached by the
        consumers: ``GCORegionalStack`` on the job-pod role (always-on) and on
        the MLflow artifact role (while MLflow is on), ``GCOAnalyticsStack`` on
        the SageMaker execution role (conditional on the analytics toggle), and
        :meth:`_create_vector_ingest` on the ingest role (``kms:Decrypt`` only,
        while the vector store is on).
        """
        self.cluster_shared_kms_key = kms.Key(
            self,
            "ClusterSharedKmsKey",
            description=(
                "Customer-managed KMS key for the always-on Cluster_Shared_Bucket "
                "in GCOGlobalStack. Consumed by every regional EKS cluster and by "
                "GCOAnalyticsStack when analytics is enabled."
            ),
            enable_key_rotation=True,
            pending_window=Duration.days(7),
            removal_policy=RemovalPolicy.DESTROY,
        )

    def _create_cluster_shared_bucket(self) -> None:
        """Create the always-on ``Cluster_Shared_Bucket`` and its access-logs bucket.

        Two buckets are created:

        1. ``cluster_shared_access_logs_bucket`` — dedicated S3 access-logs bucket
           used as ``server_access_logs_bucket`` for the primary bucket. Separate
           from ``model_bucket_access_logs`` so cluster-shared-bucket access logs
           are not commingled with model-bucket logs. SSE-S3, because S3 server
           access logging requires an SSE-S3 destination bucket.
        2. ``cluster_shared_bucket`` — the primary bucket. Its physical name
           is CloudFormation-generated (``<stack>-clustersharedbucket…``): S3
           bucket names are a global namespace and a deleted name is not
           reliably reusable, so a fixed project/account/region name would
           make every destroy-and-redeploy a collision hazard. Consumers never
           reconstruct it — every regional stack and the analytics stack read
           the SSM parameters published under
           ``cluster_shared_ssm_parameter_prefix(project_name)``. KMS-encrypted
           with ``cluster_shared_kms_key``, block-public-access on, SSL
           enforced, versioned, destroy-on-teardown.

        An explicit ``Deny`` statement for ``aws:SecureTransport=false`` is added
        to the bucket policy independent of ``enforce_ssl=True`` so the deny is
        verifiable in the synthesized template (belt-and-suspenders).

        Grants on ``Cluster_Shared_Bucket`` are intentionally not added here —
        they live on role policies (``GCORegionalStack`` on the job-pod role
        and the MLflow artifact role, ``GCOAnalyticsStack`` on the SageMaker
        execution role, :meth:`_create_vector_ingest` on the ingest role)
        rather than in this bucket's policy, whose only Allow statement is
        CDK's, for the auto-delete role ``auto_delete_objects`` adds. The
        bucket policy contains zero ``Principal: "*"`` Allow statements.
        docs/CLUSTER_SHARED_BUCKET.md lists every grant.
        """
        # Retention for the access-logs bucket honors the same `s3_access_logs`
        # context field as the model-bucket access-logs bucket (default 90 days).
        s3_access_logs_ctx = self.node.try_get_context("s3_access_logs") or {}
        access_logs_retention_days = int(s3_access_logs_ctx.get("retention_days", 90))

        # Dedicated access-logs bucket for Cluster_Shared_Bucket. Kept separate
        # from model_bucket_access_logs so operators can reason about each
        # bucket's logs independently. Same lifecycle rules as
        # `model_bucket_access_logs` so retention is consistent across the two
        # log sinks. SSE-S3 like that bucket: S3 server access logging requires
        # an SSE-S3 destination (ACCESS_LOG_DESTINATION_SSE_S3_REASON).
        self.cluster_shared_access_logs_bucket = s3.Bucket(
            self,
            "ClusterSharedAccessLogsBucket",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            lifecycle_rules=access_logs_lifecycle_rules(access_logs_retention_days),
        )

        # Primary Cluster_Shared_Bucket. No ``bucket_name``: the physical name
        # is CloudFormation-generated so a destroy-and-redeploy can never
        # collide in S3's global namespace (the model bucket has always worked
        # this way). Downstream grants use the ARN resolved from the SSM
        # parameters published below, never a reconstructed name.
        # `bucket_key_enabled=True` mirrors the model_bucket pattern to reduce
        # per-object KMS request costs. Objects and their versions stay until
        # someone deletes them; the one lifecycle rule aborts multipart uploads
        # that never completed.
        self.cluster_shared_bucket = s3.Bucket(
            self,
            "ClusterSharedBucket",
            encryption=s3.BucketEncryption.KMS,
            encryption_key=self.cluster_shared_kms_key,
            bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            server_access_logs_bucket=self.cluster_shared_access_logs_bucket,
            server_access_logs_prefix="cluster-shared/",
            lifecycle_rules=[abort_incomplete_uploads_rule()],
        )

        # Explicit Deny for insecure transport. `enforce_ssl=True` already adds
        # an equivalent statement, but duplicating it here makes the deny
        # verifiable in the synthesized template under a known SID and satisfies
        # a belt-and-suspenders posture.
        self.cluster_shared_bucket.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyInsecureTransport",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["s3:*"],
                resources=[
                    self.cluster_shared_bucket.bucket_arn,
                    f"{self.cluster_shared_bucket.bucket_arn}/*",
                ],
                conditions={"Bool": {"aws:SecureTransport": "false"}},
            )
        )

        # CDK-nag suppressions — scoped per-resource at the construct site to
        # mirror the ``_create_model_bucket`` pattern (keeps the suppression
        # co-located with the construct it applies to, so the reason survives
        # refactors). Every suppression carries an explicit reason
        # string; no blanket ``Resource::*`` bypasses.
        from gco.stacks.nag_suppressions import (
            acknowledge_access_log_destination_encryption,
            acknowledge_nag_findings,
        )

        shared_replication_reason = (
            "Cluster_Shared_Bucket is a regional scratch sink; cluster jobs "
            "publish to it from a single region, and there is no durability "
            "requirement that warrants cross-region replication. Access logs "
            "do not require replication for the same reason."
        )

        acknowledge_nag_findings(
            self.cluster_shared_bucket,
            [
                {
                    "id": "HIPAA.Security-S3BucketReplicationEnabled",
                    "reason": shared_replication_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketReplicationEnabled",
                    "reason": shared_replication_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketReplicationEnabled",
                    "reason": shared_replication_reason,
                },
            ],
        )

        access_logs_is_self_target_reason = (
            "This is the server access logs destination bucket for Cluster_Shared_Bucket."
        )
        acknowledge_nag_findings(
            self.cluster_shared_access_logs_bucket,
            [
                {
                    "id": "AwsSolutions-S1",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "HIPAA.Security-S3BucketLoggingEnabled",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketLoggingEnabled",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketLoggingEnabled",
                    "reason": access_logs_is_self_target_reason,
                },
                {
                    "id": "HIPAA.Security-S3BucketReplicationEnabled",
                    "reason": shared_replication_reason,
                },
                {
                    "id": "NIST.800.53.R5-S3BucketReplicationEnabled",
                    "reason": shared_replication_reason,
                },
                {
                    "id": "PCI.DSS.321-S3BucketReplicationEnabled",
                    "reason": shared_replication_reason,
                },
            ],
        )
        acknowledge_access_log_destination_encryption(self.cluster_shared_access_logs_bucket)

    def _publish_cluster_shared_bucket_ssm_params(self) -> None:
        """Publish the three ``/gco/cluster-shared-bucket/*`` SSM parameters.

        Writes:

        - ``/gco/cluster-shared-bucket/name`` — bucket name
        - ``/gco/cluster-shared-bucket/arn`` — bucket ARN
        - ``/gco/cluster-shared-bucket/region`` — bucket home region (global region)

        These parameters are the cross-region contract consumed by
        ``GCORegionalStack._resolve_cluster_shared_bucket_from_ssm`` (always) and by
        ``GCOAnalyticsStack._grant_sagemaker_role_on_cluster_shared_bucket``
        (conditional on the analytics toggle). The prefix from
        ``cluster_shared_ssm_parameter_prefix(project_name)`` is the single
        source of truth so the namespace can be renamed in exactly one place.

        Also emits four ``CfnOutput`` values for discoverability: the three SSM
        values plus the KMS key ARN. Export names follow the existing
        ``{project_name}-cluster-shared-{suffix}`` pattern used by the rest of
        this stack's outputs so operators can cross-reference them from peer
        stacks via ``Fn.import_value`` if needed (the primary cross-region
        contract remains SSM).
        """
        project_name = self.config.get_project_name()

        ssm.StringParameter(
            self,
            "ClusterSharedBucketNameParam",
            parameter_name=f"{cluster_shared_ssm_parameter_prefix(project_name)}/name",
            string_value=self.cluster_shared_bucket.bucket_name,
            description="Name of the always-on Cluster_Shared_Bucket (owned by GCOGlobalStack).",
        )

        ssm.StringParameter(
            self,
            "ClusterSharedBucketArnParam",
            parameter_name=f"{cluster_shared_ssm_parameter_prefix(project_name)}/arn",
            string_value=self.cluster_shared_bucket.bucket_arn,
            description="ARN of the always-on Cluster_Shared_Bucket (owned by GCOGlobalStack).",
        )

        ssm.StringParameter(
            self,
            "ClusterSharedBucketRegionParam",
            parameter_name=f"{cluster_shared_ssm_parameter_prefix(project_name)}/region",
            string_value=self.region,
            description="Home region of the always-on Cluster_Shared_Bucket (the global region).",
        )

        CfnOutput(
            self,
            "ClusterSharedBucketName",
            value=self.cluster_shared_bucket.bucket_name,
            description="Name of the always-on Cluster_Shared_Bucket.",
            export_name=f"{project_name}-cluster-shared-bucket-name",
        )

        CfnOutput(
            self,
            "ClusterSharedBucketArn",
            value=self.cluster_shared_bucket.bucket_arn,
            description="ARN of the always-on Cluster_Shared_Bucket.",
            export_name=f"{project_name}-cluster-shared-bucket-arn",
        )

        CfnOutput(
            self,
            "ClusterSharedBucketRegion",
            value=self.region,
            description="Home region of the always-on Cluster_Shared_Bucket.",
            export_name=f"{project_name}-cluster-shared-bucket-region",
        )

        CfnOutput(
            self,
            "ClusterSharedKmsKeyArn",
            value=self.cluster_shared_kms_key.key_arn,
            description="ARN of the always-on KMS key encrypting Cluster_Shared_Bucket.",
            export_name=f"{project_name}-cluster-shared-kms-key-arn",
        )

    def _resolve_replication_destinations(self, destinations: str | list[str]) -> list[str]:
        """Resolve the configured replication destinations into a region list.

        When ``destinations`` is the literal ``"all_deployed_regions"``, the
        list comes from ``self.config.get_regions()`` (the same source the
        rest of the stack uses for cross-region wiring). When it is an
        explicit list, it is returned as-is. The source region (the global
        stack's deploy region) is excluded — ECR replication is point-to-point
        and a self-referential destination is rejected by the API. The
        regional stacks read the same list from
        :func:`replication_destination_regions`.
        """
        return replication_destination_regions(
            destinations,
            regional_regions=self.config.get_regions(),
            source_region=self.region,
        )

    def _create_image_replication_rule(self) -> None:
        """Provision the ECR replication rule for ``gco/*`` repositories.

        When ``images.replication.enabled`` is True and at least one
        non-source destination resolves, creates one
        ``aws_ecr.CfnReplicationConfiguration`` rule with a single
        ``PREFIX_MATCH`` filter on ``gco/`` and one destination per resolved
        region. When replication is disabled or the destination list is
        empty (e.g. single-region deploy), no replication resource is
        provisioned and the method becomes a no-op.

        The resource is the registry's single replication configuration for
        this Region, not just GCO's rule: its update writes this rule over
        every rule in the registry and its delete clears all of them. It is
        therefore retained (``DeletionPolicy`` and ``UpdateReplacePolicy``),
        so removing it or deleting the stack never deletes rules GCO did not
        create, and the CLI (``cli/ecr_replication.py``) refuses deploys that
        would overwrite such rules and removes only GCO's rule after the stack
        is destroyed. Keep the logical id: a stack last deployed without the
        retain policy deletes the configuration if the resource is removed or
        replaced.
        """
        if not self.images_config["replication"]["enabled"]:
            return

        destinations = self._resolve_replication_destinations(
            self.images_config["replication"]["destinations"]
        )
        if not destinations:
            return

        replication = ecr.CfnReplicationConfiguration(
            self,
            "GcoImageReplicationConfig",
            replication_configuration=ecr.CfnReplicationConfiguration.ReplicationConfigurationProperty(
                rules=[
                    ecr.CfnReplicationConfiguration.ReplicationRuleProperty(
                        destinations=[
                            ecr.CfnReplicationConfiguration.ReplicationDestinationProperty(
                                region=region,
                                registry_id=self.account,
                            )
                            for region in destinations
                        ],
                        repository_filters=[
                            ecr.CfnReplicationConfiguration.RepositoryFilterProperty(
                                # Replicate this deployment's own ECR namespace
                                # (``<project_name>/*``) — ``gco/`` for the stock
                                # project — so two deployments don't cross-replicate (#139).
                                filter=f"{self.config.get_project_name()}/",
                                filter_type="PREFIX_MATCH",
                            )
                        ],
                    )
                ]
            ),
        )
        replication.apply_removal_policy(RemovalPolicy.RETAIN)

    def _create_image_lookup_lambda(self) -> None:
        """Create the lookup-or-create custom resource Lambda for image repos.

        The Lambda implements the adopt-or-create pattern for ECR repos
        under the project's ``gco/*`` prefix. Nothing invokes it: no stack
        declares a ``CustomResource`` backed by it, and ``gco images init``
        creates repositories through the ECR API itself. Only its ARN is
        exported.

        The Lambda's IAM role grants read/write access to ECR repository
        APIs scoped to the project's prefix, plus the standard basic
        execution policy for CloudWatch Logs.
        """
        project_name = self.config.get_project_name()

        # IAM role for the Lambda — minimal ECR + CloudWatch Logs permissions.
        # ECR repository APIs scope by repository name, not ARN, so the
        # ``gco/*`` prefix scope is enforced via the ARN pattern in the
        # policy resource list.
        repo_arn = f"arn:{self.partition}:ecr:*:{self.account}:repository/{project_name}/*"

        self.image_lookup_lambda = lambda_.Function(
            self,
            "ImageLookupFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/image-lookup"),
            timeout=Duration.minutes(5),
            memory_size=128,
            description=(
                "Lookup-or-create custom resource handler for ECR "
                "repositories under the project's gco/* prefix."
            ),
        )

        assert self.image_lookup_lambda.role is not None
        self.image_lookup_lambda.role.add_to_principal_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "ecr:DescribeRepositories",
                    "ecr:CreateRepository",
                    "ecr:DeleteRepository",
                    "ecr:PutLifecyclePolicy",
                    "ecr:GetLifecyclePolicy",
                    "ecr:TagResource",
                    "ecr:ListTagsForResource",
                    "ecr:BatchDeleteImage",
                    "ecr:DescribeImages",
                    "ecr:ListImages",
                ],
                resources=[repo_arn],
            )
        )

        CfnOutput(
            self,
            "ImageLookupFunctionArn",
            value=self.image_lookup_lambda.function_arn,
            description=(
                "Lambda ARN for the lookup-or-create custom resource that "
                "manages ECR repositories under the gco/* prefix."
            ),
            export_name=f"{project_name}-image-lookup-function-arn",
        )

        # The ECR repository policy uses a partition-aware
        # ``arn:<partition>:ecr:*:<account>:repository/gco/*`` resource
        # which cdk-nag flags as ``AwsSolutions-IAM5`` because of the trailing
        # ``*``. The wildcard here is the documented IAM way to express
        # "every repository in this project's prefix", which is exactly the
        # blast radius we want for a Lambda whose contract is to manage
        # ECR repos under that prefix. Suppression is scoped to the specific
        # ARN pattern (and to all ECR Describe/Read action wildcards in
        # the policy below) rather than a blanket ``Resource::*`` bypass.
        #
        # cdk-nag reports this finding's account as the ``<AWS::AccountId>``
        # placeholder for an environment-agnostic synth, but as the concrete
        # account id for an environment-specific one (the ARN above is
        # hand-built from ``self.account``, which becomes a literal once the
        # stack has a resolved account). We author the ``appliesTo`` with the
        # placeholder; ``acknowledge_nag_findings`` additionally registers the
        # concrete-account rendering when the account is resolved, so the
        # acknowledgment matches in both cases.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            self.image_lookup_lambda.role,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The ImageLookupFunction's contract is to look up "
                        "or create any ECR repository under the project's "
                        "``gco/*`` prefix. The ARN pattern "
                        "``arn:<partition>:ecr:*:<account>:repository/gco/*`` is "
                        "the documented IAM way to express that scope: it "
                        "covers exactly the repositories the function is "
                        "allowed to touch and nothing else."
                    ),
                    "appliesTo": [
                        f"Resource::arn:<AWS::Partition>:ecr:*:<AWS::AccountId>:"
                        f"repository/{project_name}/*",
                    ],
                },
            ],
        )
