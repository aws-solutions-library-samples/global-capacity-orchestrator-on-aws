"""Classifying GCO stacks by name, and the order they are deployed and destroyed in.

Stacks are recognised by the project-scoped names ``app.py`` gives them
(``<project>-global``, ``<project>-analytics``, ``<project>-api-gateway``,
``<project>-<region>-persistent``, ``<project>-<region>``,
``<project>-regional-api-<region>``, ``<project>-monitoring``), so the order
does not depend on the project name.
"""

from __future__ import annotations

from collections.abc import Collection


def _is_regional_api_bridge_stack(
    stack: str,
    *,
    project_name: str,
    stack_names: Collection[str],
) -> bool:
    """Return whether ``stack`` is a configured per-Region API bridge.

    A bare ``"-regional-api-"`` substring is ambiguous because it is valid
    inside ``project_name``. Match the exact project-scoped bridge prefix and
    require the corresponding configured ``<project>-<region>`` base stack.
    """
    bridge_prefix = f"{project_name}-regional-api-"
    if not stack.startswith(bridge_prefix):
        return False
    region = stack.removeprefix(bridge_prefix)
    return bool(region) and f"{project_name}-{region}" in stack_names


def _is_analytics_stack(stack: str, *, project_name: str) -> bool:
    """Return whether ``stack`` is the optional ``<project>-analytics`` stack.

    Compare the exact name: ``analytics`` is valid inside a project name, so a
    substring test matches every stack of a project such as ``dataanalytics``.
    """
    return stack == f"{project_name}-analytics"


def _persistent_stack_region(stack: str, *, project_name: str) -> str | None:
    """Return the Region of a ``<project>-<region>-persistent`` stack, else None.

    The Region sits between the exact project prefix and the suffix, so a
    project whose name ends in ``-persistent`` cannot be mistaken for one.
    """
    prefix = f"{project_name}-"
    suffix = "-persistent"
    if not (stack.startswith(prefix) and stack.endswith(suffix)):
        return None
    region = stack[len(prefix) : -len(suffix)]
    return region or None


def _is_persistent_stack(stack: str, *, project_name: str) -> bool:
    """Return whether ``stack`` is a Region's persistent-bucket stack."""
    return _persistent_stack_region(stack, project_name=project_name) is not None


def _is_pre_regional_stack(stack: str, *, project_name: str) -> bool:
    """Return whether ``stack`` belongs to the global tier the regional stacks depend on.

    That is ``<project>-global``, ``<project>-api-gateway``, when enabled
    ``<project>-analytics``, which lives in the API Gateway Region, and each
    Region's ``<project>-<region>-persistent``, whose bucket the regional stack
    reads from SSM. None of them owns an EKS cluster, and a keep-control-plane
    teardown keeps them all.
    """
    return (
        stack.endswith(("-global", "-api-gateway"))
        or _is_analytics_stack(stack, project_name=project_name)
        or _is_persistent_stack(stack, project_name=project_name)
    )


