#!/usr/bin/env python3
"""Helpers for the monthly dependency scan, ``.github/scripts/dependency_scan.py``.

The driver asks a dozen registries and AWS APIs one question each ("what is
the newest release of X?") and reports what it finds. This module holds the
pieces it is built from, kept apart so ``tests/test_lib_dependency_scan.py``
can exercise each one against fixtures and faked tools:

* the extractors that read a pin out of the tree under scan (``cdk.json``,
  ``pyproject.toml``, Dockerfiles, workflow YAML, Python constants read
  without importing their module, ...). Each returns nothing, rather than
  raising, for a missing or malformed file, and the driver treats nothing as
  "could not read the pin", never as "no drift";
* the lookups that ask an upstream, each through the external tool the scan
  has always called (``curl``, ``skopeo``, ``helm``, the ``aws`` CLI), with
  the same arguments, so the deployed OIDC policy and the faked world of the
  tests stay valid. Every lookup retries transient failures first;
* version ordering (GNU ``sort -V``), the findings document and its Markdown
  embedding.

The workflow steps that only need one extractor run this file directly::

    python3 .github/scripts/lib_dependency_scan.py helm-installer-pins lambda/helm-installer/Dockerfile
    python3 .github/scripts/lib_dependency_scan.py npm-package-dirs .
    python3 .github/scripts/lib_dependency_scan.py npm-package-management . .github/dependabot.yml

``helm-installer-pins`` prints ``NAME=VALUE`` lines ready for ``$GITHUB_ENV``.
``npm-package-management`` prints one ``package.json|problem`` line per
unmanaged npm graph and exits 1 when there is any.
"""

from __future__ import annotations

import ast
import contextlib
import datetime
import functools
import hashlib
import importlib
import io
import json
import os
import re
import subprocess  # nosec B404 - fixed argv lists, never a shell string
import sys
import tarfile
import tempfile
import time
import tokenize
import tomllib
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Running the external tools
# ---------------------------------------------------------------------------

#: Transient-failure retries for the scan's registry and HTTP lookups. A single
#: dropped connection used to mark the whole monthly scan incomplete (and fail
#: its job): 2026-10-25, one public.ecr.aws manifest read for a tag that
#: resolved fine minutes later. Every lookup now retries before it counts as a
#: failure; a lookup that still fails is reported incomplete exactly as before.
#:
#: curl's own retry covers timeouts, refused connections, 408, 429 and 5xx
#: (never a 404 or another definite answer), bounded in total time so a dead
#: host still fails inside the job's budget.
SCAN_CURL_RETRY: tuple[str, ...] = ("--retry", "2", "--retry-connrefused", "--retry-max-time", "30")
#: skopeo's built-in retry for transient registry errors.
SCAN_SKOPEO_RETRY: tuple[str, ...] = ("--retry-times", "3")
#: Attempts for each helm call, which has no retry option of its own.
HELM_ATTEMPTS = 3


@dataclass(frozen=True)
class Completed:
    """What one external command did: its exit status and captured output."""

    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def run_tool(argv: Sequence[str], *, stdin: str | None = None) -> Completed:
    """Run ``argv`` with its output captured, never raising.

    A command that cannot be started counts as exit status 127, the status a
    shell gives a command it cannot find, so every caller sees an ordinary
    failed lookup. Output is decoded as UTF-8 with undecodable bytes
    replaced, and line endings are kept as the tool wrote them.
    """
    try:
        completed = subprocess.run(  # nosec B603 - argv is a fixed list
            list(argv),
            input=None if stdin is None else stdin.encode("utf-8"),
            stdin=subprocess.DEVNULL if stdin is None else None,
            capture_output=True,
            check=False,
        )
    except OSError:
        return Completed(127)
    return Completed(completed.returncode, _decode(completed.stdout), _decode(completed.stderr))


def run_streaming(argv: Sequence[str]) -> int:
    """Run ``argv`` with its output going straight to the scan's own console.

    The console is flushed first, so the command's lines land after
    everything the scan has printed so far.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        return subprocess.run(  # nosec B603 - argv is a fixed list
            list(argv), stdin=subprocess.DEVNULL, check=False
        ).returncode
    except OSError:
        print(f"{argv[0]}: command not found", file=sys.stderr)
        return 127


def run_tool_stderr(argv: Sequence[str]) -> Completed:
    """Run ``argv`` with its stdout on the scan's console and its stderr captured."""
    sys.stdout.flush()
    try:
        completed = subprocess.run(  # nosec B603 - argv is a fixed list
            list(argv), stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, check=False
        )
    except OSError:
        return Completed(127)
    return Completed(completed.returncode, "", _decode(completed.stderr))


def retry_delay_seconds() -> float:
    """The pause between attempts: ``DEPS_SCAN_RETRY_DELAY_SECONDS``, default 3."""
    try:
        return float(os.environ.get("DEPS_SCAN_RETRY_DELAY_SECONDS") or "3")
    except ValueError:
        return 3.0


def with_retries(attempts: int, argv: Sequence[str]) -> Completed:
    """Run ``argv`` up to ``attempts`` times, stopping at the first success.

    For tools with no retry option of their own (helm). The returned output
    is the succeeding attempt's only: a failed attempt's partial output is
    dropped so a caller parsing it never sees a mix. After the last failed
    attempt the result carries that attempt's status and no output.
    """
    attempt = 1
    while True:
        result = run_tool(argv)
        if result.ok:
            return result
        if attempt >= attempts:
            return Completed(result.returncode)
        attempt += 1
        time.sleep(retry_delay_seconds())


def curl(url: str, *options: str, max_time: int = 15, after: Sequence[str] = ()) -> Completed:
    """One ``curl`` lookup with the scan's retry flags.

    The argument order is the scan's: ``options`` (``-fsSL`` for a body that
    must be a success, ``-sS`` for a status probe), ``--max-time``, the retry
    flags, ``after`` (``-o FILE -w %{http_code}``) and the URL last.
    """
    return run_tool(["curl", *options, "--max-time", str(max_time), *SCAN_CURL_RETRY, *after, url])


def curl_body(url: str, *, max_time: int = 15) -> Completed:
    """``curl -fsSL`` with the retry flags: the body of a successful answer."""
    return curl(url, "-fsSL", max_time=max_time)


def skopeo(*argv: str) -> Completed:
    """One ``skopeo`` call with the retry flags after its verb."""
    verb, *rest = argv
    return run_tool(["skopeo", verb, *SCAN_SKOPEO_RETRY, *rest])


def helm(*argv: str) -> Completed:
    """One ``helm`` call, retried :data:`HELM_ATTEMPTS` times."""
    return with_retries(HELM_ATTEMPTS, ["helm", *argv])


# ---------------------------------------------------------------------------
# Shell semantics the scan's output depends on
# ---------------------------------------------------------------------------


def text_lines(text: str) -> list[str]:
    """The lines of ``text`` as ``sort``, ``grep`` or ``wc`` see a file.

    A final line without a newline is still a line; the empty string has none.
    """
    if not text:
        return []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def read_lines(text: str) -> list[str]:
    """The lines a ``while read`` loop over a file runs its body for.

    Unlike :func:`text_lines`, a final line without a newline is not read.
    """
    return text.split("\n")[:-1]


def herestring_lines(value: str) -> list[str]:
    """The lines a ``while read ...; done <<< "$value"`` loop sees.

    A herestring ends ``value`` with one newline, so an empty value is one
    empty line.
    """
    return value.split("\n")


def captured(text: str) -> str:
    """What ``"$(command)"`` keeps of a command's output: trailing newlines go."""
    return text.rstrip("\n")


def read_fields(line: str, count: int, separator: str = "|") -> list[str]:
    """The variables ``IFS=<separator> read -r v1 ... v<count>`` assigns.

    The first ``count - 1`` fields are split off one separator at a time
    (missing ones are empty). The last variable takes the rest of the line,
    except that a rest holding one field and one trailing separator loses the
    separator, which is what bash does.
    """
    fields: list[str] = []
    rest = line
    for _ in range(count - 1):
        head, found, tail = rest.partition(separator)
        fields.append(head)
        rest = tail if found else ""
    index = rest.find(separator)
    fields.append(rest[:index] if index == len(rest) - 1 else rest)
    return fields


def read_array(line: str, separator: str = "|") -> list[str]:
    """The array ``IFS=<separator> read -r -a cells`` fills.

    A trailing separator ends the last field instead of opening an empty
    one, so ``a|b|`` is two cells and an empty line none.
    """
    cells = line.split(separator)
    if cells[-1] == "":
        cells.pop()
    return cells


def cut_field(line: str, number: int, separator: str = "|") -> str:
    """``cut -d<separator> -f<number>`` of one line: a line without the separator is kept whole."""
    fields = line.split(separator)
    if len(fields) == 1:
        return line
    return fields[number - 1] if number <= len(fields) else ""


# GNU ``sort -V``: coreutils' filevercmp (the 9.x algorithm), then the whole
# line byte by byte when two versions compare equal, as sort does without -s.


def _is_digit(character: str) -> bool:
    return "0" <= character <= "9"


def _is_alpha(character: str) -> bool:
    return "a" <= character <= "z" or "A" <= character <= "Z"


def _file_prefix_length(text: str) -> int:
    """The length of ``text`` without its longest ``(\\.[A-Za-z~][A-Za-z0-9~]*)*$`` suffix."""
    length = len(text)
    prefix = 0
    index = 0
    while index != length:
        index += 1
        prefix = index
        while (
            index + 1 < length
            and text[index] == "."
            and (_is_alpha(text[index + 1]) or text[index + 1] == "~")
        ):
            index += 2
            while index < length and (
                _is_alpha(text[index]) or _is_digit(text[index]) or text[index] == "~"
            ):
                index += 1
    return prefix


def _order(text: str, position: int, length: int) -> int:
    if position == length:
        return -1
    character = text[position]
    if _is_digit(character):
        return 0
    if _is_alpha(character):
        return ord(character)
    if character == "~":
        return -2
    return ord(character) + 256


def _verrevcmp(left: str, left_length: int, right: str, right_length: int) -> int:
    i = j = 0
    while i < left_length or j < right_length:
        first_diff = 0
        while (i < left_length and not _is_digit(left[i])) or (
            j < right_length and not _is_digit(right[j])
        ):
            left_order = _order(left, i, left_length)
            right_order = _order(right, j, right_length)
            if left_order != right_order:
                return left_order - right_order
            i += 1
            j += 1
        while i < left_length and left[i] == "0":
            i += 1
        while j < right_length and right[j] == "0":
            j += 1
        while i < left_length and j < right_length and _is_digit(left[i]) and _is_digit(right[j]):
            if not first_diff:
                first_diff = ord(left[i]) - ord(right[j])
            i += 1
            j += 1
        if i < left_length and _is_digit(left[i]):
            return 1
        if j < right_length and _is_digit(right[j]):
            return -1
        if first_diff:
            return first_diff
    return 0


def filevercmp(left: str, right: str) -> int:
    """Compare two strings the way GNU ``sort -V`` orders them (negative, 0, positive)."""
    if not left:
        return 0 if not right else -1
    if not right:
        return 1
    if left[0] == ".":
        if right[0] != ".":
            return -1
        if len(left) == 1:
            return 0 if len(right) == 1 else -1
        if len(right) == 1:
            return 1
        left_dotdot = left == ".."
        right_dotdot = right == ".."
        if left_dotdot:
            return 0 if right_dotdot else -1
        if right_dotdot:
            return 1
    elif right[0] == ".":
        return 1
    left_prefix = _file_prefix_length(left)
    right_prefix = _file_prefix_length(right)
    one_pass_only = left_prefix == len(left) and right_prefix == len(right)
    result = _verrevcmp(left, left_prefix, right, right_prefix)
    if result or one_pass_only:
        return result
    return _verrevcmp(left, len(left), right, len(right))


def _sort_v_compare(left: str, right: str) -> int:
    return filevercmp(left, right) or (left > right) - (left < right)


def sort_v(values: Iterable[str]) -> list[str]:
    """``values`` in GNU ``sort -V`` order."""
    return sorted(values, key=functools.cmp_to_key(_sort_v_compare))


def newest_by_version(values: Iterable[str]) -> str:
    """``sort -V | tail -1``: the last of ``values`` in version order, "" for none."""
    ordered = sort_v(values)
    return ordered[-1] if ordered else ""


def compare_semver(current: str, candidate: str) -> str:
    """``newer`` when ``candidate`` sorts after ``current`` by ``sort -V``.

    ``same`` when they are equal and ``older`` otherwise. One leading ``v`` is
    dropped from each side first, so ``v1.2.3`` and ``1.2.3`` are the same.
    """
    current = current.removeprefix("v")
    candidate = candidate.removeprefix("v")
    if current == candidate:
        return "same"
    return "newer" if newest_by_version([current, candidate]) == candidate else "older"


def pep503(name: str) -> str:
    """A PEP 503 normalised distribution name: lowercase, runs of ``-_.`` as ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def read_text(path: str | Path) -> str | None:
    """The file's text, or None when it cannot be read as UTF-8."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return None


def _load_toml(path: str | Path) -> dict[str, Any] | None:
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except Exception:
        return None


def _load_yaml(path: str | Path) -> Any:
    """The YAML document in ``path``; raises when it cannot be read or parsed."""
    import yaml

    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


# ---------------------------------------------------------------------------
# Python project pins (pyproject.toml)
# ---------------------------------------------------------------------------


def extract_direct_python_deps(pyproject: str | Path = "pyproject.toml") -> list[str]:
    """The packages ``pyproject.toml`` pins directly, PEP 503 normalised.

    ``project.dependencies`` and every ``project.optional-dependencies``
    group, the project's own ``gco-cli`` self-reference left out. Everything
    else is a transitive dependency whose version something we pin controls,
    so the Python surface filters ``pip list --outdated`` down to these
    names. Empty for a missing or unparseable file; the caller then applies
    no filter rather than hiding drift.
    """
    if not Path(pyproject).is_file():
        return []
    data = _load_toml(pyproject)
    if data is None:
        return []
    names: list[str] = []
    try:
        project = data.get("project", {}) or {}
        specs = list(project.get("dependencies", []) or [])
        for group in (project.get("optional-dependencies", {}) or {}).values():
            specs.extend(group or [])
        for spec in specs:
            if not isinstance(spec, str):
                continue
            name = re.split(r"[\[=!<>;~ ]", spec, maxsplit=1)[0].strip()
            if not name or name.lower() == "gco-cli":
                continue
            name = pep503(name)
            if name not in names:
                names.append(name)
    except AttributeError, TypeError:
        return names
    return names


def direct_outdated(raw: str, direct: set[str]) -> list[Any]:
    """The entries of pip's ``list --outdated`` JSON whose names ``direct`` holds.

    With no direct names the filter is off, so a broken pyproject parse
    never hides drift. Raises for JSON that is not a list of objects.
    """
    data = json.loads(raw) if raw else []
    if direct:
        data = [entry for entry in data if pep503(entry.get("name", "")) in direct]
    return list(data)


def extract_python_extras(pyproject: str | Path = "pyproject.toml") -> list[str]:
    """Every ``project.optional-dependencies`` group name, in declaration order.

    The Python surface installs the project with all of them, because ``pip
    list --outdated`` reports only installed packages and some pins live in
    a group alone (``aws-cdk-lib`` in ``cdk``). Empty for a missing or
    unparseable file.
    """
    if not Path(pyproject).is_file():
        return []
    data = _load_toml(pyproject)
    if data is None:
        return []
    try:
        groups = (data.get("project", {}) or {}).get("optional-dependencies", {}) or {}
        return [str(group) for group in groups]
    except AttributeError, TypeError:
        return []


_DISTRIBUTION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def extract_build_system_pins(pyproject: str | Path = "pyproject.toml") -> list[str]:
    """``name|version|raw`` for each ``[build-system].requires`` entry.

    ``version`` is filled only for a single exact ``==X[.Y...]`` pin with no
    extras, range or marker, and left empty otherwise, so the PyPI drift
    check skips the entry (check_version_pins.py reports it). The build
    backend is invisible to ``pip list --outdated``: pip resolves it inside
    build isolation, not in the scan's environment. Empty for a missing or
    unparseable file; the Python section marks the scan incomplete.
    """
    if not Path(pyproject).is_file():
        return []
    data = _load_toml(pyproject)
    if data is None:
        return []
    rows: list[str] = []
    try:
        requires = (data.get("build-system") or {}).get("requires") or []
        for raw in requires:
            if not isinstance(raw, str) or not raw.strip():
                continue
            entry = raw.strip()
            exact = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9]+(?:\.[0-9]+)*)", entry)
            name_match = _DISTRIBUTION_NAME.match(entry)
            name = pep503(name_match.group(0)) if name_match else ""
            version = exact.group(2) if exact else ""
            rows.append(f"{name}|{version}|{entry}")
    except AttributeError, TypeError:
        return rows
    return rows


# ---------------------------------------------------------------------------
# Container images
# ---------------------------------------------------------------------------


def parse_image_registry(image: str) -> tuple[str, str]:
    """``(registry, repository)`` of an image name given without its tag.

    ``nvcr.io/nvidia/cuda`` is ``("nvcr.io", "nvidia/cuda")``,
    ``pytorch/pytorch`` ``("docker.io", "pytorch/pytorch")`` and ``python``
    ``("docker.io", "library/python")``. A first path component holding a
    dot, a port colon or the literal ``localhost`` is a registry, the same
    rule container runtimes apply, so a newly referenced registry needs no
    code change. Docker Hub keeps official images under the implicit
    ``library/`` namespace, restored for a fully qualified single-segment
    repository (``docker.io/python``).
    """
    first, slash, rest = image.partition("/")
    if not slash:
        return "docker.io", f"library/{image}"
    if "." in first or ":" in first or first == "localhost":
        if first == "docker.io" and "/" not in rest:
            rest = f"library/{rest}"
        return first, rest
    return "docker.io", image


def _split_image_tag(ref: str) -> tuple[str, str]:
    """``(image, tag)`` split at the first colon; the tag is "" without one."""
    image, colon, tag = ref.partition(":")
    return image, tag if colon else ""


def dedupe_image_refs(refs: Iterable[str]) -> list[str]:
    """Each distinct image once, keyed on its canonical ``registry/repo:tag``.

    Every spelling of one Docker Hub image (``python:3.14.8-slim``,
    ``docker.io/library/python:3.14.8-slim``) is looked up and reported once.
    The shortest spelling is kept (ties broken by text order), the result is
    sorted, and empty entries are dropped.
    """
    chosen: dict[str, tuple[int, str]] = {}
    for ref in refs:
        if not ref:
            continue
        image, tag = _split_image_tag(ref)
        registry, repository = parse_image_registry(image)
        key = f"{registry}/{repository}:{tag}"
        candidate = (len(ref), ref)
        if key not in chosen or candidate < chosen[key]:
            chosen[key] = candidate
    return sorted(ref for _, ref in chosen.values())


_SEMVER_TAG = re.compile(r"v?[0-9]+\.[0-9]+(\.[0-9]+)?")


def is_semver_tag(tag: str) -> bool:
    """Whether ``tag`` starts like a version (``v1.2.3``, ``3.14-slim``)."""
    return any(_SEMVER_TAG.match(line) for line in tag.split("\n"))


def is_project_image(image: str) -> bool:
    """Whether the image is one this project builds (``gco/*``)."""
    return any(line.startswith("gco/") for line in image.split("\n"))


#: A numeric version component this wide is a build number, a date stamp or a
#: commit counter, not a release number.
_WIDE_COMPONENT = 10000
_LEADING_VERSION = re.compile(r"^v?(\d+(?:\.\d+)*)(.*)$")


