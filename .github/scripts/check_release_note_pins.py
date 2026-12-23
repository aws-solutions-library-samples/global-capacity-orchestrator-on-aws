#!/usr/bin/env python3
"""Fail when the release notes miss a deployed pin this tree moved since the newest release.

``unit:cli:upgrade-compat`` (``.github/workflows/unit-tests.yml``) runs it right
after it checks the newest release out in a worktree::

    python3 .github/scripts/check_release_note_pins.py --old-tree <worktree> --suggest

It reads the deployed pins of the release (``--old-tree``) and of this tree
(``--new-tree``, by default the working directory) with the dependency scan's
own extractors (``lib_dependency_scan.py``) and compares them. A pin is
deployed when an operator's running deployment changes with it:

- the chart versions in ``lambda/helm-installer/charts.yaml``;
- the EKS add-on builds in ``gco/stacks/constants.py``, kube-proxy once for
  each Kubernetes minor of ``EKS_ADDON_KUBE_PROXY_BY_MINOR``;
- the tags of every container image, one pin per image across the files
  that name it: ``gco/stacks/default_images.json``, the ``image:`` lines under
  ``lambda/kubectl-applier-simple/manifests``, the chart values in
  ``charts.yaml`` (the Slurm images among them) and the Slurm sidecar
  (``SLURM_SIDECAR_IMAGE`` in ``gco/slurm_config.py``);
- the images pinned by tag and digest: ``AWS_CLI_IMAGE``
  (``gco/services/inference_monitor_deployments.py``), the endpoints' TLS
  sidecar ``ENDPOINT_TLS_PROXY_IMAGE`` (``gco/services/inference_monitor_tls.py``)
  and the Crossplane ``function-go-templating`` package
  (``post-helm-crossplane.yaml``);
- ``SLURM_IMAGE_TAG`` (``gco/slurm_config.py``), ``HEALTH_MONITORING_AGENT_TAG``
  (``gco/hyperpod_config.py``), and ``AURORA_POSTGRES_VERSION``,
  ``VALKEY_MAJOR_ENGINE_VERSION``, ``EMR_SERVERLESS_RELEASE_LABEL``,
  ``LAMBDA_PYTHON_RUNTIME`` and ``LAMBDA_NODEJS_RUNTIME``
  (``gco/stacks/constants.py``);
- the AWS PCS backend's lifecycle scripts (``gco/stacks/pcs_cluster.py``),
  default Slurm version (``PCS_DEFAULTS`` in ``gco/pcs_config.py``) and node
  AMI families (``lambda/pcs-lookup/handler.py``);
- ``cdk.json``'s ``kubernetes_version`` and Bedrock default model ids
  (``context.bedrock.*_model_id`` and ``context.vector_store.embedding_model_id``).

Left out, because a running deployment does not change with them or another
record already covers them: the Python packages of ``requirements-lock.txt``
and the npm packages of the Lambda graphs, which move the service images and
Lambda packages GCO builds from this checkout on every deploy, so the lock
records them and a note describes an image only where its behavior changes;
the base images and tool versions of GCO's own Dockerfiles, rebuilt the same
way; the CRD bundles the helm installer applies before a chart, which move
with the chart's version; ``Dockerfile.cli`` and the ``gco autopilot`` pins,
which run on the operator's machine; the CI tooling; and the manifests under
``examples/`` and ``scripts/live_release_validation/``, which no deployment
applies.

Each pin that changed must be named in the release-notes group that ships
this tree: ``### Unreleased`` in ``docs/UPGRADING.md``, and on the release's
own pull request, where ``scripts/bump_version.py`` has renamed it, the group
named for ``VERSION``. A changed or added pin is named when each new value
appears there as a version: not inside a longer one (``2.21.2`` is not named
by ``12.21.2``, ``2.21.20`` or ``2.21.2-rc1``), with or without a leading
``v``. A value whose tag stayed and whose digest moved is named by its digest's
first twelve hex digits (``sha256:0123456789ab``). A removed pin is named when
its name appears. The kube-proxy builds and the Valkey major are named only on
a line that also says ``kube-proxy`` or ``Valkey``. A pin is read the same way
in both trees: a value the release's tree lacks is a pin added since, and a
file this tree has but whose value cannot be read is an error.

A row ``--suggest`` printed still names its pin, so the group must not keep
the row's placeholder last cell either: a line of the group that still holds
it fails the check until it says what the next deploy does.

Exit status: 0 when every changed pin is named and no placeholder is left, 1
when a pin is not named (each on its own line with its old and new value and
its file) or a placeholder is (each line that holds it), 2 when a tree, its
``VERSION`` or the release notes cannot be read. ``--suggest`` also prints a
``#### Component updates`` row for each pin the notes miss, on stdout.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent))
import lib_dependency_scan as lib

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from scripts import upgrade_notes  # noqa: E402

#: The release notes, in the tree under check.
NOTES = "docs/UPGRADING.md"
CHARTS = "lambda/helm-installer/charts.yaml"
CONSTANTS = "gco/stacks/constants.py"
DEFAULT_IMAGES = "gco/stacks/default_images.json"
MANIFESTS = "lambda/kubectl-applier-simple/manifests"
CROSSPLANE = f"{MANIFESTS}/post-helm-crossplane.yaml"
SLURM = "gco/slurm_config.py"
HYPERPOD = "gco/hyperpod_config.py"
PCS_CLUSTER = "gco/stacks/pcs_cluster.py"
PCS_CONFIG = "gco/pcs_config.py"
PCS_LOOKUP = "lambda/pcs-lookup/handler.py"
CDK_JSON = "cdk.json"
#: The images pinned by tag and digest in GCO's modules: constant, module.
DIGEST_IMAGES = (
    ("AWS_CLI_IMAGE", "gco/services/inference_monitor_deployments.py"),
    ("ENDPOINT_TLS_PROXY_IMAGE", "gco/services/inference_monitor_tls.py"),
)
#: The image sweep's line in the manifests, as the scan matches it.
IMAGE_LINE = r"image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+"
#: The last cell of a suggested row, for the author to replace.
PLACEHOLDER = "TODO: say what the next deploy does"


class PinsError(Exception):
    """A tree, its ``VERSION`` or its release notes cannot be read; the message says which."""


@dataclass(frozen=True)
class Pin:
    """One deployed pin as one tree holds it."""

    #: What is pinned, the same in both trees: ``chart:keda``, ``image:docker.io/library/busybox``.
    key: str
    #: How a release note names it: ``` `keda` chart ```.
    component: str
    #: Its value, or each value when the files that pin an image disagree.
    values: tuple[str, ...]
    #: The repository-relative files it is read from.
    sources: tuple[str, ...]
    #: What a note names when the pin is removed.
    name: str
    #: A word the line that names the pin must also hold, for a value too short to stand alone.
    context: str = ""
    #: Whether a suggested row writes the values without backticks, as chart versions are.
    plain: bool = False

    def shown(self, *, ticks: bool = False) -> str:
        """The values for a person: a digest cut to twelve hex digits, backticked with ``ticks``."""
        cut = [re.sub(r"(@sha256:[0-9a-f]{12})[0-9a-f]+", r"\1", value) for value in self.values]
        return ", ".join(f"`{value}`" if ticks and not self.plain else value for value in cut)


@contextlib.contextmanager
def _inside(tree: Path) -> Iterator[None]:
    """Run with ``tree`` as the working directory: the scan's extractors read the tree they run in."""
    before = Path.cwd()
    os.chdir(tree)
    try:
        yield
    finally:
        os.chdir(before)


