"""`.github/scripts/dependency_scan.py`: the monthly dependency scan, end to end, in a faked world.

Every registry and AWS API the scan consults is a fake on PATH (``aws``,
``curl``, ``skopeo``, ``helm``, ``pip`` and the ``python3`` the scan runs its
helper programs with) that answers from a catalog of the pins in the tree the
scan is pointed at, built with the scan's own extractors. So by default every
answer is "you are current"; with ``FAKE_DRIFT=1`` every answer is one release
newer than the pin; and each fake has a switch for the failure its section
must survive. The trees are a small hand-built checkout whose pins all agree
(the only way to reach the all-clear exit deterministically), the real
repository, and an empty directory. The scan runs in this process, so the
manifest digests it computes are answered by a stand-in for
``manifest_digest`` and the in-process filters are broken by monkeypatching.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from tests._ci_scripts import REPO_ROOT, load_ci_script

lib = load_ci_script("lib_dependency_scan")
driver = load_ci_script("dependency_scan")

#: 64-hex digests that are obviously fabricated.
DIGEST_A = "1" * 64
DIGEST_B = "2" * 64

#: Every switch the fakes read, cleared before each scan so the host's
#: environment cannot steer a run.
FAKE_SWITCHES = (
    "FAKE_DRIFT", "FAKE_NETWORK", "FAKE_GITHUB", "FAKE_COMPANIONS", "FAKE_REMOTE_COMPANION",
    "FAKE_ENGINE_PACKAGES", "FAKE_NODE_LINE", "FAKE_ENDOFLIFE", "FAKE_PCS_SLURM", "FAKE_HMA",
    "FAKE_AWS", "FAKE_AWS_ADDON", "FAKE_ADDON_MINOR", "FAKE_AWS_K8S", "FAKE_AWS_AURORA",
    "FAKE_AWS_VALKEY", "FAKE_AWS_EMR", "FAKE_EMR_DRIFT", "FAKE_AWS_BEDROCK", "FAKE_BEDROCK_LIFECYCLE", "FAKE_AWS_PCS",
    "FAKE_PCS_DRIFT", "FAKE_REGION_LIST", "FAKE_REGION_DETAILS", "FAKE_HYPERPOD_AMI",
    "FAKE_AWS_PCS_AMI", "FAKE_SKOPEO", "FAKE_HELM", "FAKE_PIP", "FAKE_RUNAI_API", "FAKE_DEPRECATED",
    "FAKE_RUNNER_IMAGES", "FAKE_VERSION_PINS", "FAKE_ACCELERATOR", "FAKE_AWS_CDK", "FAKE_CFN_LINT",
    "FAKE_CDK_LIB", "FAKE_ADDON_LAG", "FAKE_ADDON_REGION", "FAKE_COOLDOWN", "DEPS_SCAN_COOLDOWN_DAYS",
    "GITHUB_TOKEN", "GH_TOKEN", "WORKFLOWS_DIR", "CDK_ENUM_PYTHON", "SUPPRESSION_EXPIRY_WARN_DAYS",
    "SECURITY_EPOCH_STALE_DAYS", "PCS_SLURM_EOL_WARN_DAYS", "FINDINGS_EMBED_MAX_BYTES",
    "HMA_UPSTREAM_RAW_BASE",
)  # fmt: skip

# ── the faked upstream world ────────────────────────────────────────────────

#: One program for every faked tool, dispatching on the name it runs as.
#: Catalog lines are ``kind|key|value`` (see build_catalog); every call is
#: logged to $CALLS as ``<tool> <arguments>`` (curl logs the URL, marked
#: `` [bearer]`` when it carries a token).
FAKE_WORLD = r'''
import datetime, json, os, re, sys

TOOL = os.path.basename(sys.argv[0])
ARGS = sys.argv[1:]


def env(name, default=""):
    return os.environ.get(name) or default


def load_catalog():
    try:
        text = open(os.environ["FAKE_CATALOG"], encoding="utf-8").read()
    except OSError:
        return []
    return [line.split("|", 2) for line in text.splitlines() if line.count("|") >= 2]


CATALOG = load_catalog()
DRIFT = env("FAKE_DRIFT", "0") == "1"


def catalog_get(kind, key):
    return next((value for k, name, value in CATALOG if k == kind and name == key), "")


def catalog_values(kind, key=None):
    return [value for k, name, value in CATALOG if k == kind and (key is None or name == key)]


def catalog_rows(kind):
    return [(name, value) for k, name, value in CATALOG if k == kind]


def bump(value):
    """One release newer: the first integer plus one (v1.37.1 -> v2.37.1)."""
    found = re.fullmatch(r"([^0-9]*)([0-9]+)(.*)", value, re.S)
    return f"{found.group(1)}{int(found.group(2)) + 1}{found.group(3)}" if found else value


def bump_last(value):
    """A patch newer: the last integer plus one (emr-7.14.0 -> emr-7.14.1)."""
    found = re.fullmatch(r"(.*[^0-9])?([0-9]+)([^0-9]*)", value, re.S)
    return f"{found.group(1) or ''}{int(found.group(2)) + 1}{found.group(3)}" if found else value


def answer(kind, key, default=""):
    """The upstream's reply: the pin, or one release newer under FAKE_DRIFT=1."""
    value = catalog_get(kind, key) or default
    return bump(value) if DRIFT and value else value


def json_list(items):
    return "[" + ",".join(f'"{item}"' for item in items) + "]"


def log(line):
    with open(os.environ["CALLS"], "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def version_key(value):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", value)]


def denied(operation):
    sys.stderr.write(f"An error occurred (AccessDeniedException) when calling the {operation} operation\n")
    sys.exit(254)


def option(name):
    return next((ARGS[i + 1] for i in range(len(ARGS) - 1) if ARGS[i] == name), "")


# -- curl ---------------------------------------------------------------------


def curl():
    url = out = write_out = dump = bearer = ""
    index = 0
    while index < len(ARGS):
        arg = ARGS[index]
        if arg in ("-o", "-w", "-D", "-H", "--max-time", "--retry", "--retry-max-time"):
            value = ARGS[index + 1]
            if arg == "-o":
                out = value
            elif arg == "-w":
                write_out = value
            elif arg == "-D":
                dump = value
            elif arg == "-H" and value.startswith("Authorization: Bearer "):
                bearer = value.removeprefix("Authorization: Bearer ")
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            url = arg
            index += 1
    # Authenticated calls carry a marker so a test can prove the token
    # reaches api.github.com and nothing else.
    log(f"curl {url}{' [bearer]' if bearer else ''}")

    def reply(code, body, extra_header=""):
        if dump:
            with open(dump, "w", encoding="utf-8", newline="") as handle:
                handle.write(f"HTTP/2 {code} \r\n" + (f"{extra_header}\r\n" if extra_header else "") + "\r\n")
        if out:
            with open(out, "w", encoding="utf-8", newline="") as handle:
                handle.write(body)
        else:
            sys.stdout.write(body)
        if write_out:
            sys.stdout.write(code)
        return code == "200"

    def finish(code, body, extra_header=""):
        sys.exit(0 if reply(code, body, extra_header) else 1)

    def unreachable():
        if write_out:
            sys.stdout.write("000")
        sys.exit(22)

    def github_gate():
        mode = env("FAKE_GITHUB", "ok")
        if mode == "ratelimit":
            reply("403", '{"message": "API rate limit exceeded."}', "x-ratelimit-remaining: 0")
            sys.exit(0)
        if mode == "refuse-token" and bearer:
            reply("403", '{"message": "Resource not accessible by integration"}', "x-ratelimit-remaining: 57")
            sys.exit(0)

    if env("FAKE_NETWORK", "up") == "down":
        unreachable()
    companions = env("FAKE_COMPANIONS", "healthy")
    if url == "https://mcp.example.test/mcp":
        # A remote companion: curl -sS exits 0 with any HTTP status, and MCP
        # servers answer a plain GET with 405.
        mode = env("FAKE_REMOTE_COMPANION", "up")
        if mode in ("dns", "down"):
            sys.stdout.write("000")
            sys.exit(6 if mode == "dns" else 7)
        if write_out:
            sys.stdout.write("404" if mode == "gone" else "405")
        sys.exit(0)
    if re.fullmatch(r".*pypi\.org/pypi/.*/json", url):
        package = url.split("pypi.org/pypi/", 1)[1].removesuffix("/json")
        known = catalog_get("pypi", package)
        if not known and companions == "unreachable":
            unreachable()
        if not known and companions == "missing":
            reply("404", '{"message": "Not Found"}')
            sys.exit(0)
        yanked = "true" if not known and companions == "unhealthy" else "false"
        finish("200", f'{{"info": {{"version": "{answer("pypi", package, "1.0.0")}"}}, "urls": [{{"yanked": {yanked}}}]}}')
    if re.fullmatch(r".*pypi\.org/simple/[^/]+/", url):
        deprecated_pypi(url.split("pypi.org/simple/", 1)[1].rstrip("/"), reply, finish)
    if re.fullmatch(r".*registry\.npmjs\.org/[^/]+/[0-9][^/]*", url):
        deprecated_npm(url.split("registry.npmjs.org/", 1)[1], reply, finish)
    if re.fullmatch(r".*registry\.npmjs\.org/[^/]+", url):
        npm_document(url, finish)
    if re.fullmatch(r".*registry\.npmjs\.org/.*/latest", url):
        package = url.split("registry.npmjs.org/", 1)[1].removesuffix("/latest").replace("%2F", "/")
        known = catalog_get("npm", package)
        if package in ("@anthropic-ai/claude-code", "@openai/codex", "opencode-ai") and env("FAKE_ENGINE_PACKAGES", "ok") == "deprecated":
            finish("200", '{"version": "9.9.9", "deprecated": "this engine has moved to a new package"}')
        if not known and companions == "unreachable":
            unreachable()
        if not known and companions == "missing":
            reply("404", '{"error": "Not found"}')
            sys.exit(0)
        if not known and companions == "unhealthy":
            finish("200", '{"version": "1.0.0", "deprecated": "use the maintained fork instead"}')
        finish("200", f'{{"version": "{answer("npm", package, "1.0.0")}"}}')
    if re.fullmatch(r".*raw\.githubusercontent\.com/aws-cloudformation/cfn-lint/[^/]+/src/.*/engine_version\.json", url):
        cfn_lint_versions(url, reply, finish)
    if re.fullmatch(r".*api\.github\.com/repos/[^/]+/[^/]+/releases\?per_page=[0-9]+", url):
        # Newest first, as the API lists them: a new major, a new patch, the
        # pin itself, and a pre-release the scan must pass over.
        github_gate()
        pin = catalog_get("github-release", url.split("api.github.com/repos/", 1)[1].split("/releases", 1)[0])
        releases = [{"tag_name": tag, "draft": False, "prerelease": False} for tag in (bump(pin), bump_last(pin), pin)]
        finish("200", json.dumps([{"tag_name": "v99.0.0rc1", "draft": False, "prerelease": True}, *releases]))
    if re.fullmatch(r".*api\.github\.com/repos/.*/releases/latest", url):
        github_gate()
        repo = url.split("api.github.com/repos/", 1)[1].removesuffix("/releases/latest")
        finish("200", f'{{"tag_name": "{answer("github-release", repo, "v1.0.0")}"}}')
    if re.fullmatch(r".*api\.github\.com/repos/.*/commits/.*", url):
        # A branch head. Under drift the branch has moved on: every hex
        # digit rotates, so the reply is a different commit of one shape.
        github_gate()
        repo = url.split("api.github.com/repos/", 1)[1].split("/commits/", 1)[0]
        sha = catalog_get("github-commit", repo)
        if DRIFT:
            sha = sha.translate(str.maketrans("0123456789abcdef", "123456789abcdef0"))
        finish("200", f'{{"sha": "{sha}"}}')
    if re.fullmatch(r".*api\.github\.com/repos/.*/tags.*", url):
        github_gate()
        repo = url.split("api.github.com/repos/", 1)[1].split("/tags", 1)[0]
        if repo == "aws/aws-cli":
            # The scan only accepts 2.x.y tags for the AWS CLI, so "newer"
            # has to stay inside the major.
            tag = catalog_get("github-tags", repo)
            tag = bump_last(tag) if DRIFT else tag
        else:
            tag = answer("github-tags", repo, "v1.0.0")
        finish("200", f'[{{"name": "{tag}"}}, {{"name": "nightly"}}, {{"name": "v0.0.1"}}]')
    if url.endswith("nodejs/Release/main/schedule.json"):
        major = answer("node-lts", "major", "24")
        finish(
            "200",
            f'{{"v{major}": {{"lts": "2020-10-01", "end": "2999-04-30"}}, "v9999": {{"lts": "2999-01-01"}},'
            ' "v1": {"lts": "2010-01-01", "end": "2011-01-01"}}',
        )
    if url.endswith("nodejs.org/dist/index.json"):
        # Newest first, as upstream. Under drift the pinned major also has a
        # newer patch, unless FAKE_NODE_LINE=current keeps it at the pin.
        line = catalog_get("node", "dist")
        if DRIFT and line and env("FAKE_NODE_LINE", "newer") != "current":
            line = bump_last(line)
        finish(
            "200",
            f'[{{"version": "{answer("node", "dist", "v24.0.0")}"}}, {{"version": "{line or "v24.0.0"}"}},'
            ' {"version": "v1.0.0"}]',
        )
    if re.fullmatch(r".*dl\.k8s\.io/release/stable-.*\.txt", url):
        minor = url.split("stable-", 1)[1].removesuffix(".txt")
        finish("200", answer("k8s-stable", minor, f"v{minor}.0"))
    if re.fullmatch(r".*endoflife\.date/api/.*\.json", url):
        if env("FAKE_ENDOFLIFE", "up") == "down":
            unreachable()
        product = url.split("endoflife.date/api/", 1)[1].removesuffix(".json")
        cycle = answer("endoflife", product, "1.0")
        # Every cycle is an LTS past its first point release.
        finish(
            "200",
            f'[{{"cycle": "{cycle}", "latest": "{cycle}.1", "lts": true, "releaseDate": "2020-01-01", "eol": false}}]',
        )
    if url.endswith("docs.aws.amazon.com/pcs/latest/userguide/slurm-versions.html"):
        pcs_page(reply, finish)
    if re.fullmatch(r".*raw\.githubusercontent\.com/aws/sagemaker-hyperpod-cli/.*/helm_chart/.*", url):
        hma_files(url, reply, finish)
    reply("404", "")
    sys.exit(0)


def aurora_versions(accepted_newest):
    """The Aurora PostgreSQL minors a linter lists: the pin, its patch and (when it accepts it) the next major."""
    current = catalog_get("aurora", "current")
    return [current, bump_last(current)] + ([bump(current)] if accepted_newest else [])


def cfn_lint_versions(url, reply, finish):
    """cfn-lint's engine_version.json at one tag: retired versions first, as upstream writes them.

    The newest minor RDS lists under drift is listed everywhere by default;
    FAKE_CFN_LINT=lagging leaves it out of the pinned release only,
    =unlisted out of every release; =fail refuses every file, =fail-newer
    the files of the releases newer than the pin.
    """
    mode = env("FAKE_CFN_LINT", "ok")
    tag = url.split("/aws-cloudformation/cfn-lint/", 1)[1].split("/", 1)[0]
    pinned = tag == catalog_get("github-release", "aws-cloudformation/cfn-lint")
    if mode == "fail" or (mode == "fail-newer" and not pinned):
        reply("404", "")
        sys.exit(22)
    accepted = DRIFT and mode != "unlisted" and not (pinned and mode in ("lagging", "fail-newer"))
    retired = {"if": {"properties": {"Engine": {"const": "aurora-postgresql"}, "EngineVersion": {"enum": ["9.6"]}}}, "then": False}
    listed = {
        "if": {"properties": {"Engine": {"const": "aurora-postgresql"}, "EngineVersion": {"type": ["string", "number"]}}},
        "then": {"properties": {"EngineVersion": {"enum": aurora_versions(accepted)}}},
    }
    other = {"if": {"properties": {"Engine": {"const": "aurora-mysql"}}}, "then": {"properties": {"EngineVersion": {"enum": ["8.0"]}}}}
    finish("200", json.dumps({"allOf": [other, retired, listed], "description": "engine versions"}))


#: An upload time far outside any cooldown.
LONG_AGO = "2026-01-01T00:00:00.000000Z"


def newer_releases(version):
    """The releases after a pin under drift, with their upload times.

    One release newer, uploaded long ago. FAKE_COOLDOWN=young uploads it a day
    ago (and PyPI lists it even without drift); =mixed also has the pin's next
    patch, uploaded long ago (the release to propose); =mixed-old has both
    uploaded long ago; =undated gives the newer release no time.
    """
    mode = env("FAKE_COOLDOWN", "old")
    young = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    newer = [(bump(version), {"young": young, "mixed": young, "undated": None}.get(mode, LONG_AGO))]
    return ([(bump_last(version), LONG_AGO)] if mode in ("mixed", "mixed-old") else []) + newer


def npm_document(url, finish):
    """A package's full npm document: its versions and the time each was published.

    The pin, and under drift the releases after it (see newer_releases).
    FAKE_COOLDOWN=fail refuses the document.
    """
    if env("FAKE_COOLDOWN") == "fail":
        sys.exit(22)
    name = url.split("registry.npmjs.org/", 1)[1].replace("%2F", "/")
    pin = catalog_get("npm", name)
    released = [(pin, LONG_AGO)] + (newer_releases(pin) if DRIFT else [])
    finish(
        "200",
        json.dumps(
            {
                "name": name,
                "versions": {version: {"name": name, "version": version} for version, _ in released},
                "time": {"created": LONG_AGO, **{version: stamp for version, stamp in released if stamp}},
            }
        ),
    )


def deprecated_pypi(name, reply, finish):
    """A project's JSON Simple API page, its pinned release's file from the catalog.

    Every project is active and its pin a live release; FAKE_DRIFT=1 archives
    every project; FAKE_DEPRECATED=yanked yanks the pinned release,
    =quarantined quarantines the project (which then lists no files),
    =malformed answers HTML and =fail refuses.
    """
    mode = env("FAKE_DEPRECATED", "ok")
    if mode == "fail":
        reply("404", "")
        sys.exit(22)
    if mode == "malformed":
        finish("200", "<html><body>not the JSON form</body></html>")
    # The pinned release, then (under drift) the releases after it, each
    # with its PEP 700 upload time.
    version = catalog_get("pylock", name) or catalog_get("pydep", name) or catalog_get("pypi", name)
    yanked = "broken wheel metadata" if mode == "yanked" else False
    files = [{"filename": f"{name}-{version}.tar.gz", "yanked": yanked, "upload-time": LONG_AGO}] if version else []
    for newer, stamp in newer_releases(version) if (DRIFT or env("FAKE_COOLDOWN") == "young") and version else []:
        files.append({"filename": f"{name}-{newer}.tar.gz", "yanked": False, **({"upload-time": stamp} if stamp else {})})
    status = {"status": "active"}
    if DRIFT:
        status = {"status": "archived", "reason": f"moved to {name}-ng"}
    if mode == "quarantined":
        status, files = {"status": "quarantined"}, []
    finish("200", json.dumps({"meta": {"api-version": "1.4"}, "name": name, "project-status": status, "files": files}))


def deprecated_npm(path, reply, finish):
    """One version's npm document; FAKE_DRIFT=1 deprecates every version, FAKE_DEPRECATED fails or garbles it."""
    mode = env("FAKE_DEPRECATED", "ok")
    if mode == "fail":
        reply("404", "")
        sys.exit(22)
    if mode == "malformed":
        finish("200", "{}")
    encoded, version = path.rsplit("/", 1)
    name = encoded.replace("%2F", "/")
    document = {"name": name, "version": version}
    if DRIFT:
        document["deprecated"] = f"use {name}-ng instead"
    finish("200", json.dumps(document))


def pcs_page(reply, finish):
    """The PCS User Guide's two version tables, built from the tree's supported versions.

    FAKE_DRIFT=1 adds a newer supported version; FAKE_PCS_SLURM=eol brings
    the default's EOL inside the warning window; =expiring adds a listed
    version that expires soon; =unsupported moves the oldest listed version to
    the unsupported table; =no-table answers a page without a table.
    """
    mode = env("FAKE_PCS_SLURM", "ok")
    if mode == "no-table":
        reply("200", "<html><body><p>Slurm versions in AWS PCS</p></body></html>")
        sys.exit(0)
    default = catalog_get("pcs-slurm", "default")
    listed = sorted(catalog_values("pcs-slurm", "supported"), key=version_key)
    soon_date = datetime.date.today() + datetime.timedelta(days=30)
    soon = f"{soon_date.month}/{soon_date.day}/{soon_date.year}"
    tail = "<td>1.0.0-1</td><td>aws-pcs-sample_ami-al2023-x86_64</td></tr>"
    supported = ""
    unsupported = "<tr><td>20.11</td><td>11/1/2020</td><td>5/1/2021</td><td>5/31/2022</td></tr>"
    for version in listed:
        eol = soon if mode == "eol" and version == default else "12/31/2999"
        if mode == "unsupported" and version == listed[0]:
            unsupported += f"<tr><td>{version}</td><td>1/1/2020</td><td>6/1/2020</td><td>6/30/2021</td></tr>"
        else:
            supported += f"<tr><td>{version}</td><td>1/1/2020</td><td>6/1/2020</td><td>{eol}</td>{tail}"
    if DRIFT:
        supported = f"<tr><td>{bump(listed[-1])}</td><td>1/1/2026</td><td>6/1/2026</td><td>12/31/2999</td>{tail}" + supported
    if mode == "expiring":
        supported += f"<tr><td>20.99</td><td>1/1/2020</td><td>6/1/2020</td><td>{soon}</td>{tail}"
    head = "<tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th>"
    finish(
        "200",
        "<html><body><h2>Supported Slurm versions in AWS PCS</h2><table>"
        f"{head}<th>Minimum compatible AWS PCS agent version</th><th>Supported AWS PCS sample AMIs</th></tr>"
        f"{supported}</table><h2>Unsupported Slurm versions in AWS PCS</h2><table>{head}</tr>{unsupported}"
        "</table></body></html>",
    )


#: The values-file list each DaemonSet of the upstream template takes its
#: types from, and the accelerator of the catalog families it lists.
HMA_VALUES_KEYS = {
    "health-monitoring-agent": ("nvidiaInstanceTypes", "nvidia"),
    "health-monitoring-agent-non-nvidia": ("neuronInstanceTypes", "neuron"),
}


def hma_daemonset(name, selector, operator="In"):
    """One DaemonSet of the upstream chart's template, its types written from ``selector``."""
    mode = env("FAKE_HMA", "ok")
    body = (
        f"---\napiVersion: apps/v1\nkind: DaemonSet\nmetadata:\n  name: {name}\n"
        "  namespace: {{ .Values.namespace }}\nspec:\n  template:\n    spec:\n      affinity:\n"
        "        nodeAffinity:\n          requiredDuringSchedulingIgnoredDuringExecution:\n"
        "            nodeSelectorTerms:\n              - matchExpressions:\n"
    )
    if mode == "no-lists":
        body += "                  - key: gco.aws/capacity-provider\n                    operator: Exists\n"
    else:
        body += (
            "                  - key: node.kubernetes.io/instance-type\n"
            f"                    operator: {operator}\n                    values:\n"
            f"                      {{{{- toYaml {selector} | nindent 22 }}}}\n"
        )
    return body + (
        f"      containers:\n        - name: {name}\n"
        '          image: {{ include "health-monitoring-agent.imageUri" . }}\n'
    )


def hma_values():
    """The chart's values file: one type of each of the tree's catalog families, by accelerator."""
    mode = env("FAKE_HMA", "ok")
    lists = {
        accelerator: [f"ml.{family}.48xlarge" for family in catalog_values("hma-family", accelerator)]
        for _key, accelerator in HMA_VALUES_KEYS.values()
    }
    if mode == "reclassified":
        nvidia, neuron = lists["nvidia"], lists["neuron"]
        lists = {"nvidia": [neuron[0], *nvidia[1:]], "neuron": [nvidia[0], *neuron[1:]]}
    text = 'namespace: "aws-hyperpod"\nimageTag: ""\n'
    for daemonset, (key, accelerator) in HMA_VALUES_KEYS.items():
        text += f"# Instance types that run the {daemonset} DaemonSet.\n{key}:\n"
        for index, itype in enumerate(lists[accelerator]):
            if index == 0 and DRIFT:
                text += f"  - {bump(itype)}\n"
            text += f"  - {itype}\n"
    return text


def hma_files(url, reply, finish):
    """The HyperPod team's chart: the template, the values file, the helpers and the readme.

    The template takes its instance-type lists from the values file, as the
    chart does since the 1.0.3557.0 agent release. FAKE_DRIFT=1 adds one
    type to each list (the first, one generation newer: a family the
    catalog lacks), a third DaemonSet, bumps the tag and adds a Region;
    FAKE_HMA=reclassified moves the head of each list to the other list;
    =account-moved changes the first Region's account; =region-dropped leaves
    the last Region out; =no-lists answers a template without the
    affinities; =fail refuses every file.
    """
    mode = env("FAKE_HMA", "ok")
    if mode == "fail":
        reply("404", "")
        sys.exit(22)
    if url.endswith("templates/health-monitoring-agent.yaml"):
        template = "".join(
            hma_daemonset(daemonset, f".Values.{key}")
            for daemonset, (key, _accelerator) in HMA_VALUES_KEYS.items()
        )
        if DRIFT:
            template += hma_daemonset(
                "health-monitoring-agent-non-accelerated",
                "(concat .Values.nvidiaInstanceTypes .Values.neuronInstanceTypes)",
                operator="NotIn",
            )
        finish("200", template.rstrip("\n"))
    if url.endswith("health-monitoring-agent/values.yaml"):
        finish("200", hma_values().rstrip("\n"))
    if url.endswith("templates/_helpers.tpl"):
        tag = answer("hma-tag", "default", "1.0.0.0_1.0.0.0")
        finish(
            "200",
            '{{- define "health-monitoring-agent.imageUri" -}}\n'
            f'{{{{- $imageTag := .Values.imageTag | default "{tag}" -}}}}\n{{{{- end }}}}',
        )
    if url.endswith("readme.md"):
        tag = catalog_get("hma-tag", "default")
        rows = "- **Supported Regions and their ECR URIs**:\n"
        regions = catalog_rows("hma-region")
        first = True
        for region, account in regions:
            if mode == "region-dropped" and region == regions[-1][0]:
                continue
            if first:
                first = False
                if mode == "account-moved":
                    account = "999999999999"
            rows += f"  {region} (Some Region):      {account}.dkr.ecr.{region}.amazonaws.com/hyperpod-health-monitoring-agent:{tag}\n"
        if DRIFT:
            rows += f"  eu-south-2 (Europe (Spain)):      111122223333.dkr.ecr.eu-south-2.amazonaws.com/hyperpod-health-monitoring-agent:{tag}\n"
        finish("200", rows)
    reply("404", "")
    sys.exit(22)


# -- aws ------------------------------------------------------------------------


