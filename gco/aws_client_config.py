"""The botocore settings of GCO's AWS clients: their timeouts and retries.

Each function returns a new :class:`botocore.config.Config` for one kind of
call. Its docstring says where that call is made and why it has those values.
Pass the result as ``config=`` where the client is created::

    boto3.client("pcs", region_name=region, config=in_cluster_lookup_config())

A client created without ``config=`` gets botocore's defaults: 60-second
connect and read timeouts, and the retry mode and attempt count that
``AWS_RETRY_MODE`` and ``AWS_MAX_ATTEMPTS`` or the shared AWS config file set
(``standard`` mode with three attempts in all when nothing sets them, four for
DynamoDB).

In ``retries``, ``max_attempts`` counts the retries after the first attempt and
``total_max_attempts`` counts every attempt, so ``{"max_attempts": 2}`` and
``{"total_max_attempts": 3}`` both allow three attempts. A ``retries`` dict
without a ``mode`` leaves the mode to the environment.

The functions build a new object on every call because botocore edits a
``Config``'s ``retries`` dict in place when it creates a client from it: it
replaces ``max_attempts`` with ``total_max_attempts`` and, when the dict leaves
out the mode or the attempt count, writes in what it resolved from the
environment (``standard`` for a mode nothing sets). A ``Config`` that several
clients share therefore hands the first client's environment to the later
ones. A module that builds all its clients from one object
(``_DYNAMODB_CONFIG`` in ``gco/services/template_store.py``) does so only with
settings that name both the mode and the attempt count.

The module imports botocore and :mod:`gco.bedrock`, which needs only the
standard library, so the CLI, the MCP server, the CDK app and every service
image can import it. ``tests/test_aws_client_config.py`` fails when a
``Config`` is built anywhere else in ``cli/``, ``gco/``, ``gco_mcp/`` or
``scripts/``: add a function here instead. The one listed exception is
``scripts/accelerator_catalog.py``, which imports no project package. The
Lambda functions under ``lambda/`` are packaged on their own and keep their
settings in their handlers.
"""

from __future__ import annotations

from botocore.config import Config

from gco.bedrock import BEDROCK_READ_TIMEOUT_SECONDS

__all__ = [
    "alb_hostname_sync_config",
    "api_tls_policy_check_config",
    "bedrock_fixture_capture_config",
    "bedrock_runtime_config",
    "capacity_block_search_config",
    "cost_bucket_lookup_config",
    "cost_report_bucket_config",
    "dataset_copy_config",
    "in_cluster_lookup_config",
    "in_cluster_store_config",
    "job_queue_consumer_config",
    "live_validation_retry_config",
    "service_quotas_config",
    "synth_availability_zone_lookup_config",
    "teardown_price_lookup_config",
]


# ---------------------------------------------------------------------------
# Bedrock Runtime (the CLI's capacity advisor, Mission, fixture capture)
# ---------------------------------------------------------------------------


def bedrock_runtime_config() -> Config:
    """Bedrock Runtime calls that wait for a model's answer.

    Used by the capacity advisor's Converse call (``gco capacity
    ai-recommend``, ``cli/capacity/advisor.py``), by Mission's sampling backend
    (``gco_mcp/mission/sampling.py``) and by Mission memory's directive
    embeddings (``gco_mcp/mission/embeddings.py``), which build their client the
    same way. A long generation can take minutes and botocore's 60-second read
    timeout would cut it off, so the read timeout is
    :data:`gco.bedrock.BEDROCK_READ_TIMEOUT_SECONDS` (one hour). The connect
    timeout and the retries are botocore's defaults.
    """
    return Config(read_timeout=BEDROCK_READ_TIMEOUT_SECONDS)


def bedrock_fixture_capture_config(read_timeout_seconds: int) -> Config:
    """Bedrock Runtime for a fixture capture with an operator-chosen read timeout.

    ``scripts/capture_scaffold_fixtures.py --read-timeout-seconds N`` (and its
    model discovery, which defaults to 300 seconds) replaces the sampling
    backend's client, whose read timeout is an hour
    (:func:`bedrock_runtime_config`), with one that gives up on a reply after
    ``N`` seconds, so one stalled model cannot hold the capture. The connect
    timeout is 10 seconds, or ``N`` when that is shorter. The retries are
    botocore's defaults.
    """
    return Config(
        connect_timeout=min(10, read_timeout_seconds),
        read_timeout=read_timeout_seconds,
    )


