"""``gco upgrade`` — move a whole GCO deployment to the latest tagged release.

Thin Click veneer over :mod:`cli.upgrade`. The command's job is to make the
blast radius unmistakable before anything happens: it prints the release it
will move to, what happens to the checkout and the local install, and — in
capitals — that every regional stack and the data inside it is destroyed and
recreated. The typed project-name confirmation (skipped by ``-y``) exists
because the command deletes data in every workload Region.

``--in-place`` swaps the teardown for :func:`cli.upgrade.run_in_place_cycle`:
the plan says what it guarantees (no stateful resource replaced or deleted)
and what it does not (restarts, the time an EKS version change takes), and a
stack whose change set could break that promise stops the command with a
report of what was updated, what blocked and what was not reached.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from typing import Any

import click

from ..config import GCOConfig
from ..errors import GCOError, GCOUsageError
from ..output import get_output_formatter, interactive_echo, progress_to_stderr, prompt
from ..upgrade import (
    DEFAULT_DEV_IMAGE,
    DEFAULT_REMOTE,
    InPlaceCycleResult,
    InPlaceStackResult,
    UpgradeError,
    UpgradePlan,
    build_plan,
    checkout_release,
    find_checkout_root,
    in_place_change_set_token,
    rebuild_dev_image,
    refresh_node_toolchain,
    refresh_python_install,
    require_container_runtime,
    run_in_place_cycle,
    run_stack_cycle,
)
from .stacks_cmd import _ENABLE_OPTION_HELP, _apply_enable_overrides, _validate_enable

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

#: Reminder printed with the plan and again after a successful run.
_DATA_WARNING = (
    "Every regional stack is DESTROYED and recreated. EFS and FSx file systems, Valkey, "
    "Aurora, in-cluster volumes (Prometheus, Grafana, MLflow) and, unless retained, the "
    "regional-shared bucket in those Regions are deleted with them. Back that data up to "
    "the cluster-shared bucket first and restore it afterwards — see docs/UPGRADING.md."
)


#: What ``--in-place`` promises, printed with its plan.
_IN_PLACE_GUARANTEE = (
    "No stateful resource is replaced or deleted. CDK prepares each stack's change set, "
    "and it runs only when CloudFormation reports that none of its changes can delete or "
    "replace one: file systems, "
    "buckets, tables, databases, caches, queues, log groups, keys, secrets, clusters, "
    "custom resources, and the addresses, URLs and topic subscriptions clients rely on. "
    "A change set that can is deleted without running, and the upgrade stops there: that "
    "stack and the ones after it stay as they are."
)

#: What ``--in-place`` does not promise, printed with its plan.
_IN_PLACE_CAVEATS = (
    "Not guaranteed: nodes, add-ons and pods can restart while their stack updates, the "
    "Helm releases in the clusters are upgraded as on any deploy, and an EKS version "
    "change takes as long as it always does."
)

#: How each outcome of an in-place stack reads in the report.
_IN_PLACE_OUTCOMES = {
    "updated": "updated in place",
    "created": "created",
    "unchanged": "no changes",
    "safe": "can be updated in place",
    "unsafe": "BLOCKED: its change set can delete or replace a stateful resource",
    "not-updatable": "BLOCKED: CloudFormation cannot update it from its status",
    "not-deployed": "not deployed; the upgrade creates it",
    "failed": "FAILED",
}


def _describe_install_steps(
    plan: UpgradePlan, *, skip_checkout: bool, skip_container: bool
) -> list[str]:
    """Human lines for the local half of the plan."""
    lines: list[str] = []
    if skip_checkout:
        lines.append(
            f"Keep the current checkout ({plan.checkout.ref} at {plan.checkout.head}, "
            f"VERSION {plan.checkout.version_file or 'unknown'}) — --skip-checkout"
        )
    elif plan.already_at_target:
        lines.append(
            f"Checkout is already at {plan.target.name} ({plan.checkout.head}); nothing to fetch"
        )
    else:
        lines.append(
            f"git checkout --detach {plan.target.name} in {plan.checkout.root} "
            f"(currently {plan.checkout.ref} at {plan.checkout.head}); cdk.json is preserved byte-for-byte"
        )
        if plan.install.cli_editable_from_checkout:
            lines.append(
                "Refresh the editable CLI install with the cdk extra and every extra already "
                "installed (pip install -e '.[cdk,...]')"
            )
        else:
            lines.append(
                f"The running gco ({plan.current_version} from {plan.install.cli_path}) is not the "
                "editable install of this checkout — reinstall it yourself after the upgrade"
            )
        if plan.install.node_toolchain:
            lines.append("Refresh the checkout's CDK toolchain (npm ci)")
    if skip_container:
        lines.append("Leave the CLI container image alone — --skip-container")
    elif plan.install.dev_image_present:
        lines.append(
            f"Rebuild the {plan.install.dev_image} container image with {plan.install.container_runtime}"
        )
    else:
        lines.append(f"No local {plan.install.dev_image} image to rebuild")
    return lines


def _render_plan(
    plan: UpgradePlan,
    *,
    skip_checkout: bool,
    skip_container: bool,
    echo: Any,
) -> None:
    """Print the plan through ``echo`` (stdout in table mode, stderr in machine modes)."""
    echo(f"gco upgrade — {plan.current_version} → {plan.target.name} (latest: {plan.latest.name})")
    echo("")
    echo("Local install:")
    for line in _describe_install_steps(
        plan, skip_checkout=skip_checkout, skip_container=skip_container
    ):
        echo(f"  - {line}")
    echo("")
    echo("Stacks (in order):")
    echo("  1. DESTROY the workload tier (regional API bridges, then regional stacks):")
    if plan.workload_stacks:
        for stack in plan.workload_stacks:
            echo(f"       - {stack}")
    else:
        echo("       (no workload Regions are configured — nothing to destroy)")
    echo("  2. Update the control-plane stacks in place: " + ", ".join(plan.control_plane_stacks))
    echo("  3. Recreate the workload tier from cdk.json on the new release")
    echo("")
    echo(f"⚠ {_DATA_WARNING}")
    echo(
        "Expect 45-90 minutes for a single Region; the command is safe to rerun with --skip-checkout."
    )


def _render_in_place_plan(
    plan: UpgradePlan,
    *,
    order: list[str],
    skip_checkout: bool,
    skip_container: bool,
    echo: Any,
) -> None:
    """Print the ``--in-place`` plan through ``echo``."""
    echo(
        f"gco upgrade --in-place — {plan.current_version} → {plan.target.name} "
        f"(latest: {plan.latest.name})"
    )
    echo("")
    echo("Local install:")
    for line in _describe_install_steps(
        plan, skip_checkout=skip_checkout, skip_container=skip_container
    ):
        echo(f"  - {line}")
    echo("")
    echo("Stacks, updated in place one at a time in deploy-all order (none is destroyed):")
    for stack in order:
        echo(f"  - {stack}")
    echo("")
    echo(f"✓ {_IN_PLACE_GUARANTEE}")
    echo(f"⚠ {_IN_PLACE_CAVEATS}")


def _in_place_lines(outcome: InPlaceStackResult) -> list[str]:
    """One stack's report: its outcome and detail, then each blocking change."""
    lines = [f"{outcome.stack}: {_IN_PLACE_OUTCOMES[outcome.outcome]} ({outcome.detail})"]
    if outcome.verdict is not None:
        lines.extend(f"    - {change.describe()}" for change in outcome.verdict.blocking)
    return lines