def aws():
    log("aws " + " ".join(ARGS))
    command = " ".join(ARGS[:2])
    if command == "sts get-caller-identity":
        if env("FAKE_AWS", "ok") == "none":
            sys.exit(255)
        print('{"Account": "111122223333"}')
    elif command == "eks describe-addon-versions":
        addon_versions()
    elif command == "eks describe-cluster-versions":
        mode = env("FAKE_AWS_K8S", "ok")
        if mode == "fail":
            denied("DescribeClusterVersions")
        if mode == "empty":
            print('{"clusterVersions": []}')
            sys.exit(0)
        if mode == "blank":
            sys.exit(0)
        # Standard support spans the pinned minor and the two before it.
        current = catalog_get("k8s", "current")
        older = ""
        found = re.fullmatch(r"([0-9]+)\.([0-9]+)", current)
        if found:
            major, minor = found.group(1), int(found.group(2))
            older = (
                f', {{"clusterVersion": "{major}.{minor - 1}", "endOfStandardSupportDate": "2026-09-15T00:00:00+00:00"}},'
                f' {{"clusterVersion": "{major}.{minor - 2}", "endOfStandardSupportDate": "2026-05-15T00:00:00+00:00"}}'
            )
        print(
            f'{{"clusterVersions": [{{"clusterVersion": "{current}", "endOfStandardSupportDate": "2027-01-15T00:00:00+00:00"}},'
            f' {{"clusterVersion": "{answer("k8s", "current", "1.37")}", "endOfStandardSupportDate": "2028-01-15T00:00:00+00:00"}}{older}]}}'
        )
    elif command == "rds describe-db-engine-versions":
        # The pin; under drift also its patch and the next major. =older
        # lists only a minor older than the pin, which RDS no longer offers.
        mode = env("FAKE_AWS_AURORA", "ok")
        if mode == "invalid":
            print("unavailable")
            sys.exit(0)
        current = catalog_get("aurora", "current")
        if mode == "older":
            print(current.split(".")[0] + ".0")
            sys.exit(0)
        print("\t".join([current] + ([bump_last(current), bump(current)] if DRIFT else [])))
    elif command == "elasticache describe-cache-engine-versions":
        # Every Valkey release, oldest first: an older major and two minors of
        # the pinned one, then the next major under FAKE_DRIFT=1.
        if env("FAKE_AWS_VALKEY", "ok") == "invalid":
            print("None")
            sys.exit(0)
        current = catalog_get("valkey", "current")
        versions = ["7.2", f"{current}.0", f"{current}.1"] + ([f"{bump(current)}.0"] if DRIFT else [])
        print("\t".join(versions))
    elif command == "emr list-release-labels":
        emr()
    elif command == "bedrock list-inference-profiles":
        if env("FAKE_AWS_BEDROCK", "ok") == "empty":
            print('{"inferenceProfileSummaries": []}')
            sys.exit(0)
        entries = []
        for pid in sorted(set(catalog_values("bedrock-profile"))):
            entries.append(f'{{"inferenceProfileId": "{pid}", "status": "ACTIVE"}}')
            if DRIFT:
                entries.append(f'{{"inferenceProfileId": "{bump(pid)}", "status": "ACTIVE"}}')
                entries.append(f'{{"inferenceProfileId": "{bump(bump(pid))}", "status": "LEGACY"}}')
        print('{"inferenceProfileSummaries": [' + ",".join(entries) + "]}")
    elif command == "bedrock list-foundation-models":
        if env("FAKE_AWS_BEDROCK", "ok") == "empty":
            print('{"modelSummaries": []}')
            sys.exit(0)
        entries = []
        for mid in sorted(set(catalog_values("bedrock-embedding"))):
            entries.append(f'{{"modelId": "{mid}", "modelLifecycle": {{"status": "ACTIVE"}}}}')
            if DRIFT:
                entries.append(f'{{"modelId": "{bump(mid)}", "modelLifecycle": {{"status": "ACTIVE"}}}}')
        print('{"modelSummaries": [' + ",".join(entries) + "]}")
    elif command == "bedrock get-foundation-model":
        bedrock_lifecycle(option("--model-identifier"))
    elif command == "s3api list-objects-v2":
        pcs_scripts()
    elif command == "ssm get-parameters-by-path":
        ssm(option("--path"))
    elif command == "ec2 describe-images":
        # Amazon's PCS sample AMIs: the pinned OS base on both architectures,
        # plus a newer release of the same OS under drift.
        if env("FAKE_AWS_PCS_AMI", "ok") == "fail":
            denied("DescribeImages")
        family = catalog_get("pcs-ami", "sample")
        names = [f"aws-pcs-sample_ami-{family}-x86_64-2026-01-01T00-00-00.000Z", f"aws-pcs-sample_ami-{family}-arm64-2026-01-01T00-00-00.000Z"]
        if DRIFT:
            names.append(f"aws-pcs-sample_ami-{bump(family)}-x86_64-2026-06-01T00-00-00.000Z")
        print(json_list(names))


def bedrock_lifecycle(model):
    """GetFoundationModel for a foundation model of the tree's defaults: its lifecycle.

    As Bedrock does, it answers "Model not found." for an inference-profile id
    and refuses an id no default names. ACTIVE with null times, the API's
    answer for a current model; under FAKE_DRIFT=1 LEGACY with every time.
    FAKE_BEDROCK_LIFECYCLE=fail refuses the read, =retired answers that the
    model reached its end of life, =undated answers LEGACY without times (an
    AWS CLI older than the time fields prints that), and =reshaped a
    lifecycle without a status.
    """
    known = {pid.split(".", 1)[-1] for pid in catalog_values("bedrock-profile")}
    known |= set(catalog_values("bedrock-embedding"))
    refusal = "An error occurred ({}) when calling the GetFoundationModel operation: {}\n"
    if model.split(".", 1)[0] in ("global", "us", "eu", "apac"):
        sys.stderr.write(refusal.format("ResourceNotFoundException", "Model not found."))
        sys.exit(254)
    if model not in known:
        sys.stderr.write(refusal.format("ValidationException", "The provided model identifier is invalid."))
        sys.exit(254)
    mode = env("FAKE_BEDROCK_LIFECYCLE", "ok")
    if mode == "fail":
        denied("GetFoundationModel")
    if mode == "retired":
        sys.stderr.write(refusal.format(
            "ResourceNotFoundException",
            "This model version has reached the end of its life. Use an active model version instead.",
        ))
        sys.exit(254)
    lifecycle = {
        "status": "ACTIVE", "startOfLifeTime": "2026-01-01T00:00:00+00:00",
        "legacyTime": None, "publicExtendedAccessTime": None, "endOfLifeTime": None,
    }
    if mode == "reshaped":
        lifecycle = {"state": "ACTIVE"}
    elif mode == "undated":
        lifecycle = {"status": "LEGACY"}
    elif DRIFT:
        lifecycle.update(
            status="LEGACY", legacyTime="2026-07-08T08:00:00+00:00",
            publicExtendedAccessTime="2026-10-08T08:00:00+00:00", endOfLifeTime="2027-01-08T08:00:00+00:00",
        )
    print(json.dumps({"modelDetails": {"modelId": model, "modelLifecycle": lifecycle}}))


def addon_versions():
    """Every build EKS publishes of one add-on for one minor in one Region, newest first.

    Tab-separated, as --output text prints a list: the pin (kube-proxy's is
    the tree's pin for the minor asked about), and under drift one release
    newer first. FAKE_AWS_ADDON=invalid answers None everywhere;
    FAKE_ADDON_REGION=<region> refuses the read in that Region alone.
    FAKE_ADDON_LAG=newer adds a newer patch build in us-east-1 alone; =pin
    lists the pin in us-east-1 alone, the other Regions an older build. For
    vpc-cni and coredns at another minor than cdk.json's (the one a HyperPod
    Region runs), FAKE_ADDON_MINOR=unpublished lists one release newer
    instead of the pin and =fail refuses the read.
    """
    name, minor, region = option("--addon-name"), option("--kubernetes-version"), option("--region")
    if env("FAKE_AWS_ADDON", "ok") == "invalid":
        print("None")
        sys.exit(0)
    mode = env("FAKE_ADDON_MINOR", "ok") if name in ("vpc-cni", "coredns") and minor != catalog_get("k8s", "current") else "ok"
    if mode == "fail" or env("FAKE_ADDON_REGION") == region:
        denied("DescribeAddonVersions")
    pin = (catalog_get("kube-proxy", minor) or f"v{minor}.0-eksbuild.1") if name == "kube-proxy" else catalog_get("eks-addon", name) or "v1.0.0-eksbuild.1"
    builds = [bump(pin)] if mode == "unpublished" else ([bump(pin)] if DRIFT else []) + [pin]
    lag = env("FAKE_ADDON_LAG")
    if lag == "newer" and region == "us-east-1":
        builds.insert(0, bump_last(builds[0]))
    if lag == "pin":
        older = pin.rsplit(".", 1)[0] + ".0"
        builds = [*builds, older] if region == "us-east-1" else [*(b for b in builds if b != pin), older]
    print("\t".join(builds))


def emr():
    """Two pages, as the real API answers: classic labels first, the Spark-runtime family last."""
    current = catalog_get("emr", "current")
    token = option("--next-token")
    mode = env("FAKE_AWS_EMR", "ok")
    if mode == "empty":
        sys.exit(0)
    if not token:
        if mode == "unparseable":
            print('{"ReleaseLabels": ["emr-preview", "emr-spark-8.0-preview"]}')
            sys.exit(0)
        labels = [current, "emr-7.0.0-preview"]
        if DRIFT and env("FAKE_EMR_DRIFT", "patch") == "patch":
            labels.append(bump_last(current))
        print('{"ReleaseLabels": [' + ", ".join(f'"{label}"' for label in labels) + '], "NextToken": "emr-page-two"}')
    elif token == "emr-page-two":
        labels = ["emr-5.9.0"]
        if DRIFT:
            labels.append("emr-spark-" + bump(current).removeprefix("emr-").removeprefix("spark-"))
        print('{"ReleaseLabels": [' + ", ".join(f'"{label}"' for label in labels) + "]}")


def pcs_scripts():
    """The public aws-pcs-repo bucket: every pinned script, its sidecar and the moving alias.

    Under drift a patch newer (or, with FAKE_PCS_DRIFT=major, a new major)
    sits beside it. FAKE_AWS_PCS=fail refuses the listing, =empty answers an
    empty prefix, =aliases-only lists only the aliases.
    """
    mode = env("FAKE_AWS_PCS", "ok")
    if mode == "fail":
        sys.stderr.write("An error occurred (AccessDenied) when calling the ListObjectsV2 operation\n")
        sys.exit(254)
    if mode == "empty":
        print("null")
        sys.exit(0)
    prefix = option("--prefix")
    keys = []
    for base, version in catalog_rows("pcs-script"):
        keys += [f"{prefix}{base}-v1-latest.sh", f"{prefix}{base}-v1-latest.sha256"]
        if mode == "aliases-only":
            continue
        keys += [f"{prefix}{base}-v{version}.sh", f"{prefix}{base}-v{version}.sha256"]
        if DRIFT:
            newer = bump(version) if env("FAKE_PCS_DRIFT", "patch") == "major" else bump_last(version)
            keys.append(f"{prefix}{base}-v{newer}.sh")
    print(json_list(keys))


def ssm(path):
    if path == "/aws/service/global-infrastructure/regions":
        # One parameter per Region whose value is the code, plus a Region the
        # fixture's table lacks under drift. FAKE_REGION_LIST=fail refuses the
        # read; =empty answers no Regions; =stale leaves us-west-2 out.
        mode = env("FAKE_REGION_LIST", "ok")
        if mode == "fail":
            denied("GetParametersByPath")
        if mode == "empty":
            print("[]")
            sys.exit(0)
        codes = [code for code in catalog_values("region", "code") if not (mode == "stale" and code == "us-west-2")]
        print(json_list(codes + (["ap-southeast-7"] if DRIFT else [])))
    elif path.startswith("/aws/service/global-infrastructure/regions/"):
        # One Region's leaves, as [Name, Value] pairs.
        if env("FAKE_REGION_DETAILS", "ok") == "fail":
            sys.stderr.write("An error occurred (ThrottlingException) when calling the GetParametersByPath operation\n")
            sys.exit(254)
        print(
            f'[["{path}/longName","Asia Pacific (Thailand)"],["{path}/geolocationCountry","TH"],'
            f'["{path}/geolocationRegion","TH-10"],["{path}/partition","aws"]]'
        )
    elif path.startswith("/aws/service/sagemaker-hyperpod/ami/"):
        # An EKS leaf per minor HyperPod supports (cdk.json's and the two
        # before it, the next one under drift) beside the Slurm leaf.
        # FAKE_HYPERPOD_AMI=trailing stops one minor short of cdk.json's,
        # =unpinned two short; =empty answers an empty tree; =fail refuses.
        mode = env("FAKE_HYPERPOD_AMI", "ok")
        if mode == "fail":
            denied("GetParametersByPath")
        if mode == "empty":
            print("[]")
            sys.exit(0)
        current = catalog_get("k8s", "current")
        names = [f"{path}/slurm-amazon-linux-2023/latest/ami-id"]
        found = re.fullmatch(r"([0-9]+)\.([0-9]+)", current)
        if found:
            major, minor = found.group(1), int(found.group(2))
            names.append(f"{path}/eks-{major}.{minor - 2}-amazon-linux-2023/latest/ami-id")
            if mode != "unpinned":
                names.append(f"{path}/eks-{major}.{minor - 1}-amazon-linux-2023/latest/ami-id")
            if mode not in ("trailing", "unpinned"):
                names += [f"{path}/eks-{current}-amazon-linux-2/latest/ami-id", f"{path}/eks-{current}-amazon-linux-2023/latest/ami-id"]
                if DRIFT:
                    names.append(f"{path}/eks-{bump(current)}-amazon-linux-2023/latest/ami-id")
        print(json_list(names))
    else:
        # The public /aws/service/pcs/ami tree: the pinned DLAMI base on both
        # architectures, plus a newer base of the same OS line under drift.
        if env("FAKE_AWS_PCS_AMI", "ok") == "fail":
            denied("GetParametersByPath")
        family = catalog_get("pcs-ami", "dlami")
        names = [f"/aws/service/pcs/ami/{family}/x86_64/latest/ami-id", f"/aws/service/pcs/ami/{family}/arm64/latest/ami-id"]
        if DRIFT:
            names.append(f"/aws/service/pcs/ami/{bump(family)}/x86_64/latest/ami-id")
        print(json_list(names))


# -- skopeo, helm and pip ---------------------------------------------------------


def skopeo():
    log("skopeo " + " ".join(ARGS))
    if env("FAKE_NETWORK", "up") == "down":
        sys.exit(1)
    reference = " ".join(ARGS).rsplit("docker://", 1)[-1]
    if ARGS[:1] == ["inspect"]:
        # A stand-in manifest; the test's manifest_digest stand-in hashes it
        # to the digest the tree committed (or, under drift, another one).
        print(f"FAKE-MANIFEST {reference}")
        sys.exit(0)
    if ARGS[:1] != ["list-tags"]:
        sys.exit(0)
    # FAKE_SKOPEO=unlisted: the registry answers without the pinned tag and
    # with nothing newer; =fail: it does not answer at all.
    mode = env("FAKE_SKOPEO", "ok")
    if mode == "unlisted":
        print('{"Tags": ["0.0.1"]}')
        sys.exit(0)
    if mode == "fail":
        sys.exit(1)
    tags = []
    for tag in sorted(set(catalog_values("image", reference))):
        tags.append(tag)
        if DRIFT:
            # A new major and a new patch: the sweep picks the newest
            # same-variant tag, the kind node check stays in the minor.
            tags += [bump(tag), bump_last(tag)]
            # ...and an Ubuntu-variant tag is also on the next Ubuntu base.
            if re.fullmatch(r".*-ubuntu[0-9]{2}\.[0-9]{2}", tag):
                stem, _, release = tag.rpartition("-ubuntu")
                tags.append(f"{stem}-ubuntu{bump(release)}")
    print('{"Tags": ' + json_list(tags) + "}")


def helm():
    log("helm " + " ".join(ARGS))
    command = " ".join(ARGS[:2])
    if command == "repo add":
        sys.exit(1 if env("FAKE_NETWORK", "up") == "down" else 0)
    if command == "search repo":
        version = answer("helm", ARGS[2])
        print(f'[{{"version": "{version}"}}]' if version else "[]")
    elif command == "show chart":
        reference = ARGS[2]
        oci = reference.startswith("oci://")
        if oci and env("FAKE_HELM", "ok") == "oci-fails":
            sys.exit(1)
        mode = env("FAKE_DEPRECATED", "ok")
        if "--version" in ARGS and mode == "fail":
            sys.exit(1)
        if "--version" in ARGS and mode == "malformed":
            print("- not\n- a chart")
            sys.exit(0)
        version = option("--version") or answer("helm-oci" if oci else "helm", reference)
        if not version:
            sys.exit(1)
        print(f"apiVersion: v2\nversion: {version}" + ("\ndeprecated: true" if DRIFT else ""))


def pip():
    log("pip " + " ".join(ARGS))
    mode = env("FAKE_PIP", "ok")
    if ARGS[:1] == ["install"]:
        sys.exit(1 if mode == "install-fails" else 0)
    if ARGS[:1] != ["list"]:
        sys.exit(0)
    if mode == "list-fails":
        sys.exit(1)
    if mode == "malformed":
        print("not json")
        sys.exit(0)
    if not DRIFT:
        print("[]")
        sys.exit(0)
    # Under drift every direct pin is outdated, beside a transitive the scan
    # must filter out.
    entries = [
        f'{{"name": "{name}", "version": "{version}", "latest_version": "{bump(version)}"}}'
        for name, version in catalog_rows("pydep")
    ]
    entries.append('{"name": "some-transitive", "version": "1.0.0", "latest_version": "2.0.0"}')
    print("[" + ",".join(entries) + "]")


# -- python3: the helper programs and the aws-cdk probes --------------------------


def python3():
    """The scan's helper programs and the aws-cdk probes; anything else runs for real.

    The real interpreter runs with the project package shadowed, so only the
    tree under scan can supply it.
    """
    first = ARGS[0] if ARGS else ""
    flag = ARGS[2] if len(ARGS) > 2 else ""
    if first.endswith("check_runai_api_contract.py"):
        mode = env("FAKE_RUNAI_API", "current")
        if mode == "fail":
            sys.exit(2)
        if mode == "drift":
            print("2.27|GET /api/v1/nodes|response field nodes[].gpuInfo.gpuType missing|update cli/capacity/runai.py and gco/config/runai_api_contract.json")
        elif mode == "blank":
            print()
        sys.exit(0)
    if first.endswith("check_runner_images.py"):
        mode = env("FAKE_RUNNER_IMAGES", "current")
        if mode == "fail":
            sys.exit(2)
        if mode == "drift":
            print({"rows": "ubuntu-latest|ubuntu-22.04|ubuntu-24.04", "notes": "macos-15|macos-15|macos-26"}[flag])
        elif mode == "blank":
            print()
        elif flag == "notes":
            print("ubuntu-latest|ubuntu-24.04|ubuntu-26.04")
        sys.exit(0)
    if first.endswith("check_version_pins.py") and env("FAKE_VERSION_PINS", "real") == "fail":
        # The checker itself failing must leave the scan incomplete.
        sys.stderr.write("Traceback (most recent call last): yaml not importable\n")
        sys.exit(1)
    if first.endswith("check_version_pins.py") and env("FAKE_VERSION_PINS", "real") == "blank":
        print()
        sys.exit(0)
    if first.endswith("accelerator_catalog.py"):
        accelerator()
    if first == "-c" and len(ARGS) > 1:
        program = ARGS[1]
        if program == "import aws_cdk":
            sys.exit(0 if env("FAKE_AWS_CDK", "absent") == "present" else 1)
        if "find_spec" in program and "aws_cdk" in program:
            cdk_lib()
        if "from aws_cdk import aws_lambda" in program:
            print(answer("cdk-enum", "LAMBDA_PYTHON_RUNTIME" if "PYTHON_" in program else "LAMBDA_NODEJS_RUNTIME"))
            sys.exit(0)
    real = os.environ["REAL_PYTHON3"]
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [os.environ["FAKE_PYSHADOW"], os.environ.get("PYTHONPATH")]))
    os.execv(real, [real, *ARGS])


def cdk_lib():
    """The aws-cdk-lib python3 has: its version and a jsii tarball whose validator lists the Aurora minors.

    The validator's data are zstd frames of JSON, the compiled schemas among
    them. The newest minor RDS lists under drift is listed by default;
    FAKE_CDK_LIB=lagging lists only the pin, =absent is no aws-cdk-lib
    installed, =unreadable a tarball without the validator.
    """
    import io
    import tarfile
    from compression import zstd

    mode = env("FAKE_CDK_LIB", "ok")
    if mode == "absent":
        sys.exit(1)
    current = catalog_get("aurora", "current")
    versions = [current] if mode == "lagging" else aurora_versions(DRIFT)
    rule = {"condition": {"properties": {"Engine": {"const": "aurora-postgresql"}}}, "then_schema": {"properties": {"EngineVersion": {"enum": versions}}}}
    schemas = {"AWS::RDS::DBCluster": {"type_name": "AWS::RDS::DBCluster", "all_of": [{"if_then_else": [rule]}]}}
    module = b"\0asm" + zstd.compress(b'{"known_resource_types": ["AWS::RDS::DBCluster"]}') + zstd.compress(json.dumps(schemas).encode())
    tarball = os.path.join(os.path.dirname(os.environ["CALLS"]), "aws-cdk-lib@2.279.0.jsii.tgz")
    name = "README.md" if mode == "unreadable" else "bindings_wasm_bg.wasm"
    with tarfile.open(tarball, "w:gz") as archive:
        member = tarfile.TarInfo(f"package/node_modules/@aws/cloudformation-validate/{name}")
        member.size = len(module)
        archive.addfile(member, io.BytesIO(module))
    print(json.dumps({"version": "2.279.0", "tarball": tarball}))
    sys.exit(0)


def accelerator():
    out = option("--output") or option("--report")
    summary = "--json-summary" in ARGS
    mode = env("FAKE_ACCELERATOR", "clean")

    def write(text):
        if out:
            with open(out, "w", encoding="utf-8") as handle:
                handle.write(text)

    if mode == "clean":
        write("")
        if summary:
            print('{"status": "current", "drift_count": 0}')
        sys.exit(0)
    if mode in ("drift", "drift-unparseable"):
        write("## Findings\n\n### Retire p2 from the GPU pool\n\n### Add p6 to the watch list\n" if mode == "drift" else "drift, but no headings\n")
        if summary:
            print('{"status": "drift", "drift_count": 2}')
        sys.exit(1)
    if mode == "inconsistent":
        if summary:
            print('{"status": "drift", "drift_count": 2}')
        sys.exit(0)
    if mode == "malformed":
        if summary:
            print("not json")
        sys.exit(0)
    sys.stderr.write("boto3 is not installed\n")
    sys.exit(2)