# ---------------------------------------------------------------------------
# The CLI and the CDK app
# ---------------------------------------------------------------------------


def capacity_block_search_config() -> Config:
    """EC2 ``DescribeCapacityBlockOfferings`` calls of the Capacity Block search.

    ``CapacityChecker.list_capacity_block_offerings`` and
    ``CapacityChecker.get_capacity_block_trend`` (``cli/capacity/checker.py``)
    share one object, ``_CB_RETRY_CONFIG``. ``find_capacity_blocks`` fans the
    calls out across Regions and durations in parallel, which can trip the API's
    per-account request rate limit (``RequestLimitExceeded``). Adaptive mode adds
    client-side rate limiting to the exponential backoff, and ten retries give
    each probe room to succeed under throttling instead of returning an empty,
    misleading result for a throttled Region. The timeouts are botocore's
    defaults.
    """
    return Config(retries={"max_attempts": 10, "mode": "adaptive"})


def service_quotas_config() -> Config:
    """The Service Quotas clients of ``cli/quotas.py`` (``gco quotas``, the MCP quota tools).

    ``QuotaService`` reads ten EC2 quotas and pages through Bedrock's quotas
    (more than 900, 100 a page) in each Region it looks at, several Regions
    at once, and Service Quotas throttled those reads
    (``TooManyRequestsException``). Adaptive mode adds client-side rate
    limiting to the exponential backoff, and ten retries let a throttled
    listing finish instead of reporting a quota it could not read. The
    timeouts are botocore's defaults.
    """
    return Config(retries={"max_attempts": 10, "mode": "adaptive"})


def dataset_copy_config(workers: int) -> Config:
    """The destination S3 clients of ``gco datasets sync``, sized for its parallel copies.

    ``create_s3_client`` (``cli/datasets.py``) builds one for each destination
    Region, and the sync's transfer manager sends up to ``workers`` copy
    requests through it at once (``--workers``, 1 to 64). botocore keeps 10
    connections per client and urllib3 logs a warning for every connection it
    has to discard beyond them, so the pool holds one connection per worker,
    and never fewer than botocore's 10. An object of up to 64 MiB takes one
    ``CopyObject`` and a larger one is copied in 64 MiB parts, so botocore's
    timeouts and retries stay as they are.
    """
    return Config(max_pool_connections=max(10, workers))


def api_tls_policy_check_config() -> Config:
    """The API Gateway and CloudFormation calls of the pre-deploy TLS policy check.

    ``cli/stacks/api_tls.py`` reads each API's stack output and security
    policy, and creates and deletes a REST API to ask API Gateway whether a
    Region accepts the policy. The check waits out API Gateway's throttling
    itself: the account-wide quotas allow one REST API deletion, and one
    edge-optimized creation, every 30 seconds, far longer than botocore's
    backoff. So the client makes one attempt per call (botocore would also
    retry a creation whose answer was lost, which can leave a second API
    behind), with a 5-second connect and a 20-second read timeout.
    """
    return Config(connect_timeout=5, read_timeout=20, retries={"total_max_attempts": 1})


def teardown_price_lookup_config() -> Config:
    """The Price List ``GetProducts`` call that prices the volumes a teardown leaves.

    ``VolumeCleanupMixin._volume_storage_price_per_gib_month``
    (``cli/stacks/cleanup_volumes.py``) annotates the EBS volumes that survive a
    destroyed cluster with their monthly cost. The annotation is cosmetic and
    must never hold the teardown up, so the timeouts are short (3-second
    connect, 5-second read) and the retries few (two, in the environment's
    retry mode); a failed lookup reports the cost as unknown.
    """
    return Config(
        connect_timeout=3,
        read_timeout=5,
        retries={"max_attempts": 2},
    )


