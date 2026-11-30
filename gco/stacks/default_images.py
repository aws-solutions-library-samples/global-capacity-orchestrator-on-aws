"""The default container images that GCO's code, examples and docs name.

``default_images.json`` beside this module pins each image that is repeated
across the tree: the vLLM, SGLang and Triton serving images; the Python,
BusyBox, CUDA and Neuron monitor images of the example Jobs; the PyTorch image
of the shipped Kubeflow Trainer runtime and the training examples; the Ray
image of the RayCluster example; and the MariaDB image of the Slurm
accounting database and its backup. Code reads a pin through
:func:`default_image`. The copies that cannot import it (the YAML examples and
kubectl-applier manifests, the Markdown, the demo and client scripts, and the
docstrings and help text that show an image) are kept on the pinned tags by
``scripts/sync_image_refs.py``, and ``tests/test_default_images.py`` fails
while one differs. The monthly dependency scan reads the file to report a
newer upstream tag (``extract_default_images`` in
``.github/scripts/lib_dependency_scan.sh``).

Bumping an image is one edit of the JSON file followed by
``python scripts/sync_image_refs.py --write``; CONTRIBUTING.md ("Bumping a
default container image") lists the PyTorch, Ray and MariaDB pins, which
need a step more.

The pins live in ``gco/stacks/`` because the platform service images copy
``gco/`` without ``gco/stacks/``, so a bump does not rebuild them. The PyTorch
pin is the exception: the job template API's request example in
``gco/services/api_shared.py``, which every service image ships, is one of its
copies. The module uses only the standard library, so importing it costs one
small file read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

#: The pins, shipped as package data (``[tool.setuptools.package-data]``).
DEFAULT_IMAGES_PATH = Path(__file__).resolve().with_name("default_images.json")

#: An image's name: lowercase letters and digits joined by single dashes.
_NAME_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
#: A repository as an image reference spells it: lowercase path components,
#: the first of which may be a registry host with a port.
_REPOSITORY_RE = re.compile(
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*"
)
#: A tag that names a release: Docker's tag grammar, starting with a version
#: number (``v0.32.0``, ``3.14.9-slim``, ``26.09-py3``). A moving tag such as
#: ``latest`` or ``nightly`` cannot be a default.
_TAG_RE = re.compile(r"v?[0-9][A-Za-z0-9_.-]{0,126}")
_FIELDS = frozenset({"repository", "tag", "description"})


@dataclass(frozen=True)
class DefaultImage:
    """One pinned default image."""

    name: str
    repository: str
    tag: str
    description: str

    @property
    def reference(self) -> str:
        """The ``repository:tag`` that a manifest or ``--image`` names."""
        return f"{self.repository}:{self.tag}"


def parse_default_images(document: object, source: str) -> Mapping[str, DefaultImage]:
    """Return the images a parsed ``default_images.json`` pins, keyed by name.

    ``source`` names the file in error messages. Raises ``ValueError`` unless
    ``document`` is an object whose non-empty ``images`` object maps each name
    to exactly a ``repository``, a release ``tag`` and a ``description``.
    Other top-level keys (the ``_comment``) are ignored.
    """
    images = document.get("images") if isinstance(document, dict) else None
    if not isinstance(images, dict) or not images:
        raise ValueError(f"{source}: expected an object with a non-empty 'images' object")
    parsed: dict[str, DefaultImage] = {}
    for name, entry in images.items():
        where = f"{source}: images.{name}"
        if not _NAME_RE.fullmatch(name):
            raise ValueError(f"{where}: a name is lowercase letters and digits joined by '-'")
        if not isinstance(entry, dict) or set(entry) != _FIELDS:
            raise ValueError(f"{where}: expected exactly the keys {', '.join(sorted(_FIELDS))}")
        repository, tag, description = entry["repository"], entry["tag"], entry["description"]
        if not isinstance(repository, str) or not _REPOSITORY_RE.fullmatch(repository):
            raise ValueError(f"{where}.repository: not an image repository: {repository!r}")
        if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
            raise ValueError(
                f"{where}.tag: not a release tag (a moving tag such as 'latest' cannot be "
                f"a default): {tag!r}"
            )
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"{where}.description: expected a non-empty string")
        parsed[name] = DefaultImage(name, repository, tag, description)
    return MappingProxyType(parsed)


def load_default_images(path: Path = DEFAULT_IMAGES_PATH) -> Mapping[str, DefaultImage]:
    """Read and validate the pins in ``path`` (the shipped file by default)."""
    return parse_default_images(json.loads(path.read_text(encoding="utf-8")), source=str(path))


#: Every pinned default image, by name.
DEFAULT_IMAGES: Mapping[str, DefaultImage] = load_default_images()


def default_image(name: str) -> str:
    """Return the pinned ``repository:tag`` of the default image called ``name``.

    Raises ``KeyError`` for a name the file does not pin.
    """
    return DEFAULT_IMAGES[name].reference
