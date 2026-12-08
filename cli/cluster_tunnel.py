"""Shared helpers for reaching a cluster's (possibly private) EKS API endpoint.

GCO clusters default to a PRIVATE EKS API endpoint, so ``kubectl`` cannot reach
the API server from outside the VPC. Two CLI commands need the same machinery to
bridge that gap:

* ``gco monitoring open`` — port-forward Grafana/Prometheus over the API server;
* ``gco cluster tunnel`` — a general SSM tunnel so plain ``kubectl`` works.

Rather than duplicate "detect endpoint posture → (optionally provision an
ephemeral bastion) → open an SSM tunnel → tear everything down", both commands
share this module:

* :class:`TunnelPlan` + :func:`resolve_tunnel_plan` — a pure, request/response
  friendly description of how to reach the endpoint (the ``aws ssm start-session``
  command and the ``kubectl`` flags). This is what ``--print`` and the MCP
  ``cluster_tunnel_command`` tool return.
* :func:`provision_bastion` / :func:`teardown_bastion` — the ephemeral-bastion
  lifecycle with a confirmation prompt and an orphan-check hint on failure.
* :func:`open_api_server_tunnel` — a context manager that ties it together and
  guarantees teardown (including when setup fails before yielding).

The route rule is the same everywhere: an explicit ``--via-ssm`` (an instance
id, or ``auto``) means an SSM tunnel to the private endpoint whenever private
access is enabled, ``PUBLIC_AND_PRIVATE`` included, and an explicit request the
cluster cannot honor fails with an explanation. Without ``--via-ssm`` a public
endpoint is used directly.

``describe_cluster_access`` and ``start_api_tunnel`` are reached via their
modules (not ``from ... import``) so tests can monkeypatch them at the source.
"""

from __future__ import annotations

import contextlib
import signal
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import FrameType
from typing import Any

import click

from gco.partitions import describe_gap, gap_for, partition_of

from . import ephemeral_bastion, kubectl_helpers, ssm_tunnel
from .output import confirm

# Sentinel for --via-ssm: provision (and later destroy) an ephemeral bastion
# instead of tunnelling through a caller-supplied instance id.
AUTO_BASTION = "auto"

# Local port kubectl uses to reach the API server through the SSM tunnel.
DEFAULT_API_LOCAL_PORT = 8443

# The routes open_api_server_tunnel selects (TunnelSession.route). The first two
# match TunnelPlan.as_dict()'s "reachable" values.
ROUTE_SSM = "ssm-tunnel"  # an SSM tunnel to the private endpoint
ROUTE_DIRECT = "direct"  # the public endpoint, directly
# kubectl's own kubeconfig server, untried: a private-only endpoint without
# --via-ssm, or an endpoint whose access mode could not be read.
ROUTE_UNVERIFIED = "unverified"

# A syntactically valid placeholder instance id, used only to render a copy-paste
# command *template* when the caller hasn't supplied a real instance id.
_PLACEHOLDER_INSTANCE = "i-0123456789abcdef0"


