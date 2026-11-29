"""GCO cluster observability command group.

Provides the ``gco monitoring`` sub-commands:

* ``enable`` / ``disable`` / ``status`` — flip the
  ``cluster_observability.enabled`` toggle in ``cdk.json`` (on by default).
* ``open`` — ``kubectl port-forward`` to Grafana / Prometheus / Alertmanager
  over the PRIVATE EKS API endpoint. Because the endpoint is private by
  default, ``open`` detects that posture and can tunnel to the API through an
  SSM-managed instance (``--via-ssm``) so the forward works from a laptop.
* ``users`` — manage Grafana users via the admin HTTP API (see
  :mod:`cli.monitoring_user_mgmt`; wired in a follow-up command module).

The Click wiring mirrors ``analytics_cmd.py``. In-cluster access always goes
through the private API endpoint — there is no public Grafana ingress.
"""

from __future__ import annotations

import socket
import sys
from typing import Any

import click
import requests

from .. import cluster_ui
from ..config import GCOConfig
from ..output import confirm, emit_structured_document, get_output_formatter

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

# kube-prometheus-stack + OpenCost service names (release name = chart key)
# and their service ports, plus a sensible default local port for each.
# OpenCost's UI container listens on 9090 in-cluster; its local default is
# 9091 so `gco monitoring open --service opencost` can run alongside a
# Prometheus forward on 9090 without a port clash.
_SERVICES: dict[str, dict[str, Any]] = {
    "grafana": {
        "target": "svc/kube-prometheus-stack-grafana",
        "remote_port": 80,
        "default_local_port": 3000,
    },
    "prometheus": {
        "target": "svc/kube-prometheus-stack-prometheus",
        "remote_port": 9090,
        "default_local_port": 9090,
    },
    "alertmanager": {
        "target": "svc/kube-prometheus-stack-alertmanager",
        "remote_port": 9093,
        "default_local_port": 9093,
    },
    "opencost": {
        "target": "svc/opencost",
        "remote_port": 9090,
        "default_local_port": 9091,
    },
    "opencost-api": {
        "target": "svc/opencost",
        "remote_port": 9003,
        "default_local_port": 9003,
    },
    # MLflow tracking server (fullnameOverride keeps the bare release
    # name). The official chart exposes the server 1:1 — Service port 5000
    # to container port 5000 — and 5000 is also MLflow's canonical local
    # port, so it runs alongside the Grafana (3000) and Prometheus (9090)
    # forwards.
    "mlflow": {
        "target": "svc/mlflow",
        "remote_port": 5000,
        "default_local_port": 5000,
    },
}

_MONITORING_NAMESPACE = "monitoring"
_GRAFANA_SECRET = "kube-prometheus-stack-grafana"  # nosec B105  # Kubernetes Secret name, not its contents

# Default self-terminate backstop for an `--via-ssm auto` bastion.
# Mirrors cli.ephemeral_bastion.DEFAULT_TTL_MINUTES (kept literal to avoid an
# import at module load; the ephemeral_bastion module validates the range).
_DEFAULT_BASTION_TTL_MINUTES = 120


@click.group()
@pass_config
def monitoring(config: Any) -> None:
    """Manage in-cluster observability (Prometheus + Grafana + Alertmanager)."""


# ---------------------------------------------------------------------------
# Toggle commands — status / enable / disable
# ---------------------------------------------------------------------------


@monitoring.command("status")
@pass_config
def monitoring_status(config: Any) -> None:
    """Show the current cluster observability toggle state from cdk.json."""
    from ..stacks import get_cluster_observability_config

    formatter = get_output_formatter(config)
    try:
        current = get_cluster_observability_config()
        formatter.print_info("Cluster observability config:")
        formatter.print(current)
    except Exception as exc:  # surface every loader error
        formatter.print_error(f"Failed to read cluster observability config: {exc}")
        sys.exit(1)