def _render_in_place_preview(preview: InPlaceCycleResult, echo: Any) -> None:
    """Print a preview's verdict for each stack."""
    echo("")
    echo("In-place preview (every change set was judged and deleted; no stack changed):")
    for outcome in preview.stacks:
        for line in _in_place_lines(outcome):
            echo(f"  {line}")
    echo(
        "Each change set was judged against the stacks as they are now, before the ones "
        "ahead of it update, so the preview is indicative: the upgrade judges every change "
        "set again before it runs it."
    )


def _in_place_stop_message(cycle: InPlaceCycleResult, target: str) -> str:
    """The error that ends an in-place run that stopped at a stack."""
    stopped = cycle.stopping
    assert stopped is not None
    updated = cycle.stacks_with("updated", "created")
    done = (
        f"{', '.join(updated)} {'is' if len(updated) == 1 else 'are'} on {target}"
        if updated
        else f"no stack was updated to {target}"
    )
    head = f"The in-place upgrade stopped at {stopped.stack}; {done}, and nothing was torn down."
    if stopped.outcome == "unsafe":
        return (
            f"{head} Its change set was deleted without running, because it can delete or "
            "replace the stateful resources listed above. To finish, stage their data "
            "(docs/UPGRADING.md) and run 'gco upgrade --skip-checkout', the upgrade that "
            "recreates the regional stacks and updates the others in place, which makes "
            "this change too."
        )
    return (
        f"{head} Fix the cause and run 'gco upgrade --in-place --skip-checkout' to go on "
        "(stacks already updated report no changes), or finish with 'gco upgrade "
        "--skip-checkout' after staging the regional data (docs/UPGRADING.md)."
    )