@dataclass(frozen=True)
class TunnelPlan:
    """How to reach a cluster's EKS API endpoint from a laptop.

    Pure data + pure builders — no side effects — so it can back a ``--print``
    CLI mode and an MCP tool that just *describe* the connection.
    """

    cluster: str
    region: str
    endpoint: str
    public: bool
    private: bool
    local_port: int = DEFAULT_API_LOCAL_PORT

    @property
    def endpoint_host(self) -> str:
        """The bare endpoint hostname (kubectl ``--tls-server-name``), or ``""``."""
        try:
            return ssm_tunnel.endpoint_host(self.endpoint)
        except ValueError:
            return ""

    @property
    def access_mode(self) -> str:
        """The access mode in cdk.json's vocabulary, plus ``PUBLIC`` for a public-only one.

        EKS never turns both modes off, so an endpoint without public access is
        private even when the lookup did not report the private flag.
        """
        if not self.public:
            return "PRIVATE"
        return "PUBLIC_AND_PRIVATE" if self.private else "PUBLIC"

    @property
    def private_access(self) -> bool:
        """Whether the private endpoint, the one an SSM tunnel reaches, is enabled."""
        return self.access_mode != "PUBLIC"

    def ssm_command(self, instance_id: str) -> list[str]:
        """The ``aws ssm start-session`` argv that tunnels to the API endpoint."""
        return ssm_tunnel.build_remote_host_port_forward_command(
            instance_id, self.endpoint_host, self.local_port, self.region
        )

    def kubectl_flags(self) -> list[str]:
        """The ``kubectl`` flags that point at the tunnel with the right TLS SNI."""
        return [
            "--server",
            f"https://{ssm_tunnel.LOCAL_TUNNEL_HOST}:{self.local_port}",
            "--tls-server-name",
            self.endpoint_host,
        ]

    def update_kubeconfig_command(self) -> list[str]:
        """The ``aws eks update-kubeconfig`` argv for this cluster."""
        return [
            "aws",
            "eks",
            "update-kubeconfig",
            "--name",
            self.cluster,
            "--region",
            self.region,
        ]

    def as_dict(self, via_ssm: str | None = None) -> dict[str, Any]:
        """A JSON-friendly connection plan (what ``--print`` / the MCP tool emit).

        ``via_ssm`` is the ``--via-ssm`` value (an instance id, or ``auto``). It
        selects the SSM tunnel whenever private access is enabled, as
        :func:`open_api_server_tunnel` does; without it a public endpoint is
        reached directly. Callers reject an explicit ``via_ssm`` for an endpoint
        without private access first (:func:`require_private_access`).
        """
        data: dict[str, Any] = {
            "cluster": self.cluster,
            "region": self.region,
            "endpoint": self.endpoint,
            "endpoint_host": self.endpoint_host,
            "access_mode": self.access_mode,
            "public": self.public,
            "private": self.private,
            "local_port": self.local_port,
            "update_kubeconfig": self.update_kubeconfig_command(),
        }
        if not self.private_access or (self.public and not via_ssm):
            data["reachable"] = ROUTE_DIRECT
            note = (
                "The API endpoint is publicly reachable — run `aws eks update-kubeconfig` "
                "then use kubectl directly; no SSM tunnel is required."
            )
            if self.private_access:
                note += (
                    " Private access is also enabled: if the public endpoint times out from "
                    "your network (for example, an egress IP outside its CIDR allowlist), "
                    "pass `--via-ssm <instance-id>` or `--via-ssm auto` to tunnel to the "
                    "private endpoint instead."
                )
            data["note"] = note
            return data

        data["reachable"] = ROUTE_SSM
        data["kubectl_flags"] = self.kubectl_flags()
        data["kubectl_example"] = "kubectl " + " ".join(self.kubectl_flags()) + " get nodes"
        instance_id = via_ssm if via_ssm != AUTO_BASTION else None
        if instance_id:
            cmd = self.ssm_command(instance_id)
            data["ssm_command"] = cmd
            data["ssm_command_str"] = " ".join(cmd)
            data["note"] = (
                "Run ssm_command_str in one shell to open the tunnel (keep it open), then "
                "use kubectl_flags (or kubectl_example) in another shell."
            )
        else:
            template = " ".join(self.ssm_command(_PLACEHOLDER_INSTANCE)).replace(
                _PLACEHOLDER_INSTANCE, "<INSTANCE_ID>"
            )
            data["ssm_command_template"] = template
            data["note"] = (
                "Private endpoint. Replace <INSTANCE_ID> in ssm_command_template with an "
                "SSM-managed instance in the cluster VPC and run it to open the tunnel "
                "(or run `gco cluster tunnel --via-ssm auto` to auto-provision one), then "
                "use kubectl_flags in another shell."
            )
        return data


def resolve_tunnel_plan(
    cluster: str, region: str, *, local_port: int = DEFAULT_API_LOCAL_PORT
) -> TunnelPlan:
    """Describe how to reach ``cluster``'s API endpoint (raises on lookup failure)."""
    access = kubectl_helpers.describe_cluster_access(cluster, region)
    return TunnelPlan(
        cluster=cluster,
        region=region,
        endpoint=str(access.get("endpoint") or ""),
        public=bool(access.get("public")),
        private=bool(access.get("private")),
        local_port=local_port,
    )


def require_private_access(plan: TunnelPlan, via_ssm: str) -> None:
    """Raise ``RuntimeError`` when an explicit ``--via-ssm`` has no private endpoint to reach."""
    if plan.private_access:
        return
    raise RuntimeError(
        f"--via-ssm {via_ssm} tunnels to the private API endpoint, but {plan.cluster} "
        "reports private endpoint access disabled (endpointPrivateAccess=false), so there "
        "is no private endpoint to reach. Re-run without --via-ssm to use its public "
        "endpoint directly, or turn private access back on: GCO deploys PRIVATE or "
        f"PUBLIC_AND_PRIVATE, and `gco stacks deploy {plan.cluster} -y` restores the "
        "mode configured in cdk.json."
    )