@monitoring.command("enable")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation.")
@pass_config
def monitoring_enable(config: Any, yes: bool) -> None:
    """Enable cluster observability in cdk.json (installs kube-prometheus-stack).

    Observability is on by default; use this to re-enable after a
    ``gco monitoring disable``. Prints the follow-up deploy command — does not
    deploy automatically.
    """
    from ..stacks import update_cluster_observability_config

    formatter = get_output_formatter(config)
    if not yes:
        formatter.print_info(
            "Cluster observability (kube-prometheus-stack) will be enabled on every region."
        )
        confirm("\nEnable cluster observability?", abort=True)

    try:
        update_cluster_observability_config({"enabled": True})
        formatter.print_success("Cluster observability enabled in cdk.json")
        formatter.print_info(
            f"Run `gco stacks deploy {config.project_name}-<region>` (or deploy-all) to apply"
        )
    except Exception as exc:  # user-facing error from file I/O
        formatter.print_error(f"Failed to enable cluster observability: {exc}")
        sys.exit(1)


@monitoring.command("disable")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation.")
@pass_config
def monitoring_disable(config: Any, yes: bool) -> None:
    """Disable cluster observability in cdk.json.

    Flips ``cluster_observability.enabled`` to ``false``; the grafana /
    prometheus / alertmanager sub-blocks (sizes, retention, rotation schedule)
    are left untouched so preferences survive a disable/enable cycle. The
    in-cluster stack is removed on the next deploy.
    """
    from ..stacks import update_cluster_observability_config

    formatter = get_output_formatter(config)
    if not yes:
        formatter.print_warning("This will disable cluster observability.")
        formatter.print_warning(
            "Prometheus/Grafana/Alertmanager and their EBS volumes are removed on next deploy."
        )
        confirm("Are you sure?", abort=True)

    try:
        update_cluster_observability_config({"enabled": False})
        formatter.print_success("Cluster observability disabled in cdk.json")
        formatter.print_info(
            f"Run `gco stacks deploy {config.project_name}-<region>` (or deploy-all) to apply"
        )
    except Exception as exc:  # user-facing error from file I/O
        formatter.print_error(f"Failed to disable cluster observability: {exc}")
        sys.exit(1)


# ---------------------------------------------------------------------------
# open — port-forward (private endpoint aware)
# ---------------------------------------------------------------------------


