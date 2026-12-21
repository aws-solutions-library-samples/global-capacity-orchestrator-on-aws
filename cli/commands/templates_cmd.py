"""Job template commands."""

from typing import Any

import click

from ..config import GCOConfig
from ..errors import GCOError
from ..output import confirm, get_output_formatter
from .capacity_cmd import check_auto_region_data, data_option, data_size_option, dataset_option

pass_config = click.make_pass_decorator(GCOConfig, ensure=True)


@click.group()
@pass_config
def templates(config: Any) -> None:
    """Manage job templates.

    Templates are reusable job configurations stored in DynamoDB.
    They support parameter substitution using {{parameter}} syntax.
    """


@templates.command("list")
@click.option("--region", "-r", help="Region to query (any region works)")
@pass_config
def templates_list(config: Any, region: Any) -> None:
    """List all job templates.

    \b
    Examples:
        gco templates list
    """
    formatter = get_output_formatter(config)

    try:
        from ..aws_client import get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        result = aws_client.call_api(
            method="GET",
            path="/api/v1/templates",
            region=query_region,
        )

        if config.output_format == "table":
            templates_data = result.get("templates", [])
            if not templates_data:
                formatter.print_info("No templates found")
                return

            print(f"\n  Job Templates ({result.get('count', 0)} total)")
            print("  " + "-" * 70)
            print("  NAME                          DESCRIPTION                    CREATED")
            print("  " + "-" * 70)
            for t in templates_data:
                name = t.get("name", "")[:28]
                desc = (t.get("description") or "")[:28]
                created = (t.get("created_at") or "")[:19]
                print(f"  {name:<30} {desc:<30} {created}")
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to list templates: {e}") from e


@templates.command("get")
@click.argument("name")
@click.option("--region", "-r", help="Region to query (any region works)")
@pass_config
def templates_get(config: Any, name: Any, region: Any) -> None:
    """Get details of a specific template.

    \b
    Examples:
        gco templates get gpu-training-template
    """
    formatter = get_output_formatter(config)

    try:
        from ..aws_client import api_path_segment, get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        result = aws_client.call_api(
            method="GET",
            path=f"/api/v1/templates/{api_path_segment(name)}",
            region=query_region,
        )

        template = result.get("template", {})

        if config.output_format == "table":
            print(f"\n  Template: {template.get('name')}")
            print("  " + "-" * 50)
            print(f"  Description: {template.get('description') or 'N/A'}")
            print(f"  Created:     {template.get('created_at')}")
            print(f"  Updated:     {template.get('updated_at')}")

            params = template.get("parameters", {})
            if params:
                print("\n  Default Parameters:")
                for k, v in params.items():
                    print(f"    {k}: {v}")

            print("\n  Manifest:")
            import json

            print(json.dumps(template.get("manifest", {}), indent=4))
        else:
            formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to get template: {e}") from e


@templates.command("create")
@click.argument("manifest_path", type=click.Path(exists=True))
@click.option("--name", "-n", required=True, help="Template name")
@click.option("--description", "-d", help="Template description")
@click.option("--param", "-p", multiple=True, help="Default parameter (key=value)")
@click.option("--region", "-r", help="Region to use (any region works)")
@pass_config
def templates_create(
    config: Any, manifest_path: Any, name: Any, description: Any, param: Any, region: Any
) -> None:
    """Create a new job template from a manifest file.

    The manifest can contain {{parameter}} placeholders that will be
    substituted when creating jobs from the template.

    \b
    Examples:
        gco templates create job.yaml --name gpu-template -d "GPU training template"
        gco templates create job.yaml -n my-template -p image=pytorch/pytorch:2.15.0-cuda13.4-cudnn9-runtime -p gpus=4
    """
    import yaml

    formatter = get_output_formatter(config)

    # Parse parameters
    parameters = {}
    for p in param:
        if "=" in p:
            k, v = p.split("=", 1)
            parameters[k] = v

    try:
        # Load manifest
        with open(manifest_path, encoding="utf-8") as f:
            manifest = yaml.safe_load(f)

        from ..aws_client import get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        result = aws_client.call_api(
            method="POST",
            path="/api/v1/templates",
            region=query_region,
            body={
                "name": name,
                "description": description,
                "manifest": manifest,
                "parameters": parameters if parameters else None,
            },
        )

        formatter.print_success(f"Template '{name}' created successfully")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to create template: {e}") from e


