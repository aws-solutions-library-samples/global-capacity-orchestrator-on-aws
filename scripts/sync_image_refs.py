#!/usr/bin/env python3
"""Keep every copy of a default container image on its pinned tag.

``gco/stacks/default_images.json`` pins each default image (see
``gco/stacks/default_images.py``). Code reads the pins. The copies that
cannot (the YAML examples and manifests, the Markdown, the demo and client
scripts, and the docstrings and help text that show an image) are text, and
this script keeps them in step::

    python scripts/sync_image_refs.py --check   # list what differs from the pins
    python scripts/sync_image_refs.py --write   # move the copies to the pinned tag

``tests/test_default_images.py`` runs the check, so a bump without
``--write`` fails CI.

A copy is a ``<repository>:<tag>`` reference in a file ``git ls-files``
lists, outside the paths in ``ALLOWED``, where:

* the repository is a pinned one in any spelling that names the same image. A
  Docker Hub repository is also ``docker.io/<repository>``, and an official
  image such as ``python`` is also ``library/python``, ``docker.io/python``,
  ``docker.io/library/python`` and ``public.ecr.aws/docker/library/python``
  (Amazon ECR Public's mirror, which publishes the same tags), whichever of
  them the pin spells;
* the tag is the pin's variant: after the release number, the rest of the tag
  must match the pin's with digits ignored. ``3.13.4-slim`` is a copy of a
  ``3.14.9-slim`` pin and ``13.4.2-base-ubuntu22.04`` one of
  ``13.4.3-base-ubuntu24.04``, while ``3.14`` (the full image) and
  ``1.38.0-musl`` (another build) are other images;
* the release number has at least as many parts as the pin's, in any values:
  ``v0.31.0``, ``v0.10.1.1`` and ``v0.6.1.post1`` are copies of a ``v0.32.0``
  pin. A shorter one is a floating tag that follows its own release line, so
  ``3.14-slim`` is not a copy of ``3.14.9-slim``;
* the tag is not pinned by digest. Moving the tag of ``<tag>@sha256:...``
  would break the reference, so a digest pin is a pin of its own (the
  dependency scan compares the smoke manifests' digests with their tags).

A copy that must keep its tag (history, or a pin of its own) gets an
``ALLOWED`` entry with the reason, rather than a spelling that hides it.

Every other reference to a pinned repository outside ``ALLOWED`` that is not
pinned by digest fails the check as well: one whose tag is another variant,
or has a shorter release number or none. Such a tag names another build on
purpose or by mistake (``12.0-base`` beside a ``13.4.3-base-ubuntu24.04`` pin
is a tag Docker Hub never published), and ``--write`` cannot tell which, so
it leaves the reference to a person: put it on the pinned tag, or give its
path an ``OTHER_TAGS`` entry with the reason. Copies in such a path still
follow their pins.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gco.stacks.default_images import DefaultImage

REPO_ROOT = Path(__file__).resolve().parent.parent
PINS_FILE = "gco/stacks/default_images.json"
WRITE_COMMAND = "python scripts/sync_image_refs.py --write"


@dataclass(frozen=True)
class Allowed:
    """Paths that an ``ALLOWED`` or ``OTHER_TAGS`` entry covers, and why.

    The check leaves ``ALLOWED`` paths alone, and lets ``OTHER_TAGS`` paths name
    a pinned image on a tag that is not a copy of its pin. ``glob`` is matched
    against the repository-relative POSIX path with
    :meth:`pathlib.PurePath.full_match` (``**`` spans directories). With
    ``images`` empty the entry covers every pinned image; otherwise only the
    images it names.
    """

    glob: str
    reason: str
    images: frozenset[str] = field(default_factory=frozenset)


ALLOWED: tuple[Allowed, ...] = (
    Allowed(
        "tests/**",
        "Test inputs, where any tag is valid. A test that checks a shipped default "
        f"reads {PINS_FILE}.",
    ),
    Allowed(
        ".github/**",
        "CI's own image pins and fixtures, the dependency scanner's test inputs and "
        "examples, and CVE notes about past base images.",
    ),
    Allowed("diagrams/**", "Generated from the sources by diagrams/generate.py."),
    Allowed("**/Dockerfile*", "Dependabot bumps the FROM lines."),
    Allowed("**/*.cast", "Recorded terminal sessions."),
    Allowed("docs/UPGRADING.md", "Upgrade notes name the tags of past releases."),
    Allowed(PINS_FILE, "The pins themselves."),
)

#: The paths that name a pinned image on a tag that is not a copy of its pin
#: on purpose, each with the images it names that way. Anywhere else outside
#: ``ALLOWED`` such a reference fails the check.
OTHER_TAGS: tuple[Allowed, ...] = (
    Allowed(
        "docs/TROUBLESHOOTING.md",
        "Advice that compares the slim and the full Python image by their floating tags.",
        frozenset({"python"}),
    ),
    Allowed(
        "dockerfiles/**",
        "The service images' README and rootfs builder name their Python base by the "
        "tag pattern X.Y.Z-slim; Dependabot moves the Dockerfile's FROM line.",
        frozenset({"python"}),
    ),
    Allowed(
        "gco/services/api_shared.py",
        "The job template API's request example, part of the OpenAPI documents the services serve.",
        frozenset({"pytorch"}),
    ),
    Allowed(
        "docs/openapi/*.json",
        "Generated from the services' OpenAPI schemas, gco/services/api_shared.py's "
        "examples among them.",
        frozenset({"pytorch"}),
    ),
)

#: A release number at the start of a tag: ``v0.32.0``, ``3.14.9``,
#: ``26.09``, ``v0.6.1.post1``, ``v0.33.0rc1``.
_RELEASE_RE = re.compile(r"v?([0-9]+(?:\.[0-9]+)*)(?:\.post[0-9]+|rc[0-9]+)?")
_DIGITS_RE = re.compile(r"[0-9]+")
#: A tag as Docker spells one, without trailing punctuation: ``v0.32.0.`` at
#: the end of a sentence is ``v0.32.0``.
_TAG = r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?"
#: What may come right before a repository: anything that cannot continue a
#: longer repository name, or a ``docker://`` transport or ``${VAR:-`` default.
_BEFORE = r"(?:(?<=://)|(?<=:-)|(?<![A-Za-z0-9_./-]))"
#: Amazon ECR Public's mirror of the Docker Official Images, which publishes
#: the same tags under ``public.ecr.aws/docker/library/<name>``.
_ECR_PUBLIC_LIBRARY = "public.ecr.aws/docker/library/"


def tag_shape(tag: str) -> tuple[int, str]:
    """Return the parts of ``tag``'s release number and the rest with digits as ``0``.

    ``v0.32.0`` is ``(3, "")``, ``3.14.9-slim`` is ``(3, "-slim")`` and
    ``13.4.3-base-ubuntu24.04`` is ``(3, "-base-ubuntu0.0")``. A tag without
    a release number, such as ``latest``, has zero parts.
    """
    match = _RELEASE_RE.match(tag)
    if match is None:
        return 0, _DIGITS_RE.sub("0", tag)
    return match.group(1).count(".") + 1, _DIGITS_RE.sub("0", tag[match.end() :])


def is_copy(tag: str, pinned: str) -> bool:
    """Whether ``tag`` is a copy of the ``pinned`` tag (see the module docstring)."""
    parts, variant = tag_shape(tag)
    pinned_parts, pinned_variant = tag_shape(pinned)
    return parts >= pinned_parts and variant == pinned_variant


def spellings(repository: str) -> tuple[str, ...]:
    """Every spelling of ``repository`` that names the same image, itself first."""
    official = repository.removeprefix(_ECR_PUBLIC_LIBRARY)
    if official != repository and "/" not in official:
        return (repository, *(other for other in spellings(official) if other != repository))
    first, slash, _ = repository.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        return (repository,)
    if slash:
        return (repository, f"docker.io/{repository}")
    return (
        repository,
        f"library/{repository}",
        f"docker.io/{repository}",
        f"docker.io/library/{repository}",
        f"{_ECR_PUBLIC_LIBRARY}{repository}",
    )


@dataclass(frozen=True)
class _Reference:
    """A ``<repository>:<tag>`` reference in a file to a pinned image."""

    path: str
    line: int
    #: The repository as the file spells it.
    repository: str
    tag: str
    image: DefaultImage


@dataclass(frozen=True)
class Copy(_Reference):
    """A reference in a file to a pinned image, on the pinned tag or not."""

    @property
    def stale(self) -> bool:
        """Whether the copy is on another tag than the pin's."""
        return self.tag != self.image.tag

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.repository}:{self.tag} (pinned: {self.image.tag})"


