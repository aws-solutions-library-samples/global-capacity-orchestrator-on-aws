"""CloudWatch Transaction Search and CloudFormation drift detection for the regional stack.

The Region's CloudWatch alarms are ``RegionalAlarms``
(``gco/stacks/regional_alarms.py``), created by ``GCORegionalStack.__init__``.
"""

from __future__ import annotations

from typing import cast

from aws_cdk import CfnOutput, CfnResource, CustomResource, Duration, RemovalPolicy, Token
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as events_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_ssm as ssm
from aws_cdk import custom_resources as cr

from gco.config.config_loader import read_block_flag
from gco.stacks.constants import LAMBDA_PYTHON_RUNTIME
from gco.stacks.lambda_assets import lambda_source_code
from gco.stacks.regional.base import RegionalStackBase


class MonitoringMixin(RegionalStackBase):
    """The Transaction Search custom resource and the daily drift detection."""

    def _create_transaction_search_resource(self) -> None:
        """Enable CloudWatch Transaction Search in this Region, never disable it.

        The traced API services export OpenTelemetry spans to the X-Ray OTLP
        endpoint, which accepts spans only once Transaction Search is on. The
        setting is account-level (configured per Region) and shared with any
        other traced workload, so the custom resource
        (``lambda/transaction-search``) is one-directional: Create/Update
        switch the trace segment destination to CloudWatch Logs only when it
        is not already there, and Delete is a no-op that leaves the setting
        and its resource policy in place. Skipped unless both
        ``tracing.enabled`` and ``tracing.enable_transaction_search`` hold.

        Mirrors the GA deregistration provider: a plain zip Lambda outside
        the VPC (it only calls public AWS APIs and must not create ENIs), a
        ``cr.Provider`` whose explicit log group honours the live-validation
        retention context, and scoped cdk-nag acknowledgments. The role
        carries the AWS-documented Transaction Search prerequisites minus the
        indexing-rule APIs GCO never calls.
        """
        if not self._transaction_search_active():
            return

        region = self.deployment_region
        partition = self.partition
        account = self.account
        span_log_group_arns = [
            f"arn:{partition}:logs:{region}:{account}:log-group:aws/spans:*",
            f"arn:{partition}:logs:{region}:{account}:log-group:/aws/application-signals/data:*",
        ]
        application_signals_role_arn = (
            f"arn:{partition}:iam::{account}:role/aws-service-role/"
            "application-signals.cloudwatch.amazonaws.com/"
            "AWSServiceRoleForCloudWatchApplicationSignals"
        )
        application_signals_channel_arn = (
            f"arn:{partition}:cloudtrail:{region}:{account}:"
            "channel/aws-service-channel/application-signals/*"
        )

        transaction_search_lambda = lambda_.Function(
            self,
            "TransactionSearchFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/transaction-search"),
            timeout=Duration.minutes(5),  # three API calls plus throttling retries
            memory_size=256,
            tracing=lambda_.Tracing.ACTIVE,
        )
        # Read and switch the trace segment destination, and write the
        # X-Ray -> CloudWatch Logs resource policy. None of these APIs (nor
        # Application Signals discovery) support resource-level scoping.
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "xray:GetTraceSegmentDestination",
                    "xray:UpdateTraceSegmentDestination",
                    "logs:PutResourcePolicy",
                    "logs:DescribeResourcePolicies",
                    "application-signals:StartDiscovery",
                ],
                resources=["*"],
            )
        )
        # The two Transaction Search log groups in this Region only.
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutRetentionPolicy",
                ],
                resources=span_log_group_arns,
            )
        )
        # Application Signals' service-linked role and CloudTrail channel.
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:CreateServiceLinkedRole"],
                resources=[application_signals_role_arn],
                conditions={
                    "StringEquals": {
                        "iam:AWSServiceName": "application-signals.cloudwatch.amazonaws.com"
                    }
                },
            )
        )
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["iam:GetRole"],
                resources=[application_signals_role_arn],
            )
        )
        transaction_search_lambda.add_to_role_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=["cloudtrail:CreateServiceLinkedChannel"],
                resources=[application_signals_channel_arn],
            )
        )

        # Strict live validation retains the provider's log group through its
        # final delete invocation, exactly like the GA deregistration guard.
        transaction_search_log_group = logs.LogGroup(
            self,
            "TransactionSearchProviderLogGroup",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=self.provider_log_group_removal_policy,
        )
        transaction_search_provider = cr.Provider(
            self,
            "TransactionSearchProvider",
            on_event_handler=transaction_search_lambda,
            log_group=transaction_search_log_group,
        )
        # Properties change only with the deployment identity, so the
        # resource re-runs only when that changes: a failing Update during an
        # unrelated deploy could otherwise wedge the stack's rollback.
        transaction_search = CustomResource(
            self,
            "TransactionSearch",
            service_token=transaction_search_provider.service_token,
            properties={
                "Region": region,
                "AccountId": account,
                "Partition": partition,
                "ProjectName": self.config.get_project_name(),
            },
        )
        transaction_search.node.add_dependency(transaction_search_log_group)
        self.transaction_search_resource = transaction_search

        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            transaction_search_lambda,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The Transaction Search handler reads and switches the X-Ray "
                        "trace segment destination, writes the X-Ray -> CloudWatch Logs "
                        "resource policy and starts Application Signals discovery; none "
                        "of these APIs, nor the X-Ray writes of Lambda active tracing, "
                        "support resource-level permissions."
                    ),
                    "appliesTo": ["Resource::*"],
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Log-group creation and retention are scoped to the two "
                        "Transaction Search log groups of this Region; the ':*' suffix "
                        "covers their log streams, and the CloudTrail grant is scoped to "
                        "Application Signals' service-linked channels in this Region."
                    ),
                    "appliesTo": [
                        *(f"Resource::{arn}" for arn in span_log_group_arns),
                        f"Resource::{application_signals_channel_arn}",
                    ],
                },
            ],
        )
        function_logical_id = self.get_logical_id(
            cast(lambda_.CfnFunction, transaction_search_lambda.node.default_child)
        )
        acknowledge_nag_findings(
            transaction_search_provider,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "The cr.Provider framework role invokes the Transaction Search "
                        "handler through the standard '<lambda-arn>:*' version "
                        "qualifier, which cannot be narrowed at synth time."
                    ),
                    "appliesTo": [f"Resource::<{function_logical_id}.Arn>:*"],
                },
            ],
        )

    def _create_drift_detection(self) -> None:
        """Create CloudFormation drift detection on a daily schedule.

        Creates:
        - SNS topic (KMS-encrypted) for drift alerts
        - Lambda function that initiates drift detection on this stack, polls
          until detection completes, and publishes to SNS if drift is found
        - EventBridge rule on a daily schedule (configurable via cdk.json
          ``drift_detection.schedule_hours``) that invokes the Lambda

        Operators can disable drift detection entirely by setting
        ``drift_detection.enabled`` to ``false`` in cdk.json. When disabled,
        no resources are created.
        """
        drift_config = self.node.try_get_context("drift_detection") or {}
        if not read_block_flag(drift_config, "drift_detection.enabled", default=True):
            return

        schedule_hours = int(drift_config.get("schedule_hours", 24))

        # KMS key for SNS topic encryption. SNS with AWS-managed keys doesn't
        # allow CloudFormation/Lambda to publish, so we use a customer-managed
        # key we can grant publish access on.
        drift_topic_key = kms.Key(
            self,
            "DriftDetectionTopicKey",
            description="KMS key for GCO drift detection SNS topic",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.drift_detection_topic = sns.Topic(
            self,
            "DriftDetectionTopic",
            display_name="GCO CloudFormation Drift Alerts",
            master_key=drift_topic_key,
        )

        # IAM role for the drift detection Lambda
        drift_lambda_role = iam.Role(
            self,
            "DriftDetectionLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # The documented drift-detection permissions ("Considerations when
        # detecting drift"): the stack-level actions on this stack's own ARN,
        # and the two actions without resource-level permissions on "*".
        # CloudFormation also reads every resource with these credentials;
        # those reads are attached once the stack's resources exist, below.
        drift_lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "cloudformation:DetectStackDrift",
                    "cloudformation:DetectStackResourceDrift",
                    "cloudformation:DescribeStackResourceDrifts",
                    "cloudformation:DescribeStackResource",
                    "cloudformation:DescribeStackResources",
                ],
                resources=[self.stack_id],
            )
        )
        drift_lambda_role.add_to_policy(
            iam.PolicyStatement(
                effect=iam.Effect.ALLOW,
                actions=[
                    "cloudformation:DescribeStackDriftDetectionStatus",
                    "cloudformation:BatchDescribeTypeConfigurations",
                ],
                resources=["*"],
            )
        )

        self.drift_detection_topic.grant_publish(drift_lambda_role)

        # Lambda function — one per stack; stack name is baked into env vars
        drift_lambda = lambda_.Function(
            self,
            "DriftDetectionFunction",
            runtime=getattr(lambda_.Runtime, LAMBDA_PYTHON_RUNTIME),
            handler="handler.lambda_handler",
            code=lambda_source_code("lambda/drift-detection"),
            timeout=Duration.minutes(14),  # Leave headroom under Lambda 15-min cap
            memory_size=256,
            role=drift_lambda_role,
            environment={
                "STACK_NAME": self.stack_name,
                "SNS_TOPIC_ARN": self.drift_detection_topic.topic_arn,
                "REGION": self.deployment_region,
            },
            tracing=lambda_.Tracing.ACTIVE,
        )

        # Dead-letter queue for EventBridge → Lambda target failures.
        # Captures events that fail to reach the Lambda (e.g. due to
        # throttling or permission issues) so operators can retry or
        # investigate. Required by Serverless-EventBusDLQ cdk-nag rule.
        drift_rule_dlq = sqs.Queue(
            self,
            "DriftDetectionRuleDlq",
            retention_period=Duration.days(14),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            removal_policy=RemovalPolicy.DESTROY,
        )

        # DLQs themselves are terminal — they don't need their own DLQ.
        # Suppress the circular AwsSolutions-SQS3 nag finding.
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            drift_rule_dlq,
            [
                {
                    "id": "AwsSolutions-SQS3",
                    "reason": (
                        "This queue IS the dead-letter queue for the "
                        "DriftDetectionSchedule EventBridge rule. A DLQ for a "
                        "DLQ is circular; if events fail to reach this queue "
                        "they are captured by EventBridge's own retry metrics "
                        "(CloudWatch FailedInvocations)."
                    ),
                },
            ],
        )

        # EventBridge rule — daily schedule by default
        events.Rule(
            self,
            "DriftDetectionSchedule",
            description=(f"Daily CloudFormation drift detection for {self.stack_name}"),
            schedule=events.Schedule.rate(Duration.hours(schedule_hours)),
            targets=[
                events_targets.LambdaFunction(
                    drift_lambda,
                    dead_letter_queue=drift_rule_dlq,
                    retry_attempts=2,
                )
            ],
        )

        # Outputs for operators to subscribe to the topic
        CfnOutput(
            self,
            "DriftDetectionTopicArn",
            value=self.drift_detection_topic.topic_arn,
            description=(
                f"SNS topic ARN for CloudFormation drift alerts in "
                f"{self.deployment_region}. Subscribe an endpoint (email, "
                f"Slack, PagerDuty) to receive drift notifications."
            ),
        )

        # cdk-nag suppressions for this component
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        acknowledge_nag_findings(
            drift_lambda_role,
            [
                {
                    "id": "AwsSolutions-IAM4",
                    "reason": (
                        "AWSLambdaBasicExecutionRole provides standard "
                        "CloudWatch Logs permissions required for Lambda "
                        "logging. This is the AWS-recommended managed policy."
                    ),
                },
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "cloudformation:DescribeStackDriftDetectionStatus and "
                        "BatchDescribeTypeConfigurations support no resource-level "
                        "permissions; every other CloudFormation action is on this "
                        "stack's own ARN. The X-Ray writes CDK adds for active "
                        "tracing need Resource:*. The ``kms:GenerateDataKey*`` "
                        "action wildcard is the AWS-recommended grant for publishing "
                        "to the KMS-encrypted drift-detection SNS topic."
                    ),
                    "appliesTo": [
                        "Resource::*",
                        "Action::kms:GenerateDataKey*",
                    ],
                },
            ],
        )
        self._grant_drift_detection_reads(drift_lambda_role)

    def _grant_drift_detection_reads(self, role: iam.IRole) -> None:
        """Attach the reads CloudFormation makes for every resource it checks.

        Runs after the stack's other resources exist (drift detection is
        built last but for the MCP role and outputs), walks them, and grants
        the read-handler permissions of each resource type present
        (``gco/stacks/drift_read_permissions.py``). Bucket, parameter and
        function reads name this stack's own resources; the remaining
        Describe/Get/List calls support no resource-level permissions (or
        cover every resource of their type, like ``ec2:Describe*``) and are
        read-only configuration reads.

        A separate policy rather than the role's default one: the drift
        Lambda depends on its role's default policy, and this policy names
        that Lambda's own ARN.
        """
        from gco.stacks.drift_read_permissions import drift_read_actions, scoped_statements
        from gco.stacks.nag_suppressions import acknowledge_nag_findings

        cfn_resources = [c for c in self.node.find_all() if isinstance(c, CfnResource)]

        def _arns(resource_type: str) -> list[str]:
            return [
                Token.as_string(c.get_att("Arn"))
                for c in cfn_resources
                if c.cfn_resource_type == resource_type
            ]

        def _parameter_arn(parameter: CfnResource) -> str:
            scope = parameter.node.scope
            if isinstance(scope, ssm.StringParameter):
                return str(scope.parameter_arn)
            # The one L1 parameter, the EKS construct's kubectl-ready barrier,
            # has no Name: CloudFormation generates one without a leading slash.
            return (
                f"arn:{self.partition}:ssm:{self.region}:{self.account}:parameter/{parameter.ref}"
            )

        parameter_arns = [
            _parameter_arn(c) for c in cfn_resources if c.cfn_resource_type == "AWS::SSM::Parameter"
        ]
        actions = drift_read_actions(c.cfn_resource_type for c in cfn_resources)
        statements = [
            iam.PolicyStatement(actions=statement_actions, resources=statement_resources)
            for statement_actions, statement_resources in scoped_statements(
                actions,
                function_arns=_arns("AWS::Lambda::Function"),
                bucket_arns=_arns("AWS::S3::Bucket"),
                parameter_arns=parameter_arns,
            )
        ]
        read_policy = iam.Policy(
            self, "DriftDetectionReadPolicy", roles=[role], statements=statements
        )
        acknowledge_nag_findings(
            read_policy,
            [
                {
                    "id": "AwsSolutions-IAM5",
                    "reason": (
                        "Read-only Describe/Get/List calls CloudFormation makes, with the "
                        "drift Lambda's credentials, to compare each resource type in "
                        "this stack with its template (the types' registry read "
                        "handlers). They support no resource-level permissions or are "
                        "account-wide by nature. Bucket, parameter and function reads "
                        "name this stack's own resources, and no secret value, KMS "
                        "decrypt or role pass is granted."
                    ),
                    "appliesTo": ["Resource::*"],
                },
            ],
        )