def _check_in_place(
    formatter: Any,
    plan: UpgradePlan,
    manager: Any,
    order: list[str],
    *,
    machine: bool,
    skip_checkout: bool,
    skip_container: bool,
    enable: Mapping[str, str],
) -> None:
    """``--check --in-place``: the plan, and a preview when the checkout holds the release."""
    from ..stacks import AssetPermissionError

    preview: InPlaceCycleResult | None = None
    skipped: str | None = None
    if skip_checkout or plan.already_at_target:
        try:
            require_container_runtime()
            # CDK and the stack manager print to stdout; in JSON and YAML
            # modes that goes to stderr, so stdout holds only the document.
            with progress_to_stderr():
                preview = run_in_place_cycle(
                    manager,
                    token=in_place_change_set_token(plan.target),
                    preview=True,
                    on_stack_start=lambda stack: formatter.print_info(
                        f"  {stack}: preparing its change set for the preview..."
                    ),
                    log=formatter.print_info,
                    warn=formatter.print_warning,
                    cdk_context=dict(enable),
                )
        except (AssetPermissionError, UpgradeError) as e:
            raise GCOError(str(e)) from e
        except Exception as e:
            raise GCOError(
                f"The in-place preview could not run: {e}. It changed no stack; a change set "
                "it prepared changes nothing unless executed."
            ) from e
    else:
        skipped = (
            f"No preview: the checkout holds {plan.checkout.ref} (VERSION "
            f"{plan.checkout.version_file or 'unknown'}), not {plan.target.name}, and a preview "
            "judges the templates of the release the checkout holds. 'gco upgrade --in-place' "
            "judges every change set before it runs it; to preview first, put the checkout on "
            f"{plan.target.name} and run 'gco upgrade --check --in-place --skip-checkout'."
        )
    if machine:
        formatter.print(
            {
                "status": "ok",
                "up_to_date": plan.already_at_target,
                "plan": plan.to_dict(),
                "in_place": {
                    "order": list(order),
                    "preview": None if preview is None else preview.to_dict(),
                    "preview_skipped": skipped,
                },
            }
        )
        return
    _render_in_place_plan(
        plan,
        order=order,
        skip_checkout=skip_checkout,
        skip_container=skip_container,
        echo=formatter.print_info,
    )
    if preview is None:
        formatter.print_info(str(skipped))
    else:
        _render_in_place_preview(preview, formatter.print_info)
    if skip_checkout:
        next_step = "Run 'gco upgrade --in-place --skip-checkout' to update the stacks from it"
    elif plan.already_at_target:
        next_step = (
            f"The checkout is already at {plan.target.name}; 'gco upgrade --in-place --force' "
            "updates the stacks from it"
        )
    else:
        next_step = f"Run 'gco upgrade --in-place' to move to {plan.target.name}"
    formatter.print_info(f"{next_step}; --check changed no stack.")


def _finish_in_place(
    formatter: Any,
    document: dict[str, Any],
    cycle: InPlaceCycleResult,
    plan: UpgradePlan,
    *,
    machine: bool,
) -> None:
    """Report an in-place run; one that stopped at a stack exits 1."""
    if not cycle.ok:
        document["status"] = "stopped"
    if machine:
        formatter.print(document)
    else:
        if cycle.ok:
            formatter.print_success(f"In-place upgrade to {plan.target.name} complete.")
        formatter.print_info(
            f"  updated: {', '.join(cycle.stacks_with('updated', 'created')) or 'none'}"
        )
        formatter.print_info(f"  no changes: {', '.join(cycle.stacks_with('unchanged')) or 'none'}")
        if not cycle.ok:
            formatter.print_info(f"  stopped at: {cycle.stopped_at}")
            formatter.print_info(f"  not reached: {', '.join(cycle.not_reached) or 'none'}")
    if not cycle.ok:
        raise GCOError(_in_place_stop_message(cycle, plan.target.name))
    if not machine:
        formatter.print_info(
            "Nothing was torn down, so there is no data to restore. Open a new shell so "
            "`gco --version` reports the new release."
        )