def resolve_region(config: Any, region: str | None) -> str:
    """Pick the target region for a cluster-access command.

    The command's ``--region``, else ``config.default_region``: the global
    ``gco -r``, else ``GCO_DEFAULT_REGION``, else the config file, else the
    first cdk.json regional entry, which ``get_config`` seeds it with. An empty
    default falls back to that entry, then ``us-east-1``.
    """
    if region:
        return str(region)
    if config.default_region:
        return str(config.default_region)
    from .config import _load_cdk_json

    cdk = _load_cdk_json()
    if isinstance(cdk, dict) and cdk.get("regional"):
        return str(cdk["regional"][0])
    return "us-east-1"


def _project_name_from_cluster(cluster: str, region: str) -> str:
    """Recover the project key from a ``{project_name}-{region}`` cluster name.

    Cluster names are built as ``f"{config.project_name}-{region}"`` (cli/config.py),
    so stripping the ``-{region}`` suffix yields the project key the bastion's IAM
    role / instance profile are scoped to — matching the deployment's other
    project-scoped resources without threading a second config value down here.
    """
    suffix = f"-{region}"
    return cluster[: -len(suffix)] if cluster.endswith(suffix) else cluster


def session_manager_gap(region: str) -> str | None:
    """Why Session Manager cannot open a tunnel in ``region``'s partition, or ``None``.

    ``None`` where the partition has Session Manager or is unknown to the SDK
    (``session_manager`` in ``gco/partitions.py``).
    """
    partition = partition_of(region)
    gap = gap_for(partition, "session_manager") if partition else None
    return None if gap is None or partition is None else describe_gap(gap, partition)


def private_endpoint_guidance(cluster: str, region: str) -> str:
    """Actionable message when the API endpoint is private and no tunnel is set up."""
    why = session_manager_gap(region)
    if why is not None:
        return (
            f"Cluster {cluster!r} has a PRIVATE API endpoint, so kubectl cannot reach it "
            f"from outside the VPC, and {why}, so --via-ssm cannot tunnel to it. Either:\n"
            "  - connect over a VPN or AWS Direct Connect first, or\n"
            f"  - set eks_cluster.endpoint_access to PUBLIC_AND_PRIVATE with "
            f"eks_cluster.public_access_cidrs and redeploy {region}.\n"
            "Attempting to continue in case you already have VPC connectivity."
        )
    return (
        f"Cluster {cluster!r} has a PRIVATE API endpoint, so kubectl cannot reach it from "
        "outside the VPC. Either:\n"
        "  - re-run with `--via-ssm <instance-id>` to tunnel through an SSM-managed instance "
        "in the VPC,\n"
        "  - re-run with `--via-ssm auto` to provision a self-terminating ephemeral bastion,\n"
        "  - connect over a VPN / bastion / AWS SSM session first (see docs/MONITORING.md), or\n"
        f"  - set eks_cluster.endpoint_access to PUBLIC_AND_PRIVATE and redeploy {region}.\n"
        "Attempting to continue in case you already have VPC connectivity."
    )


def _ssm_route_message(plan: TunnelPlan, instance_id: str) -> str:
    """The route announcement for an SSM tunnel through ``instance_id``."""
    precedence = " (--via-ssm takes precedence over its public endpoint)" if plan.public else ""
    return (
        f"Route: SSM tunnel via {instance_id} to {plan.cluster}'s private API endpoint"
        f"{precedence}; opening it on {ssm_tunnel.LOCAL_TUNNEL_HOST}:{plan.local_port}..."
    )


def _direct_route_message(plan: TunnelPlan, via_ssm: str | None) -> str:
    """The route announcement for the public endpoint, reached directly."""
    message = f"Route: {plan.cluster}'s public API endpoint, directly"
    if via_ssm:
        # Only with allow_public_fallback: the explicit request had nowhere to go.
        return f"{message} (it has no private endpoint for --via-ssm {via_ssm} to reach)."
    if plan.private_access:
        return (
            f"{message}. Its private endpoint is also enabled: if the public one times out "
            "from this network (for example, an egress IP outside its CIDR allowlist), "
            "re-run with --via-ssm <instance-id> or --via-ssm auto."
        )
    return f"{message}."