def _get_stack_destroy_phases(
    stacks: list[str],
    *,
    project_name: str,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Classify and order the exact phases used by orchestrated destroy.

    Returns monitoring, regional API bridge, base regional, and pre-regional
    global phases. The public preview helper and the execution path both flatten
    this result, so custom project names and bridge dependencies cannot drift.

    The pre-regional phase deletes each Region's persistent-bucket stack, then
    the API Gateway stack, then the analytics stack whose Studio wiring it
    imports, then the global stack both depend on (see ``app.py``). Deleting
    the API Gateway stack before the analytics stack means the analytics
    teardown never has to redeploy it to drop those imports.
    """
    stack_names = set(stacks)
    monitoring_stacks = sorted(
        (stack for stack in stacks if stack.endswith("-monitoring")),
        reverse=True,
    )
    regional_api_stacks = sorted(
        (
            stack
            for stack in stacks
            if _is_regional_api_bridge_stack(
                stack,
                project_name=project_name,
                stack_names=stack_names,
            )
        ),
        reverse=True,
    )
    regional_stacks = sorted(
        (
            stack
            for stack in stacks
            if not stack.endswith("-monitoring")
            and not _is_pre_regional_stack(stack, project_name=project_name)
            and not _is_regional_api_bridge_stack(
                stack,
                project_name=project_name,
                stack_names=stack_names,
            )
        ),
        reverse=True,
    )

    def pre_regional_position(stack: str) -> int:
        if _is_persistent_stack(stack, project_name=project_name):
            return 0
        if stack.endswith("-api-gateway"):
            return 1
        if _is_analytics_stack(stack, project_name=project_name):
            return 2
        return 3

    pre_regional_stacks = sorted(
        (stack for stack in stacks if _is_pre_regional_stack(stack, project_name=project_name)),
        key=lambda stack: (pre_regional_position(stack), stack),
    )
    return (
        monitoring_stacks,
        regional_api_stacks,
        regional_stacks,
        pre_regional_stacks,
    )


def get_stack_deployment_order(
    stacks: list[str],
    *,
    project_name: str = "gco",
) -> list[str]:
    """
    Get the correct deployment order for stacks.

    Order: global stacks first, then regional stacks.
    Global stacks: <project>-global, <project>-analytics,
    <project>-api-gateway, each <project>-<region>-persistent,
    <project>-monitoring
    Regional stacks: <project>-{region} (e.g., gco-us-east-1)

    The analytics stack depends on the global stack and the API Gateway stack
    imports its Studio wiring (``app.py``), so it deploys between the two.

    Named stacks are classified by suffix so ordering is independent of
    ``project_name`` (#139): a non-``gco`` deployment (``acme-global`` …)
    orders identically. Regional stacks are ``<project>-<region>`` and match
    no named suffix, so they fall through to the regional bucket.
    """
    stack_names = set(stacks)
    global_stacks = []
    regional_stacks = []
    regional_api_stacks = []

    # Named (non-regional) stack priority by suffix (lower = deploy first).
    suffix_priority = {
        "-global": 1,
        "-analytics": 1.5,
        "-api-gateway": 2,
        "-monitoring": 3,
    }

    def _named_priority(stack: str) -> float | None:
        for suffix, prio in suffix_priority.items():
            if stack.endswith(suffix):
                return prio
        return None

    for stack in stacks:
        priority = _named_priority(stack)
        if _is_persistent_stack(stack, project_name=project_name):
            # The regional stacks read the persistent buckets from SSM, so
            # these deploy with the global tier, after the API Gateway stack.
            priority = 2.5
        if priority is not None:
            global_stacks.append((priority, stack))
        elif _is_regional_api_bridge_stack(
            stack,
            project_name=project_name,
            stack_names=stack_names,
        ):
            regional_api_stacks.append(stack)
        else:
            regional_stacks.append(stack)

    # Keep bridge dependencies after every base regional stack. The
    # orchestrated lifecycle further separates monitoring into its own phase.
    # Name breaks the ties between the persistent stacks of several Regions.
    global_stacks.sort(key=lambda x: (x[0], x[1]))
    regional_stacks.sort()
    regional_api_stacks.sort()

    return [s[1] for s in global_stacks] + regional_stacks + regional_api_stacks


def get_deploy_all_order(stacks: list[str], *, project_name: str = "gco") -> list[str]:
    """Return the order ``gco stacks deploy-all`` deploys ``stacks`` in.

    That is :meth:`cli.stacks.StackManager.deploy_orchestrated`'s four levels
    one after another: the pre-regional global tier (global, analytics, API
    Gateway, each Region's persistent stack), the base regional stacks, the
    regional API bridges, and the monitoring stack, which
    :func:`get_stack_deployment_order` places among the global stacks.
    ``gco upgrade --in-place`` updates the stacks one at a time in this order.
    """
    stack_names = set(stacks)
    ordered = get_stack_deployment_order(stacks, project_name=project_name)
    pre_regional = [s for s in ordered if _is_pre_regional_stack(s, project_name=project_name)]
    bridges = [
        s
        for s in ordered
        if _is_regional_api_bridge_stack(s, project_name=project_name, stack_names=stack_names)
    ]
    monitoring = [s for s in ordered if s.endswith("-monitoring")]
    placed = {*pre_regional, *bridges, *monitoring}
    regional = [s for s in ordered if s not in placed]
    return [*pre_regional, *regional, *bridges, *monitoring]


def get_stack_destroy_order(
    stacks: list[str],
    *,
    project_name: str = "gco",
    keep_control_plane: bool = False,
) -> list[str]:
    """Return the exact project-aware order used by orchestrated destroy.

    With ``keep_control_plane`` only the workload tier is listed — the regional
    API bridges followed by the base regional stacks — mirroring what
    ``StackManager.destroy_orchestrated(keep_control_plane=True)`` deletes.
    """
    monitoring, bridges, regional, pre_regional = _get_stack_destroy_phases(
        stacks, project_name=project_name
    )
    if keep_control_plane:
        return [*bridges, *regional]
    return [*monitoring, *bridges, *regional, *pre_regional]