def synth_availability_zone_lookup_config() -> Config:
    """The EC2 ``DescribeAvailabilityZones`` call a credentialed synth makes.

    ``EksClusterMixin._resolve_unsupported_az_names``
    (``gco/stacks/regional/eks.py``) maps the Availability Zone IDs EKS does not
    support in a Region to that account's zone names, during a synth or deploy
    with ``CDK_DEFAULT_ACCOUNT`` set. A failed lookup fails the synth, and the
    5-second connect and read timeouts and two retries (in the environment's
    retry mode) make an unreachable EC2 fail it in well under a minute instead
    of after several.
    """
    return Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 2})


# ---------------------------------------------------------------------------
# In-cluster services
# ---------------------------------------------------------------------------


def in_cluster_lookup_config() -> Config:
    """A lookup an in-cluster service makes in another AWS service before it can answer.

    Used for AWS PCS ``GetCluster`` and the cluster's Slurm JWT signing key in
    Secrets Manager (``PcsBackend._pcs_client`` and ``PcsBackend._secrets_client``,
    ``gco/services/pcs_backend.py``), for EC2 Spot prices
    (``SpotPriceGate._client``, ``gco/services/spot_price_gate.py``) and for the
    API services' request-signing keys in Secrets Manager
    (``get_secrets_client``, ``gco/services/auth_middleware.py``). The calls run
    inside an API request or a queue worker pass, and their callers have an
    answer for a failed lookup (the PCS backend reports Slurm as unavailable,
    the Spot gate defers the job, the authentication middleware keeps using the
    keys it read last for up to ``AUTH_CACHE_MAX_STALE_SECONDS`` and then
    answers 503), so a call gives up after three attempts
    (standard mode) with 3-second connect and 10-second read timeouts instead
    of botocore's 60-second timeouts. The middleware reads the keys in a
    thread of its own, and every authenticated request that arrives while it
    reads waits for the read.
    """
    return Config(
        connect_timeout=3,
        read_timeout=10,
        retries={"max_attempts": 2, "mode": "standard"},
    )


def in_cluster_store_config() -> Config:
    """The in-cluster services' own records: their DynamoDB tables and CloudWatch metrics.

    Used by the DynamoDB stores behind job templates, webhooks and the global
    job queue (``TemplateStore``, ``WebhookStore`` and ``JobStore``, which
    share one object, ``_DYNAMODB_CONFIG``, in ``gco/services/template_store.py``),
    by the store of inference endpoints (``InferenceEndpointStore``, a new
    object per store, ``gco/services/inference_store.py``), which the inference
    monitor reconciles from and the inference API reads in every proxied
    request, and by ``MetricsPublisher`` (``gco/services/metrics_publisher.py``).
    The calls run inside an API request or a queue worker or reconcile pass, or
    beside the services' request handling, where botocore's 60-second timeouts
    would hold the caller for minutes on an unreachable endpoint (about four
    for DynamoDB, which gets four attempts by default): 3-second connect and
    10-second read timeouts, and four attempts in standard mode.

    ``InferenceEndpointStore`` also serves every ``gco inference`` command
    (``InferenceManager._get_store``, ``cli/inference.py``), and the CLI gets
    the same bounds. A command that cannot reach DynamoDB then fails in under
    20 seconds instead of about four minutes, inside the 120 seconds the
    MCP server's inference tools give a ``gco`` command
    (``gco_mcp/cli_runner.py``), and DynamoDB answers each of the store's calls
    (one item, or one ``Scan`` page of at most 1 MB) well inside the read
    timeout. The cost is that the retry settings of the user's environment
    (``AWS_RETRY_MODE``, ``AWS_MAX_ATTEMPTS``, the AWS config file) do not
    reach this client.
    """
    return Config(
        connect_timeout=3,
        read_timeout=10,
        retries={"max_attempts": 3, "mode": "standard"},
    )