def newer_same_variant_tag(current: str, tags: Iterable[str], line_parts: int = 0) -> str:
    """The newest tag in ``current``'s variant family that is newer than it, or "".

    A variant family shares the literal suffix after the leading numeric
    version: ``24.01-py3`` compares only against ``NN[.NN...]-py3`` tags,
    ``3.14.6-slim`` only against ``-slim`` tags and a bare ``1.38.0`` only
    against bare versions. Moving to another variant (another CUDA line,
    another base distro) is a human decision, not drift. A leading ``v`` is
    accepted on either side and ignored for the comparison.

    A component of five or more digits (a date tag, a commit counter, a
    nightly build number) disqualifies a candidate unless the pin itself
    carries one: without that, ``alpine:3.21`` was "upgraded" to a
    ``20260805`` date tag and ``ray:2.56.1`` to a ``2.57.0.397131`` nightly.

    With ``line_parts`` (the sweep passes 2, major.minor) a candidate must
    also share the pin's first ``line_parts`` components: the newest tag in
    the pin's own release line, the patch a maintainer can take while the
    line is held (``python:3.14.10-slim`` while ``.python-version`` holds 3.14).
    """
    match = _LEADING_VERSION.fullmatch(current)
    if not match:
        return ""
    suffix = match.group(2)
    current_key = [int(part) for part in match.group(1).split(".")]
    current_is_calver = any(part >= _WIDE_COMPONENT for part in current_key)
    pattern = re.compile(r"^v?(\d+(?:\.\d+)*)" + re.escape(suffix) + r"$")
    best_key: list[int] | None = None
    best_tag = ""
    for raw in tags:
        tag = raw.strip()
        if not tag:
            continue
        candidate = pattern.fullmatch(tag)
        if candidate is None:
            continue
        key = [int(part) for part in candidate.group(1).split(".")]
        if not current_is_calver and any(part >= _WIDE_COMPONENT for part in key):
            continue
        if line_parts and key[:line_parts] != current_key[:line_parts]:
            continue
        if key <= current_key:
            continue
        if best_key is None or key > best_key:
            best_key, best_tag = key, tag
    return best_tag


_ECR_LIBRARY = "docker/library/"


def _image_identity(image: str) -> str:
    """One image across spellings, ECR Public's Docker Official Image mirror included."""
    registry, repository = parse_image_registry(image)
    name = repository[len(_ECR_LIBRARY) :]
    if (
        registry == "public.ecr.aws"
        and repository.startswith(_ECR_LIBRARY)
        and name
        and "/" not in name
    ):
        registry, repository = "docker.io", "library/" + name
    return registry + "/" + repository


def merge_image_spellings(refs: Iterable[str], rows: Iterable[str]) -> list[str]:
    """One sweep row per image: ``image|current|latest|latest_in_line|spellings``.

    ``rows`` are the image sweep's ``image|current|latest|latest_in_line``
    rows, one per registry lookup; ``refs`` the sweep's ``image:tag`` input.
    ``spellings`` names every spelling the repository uses for the image at
    the pinned tag, joined with ", ", shortest first, the shortest also
    being the row's ``image``.

    One image is one canonical ``registry/repo``, with Amazon ECR Public's
    ``docker/library/<name>`` mirror counted as the Docker Official Image it
    mirrors (scripts/sync_image_refs.py moves every copy together). Each
    registry is still looked up on its own because a mirror can lag or carry
    another digest: rows merge only when their lookups agree, and rows that
    disagree stay apart, each naming its own spellings, since the difference
    is the finding. First-appearance order is kept.
    """
    spellings_at: dict[tuple[tuple[str, str], str], set[str]] = {}
    for raw in refs:
        ref = raw.strip()
        image, colon, tag = ref.partition(":")
        if not colon:
            continue
        spellings_at.setdefault((parse_image_registry(image), tag), set()).add(image)
    order: list[tuple[str, str, str, str]] = []
    merged: dict[tuple[str, str, str, str], set[str]] = {}
    for line in rows:
        if not line:
            continue
        image, current, latest, in_line = [*line.split("|"), "", "", ""][:4]
        tag = current.split("@", 1)[0]
        names = spellings_at.get((parse_image_registry(image), tag), set()) | {image}
        key = (_image_identity(image), current, latest, in_line)
        if key not in merged:
            order.append(key)
            merged[key] = set()
        merged[key] |= names
    merged_rows: list[str] = []
    for key in order:
        spellings = sorted(merged[key], key=lambda name: (len(name), name))
        _, current, latest, in_line = key
        merged_rows.append("|".join([spellings[0], current, latest, in_line, ", ".join(spellings)]))
    return merged_rows


def tag_listed(tag: str, raw_tags: str) -> bool:
    """Whether the newline-separated tag list names ``tag`` exactly.

    A leading ``v`` is accepted on either side. The list is a string, not a
    pipe, because the shell version once lost this answer to SIGPIPE on
    large tag lists (python has about 3,900 tags).
    """
    bare = tag.removeprefix("v")
    wanted = {tag, f"v{bare}", bare}
    return any(line in wanted for line in herestring_lines(raw_tags))


_PINNED_IMAGE_REF = re.compile(r"([^@:]+(?::[0-9]+)?(?:/[^@:]+)*):([^@]+)@(sha256:[0-9a-f]{64})")


def split_pinned_image_ref(ref: str) -> tuple[str, str, str] | None:
    """``(repository, tag, digest)`` of a ``repo:tag@sha256:<64 hex>`` reference.

    None for anything else: a tag-only or digest-only reference and a
    malformed digest all fail, so a caller can gate the digest-freshness
    check on the result.
    """
    match = _PINNED_IMAGE_REF.fullmatch(ref)
    if match is None:
        return None
    return match.group(1), match.group(2), match.group(3)


def run_tool_bytes(argv: Sequence[str]) -> tuple[int, bytes]:
    """Like :func:`run_tool`, keeping stdout as the exact bytes the tool wrote."""
    try:
        completed = subprocess.run(  # nosec B603 - argv is a fixed list
            list(argv), stdin=subprocess.DEVNULL, capture_output=True, check=False
        )
    except OSError:
        return 127, b""
    return completed.returncode, completed.stdout


def manifest_digest(manifest: bytes) -> str:
    """The digest a registry names ``manifest`` by: ``sha256:`` and its hex SHA-256."""
    return "sha256:" + hashlib.sha256(manifest).hexdigest()


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def published_manifest_digest(tagged_image: str) -> str | None:
    """The tag's current top-level manifest digest, as its registry publishes it.

    The raw manifest bytes are hashed rather than a platform child selected,
    because committed pins are multi-architecture manifest-list digests.
    None on a transport failure or an implausible hash, so a caller tells
    "registry unreachable" apart from "digest moved".
    """
    status, manifest = run_tool_bytes(
        ["skopeo", "inspect", *SCAN_SKOPEO_RETRY, "--raw", f"docker://{tagged_image}"]
    )
    if status != 0:
        return None
    digest = manifest_digest(manifest)
    return digest if _DIGEST.fullmatch(digest) else None


def parse_accelerator_drift_count(summary_file: str | Path) -> int | None:
    """The ``drift_count`` of ``accelerator_catalog.py check-online --json-summary``.

    None for a missing file, malformed JSON, a missing or invalid count, or
    a status that disagrees with the count (``current`` means zero, ``drift``
    one or more). The driver turns None into an operational finding, so a
    broken online scan is never reported as clean.
    """
    text = read_text(summary_file)
    if text is None:
        return None
    try:
        summary = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(summary, dict):
        return None
    count = summary.get("drift_count")
    status = summary.get("status")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if status not in {"current", "drift"}:
        return None
    if (status == "current") != (count == 0):
        return None
    return count


# ---------------------------------------------------------------------------
# Constants of the tree under scan
# ---------------------------------------------------------------------------


def _is_gco_module(name: str) -> bool:
    return name == "gco" or name.startswith("gco.")