@monitoring.command("open")
@click.option(
    "--service",
    type=click.Choice(sorted(_SERVICES)),
    default="grafana",
    show_default=True,
    help="Which component to port-forward.",
)
@click.option("--region", help=cluster_ui._REGION_HELP)
@click.option("--local-port", type=int, help="Local port to bind (defaults per-service).")
@click.option(
    "--via-ssm",
    "via_ssm",
    metavar="INSTANCE_ID|auto",
    help=(
        "Tunnel to the private API endpoint through an SSM-managed instance "
        "(requires the Session Manager plugin). "
        "Pass an instance id to use an existing one, or 'auto' to provision a "
        "self-terminating ephemeral bastion and tear it down when the forward stops. "
        "Used whenever private endpoint access is on, PUBLIC_AND_PRIVATE included."
    ),
)
@click.option(
    "--bastion-ttl-minutes",
    type=int,
    default=_DEFAULT_BASTION_TTL_MINUTES,
    show_default=True,
    help="Self-terminate backstop (minutes) for an `--via-ssm auto` bastion.",
)
@click.option(
    "--yes",
    "-y",
    "assume_yes",
    is_flag=True,
    help="Skip the confirmation prompt when provisioning an `--via-ssm auto` bastion.",
)
@pass_config
def monitoring_open(
    config: Any,
    service: str,
    region: str | None,
    local_port: int | None,
    via_ssm: str | None,
    bastion_ttl_minutes: int,
    assume_yes: bool,
) -> None:
    """Port-forward to a monitoring component over the private EKS endpoint.

    Runs in the foreground; press Ctrl-C to stop. On a private-endpoint cluster
    (the default) pass ``--via-ssm <instance-id>`` to tunnel through an existing
    SSM-managed instance, or ``--via-ssm auto`` to have the CLI provision a
    minimal, self-terminating ephemeral bastion for the session and tear it down
    on exit. ``--via-ssm`` is honored on a PUBLIC_AND_PRIVATE cluster too. The
    local URL is printed once kubectl's listener is up, not before.
    """
    from ..cluster_tunnel import open_api_server_tunnel, resolve_region
    from ..kubectl_helpers import build_port_forward_command, update_kubeconfig

    formatter = get_output_formatter(config)
    svc = _SERVICES[service]
    target_region = resolve_region(config, region)
    cluster = f"{config.project_name}-{target_region}"
    bind_port = local_port or svc["default_local_port"]

    try:
        context = update_kubeconfig(cluster, target_region)
    except (RuntimeError, ValueError) as exc:
        formatter.print_error(str(exc))
        sys.exit(1)

    # The shared context manager detects the endpoint posture, optionally
    # provisions an ephemeral bastion (`--via-ssm auto`), opens the SSM tunnel,
    # and guarantees teardown of both the tunnel and any bastion on exit.
    try:
        with open_api_server_tunnel(
            formatter,
            cluster=cluster,
            region=target_region,
            via_ssm=via_ssm,
            bastion_ttl_minutes=bastion_ttl_minutes,
            assume_yes=assume_yes,
        ) as session:
            cmd = build_port_forward_command(
                _MONITORING_NAMESPACE,
                svc["target"],
                bind_port,
                svc["remote_port"],
                server=session.server,
                tls_server_name=session.tls_server_name,
                context=context,
            )
            url = f"http://localhost:{bind_port}"
            formatter.print_info(
                f"Starting kubectl port-forward for {service} on localhost:{bind_port}..."
            )

            def _announce() -> None:
                formatter.print_success(f"Forwarding {service} → {url} (Ctrl-C to stop)")
                if service == "grafana":
                    formatter.print_info(
                        "Log in with the Grafana admin credential from the "
                        f"{_GRAFANA_SECRET} Secret (monitoring namespace)."
                    )

            try:
                cluster_ui.exec_port_forward(cmd, bind_port, on_ready=_announce)
            except KeyboardInterrupt:  # pragma: no cover - interactive Ctrl-C
                return
    except (RuntimeError, ValueError) as exc:
        formatter.print_error(str(exc))
        sys.exit(1)


# ---------------------------------------------------------------------------
# users subgroup — Grafana native users over the admin HTTP API
# ---------------------------------------------------------------------------


def _grafana_conn_options(func: Any) -> Any:
    """Shared --grafana-url / --admin-user / --admin-password options, plus the
    --region / --via-ssm / --bastion-ttl-minutes the Secret read uses."""
    from ..monitoring_user_mgmt import DEFAULT_GRAFANA_URL

    func = click.option(
        "--bastion-ttl-minutes",
        type=int,
        default=_DEFAULT_BASTION_TTL_MINUTES,
        show_default=True,
        help="Self-terminate backstop (minutes) for an `--via-ssm auto` bastion.",
    )(func)
    func = click.option(
        "--via-ssm",
        "via_ssm",
        metavar="INSTANCE_ID|auto",
        help=(
            "Read the Grafana Secret through an SSM tunnel to the private API endpoint "
            "(an instance id, or 'auto' for a self-terminating ephemeral bastion), on a "
            "local port of its own (requires the Session Manager plugin). Not needed "
            "with --admin-password."
        ),
    )(func)
    func = click.option("--region", "-r", help=cluster_ui._REGION_HELP)(func)
    func = click.option(
        "--grafana-url",
        default=DEFAULT_GRAFANA_URL,
        show_default=True,
        help="Grafana base URL (reachable via `gco monitoring open`).",
    )(func)
    func = click.option(
        "--admin-user",
        help="Grafana admin username (default: read from the Grafana Secret).",
    )(func)
    func = click.option(
        "--admin-password",
        envvar="GCO_GRAFANA_ADMIN_PASSWORD",
        help=(
            "Grafana admin password (also $GCO_GRAFANA_ADMIN_PASSWORD; "
            "default: read from the Grafana Secret)."
        ),
    )(func)
    return func


