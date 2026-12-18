"""Commands for the dataset copies in each Region's persistent bucket."""

from typing import Any

import click

from ..config import GCOConfig
from ..errors import GCOError, GCOUsageError
from ..output import OutputFormatter, confirm, get_output_formatter

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)

#: The keys a table-mode plan or failure list shows per Region; -o json has all.
_SHOWN = 20
_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def _size(count: int) -> str:
    """``count`` bytes in the largest binary unit that keeps the number at 1 or more."""
    exponent = min((max(count, 1).bit_length() - 1) // 10, len(_UNITS) - 1)
    if exponent == 0:
        return f"{count} B"
    return f"{count / 1024**exponent:.1f} {_UNITS[exponent]}"


def _counted(totals: dict[str, int]) -> str:
    return f"{totals['objects']} ({_size(totals['bytes'])})"


def _with_size(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**row, "size": None if row["bytes"] is None else _size(row["bytes"])} for row in rows]


def _print_keys(label: str, lines: list[str], *, err: bool = False) -> None:
    for line in lines[:_SHOWN]:
        click.echo(f"    {label} {line}", err=err)
    if len(lines) > _SHOWN:
        click.echo(f"    ... and {len(lines) - _SHOWN} more (gco -o json lists them all)", err=err)


def _name_argument(ctx: click.Context, param: click.Parameter, value: str) -> str:
    from ..datasets import validate_name

    try:
        return validate_name(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def _source_argument(ctx: click.Context, param: click.Parameter, value: str) -> str:
    from ..datasets import parse_s3_uri

    try:
        parse_s3_uri(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc
    return value


@click.group()
@pass_config
def datasets(config: Any) -> None:
    """Copy S3 datasets into each Region's persistent bucket and find the copies."""


def _print_region(formatter: OutputFormatter, record: dict[str, Any], *, dry_run: bool) -> None:
    where = f"{record['region']} {record['s3_uri']}"
    if record["error"]:
        formatter.print_error(f"{where}: {record['error']}")
        return
    copied, skipped, deleted = (_counted(record[key]) for key in ("copied", "skipped", "deleted"))
    if dry_run:
        formatter.print_info(f"{where}: would copy {copied}, skip {skipped}, delete {deleted}")
        _print_keys(
            "copy",
            [
                f"{item['key']} ({_size(item['bytes'])}, {item['reason']})"
                for item in record["planned_copies"]
            ],
        )
        _print_keys(
            "delete",
            [f"{item['key']} ({_size(item['bytes'])})" for item in record["planned_deletes"]],
        )
        return
    summary = f"{where}: copied {copied}, skipped {skipped}, deleted {deleted}"
    if record["ok"]:
        formatter.print_success(summary)
        return
    formatter.print_error(f"{summary}, failed {_counted(record['failed'])}; no manifest written")
    _print_keys(
        "failed",
        [f"{item['action']} {item['key']}: {item['error']}" for item in record["failures"]],
        err=True,
    )


@datasets.command("sync")
@click.argument("name", callback=_name_argument)
@click.argument("source_uri", metavar="SOURCE_S3_URI", callback=_source_argument)
@click.option(
    "--region",
    "-r",
    "regions",
    multiple=True,
    help="Region whose persistent bucket gets a copy; repeat it for more Regions",
)
@click.option(
    "--all-regions",
    is_flag=True,
    help="Copy into every Region of deployment_regions.regional in cdk.json",
)
@click.option(
    "--delete",
    is_flag=True,
    help="Also delete the objects of a copy that the source no longer has (never the manifest)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the plan without copying, deleting or writing anything",
)
@click.option(
    "--workers",
    type=click.IntRange(1, 64),
    default=8,
    show_default=True,
    help="Copy requests at once in each Region",
)
@pass_config
def datasets_sync(
    config: Any,
    name: str,
    source_uri: str,
    regions: tuple[str, ...],
    all_regions: bool,
    delete: bool,
    dry_run: bool,
    workers: int,
) -> None:
    """Copy SOURCE_S3_URI into datasets/NAME/ of each Region's persistent bucket.

    The copies are server-side: S3 copies the objects, and none of their
    bytes pass through this machine. SOURCE_S3_URI is read as a folder
    (s3://bucket/train names the objects under train/), in any bucket you can
    read, in any Region. A rerun copies only the objects a copy lacks, whose
    size differs, or that are newer at the source. A Region whose sync had no
    failures gets the manifest datasets/NAME/.gco-dataset.json, written last.
    The command exits non-zero when anything failed; running it again retries
    what failed.

    \b
    Examples:
        gco datasets sync imagenet s3://my-datasets/imagenet/ -r us-east-1 -r us-west-2
        gco datasets sync imagenet s3://my-datasets/imagenet/ --all-regions --dry-run
        gco datasets sync imagenet s3://my-datasets/imagenet/ --all-regions --delete
        gco -o json datasets sync imagenet s3://my-datasets/imagenet/ -r us-east-1
    """
    if all_regions and regions:
        raise GCOUsageError("Use -r/--region or --all-regions, not both")
    if not all_regions and not regions:
        raise GCOUsageError("Name a Region with -r/--region (repeatable), or use --all-regions")
    from ..datasets import get_dataset_manager

    formatter = get_output_formatter(config)
    try:
        manager = get_dataset_manager(config)
        targets = manager.regions() if all_regions else list(regions)
        action = "Planning" if dry_run else "Syncing"
        formatter.print_info(f"{action} dataset '{name}' in {', '.join(targets)}...")
        result = manager.sync(
            name, source_uri, targets, delete=delete, dry_run=dry_run, workers=workers
        )
    except Exception as exc:
        raise GCOError(f"Failed to sync dataset '{name}': {exc}") from exc

    for record in result["regions"]:
        if record["expiration_warning"]:
            formatter.print_warning(record["expiration_warning"])
    if config.output_format != "table":
        formatter.print(result)
    else:
        formatter.print_info(
            f"Source {result['source']} ({result['source_region']}): "
            f"{result['source_objects']} object(s), {_size(result['source_bytes'])}"
        )
        if dry_run:
            formatter.print_info("Dry run: nothing was copied, deleted or written")
        for record in result["regions"]:
            _print_region(formatter, record, dry_run=dry_run)
    if result["failed_regions"]:
        raise GCOError(
            f"Dataset '{name}' did not sync in {', '.join(result['failed_regions'])}; "
            "run the same command again to retry what failed"
        )


@datasets.command("list")
@click.option(
    "--region",
    "-r",
    help="Only this Region (default: every Region of deployment_regions.regional)",
)
@pass_config
def datasets_list(config: Any, region: str | None) -> None:
    """List the datasets in each Region's persistent bucket.

    A copy without a manifest is listed as incomplete: its last sync failed
    or is still running.

    \b
    Examples:
        gco datasets list
        gco datasets list -r us-east-1
        gco -o json datasets list
    """
    from ..datasets import get_dataset_manager

    formatter = get_output_formatter(config)
    try:
        rows, missing = get_dataset_manager(config).list_datasets(region)
    except Exception as exc:
        raise GCOError(f"Failed to list datasets: {exc}") from exc
    for message in missing.values():
        formatter.print_warning(message)
    if config.output_format != "table":
        formatter.print(rows)
        return
    if not rows:
        formatter.print_info("No datasets found. Copy one with 'gco datasets sync'")
        return
    formatter.print(
        _with_size(rows),
        columns=["region", "name", "state", "objects", "size", "synced_at", "source"],
    )


@datasets.command("status")
@click.argument("name", callback=_name_argument)
@pass_config
def datasets_status(config: Any, name: str) -> None:
    """Show the copy of one dataset in every Region with a persistent bucket.

    Each copy is complete (it has a manifest), incomplete (objects without a
    manifest) or absent. The notes say when the complete copies come from
    different sources or hold different counts.

    \b
    Examples:
        gco datasets status imagenet
        gco -o json datasets status imagenet
    """
    from ..datasets import get_dataset_manager

    formatter = get_output_formatter(config)
    try:
        result = get_dataset_manager(config).status(name)
    except Exception as exc:
        raise GCOError(f"Failed to read dataset '{name}': {exc}") from exc
    for message in result["regions_without_bucket"].values():
        formatter.print_warning(message)
    if config.output_format != "table":
        formatter.print(result)
        return
    if result["regions"]:
        formatter.print(
            _with_size(result["regions"]),
            columns=["region", "state", "objects", "size", "synced_at", "source"],
        )
    for note in result["notes"]:
        formatter.print_warning(note)


@datasets.command("uri")
@click.argument("name", callback=_name_argument)
@click.option("--region", "-r", required=True, help="Region of the copy")
@pass_config
def datasets_uri(config: Any, name: str, region: str) -> None:
    """Print the S3 URI of a dataset's copy in one Region, for job manifests.

    The URI names the copy whether or not it is there yet (gco datasets
    status says), and it stays the same across gco upgrade.

    \b
    Examples:
        gco datasets uri imagenet -r us-east-1
        gco -o json datasets uri imagenet -r us-east-1
    """
    from ..datasets import get_dataset_manager

    formatter = get_output_formatter(config)
    try:
        uri = get_dataset_manager(config).uri(name, region)
    except Exception as exc:
        raise GCOError(f"Failed to find the copy of dataset '{name}' in {region}: {exc}") from exc
    if config.output_format == "table":
        click.echo(uri)
    else:
        formatter.print({"name": name, "region": region, "s3_uri": uri})


@datasets.command("delete")
@click.argument("name", callback=_name_argument)
@click.option("--region", "-r", required=True, help="Region whose copy is deleted")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def datasets_delete(config: Any, name: str, region: str, yes: bool) -> None:
    """Delete a dataset's copy in one Region.

    The manifest goes first, so the copy reads as incomplete at once, then
    every other object under datasets/NAME/. The bucket is versioned: each
    object gets a delete marker, and S3 keeps its last version as a
    noncurrent version for 30 days before it expires. Copies in other
    Regions stay.

    \b
    Examples:
        gco datasets delete imagenet -r us-west-2
        gco datasets delete imagenet -r us-west-2 -y
    """
    from ..datasets import get_dataset_manager

    formatter = get_output_formatter(config)
    try:
        manager = get_dataset_manager(config)
        plan = manager.plan_delete(name, region)
        if plan.object_count and not yes:
            confirm(
                f"Delete the copy of dataset '{name}' in {region}: "
                f"{plan.object_count} object(s), {_size(plan.total_bytes)}?",
                abort=True,
            )
        result = manager.delete(plan)
    except click.Abort:
        raise
    except Exception as exc:
        raise GCOError(f"Failed to delete dataset '{name}' in {region}: {exc}") from exc

    if not plan.object_count:
        formatter.print_warning(f"No copy of dataset '{name}' in {region}")
    if config.output_format != "table":
        formatter.print(result)
    elif plan.object_count and not result["failures"]:
        formatter.print_success(
            f"Deleted {result['objects_deleted']} object(s) "
            f"({_size(result['bytes_deleted'])}) of dataset '{name}' in {region}"
        )
    if result["failures"]:
        _print_keys(
            "failed",
            [f"{item['key']}: {item['error']}" for item in result["failures"]],
            err=True,
        )
        raise GCOError(
            f"{len(result['failures'])} object(s) of dataset '{name}' in {region} were not "
            "deleted; run the same command again"
        )
