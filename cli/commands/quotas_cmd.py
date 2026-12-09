"""Quota commands: the AWS quotas GCO uses, and requests to raise them.

``gco quotas list`` shows the EC2 vCPU quotas GCO's NodePools draw on and the
Bedrock tokens-per-minute quotas of the models its features call. ``gco
quotas request`` asks Service Quotas to raise one in one or more Regions,
``gco quotas history`` follows the requests, and ``gco quotas search`` finds
any other quota's code. :mod:`cli.quotas` does the work.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any

import click
from botocore.exceptions import BotoCoreError, ClientError

from gco.aws_names import is_aws_region_name

from ..config import GCOConfig, _load_cdk_json
from ..errors import GCOError, GCOUsageError
from ..output import confirm, get_output_formatter, interactive_echo
from ..quotas import (
    BEDROCK,
    EC2,
    MAX_DESIRED_VALUE,
    OPEN_STATUSES,
    REQUEST_STATUSES,
    SETTLED_OUTCOMES,
    QuotaError,
    QuotaRequest,
    QuotaRow,
    QuotaService,
    QuotaTarget,
    bedrock_call_region,
    bedrock_models_by_region,
    configured_bedrock_uses,
    describe_error,
    each_at_once,
    format_number,
    resolve_target,
)

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

_CONFIRMATION_HELP = (
    "Skip the confirmation prompt; required when stdin is not a terminal (scripts, CI)"
)

#: One read of ``gco quotas list``: its Region, its service, and the call.
_Read = tuple[str, str, Callable[[], list[QuotaRow]]]


def _quota_service() -> QuotaService:
    """The service every command reads and requests through."""
    return QuotaService()


def _stdin_is_interactive() -> bool:
    """Whether a person on a terminal can answer a confirmation prompt."""
    stdin = sys.stdin
    return stdin is not None and stdin.isatty()


def _region_names(ctx: click.Context, param: click.Parameter, value: Any) -> Any:
    """Refuse names that are not AWS Regions, in one value or a repeatable option's tuple."""
    if value is None:
        return None
    regions: list[str] = []
    for item in value if isinstance(value, tuple) else (value,):
        name = item.strip().lower()
        if not is_aws_region_name(name):
            raise click.BadParameter(f"{item!r} is not an AWS Region name", ctx=ctx, param=param)
        if name not in regions:
            regions.append(name)
    return tuple(regions) if isinstance(value, tuple) else regions[0]


def _deployment_regions(config: GCOConfig) -> list[str]:
    """The regional Regions cdk.json deploys, else the CLI's default Region."""
    regional = _load_cdk_json().get("regional")
    if isinstance(regional, list):
        names = [item for item in regional if isinstance(item, str) and item]
        if names:
            return list(dict.fromkeys(names))
    return [config.default_region]


def _bedrock_regions(config: GCOConfig) -> list[str]:
    """The Regions GCO's features call their Bedrock models from."""
    uses = configured_bedrock_uses(config.default_region)
    return list(dict.fromkeys(use.region for use in uses))


def _request_regions(config: GCOConfig, target: QuotaTarget) -> list[str]:
    """Where ``gco quotas request`` asks without ``-r``.

    A Bedrock model's quota in each Region GCO's features call it from (the
    capacity advisor's Region for a model they do not call); any other quota
    in each regional Region cdk.json deploys.
    """
    if not target.model_id:
        return _deployment_regions(config)
    uses = configured_bedrock_uses(config.default_region)
    called_from = [use.region for use in uses if use.model_id == target.model_id]
    return list(dict.fromkeys(called_from)) or [bedrock_call_region(config.default_region)]


def _gather(reads: Sequence[_Read]) -> tuple[list[QuotaRow], list[dict[str, str]]]:
    """Every read at once: the rows they found, and the reads that failed."""

    def attempt(read: _Read) -> tuple[list[QuotaRow], dict[str, str] | None]:
        region, service_code, call = read
        try:
            return call(), None
        except (BotoCoreError, ClientError, QuotaError) as exc:
            return [], {
                "region": region,
                "service_code": service_code,
                "error": describe_error(exc),
            }

    outcomes = each_at_once(reads, attempt)
    rows = [row for found, _ in outcomes for row in found]
    errors = [error for _, error in outcomes if error is not None]
    return rows, errors