{"curl": curl, "aws": aws, "skopeo": skopeo, "helm": helm, "pip": pip, "python3": python3}[TOOL]()
'''


def write_program(path: Path, source: str) -> Path:
    """An executable Python program; -S skips site-packages, which the fakes never need."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable} -S\n{source}", encoding="utf-8")
    path.chmod(0o755)
    return path


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@dataclass
class World:
    """The faked tools, their catalog and the files a scan writes its outputs to."""

    tmp: Path
    bin: Path
    catalog: Path
    calls: Path
    github_output: Path
    step_summary: Path

    def catalog_get(self, kind: str, key: str) -> str:
        for line in self.catalog.read_text(encoding="utf-8").splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3 and parts[0] == kind and parts[1] == key:
                return parts[2]
        return ""


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    bin_dir = tmp_path / "bin"
    for tool in ("aws", "curl", "skopeo", "helm", "pip", "python3"):
        write_program(bin_dir / tool, FAKE_WORLD)
    # The constants helpers import gco.stacks.constants from the tree under
    # scan before reading the source. This process has the repository's own
    # package importable, which would answer for a fixture or empty tree and
    # hide the fallback; a package that refuses to import, ahead of it on
    # sys.path, leaves the tree under scan as the only source (it goes
    # first), as it is for the subprocesses through PYTHONPATH.
    shadow = tmp_path / "pyshadow"
    write(
        shadow / "gco" / "__init__.py",
        'raise ImportError("gco is importable only from the tree under scan")\n',
    )
    monkeypatch.syspath_prepend(str(shadow))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    created = World(
        tmp_path,
        bin_dir,
        tmp_path / "catalog",
        tmp_path / "calls",
        tmp_path / "github-output",
        tmp_path / "github-step-summary",
    )
    created.catalog.touch()
    for name in FAKE_SWITCHES:
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_CATALOG": str(created.catalog),
        "CALLS": str(created.calls),
        "REAL_PYTHON3": sys.executable,
        "FAKE_PYSHADOW": str(shadow),
        "FAKE_AWS_CDK": "present",
        "DEPS_SCAN_RETRY_DELAY_SECONDS": "0",
        "GITHUB_OUTPUT": str(created.github_output),
        "GITHUB_STEP_SUMMARY": str(created.step_summary),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(lib, "manifest_digest", fake_manifest_digest(created, lib.manifest_digest))
    return created


def fake_manifest_digest(world_: World, real: Callable[[bytes], str]) -> Callable[[bytes], str]:
    """A stand-in manifest hashes to the digest the tree committed for its tag, or under drift another."""

    def digest(manifest: bytes) -> str:
        prefix = b"FAKE-MANIFEST "
        if not manifest.startswith(prefix):
            return real(manifest)
        reference = manifest[len(prefix) :].decode().split("\n", 1)[0]
        value = world_.catalog_get("digest", reference) or "3" * 64
        if os.environ.get("FAKE_DRIFT") == "1":
            value = "4444" + value[4:]
        return "sha256:" + value

    return digest


# ── the catalog: the tree's pins, read with the scan's own extractors ───────


def _first(values: list[str]) -> str:
    return values[0] if values else ""


def _field(rows: list[str], key: str) -> str:
    return lib.first_value(rows, key)


def _swept_images() -> list[str]:
    """Every image the scan's sweep collects, source for source, deduplicated and sorted."""
    tagged = r"[a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+"
    known = re.compile(
        r"^(alpine|hadolint|koalaman|semgrep|bridgecrew|checkmarx|trufflesecurity|zricethezav|aquasec|bats|python):"
    )
    images = [
        ref.removeprefix("image: ")
        for ref in lib.grep_matches([".github/workflows"], f"image: {tagged}")
    ]
    images += [
        ref.rstrip() for ref in lib.grep_matches([".github/workflows"], tagged) if known.search(ref)
    ]
    manifests = [
        "lambda/kubectl-applier-simple/manifests/",
        "examples/",
        "scripts/live_release_validation/manifests/",
    ]
    images += [
        ref.removeprefix("image: ")
        for ref in lib.grep_matches(manifests, f"image: {tagged}")
        if "{{" not in ref
    ]
    images += lib.extract_chart_value_images("lambda/helm-installer/charts.yaml")
    images += lib.extract_default_images("gco/stacks/default_images.json")
    for constant, module in (
        ("AWS_CLI_IMAGE", "gco/services/inference_monitor_deployments.py"),
        ("ENDPOINT_TLS_PROXY_IMAGE", "gco/services/inference_monitor_tls.py"),
    ):
        images.append(lib.extract_python_string_constant(constant, module).split("@sha256:", 1)[0])
    pinned = r"[a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}"
    images += [
        ref.removeprefix("image: ").split("@sha256:", 1)[0]
        for ref in lib.grep_matches(
            ["scripts/live_release_validation/manifests/"], f"image: {pinned}"
        )
    ]
    images += [
        ref.split("@sha256:", 1)[0]
        for ref in lib.grep_matches(
            [".github/workflows"], r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}"
        )
        if not ref.startswith("kindest/node:")
    ]
    return sorted({image for image in images if image})


def _pinned_digests() -> list[str]:
    refs = [
        lib.extract_python_string_constant(
            "AWS_CLI_IMAGE", "gco/services/inference_monitor_deployments.py"
        ),
        lib.extract_python_string_constant(
            "ENDPOINT_TLS_PROXY_IMAGE", "gco/services/inference_monitor_tls.py"
        ),
    ]
    pinned = r"image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}"
    refs += [
        ref.removeprefix("image: ")
        for ref in lib.grep_matches(["scripts/live_release_validation/manifests/"], pinned)
    ]
    refs += lib.extract_crossplane_function_packages(
        "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml",
        "function-go-templating",
    )
    refs += [
        row.split("|", 1)[1] for row in lib.extract_kind_pins() if row.startswith("kind-node|")
    ]
    refs += lib.grep_matches(
        [".github/workflows"], r"[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}"
    )
    lines = []
    for ref in sorted(set(refs)):
        if "@sha256:" in ref:
            image, _, digest = ref.rpartition("@sha256:")
            lines.append(f"digest|{image}|{digest}")
    return lines


#: Dockerfile.cli pins and the catalog entry each upstream is answered from.
_DOCKERFILE_CATALOG = {
    "NPM_VERSION": lambda value: [f"npm|npm|{value}"],
    "CDK_VERSION": lambda value: [f"npm|aws-cdk|{value}"],
    "NODE_VERSION": lambda value: [
        f"node|dist|{value}",
        f"node-lts|major|{value.removeprefix('v').split('.')[0]}",
    ],
    "KUBECTL_VERSION": lambda value: [
        f"k8s-stable|{'.'.join(value.removeprefix('v').split('.')[:2])}|{value}"
    ],
    "AWSCLI_VERSION": lambda value: [f"github-tags|aws/aws-cli|{value}"],
    "DOCKER_VERSION": lambda value: [f"github-release|moby/moby|docker-v{value}"],
    "BUILDX_VERSION": lambda value: [f"github-release|docker/buildx|{value}"],
    "UV_VERSION": lambda value: [f"github-release|astral-sh/uv|{value}"],
    "SESSION_MANAGER_PLUGIN_VERSION": lambda value: [
        f"github-release|aws/session-manager-plugin|{value}"
    ],
    "PIP_VERSION": lambda value: [f"pypi|pip|{value}"],
}


def build_catalog(world_: World, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Record the pins of the tree at ``root`` in the catalog the fakes answer from."""
    with monkeypatch.context() as patch:
        patch.chdir(root)
        lines: list[str] = []
        for directory in lib.list_npm_package_dirs("."):
            lines += [
                f"npm|{pin}" for pin in lib.extract_npm_direct_pins(f"{directory}/package.json")
            ]
        for pin in lib.extract_dockerfile_pins("Dockerfile.cli"):
            name, value = pin.split("|", 1)
            lines += _DOCKERFILE_CATALOG.get(name, lambda _value: [])(value)
        lines += [
            f"npm|@anthropic-ai/claude-code|{lib.extract_claude_code_pin()}",
            f"npm|@openai/codex|{lib.extract_codex_pin()}",
            f"npm|opencode-ai|{lib.extract_opencode_pin()}",
        ]
        for row in lib.extract_build_system_pins():
            name, version, _raw = lib.read_fields(row, 3)
            if version:
                lines.append(f"pypi|{name}|{version}")
        lines += _direct_python_pins()
        lines += [
            f"pylock|{lib.pep503(name)}|{version}"
            for name, version, _parents in lib.locked_python_pins("requirements-lock.txt")
        ]
        installer = lib.extract_helm_installer_pins()
        kind = lib.extract_kind_pins()
        lines += [
            f"github-release|aquasecurity/trivy|{lib.extract_install_trivy_pin()}",
            f"github-release|rhysd/actionlint|{_first(lib.extract_workflow_env_pin('ACTIONLINT_VERSION'))}",
            f"github-release|pypa/pip-audit|v{_first(lib.extract_workflow_env_pin('PIP_AUDIT_VERSION'))}",
            f"github-release|aws-cloudformation/cfn-lint|v{_first(lib.extract_workflow_env_pin('CFN_LINT_VERSION'))}",
            f"github-release|helm/helm|{_field(installer, 'HELM_VERSION')}",
        ]
        installer_kubectl = _field(installer, "KUBECTL_VERSION")
        if installer_kubectl:
            lines.append(
                f"k8s-stable|{'.'.join(installer_kubectl.removeprefix('v').split('.')[:2])}|{installer_kubectl}"
            )
        crossplane = "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml"
        crd_commit = lib.extract_python_string_constant(
            "CRD_CATALOG_COMMIT", ".github/scripts/validate_k8s_manifests.py"
        )
        lines += [
            f"github-release|yannh/kubeconform|{_first(lib.extract_workflow_env_pin('KUBECONFORM_VERSION'))}",
            f"github-release|kubernetes-sigs/metrics-server|{_first(lib.extract_workflow_env_pin('METRICS_SERVER_VERSION'))}",
            f"github-release|projectcalico/calico|{_first(lib.extract_workflow_env_pin('CALICO_VERSION'))}",
            f"github-release|crossplane-contrib/function-go-templating|{_first(lib.extract_crossplane_function_pin(crossplane, 'function-go-templating'))}",
            f"github-release|kubernetes-sigs/kind|{_field(kind, 'kind')}",
            f"github-commit|datreeio/CRDs-catalog|{crd_commit}",
        ]
        # The kind node image's tag is a registry tag like any other image's;
        # its digest is recorded with the other committed digests.
        node_tagged = _field(kind, "kind-node").split("@sha256:", 1)[0]
        if node_tagged:
            lines.append(
                f"image|docker.io/{node_tagged.split(':', 1)[0]}|{node_tagged.rsplit(':', 1)[-1]}"
            )
        for hook in lib.extract_precommit_hooks():
            repo, rev = lib.read_fields(hook, 2)
            lines.append(
                f"github-tags|{repo.removesuffix('.git').removesuffix('/').removeprefix('https://github.com/')}|{rev}"
            )
        runtime = lib.extract_constant_value("LAMBDA_PYTHON_RUNTIME")
        lines.append(f"endoflife|python|{re.sub(r'^PYTHON_([0-9]+)_([0-9]+)$', r'\1.\2', runtime)}")
        slurm_tag = lib.extract_python_string_constant("SLURM_IMAGE_TAG", "gco/slurm_config.py")
        lines.append(f"endoflife|ubuntu|{lib.ubuntu_variant_release(slurm_tag)}")
        for image in _swept_images():
            registry, repository = lib.parse_image_registry(image.split(":", 1)[0])
            lines.append(
                f"image|{registry}/{repository}|{image.split(':', 1)[1] if ':' in image else image}"
            )
        lines += _pinned_digests()
        for chart in lib.extract_helm_charts("lambda/helm-installer/charts.yaml"):
            if chart["use_oci"]:
                lines.append(f"helm-oci|{chart['repo_url']}/{chart['chart']}|{chart['version']}")
            else:
                lines.append(f"helm|{chart['name']}/{chart['chart']}|{chart['version']}")
        lines += [
            f"eks-addon|{addon}" for addon in lib.extract_eks_addons("gco/stacks/regional_stack.py")
        ]
        lines += [
            f"kube-proxy|{pin}" for pin in lib.extract_kube_proxy_pins("gco/stacks/constants.py")
        ]
        lines.append(f"k8s|current|{lib.extract_k8s_version('cdk.json')}")
        lines += [
            f"aurora|current|{version}"
            for version in lib.extract_aurora_versions("gco/stacks/regional_stack.py")
        ]
        valkey = lib.extract_valkey_major_version("gco/stacks/constants.py")
        lines += [f"valkey|current|{valkey}"] if valkey else []
        lines += [
            f"region|code|{code}"
            for code in lib.extract_region_coordinate_codes("cli/dashboard/regions.py") or []
        ]
        lines += [
            f"emr|current|{label}" for label in lib.extract_emr_versions("gco/stacks/constants.py")
        ]
        for leaf in (
            "mission_default_model_id",
            "capacity_advisor_default_model_id",
            "claude_code_default_model_id",
            "codex_default_model_id",
            "opencode_default_model_id",
        ):
            lines.append(
                f"bedrock-profile|{leaf}|{lib.extract_default_bedrock_model('cdk.json', leaf)}"
            )
        lines += [
            f"bedrock-embedding|bedrock|{lib.extract_default_bedrock_model('cdk.json', 'embedding_model_id')}",
            f"bedrock-embedding|vector_store|{lib.extract_default_bedrock_model('cdk.json', 'embedding_model_id', 'vector_store')}",
            f"cdk-enum|LAMBDA_PYTHON_RUNTIME|{runtime}",
            f"cdk-enum|LAMBDA_NODEJS_RUNTIME|{lib.extract_constant_value('LAMBDA_NODEJS_RUNTIME')}",
        ]
        for name in ("PCS_MOUNT_EFS_SCRIPT", "PCS_MOUNT_FSX_SCRIPT", "PCS_CLOUDWATCH_LOGS_SCRIPT"):
            parts = lib.pcs_lifecycle_script_parts(
                lib.extract_python_string_constant(name, "gco/stacks/pcs_cluster.py")
            )
            if parts:
                lines.append(f"pcs-script|{parts[0]}|{parts[1]}")
        supported = lib.extract_python_literal_constant(
            "PCS_SUPPORTED_SLURM_VERSIONS", "gco/pcs_config.py"
        )
        lines += [f"pcs-slurm|supported|{version}" for version in supported.split(",") if version]
        lines.append(
            f"pcs-slurm|default|{lib.extract_python_literal_constant('PCS_DEFAULTS', 'gco/pcs_config.py', 'managed.slurm_version')}"
        )
        handler = "lambda/pcs-lookup/handler.py"
        lines.append(
            f"pcs-ami|dlami|{lib.pcs_dlami_family(lib.extract_python_string_constant('DLAMI_SSM_PARAMETER', handler))}"
        )
        lines += [
            f"hma-family|{accelerator}|{family}"
            for family, accelerator in lib.extract_hma_catalog_families().items()
        ]
        lines.append(
            f"hma-tag|default|{lib.extract_python_string_constant('HEALTH_MONITORING_AGENT_TAG', 'gco/hyperpod_config.py')}"
        )
        lines += [
            f"hma-region|{row}" for row in lib.extract_hma_region_accounts("gco/hyperpod_config.py")
        ]
        lines.append(
            f"pcs-ami|sample|{lib.pcs_sample_ami_family(lib.extract_python_string_constant('SAMPLE_NAME_PATTERN', handler))}"
        )
    world_.catalog.write_text(
        "".join(f"{line}\n" for line in lines if not line.endswith("|")), encoding="utf-8"
    )


def _direct_python_pins() -> list[str]:
    """``pydep|<name>|<version>`` for every exact direct pin of pyproject.toml."""
    try:
        import tomllib

        with open("pyproject.toml", "rb") as handle:
            project = tomllib.load(handle).get("project", {}) or {}
    except OSError, ValueError:
        return []
    specs = list(project.get("dependencies", []) or [])
    for group in (project.get("optional-dependencies") or {}).values():
        specs.extend(group or [])
    lines = []
    for spec in specs:
        found = re.search(
            r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*([^\s;]+)", spec
        )
        if found:
            lines.append(f"pydep|{lib.pep503(found.group(1))}|{found.group(2)}")
    return lines


# ── the trees the scan is pointed at ────────────────────────────────────────

#: The consistent checkout, file by file. ``@TODAY@`` is replaced by the local
#: date, the clock the scan's day counts use, and ``@DIGEST_A@``,
#: ``@DIGEST_B@`` and ``@DIGEST_KIND@`` by the committed digests.
CONSISTENT_CHECKOUT = {
    "pyproject.toml": """[build-system]
requires = ["setuptools==84.0.0"]
build-backend = "setuptools.build_meta"

[project]
name = "gco-cli"
version = "0.0.0"
dependencies = ["boto3==1.40.0"]

[project.optional-dependencies]
dev = ["ruff==0.16.5"]
""",
    "requirements-lock.txt": "boto3==1.40.0\nruff==0.16.5\n",
    "lambda/helm-installer/requirements.txt": "boto3==1.40.0\n",
    "package.json": '{"name": "tooling", "packageManager": "npm@12.0.2", "engines": {"node": ">=24"},\n'
    ' "devDependencies": {"aws-cdk": "2.1140.0"}}\n',
    "package-lock.json": '{"name": "tooling", "lockfileVersion": 3, "packages": {\n'
    ' "": {"name": "tooling", "devDependencies": {"aws-cdk": "2.1140.0"}},\n'
    ' "node_modules/aws-cdk": {"version": "2.1140.0", "dev": true,\n'
    '  "resolved": "https://registry.npmjs.org/aws-cdk/-/aws-cdk-2.1140.0.tgz"}}}\n',
    ".github/dependabot.yml": 'version: 2\nupdates:\n  - package-ecosystem: "npm"\n    directory: "/"\n'
    "    schedule:\n      interval: monthly\n",
    ".github/workflows/lint.yml": """name: Lint
env:
  ACTIONLINT_VERSION: "1.7.12"
  PIP_AUDIT_VERSION: "2.10.1"
  CFN_LINT_VERSION: "1.61.0"
jobs:
  ruff:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@0000000000000000000000000000000000000000
        with:
          python-version: "3.14"
      - uses: astral-sh/ruff-action@0000000000000000000000000000000000000000
        with:
          version: "0.16.5"
  hadolint:
    runs-on: ubuntu-latest
    env:
      HADOLINT_IMAGE: "hadolint/hadolint:v2.14.0-debian@sha256:@DIGEST_B@"
    steps:
      - run: docker run --rm "$HADOLINT_IMAGE" --version
""",
    ".github/workflows/integration-tests.yml": """name: Integration Tests
env:
  KUBECONFORM_VERSION: "0.7.0"
  METRICS_SERVER_VERSION: "v0.8.0"
  METRICS_SERVER_SHA256: "aaaa"
  CALICO_VERSION: "v3.30.0"
  CALICO_SHA256: "bbbb"
jobs:
  e2e:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@0000000000000000000000000000000000000000
        with:
          python-version: "3.14"
      - uses: helm/kind-action@0000000000000000000000000000000000000000
        with:
          version: "v0.33.0"
          node_image: "kindest/node:v1.37.0@sha256:@DIGEST_KIND@"
      - run: docker run --rm alpine:3.24.1 true
""",
    ".github/actions/install-trivy/action.yml": 'name: Install Trivy\ninputs:\n  version:\n    default: "v0.74.0"\n',
    ".github/config/.trivyignore": "CVE-2026-0001 exp:2999-01-01 justification\n",
    ".github/scripts/validate_k8s_manifests.py": 'CRD_CATALOG_COMMIT = "0123456789abcdef0123456789abcdef01234567"\n',
    ".github/config/.pip-audit-ignore": "# none\n",
    ".github/config/.npm-audit-ignore": "GHSA-0000-0000-0000 exp:2999-06-30 justification\n",
    "cdk.json": """{"context": {"kubernetes_version": "1.37",
 "bedrock": {"mission_default_model_id": "global.anthropic.claude-opus-5",
             "capacity_advisor_default_model_id": "global.anthropic.claude-opus-5",
             "claude_code_default_model_id": "global.anthropic.claude-opus-5",
             "codex_default_model_id": "global.openai.gpt-5.6-sol",
             "opencode_default_model_id": "global.moonshotai.kimi-k3",
             "embedding_model_id": "amazon.titan-embed-text-v2:0"},
 "vector_store": {"embedding_model_id": "amazon.titan-embed-text-v2:0"}}}
""",
    # Importable as well as readable.
    "gco/stacks/constants.py": """from collections.abc import Mapping
from types import MappingProxyType

EKS_ADDON_POD_IDENTITY_AGENT = "v1.4.0-eksbuild.1"
EKS_ADDON_METRICS_SERVER = "v0.9.0-eksbuild.7"
EKS_ADDON_EFS_CSI_DRIVER = "v3.4.2-eksbuild.1"
EKS_ADDON_CLOUDWATCH_OBSERVABILITY = "v6.6.0-eksbuild.1"
EKS_ADDON_FSX_CSI_DRIVER = "v1.10.0-eksbuild.1"
EKS_ADDON_VPC_CNI = "v1.23.0-eksbuild.1"
EKS_ADDON_COREDNS = "v1.14.0-eksbuild.1"
EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(
    {
        "1.36": "v1.36.0-eksbuild.1",
        "1.37": "v1.37.0-eksbuild.1",
    }
)
AURORA_POSTGRES_VERSION = "17.10"
VALKEY_MAJOR_ENGINE_VERSION = "9"
EMR_SERVERLESS_RELEASE_LABEL = "emr-7.14.0"
LAMBDA_PYTHON_RUNTIME = "PYTHON_3_14"
LAMBDA_NODEJS_RUNTIME = "NODEJS_24_X"
""",
    "gco/stacks/regional_stack.py": "# the stack reads its pins from constants.py\n",
    "gco/services/inference_monitor_deployments.py": 'AWS_CLI_IMAGE = "public.ecr.aws/aws-cli/aws-cli:2.36.41@sha256:@DIGEST_A@"\n',
    # Split across two literals as the real constant is; the Slurm smoke
    # Job below carries its Docker Hub copy.
    "gco/services/inference_monitor_tls.py": 'ENDPOINT_TLS_PROXY_IMAGE = (\n    "public.ecr.aws/docker/library/python:3.14.9-slim@"\n'
    '    "sha256:@DIGEST_A@"\n)\n',
    "gco/slurm_config.py": 'SLURM_IMAGE_TAG = "26.05.5-ubuntu24.04"\nSLURM_API_VERSION = "v0.0.45"\n',
    # The PCS pins the scan reads without importing.
    "gco/stacks/pcs_cluster.py": """from aws_cdk import Stack  # not importable here: the scan must read, not import
PCS_LIFECYCLE_SCRIPTS_PREFIX = "aws-pcs-node-lifecycle-scripts"
PCS_MOUNT_EFS_SCRIPT = "mount-efs-v1.0.0.sh"
PCS_MOUNT_FSX_SCRIPT = "mount-fsx-lustre-v1.0.0.sh"
PCS_CLOUDWATCH_LOGS_SCRIPT = "configure-cloudwatch-logs-v1.0.0.sh"
""",
    "gco/pcs_config.py": """from typing import Any
PCS_SUPPORTED_SLURM_VERSIONS: tuple[str, ...] = ("25.11", "26.05")
PCS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "managed": {
        "cluster_name": None,
        "slurm_version": "25.11",
        "size": "SMALL",
    },
}
""",
    "lambda/pcs-lookup/handler.py": """import boto3  # not importable here either
SAMPLE_NAME_PATTERN = "aws-pcs-sample_ami-al2023-{architecture}*"
DLAMI_NAME_PATTERN = "aws-pcs-ready-dlami-base-ubuntu2404-{architecture}-*"
DLAMI_SSM_PARAMETER = "/aws/service/pcs/ami/dlami-base-ubuntu2404/{architecture}/latest/ami-id"
""",
    "gco/stacks/default_images.json": """{"images": {
  "vllm": {"repository": "vllm/vllm-openai", "tag": "v0.28.0", "description": "d"},
  "sglang": {"repository": "lmsysorg/sglang", "tag": "v0.5.21", "description": "d"},
  "triton": {"repository": "nvcr.io/nvidia/tritonserver", "tag": "26.01-py3", "description": "d"}
}}
""",
}

_HMA_DAEMONSET = """---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: {name}
  namespace: aws-hyperpod
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: gco.aws/capacity-provider
                    operator: In
                    values: ["hyperpod"]
                  - key: gco.aws/accelerator
                    operator: In
                    values: ["{accelerator}"]
      containers:
        - name: {name}
          image: "{{{{HYPERPOD_HMA_IMAGE}}}}"
"""

CONSISTENT_CHECKOUT |= {
    # The agent copy: two DaemonSets selecting on GCO's accelerator label
    # (FAKE_DRIFT=1 adds upstream's third), no instance-type lists.
    "lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml": (
        "# kics-scan disable=5308a7a8-06f8-45ac-bf10-791fe21de46e\n"
        + _HMA_DAEMONSET.format(name="health-monitoring-agent", accelerator="nvidia")
        + _HMA_DAEMONSET.format(name="health-monitoring-agent-non-nvidia", accelerator="neuron")
    ),
    # The families the label comes from; the faked chart lists one type of each.
    "gco/config/accelerator_catalog.json": """{"schema_version": 1, "families": {
  "p5": {"accelerator": "nvidia", "lifecycle": "active"},
  "g5": {"accelerator": "nvidia", "lifecycle": "active"},
  "trn1": {"accelerator": "neuron", "lifecycle": "active"},
  "inf2": {"accelerator": "neuron", "lifecycle": "active"}
}}
""",
    "gco/hyperpod_config.py": """from collections.abc import Mapping
from gco.config import load  # not importable here: the scan must read, not import
HEALTH_MONITORING_AGENT_TAG = "1.0.2710.0_1.0.501.0"
HEALTH_MONITORING_AGENT_ACCOUNTS: Mapping[str, str] = {
    "us-east-1": "111122223333",
    "eu-west-1": "444455556666",
}
""",
    # CreateCluster accepts cdk.json's minor, so the AMI tree alone decides
    # the minor a HyperPod Region runs.
    "cli/hyperpod_preflight.py": "import boto3  # not importable here: the scan must read, not import\n"
    'HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.37"\n',
    "cli/dashboard/regions.py": '''"""Where AWS Regions are, for drawing them on the dashboard's map."""