@templates.command("delete")
@click.argument("name")
@click.option("--region", "-r", help="Region to use (any region works)")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation")
@pass_config
def templates_delete(config: Any, name: Any, region: Any, yes: Any) -> None:
    """Delete a job template.

    \b
    Examples:
        gco templates delete old-template
        gco templates delete old-template -y
    """
    formatter = get_output_formatter(config)

    if not yes:
        confirm(f"Delete template '{name}'?", abort=True)

    try:
        from ..aws_client import api_path_segment, get_aws_client

        aws_client = get_aws_client(config)

        query_region = region or (config.default_region if config.use_regional_api else None)
        result = aws_client.call_api(
            method="DELETE",
            path=f"/api/v1/templates/{api_path_segment(name)}",
            region=query_region,
        )

        formatter.print_success(f"Template '{name}' deleted")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to delete template: {e}") from e


@templates.command("run")
@click.argument("template_name")
@click.option("--name", "-n", required=True, help="Job name")
@click.option("--namespace", default="gco-jobs", help="Kubernetes namespace")
@click.option("--param", "-p", multiple=True, help="Parameter override (key=value)")
@click.option(
    "--region",
    "-r",
    help="Region to run the job in (required unless --auto-region picks one by capacity)",
)
@click.option(
    "--auto-region",
    is_flag=True,
    help=(
        "Run the job in the deployed Region that ranks highest on capacity for the rendered "
        "template (one routed to SageMaker HyperPod is placed only where HyperPod is "
        "deployed); ignored with --region"
    ),
)
@data_option
@dataset_option
@data_size_option
@pass_config
def templates_run(
    config: Any,
    template_name: Any,
    name: Any,
    namespace: Any,
    param: Any,
    region: Any,
    auto_region: Any,
    data_uris: tuple[str, ...],
    dataset_names: tuple[str, ...],
    data_size_gb: float | None,
) -> None:
    """Create and run a job from a template.

    A rendered manifest the API rejects (untrusted registry, namespace not
    allowed, over a resource cap) exits 1 with each validation error.

    The job runs in the Region --region names. --auto-region ranks the
    deployed Regions on capacity instead: it reads the template, renders it
    with its default parameters and the --param overrides as the API will,
    and ranks the Regions for the GPUs and the SageMaker HyperPod routing of
    the result, as gco jobs submit-sqs --auto-region does for a manifest.
    With it, --data (an S3 URI) and --dataset (a gco datasets dataset) name
    the input the job reads, and the ranking weighs what each Region would
    have to move of it.

    \b
    Examples:
        gco templates run gpu-template --name my-job --region us-east-1
        gco templates run gpu-template -n my-job -r us-east-1 -p image=custom:v1
        gco templates run gpu-template -n my-job --auto-region -p gpus=4
    """
    formatter = get_output_formatter(config)
    if not region and not auto_region:
        raise click.UsageError(
            "Name the Region to run the job in with --region, or pass --auto-region to pick "
            "one by capacity"
        )
    check_auto_region_data(auto_region, data_uris, dataset_names, data_size_gb)

    # Parse parameters
    parameters = {}
    for p in param:
        if "=" in p:
            k, v = p.split("=", 1)
            parameters[k] = v

    try:
        from ..aws_client import api_path_segment, get_aws_client

        aws_client = get_aws_client(config)

        if auto_region and not region:
            from gco.job_templates import apply_template_parameters, template_parameters

            from ..capacity import manifest_placement
            from .jobs_cmd import select_region_by_capacity

            # Rank the Regions for the manifest the API will submit: the
            # template rendered with the same parameters, in the same order.
            stored = (
                aws_client.call_api(
                    method="GET",
                    path=f"/api/v1/templates/{api_path_segment(template_name)}",
                    region=config.default_region if config.use_regional_api else None,
                ).get("template")
                or {}
            )
            rendered = apply_template_parameters(
                stored.get("manifest") or {},
                template_parameters(stored.get("parameters"), parameters, name),
            )
            region = select_region_by_capacity(
                config,
                formatter,
                manifest_placement([rendered]),
                data_uris=data_uris,
                dataset_names=dataset_names,
                data_size_gb=data_size_gb,
                subject="Template",
            )

        result = aws_client.call_api(
            method="POST",
            path=f"/api/v1/jobs/from-template/{api_path_segment(template_name)}",
            region=region,
            body={
                "name": name,
                "namespace": namespace,
                "parameters": parameters if parameters else None,
            },
        )

        # The API answers 201 only when the job was created; a rejected
        # manifest is a 400 whose ``errors`` list call_api puts in the
        # exception message, reported below.
        formatter.print_success(f"Job '{name}' created from template '{template_name}'")
        formatter.print(result)

    except Exception as e:
        raise GCOError(f"Failed to run template: {e}") from e