class _ProgressToStderr:
    """The tunnel's progress messages on stderr: these commands' stdout is their result."""

    def __init__(self, formatter: Any) -> None:
        self._formatter = formatter

    def __getattr__(self, name: str) -> Any:
        return getattr(self._formatter, name)

    @staticmethod
    def print_info(message: str) -> None:
        click.echo(f"ℹ {message}", err=True)

    @staticmethod
    def print_success(message: str) -> None:
        click.echo(f"✓ {message}", err=True)


def _free_local_port() -> int:
    """A free loopback port for the Secret read's own SSM tunnel.

    The Grafana calls go through a running ``gco monitoring open``, whose SSM
    tunnel holds the default API port.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _resolve_grafana_auth(
    config: Any,
    formatter: Any,
    admin_user: str | None,
    admin_password: str | None,
    *,
    region: str | None,
    via_ssm: str | None,
    bastion_ttl_minutes: int,
    assume_yes: bool,
) -> tuple[str, str]:
    """Return ``(user, password)`` from the flags, else from the Grafana Secret.

    The Secret is read the way ``gco gitops password`` reads Argo CD's: on the
    region's cluster, through its kubeconfig context, over the route
    :func:`cli.cluster_tunnel.open_api_server_tunnel` picks for ``--via-ssm``.
    """
    if admin_password:
        return (admin_user or "admin", admin_password)
    from ..cluster_tunnel import open_api_server_tunnel, resolve_region
    from ..kubectl_helpers import update_kubeconfig
    from ..monitoring_user_mgmt import read_grafana_admin_credentials

    target_region = resolve_region(config, region)
    cluster = f"{config.project_name}-{target_region}"
    context = update_kubeconfig(cluster, target_region)
    with open_api_server_tunnel(
        _ProgressToStderr(formatter),
        cluster=cluster,
        region=target_region,
        via_ssm=via_ssm,
        local_port=_free_local_port(),
        bastion_ttl_minutes=bastion_ttl_minutes,
        assume_yes=assume_yes,
    ) as session:
        return read_grafana_admin_credentials(
            server=session.server, tls_server_name=session.tls_server_name, context=context
        )


#: ``--yes`` for the users commands without a confirmation of their own.
_BASTION_YES_OPTION = click.option(
    "--yes",
    "-y",
    "assume_yes",
    is_flag=True,
    help="Skip the confirmation prompt when provisioning an `--via-ssm auto` bastion.",
)


@monitoring.group("users")
@pass_config
def users_cmd(config: Any) -> None:
    """Manage Grafana users via the admin API (over `gco monitoring open`)."""


@users_cmd.command("add")
@click.option("--username", required=True, help="Grafana login for the new user.")
@click.option("--email", help="Email address for the new user (optional).")
@click.option(
    "--password",
    envvar="GCO_GRAFANA_USER_PASSWORD",
    help=(
        "Set this password (also read from $GCO_GRAFANA_USER_PASSWORD, which keeps "
        "it off the command line). Mutually exclusive with --generate-password."
    ),
)
@click.option(
    "--generate-password",
    is_flag=True,
    help="Generate a strong random password and print it once.",
)
@_grafana_conn_options
@_BASTION_YES_OPTION
@pass_config
def users_add(
    config: Any,
    username: str,
    email: str | None,
    password: str | None,
    generate_password: bool,
    grafana_url: str,
    admin_user: str | None,
    admin_password: str | None,
    region: str | None,
    via_ssm: str | None,
    bastion_ttl_minutes: int,
    assume_yes: bool,
) -> None:
    """Create a Grafana user via the admin HTTP API."""
    from ..monitoring_user_mgmt import create_user
    from ..monitoring_user_mgmt import generate_password as _gen

    formatter = get_output_formatter(config)
    if password and generate_password:
        formatter.print_error("--password and --generate-password are mutually exclusive")
        sys.exit(1)
    if not password and not generate_password:
        formatter.print_error(
            "Pass --password (or set $GCO_GRAFANA_USER_PASSWORD) or --generate-password"
        )
        sys.exit(1)

    final_password = password or _gen()
    try:
        auth = _resolve_grafana_auth(
            config,
            formatter,
            admin_user,
            admin_password,
            region=region,
            via_ssm=via_ssm,
            bastion_ttl_minutes=bastion_ttl_minutes,
            assume_yes=assume_yes,
        )
        user_id = create_user(
            grafana_url, auth, login=username, password=final_password, email=email
        )
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        formatter.print_error(f"Failed to create Grafana user {username!r}: {exc}")
        sys.exit(1)

    if config.output_format == "table":
        formatter.print_success(f"Created Grafana user {username!r} (id={user_id})")
        if generate_password:
            formatter.print_info(f"Generated password (printed exactly once): {final_password}")
    else:
        result: dict[str, Any] = {
            "created": True,
            "username": username,
            "user_id": user_id,
            "email": email,
            "password_state": "set",  # nosec B105  # state label, not a credential
            "password_generated": generate_password,
            "password_source": "generated" if generate_password else "provided",
        }
        if generate_password:
            result["password"] = final_password
        formatter.print(result)


@users_cmd.command("list")
@click.option("--as-json", "as_json", is_flag=True, help="Emit JSON instead of a table.")
@_grafana_conn_options
@_BASTION_YES_OPTION
@pass_config
def users_list(
    config: Any,
    as_json: bool,
    grafana_url: str,
    admin_user: str | None,
    admin_password: str | None,
    region: str | None,
    via_ssm: str | None,
    bastion_ttl_minutes: int,
    assume_yes: bool,
) -> None:
    """List Grafana organisation users."""
    from ..monitoring_user_mgmt import list_users

    formatter = get_output_formatter(config)
    try:
        auth = _resolve_grafana_auth(
            config,
            formatter,
            admin_user,
            admin_password,
            region=region,
            via_ssm=via_ssm,
            bastion_ttl_minutes=bastion_ttl_minutes,
            assume_yes=assume_yes,
        )
        users = list_users(grafana_url, auth)
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        formatter.print_error(f"Failed to list Grafana users: {exc}")
        sys.exit(1)

    if as_json:
        import json

        emit_structured_document(
            users,
            output_format="json",
            rendered=json.dumps(users, indent=2),
        )
        return
    formatter.print(users)


@users_cmd.command("remove")
@click.option("--username", required=True, help="Grafana login/email to remove.")
@click.option(
    "--yes",
    is_flag=True,
    help="Skip the confirmation prompt and the `--via-ssm auto` bastion prompt.",
)
@_grafana_conn_options
@pass_config
def users_remove(
    config: Any,
    username: str,
    yes: bool,
    grafana_url: str,
    admin_user: str | None,
    admin_password: str | None,
    region: str | None,
    via_ssm: str | None,
    bastion_ttl_minutes: int,
) -> None:
    """Delete a Grafana user by login or email."""
    from ..monitoring_user_mgmt import delete_user, lookup_user_id

    formatter = get_output_formatter(config)
    if not yes:
        confirm(f"Delete Grafana user '{username}'?", abort=True)

    try:
        auth = _resolve_grafana_auth(
            config,
            formatter,
            admin_user,
            admin_password,
            region=region,
            via_ssm=via_ssm,
            bastion_ttl_minutes=bastion_ttl_minutes,
            assume_yes=yes,
        )
        user_id = lookup_user_id(grafana_url, auth, username)
        delete_user(grafana_url, auth, user_id)
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        formatter.print_error(f"Failed to remove Grafana user {username!r}: {exc}")
        sys.exit(1)

    formatter.print_success(f"Deleted Grafana user {username!r}")
