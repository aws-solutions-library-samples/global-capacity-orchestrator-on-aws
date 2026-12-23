#!/usr/bin/env python3
"""The monthly dependency scan: every pinned version against its upstream.

Run by ``.github/workflows/deps-scan.yml`` (monthly) and by ``gco deps scan``,
from the root of the checkout to scan. It checks for drift across:

- Python packages pinned in pyproject.toml, the exact-pinned [build-system]
  backend included, and every repository-owned npm graph's direct pins
- Docker images referenced from the workflows, the K8s manifests, the examples,
  the live-validation manifests and the Helm chart values, the default images
  in gco/stacks/default_images.json, and the digests of every image pinned by
  tag and digest
- Helm chart versions from charts.yaml
- deprecated pins: every requirements-lock.txt package against its PyPI
  project status (archived, deprecated, quarantined) and a yanked release,
  every package each owned package-lock.json installs against npm's
  deprecation messages, and every charts.yaml chart against the
  ``deprecated`` flag of its newest version
- with AWS credentials: EKS add-ons, the EKS Kubernetes minor (and the per-minor
  kube-proxy pins and the minor SageMaker HyperPod supports), Aurora
  PostgreSQL, the ElastiCache Valkey major, the dashboard's Region coordinates
  against the public Region list, EMR Serverless release labels, the Bedrock
  model defaults in cdk.json against the newest release of each model family
  and against Bedrock's lifecycle of the model each calls (LEGACY, end of
  life), the AWS PCS lifecycle scripts and AMI families, and the live EC2
  accelerator catalog
- the AWS PCS Slurm versions (a public page), the HyperPod health-monitoring
  agent's copy of the upstream chart (public raw files), the Dockerfile.cli
  ARG pins, the GCO Autopilot pins and companion MCP servers, the pre-commit
  hook revisions, the CDK enum constants against the latest aws-cdk-lib, the
  Python series and the Slurm images' Ubuntu LTS base (endoflife.date), the
  runner images, the NVIDIA Run:ai API contract and the CI tooling the
  workflows install by hand
- offline: version consistency (check_version_pins.py and the npm graphs'
  management), base-image security epochs, suppression expiries, lockfile
  freshness and the accelerator catalog's NodePool policy

A row whose offered version a deliberate hold in
``.github/config/dependency-holds.yaml`` covers is reported in a held table
instead of as drift. A hold past its ``review_by`` date stops applying, and
the Dependency Holds surface reports it, a malformed entry and a hold no row
matched.

The Markdown report and the machine-readable findings document are written to
temporary files, and ``$GITHUB_OUTPUT`` receives ``has_drift``,
``scan_complete``, ``findings_path`` and (with drift) ``report_path`` so the
workflow can manage the rolling issue. A lookup that fails or a section that
is skipped never reads as "up to date": it is recorded, and the scan is
incomplete.

Environment: ``WORKFLOWS_DIR`` (default ``.github/workflows``),
``CDK_ENUM_PYTHON`` (the interpreter whose aws-cdk-lib the CDK enum check
reads, default ``python3``), ``GITHUB_TOKEN`` / ``GH_TOKEN`` (sent to
api.github.com only), ``DEPS_SCAN_RETRY_DELAY_SECONDS``,
``SUPPRESSION_EXPIRY_WARN_DAYS`` (30), ``SECURITY_EPOCH_STALE_DAYS`` (45),
``PCS_SLURM_EOL_WARN_DAYS`` (180), ``DEPS_SCAN_COOLDOWN_DAYS`` (7: a Python or
npm release younger than this is cooling down, not proposed),
``GITHUB_OUTPUT`` and ``GITHUB_STEP_SUMMARY``.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import tempfile
import traceback
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parent))

import lib_dependency_scan as lib

SCRIPT_DIR = Path(__file__).resolve().parent

#: The urgency hints of the summary table.
ROUTINE = "routine"
ACT_SOON = "act soon"
INFORMATIONAL = "informational"

_EKS_BUILD = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+-eksbuild\.[0-9]+")
_TAGGED_DIGEST_REF = re.compile(r"[^@]+:[^@]+@sha256:[0-9a-f]{64}")


def say(*lines: str) -> None:
    """Print to the console, flushed, so the scan's lines and its tools' lines keep their order."""
    for line in lines:
        print(line, flush=True)


def env_number(name: str, default: str) -> tuple[str, int | None]:
    """``(text, value)`` of a numeric setting: the text as given, and None when it is not a number."""
    text = os.environ.get(name) or default
    try:
        return text, int(text)
    except ValueError:
        return text, None


def at_most(value: int, limit: int | None) -> bool:
    """``[ value -le limit ]``; a limit that is not a number compares false."""
    return limit is not None and value <= limit


def more_than(value: int, limit: int | None) -> bool:
    """``[ value -gt limit ]``; a limit that is not a number compares false."""
    return limit is not None and value > limit


def days_between(date: str, *, until: bool) -> int | None:
    """Days from today to ``date`` (``until``) or from ``date`` to today; None when malformed."""
    try:
        day = datetime.date.fromisoformat(date)
    except TypeError, ValueError:
        return None
    today = datetime.date.today()  # noqa: DTZ011 - the windows count local days
    return (day - today).days if until else (today - day).days


class Results:
    """One section's result rows, held the way the shell scan held its results file."""

    def __init__(self, text: str = "") -> None:
        self.text = text

    def add(self, row: str) -> None:
        self.text += row + "\n"

    @property
    def count(self) -> int:
        """``wc -l``: the number of complete lines."""
        return self.text.count("\n")

    def rows(self) -> list[str]:
        """The lines a ``while read`` loop over the file would read."""
        return lib.read_lines(self.text)

    def records(self) -> list[str]:
        """Every non-empty line, the rows the findings document keys by column."""
        return [line for line in self.text.split("\n") if line]


@dataclass
class Surface:
    """One surface of the report: its results and why it was skipped, if it was."""

    title: str
    urgency: str
    keys: str
    results: Results = field(default_factory=Results)
    skip: str = ""
    #: The Python surface counts JSON entries, not result rows.
    fixed_count: int | None = None
    #: Rows a hold covers, each with its hold: reported, never counted.
    held: list[tuple[str, lib.Hold]] = field(default_factory=list)
    #: Rows that stay drift although a hold covers one version they offer.
    noted: list[tuple[str, lib.Hold]] = field(default_factory=list)
    #: Python and npm pins whose newer releases are all younger than the cooldown.
    cooling: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return self.results.count if self.fixed_count is None else self.fixed_count


def md_anchor(title: str) -> str:
    """The GitHub heading slug the summary table links to."""
    return re.sub(r"[^a-z0-9 -]", "", title.lower()).replace(" ", "-")


def emit_md_table(header: str, rows: Iterable[str], wrap: str = "") -> list[str]:
    """A GitHub Markdown table of pipe-delimited rows; ``wrap="code"`` backticks every cell."""
    cells = lib.read_array(header)
    lines = ["|" + "".join(f" {cell} |" for cell in cells), "|" + "---|" * len(cells)]
    for row in rows:
        columns = lib.read_array(row)
        if not columns:
            continue
        lines.append(
            "|"
            + "".join(
                f" `{cell}` |" if wrap == "code" and cell else f" {cell} |" for cell in columns
            )
        )
    return lines


def jq_interpolate(value: Any) -> str:
    """A value inside a jq string interpolation: raw for a string, JSON otherwise."""
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def joined(records: Sequence[str]) -> str:
    """What ``"$(extractor)"`` held for a list of records: lines, trailing newlines dropped."""
    return lib.captured("\n".join(records))


def _jq_or_empty(value: Any) -> str:
    """``jq -r '.key // empty'`` of one value."""
    return "" if value is None or value is False else lib.captured(lib.raw_output(value))


def _helm_show_chart_version(reference: str) -> str:
    """``helm show chart <oci ref> | grep '^version:' | awk '{print $2}'``, "" on failure."""
    shown = lib.helm("show", "chart", reference)
    if not shown.ok:
        return ""
    versions = [
        [*lib.awk_fields(line), ""][1]
        for line in lib.text_lines(shown.stdout)
        if line.startswith("version:")
    ]
    if not versions:
        return ""
    return lib.captured("\n".join(versions))


def _helm_search_version(reference: str) -> str:
    """``helm search repo <name/chart> --output json | jq -r '.[0].version // empty'``."""
    searched = lib.helm("search", "repo", reference, "--output", "json")
    values = lib.json_values(searched.stdout) if searched.ok else None
    if values is None:
        return ""
    versions = []
    for value in values:
        if isinstance(value, list):
            first = value[0] if value else None
        elif value is None:
            first = None
        else:
            return ""
        try:
            version = lib.json_field(first, "version")
        except lib.JsonFilterError:
            return ""
        if version is not None and version is not False:
            versions.append(lib.raw_output(version))
    return lib.captured("\n".join(versions))


#: The Regions every EKS add-on build the scan proposes must be published in.
#: EKS rolls a new build out Region by Region over days, us-east-1 first, and
#: CreateAddon fails mid-deploy in a Region that does not publish the pinned
#: build (kube-proxy's December builds were in us-east-1 alone for days). No
#: API names the Regions a deployment will use, so the scan checks a fixed
#: set: us-east-1 (first to get builds, and the default workload Region),
#: us-east-2 (the default control-plane Region, and the Region the scan's
#: credentials name) and one Region in each further geography, us-west-2,
#: eu-west-1 and ap-northeast-1. A build all five list has reached every
#: geography's rollout. The OIDC role's eks:DescribeAddonVersions is granted
#: on "*" with no Region condition.
EKS_ADDON_REGIONS = ("us-east-1", "us-east-2", "us-west-2", "eu-west-1", "ap-northeast-1")


def _addon_builds_in(name: str, minor: str, region: str) -> list[str]:
    """The builds EKS publishes of one add-on for one minor in one Region, newest first; [] when unread."""
    result = lib.run_tool(
        [
            "aws", "eks", "describe-addon-versions",
            "--addon-name", name,
            "--kubernetes-version", minor,
            "--query", "addons[0].addonVersions[].addonVersion",
            "--output", "text",
            "--region", region,
        ]
    )  # fmt: skip
    listed = lib.text_lines(result.stdout.replace("\t", "\n")) if result.ok else []
    return [build for build in listed if _EKS_BUILD.fullmatch(build)]


@dataclass
class AddonBuilds:
    """The builds EKS publishes of one add-on for one minor, Region by Region."""

    by_region: dict[str, list[str]]

    @property
    def common(self) -> str:
        """The newest build every Region lists, "" when they share none."""
        shared = set.intersection(*(set(builds) for builds in self.by_region.values()))
        return lib.newest_by_version(shared)

    def lacking(self, build: str) -> list[str]:
        """The Regions that do not list ``build``."""
        return [region for region, builds in self.by_region.items() if build not in builds]

    def note(self) -> str:
        """A newer build than :attr:`common` that only some Regions list, or ""."""
        newest = lib.newest_by_version(
            build for builds in self.by_region.values() for build in builds
        )
        if newest == self.common:
            return ""
        having = [region for region, builds in self.by_region.items() if newest in builds]
        return f"{newest} is published in {', '.join(having)} only"

    def drift(self, pin: str) -> tuple[str, str] | None:
        """``(build to pin, note)`` when the pin should move, None when it is the newest build every Region lists.

        A pin some Region does not publish moves to the newest build every
        Region lists, even an older one, because CreateAddon fails in that
        Region otherwise.
        """
        lacking = self.lacking(pin)
        if lacking:
            return self.common or "none", f"the pin is not published in {regions_text(lacking)}"
        if lib.compare_semver(pin, self.common) == "newer":
            return self.common, self.note()
        return None


def regions_text(regions: Sequence[str]) -> str:
    """``us-east-2, eu-west-1``, or "any checked Region" when it is every Region of the set."""
    return "any checked Region" if len(regions) == len(EKS_ADDON_REGIONS) else ", ".join(regions)


def addon_builds(name: str, minor: str) -> tuple[AddonBuilds | None, str]:
    """The builds of one add-on and minor in every Region of :data:`EKS_ADDON_REGIONS`.

    ``(None, region)`` names the first Region whose read failed or listed no
    build; the Regions after it are not asked.
    """
    by_region: dict[str, list[str]] = {}
    for region in EKS_ADDON_REGIONS:
        builds = _addon_builds_in(name, minor, region)
        if not builds:
            return None, region
        by_region[region] = builds
    return AddonBuilds(by_region), ""


def _newest_cluster_version(versions_json: str) -> str:
    """The highest ``clusterVersion`` of a describe-cluster-versions response, "" when unparseable."""
    try:
        data = json.loads(versions_json)
        versions = sorted(
            {row["clusterVersion"] for row in data.get("clusterVersions", [])},
            key=lambda version: tuple(int(part) for part in version.split(".")),
        )
    except Exception:
        return ""
    return lib.captured(str(versions[-1])) if versions else ""


def _support_end_of(versions_json: str, minor: str) -> str:
    """The date standard support ends for ``minor``, as the kubernetes_version row reads it."""
    try:
        data = json.loads(versions_json)
        for row in data.get("clusterVersions", []):
            if row.get("clusterVersion") == minor:
                stamp = row.get("endOfStandardSupportDate", "")
                return lib.captured(str(stamp).split("T", 1)[0].split(" ", 1)[0])
    except Exception:
        return ""
    return ""


def _after_v(name: str) -> str:
    """``${name#*-v}``: everything after the first ``-v``."""
    return name.split("-v", 1)[1] if "-v" in name else name


#: The Dockerfile.cli pins read from api.github.com, and their repositories.
_GITHUB_BACKED_PINS = {
    "DOCKER_VERSION": "moby/moby",
    "BUILDX_VERSION": "docker/buildx",
    "UV_VERSION": "astral-sh/uv",
    "SESSION_MANAGER_PLUGIN_VERSION": "aws/session-manager-plugin",
    "AWSCLI_VERSION": "aws/aws-cli",
}


def _first_cli_tag(body: str) -> str:
    """The first ``2.x.y`` tag name of a tags listing, as the jq filter the scan used picks it."""
    values = lib.json_values(body)
    if values is None:
        return ""
    found = []
    try:
        for value in values:
            names = [lib.json_field(item, "name") for item in lib.iterate(value)]
            if any(not isinstance(name, str) for name in names):
                raise lib.JsonFilterError("test")
            matching = [name for name in names if re.search(r"^2\.[0-9]+\.[0-9]+$", name)]
            if matching:
                found.append(matching[0])
    except lib.JsonFilterError:
        return ""
    return lib.captured("\n".join(found))


def _active_lts_major(schedule: str) -> str:
    """The highest major the Node.js release schedule has in an active LTS window, or ""."""
    try:
        data = json.loads(schedule)
        today = datetime.date.today().isoformat()  # noqa: DTZ011 - the schedule's dates are days
        majors = []
        for key, value in data.items():
            if not key.startswith("v") or "lts" not in value:
                continue
            if value["lts"] > today or value.get("end", "9999-12-31") <= today:
                continue
            try:
                majors.append(int(key[1:]))
            except ValueError:
                continue
        return str(max(majors)) if majors else ""
    except Exception:
        return ""


def _newest_node(index: str, major: str) -> str:
    """The first ``v<major>.`` version of the Node.js dist index (newest first), or ""."""
    values = lib.json_values(index)
    if values is None:
        return ""
    found = []
    try:
        for value in values:
            versions = [lib.json_field(item, "version") for item in lib.iterate(value)]
            if any(not isinstance(version, str) for version in versions):
                raise lib.JsonFilterError("startswith")
            matching = [version for version in versions if version.startswith(f"v{major}.")]
            if matching:
                found.append(matching[0])
    except lib.JsonFilterError:
        return ""
    return lib.captured("\n".join(found))


def _python_series(runtime: str) -> str:
    """``PYTHON_3_14`` as ``3.14``; anything else unchanged (``sed -E 's/^PYTHON_([0-9]+)_([0-9]+)$/\\1.\\2/'``)."""
    return "\n".join(
        re.sub(r"^PYTHON_([0-9]+)_([0-9]+)$", r"\1.\2", line) for line in runtime.split("\n")
    )


def _before_last(text: str, marker: str) -> str:
    """``${text%marker*}``: ``text`` without its last ``marker`` and what follows it."""
    index = text.rfind(marker)
    return text[:index] if index >= 0 else text


def _first_line(text: str) -> str:
    """``| head -1``."""
    return text.split("\n", 1)[0]


def indented(text: str) -> str:
    """``sed 's/^/    /'``: every line indented four spaces, a missing final newline kept missing."""
    if not text:
        return ""
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return "\n".join(f"    {line}" for line in lines) + ("\n" if text.endswith("\n") else "")


def demoted_headings(text: str) -> str:
    """``sed -E 's/^### /#### /; s/^## /### /'``: a report's headings one level down."""

    def demote(line: str) -> str:
        if line.startswith("### "):
            return "#" + line
        if line.startswith("## "):
            return "#" + line
        return line

    return "\n".join(demote(line) for line in text.split("\n"))


#: The surfaces in the order of the summary table and the findings document.
REPORT_ORDER = (
    "Python Packages",
    "npm Packages",
    "Docker Images",
    "Helm Charts",
    "Deprecated Packages",
    "EKS Add-ons",
    "EKS Kubernetes Version",
    "Aurora PostgreSQL Engine",
    "ElastiCache Valkey Engine",
    "Dashboard Region Coordinates",
    "EMR Serverless",
    "Bedrock Default Model",
    "PCS Slurm Versions",
    "PCS Lifecycle Scripts and AMIs",
    "HyperPod Health Monitoring Agent",
    "Accelerator Catalog and NodePools",
    "Dockerfile.cli Pins",
    "GCO Autopilot Pins",
    "Pre-commit Hooks",
    "CDK Enum Constants",
    "Python Release",
    "Ubuntu LTS Base",
    "Runner Images",
    "NVIDIA Run:ai API",
    "CI Tooling",
    "Version Consistency",
    "Base-image Security Epochs",
    "Suppression Expiries",
    "Lockfile Freshness",
    "Dependency Holds",
)

#: The sections that can be skipped, each skip making the scan incomplete
#: (the online accelerator check's skip counts too, beside these).
COMPLETENESS_SKIPS = (
    "EKS Add-ons",
    "EKS Kubernetes Version",
    "Aurora PostgreSQL Engine",
    "ElastiCache Valkey Engine",
    "Dashboard Region Coordinates",
    "EMR Serverless",
    "Bedrock Default Model",
    "GCO Autopilot Pins",
    "CDK Enum Constants",
    "Python Release",
    "Ubuntu LTS Base",
    "Runner Images",
    "NVIDIA Run:ai API",
    "PCS Slurm Versions",
    "PCS Lifecycle Scripts and AMIs",
    "HyperPod Health Monitoring Agent",
)

#: The console summary: label (padded to one column) and surface.
SUMMARY_LINES = (
    ("Python packages outdated: ", "Python Packages"),
    ("npm packages outdated:    ", "npm Packages"),
    ("Docker images outdated:   ", "Docker Images"),
    ("Helm charts outdated:     ", "Helm Charts"),
    ("Deprecated packages:      ", "Deprecated Packages"),
    ("EKS add-ons outdated:     ", "EKS Add-ons"),
    ("EKS Kubernetes version:   ", "EKS Kubernetes Version"),
    ("Aurora PostgreSQL:        ", "Aurora PostgreSQL Engine"),
    ("ElastiCache Valkey:       ", "ElastiCache Valkey Engine"),
    ("Dashboard Region coords:  ", "Dashboard Region Coordinates"),
    ("EMR Serverless release:   ", "EMR Serverless"),
    ("Bedrock default model:    ", "Bedrock Default Model"),
    ("PCS Slurm versions:       ", "PCS Slurm Versions"),
    ("PCS scripts and AMIs:     ", "PCS Lifecycle Scripts and AMIs"),
    ("HyperPod health agent:    ", "HyperPod Health Monitoring Agent"),
    ("Accelerator catalog:      ", "Accelerator Catalog and NodePools"),
    ("Dockerfile.cli pins:      ", "Dockerfile.cli Pins"),
    ("Pre-commit hooks:         ", "Pre-commit Hooks"),
    ("CDK enum constants:       ", "CDK Enum Constants"),
    ("Python release:           ", "Python Release"),
    ("Ubuntu LTS base:          ", "Ubuntu LTS Base"),
    ("Runner images:            ", "Runner Images"),
    ("Run:ai API contract:      ", "NVIDIA Run:ai API"),
    ("GCO autopilot pins:       ", "GCO Autopilot Pins"),
    ("CI tooling pins:          ", "CI Tooling"),
    ("Version consistency:      ", "Version Consistency"),
    ("Base-image epochs:        ", "Base-image Security Epochs"),
    ("Suppression expiries:     ", "Suppression Expiries"),
    ("Lockfile freshness:       ", "Lockfile Freshness"),
    ("Dependency holds:         ", "Dependency Holds"),
)

#: The job summary's skip notes for a scan with no drift, in order; the online
#: accelerator check's note goes before the Autopilot one.
SKIP_NOTE_LABELS = (
    ("EKS add-ons skipped: ", "EKS Add-ons"),
    ("EKS Kubernetes skipped: ", "EKS Kubernetes Version"),
    ("Aurora engine skipped: ", "Aurora PostgreSQL Engine"),
    ("Valkey engine skipped: ", "ElastiCache Valkey Engine"),
    ("Dashboard Region coordinates skipped: ", "Dashboard Region Coordinates"),
    ("EMR Serverless skipped: ", "EMR Serverless"),
    ("Bedrock model skipped: ", "Bedrock Default Model"),
    ("PCS Slurm versions skipped: ", "PCS Slurm Versions"),
    ("PCS scripts and AMIs skipped: ", "PCS Lifecycle Scripts and AMIs"),
    ("HyperPod health agent skipped: ", "HyperPod Health Monitoring Agent"),
    ("GCO autopilot pins skipped: ", "GCO Autopilot Pins"),
    ("CDK enums skipped: ", "CDK Enum Constants"),
    ("Python release skipped: ", "Python Release"),
    ("Ubuntu LTS base skipped: ", "Ubuntu LTS Base"),
    ("Runner images skipped: ", "Runner Images"),
    ("Run:ai API contract skipped: ", "NVIDIA Run:ai API"),
)


def append_output(variable: str, text: str) -> None:
    """Append ``text`` to the file ``$<variable>`` names (GITHUB_OUTPUT, GITHUB_STEP_SUMMARY), if set."""
    target = os.environ.get(variable)
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)


def _table_section(
    title: str, prose: Sequence[str], header: str, rows: Iterable[str], wrap: str = ""
) -> str:
    """``## title``, a blank line, the prose (then a blank line), the table and a blank line."""
    lines = [f"## {title}", ""]
    if prose:
        lines += [*prose, ""]
    lines += [*emit_md_table(header, rows, wrap), ""]
    return "\n".join(lines) + "\n"