def job_queue_consumer_config() -> Config:
    """The queue processor's SQS calls on its Region's job queue.

    ``process_one_message`` and ``drain_one_message_after_config_failure``
    (``gco/services/queue_processor.py``) run in a pod of the KEDA ScaledJob,
    whose Job has 300 seconds for all its pods (``activeDeadlineSeconds`` in
    ``lambda/kubectl-applier-simple/manifests/post-helm-sqs-consumer.yaml``):
    one ``ReceiveMessage`` that long-polls for up to 5 seconds
    (``WaitTimeSeconds``), then a ``DeleteMessage`` once the job is applied or
    recorded. With botocore's defaults (three attempts with 60-second timeouts)
    one call to an unreachable endpoint held the pod for three of the Job's
    five minutes. The read timeout is the long poll plus the 10 seconds the
    other in-cluster calls get, so an empty poll is answered well before it: a
    receive that stops waiting before SQS answers leaves any message SQS
    returned invisible until the visibility timeout ends, and counts that
    receive toward the dead-letter limit. The 3-second connect timeout and
    four attempts in standard mode let a pod that cannot reach SQS fail in
    under 20 seconds, and the Job start another.
    """
    return Config(
        connect_timeout=3,
        read_timeout=15,
        retries={"max_attempts": 3, "mode": "standard"},
    )


def alb_hostname_sync_config() -> Config:
    """SSM calls of the health monitor's ALB hostname sync.

    ``HealthMonitor._sync_alb_registration`` (``gco/services/health_monitor.py``)
    reads ``/<project>/alb-hostname-<region>`` in the global Region and rewrites
    it when the Gateway's address changed, as the holder of the ALB-sync Lease.
    It renews the Lease just before the ``PutParameter``, and two attempts in all
    (standard mode) with 3-second connect and 10-second read timeouts keep that
    write comfortably inside the renewed Lease (60 seconds at least).
    ``_ALB_SYNC_SSM_CONFIG`` holds the one object the sync's clients share.
    """
    return Config(
        connect_timeout=3,
        read_timeout=10,
        retries={"total_max_attempts": 2, "mode": "standard"},
    )


def cost_bucket_lookup_config() -> Config:
    """The cost monitor's SSM read of the cost report bucket's name.

    ``CostReportBucketLocator`` (``gco/services/cost_monitor.py``) reads
    ``/<project>/cost-report-bucket/name`` from the monitoring Region at most once
    per refresh interval, and a refresh that fails keeps serving the last name it
    read. A report write waits on the read, so it is bounded: 5-second connect
    and 10-second read timeouts and four attempts in standard mode, instead of
    botocore's 60-second timeouts.
    """
    return Config(
        connect_timeout=5,
        read_timeout=10,
        retries={"max_attempts": 3, "mode": "standard"},
    )


def cost_report_bucket_config() -> Config:
    """The cost monitor's S3 calls on the cost report bucket.

    ``CostMonitor`` (``gco/services/cost_monitor.py``) writes each scheduled
    cost report with ``PutObject`` and checks which reports already exist with
    ``HeadObject`` and ``ListObjectsV2`` pages. The read timeout keeps botocore's
    60 seconds, which leaves a large report upload time to finish; the 5-second
    connect timeout and four attempts in standard mode make an unreachable S3
    fail the write instead of holding it for minutes.
    """
    return Config(
        connect_timeout=5,
        read_timeout=60,
        retries={"max_attempts": 3, "mode": "standard"},
    )


# ---------------------------------------------------------------------------
# Release tooling
# ---------------------------------------------------------------------------


def live_validation_retry_config() -> Config:
    """The retry defaults of every client the live-validation harness creates.

    ``ThrottleResilientSession`` (``scripts/live_release_validation/aws_session.py``)
    merges this under each caller's own ``config``, so the caller's fields win.
    The inventory scanners send one metadata read per resource across every
    enabled Region, and under botocore's default retry budget a Regional
    throttle failed a real run (``ThrottlingException ... reached max retries:
    4``). Adaptive mode includes everything standard mode retries (throttling,
    transient 5xx errors, timeouts) and adds client-side rate limiting; the
    twelve retries absorb a sustained throttle window with exponential backoff,
    while a real outage still fails within a bounded number of attempts.
    """
    return Config(retries={"mode": "adaptive", "max_attempts": 12})
