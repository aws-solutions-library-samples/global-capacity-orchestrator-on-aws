"""GCO WorkSpaces command group — allowlisted Amazon WorkSpaces Applications fleets.

Provides the ``gco workspaces`` sub-commands, both run with the caller's own
AWS credentials against fleets listed in a local allowlist file
(``--config`` or ``GCO_WORKSPACES_APPLICATIONS_CONFIG``):

* ``capacity`` — each fleet's state, type, instance type and available
  instances or session slots, read-only (``DescribeFleets``,
  ``ListAssociatedStacks``). Unknown is shown as unknown, never as zero, and
  no row is a reservation.
* ``connect`` — a short-lived streaming URL (``CreateStreamingURL``) on one
  allowlisted fleet for the user ID derived from the caller's STS identity.
  The URL is printed on stdout and never logged; issuing it reserves nothing.

GCO manages no fleet, and this group is the only importer of
``cli/workspaces_applications.py`` (ADR 0007, docs/WORKSPACES_APPLICATIONS.md).
"""

from __future__ import annotations

from typing import Any

import click

from ..config import GCOConfig
from ..errors import GCOError
from ..output import get_output_formatter

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

_CONFIG_HELP = (
    "JSON allowlist of fleets (default: the file GCO_WORKSPACES_APPLICATIONS_CONFIG names)"
)


def _client_factory(service: str, region: str) -> Any:
    import boto3

    return boto3.client(service, region_name=region)


@click.group()
@pass_config
def workspaces(config: Any) -> None:
    """Amazon WorkSpaces Applications fleets you allowlist: capacity and streaming URLs."""


@workspaces.command("capacity")
@click.option("--config", "config_path", help=_CONFIG_HELP)
@click.option("--region", "-r", help="Only fleets in this Region")
@click.option("--application", "-a", help="Only fleets serving this application")
@pass_config
def workspaces_capacity(
    config: Any, config_path: str | None, region: str | None, application: str | None
) -> None:
    """Read the allowlisted fleets' capacity (read-only, nothing reserved).

    ALWAYS_ON available instances are the service-reported idle count,
    which can trail a newly started session and overstate idle capacity;
    ON_DEMAND capacity starts on connect and is not running compute at read
    time; ELASTIC fleets have no instance pool to count.

    \b
    Examples:
        gco workspaces capacity --config fleets.json
        gco -o json workspaces capacity -r us-east-1 -a cad
    """
    from .. import workspaces_applications as wsa

    formatter = get_output_formatter(config)
    try:
        allowlist = wsa.load_config(config_path)
        entries = wsa.select_fleets(allowlist, region=region, application=application)
        if not entries:
            raise wsa.WorkspacesApplicationsError("no allowlisted fleet matches those filters")
        report = wsa.read_capacity(allowlist, entries, _client_factory)
    except wsa.WorkspacesApplicationsError as exc:
        raise GCOError(f"WorkSpaces Applications capacity: {exc}") from exc
    if config.output_format != "table":
        formatter.print(report)
        return
    print(wsa.render_table(report))


@workspaces.command("connect")
@click.option("--config", "config_path", help=_CONFIG_HELP)
@click.option("--fleet", "-f", required=True, help="Allowlisted fleet name")
@click.option("--stack", "-s", help="Stack, when the fleet is allowlisted with more than one")
@click.option("--region", "-r", help="Region, when the fleet name is allowlisted in more than one")
@pass_config
def workspaces_connect(
    config: Any, config_path: str | None, fleet: str, stack: str | None, region: str | None
) -> None:
    """Issue a short-lived streaming URL on one allowlisted fleet for yourself.

    The user ID is derived from your STS identity (session name or IAM user
    name), never from a flag; IAM cannot restrict the user ID, so anyone
    allowed CreateStreamingURL can request any user through the AWS API
    directly. The fleet must be RUNNING and the stack
    associated with it. The URL is printed on stdout only; it reserves no
    capacity, and if the fleet refuses, no other fleet is tried.

    \b
    Examples:
        gco workspaces connect --config fleets.json --fleet cad-always-on
    """
    from .. import workspaces_applications as wsa

    formatter = get_output_formatter(config)
    try:
        allowlist = wsa.load_config(config_path)
        entries = wsa.select_fleets(allowlist, region=region, fleet=fleet, stack=stack)
        if len(entries) != 1:
            raise wsa.WorkspacesApplicationsError(
                f"fleet {fleet} is not allowlisted"
                if not entries
                else f"fleet {fleet} is allowlisted {len(entries)} times; pass --stack and --region"
            )
        result = wsa.connect(allowlist, entries[0], _client_factory)
    except wsa.WorkspacesApplicationsError as exc:
        raise GCOError(f"WorkSpaces Applications connect: {exc}") from exc
    if config.output_format != "table":
        formatter.print(result)
        return
    print(wsa.render_connect(result))