#: The collapsed skip list's bullets, in order; "" is the online accelerator check.
SKIPPED_BLOCK_LABELS = (
    ("EKS Add-ons", "EKS Add-ons"),
    ("EKS Kubernetes Version", "EKS Kubernetes Version"),
    ("Aurora PostgreSQL Engine", "Aurora PostgreSQL Engine"),
    ("ElastiCache Valkey Engine", "ElastiCache Valkey Engine"),
    ("Dashboard Region Coordinates", "Dashboard Region Coordinates"),
    ("EMR Serverless", "EMR Serverless"),
    ("Bedrock Default Model", "Bedrock Default Model"),
    ("PCS Slurm Versions", "PCS Slurm Versions"),
    ("PCS Lifecycle Scripts and AMIs", "PCS Lifecycle Scripts and AMIs"),
    ("HyperPod Health Monitoring Agent", "HyperPod Health Monitoring Agent"),
    ("Online Accelerator Catalog", ""),
    ("GCO Autopilot Pins", "GCO Autopilot Pins"),
    ("CDK Enum Constants", "CDK Enum Constants"),
    ("Python Release", "Python Release"),
    ("Ubuntu LTS Base", "Ubuntu LTS Base"),
    ("Runner Images", "Runner Images"),
    ("NVIDIA Run:ai API", "NVIDIA Run:ai API"),
)

#: The days a Python or npm release must have been public before the scan
#: proposes it (``DEPS_SCAN_COOLDOWN_DAYS``): Dependabot's ``cooldown``
#: ``default-days`` in .github/dependabot.yml, so a broken or compromised
#: release is not proposed the week it ships.
COOLDOWN_DAYS_DEFAULT = "7"

#: The surfaces that apply the cooldown, and with it their holds, release by release.
COOLDOWN_SURFACES = ("Python Packages", "npm Packages")

#: The row columns that offer a version, the ones a hold can cover.
OFFER_COLUMNS = ("latest", "latest_in_line", "upstream")

#: The surfaces whose rows offer a version: the surfaces a hold may name.
HOLDABLE_SURFACES = (
    "Python Packages",
    "npm Packages",
    "Docker Images",
    "Helm Charts",
    "EKS Add-ons",
    "EKS Kubernetes Version",
    "Aurora PostgreSQL Engine",
    "ElastiCache Valkey Engine",
    "EMR Serverless",
    "Bedrock Default Model",
    "PCS Slurm Versions",
    "PCS Lifecycle Scripts and AMIs",
    "HyperPod Health Monitoring Agent",
    "Dockerfile.cli Pins",
    "GCO Autopilot Pins",
    "Pre-commit Hooks",
    "CDK Enum Constants",
    "Python Release",
    "Ubuntu LTS Base",
    "Runner Images",
    "CI Tooling",
)