def _table_lines(
    headers: Sequence[str], rows: Sequence[Sequence[str]], *, numeric: Iterable[int] = ()
) -> list[str]:
    """Columns two spaces apart, numbers right-aligned, indented like the other tables."""
    right = set(numeric)
    widths = [
        max([len(header), *(len(row[i]) for row in rows)]) for i, header in enumerate(headers)
    ]

    def line(cells: Sequence[str]) -> str:
        aligned = (
            cell.rjust(widths[i]) if i in right else cell.ljust(widths[i])
            for i, cell in enumerate(cells)
        )
        return ("  " + "  ".join(aligned)).rstrip()

    rule = "  " + "-" * (sum(widths) + 2 * (len(widths) - 1))
    return [line(headers), rule, *(line(row) for row in rows)]


def _open_request_cell(row: QuotaRow) -> str:
    request = row.open_request
    if not request:
        return "-"
    return f"{format_number(request.get('desired_value'))} ({request.get('status')})"


def _when(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return "-" if value is None else str(value)


def _sort_time(value: Any) -> datetime:
    """A request's creation time to sort by; one with none sorts last."""
    return value if isinstance(value, datetime) else datetime.min.replace(tzinfo=UTC)


@click.group()
@pass_config
def quotas(config: Any) -> None:
    """Read the AWS quotas GCO uses, and request increases."""


def _print_instance_quotas(rows: Sequence[QuotaRow]) -> None:
    print("\n  EC2 instance quotas, in vCPUs")
    table = [
        [
            row.region,
            row.alias,
            format_number(row.value),
            format_number(row.default_value),
            format_number(row.in_use),
            _open_request_cell(row),
            row.quota_name + ("" if row.adjustable else " (not adjustable)"),
        ]
        for row in rows
    ]
    headers = ["REGION", "ALIAS", "VALUE", "AWS DEFAULT", "IN USE", "OPEN REQUEST", "QUOTA"]
    for line in _table_lines(headers, table, numeric=(2, 3, 4)):
        print(line)


def _print_bedrock_quotas(rows: Sequence[QuotaRow]) -> None:
    print("\n  Bedrock tokens-per-minute quotas, for the models GCO's features call")
    table = [
        [
            row.region,
            row.alias + ("" if row.adjustable else " (not adjustable)"),
            format_number(row.value),
            format_number(row.default_value),
            _open_request_cell(row),
            ", ".join(row.used_by),
        ]
        for row in rows
    ]
    headers = ["REGION", "MODEL", "VALUE", "AWS DEFAULT", "OPEN REQUEST", "USED BY"]
    for line in _table_lines(headers, table, numeric=(2, 3)):
        print(line)


@quotas.command("list")
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    callback=_region_names,
    help=(
        "Region to read (repeatable). Default: the EC2 quotas in each regional Region "
        "cdk.json deploys, and each Bedrock quota in the Region GCO calls the model from"
    ),
)
@click.option(
    "--service",
    type=click.Choice(["all", EC2, BEDROCK]),
    default="all",
    show_default=True,
    help="Read only the EC2 quotas or only the Bedrock ones",
)
@pass_config
def quotas_list(config: Any, regions: tuple[str, ...], service: str) -> None:
    """Show the EC2 and Bedrock quotas GCO uses.

    It shows each quota's value in each Region, AWS's default, and any
    increase request AWS has not decided yet. EC2: the On-Demand and Spot
    vCPU quotas of the instance classes GCO's NodePools launch (P, G and VT,
    Trn, Inf, Standard). A Region's running instances of a class cannot use
    more vCPUs than its quota, so a NodePool stops launching there. Bedrock:
    the tokens-per-minute quota of each model GCO's features call by default
    (cdk.json context.bedrock), which counts the calls made from its Region.

    Pass an ALIAS (EC2) or MODEL (Bedrock) to 'gco quotas request' to raise
    it. IN USE is the vCPUs in use at CloudWatch's latest datapoint of the
    last hour.

    \b
    Examples:
        gco quotas list
        gco quotas list -r us-east-1 -r us-west-2
        gco quotas list --service bedrock
        gco --output json quotas list
    """
    formatter = get_output_formatter(config)
    reader = _quota_service()
    reads: list[_Read] = []
    if service != BEDROCK:
        for region in regions or _deployment_regions(config):
            reads.append((region, EC2, partial(reader.instance_quotas, region)))
    if service != EC2:
        uses = configured_bedrock_uses(config.default_region)
        for region, models in bedrock_models_by_region(uses, regions or None).items():
            reads.append((region, BEDROCK, partial(reader.bedrock_quotas, region, models)))
    rows, errors = _gather(reads)
    if config.output_format != "table":
        formatter.print({"quotas": [row.to_dict() for row in rows], "errors": errors})
    else:
        found = [row for row in rows if row.error is None]
        instance_rows = [row for row in found if row.service_code == EC2]
        bedrock_rows = [row for row in found if row.service_code == BEDROCK]
        if instance_rows:
            _print_instance_quotas(instance_rows)
        if bedrock_rows:
            _print_bedrock_quotas(bedrock_rows)
        print()
    for error in errors:
        formatter.print_warning(
            f"Could not read the {error['service_code']} quotas in {error['region']}: "
            f"{error['error']}"
        )
    for row in rows:
        if row.error is not None:
            formatter.print_warning(f"{row.alias} in {row.region}: {row.error}")
    if errors and len(errors) == len(reads):
        raise GCOError("Could not read the quotas in any Region")
    formatter.print_info("Raise one with: gco quotas request <ALIAS or MODEL> --value N -r REGION")