def _require[T](found: list[T], what: str, source: str, strict: bool) -> list[T]:
    """``found``, unless this tree (``strict``) has ``source`` and nothing was read from it.

    That is an error, so a pin a refactor moved is reported as unreadable
    instead of as removed. In the release's tree it is a pin the release did
    not have yet.
    """
    if strict and not found and Path(source).exists():
        raise PinsError(
            f"could not read {what} from {source}; if it moved or went, "
            f"move {Path(__file__).name} with it"
        )
    return found


def _read(values: Iterable[str], what: str, source: str, strict: bool) -> list[str]:
    """The non-empty ``values``, held to :func:`_require`."""
    return _require([value for value in values if value], what, source, strict)


def _digest_pins(
    refs: Iterable[str], what: str, source: str, strict: bool
) -> list[tuple[str, str]]:
    """``(repository, tag@sha256:...)`` of each of ``refs`` pinned by tag and digest.

    Held to :func:`_require`: a reference pinned by tag alone is not read.
    """
    parts = [lib.split_pinned_image_ref(ref) for ref in refs]
    found = [(part[0], f"{part[1]}@{part[2]}") for part in parts if part]
    return _require(found, f"{what} pinned by tag and digest", source, strict)


class _Pins:
    """The deployed pins of the tree in the working directory, as :func:`read_pins` collects them."""

    def __init__(self, strict: bool) -> None:
        self.strict = strict
        self.pins: dict[str, Pin] = {}
        #: Each image's spellings, tags and files, by its canonical ``registry/repository``.
        self.images: dict[str, tuple[set[str], set[str], set[str]]] = {}

    def add(
        self,
        key: str,
        component: str,
        values: Sequence[str],
        source: str,
        name: str,
        *,
        context: str = "",
        plain: bool = False,
    ) -> None:
        """Record a pin, unless the tree holds no value for it."""
        if values:
            self.pins[key] = Pin(key, component, tuple(values), (source,), name, context, plain)

    def image(self, ref: str, source: str) -> None:
        """Record one ``repository:tag`` reference to an image, under the image's one pin."""
        repository, _, tag = ref.partition(":")
        registry, path = lib.parse_image_registry(repository)
        spellings, tags, sources = self.images.setdefault(
            f"{registry}/{path}", (set(), set(), set())
        )
        spellings.add(repository)
        tags.add(tag)
        sources.add(source)

    def charts_and_addons(self) -> None:
        for entry in _require(lib.extract_helm_charts(CHARTS), "the charts", CHARTS, self.strict):
            name, chart = str(entry["name"]), str(entry["chart"] or entry["name"])
            version = str(entry["version"] or "")
            what = f"the version of the {name} chart"
            versions = _read([version], what, CHARTS, self.strict)
            self.add(f"chart:{name}", f"`{chart}` chart", versions, CHARTS, chart, plain=True)
        addons = lib.extract_eks_addons("gco/stacks/regional_stack.py")
        for line in _require(addons, "the EKS add-on builds", CONSTANTS, self.strict):
            addon, build = line.split("|", 1)
            if addon != "kube-proxy":
                self.add(f"addon:{addon}", f"`{addon}` EKS add-on", [build], CONSTANTS, addon)
        proxies = lib.extract_kube_proxy_pins(CONSTANTS)
        for line in _require(proxies, "EKS_ADDON_KUBE_PROXY_BY_MINOR", CONSTANTS, self.strict):
            minor, build = line.split("|", 1)
            component = f"`kube-proxy` EKS add-on for Kubernetes {minor}"
            self.add(
                f"kube-proxy:{minor}", component, [build], CONSTANTS, minor, context="kube-proxy"
            )

    def images_by_tag(self) -> None:
        defaults = lib.extract_default_images(DEFAULT_IMAGES)
        for ref in _require(defaults, "the default images", DEFAULT_IMAGES, self.strict):
            self.image(ref, DEFAULT_IMAGES)
        for manifest in sorted(path for path in Path(MANIFESTS).rglob("*") if path.is_file()):
            for line in lib.grep_matches([manifest], IMAGE_LINE):
                self.image(line.removeprefix("image: "), manifest.as_posix())
        for ref in lib.extract_chart_value_images(CHARTS):
            self.image(ref, CHARTS)
        sidecar = [
            _read(
                [lib.extract_python_literal_constant("SLURM_SIDECAR_IMAGE", SLURM, key)],
                f"SLURM_SIDECAR_IMAGE's {key}",
                SLURM,
                self.strict,
            )
            for key in ("repository", "tag")
        ]
        if all(sidecar):
            self.image(f"{sidecar[0][0]}:{sidecar[1][0]}", SLURM)
        for key, (spellings, tags, sources) in self.images.items():
            shown = min(spellings, key=lambda spelling: (len(spelling), spelling))
            component = f"`{shown}` image"
            self.pins[f"image:{key}"] = Pin(
                f"image:{key}", component, tuple(sorted(tags)), tuple(sorted(sources)), shown
            )

    def images_by_digest(self) -> None:
        for constant, module in DIGEST_IMAGES:
            ref = lib.extract_python_string_constant(constant, module)
            for repository, value in _digest_pins([ref], constant, module, self.strict):
                component = f"`{repository}` image (`{constant}`)"
                self.add(f"digest:{constant}", component, [value], module, constant)
        name = "function-go-templating"
        refs = lib.extract_crossplane_function_packages(CROSSPLANE, name)
        found = _digest_pins(refs, f"the {name} package", CROSSPLANE, self.strict)
        component = f"`{name}` Crossplane function"
        self.add(f"crossplane:{name}", component, [value for _, value in found], CROSSPLANE, name)

    def constant(
        self, constant: str, source: str, component: str, values: Iterable[str], context: str = ""
    ) -> None:
        """Record the pin one module constant holds."""
        found = _read(values, constant, source, self.strict)
        shown = f"{component} (`{constant}`)"
        self.add(f"const:{constant}", shown, found, source, constant, context=context)

    def constants(self) -> None:
        string = lib.extract_python_string_constant
        self.constant("SLURM_IMAGE_TAG", SLURM, "Slurm images", [string("SLURM_IMAGE_TAG", SLURM)])
        self.constant(
            "HEALTH_MONITORING_AGENT_TAG",
            HYPERPOD,
            "SageMaker HyperPod health-monitoring agent",
            [string("HEALTH_MONITORING_AGENT_TAG", HYPERPOD)],
        )
        aurora = lib.extract_aurora_versions(CONSTANTS)
        self.constant("AURORA_POSTGRES_VERSION", CONSTANTS, "Aurora PostgreSQL engine", aurora)
        valkey = [lib.extract_valkey_major_version(CONSTANTS)]
        self.constant(
            "VALKEY_MAJOR_ENGINE_VERSION", CONSTANTS, "ElastiCache Valkey major", valkey, "Valkey"
        )
        emr = lib.extract_emr_versions(CONSTANTS)
        self.constant("EMR_SERVERLESS_RELEASE_LABEL", CONSTANTS, "EMR Serverless release", emr)
        for name, runtime in (
            ("LAMBDA_PYTHON_RUNTIME", "Python"),
            ("LAMBDA_NODEJS_RUNTIME", "Node.js"),
        ):
            value = [lib.extract_constant_value(name, CONSTANTS)]
            self.constant(name, CONSTANTS, f"Lambda {runtime} runtime", value)
        for name in ("PCS_MOUNT_EFS_SCRIPT", "PCS_MOUNT_FSX_SCRIPT", "PCS_CLOUDWATCH_LOGS_SCRIPT"):
            self.constant(
                name, PCS_CLUSTER, "AWS PCS lifecycle script", [string(name, PCS_CLUSTER)]
            )
        slurm = lib.extract_python_literal_constant(
            "PCS_DEFAULTS", PCS_CONFIG, "managed.slurm_version"
        )
        self.constant("PCS_DEFAULTS", PCS_CONFIG, "AWS PCS default Slurm version", [slurm])
        dlami = lib.pcs_dlami_family(string("DLAMI_SSM_PARAMETER", PCS_LOOKUP))
        self.constant("DLAMI_SSM_PARAMETER", PCS_LOOKUP, "AWS PCS DLAMI base", [dlami])
        sample = lib.pcs_sample_ami_family(string("SAMPLE_NAME_PATTERN", PCS_LOOKUP))
        self.constant("SAMPLE_NAME_PATTERN", PCS_LOOKUP, "AWS PCS sample AMI base", [sample])

    def cdk_json(self) -> None:
        if Path(CDK_JSON).is_file():
            component = "EKS Kubernetes version (`cdk.json` `kubernetes_version`)"
            minor = [lib.extract_k8s_version(CDK_JSON)]
            self.add("cdk:kubernetes_version", component, minor, CDK_JSON, "kubernetes_version")
        for block, leaf in [("bedrock", leaf) for leaf in lib.BEDROCK_MODEL_KEYS] + [
            ("vector_store", "embedding_model_id")
        ]:
            key = f"{block}.{leaf}"
            model = lib.extract_default_bedrock_model(CDK_JSON, leaf, block)
            # The vector store's own model is optional: its block ships with defaults.
            found = _read([model], f"context.{key}", CDK_JSON, self.strict and block == "bedrock")
            self.add(f"cdk:{key}", f"`context.{key}` Bedrock default", found, CDK_JSON, key)