@dataclass(frozen=True)
class OtherTag(_Reference):
    """A reference in a file to a pinned image on a tag that is not a copy of the pin."""

    def __str__(self) -> str:
        return (
            f"{self.path}:{self.line}: {self.repository}:{self.tag} "
            f"(pinned: {self.image.tag}; not a copy of it)"
        )


def _line(text: str, match: re.Match[str]) -> int:
    """The 1-based line of ``text`` that ``match`` starts on."""
    return text.count("\n", 0, match.start()) + 1


class ReferenceFinder:
    """Finds the references to pinned images in a file's text, copies or not."""

    def __init__(self, pins: Mapping[str, DefaultImage]) -> None:
        self._images: dict[str, DefaultImage] = {}
        for image in pins.values():
            for spelling in spellings(image.repository):
                other = self._images.setdefault(spelling, image)
                if other is not image:
                    raise ValueError(f"{spelling} is pinned twice: {other.name} and {image.name}")
        alternatives = "|".join(
            re.escape(spelling) for spelling in sorted(self._images, key=len, reverse=True)
        )
        self._pattern = re.compile(
            rf"{_BEFORE}(?P<repository>{alternatives}):(?P<tag>{_TAG})(?P<digest>@)?"
        )

    def _copy_of(self, match: re.Match[str]) -> DefaultImage | None:
        """The pinned image ``match`` is a copy of, or ``None`` (see the module docstring)."""
        image = self._images[match["repository"]]
        if match["digest"] or not is_copy(match["tag"], image.tag):
            return None
        return image

    def copies(self, path: str, text: str, allowed: frozenset[str] = frozenset()) -> list[Copy]:
        """Every copy in ``text`` except those of the images named in ``allowed``."""
        found = []
        for match in self._pattern.finditer(text):
            image = self._copy_of(match)
            if image is None or image.name in allowed:
                continue
            found.append(Copy(path, _line(text, match), match["repository"], match["tag"], image))
        return found

    def other_tags(
        self, path: str, text: str, allowed: frozenset[str] = frozenset()
    ) -> list[OtherTag]:
        """Every reference in ``text`` on a tag that is not a copy of its pin.

        References pinned by digest and those of the images named in
        ``allowed`` are left out.
        """
        found = []
        for match in self._pattern.finditer(text):
            image = self._images[match["repository"]]
            if match["digest"] or image.name in allowed or is_copy(match["tag"], image.tag):
                continue
            found.append(
                OtherTag(path, _line(text, match), match["repository"], match["tag"], image)
            )
        return found

    def fix(self, text: str, allowed: frozenset[str] = frozenset()) -> str:
        """``text`` with every copy on its pinned tag, except those in ``allowed``."""

        def replace(match: re.Match[str]) -> str:
            image = self._copy_of(match)
            if image is None or image.name in allowed:
                return match[0]
            return f"{match['repository']}:{image.tag}"

        return self._pattern.sub(replace, text)