REGION_COORDINATES: dict[str, tuple[float, float]] = {
    "eu-west-1": (53.35, -6.26),
    "us-east-1": (39.04, -77.49),
    "us-west-2": (45.84, -119.70),
}
''',
    "cli/autopilot.py": """CLAUDE_CODE_VERSION = "2.1.252"
CODEX_VERSION = "0.152.0"
OPENCODE_VERSION = "1.18.31"
COMPANION_MCP_SERVERS = (
    CompanionServer(name="aws-docs", registry="pypi", package="awslabs.aws-documentation-mcp-server", command="uvx"),
    CompanionServer(name="memory", registry="npm", package="@modelcontextprotocol/server-memory", command="npx"),
    CompanionServer(name="wiki", url="https://mcp.example.test/mcp"),
)
""",
    "Dockerfile.cli": """FROM python:3.14.7-slim
ARG APT_SECURITY_EPOCH=@TODAY@
ARG NODE_VERSION=v24.21.0
ARG NPM_VERSION=12.0.2
ARG CDK_VERSION=2.1140.0
ARG KUBECTL_VERSION=v1.37.1
ARG AWSCLI_VERSION=2.36.41
ARG DOCKER_VERSION=29.8.0
ARG BUILDX_VERSION=v0.37.0
ARG UV_VERSION=0.12.11
ARG SESSION_MANAGER_PLUGIN_VERSION=1.2.896.0
""",
    "lambda/helm-installer/Dockerfile": """FROM public.ecr.aws/lambda/python:3.14
ARG DNF_SECURITY_EPOCH=@TODAY@
RUN curl -fsSL https://get.helm.sh/helm-v4.2.4-linux-amd64.tar.gz -o /tmp/helm.tar.gz \\
    && echo "@DIGEST_A@  /tmp/helm.tar.gz" | sha256sum -c - \\
    && curl -fsSL https://dl.k8s.io/release/v1.37.1/bin/linux/amd64/kubectl -o /tmp/kubectl \\
    && echo "@DIGEST_B@  /tmp/kubectl" | sha256sum -c -
""",
    "lambda/helm-installer/charts.yaml": """charts:
  keda:
    repo_url: https://kedacore.github.io/charts
    chart: keda
    version: 2.20.2
    values:
      image:
        registry: ghcr.io
        repository: kedacore/keda
        tag: 2.20.2
  kueue:
    repo_url: oci://registry.k8s.io/kueue/charts
    chart: kueue
    version: 0.19.2
    use_oci: true
  slinky-slurm:
    repo_url: oci://ghcr.io/slinkyproject/charts
    chart: slurm
    version: 1.2.3
    use_oci: true
    values:
      nodesetDefaults:
        slurmd:
          image:
            repository: ghcr.io/slinkyproject/slurmd
            tag: "26.05.5-ubuntu24.04"
""",
    "lambda/kubectl-applier-simple/manifests/10-probe.yaml": "kind: Pod\nspec:\n  containers:\n"
    "    - image: busybox:1.38.0\n    - image: gco/api:1.0.0\n",
    "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml": "kind: Function\nspec:\n  package:\n"
    "    xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@sha256:@DIGEST_B@\n",
    "examples/ray-job.yaml": "kind: Job\nspec:\n  containers:\n    - image: rayproject/ray:2.58.0\n    - image: busybox:latest\n",
    "scripts/live_release_validation/manifests/smoke.yaml": "kind: Pod\nspec:\n  containers:\n"
    "    - image: public.ecr.aws/docker/library/busybox:1.38.0@sha256:@DIGEST_B@\n",
    "scripts/live_release_validation/manifests/slurm-smoke.yaml": "kind: Job\nspec:\n  containers:\n"
    "    - image: docker.io/library/python:3.14.9-slim@sha256:@DIGEST_A@\n",
    ".pre-commit-config.yaml": """repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.16.5
    hooks:
      - id: ruff
  - repo: https://github.com/DavidAnson/markdownlint-cli2
    rev: v0.23.2
    hooks:
      - id: markdownlint-cli2
""",
    ".python-version": "3.14\n",
    ".nvmrc": "v24.21.0\n",
    "service_images/Dockerfile.service": "FROM python:3.14.7-slim\nARG APT_SECURITY_EPOCH=@TODAY@\n",
}


def make_consistent_checkout(root: Path) -> Path:
    """A small checkout in which every pin the scan reads exists and agrees with its copies."""
    # The day counts compare against the local date, so stamp the fixtures
    # with the same clock.
    today = datetime.date.today().isoformat()  # noqa: DTZ011
    tokens = {
        "@TODAY@": today,
        "@DIGEST_A@": DIGEST_A,
        "@DIGEST_B@": DIGEST_B,
        "@DIGEST_KIND@": "6" * 64,
    }
    for relative, template in CONSISTENT_CHECKOUT.items():
        text = template
        for token, value in tokens.items():
            text = text.replace(token, value)
        write(root / relative, text)
    return root


# ── running the scan ────────────────────────────────────────────────────────


@dataclass
class ScanRun:
    """What one scan did: its status, console, outputs, calls and documents."""

    status: int
    out: str
    err: str
    outputs: dict[str, str]
    step_summary: str
    calls: list[str]
    report: str = ""
    findings: dict[str, Any] = field(default_factory=dict)

    @property
    def output(self) -> str:
        return self.out + self.err

    def surface(self, title: str) -> dict[str, Any]:
        return next(record for record in self.findings["surfaces"] if record["surface"] == title)

    def called(self, pattern: str) -> int:
        """How many logged calls ``pattern`` matches from their start."""
        compiled = re.compile(pattern)
        return sum(1 for call in self.calls if compiled.match(call))


@pytest.fixture
def scan(
    world: World, capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> Callable[..., ScanRun]:
    """``scan(root, NAME=value, ...)``: one in-process run of the driver from ``root``."""

    def run(root: Path, **overrides: str) -> ScanRun:
        for path in (world.github_output, world.step_summary, world.calls):
            path.write_text("", encoding="utf-8")
        capfd.readouterr()
        with monkeypatch.context() as patch:
            for name, value in overrides.items():
                patch.setenv(name, value)
            patch.chdir(root)
            patch.setattr(lib, "_github_failure", "")
            status = driver.main()
        console = capfd.readouterr()
        outputs = dict(
            line.split("=", 1)
            for line in world.github_output.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )
        result = ScanRun(
            status,
            console.out,
            console.err,
            outputs,
            world.step_summary.read_text(encoding="utf-8"),
            world.calls.read_text(encoding="utf-8").splitlines(),
        )
        if "report_path" in outputs:
            result.report = Path(outputs["report_path"]).read_text(encoding="utf-8")
        if "findings_path" in outputs:
            result.findings = json.loads(Path(outputs["findings_path"]).read_text(encoding="utf-8"))
        return result

    return run


@pytest.fixture
def checkout(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The consistent checkout, its pins recorded in the catalog."""
    root = make_consistent_checkout(tmp_path / "checkout")
    build_catalog(world, root, monkeypatch)
    return root


def assert_lines(text: str, *needles: str) -> None:
    missing = [needle for needle in needles if needle not in text]
    assert not missing, f"missing: {missing}"


# ── the scenarios ───────────────────────────────────────────────────────────


def test_a_checkout_whose_pins_are_all_current_and_consistent_scans_clean_and_complete(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout)
    assert run.status == 0
    assert_lines(
        run.output,
        "All Python dependencies are up to date.",
        "All npm direct dependencies are up to date.",
        "every runner label in use is the newest generally-available image.",
        "ubuntu-latest pins ubuntu-24.04; ubuntu-26.04 exists but is still in preview.",
        "Slurm images are on ubuntu24.04; newest adoptable Ubuntu LTS is 24.04.",
        "Offline NodePool/watch-list policy is current.",
        "Live EC2 accelerator catalog is current.",
        "Incomplete lookups:       0",
        "All dependencies are up to date.",
        "Dashboard Region coords:  0",
        "PCS Slurm versions:       0",
        "Run:ai API contract:      0",
        "every published version from the contract's minimum serves what the reader uses.",
        "PCS scripts and AMIs:     0",
        "HyperPod health agent:    0",
        "No locked package or pinned chart is deprecated, archived or yanked.",
        "Deprecated packages:      0",
    )
    assert "INCOMPLETE:" not in run.output
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("false", "true")
    assert "report_path" not in run.outputs
    assert "All dependencies are up to date." in run.step_summary.splitlines()
    assert "Incomplete or skipped" not in run.step_summary
    # The findings document is written even with nothing to report.
    assert f"Wrote findings to {run.outputs['findings_path']}" in run.output
    assert run.findings["schema"] == "gco.dependency-scan.findings/1"
    assert (run.findings["has_drift"], run.findings["scan_complete"]) == (False, True)
    assert len(run.findings["surfaces"]) == 30
    assert sum(record["count"] for record in run.findings["surfaces"]) == 0
    assert not [record for record in run.findings["surfaces"] if record["skipped"] is not None]
    # Every surface was consulted through the faked tools.
    for pattern in (
        r"pip install -e \.\[dev\]",
        r"curl https://registry\.npmjs\.org/aws-cdk/latest",
        r"curl https://registry\.npmjs\.org/@anthropic-ai%2Fclaude-code/latest",
        r"curl https://pypi\.org/pypi/setuptools/json",
        r"curl https://dl\.k8s\.io/release/stable-1\.37\.txt",
        r"skopeo list-tags --retry-times 3 docker://docker\.io/library/busybox",
        r"skopeo inspect --retry-times 3 --raw docker://public\.ecr\.aws/aws-cli/aws-cli:2\.36\.41",
        # The TLS sidecar's digest is bound to its tag on Amazon ECR Public's
        # mirror, and that tag joins the sweep beside the Docker Hub copy's.
        r"skopeo inspect --retry-times 3 --raw docker://public\.ecr\.aws/docker/library/python:3\.14\.9-slim$",
        r"skopeo list-tags --retry-times 3 docker://public\.ecr\.aws/docker/library/python$",
        r"skopeo list-tags --retry-times 3 docker://docker\.io/library/python$",
        # The Crossplane package's digest is bound to its tag; its release
        # drift is the GitHub release check's, not the sweep's.
        r"skopeo inspect --retry-times 3 --raw docker://xpkg\.crossplane\.io/crossplane-contrib/function-go-templating:v0\.12\.5",
        # The kind node image likewise: the CI tooling check lists its tags once.
        r"skopeo inspect --retry-times 3 --raw docker://kindest/node:v1\.37\.0",
        # A digest-pinned workflow image's digest is bound to its tag, and
        # its tag rides the sweep.
        r"skopeo inspect --retry-times 3 --raw docker://hadolint/hadolint:v2\.14\.0-debian",
        r"curl https://api\.github\.com/repos/datreeio/CRDs-catalog/commits/main",
        r"skopeo list-tags --retry-times 3 docker://docker\.io/hadolint/hadolint",
        r"helm repo add keda https://kedacore\.github\.io/charts --force-update",
        r"helm show chart oci://registry\.k8s\.io/kueue/charts/kueue",
        # The deprecation check reads each lock's pins and each chart's newest version.
        r"curl https://pypi\.org/simple/boto3/$",
        r"curl https://pypi\.org/simple/ruff/$",
        r"curl https://registry\.npmjs\.org/aws-cdk/2\.1140\.0$",
        r"helm show chart keda/keda --version 2\.20\.2$",
        r"helm show chart oci://registry\.k8s\.io/kueue/charts/kueue --version 0\.19\.2$",
        r"aws eks describe-addon-versions --addon-name metrics-server --kubernetes-version 1\.37",
        # kube-proxy is pinned per minor: one lookup each.
        r"aws eks describe-addon-versions --addon-name kube-proxy --kubernetes-version 1\.37",
        r"aws eks describe-addon-versions --addon-name kube-proxy --kubernetes-version 1\.36",
        r"aws ssm get-parameters-by-path --path /aws/service/sagemaker-hyperpod/ami/x86_64 --recursive --region us-east-1",
        r"aws ssm get-parameters-by-path --path /aws/service/global-infrastructure/regions --region us-east-1",
        r"aws bedrock list-foundation-models --by-output-modality EMBEDDING",
        # Each default's lifecycle is its foundation model's, a profile's base model's.
        r"aws bedrock get-foundation-model --model-identifier anthropic\.claude-opus-5 --region us-east-1 --output json$",
        r"aws bedrock get-foundation-model --model-identifier amazon\.titan-embed-text-v2:0 --region us-east-1 --output json$",
        r"curl https://docs\.aws\.amazon\.com/pcs/latest/userguide/slurm-versions\.html$",
        r"aws s3api list-objects-v2 --bucket aws-pcs-repo-us-east-1 --prefix aws-pcs-node-lifecycle-scripts/ --region us-east-1",
        r"aws ssm get-parameters-by-path --path /aws/service/pcs/ami --recursive --region us-east-1",
        r"aws ec2 describe-images --owners amazon --region us-east-1 --filters Name=name,Values=aws-pcs-sample_ami-\*",
        r"curl https://raw\.githubusercontent\.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/templates/health-monitoring-agent\.yaml$",
        r"curl https://raw\.githubusercontent\.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/values\.yaml$",
        r"curl https://raw\.githubusercontent\.com/aws/sagemaker-hyperpod-cli/main/helm_chart/HyperPodHelmChart/charts/health-monitoring-agent/templates/_helpers\.tpl$",
        r"curl https://raw\.githubusercontent\.com/aws/sagemaker-hyperpod-cli/main/helm_chart/readme\.md$",
    ):
        assert run.called(pattern), pattern
    assert run.called(r"skopeo list-tags .*function-go-templating") == 0
    assert run.called(r"skopeo list-tags --retry-times 3 docker://docker\.io/kindest/node") == 1
    # Once per foundation model: the three Opus defaults and the two embedding keys share one.
    assert run.called(r"aws bedrock get-foundation-model ") == 4
    # kube-proxy for both pinned minors, in every checked Region.
    assert run.called(r"aws eks describe-addon-versions --addon-name kube-proxy") == 2 * len(
        driver.EKS_ADDON_REGIONS
    )
    for region in driver.EKS_ADDON_REGIONS:
        assert run.called(
            rf"aws eks describe-addon-versions --addon-name metrics-server .* --region {region}$"
        )


DRIFT_CONSOLE = (
    "Found 3 outdated Python package(s)",
    "  - boto3: 1.40.0 -> 2.40.0",
    "  - setuptools: 84.0.0 -> 85.0.0",
    "  - AWSCLI_VERSION: 2.36.41 -> 2.36.42",
    "  - .: aws-cdk 2.1140.0 -> 3.1140.0",
    "  - busybox:1.38.0 -> 2.38.0",
    # The serving defaults drift from gco/stacks/default_images.json alone.
    "  - vllm/vllm-openai:v0.28.0 -> v1.28.0",
    "  - lmsysorg/sglang:v0.5.21 -> v1.5.21",
    "  - nvcr.io/nvidia/tritonserver:26.01-py3 -> 27.01-py3",
    "  - public.ecr.aws/aws-cli/aws-cli:2.36.41: committed digest does not match the tag",
    "  - public.ecr.aws/docker/library/python:3.14.9-slim: committed digest does not match the tag (gco/services/inference_monitor_tls.py)",
    "  - public.ecr.aws/docker/library/python:3.14.9-slim -> 4.14.9-slim",
    "  - xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5: committed digest does not match the tag (lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml)",
    "  - kindest/node:v1.37.0: committed digest does not match the tag (.github/workflows/integration-tests.yml KIND_NODE_IMAGE)",
    "  - hadolint/hadolint:v2.14.0-debian: committed digest does not match the tag (.github/workflows)",
    "  - hadolint/hadolint:v2.14.0-debian -> v3.14.0-debian",
    "  - datreeio/CRDs-catalog (CRD_CATALOG_COMMIT): 0123456789ab -> 123456789abc",
    "  - pip-audit (PIP_AUDIT_VERSION): 2.10.1 -> v3.10.1",
    "  - cfn-lint (CFN_LINT_VERSION): 1.61.0 -> v2.61.0",
    "  - keda (keda): 2.20.2 -> 3.20.2",
    "  - kueue (kueue): 0.19.2 -> 1.19.2",
    # Every project archived, every npm version and every newest chart deprecated.
    "  - PyPI boto3 1.40.0 (pyproject.toml) is archived: moved to boto3-ng",
    "  - PyPI ruff 0.16.5 (pyproject.toml) is archived: moved to ruff-ng",
    "  - npm aws-cdk 2.1140.0 (package-lock.json, direct) is deprecated: use aws-cdk-ng instead",
    "  - Helm keda 2.20.2 (charts.yaml: keda) is deprecated: newest version 3.20.2 sets deprecated: true",
    "  - Helm slurm 1.2.3 (charts.yaml: slinky-slurm) is deprecated: newest version 2.2.3 sets deprecated: true",
    "Deprecated packages:      6",
    "  - metrics-server: v0.9.0-eksbuild.7 -> v1.9.0-eksbuild.7",
    "  - vpc-cni: v1.23.0-eksbuild.1 -> v2.23.0-eksbuild.1",
    "  - coredns: v1.14.0-eksbuild.1 -> v2.14.0-eksbuild.1",
    "  - kube-proxy: v1.37.0-eksbuild.1 -> v2.37.0-eksbuild.1",
    "  - kubernetes_version: 1.37 -> 2.37 (std support ends 2027-01-15)",
    # The other pinned minor's kube-proxy build is the EKS version section's
    # row, with that minor's own standard-support end.
    "  - kube-proxy@1.36: v1.36.0-eksbuild.1 -> v2.36.0-eksbuild.1",
    # The newer HyperPod AMI is the cue to try the newer minor in a release run.
    "  - HyperPod CreateCluster pin vs node AMIs: HyperPod node AMIs reach 2.37, HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is 1.37",
    "  - aurora-postgresql: 17.10 -> 18.10",
    "  - valkey: 9 -> 10",
    "  - emr-serverless: emr-7.14.0 -> emr-7.14.1",
    "  - bedrock mission_default_model_id: global.anthropic.claude-opus-5 -> global.anthropic.claude-opus-6",
    "  - bedrock codex_default_model_id: global.openai.gpt-5.6-sol -> global.openai.gpt-6.6-sol",
    # The Kimi generation marker folds into one model family.
    "  - bedrock opencode_default_model_id: global.moonshotai.kimi-k3 -> global.moonshotai.kimi-k4",
    "  - vector_store embedding_model_id: amazon.titan-embed-text-v2:0 -> amazon.titan-embed-text-v3:0",
    # Every default's foundation model is LEGACY, with the dates Bedrock gives.
    "  - bedrock mission_default_model_id: global.anthropic.claude-opus-5 is LEGACY since 2026-07-08;"
    " public extended access, at higher prices, from 2026-10-08; end of life 2027-01-08",
    "  - vector_store embedding_model_id: amazon.titan-embed-text-v2:0 is LEGACY since 2026-07-08;"
    " public extended access, at higher prices, from 2026-10-08; end of life 2027-01-08",
    "  - PCS_SUPPORTED_SLURM_VERSIONS: 27.05 is supported upstream (EOL 2999-12-31) but not listed",
    "  - PCS_MOUNT_EFS_SCRIPT: mount-efs-v1.0.0.sh -> mount-efs-v1.0.1.sh",
    "  - PCS_MOUNT_FSX_SCRIPT: mount-fsx-lustre-v1.0.0.sh -> mount-fsx-lustre-v1.0.1.sh",
    "  - PCS_CLOUDWATCH_LOGS_SCRIPT: configure-cloudwatch-logs-v1.0.0.sh -> configure-cloudwatch-logs-v1.0.1.sh",
    "  - DLAMI_SSM_PARAMETER: dlami-base-ubuntu2404 -> dlami-base-ubuntu2405 (newer PCS-ready DLAMI base)",
    "  - SAMPLE_NAME_PATTERN: al2023 -> al2024 (newer sample AMI base)",
    "PCS Slurm versions:       1",
    "PCS scripts and AMIs:     5",
    # The newest LTS major and the pinned major's own newest release.
    "  - NODE_VERSION: v24.21.0 -> v25.21.0 (newest in its line: v24.21.1)",
    "  - UV_VERSION: 0.12.11 -> 1.12.11",
    # The smoke Job's Docker Hub python and the sidecar's ECR Public copy are
    # looked up in their own registries and reported as one image.
    "  - docker.io/library/python:3.14.9-slim -> 4.14.9-slim (newest in its line: 3.14.10-slim)",
    "  - SESSION_MANAGER_PLUGIN_VERSION: 1.2.896.0 -> 2.2.896.0",
    "  - CLAUDE_CODE_VERSION: 2.1.252 -> 3.1.252",
    "  - CODEX_VERSION: 0.152.0 -> 1.152.0",
    "  - OPENCODE_VERSION: 1.18.31 -> 2.18.31",
    "  - https://github.com/astral-sh/ruff-pre-commit: v0.16.5 -> v1.16.5",
    "  - LAMBDA_PYTHON_RUNTIME: PYTHON_3_14 -> PYTHON_4_14",
    "  - LAMBDA_NODEJS_RUNTIME: NODEJS_24_X -> NODEJS_25_X",
    "  - python (LAMBDA_PYTHON_RUNTIME): 3.14 -> 4.14",
    # The Slurm patch on the same base is the sweep's row; the base move is
    # the Ubuntu LTS section's, because the registry publishes it.
    "  - ghcr.io/slinkyproject/slurmd:26.05.5-ubuntu24.04 -> 27.05.5-ubuntu24.04",
    "  - SLURM_IMAGE_TAG (gco/slurm_config.py): 26.05.5-ubuntu24.04 -> 26.05.5-ubuntu25.04 (Ubuntu 25.04 LTS)",
    "  - runner ubuntu-latest: ubuntu-22.04 -> ubuntu-24.04",
    "  - Trivy (install-trivy action default): v0.74.0 -> v1.74.0",
    "  - Crossplane function-go-templating (post-helm-crossplane.yaml): v0.12.5 -> v1.12.5",
    "  - kubectl (helm-installer Dockerfile): v1.37.1 -> v2.37.1",
    "  - kind node image (kindest/node): v1.37.0 -> v1.37.1",
    "Found 2 offline accelerator policy finding(s).",
    "Found 2 live EC2 catalog drift finding(s).",
    # The agent copy: a DaemonSet it lacks, a type of a family the catalog
    # lacks at the head of each list, a newer tag, and a Region the readme
    # now publishes to.
    "  - DaemonSets: 2 -> 3 (add health-monitoring-agent-non-accelerated)",
    "  - ml.p6.48xlarge (health-monitoring-agent): family p6 missing from gco/config/accelerator_catalog.json",
    "  - ml.trn2.48xlarge (health-monitoring-agent-non-nvidia): family trn2 missing from gco/config/accelerator_catalog.json",
    "  - HEALTH_MONITORING_AGENT_TAG: 1.0.2710.0_1.0.501.0 -> 2.0.2710.0_1.0.501.0",
    "  - HEALTH_MONITORING_AGENT_ACCOUNTS: 2 -> 3 Regions (add eu-south-2)",
    "HyperPod health agent:    5",
    "Incomplete lookups:       0",
    "  - ap-southeast-7: public Region without coordinates on the dashboard map — Asia Pacific (Thailand) (TH, TH-10)",
)

REPORT_SECTIONS = (
    "## Summary", "## Python Packages", "## npm Packages", "## Docker Images", "## Helm Charts",
    "## Deprecated Packages", "## EKS Add-ons", "## EKS Kubernetes Version", "## Aurora PostgreSQL Engine",
    "## ElastiCache Valkey Engine", "## Dashboard Region Coordinates", "## EMR Serverless",
    "## Bedrock Default Model", "## PCS Slurm Versions", "## PCS Lifecycle Scripts and AMIs",
    "## HyperPod Health Monitoring Agent", "## Accelerator Catalog and NodePools", "## Dockerfile.cli Pins",
    "## GCO Autopilot Pins", "## Pre-commit Hooks", "## CDK Enum Constants", "## Python Release",
    "## Runner Images", "## NVIDIA Run:ai API", "## Ubuntu LTS Base", "## CI Tooling",
    "## Action Required",
)  # fmt: skip

DRIFT_REPORT = (
    "| `NODE_VERSION` | v24.21.0 | v25.21.0 | v24.21.1 |",
    "| `UV_VERSION` | 0.12.11 | 1.12.11 | — |",
    "| docker.io/library/python, public.ecr.aws/docker/library/python | 3.14.9-slim | 4.14.9-slim | 3.14.10-slim |",
    "| [Python Packages](#python-packages) | 3 update(s) | routine |",
    "| [Deprecated Packages](#deprecated-packages) | 6 update(s) | routine |",
    "| PyPI | `boto3` | 1.40.0 | pyproject.toml | archived | moved to boto3-ng |",
    "| npm | `aws-cdk` | 2.1140.0 | package-lock.json, direct | deprecated | use aws-cdk-ng instead |",
    "| Helm | `kueue` | 0.19.2 | charts.yaml: kueue | deprecated | newest version 1.19.2 sets deprecated: true |",
    "| [Ubuntu LTS Base](#ubuntu-lts-base) | 1 update(s) | informational |",
    "| [ElastiCache Valkey Engine](#elasticache-valkey-engine) | 1 update(s) | routine |",
    "| valkey | 9 | 10 |",
    # A LEGACY default makes the Bedrock section act soon; its row names the deadline.
    "| [Bedrock Default Model](#bedrock-default-model) | 14 update(s) | act soon |",
    "| context.bedrock.mission_default_model_id | global.anthropic.claude-opus-5 | global.anthropic.claude-opus-6 |  |",
    "| context.bedrock.opencode_default_model_id | global.moonshotai.kimi-k3 |  | LEGACY since 2026-07-08;"
    " public extended access, at higher prices, from 2026-10-08; end of life 2027-01-08 |"
    " move the default to an ACTIVE model before 2027-01-08 |",
    "| [Dashboard Region Coordinates](#dashboard-region-coordinates) | 1 update(s) | routine |",
    "| ap-southeast-7 | Asia Pacific (Thailand) (TH, TH-10) | missing from REGION_COORDINATES | add the metro's (latitude, longitude) to REGION_COORDINATES in cli/dashboard/regions.py |",
    "| [HyperPod Health Monitoring Agent](#hyperpod-health-monitoring-agent) | 5 update(s) | routine |",
    "| DaemonSets (51-hyperpod-health-monitoring-agent.yaml) | 2 DaemonSets | 3 DaemonSets | add health-monitoring-agent-non-accelerated |",
    "| ml.p6.48xlarge (family p6) | missing (labelled none) | nvidia (health-monitoring-agent) | add the family to gco/config/accelerator_catalog.json |",
    "| HEALTH_MONITORING_AGENT_TAG (gco/hyperpod_config.py) | 1.0.2710.0_1.0.501.0 | 2.0.2710.0_1.0.501.0 | bump the tag; compare the release's chart templates |",
    "| HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py) | 2 Regions | 3 Regions | add eu-south-2 |",
    "re-run the live release",
    "| SLURM_IMAGE_TAG (gco/slurm_config.py) | 26.05.5-ubuntu24.04 | 26.05.5-ubuntu25.04 |",
    "| [PCS Slurm Versions](#pcs-slurm-versions) | 1 update(s) | act soon |",
    "| 2.27 | GET /api/v1/nodes | response field nodes[].gpuInfo.gpuType missing | update cli/capacity/runai.py and gco/config/runai_api_contract.json |",
    "| [NVIDIA Run:ai API](#nvidia-runai-api) | 1 update(s) | act soon |",
    # The OpenAPI version in the add row is the tree's SLURM_API_VERSION.
    "| PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py) | 25.11, 26.05 | 27.05 supported (EOL 2999-12-31) | add it once a cluster on it is confirmed to serve slurmrestd OpenAPI v0.0.45 |",
    # The runtime rows say the series moves with its copies, and with the
    # new series' enum offered the Python Release section stops saying wait.
    "lint:pins:consistency` fails a pull request that moves",
    "already exposes `Runtime.PYTHON_4_14`",
    "| PCS_MOUNT_EFS_SCRIPT (gco/stacks/pcs_cluster.py) | mount-efs-v1.0.0.sh | mount-efs-v1.0.1.sh |",
    "| DLAMI_SSM_PARAMETER (lambda/pcs-lookup/handler.py) | dlami-base-ubuntu2404 | dlami-base-ubuntu2405 (newer PCS-ready DLAMI base) |",
    "| `.` | aws-cdk | 2.1140.0 | 3.1140.0 | — | [npm](https://www.npmjs.com/package/aws-cdk) |",
    "#### Retire p2 from the GPU pool",
    "<!-- gco-deps-findings:begin -->",
    "<!-- gco-deps-findings:end -->",
    "gco deps scan -o json",
    *REPORT_SECTIONS,
)


def embedded_findings(report: str) -> dict[str, Any]:
    """The findings document embedded in the report between its markers and the JSON fence."""
    block = report.split("<!-- gco-deps-findings:begin -->\n", 1)[1].split(
        "<!-- gco-deps-findings:end -->", 1
    )[0]
    return json.loads(block.removeprefix("```json\n").rstrip("\n").removesuffix("```"))


def test_one_release_newer_on_every_surface_produces_a_complete_drift_report_with_every_section(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(
        checkout,
        FAKE_DRIFT="1",
        FAKE_RUNNER_IMAGES="drift",
        FAKE_ACCELERATOR="drift",
        FAKE_RUNAI_API="drift",
    )
    assert run.status == 0
    assert_lines(run.output, *DRIFT_CONSOLE)
    assert "kube-proxy@2.37" not in run.output
    assert "HyperPod node AMIs stop at" not in run.output
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("true", "true")
    assert_lines(run.report, *DRIFT_REPORT)
    assert "| public.ecr.aws/docker/library/python | 3.14.9-slim | 4.14.9-slim |" not in run.report
    assert "wait for the" not in run.report
    assert "Skipped checks" not in run.report
    assert f"Wrote report to {run.outputs['report_path']}" in run.output
    # The report is mirrored into the job summary.
    assert run.step_summary.startswith("# Dependency Update Report")
    findings = run.findings
    assert f"Wrote findings to {run.outputs['findings_path']}" in run.output
    assert (findings["has_drift"], findings["scan_complete"], findings["incomplete_reasons"]) == (
        True,
        True,
        [],
    )
    assert findings["surfaces"][0]["surface"] == "Python Packages"
    assert findings["surfaces"][-1]["surface"] == "Dependency Holds"
    python = run.surface("Python Packages")
    assert python["count"] == 3 and sorted(python["findings"][0]) == [
        "current",
        "latest",
        "name",
        "newest",
        "newest_age_days",
    ]
    docker = [
        row for row in run.surface("Docker Images")["findings"] if row["current"] == "3.14.9-slim"
    ]
    assert [
        (row["image"], row["latest"], row["latest_in_line"], row["spellings"]) for row in docker
    ] == [
        (
            "docker.io/library/python",
            "4.14.9-slim",
            "3.14.10-slim",
            ["docker.io/library/python", "public.ecr.aws/docker/library/python"],
        )
    ]
    (node,) = [
        row
        for row in run.surface("Dockerfile.cli Pins")["findings"]
        if row["pin"] == "NODE_VERSION"
    ]
    assert node["latest_in_line"] == "v24.21.1"
    (cdk,) = [row for row in run.surface("npm Packages")["findings"] if row["package"] == "aws-cdk"]
    retired = run.surface("Deprecated Packages")
    assert (retired["urgency"], retired["count"]) == ("routine", 6)
    assert retired["findings"][2] == {
        "ecosystem": "npm",
        "package": "aws-cdk",
        "version": "2.1140.0",
        "source": "package-lock.json, direct",
        "status": "deprecated",
        "detail": "use aws-cdk-ng instead",
    }
    assert (cdk["graph"], cdk["current"], cdk["latest"]) == (".", "2.1140.0", "3.1140.0")
    emr = run.surface("EMR Serverless")["findings"][0]
    assert (emr["release"], emr["current"], emr["latest"]) == (
        "emr-serverless",
        "emr-7.14.0",
        "emr-7.14.1",
    )
    eks = run.surface("EKS Kubernetes Version")
    assert eks["count"] == 2 and eks["findings"][0]["standard_support_ends"] == "2027-01-15"
    row = eks["findings"][1]
    assert (row["pin"], row["current"], row["latest"], row["standard_support_ends"]) == (
        "kube-proxy@1.36", "v1.36.0-eksbuild.1", "v2.36.0-eksbuild.1", "2026-09-15",
    )  # fmt: skip
    slurm = run.surface("PCS Slurm Versions")
    assert (slurm["urgency"], slurm["count"], sorted(slurm["findings"][0])) == (
        "act soon",
        1,
        ["action", "current", "pin", "upstream"],
    )
    (sample,) = [
        row
        for row in run.surface("PCS Lifecycle Scripts and AMIs")["findings"]
        if row["pin"].startswith("SAMPLE_NAME_PATTERN")
    ]
    assert sample["latest"] == "al2024 (newer sample AMI base)"
    accelerator = run.surface("Accelerator Catalog and NodePools")
    assert "Retire p2 from the GPU pool" in accelerator["offline_report_markdown"]
    assert accelerator["count"] == 4
    (tag,) = [
        row
        for row in run.surface("HyperPod Health Monitoring Agent")["findings"]
        if row["pin"].startswith("HEALTH_MONITORING_AGENT_TAG")
    ]
    assert (tag["current"], tag["upstream"], tag["action"]) == (
        "1.0.2710.0_1.0.501.0",
        "2.0.2710.0_1.0.501.0",
        "bump the tag; compare the release's chart templates",
    )
    bedrock = run.surface("Bedrock Default Model")
    legacy = [row for row in bedrock["findings"] if row["lifecycle"]]
    assert (bedrock["urgency"], [row["key"] for row in legacy]) == (
        "act soon",
        [f"context.bedrock.{leaf}" for leaf in lib.BEDROCK_MODEL_KEYS]
        + ["context.vector_store.embedding_model_id"],
    )
    assert legacy[0] == {
        "key": "context.bedrock.mission_default_model_id",
        "current": "global.anthropic.claude-opus-5",
        "latest": "",
        "lifecycle": "LEGACY since 2026-07-08; public extended access, at higher prices, from"
        " 2026-10-08; end of life 2027-01-08",
        "action": "move the default to an ACTIVE model before 2027-01-08",
    }
    assert len([record for record in findings["surfaces"] if record["count"] > 0]) >= 18
    # What is embedded is the document itself.
    embedded = embedded_findings(run.report)
    assert embedded["schema"] == "gco.dependency-scan.findings/1"
    assert embedded["surfaces"] == findings["surfaces"]


def test_without_aws_credentials_every_credential_dependent_section_is_skipped_and_the_scan_is_incomplete(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, FAKE_AWS="none")
    assert run.status == 0
    assert_lines(
        run.output,
        "No AWS credentials available (scan needs eks:DescribeAddonVersions)",
        "No AWS credentials available (scan needs eks:DescribeClusterVersions)",
        "No AWS credentials available (scan needs rds:DescribeDBEngineVersions)",
        "No AWS credentials available (scan needs elasticache:DescribeCacheEngineVersions)",
        "ElastiCache Valkey:       (skipped)",
        "Dashboard Region coords:  (skipped)",
        "No AWS credentials available (scan needs ssm:GetParametersByPath on /aws/service/global-infrastructure/regions)",
        "No AWS credentials available (scan needs elasticmapreduce:ListReleaseLabels)",
        "No AWS credentials available (scan needs bedrock:ListInferenceProfiles)",
        "No AWS credentials available for the online EC2 catalog check",
        "No AWS credentials available (scan needs s3:ListBucket on aws-pcs-repo-*, ssm:GetParametersByPath and ec2:DescribeImages)",
        "EKS add-ons outdated:     (skipped)",
        # The Slurm-version half reads a public page, so it still runs.
        "PCS Slurm versions:       0",
        "Run:ai API contract:      0",
        "every published version from the contract's minimum serves what the reader uses.",
        "PCS scripts and AMIs:     (skipped)",
        "Accelerator catalog:      0 (online skipped)",
        "No drift was found in completed checks, but the scan is incomplete.",
        # Each skip has the INCOMPLETE line the workflow's failure points at.
        "INCOMPLETE: EKS Add-ons skipped: No AWS credentials available (scan needs eks:DescribeAddonVersions)",
        "INCOMPLETE: The online accelerator catalog check skipped: No AWS credentials available for the online EC2 catalog check",
    )
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("false", "false")
    assert (
        "_Incomplete or skipped checks: EKS add-ons skipped: No AWS credentials" in run.step_summary
    )
    for pattern in ("aws eks", "aws elasticache", "aws s3api"):
        assert run.called(pattern) == 0, pattern
    assert run.called(
        r"curl https://docs\.aws\.amazon\.com/pcs/latest/userguide/slurm-versions\.html$"
    )


def test_the_cdk_enum_check_reads_the_interpreter_cdk_enum_python_names_not_python3(
    checkout: Path, world: World, scan: Callable[..., ScanRun]
) -> None:
    # The scan's own python3 has no aws_cdk here and the named interpreter
    # does, so a completed enum check can only have read the latter.
    named = write_program(
        world.bin / "cdk-latest-python",
        'import os, sys\nos.environ["FAKE_AWS_CDK"] = "present"\nos.execvp("python3", ["python3", *sys.argv[1:]])\n',
    )
    run = scan(checkout, FAKE_AWS_CDK="absent", CDK_ENUM_PYTHON=str(named))
    assert run.status == 0
    assert "CDK enum constants:       0" in run.output
    assert "aws-cdk-lib not importable" not in run.output
    assert run.outputs["scan_complete"] == "true"
    # A named interpreter that cannot import aws_cdk is a skipped check,
    # never a silent fallback to the scan's pinned copy.
    run = scan(
        checkout, FAKE_AWS_CDK="present", CDK_ENUM_PYTHON=str(world.tmp / "absent" / "python")
    )
    assert "CDK enum constants:       (skipped)" in run.output
    assert run.outputs["scan_complete"] == "false"


def test_with_drift_and_skipped_sections_the_report_carries_the_incomplete_warning_and_the_collapsed_skip_list(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(
        checkout,
        FAKE_AWS="none",
        FAKE_DRIFT="1",
        FAKE_RUNNER_IMAGES="fail",
        FAKE_AWS_CDK="absent",
        FAKE_RUNAI_API="fail",
    )
    assert run.status == 0
    assert_lines(
        run.output,
        "Could not read the NVIDIA Run:ai API reference",
        "Run:ai API contract:      (skipped)",
        "aws-cdk-lib not importable. Install with 'pip install aws-cdk-lib' to enable.",
        "Could not read the actions/runner-images catalog",
        "CDK enum constants:       (skipped)",
        "Runner images:            (skipped)",
    )
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("true", "false")
    assert_lines(
        run.report,
        "> **Incomplete scan.** Zero-count surfaces are provisional, not confirmed current.",
        "> One or more credential-dependent or optional checks were skipped; see the workflow log.",
        "| EKS Add-ons | skipped | — |",
        "<summary>Skipped checks</summary>",
        "- **EKS Add-ons:** No AWS credentials available",
        "- **ElastiCache Valkey Engine:** No AWS credentials available",
        "- **Dashboard Region Coordinates:** No AWS credentials available",
        "- **CDK Enum Constants:** aws-cdk-lib not importable",
        "- **Runner Images:** Could not read the actions/runner-images catalog",
        "- **NVIDIA Run:ai API:** Could not read the NVIDIA Run:ai API reference",
        # A zero-count surface in an incomplete scan is provisional.
        "| Base-image Security Epochs | no drift found (incomplete scan) | — |",
    )


def test_an_unreachable_network_marks_every_lookup_incomplete_instead_of_inventing_drift(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(
        checkout,
        FAKE_NETWORK="down", FAKE_PIP="list-fails", FAKE_AWS_ADDON="invalid", FAKE_AWS_K8S="fail",
        FAKE_AWS_AURORA="invalid", FAKE_AWS_VALKEY="invalid", FAKE_REGION_LIST="fail", FAKE_AWS_EMR="empty",
        FAKE_AWS_BEDROCK="empty", FAKE_BEDROCK_LIFECYCLE="fail", FAKE_AWS_PCS="empty", FAKE_HELM="oci-fails",
        FAKE_ACCELERATOR="error",
    )  # fmt: skip
    assert run.status == 0
    assert_lines(
        run.output,
        "Public Region list lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/global-infrastructure/regions).",
        "INCOMPLETE: pip list --outdated failed.",
        "INCOMPLETE: PyPI lookup failed or returned an invalid version for build dependency setuptools.",
        "INCOMPLETE: npm registry lookup failed or returned an invalid version for aws-cdk.",
        "INCOMPLETE: Container registry tag lookup failed for docker.io/library/busybox.",
        "INCOMPLETE: Container manifest lookup failed for public.ecr.aws/aws-cli/aws-cli:2.36.41.",
        "INCOMPLETE: Container manifest lookup failed for public.ecr.aws/docker/library/python:3.14.9-slim.",
        "INCOMPLETE: Container manifest lookup failed for xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5.",
        "INCOMPLETE: Helm repository refresh failed for keda (https://kedacore.github.io/charts).",
        "INCOMPLETE: Helm OCI lookup failed for oci://registry.k8s.io/kueue/charts/kueue.",
        "HyperPod chart lookup failed (aws/sagemaker-hyperpod-cli helm_chart on raw.githubusercontent.com).",
        "HyperPod health agent:    (skipped)",
        "EKS add-on lookup failed or returned an invalid version for eks-pod-identity-agent in us-east-1.",
        "EKS Kubernetes version lookup failed: An error occurred (AccessDeniedException)",
        "Aurora PostgreSQL engine lookup failed or returned an invalid version for major 17.",
        "ElastiCache Valkey engine lookup failed or returned no valid version.",
        "EMR release-label lookup failed or returned an empty response.",
        "Bedrock model lookup failed or returned no active release in the model family of context.bedrock.mission_default_model_id.",
        "INCOMPLETE: Bedrock model lifecycle lookup failed for anthropic.claude-opus-5 (context.bedrock.mission_default_model_id).",
        "Could not read the supported Slurm versions from the AWS PCS User Guide (network, or the page layout changed).",
        "PCS lifecycle script listing failed or returned no objects (s3://aws-pcs-repo-us-east-1/aws-pcs-node-lifecycle-scripts/).",
        "INCOMPLETE: Node.js release-schedule lookup failed or returned no active LTS major.",
        "INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin CDK_VERSION.",
        "npm lookup for @anthropic-ai/claude-code failed (network).",
        "INCOMPLETE: Pre-commit tag lookup failed for https://github.com/astral-sh/ruff-pre-commit (GitHub API: transport error).",
        "endoflife.date query failed (network or schema change).",
        "INCOMPLETE: GitHub release lookup failed for Trivy (install-trivy action default) (aquasecurity/trivy) (GitHub API: transport error).",
        "INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin UV_VERSION (GitHub API: transport error).",
        "INCOMPLETE: Upstream version lookup failed for Dockerfile.cli pin SESSION_MANAGER_PLUGIN_VERSION (GitHub API: transport error).",
        "INCOMPLETE: kubectl stable-version lookup failed for minor 1.37.",
        "INCOMPLETE: Container registry lookup failed for kindest/node minor 1.37.",
        "Offline accelerator validator failed operationally.",
        "Online accelerator scanner failed operationally.",
    )
    # The accelerator failures are findings, so drift is reported.
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("true", "false")
    assert_lines(
        run.report,
        "**Status: OPERATIONAL ERROR.**",
        "The deterministic validator exited with status 2.",
        "The online scanner exited with status 2.",
        "    boto3 is not installed",
        "> Recorded failures: ",
        "- **Incomplete lookup or parse:** pip list --outdated failed.",
    )


GITHUB_BACKED_LOOKUPS = (
    "GitHub release lookup failed for Trivy (install-trivy action default) (aquasecurity/trivy)",
    "GitHub release lookup failed for kind (kubernetes-sigs/kind)",
    "GitHub release lookup failed for Crossplane function-go-templating (post-helm-crossplane.yaml) (crossplane-contrib/function-go-templating)",
    "GitHub commit lookup failed for datreeio/CRDs-catalog main",
    "GitHub release lookup failed for pip-audit (PIP_AUDIT_VERSION) (pypa/pip-audit)",
    "GitHub release lookup failed for cfn-lint (CFN_LINT_VERSION) (aws-cloudformation/cfn-lint)",
    "Pre-commit tag lookup failed for https://github.com/astral-sh/ruff-pre-commit",
    "Pre-commit tag lookup failed for https://github.com/DavidAnson/markdownlint-cli2",
    "Upstream version lookup failed for Dockerfile.cli pin AWSCLI_VERSION",
    "Upstream version lookup failed for Dockerfile.cli pin DOCKER_VERSION",
    "Upstream version lookup failed for Dockerfile.cli pin BUILDX_VERSION",
    "Upstream version lookup failed for Dockerfile.cli pin UV_VERSION",
    "Upstream version lookup failed for Dockerfile.cli pin SESSION_MANAGER_PLUGIN_VERSION",
)


def test_a_rate_limited_github_api_names_the_exhausted_bucket_and_the_remedy_on_every_github_backed_lookup(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, FAKE_GITHUB="ratelimit")
    assert run.status == 0
    why = " (GitHub API: rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN)."
    # Ten CI-tooling releases, the CRD catalog's head, two GitHub-hosted
    # hooks and five Dockerfile.cli pins read api.github.com: all eighteen go
    # incomplete together, and every line says the same thing.
    assert_lines(run.output, *(f"INCOMPLETE: {lookup}{why}" for lookup in GITHUB_BACKED_LOOKUPS))
    # Other hosts are untouched: the npm-backed CDK pin still resolves.
    assert "Dockerfile.cli pin CDK_VERSION" not in run.output
    assert "Incomplete lookups:       18" in run.output
    assert run.outputs["scan_complete"] == "false"
    assert run.called(r".*\[bearer\]") == 0
    # A clean but incomplete scan writes no report; the cause still reaches
    # the operator through the job summary.
    assert run.outputs["has_drift"] == "false"
    assert "No drift was found in completed checks, but the scan is incomplete." in run.output
    assert (
        "rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN" in run.step_summary
    )


def test_github_token_is_sent_as_a_bearer_token_to_api_github_com_and_nowhere_else(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, GITHUB_TOKEN="ghs_scan_token")
    assert "Incomplete lookups:       0" in run.output
    assert run.outputs["scan_complete"] == "true"
    for url in (
        "https://api.github.com/repos/aquasecurity/trivy/releases/latest",
        "https://api.github.com/repos/astral-sh/ruff-pre-commit/tags?per_page=100",
        "https://api.github.com/repos/aws/aws-cli/tags?per_page=20",
    ):
        assert f"curl {url} [bearer]" in run.calls, url
    github = [call for call in run.calls if call.startswith("curl https://api.github.com/")]
    assert github and all(call.endswith(" [bearer]") for call in github)
    assert not [call for call in run.calls if "[bearer]" in call and call not in github]
    # A rate limit hit with a token is the token's own bucket.
    run = scan(checkout, GITHUB_TOKEN="ghs_scan_token", FAKE_GITHUB="ratelimit")
    assert (
        "INCOMPLETE: GitHub release lookup failed for Trivy (install-trivy action default) (aquasecurity/trivy)"
        " (GitHub API: rate limit exceeded for the authenticated token)."
    ) in run.output
    assert "set GITHUB_TOKEN" not in run.output
    assert run.outputs["scan_complete"] == "false"


def test_a_token_the_github_api_refuses_falls_back_to_an_anonymous_read_and_the_scan_stays_complete(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, GITHUB_TOKEN="ghs_blocked_by_org", FAKE_GITHUB="refuse-token")
    assert "Incomplete lookups:       0" in run.output
    assert "token refused" not in run.output
    assert run.outputs["scan_complete"] == "true"
    for url in (
        "https://api.github.com/repos/aquasecurity/trivy/releases/latest",
        "https://api.github.com/repos/astral-sh/uv/releases/latest",
    ):
        assert f"curl {url} [bearer]" in run.calls and f"curl {url}" in run.calls, url


def test_the_remaining_lookup_and_parse_failure_branches_each_degrade_as_designed(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    # pip cannot install, the k8s API answers nothing parseable, EMR lists
    # only previews, the online summary disagrees with its exit status.
    run = scan(
        checkout,
        FAKE_PIP="install-fails",
        FAKE_AWS_K8S="empty",
        FAKE_AWS_EMR="unparseable",
        FAKE_ACCELERATOR="inconsistent",
    )
    assert_lines(
        run.output,
        "INCOMPLETE: Python dependency installation failed.",
        "EKS Kubernetes version response contained no parseable standard-support versions.",
        "EMR release-label response contained no parseable stable releases.",
        "Online accelerator scan returned an inconsistent result.",
    )
    assert "The command exit status disagreed with its JSON drift summary." in run.report
    run = scan(checkout, FAKE_PIP="malformed", FAKE_ACCELERATOR="malformed")
    assert_lines(
        run.output,
        "INCOMPLETE: pip list --outdated returned malformed JSON.",
        "Online accelerator scan summary could not be parsed.",
    )
    run = scan(checkout, FAKE_ACCELERATOR="drift-unparseable")
    reason = "The validator reported drift but emitted no parseable actionable findings."
    assert f"INCOMPLETE: Offline accelerator catalog validation: {reason}" in run.output
    assert reason in run.report
    # A new EMR major with no newer patch in the pinned line, listed in the
    # Spark-runtime family on the second page: the scan pages and ranks
    # across both label families.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_EMR_DRIFT="major")
    assert "  - emr-serverless: emr-7.14.0 -> emr-spark-8.14.0 (new major available)" in run.output
    # Unhealthy companions are drift; missing ones too.
    run = scan(checkout, FAKE_COMPANIONS="unhealthy")
    assert_lines(
        run.output,
        "  - companion memory: deprecated: use the maintained fork instead",
        "  - companion aws-docs: yanked: 1.0.0",
    )
    assert (
        "| companion memory (npm: @modelcontextprotocol/server-memory) | `launch-time (unpinned)` | deprecated: use the"
        " maintained fork instead | [registry](https://www.npmjs.com/package/@modelcontextprotocol/server-memory) |"
    ) in run.report
    run = scan(checkout, FAKE_COMPANIONS="missing")
    assert_lines(run.output, "  - companion memory: missing", "  - companion aws-docs: missing")
    # A remote companion that is gone or whose host no longer resolves is drift.
    run = scan(checkout, FAKE_REMOTE_COMPANION="gone")
    assert "  - companion wiki: gone: HTTP 404" in run.output
    assert "| companion wiki (remote) | `launch-time (unpinned)` | gone: HTTP 404 |" in run.report
    run = scan(checkout, FAKE_REMOTE_COMPANION="dns")
    assert "  - companion wiki: unreachable: DNS lookup failed" in run.output


def test_an_image_merge_that_fails_keeps_one_row_per_lookup_and_a_node_pin_current_in_its_line_drops_the_line_column(
    checkout: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The per-image merge failing leaves the scan incomplete but reports each
    # lookup's row as it came: the ECR Public spelling keeps its own row.
    with monkeypatch.context() as patch:

        def broken(*_args: object) -> list[str]:
            raise ValueError("merge failed")

        patch.setattr(lib, "merge_image_spellings", broken)
        run = scan(checkout, FAKE_DRIFT="1")
    assert "Could not merge the image sweep's rows by image." in run.output
    assert "| public.ecr.aws/docker/library/python | 3.14.9-slim | 4.14.9-slim |" in run.report
    # A newer LTS major while the pin is its line's newest release: no line
    # to report, so the Dockerfile.cli table has no line column.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_NODE_LINE="current")
    assert "  - NODE_VERSION: v24.21.0 -> v25.21.0" in run.output
    assert "NODE_VERSION: v24.21.0 -> v25.21.0 (newest in its line" not in run.output
    lines = run.report.splitlines()
    assert "| `NODE_VERSION` | v24.21.0 | v25.21.0 |" in lines
    assert "| `UV_VERSION` | 0.12.11 | 1.12.11 |" in lines


def test_pre_commit_revisions_that_are_not_semver_are_handled(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Full SHAs pass, mutable refs and other hosts are incomplete.
    root = make_consistent_checkout(tmp_path / "checkout")
    with (root / ".pre-commit-config.yaml").open("a", encoding="utf-8") as config:
        config.write(
            "  - repo: https://github.com/pre-commit/mirrors-mypy\n"
            "    rev: 0123456789abcdef0123456789abcdef01234567\n    hooks:\n      - id: mypy\n"
            "  - repo: https://github.com/adrienverge/yamllint\n    rev: main\n    hooks:\n      - id: yamllint\n"
            "  - repo: https://gitlab.com/someone/hook\n    rev: v1.0.0\n    hooks:\n      - id: hook\n"
            "  - repo: local\n    hooks:\n      - id: local-check\n"
        )
    build_catalog(world, root, monkeypatch)
    run = scan(root)
    assert_lines(
        run.output,
        "INCOMPLETE: Unsupported mutable or non-semver pre-commit rev 'main' for https://github.com/adrienverge/yamllint.",
        "INCOMPLETE: Pre-commit tag lookup failed for https://gitlab.com/someone/hook.",
    )
    assert "mirrors-mypy" not in run.output
    assert not [call for call in run.calls if "mirrors-mypy" in call]


def edit(path: Path, *replacements: tuple[str, str]) -> None:
    """Apply literal replacements to a fixture file, each of which must apply."""
    text = path.read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in text, (path, old)
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")


def test_version_consistency_findings_name_every_copy_that_disagrees_or_is_missing(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    # The ruff pin: pre-commit ahead of pyproject; npm: package.json behind
    # Dockerfile.cli; the CDK CLI only in Dockerfile.cli; Node: .nvmrc gone
    # and Dockerfile.cli on 22; a literal HELM_VERSION in a workflow;
    # KUBECTL_VERSION disagreeing; CALICO_VERSION pinned twice; a non-exact
    # build-system pin; a Lambda requirements copy behind pyproject; one
    # digest tag pinned twice; the Slurm smoke Job's Python refreshed without
    # the sidecar's; a kubernetes client one minor behind cdk.json (in the
    # lock too, so only the skew row fires).
    edit(root / ".pre-commit-config.yaml", ("rev: v0.16.5", "rev: v0.17.0"))
    edit(
        root / "package.json",
        ('"packageManager": "npm@12.0.2"', '"packageManager": "npm@11.0.0"'),
        ('"aws-cdk": "2.1140.0"', '"aws-cdk": "^2"'),
    )
    (root / ".nvmrc").unlink()
    edit(
        root / "Dockerfile.cli",
        ("ARG NODE_VERSION=v24.21.0", "ARG NODE_VERSION=v22.0.0"),
        ("ARG KUBECTL_VERSION=v1.37.1", "ARG KUBECTL_VERSION=v1.37.9"),
    )
    with (root / ".github/workflows/lint.yml").open("a", encoding="utf-8") as lint:
        lint.write(
            '  stray:\n    runs-on: ubuntu-latest\n    env:\n      HELM_VERSION: "v4.0.0"\n      CALICO_VERSION: "v3.29.0"\n    steps:\n      - run: echo\n'
        )
    edit(
        root / "pyproject.toml",
        ('requires = ["setuptools==84.0.0"]', 'requires = ["setuptools>=84"]'),
        (
            'dependencies = ["boto3==1.40.0"]',
            'dependencies = ["boto3==1.40.0", "kubernetes==36.0.3"]',
        ),
    )
    write(root / "requirements-lock.txt", "boto3==1.40.0\nkubernetes==36.0.3\nruff==0.16.5\n")
    write(root / "lambda/helm-installer/requirements.txt", "boto3==1.39.0\n")
    write(
        root / "scripts/live_release_validation/manifests/second.yaml",
        f"kind: Pod\nspec:\n  containers:\n    - image: public.ecr.aws/docker/library/busybox:1.38.0@sha256:{DIGEST_A}\n",
    )
    edit(
        root / "scripts/live_release_validation/manifests/slurm-smoke.yaml",
        (f"@sha256:{DIGEST_A}", f"@sha256:{DIGEST_B}"),
    )
    build_catalog(world, root, monkeypatch)
    run = scan(root)
    # Every row but the npm-management one comes from check_version_pins.py,
    # whose own tests cover each rule; here they must reach the log, the
    # report table and the findings document unchanged.
    assert_lines(
        run.output,
        "  - ruff (pyproject / pre-commit / lint action): 0.16.5 in pyproject.toml [dev], .github/workflows/lint.yml (job ruff, step 2); 0.17.0 in .pre-commit-config.yaml (astral-sh/ruff-pre-commit rev)",
        "  - Node.js major (runtime / packages / CLI container): 24 in gco/stacks/constants.py LAMBDA_NODEJS_RUNTIME, package.json engines.node; 22 in Dockerfile.cli ARG NODE_VERSION; missing from .nvmrc",
        "  - npm (packageManager / CLI container): 11.0.0 in package.json packageManager; 12.0.2 in Dockerfile.cli ARG NPM_VERSION",
        "  - AWS CDK CLI (package / CLI container): 2.1140.0 in Dockerfile.cli ARG CDK_VERSION; missing from package.json devDependencies.aws-cdk",
        "  - npm dependency management: package.json: devDependencies.aws-cdk must use an exact version pin",
        "  - CALICO_VERSION (across workflows): v3.30.0 in .github/workflows/integration-tests.yml; v3.29.0 in .github/workflows/lint.yml (job stray)",
        "  - HELM_VERSION (literal workflow copy reintroduced): v4.0.0 in .github/workflows/lint.yml (job stray); derive it from lambda/helm-installer/Dockerfile pins v4.2.4",
        "  - KUBECTL_VERSION (helm-installer Dockerfile / Dockerfile.cli): v1.37.1 in lambda/helm-installer/Dockerfile; v1.37.9 in Dockerfile.cli ARG KUBECTL_VERSION",
        "  - build-system requires (pyproject.toml): 'setuptools>=84' must be an exact ==X.Y.Z pin",
        "  - kubernetes Python client (pyproject.toml / cdk.json): kubernetes==36.0.3 is one minor behind EKS 1.37; pin kubernetes==37.x once a stable release is on PyPI",
        "  - Lambda runtime pins: lambda/helm-installer/requirements.txt: boto3==1.39.0 must match pyproject.toml 1.40.0",
        "  - Image digest copies: public.ecr.aws/docker/library/busybox: tag 1.38.0 has 2 digests: 11111111… in scripts/live_release_validation/manifests/second.yaml, 22222222… in scripts/live_release_validation/manifests/smoke.yaml",
        f"  - ENDPOINT_TLS_PROXY_IMAGE (TLS sidecar / smoke manifests): python:3.14.9-slim@sha256:{DIGEST_A} in gco/services/inference_monitor_tls.py ENDPOINT_TLS_PROXY_IMAGE; python:3.14.9-slim@sha256:{DIGEST_B} in scripts/live_release_validation/manifests/slurm-smoke.yaml",
        "Version consistency:      13",
    )
    assert run.outputs["has_drift"] == "true"
    assert_lines(
        run.report,
        "| kubernetes Python client (pyproject.toml / cdk.json) | kubernetes==36.0.3 is one minor behind EKS 1.37; pin kubernetes==37.x once a stable release is on PyPI |",
        "## Version Consistency",
        "| Lambda runtime pins | lambda/helm-installer/requirements.txt: boto3==1.39.0 must match pyproject.toml 1.40.0 |",
    )
    consistency = run.surface("Version Consistency")
    assert consistency["count"] == 13
    (npm,) = [
        row
        for row in consistency["findings"]
        if row["what"] == "npm (packageManager / CLI container)"
    ]
    assert (
        npm["pinned_values"]
        == "11.0.0 in package.json packageManager; 12.0.2 in Dockerfile.cli ARG NPM_VERSION"
    )


def test_a_kind_node_image_pinned_by_tag_alone_is_a_consistency_finding_and_its_tag_is_still_checked(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    edit(
        root / ".github/workflows/integration-tests.yml",
        (
            f'node_image: "kindest/node:v1.37.0@sha256:{"6" * 64}"',
            'node_image: "kindest/node:v1.37.0"',
        ),
    )
    build_catalog(world, root, monkeypatch)
    run = scan(root, FAKE_DRIFT="1")
    # The tag half still rides the same-minor patch check.
    assert "  - kind node image (kindest/node): v1.37.0 -> v1.37.1" in run.output
    assert "INCOMPLETE: Container registry lookup failed for kindest/node" not in run.output
    # No digest to bind, so no manifest lookup and no false digest row.
    assert run.called(r"skopeo inspect --retry-times 3 --raw docker://kindest/node") == 0
    assert "kindest/node:v1.37.0: committed digest does not match" not in run.output
    # The missing digest is the finding.
    assert (
        "  - kind node image (integration-tests.yml): kindest/node:v1.37.0 is not pinned by digest"
        in run.output
    )
    assert (
        "| kind node image (integration-tests.yml) | kindest/node:v1.37.0 is not pinned by digest; use the"
        " kindest/node:<tag>@sha256:<digest> reference from the kind release notes |"
    ) in run.report
    assert run.outputs["has_drift"] == "true"


def test_stale_security_epochs_expiring_suppressions_and_a_stale_lockfile_are_reported_with_their_numbers(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    today = datetime.date.today().isoformat()  # noqa: DTZ011
    edit(
        root / "Dockerfile.cli",
        (f"ARG APT_SECURITY_EPOCH={today}", "ARG APT_SECURITY_EPOCH=2020-01-01"),
    )
    write(
        root / "Dockerfile.dashboard",
        "FROM python:3.14.9-slim AS builder\nARG APT_SECURITY_EPOCH=2020-01-02\n",
    )
    write(
        root / "lambda/tls-certificate-manager/Dockerfile",
        "FROM public.ecr.aws/lambda/python:3.14\nARG DNF_SECURITY_EPOCH=2020-01-03\n",
    )
    write(root / ".github/config/.trivyignore", f"CVE-2026-0002 exp:{today} justification\n")
    write(root / "requirements-lock.txt", "boto3==1.39.0\nruff==0.16.5\n")
    build_catalog(world, root, monkeypatch)
    run = scan(root, SECURITY_EPOCH_STALE_DAYS="45", SUPPRESSION_EXPIRY_WARN_DAYS="30")
    for pattern in (
        r"  - Dockerfile\.cli \(APT_SECURITY_EPOCH\): 2020-01-01 \(\d+ days old\)",
        r"  - Dockerfile\.dashboard \(APT_SECURITY_EPOCH\): 2020-01-02 \(\d+ days old\)",
        r"  - lambda/tls-certificate-manager/Dockerfile \(DNF_SECURITY_EPOCH\): 2020-01-03 \(\d+ days old\)",
        r"  - \.trivyignore: CVE-2026-0002 expires \S+ \(0 days\)",
    ):
        assert re.search(pattern, run.output), pattern
    assert "  - direct dep version mismatch: boto3==1.40.0 (lock has 1.39.0)" in run.output
    assert_lines(
        run.report,
        "## Base-image Security Epochs",
        "## Suppression Expiries",
        "## Lockfile Freshness",
        "| `boto3` | `1.40.0` | `1.39.0` |",
    )
    # A direct dependency absent from the lock, and an unreadable lock.
    write(root / "requirements-lock.txt", "ruff==0.16.5\n")
    assert "  - direct dep missing from requirements-lock.txt: boto3==1.40.0" in scan(root).output
    (root / "requirements-lock.txt").unlink()
    assert (
        "INCOMPLETE: Lockfile freshness validation failed; inspect its error above."
        in scan(root).output
    )


EMPTY_TREE_LINES = (
    "INCOMPLETE: Could not enumerate optional dependency groups from pyproject.toml.",
    "INCOMPLETE: Python dependency installation failed and optional groups could not be enumerated.",
    "INCOMPLETE: Could not parse direct Python dependencies from pyproject.toml.",
    "INCOMPLETE: Could not parse [build-system] requirements from pyproject.toml.",
    "INCOMPLETE: Could not enumerate repository-owned npm package manifests.",
    "INCOMPLETE: Could not parse Helm chart value images.",
    "INCOMPLETE: Could not read the default images from gco/stacks/default_images.json.",
    "INCOMPLETE: Could not parse an immutable AWS_CLI_IMAGE from gco/services/inference_monitor_deployments.py.",
    "INCOMPLETE: Could not parse an immutable ENDPOINT_TLS_PROXY_IMAGE from gco/services/inference_monitor_tls.py.",
    "INCOMPLETE: No digest-pinned smoke images found under scripts/live_release_validation/manifests/.",
    "INCOMPLETE: Could not parse the Crossplane function-go-templating package from post-helm-crossplane.yaml.",
    "INCOMPLETE: lambda/helm-installer/charts.yaml is missing.",
    "Could not read EKS add-on pins from gco/stacks/regional_stack.py.",
    "Could not read AURORA_POSTGRES_VERSION from gco/stacks/constants.py.",
    "Could not read VALKEY_MAJOR_ENGINE_VERSION from gco/stacks/constants.py.",
    "Could not read REGION_COORDINATES from cli/dashboard/regions.py.",
    "Could not read the EMR Serverless release-label pin from gco/stacks/constants.py.",
    "Could not read PCS_SUPPORTED_SLURM_VERSIONS and the managed slurm_version default from gco/pcs_config.py.",
    "Could not read the PCS lifecycle script pins from gco/stacks/pcs_cluster.py.",
    "Could not read the agent DaemonSets from lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml.",
    "PCS Slurm versions:       (skipped)",
    "HyperPod health agent:    (skipped)",
    "Could not read context.bedrock.mission_default_model_id from cdk.json.",
    "INCOMPLETE: Dockerfile.cli is missing.",
    "cli/autopilot.py not found.",
    "INCOMPLETE: .pre-commit-config.yaml is missing.",
    "INCOMPLETE: Could not parse the current or latest Lambda Python runtime enum.",
    "INCOMPLETE: Could not parse the current or latest Lambda Node.js runtime enum.",
    "Could not parse LAMBDA_PYTHON_RUNTIME for the Python release comparison.",
    "Could not parse SLURM_IMAGE_TAG from gco/slurm_config.py for the Ubuntu LTS comparison.",
    "Ubuntu LTS base:          (skipped)",
    "INCOMPLETE: Could not parse the committed version pin for Trivy (install-trivy action default).",
    "INCOMPLETE: Could not parse the kubectl pin from lambda/helm-installer/Dockerfile.",
    "INCOMPLETE: Could not parse the kind node-image pin from integration-tests.yml.",
    "INCOMPLETE: Could not parse CRD_CATALOG_COMMIT from .github/scripts/validate_k8s_manifests.py.",
    "INCOMPLETE: Could not parse the committed version pin for pip-audit (PIP_AUDIT_VERSION).",
    "  - build-system requires (pyproject.toml): missing or unparseable",
    "  - Lambda runtime pins: pyproject.toml: missing or unparseable, cannot verify Lambda pins",
    "INCOMPLETE: Lockfile freshness validation failed; inspect its error above.",
    "INCOMPLETE: Could not read the pins of requirements-lock.txt.",
)


def test_an_empty_directory_trips_every_missing_file_branch_in_one_pass(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    build_catalog(world, root, monkeypatch)
    run = scan(root, FAKE_PIP="install-fails")
    assert run.status == 0
    assert_lines(run.output, *EMPTY_TREE_LINES)
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("true", "false")


def test_a_chart_entry_the_parser_cannot_complete_and_an_addon_lookup_that_fails_midway_stop_their_sections(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    with (root / "lambda/helm-installer/charts.yaml").open("a", encoding="utf-8") as charts:
        charts.write("  broken:\n    repo_url: https://example.invalid/charts\n")
    build_catalog(world, root, monkeypatch)
    run = scan(root, FAKE_AWS_ADDON="invalid")
    assert_lines(
        run.output,
        "INCOMPLETE: Helm chart parser emitted an incomplete record from lambda/helm-installer/charts.yaml.",
        "EKS add-on lookup failed or returned an invalid version for eks-pod-identity-agent in us-east-1.",
        # The EKS version section's per-minor kube-proxy lookup is its own
        # call and degrades as an incomplete lookup rather than a verdict.
        "INCOMPLETE: kube-proxy add-on lookup for EKS 1.36 in us-east-1 failed or returned an invalid version.",
    )
    # The add-on section stops at its first bad answer.
    addon_calls = [call for call in run.calls if call.startswith("aws eks describe-addon-versions")]
    assert (
        len(
            [
                call
                for call in addon_calls
                if "--addon-name kube-proxy --kubernetes-version 1.36" not in call
            ]
        )
        == 1
    )
    assert "kube-proxy@1.36:" not in run.output
    # A chart the index search knows nothing about (the catalog still
    # describes the previous charts.yaml).
    write(
        root / "lambda/helm-installer/charts.yaml",
        "charts:\n  ghost:\n    repo_url: https://example.invalid/charts\n    chart: ghost\n    version: 1.0.0\n",
    )
    run = scan(root)
    assert_lines(
        run.output,
        "INCOMPLETE: Helm chart lookup failed for ghost/ghost.",
        "INCOMPLETE: Could not parse Helm chart value images.",
    )


def test_the_real_repository_scans_end_to_end_against_the_faked_upstreams(
    world: World, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whether this tree has drift of its own is not this test's business,
    # only that every section runs to a verdict against pins the fakes report
    # as current; with every upstream one release newer the same sections
    # take their drift paths.
    build_catalog(world, REPO_ROOT, monkeypatch)
    run = scan(REPO_ROOT)
    assert run.status == 0
    assert_lines(run.output, "=== Checking version consistency ===", "=== Summary ===")
    assert "INCOMPLETE:" not in run.output
    assert run.outputs["scan_complete"] == "true"
    assert run.called(r"skopeo list-tags --retry-times 3 docker://docker\.io/vllm/vllm-openai")
    assert run.called(r"curl https://registry\.npmjs\.org/@aws-sdk%2F")
    run = scan(REPO_ROOT, FAKE_DRIFT="1")
    assert run.outputs["has_drift"] == "true"
    assert re.search(r"Found \d+ outdated Python package\(s\)", run.output)
    # A newer vLLM, SGLang or Triton release reaches the report from the pins.
    images = json.loads((REPO_ROOT / "gco/stacks/default_images.json").read_text(encoding="utf-8"))[
        "images"
    ]
    for name in ("vllm", "sglang", "triton"):
        assert f"  - {images[name]['repository']}:{images[name]['tag']} -> " in run.output, name
    assert_lines(run.report, "## Docker Images", "## Helm Charts", "## GCO Autopilot Pins")


def test_no_drift_with_every_optional_section_skipped_lists_each_skip_in_the_all_clear_summary(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    (root / "cli/autopilot.py").unlink()
    build_catalog(world, root, monkeypatch)
    run = scan(
        root,
        FAKE_AWS="none",
        FAKE_AWS_CDK="absent",
        FAKE_RUNNER_IMAGES="fail",
        FAKE_ENDOFLIFE="down",
        FAKE_HMA="fail",
        FAKE_RUNAI_API="fail",
    )
    assert_lines(
        run.output,
        "cli/autopilot.py not found.",
        "HyperPod health agent:    (skipped)",
        "Python release:           (skipped)",
        "Ubuntu LTS base:          (skipped)",
        "GCO autopilot pins:       (skipped)",
        "No drift was found in completed checks, but the scan is incomplete.",
    )
    assert run.outputs["has_drift"] == "false"
    (notes,) = [
        line for line in run.step_summary.splitlines() if "_Incomplete or skipped checks:" in line
    ]
    assert_lines(
        notes,
        "GCO autopilot pins skipped: cli/autopilot.py not found.",
        "CDK enums skipped: aws-cdk-lib not importable.",
        "Valkey engine skipped: No AWS credentials available (scan needs elasticache:DescribeCacheEngineVersions).",
        "Dashboard Region coordinates skipped: No AWS credentials available (scan needs ssm:GetParametersByPath on /aws/service/global-infrastructure/regions).",
        "Python release skipped: endoflife.date query failed",
        "Ubuntu LTS base skipped: endoflife.date query failed",
        "Runner images skipped: Could not read the actions/runner-images catalog",
        "Run:ai API contract skipped: Could not read the NVIDIA Run:ai API reference",
        "HyperPod health agent skipped: HyperPod chart lookup failed",
    )
    assert "Incomplete checks:" not in notes


def test_files_that_exist_but_hold_no_pins_and_lookups_the_registry_cannot_place_are_reported_by_name(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    write(root / "Dockerfile.cli", "FROM python:3.14.7-slim\n")
    write(root / ".pre-commit-config.yaml", "repos: []\n")
    write(root / "lambda/helm-installer/charts.yaml", "not_charts: {}\n")
    write(root / "cli/autopilot.py", "COMPANION_MCP_SERVERS = ()\n")
    # Digest-pinned references the tag/digest splitter cannot take apart.
    write(
        root / "gco/services/inference_monitor_deployments.py",
        f'AWS_CLI_IMAGE = ":x:2.0@sha256:{DIGEST_A}"\n',
    )
    write(
        root / "gco/services/inference_monitor_tls.py",
        f'ENDPOINT_TLS_PROXY_IMAGE = (\n    ":x:3.14@"\n    "sha256:{DIGEST_A}"\n)\n',
    )
    build_catalog(world, root, monkeypatch)

    def broken(*_args: object) -> list[Any]:
        raise ValueError("filter failed")

    monkeypatch.setattr(lib, "direct_outdated", broken)
    run = scan(root, FAKE_SKOPEO="unlisted")
    assert_lines(
        run.output,
        "INCOMPLETE: Could not parse or filter pip's outdated-package response.",
        "INCOMPLETE: Pinned tag 1.38.0 is no longer listed by docker.io/library/busybox.",
        "INCOMPLETE: Could not parse an immutable image reference from gco/services/inference_monitor_deployments.py.",
        "INCOMPLETE: Could not parse an immutable image reference from gco/services/inference_monitor_tls.py.",
        "INCOMPLETE: Could not parse Helm chart pins from lambda/helm-installer/charts.yaml.",
        "INCOMPLETE: Could not parse tooling pins from Dockerfile.cli.",
        "CLAUDE_CODE_VERSION not found in cli/autopilot.py.",
        "INCOMPLETE: Could not parse hook pins from .pre-commit-config.yaml.",
    )
    assert run.outputs["scan_complete"] == "false"


SLURMLESS_CHARTS = (
    "charts:\n  keda:\n    repo_url: https://kedacore.github.io/charts\n    chart: keda\n    version: 2.20.2\n"
    "    values:\n      image:\n        registry: ghcr.io\n        repository: kedacore/keda\n        tag: 2.20.2\n"
)


def test_the_ubuntu_lts_base_check_only_moves_to_a_variant_the_registry_publishes_and_says_why_it_stays_put(
    world: World, checkout: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A newer LTS is adoptable, but the registry does not carry the pinned
    # Slurm version on it: nothing to move to, so no finding.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_SKOPEO="unlisted")
    assert_lines(
        run.output,
        "Ubuntu 25.04 LTS is adoptable, but ghcr.io/slinkyproject/slurmd does not publish 26.05.5-ubuntu25.04 yet; nothing to move to.",
        "Ubuntu LTS base:          0",
    )
    assert "SLURM_IMAGE_TAG (gco/slurm_config.py):" not in run.output
    # The registry does not answer: an incomplete lookup, not a verdict.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_SKOPEO="fail")
    assert (
        "INCOMPLETE: Container registry tag lookup failed for ghcr.io/slinkyproject/slurmd (Ubuntu LTS comparison)."
        in run.output
    )
    assert run.outputs["scan_complete"] == "false"
    # charts.yaml no longer names a slurmd image to probe: a skip by name.
    write(checkout / "lambda/helm-installer/charts.yaml", SLURMLESS_CHARTS)
    build_catalog(world, checkout, monkeypatch)
    run = scan(checkout, FAKE_DRIFT="1")
    assert_lines(
        run.output,
        "Could not find the slurmd image repository in lambda/helm-installer/charts.yaml for the Ubuntu LTS comparison.",
        "Ubuntu LTS base:          (skipped)",
    )
    assert any(
        line.startswith("- **Ubuntu LTS Base:** Could not find the slurmd image repository")
        for line in run.report.splitlines()
    )
    # A Rocky-based pin is not an Ubuntu variant: nothing to compare, not a
    # skip, and endoflife.date is not consulted.
    write(checkout / "gco/slurm_config.py", 'SLURM_IMAGE_TAG = "26.05.5-rockylinux9"\n')
    build_catalog(world, checkout, monkeypatch)
    run = scan(checkout)
    assert_lines(
        run.output,
        "SLURM_IMAGE_TAG 26.05.5-rockylinux9 is not an Ubuntu variant; nothing to compare.",
        "Ubuntu LTS base:          0",
    )
    assert "curl https://endoflife.date/api/ubuntu.json" not in run.calls


def test_the_pcs_checks_report_eol_retired_and_new_slurm_versions_new_script_majors_and_degrade_by_name(
    world: World, checkout: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default's EOL inside the warning window is an act-soon row
    # pointing at the newest listed version; nothing else moves.
    run = scan(checkout, FAKE_PCS_SLURM="eol")
    assert re.search(
        r"  - pcs\.managed\.slurm_version default 25\.11: EOL \S+ \(30 days\)", run.output
    )
    assert "PCS Slurm versions:       1" in run.output
    assert_lines(
        run.report,
        "| pcs.managed.slurm_version default (gco/pcs_config.py) | 25.11 | EOL ",
        " (30 days) | move the default to 26.05 |",
        "slurmrestd OpenAPI plugin version every GCO",
    )
    # A supported version the tuple lacks whose EOL is inside the window is
    # not suggested.
    run = scan(checkout, FAKE_PCS_SLURM="expiring")
    assert re.search(
        r"  PCS_SUPPORTED_SLURM_VERSIONS: 20\.99 is supported upstream but not suggested: EOL \S+ \(30 days, within 180\)",
        run.output,
    )
    assert "20.99 is supported upstream (EOL" not in run.output
    assert "PCS Slurm versions:       0" in run.output
    assert run.outputs["scan_complete"] == "true"
    # A listed version the guide has retired (also the default) is a
    # remove-and-move row.
    run = scan(checkout, FAKE_PCS_SLURM="unsupported")
    assert (
        "  - PCS_SUPPORTED_SLURM_VERSIONS: 25.11 is no longer supported upstream (EOL 2021-06-30)"
        in run.output
    )
    assert (
        "| PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py) | 25.11 | unsupported upstream (EOL 2021-06-30) |"
        " remove it and move the default to 26.05 |"
    ) in run.report
    # A new major of a lifecycle script with no newer patch in the pinned line.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_PCS_DRIFT="major")
    assert (
        "  - PCS_MOUNT_EFS_SCRIPT: mount-efs-v1.0.0.sh -> mount-efs-v2.0.0.sh (new major available)"
        in run.output
    )
    assert (
        "| PCS_MOUNT_FSX_SCRIPT (gco/stacks/pcs_cluster.py) | mount-fsx-lustre-v1.0.0.sh |"
        " mount-fsx-lustre-v2.0.0.sh (new major available) |"
    ) in run.report
    # The guide without its tables is a skip; the AMI lookups failing after
    # a good script listing skip the section too.
    run = scan(checkout, FAKE_PCS_SLURM="no-table", FAKE_AWS_PCS_AMI="fail")
    assert_lines(
        run.output,
        "Could not read the supported Slurm versions from the AWS PCS User Guide (network, or the page layout changed).",
        "PCS AMI family lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/pcs/ami, ec2 describe-images aws-pcs-sample_ami-*).",
        "PCS Slurm versions:       (skipped)",
        "PCS scripts and AMIs:     (skipped)",
    )
    assert run.outputs["scan_complete"] == "false"
    (notes,) = [
        line for line in run.step_summary.splitlines() if "_Incomplete or skipped checks:" in line
    ]
    assert_lines(
        notes,
        "PCS Slurm versions skipped: Could not read the supported Slurm versions",
        "PCS scripts and AMIs skipped: PCS AMI family lookup failed",
    )
    # The bucket refuses the listing; with drift elsewhere the report
    # carries the skip in its collapsed list.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_AWS_PCS="fail")
    assert (
        "PCS lifecycle script listing failed or returned no objects (s3://aws-pcs-repo-us-east-1/aws-pcs-node-lifecycle-scripts/)."
        in run.output
    )
    assert_lines(
        run.report,
        "- **PCS Lifecycle Scripts and AMIs:** PCS lifecycle script listing failed",
        "| PCS Lifecycle Scripts and AMIs | skipped | — |",
    )
    # Only the moving aliases: nothing immutable to compare against.
    run = scan(checkout, FAKE_AWS_PCS="aliases-only")
    assert (
        "The listing of s3://aws-pcs-repo-us-east-1/aws-pcs-node-lifecycle-scripts/ carries no immutable mount-efs script."
        in run.output
    )
    # A pin on the moving alias is reported by name as a skip.
    cluster = checkout / "gco/stacks/pcs_cluster.py"
    original = cluster.read_text(encoding="utf-8")
    edit(
        cluster,
        (
            'PCS_MOUNT_FSX_SCRIPT = "mount-fsx-lustre-v1.0.0.sh"',
            'PCS_MOUNT_FSX_SCRIPT = "mount-fsx-lustre-v1-latest.sh"',
        ),
    )
    build_catalog(world, checkout, monkeypatch)
    run = scan(checkout)
    assert (
        "PCS_MOUNT_FSX_SCRIPT (mount-fsx-lustre-v1-latest.sh) is not an immutable <name>-vX.Y.Z.sh lifecycle script pin."
        in run.output
    )
    cluster.write_text(original, encoding="utf-8")
    # The lookup Lambda's name patterns gone: a skip by file name.
    (checkout / "lambda/pcs-lookup/handler.py").unlink()
    build_catalog(world, checkout, monkeypatch)
    run = scan(checkout)
    assert_lines(
        run.output,
        "Could not read the PCS AMI name patterns from lambda/pcs-lookup/handler.py.",
        "PCS scripts and AMIs:     (skipped)",
    )


def test_the_hyperpod_agent_check_reports_reclassified_types_and_a_moved_account_and_degrades_by_name(
    world: World, checkout: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Upstream moved the head of each list to the other DaemonSet: a type
    # whose family the catalog gives the other accelerator, in each list; the
    # readme's tag is not compared (the chart default is).
    run = scan(checkout, FAKE_HMA="reclassified")
    assert_lines(
        run.output,
        "  - ml.trn1.48xlarge (health-monitoring-agent): family trn1 is neuron in gco/config/accelerator_catalog.json",
        "  - ml.p5.48xlarge (health-monitoring-agent-non-nvidia): family p5 is nvidia in gco/config/accelerator_catalog.json",
        "HyperPod health agent:    2",
    )
    assert "HEALTH_MONITORING_AGENT_TAG:" not in run.output
    assert (
        "| ml.p5.48xlarge (family p5) | nvidia | neuron (health-monitoring-agent-non-nvidia) | check the "
        "family against EC2 (scripts/accelerator_catalog.py check-online) and correct "
        "gco/config/accelerator_catalog.json or report upstream's list |"
    ) in run.report
    # A Region whose ECR account moved is an update, not an add and a remove.
    run = scan(checkout, FAKE_HMA="account-moved")
    assert_lines(
        run.output,
        "  - HEALTH_MONITORING_AGENT_ACCOUNTS: 2 -> 2 Regions (update the account for us-east-1)",
        "HyperPod health agent:    1",
    )
    assert (
        "| HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py) | 2 Regions | 2 Regions | update the account for us-east-1 |"
        in run.report
    )
    # A Region the readme no longer publishes to is a removal.
    run = scan(checkout, FAKE_HMA="region-dropped")
    assert_lines(
        run.output,
        "  - HEALTH_MONITORING_AGENT_ACCOUNTS: 2 -> 1 Regions (remove eu-west-1)",
        "HyperPod health agent:    1",
    )
    assert (
        "| HEALTH_MONITORING_AGENT_ACCOUNTS (gco/hyperpod_config.py) | 2 Regions | 1 Regions | remove eu-west-1 |"
        in run.report
    )
    # A chart whose layout no longer carries the lists is a skip.
    run = scan(checkout, FAKE_HMA="no-lists")
    assert_lines(
        run.output,
        "The HyperPod chart answered without its instance-type lists, default image tag or Region list (the chart layout changed).",
        "HyperPod health agent:    (skipped)",
        "INCOMPLETE: HyperPod Health Monitoring Agent skipped: The HyperPod chart answered without",
    )
    assert run.outputs["scan_complete"] == "false"
    assert re.search(
        r"_Incomplete or skipped checks: .*HyperPod health agent skipped: The HyperPod chart answered without",
        run.step_summary,
    )
    # The files refused; with drift elsewhere the report carries the skip.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_HMA="fail")
    assert (
        "HyperPod chart lookup failed (aws/sagemaker-hyperpod-cli helm_chart on raw.githubusercontent.com)."
        in run.output
    )
    assert_lines(
        run.report,
        "- **HyperPod Health Monitoring Agent:** HyperPod chart lookup failed",
        "| HyperPod Health Monitoring Agent | skipped | — |",
    )
    # A catalog family upstream lists no type of is not drift: GCO knows it first.
    edit(
        checkout / "gco/config/accelerator_catalog.json",
        ('  "inf2":', '  "p7-rubin": {"accelerator": "nvidia"},\n  "inf2":'),
    )
    assert "HyperPod health agent:    0" in scan(checkout).output
    # The catalog unreadable: a skip by file name, before any lookup.
    (checkout / "gco/config/accelerator_catalog.json").write_text("{", encoding="utf-8")
    run = scan(checkout)
    assert_lines(
        run.output,
        "Could not read the accelerator families from gco/config/accelerator_catalog.json.",
        "HyperPod health agent:    (skipped)",
    )
    assert not run.called(r"curl https://raw\.githubusercontent\.com/aws/sagemaker-hyperpod-cli/")
    # The config pins gone: a skip by file name.
    write(
        checkout / "gco/config/accelerator_catalog.json",
        CONSISTENT_CHECKOUT["gco/config/accelerator_catalog.json"],
    )
    (checkout / "gco/hyperpod_config.py").unlink()
    build_catalog(world, checkout, monkeypatch)
    run = scan(checkout)
    assert_lines(
        run.output,
        "Could not read HEALTH_MONITORING_AGENT_TAG and HEALTH_MONITORING_AGENT_ACCOUNTS from gco/hyperpod_config.py.",
        "HyperPod health agent:    (skipped)",
    )


def test_the_deprecation_check_names_what_pulls_a_package_in_and_degrades_by_name(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    # Transitive pins: one pip-compile names parents for, one it names none for.
    write(
        root / "requirements-lock.txt",
        "boto3==1.40.0\n    # via gco-cli (pyproject.toml)\nruff==0.16.5\n"
        "urllib3==2.5.0\n    # via\n    #   botocore\n    #   requests\nlonely==1.0.0\n",
    )
    # A second graph that locks the same aws-cdk beside a transitive package,
    # and a third whose lock is missing.
    write(
        root / "tools/cdk/package.json",
        '{"name": "cdk", "packageManager": "npm@12.0.2", "devDependencies": {"aws-cdk": "2.1140.0"}}\n',
    )
    write(
        root / "tools/cdk/package-lock.json",
        json.dumps(
            {
                "packages": {
                    "": {"devDependencies": {"aws-cdk": "2.1140.0"}},
                    "node_modules/aws-cdk": {"version": "2.1140.0"},
                    "node_modules/aws-cdk/node_modules/left-pad": {"version": "1.3.0"},
                }
            }
        ),
    )
    write(root / "tools/unlocked/package.json", '{"name": "unlocked", "devDependencies": {}}\n')
    build_catalog(world, root, monkeypatch)
    run = scan(root, FAKE_DRIFT="1")
    assert_lines(
        run.output,
        "  - PyPI urllib3 2.5.0 (via botocore, requests) is archived: moved to urllib3-ng",
        "  - PyPI lonely 1.0.0 (requirements-lock.txt) is archived: moved to lonely-ng",
        "  - npm left-pad 1.3.0 (tools/cdk/package-lock.json, transitive) is deprecated: use left-pad-ng instead",
        "  - npm aws-cdk 2.1140.0 (tools/cdk/package-lock.json, direct) is deprecated: use aws-cdk-ng instead",
        "INCOMPLETE: Could not read the packages of tools/unlocked/package-lock.json.",
    )
    # A package two graphs lock at one version is looked up once.
    assert run.called(r"curl https://registry\.npmjs\.org/aws-cdk/2\.1140\.0$") == 1
    # A yanked or quarantined pin makes the surface act soon.
    for mode, line in (
        ("yanked", "  - PyPI boto3 1.40.0 (pyproject.toml) is yanked: broken wheel metadata"),
        ("quarantined", "  - PyPI ruff 0.16.5 (pyproject.toml) is quarantined: no reason given"),
    ):
        run = scan(root, FAKE_DEPRECATED=mode)
        assert line in run.output, mode
        assert run.surface("Deprecated Packages")["urgency"] == "act soon", mode
        assert (
            "| [Deprecated Packages](#deprecated-packages) | 4 update(s) | act soon |" in run.report
        )
    # Answers that fail or are not what they claim are incomplete lookups.
    for mode in ("fail", "malformed"):
        run = scan(root, FAKE_DEPRECATED=mode)
        assert_lines(
            run.output,
            "INCOMPLETE: PyPI project status lookup failed for boto3.",
            "INCOMPLETE: npm registry lookup failed for aws-cdk@2.1140.0.",
            "INCOMPLETE: Helm chart metadata lookup failed for keda/keda 2.20.2.",
            "INCOMPLETE: Helm chart metadata lookup failed for oci://registry.k8s.io/kueue/charts/kueue 0.19.2.",
        )
        assert "Deprecated packages:      0" in run.output, mode


MINOR_BUILDS = r"aws eks describe-addon-versions --addon-name {name} --kubernetes-version 1\.36 --query addons\[0\]\.addonVersions\[\]\.addonVersion"


def test_the_hyperpod_eks_minor_check_names_the_minor_a_hyperpod_region_runs_and_degrades_by_name(
    world: World, checkout: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The node AMIs stop one minor short of cdk.json's: a standing
    # consistency fact, not drift, and that minor has its kube-proxy pin.
    run = scan(checkout, FAKE_HYPERPOD_AMI="trailing")
    assert_lines(
        run.output,
        "  - HyperPod EKS minor vs cdk.json: HyperPod node AMIs stop at 1.36, cdk.json pins 1.37",
        "EKS Kubernetes version:   0",
    )
    assert "kube-proxy@" not in run.output and "INCOMPLETE:" not in run.output
    assert (run.outputs["scan_complete"], run.outputs["has_drift"]) == ("true", "true")
    assert (
        "| SageMaker HyperPod EKS minor (cdk.json / HyperPod node AMIs) | HyperPod node AMIs stop at 1.36; cdk.json"
        " kubernetes_version is 1.37. A Region with HyperPod on runs 1.36 (gco release validate --kubernetes-version 1.36) |"
    ) in run.report
    consistency = run.surface("Version Consistency")
    assert consistency["count"] == 1
    assert (
        consistency["findings"][0]["what"]
        == "SageMaker HyperPod EKS minor (cdk.json / HyperPod node AMIs)"
    )
    # Only the single vpc-cni and coredns pins are checked against the
    # builds EKS publishes for the minor a HyperPod Region runs.
    assert run.called(MINOR_BUILDS.format(name="vpc-cni")) and run.called(
        MINOR_BUILDS.format(name="coredns")
    )
    assert run.called(
        r"aws eks describe-addon-versions --addon-name (vpc-cni|coredns) --kubernetes-version 1\.36"
    ) == 2 * len(driver.EKS_ADDON_REGIONS)
    assert "is not published for EKS" not in run.output
    # A pin that minor does not publish would fail CreateAddon there.
    run = scan(checkout, FAKE_HYPERPOD_AMI="trailing", FAKE_ADDON_MINOR="unpublished")
    assert_lines(
        run.output,
        "  - vpc-cni@1.36: v1.23.0-eksbuild.1 is not published for EKS 1.36, the newest minor HyperPod supports, in any checked Region;"
        " the newest build every checked Region publishes for that minor is v2.23.0-eksbuild.1",
        "  - coredns@1.36: v1.14.0-eksbuild.1 is not published for EKS 1.36, the newest minor HyperPod supports, in any checked Region;"
        " the newest build every checked Region publishes for that minor is v2.14.0-eksbuild.1",
        "EKS Kubernetes version:   2",
    )
    assert "kube-proxy@" not in run.output and "INCOMPLETE:" not in run.output
    assert_lines(
        run.report,
        "| `vpc-cni@1.36` | v1.23.0-eksbuild.1 | not published for EKS 1.36 (the newest minor HyperPod supports) in any checked Region;"
        " the newest build every checked Region publishes for it is v2.23.0-eksbuild.1 | 2026-09-15 |",
        "| `coredns@1.36` | v1.14.0-eksbuild.1 | not published for EKS 1.36 (the newest minor HyperPod supports) in any checked Region;"
        " the newest build every checked Region publishes for it is v2.14.0-eksbuild.1 | 2026-09-15 |",
        "A `vpc-cni@<minor>` or `coredns@<minor>` row is a single pin",
    )
    eks = run.surface("EKS Kubernetes Version")["findings"]
    assert (eks[0]["pin"], eks[0]["current"], eks[0]["standard_support_ends"], eks[1]["pin"]) == (
        "vpc-cni@1.36", "v1.23.0-eksbuild.1", "2026-09-15", "coredns@1.36",
    )  # fmt: skip
    # A refused read of that minor's builds is an incomplete lookup per add-on.
    run = scan(checkout, FAKE_HYPERPOD_AMI="trailing", FAKE_ADDON_MINOR="fail")
    for name in ("vpc-cni", "coredns"):
        assert (
            f"INCOMPLETE: {name} add-on lookup for EKS 1.36 (the newest minor HyperPod supports) in us-east-1 failed or returned no versions."
        ) in run.output
    assert "is not published for EKS" not in run.output
    assert run.outputs["scan_complete"] == "false"
    # HyperPod at cdk.json's minor: the add-on check covers its pins.
    assert (
        scan(checkout).called(
            r"aws eks describe-addon-versions --addon-name (vpc-cni|coredns) --kubernetes-version 1\.36"
        )
        == 0
    )
    # Two minors short, where the tree pins no kube-proxy build.
    run = scan(checkout, FAKE_HYPERPOD_AMI="unpinned")
    assert_lines(
        run.output,
        "  - kube-proxy@1.35: no pin for the newest minor HyperPod supports; add v1.35.0-eksbuild.1 to EKS_ADDON_KUBE_PROXY_BY_MINOR",
        "HyperPod node AMIs stop at 1.35, cdk.json pins 1.37",
        "EKS Kubernetes version:   1",
    )
    assert run.called(
        r"aws eks describe-addon-versions --addon-name kube-proxy --kubernetes-version 1\.35"
    )
    assert_lines(
        run.report,
        "| `kube-proxy@1.35` | missing (the newest minor HyperPod supports) | v1.35.0-eksbuild.1 | 2026-05-15 |",
        "A `kube-proxy@<minor>` row is an entry of `EKS_ADDON_KUBE_PROXY_BY_MINOR`",
    )
    # An empty tree and a refused read are incomplete lookups, not verdicts.
    for mode in ("empty", "fail"):
        run = scan(checkout, FAKE_HYPERPOD_AMI=mode)
        assert (
            "INCOMPLETE: HyperPod node AMI lookup failed (ssm get-parameters-by-path /aws/service/sagemaker-hyperpod/ami/x86_64)."
            in run.output
        )
        assert "HyperPod node AMIs stop at" not in run.output
        assert run.outputs["scan_complete"] == "false"
    # The AMI tree lists cdk.json's minor before CreateCluster accepts it:
    # the CreateCluster pin caps the minor a HyperPod Region runs.
    preflight = checkout / "cli/hyperpod_preflight.py"
    write(preflight, 'HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.36"\n')
    run = scan(checkout)
    assert_lines(
        run.output,
        "  - HyperPod EKS minor vs cdk.json: HyperPod's CreateCluster accepts up to 1.36, cdk.json pins 1.37",
        "  - HyperPod CreateCluster pin vs node AMIs: HyperPod node AMIs reach 1.37, HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is 1.36",
        "EKS Kubernetes version:   0",
    )
    assert "HyperPod node AMIs stop at" not in run.output and "INCOMPLETE:" not in run.output
    assert run.outputs["scan_complete"] == "true"
    assert run.called(MINOR_BUILDS.format(name="vpc-cni"))
    assert_lines(
        run.report,
        "| SageMaker HyperPod EKS minor (cdk.json / HyperPod CreateCluster) | HyperPod's CreateCluster accepts EKS up to 1.36"
        " (HYPERPOD_CREATE_CLUSTER_NEWEST_K8S); cdk.json kubernetes_version is 1.37. A Region with HyperPod on runs 1.36"
        " (gco release validate --kubernetes-version 1.36) |",
        "| SageMaker HyperPod CreateCluster minor (cli/hyperpod_preflight.py / HyperPod node AMIs) | HyperPod node AMIs reach 1.37;"
        " HYPERPOD_CREATE_CLUSTER_NEWEST_K8S is 1.36. Raise the pin on a branch and run gco release validate --kubernetes-version 1.37:"
        " the run creates a HyperPod cluster, which is the only test of what CreateCluster accepts |",
    )
    assert run.surface("Version Consistency")["count"] == 2
    # A pin the scan cannot read leaves the tree's minor in charge.
    write(preflight, "HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = HYPERPOD_DEFAULT\n")
    run = scan(checkout)
    assert (
        "INCOMPLETE: Could not read HYPERPOD_CREATE_CLUSTER_NEWEST_K8S from cli/hyperpod_preflight.py."
        in run.output
    )
    assert "HyperPod CreateCluster pin vs node AMIs" not in run.output
    assert run.outputs["scan_complete"] == "false"
    write(preflight, 'HYPERPOD_CREATE_CLUSTER_NEWEST_K8S = "1.37"\n')
    # A pin for a minor EKS no longer keeps in standard support is a row to
    # retire; its build is looked up nowhere.
    edit(
        checkout / "gco/stacks/constants.py",
        (
            '        "1.36": "v1.36.0-eksbuild.1",\n',
            '        "1.34": "v1.34.0-eksbuild.1",\n        "1.36": "v1.36.0-eksbuild.1",\n',
        ),
    )
    build_catalog(world, checkout, monkeypatch)
    run = scan(checkout)
    assert_lines(
        run.output,
        "  - kube-proxy@1.34: v1.34.0-eksbuild.1 is pinned for a minor outside EKS standard support; retire the entry",
        "EKS Kubernetes version:   1",
    )
    assert "INCOMPLETE:" not in run.output
    assert run.called(r".*--addon-name kube-proxy --kubernetes-version 1\.34") == 0
    assert (
        "| `kube-proxy@1.34` | v1.34.0-eksbuild.1 | retire (EKS 1.34 is out of standard support) | ended |"
        in run.report
    )


def test_engine_packages_that_went_unhealthy_are_drift_and_companions_the_registry_cannot_answer_for_are_a_skip(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, FAKE_ENGINE_PACKAGES="deprecated")
    assert_lines(
        run.output,
        "  - @anthropic-ai/claude-code: deprecated",
        "  - @openai/codex: deprecated",
        "  - opencode-ai: deprecated",
    )
    assert_lines(
        run.report,
        "| @anthropic-ai/claude-code (CLAUDE_CODE_VERSION) | `2.1.252` | deprecated | [registry](https://www.npmjs.com/package/@anthropic-ai/claude-code) |",
        "| opencode-ai (OPENCODE_VERSION) | `1.18.31` | deprecated | [registry](https://www.npmjs.com/package/opencode-ai) |",
    )
    run = scan(checkout, FAKE_COMPANIONS="unreachable")
    assert_lines(
        run.output,
        "Registry lookup failed for awslabs.aws-documentation-mcp-server (pypi); companion liveness incomplete.",
        "GCO autopilot pins:       (skipped)",
    )
    assert run.outputs["scan_complete"] == "false"
    # A remote companion endpoint the network cannot reach is a skip too.
    run = scan(checkout, FAKE_REMOTE_COMPANION="down")
    assert_lines(
        run.output,
        "Endpoint probe failed for https://mcp.example.test/mcp; companion liveness incomplete.",
        "GCO autopilot pins:       (skipped)",
    )
    assert run.outputs["scan_complete"] == "false"


def test_kind_action_steps_and_workflow_python_version_pins_that_disagree_are_consistency_findings(
    world: World, tmp_path: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_consistent_checkout(tmp_path / "checkout")
    with (root / ".github/workflows/integration-tests.yml").open("a", encoding="utf-8") as workflow:
        workflow.write(
            "  smoke:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/setup-python@0000000000000000000000000000000000000000\n"
            '        with:\n          python-version: "3.13"\n'
            "      - uses: helm/kind-action@0000000000000000000000000000000000000000\n"
            '        with:\n          version: "v0.32.0"\n          node_image: "kindest/node:v1.35.0"\n'
        )
    build_catalog(world, root, monkeypatch)
    run = scan(root)
    kind = "v0.33.0 in .github/workflows/integration-tests.yml (job e2e); v0.32.0 in .github/workflows/integration-tests.yml (job smoke)"
    python = (
        "3.14 in .python-version, .github/workflows/integration-tests.yml python-version, .github/workflows/lint.yml python-version,"
        " gco/stacks/constants.py LAMBDA_PYTHON_RUNTIME; 3.13 in .github/workflows/integration-tests.yml python-version"
    )
    assert_lines(
        run.output,
        f"  - kind (across kind-action steps): {kind}",
        f"  - kind-node (across kind-action steps): kindest/node:v1.37.0@sha256:{'6' * 64} in .github/workflows/integration-tests.yml (job e2e); kindest/node:v1.35.0 in .github/workflows/integration-tests.yml (job smoke)",
        "  - kind node image (integration-tests.yml): kindest/node:v1.35.0 is not pinned by digest",
        f"  - python-version (CI vs runtime): {python}",
    )
    assert_lines(
        run.report,
        f"| kind (across kind-action steps) | {kind} |",
        f"| python-version (CI vs runtime) | {python} |",
    )


def test_a_version_pin_check_that_cannot_run_leaves_the_scan_incomplete_instead_of_clean(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, FAKE_VERSION_PINS="fail")
    assert_lines(
        run.output,
        "    Traceback (most recent call last): yaml not importable",
        "INCOMPLETE: The version-pin consistency check (check_version_pins.py) failed; inspect its error above.",
        "Version consistency:      0",
    )
    assert run.outputs["scan_complete"] == "false"


def test_the_dashboard_region_coordinate_check_reports_both_directions_and_degrades_by_name(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    # A code in REGION_COORDINATES the public list does not carry is drift
    # in the other direction: a typo, or a Region that is gone.
    run = scan(checkout, FAKE_REGION_LIST="stale")
    assert_lines(
        run.output,
        "  - us-west-2: in REGION_COORDINATES but not in the public Region list",
        "Dashboard Region coords:  1",
    )
    assert (
        "| us-west-2 | not a public Region | not in /aws/service/global-infrastructure/regions |"
        " check the code for a typo; remove the entry if the Region is gone |"
    ) in run.report
    assert run.surface("Dashboard Region Coordinates")["count"] == 1
    assert run.outputs["scan_complete"] == "true"
    # A new Region whose leaves cannot be read is still reported, as "unknown".
    run = scan(
        checkout,
        FAKE_DRIFT="1",
        FAKE_REGION_DETAILS="fail",
        FAKE_NETWORK="down",
        FAKE_PIP="list-fails",
    )
    assert (
        "  - ap-southeast-7: public Region without coordinates on the dashboard map — unknown"
        in run.output
    )
    assert "| ap-southeast-7 | unknown | missing from REGION_COORDINATES |" in run.report
    # An empty public list is a lookup failure, not "every entry is stale".
    run = scan(checkout, FAKE_REGION_LIST="empty")
    assert_lines(
        run.output,
        "Public Region list lookup failed or returned nothing (ssm get-parameters-by-path /aws/service/global-infrastructure/regions).",
        "Dashboard Region coords:  (skipped)",
    )
    assert "in REGION_COORDINATES but not in the public Region list" not in run.output
    assert run.outputs["scan_complete"] == "false"


# ── the driver's own helpers ────────────────────────────────────────────────


def tool(world_: World, name: str, source: str) -> None:
    """Replace one faked tool with a program of the test's own."""
    write_program(world_.bin / name, source)


def test_numeric_settings_and_day_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_WINDOW", "soon")
    assert driver.env_number("SOME_WINDOW", "30") == ("soon", None)
    monkeypatch.delenv("SOME_WINDOW")
    assert driver.env_number("SOME_WINDOW", "30") == ("30", 30)
    # A limit that is not a number compares false either way.
    assert not driver.at_most(1, None) and not driver.more_than(1, None)
    assert driver.at_most(1, 1) and driver.more_than(2, 1)
    assert driver.days_between("not a date", until=True) is None
    today = datetime.date.today()  # noqa: DTZ011
    assert driver.days_between((today + datetime.timedelta(days=3)).isoformat(), until=True) == 3
    assert driver.days_between((today - datetime.timedelta(days=2)).isoformat(), until=False) == 2


def test_markdown_and_jq_helpers() -> None:
    # An empty cell stays empty, unquoted; an empty row is no row.
    assert driver.emit_md_table("a|b", ["1|2", "", "|x"], wrap="code") == [
        "| a | b |",
        "|---|---|",
        "| `1` | `2` |",
        "|  | `x` |",
    ]
    assert driver.jq_interpolate("text") == "text"
    assert driver.jq_interpolate({"a": [1, "é"]}) == '{"a":[1,"é"]}'
    assert driver.jq_interpolate(None) == "null"
    assert driver.md_anchor("NVIDIA Run:ai API") == "nvidia-runai-api"
    assert driver.indented("") == ""
    assert driver.indented("a\nb") == "    a\n    b"
    assert driver.indented("a\n") == "    a\n"
    assert driver.demoted_headings("## A\n### B\ntext") == "### A\n#### B\ntext"
    assert (
        driver._after_v("mount-efs-v1.0.0.sh") == "1.0.0.sh" and driver._after_v("plain") == "plain"
    )
    assert driver._before_last("a-x-b", "-") == "a-x" and driver._before_last("ab", "-") == "ab"


def test_append_output_writes_only_when_the_variable_names_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SOME_OUTPUT", raising=False)
    driver.append_output("SOME_OUTPUT", "ignored\n")
    target = tmp_path / "out"
    monkeypatch.setenv("SOME_OUTPUT", str(target))
    driver.append_output("SOME_OUTPUT", "a=1\n")
    driver.append_output("SOME_OUTPUT", "b=2\n")
    assert target.read_text(encoding="utf-8") == "a=1\nb=2\n"


@pytest.mark.parametrize(
    ("stdout", "status", "expected"),
    [
        ("apiVersion: v2\nversion: 1.2.3\n", 0, "1.2.3"),
        ("apiVersion: v2\n", 0, ""),
        ("version: 1.2.3\n", 1, ""),
        ("version:\n", 0, ""),
    ],
)
def test_helm_show_chart_version(
    world: World, monkeypatch: pytest.MonkeyPatch, stdout: str, status: int, expected: str
) -> None:
    tool(world, "helm", f"import sys\nsys.stdout.write({stdout!r})\nsys.exit({status})\n")
    assert driver._helm_show_chart_version("oci://example/chart") == expected


@pytest.mark.parametrize(
    ("stdout", "status", "expected"),
    [
        ('[{"version": "1.2.3"}]', 0, "1.2.3"),
        ('[] [{"version": 2}]', 0, "2"),
        ('[{"version": false}] null', 0, ""),
        ("not json", 0, ""),
        ('[{"version": "1"}]', 1, ""),
        ('"text"', 0, ""),
        ('["row"]', 0, ""),
    ],
)
def test_helm_search_version(world: World, stdout: str, status: int, expected: str) -> None:
    tool(world, "helm", f"import sys\nsys.stdout.write({stdout!r})\nsys.exit({status})\n")
    assert driver._helm_search_version("keda/keda") == expected


def test_cluster_version_readers() -> None:
    versions = '{"clusterVersions": [{"clusterVersion": "1.9", "endOfStandardSupportDate": "2026-01-02T00:00:00Z"}, {"clusterVersion": "1.10"}]}'
    assert driver._newest_cluster_version(versions) == "1.10"
    assert driver._newest_cluster_version("not json") == ""
    assert driver._newest_cluster_version('{"clusterVersions": []}') == ""
    assert driver._support_end_of(versions, "1.9") == "2026-01-02"
    assert driver._support_end_of(versions, "1.11") == ""
    assert driver._support_end_of("not json", "1.9") == ""


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('[{"name": "nightly"}, {"name": "2.36.42"}, {"name": "2.36.41"}]', "2.36.42"),
        ('[{"name": "v3.0.0"}]', ""),
        ("not json", ""),
        ('[{"name": 2}]', ""),
        ('{"a": {"name": "2.1.1"}}', "2.1.1"),
        ('"text"', ""),
    ],
)
def test_first_cli_tag(body: str, expected: str) -> None:
    assert driver._first_cli_tag(body) == expected


def test_node_release_readers() -> None:
    schedule = json.dumps(
        {
            "v24": {"lts": "2020-01-01", "end": "2999-01-01"},
            "v26": {"lts": "2020-01-01"},
            "v99": {"lts": "2999-01-01"},
            "v1": {"lts": "2010-01-01", "end": "2011-01-01"},
            "vx": {"lts": "2020-01-01"},
            "v30": {"start": "2020-01-01"},
            "other": {"lts": "2020-01-01"},
        }
    )
    assert driver._active_lts_major(schedule) == "26"
    assert driver._active_lts_major('{"v1": {"lts": "2999-01-01"}}') == ""
    assert driver._active_lts_major("not json") == ""
    index = '[{"version": "v26.1.0"}, {"version": "v24.2.0"}, {"version": "v24.1.0"}]'
    assert driver._newest_node(index, "24") == "v24.2.0"
    assert driver._newest_node(index, "25") == ""
    assert driver._newest_node("not json", "24") == ""
    assert driver._newest_node('[{"version": 24}]', "24") == ""
    assert (
        driver._python_series("PYTHON_3_14") == "3.14" and driver._python_series("other") == "other"
    )


def test_results_and_surfaces_count_like_the_shell_files() -> None:
    results = driver.Results("a\nb")
    assert (results.count, results.rows(), results.records()) == (1, ["a"], ["a", "b"])
    results.add("c")
    assert results.count == 2
    surface = driver.Surface("T", driver.ROUTINE, "a|b", results)
    assert surface.count == 2
    surface.fixed_count = 5
    assert surface.count == 5


# ── single sections, for the branches a whole scan reaches only by contrivance ─


@pytest.fixture
def section(world: World, monkeypatch: pytest.MonkeyPatch) -> Callable[[Path], Any]:
    """A fresh scan run from ``root``, for calling one section of it."""

    def make(root: Path) -> Any:
        monkeypatch.chdir(root)
        monkeypatch.setattr(lib, "_github_failure", "")
        return driver.Scan()

    return make


def test_an_unreadable_pyproject_still_installs_the_project(
    world: World, tmp_path: Path, section: Callable[[Path], Any], capfd: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    scan_ = section(root)
    scan_.python_packages()
    err = capfd.readouterr().err
    assert "Could not enumerate optional dependency groups from pyproject.toml." in err
    # The bare install succeeded, so only the enumeration is reported.
    assert "Python dependency installation failed" not in err
    assert "pip install -e . --quiet --root-user-action=ignore" in world.calls.read_text(
        encoding="utf-8"
    )


def test_pip_warnings_reach_the_console_and_a_non_object_entry_stops_the_rendering(
    world: World, checkout: Path, section: Callable[[Path], Any], capfd: pytest.CaptureFixture[str]
) -> None:
    tool(world, "pip", "import sys\nsys.stderr.write('WARNING: pip is old\\n')\nprint('[]')\n")
    scan_ = section(checkout)
    assert scan_._pip_outdated() == []
    assert capfd.readouterr().err == "WARNING: pip is old\n"
    # jq stops at the first entry it cannot index; None reads as nulls.
    scan_.python_outdated = [
        None,
        {"name": "a", "version": "1", "latest_version": 2},
        "text",
        {"name": "b"},
    ]
    assert scan_._render_outdated("{name} {version} {latest_version}") == [
        "null null null",
        "a 1 2",
    ]


def test_an_npm_pin_without_a_name_is_skipped(
    world: World, tmp_path: Path, section: Callable[[Path], Any], capfd: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "tree"
    write(root / "package.json", '{"devDependencies": {"": "1.0.0", "aws-cdk": "2.1140.0"}}')
    section(root).npm_packages()
    calls = world.calls.read_text(encoding="utf-8").splitlines()
    assert [call for call in calls if "registry.npmjs.org" in call] == [
        "curl https://registry.npmjs.org/aws-cdk/latest"
    ]


def test_an_image_reference_of_whitespace_alone_is_skipped(
    world: World, checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lib, "dedupe_image_refs", lambda _refs: ["  ", "busybox:1.38.0"])
    scan_ = section(checkout)
    scan_.docker_images()
    tag_lookups = [
        call
        for call in world.calls.read_text(encoding="utf-8").splitlines()
        if call.startswith("skopeo list-tags")
    ]
    assert tag_lookups == ["skopeo list-tags --retry-times 3 docker://docker.io/library/busybox"]


@pytest.mark.parametrize(
    ("stdout", "status", "expected"),
    [
        ('{"Tags": ["1", "2"]}', 0, "1\n2"),
        ('{"Tags": {"a": "3"}}', 0, "3"),
        ('{"Tags": []}', 0, None),
        ('{"Tags": "x"}', 0, None),
        ("[1]", 0, None),
        ("not json", 0, None),
        ('{"Tags": ["1"]}', 1, None),
    ],
)
def test_list_tags(world: World, stdout: str, status: int, expected: str | None) -> None:
    tool(world, "skopeo", f"import sys\nsys.stdout.write({stdout!r})\nsys.exit({status})\n")
    assert driver.Scan._list_tags("docker://example/image") == expected


def test_an_eks_add_on_line_without_a_name_is_skipped(
    world: World, checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lib,
        "extract_eks_addons",
        lambda *_args: ["|v1.0.0-eksbuild.1", "metrics-server|v0.9.0-eksbuild.7"],
    )
    section(checkout).eks_addons()
    lookups = [
        call
        for call in world.calls.read_text(encoding="utf-8").splitlines()
        if "describe-addon-versions" in call
    ]
    assert len(lookups) == len(driver.EKS_ADDON_REGIONS)
    assert all("--addon-name metrics-server" in call for call in lookups)


def test_eks_kubernetes_degrades_on_a_blank_answer_and_an_unknown_kube_proxy_build(
    checkout: Path,
    section: Callable[[Path], Any],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FAKE_AWS_K8S", "blank")
    scan_ = section(checkout)
    scan_.eks_kubernetes()
    assert (
        scan_.surfaces["EKS Kubernetes Version"].skip
        == "EKS Kubernetes version lookup returned an empty response."
    )
    # Two minors short, and the build that minor publishes cannot be read.
    monkeypatch.delenv("FAKE_AWS_K8S")
    monkeypatch.setenv("FAKE_HYPERPOD_AMI", "unpinned")
    monkeypatch.setenv("FAKE_AWS_ADDON", "invalid")
    capfd.readouterr()
    section(checkout).eks_kubernetes()
    assert (
        "  - kube-proxy@1.35: no pin for the newest minor HyperPod supports; add unknown to EKS_ADDON_KUBE_PROXY_BY_MINOR"
        in capfd.readouterr().out
    )


def test_an_emr_pin_holding_a_blank_line_reads_the_rest(
    world: World, checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lib, "extract_emr_versions", lambda *_args: ["emr-7.14.0\n \n"])
    scan_ = section(checkout)
    scan_.emr()
    assert scan_.surfaces["EMR Serverless"].count == 0
    assert scan_.reasons == ""
    assert (
        sum(
            1
            for call in world.calls.read_text(encoding="utf-8").splitlines()
            if "list-release-labels" in call
        )
        == 2
    )


@pytest.mark.parametrize(
    ("mode", "lifecycle", "action"),
    [
        (
            "retired",
            "end of life: Bedrock no longer serves it",
            "move the default to an ACTIVE model now",
        ),
        ("undated", "LEGACY (Bedrock gives no dates)", "move the default to an ACTIVE model"),
    ],
)
def test_a_default_whose_model_bedrock_retired_or_lists_as_legacy_is_an_act_soon_row(
    checkout: Path,
    section: Callable[[Path], Any],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    lifecycle: str,
    action: str,
) -> None:
    monkeypatch.setenv("FAKE_BEDROCK_LIFECYCLE", mode)
    scan_ = section(checkout)
    scan_.bedrock_models()
    surface = scan_.surfaces["Bedrock Default Model"]
    keys = [("bedrock", leaf) for leaf in lib.BEDROCK_MODEL_KEYS] + [
        ("vector_store", "embedding_model_id")
    ]
    assert surface.urgency == "act soon"
    assert surface.results.rows() == [
        f"context.{block}.{leaf}|{lib.extract_default_bedrock_model('cdk.json', leaf, block)}||{lifecycle}|{action}"
        for block, leaf in keys
    ]
    assert not scan_.reasons


def test_a_lifecycle_answer_without_a_status_is_incomplete_and_each_model_is_read_once(
    world: World, checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_BEDROCK_LIFECYCLE", "reshaped")
    scan_ = section(checkout)
    scan_.bedrock_models()
    assert scan_.surfaces["Bedrock Default Model"].count == 0
    assert scan_.unique_reasons() == sorted(
        f"Bedrock model lifecycle lookup failed for {model} (context.{key})."
        for model, key in (
            ("anthropic.claude-opus-5", "bedrock.mission_default_model_id"),
            ("anthropic.claude-opus-5", "bedrock.capacity_advisor_default_model_id"),
            ("anthropic.claude-opus-5", "bedrock.claude_code_default_model_id"),
            ("openai.gpt-5.6-sol", "bedrock.codex_default_model_id"),
            ("moonshotai.kimi-k3", "bedrock.opencode_default_model_id"),
            ("amazon.titan-embed-text-v2:0", "bedrock.embedding_model_id"),
            ("amazon.titan-embed-text-v2:0", "vector_store.embedding_model_id"),
        )
    )
    # Foundation model ids, never the profile ids Bedrock answers "Model not found." for.
    reads = [call.split() for call in world.calls.read_text(encoding="utf-8").splitlines()]
    assert [call[4] for call in reads if call[1:3] == ["bedrock", "get-foundation-model"]] == [
        "anthropic.claude-opus-5",
        "openai.gpt-5.6-sol",
        "moonshotai.kimi-k3",
        "amazon.titan-embed-text-v2:0",
    ]


def test_the_lifecycle_cells_name_each_date_bedrock_gives() -> None:
    cells = driver.Scan.lifecycle_cells
    assert cells(lib.ModelLifecycle("LEGACY", "2026-09-30", "", "2027-03-30")) == (
        "LEGACY since 2026-09-30; end of life 2027-03-30",
        "move the default to an ACTIVE model before 2027-03-30",
    )
    assert cells(lib.ModelLifecycle("LEGACY", extended_access="2026-10-08")) == (
        "LEGACY; public extended access, at higher prices, from 2026-10-08",
        "move the default to an ACTIVE model",
    )


def test_pcs_slurm_versions_with_an_unannounced_eol_and_a_listed_version_no_pattern_can_match(
    tmp_path: Path,
    section: Callable[[Path], Any],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "tree"
    write(
        root / "gco/pcs_config.py",
        'PCS_SUPPORTED_SLURM_VERSIONS = ("2(5", "26.05")\nPCS_DEFAULTS = {"managed": {"slurm_version": "26.05"}}\n',
    )
    monkeypatch.setattr(
        lib, "fetch_pcs_slurm_versions", lambda: ["26.05|supported|2999-12-31", "27.05|supported|"]
    )
    scan_ = section(root)
    scan_.pcs_slurm_versions()
    out = capfd.readouterr().out
    # A version without an announced EOL is still suggested, and the API
    # version falls back to naming where it lives.
    assert (
        "  - PCS_SUPPORTED_SLURM_VERSIONS: 27.05 is supported upstream (EOL unannounced) but not listed"
        in out
    )
    # A listed version that is not the default: remove it, nothing to move.
    assert (
        "  - PCS_SUPPORTED_SLURM_VERSIONS: 2(5 is no longer supported upstream (EOL unlisted)"
        in out
    )
    assert scan_.surfaces["PCS Slurm Versions"].results.rows() == [
        "PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py)|2(5, 26.05|27.05 supported (EOL unannounced)|add it once a"
        " cluster on it is confirmed to serve slurmrestd OpenAPI the SLURM_API_VERSION in gco/slurm_config.py",
        "PCS_SUPPORTED_SLURM_VERSIONS (gco/pcs_config.py)|2(5|unsupported upstream (EOL unlisted)|remove it",
    ]


def test_region_drift_reads_blank_lists_as_no_drift() -> None:
    surface = driver.Surface(
        "HyperPod Health Monitoring Agent", driver.ROUTINE, "pin|current|upstream|action"
    )
    driver.Scan._region_drift(surface, "gco/hyperpod_config.py", "", "")
    driver.Scan._daemonset_drift(surface, ["a", "b"], ["b", "a"])
    driver.Scan._accelerator_drift(surface, "catalog.json", {"g5": "nvidia"}, {})
    assert surface.count == 0


def test_accelerator_drift_names_each_upstream_type_the_catalog_misses_or_reclassifies(
    capsys: pytest.CaptureFixture[str],
) -> None:
    surface = driver.Surface(
        "HyperPod Health Monitoring Agent", driver.ROUTINE, "pin|current|upstream|action"
    )
    driver.Scan._accelerator_drift(
        surface,
        "catalog.json",
        {"g5": "nvidia", "p6-b200": "nvidia", "trn1": "neuron"},
        {
            "health-monitoring-agent": [
                "ml.g5.xlarge",
                "ml.p6-b200.48xlarge",
                "ml.g8.xlarge",
                "ml.g8.2xlarge",
                "ml.trn1.32xlarge",
            ],
            "health-monitoring-agent-non-nvidia": ["ml.trn1.2xlarge", "ml.inf3.xlarge"],
        },
    )
    # One row per type, in upstream's order; the types the catalog agrees
    # with give none.
    check = (
        "check the family against EC2 (scripts/accelerator_catalog.py check-online) and "
        "correct catalog.json or report upstream's list"
    )
    assert surface.results.rows() == [
        "ml.g8.xlarge (family g8)|missing (labelled none)|nvidia (health-monitoring-agent)|"
        "add the family to catalog.json",
        "ml.g8.2xlarge (family g8)|missing (labelled none)|nvidia (health-monitoring-agent)|"
        "add the family to catalog.json",
        f"ml.trn1.32xlarge (family trn1)|neuron|nvidia (health-monitoring-agent)|{check}",
        "ml.inf3.xlarge (family inf3)|missing (labelled none)|neuron "
        "(health-monitoring-agent-non-nvidia)|add the family to catalog.json",
    ]
    out = capsys.readouterr().out
    assert "  - ml.g8.xlarge (health-monitoring-agent): family g8 missing from catalog.json" in out
    assert (
        "  - ml.trn1.32xlarge (health-monitoring-agent): family trn1 is neuron in catalog.json"
        in out
    )


def test_daemonset_drift_names_the_daemonsets_to_add_and_to_remove(
    capsys: pytest.CaptureFixture[str],
) -> None:
    surface = driver.Surface(
        "HyperPod Health Monitoring Agent", driver.ROUTINE, "pin|current|upstream|action"
    )
    driver.Scan._daemonset_drift(surface, ["a", "b"], ["a", "c", "d"])
    driver.Scan._daemonset_drift(surface, ["a", "b"], ["a"])
    assert surface.results.rows() == [
        "DaemonSets (51-hyperpod-health-monitoring-agent.yaml)|2 DaemonSets|3 DaemonSets|add c, d; remove b",
        "DaemonSets (51-hyperpod-health-monitoring-agent.yaml)|2 DaemonSets|1 DaemonSets|remove b",
    ]
    out = capsys.readouterr().out
    assert "  - DaemonSets: 2 -> 3 (add c, d; remove b)" in out
    assert "  - DaemonSets: 2 -> 1 (remove b)" in out


def test_a_dockerfile_pin_without_an_upstream_reads_as_a_failed_lookup(
    section: Callable[[Path], Any], tmp_path: Path
) -> None:
    assert section(tmp_path)._dockerfile_upstream("SOME_OTHER_VERSION", "1.0.0") == ("", "")


def test_companion_lines_without_a_name_are_skipped(
    world: World, checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lib, "extract_companion_mcp_packages", lambda *_args: ["|x|npm|ghost-package"]
    )
    monkeypatch.setattr(
        lib, "extract_companion_mcp_urls", lambda *_args: ["|x|https://ghost.example.test/mcp"]
    )
    section(checkout).autopilot_pins()
    calls = world.calls.read_text(encoding="utf-8")
    assert "ghost" not in calls


def test_blank_helper_lines_are_skipped(
    checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("FAKE_RUNNER_IMAGES", "FAKE_RUNAI_API", "FAKE_VERSION_PINS"):
        monkeypatch.setenv(name, "blank")
    monkeypatch.setattr(
        lib, "check_npm_package_management", lambda *_args: ["|package.json has no name"]
    )
    scan_ = section(checkout)
    scan_.runner_images()
    scan_.runai_api()
    scan_.version_consistency()
    for title in ("Runner Images", "NVIDIA Run:ai API"):
        assert scan_.surfaces[title].results.text == "\n", title
    assert scan_.surfaces["Version Consistency"].count == 0
    assert scan_.reasons == ""


def test_a_lockfile_check_that_crashes_is_an_incomplete_lookup_with_its_traceback(
    checkout: Path,
    section: Callable[[Path], Any],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    def crash(*_args: object) -> list[str]:
        raise RuntimeError("lockfile parser bug")

    monkeypatch.setattr(lib, "check_lockfile_freshness", crash)
    scan_ = section(checkout)
    scan_.lockfile_freshness()
    err = capfd.readouterr().err
    assert "RuntimeError: lockfile parser bug" in err
    assert "INCOMPLETE: Lockfile freshness validation failed; inspect its error above." in err


# ── deliberate holds ────────────────────────────────────────────────────────


def hold_entry(surface: str, subject: str, version: str, review_by: str = "2999-01-01") -> str:
    """One entry of a hold registry, as the YAML file lists it."""
    return (
        f"  - surface: {surface}\n    subject: {subject}\n    version: {json.dumps(version)}\n"
        "    reason: Held for the test.\n    clears_when: Take it when the test says so.\n"
        "    docs: docs/MAINTENANCE.md#holding-a-dependency-back\n"
        f"    review_by: {review_by}\n"
    )


def write_holds(root: Path, *entries: str) -> Path:
    return write(root / ".github/config/dependency-holds.yaml", "holds:\n" + "".join(entries))


def test_held_rows_leave_the_drift_count_and_expired_stale_and_broken_holds_are_findings(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    write_holds(
        checkout,
        hold_entry("Python Packages", "boto3", "2"),
        hold_entry("CDK Enum Constants", "LAMBDA_PYTHON_RUNTIME", "PYTHON_4"),
        hold_entry("Bedrock Default Model", "context.bedrock.mission_default_model_id", "global.anthropic.claude-opus-6"),
        # The newest tag is held, the patch in its line is not: the row stays.
        hold_entry("Docker Images", "docker.io/library/python", "4.14"),
        hold_entry("Helm Charts", "keda", "3", review_by="2020-01-01"),
        hold_entry("EMR Serverless", "emr-serverless", "emr-9"),
        hold_entry("Version Consistency", "anything", "1"),
        hold_entry("Pre-commit Hooks", "https://github.com/astral-sh/ruff-pre-commit", "v1").replace(
            "    review_by: 2999-01-01\n", ""
        ),
    )  # fmt: skip
    run = scan(checkout, FAKE_DRIFT="1")
    assert run.status == 0
    assert_lines(
        run.output,
        "  Python Packages: boto3 1.40.0 -> 2.40.0 is held (2)",
        "  CDK Enum Constants: LAMBDA_PYTHON_RUNTIME PYTHON_4_14 is held (PYTHON_4)",
        "  Docker Images: docker.io/library/python 4.14.9-slim, 3.14.10-slim is held (4.14)",
        "Python packages outdated: 2 (1 held)",
        "CDK enum constants:       1 (1 held)",
        "Held updates:             3",
        "  - Helm Charts: the hold of keda 3 expired on 2020-01-01",
        "  - EMR Serverless: the hold of emr-serverless emr-9 matches no row of the scan",
        "  - Version Consistency: the hold of anything 1 names no surface whose rows offer a version",
        "  - .github/config/dependency-holds.yaml: entry 8 review_by must be an ISO date (YYYY-MM-DD)",
        "Dependency holds:         4",
    )
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("true", "true")
    assert_lines(
        run.report,
        "| [Python Packages](#python-packages) | 2 update(s), 1 held | routine |",
        "| [CDK Enum Constants](#cdk-enum-constants) | 1 update(s), 1 held | routine |",
        "| [Dependency Holds](#dependency-holds) | 4 update(s) | routine |",
        "## Held Updates",
        "| Surface | Subject | Current | Held version | Reason | Review by |",
        "| Python Packages | `boto3` | 1.40.0 | 2 (offered: 2.40.0) | Held for the test. Take it when the test says so."
        " See [docs/MAINTENANCE.md#holding-a-dependency-back](../blob/main/docs/MAINTENANCE.md#holding-a-dependency-back). | 2999-01-01 |",
        "| CDK Enum Constants | `LAMBDA_PYTHON_RUNTIME` | PYTHON_3_14 | PYTHON_4 (offered: PYTHON_4_14) |",
        "- Docker Images `docker.io/library/python`: 4.14 is held, but the row also offers 3.14.10-slim,"
        " which no hold covers, so it stays in its section above.",
        "## Dependency Holds",
        "| Helm Charts | keda | 3 | 2020-01-01 | review date passed",
        "| EMR Serverless | emr-serverless | emr-9 | 2999-01-01 | matches no row of the scan |",
        "|  |  |  |  | .github/config/dependency-holds.yaml: entry 8 review_by must be an ISO date (YYYY-MM-DD) |",
        # The held runtime enum still tells the Python Release section that Lambda is ready.
        "already exposes `Runtime.PYTHON_4_14`",
    )
    # An expired hold applies to nothing: its row is drift again.
    assert "  - keda (keda): 2.20.2 -> 3.20.2" in run.output
    assert "| keda | keda | 2.20.2 | 3.20.2 |" in run.report
    python = run.surface("Python Packages")
    assert python["count"] == 2 and "boto3" not in [row["name"] for row in python["findings"]]
    assert python["held"] == [
        {
            "name": "boto3",
            "current": "1.40.0",
            "latest": "2.40.0",
            "newest": "",
            "newest_age_days": "",
            "hold": {
                "version": "2",
                "reason": "Held for the test.",
                "clears_when": "Take it when the test says so.",
                "review_by": "2999-01-01",
                "docs": "docs/MAINTENANCE.md#holding-a-dependency-back",
                "source": "registry",
            },
        }
    ]
    (python_image,) = [
        row
        for row in run.surface("Docker Images")["findings"]
        if row["image"] == "docker.io/library/python" and row["latest"] == "4.14.9-slim"
    ]
    assert python_image["hold"]["version"] == "4.14"
    assert run.surface("Docker Images")["held"] == []
    bedrock = run.surface("Bedrock Default Model")
    assert [row["key"] for row in bedrock["held"]] == ["context.bedrock.mission_default_model_id"]
    holds = run.surface("Dependency Holds")
    assert (holds["count"], holds["urgency"]) == (4, "routine")
    findings = holds["findings"]
    assert [row["subject"] for row in findings] == ["", "keda", "emr-serverless", "anything"]
    assert findings[1]["finding"].startswith("review date passed ")
    assert findings[1]["action"].startswith("re-check it, then take the bump or extend review_by")
    assert all("held" in record for record in run.findings["surfaces"])
    # A hold that only notes a row leaves the held table out; a surface
    # whose every row is held reads as held in the summary table, and a hold
    # without a docs link has no link in its reason.
    write_holds(checkout, hold_entry("Docker Images", "docker.io/library/python", "4.14"))
    run = scan(checkout, FAKE_DRIFT="1")
    assert "## Held Updates" in run.report and "| Surface | Subject | Current |" not in run.report
    assert "4.14 is held, but the row also offers 3.14.10-slim" in run.report
    write_holds(
        checkout,
        hold_entry("Python Release", "python", "4.14").replace(
            "    docs: docs/MAINTENANCE.md#holding-a-dependency-back\n", ""
        ),
    )
    run = scan(checkout, FAKE_DRIFT="1")
    assert_lines(
        run.report,
        "| Python Release | 1 held | — |",
        "| Python Release | `python` | 3.14 | 4.14 (offered: 4.14) | Held for the test. Take it when the test says so. | 2999-01-01 |",
    )
    assert "## Python Release" not in run.report


def test_a_scan_that_finds_only_held_rows_is_clean_and_names_the_holds_in_the_job_summary(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    write_holds(checkout, hold_entry("Runner Images", "ubuntu-latest", "ubuntu-24.04"))
    run = scan(checkout, FAKE_RUNNER_IMAGES="drift")
    assert run.status == 0
    assert_lines(
        run.output,
        "  Runner Images: ubuntu-latest ubuntu-24.04 is held (ubuntu-24.04)",
        "Runner images:            0 (1 held)",
        "Held updates:             1",
        "Dependency holds:         0",
        "All dependencies are up to date, apart from 1 held update(s).",
    )
    # The rolling issue closes on this run: has_drift alone keys it.
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("false", "true")
    assert "report_path" not in run.outputs
    assert_lines(
        run.step_summary,
        "All dependencies are up to date, apart from 1 held update(s).",
        "## Held Updates",
        "| Runner Images | `ubuntu-latest` | ubuntu-22.04 | ubuntu-24.04 (offered: ubuntu-24.04) |",
    )
    assert run.surface("Runner Images")["held"][0]["label"] == "ubuntu-latest"
    # A hold is judged stale only on a complete scan: a skipped section can
    # be why it matched nothing.
    write_holds(
        checkout,
        hold_entry("Runner Images", "ubuntu-latest", "ubuntu-24.04"),
        hold_entry("Bedrock Default Model", "context.bedrock.mission_default_model_id", "x"),
    )
    run = scan(checkout, FAKE_AWS="none")
    assert "Dependency holds:         0" in run.output
    assert "matches no row" not in run.output
    assert run.outputs["scan_complete"] == "false"


def test_the_hold_steps_degrade_for_a_partial_scan_and_entries_pip_cannot_describe(
    world: World, checkout: Path, section: Callable[[Path], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_holds(
        checkout,
        hold_entry("Python Packages", "b", "2"),
        hold_entry("Docker Images", "busybox", "9"),
    )
    scan_ = section(checkout)
    # No section ran: there is nothing to hold, and nothing to judge stale.
    scan_.apply_holds()
    scan_.dependency_holds()
    assert scan_.surfaces["Dependency Holds"].count == 0
    # pip's entries in another shape pass through as they came, a held one
    # aside: with PyPI's page unreadable, the hold still covers pip's newest.
    monkeypatch.setenv("FAKE_DEPRECATED", "fail")
    surface = scan_.surface(
        "Python Packages", driver.ROUTINE, "name|current|latest|newest|newest_age_days"
    )
    kept = scan_._cooled_python(
        surface, [None, "text", {"name": "b", "version": "1", "latest_version": "2.1"}]
    )
    assert kept == [None, "text"]
    assert [line for line, _ in surface.held] == ["b|1|2.1||"]


def test_every_holdable_surface_offers_a_version_and_no_other_surface_does(
    checkout: Path, scan: Callable[..., ScanRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, str] = {}
    real = driver.Scan.surface

    def recording(self: Any, title: str, urgency: str, keys: str) -> Any:
        seen[title] = keys
        return real(self, title, urgency, keys)

    monkeypatch.setattr(driver.Scan, "surface", recording)
    scan(checkout)
    assert set(driver.HOLDABLE_SURFACES) <= set(driver.REPORT_ORDER)
    for title in driver.REPORT_ORDER:
        offers = any(column in driver.OFFER_COLUMNS for column in seen[title].split("|"))
        assert offers == (title in driver.HOLDABLE_SURFACES), title


# ── Aurora proposals the toolchain accepts ──────────────────────────────────


def test_an_aurora_minor_the_pinned_toolchain_rejects_is_held_with_what_blocks_it(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    # RDS lists the pin, its patch and the next major; cfn-lint 1.61.0 lacks
    # the major, which v1.61.1 (the oldest newer release) lists.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_CFN_LINT="lagging")
    blocker = "cfn-lint 1.61.0 (CFN_LINT_VERSION) does not list 18.10; v1.61.1 is the first cfn-lint release that does."
    assert_lines(
        run.output,
        "  - aurora-postgresql: 17.10 -> 17.11",
        f"  Aurora PostgreSQL Engine: aurora-postgresql 18.10 is held by the toolchain: {blocker}",
        "Aurora PostgreSQL:        1 (1 held)",
    )
    assert "INCOMPLETE:" not in run.output and run.outputs["scan_complete"] == "true"
    assert run.called(
        r"curl https://api\.github\.com/repos/aws-cloudformation/cfn-lint/releases\?per_page=5$"
    )
    assert run.called(
        r"curl https://raw\.githubusercontent\.com/aws-cloudformation/cfn-lint/v1\.61\.1/src/cfnlint/data/schemas/"
        r"extensions/aws_rds_dbcluster/engine_version\.json$"
    )
    assert not run.called(
        r"curl https://raw\.githubusercontent\.com/aws-cloudformation/cfn-lint/v2\.61\.0/"
    )
    assert_lines(
        run.report,
        "| [Aurora PostgreSQL Engine](#aurora-postgresql-engine) | 1 update(s), 1 held | routine |",
        "| aurora-postgresql | 17.10 | 17.11 | cfn-lint 1.61.0 and aws-cdk-lib 2.279.0 accept it |",
        f"| Aurora PostgreSQL Engine | `aurora-postgresql` | 17.10 | 18.10 (offered: 18.10) | {blocker} Take it once"
        " cfn-lint at CFN_LINT_VERSION and the locked aws-cdk-lib both list it: move CFN_LINT_VERSION to 1.61.1"
        " with the bump. | re-checked on every run |",
    )
    aurora = run.surface("Aurora PostgreSQL Engine")
    assert aurora["count"] == 1 and aurora["findings"][0]["latest"] == "17.11"
    (held,) = aurora["held"]
    assert (held["latest"], held["hold"]["source"], held["hold"]["review_by"]) == (
        "18.10",
        "toolchain",
        None,
    )
    # Neither toolchain lists anything newer: nothing to propose, one row held.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_CFN_LINT="unlisted", FAKE_CDK_LIB="lagging")
    assert_lines(
        run.output,
        "cfn-lint 1.61.0 (CFN_LINT_VERSION) does not list 18.10; no cfn-lint release lists it yet; aws-cdk-lib"
        " 2.279.0, the locked release, rejects it at synth (CloudFormation-Validate::E9006).",
        "Aurora PostgreSQL:        0 (1 held)",
    )
    assert "  - aurora-postgresql:" not in run.output
    assert "| Aurora PostgreSQL Engine | 1 held | — |" in run.report
    assert (
        "both list it: move CFN_LINT_VERSION to the first cfn-lint release that lists it; take the first"
        " aws-cdk-lib release whose template validation lists it."
    ) in run.report
    # The lock pins aws-cdk-lib, and the release python3 has is that one.
    lock = checkout / "requirements-lock.txt"
    original = lock.read_text(encoding="utf-8")
    lock.write_text(original + "aws-cdk-lib==2.279.0\n", encoding="utf-8")
    run = scan(checkout, FAKE_DRIFT="1", FAKE_CDK_LIB="lagging")
    assert "aws-cdk-lib 2.279.0, the locked release, rejects it at synth" in run.output
    assert "cfn-lint 1.61.0 (CFN_LINT_VERSION) does not list" not in run.output
    lock.write_text(original + "aws-cdk-lib==2.280.0\n", encoding="utf-8")
    run = scan(checkout, FAKE_DRIFT="1")
    assert_lines(
        run.output,
        "INCOMPLETE: python3 has aws-cdk-lib 2.279.0, but requirements-lock.txt pins 2.280.0, so its template"
        " validation's engine versions cannot be read.",
        "  - aurora-postgresql: 17.10 -> 18.10 (not checked against the toolchain)",
    )
    lock.write_text(original, encoding="utf-8")


def test_an_aurora_check_that_cannot_read_a_toolchain_list_is_incomplete_and_says_so_on_the_row(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    unchecked = "  - aurora-postgresql: 17.10 -> 18.10 (not checked against the toolchain)"
    for switches, reason in (
        (
            {"FAKE_CFN_LINT": "fail"},
            "Could not read the Aurora PostgreSQL engine versions cfn-lint 1.61.0 accepts"
            " (src/cfnlint/data/schemas/extensions/aws_rds_dbcluster/engine_version.json).",
        ),
        (
            {"FAKE_CDK_LIB": "absent"},
            "aws-cdk-lib is not installed for python3, so the engine versions its template validation accepts cannot be read.",
        ),
        (
            {"FAKE_CDK_LIB": "unreadable"},
            "Could not read the Aurora PostgreSQL engine versions the template validation of aws-cdk-lib 2.279.0 accepts.",
        ),
    ):
        run = scan(checkout, FAKE_DRIFT="1", **switches)
        assert_lines(run.output, f"INCOMPLETE: {reason}", unchecked)
        assert run.outputs["scan_complete"] == "false"
        assert (
            "| aurora-postgresql | 17.10 | 18.10 | not checked against cfn-lint and aws-cdk-lib: a list could not be read"
            " (see the incomplete lookups) |"
        ) in run.report
    # The release list or a newer release's file cannot be read: the hold
    # stands, without the release to move to.
    for switches, reason in (
        (
            {"FAKE_CFN_LINT": "lagging", "FAKE_GITHUB": "ratelimit"},
            "cfn-lint release list lookup failed (aws-cloudformation/cfn-lint) (GitHub API: rate limit exceeded on the"
            " anonymous 60 req/h bucket, set GITHUB_TOKEN).",
        ),
        (
            {"FAKE_CFN_LINT": "fail-newer"},
            "Could not read the Aurora PostgreSQL engine versions cfn-lint v1.61.1 accepts"
            " (src/cfnlint/data/schemas/extensions/aws_rds_dbcluster/engine_version.json).",
        ),
    ):
        run = scan(checkout, FAKE_DRIFT="1", **switches)
        assert_lines(
            run.output,
            f"INCOMPLETE: {reason}",
            "is held by the toolchain: cfn-lint 1.61.0 (CFN_LINT_VERSION) does not list 18.10.",
        )
    # A pin RDS no longer lists is drift without a toolchain check.
    run = scan(checkout, FAKE_AWS_AURORA="older")
    assert "  - aurora-postgresql: 17.10 -> 17.0 (RDS no longer lists the pin)" in run.output
    assert (
        "| aurora-postgresql | 17.10 | 17.0 | RDS no longer lists the pin; 17.0 is the newest 17.x minor it lists |"
        in run.report
    )
    assert not run.called(r"curl https://raw\.githubusercontent\.com/aws-cloudformation/")


def test_a_registry_hold_of_a_version_the_toolchain_holds_is_not_stale_and_a_missing_cfn_lint_pin_is_incomplete(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    write_holds(checkout, hold_entry("Aurora PostgreSQL Engine", "aurora-postgresql", "18"))
    run = scan(checkout, FAKE_DRIFT="1", FAKE_CFN_LINT="lagging")
    assert "Dependency holds:         0" in run.output
    assert [row["latest"] for row in run.surface("Aurora PostgreSQL Engine")["held"]] == ["18.10"]
    edit(checkout / ".github/workflows/lint.yml", ('  CFN_LINT_VERSION: "1.61.0"\n', ""))
    run = scan(checkout, FAKE_DRIFT="1")
    assert_lines(
        run.output,
        "INCOMPLETE: Could not read the Aurora PostgreSQL engine versions cfn-lint (CFN_LINT_VERSION) accepts",
        "  - aurora-postgresql: 17.10 -> 18.10 (not checked against the toolchain)",
    )


# ── EKS add-on builds every checked Region publishes ────────────────────────


def test_an_add_on_build_only_some_regions_publish_is_noted_and_never_proposed(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    # us-east-1 has a newer patch of every pin: nothing to move to yet.
    run = scan(checkout, FAKE_ADDON_LAG="newer")
    assert_lines(
        run.output,
        "  metrics-server: v0.9.0-eksbuild.7 stays; v0.9.0-eksbuild.8 is published in us-east-1 only",
        "EKS add-ons outdated:     0",
        "EKS Kubernetes version:   0",
    )
    assert run.outputs["has_drift"] == "false"
    # With a release every Region lists, that one is proposed and the newer
    # us-east-1 build is the row's note.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_ADDON_LAG="newer")
    assert_lines(
        run.output,
        "  - metrics-server: v0.9.0-eksbuild.7 -> v1.9.0-eksbuild.7 (v1.9.0-eksbuild.8 is published in us-east-1 only)",
        "  - kube-proxy@1.36: v1.36.0-eksbuild.1 -> v2.36.0-eksbuild.1 (v2.36.0-eksbuild.2 is published in us-east-1 only)",
    )
    assert_lines(
        run.report,
        "| metrics-server | v0.9.0-eksbuild.7 | v1.9.0-eksbuild.7 | v1.9.0-eksbuild.8 is published in us-east-1 only |",
        "checked Region (us-east-1, us-east-2, us-west-2, eu-west-1, ap-northeast-1)",
    )
    (metrics,) = [
        row for row in run.surface("EKS Add-ons")["findings"] if row["addon"] == "metrics-server"
    ]
    assert metrics["note"] == "v1.9.0-eksbuild.8 is published in us-east-1 only"
    (kube_proxy,) = run.surface("EKS Kubernetes Version")["findings"][1:2]
    assert kube_proxy["note"] == "v2.36.0-eksbuild.2 is published in us-east-1 only"


def test_a_pin_some_regions_do_not_publish_moves_to_a_build_they_all_do(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    # The pins were taken from us-east-1, which alone lists them: CreateAddon
    # would fail in the other Regions.
    run = scan(checkout, FAKE_ADDON_LAG="pin")
    lacking = "us-east-2, us-west-2, eu-west-1, ap-northeast-1"
    assert_lines(
        run.output,
        f"  - metrics-server: v0.9.0-eksbuild.7 -> v0.9.0-eksbuild.0 (the pin is not published in {lacking})",
        f"  - kube-proxy@1.36: v1.36.0-eksbuild.1 -> v1.36.0-eksbuild.0 (the pin is not published in {lacking})",
    )
    assert run.outputs["has_drift"] == "true"
    # The HyperPod minor's single pins: published in us-east-1 alone.
    run = scan(checkout, FAKE_HYPERPOD_AMI="trailing", FAKE_ADDON_LAG="pin")
    assert (
        f"  - vpc-cni@1.36: v1.23.0-eksbuild.1 is not published for EKS 1.36, the newest minor HyperPod supports, in {lacking};"
        " the newest build every checked Region publishes for that minor is v1.23.0-eksbuild.0"
    ) in run.output
    # The minor HyperPod runs has no kube-proxy pin: the build to add is one
    # every Region lists, with a newer one only us-east-1 has noted.
    run = scan(checkout, FAKE_HYPERPOD_AMI="unpinned", FAKE_ADDON_LAG="newer")
    assert (
        "| `kube-proxy@1.35` | missing (the newest minor HyperPod supports) | v1.35.0-eksbuild.1 | 2026-05-15 |"
        " v1.35.0-eksbuild.2 is published in us-east-1 only |"
    ) in run.report


def test_a_region_that_cannot_be_read_stops_the_add_on_check_and_names_the_region(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, FAKE_ADDON_REGION="eu-west-1")
    assert_lines(
        run.output,
        "EKS add-on lookup failed or returned an invalid version for eks-pod-identity-agent in eu-west-1.",
        "EKS add-ons outdated:     (skipped)",
        "INCOMPLETE: kube-proxy add-on lookup for EKS 1.36 in eu-west-1 failed or returned an invalid version.",
    )
    assert run.outputs["scan_complete"] == "false"
    # The Regions after the failing one are not asked.
    assert not run.called(
        r"aws eks describe-addon-versions --addon-name eks-pod-identity-agent .* --region ap-northeast-1$"
    )


# ── cooldown-aware Python and npm proposals ─────────────────────────────────


def test_releases_younger_than_the_cooldown_are_cooling_down_and_older_ones_are_proposed(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    # Every newer release is a day old: nothing is proposed this month.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="young")
    assert_lines(
        run.output,
        "  Python Packages: boto3 1.40.0 -> 2.40.0 is cooling down (1 day(s) old)",
        "  npm Packages: aws-cdk . 2.1140.0 -> 3.1140.0 is cooling down (1 day(s) old)",
        "Python packages outdated: 0 (3 cooling down)",
        "npm packages outdated:    0 (1 cooling down)",
        "No npm pin to bump this month (1 cooling down).",
        "Cooling down:             4",
    )
    assert "  - boto3:" not in run.output
    assert_lines(
        run.report,
        "| Python Packages | 3 cooling down | — |",
        "| npm Packages | 1 cooling down | — |",
        "## Cooling Down",
        "| Python Packages | `boto3` | 1.40.0 | 2.40.0 | 1 |",
        "| npm Packages | `aws-cdk` (`.`) | 2.1140.0 | 3.1140.0 | 1 |",
    )
    python = run.surface("Python Packages")
    assert (python["count"], python["findings"]) == (0, [])
    assert python["cooling_down"][0] == {
        "name": "boto3",
        "current": "1.40.0",
        "latest": "",
        "newest": "2.40.0",
        "newest_age_days": "1",
    }
    assert run.surface("npm Packages")["cooling_down"][0]["package"] == "aws-cdk"
    assert "cooling_down" not in run.surface("Docker Images")
    # An older release past the cooldown is proposed, the young one named beside it.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="mixed")
    assert_lines(
        run.output,
        "  - boto3: 1.40.0 -> 1.40.1 (newest 2.40.0 is 1 day(s) old)",
        "  - .: aws-cdk 2.1140.0 -> 2.1140.1 (newest 3.1140.0 is 1 day(s) old)",
        "Python packages outdated: 3",
    )
    assert_lines(
        run.report,
        "| boto3 | 1.40.0 | 1.40.1 | 2.40.0 (1 day(s) old) | [PyPI](https://pypi.org/project/boto3/) |",
        "| `.` | aws-cdk | 2.1140.0 | 2.1140.1 | 3.1140.0 (1 day(s) old) | [npm](https://www.npmjs.com/package/aws-cdk) |",
    )
    (boto3,) = [row for row in run.surface("Python Packages")["findings"] if row["name"] == "boto3"]
    assert (boto3["latest"], boto3["newest"], boto3["newest_age_days"]) == ("1.40.1", "2.40.0", "1")
    # A cooldown of no days proposes the newest release; a value that is not
    # a number of days reads as the default.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="young", DEPS_SCAN_COOLDOWN_DAYS="0")
    assert (
        "  - boto3: 1.40.0 -> 2.40.0" in run.output and "Cooling down:             0" in run.output
    )
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="young", DEPS_SCAN_COOLDOWN_DAYS="a week")
    assert "Cooling down:             4" in run.output


def test_a_scan_left_with_releases_cooling_down_is_clean_and_names_them_in_the_job_summary(
    world: World, checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    tool(
        world,
        "pip",
        "import sys\n"
        "if sys.argv[1:2] == ['list']:\n"
        '    print(\'[{"name": "boto3", "version": "1.40.0", "latest_version": "2.40.0"}]\')\n',
    )
    run = scan(checkout, FAKE_COOLDOWN="young")
    assert "All dependencies are up to date, apart from 1 release(s) cooling down." in run.output
    assert (run.outputs["has_drift"], run.outputs["scan_complete"]) == ("false", "true")
    assert_lines(
        run.step_summary,
        "All dependencies are up to date, apart from 1 release(s) cooling down.",
        "## Cooling Down",
        "| Python Packages | `boto3` | 1.40.0 | 2.40.0 | 1 |",
    )


def test_a_release_time_lookup_that_fails_is_incomplete_and_the_newest_release_is_proposed_unchecked(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="undated")
    assert_lines(
        run.output,
        "INCOMPLETE: Python Packages: the registry gives no release time for boto3 2.40.0.",
        "INCOMPLETE: npm Packages: the registry gives no release time for aws-cdk 3.1140.0.",
        "  - boto3: 1.40.0 -> 2.40.0",
    )
    assert run.outputs["scan_complete"] == "false"
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="fail", FAKE_DEPRECATED="fail")
    assert_lines(
        run.output,
        "INCOMPLETE: PyPI release-time lookup failed for boto3 (pypi.org/simple/boto3/).",
        "INCOMPLETE: npm release-time lookup failed for aws-cdk (registry.npmjs.org).",
        "  - .: aws-cdk 2.1140.0 -> 3.1140.0",
    )
    # A registry that lists nothing newer than the pin contradicts pip.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_DEPRECATED="quarantined")
    assert (
        "INCOMPLETE: Python Packages: the registry lists no release newer than boto3 1.40.0 up to 2.40.0."
        in run.output
    )


def test_a_hold_on_a_release_the_cooldown_would_propose_passes_it_over_for_an_older_one(
    checkout: Path, scan: Callable[..., ScanRun]
) -> None:
    write_holds(
        checkout,
        hold_entry("Python Packages", "boto3", "1.40.1"),
        hold_entry("npm Packages", "aws-cdk", "2.1140.1"),
        hold_entry("Python Packages", "ruff", "0.16"),
    )
    # boto3 1.40.1 (old) is held and 2.40.0 is young: cooling down, the hold
    # in use. ruff's 0.16.6 is held, 1.16.5 young.
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="mixed")
    assert_lines(
        run.output,
        "  Python Packages: boto3 1.40.0 -> 2.40.0 is cooling down (1 day(s) old)",
        "  npm Packages: aws-cdk . 2.1140.0 -> 3.1140.0 is cooling down (1 day(s) old)",
        "Dependency holds:         0",
    )
    # With the newest release old, it is proposed past the hold, which is noted.
    write_holds(
        checkout,
        hold_entry("Python Packages", "boto3", "2"),
        hold_entry("npm Packages", "aws-cdk", "3"),
    )
    run = scan(checkout, FAKE_DRIFT="1", FAKE_COOLDOWN="mixed-old")
    assert_lines(
        run.output,
        "  - boto3: 1.40.0 -> 1.40.1",
        "  - .: aws-cdk 2.1140.0 -> 2.1140.1",
    )
    assert_lines(
        run.report,
        "- Python Packages `boto3`: 2 is held, but the row also offers 1.40.1, which no hold covers,",
        "- npm Packages `aws-cdk`: 3 is held, but the row also offers 2.1140.1, which no hold covers,",
    )
    (boto3,) = [row for row in run.surface("Python Packages")["findings"] if row["name"] == "boto3"]
    assert boto3["hold"]["version"] == "2"
    # Every newer release held: the row is held, not drift.
    run = scan(checkout, FAKE_DRIFT="1")
    assert_lines(
        run.output,
        "  Python Packages: boto3 1.40.0 -> 2.40.0 is held (2)",
        "  npm Packages: aws-cdk . 2.1140.0 -> 3.1140.0 is held (3)",
        "npm packages outdated:    0 (1 held)",
    )
    assert run.surface("npm Packages")["held"][0]["package"] == "aws-cdk"


def test_the_cooldown_default_is_dependabots() -> None:
    import yaml

    config = yaml.safe_load((REPO_ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    days = {entry["cooldown"]["default-days"] for entry in config["updates"]}
    assert days == {int(driver.COOLDOWN_DAYS_DEFAULT)}