def read_pins(strict: bool) -> dict[str, Pin]:
    """Every deployed pin of the tree in the working directory, by key.

    ``strict`` is for this tree, the one whose notes are checked (see :func:`_require`).
    """
    pins = _Pins(strict)
    pins.charts_and_addons()
    pins.images_by_tag()
    pins.images_by_digest()
    pins.constants()
    pins.cdk_json()
    return pins.pins


@dataclass(frozen=True)
class Change:
    """One pin the two trees hold differently: changed, added (no ``old``) or removed (no ``new``)."""

    old: Pin | None
    new: Pin | None

    @property
    def pin(self) -> Pin:
        """The pin as this tree holds it, or as the release did for a removed one."""
        held = self.new or self.old
        assert held is not None
        return held

    def wanted(self) -> list[tuple[str, bool]]:
        """What the notes must name: ``(needle, whether a longer token may continue it)``.

        Each value this tree adds, a digest whose tag stayed by its first twelve
        hex digits, or the name of a removed pin.
        """
        if self.new is None:
            return [(self.pin.name, False)]
        before = self.old.values if self.old else ()
        tags = {value.partition("@")[0] for value in before}
        wanted = []
        for value in self.new.values:
            if value in before:
                continue
            tag, _, digest = value.partition("@")
            wanted.append((digest[:19], True) if digest and tag in tags else (tag, False))
        return wanted

    def line(self, released: str) -> str:
        """The report line: component, old and new value, and the files."""
        old = self.old.shown() if self.old else f"(not in v{released})"
        new = self.new.shown() if self.new else "(removed)"
        return f"  {self.pin.component}: {old} -> {new} ({', '.join(self.pin.sources)})"

    def row(self) -> str:
        """A ``#### Component updates`` row that names the change."""
        old = self.old.shown(ticks=True) if self.old else "—"
        new = self.new.shown(ticks=True) if self.new else "—"
        return f"| {self.pin.component} | {old} | {new} | {PLACEHOLDER} |"