#: How a request's outcome reads in the table.
_OUTCOME_LABELS = {
    "ready": "will request",
    "submitted": "requested",
    "already-sufficient": "already enough",
    "open-request": "request open",
    "not-adjustable": "not adjustable",
    "not-found": "not found",
    "failed": "failed",
}


def _request_lines(requests: Sequence[QuotaRequest], *, dry_run: bool) -> list[str]:
    """The table of a plan or its results, then what each Region's request needs said."""
    table = []
    for request in requests:
        outcome = _OUTCOME_LABELS.get(request.outcome, request.outcome)
        if dry_run and request.outcome == "ready":
            outcome = "would request"
        if request.status:
            outcome += f" ({request.status})"
        table.append(
            [
                request.region,
                request.quota_name or request.quota_code,
                format_number(request.current_value),
                format_number(request.desired_value),
                request.unit,
                outcome,
            ]
        )
    headers = ["REGION", "QUOTA", "CURRENT", "REQUESTED", "UNIT", "RESULT"]
    lines = ["", *_table_lines(headers, table, numeric=(2, 3)), ""]
    for request in requests:
        if request.message:
            lines.append(f"  {request.region}: {request.message}")
        if request.outcome == "submitted":
            case = f", Support case {request.case_id}" if request.case_id else ""
            lines.append(f"  {request.region}: request {request.request_id}{case}")
    return lines


def _room_for(
    reader: QuotaService, instance_type: str, instances: int, regions: Sequence[str]
) -> float:
    """The vCPUs ``instances`` of ``instance_type`` use at once."""
    try:
        vcpus = reader.instance_vcpus(instance_type, regions)
    except (BotoCoreError, ClientError, QuotaError) as exc:
        raise GCOError(
            f"Could not read the vCPUs of {instance_type}: {describe_error(exc)}"
        ) from exc
    desired = float(vcpus * instances)
    if desired > MAX_DESIRED_VALUE:
        raise GCOUsageError(f"{instances} x {vcpus} vCPUs is more than Service Quotas accepts")
    return desired