def allowed_images(
    path: str, pins: Iterable[str], entries: Iterable[Allowed] | None = None
) -> frozenset[str]:
    """The pinned images that ``entries`` (``ALLOWED`` by default) cover in ``path``."""
    names: set[str] = set()
    for entry in ALLOWED if entries is None else entries:
        if PurePosixPath(path).full_match(entry.glob):
            names.update(entry.images or pins)
    return frozenset(names)


def tracked_files(root: Path) -> list[str]:
    """The repository-relative paths ``git ls-files`` lists under ``root``."""
    listing = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return [path for path in listing.split("\0") if path]


def _read(path: Path) -> str | None:
    """The file's UTF-8 text (newlines untouched), or ``None`` for binary or missing."""
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError, IsADirectoryError, UnicodeDecodeError:
        return None


def _checked_texts(
    root: Path, paths: Sequence[str], pins: Mapping[str, DefaultImage]
) -> Iterable[tuple[str, str, frozenset[str]]]:
    """``(path, text, allowed images)`` for every checked text file."""
    for path in paths:
        allowed = allowed_images(path, pins)
        if allowed.issuperset(pins):
            continue
        text = _read(root / path)
        if text is not None:
            yield path, text, allowed


def find_copies(
    root: Path, pins: Mapping[str, DefaultImage], paths: Sequence[str] | None = None
) -> list[Copy]:
    """Every copy of a pinned image under ``root``, in ``paths`` or every tracked file."""
    finder = ReferenceFinder(pins)
    found = []
    checked = tracked_files(root) if paths is None else paths
    for path, text, allowed in _checked_texts(root, checked, pins):
        found.extend(finder.copies(path, text, allowed))
    return found