class Scan:
    """One run of the scan: the sections in report order, then the summary and the outputs."""

    def __init__(self) -> None:
        self.workflows_dir = os.environ.get("WORKFLOWS_DIR") or ".github/workflows"
        self.reasons = ""
        self.suppression_window = env_number("SUPPRESSION_EXPIRY_WARN_DAYS", "30")
        self.epoch_window = env_number("SECURITY_EPOCH_STALE_DAYS", "45")
        self.slurm_eol_window = env_number("PCS_SLURM_EOL_WARN_DAYS", "180")
        _, cooldown = env_number("DEPS_SCAN_COOLDOWN_DAYS", COOLDOWN_DAYS_DEFAULT)
        #: A value that is not a whole number of days reads as the default.
        self.cooldown_days = (
            cooldown if cooldown is not None and cooldown >= 0 else int(COOLDOWN_DAYS_DEFAULT)
        )
        #: JSON Simple API pages by PEP 503 name, shared by the Python and deprecation checks.
        self.pypi_pages: dict[str, lib.Completed] = {}
        self.python_outdated: list[Any] | None = None
        self.chart_value_images = ""
        self.hyperpod_newest_k8s = ""
        self.hyperpod_ami_newest_k8s = ""
        self.lambda_runtime_current = ""
        self.accelerator_skip = ""
        self.accelerator_offline = ""
        self.accelerator_online = ""
        self.runner_notes = Results()
        self.all_images: list[str] = []
        #: ``(name, chart, current, latest, reference)`` of each chart the Helm
        #: section found a newest version for, for the deprecation check.
        self.chart_pins: list[tuple[str, str, str, str, str]] = []
        #: Each Bedrock foundation model's lifecycle by model id, None for a failed read.
        self.bedrock_lifecycles: dict[str, lib.ModelLifecycle | None] = {}
        self.surfaces: dict[str, Surface] = {}
        #: The registry holds in force, read on first use (None until then).
        self.holds: list[lib.Hold] | None = None
        #: Why registry entries are not holds, and holds past their review date (with the days since).
        self.hold_problems: list[str] = []
        self.expired_holds: list[tuple[lib.Hold, int]] = []
        #: The registry holds some row matched, which are therefore not stale.
        self.matched_holds: set[lib.Hold] = set()

    # -- bookkeeping -------------------------------------------------------

    def incomplete(self, reason: str) -> None:
        """Record a lookup or parse that failed; the scan cannot be complete."""
        self.reasons += reason + "\n"
        print(f"  INCOMPLETE: {reason}", file=sys.stderr, flush=True)

    def unique_reasons(self) -> list[str]:
        """``sort -u`` of the reasons, one per line."""
        return sorted(set(lib.text_lines(self.reasons)))

    def joined_reasons(self) -> str:
        return "; ".join(self.unique_reasons())

    def surface(self, title: str, urgency: str, keys: str) -> Surface:
        created = Surface(title, urgency, keys)
        self.surfaces[title] = created
        return created

    def skip(self, surface: Surface, reason: str) -> None:
        """Skip a section, which makes the scan incomplete (every skippable one is in COMPLETENESS_SKIPS)."""
        surface.skip = reason
        say(f"  {reason}")
        self.skipped_line(surface.title, reason)

    @staticmethod
    def skipped_line(what: str, reason: str) -> None:
        """The ``INCOMPLETE:`` log line of a skipped check, which the workflow's failure points at.

        Unlike :meth:`incomplete`, a skip is not an incomplete lookup: the
        section's own skip makes the scan incomplete.
        """
        print(f"  INCOMPLETE: {what} skipped: {reason}", file=sys.stderr, flush=True)

    def aws_credentials(self) -> bool:
        """The credential preflight every AWS-backed section repeats."""
        return lib.run_tool(["aws", "sts", "get-caller-identity"]).ok

    # -- deliberate holds ----------------------------------------------------

    def registry_holds(self, title: str) -> list[lib.Hold]:
        """The registry holds in force for one surface; the registry is read on first use.

        A hold whose ``review_by`` date has passed stops applying, so its rows
        count as drift again, and the Dependency Holds surface says so, beside
        the entries that are not holds. "Today" is the local date the
        suppression expiries count from.
        """
        if self.holds is None:
            holds, self.hold_problems = lib.load_dependency_holds()
            self.holds = []
            for hold in holds:
                days_left = days_between(hold.review_by, until=True) or 0
                if days_left < 0:
                    self.expired_holds.append((hold, -days_left))
                else:
                    self.holds.append(hold)
        return [hold for hold in self.holds if hold.surface == title]

    def hold_for(
        self, title: str, subject: str, offered: Sequence[str]
    ) -> tuple[lib.Hold | None, bool]:
        """The registry hold covering a version one row offers, and whether it covers every one.

        A row left with nothing to offer is held; one that still offers a
        version no hold covers (a takeable patch in its line) stays drift,
        with the hold noted.
        """
        for hold in self.registry_holds(title):
            covered = [version for version in offered if hold.covers(version)]
            if hold.subject == subject and covered:
                self.matched_holds.add(hold)
                return hold, len(covered) == len(offered)
        return None, False

    def apply_holds(self) -> None:
        """Take every row a registry hold covers out of its surface's drift, once every section ran."""
        for title in HOLDABLE_SURFACES:
            surface = self.surfaces.get(title)
            if surface is None or title in COOLDOWN_SURFACES or not self.registry_holds(title):
                continue
            # A row the toolchain already holds can be in the registry too,
            # which keeps that registry hold from reading as stale.
            for line, _ in list(surface.held):
                self.hold_for(title, *self._offered(surface, line))
            kept = []
            for line in surface.results.records():
                subject, offered = self._offered(surface, line)
                hold, whole = self.hold_for(title, subject, offered)
                if hold is None:
                    kept.append(line)
                    continue
                say(f"  {title}: {subject} {', '.join(offered)} is held ({hold.version})")
                if whole:
                    surface.held.append((line, hold))
                else:
                    surface.noted.append((line, hold))
                    kept.append(line)
            surface.results = Results("".join(f"{line}\n" for line in kept))

    @staticmethod
    def _offered(surface: Surface, line: str) -> tuple[str, list[str]]:
        """A result row's subject (its first field) and the versions it offers."""
        columns = surface.keys.split("|")
        row = lib.findings_rows(surface.keys, [line])[0]
        return row[columns[0]], [
            row[name] for name in columns if name in OFFER_COLUMNS and row[name]
        ]

    def dependency_holds(self) -> None:
        """The hold registry itself: entries that are not holds, holds past their review date, holds no row matched.

        Runs last, once the holds are applied. A hold is judged stale only
        when its surface ran on a scan in which no section was skipped and no
        lookup failed, because a row can be missing for either reason too. A
        hold naming a surface whose rows offer no version never applies,
        whatever the scan.
        """
        surface = self.surface(
            "Dependency Holds", ROUTINE, "surface|subject|version|review_by|finding|action"
        )
        say("", "=== Checking dependency holds ===")
        self.registry_holds("")
        for problem in self.hold_problems:
            say(f"  - {lib.DEPENDENCY_HOLDS}: {problem}")
            surface.results.add(
                f"||||{lib.DEPENDENCY_HOLDS}: {problem}|fix the entry; until then it holds nothing"
            )
        for hold, days in self.expired_holds:
            say(
                f"  - {hold.surface}: the hold of {hold.subject} {hold.version} expired on {hold.review_by}"
            )
            surface.results.add(
                f"{hold.surface}|{hold.subject}|{hold.version}|{hold.review_by}|"
                f"review date passed {days} day(s) ago, so the hold no longer applies|"
                "re-check it, then take the bump or extend review_by with fresh evidence"
            )
        complete = not self.reasons and not self.accelerator_skip
        complete = complete and not any(
            self.surfaces[title].skip for title in COMPLETENESS_SKIPS if title in self.surfaces
        )
        for hold in self.holds or []:
            if hold in self.matched_holds:
                continue
            if hold.surface not in HOLDABLE_SURFACES:
                finding = "names no surface whose rows offer a version"
                action = "name a surface of the summary table whose rows offer a version, or remove the hold"
            elif complete and hold.surface in self.surfaces:
                finding = "matches no row of the scan"
                action = "remove the hold: the bump landed, or the row's subject or version changed"
            else:
                continue
            say(f"  - {hold.surface}: the hold of {hold.subject} {hold.version} {finding}")
            surface.results.add(
                f"{hold.surface}|{hold.subject}|{hold.version}|{hold.review_by}|{finding}|{action}"
            )

    def hold_counts(self, surface: Surface) -> list[str]:
        """``["2 held", "1 cooling down"]``: what a surface does not count as drift, for the summaries."""
        counts = [f"{len(surface.held)} held"] if surface.held else []
        return counts + ([f"{len(surface.cooling)} cooling down"] if surface.cooling else [])

    # -- Python packages -----------------------------------------------------

    def python_packages(self) -> None:
        """Direct pyproject pins behind PyPI: ``pip list --outdated`` plus the build backend.

        The project is installed with every optional group, because pip only
        reports installed packages and some pins live in a group alone, and the
        listing is filtered to the packages pinned directly: a transitive
        bump is upstream's job. The ``[build-system]`` pins are invisible to
        pip (it resolves them inside build isolation), so each exact one is
        compared with its PyPI release here.
        """
        surface = self.surface(
            "Python Packages", ROUTINE, "name|current|latest|newest|newest_age_days"
        )
        say("=== Checking for outdated Python dependencies ===")
        extras = ",".join(lib.extract_python_extras("pyproject.toml"))
        if not extras:
            self.incomplete("Could not enumerate optional dependency groups from pyproject.toml.")
            if lib.run_streaming(
                ["pip", "install", "-e", ".", "--quiet", "--root-user-action=ignore"]
            ):
                self.incomplete(
                    "Python dependency installation failed and optional groups could not be enumerated."
                )
        else:
            say(f"Installing with extras: [{extras}]")
            if lib.run_streaming(
                ["pip", "install", "-e", f".[{extras}]", "--quiet", "--root-user-action=ignore"]
            ):
                self.incomplete("Python dependency installation failed.")
        outdated = self._pip_outdated()
        for name, version, _ in (lib.read_fields(line, 3) for line in self._build_system_lines()):
            if not name or not version:
                continue
            body = lib.curl_body(f"https://pypi.org/pypi/{name}/json")
            ran, latest = lib.json_lookup(body.stdout, "info", "version")
            if not body.ok or not ran or not latest:
                self.incomplete(
                    f"PyPI lookup failed or returned an invalid version for build dependency {name}."
                )
                continue
            if lib.compare_semver(version, latest) == "newer":
                outdated.append({"name": name, "version": version, "latest_version": latest})
        surface.fixed_count = len(outdated)
        if not outdated:
            say("All Python dependencies are up to date.")
            return
        say(
            f"Found {len(outdated)} outdated Python package(s) (direct dependencies only — "
            "transitive bumps are upstream's job)"
        )
        self.python_outdated = self._cooled_python(surface, outdated)
        surface.fixed_count = len(self.python_outdated)
        for line in self._render_outdated("  - {name}: {version} -> {latest_version}{newer}"):
            say(line)

    def _cooled_python(self, surface: Surface, outdated: list[Any]) -> list[Any]:
        """pip's outdated entries once the cooldown and the holds have chosen each one's release.

        An entry proposes the newest release at least the cooldown old that no
        hold covers (``latest_version``), with a newer one still cooling down
        named beside it; an entry with only young releases is cooling down and
        one with only held releases is held, neither of them drift. Entries
        pip wrote in another shape pass through as they came.
        """
        kept: list[Any] = []
        for entry in outdated:
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            name, current, latest = (
                jq_interpolate(entry.get(key)) for key in ("name", "version", "latest_version")
            )
            page = self.pypi_page(name)
            releases = lib.pypi_release_times(page.stdout) if page.ok else None
            choice, hold = self.release_choice(
                "Python Packages",
                name,
                current,
                latest,
                releases,
                f"PyPI release-time lookup failed for {name} (pypi.org/simple/{lib.pep503(name)}/).",
            )
            age = str(choice.newest_age) if choice.newest else ""
            if choice.proposal:
                proposed = {
                    **entry,
                    "latest_version": choice.proposal,
                    "newest": choice.newest,
                    "newest_age_days": age,
                }
                if hold is not None:
                    proposed["hold"] = hold.record()
                    line = f"{name}|{current}|{choice.proposal}|{choice.newest}|{age}"
                    surface.noted.append((line, hold))
                kept.append(proposed)
            else:
                self._not_proposed(surface, f"{name}|{current}", choice, hold, latest)
        return kept

    def _not_proposed(
        self,
        surface: Surface,
        head: str,
        choice: lib.ReleaseChoice,
        hold: lib.Hold | None,
        latest: str,
    ) -> None:
        """A pin with nothing to propose: cooling down, held, or (an inconsistent answer) incomplete.

        ``head`` is the row's fields up to and including ``current``.
        """
        if choice.newest:
            say(
                f"  {surface.title}: {head.replace('|', ' ')} -> {choice.newest} is cooling down "
                f"({choice.newest_age} day(s) old)"
            )
            surface.cooling.append(f"{head}||{choice.newest}|{choice.newest_age}")
        elif hold is not None:
            say(
                f"  {surface.title}: {head.replace('|', ' ')} -> {choice.held[0]} is held ({hold.version})"
            )
            surface.held.append((f"{head}|{choice.held[0]}||", hold))
        else:
            self.incomplete(
                f"{surface.title}: the registry lists no release newer than {head.replace('|', ' ')} up to {latest}."
            )

    def pypi_page(self, name: str) -> lib.Completed:
        """One project's JSON Simple API page, read once per scan (a page that failed is read again)."""
        key = lib.pep503(name)
        page = self.pypi_pages.get(key)
        if page is None:
            page = lib.pypi_simple_page(name)
            if page.ok:
                self.pypi_pages[key] = page
        return page

    def release_choice(
        self,
        title: str,
        subject: str,
        current: str,
        latest: str,
        releases: dict[str, datetime.datetime | None] | None,
        failure: str,
    ) -> tuple[lib.ReleaseChoice, lib.Hold | None]:
        """The release the cooldown and the registry holds leave one pin, and the hold it met.

        Releases a list could not be read for, or that it dates no release of,
        are an incomplete lookup; the pin's newest release is then proposed
        unchecked, unless a hold covers it.
        """
        holds = [hold for hold in self.registry_holds(title) if hold.subject == subject]

        def covered(version: str) -> bool:
            return any(hold.covers(version) for hold in holds)

        choice = lib.ReleaseChoice(undated=(latest,))
        if releases is None:
            self.incomplete(failure)
        else:
            choice = lib.choose_release(
                current,
                latest,
                releases,
                now=datetime.datetime.now(datetime.UTC),
                cooldown_days=self.cooldown_days,
                covered=covered,
            )
            if choice.undated:
                self.incomplete(
                    f"{title}: the registry gives no release time for {subject} {', '.join(choice.undated)}."
                )
        if choice.undated:
            choice = (
                lib.ReleaseChoice(held=(latest,)) if covered(latest) else lib.ReleaseChoice(latest)
            )
        hold = next((hold for hold in holds if any(map(hold.covers, choice.held))), None)
        if hold is not None:
            self.matched_holds.add(hold)
        return choice, hold

    def _build_system_lines(self) -> list[str]:
        pins = joined(lib.extract_build_system_pins("pyproject.toml"))
        if not pins:
            self.incomplete("Could not parse [build-system] requirements from pyproject.toml.")
            return []
        return lib.herestring_lines(pins)

    def _pip_outdated(self) -> list[Any]:
        """pip's outdated direct pins; ``[]`` after recording why the listing is unusable."""
        listing = lib.run_tool(["pip", "list", "--outdated", "--format=json"])
        if listing.stderr:
            sys.stderr.write(listing.stderr)
            sys.stderr.flush()
        raw = lib.captured(listing.stdout)
        if not listing.ok:
            self.incomplete("pip list --outdated failed.")
            raw = "[]"
        else:
            values = lib.json_values(raw)
            if not values or not isinstance(values[-1], list):
                self.incomplete("pip list --outdated returned malformed JSON.")
                raw = "[]"
        direct = set(lib.extract_direct_python_deps("pyproject.toml"))
        if not direct:
            self.incomplete("Could not parse direct Python dependencies from pyproject.toml.")
        try:
            return lib.direct_outdated(raw, direct)
        except Exception:
            self.incomplete("Could not parse or filter pip's outdated-package response.")
            return []

    def _render_outdated(self, template: str) -> list[str]:
        """``jq -r '.[] | "...\\(.name)..."'`` over the outdated list; stops where jq would."""
        lines = []
        for entry in self.python_outdated or []:
            if entry is not None and not isinstance(entry, dict):
                break
            fields = {
                key: jq_interpolate((entry or {}).get(key))
                for key in ("name", "version", "latest_version")
            }
            # A newer release still cooling down rides beside the proposal.
            newest = (entry or {}).get("newest") or ""
            age = (entry or {}).get("newest_age_days") or ""
            fields["newer"] = f" (newest {newest} is {age} day(s) old)" if newest else ""
            fields["cooling"] = f"{newest} ({age} day(s) old)" if newest else "—"
            lines.append(template.format(**fields))
        return lines

    # -- npm packages --------------------------------------------------------

    def npm_packages(self) -> None:
        """Exact direct pins of every repository-owned npm graph against npm's ``latest``."""
        surface = self.surface(
            "npm Packages", ROUTINE, "package|graph|current|latest|newest|newest_age_days"
        )
        say("", "=== Checking for outdated npm packages ===")
        dirs = joined(lib.list_npm_package_dirs("."))
        if not dirs:
            self.incomplete("Could not enumerate repository-owned npm package manifests.")
        for package_dir in lib.herestring_lines(dirs):
            if not package_dir:
                continue
            manifest = f"{package_dir}/package.json"
            pins = joined(lib.extract_npm_direct_pins(manifest))
            if not pins:
                self.incomplete(f"Could not parse exact npm dependency pins from {manifest}.")
                continue
            for name, version in (lib.read_fields(line, 2) for line in lib.herestring_lines(pins)):
                if not name:
                    continue
                encoded = name.replace("/", "%2F")
                body = lib.curl_body(f"https://registry.npmjs.org/{encoded}/latest")
                ran, latest = lib.json_lookup(body.stdout, "version")
                if not body.ok or not ran or not latest:
                    self.incomplete(
                        f"npm registry lookup failed or returned an invalid version for {name}."
                    )
                    continue
                if lib.compare_semver(version, latest) == "newer":
                    self._npm_row(surface, package_dir, name, version, latest)
        if surface.count:
            say(f"Found {surface.count} outdated npm package pin(s) across the owned graphs")
        elif surface.cooling or surface.held:
            say(f"No npm pin to bump this month ({', '.join(self.hold_counts(surface))}).")
        else:
            say("All npm direct dependencies are up to date.")

    def _npm_row(
        self, surface: Surface, package_dir: str, name: str, version: str, latest: str
    ) -> None:
        """One pin behind npm's ``latest``: the release the cooldown and the holds leave it, if any."""
        document = lib.npm_packument(name)
        releases = lib.npm_release_times(document.stdout) if document.ok else None
        choice, hold = self.release_choice(
            "npm Packages",
            name,
            version,
            latest,
            releases,
            f"npm release-time lookup failed for {name} (registry.npmjs.org).",
        )
        if not choice.proposal:
            self._not_proposed(surface, f"{name}|{package_dir}|{version}", choice, hold, latest)
            return
        age = str(choice.newest_age) if choice.newest else ""
        newer = f" (newest {choice.newest} is {age} day(s) old)" if choice.newest else ""
        say(f"  - {package_dir}: {name} {version} -> {choice.proposal}{newer}")
        line = f"{name}|{package_dir}|{version}|{choice.proposal}|{choice.newest}|{age}"
        surface.results.add(line)
        if hold is not None:
            surface.noted.append((line, hold))

    # -- Docker images -------------------------------------------------------

    def docker_images(self) -> None:
        """Image tags against newer tags of their variant family, and pinned digests against their tags."""
        surface = self.surface(
            "Docker Images", ROUTINE, "image|current|latest|latest_in_line|spellings"
        )
        say("", "=== Checking for outdated Docker images ===")
        by_lookup = Results()
        self._collect_images()
        self._check_pinned_images(by_lookup)
        for deduped in lib.dedupe_image_refs(self.all_images):
            ref = deduped.strip()
            if not ref:
                continue
            fields = ref.split(":")
            self._check_image(fields[0], fields[1] if len(fields) > 1 else ref, by_lookup)
        # One row per image: a Docker Official Image and its ECR Public mirror
        # merge when their lookups agree, naming every spelling the tree uses.
        try:
            surface.results = Results(
                "".join(
                    row + "\n"
                    for row in lib.merge_image_spellings(self.all_images, by_lookup.rows())
                )
            )
        except Exception:
            self.incomplete("Could not merge the image sweep's rows by image.")
            surface.results = Results(by_lookup.text)

    def _collect_images(self) -> None:
        """The ``image:tag`` references of the workflows, manifests, examples, chart values and defaults."""
        say(f"Checking workflow files in {self.workflows_dir}...")
        if Path(self.workflows_dir).is_dir():
            image_line = r"image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+"
            self.all_images += [
                ref.replace("image: ", "", 1)
                for ref in lib.grep_matches([self.workflows_dir], image_line)
            ]
            known = re.compile(
                r"^(alpine|hadolint|koalaman|semgrep|bridgecrew|checkmarx|trufflesecurity|zricethezav|aquasec|bats|python):"
            )
            self.all_images += [
                re.sub(r"[ \t\n\v\f\r]*$", "", ref, count=1)
                for ref in lib.grep_matches(
                    [self.workflows_dir], r"[a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+"
                )
                if known.search(ref)
            ]
        image_line = r"image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+"
        for label, root in (
            ("K8s manifest images", "lambda/kubectl-applier-simple/manifests/"),
            ("example manifest images", "examples/"),
            ("local live-validation manifest images", "scripts/live_release_validation/manifests/"),
        ):
            say(f"Checking {label}...")
            self.all_images += [
                ref.replace("image: ", "", 1)
                for ref in lib.grep_matches([root], image_line)
                if "{{" not in ref
            ]
        say("Checking Helm chart value images...")
        self.chart_value_images = joined(
            lib.extract_chart_value_images("lambda/helm-installer/charts.yaml")
        )
        if self.chart_value_images:
            self.all_images += lib.herestring_lines(self.chart_value_images)
        else:
            self.incomplete("Could not parse Helm chart value images.")
        say("Checking default images (gco/stacks/default_images.json)...")
        defaults = joined(lib.extract_default_images("gco/stacks/default_images.json"))
        if defaults:
            self.all_images += lib.herestring_lines(defaults)
        else:
            self.incomplete(
                "Could not read the default images from gco/stacks/default_images.json."
            )

    def _check_pinned_images(self, by_lookup: Results) -> None:
        """Every image the tree pins by tag and digest: the digest must still be the tag's."""
        for label, constant, module in (
            (
                "AWS CLI runtime image",
                "AWS_CLI_IMAGE",
                "gco/services/inference_monitor_deployments.py",
            ),
            (
                "the endpoint TLS sidecar image",
                "ENDPOINT_TLS_PROXY_IMAGE",
                "gco/services/inference_monitor_tls.py",
            ),
        ):
            say(f"Checking {label} ({module})...")
            pinned = lib.extract_python_string_constant(constant, module)
            if _TAGGED_DIGEST_REF.fullmatch(pinned):
                self._check_pinned_digest(pinned, module, by_lookup)
            else:
                self.incomplete(f"Could not parse an immutable {constant} from {module}.")
        say(
            "Checking live-validation smoke image digests (scripts/live_release_validation/manifests)..."
        )
        smoke = sorted(
            {
                ref.removeprefix("image: ")
                for ref in lib.grep_matches(
                    ["scripts/live_release_validation/manifests/"],
                    r"image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}",
                )
            }
        )
        if not smoke:
            self.incomplete(
                "No digest-pinned smoke images found under scripts/live_release_validation/manifests/."
            )
        for ref in smoke:
            self._check_pinned_digest(ref, "live-validation smoke manifest", by_lookup)
        say("Checking the Crossplane function package digest (post-helm-crossplane.yaml)...")
        crossplane = "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml"
        packages = lib.extract_crossplane_function_packages(crossplane, "function-go-templating")
        if not packages:
            self.incomplete(
                "Could not parse the Crossplane function-go-templating package from post-helm-crossplane.yaml."
            )
        for ref in packages:
            self._check_pinned_digest(ref.strip(), crossplane, by_lookup, sweep=False)
        say("Checking the kind node image digest (integration-tests.yml)...")
        kind_node = lib.first_value(
            lib.extract_kind_pins(".github/workflows/integration-tests.yml"), "kind-node"
        )
        if lib.split_pinned_image_ref(kind_node):
            self._check_pinned_digest(
                kind_node,
                ".github/workflows/integration-tests.yml KIND_NODE_IMAGE",
                by_lookup,
                sweep=False,
            )
        say(f"Checking workflow image digests ({self.workflows_dir})...")
        workflow_refs = sorted(
            {
                ref
                for ref in lib.grep_matches(
                    [self.workflows_dir],
                    r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}",
                )
                if not ref.startswith("kindest/node:")
            }
        )
        for ref in workflow_refs:
            self._check_pinned_digest(ref, self.workflows_dir, by_lookup)

    def _check_pinned_digest(
        self, pinned: str, origin: str, by_lookup: Results, *, sweep: bool = True
    ) -> None:
        """A moved digest is a drift row; an unreachable registry an incomplete lookup.

        The tag joins the image sweep unless ``sweep`` is False, for a pin whose
        release drift another section reports (the Crossplane Function package,
        the kind node image), so one release is not reported twice.
        """
        parts = lib.split_pinned_image_ref(pinned)
        if parts is None:
            self.incomplete(f"Could not parse an immutable image reference from {origin}.")
            return
        repository, tag, committed = "|".join(parts).split("|")[:3]
        if sweep:
            self.all_images.append(f"{repository}:{tag}")
        published = lib.published_manifest_digest(f"{repository}:{tag}")
        if published is None:
            self.incomplete(f"Container manifest lookup failed for {repository}:{tag}.")
            return
        if committed != published:
            say(f"  - {repository}:{tag}: committed digest does not match the tag ({origin})")
            by_lookup.add(f"{repository}|{tag}@{committed}|{tag}@{published}|")

    def _check_image(self, image: str, current_tag: str, by_lookup: Results) -> None:
        """One image's tag against the newest tag of its variant family on its own registry."""
        if not lib.is_semver_tag(current_tag) or lib.is_project_image(image):
            return
        registry, repository = "|".join(lib.parse_image_registry(image)).split("|")[:2]
        raw_tags = self._list_tags(f"docker://{registry}/{repository}")
        if raw_tags is None:
            self.incomplete(f"Container registry tag lookup failed for {registry}/{repository}.")
            return
        tags = lib.herestring_lines(raw_tags)
        latest = lib.newer_same_variant_tag(current_tag, tags)
        if latest:
            # The newest tag in the pin's own major.minor line too, so a held
            # line (Python by .python-version) still shows the patch it can take.
            in_line = lib.newer_same_variant_tag(current_tag, tags, 2)
            if in_line and in_line != latest:
                say(f"  - {image}:{current_tag} -> {latest} (newest in its line: {in_line})")
            else:
                say(f"  - {image}:{current_tag} -> {latest}")
            by_lookup.add(f"{image}|{current_tag}|{latest}|{in_line}")
            return
        # Nothing newer in the family. A pin the registry stopped listing
        # (a renamed variant scheme, a withdrawn tag) deserves eyes, not silence.
        if not lib.tag_listed(current_tag, raw_tags):
            self.incomplete(
                f"Pinned tag {current_tag} is no longer listed by {registry}/{repository}."
            )

    @staticmethod
    def _list_tags(reference: str) -> str | None:
        """``skopeo list-tags ... | jq -r '.Tags[]'``: the tag list, None on failure or none."""
        listing = lib.skopeo("list-tags", reference)
        values = lib.json_values(listing.stdout) if listing.ok else None
        if values is None:
            return None
        tags: list[str] = []
        for value in values:
            try:
                found = lib.json_field(value, "Tags")
            except lib.JsonFilterError:
                return None
            if isinstance(found, dict):
                found = list(found.values())
            if not isinstance(found, list):
                return None
            tags += [lib.raw_output(tag) for tag in found]
        raw = lib.captured("\n".join(tags))
        return raw or None

    # -- Helm charts ---------------------------------------------------------

    def helm_charts(self) -> None:
        """Every charts.yaml entry against its repository's (or OCI registry's) newest version."""
        surface = self.surface("Helm Charts", ROUTINE, "chart|name|current|latest")
        say("", "=== Checking Helm chart versions ===")
        charts_file = "lambda/helm-installer/charts.yaml"
        if not Path(charts_file).is_file():
            self.incomplete(f"{charts_file} is missing.")
            return
        entries = lib.extract_helm_charts(charts_file)
        if not entries:
            self.incomplete(f"Could not parse Helm chart pins from {charts_file}.")
        for entry in entries:
            name, repo_url, chart, current = (
                _jq_or_empty(entry.get(key)) for key in ("name", "repo_url", "chart", "version")
            )
            use_oci = _jq_or_empty(entry.get("use_oci")) or "false"
            if not name or not repo_url or not chart or not current:
                self.incomplete(
                    f"Helm chart parser emitted an incomplete record from {charts_file}."
                )
                continue
            if use_oci == "true":
                reference = f"{repo_url}/{chart}"
                latest = _helm_show_chart_version(reference)
                if not latest:
                    self.incomplete(f"Helm OCI lookup failed for {repo_url}/{chart}.")
                    continue
            else:
                reference = f"{name}/{chart}"
                if not lib.helm("repo", "add", name, repo_url, "--force-update").ok:
                    self.incomplete(f"Helm repository refresh failed for {name} ({repo_url}).")
                    continue
                latest = _helm_search_version(reference)
                if not latest:
                    self.incomplete(f"Helm chart lookup failed for {name}/{chart}.")
                    continue
            self.chart_pins.append((name, chart, current, latest, reference))
            if current != latest and current.removeprefix("v") != latest.removeprefix("v"):
                say(f"  - {name} ({chart}): {current} -> {latest}")
                surface.results.add(f"{name}|{chart}|{current}|{latest}")

    # -- Deprecated packages -------------------------------------------------

    def deprecated_packages(self) -> None:
        """Pins their maintainers retired, or releases the index pulled, whether newest or not.

        Every package requirements-lock.txt pins, direct or transitive, against
        its PyPI project status (PEP 792: archived, deprecated or quarantined)
        and whether the pinned release is yanked (PEP 592); every registry
        package each owned npm graph's package-lock.json installs, against the
        deprecation message npm keeps on that version; and every charts.yaml
        chart the Helm section found a newest version of, against
        ``deprecated: true`` in that version's Chart.yaml. A quarantined or
        yanked pin makes the surface act-soon. A lookup that fails is
        recorded, never read as "not deprecated".
        """
        surface = self.surface(
            "Deprecated Packages", ROUTINE, "ecosystem|package|version|source|status|detail"
        )
        say("", "=== Checking for deprecated, archived and yanked packages ===")
        self._deprecated_python(surface)
        self._deprecated_npm(surface)
        self._deprecated_charts(surface)
        if surface.count == 0:
            say("No locked package or pinned chart is deprecated, archived or yanked.")

    @staticmethod
    def _deprecation(surface: Surface, fields: tuple[str, str, str, str, str], detail: str) -> None:
        """One finding, ``(ecosystem, package, version, source, status)`` and its detail."""
        ecosystem, package, version, source, status = fields
        detail = lib.row_text(detail)
        say(f"  - {ecosystem} {package} {version} ({source}) is {status}: {detail}")
        surface.results.add(f"{ecosystem}|{package}|{version}|{source}|{status}|{detail}")
        if status in ("quarantined", "yanked"):
            surface.urgency = ACT_SOON

    def _deprecated_python(self, surface: Surface) -> None:
        lock = "requirements-lock.txt"
        pins = lib.locked_python_pins(lock)
        if not pins:
            self.incomplete(f"Could not read the pins of {lock}.")
            return
        direct = set(lib.extract_direct_python_deps("pyproject.toml"))
        for name, version, parents in pins:
            page = self.pypi_page(name)
            status = lib.pypi_release_status(page.stdout, version) if page.ok else None
            if status is None:
                self.incomplete(f"PyPI project status lookup failed for {name}.")
                continue
            project, reason, yanked = status
            others = [parent for parent in parents if lib.pep503(parent) != "gco-cli"]
            source = (
                "pyproject.toml"
                if lib.pep503(name) in direct
                else ("via " + ", ".join(others) if others else lock)
            )
            if project != "active":
                self._deprecation(
                    surface,
                    ("PyPI", name, version, source, project),
                    reason or "no reason given",
                )
            if yanked is not None:
                self._deprecation(
                    surface,
                    ("PyPI", name, version, source, "yanked"),
                    yanked or "no reason given",
                )

    def _deprecated_npm(self, surface: Surface) -> None:
        dirs = lib.list_npm_package_dirs(".")
        if not dirs:
            self.incomplete("Could not enumerate repository-owned npm package manifests.")
            return
        answers: dict[tuple[str, str], str | None] = {}
        for package_dir in dirs:
            lockfile = Path(package_dir, "package-lock.json").as_posix()
            packages = lib.locked_npm_packages(lockfile)
            if packages is None:
                self.incomplete(f"Could not read the packages of {lockfile}.")
                continue
            for name, version, direct in packages:
                if (name, version) not in answers:
                    encoded = name.replace("/", "%2F")
                    body = lib.curl_body(f"https://registry.npmjs.org/{encoded}/{version}")
                    answers[(name, version)] = lib.npm_deprecation(body.stdout) if body.ok else None
                message = answers[(name, version)]
                if message is None:
                    self.incomplete(f"npm registry lookup failed for {name}@{version}.")
                elif message:
                    role = "direct" if direct else "transitive"
                    self._deprecation(
                        surface,
                        ("npm", name, version, f"{lockfile}, {role}", "deprecated"),
                        message,
                    )

    def _deprecated_charts(self, surface: Surface) -> None:
        for name, chart, current, latest, reference in self.chart_pins:
            shown = lib.helm("show", "chart", reference, "--version", latest)
            deprecated = lib.chart_deprecated(shown.stdout) if shown.ok else None
            if deprecated is None:
                self.incomplete(f"Helm chart metadata lookup failed for {reference} {latest}.")
            elif deprecated:
                self._deprecation(
                    surface,
                    ("Helm", chart, current, f"charts.yaml: {name}", "deprecated"),
                    f"newest version {latest} sets deprecated: true",
                )

    # -- EKS add-ons -----------------------------------------------------------

    def eks_addons(self) -> None:
        """Each pinned EKS add-on build against the newest for cdk.json's minor that every checked Region publishes (AWS credentials).

        The Regions are :data:`EKS_ADDON_REGIONS`. A newer build only some of
        them list is noted on the row (or, with no row, in the log), and a pin
        some Region does not publish is drift towards the newest build they
        all list, because CreateAddon fails in that Region.
        """
        surface = self.surface("EKS Add-ons", ROUTINE, "addon|current|latest|note")
        say("", "=== Checking EKS add-on versions ===")
        k8s_version = lib.extract_k8s_version("")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs eks:DescribeAddonVersions). Configure OIDC to enable.",
            )
            return
        addons = joined(lib.extract_eks_addons("gco/stacks/regional_stack.py"))
        if not addons:
            self.skip(surface, "Could not read EKS add-on pins from gco/stacks/regional_stack.py.")
            return
        for name, current in (lib.read_fields(line, 2) for line in lib.herestring_lines(addons)):
            if not name:
                continue
            builds, failed = addon_builds(name, k8s_version)
            if builds is None:
                self.skip(
                    surface,
                    f"EKS add-on lookup failed or returned an invalid version for {name} in {failed}.",
                )
                break
            drift = builds.drift(current)
            if drift is None:
                if builds.note():
                    say(f"  {name}: {current} stays; {builds.note()}")
                continue
            latest, note = drift
            say(f"  - {name}: {current} -> {latest}" + (f" ({note})" if note else ""))
            surface.results.add(f"{name}|{current}|{latest}|{note}")

    # -- EKS Kubernetes version ----------------------------------------------

    def eks_kubernetes(self) -> None:
        """cdk.json's minor against EKS standard support, the per-minor kube-proxy pins, and HyperPod's minor.

        A newer minor is reported with the date standard support ends for
        the pinned one. kube-proxy is pinned per minor
        (``EKS_ADDON_KUBE_PROXY_BY_MINOR``): the add-on check covers cdk.json's
        minor, this covers every other pinned one, which is where the minor a
        HyperPod Region runs lives. SageMaker HyperPod publishes its node AMI
        per minor weeks after EKS ships it; while its newest minor trails
        cdk.json's, that minor needs a kube-proxy pin and the single vpc-cni
        and coredns pins must be published for it. IAM:
        ``eks:DescribeClusterVersions``, ``eks:DescribeAddonVersions``,
        ``ssm:GetParametersByPath``.
        """
        surface = self.surface(
            "EKS Kubernetes Version", ACT_SOON, "pin|current|latest|standard_support_ends|note"
        )
        say("", "=== Checking EKS Kubernetes version ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs eks:DescribeClusterVersions). Configure OIDC to enable.",
            )
            return
        # --version-status STANDARD_SUPPORT must be the only selector: the API
        # refuses it beside --include-all, which is how this check once broke.
        # stderr goes into the skip reason, so the next API change is diagnosable.
        lookup = lib.run_tool(
            [
                "aws",
                "eks",
                "describe-cluster-versions",
                "--version-status",
                "STANDARD_SUPPORT",
                "--output",
                "json",
            ]
        )
        versions_json = lib.captured(lookup.stdout) if lookup.ok else ""
        if not versions_json:
            first_error = lib.captured(
                lib.text_lines(lookup.stderr)[0] if lookup.stderr else ""
            ).replace("\r", "")
            if first_error:
                self.skip(surface, f"EKS Kubernetes version lookup failed: {first_error}")
            else:
                self.skip(surface, "EKS Kubernetes version lookup returned an empty response.")
            return
        latest = _newest_cluster_version(versions_json)
        if not latest:
            self.skip(
                surface,
                "EKS Kubernetes version response contained no parseable standard-support versions.",
            )
            return
        current = lib.extract_k8s_version("cdk.json")
        if current != latest and lib.compare_semver(current, latest) == "newer":
            ends = _support_end_of(versions_json, current) or "unknown"
            say(f"  - kubernetes_version: {current} -> {latest} (std support ends {ends})")
            surface.results.add(f"kubernetes_version|{current}|{latest}|{ends}")
        kube_proxy_pins = joined(lib.extract_kube_proxy_pins("gco/stacks/constants.py"))
        self._kube_proxy_rows(surface, versions_json, current, kube_proxy_pins)
        self._hyperpod_minor(surface, versions_json, current, kube_proxy_pins)

    def _kube_proxy_rows(
        self, surface: Surface, versions_json: str, current: str, kube_proxy_pins: str
    ) -> None:
        """Every pinned minor but cdk.json's: retire one outside standard support, else compare its build."""
        standard = lib.herestring_lines(joined(lib.eks_standard_support_minors(versions_json)))
        for minor, build in (
            lib.read_fields(line, 2) for line in lib.herestring_lines(kube_proxy_pins)
        ):
            if not minor or minor == current:
                continue
            if minor not in standard:
                say(
                    f"  - kube-proxy@{minor}: {build} is pinned for a minor outside EKS standard support; retire the entry"
                )
                surface.results.add(
                    f"kube-proxy@{minor}|{build}|retire (EKS {minor} is out of standard support)|ended"
                )
                continue
            builds, failed = addon_builds("kube-proxy", minor)
            if builds is None:
                self.incomplete(
                    f"kube-proxy add-on lookup for EKS {minor} in {failed} failed or returned an invalid version."
                )
                continue
            drift = builds.drift(build)
            if drift is None:
                continue
            latest, note = drift
            say(f"  - kube-proxy@{minor}: {build} -> {latest}" + (f" ({note})" if note else ""))
            surface.results.add(
                f"kube-proxy@{minor}|{build}|{latest}|{lib.eks_minor_support_end(versions_json, minor)}|{note}"
            )

    def _hyperpod_minor(
        self, surface: Surface, versions_json: str, current: str, kube_proxy_pins: str
    ) -> None:
        """The minor a HyperPod Region runs: the newest node AMI, capped by what CreateCluster accepts.

        The AMI tree can list a minor before CreateCluster accepts it (it
        carried eks-1.37 while CreateCluster refused 1.37), and no API lists
        the minors CreateCluster accepts, so the HyperPod preflight caps the
        minor at ``HYPERPOD_CREATE_CLUSTER_NEWEST_K8S`` and so does this.
        """
        newest = lib.newest_hyperpod_eks_minor("us-east-1") or ""
        self.hyperpod_ami_newest_k8s = newest
        if newest:
            cap = lib.extract_python_string_constant(
                "HYPERPOD_CREATE_CLUSTER_NEWEST_K8S", "cli/hyperpod_preflight.py"
            )
            if not re.fullmatch(r"[0-9]+\.[0-9]+", cap):
                self.incomplete(
                    "Could not read HYPERPOD_CREATE_CLUSTER_NEWEST_K8S from cli/hyperpod_preflight.py."
                )
            elif lib.compare_semver(cap, newest) == "newer":
                newest = cap
        self.hyperpod_newest_k8s = newest
        if not newest:
            self.incomplete(
                "HyperPod node AMI lookup failed (ssm get-parameters-by-path /aws/service/sagemaker-hyperpod/ami/x86_64)."
            )
            return
        if lib.compare_semver(current, newest) != "older":
            return
        pinned = re.compile("^" + newest + r"\|")
        if not any(pinned.search(line) for line in lib.herestring_lines(kube_proxy_pins)):
            builds, _ = addon_builds("kube-proxy", newest)
            build = (builds.common if builds else "") or "unknown"
            note = builds.note() if builds else ""
            say(
                f"  - kube-proxy@{newest}: no pin for the newest minor HyperPod supports; add {build} to EKS_ADDON_KUBE_PROXY_BY_MINOR"
            )
            surface.results.add(
                f"kube-proxy@{newest}|missing (the newest minor HyperPod supports)|{build}|"
                f"{lib.eks_minor_support_end(versions_json, newest)}|{note}"
            )
        self._mixed_compute_rows(surface, versions_json, newest)

    def _mixed_compute_rows(self, surface: Surface, versions_json: str, minor: str) -> None:
        """vpc-cni and coredns: single pins EKS must also publish for the minor HyperPod runs.

        EKS publishes add-on builds per minor and not every build for every
        minor, so a build cdk.json's minor offers and HyperPod's does not
        fails CreateAddon mid-deploy. Availability only: the pins' drift is
        the add-on check's.
        """
        addons = joined(lib.extract_eks_addons("gco/stacks/regional_stack.py"))
        for addon, pin in (lib.read_fields(line, 2) for line in lib.herestring_lines(addons)):
            if addon not in ("vpc-cni", "coredns"):
                continue
            builds, failed = addon_builds(addon, minor)
            if builds is None:
                self.incomplete(
                    f"{addon} add-on lookup for EKS {minor} (the newest minor HyperPod supports) in {failed} failed or returned no versions."
                )
                continue
            lacking = builds.lacking(pin)
            if not lacking:
                continue
            where = regions_text(lacking)
            newest = builds.common or "none"
            say(
                f"  - {addon}@{minor}: {pin} is not published for EKS {minor}, the newest minor HyperPod supports, in {where};"
                f" the newest build every checked Region publishes for that minor is {newest}"
            )
            surface.results.add(
                f"{addon}@{minor}|{pin}|not published for EKS {minor} (the newest minor HyperPod supports) in {where}; "
                f"the newest build every checked Region publishes for it is {newest}|"
                f"{lib.eks_minor_support_end(versions_json, minor)}|{builds.note()}"
            )

    # -- Aurora, Valkey, Region coordinates, EMR -----------------------------

    def aurora(self) -> None:
        """``AURORA_POSTGRES_VERSION`` against the newest minor of its major line the toolchain accepts (AWS credentials).

        RDS can list a minor before cfn-lint at ``CFN_LINT_VERSION`` (E3690,
        which ``unit:cdk:partitions`` runs) and the template validation of the
        locked aws-cdk-lib (``CloudFormation-Validate::E9006``) accept it, and
        proposing it then fails CI. So the row offers the newest minor all
        three accept, and a newer one only RDS lists is held by the toolchain:
        reported in the held table with what blocks it, never as drift. A
        toolchain list that cannot be read is an incomplete lookup, and the
        row then says it was not checked.
        """
        surface = self.surface("Aurora PostgreSQL Engine", ROUTINE, "engine|current|latest|action")
        say("", "=== Checking Aurora PostgreSQL engine versions ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs rds:DescribeDBEngineVersions). Configure OIDC to enable.",
            )
            return
        versions = joined(lib.extract_aurora_versions("gco/stacks/regional_stack.py"))
        if not versions:
            self.skip(
                surface, "Could not read AURORA_POSTGRES_VERSION from gco/stacks/constants.py."
            )
            return
        # extract_aurora_versions returns one validated X.Y[.Z] version.
        for current in (line.strip() for line in lib.herestring_lines(versions)):
            major = current.split(".")[0]
            listed = lib.run_tool(
                [
                    "aws", "rds", "describe-db-engine-versions",
                    "--engine", "aurora-postgresql",
                    "--query", f"DBEngineVersions[?starts_with(EngineVersion, '{major}.')].EngineVersion",
                    "--output", "text",
                ]
            )  # fmt: skip
            offered = lib.text_lines(listed.stdout.replace("\t", "\n")) if listed.ok else []
            latest = lib.newest_by_version(offered)
            if not re.fullmatch(r"[0-9]+\.[0-9]+(\.[0-9]+)?", latest):
                self.skip(
                    surface,
                    f"Aurora PostgreSQL engine lookup failed or returned an invalid version for major {major}.",
                )
                break
            if current == latest:
                continue
            if lib.compare_semver(current, latest) != "newer":
                say(f"  - aurora-postgresql: {current} -> {latest} (RDS no longer lists the pin)")
                surface.results.add(
                    f"aurora-postgresql|{current}|{latest}|RDS no longer lists the pin; "
                    f"{latest} is the newest {major}.x minor it lists"
                )
                continue
            newer = [
                version
                for version in lib.sort_v(offered)
                if re.fullmatch(r"[0-9]+\.[0-9]+(\.[0-9]+)?", version)
                and lib.compare_semver(current, version) == "newer"
            ]
            self._aurora_toolchain(surface, current, newer)

    def _aurora_toolchain(self, surface: Surface, current: str, newer: list[str]) -> None:
        """The newest of ``newer`` (ascending) both linters accept, as drift; a newer one only RDS lists, as held."""
        pin = self._env_pin("CFN_LINT_VERSION")
        cfn = lib.cfn_lint_engine_versions(pin) if pin else None
        if cfn is None:
            self.incomplete(
                f"Could not read the Aurora PostgreSQL engine versions cfn-lint {pin or '(CFN_LINT_VERSION)'}"
                f" accepts ({lib.CFN_LINT_ENGINE_VERSIONS})."
            )
        cdk_lib, cdk = self._cdk_lib_engine_versions()
        newest = newer[-1]
        if cfn is None or cdk is None:
            say(f"  - aurora-postgresql: {current} -> {newest} (not checked against the toolchain)")
            surface.results.add(
                f"aurora-postgresql|{current}|{newest}|not checked against cfn-lint and aws-cdk-lib:"
                " a list could not be read (see the incomplete lookups)"
            )
            return
        accepted = [version for version in newer if version in cfn and version in cdk]
        if accepted:
            say(f"  - aurora-postgresql: {current} -> {accepted[-1]}")
            surface.results.add(
                f"aurora-postgresql|{current}|{accepted[-1]}|cfn-lint {pin} and aws-cdk-lib {cdk_lib} accept it"
            )
        if newest in cfn and newest in cdk:
            return
        blockers: list[str] = []
        clears: list[str] = []
        if newest not in cfn:
            first = self._first_cfn_lint_listing(pin, newest)
            blocker = f"cfn-lint {pin} (CFN_LINT_VERSION) does not list {newest}"
            if first:
                blocker += f"; {first} is the first cfn-lint release that does"
                clears.append(f"move CFN_LINT_VERSION to {first.removeprefix('v')} with the bump")
            elif first == "":
                blocker += "; no cfn-lint release lists it yet"
                clears.append("move CFN_LINT_VERSION to the first cfn-lint release that lists it")
            blockers.append(blocker)
        if newest not in cdk:
            blockers.append(
                f"aws-cdk-lib {cdk_lib}, the locked release, rejects it at synth (CloudFormation-Validate::E9006)"
            )
            clears.append("take the first aws-cdk-lib release whose template validation lists it")
        reason = "; ".join(blockers) + "."
        hold = lib.Hold(
            "Aurora PostgreSQL Engine",
            "aurora-postgresql",
            newest,
            reason,
            "Take it once cfn-lint at CFN_LINT_VERSION and the locked aws-cdk-lib both list it"
            + (f": {'; '.join(clears)}." if clears else "."),
            source="toolchain",
        )
        say(
            f"  Aurora PostgreSQL Engine: aurora-postgresql {newest} is held by the toolchain: {reason}"
        )
        surface.held.append(
            (f"aurora-postgresql|{current}|{newest}|held by the toolchain: {reason}", hold)
        )

    def _first_cfn_lint_listing(self, pin: str, version: str) -> str | None:
        """The oldest of cfn-lint's newest releases past ``pin`` that lists ``version``.

        "" when none of them does, None when a lookup failed (recorded).
        """
        tags = lib.cfn_lint_release_tags()
        if tags is None:
            self.incomplete(
                f"cfn-lint release list lookup failed ({lib.CFN_LINT_REPOSITORY}){lib.github_api_failure_hint()}."
            )
            return None
        for tag in reversed(tags):
            if lib.compare_semver(pin, tag) != "newer":
                continue
            listed = lib.cfn_lint_engine_versions(tag)
            if listed is None:
                self.incomplete(
                    f"Could not read the Aurora PostgreSQL engine versions cfn-lint {tag} accepts"
                    f" ({lib.CFN_LINT_ENGINE_VERSIONS})."
                )
                return None
            if version in listed:
                return tag
        return ""

    def _cdk_lib_engine_versions(self) -> tuple[str, list[str] | None]:
        """The aws-cdk-lib ``python3`` has, and the engine versions its template validation accepts (None: unread).

        The scan installed the project's pins first, so that is the locked
        release; when requirements-lock.txt pins another one (a stale
        environment), the read would answer for the wrong release, so it is
        recorded as incomplete instead.
        """
        installed = lib.installed_aws_cdk_lib()
        if installed is None:
            self.incomplete(
                "aws-cdk-lib is not installed for python3, so the engine versions its template validation accepts cannot be read."
            )
            return "", None
        version, tarball = installed
        locked = next(
            (
                pin
                for name, pin, _ in lib.locked_python_pins("requirements-lock.txt")
                if lib.pep503(name) == "aws-cdk-lib"
            ),
            version,
        )
        if locked != version:
            self.incomplete(
                f"python3 has aws-cdk-lib {version}, but requirements-lock.txt pins {locked}, so its template"
                " validation's engine versions cannot be read."
            )
            return locked, None
        versions = lib.cdk_validator_engine_versions(tarball)
        if versions is None:
            self.incomplete(
                f"Could not read the Aurora PostgreSQL engine versions the template validation of aws-cdk-lib {version} accepts."
            )
        return version, versions

    def valkey(self) -> None:
        """``VALKEY_MAJOR_ENGINE_VERSION`` against the newest Valkey major ElastiCache offers.

        A serverless cache applies minor releases itself, so only a newer
        major is drift. IAM: ``elasticache:DescribeCacheEngineVersions``.
        """
        surface = self.surface("ElastiCache Valkey Engine", ROUTINE, "engine|current|latest")
        say("", "=== Checking ElastiCache Valkey engine version ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs elasticache:DescribeCacheEngineVersions). Configure OIDC to enable.",
            )
            return
        current = lib.extract_valkey_major_version("gco/stacks/constants.py")
        if not current:
            self.skip(
                surface, "Could not read VALKEY_MAJOR_ENGINE_VERSION from gco/stacks/constants.py."
            )
            return
        listed = lib.run_tool(
            [
                "aws", "elasticache", "describe-cache-engine-versions",
                "--engine", "valkey",
                "--query", "CacheEngineVersions[].EngineVersion",
                "--output", "text",
            ]
        )  # fmt: skip
        latest = lib.newest_valkey_major(listed.stdout) if listed.ok else ""
        if not latest:
            self.skip(
                surface, "ElastiCache Valkey engine lookup failed or returned no valid version."
            )
        elif int(latest) > int(current):
            say(f"  - valkey: {current} -> {latest}")
            surface.results.add(f"valkey|{current}|{latest}")

    def region_coordinates(self) -> None:
        """The dashboard's ``REGION_COORDINATES`` against the public Region list, both ways.

        A public Region without coordinates is left off the Fleet map (the
        finding carries AWS's long name and ISO geolocation, so the metro is
        not guesswork); an entry the public list lacks is a typo or a Region
        that is gone. IAM: ``ssm:GetParametersByPath``.
        """
        surface = self.surface(
            "Dashboard Region Coordinates", ROUTINE, "region|where|finding|action"
        )
        say("", "=== Checking dashboard Region coordinates against the public Region list ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs ssm:GetParametersByPath on /aws/service/global-infrastructure/regions). Configure OIDC to enable.",
            )
            return
        pinned = lib.extract_region_coordinate_codes("cli/dashboard/regions.py")
        if not pinned:
            self.skip(surface, "Could not read REGION_COORDINATES from cli/dashboard/regions.py.")
            return
        public = lib.list_aws_region_codes("us-east-1")
        if not public:
            self.skip(
                surface,
                "Public Region list lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/global-infrastructure/regions).",
            )
            return
        for code in (code for code in public if code not in pinned):
            details = lib.aws_region_details(code, "us-east-1") or ""
            name, country, subdivision = lib.read_fields(details, 3)
            where = name or "unknown"
            if country:
                where = f"{where} ({country}{', ' + subdivision if subdivision else ''})"
            say(f"  - {code}: public Region without coordinates on the dashboard map — {where}")
            surface.results.add(
                f"{code}|{where}|missing from REGION_COORDINATES|add the metro's (latitude, longitude) to REGION_COORDINATES in cli/dashboard/regions.py"
            )
        for code in (code for code in pinned if code not in public):
            say(f"  - {code}: in REGION_COORDINATES but not in the public Region list")
            surface.results.add(
                f"{code}|not a public Region|not in /aws/service/global-infrastructure/regions|check the code for a typo; remove the entry if the Region is gone"
            )

    def emr(self) -> None:
        """``EMR_SERVERLESS_RELEASE_LABEL`` against the newest GA label of its major, then of any major.

        Both label families count (``emr-N.x.y`` and the "AWS runtime for
        Apache Spark" ``emr-spark-N.x.y``, listed on the last page): both are
        valid for the ``type: SPARK`` application GCO creates. A newer major
        is reported as "new major available". IAM:
        ``elasticmapreduce:ListReleaseLabels`` (the classic ``aws emr`` CLI
        shares the release-label namespace with EMR Serverless).
        """
        surface = self.surface("EMR Serverless", ROUTINE, "release|current|latest")
        say("", "=== Checking EMR Serverless release labels ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs elasticmapreduce:ListReleaseLabels). Configure OIDC to enable.",
            )
            return
        pins = joined(lib.extract_emr_versions("gco/stacks/constants.py"))
        if not pins:
            self.skip(
                surface,
                "Could not read the EMR Serverless release-label pin from gco/stacks/constants.py.",
            )
            return
        for current in (line.strip() for line in lib.herestring_lines(pins)):
            if not current:
                continue
            version = lib.emr_label_version(current)
            labels = joined(lib.list_emr_release_labels("us-east-1") or [])
            if not labels:
                self.skip(surface, "EMR release-label lookup failed or returned an empty response.")
                break
            lines = lib.herestring_lines(labels)
            latest = lib.newest_emr_label(lines, version.split(".", 1)[0])
            latest_any = lib.newest_emr_label(lines)
            if not latest_any:
                self.skip(
                    surface, "EMR release-label response contained no parseable stable releases."
                )
                break
            if (
                latest
                and current != latest
                and lib.compare_semver(version, lib.emr_label_version(latest)) == "newer"
            ):
                say(f"  - emr-serverless: {current} -> {latest}")
                surface.results.add(f"emr-serverless|{current}|{latest}")
            elif (
                current != latest_any
                and lib.compare_semver(version, lib.emr_label_version(latest_any)) == "newer"
            ):
                say(f"  - emr-serverless: {current} -> {latest_any} (new major available)")
                surface.results.add(f"emr-serverless|{current}|{latest_any}")

    # -- Bedrock defaults ------------------------------------------------------

    def bedrock_models(self) -> None:
        """Each Bedrock model default in cdk.json: its family's newest release and its lifecycle.

        The generation keys compare against system-defined inference
        profiles, the embedding keys against EMBEDDING foundation models. A
        different tier or provider is never suggested. Each default's
        foundation model (an inference profile's base model) is also read
        for its lifecycle: one Bedrock lists as LEGACY, or no longer serves,
        is an act-soon row with its dates. IAM: ``bedrock:ListInferenceProfiles``,
        ``bedrock:ListFoundationModels``, ``bedrock:GetFoundationModel``.
        """
        surface = self.surface(
            "Bedrock Default Model", ROUTINE, "key|current|latest|lifecycle|action"
        )
        say("", "=== Checking Bedrock default model ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs bedrock:ListInferenceProfiles). Configure OIDC to enable.",
            )
            return
        for leaf in lib.BEDROCK_MODEL_KEYS:
            current = lib.extract_default_bedrock_model("cdk.json", leaf)
            if not current:
                self.skip(surface, f"Could not read context.bedrock.{leaf} from cdk.json.")
                continue
            lookup = (
                lib.get_latest_bedrock_embedding_model
                if leaf == "embedding_model_id"
                else lib.get_latest_bedrock_model
            )
            self._bedrock_row(surface, f"bedrock.{leaf}", f"bedrock {leaf}", current, lookup)
        # The vector store's own embedding model is optional (the block ships
        # with defaults), so its absence is no skip.
        vector_store = lib.extract_default_bedrock_model(
            "cdk.json", "embedding_model_id", "vector_store"
        )
        if vector_store:
            self._bedrock_row(
                surface,
                "vector_store.embedding_model_id",
                "vector_store embedding_model_id",
                vector_store,
                lib.get_latest_bedrock_embedding_model,
            )

    def _bedrock_row(
        self,
        surface: Surface,
        key: str,
        label: str,
        current: str,
        lookup: Callable[[str, str], str],
    ) -> None:
        latest = lookup(current, "us-east-1")
        if not latest:
            self.skip(
                surface,
                f"Bedrock model lookup failed or returned no active release in the model family of context.{key}.",
            )
        elif current != latest and lib.compare_bedrock_model(current, latest) == "newer":
            say(f"  - {label}: {current} -> {latest}")
            surface.results.add(f"context.{key}|{current}|{latest}||")
        self._bedrock_lifecycle(surface, key, label, current)

    def _bedrock_lifecycle(self, surface: Surface, key: str, label: str, current: str) -> None:
        """A default whose foundation model Bedrock lists as LEGACY, or no longer serves: act soon.

        Read once per foundation model, which several defaults can share.
        """
        base = lib.bedrock_base_model_id(current)
        if base not in self.bedrock_lifecycles:
            self.bedrock_lifecycles[base] = lib.get_bedrock_model_lifecycle(base, "us-east-1")
        lifecycle = self.bedrock_lifecycles[base]
        if lifecycle is None:
            self.incomplete(f"Bedrock model lifecycle lookup failed for {base} (context.{key}).")
        elif lifecycle.status != "ACTIVE":
            state, action = self.lifecycle_cells(lifecycle)
            say(f"  - {label}: {current} is {state}")
            surface.results.add(f"context.{key}|{current}||{state}|{action}")
            surface.urgency = ACT_SOON

    @staticmethod
    def lifecycle_cells(lifecycle: lib.ModelLifecycle) -> tuple[str, str]:
        """The Lifecycle and Action cells of a model Bedrock no longer lists as ACTIVE."""
        if lifecycle.status == "END_OF_LIFE":
            return (
                "end of life: Bedrock no longer serves it",
                "move the default to an ACTIVE model now",
            )
        since = f" since {lifecycle.legacy}" if lifecycle.legacy else ""
        later = [
            f"{what} {date}"
            for what, date in (
                ("public extended access, at higher prices, from", lifecycle.extended_access),
                ("end of life", lifecycle.end_of_life),
            )
            if date
        ]
        state = lifecycle.status + since + "".join(f"; {part}" for part in later)
        state += "" if since or later else " (Bedrock gives no dates)"
        before = f" before {lifecycle.end_of_life}" if lifecycle.end_of_life else ""
        return state, f"move the default to an ACTIVE model{before}"

    # -- AWS PCS ---------------------------------------------------------------

    def pcs_slurm_versions(self) -> None:
        """The Slurm versions PCS clusters may be created with, against the PCS User Guide.

        A version the guide supports that the tuple lacks is a candidate to
        add (unless its EOL is within the warning window: adding it costs a
        live validation for a version PCS is about to stop creating clusters
        with); a listed version the guide no longer supports is to remove;
        and the default within the window of its EOL is to move.
        """
        surface = self.surface("PCS Slurm Versions", ACT_SOON, "pin|current|upstream|action")
        say("", "=== Checking PCS Slurm versions ===")
        supported = lib.extract_python_literal_constant(
            "PCS_SUPPORTED_SLURM_VERSIONS", "gco/pcs_config.py"
        )
        default = lib.extract_python_literal_constant(
            "PCS_DEFAULTS", "gco/pcs_config.py", "managed.slurm_version"
        )
        api_version = lib.extract_python_string_constant("SLURM_API_VERSION", "gco/slurm_config.py")
        api_version = api_version or "the SLURM_API_VERSION in gco/slurm_config.py"
        if not supported or not default:
            self.skip(
                surface,
                "Could not read PCS_SUPPORTED_SLURM_VERSIONS and the managed slurm_version default from gco/pcs_config.py.",
            )
            return
        upstream = joined(lib.fetch_pcs_slurm_versions())
        if not upstream:
            self.skip(
                surface,
                "Could not read the supported Slurm versions from the AWS PCS User Guide (network, or the page layout changed).",
            )
            return
        listed = supported.replace(",", ", ")
        newest_listed = lib.newest_by_version(lib.text_lines(supported.replace(",", "\n") + "\n"))
        _, window = self.slurm_eol_window
        window_text = self.slurm_eol_window[0]
        for version, status, eol in (
            lib.read_fields(line, 3) for line in lib.herestring_lines(upstream)
        ):
            if status != "supported" or f",{version}," in f",{supported},":
                continue
            if eol:
                days_left = days_between(eol, until=True)
                if days_left is not None and at_most(days_left, window):
                    say(
                        f"  PCS_SUPPORTED_SLURM_VERSIONS: {version} is supported upstream but not suggested: "
                        f"EOL {eol} ({days_left} days, within {window_text})"
                    )
                    continue
            say(
                f"  - PCS_SUPPORTED_SLURM_VERSIONS: {version} is supported upstream (EOL {eol or 'unannounced'}) but not listed"
            )
            surface.results.add(
                f"PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py)|{listed}|{version} supported "
                f"(EOL {eol or 'unannounced'})|add it once a cluster on it is confirmed to serve slurmrestd OpenAPI {api_version}"
            )
        for version in supported.replace(",", " ").split():
            self._listed_slurm_version(surface, version, default, upstream, newest_listed, window)

    def _listed_slurm_version(
        self,
        surface: Surface,
        version: str,
        default: str,
        upstream: str,
        newest_listed: str,
        window: int | None,
    ) -> None:
        """One listed version: retired upstream, or the default nearing its EOL."""
        row = ""
        try:
            pattern = re.compile("^" + version.replace(".", r"\.") + r"\|")
            row = next(
                (line for line in lib.herestring_lines(upstream) if pattern.search(line)), ""
            )
        except re.error:
            row = ""
        status = lib.cut_field(row, 2)
        eol = lib.cut_field(row, 3)
        if status != "supported":
            say(
                f"  - PCS_SUPPORTED_SLURM_VERSIONS: {version} is no longer supported upstream (EOL {eol or 'unlisted'})"
            )
            action = "remove it"
            if version == default:
                action = f"remove it and move the default to {newest_listed}"
            surface.results.add(
                f"PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py)|{version}|unsupported upstream (EOL {eol or 'unlisted'})|{action}"
            )
        elif version == default and eol:
            days_left = days_between(eol, until=True)
            if days_left is not None and at_most(days_left, window):
                say(
                    f"  - pcs.managed.slurm_version default {version}: EOL {eol} ({days_left} days)"
                )
                surface.results.add(
                    f"pcs.managed.slurm_version default (gco/pcs_config.py)|{version}|EOL {eol} ({days_left} days)|move the default to {newest_listed}"
                )

    def pcs_assets(self) -> None:
        """The PCS node lifecycle script pins and AMI families against what AWS publishes.

        AWS publishes new immutable ``-vX.Y.Z`` scripts beside the old ones in
        the public ``aws-pcs-repo-<region>`` bucket and moves only the
        ``-v1-latest`` aliases, so a pinned node never changes behaviour, and
        never picks up a fix either: a newer patch is a routine bump, a newer
        major "new major available". A newer release of the DLAMI base or the
        sample AMI's OS line keeps resolving the old family until AWS stops
        publishing it. IAM: ``s3:ListBucket`` on ``arn:aws:s3:::aws-pcs-repo-*``,
        ``ssm:GetParametersByPath``, ``ec2:DescribeImages``; us-east-1, like
        every Region's identical catalog.
        """
        surface = self.surface("PCS Lifecycle Scripts and AMIs", ROUTINE, "pin|current|latest")
        say("", "=== Checking PCS lifecycle scripts and AMI families ===")
        if not self.aws_credentials():
            self.skip(
                surface,
                "No AWS credentials available (scan needs s3:ListBucket on aws-pcs-repo-*, ssm:GetParametersByPath and ec2:DescribeImages). Configure OIDC to enable.",
            )
            return
        stack = "gco/stacks/pcs_cluster.py"
        lookup = "lambda/pcs-lookup/handler.py"
        prefix = lib.extract_python_string_constant("PCS_LIFECYCLE_SCRIPTS_PREFIX", stack)
        pins = ""
        for name in ("PCS_MOUNT_EFS_SCRIPT", "PCS_MOUNT_FSX_SCRIPT", "PCS_CLOUDWATCH_LOGS_SCRIPT"):
            value = lib.extract_python_string_constant(name, stack)
            if value:
                pins += f"{name}|{value}\n"
        dlami = lib.pcs_dlami_family(
            lib.extract_python_string_constant("DLAMI_SSM_PARAMETER", lookup)
        )
        sample = lib.pcs_sample_ami_family(
            lib.extract_python_string_constant("SAMPLE_NAME_PATTERN", lookup)
        )
        if not prefix or not pins:
            self.skip(surface, f"Could not read the PCS lifecycle script pins from {stack}.")
            return
        if not dlami or not sample:
            self.skip(surface, f"Could not read the PCS AMI name patterns from {lookup}.")
            return
        scripts = joined(lib.list_pcs_lifecycle_scripts("us-east-1", prefix) or [])
        if not scripts:
            self.skip(
                surface,
                f"PCS lifecycle script listing failed or returned no objects (s3://aws-pcs-repo-us-east-1/{prefix}/).",
            )
            return
        names = lib.herestring_lines(scripts)
        for name, value in (lib.read_fields(line, 2) for line in lib.herestring_lines(pins)):
            if name and not self._lifecycle_script_row(surface, name, value, names, prefix):
                return
        dlami_families = joined(lib.list_pcs_dlami_families("us-east-1") or [])
        sample_families = joined(lib.list_pcs_sample_ami_families("us-east-1") or [])
        if not dlami_families or not sample_families:
            self.skip(
                surface,
                "PCS AMI family lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/pcs/ami, ec2 describe-images aws-pcs-sample_ami-*).",
            )
            return
        newer = lib.newest_pcs_ami_family(dlami, lib.herestring_lines(dlami_families))
        if newer:
            say(f"  - DLAMI_SSM_PARAMETER: {dlami} -> {newer} (newer PCS-ready DLAMI base)")
            surface.results.add(
                f"DLAMI_SSM_PARAMETER ({lookup})|{dlami}|{newer} (newer PCS-ready DLAMI base)"
            )
        newer = lib.newest_pcs_ami_family(sample, lib.herestring_lines(sample_families))
        if newer:
            say(f"  - SAMPLE_NAME_PATTERN: {sample} -> {newer} (newer sample AMI base)")
            surface.results.add(
                f"SAMPLE_NAME_PATTERN ({lookup})|{sample}|{newer} (newer sample AMI base)"
            )

    def _lifecycle_script_row(
        self, surface: Surface, name: str, value: str, listed: list[str], prefix: str
    ) -> bool:
        """One script pin against the bucket; False when the section has to stop (skipped)."""
        parts = lib.pcs_lifecycle_script_parts(value)
        if parts is None:
            self.skip(
                surface,
                f"{name} ({value}) is not an immutable <name>-vX.Y.Z.sh lifecycle script pin.",
            )
            return False
        base, version = parts
        latest = lib.newest_pcs_lifecycle_script(listed, base, version.split(".", 1)[0])
        latest_any = lib.newest_pcs_lifecycle_script(listed, base)
        if not latest_any:
            self.skip(
                surface,
                f"The listing of s3://aws-pcs-repo-us-east-1/{prefix}/ carries no immutable {base} script.",
            )
            return False
        if latest and latest != value and lib.compare_semver(version, _after_v(latest)) == "newer":
            say(f"  - {name}: {value} -> {latest}")
            surface.results.add(f"{name} (gco/stacks/pcs_cluster.py)|{value}|{latest}")
        elif latest_any != value and lib.compare_semver(version, _after_v(latest_any)) == "newer":
            say(f"  - {name}: {value} -> {latest_any} (new major available)")
            surface.results.add(
                f"{name} (gco/stacks/pcs_cluster.py)|{value}|{latest_any} (new major available)"
            )
        return True

    # -- HyperPod health-monitoring agent --------------------------------------

    def hyperpod_agent(self) -> None:
        """GCO's copy of the HyperPod team's health-monitoring agent chart against upstream.

        The copy's DaemonSets select HyperPod nodes by GCO's ``gco.aws/accelerator``
        label, which each instance group gets from its type's family in the
        accelerator catalog, instead of copying upstream's instance-type lists.
        So every type upstream's NVIDIA and Neuron DaemonSets list must have its
        family in the catalog with the same accelerator: a type whose family is
        missing runs the agent for nodes without accelerators, without its GPU or
        Neuron checks. Also compared: the DaemonSets, the agent image tag, and
        the Regions the image is published in. Public raw files: no AWS
        credentials, no GitHub API quota.
        """
        surface = self.surface(
            "HyperPod Health Monitoring Agent", ROUTINE, "pin|current|upstream|action"
        )
        say("", "=== Checking HyperPod health-monitoring agent ===")
        manifest = (
            "lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml"
        )
        config = "gco/hyperpod_config.py"
        catalog = "gco/config/accelerator_catalog.json"
        daemonsets = lib.extract_hma_daemonsets(manifest)
        families = lib.extract_hma_catalog_families(catalog)
        tag = lib.extract_python_string_constant("HEALTH_MONITORING_AGENT_TAG", config)
        regions = joined(lib.extract_hma_region_accounts(config))
        if not daemonsets:
            self.skip(surface, f"Could not read the agent DaemonSets from {manifest}.")
            return
        if not families:
            self.skip(surface, f"Could not read the accelerator families from {catalog}.")
            return
        if not tag or not regions:
            self.skip(
                surface,
                f"Could not read HEALTH_MONITORING_AGENT_TAG and HEALTH_MONITORING_AGENT_ACCOUNTS from {config}.",
            )
            return
        files: list[str] = []
        for name in ("template", "values", "helpers", "readme"):
            text = lib.fetch_hma_upstream_file(name)
            if text is None:
                self.skip(
                    surface,
                    "HyperPod chart lookup failed (aws/sagemaker-hyperpod-cli helm_chart on raw.githubusercontent.com).",
                )
                return
            files.append(text)
        template, chart_values, helpers, readme = files
        upstream_types = {
            daemonset: lib.hma_instance_types(template, daemonset, chart_values)
            for daemonset in lib.HMA_ACCELERATED_DAEMONSETS
        }
        upstream_tag = lib.hma_default_tag(helpers)
        upstream_regions = joined(lib.hma_readme_regions(readme))
        if not (all(upstream_types.values()) and upstream_tag and upstream_regions):
            self.skip(
                surface,
                "The HyperPod chart answered without its instance-type lists, default image tag or Region list (the chart layout changed).",
            )
            return
        self._daemonset_drift(surface, daemonsets, lib.hma_daemonsets(template))
        self._accelerator_drift(surface, catalog, families, upstream_types)
        if tag != upstream_tag:
            say(f"  - HEALTH_MONITORING_AGENT_TAG: {tag} -> {upstream_tag}")
            # A release can need template changes as well as its tag.
            surface.results.add(
                f"HEALTH_MONITORING_AGENT_TAG ({config})|{tag}|{upstream_tag}|"
                "bump the tag; compare the release's chart templates"
            )
        self._region_drift(surface, config, regions, upstream_regions)

    @staticmethod
    def _daemonset_drift(surface: Surface, ours: list[str], upstream: list[str]) -> None:
        """One row when upstream runs a DaemonSet GCO's copy does not, or the other way round."""
        added = ", ".join(name for name in upstream if name not in ours)
        removed = ", ".join(name for name in ours if name not in upstream)
        if not added and not removed:
            return
        actions = []
        if added:
            actions.append(f"add {added}")
        if removed:
            actions.append(f"remove {removed}")
        action = "; ".join(actions)
        say(f"  - DaemonSets: {len(ours)} -> {len(upstream)} ({action})")
        surface.results.add(
            f"DaemonSets (51-hyperpod-health-monitoring-agent.yaml)|{len(ours)} DaemonSets|"
            f"{len(upstream)} DaemonSets|{action}"
        )

    @staticmethod
    def _accelerator_drift(
        surface: Surface, catalog: str, families: dict[str, str], upstream: dict[str, list[str]]
    ) -> None:
        """A row per upstream type whose family the catalog lacks or gives another accelerator.

        Only the types upstream lists matter: a catalog family upstream lists
        no type of is GCO knowing it first, and the order of a list is not
        drift.
        """
        for daemonset, accelerator in lib.HMA_ACCELERATED_DAEMONSETS.items():
            for instance_type in upstream.get(daemonset, []):
                family = lib.hma_instance_family(instance_type)
                ours = families.get(family, "")
                if ours == accelerator:
                    continue
                if ours:
                    say(
                        f"  - {instance_type} ({daemonset}): family {family} is {ours} in {catalog}"
                    )
                    current = ours
                    action = (
                        "check the family against EC2 (scripts/accelerator_catalog.py "
                        f"check-online) and correct {catalog} or report upstream's list"
                    )
                else:
                    say(
                        f"  - {instance_type} ({daemonset}): family {family} missing from {catalog}"
                    )
                    current = "missing (labelled none)"
                    action = f"add the family to {catalog}"
                surface.results.add(
                    f"{instance_type} (family {family})|{current}|{accelerator} ({daemonset})|{action}"
                )

    @staticmethod
    def _region_drift(surface: Surface, config: str, ours: str, upstream: str) -> None:
        """Regions upstream added or dropped, and Regions whose ECR account moved.

        The readme's tag is not compared: the chart default is the
        authoritative tag.
        """
        added = moved = removed = ""
        our_lines = lib.herestring_lines(ours)
        upstream_lines = lib.herestring_lines(upstream)
        for region, account, _ in (lib.read_fields(line, 3) for line in upstream_lines):
            if not region:
                continue
            our_account = next(
                (
                    fields[1] if len(fields) > 1 else ""
                    for fields in (line.split("|") for line in our_lines)
                    if fields[0] == region
                ),
                "",
            )
            if not our_account:
                added = f"{added}, {region}" if added else region
            elif our_account != account:
                moved = f"{moved}, {region}" if moved else region
        for region, _ in (lib.read_fields(line, 2) for line in our_lines):
            if not region:
                continue
            pattern = re.compile("^" + region + r"\|")
            if not any(pattern.search(line) for line in upstream_lines):
                removed = f"{removed}, {region}" if removed else region
        if not (added or removed or moved):
            return
        actions = []
        if added:
            actions.append(f"add {added}")
        if removed:
            actions.append(f"remove {removed}")
        if moved:
            actions.append(f"update the account for {moved}")
        action = "; ".join(actions)
        ours_count = sum(1 for line in our_lines if line)
        upstream_count = sum(1 for line in upstream_lines if line)
        say(
            f"  - HEALTH_MONITORING_AGENT_ACCOUNTS: {ours_count} -> {upstream_count} Regions ({action})"
        )
        surface.results.add(
            f"HEALTH_MONITORING_AGENT_ACCOUNTS ({config})|{ours_count} Regions|{upstream_count} Regions|{action}"
        )

    # -- Dockerfile.cli ARG pins -------------------------------------------------

    def dockerfile_pins(self) -> None:
        """The CLI container's tooling ARGs, each against its own upstream (public endpoints).

        Dependabot watches the ``FROM`` line, not the ARGs, so drift here went
        unnoticed until someone rebuilt the image.
        """
        surface = self.surface("Dockerfile.cli Pins", ROUTINE, "pin|current|latest|latest_in_line")
        say("", "=== Checking Dockerfile.cli ARG pins ===")
        dockerfile = "Dockerfile.cli"
        if not Path(dockerfile).is_file():
            self.incomplete(f"{dockerfile} is missing.")
            return
        pins = joined(lib.extract_dockerfile_pins(dockerfile))
        if not pins:
            self.incomplete(f"Could not parse tooling pins from {dockerfile}.")
        for name, value in (lib.read_fields(line, 2) for line in lib.herestring_lines(pins)):
            if name:
                self._dockerfile_pin(surface, name, value)

    def _dockerfile_pin(self, surface: Surface, name: str, current: str) -> None:
        latest, line_latest = self._dockerfile_upstream(name, current)
        if latest is None:
            return
        if not latest:
            # Every name extract_dockerfile_pins emits has an upstream above; a
            # name without one lands here as an incomplete lookup, never in silence.
            hint = lib.github_api_failure_hint() if name in _GITHUB_BACKED_PINS else ""
            self.incomplete(f"Upstream version lookup failed for Dockerfile.cli pin {name}{hint}.")
            return
        if lib.compare_semver(current, latest) != "newer":
            return
        # Only NODE_VERSION tracks a line; a line release no newer than the pin is no finding.
        if line_latest and lib.compare_semver(current, line_latest) != "newer":
            line_latest = ""
        if line_latest and line_latest != latest:
            say(f"  - {name}: {current} -> {latest} (newest in its line: {line_latest})")
        else:
            say(f"  - {name}: {current} -> {latest}")
        surface.results.add(f"{name}|{current}|{latest}|{line_latest}")

    def _dockerfile_upstream(self, name: str, current: str) -> tuple[str | None, str]:
        """``(latest, newest in the pin's line)``; latest None when the lookup was already recorded."""
        if name == "NODE_VERSION":
            return self._node_upstream(current)
        if name in ("CDK_VERSION", "NPM_VERSION"):
            package = "aws-cdk" if name == "CDK_VERSION" else "npm"
            body = lib.curl_body(f"https://registry.npmjs.org/{package}/latest").stdout
            return lib.json_lookup_value(body, "version"), ""
        if name == "KUBECTL_VERSION":
            # The minor cdk.json pins, so the CLI and the clusters stay within the skew policy.
            minor = lib.extract_k8s_version("cdk.json")
            body = lib.curl_body(f"https://dl.k8s.io/release/stable-{minor}.txt").stdout
            return re.sub(r"[ \t\n\v\f\r]", "", body), ""
        if name == "AWSCLI_VERSION":
            # aws/aws-cli publishes no GitHub Releases for v2: the newest 2.x.y tag.
            body = (
                lib.github_api_get("https://api.github.com/repos/aws/aws-cli/tags?per_page=20")
                or ""
            )
            return _first_cli_tag(body), ""
        if name in _GITHUB_BACKED_PINS:
            release = lib.github_api_get(
                f"https://api.github.com/repos/{_GITHUB_BACKED_PINS[name]}/releases/latest"
            )
            tag = lib.json_lookup_value(release or "", "tag_name")
            # moby/moby tags its releases docker-v<version>.
            return (
                re.sub(r"^(docker-)?v", "", tag, count=1) if name == "DOCKER_VERSION" else tag
            ), ""
        if name == "PIP_VERSION":
            body = lib.curl_body("https://pypi.org/pypi/pip/json").stdout
            return lib.json_lookup_value(body, "info", "version"), ""
        return "", ""

    def _node_upstream(self, current: str) -> tuple[str | None, str]:
        """The newest release of the newest active LTS major, and of the pin's own major.

        The LTS major comes from the release schedule (lts on or before today
        and the end, if any, after it); each major's newest release from the
        dist index the Dockerfile downloads from, which lists newest first. A
        pin held on its major (Node 26 waited a month for aws-cdk-lib's
        NODEJS_26_X) still shows the patch it can take.
        """
        schedule = lib.curl_body(
            "https://raw.githubusercontent.com/nodejs/Release/main/schedule.json"
        )
        lts_major = _active_lts_major(schedule.stdout)
        if not lts_major:
            self.incomplete(
                "Node.js release-schedule lookup failed or returned no active LTS major."
            )
            return None, ""
        index = lib.curl_body("https://nodejs.org/dist/index.json")
        index_text = index.stdout if index.ok else ""
        pin_major = current.removeprefix("v").split(".", 1)[0]
        return _newest_node(index_text, lts_major), _newest_node(index_text, pin_major)

    # -- GCO Autopilot pins ------------------------------------------------------

    def autopilot_pins(self) -> None:
        """The agent CLIs ``gco autopilot`` installs, and the liveness of its companion MCP servers.

        The companions resolve at launch, so the risk is not staleness but
        disappearance: an unpublished, deprecated or yanked package breaks
        every new session (mcp-server-fetch and mcp-server-calculator broke
        that way before they were pruned in 2026-08). Remediation: change
        cli/autopilot.py and the gco_mcp/README.md tables together;
        tests/test_cli_autopilot.py fails the pull request until they agree.
        """
        surface = self.surface("GCO Autopilot Pins", ACT_SOON, "surface|current|latest|url")
        say("", "=== Checking GCO Autopilot pins ===")
        source = "cli/autopilot.py"
        if not Path(source).is_file():
            self.skip(surface, f"{source} not found.")
            return
        for constant, package, extractor in (
            ("CLAUDE_CODE_VERSION", "@anthropic-ai/claude-code", lib.extract_claude_code_pin),
            ("CODEX_VERSION", "@openai/codex", lib.extract_codex_pin),
            ("OPENCODE_VERSION", "opencode-ai", lib.extract_opencode_pin),
        ):
            self._autopilot_npm_pin(surface, source, constant, package, extractor(source))
        for line in lib.extract_companion_mcp_packages(source):
            name, registry, package = lib.read_fields(line, 3)
            if name:
                self._companion_package(surface, name, registry, package)
        for line in lib.extract_companion_mcp_urls(source):
            name, endpoint = lib.read_fields(line, 2)
            if name:
                self._companion_endpoint(surface, name, endpoint)

    def _autopilot_npm_pin(
        self, surface: Surface, source: str, constant: str, package: str, pin: str
    ) -> None:
        url = f"https://www.npmjs.com/package/{package}"
        if not pin:
            self.skip(surface, f"{constant} not found in {source}.")
            return
        status = lib.get_registry_package_status("npm", package)
        if not status:
            self.skip(surface, f"npm lookup for {package} failed (network).")
            return
        latest = status.split("|", 1)[1] if "|" in status else status
        if status.startswith("ok|"):
            if latest and lib.compare_semver(pin, latest) == "newer":
                say(f"  - {constant}: {pin} -> {latest}")
                surface.results.add(f"{package} ({constant})|{pin}|{latest}|{url}")
            return
        verdict = status.split("|", 1)[0]
        say(f"  - {package}: {verdict}")
        surface.results.add(f"{package} ({constant})|{pin}|{verdict}|{url}")

    def _companion_package(self, surface: Surface, name: str, registry: str, package: str) -> None:
        """Missing, deprecated or yanked is drift; a registry that does not answer is a skip."""
        status = lib.get_registry_package_status(registry, package)
        if not status:
            if not surface.skip:
                self.skip(
                    surface,
                    f"Registry lookup failed for {package} ({registry}); companion liveness incomplete.",
                )
            return
        if status.startswith("ok|"):
            return
        verdict = status.split("|", 1)[0]
        detail = status.split("|", 1)[1] if "|" in status else status
        if detail:
            verdict = f"{verdict}: {detail}"
        url = (
            f"https://www.npmjs.com/package/{package}"
            if registry == "npm"
            else f"https://pypi.org/project/{package}/"
        )
        say(f"  - companion {name}: {verdict}")
        surface.results.add(
            f"companion {name} ({registry}: {package})|launch-time (unpinned)|{verdict}|{url}"
        )

    def _companion_endpoint(self, surface: Surface, name: str, endpoint: str) -> None:
        """A remote companion that is gone or does not resolve is drift; no answer is a skip."""
        status = lib.get_mcp_endpoint_status(endpoint)
        if not status:
            if not surface.skip:
                self.skip(
                    surface, f"Endpoint probe failed for {endpoint}; companion liveness incomplete."
                )
            return
        if status.startswith("ok|"):
            return
        head, _, tail = status.partition("|")
        verdict = f"{head}: {tail if _ else status}"
        say(f"  - companion {name}: {verdict}")
        surface.results.add(
            f"companion {name} (remote)|launch-time (unpinned)|{verdict}|{endpoint}"
        )

    # -- Pre-commit hooks --------------------------------------------------------

    def precommit_hooks(self) -> None:
        """Each hook's ``rev:`` against the newest semver tag of its GitHub repository.

        Dependabot's pre-commit ecosystem is off on purpose (the ruff, mypy and
        yamllint hooks move with their lock pins), so this report is what
        surfaces hook drift. A full commit SHA is immutable and exempt; any
        other ref that is not a version (a branch, a floating label) cannot
        be compared safely and leaves the scan incomplete.
        """
        surface = self.surface("Pre-commit Hooks", ROUTINE, "repo|current|latest")
        say("", "=== Checking pre-commit hook revisions ===")
        config = ".pre-commit-config.yaml"
        if not Path(config).is_file():
            self.incomplete(f"{config} is missing.")
            return
        hooks = joined(lib.extract_precommit_hooks(config))
        if not hooks:
            self.incomplete(f"Could not parse hook pins from {config}.")
        for repo, rev in (lib.read_fields(line, 2) for line in lib.herestring_lines(hooks)):
            if not repo or not rev or lib.is_full_git_commit_sha(rev):
                continue
            if not re.fullmatch(r"v?[0-9]+\.[0-9]+(\.[0-9]+)?", rev):
                self.incomplete(
                    f"Unsupported mutable or non-semver pre-commit rev '{rev}' for {repo}."
                )
                continue
            latest = lib.get_latest_precommit_hook_release(repo)
            if not latest:
                self.incomplete(
                    f"Pre-commit tag lookup failed for {repo}{lib.github_api_failure_hint()}."
                )
                continue
            if rev != latest and lib.compare_semver(rev, latest) == "newer":
                say(f"  - {repo}: {rev} -> {latest}")
                surface.results.add(f"{repo}|{rev}|{latest}")

    # -- CDK enum constants, Python series, Ubuntu LTS ---------------------------

    def cdk_enums(self) -> None:
        """``LAMBDA_PYTHON_RUNTIME`` and ``LAMBDA_NODEJS_RUNTIME`` against the newest aws-cdk-lib members.

        ``CDK_ENUM_PYTHON`` names the interpreter whose aws-cdk-lib is read:
        the workflow points it at a virtualenv holding the latest release,
        because the project install pins aws-cdk-lib exactly. The Aurora
        engine is a plain version string checked against RDS instead.
        """
        surface = self.surface("CDK Enum Constants", ROUTINE, "constant|enum_class|current|latest")
        say("", "=== Checking CDK enum constants ===")
        if not lib.cdk_importable():
            self.skip(
                surface,
                "aws-cdk-lib not importable. Install with 'pip install aws-cdk-lib' to enable.",
            )
            return
        self.lambda_runtime_current = lib.extract_constant_value("LAMBDA_PYTHON_RUNTIME")
        latest = lib.get_latest_lambda_python_runtime()
        current = self.lambda_runtime_current
        if not current or not latest:
            self.incomplete("Could not parse the current or latest Lambda Python runtime enum.")
        elif (
            current != latest
            and lib.compare_semver(_python_series(current), _python_series(latest)) == "newer"
        ):
            say(f"  - LAMBDA_PYTHON_RUNTIME: {current} -> {latest}")
            surface.results.add(f"LAMBDA_PYTHON_RUNTIME|aws_lambda.Runtime|{current}|{latest}")
        current = lib.extract_constant_value("LAMBDA_NODEJS_RUNTIME")
        latest = lib.get_latest_lambda_nodejs_runtime()
        if not current or not latest:
            self.incomplete("Could not parse the current or latest Lambda Node.js runtime enum.")
            return
        current_major = current.removeprefix("NODEJS_").removesuffix("_X")
        latest_major = latest.removeprefix("NODEJS_").removesuffix("_X")
        if (
            current != latest
            and re.fullmatch(r"[0-9]+", current_major)
            and re.fullmatch(r"[0-9]+", latest_major)
            and int(latest_major) > int(current_major)
        ):
            say(f"  - LAMBDA_NODEJS_RUNTIME: {current} -> {latest}")
            surface.results.add(f"LAMBDA_NODEJS_RUNTIME|aws_lambda.Runtime|{current}|{latest}")

    def python_release(self) -> None:
        """The series ``LAMBDA_PYTHON_RUNTIME`` encodes against the newest supported Python series.

        Informational: Lambda can lag a new Python release by months, but the
        signal tells the operator when to plan the runtime bump.
        """
        surface = self.surface("Python Release", INFORMATIONAL, "surface|current|latest")
        say("", "=== Checking Python release ===")
        self.lambda_runtime_current = self.lambda_runtime_current or lib.extract_constant_value(
            "LAMBDA_PYTHON_RUNTIME"
        )
        latest = lib.get_latest_python_release()
        if not latest:
            self.skip(surface, "endoflife.date query failed (network or schema change).")
            return
        if not self.lambda_runtime_current:
            self.skip(
                surface, "Could not parse LAMBDA_PYTHON_RUNTIME for the Python release comparison."
            )
            return
        current = _python_series(self.lambda_runtime_current)
        if current != latest and lib.compare_semver(current, latest) == "newer":
            say(f"  - python (LAMBDA_PYTHON_RUNTIME): {current} -> {latest}")
            surface.results.add(f"python|{current}|{latest}")

    def ubuntu_lts(self) -> None:
        """The Slurm images' Ubuntu LTS base against the newest adoptable LTS.

        The image sweep compares within a tag's variant family, where a newer
        base is never suggested, so without this the pin could ride an Ubuntu
        release towards its end of life. The cue fires once the newest LTS
        has shipped its first point release and the registry carries the
        pinned Slurm version on that base. Informational: changing base is a
        deliberate move (re-run the live Slurm validation).
        """
        surface = self.surface("Ubuntu LTS Base", INFORMATIONAL, "surface|current|latest")
        say("", "=== Checking Ubuntu LTS base (Slurm images) ===")
        tag = lib.extract_python_string_constant("SLURM_IMAGE_TAG", "gco/slurm_config.py")
        ubuntu = lib.ubuntu_variant_release(tag)
        # Every Slinky daemon image shares the one tag; the chart-values walk found slurmd's repository.
        slurmd = next(
            (
                match.group(1)
                for line in self.chart_value_images.split("\n")
                if (match := re.fullmatch(r"([^|]*/slurmd):.*", line))
            ),
            "",
        )
        if not tag:
            self.skip(
                surface,
                "Could not parse SLURM_IMAGE_TAG from gco/slurm_config.py for the Ubuntu LTS comparison.",
            )
            return
        if not ubuntu:
            say(f"  SLURM_IMAGE_TAG {tag} is not an Ubuntu variant; nothing to compare.")
            return
        latest = lib.get_latest_ubuntu_lts()
        if not latest:
            self.skip(surface, "endoflife.date query failed (network or schema change).")
            return
        if lib.compare_semver(ubuntu, latest) != "newer":
            say(f"  Slurm images are on ubuntu{ubuntu}; newest adoptable Ubuntu LTS is {latest}.")
            return
        if not slurmd:
            self.skip(
                surface,
                "Could not find the slurmd image repository in lambda/helm-installer/charts.yaml for the Ubuntu LTS comparison.",
            )
            return
        candidate = f"{_before_last(tag, '-ubuntu')}-ubuntu{latest}"
        tags = self._list_tags(f"docker://{slurmd}")
        if tags is None:
            self.incomplete(
                f"Container registry tag lookup failed for {slurmd} (Ubuntu LTS comparison)."
            )
        elif lib.tag_listed(candidate, tags):
            say(
                f"  - SLURM_IMAGE_TAG (gco/slurm_config.py): {tag} -> {candidate} (Ubuntu {latest} LTS)"
            )
            surface.results.add(f"SLURM_IMAGE_TAG (gco/slurm_config.py)|{tag}|{candidate}")
        else:
            say(
                f"  Ubuntu {latest} LTS is adoptable, but {slurmd} does not publish {candidate} yet; nothing to move to."
            )

    # -- Runner images, Run:ai API, CI tooling -----------------------------------

    def runner_images(self) -> None:
        """``runs-on:`` labels against the newest generally available runner image.

        check_runner_images.py prints drift to act on (``--format rows``: a
        newer GA image, or a deprecated one) and context (``--format notes``: a
        newer image still in preview). It exits non-zero without output when
        the upstream catalog cannot be read: a skip, never an all-clear.
        """
        surface = self.surface("Runner Images", ACT_SOON, "label|current|latest")
        say("", "=== Checking runner images ===")
        rows = lib.run_tool(
            ["python3", ".github/scripts/check_runner_images.py", "--format", "rows"]
        )
        if not rows.ok:
            surface.results = Results("")
            self.skip(
                surface,
                "Could not read the actions/runner-images catalog (network or upstream README change).",
            )
            return
        surface.results = Results(rows.stdout)
        notes = lib.run_tool(
            ["python3", ".github/scripts/check_runner_images.py", "--format", "notes"]
        )
        self.runner_notes = Results(notes.stdout)
        for label, current, recommended in (
            lib.read_fields(line, 3) for line in surface.results.rows()
        ):
            if label:
                say(f"  - runner {label}: {current} -> {recommended}")
        for label, current, recommended in (
            lib.read_fields(line, 3) for line in self.runner_notes.rows()
        ):
            if label:
                say(f"  {label} pins {current}; {recommended} exists but is still in preview.")
        if not surface.results.text:
            say("  every runner label in use is the newest generally-available image.")

    def runai_api(self) -> None:
        """The NVIDIA Run:ai API routes and fields ``gco capacity runai`` reads, per published version.

        check_runai_api_contract.py checks every API reference version from
        the contract's ``min_version`` on, plus latest; a row is something the
        reader needs that a version no longer serves, or a new version to
        record in ``reviewed_versions``. A non-zero exit is a skip.
        """
        surface = self.surface("NVIDIA Run:ai API", ACT_SOON, "version|route|finding|action")
        say("", "=== Checking NVIDIA Run:ai API contract ===")
        rows = lib.run_tool(
            ["python3", ".github/scripts/check_runai_api_contract.py", "--format", "rows"]
        )
        if not rows.ok:
            surface.results = Results("")
            self.skip(
                surface,
                "Could not read the NVIDIA Run:ai API reference (network, or the page layout changed).",
            )
            return
        surface.results = Results(rows.stdout)
        for version, route, finding, _ in (
            lib.read_fields(line, 4) for line in surface.results.rows()
        ):
            if version:
                say(f"  - Run:ai API {version}: {route}: {finding}")
        if not surface.results.text:
            say(
                "  every published version from the contract's minimum serves what the reader uses."
            )

    def ci_tooling(self) -> None:
        """Tools the workflows install by hand from plain env strings Dependabot never sees."""
        surface = self.surface("CI Tooling", ACT_SOON, "tool|current|latest|url")
        say("", "=== Checking CI tooling pins ===")
        installer = "lambda/helm-installer/Dockerfile"
        integration = ".github/workflows/integration-tests.yml"
        crossplane = "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml"
        installer_pins = lib.extract_helm_installer_pins(installer)
        kind_pins = lib.extract_kind_pins(integration)
        for name, pin, repo in (
            (
                "Trivy (install-trivy action default)",
                _first_line(
                    lib.extract_install_trivy_pin(".github/actions/install-trivy/action.yml")
                ),
                "aquasecurity/trivy",
            ),
            (
                "actionlint (ACTIONLINT_VERSION)",
                self._env_pin("ACTIONLINT_VERSION"),
                "rhysd/actionlint",
            ),
            ("pip-audit (PIP_AUDIT_VERSION)", self._env_pin("PIP_AUDIT_VERSION"), "pypa/pip-audit"),
            (
                "cfn-lint (CFN_LINT_VERSION)",
                self._env_pin("CFN_LINT_VERSION"),
                "aws-cloudformation/cfn-lint",
            ),
            (
                "Helm (helm-installer Dockerfile)",
                lib.first_value(installer_pins, "HELM_VERSION"),
                "helm/helm",
            ),
            (
                "kubeconform (KUBECONFORM_VERSION)",
                self._env_pin("KUBECONFORM_VERSION"),
                "yannh/kubeconform",
            ),
            (
                "Metrics Server (METRICS_SERVER_VERSION)",
                self._env_pin("METRICS_SERVER_VERSION"),
                "kubernetes-sigs/metrics-server",
            ),
            ("Calico (CALICO_VERSION)", self._env_pin("CALICO_VERSION"), "projectcalico/calico"),
            (
                "Crossplane function-go-templating (post-helm-crossplane.yaml)",
                _first_line(
                    joined(
                        lib.extract_crossplane_function_pin(crossplane, "function-go-templating")
                    )
                ),
                "crossplane-contrib/function-go-templating",
            ),
            ("kind", lib.first_value(kind_pins, "kind"), "kubernetes-sigs/kind"),
        ):
            self._github_tool(surface, name, pin, repo, f"https://github.com/{repo}/releases")
        self._kubectl_pin(surface, lib.first_value(installer_pins, "KUBECTL_VERSION"))
        self._kind_node_pin(surface, lib.first_value(kind_pins, "kind-node"))
        self._crd_catalog_pin(surface)

    def _env_pin(self, name: str) -> str:
        return _first_line(joined(lib.extract_workflow_env_pin(name)))

    def _github_tool(self, surface: Surface, name: str, current: str, repo: str, url: str) -> None:
        """Drift when the pinned version is behind the latest GitHub Release."""
        if not current:
            self.incomplete(f"Could not parse the committed version pin for {name}.")
            return
        latest = lib.get_latest_github_release_tag(repo)
        if not latest:
            self.incomplete(
                f"GitHub release lookup failed for {name} ({repo}){lib.github_api_failure_hint()}."
            )
            return
        if current != latest and lib.compare_semver(current, latest) == "newer":
            say(f"  - {name}: {current} -> {latest}")
            surface.results.add(f"{name}|{current}|{latest}|{url}")

    def _kubectl_pin(self, surface: Surface, pin: str) -> None:
        """The installer's kubectl against the stable release of its own minor (dl.k8s.io)."""
        if not pin:
            self.incomplete(
                "Could not parse the kubectl pin from lambda/helm-installer/Dockerfile."
            )
            return
        minor = ".".join(pin.removeprefix("v").split(".")[:2])
        stable = lib.curl_body(f"https://dl.k8s.io/release/stable-{minor}.txt")
        latest = re.sub(r"[ \t\n\v\f\r]", "", stable.stdout)
        if not stable.ok or not latest:
            self.incomplete(f"kubectl stable-version lookup failed for minor {minor}.")
        elif pin != latest and lib.compare_semver(pin, latest) == "newer":
            say(f"  - kubectl (helm-installer Dockerfile): {pin} -> {latest}")
            surface.results.add(
                f"kubectl (helm-installer Dockerfile)|{pin}|{latest}|https://kubernetes.io/releases/"
            )

    def _kind_node_pin(self, surface: Surface, pin: str) -> None:
        """A newer patch of the kind node image within its pinned minor (a minor jump is kind's call).

        The tag comes from the split reference, never from the text after the
        last colon, which for a digest-pinned image is the digest. A tag-only
        pin is still checked; check_version_pins.py reports its missing digest.
        """
        if not pin:
            self.incomplete("Could not parse the kind node-image pin from integration-tests.yml.")
            return
        parts = lib.split_pinned_image_ref(pin)
        tag = parts[1] if parts else pin.rsplit(":", 1)[-1]
        minor = ".".join(tag.removeprefix("v").split(".")[:2])
        listed = self._list_tags("docker://docker.io/kindest/node")
        in_minor = [
            line
            for line in lib.herestring_lines(listed or "")
            if listed is not None and re.search("^v?" + minor + r"\.[0-9]+$", line)
        ]
        latest = lib.newest_by_version(in_minor)
        if listed is None or not latest:
            self.incomplete(f"Container registry lookup failed for kindest/node minor {minor}.")
        elif tag != latest and lib.compare_semver(tag, latest) == "newer":
            say(f"  - kind node image (kindest/node): {tag} -> {latest}")
            surface.results.add(
                f"kind node image (kindest/node)|{tag}|{latest}|https://hub.docker.com/r/kindest/node/tags"
            )

    def _crd_catalog_pin(self, surface: Surface) -> None:
        """``CRD_CATALOG_COMMIT`` against the head of datreeio/CRDs-catalog's main branch.

        The catalog has published no release since 2023, so drift is main
        having moved past the pin.
        """
        pin = lib.extract_python_string_constant(
            "CRD_CATALOG_COMMIT", ".github/scripts/validate_k8s_manifests.py"
        )
        if not re.fullmatch(r"[0-9a-f]{40}", pin):
            self.incomplete(
                "Could not parse CRD_CATALOG_COMMIT from .github/scripts/validate_k8s_manifests.py."
            )
            return
        body = lib.github_api_get("https://api.github.com/repos/datreeio/CRDs-catalog/commits/main")
        ran, head = lib.json_lookup(body or "", "sha")
        if body is None or not ran or not re.fullmatch(r"[0-9a-f]{40}", head):
            self.incomplete(
                f"GitHub commit lookup failed for datreeio/CRDs-catalog main{lib.github_api_failure_hint()}."
            )
        elif pin != head:
            say(f"  - datreeio/CRDs-catalog (CRD_CATALOG_COMMIT): {pin[:12]} -> {head[:12]}")
            surface.results.add(
                f"datreeio/CRDs-catalog (CRD_CATALOG_COMMIT)|{pin[:12]}|{head[:12]}|"
                f"https://github.com/datreeio/CRDs-catalog/compare/{pin}...{head}"
            )

    # -- Offline hygiene: consistency, epochs, suppressions, lockfile ------------

    def version_consistency(self) -> None:
        """Copies of a pin that disagree, npm graphs that are not managed, and HyperPod's minor.

        check_version_pins.py makes every file-only comparison (its docstring
        names each source); lint:pins:consistency runs it on every pull
        request, so a row here is a standing reminder or drift that reached
        the branch without that job. A non-zero exit is the check failing.
        The HyperPod rows compare cdk.json with the minors the EKS Kubernetes
        version section looked up.
        """
        surface = self.surface("Version Consistency", ROUTINE, "what|pinned_values")
        say("", "=== Checking version consistency ===")
        pins = lib.run_tool(
            [
                "python3",
                str(SCRIPT_DIR / "check_version_pins.py"),
                "--root",
                ".",
                "--format",
                "rows",
            ]
        )
        if pins.ok:
            for what, detail in (lib.read_fields(line, 2) for line in lib.read_lines(pins.stdout)):
                if what:
                    say(f"  - {what}: {detail}")
                    surface.results.add(f"{what}|{detail}")
        else:
            sys.stderr.write(indented(pins.stderr))
            sys.stderr.flush()
            self.incomplete(
                "The version-pin consistency check (check_version_pins.py) failed; inspect its error above."
            )
        problems = joined(lib.check_npm_package_management(".", ".github/dependabot.yml"))
        for manifest, problem in (
            lib.read_fields(line, 2) for line in lib.herestring_lines(problems) if problems
        ):
            if manifest:
                say(f"  - npm dependency management: {manifest}: {problem}")
                surface.results.add(f"npm dependency management|{manifest}: {problem}")
        self._hyperpod_consistency(surface)

    def _hyperpod_consistency(self, surface: Surface) -> None:
        """The minor a HyperPod Region runs while HyperPod trails cdk.json, and a CreateCluster cap to retry."""
        current = lib.extract_k8s_version("cdk.json")
        newest = self.hyperpod_newest_k8s
        ami = self.hyperpod_ami_newest_k8s
        if newest and lib.compare_semver(current, newest) == "older":
            if newest == ami:
                say(
                    f"  - HyperPod EKS minor vs cdk.json: HyperPod node AMIs stop at {newest}, cdk.json pins {current}"
                )
                surface.results.add(
                    f"SageMaker HyperPod EKS minor (cdk.json / HyperPod node AMIs)|HyperPod node AMIs stop at {newest}; "
                    f"cdk.json kubernetes_version is {current}. A Region with HyperPod on runs {newest} "
                    f"(gco release validate --kubernetes-version {newest})"
                )
            else:
                say(
                    f"  - HyperPod EKS minor vs cdk.json: HyperPod's CreateCluster accepts up to {newest}, cdk.json pins {current}"
                )
                surface.results.add(
                    f"SageMaker HyperPod EKS minor (cdk.json / HyperPod CreateCluster)|HyperPod's CreateCluster accepts EKS up to "
                    f"{newest} (HYPERPOD_CREATE_CLUSTER_NEWEST_K8S); cdk.json kubernetes_version is {current}. "
                    f"A Region with HyperPod on runs {newest} (gco release validate --kubernetes-version {newest})"
                )
        # The node AMI tree reaching past the CreateCluster pin is the cue to
        # test whether CreateCluster caught up: only a release run that creates
        # a HyperPod cluster can tell (there is no dry run).
        if ami and newest and newest != ami:
            say(
                f"  - HyperPod CreateCluster pin vs node AMIs: HyperPod node AMIs reach {ami}, HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is {newest}"
            )
            surface.results.add(
                f"SageMaker HyperPod CreateCluster minor (cli/hyperpod_preflight.py / HyperPod node AMIs)|HyperPod node AMIs reach {ami}; "
                f"HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is {newest}. Raise the pin on a branch and run gco release validate "
                f"--kubernetes-version {ami}: the run creates a HyperPod cluster, which is the only test of what CreateCluster accepts"
            )

    def security_epochs(self) -> None:
        """Hand-bumped ``APT_SECURITY_EPOCH`` / ``DNF_SECURITY_EPOCH`` ARGs older than the window.

        The dates bust the CI layer cache so a fresh OS-security layer is
        built; nothing else reminds anyone to move them. Trivy's container
        scan is the backstop; this is the nudge.
        """
        surface = self.surface(
            "Base-image Security Epochs", ACT_SOON, "dockerfile|arg|epoch|age_days"
        )
        say("", "=== Checking base-image security epochs ===")
        service_images = sorted(str(path) for path in Path("service_images").glob("Dockerfile.*"))
        dockerfiles = service_images or ["service_images/Dockerfile.*"]
        dockerfiles += [
            "Dockerfile.cli",
            "Dockerfile.dashboard",
            "lambda/helm-installer/Dockerfile",
            "lambda/tls-certificate-manager/Dockerfile",
        ]
        _, window = self.epoch_window
        for dockerfile in dockerfiles:
            if not Path(dockerfile).is_file():
                continue
            for arg, date in (
                lib.read_fields(line, 2) for line in lib.extract_security_epochs(dockerfile)
            ):
                age = days_between(date, until=False) if date else None
                if age is not None and more_than(age, window):
                    say(f"  - {dockerfile} ({arg}): {date} ({age} days old)")
                    surface.results.add(f"{dockerfile}|{arg}|{date}|{age}")

    def suppression_expiries(self) -> None:
        """Suppression entries expiring within the window, before the CI validators hard-fail on the day."""
        surface = self.surface("Suppression Expiries", ACT_SOON, "file|id|expires|days_left")
        say("", "=== Checking suppression expiries ===")
        _, window = self.suppression_window
        for path in (
            ".github/config/.trivyignore",
            ".github/config/.pip-audit-ignore",
            ".github/config/.npm-audit-ignore",
        ):
            if not Path(path).is_file():
                continue
            for ident, date in (
                lib.read_fields(line, 2) for line in lib.parse_suppression_expiries(path)
            ):
                left = days_between(date, until=True) if date else None
                if left is not None and at_most(left, window):
                    say(f"  - {Path(path).name}: {ident} expires {date} ({left} days)")
                    surface.results.add(f"{Path(path).name}|{ident}|{date}|{left}")

    def lockfile_freshness(self) -> None:
        """Direct pyproject pins missing from requirements-lock.txt or pinned differently there."""
        surface = self.surface("Lockfile Freshness", ROUTINE, "dependency|expected|locked")
        say("", "=== Checking lockfile freshness ===")
        try:
            rows = lib.check_lockfile_freshness("pyproject.toml", "requirements-lock.txt")
        except lib.LockfileError as error:
            print(f"lockfile freshness error: {error}", file=sys.stderr, flush=True)
            self.incomplete("Lockfile freshness validation failed; inspect its error above.")
            return
        except Exception:
            traceback.print_exc()
            sys.stderr.flush()
            self.incomplete("Lockfile freshness validation failed; inspect its error above.")
            return
        # Every row names a normalised requirement, never an empty one.
        for name, expected, locked in (lib.read_fields(line, 3) for line in rows):
            if locked == "<missing>":
                say(f"  - direct dep missing from requirements-lock.txt: {name}=={expected}")
            else:
                say(f"  - direct dep version mismatch: {name}=={expected} (lock has {locked})")
            surface.results.add(f"{name}|{expected}|{locked}")

    # -- Accelerator catalog and NodePools -----------------------------------------

    def accelerator_catalog(self) -> None:
        """The reviewed accelerator catalog against the NodePools, and (with credentials) EC2.

        The deterministic check always runs; the live one compares the catalog
        with the NVIDIA GPU / AWS Neuron types EC2 offers across the enabled
        commercial Regions. A tool that fails or answers inconsistently is
        one operational finding, never a false clean result.
        """
        surface = self.surface("Accelerator Catalog and NodePools", ACT_SOON, "")
        say("", "=== Checking accelerator catalog and Karpenter NodePools ===")
        offline_count = self._offline_catalog()
        online_count = 0
        if not self.aws_credentials():
            self.accelerator_skip = (
                "No AWS credentials available for the online EC2 catalog check (needs "
                "ec2:DescribeRegions and ec2:DescribeInstanceTypes); offline policy validation still ran."
            )
            say(f"  {self.accelerator_skip}")
            self.skipped_line("The online accelerator catalog check", self.accelerator_skip)
        else:
            online_count = self._online_catalog()
        surface.fixed_count = offline_count + online_count
        if self.accelerator_skip and surface.fixed_count == 0:
            surface.skip = self.accelerator_skip

    def _operational_report(self, title: str, detail: str, error: str) -> str:
        """The report of a check that could not complete, recorded as incomplete too."""
        report = (
            f"## {title}\n\n**Status: OPERATIONAL ERROR.**\n\n"
            "### Accelerator maintenance check could not complete\n\n"
            f"- **Why:** {detail}\n"
            "- **Recommended change:** Re-run the command locally, repair the tool or credentials, "
            "and do not treat this scan as current until it succeeds.\n"
        )
        if error:
            report += "- **Tool output:**\n" + indented(error)
        self.incomplete(f"{title}: {detail}")
        return report

    def _offline_catalog(self) -> int:
        title = "Offline accelerator catalog validation"
        with tempfile.TemporaryDirectory(prefix="dep-scan-accelerator-") as scratch:
            report_path = Path(scratch, "offline.md")
            report_path.touch()
            result = lib.run_tool_stderr(
                [
                    "python3",
                    "scripts/accelerator_catalog.py",
                    "validate",
                    "--format",
                    "markdown",
                    "--output",
                    str(report_path),
                ]
            )
            self.accelerator_offline = lib.read_text(report_path) or ""
        if result.returncode == 0:
            say("  Offline NodePool/watch-list policy is current.")
            return 0
        if result.returncode == 1:
            count = sum(
                1 for line in lib.text_lines(self.accelerator_offline) if line.startswith("### ")
            )
            if count:
                say(f"  Found {count} offline accelerator policy finding(s).")
                return count
            self.accelerator_offline = self._operational_report(
                title,
                "The validator reported drift but emitted no parseable actionable findings.",
                result.stderr,
            )
            return 1
        self.accelerator_offline = self._operational_report(
            title,
            f"The deterministic validator exited with status {result.returncode}.",
            result.stderr,
        )
        say("  Offline accelerator validator failed operationally.")
        return 1

    def _online_catalog(self) -> int:
        title = "Online EC2 accelerator catalog drift"
        with tempfile.TemporaryDirectory(prefix="dep-scan-accelerator-") as scratch:
            report_path = Path(scratch, "online.md")
            summary_path = Path(scratch, "summary.json")
            report_path.touch()
            result = lib.run_tool(
                [
                    "python3",
                    "scripts/accelerator_catalog.py",
                    "check-online",
                    "--report",
                    str(report_path),
                    "--json-summary",
                ]
            )
            summary_path.write_text(result.stdout, encoding="utf-8")
            self.accelerator_online = lib.read_text(report_path) or ""
            count = lib.parse_accelerator_drift_count(summary_path)
        if result.returncode not in (0, 1):
            self.accelerator_online = self._operational_report(
                title, f"The online scanner exited with status {result.returncode}.", result.stderr
            )
            say("  Online accelerator scanner failed operationally.")
            return 1
        if count is None:
            self.accelerator_online = self._operational_report(
                title,
                "The online scanner emitted a missing or malformed JSON summary.",
                result.stderr,
            )
            say("  Online accelerator scan summary could not be parsed.")
            return 1
        if (result.returncode == 0) != (count == 0):
            self.accelerator_online = self._operational_report(
                title,
                "The command exit status disagreed with its JSON drift summary.",
                result.stderr,
            )
            say("  Online accelerator scan returned an inconsistent result.")
            return 1
        if count == 0:
            say("  Live EC2 accelerator catalog is current.")
        else:
            say(f"  Found {count} live EC2 catalog drift finding(s).")
        return count

    # -- The summary, the findings document and the outputs -----------------------

    def run(self) -> int:
        """Every section, then the summary, the findings document, the report and the outputs."""
        handle, report_name = tempfile.mkstemp(prefix="dep-scan-", suffix=".md")
        os.close(handle)
        report_path = Path(report_name)
        findings_path = report_path.with_suffix(".json")
        for section in (
            self.python_packages,
            self.npm_packages,
            self.docker_images,
            self.helm_charts,
            self.deprecated_packages,
            self.eks_addons,
            self.eks_kubernetes,
            self.aurora,
            self.valkey,
            self.region_coordinates,
            self.emr,
            self.bedrock_models,
            self.pcs_slurm_versions,
            self.pcs_assets,
            self.hyperpod_agent,
            self.dockerfile_pins,
            self.autopilot_pins,
            self.precommit_hooks,
            self.cdk_enums,
            self.python_release,
            self.ubuntu_lts,
            self.runner_images,
            self.runai_api,
            self.ci_tooling,
            self.version_consistency,
            self.security_epochs,
            self.suppression_expiries,
            self.lockfile_freshness,
            self.accelerator_catalog,
        ):
            section()
        self.apply_holds()
        self.dependency_holds()
        self.print_summary()
        complete = lib.dependency_scan_is_complete(
            lib.text_lines(self.reasons),
            *(self.surfaces[title].skip for title in COMPLETENESS_SKIPS),
            self.accelerator_skip,
        )
        drift = any(surface.count for surface in self.surfaces.values())
        findings_path.write_text(
            lib.findings_json(
                lib.findings_document(
                    [self.findings_record(title) for title in REPORT_ORDER],
                    complete,
                    drift,
                    lib.text_lines(self.reasons),
                )
            ),
            encoding="utf-8",
        )
        if not drift:
            self.all_clear(complete, findings_path)
            return 0
        report = self.report(complete, findings_path)
        report_path.write_text(report, encoding="utf-8")
        append_output(
            "GITHUB_OUTPUT",
            f"has_drift=true\nscan_complete={str(complete).lower()}\n"
            f"report_path={report_path}\nfindings_path={findings_path}\n",
        )
        # The job summary mirrors the report, so a workflow_dispatch run shows it too.
        append_output("GITHUB_STEP_SUMMARY", report)
        say("", f"Wrote report to {report_path}", f"Wrote findings to {findings_path}")
        return 0

    def print_summary(self) -> None:
        say("", "=== Summary ===")
        for label, title in SUMMARY_LINES:
            surface = self.surfaces[title]
            if title == "Accelerator Catalog and NodePools":
                suffix = " (online skipped)" if self.accelerator_skip else ""
                say(f"{label}{surface.count}{suffix}")
            elif surface.skip and title in COMPLETENESS_SKIPS:
                say(f"{label}(skipped)")
            else:
                notes = ", ".join(self.hold_counts(surface))
                say(f"{label}{surface.count}" + (f" ({notes})" if notes else ""))
        say(f"Incomplete lookups:       {sum(1 for reason in self.unique_reasons() if reason)}")
        say(f"Held updates:             {sum(len(s.held) for s in self.surfaces.values())}")
        say(f"Cooling down:             {sum(len(s.cooling) for s in self.surfaces.values())}")

    def findings_record(self, title: str) -> dict[str, Any]:
        """One surface record of the findings document, its rows keyed by column."""
        surface = self.surfaces[title]
        # Held rows are not findings: they ride beside them, each with its hold.
        extra: dict[str, Any] = {
            "held": [
                {**self.keyed_row(title, line), "hold": hold.record()}
                for line, hold in surface.held
            ]
        }
        if title in COOLDOWN_SURFACES:
            extra["cooling_down"] = [self.keyed_row(title, line) for line in surface.cooling]
        if title == "Python Packages":
            findings: Any = [
                {
                    "name": entry.get("name"),
                    "current": entry.get("version"),
                    "latest": entry.get("latest_version"),
                    "newest": entry.get("newest", ""),
                    "newest_age_days": entry.get("newest_age_days", ""),
                    **({"hold": entry["hold"]} if "hold" in entry else {}),
                }
                for entry in (self.python_outdated or [])
                if isinstance(entry, dict)
            ]
        elif title == "Accelerator Catalog and NodePools":
            extra = {
                "offline_report_markdown": self.accelerator_offline,
                "online_report_markdown": self.accelerator_online,
                **extra,
            }
            findings = []
        else:
            noted = dict(surface.noted)
            findings = []
            for line in surface.results.records():
                row = self.keyed_row(title, line)
                if line in noted:
                    row["hold"] = noted[line].record()
                findings.append(row)
        return lib.findings_surface(
            title, surface.urgency, surface.count, surface.skip, findings, extra
        )

    def keyed_row(self, title: str, line: str) -> dict[str, Any]:
        """One result row keyed by its surface's columns, as the findings document has it.

        A Docker Images row's ``spellings`` is the list of every spelling the
        tree uses for the image.
        """
        row: dict[str, Any] = lib.findings_rows(self.surfaces[title].keys, [line])[0]
        if title == "Docker Images":
            row["spellings"] = (
                [row["image"]] if row["spellings"] == "" else row["spellings"].split(", ")
            )
        return row

    def all_clear(self, complete: bool, findings_path: Path) -> None:
        """No drift: say so (or that the scan is incomplete), with every skip named."""
        say("")
        notes = []
        for label, title in SKIP_NOTE_LABELS:
            if title == "GCO Autopilot Pins" and self.accelerator_skip:
                notes.append(f"Online accelerator catalog skipped: {self.accelerator_skip}")
            if self.surfaces[title].skip:
                notes.append(f"{label}{self.surfaces[title].skip}")
        if self.reasons:
            notes.append(f"Incomplete checks: {self.joined_reasons()}")
        skip_notes = "; ".join(notes)
        held = sum(len(surface.held) for surface in self.surfaces.values())
        cooling = sum(len(surface.cooling) for surface in self.surfaces.values())
        message = (
            "All dependencies are up to date."
            if complete
            else "No drift was found in completed checks, but the scan is incomplete."
        )
        apart = [f"{held} held update(s)"] if held else []
        apart += [f"{cooling} release(s) cooling down"] if cooling else []
        if complete and apart:
            message = f"All dependencies are up to date, apart from {' and '.join(apart)}."
        say(message)
        summary = f"# Dependency Update Report\n\n{message}\n"
        if skip_notes:
            summary += f"\n_Incomplete or skipped checks: {skip_notes}_\n"
        # The rolling issue closes on a run like this one, so the held rows
        # are named where the run is read: the job summary.
        held_section = self.held_section() + self.cooling_section()
        if held_section:
            summary += f"\n{held_section}"
        append_output("GITHUB_STEP_SUMMARY", summary)
        append_output(
            "GITHUB_OUTPUT",
            f"has_drift=false\nscan_complete={str(complete).lower()}\nfindings_path={findings_path}\n",
        )
        say(f"Wrote findings to {findings_path}")

    # -- The Markdown report -----------------------------------------------------

    def report(self, complete: bool, findings_path: Path) -> str:
        generated = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M UTC")
        lines = [
            "# Dependency Update Report",
            "",
            f"_Generated {generated} by the `deps-scan` workflow._",
            "",
            "> [!TIP]",
            "> Reproduce this update list programmatically, on demand: run",
            "> `gco deps scan` from a checkout (add `--nodepools-only` for just the",
            "> accelerator-catalog / NodePool freshness check, `-o json` for a",
            "> machine-readable envelope), or call the `deps_scan` MCP tool from an",
            "> agent session. Surfaces needing AWS credentials or missing host tools",
            "> are skipped and flagged as incomplete, exactly as in this workflow.",
            "",
        ]
        if not complete:
            lines += [
                "> [!WARNING]",
                "> **Incomplete scan.** Zero-count surfaces are provisional, not confirmed current.",
                f"> Recorded failures: {self.joined_reasons()}"
                if self.reasons
                else "> One or more credential-dependent or optional checks were skipped; see the workflow log.",
                "",
            ]
        lines += [
            "## Summary",
            "",
            "| Surface | Status | Urgency |",
            "|---------|--------|---------|",
        ]
        lines += [self.summary_row(title, complete) for title in REPORT_ORDER]
        lines += [
            "",
            "_Urgency is a hint: **act soon** = security or a support/cost deadline;",
            "**routine** = bump at leisure; **informational** = no action yet. Only",
            "surfaces with drift have a detailed section below._",
            "",
        ]
        text = "\n".join(lines) + "\n"
        for title, render in self.section_renderers():
            if self.surfaces[title].count > 0:
                text += render()
        text += self.held_section() + self.cooling_section()
        text += "\n".join([*self.skipped_block(), *self.action_required(findings_path)]) + "\n"
        return text

    def held_section(self) -> str:
        """``## Held Updates``: each row a hold covers, then the drift rows that sit beside one; "" for none."""
        held = [
            (title, line, hold)
            for title in REPORT_ORDER
            for line, hold in self.surfaces[title].held
        ]
        noted = [
            (title, line, hold)
            for title in REPORT_ORDER
            for line, hold in self.surfaces[title].noted
        ]
        if not held and not noted:
            return ""
        lines = [
            "## Held Updates",
            "",
            "Newer versions the scan found and does not count as drift, because a hold",
            "covers them: a deliberate hold from `.github/config/dependency-holds.yaml`,",
            "which applies until its review date, or a version the pinned toolchain",
            "rejects, which the scan re-checks on every run. When a hold's reason has",
            "cleared, take the bump and remove the hold; to keep one past its review",
            "date, extend `review_by` with fresh evidence.",
            "",
        ]
        if held:
            rows = [self._held_row(title, line, hold) for title, line, hold in held]
            header = "Surface|Subject|Current|Held version|Reason|Review by"
            lines += [*emit_md_table(header, rows), ""]
        for title, line, hold in noted:
            row = self.keyed_row(title, line)
            columns = list(row)
            free = ", ".join(
                row[name]
                for name in columns
                if name in OFFER_COLUMNS and row[name] and not hold.covers(row[name])
            )
            lines.append(
                f"- {title} `{row[columns[0]]}`: {hold.version} is held, but the row also offers"
                f" {free}, which no hold covers, so it stays in its section above."
            )
        if noted:
            lines.append("")
        return "\n".join(lines) + "\n"

    def cooling_section(self) -> str:
        """``## Cooling Down``: pins whose newer releases are all younger than the cooldown; "" for none."""
        rows = []
        for title in COOLDOWN_SURFACES:
            for line in self.surfaces[title].cooling:
                row = self.keyed_row(title, line)
                package = row[next(iter(row))]
                where = f" (`{row['graph']}`)" if "graph" in row else ""
                rows.append(
                    f"{title}|`{package}`{where}|{row['current']}|{row['newest']}|{row['newest_age_days']}"
                )
        if not rows:
            return ""
        lines = [
            "## Cooling Down",
            "",
            f"Newer releases younger than the {self.cooldown_days}-day cooldown",
            "(`DEPS_SCAN_COOLDOWN_DAYS`, Dependabot's `cooldown` in `.github/dependabot.yml`),",
            "so not proposed yet and not counted as drift: a release that turns out broken",
            "or compromised is usually pulled within days. A later scan proposes each one",
            "once it is old enough; take one sooner only for a fix you need now.",
            "",
            *emit_md_table("Surface|Package|Current|Newest|Age (days)", rows),
            "",
        ]
        return "\n".join(lines) + "\n"

    def _held_row(self, title: str, line: str, hold: lib.Hold) -> str:
        """One row of the held table: surface, subject, current, held version, reason, review date."""
        row = self.keyed_row(title, line)
        columns = list(row)
        offered = ", ".join(row[name] for name in columns if name in OFFER_COLUMNS and row[name])
        reason = f"{hold.reason} {hold.clears_when}"
        if hold.docs:
            reason += f" See [{hold.docs}](../blob/main/{hold.docs})."
        return (
            f"{title}|`{row[columns[0]]}`|{row['current']}|{hold.version} (offered: {offered})|"
            f"{lib.row_text(reason, 600)}|{hold.review_by or 're-checked on every run'}"
        )

    def summary_row(self, title: str, complete: bool) -> str:
        """One row of the top-of-report table; a surface with drift links to its section."""
        surface = self.surfaces[title]
        label, urgency, shown = "up to date", "—", title
        notes = ", ".join(self.hold_counts(surface))
        if surface.skip:
            label = "skipped"
        elif surface.count > 0:
            label, urgency, shown = (
                f"{surface.count} update(s)" + (f", {notes}" if notes else ""),
                surface.urgency,
                f"[{title}](#{md_anchor(title)})",
            )
        elif not complete:
            label = "no drift found (incomplete scan)" + (f", {notes}" if notes else "")
        elif notes:
            label = notes
        return f"| {shown} | {label} | {urgency} |"

    def section_renderers(self) -> list[tuple[str, Callable[[], str]]]:
        """The detailed sections, in report order (which differs from the summary table's)."""
        return [
            ("Python Packages", self.md_python),
            ("npm Packages", self.md_npm),
            ("Docker Images", self.md_docker),
            ("Helm Charts", self.md_helm),
            ("Deprecated Packages", self.md_deprecated),
            ("EKS Add-ons", self.md_eks_addons),
            ("EKS Kubernetes Version", self.md_eks_kubernetes),
            ("Aurora PostgreSQL Engine", self.md_aurora),
            ("ElastiCache Valkey Engine", self.md_valkey),
            ("Dashboard Region Coordinates", self.md_region_coordinates),
            (
                "EMR Serverless",
                lambda: _table_section(
                    "EMR Serverless", [], "Release|Current|Latest", self.rows("EMR Serverless")
                ),
            ),
            ("Bedrock Default Model", self.md_bedrock),
            ("PCS Slurm Versions", self.md_pcs_slurm),
            ("PCS Lifecycle Scripts and AMIs", self.md_pcs_assets),
            ("HyperPod Health Monitoring Agent", self.md_hyperpod_agent),
            ("Accelerator Catalog and NodePools", self.md_accelerator),
            ("Dockerfile.cli Pins", self.md_dockerfile),
            ("GCO Autopilot Pins", self.md_autopilot),
            ("Pre-commit Hooks", self.md_precommit),
            ("CDK Enum Constants", self.md_cdk_enums),
            ("Python Release", self.md_python_release),
            ("Runner Images", self.md_runner_images),
            ("NVIDIA Run:ai API", self.md_runai),
            ("Ubuntu LTS Base", self.md_ubuntu),
            ("CI Tooling", self.md_ci_tooling),
            ("Version Consistency", self.md_consistency),
            ("Base-image Security Epochs", self.md_epochs),
            ("Suppression Expiries", self.md_suppressions),
            ("Dependency Holds", self.md_dependency_holds),
            (
                "Lockfile Freshness",
                lambda: _table_section(
                    "Lockfile Freshness",
                    [
                        "Direct dependencies whose exact pyproject.toml pin is missing from or",
                        "different in requirements-lock.txt. Regenerate the lock with",
                        "pip-compile --all-extras --strip-extras -o requirements-lock.txt pyproject.toml.",
                    ],
                    "Dependency|Expected|Locked",
                    self.rows("Lockfile Freshness"),
                    "code",
                ),
            ),
        ]

    def rows(self, title: str) -> list[str]:
        return self.surfaces[title].results.rows()

    def displayed(self, title: str, count: int, render: Callable[[list[str]], str]) -> list[str]:
        """Each row re-cut for display, the way the scan's ``while read`` loops rewrote them."""
        return [render(lib.read_fields(row, count)) for row in self.rows(title)]

    def md_python(self) -> str:
        lines = [
            "## Python Packages",
            "",
            "Direct dependencies pinned in `pyproject.toml` (transitive-only drift",
            "is excluded — those versions are controlled by upstream pins and bumping",
            "them ourselves either no-ops or breaks the resolver).",
            "",
            "**Latest** is the newest release at least the cooldown old",
            f"({self.cooldown_days} days, `DEPS_SCAN_COOLDOWN_DAYS`, Dependabot's `cooldown`) that",
            "no hold covers; **Newer, cooling down** is a newer one still inside it.",
            "",
            "| Package | Current | Latest | Newer, cooling down | Ref |",
            "|---------|---------|--------|---------------------|-----|",
            *self._render_outdated(
                "| {name} | {version} | {latest_version} | {cooling} | [PyPI](https://pypi.org/project/{name}/) |"
            ),
            "",
        ]
        return "\n".join(lines) + "\n"

    def md_deprecated(self) -> str:
        rows = self.displayed(
            "Deprecated Packages", 6, lambda f: f"{f[0]}|`{f[1]}`|{f[2]}|{f[3]}|{f[4]}|{f[5]}"
        )
        return _table_section(
            "Deprecated Packages",
            [
                "Pins their maintainers have retired, or releases the index pulled: a PyPI",
                "project the index marks archived, deprecated or quarantined (PEP 792), a",
                "pinned PyPI release that is yanked (PEP 592), an npm version carrying a",
                "deprecation message, and a chart whose newest version sets",
                "`deprecated: true`. Replace a direct dependency (Source `pyproject.toml`,",
                "`<lockfile>, direct` or `charts.yaml: <chart>`) with what its maintainers",
                "name. For a transitive one (Source `via <package>` or `<lockfile>,",
                "transitive`), bump the package that pulls it in once a release of it",
                "drops the dependency. A quarantined project offers no files, so its pin",
                "stops installing; a yanked release still installs from an exact pin, but",
                "its maintainers withdrew it.",
            ],
            "Ecosystem|Package|Version|Source|Status|Detail",
            rows,
        )

    def md_npm(self) -> str:
        rows = self.displayed(
            "npm Packages",
            6,
            lambda f: (
                f"`{f[1]}`|{f[0]}|{f[2]}|{f[3]}|{f'{f[4]} ({f[5]} day(s) old)' if f[4] else '—'}|"
                f"[npm](https://www.npmjs.com/package/{f[0]})"
            ),
        )
        return _table_section(
            "npm Packages",
            [
                "Exact direct pins in every repository-owned `package.json` (the root",
                "tooling graph and `lambda/inference-streaming-proxy`), compared against",
                "each package's `latest` dist-tag. Transitives are excluded — those are",
                "controlled by the lockfiles. **Latest** is the newest release at least the",
                f"cooldown old ({self.cooldown_days} days) that no hold covers. Bump the pin, then",
                "regenerate the graph's `package-lock.json` with the pinned npm.",
            ],
            "Graph|Package|Current|Latest|Newer, cooling down|Ref",
            rows,
        )

    def md_docker(self) -> str:
        rows = self.displayed(
            "Docker Images", 5, lambda f: f"{f[4] or f[0]}|{f[1]}|{f[2]}|{f[3] or '—'}"
        )
        return _table_section(
            "Docker Images",
            [
                "One row per image, naming every spelling the repository uses for it (a",
                "Docker Official Image and its Amazon ECR Public `docker/library` mirror",
                "are one image): move every copy together. **Latest** is the newest tag in",
                "the pin's variant family; **Newest in its line** is the newest tag in the",
                "pin's own major.minor line and variant, the patch to take while the line",
                "itself is held (— when the line has nothing newer than the pin).",
            ],
            "Image|Current|Latest|Newest in its line",
            rows,
        )

    def md_helm(self) -> str:
        rows = self.displayed(
            "Helm Charts",
            4,
            lambda f: (
                f"{f[0]}|{f[1]}|{f[2]}|{f[3]}|[ArtifactHub](https://artifacthub.io/packages/search?ts_query_web={f[1]})"
            ),
        )
        return _table_section("Helm Charts", [], "Chart|Name|Current|Latest|Ref", rows)

    def md_eks_addons(self) -> str:
        return _table_section(
            "EKS Add-ons",
            [
                "**Latest** is the newest build EKS publishes for the `cdk.json` minor in every",
                f"checked Region ({', '.join(EKS_ADDON_REGIONS)}): EKS rolls a build out Region",
                "by Region, and `CreateAddon` fails in a Region that does not publish the pin.",
                "**Note** names a newer build only some Regions publish so far, or the Regions",
                "that do not publish the pin.",
            ],
            "Add-on|Current|Latest|Note",
            self.rows("EKS Add-ons"),
        )

    def md_eks_kubernetes(self) -> str:
        rows = self.displayed(
            "EKS Kubernetes Version", 5, lambda f: f"`{f[0]}`|{f[1]}|{f[2]}|{f[3]}|{f[4]}"
        )
        return _table_section(
            "EKS Kubernetes Version",
            [
                "A `kubernetes_version` row means the minor pinned in `cdk.json` is behind",
                "the latest release still in EKS **standard support**; upgrade before",
                "standard support ends to avoid the extended-support pricing uplift.",
                "A `kube-proxy@<minor>` row is an entry of `EKS_ADDON_KUBE_PROXY_BY_MINOR`",
                "(`gco/stacks/constants.py`, the SageMaker HyperPod mixed-compute add-ons)",
                "whose build is stale for its minor, whose minor left standard support",
                "(retire it), or that is missing for the newest minor HyperPod supports",
                "(add it). A `vpc-cni@<minor>` or `coredns@<minor>` row is a single pin",
                "(`EKS_ADDON_VPC_CNI`, `EKS_ADDON_COREDNS`) that EKS does not publish for",
                "the minor a Region with HyperPod on runs; pick a build both minors",
                "publish. Every build is looked up in each checked Region",
                f"({', '.join(EKS_ADDON_REGIONS)}), and a build proposed is one all of them",
                "publish; **Note** names a newer build only some publish so far. See",
                "`docs/MAINTENANCE.md`.",
            ],
            "Pin|Current|Latest (standard support)|Std support ends|Note",
            rows,
        )

    def md_aurora(self) -> str:
        return _table_section(
            "Aurora PostgreSQL Engine",
            [
                "`AURORA_POSTGRES_VERSION` (`gco/stacks/constants.py`) is behind the newest minor",
                "of its major line that RDS lists and the toolchain accepts: cfn-lint at",
                "`CFN_LINT_VERSION` (`.github/workflows/unit-tests.yml`, E3690) and the template",
                "validation of the locked aws-cdk-lib (`CloudFormation-Validate::E9006`). A newer",
                "minor only RDS lists would fail CI, so it is held by the toolchain and listed",
                "under **Held Updates** with what blocks it.",
            ],
            "Engine|Current|Latest|Action",
            self.rows("Aurora PostgreSQL Engine"),
        )

    def md_valkey(self) -> str:
        return _table_section(
            "ElastiCache Valkey Engine",
            [
                "ElastiCache offers a newer Valkey major than `VALKEY_MAJOR_ENGINE_VERSION`",
                "(`gco/stacks/constants.py`), the major the optional serverless cache runs.",
                "Raising the pin upgrades each deployed cache in place, and a cache cannot go",
                "back to an older major, so check the new major's behavior changes first and",
                "describe them in `docs/UPGRADING.md`.",
            ],
            "Engine|Current|Latest",
            self.rows("ElastiCache Valkey Engine"),
        )

    def md_region_coordinates(self) -> str:
        return _table_section(
            "Dashboard Region Coordinates",
            [
                "The dashboard's Fleet map places each Region from the hand-written",
                "`REGION_COORDINATES` table in `cli/dashboard/regions.py`, and the public",
                "Region list (`/aws/service/global-infrastructure/regions`) disagrees with it.",
                "A public Region without an entry is listed everywhere else in the dashboard",
                "but left off the map: add its metro area's (latitude, longitude), using the",
                "long name and ISO geolocation below to place it. An entry the public list",
                "lacks is a typo or a Region that is gone.",
            ],
            "Region|Where|Finding|Action",
            self.rows("Dashboard Region Coordinates"),
        )

    def md_bedrock(self) -> str:
        return _table_section(
            "Bedrock Default Model",
            [
                "A Bedrock model default configured in `cdk.json` is behind a newer",
                "release in the same model family (a **Latest** row), or Bedrock lists",
                "the foundation model it calls as LEGACY or no longer serves it (a",
                "**Lifecycle** row, act soon; an inference profile is read as the model",
                "it routes to). A LEGACY model still answers until its end of life,",
                "possibly at higher prices from its public extended access date; move",
                "the default to an ACTIVE model before then. For",
                "`bedrock.mission_default_model_id`, `bedrock.codex_default_model_id`",
                "and `bedrock.opencode_default_model_id`, update the value and",
                "re-capture the matching scaffold fixture",
                "(`scripts/capture_scaffold_fixtures.py`). For",
                "`bedrock.capacity_advisor_default_model_id` and",
                "`bedrock.claude_code_default_model_id`, updating the value is enough.",
                "For the embedding keys — `bedrock.embedding_model_id` (Mission memory)",
                "and `vector_store.embedding_model_id` (workload RAG corpus) — stored",
                "vectors are only comparable to vectors from the same model: plan to",
                "re-embed (for the vector store, re-ingest the corpus) or segregate",
                "existing data before adopting the newer model.",
            ],
            "Configuration key|Current|Latest|Lifecycle|Action",
            self.rows("Bedrock Default Model"),
        )

    def md_pcs_slurm(self) -> str:
        return _table_section(
            "PCS Slurm Versions",
            [
                "The Slurm versions the managed AWS PCS backend lets a cluster be created",
                "with (`PCS_SUPPORTED_SLURM_VERSIONS` in `gco/pcs_config.py`) and the",
                'default for new clusters (`PCS_DEFAULTS["managed"]["slurm_version"]`),',
                "against the supported versions and EOL dates in the",
                f"[PCS User Guide]({lib.PCS_SLURM_VERSIONS_URL}). After a version's EOL, PCS no",
                "longer creates clusters with it. Before adding a version, confirm a",
                "cluster on it serves the slurmrestd OpenAPI plugin version every GCO",
                "surface addresses (`gco.slurm_config.SLURM_API_VERSION`); a bump of the",
                "default is a deployed change, so re-run the live release validation",
                "(it deploys and proves the PCS backend).",
            ],
            "Pin|Current|Upstream|Action",
            self.rows("PCS Slurm Versions"),
        )

    def md_pcs_assets(self) -> str:
        return _table_section(
            "PCS Lifecycle Scripts and AMIs",
            [
                "The AWS-maintained node lifecycle scripts the managed PCS node groups",
                "run, pinned to immutable versions in `gco/stacks/pcs_cluster.py` (AWS",
                "publishes new versions beside the old ones in the public",
                "`aws-pcs-repo-<region>` bucket and only moves the `-v1-latest`",
                "aliases), and the AMI families `lambda/pcs-lookup/handler.py` resolves",
                "node images from (the PCS-ready DLAMI base in the public SSM tree and",
                "the sample AMI's OS base). Bump the constant; a change to the scripts or",
                "the image family is a deployed change, so re-run the live release",
                "validation.",
            ],
            "Pin|Current|Latest",
            self.rows("PCS Lifecycle Scripts and AMIs"),
        )

    def md_hyperpod_agent(self) -> str:
        return _table_section(
            "HyperPod Health Monitoring Agent",
            [
                "GCO installs the HyperPod health-monitoring agent from a copy of the",
                "HyperPod team's chart (`aws/sagemaker-hyperpod-cli`,",
                "`helm_chart/HyperPodHelmChart/charts/health-monitoring-agent`): the",
                "DaemonSets in",
                "`lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml`,",
                "and the agent image tag (`HEALTH_MONITORING_AGENT_TAG`) and per-Region ECR",
                "accounts (`HEALTH_MONITORING_AGENT_ACCOUNTS`) in `gco/hyperpod_config.py`.",
                "The DaemonSets select on GCO's `gco.aws/accelerator` node label, which",
                "each HyperPod instance group gets from its type's family in",
                "`gco/config/accelerator_catalog.json`, so upstream's NVIDIA and Neuron",
                "instance-type lists are checked against the catalog: a listed type whose",
                "family the catalog lacks runs the agent for nodes without accelerators,",
                "without its GPU or Neuron checks. A new tag carries the team's detector",
                "fixes and can come with template changes (compare the release's chart",
                "templates); a new Region is one more place HyperPod can be enabled. Apply",
                "the action, then re-run the live release validation (it deploys and",
                "proves the HyperPod backend).",
            ],
            "Pin|Current|Upstream|Action",
            self.rows("HyperPod Health Monitoring Agent"),
        )

    def md_accelerator(self) -> str:
        text = (
            "\n".join(
                [
                    "## Accelerator Catalog and NodePools",
                    "",
                    "The offline check keeps reviewed lifecycle/generation policy, Karpenter",
                    "NodePools, `historical.watch_instance_types`, and the Spot Placement",
                    "Score instance pools synchronized. The online check compares the catalog",
                    "with EC2 across enabled commercial Regions.",
                    "Follow each recommended change; review family metadata before refreshing",
                    "the checked-in catalog.",
                    "",
                ]
            )
            + "\n"
        )
        for report in (self.accelerator_offline, self.accelerator_online):
            if report:
                text += demoted_headings(report) + "\n"
        return text

    def md_dockerfile(self) -> str:
        rows = self.rows("Dockerfile.cli Pins")
        prose = ["Tooling versions pinned as build-time ARGs in `Dockerfile.cli`."]
        if any(
            lib.cut_field(line, 4)
            for line in lib.text_lines(self.surfaces["Dockerfile.cli Pins"].results.text)
        ):
            # Only NODE_VERSION tracks a line: its newest LTS and its own major.
            prose += [
                "For `NODE_VERSION`, **Latest** is the newest release of the newest",
                "active LTS major and **Newest in its line** the newest release of the",
                "pinned major; the other pins compare against their single latest release.",
            ]
            shown = [
                f"`{f[0]}`|{f[1]}|{f[2]}|{f[3] or '—'}"
                for f in (lib.read_fields(row, 4) for row in rows)
            ]
            header = "Pin|Current|Latest|Newest in its line"
        else:
            shown = [f"`{f[0]}`|{f[1]}|{f[2]}" for f in (lib.read_fields(row, 4) for row in rows)]
            header = "Pin|Current|Latest"
        return _table_section("Dockerfile.cli Pins", prose, header, shown)

    def md_autopilot(self) -> str:
        rows = self.displayed(
            "GCO Autopilot Pins", 4, lambda f: f"{f[0]}|`{f[1]}`|{f[2]}|[registry]({f[3]})"
        )
        return _table_section(
            "GCO Autopilot Pins",
            [
                "`gco autopilot`'s dependency surfaces in `cli/autopilot.py`: the",
                "pinned `CLAUDE_CODE_VERSION`, `CODEX_VERSION` and `OPENCODE_VERSION`",
                "agent CLIs (each compared against its npm `latest` dist-tag) and the",
                "launch-time",
                "companion MCP servers",
                "(reported when a package is missing, deprecated, or yanked on its",
                "registry — an unhealthy companion breaks every new session, so treat",
                "it like the removals documented in `gco_mcp/README.md`). When",
                "changing the companion set, update `cli/autopilot.py` and the",
                "`gco_mcp/README.md` tables together; `tests/test_cli_autopilot.py`",
                "enforces the lockstep.",
            ],
            "Surface|Current|Latest / status|Ref",
            rows,
        )

    def md_precommit(self) -> str:
        rows = self.displayed(
            "Pre-commit Hooks", 3, lambda f: f"{f[0]}|`{f[1]}`|`{f[2]}`|[releases]({f[0]}/releases)"
        )
        return _table_section(
            "Pre-commit Hooks",
            [
                "Hook `rev:` pins in `.pre-commit-config.yaml` are behind the latest",
                "tag published by their upstream repos. Bump in `.pre-commit-config.yaml`,",
                "then run `pre-commit autoupdate` locally (or edit by hand) and verify",
                "the hooks still pass.",
            ],
            "Repo|Current|Latest|Ref",
            rows,
        )

    def md_cdk_enums(self) -> str:
        results = self.surfaces["CDK Enum Constants"].results
        # Every row is a LAMBDA_PYTHON_RUNTIME or LAMBDA_NODEJS_RUNTIME row: the
        # runtime constants are series pins with copies across the tree, and
        # check_version_pins.py fails a pull request that moves one alone.
        prose = [
            "Enum-name constants in `gco/stacks/constants.py` are behind the highest",
            "enum member exposed by the installed `aws-cdk-lib`. Update the constant",
            "in `constants.py` so new stacks construct the latest CDK enum.",
            "`LAMBDA_PYTHON_RUNTIME` and `LAMBDA_NODEJS_RUNTIME` are the Python series and",
            "Node.js major the whole tree runs: move each with every copy",
            "`python3 .github/scripts/check_version_pins.py` lists (`.python-version` and",
            "the workflows' `python-version`; `.nvmrc`, `engines.node` and `Dockerfile.cli`",
            "`NODE_VERSION`), since `lint:pins:consistency` fails a pull request that moves",
            "one alone, and add a `docs/UPGRADING.md` note for running deployments.",
        ]
        return _table_section(
            "CDK Enum Constants",
            prose,
            "Constant|CDK enum class|Current|Latest",
            results.rows(),
            "code",
        )

    def md_python_release(self) -> str:
        prose = [
            "A newer stable Python release is available on python.org than the version",
            "encoded by `LAMBDA_PYTHON_RUNTIME`.",
        ]
        release_lines = lib.text_lines(self.surfaces["Python Release"].results.text)
        latest = lib.cut_field(release_lines[0], 3) if release_lines else ""
        enums = self.surfaces["CDK Enum Constants"]
        enum = next(
            (
                [*line.split("|"), "", "", ""][3]
                for line in [*lib.text_lines(enums.results.text), *(row for row, _ in enums.held)]
                if line.split("|")[0] == "LAMBDA_PYTHON_RUNTIME"
            ),
            "",
        )
        series = enum.removeprefix("PYTHON_").replace("_", ".")
        # Once aws-cdk-lib exposes the new series' enum, Lambda no longer holds the series.
        if enum and latest and lib.compare_semver(latest, series) != "older":
            prose += [
                f"`aws-cdk-lib` already exposes `Runtime.{enum}` (the **CDK Enum",
                "Constants** section above), so Lambda is not what holds the series: before",
                "moving it, confirm every compiled package in `requirements-lock.txt` publishes",
                "wheels for the new series. See <https://www.python.org/downloads/>.",
            ]
        else:
            prose += [
                "AWS Lambda may lag the upstream release by a few months — wait for the",
                "matching `Runtime.PYTHON_X_Y` enum to appear in `aws-cdk-lib` (tracked by",
                "the **CDK Enum Constants** section above) before bumping.",
                "See <https://www.python.org/downloads/>.",
            ]
        return _table_section(
            "Python Release", prose, "Surface|Current|Latest", self.rows("Python Release")
        )

    def md_runner_images(self) -> str:
        return _table_section(
            "Runner Images",
            [
                "A `runs-on:` label below is behind a newer **generally-available** image,",
                "or names one upstream has deprecated (a deprecated image is a removal",
                "notice with a date attached). Images still in *preview* are deliberately",
                "not listed here — see the notes under the skipped/collapsed section for",
                "those, since moving to a preview trades a stable CI platform for an",
                "unannounced one. Update the `runs-on:` value in the named workflow job.",
                "See <https://github.com/actions/runner-images#available-images>.",
            ],
            "Label|Current image|Recommended",
            self.rows("Runner Images"),
        )

    def md_runai(self) -> str:
        return _table_section(
            "NVIDIA Run:ai API",
            [
                "`gco capacity runai` reads the routes and fields declared in",
                "`gco/config/runai_api_contract.json`. A row below is a published API",
                "reference version that no longer serves one of them (the reader breaks on",
                "control planes at that version), or a new version that still satisfies the",
                "contract and only needs recording in `reviewed_versions`. See",
                "[docs/RUNAI.md](../blob/main/docs/RUNAI.md#keeping-it-working) and",
                "<https://run-ai-docs.nvidia.com/api>.",
            ],
            "Version|Route|Finding|Action",
            self.rows("NVIDIA Run:ai API"),
        )

    def md_ubuntu(self) -> str:
        return _table_section(
            "Ubuntu LTS Base",
            [
                "The Slinky Slurm images are pinned to an older Ubuntu LTS base than the",
                "newest one that has shipped its first point release, and the registry",
                "already publishes the pinned Slurm version on the newer base. The image",
                "sweep never suggests this move because it compares within a tag's variant",
                "family; changing base is a deliberate step: update `SLURM_IMAGE_TAG` in",
                "`gco/slurm_config.py` and every image tag in `lambda/helm-installer/charts.yaml`",
                "together (the unit suite holds them in lockstep), then re-run the live Slurm",
                "validation before shipping. See <https://endoflife.date/ubuntu> and",
                "<https://github.com/orgs/SlinkyProject/packages>.",
            ],
            "Surface|Current|Latest",
            self.rows("Ubuntu LTS Base"),
        )

    def md_ci_tooling(self) -> str:
        rows = self.displayed(
            "CI Tooling", 4, lambda f: f"{f[0]}|`{f[1]}`|`{f[2]}`|[releases]({f[3]})"
        )
        return _table_section(
            "CI Tooling",
            [
                "Tool versions the workflows install by hand — not `uses:` refs or",
                "Dockerfile `FROM` lines, so Dependabot doesn't watch them. A stale",
                "**Trivy** in particular means the CVE scan silently misses newer",
                "detections; bump the `*_VERSION` env / kind-action inputs in lockstep.",
            ],
            "Tool|Current|Latest|Ref",
            rows,
        )

    def md_consistency(self) -> str:
        return _table_section(
            "Version Consistency",
            [
                "These versions and dependency-management surfaces must move together.",
                "The rows below identify missing coverage or disagreement across runtime,",
                "package, CLI container, pre-commit, and CI pins.",
                "`python3 .github/scripts/check_version_pins.py` reproduces every row but",
                "the npm dependency-management and SageMaker HyperPod ones, and",
                "`lint:pins:consistency` runs it on every pull request.",
            ],
            "What|Pinned values",
            self.rows("Version Consistency"),
        )

    def md_epochs(self) -> str:
        rows = self.displayed(
            "Base-image Security Epochs", 4, lambda f: f"`{f[0]}`|`{f[1]}`|{f[2]}|{f[3]}"
        )
        return _table_section(
            "Base-image Security Epochs",
            [
                "The build-time `*_SECURITY_EPOCH` ARGs bust the CI layer cache so a",
                "fresh OS-security-upgrade layer is built. An epoch older than",
                f"{self.epoch_window[0]} days may be reusing a stale upgrade layer —",
                "bump the date to force a rebuild that pulls current patches.",
            ],
            "Dockerfile|ARG|Epoch|Age (days)",
            rows,
        )

    def md_dependency_holds(self) -> str:
        return _table_section(
            "Dependency Holds",
            [
                "Entries of `.github/config/dependency-holds.yaml` that need an edit: one",
                "that is not a valid hold (it holds nothing until it is fixed), a hold past",
                "its `review_by` date (it no longer applies, so its rows are drift again",
                "above), and a hold that matched no row of a complete scan. See",
                "[docs/MAINTENANCE.md](../blob/main/docs/MAINTENANCE.md#holding-a-dependency-back).",
            ],
            "Surface|Subject|Held version|Review by|Finding|Action",
            self.rows("Dependency Holds"),
        )

    def md_suppressions(self) -> str:
        rows = self.displayed(
            "Suppression Expiries", 4, lambda f: f"`{f[0]}`|`{f[1]}`|{f[2]}|{f[3]}"
        )
        return _table_section(
            "Suppression Expiries",
            [
                "`.trivyignore` / `.pip-audit-ignore` / `.npm-audit-ignore` entries",
                f"expiring within {self.suppression_window[0]} days (the CI validator hard-fails a PR on",
                "the expiry date). Re-evaluate each: drop it if the CVE is fixed upstream,",
                "or extend with a fresh justification if not.",
            ],
            "File|ID|Expires|Days left",
            rows,
        )

    def skipped_block(self) -> list[str]:
        """The collapsed list of every skipped section and incomplete lookup."""
        bullets = []
        for label, title in SKIPPED_BLOCK_LABELS:
            reason = self.accelerator_skip if title == "" else self.surfaces[title].skip
            if reason:
                bullets.append(f"- **{label}:** {reason}")
        if self.reasons:
            bullets += [
                f"- **Incomplete lookup or parse:** {reason}" for reason in self.unique_reasons()
            ]
        if not bullets:
            return []
        return [
            "<details>",
            "<summary>Skipped checks</summary>",
            "",
            *bullets,
            "",
            "</details>",
            "",
        ]

    def action_required(self, findings_path: Path) -> list[str]:
        return [
            "## Action Required",
            "",
            "1. Review changelogs for breaking changes (see the per-row **Ref** links)",
            "2. Follow accelerator findings exactly; review lifecycle/generation metadata",
            "   before running `python scripts/accelerator_catalog.py refresh`",
            "3. Update versions in `pyproject.toml`, manifests, `charts.yaml`, or the",
            "   pinned `*_VERSION` env / ARG values",
            "4. Regenerate `requirements-lock.txt` if Python deps changed",
            "5. Reconcile any **Version Consistency** rows so every copy of a pin agrees",
            "6. Run tests locally to verify compatibility, then open a PR",
            "7. To leave a row on purpose, record why in `docs/MAINTENANCE.md` and add a hold",
            "   with a review date to `.github/config/dependency-holds.yaml`",
            "",
            "The findings below are the same report as JSON, for a script or an agent",
            "session that acts on them: `gco deps scan -o json` returns the document",
            "under `findings`, and every run uploads it as the",
            "`dependency-scan-findings` artifact.",
            "",
            *lib.emit_findings_embed(findings_path),
            "",
            "---",
            "_Automatically created by the `deps-scan` workflow._",
        ]


def main() -> int:
    """Run the scan from the working directory, the root of the checkout to scan."""
    return Scan().run()


if __name__ == "__main__":
    sys.exit(main())