def changes(old: dict[str, Pin], new: dict[str, Pin]) -> list[Change]:
    """The pins the trees hold differently, by key, so the charts, add-ons and images group."""
    return [
        Change(old.get(key), new.get(key))
        for key in sorted(set(old) | set(new))
        if key not in old or key not in new or old[key].values != new[key].values
    ]


def _pattern(needle: str, *, continued: bool) -> re.Pattern[str]:
    """``needle`` as a whole version or name: not part of a longer one, a leading ``v`` optional.

    With ``continued`` (a digest prefix), the token may go on.
    """
    core = needle[1:] if re.fullmatch(r"v[0-9].*", needle) else needle
    lead = "v?" if core[:1].isdigit() else ""
    end = "" if continued else r"(?![0-9A-Za-z_])(?![.:-][0-9A-Za-z])"
    return re.compile(r"(?<![0-9A-Za-z_])(?<![0-9]\.)" + lead + re.escape(core) + end)


def named(lines: Sequence[str], change: Change) -> bool:
    """Whether ``lines`` name all :meth:`Change.wanted` asks for, each on a line with the context."""
    context = change.pin.context.casefold()
    found = [line for line in lines if context in line.casefold()]
    return all(
        any(_pattern(needle, continued=continued).search(line) for line in found)
        for needle, continued in change.wanted()
    )


