"""The platform service images of the regional stack.

Each service is a stage of ``dockerfiles/Dockerfile.service`` and becomes one
CDK Docker image asset, published to the bootstrap asset repository under a
content-hash tag; the manifests receive the URIs through ``{{*_IMAGE}}``
replacements. The queue-processor and cost-monitor images are built only when
their features deploy.
"""

from __future__ import annotations

from aws_cdk import CfnOutput
from aws_cdk import aws_ecr_assets as ecr_assets

from gco.config.config_loader import read_block_flag
from gco.service_images import SERVICE_DOCKERFILE, discover_services, service_build_args
from gco.stacks.regional.base import RegionalStackBase

#: The service stages of the service Dockerfile, discovered rather than listed,
#: so ``_service_image_asset`` rejects an unknown service at synth instead of
#: at the image build.
_SERVICE_IMAGES = frozenset(discover_services())


#: Inputs no service image copies, left out of their asset hashes so an
#: unrelated edit does not churn them. Every service builds from the one
#: Dockerfile, so the list is the same for all of them.
_SERVICE_IMAGE_COMMON_EXCLUDES = (
    "cli/**",
    # .dockerignore keeps gco_mcp/ for the dev image's editable install; no
    # service image copies it.
    "gco_mcp/**",
    "gco/stacks/**",
    "dockerfiles/README.md",
    # .dockerignore keeps the TLS certificate manager's files for that
    # image's root-context build; no service image copies them.
    "lambda/**",
)


class ServiceImagesMixin(RegionalStackBase):
    """One Docker image asset per platform service, and their URI outputs."""

    def _service_image_asset(self, construct_id: str, service: str) -> ecr_assets.DockerImageAsset:
        """Build one platform service image: the ``service`` stage of the service Dockerfile.

        ``dockerfiles/Dockerfile.service`` builds every service; the target
        picks the service's final stage and the ``SERVICE`` build arg the
        dependency group its builder stage installs. The build context is the
        repository root because every service image ``COPY``s shared ``gco/``
        code, and the exclude list drops the inputs no service image copies
        so an unrelated edit does not churn its asset hash. All images target
        AMD64 (x86_64) only (an image asset is single-platform), so every pod
        that runs one pins ``kubernetes.io/arch: amd64``: the ``cpu-general``
        NodePool also provisions Graviton nodes.
        """
        if service not in _SERVICE_IMAGES:
            raise ValueError(
                f"{SERVICE_DOCKERFILE} has no service stage {service!r}; "
                f"known services: {', '.join(sorted(_SERVICE_IMAGES))}"
            )
        return ecr_assets.DockerImageAsset(
            self,
            construct_id,
            directory=".",
            file=SERVICE_DOCKERFILE,
            target=service,
            build_args=service_build_args(service),
            platform=ecr_assets.Platform.LINUX_AMD64,
            exclude=list(_SERVICE_IMAGE_COMMON_EXCLUDES),
        )

    def _create_container_images(self) -> None:
        """Build the platform service images as CDK Docker image assets.

        Every image is a ``DockerImageAsset``: CDK builds it at synth, pushes
        it to the bootstrap asset repository under a content-hash tag, and the
        manifests receive that URI through ``{{*_IMAGE}}`` replacements. The
        stack creates no ECR repositories of its own — three empty
        per-service repositories used to be declared here and were never
        pushed to or referenced; they only added resources to create, scan,
        and delete on every deploy.
        """

        self.health_monitor_image = self._service_image_asset(
            "HealthMonitorImage", "health-monitor"
        )
        self.manifest_processor_image = self._service_image_asset(
            "ManifestProcessorImage", "manifest-processor"
        )
        # The inference-only data-plane proxy is its own image. Keeping it
        # separate from manifest-processor prevents model traffic from sharing
        # its Kubernetes API/RBAC and queue-worker process surface.
        self.inference_proxy_image = self._service_image_asset(
            "InferenceProxyImage", "inference-proxy"
        )

        # Output image URIs for reference
        CfnOutput(
            self,
            "HealthMonitorImageUri",
            value=self.health_monitor_image.image_uri,
            description="Health Monitor Docker image URI",
        )

        CfnOutput(
            self,
            "ManifestProcessorImageUri",
            value=self.manifest_processor_image.image_uri,
            description="Manifest Processor Docker image URI",
        )

        CfnOutput(
            self,
            "InferenceProxyImageUri",
            value=self.inference_proxy_image.image_uri,
            description="Inference Proxy Docker image URI",
        )

        self.inference_monitor_image = self._service_image_asset(
            "InferenceMonitorImage", "inference-monitor"
        )

        CfnOutput(
            self,
            "InferenceMonitorImageUri",
            value=self.inference_monitor_image.image_uri,
            description="Inference Monitor Docker image URI",
        )

        # Build and push queue processor Docker image (if enabled).
        # The queue processor is a KEDA ScaledJob that consumes manifests from
        # the regional SQS queue. It can be disabled in cdk.json if users want
        # to implement their own consumer. When disabled, the post-helm-sqs-consumer.yaml
        # manifest is skipped (unreplaced template variables cause it to be skipped).
        self.queue_processor_enabled = read_block_flag(
            self.node.try_get_context("queue_processor"), "queue_processor.enabled", default=True
        )

        if self.queue_processor_enabled:
            self.queue_processor_image = self._service_image_asset(
                "QueueProcessorImage", "queue-processor"
            )

            CfnOutput(
                self,
                "QueueProcessorImageUri",
                value=self.queue_processor_image.image_uri,
                description="Queue Processor Docker image URI",
            )

        # Build and push the cost-monitor image only when the cost monitoring
        # pipeline deploys to this region — skipping the build keeps opted-out
        # deployments' synth/deploy time unchanged (same gating rationale as
        # the queue processor above).
        if self._cost_monitoring_active():
            self.cost_monitor_image = self._service_image_asset("CostMonitorImage", "cost-monitor")

            CfnOutput(
                self,
                "CostMonitorImageUri",
                value=self.cost_monitor_image.image_uri,
                description="Cost Monitor Docker image URI",
            )