@quotas.command("request")
@click.argument("quota", required=False)
@click.option(
    "--value",
    type=click.FloatRange(min=0, min_open=True, max=MAX_DESIRED_VALUE),
    help="The quota's new value: vCPUs for an EC2 quota, tokens per minute for a Bedrock model",
)
@click.option(
    "--instance-type",
    "-i",
    help="Raise the EC2 quota this instance type's vCPUs count against (p5.48xlarge, or p5)",
)
@click.option(
    "--instances",
    type=click.IntRange(min=1),
    help="With --instance-type: room to run this many at once (this many times its vCPUs)",
)
@click.option("--spot", is_flag=True, help="With --instance-type: its Spot quota, not On-Demand")
@click.option(
    "--service-code",
    help="Service Quotas service code (ec2, bedrock, eks, ...) when QUOTA is a quota code",
)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    callback=_region_names,
    help=(
        "Region to request in (repeatable). Default: each regional Region cdk.json "
        "deploys; for a Bedrock model, each Region GCO calls it from"
    ),
)
@click.option("--dry-run", is_flag=True, help="Show what each Region would get; request nothing")
@click.option("--yes", "-y", is_flag=True, help=_CONFIRMATION_HELP)
@pass_config
def quotas_request(
    config: Any,
    quota: str | None,
    value: float | None,
    instance_type: str | None,
    instances: int | None,
    spot: bool,
    service_code: str | None,
    regions: tuple[str, ...],
    dry_run: bool,
    yes: bool,
) -> None:
    """Ask AWS to raise an EC2 or Bedrock quota.

    QUOTA is an EC2 alias from 'gco quotas list' (p, p-spot, g, g-spot, trn,
    trn-spot, inf, inf-spot, standard, standard-spot), a Bedrock model or
    inference profile id (us.amazon.nova-pro-v1:0), or a quota code
    with --service-code (find one with 'gco quotas search'). --instance-type
    names an EC2 quota by instance type instead.

    The value is the quota's new total. A Region where the quota is already
    that high, or where AWS has not decided an earlier request, gets no new
    request. The command shows what it will request and asks first. AWS
    decides each request and may open a Support case for it; an approved
    increase cannot be lowered through Service Quotas. Follow the requests
    with 'gco quotas history'.

    \b
    Examples:
        gco quotas request g --value 1024
        gco quotas request -i p5.48xlarge --instances 2 -r us-east-1 --dry-run
        gco quotas request -i g6e.12xlarge --spot --value 512 -y
        gco quotas request us.amazon.nova-pro-v1:0 --value 4000000 -r us-east-1
        gco quotas request L-0263D0A3 --service-code ec2 --value 20 -r us-east-1
    """
    formatter = get_output_formatter(config)
    if instance_type:
        from ..capacity.blocks import normalize_instance_type

        instance_type = normalize_instance_type(instance_type)[0].strip().lower()
    # The new value, or the instance type and count to make room for.
    wanted: float | tuple[str, int]
    if instances is None:
        if value is None:
            raise GCOUsageError("Pass the quota's new value with --value (or --instances)")
        wanted = value
    elif value is not None:
        raise GCOUsageError("Pass --value or --instances, not both")
    elif not instance_type:
        raise GCOUsageError("--instances goes with --instance-type")
    else:
        wanted = (instance_type, instances)
    try:
        target = resolve_target(
            quota, service_code=service_code, instance_type=instance_type, spot=spot
        )
    except QuotaError as exc:
        raise GCOUsageError(str(exc)) from exc
    if not (yes or dry_run) and not _stdin_is_interactive():
        raise GCOUsageError(
            "Requesting a quota increase changes the account and stdin is not a terminal, "
            "so it cannot be confirmed; pass --yes to confirm it, or --dry-run to check it first"
        )
    reader = _quota_service()
    request_regions = list(regions) or _request_regions(config, target)
    if isinstance(wanted, tuple):
        desired = _room_for(reader, *wanted, request_regions)
    else:
        desired = float(wanted)
    plan = reader.plan_increase(target, desired, request_regions)
    ready = [request for request in plan if request.outcome == "ready"]
    if ready and not dry_run:
        if not yes:
            show = print if config.output_format == "table" else interactive_echo
            for line in _request_lines(plan, dry_run=False):
                show(line)
            unit = f" {ready[0].unit}" if ready[0].unit else ""
            confirm(
                f"Request {format_number(desired)}{unit} for {ready[0].quota_name} in "
                f"{', '.join(request.region for request in ready)}?",
                abort=True,
            )
        for request in ready:
            reader.submit(request)
    if config.output_format != "table":
        formatter.print({"dry_run": dry_run, "requests": [request.to_dict() for request in plan]})
    else:
        for line in _request_lines(plan, dry_run=dry_run):
            print(line)
    unsettled = [request for request in plan if request.outcome not in SETTLED_OUTCOMES]
    if unsettled:
        named = ", ".join(request.region for request in unsettled)
        raise GCOError(f"Could not request the increase in {named}; see why above")
    if dry_run:
        formatter.print_info("Dry run: nothing was requested")
    elif ready:
        followed = " ".join(f"-r {request.region}" for request in ready)
        formatter.print_info(f"Follow the requests with: gco quotas history {followed}")