def _version(tree: Path) -> str:
    """The ``MAJOR.MINOR.PATCH`` in ``tree``'s ``VERSION`` file."""
    try:
        version = (tree / "VERSION").read_text(encoding="utf-8").strip()
    except OSError as error:
        raise PinsError(f"cannot read {tree / 'VERSION'}: {error.strerror}") from error
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise PinsError(f"{tree / 'VERSION'} holds {version!r}, not MAJOR.MINOR.PATCH")
    return version


def shipping_lines(text: str, version: str, released: str) -> tuple[list[str], list[str]]:
    """``(titles, lines)`` of the release-notes groups that ship this tree.

    ``### Unreleased``, and ``### v<VERSION>`` while ``VERSION`` is newer than
    the release compared with: on the release's own pull request the bump has
    renamed the first to the second. Otherwise the group named for
    ``VERSION`` shipped with that release.
    """
    try:
        section = upgrade_notes.parse(text)
    except upgrade_notes.NotesError as error:
        raise PinsError(f"{NOTES}: {error}") from error
    newer = upgrade_notes.release_key(version) > upgrade_notes.release_key(released)
    groups = [
        group
        for group in section.groups
        if group.title == upgrade_notes.UNRELEASED or (newer and group.version == version)
    ]
    lines = [line for group in groups for line in group.lines]
    lines += [line for group in groups for note in group.notes for line in note.lines]
    return [f"### {group.title}" for group in groups], lines


