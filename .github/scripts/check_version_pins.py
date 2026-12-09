#!/usr/bin/env python3
"""Check that every copy of a version pin agrees with the others.

Some versions are written down in more than one file, because more than one
tool reads them. ruff is pinned for developer installs (``pyproject.toml``),
for the pre-commit hook and for the prebuilt binary CI runs; the Node.js major
lives in the Lambda runtime constant, ``.nvmrc``, ``Dockerfile.cli`` and every
``package.json``; boto3 is pinned centrally and again in each Lambda's
``requirements.txt``. Each copy is read by a different tool, so a bump that
misses one copy fails nothing: CI quietly runs another version than a
contributor's machine, or a Lambda ships a library CI never ran.

This script reads every copy and reports each set that disagrees, naming the
files and the value each one holds. The ``lint:pins:consistency`` job runs it
on every pull request and push, so the change that splits a pin fails on its
own pull request. The monthly dependency scan (``dependency-scan.sh``) runs it
with ``--format rows`` and files the same findings under Version Consistency.
It only reads files: no network, and nothing is imported from the project.

What it compares, one finding per set of copies that disagree:

* ruff: the ``pyproject.toml`` pins, the ``astral-sh/ruff-pre-commit`` rev and
  every ``astral-sh/ruff-action`` ``version`` input in the workflows.
* every other pre-commit hook whose package ``pyproject.toml`` or a
  ``package.json`` pins (mypy, yamllint, markdownlint-cli2), and every exact
  ``additional_dependencies`` pin of a package ``pyproject.toml`` pins.
* the Python series: ``.python-version``, any literal ``python-version`` in a
  workflow or composite action, and ``LAMBDA_PYTHON_RUNTIME``.
* the Node.js major: ``LAMBDA_NODEJS_RUNTIME``, ``.nvmrc``, ``Dockerfile.cli``'s
  ``NODE_VERSION``, each ``package.json``'s ``engines.node`` and any literal
  ``node-version``.
* npm: each ``package.json``'s ``packageManager`` and ``Dockerfile.cli``'s
  ``NPM_VERSION``.
* the AWS CDK CLI: ``package.json``'s ``aws-cdk`` and ``Dockerfile.cli``'s
  ``CDK_VERSION``.
* each ``*_VERSION`` / ``*_SHA256`` env pin declared more than once in the
  workflows.
* Helm and kubectl, whose one source is ``lambda/helm-installer/Dockerfile``: a
  literal copy in a workflow, and ``Dockerfile.cli``'s ``KUBECTL_VERSION``.
* the kind binary and node image of every ``helm/kind-action`` step, and a node
  image pinned by tag alone.
* the kubernetes Python client against the ``cdk.json`` Kubernetes minor.
* ``[build-system] requires``: every entry an exact ``==`` pin.
* every pin in a ``lambda/*/requirements.txt`` against the version the
  repository resolves centrally.
* the TLS sidecar's image (``ENDPOINT_TLS_PROXY_IMAGE`` in
  ``gco/services/inference_monitor_tls.py``) against each copy of that image in
  the live-validation smoke manifests, tag and digest.
* every ``repo:tag`` pinned to two different ``@sha256:`` digests.

One finding is a reminder, not drift: a kubernetes client one minor behind the
cluster, which ``tests/test_integration.py`` allows while upstream has no
client for the new minor. It is printed, and the monthly scan reports it, but
it does not fail the check.

Usage::

    python3 .github/scripts/check_version_pins.py
    python3 .github/scripts/check_version_pins.py --format rows
    python3 .github/scripts/check_version_pins.py --root path/to/checkout

Exit codes: 0 when every copy agrees (reminders allowed), 1 when copies
disagree, 2 for a bad argument. ``--format rows`` exits 0 whenever the check
ran, with or without findings, so a non-zero exit there means the check
itself failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = ".github/workflows"
CONSTANTS = "gco/stacks/constants.py"
DEV_DOCKERFILE = "Dockerfile.cli"
INSTALLER_DOCKERFILE = "lambda/helm-installer/Dockerfile"
PRECOMMIT_CONFIG = ".pre-commit-config.yaml"
PYPROJECT = "pyproject.toml"
LOCKFILE = "requirements-lock.txt"
TLS_PROXY_MODULE = "gco/services/inference_monitor_tls.py"
SMOKE_MANIFESTS_DIR = "scripts/live_release_validation/manifests"

#: Directory names that never hold a pin this repository owns: tool caches,
#: build output, vendored packages and other checkouts. Directories whose name
#: starts with ``.venv`` or ends with ``-build`` (the generated Lambda staging
#: bundles, which copy their sources) are skipped as well.
SKIPPED_DIRS = frozenset(
    {
        ".example-job-validation",
        ".git",
        ".kiro",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".worktrees",
        "__pycache__",
        "build",
        "cdk.out",
        "dist",
        "node_modules",
        "site",
    }
)

#: An exact requirement: ``name==version``, optionally with extras. A marker
#: (``; python_version...``) is cut off before matching, so a compound
#: specifier such as ``==1.0,<2`` is not exact.
_EXACT_REQUIREMENT = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;,=][^\s;,]*)"
)
_EXACT_NPM_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
_VERSION_REV = re.compile(r"v?(\d+(?:\.\d+)*(?:[-.+][0-9A-Za-z.]+)?)")
_ENV_PIN_NAME = re.compile(r"[A-Z][A-Z0-9_]*_(?:VERSION|SHA256)")
_ENV_REFERENCE = re.compile(r"\$\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_PINNED_IMAGE = re.compile(r"[^@:]+(?::[0-9]+)?(?:/[^@:]+)*:[^@]+@sha256:[0-9a-f]{64}")

#: Helm and kubectl are pinned once, by the authenticated download URLs of the
#: installer Lambda's image; every workflow derives its copy from those lines
#: at run time, so a literal declaration in a workflow is a second copy.
INSTALLER_PIN_PATTERNS = {
    "HELM_VERSION": re.compile(r"get\.helm\.sh/helm-(v\d+\.\d+\.\d+)-"),
    "HELM_SHA256": re.compile(r"([0-9a-f]{64})\s+/tmp/helm\.tar\.gz"),
    "KUBECTL_VERSION": re.compile(r"dl\.k8s\.io/release/(v\d+\.\d+\.\d+)/"),
    "KUBECTL_SHA256": re.compile(r"([0-9a-f]{64})\s+/tmp/kubectl"),
}

#: ``repo:tag[@sha256:digest]``, where the tag must look like a version so that
#: ordinary ``key: value`` text and ``host:port`` pairs are never read as images.
_IMAGE_REFERENCE = re.compile(
    r"(?<![\w./:-])"
    r"([a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)+)"
    r":(v?[0-9][A-Za-z0-9._-]*)"
    r"(?:@sha256:([0-9a-f]{64}))?"
)
_DIGEST_SCANNED_SUFFIXES = frozenset({".py", ".yaml", ".yml", ".md", ".sh", ".txt", ".toml"})
#: The value of an ``image:`` key in a manifest, quoted or not.
_MANIFEST_IMAGE = re.compile(r"""^\s*(?:-\s+)?image:\s*["']?([^\s"'#]+)""", re.MULTILINE)
#: Amazon ECR Public's mirror of the Docker Official Images, which serves
#: Docker Hub's tags under the same digests.
_ECR_PUBLIC_LIBRARY = "public.ecr.aws/docker/library/"


@dataclass(frozen=True)
class Copy:
    """One place a pin is written down: the file (and key) and its value."""

    source: str
    value: str


@dataclass(frozen=True)
class Finding:
    """A set of copies that disagree, as one row of the scan's consistency table.

    ``blocking`` is false for a standing reminder that does not fail the check.
    """

    what: str
    detail: str
    blocking: bool = True

    def as_row(self) -> str:
        """``what|detail``, the shape ``dependency-scan.sh`` renders as a table row."""
        cells = (" ".join(cell.replace("|", "/").split()) for cell in (self.what, self.detail))
        return "|".join(cells)


def normalize_name(name: str) -> str:
    """The PEP 503 form of a Python distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def exact_pin(spec: str) -> tuple[str, str] | None:
    """``(normalized name, version)`` for an exact ``==`` requirement, else ``None``."""
    match = _EXACT_REQUIREMENT.fullmatch(spec.split(";", 1)[0].strip())
    return (normalize_name(match.group(1)), match.group(2)) if match else None


def requirement_pins(text: str) -> list[tuple[str, str]]:
    """Every exact pin in a requirements file, in file order.

    Continuation lines are joined, comments and option lines (``-r``, ``-c``,
    ``--index-url``) are dropped, and options after a requirement
    (``--hash=...``) are cut off, so a hashed lock reads the same as a plain one.
    """
    pins: list[tuple[str, str]] = []
    for line in re.sub(r"\\\r?\n", " ", text).splitlines():
        entry = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip()
        entry = re.split(r"\s+--?[A-Za-z]", entry, maxsplit=1)[0]
        pin = exact_pin(entry) if entry and not entry.startswith("-") else None
        if pin:
            pins.append(pin)
    return pins


def is_pinned_by_digest(reference: str) -> bool:
    """Whether ``reference`` is exactly ``repository:tag@sha256:<64 hex>``."""
    return _PINNED_IMAGE.fullmatch(reference) is not None


def image_name(repository: str) -> str:
    """The name Docker Hub gives ``repository``, or ``repository`` when it is elsewhere.

    ``python``, ``library/python``, ``docker.io/library/python`` and Amazon ECR
    Public's mirror ``public.ecr.aws/docker/library/python`` are all
    ``python``; ``docker.io/pytorch/pytorch`` is ``pytorch/pytorch``.
    """
    name = repository.removeprefix(_ECR_PUBLIC_LIBRARY)
    if name != repository:
        return name
    name = repository.removeprefix("docker.io/")
    return name.removeprefix("library/") if name.count("/") == 1 else name


def describe(copies: Sequence[Copy], missing: Sequence[str] = ()) -> str:
    """``value in file, file; value in file; missing from file``, in copy order."""
    groups: dict[str, list[str]] = {}
    for copy in copies:
        sources = groups.setdefault(copy.value, [])
        if copy.source not in sources:
            sources.append(copy.source)
    parts = [f"{value} in {', '.join(sources)}" for value, sources in groups.items()]
    if missing:
        parts.append(f"missing from {', '.join(missing)}")
    return "; ".join(parts)


def compare(what: str, copies: Sequence[Copy], missing: Sequence[str] = ()) -> list[Finding]:
    """One finding when the copies hold more than one value or one is missing."""
    if missing or len({copy.value for copy in copies}) > 1:
        return [Finding(what, describe(copies, missing))]
    return []


def _scalar(value: object) -> str | None:
    """A YAML scalar as text; ``None`` for a mapping, a list, a boolean or null."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    return str(value).strip()


def _strip_v(value: str) -> str:
    return value.strip().removeprefix("v")


def _major(value: str) -> str:
    """The first integer in ``value`` (``26`` from ``v26.14.0`` or ``26.x``), else the value."""
    match = re.search(r"\d+", value)
    return match.group() if match else value.strip()


def _mapping(value: object) -> dict[str, Any]:
    return {str(key): item for key, item in value.items()} if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _env(value: object) -> dict[str, str]:
    """The scalar entries of an ``env:`` block."""
    return {
        key: text for key, item in _mapping(value).items() if (text := _scalar(item)) is not None
    }


def _skipped_dir(name: str) -> bool:
    return name in SKIPPED_DIRS or name.startswith(".venv") or name.endswith("-build")


def _literal_values(node: object, key: str) -> Iterator[str]:
    """Every literal value of ``key`` anywhere in a parsed YAML document.

    A list value yields each scalar in it (a matrix axis); an expression such
    as ``${{ matrix.python }}`` names no version and is skipped.
    """
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                for item in value if isinstance(value, list) else [value]:
                    text = _scalar(item)
                    if text and "${{" not in text:
                        yield text
            else:
                yield from _literal_values(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from _literal_values(item, key)


class Checkout:
    """Cached, read-only access to the files of one repository checkout."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._texts: dict[str, str | None] = {}
        self._parsed: dict[tuple[str, str], Any] = {}
        self._files: list[str] | None = None

    def text(self, relative: str) -> str | None:
        """The file's text, or ``None`` when it is missing or unreadable."""
        if relative not in self._texts:
            try:
                self._texts[relative] = (self.root / relative).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                self._texts[relative] = None
        return self._texts[relative]

    def _parse(self, relative: str, kind: str, parse: Callable[[str], Any]) -> Any:
        key = (kind, relative)
        if key not in self._parsed:
            text = self.text(relative)
            try:
                self._parsed[key] = None if text is None else parse(text)
            except (ValueError, yaml.YAMLError):
                self._parsed[key] = None
        return self._parsed[key]

    def yaml(self, relative: str) -> Any:
        """The parsed YAML document, or ``None`` when it is missing or malformed."""
        return self._parse(relative, "yaml", yaml.safe_load)

    def json(self, relative: str) -> Any:
        """The parsed JSON document, or ``None`` when it is missing or malformed."""
        return self._parse(relative, "json", json.loads)

    def toml(self, relative: str) -> dict[str, Any] | None:
        """The parsed TOML document, or ``None`` when it is missing or malformed."""
        parsed: dict[str, Any] | None = self._parse(relative, "toml", tomllib.loads)
        return parsed

    def files(self) -> list[str]:
        """Every file outside the skipped directories, relative and sorted."""
        if self._files is None:
            found: list[str] = []
            for directory, subdirectories, names in os.walk(self.root):
                subdirectories[:] = sorted(d for d in subdirectories if not _skipped_dir(d))
                base = Path(directory).relative_to(self.root)
                found.extend((base / name).as_posix() for name in names)
            self._files = sorted(found)
        return self._files

    def workflows(self) -> list[tuple[str, dict[str, Any]]]:
        """Every workflow file directly under ``.github/workflows``, parsed."""
        prefix = WORKFLOWS_DIR + "/"
        documents = []
        for relative in self.files():
            name = relative.removeprefix(prefix)
            if relative.startswith(prefix) and "/" not in name and name.endswith((".yml", ".yaml")):
                document = self.yaml(relative)
                if isinstance(document, dict):
                    documents.append((relative, document))
        return documents

    def ci_documents(self) -> list[tuple[str, dict[str, Any]]]:
        """The workflows plus every composite action (``.github/actions/*/action.yml``)."""
        actions = []
        for relative in self.files():
            parts = relative.split("/")
            if (
                len(parts) == 4
                and parts[:2] == [".github", "actions"]
                and parts[3] in ("action.yml", "action.yaml")
            ):
                document = self.yaml(relative)
                if isinstance(document, dict):
                    actions.append((relative, document))
        return self.workflows() + actions

    def package_manifests(self) -> list[tuple[str, dict[str, Any] | None]]:
        """Every owned ``package.json`` (the root one first), parsed when it is an object."""
        paths = [path for path in self.files() if path.rsplit("/", 1)[-1] == "package.json"]
        paths.sort(key=lambda path: (path != "package.json", path))
        manifests: list[tuple[str, dict[str, Any] | None]] = []
        for path in paths:
            document = self.json(path)
            manifests.append((path, document if isinstance(document, dict) else None))
        return manifests

    def python_pins(self) -> dict[str, list[Copy]]:
        """Exact ``pyproject.toml`` pins by normalized name, dependencies before groups."""
        project = _mapping((self.toml(PYPROJECT) or {}).get("project"))
        groups = [(PYPROJECT, project.get("dependencies"))]
        groups += [
            (f"{PYPROJECT} [{group}]", specs)
            for group, specs in _mapping(project.get("optional-dependencies")).items()
        ]
        pins: dict[str, list[Copy]] = {}
        for source, specs in groups:
            for spec in _list(specs):
                pin = exact_pin(spec) if isinstance(spec, str) else None
                if pin:
                    pins.setdefault(pin[0], []).append(Copy(source, pin[1]))
        return pins

    def npm_pins(self, package: str) -> list[Copy]:
        """Every exact pin of ``package`` in an owned ``package.json``."""
        copies = []
        for path, manifest in self.package_manifests():
            for section in ("dependencies", "devDependencies", "optionalDependencies"):
                version = _mapping((manifest or {}).get(section)).get(package)
                if isinstance(version, str) and _EXACT_NPM_VERSION.fullmatch(version):
                    copies.append(Copy(f"{path} {section}", version))
        return copies

    def precommit_repos(self) -> list[dict[str, Any]]:
        """The ``repos`` entries of the pre-commit config."""
        repos = _mapping(self.yaml(PRECOMMIT_CONFIG)).get("repos")
        return [_mapping(entry) for entry in _list(repos) if isinstance(entry, dict)]

    def python_constant(self, relative: str, name: str) -> str | None:
        """A top-level string constant, read as text rather than imported.

        The value is one literal, or adjacent literals in parentheses (how a
        long image reference is written), joined.
        """
        pattern = (
            rf"^{re.escape(name)}(?:\s*:[^=\n]+)?\s*=\s*"
            r'(?:"([^"]+)"|\(((?:\s*"[^"\n]+")+)\s*\))'
        )
        match = re.search(pattern, self.text(relative) or "", re.MULTILINE)
        if match is None:
            return None
        if match.group(1) is not None:
            return match.group(1)
        return "".join(re.findall(r'"([^"\n]+)"', match.group(2)))

    def dockerfile_arg(self, relative: str, name: str) -> str | None:
        """The default of ``ARG <name>=<value>`` in a Dockerfile."""
        pattern = rf"^\s*ARG\s+{re.escape(name)}=(\S+)\s*$"
        for line in (self.text(relative) or "").splitlines():
            match = re.match(pattern, line.split("#", 1)[0])
            if match:
                return match.group(1)
        return None


def _jobs(document: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for job_id, job in _mapping(document.get("jobs")).items():
        if isinstance(job, dict):
            yield job_id, _mapping(job)


def _steps(job: dict[str, Any]) -> Iterator[tuple[int, dict[str, Any]]]:
    for index, step in enumerate(_list(job.get("steps")), start=1):
        if isinstance(step, dict):
            yield index, _mapping(step)


def _env_declarations(checkout: Checkout) -> list[tuple[str, Copy]]:
    """``(name, copy)`` for every scalar ``env:`` entry at workflow, job and step level."""
    declarations: list[tuple[str, Copy]] = []
    for path, document in checkout.workflows():
        for name, value in _env(document.get("env")).items():
            declarations.append((name, Copy(path, value)))
        for job_id, job in _jobs(document):
            for name, value in _env(job.get("env")).items():
                declarations.append((name, Copy(f"{path} (job {job_id})", value)))
            for index, step in _steps(job):
                label = step.get("name") or index
                for name, value in _env(step.get("env")).items():
                    declarations.append((name, Copy(f"{path} (job {job_id}, step {label})", value)))
    return declarations


def _hook_package(repository: str) -> str:
    """The package a pre-commit hook repository installs, from the repository name.

    ``astral-sh/ruff-pre-commit`` is ruff, ``pre-commit/mirrors-mypy`` is mypy,
    ``adrienverge/yamllint`` is yamllint: the last path segment without a
    ``mirrors-`` prefix or a ``-pre-commit`` suffix.
    """
    name = repository.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    return name.removeprefix("mirrors-").removesuffix("-pre-commit")


def _hook_rev(entry: dict[str, Any]) -> str | None:
    """A hook's rev without its ``v``, or ``None`` for a commit SHA or a branch."""
    rev = _scalar(entry.get("rev")) or ""
    match = _VERSION_REV.fullmatch(rev)
    if match is None or re.fullmatch(r"[0-9a-f]{7,64}", rev):
        return None
    return match.group(1)


def _hook_source(entry: dict[str, Any]) -> str:
    """``.pre-commit-config.yaml (owner/repo rev)``, the label of a hook's rev."""
    repository = str(entry.get("repo")).split("://", 1)[-1].removeprefix("github.com/")
    return f"{PRECOMMIT_CONFIG} ({repository} rev)"


def check_ruff(checkout: Checkout) -> list[Finding]:
    """ruff in ``pyproject.toml``, the pre-commit hook and the workflows' ruff-action steps."""
    copies = list(checkout.python_pins().get("ruff", []))
    for entry in checkout.precommit_repos():
        rev = _hook_rev(entry)
        if "astral-sh/ruff-pre-commit" in str(entry.get("repo")) and rev:
            copies.append(Copy(_hook_source(entry), rev))
    for path, document in checkout.workflows():
        for job_id, job in _jobs(document):
            for index, step in _steps(job):
                version = _scalar(_mapping(step.get("with")).get("version"))
                if str(step.get("uses")).startswith("astral-sh/ruff-action") and version:
                    label = step.get("name") or f"step {index}"
                    copies.append(Copy(f"{path} (job {job_id}, {label})", _strip_v(version)))
    return compare("ruff (pyproject / pre-commit / lint action)", copies)


def check_precommit_hooks(checkout: Checkout) -> list[Finding]:
    """Every other pre-commit hook against the package pin CI installs.

    The hook's package is pinned in ``pyproject.toml`` (mypy, yamllint) or in a
    ``package.json`` (markdownlint-cli2); a contributor's hook and CI then run
    one version only while the hook ``rev`` matches that pin. An exact
    ``additional_dependencies`` entry is compared with ``pyproject.toml`` the
    same way.
    """
    python_pins = checkout.python_pins()
    findings: list[Finding] = []
    extras: dict[str, list[Copy]] = {}
    for entry in checkout.precommit_repos():
        package = _hook_package(str(entry.get("repo")))
        rev = _hook_rev(entry)
        central = python_pins.get(normalize_name(package), [])
        origin = "pyproject"
        if not central:
            central, origin = checkout.npm_pins(package), "package.json"
        if package != "ruff" and rev and central:
            hook = Copy(_hook_source(entry), rev)
            findings += compare(f"{package} ({origin} / pre-commit)", [*central, hook])
        for hook_entry in _list(entry.get("hooks")):
            hook_id = _mapping(hook_entry).get("id")
            for dependency in _list(_mapping(hook_entry).get("additional_dependencies")):
                pin = exact_pin(dependency) if isinstance(dependency, str) else None
                if pin and pin[0] in python_pins:
                    source = f"{PRECOMMIT_CONFIG} ({hook_id} additional_dependencies)"
                    extras.setdefault(pin[0], []).append(Copy(source, pin[1]))
    for package, copies in extras.items():
        what = f"{package} (pyproject / pre-commit additional_dependencies)"
        findings += compare(what, [*python_pins[package], *copies])
    return findings


def check_python_series(checkout: Checkout) -> list[Finding]:
    """The Python series CI runs on against the one the Lambdas ship on."""
    copies = []
    version_file = re.search(r"^(\d+\.\d+)", checkout.text(".python-version") or "", re.MULTILINE)
    if version_file:
        copies.append(Copy(".python-version", version_file.group(1)))
    for path, document in checkout.ci_documents():
        for value in _literal_values(document, "python-version"):
            series = re.match(r"\d+\.\d+", value)
            copies.append(Copy(f"{path} python-version", series.group() if series else value))
    if not copies:
        return []
    runtime = checkout.python_constant(CONSTANTS, "LAMBDA_PYTHON_RUNTIME")
    if runtime:
        series = re.fullmatch(r"PYTHON_(\d+)_(\d+)", runtime)
        value = f"{series.group(1)}.{series.group(2)}" if series else runtime
        copies.append(Copy(f"{CONSTANTS} LAMBDA_PYTHON_RUNTIME", value))
    return compare("python-version (CI vs runtime)", copies)


def check_node_major(checkout: Checkout) -> list[Finding]:
    """The Node.js major of the Lambda runtime, the toolchain and every package."""
    copies: list[Copy] = []
    missing: list[str] = []

    def expect(source: str, value: str | None) -> None:
        if value:
            copies.append(Copy(source, value))
        else:
            missing.append(source)

    runtime = checkout.python_constant(CONSTANTS, "LAMBDA_NODEJS_RUNTIME")
    runtime_major = re.fullmatch(r"NODEJS_(\d+)_X", runtime or "")
    expect(
        f"{CONSTANTS} LAMBDA_NODEJS_RUNTIME", runtime_major.group(1) if runtime_major else runtime
    )
    nvmrc = checkout.text(".nvmrc")
    expect(".nvmrc", _major(nvmrc) if nvmrc else None)
    node = checkout.dockerfile_arg(DEV_DOCKERFILE, "NODE_VERSION")
    expect(f"{DEV_DOCKERFILE} ARG NODE_VERSION", _major(node) if node else None)
    for path, manifest in checkout.package_manifests():
        engine = _scalar(_mapping(_mapping(manifest).get("engines")).get("node"))
        expect(f"{path} engines.node", _major(engine) if engine else None)
    for path, document in checkout.ci_documents():
        for value in _literal_values(document, "node-version"):
            copies.append(Copy(f"{path} node-version", _major(value)))
    return compare("Node.js major (runtime / packages / CLI container)", copies, missing)


def check_npm_version(checkout: Checkout) -> list[Finding]:
    """npm in every ``packageManager`` field and in ``Dockerfile.cli``."""
    copies: list[Copy] = []
    missing: list[str] = []
    for path, manifest in checkout.package_manifests():
        manager = re.fullmatch(
            r"npm@(\d+\.\d+\.\d+)", str(_mapping(manifest).get("packageManager"))
        )
        if manager:
            copies.append(Copy(f"{path} packageManager", manager.group(1)))
        else:
            missing.append(f"{path} packageManager")
    npm = checkout.dockerfile_arg(DEV_DOCKERFILE, "NPM_VERSION")
    if npm:
        copies.append(Copy(f"{DEV_DOCKERFILE} ARG NPM_VERSION", npm))
    else:
        missing.append(f"{DEV_DOCKERFILE} ARG NPM_VERSION")
    return compare("npm (packageManager / CLI container)", copies, missing)


def check_cdk_cli(checkout: Checkout) -> list[Finding]:
    """The AWS CDK CLI of the root tooling graph and of the CLI container.

    ``Dockerfile.cli`` builds from a context that ``.dockerignore`` keeps
    ``package.json`` out of, so it carries its own ``CDK_VERSION``; both must
    name one release so the container and CI synthesize with one CLI.
    """
    version = _mapping(_mapping(checkout.json("package.json")).get("devDependencies")).get(
        "aws-cdk"
    )
    copies, missing = [], []
    if isinstance(version, str) and _EXACT_NPM_VERSION.fullmatch(version):
        copies.append(Copy("package.json devDependencies.aws-cdk", version))
    else:
        missing.append("package.json devDependencies.aws-cdk")
    dev = checkout.dockerfile_arg(DEV_DOCKERFILE, "CDK_VERSION")
    if dev:
        copies.append(Copy(f"{DEV_DOCKERFILE} ARG CDK_VERSION", dev))
    else:
        missing.append(f"{DEV_DOCKERFILE} ARG CDK_VERSION")
    return compare("AWS CDK CLI (package / CLI container)", copies, missing)


def check_workflow_env_pins(checkout: Checkout) -> list[Finding]:
    """Each ``*_VERSION`` / ``*_SHA256`` env pin declared more than once across the workflows.

    A job-level copy shadows the workflow-level one inside that job, so two
    declarations that disagree run two versions of one tool. Helm and kubectl
    are left to :func:`check_helm_kubectl`, which bans their copies outright.
    """
    copies: dict[str, list[Copy]] = {}
    for name, copy in _env_declarations(checkout):
        if (
            _ENV_PIN_NAME.fullmatch(name)
            and name not in INSTALLER_PIN_PATTERNS
            and "${{" not in copy.value
        ):
            copies.setdefault(name, []).append(copy)
    findings = []
    for name in sorted(copies):
        findings += compare(f"{name} (across workflows)", copies[name])
    return findings


def check_helm_kubectl(checkout: Checkout) -> list[Finding]:
    """Helm and kubectl: one source, the installer Lambda's Dockerfile.

    A literal ``HELM_*`` or ``KUBECTL_*`` env pin in a workflow would shadow the
    value the job derives from the installer, and ``Dockerfile.cli``'s kubectl
    must be the release the installer ships.
    """
    text = checkout.text(INSTALLER_DOCKERFILE) or ""
    installer = {
        name: match.group(1)
        for name, pattern in INSTALLER_PIN_PATTERNS.items()
        if (match := pattern.search(text))
    }
    literal: dict[str, list[Copy]] = {}
    for name, copy in _env_declarations(checkout):
        if name in INSTALLER_PIN_PATTERNS:
            literal.setdefault(name, []).append(copy)
    findings = []
    for name in sorted(literal):
        source = f"{INSTALLER_DOCKERFILE} pins {installer[name]}" if name in installer else None
        detail = f"{describe(literal[name])}; derive it from {source or INSTALLER_DOCKERFILE}"
        findings.append(Finding(f"{name} (literal workflow copy reintroduced)", detail))
    dev_kubectl = checkout.dockerfile_arg(DEV_DOCKERFILE, "KUBECTL_VERSION")
    if "KUBECTL_VERSION" in installer and dev_kubectl:
        copies = [
            Copy(INSTALLER_DOCKERFILE, installer["KUBECTL_VERSION"]),
            Copy(f"{DEV_DOCKERFILE} ARG KUBECTL_VERSION", dev_kubectl),
        ]
        findings += compare("KUBECTL_VERSION (helm-installer Dockerfile / Dockerfile.cli)", copies)
    return findings


def check_kind_pins(checkout: Checkout) -> list[Finding]:
    """The kind binary and node image on every ``helm/kind-action`` step.

    Every kind job must run one kind release on one node image, so the steps
    are compared with each other; ``${{ env.X }}`` inputs resolve through the
    step, job and workflow ``env``. A node image named by tag alone is a
    finding too: kind's release notes publish ``kindest/node:<tag>@sha256:...``
    and a bare tag names whatever image was pushed to it last.
    """
    binaries: list[Copy] = []
    nodes: list[Copy] = []
    for path, document in checkout.workflows():
        workflow_env = _env(document.get("env"))
        for job_id, job in _jobs(document):
            for _, step in _steps(job):
                if not str(step.get("uses")).startswith("helm/kind-action"):
                    continue
                scope = {**workflow_env, **_env(job.get("env")), **_env(step.get("env"))}
                inputs = _mapping(step.get("with"))
                for key, found in (("version", binaries), ("node_image", nodes)):
                    value = _scalar(inputs.get(key)) or ""
                    reference = _ENV_REFERENCE.fullmatch(value)
                    value = scope.get(reference.group(1), "") if reference else value
                    if value:
                        found.append(Copy(f"{path} (job {job_id})", value))
    findings = compare("kind (across kind-action steps)", binaries)
    findings += compare("kind-node (across kind-action steps)", nodes)
    first_source: dict[str, str] = {}
    for copy in nodes:
        first_source.setdefault(copy.value, copy.source)
    for value, source in first_source.items():
        if not is_pinned_by_digest(value):
            workflow = source.split(" ", 1)[0].rsplit("/", 1)[-1]
            detail = (
                f"{value} is not pinned by digest; use the kindest/node:<tag>@sha256:<digest> "
                "reference from the kind release notes"
            )
            findings.append(Finding(f"kind node image ({workflow})", detail))
    return findings


def check_kubernetes_client(checkout: Checkout) -> list[Finding]:
    """The kubernetes Python client against the cluster's Kubernetes minor.

    kubernetes-client/python numbers its major after the Kubernetes minor it is
    generated from. The PR-time guard lets the client trail the cluster by one
    minor until upstream publishes the matching client; that lag is reported as
    a reminder. A client ahead of the cluster, or further behind, is drift.
    """
    project = _mapping((checkout.toml(PYPROJECT) or {}).get("project"))
    pin = None
    for spec in _list(project.get("dependencies")):
        if re.fullmatch(r"kubernetes==\d+\.\d+\.\d+", str(spec).strip()):
            pin = str(spec).strip()
            break
    context = _mapping(_mapping(checkout.json("cdk.json")).get("context"))
    cluster = _scalar(context.get("kubernetes_version")) or ""
    minor = re.fullmatch(r"\d+\.(\d+)(?:\.\d+)*", cluster)
    if pin is None or minor is None:
        return []
    major = int(pin.removeprefix("kubernetes==").split(".", 1)[0])
    cluster_minor = int(minor.group(1))
    what = "kubernetes Python client (pyproject.toml / cdk.json)"
    if major == cluster_minor:
        return []
    if major == cluster_minor - 1:
        detail = (
            f"{pin} is one minor behind EKS {cluster}; "
            f"pin kubernetes=={cluster_minor}.x once a stable release is on PyPI"
        )
        return [Finding(what, detail, blocking=False)]
    if major > cluster_minor:
        detail = f"{pin} is ahead of EKS {cluster}; the client must not lead the cluster"
    else:
        detail = (
            f"{pin} is {cluster_minor - major} minors behind EKS {cluster}; "
            "outside the one-minor skew the guard test allows"
        )
    return [Finding(what, detail)]


def check_build_system(checkout: Checkout) -> list[Finding]:
    """Every ``[build-system] requires`` entry is an exact ``==`` pin.

    pip resolves the build backend inside build isolation, so a range there
    floats with upstream releases where no lock can reach it. An empty or
    unreadable table is a finding as well: it always exists in this repository,
    so its absence means the file no longer parses.
    """
    what = "build-system requires (pyproject.toml)"
    requires = _mapping((checkout.toml(PYPROJECT) or {}).get("build-system")).get("requires")
    entries = [entry.strip() for entry in _list(requires) if isinstance(entry, str)]
    entries = [entry for entry in entries if entry]
    if not entries:
        return [Finding(what, "missing or unparseable")]
    exact = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*==[0-9]+(?:\.[0-9]+)*")
    return [
        Finding(what, f"'{entry}' must be an exact ==X.Y.Z pin")
        for entry in entries
        if not exact.fullmatch(entry)
    ]


def check_lambda_requirements(checkout: Checkout) -> list[Finding]:
    """Every pin in a ``lambda/<name>/requirements.txt`` against the central version.

    Each Lambda is packaged on its own, so a library pinned centrally is pinned
    again in every Lambda that declares it. The authoritative version is the
    most specific one the repository resolves: ``[project].dependencies``, then
    the optional groups, then ``requirements-lock.txt`` for transitive packages
    no ``pyproject.toml`` entry names. A package none of them pins belongs to
    that Lambda alone and is skipped.
    """
    what = "Lambda runtime pins"
    if checkout.toml(PYPROJECT) is None:
        return [Finding(what, f"{PYPROJECT}: missing or unparseable, cannot verify Lambda pins")]
    direct: dict[str, set[str]] = {}
    optional: dict[str, set[str]] = {}
    for name, copies in checkout.python_pins().items():
        for copy in copies:
            (direct if copy.source == PYPROJECT else optional).setdefault(name, set()).add(
                copy.value
            )
    locked: dict[str, set[str]] = {}
    for name, version in requirement_pins(checkout.text(LOCKFILE) or ""):
        locked.setdefault(name, set()).add(version)
    authorities = (
        (PYPROJECT, direct),
        (f"{PYPROJECT} optional groups", optional),
        (LOCKFILE, locked),
    )
    findings = []
    for path in checkout.files():
        parts = path.split("/")
        if len(parts) != 3 or parts[0] != "lambda" or parts[2] != "requirements.txt":
            continue
        text = checkout.text(path)
        if text is None:
            findings.append(Finding(what, f"{path}: unreadable, cannot verify Lambda pins"))
            continue
        for name, version in requirement_pins(text):
            label, expected = next(
                ((label, table[name]) for label, table in authorities if name in table),
                ("", set()),
            )
            if expected and version not in expected:
                want = ",".join(sorted(expected))
                findings.append(
                    Finding(what, f"{path}: {name}=={version} must match {label} {want}")
                )
    return findings


def check_tls_proxy_image(checkout: Checkout) -> list[Finding]:
    """The TLS sidecar's image against its copies in the live-validation smoke manifests.

    ``ENDPOINT_TLS_PROXY_IMAGE`` pins the Python image the TLS sidecar of every
    managed model pod runs, by tag and image-index digest, from Amazon ECR
    Public's mirror of the Docker Official Images, which serves Docker Hub's
    tags under the same digests. The Slurm smoke Job pins the same image from
    Docker Hub. Each copy is refreshed by hand, so refreshing one alone leaves
    the deployed sidecar on another build than the one a validation run
    pulls. Every smoke-manifest image with the sidecar's Docker Hub name is a
    copy, whichever registry it names.
    """
    what = "ENDPOINT_TLS_PROXY_IMAGE (TLS sidecar / smoke manifests)"
    source = f"{TLS_PROXY_MODULE} ENDPOINT_TLS_PROXY_IMAGE"
    constant = checkout.python_constant(TLS_PROXY_MODULE, "ENDPOINT_TLS_PROXY_IMAGE")
    sidecar = _IMAGE_REFERENCE.fullmatch(constant or "")
    if sidecar is None:
        return [Finding(what, f"missing from {source}")]
    name = image_name(sidecar.group(1))

    def reference(match: re.Match[str]) -> str:
        digest = f"@sha256:{match.group(3)}" if match.group(3) else ""
        return f"{name}:{match.group(2)}{digest}"

    copies = [Copy(source, reference(sidecar))]
    for path in checkout.files():
        if not path.startswith(f"{SMOKE_MANIFESTS_DIR}/") or not path.endswith((".yaml", ".yml")):
            continue
        for image in _MANIFEST_IMAGE.findall(checkout.text(path) or ""):
            match = _IMAGE_REFERENCE.fullmatch(image)
            if match and image_name(match.group(1)) == name:
                copies.append(Copy(path, reference(match)))
    missing = [] if len(copies) > 1 else [f"{SMOKE_MANIFESTS_DIR} (no {name} image)"]
    return compare(what, copies, missing)


def _scans_for_digests(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    suffix = Path(name).suffix
    # The generated flowchart HTML embeds copies of the source it charts.
    if path.startswith("diagrams/") and suffix != ".py":
        return False
    return suffix in _DIGEST_SCANNED_SUFFIXES or "ockerfile" in name


def check_image_digests(checkout: Checkout) -> list[Finding]:
    """No ``repo:tag`` is pinned to two different ``@sha256:`` digests.

    When an upstream tag is re-pushed and the pin is refreshed in one file but
    restated as a literal in another, two digests appear under one tag. A
    fixture does not invent a real 64-hex digest, so this is drift every time.
    References split across adjacent string literals are rejoined first: the
    stale copy that prompted this check was written that way.
    """
    pinned: dict[str, dict[str, set[tuple[str, str]]]] = {}
    for path in checkout.files():
        if not _scans_for_digests(path):
            continue
        text = checkout.text(path)
        if text is None:
            continue
        text = re.sub(r"@[\"'][\s,]*[\"']sha256:", "@sha256:", text)
        text = re.sub(r"[\"'][\s,]*[\"']@sha256:", "@sha256:", text)
        for line in text.splitlines():
            for match in _IMAGE_REFERENCE.finditer(line):
                repository, tag, digest = match.groups()
                prefix = line[: match.start()]
                # ``https://host/path:1.2`` is a URL, not an image reference.
                if digest and "://" not in prefix[-12:] and not prefix.endswith("//"):
                    pinned.setdefault(repository, {}).setdefault(tag, set()).add((digest, path))
    findings = []
    for repository in sorted(pinned):
        for tag in sorted(pinned[repository]):
            seen = pinned[repository][tag]
            digests = sorted({digest for digest, _ in seen})
            if len(digests) > 1:
                places = ", ".join(
                    f"{digest[:8]}\u2026 in "
                    + ", ".join(sorted(path for other, path in seen if other == digest))
                    for digest in digests
                )
                detail = f"{repository}: tag {tag} has {len(digests)} digests: {places}"
                findings.append(Finding("Image digest copies", detail))
    return findings


CHECKS: tuple[Callable[[Checkout], list[Finding]], ...] = (
    check_ruff,
    check_precommit_hooks,
    check_python_series,
    check_node_major,
    check_npm_version,
    check_cdk_cli,
    check_workflow_env_pins,
    check_helm_kubectl,
    check_kind_pins,
    check_kubernetes_client,
    check_build_system,
    check_lambda_requirements,
    check_tls_proxy_image,
    check_image_digests,
)


def collect_findings(checkout: Checkout) -> list[Finding]:
    """Every finding of every check, in check order."""
    return [finding for check in CHECKS for finding in check(checkout)]


def render_text(findings: Sequence[Finding]) -> str:
    """The report people read: drift first, then reminders, then the verdict."""
    drift = [finding for finding in findings if finding.blocking]
    lines = [f"  - {finding.what}: {finding.detail}" for finding in drift]
    if drift:
        lines.insert(0, f"{len(drift)} version pin(s) disagree with their copies:")
        lines.append(
            "Move every copy listed to one value, then re-run "
            "python3 .github/scripts/check_version_pins.py."
        )
    lines += [
        f"  note: {finding.what}: {finding.detail}" for finding in findings if not finding.blocking
    ]
    if not drift:
        lines.append("Every copy of every version pin agrees.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="The checkout to read (default: the repository holding this script).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "rows"),
        default="text",
        help="text: a report, exit 1 on drift. rows: what|pinned values per finding, "
        "reminders included, exit 0 (the dependency scan's input).",
    )
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        parser.error(f"--root {args.root} is not a directory")
    findings = collect_findings(Checkout(args.root))
    if args.format == "rows":
        for finding in findings:
            print(finding.as_row())
        return 0
    print(render_text(findings))
    return 1 if any(finding.blocking for finding in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