@quotas.command("history")
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    callback=_region_names,
    help="Region to read (repeatable). Default: the Regions 'gco quotas list' reads",
)
@click.option("--open", "open_only", is_flag=True, help="Only the requests AWS has not decided yet")
@click.option(
    "--status",
    "statuses",
    multiple=True,
    type=click.Choice(REQUEST_STATUSES, case_sensitive=False),
    help="Only the requests in this status (repeatable)",
)
@click.option("--service-code", help="Only one service's requests (ec2, bedrock, ...)")
@pass_config
def quotas_history(
    config: Any,
    regions: tuple[str, ...],
    open_only: bool,
    statuses: tuple[str, ...],
    service_code: str | None,
) -> None:
    """Show the account's quota increase requests.

    The newest come first. PENDING and CASE_OPENED requests are still open;
    CASE_OPENED means AWS opened a Support case for the request, and CASE is
    its id in the AWS Support Center. APPROVED requests have raised the
    quota.

    \b
    Examples:
        gco quotas history
        gco quotas history --open
        gco quotas history -r us-east-1 --service-code bedrock
        gco quotas history --status DENIED --status NOT_APPROVED
    """
    formatter = get_output_formatter(config)
    reader = _quota_service()
    wanted = [*statuses, *(OPEN_STATUSES if open_only else ())]
    read_regions = list(regions) or list(
        dict.fromkeys([*_deployment_regions(config), *_bedrock_regions(config)])
    )

    def read(region: str) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
        try:
            return reader.history(region, service_code=service_code, statuses=wanted), None
        except (BotoCoreError, ClientError) as exc:
            return [], {"region": region, "error": describe_error(exc)}

    outcomes = each_at_once(read_regions, read)
    found = [request for requests, _ in outcomes for request in requests]
    found.sort(key=lambda request: _sort_time(request["created"]), reverse=True)
    errors = [error for _, error in outcomes if error is not None]
    if config.output_format != "table":
        formatter.print({"requests": found, "errors": errors})
    elif found:
        table = [
            [
                _when(request["created"]),
                request["region"],
                str(request["quota_name"] or request["quota_code"]),
                format_number(request["desired_value"]),
                str(request["status"]),
                str(request["case_id"] or "-"),
                str(request["request_id"]),
            ]
            for request in found
        ]
        headers = ["CREATED", "REGION", "QUOTA", "REQUESTED", "STATUS", "CASE", "REQUEST ID"]
        print()
        for line in _table_lines(headers, table, numeric=(3,)):
            print(line)
        print()
    for error in errors:
        formatter.print_warning(
            f"Could not read the requests in {error['region']}: {error['error']}"
        )
    if errors and len(errors) == len(read_regions):
        raise GCOError("Could not read the requests in any Region")
    if not found:
        formatter.print_info(f"No quota increase requests in {', '.join(read_regions)}")


@quotas.command("search")
@click.argument("service_code")
@click.argument("text")
@click.option(
    "--region",
    "-r",
    callback=_region_names,
    help="Region to search. Default: the CLI's default Region",
)
@pass_config
def quotas_search(config: Any, service_code: str, text: str, region: str | None) -> None:
    """Find a service's quotas by name.

    It lists the quotas whose name contains TEXT (ignoring case), with their
    codes and values. SERVICE_CODE is the service's Service Quotas code (ec2,
    bedrock, eks, elasticfilesystem, ...). Pass a code it finds to 'gco
    quotas request' with --service-code.

    \b
    Examples:
        gco quotas search ec2 "elastic ip" -r us-east-1
        gco quotas search bedrock "kimi k3"
        gco quotas search eks "nodes"
    """
    formatter = get_output_formatter(config)
    search_region = region or config.default_region
    try:
        rows = _quota_service().search(service_code, text, search_region)
    except (BotoCoreError, ClientError) as exc:
        raise GCOError(
            f"Could not list the {service_code} quotas in {search_region}: {describe_error(exc)}"
        ) from exc
    if config.output_format != "table":
        formatter.print({"quotas": [row.to_dict() for row in rows]})
        return
    if not rows:
        formatter.print_info(f"No {service_code} quota in {search_region} has {text!r} in its name")
        return
    table = [
        [
            row.quota_code,
            format_number(row.value),
            format_number(row.default_value),
            "yes" if row.adjustable else "no",
            row.quota_name,
        ]
        for row in rows
    ]
    print()
    for line in _table_lines(
        ["CODE", "VALUE", "AWS DEFAULT", "ADJUSTABLE", "QUOTA"], table, numeric=(1, 2)
    ):
        print(line)
    print()
    formatter.print_info(
        f"Raise one with: gco quotas request <CODE> --service-code {service_code} "
        f"--value N -r {search_region}"
    )