@dataclass(frozen=True)
class Report:
    """What :func:`check` found."""

    #: The release compared with: the old tree's ``VERSION``.
    released: str
    #: The titles of the groups that ship this tree.
    groups: list[str]
    changes: list[Change]
    #: The changes those groups do not name.
    missing: list[Change]
    #: The lines of those groups that still hold a suggested row's placeholder.
    unfinished: list[str]


def check(old_tree: Path, new_tree: Path) -> Report:
    """Compare the trees' deployed pins and find the changes the shipping groups do not name."""
    released, version = _version(old_tree), _version(new_tree)
    if upgrade_notes.release_key(version) < upgrade_notes.release_key(released):
        raise PinsError(
            f"this tree's VERSION {version} is older than v{released}, the release it is "
            "compared with; merge that release first"
        )
    try:
        text = (new_tree / NOTES).read_text(encoding="utf-8")
    except OSError as error:
        raise PinsError(f"cannot read {new_tree / NOTES}: {error.strerror}") from error
    groups, lines = shipping_lines(text, version, released)
    with _inside(old_tree):
        old = read_pins(strict=False)
    with _inside(new_tree):
        new = read_pins(strict=True)
    found = changes(old, new)
    return Report(
        released,
        groups,
        found,
        [change for change in found if not named(lines, change)],
        [line.rstrip("\n") for line in lines if PLACEHOLDER in line],
    )


def _pins(count: int) -> str:
    return f"{count} deployed pin{'' if count == 1 else 's'}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fail when the release notes miss a deployed pin this tree moved since the "
            "release checked out in --old-tree."
        )
    )
    parser.add_argument(
        "--old-tree", type=Path, required=True, help="a checkout of the newest release"
    )
    parser.add_argument(
        "--new-tree", type=Path, default=Path("."), help="the tree to check (default: .)"
    )
    parser.add_argument(
        "--suggest",
        action="store_true",
        help="also print a #### Component updates row for each pin the notes miss",
    )
    args = parser.parse_args(argv)
    try:
        report = check(args.old_tree.resolve(), args.new_tree.resolve())
    except PinsError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 2
    since = f"changed since v{report.released}"
    groups = " and ".join(report.groups)
    if not report.missing and not report.unfinished:
        print(
            f"{NOTES} names each of the {_pins(len(report.changes))} {since} ({groups})."
            if report.changes
            else f"No deployed pin {since}."
        )
        return 0
    if report.unfinished:
        _report_unfinished(report.unfinished, groups)
    if report.missing:
        _report_missing(report, since, groups, suggest=args.suggest)
    return 1


def _report_unfinished(lines: Sequence[str], groups: str) -> None:
    """Name each line of the shipping groups that still holds a suggested row's placeholder."""
    count = len(lines)
    print(
        f"::error::{NOTES} has {count} line{'' if count == 1 else 's'} in {groups} that still "
        f"hold{'s' if count == 1 else ''} the placeholder of a --suggest row:",
        file=sys.stderr,
    )
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    print(
        f"Replace each {PLACEHOLDER!r} with what the next deploy does: which pods roll and, "
        "with a link to the upstream release notes, any change that reaches the operator's "
        "own resources.",
        file=sys.stderr,
    )


def _report_missing(report: Report, since: str, groups: str, *, suggest: bool) -> None:
    """Name each changed pin the shipping groups miss; with ``suggest``, print its row."""
    headline = (
        f"{NOTES} does not name {len(report.missing)} of the "
        f"{_pins(len(report.changes))} {since} in {groups}:"
        if report.groups
        else f"{NOTES} has no ### {upgrade_notes.UNRELEASED} group to name these "
        f"{_pins(len(report.missing))} {since}:"
    )
    print(f"::error::{headline}", file=sys.stderr)
    for change in report.missing:
        print(change.line(report.released), file=sys.stderr)
    print(
        f"Name each new value, or a removed pin's name, in {groups or '### Unreleased'}: a row "
        "of its #### Component updates table for a routine bump (--suggest prints them), or a "
        "note of its own when the operator must act. CONTRIBUTING.md, Release Notes for "
        "Running Deployments, says which.",
        file=sys.stderr,
    )
    if suggest:
        print("Rows to complete for the #### Component updates table:", file=sys.stderr)
        for change in report.missing:
            print(change.row())


if __name__ == "__main__":
    sys.exit(main())
