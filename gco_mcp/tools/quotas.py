"""Service Quotas MCP tools: the EC2 and Bedrock quotas GCO uses, and increase requests.

The reads register by default. ``request_quota_increase`` registers only with
``GCO_ENABLE_QUOTA_REQUESTS``: an increase applies to the whole account, AWS
may open a Support case for it, and Service Quotas cannot lower a quota
again once AWS approves it.
"""

from typing import Literal

from .. import cli_runner
from ..audit import audit_logged
from ..feature_flags import FLAG_QUOTA_REQUESTS, is_enabled
from ..server import mcp

#: The statuses Service Quotas reports for an increase request.
RequestStatus = Literal[
    "PENDING",
    "CASE_OPENED",
    "APPROVED",
    "DENIED",
    "CASE_CLOSED",
    "NOT_APPROVED",
    "INVALID_REQUEST",
]


def _region_args(regions: list[str] | None) -> list[str]:
    args: list[str] = []
    for region in regions or []:
        args += ["-r", region]
    return args


@mcp.tool(tags={"safe", "quotas"})
@audit_logged
def quotas_list(
    regions: list[str] | None = None,
    service: Literal["all", "ec2", "bedrock"] = "all",
) -> str:
    """Show the EC2 and Bedrock quotas GCO uses, with any open increase request.

    EC2: the On-Demand and Spot vCPU quotas of the instance classes GCO's
    NodePools launch, by alias (p, p-spot, g, g-spot, trn, trn-spot, inf,
    inf-spot, standard, standard-spot). A Region's running instances of a
    class cannot use more vCPUs than its quota, so a GPU job stays Pending
    there once it is reached. Bedrock: the tokens-per-minute quota of each
    model GCO's features call by default (cdk.json context.bedrock), in the
    Region each feature calls it from; a model at 0 has every call throttled.

    Each row has ``value`` (applied), ``default_value`` (AWS's), ``in_use``
    (EC2 vCPUs in use at CloudWatch's latest datapoint of the last hour),
    ``open_request`` (an undecided increase request) and ``used_by`` (the
    NodePools or features that depend on it). ``alias`` is what
    request_quota_increase takes as ``quota``.

    Args:
        regions: Regions to read. Omit for the EC2 quotas in each regional
            Region cdk.json deploys and each Bedrock quota in the Region GCO
            calls the model from.
        service: "ec2" or "bedrock" to read only those quotas.
    """
    args = ["quotas", "list", *_region_args(regions)]
    if service != "all":
        args += ["--service", service]
    return cli_runner._run_cli(*args)


@mcp.tool(tags={"safe", "quotas"})
@audit_logged
def quotas_search(service_code: str, text: str, region: str | None = None) -> str:
    """Find a service's quotas by name, with their codes, values and AWS defaults.

    Use it for a quota quotas_list does not cover (Elastic IPs, EKS, EFS,
    another Bedrock model), then pass its code to request_quota_increase
    with ``service_code``.

    Args:
        service_code: The service's Service Quotas code (ec2, bedrock, eks,
            elasticfilesystem, ...).
        text: Text the quota's name contains, ignoring case ("elastic ip",
            "kimi k3").
        region: Region to search. Omit for the CLI's default Region.
    """
    args = ["quotas", "search"]
    if region:
        args += ["-r", region]
    return cli_runner._run_cli(*args, "--", service_code, text)


@mcp.tool(tags={"safe", "quotas"})
@audit_logged
def quotas_history(
    regions: list[str] | None = None,
    open_only: bool = False,
    status: RequestStatus | None = None,
    service_code: str | None = None,
) -> str:
    """Show the account's quota increase requests and what AWS decided, newest first.

    PENDING and CASE_OPENED requests are open; CASE_OPENED means AWS opened a
    Support case (``case_id``). APPROVED requests have raised the quota.

    Args:
        regions: Regions to read. Omit for the Regions quotas_list reads.
        open_only: Only the requests AWS has not decided yet.
        status: Only the requests in this status.
        service_code: Only one service's requests (ec2, bedrock, ...).
    """
    args = ["quotas", "history", *_region_args(regions)]
    if open_only:
        args.append("--open")
    if status:
        args += ["--status", status]
    if service_code:
        args += ["--service-code", service_code]
    return cli_runner._run_cli(*args)


# Quota increase requests: disabled by default.
# Set GCO_ENABLE_QUOTA_REQUESTS=true to enable.
if is_enabled(FLAG_QUOTA_REQUESTS):

    @mcp.tool(tags={"low-risk", "quotas"})
    @audit_logged
    def request_quota_increase(
        quota: str | None = None,
        value: float | None = None,
        instance_type: str | None = None,
        instances: int | None = None,
        spot: bool = False,
        service_code: str | None = None,
        regions: list[str] | None = None,
        dry_run: bool = False,
    ) -> str:
        """[gated by GCO_ENABLE_QUOTA_REQUESTS]
        Ask AWS to raise an EC2 or Bedrock quota, in one or more Regions.

        Name the quota one way: ``quota`` as an EC2 alias from quotas_list
        (p, p-spot, g, g-spot, trn, trn-spot, inf, inf-spot, standard,
        standard-spot), a Bedrock model or inference profile id
        (us.amazon.nova-pro-v1:0), or a quota code with
        ``service_code``; or ``instance_type`` (with ``spot`` for its Spot
        quota). Give the new value as ``value``, or as ``instances`` of
        ``instance_type`` to make room for.

        The value is the quota's new total. A Region where the quota is
        already that high, or where AWS has not decided an earlier request,
        gets no new request (``outcome`` already-sufficient or open-request).
        Every other Region's request is sent without a prompt: run with
        ``dry_run=True`` first and confirm the plan with the user. AWS
        decides each request and may open a Support case; an approved
        increase cannot be lowered through Service Quotas. Follow the
        requests with quotas_history.

        Args:
            quota: EC2 alias, Bedrock model id, or quota code (with service_code).
            value: The quota's new value: vCPUs for an EC2 quota, tokens per
                minute for a Bedrock model.
            instance_type: Raise the EC2 quota this type's vCPUs count against
                (p5.48xlarge, or an alias such as p5).
            instances: With instance_type: room to run this many at once
                (this many times its vCPUs), instead of ``value``.
            spot: With instance_type: its Spot quota, not On-Demand.
            service_code: Service Quotas service code when ``quota`` is a
                quota code (ec2, bedrock, eks, ...).
            regions: Regions to request in. Omit for each regional Region
                cdk.json deploys; for a Bedrock model, each Region GCO calls
                it from.
            dry_run: Report what each Region would get; request nothing.
        """
        # The CLI asks before sending and refuses without a terminal; this
        # tool is the operator's opt-in (GCO_ENABLE_QUOTA_REQUESTS).
        args = ["quotas", "request", "-y", *_region_args(regions)]
        if value is not None:
            args += ["--value", str(value)]
        if instance_type:
            args += ["--instance-type", instance_type]
        if instances is not None:
            args += ["--instances", str(instances)]
        if spot:
            args.append("--spot")
        if service_code:
            args += ["--service-code", service_code]
        if dry_run:
            args.append("--dry-run")
        if quota:
            args += ["--", quota]
        return cli_runner._run_cli(*args)
