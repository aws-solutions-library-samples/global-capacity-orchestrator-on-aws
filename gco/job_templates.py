"""Job template rendering, shared by the API that runs a template and the CLI that reads one.

``POST /api/v1/jobs/from-template/{name}``
(:mod:`gco.services.api_routes.templates`) renders a stored template into the
manifest it submits. ``gco templates run --auto-region``
(:mod:`cli.commands.templates_cmd`) renders the same template first, to read
the GPUs the job requests and whether it is routed to SageMaker HyperPod
before it ranks the Regions. Both call the two functions here, so the manifest
the CLI ranks Regions for is the manifest the API submits.

It is standard library only, like :mod:`gco.job_envelope`: the CLI imports it
without FastAPI or the Kubernetes client, which the service module that used
to hold the substitution needs.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any, cast

__all__ = ["apply_template_parameters", "template_parameters"]


def template_parameters(
    defaults: Mapping[str, Any] | None,
    overrides: Mapping[str, Any] | None,
    job_name: str,
) -> dict[str, Any]:
    """The parameters a job from a template is rendered with.

    The template's defaults, then the caller's overrides, then ``name``, which
    is always the job's name.
    """
    return {**(defaults or {}), **(overrides or {}), "name": job_name}


def apply_template_parameters(
    manifest: dict[str, Any], parameters: Mapping[str, Any]
) -> dict[str, Any]:
    """Apply parameter substitutions to a manifest template.

    Every ``{{ key }}`` in a string (a value or a mapping key) becomes
    ``str(parameters[key])``, verbatim and in one pass: a value is text inside
    the string that held its placeholder, so quotes and backslashes in it stay
    as written, it cannot add structure to the manifest, and a placeholder
    inside a value is not expanded. Placeholders without a parameter stay as
    they are. Returns a new manifest; the template is not modified.
    """
    if not parameters:
        return copy.deepcopy(manifest)
    rendered = {key: str(value) for key, value in parameters.items()}
    placeholder = re.compile(
        r"\{\{\s*(" + "|".join(re.escape(key) for key in rendered) + r")\s*\}\}"
    )

    def substitute(node: Any) -> Any:
        if isinstance(node, str):
            return placeholder.sub(lambda match: rendered[match.group(1)], node)
        if isinstance(node, dict):
            return {substitute(key): substitute(value) for key, value in node.items()}
        if isinstance(node, list):
            return [substitute(item) for item in node]
        return node

    return cast(dict[str, Any], substitute(manifest))
