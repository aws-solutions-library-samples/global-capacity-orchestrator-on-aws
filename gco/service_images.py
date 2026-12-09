"""Discovery of the container images this repository builds.

There is deliberately no hand-kept list of service images anywhere in the
tree. Every in-cluster platform service is a stage of the one service
Dockerfile, ``service_images/Dockerfile.service``, built ``FROM`` its shared
``runtime`` stage and named after the image, and those stages *are* the
catalog: the regional stack (image assets), the CLI's maintained image
inventory, the CI build/scan matrix and the inventory guard test all read this
module, so adding a service is a matter of adding its stage.

Three image families are discovered, each from the tree rather than listed:

* **platform services** — the ``FROM runtime AS <service>`` stages of
  ``service_images/Dockerfile.service``, each built with ``--target <service>``
  and ``--build-arg SERVICE=<service>`` (the stage and the
  ``image-<service>`` dependency group the shared builder installs) and the
  repository root as context (they ``COPY`` shared ``gco/`` code);
* **container Lambdas** — ``lambda/<name>/Dockerfile``, built with the
  Lambda's own directory as context, or with the repository root when the
  Dockerfile copies repository paths (``COPY lambda/<name>/...``), as the TLS
  certificate manager's does to read ``requirements-lock.txt``
  (``*-build`` staging dirs are skipped);
* **root images** — ``Dockerfile.<name>`` at the repository root (today the
  contributor dev container and the dashboard), built from the root.

Run as a module to print the GitHub Actions matrix the container-scan job
consumes::

    python3 -m gco.service_images --github-matrix

The module uses only the standard library so CI can run it with the
runner's stock interpreter, before any dependency is installed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

#: Repository root (``gco/`` lives one level below it).
REPO_ROOT = Path(__file__).resolve().parents[1]

#: Directory holding the service Dockerfile and its build scripts.
SERVICE_DOCKERFILE_DIR = "service_images"

#: The one Dockerfile every in-cluster platform service image builds from.
SERVICE_DOCKERFILE = f"{SERVICE_DOCKERFILE_DIR}/Dockerfile.service"

#: The stage every service stage is built ``FROM``. A stage built from it is a
#: service image named after the stage; the builder and this stage are not.
SERVICE_BASE_STAGE = "runtime"

#: Build arg naming the service whose ``image-<service>`` dependency group the
#: shared builder stage installs. It always equals the target stage.
SERVICE_BUILD_ARG = "SERVICE"

_DOCKERFILE_PREFIX = "Dockerfile."

#: Image names double as ``gco/<name>`` ECR repository suffixes and CI cache
#: scopes, so they must be short DNS-style labels: a lowercase letter, then
#: lowercase letters and digits joined by single hyphens, at most 63
#: characters. ECR rejects a repository path segment that ends in a hyphen or
#: holds two in a row. ``cli.images.ImageManager`` applies the same rule to the
#: names of user images.
IMAGE_NAME_RE = re.compile(r"^(?=.{1,63}$)[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")

#: A ``FROM`` instruction: its base and optional stage name, after any
#: ``--flag`` options. Keywords are case-insensitive, as in Docker.
_FROM_INSTRUCTION_RE = re.compile(
    r"FROM\s+(?:--\S+\s+)*(?P<base>\S+)(?:\s+AS\s+(?P<stage>\S+))?", re.IGNORECASE
)


@dataclass(frozen=True)
class ImageBuild:
    """One buildable image: its short name, Dockerfile, build context and stage.

    ``target`` is the stage to build, empty for a Dockerfile's last stage.
    ``build_args`` holds newline-separated ``KEY=VALUE`` lines, the form the
    ``build-args`` input of docker/build-push-action takes, and is empty when
    the image needs none.
    """

    image: str
    dockerfile: str
    context: str
    target: str = ""
    build_args: str = ""


def service_build_args(service: str) -> dict[str, str]:
    """The build args that select ``service``'s dependency group in the builder stage.

    Pass them together with ``--target <service>``: the target picks the
    service's final stage, and these pick what the shared builder installs.
    """
    return {SERVICE_BUILD_ARG: service}


def _validated_name(name: str, source: Path) -> str:
    """Return ``name`` if it is a usable image name, else raise ``ValueError``.

    Discovery turns stage names, filenames and directory names into ECR
    repository suffixes, image tags and CI cache scopes, so a name that is not
    a short DNS-style label has to fail here rather than downstream in a
    registry or a workflow expression.
    """
    if not IMAGE_NAME_RE.fullmatch(name):
        raise ValueError(
            f"{source}: '{name}' is not a valid image name. Service stages must be "
            f"declared as FROM {SERVICE_BASE_STAGE} AS <name>, root images named "
            f"{_DOCKERFILE_PREFIX}<name> and container Lambdas must live in "
            f"lambda/<name>/, where <name> matches {IMAGE_NAME_RE.pattern} (it becomes the "
            "ECR repository suffix, the image tag and the CI cache scope)."
        )
    return name


#: A ``COPY``/``ADD`` instruction's arguments, after any ``--flag`` options.
_COPY_INSTRUCTION_RE = re.compile(r"(?:COPY|ADD)\s+(?:--\S+\s+)*(.+)", re.IGNORECASE)


def _lambda_build_context(lambda_dir: Path) -> str:
    """The build context of ``lambda/<name>/Dockerfile``, read from the Dockerfile.

    The repository root when any ``COPY`` or ``ADD`` source is a repository
    path under ``lambda/``, which only a root-context build can reach; the
    Lambda's own directory otherwise. Deriving it keeps the CI matrix building
    each image the way its CDK asset does, with no list to keep.
    """
    for line in (lambda_dir / "Dockerfile").read_text(encoding="utf-8").splitlines():
        match = _COPY_INSTRUCTION_RE.fullmatch(line.strip())
        if match is None:
            continue
        sources = match.group(1).split()[:-1]
        if any(source.startswith("lambda/") for source in sources):
            return "."
    return f"lambda/{lambda_dir.name}"


def _image_name(dockerfile: Path) -> str:
    """Derive the image name from a ``Dockerfile.<name>`` filename, validating it."""
    return _validated_name(dockerfile.name[len(_DOCKERFILE_PREFIX) :], dockerfile)


def discover_services(repo_root: Path = REPO_ROOT) -> list[str]:
    """Return every service image name: the service stages of the service Dockerfile.

    A service stage is one declared ``FROM runtime AS <service>``. Sorted by
    name so every consumer sees the same order; empty when the tree has no
    service Dockerfile. Raises ``ValueError`` for a stage name that is not a
    valid image name, for a name declared twice, for a service Dockerfile
    without any service stage, and for any other ``Dockerfile*`` file in
    ``service_images/``: one written the way services used to be added
    (``Dockerfile.<service>``) would otherwise never be built or scanned.
    """
    directory = repo_root / SERVICE_DOCKERFILE_DIR
    dockerfile = repo_root / SERVICE_DOCKERFILE
    for path in sorted(directory.glob("Dockerfile*")):
        if path.is_file() and path != dockerfile:
            raise ValueError(
                f"{path}: {SERVICE_DOCKERFILE_DIR}/ holds a single Dockerfile, "
                f"{dockerfile.name}. Add a service as a stage of it "
                f"(FROM {SERVICE_BASE_STAGE} AS <service>), not as a file of its own."
            )
    if not dockerfile.is_file():
        return []
    services: list[str] = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        match = _FROM_INSTRUCTION_RE.fullmatch(line.strip())
        if match is None or match["stage"] is None:
            continue
        if match["base"].lower() != SERVICE_BASE_STAGE:
            continue
        service = _validated_name(match["stage"], dockerfile)
        if service in services:
            raise ValueError(f"{dockerfile}: stage '{service}' is declared more than once")
        services.append(service)
    if not services:
        raise ValueError(
            f"{dockerfile}: no service stage found; each service is declared as "
            f"FROM {SERVICE_BASE_STAGE} AS <service>"
        )
    return sorted(services)


def discover_image_builds(repo_root: Path = REPO_ROOT) -> list[ImageBuild]:
    """Return every image the repository builds, services first.

    Platform services come from :func:`discover_services`, each built as its
    stage of the service Dockerfile; container Lambdas are every
    ``lambda/<name>/Dockerfile`` (skipping the generated ``*-build`` staging
    directories); root images are every ``Dockerfile.<name>`` at the
    repository root.
    """
    builds = [
        ImageBuild(
            image=service,
            dockerfile=SERVICE_DOCKERFILE,
            context=".",
            target=service,
            build_args="\n".join(
                f"{key}={value}" for key, value in service_build_args(service).items()
            ),
        )
        for service in discover_services(repo_root)
    ]
    for dockerfile in sorted((repo_root / "lambda").glob("*/Dockerfile")):
        lambda_dir = dockerfile.parent
        if lambda_dir.name.endswith("-build"):
            continue
        builds.append(
            ImageBuild(
                image=_validated_name(lambda_dir.name, lambda_dir),
                dockerfile=f"lambda/{lambda_dir.name}/Dockerfile",
                context=_lambda_build_context(lambda_dir),
            )
        )
    for dockerfile in sorted(repo_root.glob(f"{_DOCKERFILE_PREFIX}*")):
        if dockerfile.is_file():
            builds.append(
                ImageBuild(image=_image_name(dockerfile), dockerfile=dockerfile.name, context=".")
            )
    return builds


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: print discovered images as JSON.

    ``--github-matrix`` emits the ``include`` list for a GitHub Actions job
    matrix (one object per image with ``image``/``dockerfile``/``context``/
    ``target``/``build_args`` keys); without it the same list is
    pretty-printed for humans.
    """
    parser = argparse.ArgumentParser(description="List the container images this repo builds.")
    parser.add_argument(
        "--github-matrix",
        action="store_true",
        help="print a compact JSON list suitable for `fromJSON()` in a workflow matrix",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="repository root to scan (default: the checkout this module lives in)",
    )
    args = parser.parse_args(argv)
    rows = [asdict(build) for build in discover_image_builds(args.repo_root)]
    if not rows:
        print(f"no Dockerfiles discovered under {args.repo_root}", file=sys.stderr)
        return 1
    indent = None if args.github_matrix else 2
    print(json.dumps(rows, indent=indent))
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via subprocess in tests
    sys.exit(main())