@click.command("upgrade")
@click.option("--check", is_flag=True, help="Show the plan and the latest release; change nothing")
@click.option("--yes", "-y", is_flag=True, help="Skip the typed confirmation")
@click.option("--ref", metavar="vX.Y.Z", help="Upgrade to this release tag instead of the latest")
@click.option(
    "--remote",
    default=DEFAULT_REMOTE,
    show_default=True,
    help="Git remote whose tags define the releases (forks that track upstream use --remote upstream)",
)
@click.option(
    "--skip-checkout",
    is_flag=True,
    help=(
        "Keep the current checkout and toolchain; only cycle the stacks (finish an "
        "interrupted upgrade, or deploy a release a fork merged itself)"
    ),
)
@click.option("--skip-container", is_flag=True, help="Do not rebuild the CLI container image")
@click.option(
    "--image",
    default=DEFAULT_DEV_IMAGE,
    show_default=True,
    help="CLI container image to rebuild when it exists locally",
)
@click.option(
    "--force",
    is_flag=True,
    help="Cycle the stacks even when the checkout is already at the target release",
)
@click.option(
    "--in-place",
    "in_place",
    is_flag=True,
    help=(
        "Update every stack in place instead of destroying and recreating the regional "
        "stacks; stop before any change set that can delete or replace a stateful resource. "
        "With --check, judge each deployed stack's change set (needs the checkout at the "
        "release: --skip-checkout or already at the target)"
    ),
)
@click.option(
    "--parallel", "-p", is_flag=True, help="Destroy and recreate regional stacks in parallel"
)
@click.option("--max-workers", "-w", default=4, help="Max parallel stack operations (default: 4)")
@click.option(
    "--enable",
    "enable",
    multiple=True,
    metavar="NAME[,NAME...]",
    callback=_validate_enable,
    help=_ENABLE_OPTION_HELP,
)
@pass_config
def upgrade(  # noqa: C901 - predates the complexity limit
    config: Any,
    check: Any,
    yes: Any,
    ref: Any,
    remote: Any,
    skip_checkout: Any,
    skip_container: Any,
    image: Any,
    force: Any,
    in_place: Any,
    parallel: Any,
    max_workers: Any,
    enable: Mapping[str, str],
) -> None:
    """Upgrade this GCO deployment to the latest tagged release.

    Runs from the root of a git checkout of the repository and, in one pass:

    \b
      1. fetches the release tags and checks out the latest vMAJOR.MINOR.PATCH
         (cdk.json — your deployment's configuration — is preserved as-is);
      2. refreshes the local install: pip install -e '.[cdk,...]' (the cdk
         extra plus every extra already installed) for an editable CLI,
         npm ci for a checkout-local CDK toolchain, and a rebuild of the
         CLI container image when it exists;
      3. checks that the checkout's deployable sources are readable by every
         user and that the new release's configuration loader accepts
         cdk.json, printing its warnings (stopping, with no stack touched,
         when either fails), then scales the workload tier to zero — the
         monitoring stack is updated in place so it stops referencing the
         regional stacks, then every regional API bridge and regional stack
         is DESTROYED;
      4. updates the global, API Gateway, monitoring, each Region's
         persistent-bucket and (when enabled) analytics stacks in place and
         recreates the regional stacks from cdk.json on the new release.

    Step 3 deletes the data inside the regional stacks (EFS and FSx file
    systems, Valkey, Aurora, in-cluster volumes, the regional-shared bucket
    unless retained). Stage it in the Region's persistent bucket or the
    cluster-shared bucket first and restore it afterwards: docs/UPGRADING.md
    walks through the procedure. The shared state in the control plane —
    DynamoDB tables, the model, cluster-shared and persistent buckets, the
    image registry, EFS recovery points, cost reports — is untouched.

    --check prints the plan without changing anything. --skip-checkout reruns
    only the stack cycle (to finish an interrupted upgrade, or on a fork that
    merged the release itself); --force does the same when the checkout is
    already at the latest release.

    --in-place keeps steps 1 and 2 and destroys nothing: each stack, in
    deploy-all order, is updated through a change set that runs only when
    none of its changes can delete or replace a stateful resource. The first
    one that can is deleted without running and stops the upgrade; the
    command exits 1 and names the resources, and 'gco upgrade --skip-checkout'
    (data staged first) finishes the job. Nodes, add-ons and pods can still
    restart. --check --in-place also judges, and deletes, each deployed
    stack's change set when the checkout already holds the release. The
    in-place cycle runs in the CLI that starts the upgrade, so it needs a
    release of gco that has the option.

    \b
    Examples:
        gco upgrade --check
        gco upgrade
        gco upgrade -y --parallel
        gco upgrade --ref v8.1.0
        gco upgrade --skip-checkout -y
        gco upgrade --in-place
        gco upgrade --check --in-place --skip-checkout
    """
    from ..stacks import AssetPermissionError, get_deploy_all_order, get_stack_manager

    if in_place and parallel:
        raise GCOUsageError(
            "--parallel does not apply to --in-place: the in-place upgrade updates one stack at "
            "a time, so that it stops before the first change set that is not safe."
        )
    formatter = get_output_formatter(config)
    machine = config.output_format != "table"

    try:
        root = find_checkout_root()
        manager = get_stack_manager(config)
        _apply_enable_overrides(formatter, manager, enable)
        stacks = manager.list_stacks()
        order = get_deploy_all_order(stacks, project_name=config.project_name)
        plan = build_plan(
            root,
            project_name=config.project_name,
            stacks=stacks,
            remote=remote,
            ref=ref,
            image=image,
            skip_fetch=skip_checkout,
        )
    except UpgradeError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        raise GCOError(f"Could not prepare the upgrade: {e}") from e

    if check and in_place:
        _check_in_place(
            formatter,
            plan,
            manager,
            order,
            machine=machine,
            skip_checkout=bool(skip_checkout),
            skip_container=bool(skip_container),
            enable=enable,
        )
        return

    if check:
        if machine:
            formatter.print(
                {
                    "status": "ok",
                    "up_to_date": plan.already_at_target,
                    "plan": plan.to_dict(),
                }
            )
        else:
            _render_plan(
                plan,
                skip_checkout=skip_checkout,
                skip_container=skip_container,
                echo=formatter.print_info,
            )
            if plan.already_at_target:
                formatter.print_success(
                    f"Checkout is already at {plan.target.name}; --check made no changes"
                )
            else:
                formatter.print_info(
                    f"Run 'gco upgrade' to move to {plan.target.name}; --check made no changes"
                )
        return

    if plan.already_at_target and not force and not skip_checkout:
        if machine:
            formatter.print({"status": "up-to-date", "plan": plan.to_dict()})
        else:
            formatter.print_success(
                f"Already at {plan.target.name} — nothing to upgrade. Use --force to run the "
                "stack cycle anyway (for example to finish an interrupted upgrade)."
            )
        return

    if not yes:
        if in_place:
            _render_in_place_plan(
                plan,
                order=order,
                skip_checkout=skip_checkout,
                skip_container=skip_container,
                echo=interactive_echo,
            )
        else:
            _render_plan(
                plan,
                skip_checkout=skip_checkout,
                skip_container=skip_container,
                echo=interactive_echo,
            )
        answer = prompt(
            f"\nType the project name ({config.project_name}) to confirm",
            default="",
            show_default=False,
        )
        if str(answer).strip() != config.project_name:
            raise GCOError("Confirmation did not match the project name; nothing was changed.")

    result: dict[str, Any] = {"status": "ok", "plan": plan.to_dict(), "steps": {}}
    steps = result["steps"]
    cycle_started = False
    in_place_cycle: InPlaceCycleResult | None = None
    resume = "gco upgrade --in-place --skip-checkout" if in_place else "gco upgrade --skip-checkout"
    try:
        runtime = require_container_runtime()

        if skip_checkout:
            steps["checkout"] = {"status": "skipped", "reason": "--skip-checkout"}
        else:
            if plan.already_at_target:
                steps["checkout"] = {"status": "already-at-target", "checked_out": plan.target.name}
            else:
                steps["checkout"] = checkout_release(root, plan.target, log=formatter.print_info)
            if plan.install.cli_editable_from_checkout:
                steps["python"] = refresh_python_install(root, log=formatter.print_info)
            else:
                steps["python"] = {
                    "status": "skipped",
                    "reason": "the running gco is not the editable install of this checkout",
                }
                formatter.print_warning(
                    f"The running gco ({plan.current_version}) is installed from "
                    f"{plan.install.cli_path}, not from this checkout; reinstall it from "
                    f"{plan.target.name} yourself once the upgrade finishes."
                )
            if plan.install.node_toolchain:
                steps["node"] = refresh_node_toolchain(root, log=formatter.print_info)
                if steps["node"].get("status") == "warning":
                    formatter.print_warning(steps["node"]["message"])

        if skip_container:
            steps["container"] = {"status": "skipped", "reason": "--skip-container"}
        elif plan.install.dev_image_present:
            steps["container"] = rebuild_dev_image(
                root, runtime=runtime, image=image, log=formatter.print_info
            )
            if steps["container"].get("status") == "warning":
                formatter.print_warning(steps["container"]["message"])
        else:
            steps["container"] = {
                "status": "skipped",
                "reason": f"image {image} is not present locally",
            }

        # A fresh manager: the checkout may have moved, and the CDK app it
        # synthesizes is now the new release's. Run-scoped --enable overrides
        # ride along exactly as they did for the plan.
        manager = get_stack_manager(config)
        if enable:
            manager.set_extra_cdk_context(dict(enable))

        def on_start(stack_name: str) -> None:
            formatter.print_info(f"  {stack_name}...")

        def on_complete(stack_name: str, success: bool) -> None:
            if success:
                formatter.print_success(f"  ✓ {stack_name}")
            else:
                formatter.print_error(f"  ✗ {stack_name} failed")

        def on_in_place_result(outcome: InPlaceStackResult) -> None:
            first, *rest = _in_place_lines(outcome)
            if outcome.stops:
                formatter.print_error(f"  {first}")
            else:
                formatter.print_success(f"  {first}")
            for line in rest:
                formatter.print_info(f"  {line}")

        cycle_started = True
        # CDK and the stack manager print to stdout; in JSON and YAML modes
        # that goes to stderr, so stdout holds only the document.
        with progress_to_stderr():
            if in_place:
                in_place_cycle = run_in_place_cycle(
                    manager,
                    token=in_place_change_set_token(plan.target),
                    on_stack_start=lambda stack: formatter.print_info(
                        f"  {stack}: preparing its change set..."
                    ),
                    on_stack_result=on_in_place_result,
                    log=formatter.print_info,
                    warn=formatter.print_warning,
                    cdk_context=dict(enable),
                )
                steps["stacks"] = in_place_cycle.to_dict()
            else:
                cycle = run_stack_cycle(
                    manager,
                    parallel=parallel,
                    max_workers=max_workers,
                    on_stack_start=on_start,
                    on_stack_complete=on_complete,
                    log=formatter.print_info,
                    warn=formatter.print_warning,
                    cdk_context=dict(enable),
                )
                steps["stacks"] = cycle.to_dict()
    except AssetPermissionError as e:
        # Both stack cycles check this before any stack changes; the checkout
        # and local install have already moved.
        formatter.print_error(str(e))
        what = "update the stacks" if in_place else "cycle the stacks"
        raise GCOError(
            f"No stack was changed. Once the modes are fixed, run '{resume}' to {what} on "
            "this checkout."
        ) from e
    except UpgradeError as e:
        raise GCOError(str(e)) from e
    except Exception as e:
        if cycle_started and in_place:
            reason = str(e).rstrip(".")
            formatter.print_error(
                f"Upgrade failed during the in-place stack cycle: {reason}. Each stack's change "
                "set runs only when it is safe, and nothing was torn down; fix the cause and "
                f"rerun '{resume}' to go on."
            )
        elif cycle_started:
            reason = str(e).rstrip(".")
            formatter.print_error(
                f"Upgrade failed during the stack cycle: {reason}. Stacks may be partly "
                "torn down or recreated; fix the cause and rerun "
                "'gco upgrade --skip-checkout' to finish the cycle (the teardown half is "
                "idempotent)."
            )
        else:
            formatter.print_error(f"Upgrade failed: {e}")
        sys.exit(1)

    if in_place_cycle is not None:
        _finish_in_place(formatter, result, in_place_cycle, plan, machine=machine)
        return

    if not cycle.ok:
        raise GCOError(
            f"Upgrade stopped during the {cycle.phase_failed} phase; failed stacks: "
            f"{', '.join(cycle.failed) or 'none reported'}. The checkout and local install are "
            f"already on {plan.target.name}; fix the cause and rerun 'gco upgrade --skip-checkout' "
            "to finish the stack cycle."
        )

    if machine:
        formatter.print(result)
        return

    formatter.print_success(f"Upgrade to {plan.target.name} complete.")
    formatter.print_info(f"  destroyed and recreated: {', '.join(cycle.destroyed) or 'none'}")
    formatter.print_info(f"  deployed: {', '.join(cycle.deployed) or 'none'}")
    formatter.print_info(
        "Restore any data you staged from the regional stacks now (see docs/UPGRADING.md). "
        "Open a new shell so `gco --version` reports the new release."
    )