def import_from_tree(module_name: str, names: Sequence[str]) -> list[Any]:
    """``from <module_name> import <names>`` as a fresh interpreter would run it here.

    The working directory goes first on ``sys.path`` and every ``gco``
    module already loaded in this process is set aside for the import and
    put back afterwards, so the values come from the tree under scan, not
    from whatever ``gco`` the scanning interpreter has installed. Raises
    ImportError like the statement does for a missing module or name.
    """
    saved = {name: module for name, module in sys.modules.items() if _is_gco_module(name)}
    for name in saved:
        del sys.modules[name]
    tree = os.getcwd()
    sys.path.insert(0, tree)
    importlib.invalidate_caches()
    try:
        # nosemgrep: non-literal-import - every caller passes the fixed name gco.stacks.constants
        module = importlib.import_module(module_name)
        values = []
        for name in names:
            try:
                values.append(getattr(module, name))
            except AttributeError as error:
                raise ImportError(f"cannot import name {name!r} from {module_name!r}") from error
        return values
    finally:
        sys.path.remove(tree)
        for name in [name for name in sys.modules if _is_gco_module(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


def _sibling_constants(path: str | Path) -> Path:
    return Path(os.path.join(os.path.dirname(str(path)), "constants.py"))


_VERSION_SHAPE = re.compile(r"\d+\.\d+(?:\.\d+)?")


def extract_aurora_versions(path: str | Path = "gco/stacks/regional_stack.py") -> list[str]:
    """The pinned Aurora PostgreSQL engine version (``major.minor``), as a list of one.

    ``AURORA_POSTGRES_VERSION`` from the constants module, imported from the
    tree when possible and otherwise read from ``constants.py`` beside
    ``path``. The pin is a plain version string, not a CDK enum. Only an
    ``X.Y[.Z]`` value is returned, so a refactor of the constant can never
    send a non-version to the RDS query.
    """
    value: Any = None
    try:
        try:
            (value,) = import_from_tree("gco.stacks.constants", ["AURORA_POSTGRES_VERSION"])
        except ImportError:
            text = read_text(_sibling_constants(path))
            if text is not None:
                match = re.search(r'^AURORA_POSTGRES_VERSION\s*=\s*"([^"]+)"', text, re.M)
                if match:
                    value = match.group(1)
        if value and _VERSION_SHAPE.fullmatch(value):
            return [value]
    except Exception, SystemExit:
        return []
    return []


def extract_python_string_constant(name: str, path: str | Path) -> str:
    """A top-level string constant, read without importing or executing the module.

    The source is tokenised and only the requested assignment is
    literal-evaluated, so a module whose other code uses grammar the scanning
    interpreter lacks still yields its constants. Adjacent and parenthesised
    string literals are folded; a name, a call or any other expression is
    refused. "" when the file, the assignment or a string value is missing.
    """
    value = _safe_literal_constant(name, path, annotated=False)
    return captured(value) if isinstance(value, str) else ""


def extract_valkey_major_version(path: str | Path = "gco/stacks/constants.py") -> str:
    """``VALKEY_MAJOR_ENGINE_VERSION``, the Valkey major the serverless cache runs.

    Only a whole number is returned: a serverless cache takes a major version
    and applies minor releases itself, so ``9.1`` or a name never reaches the
    ElastiCache query.
    """
    value = extract_python_string_constant("VALKEY_MAJOR_ENGINE_VERSION", path)
    return value if re.fullmatch(r"[0-9]+", value) else ""


def newest_valkey_major(versions: str) -> str:
    """The major of the newest ``X.Y[.Z]`` among whitespace-separated versions.

    ``7.2 8.1 9.0 9.1`` gives ``9``; ``10.0`` outranks ``9.1``. Anything that
    is not a version is ignored, so an empty or reshaped response gives "",
    which reads as a failed lookup, never as drift.
    """
    candidates = [
        token
        for token in re.split(r"[ \t\n\v\f\r]+", versions)
        if re.fullmatch(r"[0-9]+\.[0-9]+(\.[0-9]+)?", token)
    ]
    return newest_by_version(candidates).split(".")[0]


_EKS_ADDON_CONSTANTS = (
    ("EKS_ADDON_POD_IDENTITY_AGENT", "eks-pod-identity-agent"),
    ("EKS_ADDON_METRICS_SERVER", "metrics-server"),
    ("EKS_ADDON_EFS_CSI_DRIVER", "aws-efs-csi-driver"),
    ("EKS_ADDON_CLOUDWATCH_OBSERVABILITY", "amazon-cloudwatch-observability"),
    ("EKS_ADDON_FSX_CSI_DRIVER", "aws-fsx-csi-driver"),
    ("EKS_ADDON_VPC_CNI", "vpc-cni"),
    ("EKS_ADDON_COREDNS", "coredns"),
)
_KUBE_PROXY_BLOCK = re.compile(r"EKS_ADDON_KUBE_PROXY_BY_MINOR[^{]*\{(.*?)\}", re.DOTALL)
_KUBE_PROXY_ENTRY = re.compile(r'"(\d+\.\d+)":\s*"([^"]+)"')


def _cdk_kubernetes_version() -> str:
    try:
        with open("cdk.json", encoding="utf-8") as handle:
            return str(json.load(handle)["context"]["kubernetes_version"])
    except OSError, ValueError, KeyError, TypeError:
        return ""


def extract_eks_addons(
    path: str | Path = "gco/stacks/regional_stack.py", k8s_version: str = ""
) -> list[str]:
    """``addon|version`` for each pinned EKS add-on.

    The five platform add-ons and the three SageMaker HyperPod mixed-compute
    ones (vpc-cni, coredns, kube-proxy). kube-proxy is pinned per EKS minor
    (``EKS_ADDON_KUBE_PROXY_BY_MINOR``), so its line carries the build for
    ``k8s_version`` (default: cdk.json's ``kubernetes_version``) and is left
    out when that minor has no pin: tests/test_integration.py fails CI on
    that gap, and comparing another minor's build would only report noise.
    The constants module is imported from the tree when possible and read
    from ``constants.py`` beside ``path`` otherwise.
    """
    try:
        k8s = k8s_version or _cdk_kubernetes_version()
        addons: list[tuple[str, Any]] = []
        kube_proxy: dict[Any, Any] = {}
        try:
            values = import_from_tree(
                "gco.stacks.constants",
                [constant for constant, _ in _EKS_ADDON_CONSTANTS]
                + ["EKS_ADDON_KUBE_PROXY_BY_MINOR"],
            )
            addons = [
                (addon, value)
                for (_, addon), value in zip(_EKS_ADDON_CONSTANTS, values, strict=False)
            ]
            kube_proxy = dict(values[-1])
        except ImportError:
            addons = []
            kube_proxy = {}
            constants = _sibling_constants(path)
            if constants.exists():
                text = constants.read_text(encoding="utf-8")
                for constant, addon in _EKS_ADDON_CONSTANTS:
                    match = re.search(constant + r'\s*=\s*"([^"]+)"', text)
                    if match:
                        addons.append((addon, match.group(1)))
                block = _KUBE_PROXY_BLOCK.search(text)
                if block:
                    kube_proxy = dict(_KUBE_PROXY_ENTRY.findall(block.group(1)))
            else:
                text = Path(path).read_text(encoding="utf-8")
                for match in re.finditer(
                    r'addon_name="([^"]+)".*?addon_version="([^"]+)"', text, re.DOTALL
                ):
                    addons.append((match.group(1), match.group(2)))
        if k8s in kube_proxy:
            addons.append(("kube-proxy", kube_proxy[k8s]))
        return [f"{name}|{version}" for name, version in addons]
    except Exception, SystemExit:
        return []


def _minor_key(minor: str) -> tuple[int, ...]:
    return tuple(int(part) for part in minor.split("."))


def extract_kube_proxy_pins(path: str | Path = "gco/stacks/constants.py") -> list[str]:
    """``minor|build`` for every ``EKS_ADDON_KUBE_PROXY_BY_MINOR`` entry, minors in numeric order.

    The mapping is imported from the tree when possible and read from the
    literal in ``path`` otherwise. Empty when neither works.
    """
    try:
        try:
            (mapping,) = import_from_tree("gco.stacks.constants", ["EKS_ADDON_KUBE_PROXY_BY_MINOR"])
            pins = dict(mapping)
        except ImportError:
            pins = {}
            text = read_text(path)
            if text is None:
                return []
            block = _KUBE_PROXY_BLOCK.search(text)
            if block:
                pins = dict(_KUBE_PROXY_ENTRY.findall(block.group(1)))
        return [f"{minor}|{pins[minor]}" for minor in sorted(pins, key=_minor_key)]
    except Exception, SystemExit:
        return []


def extract_emr_versions(path: str | Path = "gco/stacks/constants.py") -> list[str]:
    """``EMR_SERVERLESS_RELEASE_LABEL``, as a list of one.

    Imported from the tree when possible, otherwise read from ``path`` (or
    from ``constants.py`` beside it when ``path`` names another file).
    """
    try:
        try:
            (label,) = import_from_tree("gco.stacks.constants", ["EMR_SERVERLESS_RELEASE_LABEL"])
            return [str(label)]
        except ImportError:
            text_path = Path(path) if "constants.py" in str(path) else _sibling_constants(path)
            if text_path.exists():
                text = text_path.read_text(encoding="utf-8")
                match = re.search(r'EMR_SERVERLESS_RELEASE_LABEL\s*=\s*"([^"]+)"', text)
                if match:
                    return [match.group(1)]
    except Exception, SystemExit:
        return []
    return []


def extract_helm_charts(
    path: str | Path = "lambda/helm-installer/charts.yaml",
) -> list[dict[str, Any]]:
    """One ``{name, repo_url, chart, version, use_oci}`` record per charts.yaml entry.

    Every entry is returned, so a newly added chart joins the version sweep
    with no change here. Empty for a missing or unparseable file.
    """
    if not Path(path).is_file():
        return []
    try:
        data = _load_yaml(path)
    except Exception:
        return []
    records: list[dict[str, Any]] = []
    try:
        for name, entry in (data or {}).get("charts", {}).items():
            cfg = entry or {}
            record = {
                "name": name,
                "repo_url": cfg.get("repo_url", ""),
                "chart": cfg.get("chart", ""),
                "version": cfg.get("version", ""),
                "use_oci": cfg.get("use_oci", False),
            }
            records.append(json.loads(json.dumps(record)))
    except AttributeError, TypeError, ValueError:
        return records
    return records


def _ssm_parameters(path: str, region: str, query: str, *, recursive: bool) -> Any:
    """One ``aws ssm get-parameters-by-path`` read as parsed JSON; None on failure.

    The AWS CLI follows the tree's pages itself. IAM: ``ssm:GetParametersByPath``.
    """
    argv = ["aws", "ssm", "get-parameters-by-path", "--path", path]
    if recursive:
        argv.append("--recursive")
    argv += ["--region", region, "--query", query, "--output", "json"]
    result = run_tool(argv)
    if not result.ok or not captured(result.stdout):
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def list_hyperpod_eks_minors(region: str = "us-east-1") -> list[str] | None:
    """The EKS minors SageMaker HyperPod publishes a node AMI for, in numeric order.

    From the public SSM tree ``/aws/service/sagemaker-hyperpod/ami/x86_64``:
    one ``eks-<minor>-amazon-linux-{2,2023}/latest/ami-id`` leaf per minor
    (the Slurm leaves are ignored). HyperPod picks each node's AMI from the
    cluster's minor at CreateCluster, so a minor missing here cannot run
    HyperPod nodes; a minor listed here can still be one CreateCluster
    refuses, which is why the caller caps it at
    ``HYPERPOD_CREATE_CLUSTER_NEWEST_K8S``. None when the tree cannot be
    read or parsed or names no EKS minor.
    """
    names = _ssm_parameters(
        "/aws/service/sagemaker-hyperpod/ami/x86_64", region, "Parameters[].Name", recursive=True
    )
    if names is None:
        return None
    minors = set()
    try:
        for name in names or []:
            match = re.search(r"/eks-(\d+\.\d+)-amazon-linux-(?:2|2023)/latest/ami-id$", str(name))
            if match:
                minors.add(match.group(1))
    except TypeError:
        return None
    if not minors:
        return None
    return sorted(minors, key=_minor_key)


def newest_hyperpod_eks_minor(region: str = "us-east-1") -> str | None:
    """The highest minor :func:`list_hyperpod_eks_minors` finds; None when it fails."""
    minors = list_hyperpod_eks_minors(region)
    return minors[-1] if minors else None


def list_aws_region_codes(region: str = "us-east-1") -> list[str] | None:
    """Every Region AWS publishes, sorted, from ``/aws/service/global-infrastructure/regions``.

    One ``String`` parameter per Region whose value is the code, across every
    partition. A new Region joins this list on launch day, ahead of the
    botocore endpoint data the dashboard labels Regions from, so it is what
    the dashboard's coordinate table is compared with. None when the tree
    cannot be read or parsed or holds no Region code.
    """
    values = _ssm_parameters(
        "/aws/service/global-infrastructure/regions", region, "Parameters[].Value", recursive=False
    )
    if values is None:
        return None
    codes = {
        value
        for value in (values if isinstance(values, list) else [])
        if isinstance(value, str) and re.fullmatch(r"[a-z]{2,4}(-[a-z]+)+-\d+", value)
    }
    return sorted(codes) or None


def aws_region_details(code: str, region: str = "us-east-1") -> str | None:
    """``<long name>|<ISO country>|<ISO subdivision>`` for one Region.

    From its ``longName``, ``geolocationCountry`` and ``geolocationRegion``
    leaves under ``/aws/service/global-infrastructure/regions/<code>`` (the
    subdivision is the metro the coordinate table places a Region at). A
    leaf the tree lacks is an empty field, and a pipe in a value becomes a
    slash. None when the subtree cannot be read or is not a JSON list.
    """
    rows = _ssm_parameters(
        f"/aws/service/global-infrastructure/regions/{code}",
        region,
        "Parameters[].[Name,Value]",
        recursive=False,
    )
    if not isinstance(rows, list):
        return None
    leaves = {}
    for row in rows:
        if (
            isinstance(row, list)
            and len(row) == 2
            and isinstance(row[0], str)
            and isinstance(row[1], str)
        ):
            leaves[row[0].rsplit("/", 1)[-1]] = row[1].replace("|", "/")
    return "|".join(
        leaves.get(key, "") for key in ("longName", "geolocationCountry", "geolocationRegion")
    )


def extract_region_coordinate_codes(path: str | Path) -> list[str] | None:
    """The sorted keys of ``REGION_COORDINATES`` in ``cli/dashboard/regions.py``.

    Read from the source with ``ast``, never by importing the module (which
    pulls in botocore). None when the file is missing, does not parse, or
    holds no such dict with string keys.
    """
    if not Path(path).is_file():
        return None
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    codes = set()
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            targets: list[ast.expr] = [node.target]
        elif isinstance(node, ast.Assign):
            targets = node.targets
        else:
            continue
        names = {target.id for target in targets if isinstance(target, ast.Name)}
        if "REGION_COORDINATES" not in names or not isinstance(node.value, ast.Dict):
            continue
        for key in node.value.keys:
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                codes.add(key.value)
    return sorted(codes) or None


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def eks_standard_support_minors(response: str) -> list[str]:
    """Every ``clusterVersion`` of a ``describe-cluster-versions`` response, once each.

    The scan asks for ``--version-status STANDARD_SUPPORT``, so these are the
    minors still in standard support. Empty for unparseable input.
    """
    data = _json_or_none(response)
    if data is None:
        return []
    seen: list[str] = []
    try:
        for row in data.get("clusterVersions", []):
            version = str(row.get("clusterVersion") or "")
            if version and version not in seen:
                seen.append(version)
    except AttributeError, TypeError:
        return []
    return [line for line in "\n".join(seen).split("\n") if line]


def eks_minor_support_end(response: str, minor: str) -> str:
    """The ``YYYY-MM-DD`` standard support ends for ``minor``, or ``unknown``."""
    data = _json_or_none(response)
    date = ""
    if data is not None:
        try:
            for row in data.get("clusterVersions", []):
                if row.get("clusterVersion") == minor:
                    stamp = str(row.get("endOfStandardSupportDate") or "")
                    date = stamp.split("T", 1)[0].split(" ", 1)[0]
                    break
        except AttributeError, TypeError:
            date = ""
    return captured(date) or "unknown"


def extract_k8s_version(cdk_json: str | Path = "") -> str:
    """``context.kubernetes_version`` from cdk.json; ``1.37`` when it cannot be read."""
    try:
        with open(cdk_json or "cdk.json", encoding="utf-8") as handle:
            return captured(str(json.load(handle)["context"]["kubernetes_version"]))
    except Exception:
        return "1.37"


# ---------------------------------------------------------------------------
# Reading JSON answers the way the scan's jq filters did
# ---------------------------------------------------------------------------


class JsonFilterError(Exception):
    """A filter met a value of the wrong type (jq's "Cannot index array")."""


def json_values(text: str) -> list[Any] | None:
    """Every JSON value in ``text``, a whitespace-separated stream; None when malformed.

    Empty input is no values, as jq reads it.
    """
    decoder = json.JSONDecoder()
    values: list[Any] = []
    index = 0
    whitespace = re.compile(r"[ \t\n\r]*")
    while True:
        index = whitespace.match(text, index).end()  # type: ignore[union-attr]
        if index == len(text):
            return values
        try:
            value, index = decoder.raw_decode(text, index)
        except ValueError:
            return None
        values.append(value)


def json_field(value: Any, key: str) -> Any:
    """``.key`` of one value: null passes through, anything but an object is an error."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise JsonFilterError(key)
    return value.get(key)


def raw_output(value: Any) -> str:
    """One value as ``jq -r`` prints it."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool) or value is None:
        return json.dumps(value)
    if isinstance(value, (int, float)):
        return json.dumps(value)
    return json.dumps(value, indent=2, ensure_ascii=False)


def json_lookup(text: str, *path: str) -> tuple[bool, str]:
    """``jq -r '.a.b // empty'`` over ``text``: ``(ran, output)``.

    ``ran`` is False when the input is malformed or a step indexes a value
    that is not an object, the cases jq exits non-zero for. ``output`` holds
    one line per input value whose result is neither null nor false.
    """
    values = json_values(text)
    if values is None:
        return False, ""
    lines = []
    try:
        for document in values:
            value = document
            for key in path:
                value = json_field(value, key)
            if value is not None and value is not False:
                lines.append(raw_output(value))
    except JsonFilterError:
        return False, captured("\n".join(lines))
    return True, captured("\n".join(lines))


def json_lookup_value(text: str, *path: str) -> str:
    """The output of :func:`json_lookup` alone, failures reading as ""."""
    ran, output = json_lookup(text, *path)
    return output if ran else ""


def iterate(value: Any) -> list[Any]:
    """``.[]``: the elements of an array or the values of an object; anything else is an error."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return list(value.values())
    raise JsonFilterError("iterate")


def iterate_or_empty(value: Any) -> list[Any]:
    """``(. // [])[]``: the elements of an array or the values of an object."""
    if value is None or value is False:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return list(value.values())
    raise JsonFilterError("iterate")


def universal_newlines(text: str) -> str:
    """``text`` as Python's text-mode ``open()`` reads it back from a file."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# Dockerfiles, package manifests and hook pins
# ---------------------------------------------------------------------------

#: The Dockerfile.cli ARGs the scan compares; other build-time ARGs
#: (``BUILD_DATE``) would only add noise to the report.
DOCKERFILE_PIN_ALLOWLIST = frozenset(
    {
        "NODE_VERSION",
        "NPM_VERSION",
        "CDK_VERSION",
        "KUBECTL_VERSION",
        "AWSCLI_VERSION",
        "DOCKER_VERSION",
        "BUILDX_VERSION",
        "UV_VERSION",
        "SESSION_MANAGER_PLUGIN_VERSION",
        "PIP_VERSION",
    }
)
_ARG_LINE = re.compile(r"^\s*ARG\s+([A-Z_][A-Z0-9_]*)=(\S+)\s*$")


def extract_dockerfile_pins(path: str | Path = "Dockerfile.cli") -> list[str]:
    """``NAME|VALUE`` for each allowlisted ``ARG NAME=VALUE`` line of a Dockerfile.

    The line anchor keeps an ``ARG`` inside a comment or a RUN heredoc out,
    and a trailing ``# comment`` is dropped before matching. Empty for a
    missing file.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    pins = []
    for line in text.split("\n"):
        match = _ARG_LINE.fullmatch(line.split("#", 1)[0])
        if match and match.group(1) in DOCKERFILE_PIN_ALLOWLIST:
            pins.append(f"{match.group(1)}|{match.group(2)}")
    return pins


_EXACT_NPM_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$")


def extract_npm_direct_pins(path: str | Path = "package.json") -> list[str]:
    """``name|version`` for every exactly pinned direct dependency of one package.json.

    ``dependencies`` and ``devDependencies`` both count, since every
    repository-owned graph pins its tooling through devDependencies. A range
    or a tag is skipped: the npm package-management check already fails a
    graph that carries one. Empty for a missing or malformed file.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    try:
        manifest = json.loads(text)
    except json.JSONDecodeError:
        return []
    pins = []
    try:
        for section in ("dependencies", "devDependencies"):
            entries = manifest.get(section)
            if not isinstance(entries, dict):
                continue
            for name, version in sorted(entries.items()):
                if isinstance(version, str) and _EXACT_NPM_VERSION.fullmatch(version):
                    pins.append(f"{name}|{version}")
    except AttributeError:
        return pins
    return pins


def extract_precommit_hooks(path: str | Path = ".pre-commit-config.yaml") -> list[str]:
    """``repo|rev`` for each hook repository of ``.pre-commit-config.yaml``.

    ``repo: local`` and ``repo: meta`` stanzas have no upstream release and
    are skipped, as is a stanza without a ``rev``. Empty for a missing or
    malformed file.
    """
    if not Path(path).is_file():
        return []
    try:
        data = _load_yaml(path)
    except Exception:
        return []
    hooks = []
    try:
        for entry in (data or {}).get("repos", []) or []:
            repo = (entry or {}).get("repo", "") or ""
            rev = (entry or {}).get("rev", "") or ""
            if not repo or repo in ("local", "meta") or not rev:
                continue
            hooks.append(f"{repo}|{rev}")
    except AttributeError, TypeError:
        return hooks
    return hooks


def is_full_git_commit_sha(revision: str) -> bool:
    """Whether ``revision`` is a complete SHA-1 or SHA-256 object id."""
    return bool(re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", revision))


# ---------------------------------------------------------------------------
# EMR Serverless release labels
# ---------------------------------------------------------------------------

#: A GA EMR release label in either family: ``emr-N.N.N`` or
#: ``emr-spark-N.N.N``. Preview, beta and release-candidate labels carry a
#: suffix and do not match.
EMR_RELEASE_LABEL_RE = re.compile(r"emr-(spark-)?[0-9]+\.[0-9]+\.[0-9]+")


def list_emr_release_labels(region: str) -> list[str] | None:
    """Every release label ``aws emr list-release-labels`` knows in ``region``.

    The API pages at 100 labels and the AWS CLI does not follow its
    ``NextToken``, so this does. EMR Serverless' current major line is the
    "AWS runtime for Apache Spark" family, ``emr-spark-N.x.y``, listed after
    every classic ``emr-N.x.y`` label, on the last page: the one-page scan
    this replaced reported an ``emr-7.14.0`` pin as current while a newer
    major had been generally available for months. None when a page cannot
    be fetched or parsed.
    """
    labels: list[str] = []
    page = ""  # the NextToken of the previous page
    while True:
        argv = ["aws", "emr", "list-release-labels", "--region", region]
        if page:
            argv += ["--next-token", page]
        result = run_tool([*argv, "--output", "json"])
        if not result.ok:
            return None
        values = json_values(captured(result.stdout) + "\n")
        if values is None:
            return None
        for value in values:
            try:
                found = json_field(value, "ReleaseLabels")
            except JsonFilterError:
                return None
            # ``.ReleaseLabels[]?``: a null or scalar list is no labels, not an error.
            if isinstance(found, dict):
                found = list(found.values())
            labels += [raw_output(label) for label in found] if isinstance(found, list) else []
        # Every value was an object or null, so this lookup cannot fail.
        _, page = json_lookup(captured(result.stdout) + "\n", "NextToken")
        if not page:
            return labels


def emr_label_version(label: str) -> str:
    """The numeric version of a label: ``emr-7.14.0`` and ``emr-spark-8.0.0`` give ``7.14.0``, ``8.0.0``."""
    return label.removeprefix("emr-").removeprefix("spark-")


def _newest_named_version(pairs: Iterable[tuple[str, str]]) -> str:
    """``printf '%s %s' version name | sort -V | tail -1 | cut -d' ' -f2-``."""
    newest = newest_by_version(f"{version} {name}" for version, name in pairs)
    return newest.split(" ", 1)[1] if " " in newest else ""


def newest_emr_label(labels: Iterable[str], major: str = "") -> str:
    """The GA label with the highest version across both families, "" for none.

    Restricted to the ``major`` line when given. Ranked by version, not by
    label text, so ``emr-spark-8.0.0`` outranks ``emr-7.14.0``.
    """
    pairs = []
    for label in labels:
        if not EMR_RELEASE_LABEL_RE.fullmatch(label):
            continue
        version = emr_label_version(label)
        if major and version.split(".", 1)[0] != major:
            continue
        pairs.append((version, label))
    return _newest_named_version(pairs)


# ---------------------------------------------------------------------------
# Constants read without importing their module
# ---------------------------------------------------------------------------


def extract_constant_value(name: str, path: str | Path = "gco/stacks/constants.py") -> str:
    """A top-level ``NAME = "value"`` string from ``path``, matched by regex.

    The module is not imported (``gco.stacks`` pulls in the CDK stacks), so
    the CDK-enum checks can read ``LAMBDA_PYTHON_RUNTIME`` without assuming
    the project is installable. "" when the file or the assignment is missing.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return ""
    match = re.search(r"^" + re.escape(name) + r'\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return captured(match.group(1)) if match else ""


_NOTHING = object()


def _skip_annotation(tokens: Iterator[tokenize.TokenInfo]) -> tokenize.TokenInfo | None:
    """The ``=`` that ends an annotation, or the token that ends its line.

    The tokenizer always ends with ENDMARKER (or raises), so a token is
    always found.
    """
    depth = 0

    def ends_annotation(token: tokenize.TokenInfo) -> bool:
        nonlocal depth
        if token.type == tokenize.OP and token.string in "([{":
            depth += 1
        elif token.type == tokenize.OP and token.string in ")]}":
            depth -= 1
        return (token.type == tokenize.OP and token.string == "=" and depth == 0) or token.type in (
            tokenize.NEWLINE,
            tokenize.ENDMARKER,
        )

    return next(filter(ends_annotation, tokens), None)


def _assigned_expression(tokens: Iterator[tokenize.TokenInfo]) -> list[tuple[int, str]]:
    """The tokens after ``=`` up to the end of the logical line."""
    expression = []
    depth = 0
    for token in tokens:
        if token.type == tokenize.OP:
            if token.string in "([{":
                depth += 1
            elif token.string in ")]}":
                depth -= 1
        if token.type in (tokenize.NEWLINE, tokenize.ENDMARKER) and depth == 0:
            break
        expression.append((token.type, token.string))
    return expression


def _literal_constant(name: str, path: str | Path, *, annotated: bool) -> Any:
    """The literal a top-level ``name = <literal>`` assigns, or ``_NOTHING``.

    The source is tokenised, not imported: nothing runs, and grammar newer
    than the scanning interpreter elsewhere in the file does not matter.
    With ``annotated``, ``name: <annotation> = <literal>`` counts too.
    """
    if not Path(path).is_file():
        return _NOTHING
    try:
        source = Path(path).read_text(encoding="utf-8")
    except OSError:
        return _NOTHING
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    value: Any = _NOTHING
    try:
        for token in tokens:
            if not (token.type == tokenize.NAME and token.string == name and token.start[1] == 0):
                continue
            following = next(
                (tok for tok in tokens if tok.type not in (tokenize.NL, tokenize.COMMENT)), None
            )
            if annotated and following is not None and following[:2] == (tokenize.OP, ":"):
                following = _skip_annotation(tokens)
            if following is None or following[:2] != (tokenize.OP, "="):
                continue
            expression = _assigned_expression(tokens)
            with contextlib.suppress(SyntaxError, ValueError):
                value = ast.literal_eval(tokenize.untokenize(expression))
            break
    except tokenize.TokenError:
        return _NOTHING
    return value


def _safe_literal_constant(name: str, path: str | Path, *, annotated: bool) -> Any:
    try:
        return _literal_constant(name, path, annotated=annotated)
    except Exception:
        return _NOTHING


def extract_python_literal_constant(name: str, path: str | Path, key_path: str = "") -> str:
    """A literal-valued top-level constant, read like :func:`extract_python_string_constant`.

    The assignment may carry a type annotation (``NAME: tuple[str, ...] =
    (...)``) and the value may be any literal: a string is returned as is, a
    list or tuple of strings comma-joined, and with ``key_path``
    (``managed.slurm_version``) a dict is walked key by key to the string
    found there. "" for anything else.
    """
    value = _safe_literal_constant(name, path, annotated=True)
    if value is _NOTHING:
        return ""
    for key in [part for part in key_path.split(".") if part]:
        value = value.get(key) if isinstance(value, dict) else None
    if isinstance(value, str):
        return captured(value)
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return captured(",".join(value))
    return ""


# ---------------------------------------------------------------------------
# What the installed aws-cdk-lib, endoflife.date and the registries offer
# ---------------------------------------------------------------------------

#: Run by ``${CDK_ENUM_PYTHON:-python3}``: the interpreter whose aws-cdk-lib
#: the CDK enum check reads (the deps-scan workflow's virtualenv holding the
#: latest release). Suffixed members (``PYTHON_3_14_PROVIDED``) are ignored.
LATEST_LAMBDA_PYTHON_RUNTIME_PY = """
import re
try:
    from aws_cdk import aws_lambda
except Exception:
    raise SystemExit(0)
versions = []
for name in dir(aws_lambda.Runtime):
    m = re.match(r'^PYTHON_(\\d+)_(\\d+)$', name)
    if m:
        versions.append((int(m.group(1)), int(m.group(2)), name))
if versions:
    print(max(versions)[2])
"""

LATEST_LAMBDA_NODEJS_RUNTIME_PY = """
import re
try:
    from aws_cdk import aws_lambda
except Exception:
    raise SystemExit(0)
versions = []
for name in dir(aws_lambda.Runtime):
    m = re.match(r'^NODEJS_(\\d+)_X$', name)
    if m:
        versions.append((int(m.group(1)), name))
if versions:
    print(max(versions)[1])
"""


def cdk_enum_python() -> str:
    """``$CDK_ENUM_PYTHON``, or ``python3`` when it is unset or empty."""
    return os.environ.get("CDK_ENUM_PYTHON") or "python3"


def cdk_importable() -> bool:
    """Whether the CDK enum interpreter can ``import aws_cdk``."""
    return run_tool([cdk_enum_python(), "-c", "import aws_cdk"]).ok


def get_latest_lambda_python_runtime() -> str:
    """The highest ``Runtime.PYTHON_X_Y`` member the installed aws-cdk-lib exposes, or ""."""
    return captured(run_tool([cdk_enum_python(), "-c", LATEST_LAMBDA_PYTHON_RUNTIME_PY]).stdout)


def get_latest_lambda_nodejs_runtime() -> str:
    """The highest ``Runtime.NODEJS_<major>_X`` member the installed aws-cdk-lib exposes, or ""."""
    return captured(run_tool([cdk_enum_python(), "-c", LATEST_LAMBDA_NODEJS_RUNTIME_PY]).stdout)


def _today() -> str:
    # The local date, which the expiry and epoch windows have always used.
    return datetime.date.today().isoformat()  # noqa: DTZ011


def _cycle_key(cycle: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(part) for part in cycle.split("."))
    except ValueError:
        return None


def get_latest_endoflife_cycle(product: str) -> str:
    """The highest cycle endoflife.date lists as shipped and still supported, or "".

    endoflife.date is an unauthenticated JSON endpoint that already carries
    ``releaseDate`` and ``eol``, so prerelease and end-of-life cycles are
    easy to drop. Interpreters are pinned by series (``3.14``), the way
    .python-version pins them. "" on a network failure or a schema change,
    which the caller treats as a skip, not drift.
    """
    body = curl_body(f"https://endoflife.date/api/{product}.json").stdout
    try:
        data = json.loads(body)
    except Exception:
        return ""
    today = _today()
    candidates = []
    try:
        for entry in data:
            cycle = entry.get("cycle", "")
            release = entry.get("releaseDate", "") or ""
            eol = entry.get("eol", "")
            if not cycle or "." not in cycle:
                continue
            if isinstance(release, str) and release > today:
                continue
            if isinstance(eol, str) and eol and eol < today:
                continue
            key = _cycle_key(cycle)
            if key is not None:
                candidates.append((key, cycle))
        return captured(str(max(candidates)[1])) if candidates else ""
    except AttributeError, TypeError:
        return ""


def get_latest_python_release() -> str:
    """The supported Python series, for the Lambda runtime comparison."""
    return get_latest_endoflife_cycle("python")


def _sed_lines(value: str, pattern: str) -> str:
    """``printf '%s\\n' value | sed -nE 's/^pattern$/\\1/p'``: group 1 of each matching line."""
    compiled = re.compile(pattern)
    found = [match.group(1) for line in value.split("\n") if (match := compiled.fullmatch(line))]
    return captured("\n".join(found))


def ubuntu_variant_release(tag: str) -> str:
    """The Ubuntu release an ``-ubuntuXX.YY`` tag variant names (``26.05.5-ubuntu24.04`` gives ``24.04``)."""
    return _sed_lines(tag, r".*-ubuntu([0-9]{2}\.[0-9]{2})")


def get_latest_ubuntu_lts() -> str:
    """The newest Ubuntu LTS that has shipped its first point release and is supported.

    Interim releases are never candidates, and a new LTS stays out until its
    ``.1`` point release, the conventional "ready to adopt" marker (also
    when ``do-release-upgrade`` starts offering LTS to LTS). "" on a network
    failure or a schema change.
    """
    body = curl_body("https://endoflife.date/api/ubuntu.json").stdout
    try:
        data = json.loads(body)
    except Exception:
        return ""
    today = _today()
    candidates = []
    try:
        for entry in data:
            cycle = str(entry.get("cycle", "") or "")
            latest = str(entry.get("latest", "") or "")
            release = entry.get("releaseDate", "") or ""
            eol = entry.get("eol", "")
            if entry.get("lts") is not True or "." not in cycle:
                continue
            if isinstance(release, str) and release > today:
                continue
            if isinstance(eol, str) and eol and eol < today:
                continue
            if not latest.startswith(cycle + "."):
                continue
            key = _cycle_key(cycle)
            if key is not None:
                candidates.append((key, cycle))
        return captured(max(candidates)[1]) if candidates else ""
    except AttributeError, TypeError:
        return ""


# ---------------------------------------------------------------------------
# AWS PCS pins
#
# The managed PCS backend (gco/stacks/pcs_cluster.py, gco/pcs_config.py,
# lambda/pcs-lookup/handler.py) pins four things no package manager watches:
# the AWS-maintained node lifecycle scripts it runs (immutable ``-vX.Y.Z``
# objects in the public ``aws-pcs-repo-<region>`` bucket), the Slurm versions
# a cluster may be created with (and the default), and the AMI families the
# lookup Lambda resolves (the PCS-ready DLAMI base and the sample AMI's OS).
# ---------------------------------------------------------------------------

#: An immutable PCS node lifecycle script object: ``mount-efs-v1.0.0.sh``.
#: The moving ``-v1-latest`` aliases do not match.
PCS_LIFECYCLE_SCRIPT_RE = re.compile(r"([a-z0-9-]+)-v([0-9]+\.[0-9]+\.[0-9]+)\.sh")

#: The AWS PCS User Guide page that publishes the supported Slurm versions
#: and their EOL dates. There is no API for this list: the PCS service model
#: documents it in prose that lags the page by a release.
PCS_SLURM_VERSIONS_URL = "https://docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html"


def pcs_lifecycle_script_parts(name: str) -> tuple[str, str] | None:
    """``(base, version)`` of an immutable script name (``mount-efs-v1.0.0.sh``).

    None for anything else: a ``-v1-latest`` alias, a ``.sha256`` sidecar, a
    bare name.
    """
    match = PCS_LIFECYCLE_SCRIPT_RE.fullmatch(name)
    return (match.group(1), match.group(2)) if match else None


def list_pcs_lifecycle_scripts(region: str, prefix: str) -> list[str] | None:
    """The object names under ``prefix/`` in the Region's ``aws-pcs-repo-<region>`` bucket.

    The bucket admits any AWS principal (anonymous listing is refused), so
    the OIDC role carries ``s3:ListBucket`` on ``arn:aws:s3:::aws-pcs-repo-*``;
    the AWS CLI pages ``list-objects-v2`` itself. None when the listing
    cannot be fetched or parsed.
    """
    result = run_tool(
        [
            "aws", "s3api", "list-objects-v2",
            "--bucket", f"aws-pcs-repo-{region}",
            "--prefix", f"{prefix}/",
            "--region", region,
            "--query", "Contents[].Key",
            "--output", "json",
        ]
    )  # fmt: skip
    if not result.ok:
        return None
    values = json_values(captured(result.stdout) + "\n")
    if values is None:
        return None
    names = []
    try:
        for value in values:
            for key in iterate_or_empty(value):
                names.append(
                    key.removeprefix(f"{prefix}/") if isinstance(key, str) else raw_output(key)
                )
    except JsonFilterError:
        return None
    return names


def newest_pcs_lifecycle_script(names: Iterable[str], base: str, major: str = "") -> str:
    """The highest immutable ``<base>-vX.Y.Z.sh`` among ``names``, within ``major`` when given.

    The ``-v1-latest`` alias is never a candidate: the pin is immutable on
    purpose, so the report names the version to move to.
    """
    pairs = []
    for name in names:
        parts = pcs_lifecycle_script_parts(name)
        if parts is None or parts[0] != base:
            continue
        if major and parts[1].split(".", 1)[0] != major:
            continue
        pairs.append((parts[1], name))
    return _newest_named_version(pairs)


def pcs_dlami_family(parameter: str) -> str:
    """The DLAMI base a lookup parameter names: ``/aws/service/pcs/ami/<base>/...`` gives ``<base>``."""
    return _sed_lines(parameter, r"/aws/service/pcs/ami/([^/]+)/.*")


def pcs_sample_ami_family(pattern: str) -> str:
    """The OS base of a sample-AMI name pattern: ``aws-pcs-sample_ami-al2023-...`` gives ``al2023``."""
    return _sed_lines(pattern, r"aws-pcs-sample_ami-([a-z0-9]+)-.*")


def _families(argv: Sequence[str], pattern: str) -> list[str] | None:
    result = run_tool(argv)
    if not result.ok:
        return None
    values = json_values(captured(result.stdout) + "\n")
    if values is None:
        return None
    try:
        names = [raw_output(item) for value in values for item in iterate_or_empty(value)]
    except JsonFilterError:
        return None
    compiled = re.compile(pattern)
    found = {
        match.group(1)
        for name in names
        for line in name.split("\n")
        if (match := compiled.fullmatch(line))
    }
    return sorted(found)


def list_pcs_dlami_families(region: str) -> list[str] | None:
    """Every PCS-ready DLAMI base in the public SSM tree ``/aws/service/pcs/ami``, deduplicated.

    IAM: ``ssm:GetParametersByPath`` on the public ``parameter/aws/service/pcs/*``
    tree. None when the lookup cannot be fetched or parsed.
    """
    return _families(
        [
            "aws", "ssm", "get-parameters-by-path",
            "--path", "/aws/service/pcs/ami", "--recursive",
            "--region", region,
            "--query", "Parameters[].Name",
            "--output", "json",
        ],
        r"/aws/service/pcs/ami/([^/]+)/.*",
    )  # fmt: skip


def list_pcs_sample_ami_families(region: str) -> list[str] | None:
    """Every OS base Amazon publishes PCS sample AMIs on, deduplicated.

    IAM: ``ec2:DescribeImages``. None when the lookup cannot be fetched or parsed.
    """
    return _families(
        [
            "aws", "ec2", "describe-images",
            "--owners", "amazon",
            "--region", region,
            "--filters", "Name=name,Values=aws-pcs-sample_ami-*",
            "--query", "Images[].Name",
            "--output", "json",
        ],
        r"aws-pcs-sample_ami-([a-z0-9]+)-.*",
    )  # fmt: skip


def newest_pcs_ami_family(current: str, families: Iterable[str]) -> str:
    """The newest family in ``current``'s OS line, when it is newer than ``current``.

    A line is the name with its trailing release digits stripped, so only a
    newer release of the same OS qualifies: ``dlami-base-ubuntu2604`` for a
    ``dlami-base-ubuntu2404`` pin, ``al2025`` for ``al2023``. Another OS
    (``amzn2`` beside ``al2023``) is a human decision, not drift. "" when the
    pin is already its line's newest.
    """
    stem = captured(
        "\n".join(re.sub(r"[0-9]+$", "", line, count=1) for line in current.split("\n"))
    )
    try:
        line_pattern = re.compile("^" + stem + "[0-9]+$")
    except re.error:
        return ""
    candidates = [line for line in [current, *families] if line_pattern.search(line)]
    newest = newest_by_version(candidates)
    return newest if newest and newest != current else ""


class _Tables(HTMLParser):
    """The cell text of every table of an HTML page, in page order."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self.row: list[str] | None = None
        self.cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.tables[-1].append(self.row)
            self.row = None

    def handle_data(self, data: str) -> None:
        if self.cell is not None:
            self.cell.append(data)


def _us_date(cell: str) -> str:
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", cell.strip())
    if not match:
        return ""
    try:
        return datetime.date(
            int(match.group(3)), int(match.group(1)), int(match.group(2))
        ).isoformat()
    except ValueError:
        return ""


def fetch_pcs_slurm_versions() -> list[str]:
    """``version|status|eol`` for every Slurm version the AWS PCS User Guide lists.

    ``status`` is ``supported`` for the rows of the page's first table (the
    "Supported Slurm versions" one) and ``unsupported`` for every later
    table; ``eol`` is the "AWS PCS EOL date" column as ISO ``YYYY-MM-DD``
    (the page prints ``M/D/YYYY``; an unparseable cell is empty). Empty on a
    fetch failure or a page without a version table, which the caller
    treats as a skip.
    """
    page = curl_body(PCS_SLURM_VERSIONS_URL, max_time=20).stdout
    parser = _Tables()
    try:
        parser.feed(universal_newlines(page))
    except Exception:
        return []
    rows = []
    for index, table in enumerate(parser.tables):
        status = "supported" if index == 0 else "unsupported"
        for row in table:
            if len(row) < 4 or not re.fullmatch(r"\d+\.\d+", row[0]):
                continue
            rows.append(f"{row[0]}|{status}|{_us_date(row[3])}")
    return rows


# ---------------------------------------------------------------------------
# SageMaker HyperPod health-monitoring agent (HMA)
#
# GCO installs the agent on its HyperPod nodes from a copy of the HyperPod
# team's chart (aws/sagemaker-hyperpod-cli,
# helm_chart/HyperPodHelmChart/charts/health-monitoring-agent): the
# DaemonSets live in
# lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml,
# the agent image tag and the per-Region ECR accounts in gco/hyperpod_config.py.
# The copy's DaemonSets select on GCO's gco.aws/accelerator node label, whose
# value comes from each instance type's family in
# gco/config/accelerator_catalog.json, where upstream's select on instance-type
# lists. So the scan checks the types in upstream's NVIDIA and Neuron lists
# against the catalog's families rather than against a copy of the lists. The
# chart is published as source only (no index the helm-installer could
# consume), so nothing else notices when it moves. The raw files are public
# and read without the GitHub API: no credentials, no quota.
# ---------------------------------------------------------------------------

#: Where the upstream chart's files are read from; ``HMA_UPSTREAM_RAW_BASE``
#: overrides it for a fork.
HMA_UPSTREAM_RAW_BASE_DEFAULT = (
    "https://raw.githubusercontent.com/aws/sagemaker-hyperpod-cli/main/helm_chart"
)
#: The chart's DaemonSet template (the DaemonSets and their instance-type
#: lists), its values file (the lists the template takes from it), its helpers
#: (the default image tag) and the chart readme (the Region table).
HMA_UPSTREAM_PATHS = {
    "template": "HyperPodHelmChart/charts/health-monitoring-agent/templates/health-monitoring-agent.yaml",
    "values": "HyperPodHelmChart/charts/health-monitoring-agent/values.yaml",
    "helpers": "HyperPodHelmChart/charts/health-monitoring-agent/templates/_helpers.tpl",
    "readme": "readme.md",
}


def hma_upstream_raw_base() -> str:
    return os.environ.get("HMA_UPSTREAM_RAW_BASE") or HMA_UPSTREAM_RAW_BASE_DEFAULT


def fetch_hma_upstream_file(name: str) -> str | None:
    """The named raw upstream file (``template``, ``values``, ``helpers`` or ``readme``).

    None on a transport or HTTP failure or an unknown name, so the caller
    skips the section instead of comparing against an empty page.
    """
    path = HMA_UPSTREAM_PATHS.get(name)
    if path is None:
        return None
    result = curl_body(f"{hma_upstream_raw_base()}/{path}", max_time=20)
    return universal_newlines(result.stdout) if result.ok else None


_QUOTES = "\"'"
_INSTANCE_TYPE_KEY = re.compile(
    r"^[ \t]*-[ \t]*key:[ \t]*node\.kubernetes\.io/instance-type[ \t]*$"
)
_INLINE_VALUES = re.compile(r"^[ \t]*values:[ \t]*\[(.*)\][ \t]*$")
_BLOCK_VALUES = re.compile(r"^[ \t]*values:[ \t]*$")
_LIST_ITEM = re.compile(r"^[ \t]*-[ \t]*(\S+)[ \t]*$")
_NEXT_KEY = re.compile(r"^[ \t]*-[ \t]*key:")
#: A template line that writes a list from the chart's values file:
#: ``{{- toYaml .Values.<key> | nindent <n> }}``.
_VALUES_LIST = re.compile(
    r"^[ \t]*\{\{-?[ \t]*toYaml[ \t]+\.Values\.([A-Za-z0-9_]+)[ \t]*\|[ \t]*nindent[ \t]+\d+[ \t]*-?\}\}[ \t]*$"
)


def _daemonset_documents(text: str) -> Iterator[tuple[str, str]]:
    """``(name, document)`` for each named DaemonSet of a manifest or chart template, in order."""
    for document in re.split(r"^---[ \t]*$", text, flags=re.MULTILINE):
        if not re.search(r"^kind:[ \t]*DaemonSet[ \t]*$", document, re.MULTILINE):
            continue
        name = re.search(r"^  name:[ \t]*(\S+)[ \t]*$", document, re.MULTILINE)
        if name:
            yield name.group(1).strip(_QUOTES), document


def hma_daemonsets(text: str) -> list[str]:
    """The names of the DaemonSets in a manifest or chart template, in file order."""
    return [name for name, _ in _daemonset_documents(text)]


def hma_values_list(text: str, key: str) -> list[str]:
    """The top-level list ``key`` of a chart's values file; empty when it is absent or not a list."""
    try:
        import yaml

        document = yaml.safe_load(text)
    except Exception:
        return []
    value = document.get(key) if isinstance(document, dict) else None
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def hma_instance_types(text: str, daemonset: str, chart_values: str = "") -> list[str]:
    """The ``node.kubernetes.io/instance-type`` values of a DaemonSet's required node affinity.

    A text scan of the upstream chart's template rather than a YAML load,
    because it is a Helm template (``{{ .Values.namespace }}``) no YAML parser
    accepts: the ``- key:`` line, then ``values:`` with one item per line (an
    inline ``values: [...]`` list is read too). The template takes its lists
    from the chart's values file (``{{- toYaml .Values.nvidiaInstanceTypes |
    nindent 22 }}``, since the 1.0.3557.0 agent release); such a line is read
    from ``chart_values``, the text of that file. Empty when the DaemonSet or
    the list is absent.
    """
    for name, document in _daemonset_documents(text):
        if name != daemonset:
            continue
        lines = document.splitlines()
        start = next(
            (index for index, line in enumerate(lines) if _INSTANCE_TYPE_KEY.fullmatch(line)),
            None,
        )
        if start is None:
            return []
        values: list[str] = []
        for index in range(start + 1, len(lines)):
            inline = _INLINE_VALUES.fullmatch(lines[index])
            if inline:
                values = [
                    item.strip().strip(_QUOTES)
                    for item in inline.group(1).split(",")
                    if item.strip()
                ]
                break
            if _BLOCK_VALUES.fullmatch(lines[index]):
                for item_line in lines[index + 1 :]:
                    reference = _VALUES_LIST.fullmatch(item_line)
                    if reference:
                        values.extend(hma_values_list(chart_values, reference.group(1)))
                        continue
                    item = _LIST_ITEM.fullmatch(item_line)
                    if not item:
                        break
                    values.append(item.group(1).strip(_QUOTES))
                break
            if _NEXT_KEY.match(lines[index]):
                break
        return values
    return []


#: Upstream's DaemonSets that select on an instance-type list, and the
#: accelerator class (the ``gco.aws/accelerator`` value) each list's types
#: must have in the catalog; every other type runs the non-accelerated agent.
HMA_ACCELERATED_DAEMONSETS = {
    "health-monitoring-agent": "nvidia",
    "health-monitoring-agent-non-nvidia": "neuron",
}


def hma_instance_family(instance_type: str) -> str:
    """The catalog family of an instance type: ``ml.p6-b200.48xlarge`` is ``p6-b200``.

    The parse of ``gco/hyperpod_accelerators.py`` (``instance_family``), which
    the scan cannot import; tests/test_lib_dependency_scan.py holds the two
    together.
    """
    return instance_type.removeprefix("ml.").partition(".")[0]


def extract_hma_catalog_families(
    path: str | Path = "gco/config/accelerator_catalog.json",
) -> dict[str, str]:
    """``family -> accelerator`` from the accelerator catalog's ``families``.

    Read as JSON by path: the scan does not import the gco package. Empty for
    a missing or unreadable file, or one without families, so the caller
    skips the section; a family without a string accelerator is left out.
    """
    text = read_text(path)
    try:
        document = json.loads(text) if text is not None else None
    except ValueError:
        return {}
    families = document.get("families") if isinstance(document, dict) else None
    if not isinstance(families, dict):
        return {}
    return {
        str(family): str(policy["accelerator"])
        for family, policy in families.items()
        if isinstance(policy, dict) and isinstance(policy.get("accelerator"), str)
    }


def extract_hma_daemonsets(path: str | Path) -> list[str]:
    """:func:`hma_daemonsets` of a file; empty for a missing one."""
    text = read_text(path) if Path(path).is_file() else None
    return hma_daemonsets(text) if text is not None else []


def hma_default_tag(text: str) -> str:
    """The image tag the chart deploys by default: ``.Values.imageTag | default "<tag>"``."""
    match = re.search(r"\.Values\.imageTag[ \t]*\|[ \t]*default[ \t]+(\S+)", text)
    return match.group(1).strip(_QUOTES) if match else ""


def extract_hma_default_tag(path: str | Path) -> str:
    text = read_text(path) if Path(path).is_file() else None
    return hma_default_tag(text) if text is not None else ""


_HMA_README_ROW = re.compile(
    r"^[ \t]*([a-z]{2}(?:-gov)?-[a-z]+-\d+)[ \t]*\(.*\):[ \t]*(\d{12})\.dkr\.ecr\.\1\.amazonaws\.com/"
    r"hyperpod-health-monitoring-agent:(\S+)[ \t]*$"
)


def hma_readme_regions(text: str) -> list[str]:
    """``region|account|tag`` for each row of the chart readme's "Supported Regions" list.

    Each row reads ``<region> (<name>): <account>.dkr.ecr.<region>.amazonaws.com/hyperpod-health-monitoring-agent:<tag>``;
    the first mention of a Region wins.
    """
    rows = []
    seen = set()
    for line in text.splitlines():
        match = _HMA_README_ROW.fullmatch(line)
        if match and match.group(1) not in seen:
            seen.add(match.group(1))
            rows.append(f"{match.group(1)}|{match.group(2)}|{match.group(3)}")
    return rows


def extract_hma_readme_regions(path: str | Path) -> list[str]:
    text = read_text(path) if Path(path).is_file() else None
    return hma_readme_regions(text) if text is not None else []


def extract_hma_region_accounts(path: str | Path = "gco/hyperpod_config.py") -> list[str]:
    """``region|account`` for each ``HEALTH_MONITORING_AGENT_ACCOUNTS`` entry.

    Read from the source text: the module imports the project, so it is
    read rather than imported, like the PCS pins.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    match = re.search(
        r"^HEALTH_MONITORING_AGENT_ACCOUNTS[^=]*=[ \t]*\{(.*?)^\}", text, re.MULTILINE | re.DOTALL
    )
    if not match:
        return []
    entry = r'"([a-z]{2}(?:-gov)?-[a-z]+-\d+)"[ \t]*:[ \t]*"(\d{12})"'
    return [f"{region}|{account}" for region, account in re.findall(entry, match.group(1))]


_HOOK_TAG = re.compile(r"^v?\d+\.\d+(?:\.\d+)?$")


def _github_owner_repo(value: str) -> str:
    """``value`` when it is exactly ``owner/repo`` (one slash), else ""."""
    return value if value.count("/") == 1 else ""


def get_latest_precommit_hook_release(repo_url: str) -> str:
    """The newest semver-shaped tag of a GitHub-hosted pre-commit hook, or "".

    The tags endpoint, not ``releases/latest``, because pre-commit pins
    ``rev:`` to a Git tag and several hooks tag without cutting a release.
    ``vX.Y.Z``, ``X.Y.Z`` and ``X.Y`` tags compete by version; prerelease
    suffixes are dropped. "" for an empty URL, a host other than github.com,
    a URL that is not ``owner/repo``, a failed lookup or no matching tag.
    The call goes through :func:`github_api_get`, so it is authenticated
    whenever ``GITHUB_TOKEN`` is set.
    """
    if not repo_url:
        return ""
    cleaned = repo_url.removesuffix(".git").removesuffix("/")
    if not cleaned.startswith("https://github.com/"):
        return ""
    owner_repo = _github_owner_repo(cleaned.removeprefix("https://github.com/"))
    if not owner_repo:
        return ""
    body = github_api_get(f"https://api.github.com/repos/{owner_repo}/tags?per_page=100") or ""
    try:
        data = json.loads(body)
        candidates = []
        for entry in data or []:
            name = (entry or {}).get("name", "")
            if not _HOOK_TAG.fullmatch(name):
                continue
            # int() reads every digit the pattern's \d admits.
            candidates.append((tuple(int(part) for part in name.lstrip("v").split(".")), name))
        return captured(max(candidates)[1]) if candidates else ""
    except Exception:
        return ""


def extract_default_images(path: str | Path = "gco/stacks/default_images.json") -> list[str]:
    """``repository:tag`` for each default image pinned in ``gco/stacks/default_images.json``.

    The vLLM, SGLang and Triton serving images, the example Jobs' base
    images and the PyTorch, Ray and MariaDB images. The file is data, not a
    Dockerfile ``FROM`` or a manifest ``image:`` line, so neither Dependabot
    nor the manifest sweeps read it; this feeds its pins to the image sweep.
    An entry without a string repository and tag is skipped. Empty when the
    file is absent or is not the expected JSON.
    """
    text = read_text(path) if Path(path).is_file() else None
    values = json_values(text) if text is not None else None
    if values is None:
        return []
    refs = []
    try:
        for value in values:
            images = json_field(value, "images")
            if isinstance(images, dict):
                entries = list(images.values())
            elif isinstance(images, list):
                entries = images
            else:
                raise JsonFilterError("to_entries")
            for entry in entries:
                repository = json_field(entry, "repository")
                tag = json_field(entry, "tag")
                if isinstance(repository, str) and isinstance(tag, str):
                    refs.append(f"{repository}:{tag}")
    except JsonFilterError:
        return []
    output = captured("\n".join(refs))
    return output.split("\n") if output else []


def extract_chart_value_images(path: str | Path = "lambda/helm-installer/charts.yaml") -> list[str]:
    """One ``image:tag`` for every values mapping in charts.yaml that pins a repository and a tag.

    Two pin shapes are read: ``repository`` + ``tag``, and ``registry`` +
    ``repository`` + ``tag``. The registry must join the reference, or a
    ghcr-hosted repository is resolved against docker.io and every monthly
    scan reports a false incomplete lookup. A tag-less pin follows the
    chart's appVersion, which the Helm chart sweep already reports, and a
    registry-less single-segment repository is ambiguous, so neither is
    emitted. Empty for a missing or unparseable file.
    """
    if not Path(path).is_file():
        return []
    try:
        data = _load_yaml(path)
    except Exception:
        return []
    refs: list[str] = []

    def find_images(node: Any) -> None:
        if isinstance(node, dict):
            registry = node.get("registry", "")
            repository = node.get("repository", "")
            tag = node.get("tag", "")
            if repository and tag:
                if registry:
                    refs.append(f"{registry}/{repository}:{tag}")
                elif "/" in repository:
                    refs.append(f"{repository}:{tag}")
            for value in node.values():
                find_images(value)
        elif isinstance(node, list):
            for item in node:
                find_images(item)

    try:
        for _name, cfg in ((data or {}).get("charts") or {}).items():
            if isinstance(cfg, dict):
                find_images(cfg.get("values") or {})
    except Exception:
        return refs
    return refs


#: The model defaults of ``cdk.json`` ``context.bedrock``: Mission sampling, the
#: capacity advisor and the three ``gco autopilot`` engines, then Mission
#: memory's embedding model. The workload corpus' embedding model is
#: ``context.vector_store.embedding_model_id``, an optional block.
BEDROCK_MODEL_KEYS = (
    "mission_default_model_id",
    "capacity_advisor_default_model_id",
    "claude_code_default_model_id",
    "codex_default_model_id",
    "opencode_default_model_id",
    "embedding_model_id",
)


def extract_default_bedrock_model(
    path: str | Path = "cdk.json", leaf: str = "mission_default_model_id", block: str = "bedrock"
) -> str:
    """A Bedrock model id configured at ``context.<block>.<leaf>`` in cdk.json.

    The generation leaves (``mission_default_model_id``,
    ``capacity_advisor_default_model_id``, ``claude_code_default_model_id``,
    ...) are independent knobs, each compared with the newest release of its
    model family; ``block`` selects ``vector_store`` for the workload corpus'
    own embedding model. "" when the file is absent or malformed or the key
    holds no non-empty string.
    """
    if not Path(path).is_file():
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        value = data.get("context", {}).get(block, {}).get(leaf)
    except Exception:
        value = None
    return value.strip() if isinstance(value, str) and value.strip() else ""


_REVISION_SUFFIX = re.compile(r"-v\d+(?::\d+)?\Z")


def bedrock_model_family(model_id: str) -> str:
    """The model family of a Bedrock inference profile id: geography, provider, name words.

    Numeric version, generation and date tokens are dropped, and so is a
    single-letter generation marker (``k3``) after a name word, so two
    releases of one model line share a family::

        us.amazon.nova-pro-v1:0                      -> us.amazon.nova-pro
        global.amazon.nova-3-lite-v1:0               -> global.amazon.nova-lite
        us.anthropic.claude-sonnet-4-5-20250929-v1:0 -> us.anthropic.claude-sonnet
        global.anthropic.claude-opus-4-6-v1          -> global.anthropic.claude-opus
        global.openai.gpt-5.7-sol                    -> global.openai.gpt-sol
        global.moonshotai.kimi-k4                    -> global.moonshotai.kimi

    The trailing revision comes as ``-vMAJOR:MINOR``, ``-vMAJOR`` or not at
    all, and all three are stripped: matching only the first would file
    ``claude-opus-4-6-v1`` under a phantom family and stop reporting drift
    against ``claude-opus-5``. Folding the generation into the version
    rather than the family reports a Nova 1 to Nova 2 move as drift while
    tiers (nova-pro, nova-lite) and providers stay apart. The marker is only
    folded after a name word, so ``deepseek.r1`` and ``deepseek.v3`` keep
    separate families.
    """
    core = _REVISION_SUFFIX.sub("", model_id)
    parts = core.split(".")
    if len(parts) >= 3:
        geo, provider, name = parts[0], parts[1], ".".join(parts[2:])
    elif len(parts) == 2:
        geo, provider, name = "", parts[0], parts[1]
    else:
        geo, provider, name = "", "", core
    words = [token for token in name.split("-") if token]
    tokens = [
        token
        for index, token in enumerate(words)
        if not re.fullmatch(r"\d+(?:\.\d+)*", token)
        and not (index > 0 and re.fullmatch(r"[A-Za-z]\d+(?:\.\d+)*", token))
    ]
    prefix = ".".join(part for part in (geo, provider) if part)
    return prefix + ("." + "-".join(tokens) if tokens else "")


def _model_key(model_id: str) -> list[int]:
    return [int(number) for number in re.findall(r"\d+", model_id)]


def compare_bedrock_model(current: str, candidate: str) -> str:
    """``newer``, ``same`` or ``older`` by the tuple of every integer in the id.

    Callers scope to one family first (:func:`bedrock_model_family`); this
    only compares the integer key (version, generation, date, revision).
    """
    left, right = _model_key(current), _model_key(candidate)
    return "same" if left == right else ("newer" if right > left else "older")


def _newest_in_family(current: str, candidates: Iterable[str]) -> str:
    target = bedrock_model_family(current)
    matching = [
        candidate
        for candidate in candidates
        if candidate and _model_key(candidate) and bedrock_model_family(candidate) == target
    ]
    matching.sort(key=_model_key)
    return matching[-1] if matching else ""


def _bedrock_listing(argv: Sequence[str], current: str) -> Any:
    if not current or not re.search(r"[0-9]", current):
        return None
    try:
        return json.loads(run_tool(argv).stdout)
    except Exception:
        return None


def get_latest_bedrock_model(current: str, region: str = "us-east-1") -> str:
    """The newest ACTIVE system-defined inference profile in ``current``'s model family.

    From ``aws bedrock list-inference-profiles --type-equals SYSTEM_DEFINED``
    (IAM: ``bedrock:ListInferenceProfiles``) in us-east-1, the advisor and
    Mission sampling default Region, so ``global.*`` and geography-scoped
    profiles resolve consistently. Another tier or provider is never
    suggested: switching those is a human decision, not drift. "" on any
    failure (no credentials, throttling, a schema change, no comparable
    profile), which the caller marks as a skipped check.
    """
    data = _bedrock_listing(
        [
            "aws", "bedrock", "list-inference-profiles",
            "--type-equals", "SYSTEM_DEFINED",
            "--region", region,
            "--output", "json",
        ],
        current,
    )  # fmt: skip
    if data is None:
        return ""
    try:
        candidates = []
        for profile in data.get("inferenceProfileSummaries", []) or []:
            profile_id = profile.get("inferenceProfileId", "") or ""
            if (profile.get("status") or "ACTIVE") != "ACTIVE":
                continue
            candidates.append(profile_id)
        return captured(_newest_in_family(current, candidates))
    except Exception:
        return ""


def get_latest_bedrock_embedding_model(current: str, region: str = "us-east-1") -> str:
    """The newest ACTIVE text-embedding foundation model in ``current``'s model family.

    From ``aws bedrock list-foundation-models --by-output-modality EMBEDDING``
    (IAM: ``bedrock:ListFoundationModels``). Embedding models are plain
    foundation models, not inference profiles; the family scoping and the
    version ranking are those of :func:`get_latest_bedrock_model`. Adopting a
    newer embedding model means re-embedding stored vectors, which the
    report says. A model without a lifecycle counts as ACTIVE; LEGACY ones
    are skipped.
    """
    data = _bedrock_listing(
        [
            "aws", "bedrock", "list-foundation-models",
            "--by-output-modality", "EMBEDDING",
            "--region", region,
            "--output", "json",
        ],
        current,
    )  # fmt: skip
    if data is None:
        return ""
    try:
        candidates = []
        for model in data.get("modelSummaries", []) or []:
            model_id = model.get("modelId", "") or ""
            lifecycle = (model.get("modelLifecycle") or {}).get("status") or "ACTIVE"
            if lifecycle != "ACTIVE":
                continue
            candidates.append(model_id)
        return captured(_newest_in_family(current, candidates))
    except Exception:
        return ""


#: The scopes Bedrock puts in front of a system-defined cross-Region inference
#: profile id, as ``INFERENCE_PROFILE_GEOGRAPHIES`` in ``gco/bedrock.py`` lists
#: them (tests/test_lib_dependency_scan.py holds the two to each other).
BEDROCK_PROFILE_SCOPES = ("global", "us", "us-gov", "ca", "eu", "apac", "jp", "au", "in")


def bedrock_base_model_id(model_id: str) -> str:
    """The foundation model an inference-profile id routes to: the id without its scope.

    ``us.amazon.nova-pro-v1:0`` gives ``amazon.nova-pro-v1:0``; a foundation
    model id (``amazon.titan-embed-text-v2:0``) is returned as it is.
    ``GetFoundationModel`` answers "Model not found." for a profile id.
    """
    scope, dot, rest = model_id.partition(".")
    return rest if dot and scope in BEDROCK_PROFILE_SCOPES else model_id


@dataclass(frozen=True)
class ModelLifecycle:
    """A foundation model's lifecycle, as ``GetFoundationModel`` reports it."""

    #: ``ACTIVE`` or ``LEGACY``, or ``END_OF_LIFE`` when Bedrock no longer serves the model.
    status: str
    #: When the model entered legacy, public extended access (at higher prices)
    #: starts and the model reaches its end of life, as ``YYYY-MM-DD``; "" when
    #: Bedrock gives no such time.
    legacy: str = ""
    extended_access: str = ""
    end_of_life: str = ""


#: Bedrock's refusal of a model past its end of life (GetFoundationModel, 2026-12):
#: ``ResourceNotFoundException ... This model version has reached the end of its life.``
_END_OF_LIFE = re.compile(r"ResourceNotFoundException.*end of its life", re.DOTALL)


def _lifecycle_date(value: Any) -> str:
    """The ``YYYY-MM-DD`` a lifecycle time starts with; "" for none or another value."""
    match = _ISO_DATE.match(value) if isinstance(value, str) else None
    return match.group(0) if match else ""


def get_bedrock_model_lifecycle(model_id: str, region: str = "us-east-1") -> ModelLifecycle | None:
    """The lifecycle of the foundation model ``model_id`` names, an inference profile's included.

    From ``aws bedrock get-foundation-model`` (IAM: ``bedrock:GetFoundationModel``),
    ``modelDetails.modelLifecycle``: its ``status`` and, when Bedrock gives
    them, ``legacyTime``, ``publicExtendedAccessTime`` and ``endOfLifeTime``.
    An AWS CLI whose service model predates those times prints the status
    alone. A model past its end of life is refused with a
    ResourceNotFoundException that says so, which reads as ``END_OF_LIFE``.
    None for any other failure and for an answer without a status, which the
    caller reports as an incomplete lookup.
    """
    result = run_tool(
        [
            "aws", "bedrock", "get-foundation-model",
            "--model-identifier", bedrock_base_model_id(model_id),
            "--region", region,
            "--output", "json",
        ]
    )  # fmt: skip
    if not result.ok:
        return ModelLifecycle("END_OF_LIFE") if _END_OF_LIFE.search(result.stderr) else None
    try:
        lifecycle = json.loads(result.stdout)["modelDetails"]["modelLifecycle"]
        status = lifecycle["status"]
        times = [
            _lifecycle_date(lifecycle.get(name))
            for name in ("legacyTime", "publicExtendedAccessTime", "endOfLifeTime")
        ]
    except ValueError, KeyError, TypeError:
        return None
    if not isinstance(status, str) or not status:
        return None
    return ModelLifecycle(status, *times)


# ---------------------------------------------------------------------------
# api.github.com
#
# The one code path for every GitHub read the scan makes (the CI tooling
# releases, the pre-commit hook tags, the Dockerfile.cli pins, the CRD
# catalog head). Anonymous requests draw from a 60 req/h bucket keyed on the
# client IP, which a GitHub-hosted runner shares with every other tenant's job
# on the host, so a scan can start with the bucket empty and lose every GitHub
# lookup at once while PyPI, npm and the OCI registries all answer: the shape
# of a partial monthly report. With ``GITHUB_TOKEN`` (the workflow passes the
# job's own token) or ``GH_TOKEN`` (a developer's gh CLI token) set, the call
# carries a bearer header and lands in the 5,000 req/h per-token bucket;
# ``contents: read`` is enough because everything read is public. With
# neither, the call stays anonymous, so the scan works from a laptop too.
#
# A refused token falls back to an anonymous read. Some organisations block
# the GitHub Actions app, and then a workflow's token gets 401/403 on their
# public repositories while an anonymous request returns 200 (aquasecurity,
# whose Trivy releases the scan reads, does this). A refusal is told apart
# from a rate limit by the quota headers: a limit leaves
# ``x-ratelimit-remaining: 0`` (or answers 429, or sets ``retry-after``).
#
# The cause of the last failed call is kept for github_api_failure_hint(),
# which puts it in the incomplete-lookup line: a rate-limited run used to be
# indistinguishable from an upstream outage in the report. A successful call
# clears it and the hint consumes it, so it only ever describes the call that
# just failed.
# ---------------------------------------------------------------------------

_github_failure = ""


def _record_github_failure(cause: str) -> None:
    global _github_failure
    _github_failure = cause


def awk_fields(line: str) -> list[str]:
    """The fields awk's default separator splits ``line`` into."""
    return [field for field in re.split(r"[ \t\n]+", line) if field]


def _last_header(headers: str, name: str) -> str:
    value = ""
    for line in headers.split("\n"):
        fields = awk_fields(line)
        if fields and fields[0].lower() == name:
            value = fields[1] if len(fields) > 1 else ""
    return value.replace("\r", "")


def _github_api_request(url: str, token: str) -> tuple[int, str]:
    """One request: ``(0, body)`` on HTTP 200, otherwise a failure code and "".

    The codes: 1 no response, 2 rate limited, 3 the token was refused with
    quota left (an anonymous retry is worth making), 4 any other status.
    ``-f`` is deliberately absent: the headers of a failed call are what tell
    a rate limit apart from an outage. curl's ``--retry`` covers transport
    flakes; a 403 is a policy answer and is not retried.
    """
    handle, headers_path = tempfile.mkstemp()
    os.close(handle)
    try:
        auth = ["-H", f"Authorization: Bearer {token}"] if token else []
        result = run_tool(
            [
                "curl", "-sSL", "--max-time", "15", *SCAN_CURL_RETRY,
                "-D", headers_path,
                "-H", "Accept: application/vnd.github+json",
                "-H", "X-GitHub-Api-Version: 2022-11-28",
                *auth,
                url,
            ]
        )  # fmt: skip
        headers = Path(headers_path).read_text(encoding="utf-8", errors="replace")
    finally:
        os.unlink(headers_path)
    if not result.ok:
        _record_github_failure("transport error")
        return 1, ""
    # With -L the dump holds one block per hop; the final status is the last.
    code = ""
    for line in headers.split("\n"):
        fields = awk_fields(line)
        if fields and fields[0].upper().startswith("HTTP/"):
            code = fields[1] if len(fields) > 1 else ""
    remaining = _last_header(headers, "x-ratelimit-remaining:")
    retry_after = _last_header(headers, "retry-after:")
    if code == "200":
        _record_github_failure("")
        return 0, captured(result.stdout)
    if code == "429" or (code == "403" and (remaining == "0" or retry_after)):
        _record_github_failure(
            "rate limit exceeded for the authenticated token"
            if token
            else "rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN"
        )
        return 2, ""
    if token and code in ("401", "403"):
        _record_github_failure(f"HTTP {code}, token refused")
        return 3, ""
    _record_github_failure(f"HTTP {code or '000'}")
    return 4, ""


def github_api_get(url: str) -> str | None:
    """The body of a successful ``api.github.com`` read, or None.

    Authenticated with ``GITHUB_TOKEN``, else ``GH_TOKEN``, when either is
    set; a refused token is retried anonymously.
    """
    if not url:
        return None
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    code, body = _github_api_request(url, token)
    if code != 3:
        return body if code == 0 else None
    refused = _github_failure
    code, body = _github_api_request(url, "")
    if code != 0:
        _record_github_failure(f"{refused}, then anonymous retry: {_github_failure}")
        return None
    return body


def github_api_failure_hint() -> str:
    """`` (GitHub API: <cause>)`` for the last failed GitHub read, then forget it.

    "" when the last read succeeded or none was made. The rate-limit cause
    names the bucket that ran dry, which is the remedy (set ``GITHUB_TOKEN``).
    """
    failure = captured(_github_failure)
    _record_github_failure("")
    return f" (GitHub API: {failure})" if failure else ""


def get_latest_github_release_tag(owner_repo: str) -> str:
    """The ``tag_name`` of the latest GitHub Release of ``owner/repo``, or "".

    "" for anything but an ``owner/repo`` argument, a failed lookup or a
    repository with no release; the caller treats that as a skip.
    """
    if not _github_owner_repo(owner_repo):
        return ""
    body = github_api_get(f"https://api.github.com/repos/{owner_repo}/releases/latest")
    return json_lookup_value(body or "", "tag_name")


# ---------------------------------------------------------------------------
# Pins in the workflows and the composite actions
# ---------------------------------------------------------------------------


def _text_files(root: str | Path) -> Iterator[str]:
    """The text of every file under ``root`` (or ``root`` itself), as ``grep -r`` reads them.

    Symbolic links below ``root`` are not followed, and a file holding a NUL
    byte or invalid UTF-8 is binary: grep reports it on stderr, never its
    lines.
    """
    root = Path(root)
    if root.is_file():
        files = [root]
    elif root.is_dir():
        files = []
        for directory, subdirectories, names in os.walk(root):
            subdirectories.sort()
            for name in sorted(names):
                candidate = Path(directory, name)
                if not candidate.is_symlink() and candidate.is_file():
                    files.append(candidate)
    else:
        return
    for file in files:
        try:
            data = file.read_bytes()
            if b"\0" in data:
                continue
            yield data.decode("utf-8")
        except OSError, UnicodeDecodeError:
            continue


def grep_matches(roots: Iterable[str | Path], pattern: str) -> list[str]:
    """``grep -rhoE pattern roots...``: every match, line by line, file by file."""
    compiled = re.compile(pattern)
    matches: list[str] = []
    for root in roots:
        for text in _text_files(root):
            for line in text.split("\n"):
                matches.extend(
                    match.group(0) for match in compiled.finditer(line) if match.group(0)
                )
    return matches


_POSIX_SPACE = "[ \t\n\v\f\r]"


def extract_workflow_env_pin(name: str, directory: str | Path = ".github/workflows") -> list[str]:
    """The distinct values of a ``NAME: "value"`` env assignment across the workflows, sorted.

    Pins Dependabot does not watch (plain env strings such as
    ``KUBECONFORM_VERSION``). More than one value means the copies disagree,
    which check_version_pins.py reports. Empty when the directory is absent
    or nothing assigns the name.
    """
    if not name or not Path(directory).is_dir():
        return []
    found = grep_matches([directory], f'^{_POSIX_SPACE}*{name}:{_POSIX_SPACE}*"?[A-Za-z0-9._+-]+"?')
    prefix = re.compile(f"^{_POSIX_SPACE}*{name}:{_POSIX_SPACE}*")
    return sorted({prefix.sub("", value, count=1).replace('"', "") for value in found})


def extract_crossplane_function_packages(manifest: str | Path, name: str) -> list[str]:
    """Every Crossplane package reference (``spec.package``) of the named Function, sorted.

    post-helm-crossplane.yaml pins function-go-templating as
    ``<repo>:<tag>@sha256:<index digest>``. It is an xpkg OCI package, not a
    container ``image:``, so neither the image sweep nor Dependabot sees it.
    The manifest is parsed as YAML, not grepped, because the digest-pinned
    reference is too long for the ``package:`` line and sits on the next one;
    GCO's ``{{TOKEN}}`` placeholders are neutralised first. Empty when the
    manifest is absent or unparseable, the name is blank, or no such package
    is named.
    """
    if not name or not Path(manifest).is_file():
        return []
    try:
        import yaml

        text = re.sub(
            r"\{\{[A-Za-z0-9_]+\}\}", "placeholder", Path(manifest).read_text(encoding="utf-8")
        )
        documents = list(yaml.safe_load_all(text))
    except Exception:
        return []
    found = set()
    for document in documents:
        spec = document.get("spec") if isinstance(document, dict) else None
        package = spec.get("package") if isinstance(spec, dict) else None
        if not isinstance(package, str):
            continue
        last = package.strip().split("@", 1)[0].rsplit("/", 1)[-1]
        if last.split(":", 1)[0] == name:
            found.add(package.strip())
    return sorted(found)


def extract_crossplane_function_pin(manifest: str | Path, name: str) -> list[str]:
    """The release tag of every package :func:`extract_crossplane_function_packages` finds.

    The digest is dropped, and a digest-only reference has no tag. More than
    one tag means two references drifted apart.
    """
    tags = set()
    for package in extract_crossplane_function_packages(manifest, name):
        for line in package.split("\n"):
            undigested = re.sub(r"@sha256:[0-9a-f]{64}$", "", line, count=1)
            match = re.fullmatch(r".*/[^/:@]+:([A-Za-z0-9._+-]+)", undigested)
            if match:
                tags.add(match.group(1))
    return sorted(tags)


def extract_install_trivy_pin(path: str | Path = ".github/actions/install-trivy/action.yml") -> str:
    """The ``version`` input default of the install-trivy composite action: the Trivy pin.

    security.yml and cve-scan.yml carry no copies of their own. "" when the
    file, the input or the default is absent.
    """
    if not Path(path).is_file():
        return ""
    try:
        data = _load_yaml(path)
        value = (((data or {}).get("inputs") or {}).get("version") or {}).get("default") or ""
    except Exception:
        return ""
    return captured(str(value)) if value else ""


_ENV_REFERENCE = re.compile(r"^\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")


def extract_kind_pins(path: str | Path = ".github/workflows/integration-tests.yml") -> list[str]:
    """``kind|<version>`` and ``kind-node|<image ref>`` from the ``helm/kind-action`` steps.

    The steps reference the workflow-level declarations as ``${{ env.* }}``,
    resolved here (job env first) so callers see concrete values; a literal
    ``with:`` value passes through, and a reference that resolves to nothing
    prints nothing, so the caller reports the pin as missing. The node image
    passes through exactly as written: the committed pin is tag and digest,
    and check_version_pins.py reports a tag-only one. Pins that agree across
    steps print once, so a key printed twice means the steps drifted apart.
    """
    if not Path(path).is_file():
        return []
    try:
        data = _load_yaml(path)
        workflow_env = {str(k): str(v) for k, v in ((data or {}).get("env") or {}).items()}

        def resolve(raw: Any, job_env: dict[str, str]) -> str:
            value = str(raw or "")
            match = _ENV_REFERENCE.fullmatch(value.strip())
            if not match:
                return value
            reference = match.group(1)
            if reference in job_env:
                return str(job_env[reference])
            return workflow_env.get(reference, "")

        seen: list[tuple[str, str]] = []
        for job in (data or {}).get("jobs", {}).values():
            job_env = {str(k): str(v) for k, v in ((job or {}).get("env") or {}).items()}
            for step in (job or {}).get("steps", []) or []:
                uses = (step or {}).get("uses", "") or ""
                if uses.startswith("helm/kind-action"):
                    with_ = (step or {}).get("with", {}) or {}
                    version = resolve(with_.get("version", ""), job_env)
                    node = resolve(with_.get("node_image", ""), job_env)
                    if version and ("kind", version) not in seen:
                        seen.append(("kind", version))
                    if node and ("kind-node", node) not in seen:
                        seen.append(("kind-node", node))
    except Exception:
        return []
    return [f"{key}|{value}" for key, value in seen]


def first_value(rows: Iterable[str], key: str) -> str:
    """``awk -F'|' '$1 == key {print $2}' | head -1``: the second field of the first ``key`` row."""
    for row in rows:
        for line in row.split("\n"):
            fields = line.split("|")
            if fields[0] == key:
                return fields[1] if len(fields) > 1 else ""
    return ""


# ---------------------------------------------------------------------------
# npm graphs, suppressions, installer pins and security epochs
# ---------------------------------------------------------------------------

#: Generated, vendored, virtual-environment and CDK assembly trees, where a
#: copied package.json is never a dependency surface of its own.
_NOT_OWNED = frozenset(
    {
        ".git", ".kiro", ".mypy_cache", ".pytest_cache", ".ruff_cache",
        "build", "cdk.out", "dist", "node_modules", "__pycache__",
    }
)  # fmt: skip


def _owned(path: Path, root: Path) -> bool:
    parts = path.relative_to(root).parts[:-1]
    return not any(
        part in _NOT_OWNED or part.startswith(".venv") or part.endswith("-build") for part in parts
    )


def list_npm_package_dirs(root: str | Path = ".") -> list[str]:
    """Every repository-owned npm package directory, relative to ``root`` (``.`` for the root)."""
    try:
        base = Path(root).resolve()
        dirs = []
        for manifest in sorted(base.rglob("package.json")):
            if not _owned(manifest, base):
                continue
            relative = manifest.parent.relative_to(base)
            dirs.append("." if relative == Path(".") else relative.as_posix())
        return dirs
    except Exception:
        return []


_EXACT_LOCKED_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")


def check_npm_package_management(
    root: str | Path = ".", dependabot: str | Path = ".github/dependabot.yml"
) -> list[str]:
    """``package.json|problem`` for every owned npm graph that is not reproducible and managed.

    A graph needs a package-lock.json, an exact ``npm@X.Y.Z`` packageManager
    pin, exact direct dependency pins and a matching Dependabot npm entry.
    security.yml fails a pull request on any problem; the monthly scan
    reports them as consistency drift.
    """
    problems: list[str] = []
    try:
        base = Path(root).resolve()
        dependabot_path = Path(dependabot)
        if not dependabot_path.is_absolute():
            dependabot_path = base / dependabot_path
        try:
            text = dependabot_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        dependabot_dirs = set()
        for block in re.split(r"(?m)(?=^\s*-\s+package-ecosystem:)", text):
            if not re.search(r"""(?m)^\s*-\s+package-ecosystem:\s*["']?npm["']?\s*$""", block):
                continue
            match = re.search(r"""(?m)^\s+directory:\s*["']?([^"'\s]+)""", block)
            if match:
                dependabot_dirs.add("/" + match.group(1).strip("/"))
        for manifest in sorted(base.rglob("package.json")):
            if not _owned(manifest, base):
                continue
            rel_manifest = manifest.relative_to(base).as_posix()
            rel_dir = manifest.parent.relative_to(base)
            dependabot_dir = "/" if rel_dir == Path(".") else "/" + rel_dir.as_posix()
            try:
                package = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                problems.append(f"{rel_manifest}|invalid JSON: {error}")
                continue
            if not manifest.with_name("package-lock.json").is_file():
                problems.append(f"{rel_manifest}|missing package-lock.json")
            manager = package.get("packageManager", "")
            if not re.fullmatch(r"npm@\d+\.\d+\.\d+", manager):
                problems.append(f"{rel_manifest}|packageManager must be an exact npm@X.Y.Z pin")
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                for name, version in (package.get(section) or {}).items():
                    if not isinstance(version, str) or not _EXACT_LOCKED_VERSION.fullmatch(version):
                        problems.append(
                            f"{rel_manifest}|{section}.{name} must use an exact version pin"
                        )
            if dependabot_dir not in dependabot_dirs:
                problems.append(f"{rel_manifest}|missing Dependabot npm entry for {dependabot_dir}")
    except Exception:
        return problems
    return problems


def parse_suppression_expiries(path: str | Path) -> list[str]:
    """``ID|YYYY-MM-DD`` for every dated entry of a .trivyignore / .pip-audit-ignore / .npm-audit-ignore.

    A dated entry is a non-comment line carrying ``exp:YYYY-MM-DD``. The ID
    is the first token, or the advisory field of the npm-audit pipe format
    (``package-dir|package|advisory|node-path|exp:...``), so the report
    names the GHSA. The report surfaces entries expiring soon, before the CI
    validator hard-fails a pull request on the day itself.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    entries = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.search(r"exp:(\d{4}-\d{2}-\d{2})", stripped)
        if not match:
            continue
        fields = stripped.split("|")
        ident = fields[2] if len(fields) == 5 else stripped.split()[0]
        entries.append(f"{ident}|{match.group(1)}")
    return entries


def extract_helm_installer_pins(path: str | Path = "lambda/helm-installer/Dockerfile") -> list[str]:
    """``HELM_VERSION``, ``HELM_SHA256``, ``KUBECTL_VERSION`` and ``KUBECTL_SHA256`` of the installer Dockerfile.

    Read from its authenticated RUN lines (the download URLs and the
    ``sha256sum`` trust anchor bound to each download's path): the single
    Helm/kubectl source every CI job loads into ``$GITHUB_ENV``, so the Lambda
    image, the CI installs and the CLI container cannot disagree. A version
    without its trust anchor yields no checksum line. Empty for a missing file.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    pins = []
    for name, pattern in (
        ("HELM_VERSION", r"get\.helm\.sh/helm-(v\d+\.\d+\.\d+)-"),
        ("HELM_SHA256", r"([0-9a-f]{64})\s+/tmp/helm\.tar\.gz"),
        ("KUBECTL_VERSION", r"dl\.k8s\.io/release/(v\d+\.\d+\.\d+)/"),
        ("KUBECTL_SHA256", r"([0-9a-f]{64})\s+/tmp/kubectl"),
    ):
        match = re.search(pattern, text)
        if match:
            pins.append(f"{name}|{match.group(1)}")
    return pins


_SECURITY_EPOCH = re.compile(r"^\s*ARG\s+((?:APT|DNF)_SECURITY_EPOCH)=(\d{4}-\d{2}-\d{2})\s*$")


def extract_security_epochs(path: str | Path) -> list[str]:
    """``ARGNAME|YYYY-MM-DD`` for each ``APT_SECURITY_EPOCH`` / ``DNF_SECURITY_EPOCH`` ARG.

    The dates are bumped by hand to bust the CI layer cache and pull fresh
    OS security patches; nothing else reminds anyone to move them, so the
    report flags an epoch older than the freshness window.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    epochs = []
    for line in text.split("\n"):
        match = _SECURITY_EPOCH.fullmatch(line.split("#", 1)[0])
        if match:
            epochs.append(f"{match.group(1)}|{match.group(2)}")
    return epochs


# ---------------------------------------------------------------------------
# GCO Autopilot pins (cli/autopilot.py)
#
# The agent CLIs ``gco autopilot`` installs with ``npm install -g`` on first
# use, and the companion MCP servers it wires into every session, live in
# Python constants: no lockfile or manifest Dependabot watches carries them.
# The textual contract (single-line, double-quoted assignments and the
# CompanionServer keyword order) is locked by tests/test_cli_autopilot.py.
# ---------------------------------------------------------------------------


def _autopilot_constant(constant: str, path: str | Path) -> str:
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return ""
    match = re.search(r"^" + constant + r' = "([^"]+)"', text, re.MULTILINE)
    return captured(match.group(1)) if match else ""


def extract_claude_code_pin(path: str | Path = "cli/autopilot.py") -> str:
    """``CLAUDE_CODE_VERSION``, the exact Claude Code release ``gco autopilot`` installs."""
    return _autopilot_constant("CLAUDE_CODE_VERSION", path)


def extract_codex_pin(path: str | Path = "cli/autopilot.py") -> str:
    """``CODEX_VERSION``, the exact OpenAI Codex CLI release the Codex engine installs."""
    return _autopilot_constant("CODEX_VERSION", path)


def extract_opencode_pin(path: str | Path = "cli/autopilot.py") -> str:
    """``OPENCODE_VERSION``, the exact OpenCode release (npm ``opencode-ai``) its engine installs."""
    return _autopilot_constant("OPENCODE_VERSION", path)


def extract_companion_mcp_packages(path: str | Path = "cli/autopilot.py") -> list[str]:
    """``name|registry|package`` for each package-launched companion MCP server.

    ``registry`` is ``npm`` or ``pypi``. These are fetched at launch by
    npx/uvx, so the liveness check verifies each is still published and not
    deprecated or yanked: mcp-server-fetch and mcp-server-calculator broke
    that way before they were pruned in 2026-08.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    pattern = re.compile(
        r'CompanionServer\(\s*name="([^"]+)",\s*registry="([^"]+)",\s*package="([^"]+)",'
    )
    return [f"{name}|{registry}|{package}" for name, registry, package in pattern.findall(text)]


def extract_companion_mcp_urls(path: str | Path = "cli/autopilot.py") -> list[str]:
    """``name|url`` for each remote companion MCP server (a ``url=`` entry).

    Nothing is installed for these, so the scan probes each endpoint with
    :func:`get_mcp_endpoint_status` instead of a registry.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    pattern = re.compile(r'CompanionServer\(\s*name="([^"]+)",\s*url="([^"]+)"\s*[,)]')
    return [f"{name}|{url}" for name, url in pattern.findall(text)]


#: curl exit statuses for a failed TLS handshake or certificate check.
_TLS_FAILURES = frozenset({35, 51, 53, 54, 58, 59, 60, 64, 66, 77, 80, 82, 83, 90, 91})


def get_mcp_endpoint_status(url: str) -> str:
    """One plain GET of a remote companion MCP endpoint, classified.

    ``ok|<code>`` when the server answered: a Streamable HTTP MCP server
    answers a bare GET with 405, 406, 400 or 401 as readily as 200, so any
    2xx, 3xx or 4xx but 404 and 410 counts. ``gone|HTTP <code>`` for 404 and
    410. ``unreachable|<reason>`` when the name does not resolve (curl exit
    6) or TLS fails. "" for anything else (a refused or reset connection, a
    timeout, a 5xx), which the caller marks incomplete instead of reporting
    a transient outage as drift.
    """
    result = curl(url, "-sS", after=("-o", "/dev/null", "-w", "%{http_code}"))
    if result.returncode == 6:
        return "unreachable|DNS lookup failed"
    if result.returncode in _TLS_FAILURES:
        return f"unreachable|TLS handshake failed (exit {result.returncode})"
    if not result.ok:
        return ""
    code = captured(result.stdout)
    if code in ("404", "410"):
        return f"gone|HTTP {code}"
    if len(code) == 3 and code[0] in "234":
        return f"ok|{code}"
    return ""


def get_registry_package_status(registry: str, package: str) -> str:
    """A package's publication status on npm or PyPI.

    ``ok|<latest>`` when published and healthy, ``missing|`` for a 404
    (unpublished or renamed), ``deprecated|<message>`` for npm's flag on the
    latest release and ``yanked|<latest>`` for PyPI's. "" on a network
    failure, another status, malformed JSON or an unknown registry, so the
    caller marks the check skipped instead of reporting phantom drift.
    """
    if registry == "npm":
        # Scoped packages need the slash encoded on the per-version route.
        url = f"https://registry.npmjs.org/{package.replace('/', '%2F')}/latest"
    elif registry == "pypi":
        url = f"https://pypi.org/pypi/{package}/json"
    else:
        return ""
    handle, body_path = tempfile.mkstemp()
    os.close(handle)
    try:
        result = curl(url, "-sSL", after=("-o", body_path, "-w", "%{http_code}"))
        code = captured(result.stdout) if result.ok else ""
        if code == "404":
            return "missing|"
        if code != "200":
            return ""
        try:
            data = json.loads(universal_newlines(Path(body_path).read_text(encoding="utf-8")))
            if registry == "npm":
                deprecated = data.get("deprecated")
                if deprecated:
                    return captured("deprecated|" + " ".join(str(deprecated).split())[:120])
                version = str(data.get("version", "") or "")
                return captured("ok|" + version) if version else ""
            info = data.get("info") or {}
            urls = data.get("urls") or []
            yanked = bool(urls and urls[0].get("yanked"))
            version = str(info.get("version", "") or "")
            return captured(("yanked|" if yanked else "ok|") + version) if version else ""
        except Exception:
            return ""
    finally:
        os.unlink(body_path)


# ---------------------------------------------------------------------------
# Deprecated, archived and yanked packages
#
# An outdated pin has a newer release to move to, so the version sweeps find
# it. A pin on a project its maintainers archived, or on a release PyPI
# yanked, can be the newest there is, and only the index says so. PyPI says
# it in the JSON form of its Simple API (PEP 691): the project status of
# PEP 792 and the per-file yank of PEP 592. npm keeps a deprecation message
# on each version's document, and a Helm chart is retired by a version whose
# Chart.yaml sets ``deprecated: true``.
# ---------------------------------------------------------------------------

#: The media type of PyPI's JSON Simple API (PEP 691), the form that carries
#: the project status (PEP 792).
PYPI_SIMPLE_JSON = "application/vnd.pypi.simple.v1+json"

_LOCK_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)")
_LOCK_VIA_ONE = re.compile(r"[ \t]+#[ \t]+via[ \t]+(\S.*)")
_LOCK_VIA_ITEM = re.compile(r"[ \t]+#[ \t]{3}(\S.*)")
_SDIST_SUFFIXES = (".tar.gz", ".tar.bz2", ".tgz", ".zip")


def locked_python_pins(
    path: str | Path = "requirements-lock.txt",
) -> list[tuple[str, str, list[str]]]:
    """``(name, version, parents)`` for each exact pin of a pip-compile lock, in file order.

    ``parents`` are the packages its ``# via`` comment names: on the next line
    (``# via rich-rst``), or one per line after a bare ``# via``, without
    pip-compile's ``(pyproject.toml)`` origin note. Empty for a missing or
    unreadable file.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return []
    pins: list[tuple[str, str, list[str]]] = []
    for line in text.split("\n"):
        pin = _LOCK_PIN.match(line)
        if pin:
            pins.append((pin.group(1), pin.group(2), []))
            continue
        via = _LOCK_VIA_ONE.fullmatch(line) or _LOCK_VIA_ITEM.fullmatch(line)
        if via and pins:
            parent = re.sub(r"[ \t]+\(.*\)$", "", via.group(1).strip())
            if parent not in pins[-1][2]:
                pins[-1][2].append(parent)
    return pins


def pypi_simple_page(name: str) -> Completed:
    """One project's page of PyPI's JSON Simple API, compressed in transit."""
    return curl(
        f"https://pypi.org/simple/{pep503(name)}/",
        "-fsSL",
        "--compressed",
        "-H",
        f"Accept: {PYPI_SIMPLE_JSON}",
        max_time=30,
    )


def dist_file_version(filename: str) -> str:
    """The version in a wheel's or an sdist's file name, lowercased; "" for any other file."""
    if filename.endswith(".whl"):
        parts = filename.removesuffix(".whl").split("-")
        return parts[1].lower() if len(parts) in (5, 6) else ""
    for suffix in _SDIST_SUFFIXES:
        if filename.endswith(suffix):
            name, _, version = filename.removesuffix(suffix).rpartition("-")
            return version.lower() if name else ""
    return ""


def pypi_release_status(body: str, version: str) -> tuple[str, str, str | None] | None:
    """``(status, reason, yanked)`` of one pinned release, read from its project's Simple API page.

    ``status`` is the project's PEP 792 status (``active`` when the page states
    none) and ``reason`` the text the index gives for it, or "". ``yanked`` is
    the PEP 592 yank reason ("" when PyPI gives none) when every file of
    ``version`` is yanked; None when one is not, or when the page lists no
    file of it (a quarantined project lists none, and its status says why).
    None for a body that is not a Simple API page.
    """
    try:
        page = json.loads(body)
    except ValueError:
        return None
    if not isinstance(page, dict) or not isinstance(page.get("files"), list):
        return None
    state = page.get("project-status")
    state = state if isinstance(state, dict) else {}
    marks = [
        entry.get("yanked", False)
        for entry in page["files"]
        if isinstance(entry, dict)
        and dist_file_version(str(entry.get("filename", ""))) == version.lower()
    ]
    yanked = None
    if marks and all(mark is not False for mark in marks):
        yanked = next((mark for mark in marks if isinstance(mark, str) and mark), "")
    return str(state.get("status") or "active"), str(state.get("reason") or ""), yanked


def locked_npm_packages(path: str | Path) -> list[tuple[str, str, bool]] | None:
    """``(name, version, direct)`` for every registry package a package-lock.json (v2, v3) installs.

    In lockfile order, each name and version once. ``name`` is the registry's
    (an aliased install, ``"x": "npm:y@1.0.0"``, is ``y``), and ``direct``
    says the root package depends on it by name. Linked workspaces, bundled
    copies (their parent's tarball carries them), entries without a version
    and packages resolved from anywhere but registry.npmjs.org are left out.
    None for a missing or unreadable file, or one without the ``packages``
    map lockfile v2 added.
    """
    text = read_text(path) if Path(path).is_file() else None
    if text is None:
        return None
    try:
        lock = json.loads(text)
    except ValueError:
        return None
    packages = lock.get("packages") if isinstance(lock, dict) else None
    if not isinstance(packages, dict):
        return None
    root = packages.get("")
    root = root if isinstance(root, dict) else {}
    direct: set[str] = set()
    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        names = root.get(section)
        if isinstance(names, dict):
            direct.update(names)
    found: dict[tuple[str, str], bool] = {}
    for key, entry in packages.items():
        if not key or not isinstance(entry, dict) or entry.get("link") or entry.get("inBundle"):
            continue
        version = entry.get("version")
        resolved = entry.get("resolved", "https://registry.npmjs.org/")
        if not isinstance(version, str) or not version:
            continue
        if not isinstance(resolved, str) or not resolved.startswith("https://registry.npmjs.org/"):
            continue
        installed = key.rsplit("node_modules/", 1)[-1]
        name = entry.get("name")
        name = name if isinstance(name, str) and name else installed
        top_level = key == f"node_modules/{installed}"
        found[(name, version)] = found.get((name, version), False) or (
            top_level and installed in direct
        )
    return [(name, version, is_direct) for (name, version), is_direct in found.items()]


def npm_deprecation(body: str) -> str | None:
    """The deprecation message of one npm version document, "" when it has none; None when it is not one."""
    try:
        document = json.loads(body)
    except ValueError:
        return None
    if not isinstance(document, dict) or "version" not in document:
        return None
    message = document.get("deprecated")
    if message is None or message is False or message == "":
        return ""
    return message if isinstance(message, str) else "deprecated"


def chart_deprecated(text: str) -> bool | None:
    """Whether a Chart.yaml (``helm show chart`` output) sets ``deprecated: true``; None when it is not one."""
    try:
        import yaml

        chart = yaml.safe_load(text)
    except Exception:
        return None
    if not isinstance(chart, dict) or "version" not in chart:
        return None
    return chart.get("deprecated") is True


def row_text(value: str, limit: int = 160) -> str:
    """``value`` fit for one cell of a result row: one line, no ``|``, at most ``limit`` characters."""
    text = " ".join(value.replace("|", "/").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Deliberate holds
#
# A hold is a decision not to take a version the scan offers: Python 3.15
# until a test dependency ships wheels for it, MariaDB 13 while the Slurm
# accounting database stays on the long-term line. The reasoning and its
# evidence stay in docs/MAINTENANCE.md; .github/config/dependency-holds.yaml
# is the index the scan reads, so a held row stops counting as drift and
# nobody re-derives the reason each month. Whether a hold is past its review
# date is the scan's question, because only the scan knows today: parsing
# here never reads the calendar, so the file's own validator cannot turn red
# by itself.
# ---------------------------------------------------------------------------

#: The hold registry, relative to the root of the checkout under scan.
DEPENDENCY_HOLDS = ".github/config/dependency-holds.yaml"

#: The keys of one hold entry; every one is required but ``docs``.
HOLD_KEYS = ("surface", "subject", "version", "reason", "clears_when", "docs", "review_by")

_HOLD_DOCS = re.compile(r"[A-Za-z0-9_./-]+\.md#[a-z0-9_-]+")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass(frozen=True)
class Hold:
    """A version of one report row's subject that the scan must not propose.

    ``surface`` is the report surface's title and ``subject`` the row's first
    field as the findings document has it. ``review_by`` is the ISO date a
    registry hold expires on; a hold the scan derives itself (``source``
    ``toolchain``: a version the pinned linters reject) has none, because the
    scan re-checks it on every run.
    """

    surface: str
    subject: str
    version: str
    reason: str
    clears_when: str
    docs: str = ""
    review_by: str = ""
    source: str = "registry"

    def covers(self, offered: str) -> bool:
        """Whether ``offered`` is the held version or a release of it.

        The held version is a prefix that ends on a version-component
        boundary: ``3.15`` covers ``3.15``, ``3.15.3-slim`` and ``3.15rc1``,
        never ``3.150``.
        """
        if not offered.startswith(self.version):
            return False
        return not offered[len(self.version) : len(self.version) + 1].isdigit()

    def record(self) -> dict[str, str | None]:
        """The hold as the findings document carries it beside a row."""
        return {
            "version": self.version,
            "reason": self.reason,
            "clears_when": self.clears_when,
            "review_by": self.review_by or None,
            "docs": self.docs or None,
            "source": self.source,
        }


def _iso_date(value: Any) -> str:
    """``value`` as ``YYYY-MM-DD`` when it is a date (YAML's unquoted form) or such a string, else ""."""
    if isinstance(value, datetime.datetime):
        return ""
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str) and _ISO_DATE.fullmatch(value.strip()):
        try:
            return datetime.date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            return ""
    return ""


def _hold_problem(entry: Any) -> str:
    """Why one entry of the registry is not a hold, or "" when it is one."""
    if not isinstance(entry, dict):
        return "is not a mapping"
    unknown = sorted(str(key) for key in entry if key not in HOLD_KEYS)
    if unknown:
        return "has unknown keys: " + ", ".join(unknown)
    for key in HOLD_KEYS:
        value = entry.get(key)
        if key == "docs" and value is None:
            continue
        if key == "review_by":
            if not _iso_date(value):
                return "review_by must be an ISO date (YYYY-MM-DD)"
        elif not isinstance(value, str) or not value.strip() or "\n" in value.strip():
            return f"{key} must be a non-empty, one-line string"
    docs = entry.get("docs")
    if docs is not None and not _HOLD_DOCS.fullmatch(docs.strip()):
        return "docs must be a repository path with an anchor, such as docs/MAINTENANCE.md#section"
    return ""


def parse_dependency_holds(text: str) -> tuple[list[Hold], list[str]]:
    """The holds of a ``dependency-holds.yaml`` document, and one problem line per entry that is not one.

    The document is a mapping with the single key ``holds``, a list of
    entries. Each entry carries every key of :data:`HOLD_KEYS` but the
    optional ``docs``, as non-empty one-line strings, and no other key;
    ``review_by`` is a date (an unquoted ``YYYY-MM-DD``), ``docs`` a
    repository path with an anchor. An entry with a problem is left out, so
    a mistake in the file can only make the scan report more, never less.
    A second entry for one surface, subject and version is a problem too.
    """
    import yaml

    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        return [], ["is not valid YAML"]
    if (
        not isinstance(document, dict)
        or set(document) != {"holds"}
        or not isinstance(document["holds"], list)
    ):
        return [], ["must be a mapping with one key, holds, whose value is a list of entries"]
    holds: list[Hold] = []
    problems: list[str] = []
    seen: set[tuple[str, str, str]] = set()
    for number, entry in enumerate(document["holds"], start=1):
        problem = _hold_problem(entry)
        if problem:
            problems.append(f"entry {number} {problem}")
            continue
        values = {
            key: _iso_date(entry[key]) if key == "review_by" else str(entry.get(key) or "").strip()
            for key in HOLD_KEYS
        }
        hold = Hold(**values)
        identity = (hold.surface, hold.subject, hold.version)
        if identity in seen:
            problems.append(f"entry {number} repeats the hold of {hold.subject} {hold.version}")
            continue
        seen.add(identity)
        holds.append(hold)
    return holds, problems


def load_dependency_holds(path: str | Path = DEPENDENCY_HOLDS) -> tuple[list[Hold], list[str]]:
    """:func:`parse_dependency_holds` of the file at ``path``; no holds and no problems when it is absent."""
    if not Path(path).exists():
        return [], []
    text = read_text(path)
    if text is None:
        return [], ["cannot be read as UTF-8 text"]
    return parse_dependency_holds(text)


# ---------------------------------------------------------------------------
# Engine versions the toolchain accepts (Aurora PostgreSQL)
#
# RDS can list an engine version before the linters CI runs know it. cfn-lint
# (E3690, in unit:cdk:partitions) and the template validation aws-cdk-lib runs
# at synth (CloudFormation-Validate::E9006, in the nag and partition jobs)
# each check an AWS::RDS::DBCluster's EngineVersion against a list of their
# own, so a version only RDS lists fails CI and the bump is reverted.
# ---------------------------------------------------------------------------

CFN_LINT_REPOSITORY = "aws-cloudformation/cfn-lint"
#: The file cfn-lint's E3690 reads an AWS::RDS::DBCluster's allowed engine versions from.
CFN_LINT_ENGINE_VERSIONS = (
    "src/cfnlint/data/schemas/extensions/aws_rds_dbcluster/engine_version.json"
)
#: The template validator aws-cdk-lib bundles in its jsii tarball, a WebAssembly module.
CDK_VALIDATOR_MODULE = "package/node_modules/@aws/cloudformation-validate/bindings_wasm_bg.wasm"
_ZSTD_FRAME = b"\x28\xb5\x2f\xfd"
#: The most one data frame of the module may decompress to (the schema frame is about 6 MB).
_ZSTD_FRAME_LIMIT = 64 << 20

#: Prints the installed aws-cdk-lib's version and jsii tarball as JSON, without importing it.
AWS_CDK_LIB_TARBALL_PY = """
import importlib.metadata, importlib.util, json, pathlib
spec = importlib.util.find_spec("aws_cdk")
version = importlib.metadata.version("aws-cdk-lib")
root = pathlib.Path(list(spec.submodule_search_locations)[0])
print(json.dumps({"version": version, "tarball": str(root / "_jsii" / f"aws-cdk-lib@{version}.jsii.tgz")}))
"""


def _dig(node: Any, *keys: str) -> Any:
    """``node[k1][k2]...``, or None as soon as a step is not a mapping."""
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def engine_versions_of(schema: Any, engine: str) -> list[str] | None:
    """The EngineVersion values a schema allows when Engine is ``engine``; None when it lists none.

    cfn-lint writes the rule as ``if`` (an Engine ``const``) and ``then`` (an
    EngineVersion ``enum``); the validator aws-cdk-lib bundles compiles the
    same data to ``condition`` and ``then_schema``. The first such pair in
    the document answers. A pair whose ``then`` is no schema does not:
    cfn-lint's list of retired versions is an ``if`` with ``then: false``.
    """
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(reversed(node))
            continue
        if not isinstance(node, dict):
            continue
        named = _dig(node.get("if", node.get("condition")), "properties", "Engine", "const")
        versions = _dig(
            node.get("then", node.get("then_schema")), "properties", "EngineVersion", "enum"
        )
        if named == engine and isinstance(versions, list):
            return [str(version) for version in versions]
        stack.extend(reversed(list(node.values())))
    return None


def cfn_lint_engine_versions(version: str, engine: str = "aurora-postgresql") -> list[str] | None:
    """The engine versions cfn-lint ``version`` lets an AWS::RDS::DBCluster name, read at its release tag.

    A raw.githubusercontent.com read of :data:`CFN_LINT_ENGINE_VERSIONS` at
    ``v<version>``, which costs no GitHub API quota. None when the file
    cannot be read or lists nothing for ``engine``.
    """
    tag = version if version.startswith("v") else f"v{version}"
    body = curl_body(
        f"https://raw.githubusercontent.com/{CFN_LINT_REPOSITORY}/{tag}/{CFN_LINT_ENGINE_VERSIONS}"
    )
    if not body.ok:
        return None
    try:
        return engine_versions_of(json.loads(body.stdout), engine)
    except ValueError:
        return None


def cfn_lint_release_tags(limit: int = 5) -> list[str] | None:
    """The tags of cfn-lint's newest ``limit`` published releases, newest first; None when the lookup fails."""
    body = github_api_get(
        f"https://api.github.com/repos/{CFN_LINT_REPOSITORY}/releases?per_page={limit}"
    )
    try:
        releases = json.loads(body or "")
    except ValueError:
        return None
    if not isinstance(releases, list):
        return None
    return [
        release["tag_name"]
        for release in releases
        if isinstance(release, dict)
        and isinstance(release.get("tag_name"), str)
        and not release.get("draft")
        and not release.get("prerelease")
    ]


def installed_aws_cdk_lib(python: str = "python3") -> tuple[str, str] | None:
    """``(version, jsii tarball)`` of the aws-cdk-lib ``python`` has installed, found without importing it."""
    result = run_tool([python, "-c", AWS_CDK_LIB_TARBALL_PY])
    try:
        found = json.loads(result.stdout) if result.ok else None
    except ValueError:
        return None
    if not isinstance(found, dict) or not all(
        isinstance(found.get(key), str) for key in ("version", "tarball")
    ):
        return None
    return found["version"], found["tarball"]


def cdk_validator_engine_versions(
    tarball: str | Path, engine: str = "aurora-postgresql"
) -> list[str] | None:
    """The engine versions aws-cdk-lib's template validation lets an AWS::RDS::DBCluster name.

    aws-cdk-lib validates every template at synth with the
    ``@aws/cloudformation-validate`` package its jsii tarball bundles, and
    reports an EngineVersion outside this list as
    ``CloudFormation-Validate::E9006``. The package is a WebAssembly module
    whose data are zstd frames of JSON; the frame of compiled resource
    schemas holds the list. None when the tarball, the module or the list
    cannot be read, or when this Python has no ``compression.zstd``.
    """
    try:
        from compression import zstd

        with tarfile.open(tarball, "r:gz") as archive:
            member = archive.extractfile(CDK_VALIDATOR_MODULE)
            module = member.read() if member else b""
    except ImportError, OSError, KeyError, tarfile.TarError:
        return None
    view = memoryview(module)
    start = module.find(_ZSTD_FRAME)
    while start != -1:
        decompressor = zstd.ZstdDecompressor()
        try:
            data = decompressor.decompress(view[start:], max_length=_ZSTD_FRAME_LIMIT)
        except zstd.ZstdError:
            data = b""
        if decompressor.eof and b'"AWS::RDS::DBCluster"' in data:
            versions = _compiled_engine_versions(data, engine)
            if versions is not None:
                return versions
        start = module.find(_ZSTD_FRAME, start + 1)
    return None


def _compiled_engine_versions(data: bytes, engine: str) -> list[str] | None:
    """The list in one decompressed frame, when it is the frame of compiled resource schemas."""
    try:
        schemas = json.loads(data)
    except ValueError:
        return None
    cluster = schemas.get("AWS::RDS::DBCluster") if isinstance(schemas, dict) else None
    if not isinstance(cluster, dict) or "type_name" not in cluster:
        return None
    return engine_versions_of(cluster, engine)


# ---------------------------------------------------------------------------
# Release ages: the cooldown
#
# A release published days ago can turn out broken or compromised before
# anyone notices, so the Python and npm sections propose the newest release
# that is at least DEPS_SCAN_COOLDOWN_DAYS old, the cooldown Dependabot keeps
# for the graphs it watches (.github/dependabot.yml, default-days).
# ---------------------------------------------------------------------------

_FINAL_PYTHON_RELEASE = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?")
_FINAL_NPM_RELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def release_time(value: Any) -> datetime.datetime | None:
    """An ISO 8601 time (``...Z`` or with an offset) as an aware datetime; None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=datetime.UTC)


def pypi_release_times(body: str) -> dict[str, datetime.datetime | None] | None:
    """``{version: first upload}`` of each final, unyanked release a JSON Simple API page lists.

    A release's time is its earliest file's PEP 700 ``upload-time`` (None when
    no file carries one). Pre-releases, development releases and releases
    whose every file is yanked are left out, as pip leaves them out of
    ``list --outdated``. None for a body that is not a Simple API page.
    """
    try:
        page = json.loads(body)
    except ValueError:
        return None
    if not isinstance(page, dict) or not isinstance(page.get("files"), list):
        return None
    times: dict[str, datetime.datetime | None] = {}
    live: set[str] = set()
    for entry in page["files"]:
        if not isinstance(entry, dict):
            continue
        version = dist_file_version(str(entry.get("filename", "")))
        if not _FINAL_PYTHON_RELEASE.fullmatch(version):
            continue
        uploaded = release_time(entry.get("upload-time"))
        known = times.get(version)
        times[version] = min(known, uploaded) if known and uploaded else known or uploaded
        if entry.get("yanked", False) is False:
            live.add(version)
    return {version: stamp for version, stamp in times.items() if version in live}


def npm_packument(name: str) -> Completed:
    """One package's full npm document (the only form with the ``time`` map), compressed in transit."""
    return curl(
        f"https://registry.npmjs.org/{name.replace('/', '%2F')}",
        "-fsSL",
        "--compressed",
        max_time=30,
    )


def npm_release_times(body: str) -> dict[str, datetime.datetime | None] | None:
    """``{version: publish time}`` of each final, undeprecated version of a full npm document.

    The times come from the document's ``time`` map (None for a version it
    does not date); pre-release versions and deprecated ones are left out.
    None for a body that is not a full npm document.
    """
    try:
        document = json.loads(body)
    except ValueError:
        return None
    if (
        not isinstance(document, dict)
        or not isinstance(document.get("versions"), dict)
        or not isinstance(document.get("time"), dict)
    ):
        return None
    return {
        version: release_time(document["time"].get(version))
        for version, manifest in document["versions"].items()
        if _FINAL_NPM_RELEASE.fullmatch(version)
        and not (isinstance(manifest, dict) and manifest.get("deprecated"))
    }


@dataclass(frozen=True)
class ReleaseChoice:
    """What the cooldown and the holds leave of the releases between a pin and its newest."""

    #: The newest release old enough and not held; "" when there is none.
    proposal: str = ""
    #: The newest release no hold covers when it is too young to propose, else "".
    newest: str = ""
    #: Its age in whole days.
    newest_age: int = 0
    #: The newer releases a hold covers, newest first.
    held: tuple[str, ...] = ()
    #: Newer releases without a time, which leave the choice unmade.
    undated: tuple[str, ...] = ()


def choose_release(
    current: str,
    latest: str,
    releases: dict[str, datetime.datetime | None],
    *,
    now: datetime.datetime,
    cooldown_days: int,
    covered: Callable[[str], bool],
) -> ReleaseChoice:
    """The release to propose for a pin at ``current``: the newest up to ``latest`` that is old enough and not held.

    Releases newer than ``latest`` (the registry's own newest, which the
    caller already has) are not considered. A release is old enough once
    ``cooldown_days`` have passed since its time; ``covered`` says whether a
    hold covers a version.
    """
    newer = [
        version
        for version in reversed(sort_v(releases))
        if compare_semver(current, version) == "newer"
        and compare_semver(latest, version) != "newer"
    ]
    held = tuple(version for version in newer if covered(version))
    candidates = [version for version in newer if version not in held]
    dated = {version: stamp for version in candidates if (stamp := releases[version]) is not None}
    undated = tuple(version for version in candidates if version not in dated)
    if undated:
        return ReleaseChoice(held=held, undated=undated)
    window = datetime.timedelta(days=cooldown_days)
    proposal = next((version for version in candidates if now - dated[version] >= window), "")
    newest = candidates[0] if candidates and candidates[0] != proposal else ""
    age = (now - dated[newest]).days if newest else 0
    return ReleaseChoice(proposal, newest, age, held)


# ---------------------------------------------------------------------------
# Machine-readable findings
#
# The Markdown report is for people. Anything that acts on the findings (a
# script, an agent session, ``gco deps scan -o json``) must not parse prose,
# so every surface is also recorded as JSON: the rows the Markdown tables
# render, keyed by column name, plus the surface's urgency and skip reason.
# The scan records facts only; which findings to act on is the consumer's
# policy.
# ---------------------------------------------------------------------------

#: Schema identifier of every findings document. Bump the suffix when a field
#: changes meaning, so a consumer can refuse a shape it does not know.
FINDINGS_SCHEMA = "gco.dependency-scan.findings/1"

#: Markers around the findings JSON embedded in the Markdown report, so a
#: consumer can lift it out of the rolling issue body. Both are HTML comments
#: and render as nothing.
FINDINGS_BEGIN_MARKER = "<!-- gco-deps-findings:begin -->"
FINDINGS_END_MARKER = "<!-- gco-deps-findings:end -->"

#: An issue body is capped at 65,536 characters and the report itself runs
#: to about 15,000, so a larger findings document is left to the workflow
#: artifact and the report says so instead of risking a failed ``gh issue edit``.
FINDINGS_EMBED_MAX_BYTES_DEFAULT = 40000


def findings_embed_max_bytes() -> int | None:
    """``$FINDINGS_EMBED_MAX_BYTES`` (default 40000); None when it is not a number."""
    try:
        return int(os.environ.get("FINDINGS_EMBED_MAX_BYTES") or FINDINGS_EMBED_MAX_BYTES_DEFAULT)
    except ValueError:
        return None


def findings_rows(keys: str, rows: Iterable[str]) -> list[dict[str, str]]:
    """Pipe-delimited result rows as objects keyed by ``keys`` (``image|current|latest``).

    A row with more cells than keys keeps the overflow in its last field,
    joined back with ``|``; a row with fewer fills the missing fields with
    "". Empty rows are skipped.
    """
    columns = keys.split("|")
    width = len(columns)
    objects = []
    for row in rows:
        if not row:
            continue
        cells = row.split("|")
        fitted = [*cells[: width - 1], "|".join(cells[width - 1 :])]
        objects.append(
            {column: fitted[i] if i < len(fitted) else "" for i, column in enumerate(columns)}
        )
    return objects


def findings_surface(
    title: str,
    urgency: str,
    count: int,
    skip: str,
    findings: Any,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One surface record: title, urgency, row count, skip reason (None when it ran), findings."""
    record = {
        "surface": title,
        "urgency": urgency,
        "count": count,
        "skipped": skip or None,
        "findings": findings,
    }
    record.update(extra or {})
    return record


def findings_json(document: Any) -> str:
    """``document`` printed the way ``jq`` prints it: two-space indent and a final newline."""
    return json.dumps(document, indent=2, ensure_ascii=False).replace("\x7f", "\\u007f") + "\n"


def findings_document(
    surfaces: list[dict[str, Any]], complete: bool, drift: bool, reasons: Iterable[str]
) -> dict[str, Any]:
    """The findings document: the schema envelope around every surface record.

    The incomplete reasons are de-duplicated and sorted, as the console
    summary counts them.
    """
    return {
        "schema": FINDINGS_SCHEMA,
        "generated_at": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scan_complete": complete,
        "has_drift": drift,
        "incomplete_reasons": sorted({reason for reason in reasons if reason}),
        "surfaces": surfaces,
    }


def emit_findings_embed(findings_path: str | Path) -> list[str]:
    """The Markdown lines that carry the findings document inside the report.

    A collapsed block between the two markers, or a pointer at the workflow
    artifact when the document is too large to embed.
    """
    data = Path(findings_path).read_bytes()
    limit = findings_embed_max_bytes()
    lines = [
        "<details>",
        "<summary>Machine-readable findings (the same report as JSON)</summary>",
        "",
    ]
    if limit is not None and len(data) > limit:
        lines += [
            f"_The findings document ({len(data)} bytes) is too large to embed here; download the",
            "`dependency-scan-findings` artifact of the workflow run, or run `gco deps scan`._",
        ]
    else:
        text = _decode(data)
        lines += [FINDINGS_BEGIN_MARKER, "```json"]
        lines += text_lines(text)
        lines += ["```", FINDINGS_END_MARKER]
    return [*lines, "", "</details>"]


def dependency_scan_is_complete(reasons: Sequence[str] | None, *skips: str) -> bool:
    """Whether the scan is complete: a reason channel with no reason, and no section skipped.

    The driver's ``scan_complete`` output comes from this one predicate, so
    a failed lookup, parser or explicit skip can never close the rolling
    dependency issue. No channel at all (None) is incomplete.
    """
    return reasons is not None and not reasons and not any(skips)


# ---------------------------------------------------------------------------
# Lockfile freshness
# ---------------------------------------------------------------------------


class LockfileError(Exception):
    """The freshness check cannot be made: a file is missing or malformed."""


_EXACT_REQUIREMENT = re.compile(
    r"\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*"
    r"(?:\[\s*[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*\s*\])?\s*"
    r"==\s*(?P<version>[^\s;]+)\s*"
    r"(?:;\s*(?P<marker>.+?))?\s*"
)
_BARE_REQUIREMENT = re.compile(
    r"\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*"
    r"(?:\[\s*[A-Za-z0-9._-]+(?:\s*,\s*[A-Za-z0-9._-]+)*\s*\])?\s*"
    r"(?:;\s*(?P<marker>.+?))?\s*"
)
#: A concrete PEP 440 literal may carry an epoch, a pre/post/dev suffix or a
#: local version, but never a wildcard, another comparator or a comma-separated
#: clause; ``===`` arbitrary equality is refused on purpose.
_CONCRETE_VERSION = re.compile(r"v?(?:[0-9]+!)?[0-9]+[A-Za-z0-9._+-]*")
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

_Identity = tuple[str, str]


def _canonical_marker(marker: str | None, source: str) -> str:
    """A marker with whitespace dropped and one quote style, for identity comparison.

    PEP 508 treats single- and double-quoted marker values as equivalent.
    """
    marker = (marker or "").strip()
    if not marker:
        return ""
    if "|" in marker:
        raise LockfileError(f"{source} marker contains an unsupported pipe character")
    result: list[str] = []
    quote = None
    escaped = False
    for character in marker:
        if quote is not None:
            result.append(character)
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                result[-1] = '"'
                quote = None
        elif character in ('"', "'"):
            quote = character
            result.append('"')
        elif not character.isspace():
            result.append(character)
    if quote is not None:
        raise LockfileError(f"{source} marker has an unterminated quoted value")
    return "".join(result)


def _display_identity(identity: _Identity) -> str:
    return identity[0] + (f";{identity[1]}" if identity[1] else "")


def _parse_requirement(
    spec: Any, source: str, *, allow_bare: bool = False
) -> tuple[_Identity, str | None] | None:
    if not isinstance(spec, str):
        raise LockfileError(f"{source} contains a non-string dependency")
    name_match = _REQUIREMENT_NAME.match(spec)
    if not name_match:
        raise LockfileError(f"{source} contains an invalid dependency: {spec!r}")
    name = pep503(name_match.group(1))
    if name == "gco-cli":
        return None
    match = _EXACT_REQUIREMENT.fullmatch(spec)
    if not match:
        bare = _BARE_REQUIREMENT.fullmatch(spec) if allow_bare else None
        if bare is None:
            raise LockfileError(f"{source} dependency is not an exact == pin: {spec!r}")
        # The version is the one another entry pins, checked once all are read.
        return (name, _canonical_marker(bare.group("marker"), source)), None
    version = match.group("version")
    if not _CONCRETE_VERSION.fullmatch(version):
        raise LockfileError(f"{source} dependency is not a concrete exact == pin: {spec!r}")
    return (name, _canonical_marker(match.group("marker"), source)), version


def _add_pin(
    pins: dict[_Identity, str],
    parsed: tuple[_Identity, str | None] | None,
    source: str,
    bare_names: dict[_Identity, str],
) -> None:
    if parsed is None:
        return
    identity, version = parsed
    if version is None:
        bare_names.setdefault(identity, source)
        return
    previous = pins.get(identity)
    if previous is not None and previous != version:
        raise LockfileError(
            f"{_display_identity(identity)} has conflicting pins in {source}: {previous} and {version}"
        )
    pins[identity] = version


def check_lockfile_freshness(
    pyproject: str = "pyproject.toml", lockfile: str = "requirements-lock.txt"
) -> list[str]:
    """``name[;marker]|expected|locked`` for each direct pin the compiled lock lacks or contradicts.

    Every direct dependency must be an exact, concrete ``==`` pin, matched to
    the lock by normalised name, canonical marker and version; ``locked`` is
    ``<missing>`` when no entry has the name and marker. Marker text is part
    of the identity, so mutually exclusive platform pins can carry different
    versions. A dependency may be a bare name (extras and a marker allowed)
    when another entry with the same name and marker pins it: pyproject.toml
    writes each version once. Base and optional groups are both checked; the
    ``gco-cli`` self-reference is not.

    Raises :class:`LockfileError` for a missing or malformed file, a
    dependency that is neither an exact pin nor a bare name pinned elsewhere,
    conflicting pins under one marker, or an unparseable lock record.
    """
    try:
        with open(pyproject, "rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LockfileError(f"cannot read {pyproject}: {error}") from error
    project = data.get("project")
    if not isinstance(project, dict):
        raise LockfileError(f"{pyproject} has no valid [project] table")
    base_dependencies = project.get("dependencies", [])
    optional_dependencies = project.get("optional-dependencies", {})
    if not isinstance(base_dependencies, list) or not isinstance(optional_dependencies, dict):
        raise LockfileError(f"{pyproject} dependency tables have invalid types")
    expected: dict[_Identity, str] = {}
    bare_names: dict[_Identity, str] = {}
    for dependency in base_dependencies:
        source = "[project].dependencies"
        _add_pin(
            expected, _parse_requirement(dependency, source, allow_bare=True), source, bare_names
        )
    for group, dependencies in optional_dependencies.items():
        if not isinstance(dependencies, list):
            raise LockfileError(f"[project.optional-dependencies].{group} is not an array")
        source = f"[project.optional-dependencies].{group}"
        for dependency in dependencies:
            _add_pin(
                expected,
                _parse_requirement(dependency, source, allow_bare=True),
                source,
                bare_names,
            )
    for identity, source in sorted(bare_names.items()):
        if identity not in expected:
            raise LockfileError(
                f"{source} names {_display_identity(identity)} without a version and nothing pins it"
            )
    if not expected:
        raise LockfileError(f"{pyproject} contains no exact direct dependency pins")
    locked: dict[_Identity, str] = {}
    try:
        with open(lockfile, encoding="utf-8") as handle:
            for line_number, raw_line in enumerate(handle, 1):
                candidate = raw_line.strip()
                if not candidate or candidate.startswith(("#", "-")):
                    continue
                candidate = candidate.split(" #", 1)[0].rstrip()
                if candidate.endswith("\\"):
                    candidate = candidate[:-1].rstrip()
                source = f"{lockfile}:{line_number}"
                _add_pin(locked, _parse_requirement(candidate, source), source, {})
    except OSError as error:
        raise LockfileError(f"cannot read {lockfile}: {error}") from error
    if not locked:
        raise LockfileError(f"{lockfile} contains no pinned requirements")
    rows = []
    for identity, expected_version in sorted(expected.items()):
        locked_version = locked.get(identity)
        if locked_version != expected_version:
            rows.append(
                f"{_display_identity(identity)}|{expected_version}|{locked_version or '<missing>'}"
            )
    return rows


# ---------------------------------------------------------------------------
# Command line, for the workflow steps that need one extractor
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Print one extractor's records; see the module docstring for the commands."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    pins = commands.add_parser(
        "helm-installer-pins",
        help="NAME=VALUE lines of the installer Dockerfile's Helm/kubectl pins",
    )
    pins.add_argument("dockerfile", nargs="?", default="lambda/helm-installer/Dockerfile")
    dirs = commands.add_parser(
        "npm-package-dirs", help="every repository-owned npm package directory"
    )
    dirs.add_argument("root", nargs="?", default=".")
    managed = commands.add_parser(
        "npm-package-management", help="every owned npm graph that is not locked and managed"
    )
    managed.add_argument("root", nargs="?", default=".")
    managed.add_argument("dependabot", nargs="?", default=".github/dependabot.yml")
    arguments = parser.parse_args(argv)
    if arguments.command == "helm-installer-pins":
        for pin in extract_helm_installer_pins(arguments.dockerfile):
            print(pin.replace("|", "=", 1))
        return 0
    if arguments.command == "npm-package-dirs":
        for directory in list_npm_package_dirs(arguments.root):
            print(directory)
        return 0
    problems = check_npm_package_management(arguments.root, arguments.dependabot)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