def provision_bastion(
    formatter: Any,
    cluster: str,
    region: str,
    ttl_minutes: int,
    assume_yes: bool,
    project_name: str = ephemeral_bastion.DEFAULT_PROJECT_NAME,
) -> str:
    """Provision an ephemeral SSM bastion for the tunnel; return its instance id.

    Prompts for confirmation (it launches a billable EC2 instance) unless
    ``assume_yes``. The instance self-terminates after ``ttl_minutes`` and is
    torn down by :func:`teardown_bastion` when the tunnel closes. Its IAM role /
    instance profile are named for ``project_name``.
    """
    if not assume_yes:
        formatter.print_warning(
            f"--via-ssm auto will launch a {ephemeral_bastion.BASTION_INSTANCE_TYPE} ephemeral "
            f"bastion in the {cluster} VPC to reach the private API endpoint. It requires no "
            f"inbound ports (SSM is outbound-only), self-terminates after {ttl_minutes} minutes, "
            "and is torn down automatically when the tunnel closes."
        )
        confirm("Provision the ephemeral bastion?", abort=True)

    formatter.print_info(
        f"Provisioning ephemeral SSM bastion in {region} "
        "(waiting for it to register with SSM; this takes a minute)..."
    )
    instance_id = ephemeral_bastion.create_ephemeral_bastion(
        cluster, region, project_name=project_name, ttl_minutes=ttl_minutes
    )
    formatter.print_success(f"Ephemeral bastion {instance_id} is online.")
    return instance_id


def _report(emit: Callable[[str], object], message: str) -> None:
    """Print a teardown message, dropping it when the output can no longer be written.

    After SIGHUP every write to the closed terminal raises, and a message must
    never stop the teardown it describes.
    """
    with contextlib.suppress(OSError):
        emit(message)


def teardown_bastion(
    formatter: Any,
    instance_id: str,
    region: str,
    project_name: str = ephemeral_bastion.DEFAULT_PROJECT_NAME,
) -> None:
    """Tear down an ephemeral bastion; on failure, print the orphan-check command.

    The instance is terminated even when the progress output fails.
    """
    _report(formatter.print_info, f"Tearing down ephemeral bastion {instance_id}...")
    try:
        ephemeral_bastion.destroy_ephemeral_bastion(instance_id, region, project_name=project_name)
    except Exception as exc:  # never crash teardown; guide the operator
        _report(
            formatter.print_error,
            f"Failed to tear down bastion {instance_id}: {exc}\n"
            "Check for and terminate any orphan with:\n"
            f"  aws ec2 describe-instances --region {region} "
            "--filters Name=tag:gco:ephemeral,Values=true "
            "Name=instance-state-name,Values=running,pending "
            "--query 'Reservations[].Instances[].InstanceId' --output text",
        )
        return
    _report(formatter.print_success, f"Ephemeral bastion {instance_id} terminated.")


class TunnelTerminated(SystemExit):
    """SIGTERM or SIGHUP ended a command holding a cluster tunnel; exits 128 + signal.

    A ``SystemExit`` so a command's ``except Exception`` cannot swallow it,
    while every ``finally`` on the way out (the port-forward, the SSM tunnel,
    the bastion) still runs.
    """