def find_stale_copies(
    root: Path, pins: Mapping[str, DefaultImage], paths: Sequence[str] | None = None
) -> list[Copy]:
    """The copies :func:`find_copies` finds on another tag than the pin's."""
    return [copy for copy in find_copies(root, pins, paths) if copy.stale]


def find_other_tags(
    root: Path, pins: Mapping[str, DefaultImage], paths: Sequence[str] | None = None
) -> list[OtherTag]:
    """Every reference under ``root`` to a pinned image on a tag that is not a copy.

    Reads ``paths`` or every tracked file, and leaves out the images that
    ``ALLOWED`` or ``OTHER_TAGS`` cover in each.
    """
    finder = ReferenceFinder(pins)
    found = []
    checked = tracked_files(root) if paths is None else paths
    for path, text, allowed in _checked_texts(root, checked, pins):
        other_tags = allowed_images(path, pins, OTHER_TAGS)
        found.extend(finder.other_tags(path, text, allowed | other_tags))
    return found


def write_pinned_tags(
    root: Path, pins: Mapping[str, DefaultImage], paths: Sequence[str] | None = None
) -> dict[str, int]:
    """Move every stale copy to its pinned tag; return how many moved, per file."""
    finder = ReferenceFinder(pins)
    updated = {}
    checked = tracked_files(root) if paths is None else paths
    for path, text, allowed in _checked_texts(root, checked, pins):
        stale = sum(copy.stale for copy in finder.copies(path, text, allowed))
        if stale:
            (root / path).write_bytes(finder.fix(text, allowed).encode("utf-8"))
            updated[path] = stale
    return updated


def load_pins() -> Mapping[str, DefaultImage]:
    """The shipped pins, importing ``gco`` from this checkout."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from gco.stacks.default_images import DEFAULT_IMAGES

    return DEFAULT_IMAGES


def _report_other_tags(other_tags: Sequence[OtherTag]) -> bool:
    """Print each reference ``--write`` cannot move and what to do; whether there was one."""
    for other in other_tags:
        print(other)
    if other_tags:
        print(
            f"\n{len(other_tags)} reference(s) name a default image on a tag that is not a "
            "copy of its pin (another variant, a shorter release number or none), which "
            f"{WRITE_COMMAND} cannot move. Put each on the pinned tag, or give its path an "
            "OTHER_TAGS entry with the reason in scripts/sync_image_refs.py.",
            file=sys.stderr,
        )
    return bool(other_tags)


def main(argv: Sequence[str] | None = None, root: Path = REPO_ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="List the copies on another tag and the references on a tag that is not a "
        "copy, and exit 1 if there are any. Writes nothing.",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="Move every copy on another tag to its pinned tag, then list the references "
        "it cannot move and exit 1 if there are any.",
    )
    args = parser.parse_args(argv)
    pins = load_pins()
    if args.write:
        updated = write_pinned_tags(root, pins)
        for path, count in sorted(updated.items()):
            print(f"{path}: {count} reference(s) moved to the pinned tag")
        print(f"Updated {sum(updated.values())} reference(s) in {len(updated)} file(s).")
        return 1 if _report_other_tags(find_other_tags(root, pins)) else 0
    stale = find_stale_copies(root, pins)
    for copy in stale:
        print(copy)
    if stale:
        print(
            f"\n{len(stale)} reference(s) differ from {PINS_FILE}. Update them with: "
            f"{WRITE_COMMAND}\nA copy that must keep its tag needs an ALLOWED entry in "
            "scripts/sync_image_refs.py.",
            file=sys.stderr,
        )
    if _report_other_tags(find_other_tags(root, pins)) or stale:
        return 1
    print(f"Every copy of the {len(pins)} default images is on its pinned tag ({PINS_FILE}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