@contextmanager
def _termination_signals_raise() -> Iterator[None]:
    """Turn SIGTERM and SIGHUP into :class:`TunnelTerminated` while a tunnel may be up.

    The SSM child runs in its own session, so neither the terminal's SIGHUP
    nor a signal sent to this process reaches it, and the default actions end
    this process without its cleanup: the local port stays bound and an
    ``auto`` bastion runs until its TTL. Only signals still at their default
    action are taken over (a caller's own handler, or the SIGHUP ``nohup``
    ignores, stays), only on the main thread, where Python runs handlers, and
    only the first signal raises, so a repeat cannot interrupt the cleanup.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    received: list[int] = []

    def raise_terminated(signum: int, frame: FrameType | None) -> None:
        received.append(signum)
        if len(received) == 1:
            raise TunnelTerminated(128 + signum)

    previous: dict[int, Any] = {}
    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None and signal.getsignal(signum) == signal.SIG_DFL:
            previous[signum] = signal.signal(signum, raise_terminated)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


@dataclass(frozen=True)
class TunnelSession:
    """What :func:`open_api_server_tunnel` yields to the command body."""

    # kubectl --server / --tls-server-name overrides, or None when the endpoint
    # is reachable directly (public) or no tunnel could be established.
    server: str | None
    tls_server_name: str | None
    plan: TunnelPlan
    # True when an SSM tunnel process is running for this session.
    active: bool
    # Process handle lets readiness gates detect a tunnel that exits after its
    # local listener first appears. It is not part of session equality/repr.
    process: subprocess.Popen[bytes] | None = field(default=None, compare=False, repr=False)
    # The SSM target the tunnel runs through (the ephemeral bastion under
    # --via-ssm auto), so a long-lived caller can reopen a stalled tunnel on
    # the same local port through the same instance. None without a tunnel.
    instance_id: str | None = None
    # The route selected for kubectl: ROUTE_SSM, ROUTE_DIRECT or ROUTE_UNVERIFIED.
    route: str = ROUTE_UNVERIFIED


@contextmanager
def open_api_server_tunnel(
    formatter: Any,
    *,
    cluster: str,
    region: str,
    via_ssm: str | None,
    local_port: int = DEFAULT_API_LOCAL_PORT,
    bastion_ttl_minutes: int | None = None,
    assume_yes: bool = False,
    allow_public_fallback: bool = False,
) -> Iterator[TunnelSession]:
    """Select the route to ``cluster``'s API endpoint and open it for the ``with`` body.

    ``via_ssm`` (an SSM-managed instance id, or ``auto`` to provision an ephemeral
    bastion) selects an SSM tunnel to the private endpoint whenever private access
    is enabled, ``PUBLIC_AND_PRIVATE`` included: a CIDR-restricted public endpoint
    can be unreachable from the caller's egress IP while the private one works.
    When the endpoint has no private access, or its access mode cannot be read, an
    explicit ``via_ssm`` fails with an explanation before anything is provisioned.
    ``allow_public_fallback`` uses the public endpoint instead (the validation
    harness, which always passes ``auto``). Without ``via_ssm`` a public endpoint
    is used directly, and a private-only one gets guidance plus a direct attempt
    for callers already inside the VPC.

    Every route is announced through ``formatter``. Yields a
    :class:`TunnelSession`, and tears the tunnel and any bastion it provisioned
    down on exit — including when setup fails before the ``yield`` (so a failed
    tunnel never leaks a bastion), and when SIGTERM or SIGHUP arrives, which
    raises :class:`TunnelTerminated` (see :func:`_termination_signals_raise`).
    """
    # SIGTERM and SIGHUP end the session through the cleanup below instead of
    # killing this process and leaving the tunnel and the bastion behind.
    with _termination_signals_raise():
        if bastion_ttl_minutes is None:
            bastion_ttl_minutes = ephemeral_bastion.DEFAULT_TTL_MINUTES
        # The bastion's IAM role/profile are scoped to the deployment's project key,
        # recovered from the cluster name (which is f"{project_name}-{region}").
        project_name = _project_name_from_cluster(cluster, region)

        # A partition without Session Manager has no tunnel to open: refuse
        # before a bastion is provisioned, or (for the validation harness)
        # route as if --via-ssm had not been given.
        missing_session_manager = session_manager_gap(region) if via_ssm else None
        if missing_session_manager is not None:
            if not allow_public_fallback:
                raise RuntimeError(
                    f"--via-ssm {via_ssm} opens a Session Manager tunnel, but "
                    f"{missing_session_manager}. Reach {cluster}'s API endpoint over a VPN "
                    "or AWS Direct Connect, or set eks_cluster.endpoint_access to "
                    "PUBLIC_AND_PRIVATE with eks_cluster.public_access_cidrs and redeploy "
                    f"{region}."
                )
            formatter.print_warning(f"Ignoring --via-ssm {via_ssm}: {missing_session_manager}.")
            via_ssm = None

        posture_known = True
        try:
            plan = resolve_tunnel_plan(cluster, region, local_port=local_port)
        except (RuntimeError, ValueError) as exc:
            if via_ssm and not allow_public_fallback:
                raise RuntimeError(
                    f"--via-ssm {via_ssm} needs {cluster}'s API endpoint, but its access mode "
                    f"could not be read: {exc}"
                ) from exc
            # Endpoint posture unknown — fall back to a direct attempt.
            formatter.print_warning(
                f"Could not determine endpoint access mode: {exc}. Trying the endpoint in "
                "your kubeconfig directly."
            )
            posture_known = False
            plan = TunnelPlan(
                cluster=cluster,
                region=region,
                endpoint="",
                public=True,
                private=False,
                local_port=local_port,
            )
        if via_ssm and not allow_public_fallback:
            require_private_access(plan, via_ssm)

        server: str | None = None
        tls_server_name: str | None = None
        tunnel = None
        tunnel_target: str | None = None
        created_bastion: str | None = None
        route = ROUTE_UNVERIFIED
        try:
            if via_ssm and plan.private_access:
                if not plan.endpoint_host:
                    raise RuntimeError(
                        f"EKS reported no usable API endpoint for {cluster} ({plan.endpoint!r}), "
                        "so there is nothing for an SSM tunnel to reach."
                    )
                instance_id = via_ssm
                if via_ssm == AUTO_BASTION:
                    created_bastion = provision_bastion(
                        formatter, cluster, region, bastion_ttl_minutes, assume_yes, project_name
                    )
                    instance_id = created_bastion

                formatter.print_info(_ssm_route_message(plan, instance_id))
                tunnel = ssm_tunnel.start_api_tunnel(instance_id, plan.endpoint, local_port, region)
                tunnel_target = instance_id
                server = f"https://{ssm_tunnel.LOCAL_TUNNEL_HOST}:{local_port}"
                tls_server_name = plan.endpoint_host
                route = ROUTE_SSM
            elif not posture_known:
                pass  # the warning above already named the direct attempt
            elif plan.public:
                formatter.print_info(_direct_route_message(plan, via_ssm))
                route = ROUTE_DIRECT
            else:
                formatter.print_warning(private_endpoint_guidance(cluster, region))

            yield TunnelSession(
                server=server,
                tls_server_name=tls_server_name,
                plan=plan,
                active=tunnel is not None,
                process=tunnel,
                instance_id=tunnel_target,
                route=route,
            )
        finally:
            try:
                if tunnel is not None:
                    ssm_tunnel.stop_api_tunnel(tunnel)
            finally:
                if created_bastion is not None:
                    teardown_bastion(formatter, created_bastion, region, project_name)


def via_ssm_options(func: Callable[..., Any]) -> Callable[..., Any]:
    """``--via-ssm``, ``--bastion-ttl-minutes`` and ``--yes`` for a kubectl-path command.

    For the commands that run kubectl against the kubeconfig endpoint unless
    asked to tunnel (``jobs submit-direct``, ``files ls`` and ``files
    download``). :func:`via_ssm_route` opens the route they ask for.
    """
    func = click.option(
        "--yes",
        "-y",
        "assume_yes",
        is_flag=True,
        help="Skip the confirmation prompt for an `--via-ssm auto` bastion",
    )(func)
    func = click.option(
        "--bastion-ttl-minutes",
        type=int,
        default=ephemeral_bastion.DEFAULT_TTL_MINUTES,
        show_default=True,
        help="Self-terminate backstop (minutes) for an `--via-ssm auto` bastion.",
    )(func)
    func = click.option(
        "--via-ssm",
        "via_ssm",
        metavar="INSTANCE_ID|auto",
        help=(
            "Reach the private API endpoint through an SSM-managed instance: an instance "
            "id, or 'auto' to provision a self-terminating ephemeral bastion and tear it "
            "down afterwards (requires the Session Manager plugin). Without it, kubectl "
            "uses the endpoint in your kubeconfig."
        ),
    )(func)
    return func


@contextmanager
def via_ssm_route(
    formatter: Any,
    *,
    cluster: str,
    region: str,
    via_ssm: str | None,
    bastion_ttl_minutes: int | None = None,
    assume_yes: bool = False,
) -> Iterator[dict[str, str | None]]:
    """Yield kubectl's ``server``/``tls_server_name`` overrides for an opt-in SSM route.

    Without ``via_ssm`` nothing is resolved or announced, and the empty mapping
    leaves kubectl on the kubeconfig endpoint, as these commands always did.
    With it, :func:`open_api_server_tunnel` picks and opens the route the way
    ``gco cluster tunnel`` does, and closes the tunnel and any ``auto`` bastion
    when the ``with`` body exits.
    """
    if not via_ssm:
        yield {}
        return
    with open_api_server_tunnel(
        formatter,
        cluster=cluster,
        region=region,
        via_ssm=via_ssm,
        bastion_ttl_minutes=bastion_ttl_minutes,
        assume_yes=assume_yes,
    ) as session:
        yield {"server": session.server, "tls_server_name": session.tls_server_name}


def unreachable_endpoint_hint(region: str) -> str:
    """What to try when kubectl, run without ``--via-ssm``, never reached the API server."""
    return (
        "kubectl could not reach the cluster's API endpoint, which is PRIVATE by default. "
        "Re-run with --via-ssm auto to reach it through a self-terminating SSM bastion; "
        f"kubectl also needs an EKS access entry (gco stacks access -r {region}). "
        f"gco cluster doctor --region {region} checks both."
    )
