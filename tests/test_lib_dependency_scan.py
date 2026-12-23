"""`.github/scripts/lib_dependency_scan.py`: the helpers the monthly dependency scan is built from.

Each extractor runs against the committed tree and against fixtures that hit
its missing, malformed and edge-case inputs; each upstream lookup runs
against a scripted `curl`, `skopeo`, `helm` or `aws` on PATH, so no test
touches the network. Covered: image reference parsing, de-duplication,
variant-family tag ranking and spelling merges; GNU `sort -V` ordering and
the shell `read` field rules the report depends on; the Python, npm,
Dockerfile, pre-commit, workflow, Crossplane, kind, Helm and constants
extractors; the EKS, Aurora, Valkey, Region, EMR, Bedrock, PCS and HyperPod
lookups; the GitHub API client's token, fallback and rate-limit handling; the
registry and MCP endpoint probes; the retry flags every lookup carries; the
findings document; lockfile freshness; the pip-compile and package-lock
readers and the PyPI, npm and Helm deprecation readers; and the workflow
command line.
"""

from __future__ import annotations

import ast
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests._ci_scripts import REPO_ROOT, SCRIPTS, load_ci_script

lib = load_ci_script("lib_dependency_scan")

DIGEST = "fd8d9aa63ba2f0982b5304e1ee8d3b90a210bc1ffb5314d980eb6962f1a9715d"


def write_program(path: Path, source: str) -> Path:
    """An executable Python program; -S skips site-packages, which these never need."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable} -S\n{source}", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory first on PATH for scripted tools."""
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")
    return directory


@pytest.fixture(autouse=True)
def _fresh_github_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lib, "_github_failure", "")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("DEPS_SCAN_RETRY_DELAY_SECONDS", "0")


@pytest.fixture
def in_repo(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(REPO_ROOT)
    return REPO_ROOT


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty working directory standing in for a checkout."""
    root = tmp_path / "tree"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


#: A scripted tool: logs its argv to $TOOL_CALLS, then prints $TOOL_STDOUT
#: (or the contents of $TOOL_STDOUT_FILE), writes $TOOL_STDERR and exits
#: $TOOL_STATUS. $TOOL_SCRIPT, when set, is a JSON list of
#: [stdout, status] answers taken one per call.
SCRIPTED_TOOL = r"""
import json, os, sys
calls = os.environ.get("TOOL_CALLS")
if calls:
    with open(calls, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(sys.argv) + "\n")
script = os.environ.get("TOOL_SCRIPT")
if script:
    answers = json.loads(script)
    count = sum(1 for _ in open(calls, encoding="utf-8")) if calls else 1
    stdout, status = answers[min(count, len(answers)) - 1]
    sys.stdout.write(stdout)
    sys.exit(status)
if os.environ.get("TOOL_STDOUT_FILE"):
    sys.stdout.write(open(os.environ["TOOL_STDOUT_FILE"], encoding="utf-8").read())
else:
    sys.stdout.write(os.environ.get("TOOL_STDOUT", ""))
sys.stderr.write(os.environ.get("TOOL_STDERR", ""))
sys.exit(int(os.environ.get("TOOL_STATUS", "0")))
"""


def scripted(
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    stdout: str = "",
    status: int = 0,
    stderr: str = "",
) -> Path:
    """Put a scripted ``name`` on PATH; returns the file its calls are logged to."""
    write_program(bin_dir / name, SCRIPTED_TOOL)
    calls = bin_dir.parent / f"{name}.calls"
    calls.touch()
    monkeypatch.setenv("TOOL_CALLS", str(calls))
    monkeypatch.setenv("TOOL_STDOUT", stdout)
    monkeypatch.setenv("TOOL_STATUS", str(status))
    monkeypatch.setenv("TOOL_STDERR", stderr)
    return calls


def logged(calls: Path) -> list[list[str]]:
    return [json.loads(line)[1:] for line in calls.read_text(encoding="utf-8").splitlines()]


# ── accelerator catalog reporting ───────────────────────────────────────────


def test_offline_accelerator_catalog_validator_passes_the_committed_repository() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/accelerator_catalog.py", "validate"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Accelerator catalog validation passed" in result.stdout


@pytest.mark.parametrize(
    ("summary", "expected"),
    [
        (
            '{"status":"drift","drift_count":7,"added_count":4,"removed_count":2,'
            '"metadata_change_count":1,"regions_checked":17}',
            7,
        ),
        ('{"status":"current","drift_count":0}', 0),
        ("{not-json", None),
        ('{"status":"current","regions_checked":17}', None),
        ("[1]", None),
        ('{"status":"drift","drift_count":true}', None),
        ('{"status":"drift","drift_count":-1}', None),
        ('{"status":"unknown","drift_count":1}', None),
        ('{"status":"current","drift_count":3}', None),
        ('{"status":"drift","drift_count":0}', None),
    ],
)
def test_parse_accelerator_drift_count_takes_only_a_consistent_count(
    tmp_path: Path, summary: str, expected: int | None
) -> None:
    path = write(tmp_path / "summary.json", summary + "\n")
    assert lib.parse_accelerator_drift_count(path) == expected


def test_parse_accelerator_drift_count_rejects_a_missing_file(tmp_path: Path) -> None:
    assert lib.parse_accelerator_drift_count(tmp_path / "absent.json") is None


# ── parse_image_registry ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("nvcr.io/nvidia/cuda", ("nvcr.io", "nvidia/cuda")),
        ("gcr.io/google-containers/pause", ("gcr.io", "google-containers/pause")),
        ("quay.io/prometheus/node-exporter", ("quay.io", "prometheus/node-exporter")),
        ("ghcr.io/actions/runner", ("ghcr.io", "actions/runner")),
        ("registry.k8s.io/coredns/coredns", ("registry.k8s.io", "coredns/coredns")),
        ("public.ecr.aws/eks/coredns", ("public.ecr.aws", "eks/coredns")),
        ("pytorch/pytorch", ("docker.io", "pytorch/pytorch")),
        ("python", ("docker.io", "library/python")),
        ("nginx", ("docker.io", "library/nginx")),
        ("nvcr.io/nvidia/k8s/dcgm-exporter", ("nvcr.io", "nvidia/k8s/dcgm-exporter")),
        # Regression: this parsed as repo "docker.io/library/busybox" under a
        # second docker.io, failing the tag lookup every month.
        ("docker.io/library/busybox", ("docker.io", "library/busybox")),
        ("docker.io/nvidia/cuda", ("docker.io", "nvidia/cuda")),
        ("docker.io/python", ("docker.io", "library/python")),
        ("my.registry.example/team/app", ("my.registry.example", "team/app")),
        ("registry.example:5000/team/app", ("registry.example:5000", "team/app")),
        ("localhost/team/app", ("localhost", "team/app")),
    ],
)
def test_parse_image_registry(image: str, expected: tuple[str, str]) -> None:
    assert lib.parse_image_registry(image) == expected


# ── newer_same_variant_tag ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("current", "tags", "line_parts", "expected"),
    [
        ("24.01-py3", ["24.01-py3", "25.02-py3", "26.07-py3", "26.08-rockylinux9"], 0, "26.07-py3"),
        ("1.38.0", ["1.38.0", "1.39.0", "1.39.1-glibc", "2.0.0-musl"], 0, "1.39.0"),
        (
            "2.6.0-cuda12.6-cudnn9-runtime",
            [
                "2.6.0-cuda12.6-cudnn9-runtime",
                "2.13.0-cuda12.6-cudnn9-runtime",
                "2.13.0-cuda12.8-cudnn9-runtime",
                "2.13.0-cuda12.6-cudnn9-devel",
            ],
            0,
            "2.13.0-cuda12.6-cudnn9-runtime",
        ),
        ("v0.5.16", ["v0.5.16", "v0.5.17", "0.4.0"], 0, "v0.5.17"),
        ("0.12.0-gpu", ["0.11.0-gpu", "0.12.0-gpu", "0.12.0-cpu"], 0, ""),
        ("9.9.9", ["9.9.9", "10.0.0"], 0, "10.0.0"),
        # Regression: alpine:3.21 was suggested the 20260805 date tag.
        ("3.21", ["3.22", "3.24.1", "20260805"], 0, "3.24.1"),
        # Regression: kuberay/operator:v1.6.2 was suggested a 9831375 tag.
        ("v1.6.2", ["v1.6.2", "9831375"], 0, ""),
        # Regression: ray:2.56.1 was suggested the 2.57.0.397131 nightly.
        ("2.56.1", ["2.57.0", "2.57.0.397131"], 0, "2.57.0"),
        ("20250101", ["20250101", "20260805"], 0, "20260805"),
        # The 2026-11-30 report offered only 3.15.2-slim while .python-version
        # holds 3.14 and 3.14.10-slim existed.
        (
            "3.14.9-slim",
            ["3.14.9-slim", "3.14.10-slim", "3.14.11", "3.15.2-slim", "3.14.12-alpine"],
            0,
            "3.15.2-slim",
        ),
        (
            "3.14.9-slim",
            ["3.14.9-slim", "3.14.10-slim", "3.14.11", "3.15.2-slim", "3.14.12-alpine"],
            2,
            "3.14.10-slim",
        ),
        # Regression: mariadb 11.8.9 was offered only 13.1.2, not 11.8.10.
        ("11.8.9", ["11.8.9", "11.8.10", "12.0.1", "13.1.2"], 2, "11.8.10"),
        ("26.10-py3", ["26.10-py3", "26.11-py3", "27.01-py3"], 2, ""),
        ("latest", ["1.0", "2.0"], 0, ""),
        ("1.0", ["", "  ", " 1.1 "], 0, "1.1"),
    ],
)
def test_newer_same_variant_tag(
    current: str, tags: list[str], line_parts: int, expected: str
) -> None:
    assert lib.newer_same_variant_tag(current, tags, line_parts) == expected


# ── tag_listed and split_pinned_image_ref ────────────────────────────────────


def test_tag_listed_finds_an_early_tag_in_a_list_larger_than_the_pipe_buffer() -> None:
    # Regression (2026-09 scan): the shell version's printf-into-grep -q took
    # SIGPIPE on a >64 KiB tag list and inverted "tag present" into a false
    # incomplete lookup.
    big_list = "\n".join(["3.14.7-slim", *(f"tag-{n}-suffix" for n in range(1, 30001))])
    assert lib.tag_listed("3.14.7-slim", big_list)


def test_tag_listed_accepts_a_v_prefix_mismatch_in_either_direction() -> None:
    assert lib.tag_listed("v1.2.3", "one\n1.2.3\ntwo")
    assert lib.tag_listed("1.2.3", "one\nv1.2.3\ntwo")


def test_tag_listed_matches_whole_tags_only() -> None:
    assert not lib.tag_listed("1.2.3", "1.2.30\n11.2.3\n1.2.3-slim")


def test_tag_listed_fails_for_an_absent_tag() -> None:
    # rayproject/ray:2.57.0 was withdrawn upstream after being pinned; the
    # incomplete lookup for it was right and must keep firing.
    assert not lib.tag_listed("2.57.0", "2.56.0\n2.56.1\n2.57.0.106e80")


def test_split_pinned_image_ref_decomposes_a_digest_pinned_reference() -> None:
    assert lib.split_pinned_image_ref(f"docker.io/library/busybox:1.38.0@sha256:{DIGEST}") == (
        "docker.io/library/busybox",
        "1.38.0",
        f"sha256:{DIGEST}",
    )
    assert lib.split_pinned_image_ref(f"registry.example:5000/team/app:1.0@sha256:{DIGEST}") == (
        "registry.example:5000/team/app",
        "1.0",
        f"sha256:{DIGEST}",
    )


@pytest.mark.parametrize(
    "ref",
    [
        "docker.io/library/busybox:1.38.0",
        f"docker.io/library/busybox@sha256:{'a' * 64}",
        "docker.io/library/busybox:1.38.0@sha256:deadbeef",
        f":x:2.0@sha256:{DIGEST}",
    ],
)
def test_split_pinned_image_ref_rejects_anything_but_tag_and_digest(ref: str) -> None:
    assert lib.split_pinned_image_ref(ref) is None


def test_split_pinned_image_ref_parses_every_committed_smoke_image(in_repo: Path) -> None:
    # The digest-freshness pass is only as good as its parse of what the
    # harness manifests commit.
    refs = sorted(
        {
            ref.removeprefix("image: ")
            for ref in lib.grep_matches(
                ["scripts/live_release_validation/manifests/"],
                r"image: [a-zA-Z0-9_./-]+:[a-zA-Z0-9._-]+@sha256:[0-9a-f]{64}",
            )
        }
    )
    assert refs
    assert all(lib.split_pinned_image_ref(ref) for ref in refs)


# ── is_semver_tag, is_project_image, compare_semver ──────────────────────────


@pytest.mark.parametrize("tag", ["v1.2.3", "1.2.3", "v0.19.1", "3.14", "3.14-slim"])
def test_is_semver_tag_accepts_a_version_prefix(tag: str) -> None:
    assert lib.is_semver_tag(tag)


@pytest.mark.parametrize("tag", ["latest", "sha256:abc123def", ""])
def test_is_semver_tag_refuses_anything_else(tag: str) -> None:
    assert not lib.is_semver_tag(tag)


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("gco/manifest-processor", True),
        ("gco/health-monitor", True),
        ("pytorch/pytorch", False),
        ("python", False),
        ("nvcr.io/nvidia/cuda", False),
    ],
)
def test_is_project_image(image: str, expected: bool) -> None:
    assert lib.is_project_image(image) is expected


@pytest.mark.parametrize(
    ("current", "candidate", "expected"),
    [
        ("1.0.0", "2.0.0", "newer"),
        ("1.0.0", "1.0.0", "same"),
        ("2.0.0", "1.0.0", "older"),
        ("v1.2.3", "v1.2.4", "newer"),
        ("v0.19.1", "v0.20.0", "newer"),
        ("16.6", "16.13", "newer"),
        ("16.13", "16.6", "older"),
        ("v1.0.0", "1.0.1", "newer"),
        ("1.0", "1.00", "newer"),
        ("1.0.0", "1.0.1.sh", "newer"),
    ],
)
def test_compare_semver(current: str, candidate: str, expected: str) -> None:
    assert lib.compare_semver(current, candidate) == expected


# ── version ordering and shell field rules ──────────────────────────────────


def test_sort_v_orders_like_gnu_sort_minus_v() -> None:
    # GNU coreutils 9's filevercmp: digit runs compare numerically, a file
    # suffix (.sh) is set aside unless the rest ties, '~' sorts before the
    # end, and equal versions fall back to byte order.
    values = ["1.10", "1.9", "1.0.0", "1.00", "1.0", "1.0a", "2.0", "2.0~rc1", "", "1.0.sh", "v1.0"]
    assert lib.sort_v(values) == [
        "",
        "1.0",
        "1.00",
        "1.0.sh",
        "1.0a",
        "1.0.0",
        "1.9",
        "1.10",
        "2.0~rc1",
        "2.0",
        "v1.0",
    ]


@pytest.mark.parametrize(
    ("left", "right", "sign"),
    [
        ("", "", 0),
        ("", "a", -1),
        ("a", "", 1),
        (".", ".", 0),
        (".", "..", -1),
        ("..", ".", 1),
        ("..", "..", 0),
        ("..", ".a", -1),
        (".a", "..", 1),
        (".a", "a", -1),
        ("a", ".a", 1),
        (".b", ".a", 1),
        ("a~", "a", -1),
        ("a.tar.gz", "a.tar.gz", 0),
        ("x-1.2.tar.gz", "x-1.10.tar.gz", -1),
        ("a1", "a01", 0),
        ("a.", "a", 1),
        ("1", "a", -1),
    ],
)
def test_filevercmp_sign(left: str, right: str, sign: int) -> None:
    result = lib.filevercmp(left, right)
    assert (result > 0) - (result < 0) == sign


def test_newest_by_version_is_the_last_in_version_order() -> None:
    assert lib.newest_by_version(["9.1", "10.0", "8.2"]) == "10.0"
    assert lib.newest_by_version([]) == ""


@pytest.mark.parametrize(
    ("line", "count", "fields"),
    [
        ("1|2|3", 3, ["1", "2", "3"]),
        ("1|2|3|", 3, ["1", "2", "3"]),
        ("1|2|3|4", 3, ["1", "2", "3|4"]),
        ("1|2|", 3, ["1", "2", ""]),
        ("1|2", 3, ["1", "2", ""]),
        ("1", 3, ["1", "", ""]),
        ("|", 3, ["", "", ""]),
        ("||", 3, ["", "", ""]),
        ("1||", 3, ["1", "", ""]),
        ("|a|b", 3, ["", "a", "b"]),
        ("1|2||", 3, ["1", "2", ""]),
        ("1|2|3||", 3, ["1", "2", "3||"]),
        ("1|2|", 2, ["1", "2"]),
        ("1|2|3", 2, ["1", "2|3"]),
        ("", 2, ["", ""]),
    ],
)
def test_read_fields_follows_bash_read(line: str, count: int, fields: list[str]) -> None:
    # The table is bash 5's own answer (IFS='|' read -r ...), probed when the
    # scan moved to Python.
    assert lib.read_fields(line, count) == fields


@pytest.mark.parametrize(
    ("line", "cells"),
    [
        ("a|b|", ["a", "b"]),
        ("a||", ["a", ""]),
        ("|", [""]),
        ("", []),
        ("a", ["a"]),
        ("|a", ["", "a"]),
        ("a||b", ["a", "", "b"]),
        ("a|b||", ["a", "b", ""]),
    ],
)
def test_read_array_follows_bash_read_minus_a(line: str, cells: list[str]) -> None:
    assert lib.read_array(line) == cells


def test_line_helpers_keep_the_shell_line_rules() -> None:
    assert lib.text_lines("") == []
    assert lib.text_lines("a\nb") == ["a", "b"]
    assert lib.text_lines("a\nb\n") == ["a", "b"]
    assert lib.read_lines("a\nb") == ["a"]
    assert lib.read_lines("a\nb\n") == ["a", "b"]
    assert lib.herestring_lines("") == [""]
    assert lib.captured("x\n\n") == "x"
    assert lib.cut_field("a|b|c", 2) == "b"
    assert lib.cut_field("a|b", 3) == ""
    assert lib.cut_field("whole", 2) == "whole"
    assert lib.awk_fields("  HTTP/2  200 \r") == ["HTTP/2", "200", "\r"]
    assert lib.universal_newlines("a\r\nb\rc") == "a\nb\nc"


# ── extract_aurora_versions and the constants a tree imports ────────────────


def shadowed_tree(root: Path) -> Path:
    """A directory whose ``gco`` package refuses to import, forcing the source fallback."""
    write(root / "gco" / "__init__.py", 'raise ImportError("forced by test: read the source")\n')
    write(root / "regional_stack.py", "")
    return root


def test_extract_aurora_versions_reads_the_committed_pin(in_repo: Path) -> None:
    (version,) = lib.extract_aurora_versions("gco/stacks/regional_stack.py")
    assert re.fullmatch(r"[0-9]+\.[0-9]+(\.[0-9]+)?", version)


def test_extract_aurora_versions_falls_back_to_the_source_string(tree: Path) -> None:
    shadowed_tree(tree)
    write(tree / "constants.py", 'SOMETHING_ELSE = "x"\nAURORA_POSTGRES_VERSION = "16.6"\n')
    assert lib.extract_aurora_versions(tree / "regional_stack.py") == ["16.6"]


def test_extract_aurora_versions_refuses_a_value_that_is_not_a_version(tree: Path) -> None:
    # A refactor that reintroduces an enum name must not reach the RDS query.
    shadowed_tree(tree)
    write(tree / "constants.py", 'AURORA_POSTGRES_VERSION = "VER_17_9"\n')
    assert lib.extract_aurora_versions(tree / "regional_stack.py") == []


def test_extract_aurora_versions_is_empty_without_a_constants_file(tree: Path) -> None:
    shadowed_tree(tree)
    assert lib.extract_aurora_versions(tree / "regional_stack.py") == []


def importable_tree(root: Path, constants: str) -> Path:
    """A tree whose ``gco.stacks.constants`` imports, the way a real checkout's does."""
    write(root / "gco" / "__init__.py", "")
    write(root / "gco" / "stacks" / "__init__.py", "")
    write(root / "gco" / "stacks" / "constants.py", constants)
    return root


def test_import_from_tree_reads_the_tree_under_scan_and_restores_the_process(tree: Path) -> None:
    import gco  # the repository's own package, which the import must not touch

    importable_tree(tree, 'AURORA_POSTGRES_VERSION = "18.1"\n')
    assert lib.extract_aurora_versions("gco/stacks/regional_stack.py") == ["18.1"]
    assert sys.modules["gco"] is gco
    assert not [
        name
        for name, module in list(sys.modules.items())
        if str(getattr(module, "__file__", "") or "").startswith(str(tree))
    ]


def test_import_from_tree_raises_import_error_for_a_missing_name(tree: Path) -> None:
    importable_tree(tree, "OTHER = 1\n")
    with pytest.raises(ImportError, match="AURORA_POSTGRES_VERSION"):
        lib.import_from_tree("gco.stacks.constants", ["AURORA_POSTGRES_VERSION"])


def test_a_tree_module_that_fails_to_import_reads_as_no_pin(tree: Path) -> None:
    importable_tree(tree, "raise ValueError('broken module')\n")
    assert lib.extract_aurora_versions("gco/stacks/regional_stack.py") == []
    assert lib.extract_eks_addons("gco/stacks/regional_stack.py") == []
    assert lib.extract_kube_proxy_pins("gco/stacks/constants.py") == []
    assert lib.extract_emr_versions("gco/stacks/constants.py") == []


# ── extract_valkey_major_version / newest_valkey_major ───────────────────────


def test_extract_valkey_major_version_reads_the_committed_whole_number(in_repo: Path) -> None:
    assert re.fullmatch(r"[0-9]+", lib.extract_valkey_major_version("gco/stacks/constants.py"))


@pytest.mark.parametrize(
    "source",
    [
        'VALKEY_MAJOR_ENGINE_VERSION = "9.1"\n',
        'VALKEY_MAJOR_ENGINE_VERSION = "VALKEY_9"\n',
        "VALKEY_MAJOR_ENGINE_VERSION = 9\n",
        'AURORA_POSTGRES_VERSION = "17.10"\n',
    ],
)
def test_extract_valkey_major_version_refuses_anything_but_a_whole_major(
    tmp_path: Path, source: str
) -> None:
    # ElastiCache Serverless takes a whole major; anything else must not reach the query.
    assert lib.extract_valkey_major_version(write(tmp_path / "constants.py", source)) == ""


def test_extract_valkey_major_version_is_empty_for_a_missing_file(tmp_path: Path) -> None:
    assert lib.extract_valkey_major_version(tmp_path / "absent.py") == ""


@pytest.mark.parametrize(
    ("versions", "major"),
    [
        ("7.2\t8.0\t8.1\t8.2\t9.0\t9.1\n", "9"),
        # 10.0 outranks 9.1, though it sorts first as text; any whitespace separates.
        ("9.1 10.0\n8.2\n", "10"),
        ("9.1.2\t9.1\n", "9"),
        ("None\n", ""),
        ("valkey9\t9\tv9.0\n", ""),
        ("", ""),
    ],
)
def test_newest_valkey_major(versions: str, major: str) -> None:
    assert lib.newest_valkey_major(versions) == major


# ── EMR Serverless release labels ────────────────────────────────────────────


def test_extract_emr_versions_reads_a_ga_label_from_the_committed_constants(in_repo: Path) -> None:
    (label,) = lib.extract_emr_versions("gco/stacks/constants.py")
    assert lib.EMR_RELEASE_LABEL_RE.fullmatch(label)
    text = (in_repo / "gco/stacks/constants.py").read_text(encoding="utf-8")
    assert f'EMR_SERVERLESS_RELEASE_LABEL = "{label}"' in text


def test_extract_emr_versions_falls_back_to_the_source(tree: Path) -> None:
    shadowed_tree(tree)
    constants = write(
        tree / "stacks" / "constants.py", 'EMR_SERVERLESS_RELEASE_LABEL = "emr-7.13.0"\n'
    )
    assert lib.extract_emr_versions(constants) == ["emr-7.13.0"]
    assert lib.extract_emr_versions(tree / "stacks" / "regional_stack.py") == ["emr-7.13.0"]
    write(constants, "# no EMR label here\n")
    assert lib.extract_emr_versions(constants) == []
    assert lib.extract_emr_versions(tree / "absent" / "constants.py") == []


#: Two pages, as the real API answers: the classic labels first, the AWS
#: runtime for Apache Spark family (emr-spark-N.x.y) on the last page.
EMR_AWS = r"""
import json, os, sys
with open(os.environ["EMR_STUB_CALLS"], "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\n")
token = sys.argv[sys.argv.index("--next-token") + 1] if "--next-token" in sys.argv else ""
mode = os.environ["EMR_STUB_MODE"]
if mode == "first-page-fails" and not token:
    sys.exit(254)
if mode == "bad-json" and not token:
    print('{"ReleaseLabels": [')
elif mode == "not-an-object" and not token:
    print('[1]')
elif mode == "second-page-fails" and token:
    sys.exit(254)
elif mode == "bad-token" and not token:
    print('{"ReleaseLabels": {"a": "emr-7.14.0"}, "NextToken": "page-two"}')
elif mode == "bad-token" and token:
    print('"page"')
elif not token:
    print(json.dumps({"ReleaseLabels": ["emr-7.14.0", "emr-7.13.0", "emr-7.0.0-preview"], "NextToken": "page-two"}))
else:
    print(json.dumps({"ReleaseLabels": ["emr-5.9.0", "emr-spark-8.0.0", "emr-spark-8.1.0"]}))
"""


@pytest.fixture
def emr_aws(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_program(bin_dir / "aws", EMR_AWS)
    calls = bin_dir.parent / "emr-calls"
    calls.touch()
    monkeypatch.setenv("EMR_STUB_CALLS", str(calls))
    return calls


def test_list_emr_release_labels_follows_next_token_through_every_page(
    emr_aws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EMR_STUB_MODE", "pages")
    assert lib.list_emr_release_labels("us-east-1") == [
        "emr-7.14.0",
        "emr-7.13.0",
        "emr-7.0.0-preview",
        "emr-5.9.0",
        "emr-spark-8.0.0",
        "emr-spark-8.1.0",
    ]
    calls = emr_aws.read_text().splitlines()
    assert calls == [
        "emr list-release-labels --region us-east-1 --output json",
        "emr list-release-labels --region us-east-1 --next-token page-two --output json",
    ]


@pytest.mark.parametrize(
    "mode", ["first-page-fails", "second-page-fails", "bad-json", "not-an-object", "bad-token"]
)
def test_list_emr_release_labels_fails_whole_on_any_bad_page(
    emr_aws: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # A partial list never counts: the shell caller discarded what an earlier page printed.
    monkeypatch.setenv("EMR_STUB_MODE", mode)
    assert lib.list_emr_release_labels("us-east-1") is None


def test_emr_label_version_strips_either_family_prefix() -> None:
    assert lib.emr_label_version("emr-7.14.0") == "7.14.0"
    assert lib.emr_label_version("emr-spark-8.1.0") == "8.1.0"


def test_newest_emr_label_ranks_by_version_across_both_families() -> None:
    labels = [
        "emr-spark-8.0.0",
        "emr-7.14.0",
        "emr-7.0.0-preview",
        "emr-spark-8.1.0",
        "emr-spark-8.0-preview",
        "emr-5.9.0",
        "emr-7.13.0",
    ]
    assert lib.newest_emr_label(labels) == "emr-spark-8.1.0"
    assert lib.newest_emr_label(labels, "7") == "emr-7.14.0"
    assert lib.newest_emr_label(labels, "8") == "emr-spark-8.1.0"
    assert lib.newest_emr_label(labels, "5") == "emr-5.9.0"
    # Numeric, not textual: sort -V on the labels would rank every emr-spark- label last.
    assert lib.newest_emr_label(["emr-spark-8.1.0", "emr-9.0.0"]) == "emr-9.0.0"
    assert lib.newest_emr_label(["emr-9.0.0", "emr-spark-8.1.0"]) == "emr-9.0.0"


def test_newest_emr_label_is_empty_when_no_ga_label_matches() -> None:
    assert lib.newest_emr_label(["emr-7.0.0-preview", "emr-spark-8.0-preview", "not-a-label"]) == ""
    assert lib.newest_emr_label(["emr-7.14.0"], "8") == ""
    assert lib.newest_emr_label([]) == ""


# ── Machine-readable findings ────────────────────────────────────────────────


def test_findings_rows_keys_rows_and_keeps_overflow_in_the_last_field() -> None:
    rows = ["busybox|1.38.0|1.39.0", "ghcr.io/x/y|v1|v2|extra|more", "short|only", ""]
    assert lib.findings_rows("image|current|latest", rows) == [
        {"image": "busybox", "current": "1.38.0", "latest": "1.39.0"},
        {"image": "ghcr.io/x/y", "current": "v1", "latest": "v2|extra|more"},
        {"image": "short", "current": "only", "latest": ""},
    ]
    assert lib.findings_rows("a|b", []) == []
    assert lib.findings_rows("only", ["x|y"]) == [{"only": "x|y"}]


def test_findings_surface_records_title_urgency_count_skip_and_rows() -> None:
    added = lib.findings_surface(
        "EKS Add-ons",
        "routine",
        1,
        "",
        lib.findings_rows(
            "addon|current|latest", ["eks-pod-identity-agent|v1.0.0-eksbuild.1|v1.1.0-eksbuild.1"]
        ),
    )
    assert added == {
        "surface": "EKS Add-ons",
        "urgency": "routine",
        "count": 1,
        "skipped": None,
        "findings": [
            {
                "addon": "eks-pod-identity-agent",
                "current": "v1.0.0-eksbuild.1",
                "latest": "v1.1.0-eksbuild.1",
            }
        ],
    }
    skipped = lib.findings_surface(
        "EKS Kubernetes Version", "act soon", 0, "No AWS credentials", []
    )
    assert skipped["skipped"] == "No AWS credentials"
    assert skipped["findings"] == []
    extra = lib.findings_surface(
        "Accelerator Catalog and NodePools",
        "act soon",
        2,
        "",
        [],
        {"offline_report_markdown": "### drift"},
    )
    assert list(extra) == [
        "surface",
        "urgency",
        "count",
        "skipped",
        "findings",
        "offline_report_markdown",
    ]


def test_findings_document_assembles_the_envelope_with_sorted_unique_reasons() -> None:
    document = lib.findings_document(
        [{"surface": "Docker Images"}], False, True, ["b failed", "a failed", "b failed", ""]
    )
    assert list(document) == [
        "schema",
        "generated_at",
        "scan_complete",
        "has_drift",
        "incomplete_reasons",
        "surfaces",
    ]
    assert document["schema"] == lib.FINDINGS_SCHEMA
    assert document["incomplete_reasons"] == ["a failed", "b failed"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", document["generated_at"])
    assert lib.findings_document([], True, False, [])["incomplete_reasons"] == []


def test_findings_json_prints_like_jq() -> None:
    # Two-space indent, a final newline, non-ASCII kept, DEL escaped as jq does.
    assert lib.findings_json({"a": [], "b": {}, "c": "é\x7f\x01", "d": [1]}) == (
        '{\n  "a": [],\n  "b": {},\n  "c": "é\\u007f\\u0001",\n  "d": [\n    1\n  ]\n}\n'
    )


def test_emit_findings_embed_wraps_the_document_or_points_at_the_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = write(
        tmp_path / "findings.json", f'{{"schema": "{lib.FINDINGS_SCHEMA}", "surfaces": []}}\n'
    )
    assert lib.emit_findings_embed(document) == [
        "<details>",
        "<summary>Machine-readable findings (the same report as JSON)</summary>",
        "",
        lib.FINDINGS_BEGIN_MARKER,
        "```json",
        f'{{"schema": "{lib.FINDINGS_SCHEMA}", "surfaces": []}}',
        "```",
        lib.FINDINGS_END_MARKER,
        "",
        "</details>",
    ]
    monkeypatch.setenv("FINDINGS_EMBED_MAX_BYTES", "10")
    embedded = "\n".join(lib.emit_findings_embed(document))
    assert "too large to embed here" in embedded
    assert "dependency-scan-findings" in embedded
    assert lib.FINDINGS_BEGIN_MARKER not in embedded
    # A limit that is not a number compares false in the shell, so the document is embedded.
    monkeypatch.setenv("FINDINGS_EMBED_MAX_BYTES", "lots")
    assert lib.FINDINGS_BEGIN_MARKER in lib.emit_findings_embed(document)


def test_dependency_scan_is_complete_only_without_reasons_or_skips() -> None:
    assert lib.dependency_scan_is_complete([], "", "")
    assert not lib.dependency_scan_is_complete(["a lookup failed"])
    assert not lib.dependency_scan_is_complete([], "", "skipped")
    # No reason channel at all fails closed.
    assert not lib.dependency_scan_is_complete(None)


# ── EKS add-ons, kube-proxy pins, HyperPod minors ────────────────────────────


def test_extract_eks_addons_reads_every_committed_pin(in_repo: Path) -> None:
    addons = lib.extract_eks_addons("gco/stacks/regional_stack.py")
    names = [line.split("|")[0] for line in addons]
    assert {"aws-efs-csi-driver", "vpc-cni", "coredns", "kube-proxy"} <= set(names)
    assert all("|v" in line for line in addons)
    minor = lib.extract_k8s_version("cdk.json")
    # kube-proxy is pinned per EKS minor; the line carries the cluster minor's build.
    assert any(line.startswith(f"kube-proxy|v{minor}.") for line in addons)


def test_extract_eks_addons_kube_proxy_follows_the_requested_minor(in_repo: Path) -> None:
    assert any(
        line.startswith("kube-proxy|v1.36.")
        for line in lib.extract_eks_addons("gco/stacks/regional_stack.py", "1.36")
    )
    unpinned = lib.extract_eks_addons("gco/stacks/regional_stack.py", "1.99")
    assert not [line for line in unpinned if line.startswith("kube-proxy|")]
    assert any(line.startswith("vpc-cni|v") for line in unpinned)


def test_extract_eks_addons_reads_the_source_when_gco_does_not_import(tree: Path) -> None:
    shadowed_tree(tree)
    write(
        tree / "constants.py",
        'EKS_ADDON_POD_IDENTITY_AGENT = "v1.4.0-eksbuild.99"\n'
        'EKS_ADDON_VPC_CNI = "v1.23.2-eksbuild.99"\n'
        'EKS_ADDON_COREDNS = "v1.14.7-eksbuild.99"\n'
        "EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(\n"
        "    {\n"
        '        "1.36": "v1.36.0-eksbuild.99",\n'
        '        "1.37": "v1.37.0-eksbuild.98",\n'
        "    }\n"
        ")\n",
    )
    assert lib.extract_eks_addons(tree / "regional_stack.py", "1.36") == [
        "eks-pod-identity-agent|v1.4.0-eksbuild.99",
        "vpc-cni|v1.23.2-eksbuild.99",
        "coredns|v1.14.7-eksbuild.99",
        "kube-proxy|v1.36.0-eksbuild.99",
    ]


def test_extract_eks_addons_reads_inline_pairs_when_there_is_no_constants_file(tree: Path) -> None:
    shadowed_tree(tree)
    stack = write(
        tree / "stack" / "regional_stack.py",
        'Addon(addon_name="coredns", x=1, addon_version="v1.0-eksbuild.1")\n',
    )
    assert lib.extract_eks_addons(stack) == ["coredns|v1.0-eksbuild.1"]
    write(stack, "no addons here\n")
    assert lib.extract_eks_addons(stack) == []
    assert lib.extract_eks_addons(tree / "missing" / "regional_stack.py") == []


def test_extract_eks_addons_takes_the_imported_constants_and_the_cdk_minor(tree: Path) -> None:
    importable_tree(
        tree,
        "".join(
            f'{constant} = "v1.0.{index}-eksbuild.1"\n'
            for index, (constant, _) in enumerate(lib._EKS_ADDON_CONSTANTS)
        )
        + 'EKS_ADDON_KUBE_PROXY_BY_MINOR = {"1.40": "v1.40.0-eksbuild.1"}\n',
    )
    write(tree / "cdk.json", '{"context": {"kubernetes_version": "1.40"}}')
    addons = lib.extract_eks_addons("gco/stacks/regional_stack.py")
    assert addons[0] == "eks-pod-identity-agent|v1.0.0-eksbuild.1"
    assert addons[-1] == "kube-proxy|v1.40.0-eksbuild.1"
    write(tree / "cdk.json", "not json")
    assert not [
        line
        for line in lib.extract_eks_addons("gco/stacks/regional_stack.py")
        if line.startswith("kube-proxy")
    ]


def test_extract_kube_proxy_pins_lists_the_committed_mapping_in_numeric_order(
    in_repo: Path,
) -> None:
    pins = lib.extract_kube_proxy_pins("gco/stacks/constants.py")
    assert pins
    assert all(re.fullmatch(r"\d+\.\d+\|v\d+\.\d+\.\d+-eksbuild\.\d+", line) for line in pins)
    minor = lib.extract_k8s_version("cdk.json")
    assert any(line.startswith(f"{minor}|v{minor}.") for line in pins)
    minors = [tuple(int(part) for part in line.split("|")[0].split(".")) for line in pins]
    assert minors == sorted(minors)


def test_extract_kube_proxy_pins_reads_the_literal_without_importing(tree: Path) -> None:
    shadowed_tree(tree)
    constants = write(
        tree / "constants.py",
        "EKS_ADDON_KUBE_PROXY_BY_MINOR: Mapping[str, str] = MappingProxyType(\n"
        "    {\n"
        '        "1.10": "v1.10.0-eksbuild.3",\n'
        '        "1.9": "v1.9.0-eksbuild.58",\n'
        '        "1.37": "v1.37.0-eksbuild.32",\n'
        "    }\n"
        ")\n",
    )
    assert lib.extract_kube_proxy_pins(constants) == [
        "1.9|v1.9.0-eksbuild.58",
        "1.10|v1.10.0-eksbuild.3",
        "1.37|v1.37.0-eksbuild.32",
    ]
    write(constants, 'EKS_ADDON_VPC_CNI = "v1.23.2-eksbuild.8"\n')
    assert lib.extract_kube_proxy_pins(constants) == []
    assert lib.extract_kube_proxy_pins(tree / "missing.py") == []


def test_extract_kube_proxy_pins_takes_an_imported_mapping(tree: Path) -> None:
    importable_tree(
        tree,
        'EKS_ADDON_KUBE_PROXY_BY_MINOR = {"1.38": "v1.38.0-eksbuild.1", "1.4": "v1.4.0-eksbuild.1"}\n',
    )
    assert lib.extract_kube_proxy_pins() == ["1.4|v1.4.0-eksbuild.1", "1.38|v1.38.0-eksbuild.1"]


#: The public HyperPod node AMI tree and the global-infrastructure Region tree.
SSM_AWS = r"""
import json, os, sys
with open(os.environ["SSM_STUB_CALLS"], "a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\n")
path = sys.argv[sys.argv.index("--path") + 1]
mode = os.environ.get("SSM_STUB_MODE", "ok")
if mode == "fail":
    sys.stderr.write("An error occurred (AccessDeniedException)\n")
    sys.exit(254)
answers = {
    "null": "null",
    "bad-json": '["unterminated',
    "empty": "",
    "number": "7",
    "slurm-only": json.dumps(["/aws/service/sagemaker-hyperpod/ami/x86_64/slurm-amazon-linux-2023/latest/ami-id"]),
    "noise": json.dumps(["US-EAST-1", "us-east", "", 7, "regions"]),
    "bare": json.dumps([["/aws/service/global-infrastructure/regions/xx-test-1/partition", "aws"]]),
}
if mode in answers:
    print(answers[mode])
elif path.startswith("/aws/service/sagemaker-hyperpod"):
    print(json.dumps([
        f"{path}/eks-1.36-amazon-linux-2/latest/ami-id",
        f"{path}/eks-1.9-amazon-linux-2023/latest/ami-id",
        f"{path}/eks-1.36-amazon-linux-2023/latest/ami-id",
        f"{path}/eks-1.35-amazon-linux-2023/latest/ami-id",
        f"{path}/slurm-amazon-linux-2023/latest/ami-id",
        f"{path}/eks-1.28-amazon-linux-2/other",
    ]))
elif path == "/aws/service/global-infrastructure/regions":
    print(json.dumps(["us-west-2", "eusc-de-east-1", "us-east-1", "us-gov-west-1", "us-east-1", "ap-southeast-7", "cn-north-1"]))
else:
    print(json.dumps([
        [f"{path}/domain", "amazonaws.com"],
        [f"{path}/geolocationCountry", "TH"],
        [f"{path}/geolocationRegion", "TH-10"],
        [f"{path}/longName", "Asia Pacific (Thailand) | Bangkok"],
        [f"{path}/partition", "aws"],
        ["odd", "row", 3],
        "text",
    ]))
"""


@pytest.fixture
def ssm_aws(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_program(bin_dir / "aws", SSM_AWS)
    calls = bin_dir.parent / "ssm-calls"
    calls.touch()
    monkeypatch.setenv("SSM_STUB_CALLS", str(calls))
    return calls


def test_list_hyperpod_eks_minors_reads_each_eks_leaf_once_in_numeric_order(ssm_aws: Path) -> None:
    assert lib.list_hyperpod_eks_minors("us-west-2") == ["1.9", "1.35", "1.36"]
    assert ssm_aws.read_text().splitlines() == [
        "ssm get-parameters-by-path --path /aws/service/sagemaker-hyperpod/ami/x86_64 --recursive "
        "--region us-west-2 --query Parameters[].Name --output json"
    ]
    assert lib.newest_hyperpod_eks_minor() == "1.36"
    assert "--region us-east-1" in ssm_aws.read_text().splitlines()[-1]


@pytest.mark.parametrize("mode", ["fail", "null", "slurm-only", "bad-json", "empty", "number"])
def test_list_hyperpod_eks_minors_fails_without_an_eks_leaf(
    ssm_aws: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("SSM_STUB_MODE", mode)
    assert lib.list_hyperpod_eks_minors("us-east-1") is None
    assert lib.newest_hyperpod_eks_minor("us-east-1") is None


def test_list_aws_region_codes_reads_the_public_region_list_once(ssm_aws: Path) -> None:
    assert lib.list_aws_region_codes("us-west-2") == [
        "ap-southeast-7",
        "cn-north-1",
        "eusc-de-east-1",
        "us-east-1",
        "us-gov-west-1",
        "us-west-2",
    ]
    assert ssm_aws.read_text().splitlines() == [
        "ssm get-parameters-by-path --path /aws/service/global-infrastructure/regions "
        "--region us-west-2 --query Parameters[].Value --output json"
    ]
    assert lib.list_aws_region_codes()
    assert "--region us-east-1" in ssm_aws.read_text().splitlines()[-1]


@pytest.mark.parametrize("mode", ["fail", "null", "bad-json", "noise"])
def test_list_aws_region_codes_fails_without_a_region_code(
    ssm_aws: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("SSM_STUB_MODE", mode)
    assert lib.list_aws_region_codes("us-east-1") is None


def test_aws_region_details_reads_the_long_name_and_geolocation(
    ssm_aws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        lib.aws_region_details("ap-southeast-7", "eu-west-1")
        == "Asia Pacific (Thailand) / Bangkok|TH|TH-10"
    )
    assert ssm_aws.read_text().splitlines() == [
        "ssm get-parameters-by-path --path /aws/service/global-infrastructure/regions/ap-southeast-7 "
        "--region eu-west-1 --query Parameters[].[Name,Value] --output json"
    ]
    assert lib.aws_region_details("ap-southeast-7")
    assert "--region us-east-1" in ssm_aws.read_text().splitlines()[-1]
    # A subtree without the three leaves reads as three empty fields.
    monkeypatch.setenv("SSM_STUB_MODE", "bare")
    assert lib.aws_region_details("xx-test-1") == "||"
    for mode in ("fail", "null", "bad-json"):
        monkeypatch.setenv("SSM_STUB_MODE", mode)
        assert lib.aws_region_details("ap-southeast-7") is None


def test_extract_region_coordinate_codes_reads_the_dict_keys_with_ast(tmp_path: Path) -> None:
    annotated = write(
        tmp_path / "annotated.py",
        '"""Where AWS Regions are."""\n\nfrom __future__ import annotations\n\n'
        "from botocore.session import get_session  # never imported by the extractor\n\n"
        'OTHER: dict[str, int] = {"ignored": 1}\n'
        "REGION_COORDINATES: dict[str, tuple[float, float]] = {\n"
        '    "us-west-2": (45.84, -119.70),\n'
        '    "af-south-1": (-33.92, 18.42),\n'
        '    "us-east-1": (39.04, -77.49),\n'
        "}\n"
        "LATER: int\n",
    )
    assert lib.extract_region_coordinate_codes(annotated) == [
        "af-south-1",
        "us-east-1",
        "us-west-2",
    ]
    plain = write(
        tmp_path / "plain.py",
        'REGION_COORDINATES = {"eu-west-1": (53.35, -6.26), 7: (0, 0), **{}}\n',
    )
    assert lib.extract_region_coordinate_codes(plain) == ["eu-west-1"]
    for name, source in (
        ("broken.py", "REGION_COORDINATES = {\n"),
        ("absent.py", 'SOMETHING_ELSE = {"us-east-1": (1, 2)}\n'),
        ("nostr.py", "REGION_COORDINATES = {1: (1, 2)}\n"),
        (
            "call.py",
            "REGION_COORDINATES = dict(a=(1, 2))\nREGION_COORDINATES2: dict = {}\nprint(1)\n",
        ),
    ):
        assert lib.extract_region_coordinate_codes(write(tmp_path / name, source)) is None
    assert lib.extract_region_coordinate_codes(tmp_path / "missing.py") is None


def test_the_committed_region_coordinates_parse(in_repo: Path) -> None:
    assert "us-east-1" in (lib.extract_region_coordinate_codes("cli/dashboard/regions.py") or [])


def test_eks_standard_support_minors_and_support_end() -> None:
    response = json.dumps(
        {
            "clusterVersions": [
                {"clusterVersion": "1.37", "endOfStandardSupportDate": "2027-01-15T00:00:00+00:00"},
                {"clusterVersion": "1.36", "endOfStandardSupportDate": "2026-09-15 00:00:00+00:00"},
                {"clusterVersion": "1.35"},
                {"clusterVersion": "1.36", "endOfStandardSupportDate": "2026-09-15T00:00:00+00:00"},
                {"other": "row"},
            ]
        }
    )
    assert lib.eks_standard_support_minors(response) == ["1.37", "1.36", "1.35"]
    assert lib.eks_minor_support_end(response, "1.37") == "2027-01-15"
    assert lib.eks_minor_support_end(response, "1.36") == "2026-09-15"
    # No published date, a minor the response lacks and input that is not
    # JSON all read as unknown; the minors of a bad response are nothing.
    assert lib.eks_minor_support_end(response, "1.35") == "unknown"
    assert lib.eks_minor_support_end(response, "1.34") == "unknown"
    assert lib.eks_minor_support_end("not json", "1.37") == "unknown"
    assert lib.eks_minor_support_end('{"clusterVersions": ["row"]}', "1.37") == "unknown"
    assert lib.eks_standard_support_minors("not json") == []
    assert lib.eks_standard_support_minors('{"clusterVersions": []}') == []
    assert lib.eks_standard_support_minors('{"clusterVersions": ["row"]}') == []


# ── extract_helm_charts and extract_chart_value_images ───────────────────────


def test_extract_helm_charts_reads_every_committed_chart(in_repo: Path) -> None:
    charts = {
        chart["name"]: chart
        for chart in lib.extract_helm_charts("lambda/helm-installer/charts.yaml")
    }
    assert {"kube-prometheus-stack", "keda"} <= set(charts)
    assert charts["kube-prometheus-stack"]["chart"] == "kube-prometheus-stack"
    assert re.fullmatch(r"\d+\.\d+\.\d+", charts["kube-prometheus-stack"]["version"])
    assert all(
        {"name", "repo_url", "chart", "version", "use_oci"} <= set(chart)
        for chart in charts.values()
    )


def test_extract_helm_charts_parses_a_fixture_and_skips_what_it_cannot(tmp_path: Path) -> None:
    charts = write(
        tmp_path / "charts.yaml",
        'charts:\n  demo-chart:\n    repo_url: https://example.com/charts\n    chart: demo\n    version: "1.2.3"\n  empty:\n',
    )
    assert lib.extract_helm_charts(charts) == [
        {
            "name": "demo-chart",
            "repo_url": "https://example.com/charts",
            "chart": "demo",
            "version": "1.2.3",
            "use_oci": False,
        },
        {"name": "empty", "repo_url": "", "chart": "", "version": "", "use_oci": False},
    ]
    assert lib.extract_helm_charts(tmp_path / "missing.yaml") == []
    assert lib.extract_helm_charts(write(tmp_path / "bad.yaml", "charts: [unclosed\n")) == []
    # What was read before an entry that is not a mapping still counts, as it did.
    assert [
        c["name"]
        for c in lib.extract_helm_charts(
            write(tmp_path / "odd.yaml", "charts:\n  a: {chart: a}\n  b: text\n")
        )
    ] == ["a"]
    assert (
        lib.extract_helm_charts(
            write(tmp_path / "dated.yaml", "charts:\n  a: {version: 2020-01-01}\n")
        )
        == []
    )


def test_extract_chart_value_images_qualifies_every_committed_registry_and_slurm_image(
    in_repo: Path,
) -> None:
    images = lib.extract_chart_value_images()
    # A registry-split pin is emitted fully qualified, or the tag sweep
    # resolves it against docker.io and every scan reads incomplete.
    assert any(
        image.startswith("ghcr.io/kubeflow/trainer/trainer-controller-manager:v")
        for image in images
    )
    assert not any(image.startswith("kubeflow/trainer/") for image in images)
    slurm_config = (in_repo / "gco/slurm_config.py").read_text(encoding="utf-8")
    tag = re.search(r'^SLURM_IMAGE_TAG = "([^"]+)"', slurm_config, re.M).group(1)  # type: ignore[union-attr]
    alpine = re.search(r'^SLURM_SIDECAR_IMAGE = .*"tag": "([^"]+)"', slurm_config, re.M).group(1)  # type: ignore[union-attr]
    for component in ("slurmctld", "slurmrestd", "slurmdbd", "slurmd", "login"):
        assert f"ghcr.io/slinkyproject/{component}:{tag}" in images
    daemons = re.compile(r"ghcr\.io/slinkyproject/(slurmctld|slurmrestd|slurmdbd|slurmd|login):")
    assert all(image.endswith(f":{tag}") for image in images if daemons.match(image))
    # The sidecar is pinned and registry-qualified, and both tag shapes are
    # ones the sweep compares within their variant.
    assert f"public.ecr.aws/docker/library/alpine:{alpine}" in images
    assert not any(image.endswith("alpine:latest") for image in images)
    assert lib.is_semver_tag(tag) and lib.is_semver_tag(alpine)


def test_extract_chart_value_images_handles_every_pin_shape(tmp_path: Path) -> None:
    charts = write(
        tmp_path / "charts.yaml",
        """charts:
  demo:
    values:
      image: {registry: ghcr.io, repository: org/sub/app, tag: "v1.2.3"}
      sidecar:
        image: {repository: example/tool, tag: "4.5.6"}
      bare:
        image: {repository: single-segment, tag: "7.8.9"}
      tagless:
        image: {registry: ghcr.io, repository: kedacore/keda}
      listed:
        - image: {repository: example/listed, tag: "1.0.0"}
  plain: not-a-mapping
""",
    )
    # Ambiguous single-segment repositories and tag-less pins stay out.
    assert lib.extract_chart_value_images(charts) == [
        "ghcr.io/org/sub/app:v1.2.3",
        "example/tool:4.5.6",
        "example/listed:1.0.0",
    ]
    assert lib.extract_chart_value_images(tmp_path / "missing.yaml") == []
    assert lib.extract_chart_value_images(write(tmp_path / "bad.yaml", "charts: [unclosed\n")) == []
    # A document that is not a mapping of charts reads as what was found.
    assert lib.extract_chart_value_images(write(tmp_path / "list.yaml", "charts: [a, b]\n")) == []


# ── Dockerfile, pre-commit and pyproject pins ───────────────────────────────


def test_extract_dockerfile_pins_reads_every_allowlisted_cli_pin_in_its_shape(
    in_repo: Path,
) -> None:
    pins = dict(line.split("|", 1) for line in lib.extract_dockerfile_pins("Dockerfile.cli"))
    assert set(pins) == set(lib.DOCKERFILE_PIN_ALLOWLIST)
    assert all(
        re.fullmatch(r"[A-Z_][A-Z0-9_]*\|\S+", line)
        for line in lib.extract_dockerfile_pins("Dockerfile.cli")
    )
    # Node, kubectl and Buildx keep the v their download URLs use; uv and npm are bare.
    for name in ("NODE_VERSION", "KUBECTL_VERSION", "BUILDX_VERSION"):
        assert re.fullmatch(r"v\d+\.\d+\.\d+", pins[name]), name
    for name in ("UV_VERSION", "NPM_VERSION"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", pins[name]), name


def test_extract_dockerfile_pins_filters_comments_and_names_outside_the_allowlist(
    tmp_path: Path,
) -> None:
    dockerfile = write(
        tmp_path / "Dockerfile",
        "FROM scratch\n# ARG NODE_VERSION=v99.0.0\nARG NODE_VERSION=v24.18.0\nARG NODE_MAJOR=24\n"
        "ARG BUILD_DATE=20260501\nARG CDK_VERSION=2.1120.0\n"
        "ARG DOCKER_VERSION=28.5.2  # pinned to the release on download.docker.com\n",
    )
    assert lib.extract_dockerfile_pins(dockerfile) == [
        "NODE_VERSION|v24.18.0",
        "CDK_VERSION|2.1120.0",
        "DOCKER_VERSION|28.5.2",
    ]
    assert lib.extract_dockerfile_pins(tmp_path / "missing") == []
    assert (
        lib.extract_dockerfile_pins(write(tmp_path / "none", "FROM python:3.14-slim\nRUN true\n"))
        == []
    )


def test_extract_precommit_hooks_reads_the_committed_hooks(in_repo: Path) -> None:
    hooks = lib.extract_precommit_hooks()
    assert all(re.fullmatch(r"https?://\S+\|\S+", hook) for hook in hooks)
    joined = "\n".join(hooks)
    assert "https://github.com/astral-sh/ruff-pre-commit|" in joined
    assert "https://github.com/pre-commit/mirrors-mypy|" in joined


def test_extract_precommit_hooks_skips_local_meta_and_rev_less_repos(tmp_path: Path) -> None:
    config = write(
        tmp_path / ".pre-commit-config.yaml",
        """repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.15.7
    hooks: [{id: ruff}]
  - repo: local
    hooks: [{id: my-script}]
  - repo: meta
    hooks: [{id: check-hooks-apply}]
  - repo: https://github.com/example/no-rev
    hooks: [{id: example}]
""",
    )
    assert lib.extract_precommit_hooks(config) == [
        "https://github.com/astral-sh/ruff-pre-commit|v0.15.7"
    ]
    assert lib.extract_precommit_hooks(tmp_path / "missing.yaml") == []
    assert (
        lib.extract_precommit_hooks(write(tmp_path / "bad.yaml", "repos: [\n  not valid yaml\n"))
        == []
    )
    # A stanza that is not a mapping stops the read where it is.
    odd = write(
        tmp_path / "odd.yaml", "repos:\n  - {repo: https://a.example/x, rev: v1}\n  - text\n"
    )
    assert lib.extract_precommit_hooks(odd) == ["https://a.example/x|v1"]


def test_is_full_git_commit_sha_accepts_only_complete_object_ids() -> None:
    assert lib.is_full_git_commit_sha("a" * 40)
    assert lib.is_full_git_commit_sha("B" * 64)
    for value in ("0123456789abcdef", "main", "stable", "v1.2.3", "a" * 41):
        assert not lib.is_full_git_commit_sha(value)


def test_extract_k8s_version_reads_cdk_json_or_falls_back(in_repo: Path, tmp_path: Path) -> None:
    assert re.fullmatch(r"\d+\.\d+", lib.extract_k8s_version("cdk.json"))
    assert lib.extract_k8s_version() == lib.extract_k8s_version("cdk.json")
    assert lib.extract_k8s_version(tmp_path / "missing.json") == "1.37"
    assert (
        lib.extract_k8s_version(
            write(tmp_path / "cdk.json", '{"context": {"kubernetes_version": "1.38\\n"}}')
        )
        == "1.38"
    )


def test_extract_direct_python_deps_reads_the_committed_pyproject(in_repo: Path) -> None:
    names = lib.extract_direct_python_deps()
    assert {"boto3", "click", "requests", "aws-cdk-lib"} <= set(names)
    # Pure transitive dependencies and the project itself stay out.
    assert not {"attrs", "cattrs", "rsa", "typeguard", "gco-cli"} & set(names)
    assert all(name == lib.pep503(name) for name in names)
    assert len(names) == len(set(names))


def test_extract_direct_python_deps_on_fixtures(tmp_path: Path) -> None:
    pyproject = write(
        tmp_path / "pyproject.toml",
        '[project]\ndependencies = ["Zope.Interface>=1", "click", 3]\n'
        '[project.optional-dependencies]\na = ["click==8", "gco-cli[cdk]", "Some_Pkg ; python_version<\'4\'", "~=1"]\nb = []\n',
    )
    assert lib.extract_direct_python_deps(pyproject) == ["zope-interface", "click", "some-pkg"]
    assert lib.extract_direct_python_deps(tmp_path / "missing.toml") == []
    assert lib.extract_direct_python_deps(write(tmp_path / "bad.toml", "[project\n")) == []
    # A dependency list of the wrong type keeps what was read before it.
    assert (
        lib.extract_direct_python_deps(
            write(tmp_path / "odd.toml", "[project]\ndependencies = 3\n")
        )
        == []
    )
    # Only transitive-shaped names under a table nobody reads.
    assert (
        lib.extract_direct_python_deps(
            write(tmp_path / "t.toml", '[tool.x]\ndependencies = ["attrs"]\n')
        )
        == []
    )


def test_direct_outdated_filters_pip_json_to_the_direct_names() -> None:
    raw = json.dumps(
        [{"name": "Boto3", "version": "1"}, {"name": "attrs", "version": "2"}, {"version": "3"}]
    )
    assert lib.direct_outdated(raw, {"boto3"}) == [{"name": "Boto3", "version": "1"}]
    # No direct names: the filter is off rather than hiding drift.
    assert len(lib.direct_outdated(raw, set())) == 3
    assert lib.direct_outdated("", {"boto3"}) == []
    with pytest.raises(json.JSONDecodeError):
        lib.direct_outdated("not json", set())


def test_extract_python_extras_lists_every_committed_group(in_repo: Path) -> None:
    groups = lib.extract_python_extras()
    assert {"cdk", "diagrams", "test", "dev", "image-health-monitor"} <= set(groups)
    assert all(re.fullmatch(r"[A-Za-z0-9._-]+", group) for group in groups)
    import tomllib

    with open("pyproject.toml", "rb") as handle:
        assert len(groups) == len(tomllib.load(handle)["project"]["optional-dependencies"])


def test_extract_python_extras_is_empty_for_missing_malformed_or_odd_files(tmp_path: Path) -> None:
    assert lib.extract_python_extras(tmp_path / "missing.toml") == []
    assert lib.extract_python_extras(write(tmp_path / "bad.toml", "[project not toml\n")) == []
    assert lib.extract_python_extras(write(tmp_path / "odd.toml", 'project = "x"\n')) == []


def test_extract_build_system_pins_the_committed_pyproject_pins_one_exact_setuptools(
    in_repo: Path,
) -> None:
    (row,) = lib.extract_build_system_pins()
    assert re.fullmatch(r"setuptools\|\d+\.\d+(\.\d+)?\|setuptools==\d\S*", row)


def test_extract_build_system_pins_exact_pins_carry_a_version_ranges_do_not(tmp_path: Path) -> None:
    pyproject = write(
        tmp_path / "pyproject.toml",
        '[build-system]\nrequires = ["setuptools>=77.0.0", "wheel", "Some_Pkg==1.2", '
        '"hatchling[extra]==2.0.0", " ", 7, "==1"]\n',
    )
    assert lib.extract_build_system_pins(pyproject) == [
        "setuptools||setuptools>=77.0.0",
        "wheel||wheel",
        "some-pkg|1.2|Some_Pkg==1.2",
        "hatchling||hatchling[extra]==2.0.0",
        "||==1",
    ]
    assert lib.extract_build_system_pins(tmp_path / "missing.toml") == []
    assert lib.extract_build_system_pins(write(tmp_path / "bad.toml", "[[[not toml\n")) == []
    assert lib.extract_build_system_pins(write(tmp_path / "odd.toml", 'build-system = "x"\n')) == []


# ── constants read without importing their module ───────────────────────────


def test_extract_constant_value_reads_the_committed_constants(in_repo: Path) -> None:
    assert re.fullmatch(r"PYTHON_\d+_\d+", lib.extract_constant_value("LAMBDA_PYTHON_RUNTIME"))
    # A plain version string, deliberately not a VER_X_Y enum name.
    assert re.fullmatch(r"\d+\.\d+(\.\d+)?", lib.extract_constant_value("AURORA_POSTGRES_VERSION"))
    assert lib.extract_constant_value("NOT_A_REAL_CONSTANT_XYZ") == ""


def test_extract_constant_value_matches_one_live_exact_name(tmp_path: Path) -> None:
    module = write(
        tmp_path / "m.py",
        '# OLD_KNOB = "stale"\nNEW_KNOB = "fresh"\nFOO_BAR = "decoy"\nFOO = "real"\n',
    )
    assert lib.extract_constant_value("OLD_KNOB", module) == ""
    assert lib.extract_constant_value("NEW_KNOB", module) == "fresh"
    assert lib.extract_constant_value("FOO", module) == "real"
    assert lib.extract_constant_value("FOO", tmp_path / "missing.py") == ""


def test_extract_python_string_constant_reads_the_committed_immutable_images(in_repo: Path) -> None:
    aws_cli = lib.extract_python_string_constant(
        "AWS_CLI_IMAGE", "gco/services/inference_monitor_deployments.py"
    )
    assert re.fullmatch(
        r"public\.ecr\.aws/aws-cli/aws-cli:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", aws_cli
    )
    proxy = lib.extract_python_string_constant(
        "ENDPOINT_TLS_PROXY_IMAGE", "gco/services/inference_monitor_tls.py"
    )
    assert re.fullmatch(
        r"public\.ecr\.aws/docker/library/python:\d+\.\d+\.\d+-slim@sha256:[0-9a-f]{64}", proxy
    )
    # ...in the shape the digest check takes apart.
    repository, tag, digest = lib.split_pinned_image_ref(proxy)  # type: ignore[misc]
    assert repository == "public.ecr.aws/docker/library/python"
    assert re.fullmatch(r"\d+\.\d+\.\d+-slim", tag) and digest.startswith("sha256:")


IMAGE_SOURCE = (
    'IMAGE = (\n    "registry.example/image:1.2.3@"\n'
    '    "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n)\n'
)
IMAGE_VALUE = "registry.example/image:1.2.3@sha256:" + "a" * 64


def test_extract_python_string_constant_folds_literals_without_running_the_module(
    tmp_path: Path,
) -> None:
    # Code after the assignment is never run, and grammar no interpreter
    # accepts elsewhere in the file does not matter.
    assert (
        lib.extract_python_string_constant(
            "IMAGE", write(tmp_path / "a.py", IMAGE_SOURCE + 'raise RuntimeError("no")\n')
        )
        == IMAGE_VALUE
    )
    assert (
        lib.extract_python_string_constant(
            "IMAGE", write(tmp_path / "b.py", IMAGE_SOURCE + "this is not Python ???\n")
        )
        == IMAGE_VALUE
    )


def test_extract_python_string_constant_refuses_what_is_not_a_string_literal(
    tmp_path: Path,
) -> None:
    module = write(
        tmp_path / "m.py",
        "OTHER = 1\nNUMBER = 3\nNAME = OTHER\nCALL = str(3)\n    IMAGE_INDENTED = 'x'\nIMAGE\nLAST = 'y'\n",
    )
    for name in ("NUMBER", "NAME", "CALL", "IMAGE_INDENTED", "IMAGE", "MISSING"):
        assert lib.extract_python_string_constant(name, module) == "", name
    assert lib.extract_python_string_constant("LAST", module) == "y"
    assert lib.extract_python_string_constant("IMAGE", tmp_path / "missing.py") == ""
    assert (
        lib.extract_python_string_constant("IMAGE", write(tmp_path / "open.py", "IMAGE = (\n"))
        == ""
    )
    # Bytes that are not UTF-8 read as no module.
    undecodable = tmp_path / "latin.py"
    undecodable.write_bytes(b'IMAGE = "\xff"\n')
    assert lib.extract_python_string_constant("IMAGE", undecodable) == ""


def test_extract_python_literal_constant_reads_strings_sequences_and_nested_keys(
    tmp_path: Path,
) -> None:
    module = write(
        tmp_path / "pcs.py",
        """from typing import Any
import something_that_does_not_exist
PCS_MOUNT_EFS_SCRIPT = "mount-efs-v1.0.0.sh"
PCS_SUPPORTED_SLURM_VERSIONS: tuple[str, ...] = (
    "25.11",  # introduced v0.0.44
    "26.05",
)
PCS_SIZES: list[str] = ["SMALL", "MEDIUM"]
PCS_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "managed": {"cluster_name": None, "slurm_version": "25.11", "size": "SMALL"},
}
raise RuntimeError("must not execute")
""",
    )
    assert (
        lib.extract_python_literal_constant("PCS_MOUNT_EFS_SCRIPT", module) == "mount-efs-v1.0.0.sh"
    )
    assert (
        lib.extract_python_literal_constant("PCS_SUPPORTED_SLURM_VERSIONS", module) == "25.11,26.05"
    )
    assert lib.extract_python_literal_constant("PCS_SIZES", module) == "SMALL,MEDIUM"
    assert (
        lib.extract_python_literal_constant("PCS_DEFAULTS", module, "managed.slurm_version")
        == "25.11"
    )


def test_extract_python_literal_constant_is_empty_for_anything_else(tmp_path: Path) -> None:
    module = write(
        tmp_path / "m.py",
        'PCS_DEFAULTS: dict[str, object] = {"managed": {"slurm_version": "25.11", "max_nodes": 4}}\n'
        'PORT: int = 6820\nMIXED = ("a", 1)\nALIAS = PORT\nANNOTATED_WITHOUT_VALUE: int\nCALLED = int("3")\n'
        "NESTED: dict[str, list[int]] = {'a': [1]}\nOPEN_ANNOTATION: tuple[\n",
    )
    for name, key in [
        ("PCS_DEFAULTS", "managed.nope"),
        ("PCS_DEFAULTS", "managed.max_nodes"),
        ("PCS_DEFAULTS", "existing.slurm_version"),
        ("PCS_DEFAULTS", ""),
        ("PORT", ""),
        ("MIXED", ""),
        ("ALIAS", ""),
        ("ANNOTATED_WITHOUT_VALUE", ""),
        ("CALLED", ""),
        ("NESTED", "a"),
        ("NOT_THERE", ""),
        ("OPEN_ANNOTATION", ""),
    ]:
        assert lib.extract_python_literal_constant(name, module, key) == "", (name, key)
    assert lib.extract_python_literal_constant("PCS_DEFAULTS", tmp_path / "missing.py") == ""
    assert (
        lib.extract_python_literal_constant(
            "PCS_DEFAULTS", write(tmp_path / "open.py", "PCS_DEFAULTS = {\n")
        )
        == ""
    )
    # An annotation the source ends inside of reads as no value.
    assert lib.extract_python_literal_constant("X", write(tmp_path / "end.py", "X: int")) == ""


def test_literal_reader_failures_read_as_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> object:
        raise RecursionError

    monkeypatch.setattr(lib, "_literal_constant", broken)
    assert lib.extract_python_literal_constant("X", write(tmp_path / "m.py", "X = 'a'\n")) == ""


def test_extract_python_literal_constant_reads_the_committed_pcs_pins(in_repo: Path) -> None:
    supported = lib.extract_python_literal_constant(
        "PCS_SUPPORTED_SLURM_VERSIONS", "gco/pcs_config.py"
    )
    assert re.fullmatch(r"\d+\.\d+(,\d+\.\d+)*", supported)
    default = lib.extract_python_literal_constant(
        "PCS_DEFAULTS", "gco/pcs_config.py", "managed.slurm_version"
    )
    assert re.fullmatch(r"\d+\.\d+", default)
    assert default in supported.split(",")


# ── the aws-cdk-lib enum lookups ────────────────────────────────────────────


def cdk_interpreter(root: Path) -> Path:
    """An interpreter whose aws_cdk exposes runtimes newer than any release."""
    write(root / "site/aws_cdk/__init__.py", "")
    write(
        root / "site/aws_cdk/aws_lambda.py",
        "class Runtime:\n    PYTHON_3_12 = 1\n    PYTHON_3_99 = 2\n    PYTHON_3_99_PREVIEW = 3\n"
        "    NODEJS_22_X = 4\n    NODEJS_99_X = 5\n",
    )
    return write_program(
        root / "python",
        f"import os, sys\nos.environ['PYTHONPATH'] = {str(root / 'site')!r}\n"
        "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n",
    )


def test_the_cdk_enum_lookups_read_the_interpreter_cdk_enum_python_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CDK_ENUM_PYTHON", str(cdk_interpreter(tmp_path / "cdk-latest")))
    assert lib.cdk_importable()
    assert lib.get_latest_lambda_python_runtime() == "PYTHON_3_99"
    assert lib.get_latest_lambda_nodejs_runtime() == "NODEJS_99_X"


def test_the_cdk_enum_lookups_print_nothing_without_aws_cdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The virtualenv exists but its aws-cdk-lib install failed.
    broken = write_program(
        tmp_path / "no-cdk/python",
        "import sys\nsys.stderr.write(\"ModuleNotFoundError: No module named 'aws_cdk'\\n\")\nsys.exit(1)\n",
    )
    monkeypatch.setenv("CDK_ENUM_PYTHON", str(broken))
    assert not lib.cdk_importable()
    assert lib.get_latest_lambda_python_runtime() == ""
    assert lib.get_latest_lambda_nodejs_runtime() == ""
    # The programs themselves exit cleanly with nothing to say when the
    # import fails, as an interpreter without aws_cdk on its path does.
    empty_site = tmp_path / "empty"
    empty_site.mkdir()
    for program in (lib.LATEST_LAMBDA_PYTHON_RUNTIME_PY, lib.LATEST_LAMBDA_NODEJS_RUNTIME_PY):
        result = subprocess.run(
            [sys.executable, "-S", "-c", program],
            capture_output=True,
            text=True,
            check=False,
            cwd=empty_site,
        )
        assert (result.returncode, result.stdout) == (0, "")


def test_cdk_enum_python_defaults_to_python3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CDK_ENUM_PYTHON", raising=False)
    assert lib.cdk_enum_python() == "python3"
    monkeypatch.setenv("CDK_ENUM_PYTHON", "")
    assert lib.cdk_enum_python() == "python3"


# ── endoflife.date lookups and the Ubuntu pins ──────────────────────────────


#: A curl that answers by the URL's last path segment from $FAKE_ANSWERS (a
#: JSON object of suffix -> body), exits 22 for anything it has no answer
#: for, and logs every argv to $TOOL_CALLS.
URL_CURL = r"""
import json, os, sys
with open(os.environ["TOOL_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv) + "\n")
answers = json.loads(os.environ.get("FAKE_ANSWERS", "{}"))
url = sys.argv[-1]
for suffix, body in answers.items():
    if url.endswith(suffix):
        sys.stdout.write(body)
        sys.exit(0)
sys.exit(22)
"""


@pytest.fixture
def url_curl(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_program(bin_dir / "curl", URL_CURL)
    calls = bin_dir.parent / "curl.calls"
    calls.touch()
    monkeypatch.setenv("TOOL_CALLS", str(calls))
    return calls


def answer(monkeypatch: pytest.MonkeyPatch, **bodies: object) -> None:
    monkeypatch.setenv(
        "FAKE_ANSWERS",
        json.dumps(
            {
                key.replace("__", "."): value if isinstance(value, str) else json.dumps(value)
                for key, value in bodies.items()
            }
        ),
    )


def test_get_latest_endoflife_cycle_picks_the_newest_shipped_supported_cycle(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(
        monkeypatch,
        python__json=[
            {"cycle": "3.15", "releaseDate": "2999-10-01", "eol": False},
            {"cycle": "3.14", "releaseDate": "2025-10-07", "eol": "2030-10-31"},
            {"cycle": "3.13", "releaseDate": "2024-10-07", "eol": "2029-10-31"},
            {"cycle": "3.8", "releaseDate": "2019-10-14", "eol": "2024-10-07"},
            {"cycle": "nightly", "releaseDate": "2025-01-01", "eol": False},
            {"cycle": "3.x", "releaseDate": "2025-01-01", "eol": False},
        ],
    )
    assert lib.get_latest_endoflife_cycle("python") == "3.14"
    assert logged(url_curl) == [
        [
            "-fsSL",
            "--max-time",
            "15",
            *lib.SCAN_CURL_RETRY,
            "https://endoflife.date/api/python.json",
        ]
    ]


def test_get_latest_endoflife_cycle_is_empty_on_failure_or_a_schema_change(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert lib.get_latest_endoflife_cycle("python") == ""
    for body in ("not json", [{"releaseDate": "2025-01-01"}], {"cycle": "3.14"}, ["row"], []):
        answer(monkeypatch, python__json=body)
        assert lib.get_latest_endoflife_cycle("python") == "", body


def test_the_python_lookup_queries_its_own_product(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another product's answer is on offer too; only python.json may be read.
    answer(
        monkeypatch,
        python__json=[{"cycle": "3.14", "releaseDate": "2025-10-07", "eol": False}],
        ubuntu__json=[{"cycle": "26.04", "releaseDate": "2026-04-23", "eol": False}],
    )
    assert lib.get_latest_python_release() == "3.14"
    assert [call[-1] for call in logged(url_curl)] == ["https://endoflife.date/api/python.json"]


def test_ubuntu_variant_release() -> None:
    assert lib.ubuntu_variant_release("26.05.5-ubuntu24.04") == "24.04"
    assert lib.ubuntu_variant_release("26.05-ubuntu26.04") == "26.04"
    for tag in ("26.05.5-rockylinux9", "26.05.5", "26.05.5-ubuntu24.5", "ubuntu24.04", ""):
        assert lib.ubuntu_variant_release(tag) == "", tag


def test_the_committed_slurm_image_tag_is_an_ubuntu_lts_variant(in_repo: Path) -> None:
    tag = lib.extract_python_string_constant("SLURM_IMAGE_TAG", "gco/slurm_config.py")
    assert re.fullmatch(r"\d{2}\.04", lib.ubuntu_variant_release(tag))


def test_get_latest_ubuntu_lts_takes_the_newest_lts_past_its_first_point_release(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 28.04 still waits for 28.04.1; 27.10 is interim; 20.04 is end of life;
    # 30.04 is not out; devel and x.04 have no numeric cycle.
    answer(
        monkeypatch,
        ubuntu__json=[
            {
                "cycle": "30.04",
                "lts": True,
                "latest": "30.04.1",
                "releaseDate": "2999-04-23",
                "eol": False,
            },
            {
                "cycle": "28.04",
                "lts": True,
                "latest": "28.04",
                "releaseDate": "2026-01-01",
                "eol": False,
            },
            {
                "cycle": "27.10",
                "lts": False,
                "latest": "27.10.1",
                "releaseDate": "2026-01-01",
                "eol": False,
            },
            {
                "cycle": "26.04",
                "lts": True,
                "latest": "26.04.1",
                "releaseDate": "2026-04-23",
                "eol": "2031-05-29",
            },
            {
                "cycle": "24.04",
                "lts": True,
                "latest": "24.04.5",
                "releaseDate": "2024-04-25",
                "eol": "2029-05-31",
            },
            {
                "cycle": "20.04",
                "lts": True,
                "latest": "20.04.6",
                "releaseDate": "2020-04-23",
                "eol": "2025-05-31",
            },
            {
                "cycle": "devel",
                "lts": True,
                "latest": "devel.1",
                "releaseDate": "2020-01-01",
                "eol": False,
            },
            {
                "cycle": "x.04",
                "lts": True,
                "latest": "x.04.1",
                "releaseDate": "2020-01-01",
                "eol": False,
            },
        ],
    )
    assert lib.get_latest_ubuntu_lts() == "26.04"
    assert logged(url_curl)[-1][-1] == "https://endoflife.date/api/ubuntu.json"
    # With every LTS still on its first release there is nothing to adopt.
    answer(
        monkeypatch,
        ubuntu__json=[
            {
                "cycle": "26.04",
                "lts": True,
                "latest": "26.04",
                "releaseDate": "2026-04-23",
                "eol": False,
            }
        ],
    )
    assert lib.get_latest_ubuntu_lts() == ""


def test_get_latest_ubuntu_lts_is_empty_on_failure_or_a_schema_change(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert lib.get_latest_ubuntu_lts() == ""
    for body in ("not json", [{"cycle": "26.04", "releaseDate": "2026-04-23"}], ["row"]):
        answer(monkeypatch, ubuntu__json=body)
        assert lib.get_latest_ubuntu_lts() == "", body


# ── the GitHub API client ───────────────────────────────────────────────────

#: curl for api.github.com: honours the -D header dump the client reads its
#: status from, logs "<bearer or anonymous> <url>" to $FAKE_GITHUB_CALLS and
#: answers by $FAKE_GITHUB_MODE ($FAKE_GITHUB_MODE_ANON for anonymous calls).
#: An "ok" body is $FAKE_GITHUB_BODY when set.
GITHUB_CURL = r"""
import os, sys
args = sys.argv[1:]
dump = bearer = url = ""
index = 0
while index < len(args):
    arg = args[index]
    if arg == "-D":
        dump = args[index + 1]; index += 2
    elif arg == "-H":
        if args[index + 1].startswith("Authorization: Bearer "):
            bearer = args[index + 1].removeprefix("Authorization: Bearer ")
        index += 2
    elif arg in ("--max-time", "--retry", "--retry-max-time"):
        index += 2
    elif arg.startswith("-"):
        index += 1
    else:
        url = arg; index += 1
with open(os.environ["FAKE_GITHUB_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(f"{bearer or 'anonymous'} {url}\n")
mode = os.environ.get("FAKE_GITHUB_MODE", "ok")
if not bearer and os.environ.get("FAKE_GITHUB_MODE_ANON"):
    mode = os.environ["FAKE_GITHUB_MODE_ANON"]
answers = {
    "ok": ("200", "x-ratelimit-remaining: 4999", os.environ.get("FAKE_GITHUB_BODY", '{"tag_name": "v9.9.9"}')),
    "ratelimit": ("403", "x-ratelimit-remaining: 0", '{"message": "API rate limit exceeded."}'),
    "secondary429": ("429", "X-RateLimit-Remaining: 40", '{"message": "secondary rate limit"}'),
    "secondary403": ("403", "Retry-After: 60", '{"message": "secondary rate limit"}'),
    "forbidden": ("403", "x-ratelimit-remaining: 57", '{"message": "Resource not accessible by integration"}'),
    "unauthorized": ("401", "x-ratelimit-remaining: 57", '{"message": "Bad credentials"}'),
    "notfound": ("404", "x-ratelimit-remaining: 30", '{"message": "Not Found"}'),
    "nostatus": ("", "x-ratelimit-remaining: 30", ""),
}
if mode == "down":
    sys.exit(6)
with open(dump, "w", encoding="utf-8", newline="") as handle:
    if mode == "redirect":
        handle.write("HTTP/2 301 \r\nlocation: https://api.github.com/elsewhere\r\n\r\n")
        handle.write("HTTP/2 200 \r\nX-RateLimit-Remaining: 12\r\n\r\n")
        sys.stdout.write('{"tag_name": "v1.2.3"}')
        sys.exit(0)
    code, header, body = answers[mode]
    handle.write(f"HTTP/2 {code} \r\n{header}\r\n\r\n" if code else f"{header}\r\n\r\n")
sys.stdout.write(body)
"""


@pytest.fixture
def github(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_program(bin_dir / "curl", GITHUB_CURL)
    calls = bin_dir.parent / "github.calls"
    calls.touch()
    monkeypatch.setenv("FAKE_GITHUB_CALLS", str(calls))
    return calls


RELEASE_URL = "https://api.github.com/repos/helm/helm/releases/latest"


def github_mode(monkeypatch: pytest.MonkeyPatch, mode: str, anonymous: str = "") -> None:
    monkeypatch.setenv("FAKE_GITHUB_MODE", mode)
    if anonymous:
        monkeypatch.setenv("FAKE_GITHUB_MODE_ANON", anonymous)
    else:
        monkeypatch.delenv("FAKE_GITHUB_MODE_ANON", raising=False)


def test_github_api_get_refuses_an_empty_url_without_a_request(github: Path) -> None:
    assert lib.github_api_get("") is None
    assert github.read_text(encoding="utf-8") == ""


def test_github_api_get_returns_a_200_body_anonymously_and_records_no_failure(github: Path) -> None:
    assert lib.github_api_get(RELEASE_URL) == '{"tag_name": "v9.9.9"}'
    assert github.read_text(encoding="utf-8").splitlines() == [f"anonymous {RELEASE_URL}"]
    assert lib.github_api_failure_hint() == ""


def test_github_api_get_takes_the_final_hop_of_a_redirect_chain(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github_mode(monkeypatch, "redirect")
    assert lib.github_api_get(RELEASE_URL) == '{"tag_name": "v1.2.3"}'


def test_github_api_get_sends_github_token_then_gh_token_as_a_bearer(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_primary")
    monkeypatch.setenv("GH_TOKEN", "gho_secondary")
    assert lib.github_api_get(RELEASE_URL) is not None
    monkeypatch.delenv("GITHUB_TOKEN")
    assert (
        lib.github_api_get("https://api.github.com/repos/helm/helm/tags?per_page=100") is not None
    )
    assert github.read_text(encoding="utf-8").splitlines() == [
        f"ghs_primary {RELEASE_URL}",
        "gho_secondary https://api.github.com/repos/helm/helm/tags?per_page=100",
    ]


def test_github_api_get_reports_an_exhausted_anonymous_bucket_with_the_remedy_once(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github_mode(monkeypatch, "ratelimit")
    assert lib.github_api_get(RELEASE_URL) is None
    assert lib.github_api_failure_hint() == (
        " (GitHub API: rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN)"
    )
    # The hint is consumed: a later, unrelated reason cannot inherit it.
    assert lib.github_api_failure_hint() == ""


@pytest.mark.parametrize("mode", ["secondary429", "secondary403"])
def test_github_api_get_treats_secondary_limits_as_rate_limits(
    github: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    github_mode(monkeypatch, mode)
    assert lib.github_api_get(RELEASE_URL) is None
    assert "rate limit exceeded on the anonymous 60 req/h bucket" in lib.github_api_failure_hint()


def test_github_api_get_names_an_exhausted_token_bucket_without_a_retry(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_token")
    github_mode(monkeypatch, "ratelimit")
    assert lib.github_api_get(RELEASE_URL) is None
    assert (
        lib.github_api_failure_hint()
        == " (GitHub API: rate limit exceeded for the authenticated token)"
    )
    assert len(github.read_text(encoding="utf-8").splitlines()) == 1


def test_github_api_get_does_not_retry_an_anonymous_403_with_quota_left(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github_mode(monkeypatch, "forbidden")
    assert lib.github_api_get(RELEASE_URL) is None
    assert lib.github_api_failure_hint() == " (GitHub API: HTTP 403)"
    assert len(github.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize("refusal", ["forbidden", "unauthorized"])
def test_github_api_get_falls_back_to_an_anonymous_read_when_the_token_is_refused(
    github: Path, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    # An organisation that blocks the GitHub Actions app refuses the
    # workflow token on its public repositories; an anonymous read works.
    url = "https://api.github.com/repos/aquasecurity/trivy/releases/latest"
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_blocked")
    github_mode(monkeypatch, refusal, anonymous="ok")
    assert lib.github_api_get(url) == '{"tag_name": "v9.9.9"}'
    assert github.read_text(encoding="utf-8").splitlines() == [
        f"ghs_blocked {url}",
        f"anonymous {url}",
    ]
    assert lib.github_api_failure_hint() == ""


def test_github_api_get_reports_both_outcomes_of_a_failed_anonymous_retry(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_blocked")
    github_mode(monkeypatch, "forbidden", anonymous="ratelimit")
    assert lib.github_api_get(RELEASE_URL) is None
    assert lib.github_api_failure_hint() == (
        " (GitHub API: HTTP 403, token refused, then anonymous retry: "
        "rate limit exceeded on the anonymous 60 req/h bucket, set GITHUB_TOKEN)"
    )
    github_mode(monkeypatch, "forbidden", anonymous="notfound")
    assert lib.github_api_get(RELEASE_URL) is None
    assert (
        lib.github_api_failure_hint()
        == " (GitHub API: HTTP 403, token refused, then anonymous retry: HTTP 404)"
    )


def test_github_api_get_names_other_statuses_and_transport_errors(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for mode, hint in [
        ("notfound", " (GitHub API: HTTP 404)"),
        ("down", " (GitHub API: transport error)"),
        ("nostatus", " (GitHub API: HTTP 000)"),
    ]:
        github_mode(monkeypatch, mode)
        assert lib.github_api_get(RELEASE_URL) is None
        assert lib.github_api_failure_hint() == hint, mode


def test_github_api_get_success_clears_an_earlier_failure(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github_mode(monkeypatch, "down")
    assert lib.github_api_get(RELEASE_URL) is None
    github_mode(monkeypatch, "ok")
    assert lib.github_api_get(RELEASE_URL) is not None
    assert lib.github_api_failure_hint() == ""


def test_the_github_request_carries_the_api_headers_and_retry_flags(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(bin_dir, monkeypatch, "curl", stdout="{}")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_token")
    assert lib.github_api_get(RELEASE_URL) is None  # no header dump: HTTP 000
    (argv,) = logged(calls)
    dump = argv[argv.index("-D") + 1]
    assert argv == [
        "-sSL", "--max-time", "15", *lib.SCAN_CURL_RETRY, "-D", dump,
        "-H", "Accept: application/vnd.github+json",
        "-H", "X-GitHub-Api-Version: 2022-11-28",
        "-H", "Authorization: Bearer ghs_token",
        RELEASE_URL,
    ]  # fmt: skip
    # The header dump is a temporary file the request removes again.
    assert not Path(dump).exists()


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://gitlab.com/owner/repo",
        "https://codeberg.org/owner/repo",
        "https://github.com/owner/repo/tree/main",
        "https://github.com/owner",
    ],
)
def test_get_latest_precommit_hook_release_refuses_what_is_not_a_github_repository(
    github: Path, url: str
) -> None:
    assert lib.get_latest_precommit_hook_release(url) == ""
    assert github.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(
    ("url", "tags", "expected"),
    [
        # Non-semver and prerelease tags are dropped; 1.4.0 is the highest.
        (
            "https://github.com/owner/repo/",
            ["v1.2.3", "v1.3.0-rc1", "1.4.0", "release-2024", "v1.2.4"],
            "1.4.0",
        ),
        ("https://github.com/owner/repo.git", ["v0.22.1"], "v0.22.1"),
        ("https://github.com/owner/repo", [], ""),
        ("https://github.com/owner/repo", ["release-2024-09-01", "release-2024-10-01"], ""),
        # Numbers compare as numbers: 1.10 is newer than 1.9.
        ("https://github.com/owner/repo", ["v1.9", "v1.10", "v1.2.0"], "v1.10"),
    ],
)
def test_get_latest_precommit_hook_release_picks_the_newest_semver_tag(
    github: Path, monkeypatch: pytest.MonkeyPatch, url: str, tags: list[str], expected: str
) -> None:
    monkeypatch.setenv("FAKE_GITHUB_BODY", json.dumps([{"name": tag} for tag in tags]))
    assert lib.get_latest_precommit_hook_release(url) == expected
    assert github.read_text(encoding="utf-8").splitlines() == [
        "anonymous https://api.github.com/repos/owner/repo/tags?per_page=100"
    ]


def test_get_latest_precommit_hook_release_is_empty_for_a_failed_or_odd_answer(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for body in ("not json", '{"name": "v1.0.0"}', '["v1.0.0"]', "null"):
        monkeypatch.setenv("FAKE_GITHUB_BODY", body)
        assert lib.get_latest_precommit_hook_release("https://github.com/owner/repo") == "", body
    github_mode(monkeypatch, "notfound")
    assert lib.get_latest_precommit_hook_release("https://github.com/owner/repo") == ""


@pytest.mark.parametrize("owner_repo", ["", "not-a-repo", "owner/repo/extra"])
def test_get_latest_github_release_tag_refuses_anything_but_owner_repo(
    github: Path, owner_repo: str
) -> None:
    assert lib.get_latest_github_release_tag(owner_repo) == ""
    assert github.read_text(encoding="utf-8") == ""


def test_get_latest_github_release_tag_reads_the_tag_name(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_GITHUB_BODY", '{"tag_name": "v0.71.0", "name": "Trivy v0.71.0"}')
    assert lib.get_latest_github_release_tag("aquasecurity/trivy") == "v0.71.0"
    assert github.read_text(encoding="utf-8").splitlines() == [
        "anonymous https://api.github.com/repos/aquasecurity/trivy/releases/latest"
    ]
    github_mode(monkeypatch, "notfound")
    assert lib.get_latest_github_release_tag("aquasecurity/trivy") == ""


# ── default images and Bedrock models ───────────────────────────────────────


def test_extract_default_images_reads_every_committed_pin(in_repo: Path) -> None:
    images = lib.extract_default_images()
    data = json.loads((in_repo / "gco/stacks/default_images.json").read_text(encoding="utf-8"))
    assert len(images) == len(data["images"])
    assert all(re.fullmatch(r"[^\s:]+:[^\s:]+", image) for image in images)
    assert any(image.startswith("vllm/vllm-openai:") for image in images)


def test_extract_default_images_on_fixtures(tmp_path: Path) -> None:
    pins = tmp_path / "default_images.json"
    pins.write_text(
        '{"_comment": "ignored", "images": {\n'
        '  "vllm": {"repository": "vllm/vllm-openai", "tag": "v9.9.9", "description": "d"},\n'
        '  "triton": {"repository": "nvcr.io/nvidia/tritonserver", "tag": "99.01-py3"},\n'
        '  "b": {"repository": "x"}, "c": {"repository": "y", "tag": 1}, "d": null}}\n',
        encoding="utf-8",
    )
    assert lib.extract_default_images(pins) == [
        "vllm/vllm-openai:v9.9.9",
        "nvcr.io/nvidia/tritonserver:99.01-py3",
    ]
    # A list of images reads like an object's values.
    pins.write_text('{"images": [{"repository": "busybox", "tag": "1.0.0"}]}', encoding="utf-8")
    assert lib.extract_default_images(pins) == ["busybox:1.0.0"]
    for text in (
        "not json",
        "{}",
        '{"images": null}',
        '{"images": {}}',
        '{"images": {"a": "busybox:1.0.0"}}',
        '"x"',
    ):
        pins.write_text(text + "\n", encoding="utf-8")
        assert lib.extract_default_images(pins) == [], text
    assert lib.extract_default_images(tmp_path / "absent.json") == []


@pytest.mark.parametrize(
    ("leaf", "block"),
    [
        ("mission_default_model_id", "bedrock"),
        ("capacity_advisor_default_model_id", "bedrock"),
        ("claude_code_default_model_id", "bedrock"),
        ("codex_default_model_id", "bedrock"),
        ("embedding_model_id", "bedrock"),
        ("embedding_model_id", "vector_store"),
    ],
)
def test_extract_default_bedrock_model_reads_each_committed_leaf(
    in_repo: Path, leaf: str, block: str
) -> None:
    expected = json.loads((in_repo / "cdk.json").read_text(encoding="utf-8"))["context"][block][
        leaf
    ]
    assert expected
    assert lib.extract_default_bedrock_model("cdk.json", leaf, block) == expected


def test_extract_default_bedrock_model_defaults_and_failures(in_repo: Path, tmp_path: Path) -> None:
    # A system-defined inference profile id: geography.provider.model.
    assert lib.extract_default_bedrock_model().count(".") >= 2
    # The retired pre-v6 single advisory key is not resurrected.
    assert lib.extract_default_bedrock_model("cdk.json", "default_model_id") == ""
    cdk = tmp_path / "cdk.json"
    cdk.write_text(
        '{"context":{"bedrock":{"mission_default_model_id":"us.amazon.nova-pro-v1:0",'
        '"claude_code_default_model_id":" us.anthropic.claude-sonnet-4-6 ","embedding_model_id":"from-bedrock",'
        '"blank":"  ","number":3},"vector_store":{"embedding_model_id":"from-vector-store"}}}',
        encoding="utf-8",
    )
    assert lib.extract_default_bedrock_model(cdk) == "us.amazon.nova-pro-v1:0"
    assert (
        lib.extract_default_bedrock_model(cdk, "claude_code_default_model_id")
        == "us.anthropic.claude-sonnet-4-6"
    )
    assert lib.extract_default_bedrock_model(cdk, "embedding_model_id") == "from-bedrock"
    assert (
        lib.extract_default_bedrock_model(cdk, "embedding_model_id", "vector_store")
        == "from-vector-store"
    )
    for leaf in ("absent", "blank", "number"):
        assert lib.extract_default_bedrock_model(cdk, leaf) == "", leaf
    assert lib.extract_default_bedrock_model(cdk, "embedding_model_id", "absent_block") == ""
    for text in ('{"context":{}}', "{not-json", '{"context": []}'):
        cdk.write_text(text, encoding="utf-8")
        assert lib.extract_default_bedrock_model(cdk) == "", text
    assert lib.extract_default_bedrock_model(tmp_path / "missing.json") == ""


@pytest.mark.parametrize(
    ("model_id", "family"),
    [
        ("us.amazon.nova-pro-v1:0", "us.amazon.nova-pro"),
        # The generation folds so later Nova Lite generations share a family.
        ("global.amazon.nova-2-lite-v1:0", "global.amazon.nova-lite"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "us.anthropic.claude-sonnet"),
        ("global.openai.gpt-5.6-sol", "global.openai.gpt-sol"),
        ("global.openai.gpt-5.7-sol", "global.openai.gpt-sol"),
        ("global.anthropic.claude-opus-5", "global.anthropic.claude-opus"),
        # A -vMAJOR revision without a minor is stripped too.
        ("global.anthropic.claude-opus-4-6-v1", "global.anthropic.claude-opus"),
        ("global.anthropic.claude-opus-4-5-20251101-v1:0", "global.anthropic.claude-opus"),
        ("global.anthropic.claude-opus-4-7", "global.anthropic.claude-opus"),
        # Moonshot's letter-prefixed generation folds after a name word.
        ("global.moonshotai.kimi-k2.5", "global.moonshotai.kimi"),
        ("global.moonshotai.kimi-k3", "global.moonshotai.kimi"),
        ("global.moonshotai.kimi-k3.1", "global.moonshotai.kimi"),
        ("global.moonshotai.kimi-k3.5-v1:0", "global.moonshotai.kimi"),
        # A tier spelled into the id is a family of its own.
        ("global.moonshotai.kimi-k3.1-pro-highspeed", "global.moonshotai.kimi-pro-highspeed"),
        # A leading letter+digit token is the model name, not a marker.
        ("us.deepseek.r1-v1:0", "us.deepseek.r1"),
        ("deepseek.v3-v1:0", "deepseek.v3"),
        ("writer.palmyra-x5-v1:0", "writer.palmyra"),
        # Ids with fewer parts: no provider leaves the joining dot in place.
        ("bare-1", ".bare"),
        ("x.1-2", "x"),
        ("a..b", "a.b"),
    ],
)
def test_bedrock_model_family(model_id: str, family: str) -> None:
    assert lib.bedrock_model_family(model_id) == family


def test_bedrock_model_family_keeps_tiers_apart() -> None:
    assert lib.bedrock_model_family("us.amazon.nova-pro-v1:0") != lib.bedrock_model_family(
        "us.amazon.nova-lite-v1:0"
    )
    assert lib.bedrock_model_family("global.anthropic.claude-opus-5") != lib.bedrock_model_family(
        "global.anthropic.claude-sonnet-4-6"
    )


@pytest.mark.parametrize(
    ("current", "candidate", "expected"),
    [
        ("us.amazon.nova-pro-v1:0", "us.amazon.nova-pro-v2:0", "newer"),
        ("us.amazon.nova-pro-v1:0", "us.amazon.nova-pro-v1:0", "same"),
        (
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "us.anthropic.claude-sonnet-4-6-20251101-v1:0",
            "newer",
        ),
        (
            "us.anthropic.claude-sonnet-4-6-20251101-v1:0",
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "older",
        ),
        ("us.amazon.nova-pro-v1:0", "us.amazon.nova-2-pro-v1:0", "newer"),
        ("global.anthropic.claude-opus-4-8", "global.anthropic.claude-opus-5", "newer"),
        ("global.openai.gpt-5.6-sol", "global.openai.gpt-5.7-sol", "newer"),
        ("global.moonshotai.kimi-k3", "global.moonshotai.kimi-k4", "newer"),
        ("global.moonshotai.kimi-k3", "global.moonshotai.kimi-k2.5", "older"),
        ("global.moonshotai.kimi-k3", "global.moonshotai.kimi-k3", "same"),
        ("global.moonshotai.kimi-k3", "global.moonshotai.kimi-k3.1", "newer"),
        (
            "global.anthropic.claude-opus-5",
            "global.anthropic.claude-opus-4-5-20251101-v1:0",
            "older",
        ),
        ("global.anthropic.claude-opus-5", "global.anthropic.claude-opus-5", "same"),
    ],
)
def test_compare_bedrock_model(current: str, candidate: str, expected: str) -> None:
    assert lib.compare_bedrock_model(current, candidate) == expected


def profiles(*entries: tuple[str, str]) -> str:
    return json.dumps(
        {
            "inferenceProfileSummaries": [
                {"inferenceProfileId": pid, "status": status} for pid, status in entries
            ]
        }
    )


@pytest.mark.parametrize(
    ("current", "listing", "expected"),
    [
        (
            "us.amazon.nova-pro-v1:0",
            profiles(
                ("us.amazon.nova-pro-v1:0", "ACTIVE"),
                ("us.amazon.nova-pro-v2:0", "ACTIVE"),
                ("us.amazon.nova-lite-v1:0", "ACTIVE"),
                ("us.anthropic.claude-sonnet-9-9-20990101-v1:0", "ACTIVE"),
                ("us.amazon.nova-pro-v9:0", "LEGACY"),
            ),
            "us.amazon.nova-pro-v2:0",
        ),
        (
            "global.amazon.nova-2-lite-v1:0",
            profiles(
                ("global.amazon.nova-2-lite-v1:0", "ACTIVE"),
                ("global.amazon.nova-3-lite-v1:0", "ACTIVE"),
                ("global.amazon.nova-9-lite-v1:0", "LEGACY"),
                ("us.amazon.nova-8-lite-v1:0", "ACTIVE"),
                ("global.amazon.nova-9-pro-v1:0", "ACTIVE"),
            ),
            "global.amazon.nova-3-lite-v1:0",
        ),
        (
            "global.openai.gpt-5.6-sol",
            profiles(
                ("global.openai.gpt-5.6-sol", "ACTIVE"),
                ("global.openai.gpt-5.7-sol", "ACTIVE"),
                ("global.openai.gpt-9.9-terra", "ACTIVE"),
                ("us.openai.gpt-9.9-sol", "ACTIVE"),
                ("global.openai.gpt-8.0-sol", "LEGACY"),
            ),
            "global.openai.gpt-5.7-sol",
        ),
        (
            "global.anthropic.claude-opus-5",
            profiles(
                ("global.anthropic.claude-opus-4-5-20251101-v1:0", "ACTIVE"),
                ("global.anthropic.claude-opus-4-6-v1", "ACTIVE"),
                ("global.anthropic.claude-opus-4-7", "ACTIVE"),
                ("global.anthropic.claude-opus-6", "ACTIVE"),
                ("global.anthropic.claude-opus-9", "LEGACY"),
                ("us.anthropic.claude-opus-8", "ACTIVE"),
                ("global.anthropic.claude-sonnet-9", "ACTIVE"),
            ),
            "global.anthropic.claude-opus-6",
        ),
        (
            "global.anthropic.claude-opus-5",
            profiles(
                ("global.anthropic.claude-opus-4-6-v1", "ACTIVE"),
                ("global.anthropic.claude-opus-5", "ACTIVE"),
            ),
            "global.anthropic.claude-opus-5",
        ),
        (
            "global.moonshotai.kimi-k3",
            profiles(
                ("global.moonshotai.kimi-k2.5", "ACTIVE"),
                ("global.moonshotai.kimi-k3", "ACTIVE"),
                ("global.moonshotai.kimi-k4", "ACTIVE"),
                ("global.moonshotai.kimi-k9", "LEGACY"),
                ("us.moonshotai.kimi-k9", "ACTIVE"),
                ("us.deepseek.r1-v1:0", "ACTIVE"),
            ),
            "global.moonshotai.kimi-k4",
        ),
        (
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            profiles(
                ("us.amazon.nova-pro-v1:0", "ACTIVE"),
                ("us.anthropic.claude-sonnet-9-9-20990101-v1:0", "ACTIVE"),
            ),
            "us.anthropic.claude-sonnet-9-9-20990101-v1:0",
        ),
        # No status counts as ACTIVE; an id without a number cannot be ranked.
        (
            "us.amazon.nova-pro-v1:0",
            '{"inferenceProfileSummaries": [{"inferenceProfileId": "us.amazon.nova-pro-v3:0"},'
            ' {"inferenceProfileId": "us.amazon.nova-pro"}, {"status": "ACTIVE"}]}',
            "us.amazon.nova-pro-v3:0",
        ),
        ("us.amazon.nova-pro-v1:0", '{"inferenceProfileSummaries": []}', ""),
        ("us.amazon.nova-pro-v1:0", '{"inferenceProfileSummaries": ["row"]}', ""),
        ("us.amazon.nova-pro-v1:0", "not json", ""),
    ],
)
def test_get_latest_bedrock_model(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch, current: str, listing: str, expected: str
) -> None:
    calls = scripted(bin_dir, monkeypatch, "aws", stdout=listing)
    assert lib.get_latest_bedrock_model(current, "us-east-1") == expected
    assert logged(calls) == [
        [
            "bedrock",
            "list-inference-profiles",
            "--type-equals",
            "SYSTEM_DEFINED",
            "--region",
            "us-east-1",
            "--output",
            "json",
        ]
    ]


def test_get_latest_bedrock_model_is_empty_for_a_failed_call_or_no_input(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(bin_dir, monkeypatch, "aws", status=1)
    assert lib.get_latest_bedrock_model("us.amazon.nova-pro-v1:0") == ""
    # Nothing to rank: no call is made.
    assert lib.get_latest_bedrock_model("") == ""
    assert lib.get_latest_bedrock_model("no-digits-here") == ""
    assert len(logged(calls)) == 1


def embedding_models(*entries: dict[str, object]) -> str:
    return json.dumps({"modelSummaries": list(entries)})


def test_get_latest_bedrock_embedding_model(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    active = {"status": "ACTIVE"}
    listing = embedding_models(
        {"modelId": "amazon.titan-embed-text-v1", "modelLifecycle": active},
        {"modelId": "amazon.titan-embed-text-v2:0", "modelLifecycle": active},
        {"modelId": "amazon.titan-embed-text-v3:0", "modelLifecycle": active},
        {"modelId": "amazon.titan-embed-image-v9:0", "modelLifecycle": active},
        {"modelId": "cohere.embed-english-v9", "modelLifecycle": active},
        {"modelId": "amazon.titan-embed-text-v9:0", "modelLifecycle": {"status": "LEGACY"}},
    )
    calls = scripted(bin_dir, monkeypatch, "aws", stdout=listing)
    assert (
        lib.get_latest_bedrock_embedding_model("amazon.titan-embed-text-v2:0", "us-east-1")
        == "amazon.titan-embed-text-v3:0"
    )
    assert logged(calls) == [
        [
            "bedrock",
            "list-foundation-models",
            "--by-output-modality",
            "EMBEDDING",
            "--region",
            "us-east-1",
            "--output",
            "json",
        ]
    ]
    for listing, expected in [
        (embedding_models({"modelId": "amazon.titan-embed-text-v1", "modelLifecycle": active},
                          {"modelId": "amazon.titan-embed-text-v2:0", "modelLifecycle": active}), "amazon.titan-embed-text-v2:0"),
        # A model without a lifecycle counts as ACTIVE.
        (embedding_models({"modelId": "amazon.titan-embed-text-v2:0"}, {"modelId": "amazon.titan-embed-text-v4:0"}),
         "amazon.titan-embed-text-v4:0"),
        (embedding_models({"modelLifecycle": active}), ""),
        ('{"modelSummaries": ["row"]}', ""),
    ]:  # fmt: skip
        monkeypatch.setenv("TOOL_STDOUT", listing)
        assert lib.get_latest_bedrock_embedding_model("amazon.titan-embed-text-v2:0") == expected
    monkeypatch.setenv("TOOL_STATUS", "1")
    monkeypatch.setenv("TOOL_STDOUT", "")
    assert lib.get_latest_bedrock_embedding_model("amazon.titan-embed-text-v2:0") == ""
    assert lib.get_latest_bedrock_embedding_model("") == ""


def test_the_bedrock_profile_scopes_are_the_geographies_gco_bedrock_lists() -> None:
    from gco.bedrock import INFERENCE_PROFILE_GEOGRAPHIES

    assert lib.BEDROCK_PROFILE_SCOPES == INFERENCE_PROFILE_GEOGRAPHIES


@pytest.mark.parametrize(
    ("model_id", "base"),
    [
        ("global.anthropic.claude-opus-5-6", "anthropic.claude-opus-5-6"),
        (
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "anthropic.claude-sonnet-4-5-20250929-v1:0",
        ),
        (
            "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "anthropic.claude-sonnet-4-5-20250929-v1:0",
        ),
        ("global.openai.gpt-6.2-sol", "openai.gpt-6.2-sol"),
        ("amazon.titan-embed-text-v2:0", "amazon.titan-embed-text-v2:0"),
        # A foundation model id with a dotted version has no scope to drop.
        ("openai.gpt-6.2-sol", "openai.gpt-6.2-sol"),
        ("no-dots", "no-dots"),
    ],
)
def test_bedrock_base_model_id(model_id: str, base: str) -> None:
    assert lib.bedrock_base_model_id(model_id) == base


def lifecycle_answer(**lifecycle: object) -> str:
    """A GetFoundationModel answer, as the AWS CLI prints it, with ``lifecycle`` as its modelLifecycle."""
    return json.dumps({"modelDetails": {"modelId": "m", "modelLifecycle": lifecycle}})


def test_get_bedrock_model_lifecycle_reads_the_status_and_the_dates_bedrock_gives(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = lifecycle_answer(
        status="LEGACY",
        startOfLifeTime="2025-08-05T00:00:00Z",
        legacyTime="2026-07-08T08:00:00Z",
        publicExtendedAccessTime=None,
        endOfLifeTime="2027-01-08T08:00:00+00:00",
    )
    calls = scripted(bin_dir, monkeypatch, "aws", stdout=legacy)
    assert lib.get_bedrock_model_lifecycle(
        "global.anthropic.claude-opus-4-1-20250805-v1:0", "us-east-1"
    ) == lib.ModelLifecycle("LEGACY", "2026-07-08", "", "2027-01-08")
    # The inference profile is read as the foundation model it routes to.
    assert logged(calls) == [
        [
            "bedrock",
            "get-foundation-model",
            "--model-identifier",
            "anthropic.claude-opus-4-1-20250805-v1:0",
            "--region",
            "us-east-1",
            "--output",
            "json",
        ]
    ]
    for stdout, expected in [
        # An AWS CLI older than the time fields prints the status alone.
        (lifecycle_answer(status="ACTIVE"), lib.ModelLifecycle("ACTIVE")),
        (lifecycle_answer(status="LEGACY", legacyTime=1783497600), lib.ModelLifecycle("LEGACY")),
        (lifecycle_answer(state="ACTIVE"), None),
        (lifecycle_answer(status=None), None),
        (lifecycle_answer(status=""), None),
        (json.dumps({"modelDetails": {"modelLifecycle": "ACTIVE"}}), None),
        (json.dumps({"modelDetails": {}}), None),
        ("[]", None),
        ("not json", None),
    ]:
        monkeypatch.setenv("TOOL_STDOUT", stdout)
        assert lib.get_bedrock_model_lifecycle("amazon.titan-embed-text-v2:0") == expected, stdout


def test_a_model_bedrock_retired_reads_as_end_of_life_and_any_other_refusal_as_no_answer(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = "An error occurred ({}) when calling the GetFoundationModel operation: {}\n"
    retired = refusal.format(
        "ResourceNotFoundException",
        "This model version has reached the end of its life. Use an active model version instead.",
    )
    scripted(bin_dir, monkeypatch, "aws", status=254, stderr=retired)
    assert lib.get_bedrock_model_lifecycle(
        "anthropic.claude-3-haiku-20240307-v1:0"
    ) == lib.ModelLifecycle("END_OF_LIFE")
    for stderr in (
        refusal.format("ResourceNotFoundException", "Model not found."),
        refusal.format("ValidationException", "The provided model identifier is invalid."),
        refusal.format("AccessDeniedException", "not authorized"),
    ):
        monkeypatch.setenv("TOOL_STDERR", stderr)
        assert lib.get_bedrock_model_lifecycle("anthropic.claude-opus-5-6") is None, stderr


# ── workflow, composite action, Crossplane and kind pins ────────────────────


def test_extract_install_trivy_pin_reads_the_composite_action_default(
    in_repo: Path, tmp_path: Path
) -> None:
    # The Trivy pin lives only in the composite action; no workflow copies it.
    assert re.fullmatch(r"v\d+\.\d+\.\d+", lib.extract_install_trivy_pin())
    assert lib.extract_workflow_env_pin("TRIVY_VERSION") == []
    assert lib.extract_install_trivy_pin(tmp_path / "missing.yml") == ""
    assert (
        lib.extract_install_trivy_pin(
            write(tmp_path / "a.yml", "inputs:\n  version:\n    required: true\n")
        )
        == ""
    )
    assert lib.extract_install_trivy_pin(write(tmp_path / "b.yml", "inputs: [unclosed\n")) == ""
    assert (
        lib.extract_install_trivy_pin(
            write(tmp_path / "c.yml", "inputs:\n  version:\n    default: 0.1\n")
        )
        == "0.1"
    )


def test_extract_helm_installer_pins_reads_all_four_committed_pins(in_repo: Path) -> None:
    pins = dict(line.split("|") for line in lib.extract_helm_installer_pins())
    assert list(pins) == ["HELM_VERSION", "HELM_SHA256", "KUBECTL_VERSION", "KUBECTL_SHA256"]
    assert pins["HELM_VERSION"].startswith("v") and pins["KUBECTL_VERSION"].startswith("v1.")
    assert re.fullmatch(r"[0-9a-f]{64}", pins["HELM_SHA256"])
    assert re.fullmatch(r"[0-9a-f]{64}", pins["KUBECTL_SHA256"])


def test_extract_helm_installer_pins_emits_no_checksum_without_its_trust_anchor(
    tmp_path: Path,
) -> None:
    dockerfile = write(
        tmp_path / "Dockerfile",
        "RUN curl -o /tmp/helm.tar.gz https://get.helm.sh/helm-v9.9.9-linux-amd64.tar.gz\n",
    )
    assert lib.extract_helm_installer_pins(dockerfile) == ["HELM_VERSION|v9.9.9"]
    assert lib.extract_helm_installer_pins(tmp_path / "missing") == []


def test_extract_workflow_env_pin_reads_the_committed_maintenance_pins(in_repo: Path) -> None:
    # Helm and kubectl live only in the installer Dockerfile; the retired
    # ARGOCD_VERSION pin is gone from the workflows.
    for name in ("HELM_VERSION", "KUBECTL_VERSION", "ARGOCD_VERSION", "NONEXISTENT_VERSION_XYZ"):
        assert lib.extract_workflow_env_pin(name) == [], name
    (kubeconform,) = lib.extract_workflow_env_pin("KUBECONFORM_VERSION")
    assert kubeconform.startswith("v")
    for name, shape in [
        ("METRICS_SERVER_VERSION", r"v\d+\.\d+\.\d+"),
        ("ACTIONLINT_VERSION", r"v?\d+\.\d+\.\d+"),
        ("CALICO_VERSION", r"v\d+\.\d+\.\d+"),
    ]:
        (value,) = lib.extract_workflow_env_pin(name)
        assert re.fullmatch(shape, value), name


def test_extract_workflow_env_pin_dedups_and_sorts_distinct_values(tmp_path: Path) -> None:
    write(tmp_path / "a.yml", 'env:\n  FOO_VERSION: "v2.0.0"\n')
    write(tmp_path / "b.yml", "env:\n  FOO_VERSION: v1.0.0\n  BAR_FOO_VERSION: v9\n")
    write(tmp_path / "nested/c.yml", 'env:\n  FOO_VERSION: "v1.0.0"\n')
    # Binary files and symbolic links are not read, as grep -r skips them.
    (tmp_path / "binary.yml").write_bytes(b'env:\n  FOO_VERSION: "v3.0.0"\n\0')
    (tmp_path / "latin.yml").write_bytes(b'env:\n  FOO_VERSION: "v4.0.0" \xff\n')
    (tmp_path / "link.yml").symlink_to(tmp_path / "elsewhere.yml")
    write(tmp_path / "elsewhere.yml", "").unlink()
    assert lib.extract_workflow_env_pin("FOO_VERSION", tmp_path) == ["v1.0.0", "v2.0.0"]
    assert lib.extract_workflow_env_pin("FOO_VERSION", tmp_path / "missing") == []
    assert lib.extract_workflow_env_pin("", tmp_path) == []


def test_grep_matches_reads_a_single_file_and_skips_what_is_neither(tmp_path: Path) -> None:
    single = write(tmp_path / "one.txt", "a1 b22\nc333\n")
    assert lib.grep_matches([single, tmp_path / "missing"], r"[0-9]+") == ["1", "22", "333"]
    # Empty matches are not printed.
    assert lib.grep_matches([single], r"x*") == []


def test_unreadable_files_are_skipped_like_grep_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "a.yml", 'FOO_VERSION: "v1"\n')
    real = Path.read_bytes

    def refuse(self: Path) -> bytes:
        if self.name == "a.yml":
            raise PermissionError(self)
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    assert lib.extract_workflow_env_pin("FOO_VERSION", tmp_path) == []


CROSSPLANE = "lambda/kubectl-applier-simple/manifests/post-helm-crossplane.yaml"


def test_the_committed_crossplane_function_is_pinned_by_tag_and_digest(in_repo: Path) -> None:
    (tag,) = lib.extract_crossplane_function_pin(CROSSPLANE, "function-go-templating")
    assert re.fullmatch(r"v\d+\.\d+\.\d+", tag)
    (package,) = lib.extract_crossplane_function_packages(CROSSPLANE, "function-go-templating")
    assert re.fullmatch(
        r"xpkg\.crossplane\.io/crossplane-contrib/function-go-templating:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}",
        package,
    )
    repository, split_tag, _digest = lib.split_pinned_image_ref(package)  # type: ignore[misc]
    assert (repository, split_tag) == (
        "xpkg.crossplane.io/crossplane-contrib/function-go-templating",
        tag,
    )


def test_extract_crossplane_function_packages_reads_any_layout_and_dedups(tmp_path: Path) -> None:
    digest = "b" * 64
    manifest = write(
        tmp_path / "functions.yaml",
        f"""kind: Function
metadata:
  labels:
    gco.io/crossplane-enabled: {{{{CROSSPLANE_ENABLED}}}}
spec:
  package:
    xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@sha256:{digest}
---
kind: Function
spec:
  package: "xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.12.5@\\
    sha256:{digest}"
---
kind: Function
spec:
  package: xpkg.crossplane.io/crossplane-contrib/function-go-templating:v0.13.0
---
kind: Function
spec:
  package: xpkg.crossplane.io/crossplane-contrib/function-go-templating@sha256:{digest}
---
kind: ClusterRole
rules: []
---
- not a mapping
---
kind: Function
spec:
  package: 7
---
kind: Function
spec:
  package: xpkg.crossplane.io/crossplane-contrib/my-function-go-templating:v1.0.0
""",
    )
    base = "xpkg.crossplane.io/crossplane-contrib/function-go-templating"
    assert lib.extract_crossplane_function_packages(manifest, "function-go-templating") == [
        f"{base}:v0.12.5@sha256:{digest}",
        f"{base}:v0.13.0",
        f"{base}@sha256:{digest}",
    ]
    # Tags only: the digest goes and a digest-only reference has none.
    assert lib.extract_crossplane_function_pin(manifest, "function-go-templating") == [
        "v0.12.5",
        "v0.13.0",
    ]


def test_extract_crossplane_function_packages_is_empty_when_there_is_nothing_to_read(
    in_repo: Path, tmp_path: Path
) -> None:
    assert (
        lib.extract_crossplane_function_packages(
            tmp_path / "missing.yaml", "function-go-templating"
        )
        == []
    )
    assert lib.extract_crossplane_function_packages(CROSSPLANE, "") == []
    assert lib.extract_crossplane_function_pin(CROSSPLANE, "") == []
    broken = write(tmp_path / "broken.yaml", "spec:\n  package: [unterminated\n")
    assert lib.extract_crossplane_function_packages(broken, "function-go-templating") == []
    other = write(
        tmp_path / "other.yaml",
        "spec:\n  package: xpkg.crossplane.io/crossplane-contrib/function-auto-ready:v0.6.1\n",
    )
    assert lib.extract_crossplane_function_pin(other, "function-go-templating") == []


def test_extract_kind_pins_reads_the_committed_workflow(in_repo: Path) -> None:
    pins = lib.extract_kind_pins()
    # The real jobs agree: one value per key.
    assert [pin.split("|")[0] for pin in pins] == ["kind", "kind-node"]
    assert lib.first_value(pins, "kind").startswith("v")
    node = lib.first_value(pins, "kind-node")
    assert re.fullmatch(r"kindest/node:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", node)
    repository, tag, _digest = lib.split_pinned_image_ref(node)  # type: ignore[misc]
    assert repository == "kindest/node" and re.fullmatch(r"v\d+\.\d+\.\d+", tag)


KIND_STEP = "      - uses: helm/kind-action@v1.14.0\n        with:\n          version: {version}\n          node_image: {node}\n"


def kind_workflow(root: Path, *jobs: tuple[str, str], env: str = "", job_env: str = "") -> Path:
    """A workflow of kind-action jobs, each written to a file of its own."""
    body = f"env:\n{env}" if env else ""
    body += "jobs:\n"
    for index, (version, node) in enumerate(jobs):
        body += f"  job{index}:\n{job_env}    steps:\n      - uses: actions/checkout@v7\n"
        body += KIND_STEP.format(version=version, node=node)
    return write(root / f"workflow-{len(list(root.glob('workflow-*')))}.yml", body)


def test_extract_kind_pins_on_fixtures(tmp_path: Path) -> None:
    digest_ref = '"kindest/node:v1.40.0@sha256:' + "7" * 64 + '"'
    for workflow, expected in [
        (
            kind_workflow(tmp_path, ('"v0.99.0"', '"kindest/node:v1.40.0"')),
            ["kind|v0.99.0", "kind-node|kindest/node:v1.40.0"],
        ),
        # A digest-pinned image passes through unchanged.
        (
            kind_workflow(
                tmp_path,
                ('"v0.98.0"', '"${{ env.KIND_NODE_IMAGE }}"'),
                env=f"  KIND_NODE_IMAGE: {digest_ref}\n",
            ),
            ["kind|v0.98.0", "kind-node|" + digest_ref.strip('"')],
        ),
        # Job env wins over workflow env; an unresolvable reference prints nothing.
        (
            kind_workflow(
                tmp_path,
                ('"${{ env.KIND_VERSION }}"', '"${{ env.NOT_DECLARED }}"'),
                env='  KIND_VERSION: "v0.1.0"\n',
                job_env='    env:\n      KIND_VERSION: "v0.2.0"\n',
            ),
            ["kind|v0.2.0"],
        ),
        # Agreeing steps print once; drifted ones print a line each.
        (
            kind_workflow(
                tmp_path,
                ('"v0.99.0"', '"kindest/node:v1.40.0"'),
                ('"v0.99.0"', '"kindest/node:v1.40.0"'),
            ),
            ["kind|v0.99.0", "kind-node|kindest/node:v1.40.0"],
        ),
        (
            kind_workflow(
                tmp_path,
                ('"v0.99.0"', '"kindest/node:v1.40.0"'),
                ('"v0.98.0"', '"kindest/node:v1.40.0"'),
            ),
            ["kind|v0.99.0", "kind-node|kindest/node:v1.40.0", "kind|v0.98.0"],
        ),
        (
            write(
                tmp_path / "plain.yml",
                "jobs:\n  build:\n    steps:\n      - uses: actions/checkout@v7\n",
            ),
            [],
        ),
        (write(tmp_path / "bad.yml", "jobs: [unclosed\n"), []),
        (write(tmp_path / "empty.yml", ""), []),
    ]:
        assert lib.extract_kind_pins(workflow) == expected, workflow.read_text(encoding="utf-8")
    assert lib.extract_kind_pins(tmp_path / "missing.yml") == []


def test_first_value_takes_the_second_field_of_the_first_matching_row() -> None:
    assert lib.first_value(["a|1", "b|2\nkind|v1", "kind|v2"], "kind") == "v1"
    assert lib.first_value(["kind"], "kind") == ""
    assert lib.first_value([], "kind") == ""


def test_parse_suppression_expiries_reads_every_committed_ignore_file(in_repo: Path) -> None:
    for name in (".trivyignore", ".pip-audit-ignore", ".npm-audit-ignore"):
        for entry in lib.parse_suppression_expiries(f".github/config/{name}"):
            assert re.fullmatch(r"[^|]+\|\d{4}-\d{2}-\d{2}", entry), (name, entry)


def test_parse_suppression_expiries_keeps_dated_entries_only(tmp_path: Path) -> None:
    ignore = write(
        tmp_path / ".trivyignore",
        "# a comment mentioning exp:2099-01-01 that must be ignored\n\n"
        "CVE-2026-0001 exp:2026-12-31\n  CVE-2026-0002   exp:2027-01-15 reason\nCVE-2026-0003\n"
        "lambda/x|left-pad|GHSA-aaaa-bbbb-cccc|node_modules/left-pad|exp:2027-02-01\n",
    )
    assert lib.parse_suppression_expiries(ignore) == [
        "CVE-2026-0001|2026-12-31",
        "CVE-2026-0002|2027-01-15",
        "GHSA-aaaa-bbbb-cccc|2027-02-01",
    ]
    assert lib.parse_suppression_expiries(tmp_path / "missing") == []


# ── lockfile freshness ──────────────────────────────────────────────────────


def lock_fixture(root: Path, pyproject: str, lock: str) -> tuple[str, str]:
    return str(write(root / "pyproject.toml", pyproject)), str(write(root / "lock.txt", lock))


def project(*dependencies: str, extras: str = "") -> str:
    listed = ", ".join(json.dumps(dependency) for dependency in dependencies)
    return f'[project]\nname = "demo"\ndependencies = [{listed}]\n' + (
        f"[project.optional-dependencies]\n{extras}" if extras else ""
    )


def test_check_lockfile_freshness_the_committed_lock_matches_every_direct_pin(
    in_repo: Path,
) -> None:
    assert lib.check_lockfile_freshness() == []


@pytest.mark.parametrize(
    ("pyproject", "lock", "rows"),
    [
        (
            project("boto3==1.0.0", "totally-missing-pkg==2.0.0"),
            "boto3==1.0.0\n",
            ["totally-missing-pkg|2.0.0|<missing>"],
        ),
        (project("boto3==2.0.0"), "boto3==1.0.0\n", ["boto3|2.0.0|1.0.0"]),
        # Names are normalised, whitespace around the pin is fine.
        (project("types_PyYAML==1.0.0"), "types-pyyaml==1.0.0\n", []),
        (project("boto3 == 1.0.0"), "boto3==1.0.0\n", []),
        (project("demo-pkg==1!2.0rc1.post2+cpu"), "demo-pkg==1!2.0rc1.post2+cpu\n", []),
        # Marker text is part of the identity, whitespace and quote style are not.
        (
            project(
                "demo-pkg == 1.0.0 ; python_version < '3.14'",
                "demo-pkg==2.0.0; python_version >= '3.14'",
            ),
            "demo-pkg==1.0.0;python_version < '3.14'\ndemo_pkg == 2.0.0 ; python_version>='3.14'\n",
            [],
        ),
        (
            project("boto3==1.0.0 ; python_version < '3.14' and implementation_name == 'cpython'"),
            "boto3 == 1.0.0;  python_version<'3.14'  and  implementation_name == 'cpython'\n",
            [],
        ),
        (
            project('demo-pkg==1.0.0; python_version < "3.14"'),
            "demo-pkg==1.0.0; python_version < '3.14'\n",
            [],
        ),
        (
            project(
                "demo-pkg==1.0.0; python_version < '3.14'",
                "demo-pkg==2.0.0; python_version >= '3.14'",
            ),
            "demo-pkg==0.9.0; python_version < '3.14'\ndemo-pkg==2.0.0; python_version >= '3.14'\n",
            ['demo-pkg;python_version<"3.14"|1.0.0|0.9.0'],
        ),
        # A quoted marker value keeps its spaces and escapes.
        (project("x==1; os_name == 'a b\\'c'"), "x==1; os_name=='a b\\'c'\n", []),
        # A bare name is fine when another entry with its marker pins it.
        (
            project(
                "boto3==1.0.0",
                "fastmcp[tasks]==2.0.0",
                extras='image-demo = ["boto3", "fastmcp[tasks]"]\n',
            ),
            "boto3==1.0.0\nfastmcp==2.0.0\n",
            [],
        ),
        (
            project(extras='image-a = ["botocore==2.0.0"]\nimage-b = ["botocore"]\n'),
            "botocore==1.0.0\n",
            ["botocore|2.0.0|1.0.0"],
        ),
        # The lock's comments, options, continuations and the project itself are skipped.
        (
            project("boto3==1.0.0", "gco-cli[cdk]"),
            "# via pip-compile\n--index-url https://example.invalid\n\nboto3==1.0.0 \\\n    --hash=sha256:aa\n"
            "requests==2.0.0  # via boto3\ngco-cli @ file:///tmp\n",
            [],
        ),
    ],
)
def test_check_lockfile_freshness_rows(
    tmp_path: Path, pyproject: str, lock: str, rows: list[str]
) -> None:
    assert lib.check_lockfile_freshness(*lock_fixture(tmp_path, pyproject, lock)) == rows


@pytest.mark.parametrize(
    ("pyproject", "lock", "message"),
    [
        (project("demo-pkg==1.*"), "demo-pkg==1.*\n", "not a concrete exact == pin"),
        (project("demo-pkg==1.0.0,!=1.0.1"), "demo-pkg==1.0.0\n", "not a concrete exact == pin"),
        (project("demo-pkg===1.0.0"), "demo-pkg===1.0.0\n", "not a concrete exact == pin"),
        ("[project\n", "boto3==1.0.0\n", "cannot read"),
        ('project = "x"\n', "boto3==1.0.0\n", "has no valid [project] table"),
        (
            '[project]\ndependencies = "boto3"\n',
            "boto3==1.0.0\n",
            "dependency tables have invalid types",
        ),
        (
            project(extras='a = "boto3"\n'),
            "boto3==1.0.0\n",
            "[project.optional-dependencies].a is not an array",
        ),
        (project("boto3==1.0.0"), "not a pinned requirement\n", "is not an exact == pin"),
        (project("boto3>=1.0.0"), "boto3==1.0.0\n", "is not an exact == pin"),
        (
            project("boto3==1.0.0", "boto3==2.0.0"),
            "boto3==1.0.0\n",
            "boto3 has conflicting pins in [project].dependencies",
        ),
        (
            project("boto3==1.0.0", extras='image-demo = ["boto3", "starlette"]\n'),
            "boto3==1.0.0\nstarlette==1.0.0\n",
            "names starlette without a version and nothing pins it",
        ),
        (
            project("uvloop==1.0.0; sys_platform != 'win32'", extras='image-demo = ["uvloop"]\n'),
            "uvloop==1.0.0; sys_platform != 'win32'\n",
            "names uvloop without a version",
        ),
        (project("boto3==1.0.0"), "boto3\n", "is not an exact == pin"),
        (project(), "boto3==1.0.0\n", "contains no exact direct dependency pins"),
        (project("boto3==1.0.0"), "# nothing\n", "contains no pinned requirements"),
        ("[project]\ndependencies = [3]\n", "boto3==1.0.0\n", "contains a non-string dependency"),
        (project("==1"), "boto3==1.0.0\n", "contains an invalid dependency"),
        (project("x==1; a | b"), "x==1\n", "marker contains an unsupported pipe character"),
        (project("x==1; os_name == 'a"), "x==1\n", "marker has an unterminated quoted value"),
    ],
)
def test_check_lockfile_freshness_fails_closed(
    tmp_path: Path, pyproject: str, lock: str, message: str
) -> None:
    with pytest.raises(lib.LockfileError, match=re.escape(message)):
        lib.check_lockfile_freshness(*lock_fixture(tmp_path, pyproject, lock))


def test_check_lockfile_freshness_fails_closed_for_missing_files(tmp_path: Path) -> None:
    with pytest.raises(lib.LockfileError, match="cannot read"):
        lib.check_lockfile_freshness(str(tmp_path / "pyproject.toml"), str(tmp_path / "lock.txt"))
    pyproject = str(write(tmp_path / "pyproject.toml", project("boto3==1.0.0")))
    with pytest.raises(lib.LockfileError, match="cannot read"):
        lib.check_lockfile_freshness(pyproject, str(tmp_path / "lock.txt"))


# ── npm graphs, security epochs and Autopilot pins ──────────────────────────


def test_extract_npm_direct_pins_reads_exact_pins_from_both_sections(tmp_path: Path) -> None:
    manifest = write(
        tmp_path / "package.json",
        json.dumps(
            {
                "engines": {"node": "24.x"},
                "packageManager": "npm@12.0.2",
                "overrides": {"some-pkg": {"js-yaml": "5.2.2"}},
                "dependencies": {
                    "@aws-sdk/client-ssm": "3.1098.0",
                    "caret": "^1.0.0",
                    "tilde": "~2.0.0",
                    "star": "*",
                    "gte": ">=3.0.0",
                    "tag": "latest",
                    "pre": "1.2.3-rc.1",
                    "number": 1,
                },
                "devDependencies": {"cdk-dia": "0.12.3", "aws-cdk": "2.1134.0"},
                "optionalDependencies": {"ignored": "1.0.0"},
            }
        ),
    )
    assert lib.extract_npm_direct_pins(manifest) == [
        "@aws-sdk/client-ssm|3.1098.0",
        "pre|1.2.3-rc.1",
        "aws-cdk|2.1134.0",
        "cdk-dia|0.12.3",
    ]
    assert lib.extract_npm_direct_pins(tmp_path / "missing.json") == []
    assert lib.extract_npm_direct_pins(write(tmp_path / "bad.json", "{ not json\n")) == []
    assert lib.extract_npm_direct_pins(write(tmp_path / "list.json", "[1]")) == []
    assert lib.extract_npm_direct_pins(write(tmp_path / "odd.json", '{"dependencies": [1]}')) == []


def test_every_committed_npm_graph_has_exact_direct_pins(in_repo: Path) -> None:
    dirs = lib.list_npm_package_dirs()
    assert "." in dirs and "lambda/inference-streaming-proxy" in dirs
    for directory in dirs:
        pins = lib.extract_npm_direct_pins(f"{directory}/package.json")
        assert pins, directory
        assert all(re.fullmatch(r"[@A-Za-z0-9/_.-]+\|\d+\.\d+\.\d+\S*", pin) for pin in pins), (
            directory
        )


def npm_fixture(root: Path) -> Path:
    """One managed npm graph at the root and one unmanaged graph under lambda/."""
    write(
        root / "package.json",
        '{"name": "tooling", "packageManager": "npm@11.6.2", "engines": {"node": ">=24"},'
        ' "devDependencies": {"aws-cdk": "2.1100.0", "markdownlint-cli2": "0.20.0"}}',
    )
    write(root / "package-lock.json", "{}\n")
    write(
        root / "lambda/proxy/package.json",
        '{"name": "proxy", "packageManager": "npm@^11", "engines": {"node": "22.x"},'
        ' "dependencies": {"undici": "^7.0.0", "ws": "8.18.0"}, "optionalDependencies": {"n": 1}}',
    )
    for ignored in ("node_modules/dep", "lambda/proxy-build", ".venv-3.14/x", "cdk.out/asset"):
        write(root / ignored / "package.json", '{"name": "ignored"}\n')
    write(
        root / ".github/dependabot.yml",
        'version: 2\nupdates:\n  - package-ecosystem: "npm"\n    directory: "/"\n'
        "    schedule:\n      interval: monthly\n  - package-ecosystem: pip\n    directory: /lambda/proxy\n",
    )
    return root


def test_list_npm_package_dirs_lists_owned_graphs_only(tmp_path: Path) -> None:
    root = npm_fixture(tmp_path / "repo")
    # In path order, part by part: lambda/ sorts before the root's package.json.
    assert lib.list_npm_package_dirs(root) == ["lambda/proxy", "."]
    assert lib.list_npm_package_dirs(tmp_path / "missing") == []


def test_list_npm_package_dirs_reads_as_nothing_when_the_walk_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Path, pattern: str) -> Iterator[Path]:
        raise PermissionError(pattern)

    monkeypatch.setattr(Path, "rglob", broken)
    assert lib.list_npm_package_dirs(tmp_path) == []
    assert lib.check_npm_package_management(tmp_path) == []


def test_check_npm_package_management_reports_every_way_a_graph_is_unmanaged(
    tmp_path: Path,
) -> None:
    root = npm_fixture(tmp_path / "repo")
    assert lib.check_npm_package_management(root) == [
        "lambda/proxy/package.json|missing package-lock.json",
        "lambda/proxy/package.json|packageManager must be an exact npm@X.Y.Z pin",
        "lambda/proxy/package.json|dependencies.undici must use an exact version pin",
        "lambda/proxy/package.json|optionalDependencies.n must use an exact version pin",
        "lambda/proxy/package.json|missing Dependabot npm entry for /lambda/proxy",
    ]
    (root / "lambda/proxy/package.json").write_text("{not json", encoding="utf-8")
    (problem,) = lib.check_npm_package_management(root)
    assert problem.startswith("lambda/proxy/package.json|invalid JSON: ")
    # Without a Dependabot file every graph lacks its entry.
    (root / ".github/dependabot.yml").unlink()
    assert lib.check_npm_package_management(root, root / ".github/dependabot.yml")[-1] == (
        "package.json|missing Dependabot npm entry for /"
    )


def test_check_npm_package_management_the_committed_repository_is_managed(in_repo: Path) -> None:
    assert lib.check_npm_package_management() == []


def test_check_npm_package_management_keeps_what_it_found_before_an_odd_manifest(
    tmp_path: Path,
) -> None:
    # A manifest that is JSON but not an object stops the walk; what was
    # found up to that point, its missing lock included, is still reported.
    write(tmp_path / "a/package.json", '{"packageManager": "npm@1.2.3"}')
    write(tmp_path / "b/package.json", "[1]")
    write(tmp_path / "c/package.json", "{}")
    assert lib.check_npm_package_management(tmp_path) == [
        "a/package.json|missing package-lock.json",
        "a/package.json|missing Dependabot npm entry for /a",
        "b/package.json|missing package-lock.json",
    ]


def test_extract_security_epochs(in_repo: Path, tmp_path: Path) -> None:
    (apt,) = lib.extract_security_epochs("service_images/Dockerfile.service")
    assert re.fullmatch(r"APT_SECURITY_EPOCH\|\d{4}-\d{2}-\d{2}", apt)
    (dnf,) = lib.extract_security_epochs("lambda/helm-installer/Dockerfile")
    assert re.fullmatch(r"DNF_SECURITY_EPOCH\|\d{4}-\d{2}-\d{2}", dnf)
    dockerfile = write(
        tmp_path / "Dockerfile",
        "# ARG APT_SECURITY_EPOCH=1999-01-01\nARG APT_SECURITY_EPOCH=2026-06-25  # bump\n",
    )
    assert lib.extract_security_epochs(dockerfile) == ["APT_SECURITY_EPOCH|2026-06-25"]
    assert lib.extract_security_epochs(tmp_path / "missing") == []


def test_the_autopilot_pins_read_the_committed_cli(in_repo: Path) -> None:
    for extract in (lib.extract_claude_code_pin, lib.extract_codex_pin, lib.extract_opencode_pin):
        assert re.fullmatch(r"\d+\.\d+\.\d+", extract()), extract.__name__


def test_each_autopilot_pin_anchors_on_its_own_name(tmp_path: Path) -> None:
    module = write(
        tmp_path / "autopilot.py",
        '# comment line\nCLAUDE_CODE_VERSION = "9.9.9"\nCODEX_VERSION = "8.7.6"\nOPENCODE_VERSION = "1.2.3"\n',
    )
    assert (
        lib.extract_claude_code_pin(module),
        lib.extract_codex_pin(module),
        lib.extract_opencode_pin(module),
    ) == (
        "9.9.9",
        "8.7.6",
        "1.2.3",
    )
    empty = write(tmp_path / "empty.py", "no pin constant here\n")
    for extract in (lib.extract_claude_code_pin, lib.extract_codex_pin, lib.extract_opencode_pin):
        assert extract(empty) == ""
        assert extract(tmp_path / "missing.py") == ""


def test_extract_companion_mcp_packages_and_urls_read_the_committed_registry(in_repo: Path) -> None:
    packages = lib.extract_companion_mcp_packages()
    assert len(packages) >= 10
    for line in packages:
        name, registry, package = line.split("|")
        assert name and package and registry in ("npm", "pypi")
    assert "aws-docs|pypi|awslabs.aws-documentation-mcp-server" in packages
    urls = lib.extract_companion_mcp_urls()
    assert "deepwiki|https://mcp.deepwiki.com/mcp" in urls
    assert not any(url.startswith("aws-docs|") for url in urls)


def test_extract_companion_mcp_packages_and_urls_on_a_fixture(tmp_path: Path) -> None:
    module = write(
        tmp_path / "autopilot.py",
        """COMPANION_MCP_SERVERS = (
    CompanionServer(
        name="alpha",
        registry="npm",
        package="@scope/alpha",
        command="npx",
    ),
    CompanionServer(
        name="beta",
        registry="pypi",
        package="beta-server",
        command="uvx",
    ),
    CompanionServer(
        name="wiki",
        url="https://mcp.example.test/mcp",
    ),
    CompanionServer(name="search", url="https://search.example.test/mcp"),
)
""",
    )
    assert lib.extract_companion_mcp_packages(module) == [
        "alpha|npm|@scope/alpha",
        "beta|pypi|beta-server",
    ]
    assert lib.extract_companion_mcp_urls(module) == [
        "wiki|https://mcp.example.test/mcp",
        "search|https://search.example.test/mcp",
    ]
    unrelated = write(tmp_path / "unrelated.py", "def unrelated(): pass\n")
    assert lib.extract_companion_mcp_packages(unrelated) == []
    assert lib.extract_companion_mcp_urls(unrelated) == []
    assert lib.extract_companion_mcp_packages(tmp_path / "missing.py") == []
    assert lib.extract_companion_mcp_urls(tmp_path / "missing.py") == []


# ── MCP endpoint and registry probes ────────────────────────────────────────

#: curl for the probes: writes $FAKE_BODY to the -o file, prints
#: $FAKE_HTTP_CODE for -w and exits $FAKE_CURL_EXIT, the way curl -sS reports
#: an HTTP status (exit 0) or a DNS, TLS or connection failure.
PROBE_CURL = r"""
import json, os, sys
args = sys.argv[1:]
with open(os.environ["TOOL_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv) + "\n")
if "-o" in args and os.environ.get("FAKE_BODY") is not None and args[args.index("-o") + 1] != "/dev/null":
    with open(args[args.index("-o") + 1], "w", encoding="utf-8") as handle:
        handle.write(os.environ["FAKE_BODY"])
sys.stdout.write(os.environ.get("FAKE_HTTP_CODE", "000"))
sys.exit(int(os.environ.get("FAKE_CURL_EXIT", "0")))
"""


@pytest.fixture
def probe_curl(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_program(bin_dir / "curl", PROBE_CURL)
    calls = bin_dir.parent / "curl.calls"
    calls.touch()
    monkeypatch.setenv("TOOL_CALLS", str(calls))
    return calls


MCP_URL = "https://mcp.example.test/mcp"


@pytest.mark.parametrize(
    ("code", "exit_status", "expected"),
    [
        # Any answer but 404 and 410 means a Streamable HTTP server is there.
        *[(code, 0, f"ok|{code}") for code in ("200", "307", "400", "401", "405", "406")],
        ("404", 0, "gone|HTTP 404"),
        ("410", 0, "gone|HTTP 410"),
        ("000", 6, "unreachable|DNS lookup failed"),
        ("000", 60, "unreachable|TLS handshake failed (exit 60)"),
        ("000", 35, "unreachable|TLS handshake failed (exit 35)"),
        # A refused connection, a timeout or a server error is not drift.
        ("000", 7, ""),
        ("000", 28, ""),
        ("503", 0, ""),
        ("20", 0, ""),
    ],
)
def test_get_mcp_endpoint_status(
    probe_curl: Path, monkeypatch: pytest.MonkeyPatch, code: str, exit_status: int, expected: str
) -> None:
    monkeypatch.setenv("FAKE_HTTP_CODE", code)
    monkeypatch.setenv("FAKE_CURL_EXIT", str(exit_status))
    assert lib.get_mcp_endpoint_status(MCP_URL) == expected
    assert logged(probe_curl) == [
        [
            "-sS",
            "--max-time",
            "15",
            *lib.SCAN_CURL_RETRY,
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            MCP_URL,
        ]
    ]


def test_get_registry_package_status_refuses_an_unknown_registry(probe_curl: Path) -> None:
    assert lib.get_registry_package_status("cargo", "some-crate") == ""
    assert logged(probe_curl) == []


@pytest.mark.parametrize(
    ("registry", "code", "body", "expected"),
    [
        ("npm", "200", '{"version":"1.2.3"}', "ok|1.2.3"),
        ("npm", "200", "{}", ""),
        (
            "npm",
            "200",
            '{"version":"1.2.3","deprecated":"use  other-package\\ninstead"}',
            "deprecated|use other-package instead",
        ),
        (
            "npm",
            "200",
            json.dumps({"version": "1", "deprecated": "x" * 200}),
            "deprecated|" + "x" * 120,
        ),
        ("pypi", "200", '{"info":{"version":"2.0.0"},"urls":[{"yanked":false}]}', "ok|2.0.0"),
        ("pypi", "200", '{"info":{"version":"2.0.0"},"urls":[{"yanked":true}]}', "yanked|2.0.0"),
        ("pypi", "200", '{"info":{},"urls":[]}', ""),
        ("pypi", "200", '{"info":{"version":"2.0.0"}}', "ok|2.0.0"),
        ("npm", "404", "", "missing|"),
        ("npm", "503", "", ""),
        ("npm", "200", "not json at all", ""),
        ("pypi", "200", "[1]", ""),
    ],
)
def test_get_registry_package_status(
    probe_curl: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry: str,
    code: str,
    body: str,
    expected: str,
) -> None:
    monkeypatch.setenv("FAKE_HTTP_CODE", code)
    monkeypatch.setenv("FAKE_BODY", body)
    assert lib.get_registry_package_status(registry, "some-package") == expected


def test_get_registry_package_status_urls_and_flags(
    probe_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HTTP_CODE", "200")
    monkeypatch.setenv("FAKE_BODY", '{"version":"0.1.0"}')
    assert lib.get_registry_package_status("npm", "@scope/name") == "ok|0.1.0"
    assert lib.get_registry_package_status("pypi", "beta-server") == ""
    first, second = logged(probe_curl)
    body = first[first.index("-o") + 1]
    # Scoped packages need the slash encoded on the per-version route.
    assert first == [
        "-sSL", "--max-time", "15", *lib.SCAN_CURL_RETRY, "-o", body, "-w", "%{http_code}",
        "https://registry.npmjs.org/@scope%2Fname/latest",
    ]  # fmt: skip
    assert second[-1] == "https://pypi.org/pypi/beta-server/json"
    # The body file is removed again, and a failed transfer reads as nothing.
    assert not Path(body).exists()
    monkeypatch.setenv("FAKE_CURL_EXIT", "7")
    assert lib.get_registry_package_status("npm", "some-package") == ""


# ── manifest digests, retries and the process helpers ──────────────────────


def test_published_manifest_digest_hashes_the_raw_manifest_with_retries(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = '{"schemaVersion": 2, "layers": []}'
    calls = scripted(bin_dir, monkeypatch, "skopeo", stdout=manifest)
    expected = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
    assert lib.published_manifest_digest("public.ecr.aws/example/image:1.0") == expected
    # One dropped public.ecr.aws read once marked a whole scan incomplete.
    assert logged(calls) == [
        ["inspect", "--retry-times", "3", "--raw", "docker://public.ecr.aws/example/image:1.0"]
    ]
    assert (
        lib.manifest_digest(b"")
        == "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


def test_published_manifest_digest_fails_closed(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(bin_dir, monkeypatch, "skopeo", status=1)
    assert lib.published_manifest_digest("public.ecr.aws/example/image:1.0") is None
    monkeypatch.setenv("TOOL_STATUS", "0")
    monkeypatch.setattr(lib, "manifest_digest", lambda _manifest: "not-a-hash")
    assert lib.published_manifest_digest("public.ecr.aws/example/image:1.0") is None


def test_the_scan_retry_flags() -> None:
    assert lib.SCAN_CURL_RETRY == ("--retry", "2", "--retry-connrefused", "--retry-max-time", "30")
    assert lib.SCAN_SKOPEO_RETRY == ("--retry-times", "3")
    assert lib.HELM_ATTEMPTS == 3


def test_every_curl_skopeo_and_helm_lookup_in_the_scan_retries() -> None:
    # A lookup added without a retry would bring back the single-blip
    # incomplete scan; every argv naming one of the tools must carry the
    # shared flags, and helm's must run under with_retries.
    bare = []
    for name in ("dependency_scan.py", "lib_dependency_scan.py"):
        tree_ = ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))
        retried_helm = {
            id(argument)
            for node in ast.walk(tree_)
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", "")) == "with_retries"
            for argument in node.args
        }
        for node in ast.walk(tree_):
            if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
                continue
            first = node.elts[0]
            tool = first.value if isinstance(first, ast.Constant) else None
            starred = {
                element.value.id
                for element in node.elts
                if isinstance(element, ast.Starred) and isinstance(element.value, ast.Name)
            }
            if (
                (tool == "curl" and "SCAN_CURL_RETRY" not in starred)
                or (tool == "skopeo" and "SCAN_SKOPEO_RETRY" not in starred)
                or (tool == "helm" and id(node) not in retried_helm)
            ):
                bare.append(f"{name}:{node.lineno}")
    assert bare == []


def test_with_retries_returns_the_first_success_and_only_its_output(
    bin_dir: Path, tmp_path: Path
) -> None:
    count = tmp_path / "count"
    flaky = write_program(
        bin_dir / "flaky",
        f"import pathlib, sys\nc = pathlib.Path({str(count)!r})\nn = int(c.read_text()) + 1 if c.exists() else 1\n"
        "c.write_text(str(n))\nprint(f'attempt {n}')\nsys.exit(0 if n >= 2 else 1)\n",
    )
    assert lib.with_retries(3, [str(flaky)]) == lib.Completed(0, "attempt 2\n", "")
    assert count.read_text() == "2"


def test_with_retries_gives_up_with_the_last_status_and_no_output(
    bin_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(bin_dir, monkeypatch, "down", stdout="partial\n", status=7)
    pauses: list[float] = []
    monkeypatch.setattr(lib.time, "sleep", pauses.append)
    assert lib.with_retries(3, ["down", "a b", "c"]) == lib.Completed(7)
    assert logged(calls) == [["a b", "c"]] * 3
    assert pauses == [0.0, 0.0]
    # One attempt passes its arguments through and never pauses.
    assert lib.with_retries(1, ["printf", "%s|%s", "a b", "c"]).stdout == "a b|c"


def test_retry_delay_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPS_SCAN_RETRY_DELAY_SECONDS", "0.5")
    assert lib.retry_delay_seconds() == 0.5
    for value in ("", "soon"):
        monkeypatch.setenv("DEPS_SCAN_RETRY_DELAY_SECONDS", value)
        assert lib.retry_delay_seconds() == 3.0
    monkeypatch.delenv("DEPS_SCAN_RETRY_DELAY_SECONDS")
    assert lib.retry_delay_seconds() == 3.0


def test_the_process_helpers_report_a_missing_command_as_status_127(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    missing = str(tmp_path / "no-such-tool")
    assert lib.run_tool([missing]) == lib.Completed(127)
    assert lib.run_tool_bytes([missing]) == (127, b"")
    assert lib.run_tool_stderr([missing]) == lib.Completed(127)
    assert lib.run_streaming([missing]) == 127
    assert capfd.readouterr().err == f"{missing}: command not found\n"


def test_the_process_helpers_capture_what_each_promises(capfd: pytest.CaptureFixture[str]) -> None:
    program = "import sys\nsys.stdout.buffer.write(b'out\\r\\n\\xff')\nsys.stderr.write('err')\nsys.exit(3)"
    # Bytes are decoded with replacement and line endings kept as written.
    assert lib.run_tool([sys.executable, "-c", program]) == lib.Completed(3, "out\r\n\ufffd", "err")
    assert lib.run_tool(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"], stdin="in"
    ) == lib.Completed(0, "in\n")
    assert lib.run_tool_bytes([sys.executable, "-c", program]) == (3, b"out\r\n\xff")
    capfd.readouterr()
    assert lib.run_tool_stderr([sys.executable, "-c", program]) == lib.Completed(3, "", "err")
    assert lib.run_streaming([sys.executable, "-c", program]) == 3
    # The first sends only stdout to the console, the second both streams.
    console = capfd.readouterr()
    assert (console.out, console.err) == ("out\r\n\ufffd" * 2, "err")


def test_dedupe_image_refs_keeps_one_shortest_spelling_per_canonical_image() -> None:
    refs = [
        "docker.io/library/python:3.14.8-slim",
        "python:3.14.8-slim",
        "docker.io/python:3.14.8-slim",
        "python:3.13.4-slim",
        "",
        "public.ecr.aws/aws-cli/aws-cli:2.37.10",
        "public.ecr.aws/aws-cli/aws-cli:2.37.10",
        "semgrep/semgrep:1.180.0",
        "docker.io/semgrep/semgrep:1.180.0",
        "busybox",
    ]
    assert lib.dedupe_image_refs(refs) == [
        "busybox",
        "public.ecr.aws/aws-cli/aws-cli:2.37.10",
        "python:3.13.4-slim",
        "python:3.14.8-slim",
        "semgrep/semgrep:1.180.0",
    ]
    # Different registries and tags stay distinct.
    assert (
        len(
            lib.dedupe_image_refs(
                [
                    "ghcr.io/mlflow/mlflow:v3.17.0-full",
                    "mlflow/mlflow:v3.17.0-full",
                    "mlflow/mlflow:v3.17.1-full",
                ]
            )
        )
        == 3
    )
    assert lib.dedupe_image_refs([]) == []


def test_merge_image_spellings_joins_a_docker_official_image_and_its_ecr_mirror() -> None:
    refs = [
        "python:3.14.9-slim",
        "docker.io/library/python:3.14.9-slim",
        "public.ecr.aws/docker/library/python:3.14.9-slim",
        "alpine:3.24.3",
        " public.ecr.aws/docker/library/alpine:3.24.3 ",
        "no-tag",
    ]
    rows = [
        "alpine|3.24.3|3.24.4|3.24.4",
        "python|3.14.9-slim|3.15.2-slim|3.14.10-slim",
        "public.ecr.aws/docker/library/alpine|3.24.3|3.24.4|3.24.4",
        "",
        "public.ecr.aws/docker/library/python|3.14.9-slim|3.15.2-slim|3.14.10-slim",
    ]
    assert lib.merge_image_spellings(refs, rows) == [
        "alpine|3.24.3|3.24.4|3.24.4|alpine, public.ecr.aws/docker/library/alpine",
        "python|3.14.9-slim|3.15.2-slim|3.14.10-slim|python, docker.io/library/python, public.ecr.aws/docker/library/python",
    ]


def test_merge_image_spellings_keeps_disagreeing_lookups_and_other_repositories_apart() -> None:
    refs = [
        "python:3.14.9-slim",
        "public.ecr.aws/docker/library/python:3.14.9-slim",
        "docker.io/library/busybox:1.38.0",
        "public.ecr.aws/docker/library/busybox:1.38.0",
        "public.ecr.aws/aws-cli/aws-cli:2.39.3",
        "amazon/aws-cli:2.39.3",
        "public.ecr.aws/docker/library/nested/name:1",
    ]
    rows = [
        "python|3.14.9-slim|3.15.2-slim|3.14.10-slim",
        "public.ecr.aws/docker/library/python|3.14.9-slim|3.15.1-slim|3.14.10-slim",
        "docker.io/library/busybox|1.38.0@sha256:aa|1.38.0@sha256:bb|",
        "public.ecr.aws/docker/library/busybox|1.38.0@sha256:aa|1.38.0@sha256:cc|",
        "public.ecr.aws/aws-cli/aws-cli|2.39.3|2.42.7|2.39.4",
        "amazon/aws-cli|2.39.3|2.42.7|2.39.4",
        "public.ecr.aws/docker/library/nested/name|1|2|",
        "semgrep/semgrep|1.183.0|1.187.0",
    ]
    assert lib.merge_image_spellings(refs, rows) == [
        "python|3.14.9-slim|3.15.2-slim|3.14.10-slim|python",
        "public.ecr.aws/docker/library/python|3.14.9-slim|3.15.1-slim|3.14.10-slim|public.ecr.aws/docker/library/python",
        "docker.io/library/busybox|1.38.0@sha256:aa|1.38.0@sha256:bb||docker.io/library/busybox",
        "public.ecr.aws/docker/library/busybox|1.38.0@sha256:aa|1.38.0@sha256:cc||public.ecr.aws/docker/library/busybox",
        "public.ecr.aws/aws-cli/aws-cli|2.39.3|2.42.7|2.39.4|public.ecr.aws/aws-cli/aws-cli",
        "amazon/aws-cli|2.39.3|2.42.7|2.39.4|amazon/aws-cli",
        "public.ecr.aws/docker/library/nested/name|1|2||public.ecr.aws/docker/library/nested/name",
        "semgrep/semgrep|1.183.0|1.187.0||semgrep/semgrep",
    ]
    assert lib.merge_image_spellings([], []) == []


# ── AWS PCS pins ────────────────────────────────────────────────────────────


def test_pcs_lifecycle_script_parts() -> None:
    assert lib.pcs_lifecycle_script_parts("mount-efs-v1.0.0.sh") == ("mount-efs", "1.0.0")
    assert lib.pcs_lifecycle_script_parts("configure-cloudwatch-logs-v12.3.4.sh") == (
        "configure-cloudwatch-logs",
        "12.3.4",
    )
    for name in (
        "mount-efs-v1-latest.sh",
        "mount-efs-v1.0.0.sha256",
        "mount-efs.sh",
        "mount-efs-1.0.0.sh",
        "",
    ):
        assert lib.pcs_lifecycle_script_parts(name) is None, name


def test_the_committed_pcs_lifecycle_script_pins_are_immutable_versions(in_repo: Path) -> None:
    for name in ("PCS_MOUNT_EFS_SCRIPT", "PCS_MOUNT_FSX_SCRIPT", "PCS_CLOUDWATCH_LOGS_SCRIPT"):
        pin = lib.extract_python_string_constant(name, "gco/stacks/pcs_cluster.py")
        assert lib.pcs_lifecycle_script_parts(pin) is not None, (name, pin)


#: aws for the PCS lookups; $PCS_STUB_MODE is ok, fail, null or bad-json.
PCS_AWS = r"""
import json, os, sys
with open(os.environ["TOOL_CALLS"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(sys.argv) + "\n")
mode = os.environ.get("PCS_STUB_MODE", "ok")
if mode == "fail":
    sys.exit(254)
if mode == "null":
    print("null"); sys.exit(0)
if mode == "bad-json":
    print('["unterminated'); sys.exit(0)
if mode == "object":
    print('{"a": 1}'); sys.exit(0)
answers = {
    "s3api list-objects-v2": ["aws-pcs-node-lifecycle-scripts/" + name for name in (
        "mount-efs-v1-latest.sh", "mount-efs-v1.0.0.sh", "mount-efs-v1.0.0.sha256",
        "mount-efs-v1.2.0.sh", "mount-efs-v2.0.0.sh", "mount-fsx-lustre-v1.0.0.sh")] + [7],
    "ssm get-parameters-by-path": [
        "/aws/service/pcs/ami/dlami-base-ubuntu2404/x86_64/latest/ami-id",
        "/aws/service/pcs/ami/dlami-base-ubuntu2404/arm64/latest/ami-id",
        "/aws/service/pcs/ami/dlami-base-ubuntu2604/x86_64/latest/ami-id",
        "/aws/service/pcs/other"],
    "ec2 describe-images": [
        "aws-pcs-sample_ami-al2023-x86_64-slurm-25.11-2026-09-07T08-03-31.357Z",
        "aws-pcs-sample_ami-al2023-arm64-2026-10-01T00-00-00.000Z",
        "aws-pcs-sample_ami-amzn2-x86_64-slurm-25.05-2025-01-01T00-00-00.000Z",
        "aws-pcs-ready-dlami-base-ubuntu2404-x86_64-2026-10-21T08-53-37.130Z"],
}
print(json.dumps(answers[f"{sys.argv[1]} {sys.argv[2]}"]))
"""


@pytest.fixture
def pcs_aws(bin_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_program(bin_dir / "aws", PCS_AWS)
    calls = bin_dir.parent / "aws.calls"
    calls.touch()
    monkeypatch.setenv("TOOL_CALLS", str(calls))
    return calls


def test_list_pcs_lifecycle_scripts_lists_the_prefix_in_one_call(pcs_aws: Path) -> None:
    assert lib.list_pcs_lifecycle_scripts("us-east-1", "aws-pcs-node-lifecycle-scripts") == [
        "mount-efs-v1-latest.sh",
        "mount-efs-v1.0.0.sh",
        "mount-efs-v1.0.0.sha256",
        "mount-efs-v1.2.0.sh",
        "mount-efs-v2.0.0.sh",
        "mount-fsx-lustre-v1.0.0.sh",
        "7",
    ]
    assert logged(pcs_aws) == [
        [
            "s3api", "list-objects-v2", "--bucket", "aws-pcs-repo-us-east-1",
            "--prefix", "aws-pcs-node-lifecycle-scripts/", "--region", "us-east-1",
            "--query", "Contents[].Key", "--output", "json",
        ]
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("mode", "expected"), [("fail", None), ("null", []), ("bad-json", None), ("object", ["1"])]
)
def test_list_pcs_lifecycle_scripts_degrades(
    pcs_aws: Path, monkeypatch: pytest.MonkeyPatch, mode: str, expected: list[str] | None
) -> None:
    monkeypatch.setenv("PCS_STUB_MODE", mode)
    assert lib.list_pcs_lifecycle_scripts("us-east-1", "aws-pcs-node-lifecycle-scripts") == expected


def test_list_pcs_lifecycle_scripts_fails_on_a_value_it_cannot_iterate(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(bin_dir, monkeypatch, "aws", stdout='"text"\n')
    assert lib.list_pcs_lifecycle_scripts("us-east-1", "p") is None
    assert lib.list_pcs_dlami_families("us-east-1") is None


def test_newest_pcs_lifecycle_script() -> None:
    listing = [
        "mount-efs-v1-latest.sh",
        "mount-efs-v1.0.0.sh",
        "mount-efs-v1.0.0.sha256",
        "mount-efs-v1.2.0.sh",
        "mount-efs-v1.10.0.sh",
        "mount-efs-v2.0.0.sh",
        "mount-fsx-lustre-v3.0.0.sh",
    ]
    assert lib.newest_pcs_lifecycle_script(listing, "mount-efs") == "mount-efs-v2.0.0.sh"
    assert lib.newest_pcs_lifecycle_script(listing, "mount-efs", "1") == "mount-efs-v1.10.0.sh"
    assert (
        lib.newest_pcs_lifecycle_script(listing, "mount-fsx-lustre") == "mount-fsx-lustre-v3.0.0.sh"
    )
    # Another base, a major nobody published, an alias-only listing: nothing.
    assert lib.newest_pcs_lifecycle_script(listing, "configure-cloudwatch-logs") == ""
    assert lib.newest_pcs_lifecycle_script(listing, "mount-efs", "4") == ""
    assert lib.newest_pcs_lifecycle_script(["mount-efs-v1-latest.sh"], "mount-efs") == ""
    assert lib.newest_pcs_lifecycle_script([], "mount-efs") == ""


def test_pcs_ami_family_patterns() -> None:
    assert lib.pcs_dlami_family(
        "/aws/service/pcs/ami/dlami-base-ubuntu2404/{architecture}/latest/ami-id"
    ) == ("dlami-base-ubuntu2404")
    assert (
        lib.pcs_dlami_family(
            "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
        )
        == ""
    )
    assert lib.pcs_dlami_family("") == ""
    assert lib.pcs_sample_ami_family("aws-pcs-sample_ami-al2023-{architecture}*") == "al2023"
    assert lib.pcs_sample_ami_family("aws-pcs-ready-dlami-base-ubuntu2404-{architecture}-*") == ""
    assert lib.pcs_sample_ami_family("") == ""


def test_the_committed_pcs_lookup_patterns_name_a_family_each(in_repo: Path) -> None:
    handler = "lambda/pcs-lookup/handler.py"
    assert re.fullmatch(
        r"dlami-base-[a-z]+\d+",
        lib.pcs_dlami_family(lib.extract_python_string_constant("DLAMI_SSM_PARAMETER", handler)),
    )
    assert re.fullmatch(
        r"[a-z]+\d+",
        lib.pcs_sample_ami_family(
            lib.extract_python_string_constant("SAMPLE_NAME_PATTERN", handler)
        ),
    )


def test_list_pcs_ami_families(pcs_aws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert lib.list_pcs_dlami_families("us-east-1") == [
        "dlami-base-ubuntu2404",
        "dlami-base-ubuntu2604",
    ]
    assert lib.list_pcs_sample_ami_families("us-east-1") == ["al2023", "amzn2"]
    assert logged(pcs_aws) == [
        [
            "ssm", "get-parameters-by-path", "--path", "/aws/service/pcs/ami", "--recursive",
            "--region", "us-east-1", "--query", "Parameters[].Name", "--output", "json",
        ],
        [
            "ec2", "describe-images", "--owners", "amazon", "--region", "us-east-1",
            "--filters", "Name=name,Values=aws-pcs-sample_ami-*", "--query", "Images[].Name", "--output", "json",
        ],
    ]  # fmt: skip
    for mode, expected in (("fail", None), ("null", []), ("bad-json", None)):
        monkeypatch.setenv("PCS_STUB_MODE", mode)
        assert lib.list_pcs_dlami_families("us-east-1") == expected, mode
        assert lib.list_pcs_sample_ami_families("us-east-1") == expected, mode


def test_newest_pcs_ami_family() -> None:
    assert (
        lib.newest_pcs_ami_family(
            "dlami-base-ubuntu2404",
            ["dlami-base-ubuntu2404", "dlami-base-ubuntu2604", "dlami-base-rocky9"],
        )
        == "dlami-base-ubuntu2604"
    )
    assert lib.newest_pcs_ami_family("al2023", ["al2023", "al2025", "amzn2"]) == "al2025"
    # Even when the pin itself is no longer listed, its line's newest counts.
    assert lib.newest_pcs_ami_family("al2023", ["al2025"]) == "al2025"
    for families in (["amzn2"], ["al2023"], []):
        assert lib.newest_pcs_ami_family("al2023", families) == "", families
    assert (
        lib.newest_pcs_ami_family(
            "dlami-base-ubuntu2404", ["dlami-base-ubuntu2204", "dlami-base-ubuntu2404"]
        )
        == ""
    )
    # A pin that is not a regular-expression-safe stem compares nothing.
    assert lib.newest_pcs_ami_family("bad(2023", ["bad(2025"]) == ""


PCS_PAGE = """<html><body>
<h2>Supported Slurm versions in AWS PCS</h2>
<table><tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th><th>Minimum compatible AWS PCS agent version</th><th>Supported AWS PCS sample AMIs</th></tr>
<tr><td><p>26.05</p></td><td>5/26/2026</td><td>9/10/2026</td><td>11/30/2027</td><td>1.0.0-1</td><td><code>aws-pcs-sample_ami-al2023-x86_64</code> <code>aws-pcs-sample_ami-al2023-arm64</code></td></tr>
<tr><td>25.11</td><td>11/6/2025</td><td>4/9/2026</td><td>5/31/2027</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-al2023-x86_64-slurm-25.11</td></tr>
<tr><td>25.05</td><td>5/29/2025</td><td>10/16/2025</td><td>TBD</td><td>1.0.0-1</td><td>aws-pcs-sample_ami-amzn2-x86_64-slurm-25.05</td></tr>
<tr><td>Note</td><td colspan="5">Starting with 26.05, a single sample AMI supports every Slurm version.</td></tr>
</table>
<h2>Unsupported Slurm versions in AWS PCS</h2>
<table><tr><th>Slurm version</th><th>SchedMD release date</th><th>AWS PCS release date</th><th>AWS PCS EOL date</th></tr>
<tr><td>24.11</td><td>11/29/2024</td><td>5/14/2025</td><td>5/31/2026</td></tr>
<tr><td>24.05</td><td>5/30/2024</td><td>12/18/2024</td><td>2/30/2025</td></tr>
</table></body></html>
"""


def test_fetch_pcs_slurm_versions_reads_both_tables(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = scripted(bin_dir, monkeypatch, "curl", stdout=PCS_PAGE)
    # Nested markup is folded, a non-date EOL cell and an impossible
    # calendar date are empty, and the note row is skipped.
    assert lib.fetch_pcs_slurm_versions() == [
        "26.05|supported|2027-11-30",
        "25.11|supported|2027-05-31",
        "25.05|supported|",
        "24.11|unsupported|2026-05-31",
        "24.05|unsupported|",
    ]
    assert logged(calls) == [
        ["-fsSL", "--max-time", "20", *lib.SCAN_CURL_RETRY, lib.PCS_SLURM_VERSIONS_URL]
    ]


@pytest.mark.parametrize(
    "page",
    [
        "",
        "<html><body><p>Slurm versions in AWS PCS</p><table><tr><td>not a version</td><td>x</td><td>y</td><td>z</td></tr></table></body></html>",
        # A cell closing outside any row and a row outside any table are nothing.
        "</td></tr><tr><td>26.05</td><td>a</td><td>b</td><td>c</td></tr><table><tr><td>26.05</td></tr></table>",
    ],
)
def test_fetch_pcs_slurm_versions_is_empty_without_a_version_table(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    scripted(bin_dir, monkeypatch, "curl", stdout=page, status=22 if not page else 0)
    assert lib.fetch_pcs_slurm_versions() == []


def test_fetch_pcs_slurm_versions_is_empty_for_a_document_the_parser_refuses(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripted(bin_dir, monkeypatch, "curl", stdout="<table>")

    def refuse(self: object, data: str) -> None:
        raise AssertionError("unparseable")

    monkeypatch.setattr(lib._Tables, "feed", refuse)
    assert lib.fetch_pcs_slurm_versions() == []


# ── the HyperPod health-monitoring agent's chart copy ───────────────────────

HMA_MANIFEST = "lambda/kubectl-applier-simple/manifests/51-hyperpod-health-monitoring-agent.yaml"

#: Shaped like the upstream chart's template: not YAML, two DaemonSets, the
#: instance-type expression after another one, quoted items.
HMA_TEMPLATE = """---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: health-monitoring-agent
  namespace: {{ .Values.namespace }}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent
  namespace: {{ .Values.namespace }}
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
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
                      - ml.p5.48xlarge
                      - "ml.g5.xlarge"
                      - ml.g6e.48xlarge
      containers:
        - name: health-monitoring-agent
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: "health-monitoring-agent-non-nvidia"
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values: [ml.trn1.32xlarge, "ml.trn2.48xlarge", ]
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-listless
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: Exists
                  - key: other
                    operator: In
                    values:
                      - not-the-list
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-keyless
spec: {}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-last
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: In
"""


def test_hma_instance_types_reads_each_daemonsets_list() -> None:
    assert lib.hma_instance_types(HMA_TEMPLATE, "health-monitoring-agent") == [
        "ml.p5.48xlarge",
        "ml.g5.xlarge",
        "ml.g6e.48xlarge",
    ]
    assert lib.hma_instance_types(HMA_TEMPLATE, "health-monitoring-agent-non-nvidia") == [
        "ml.trn1.32xlarge",
        "ml.trn2.48xlarge",
    ]
    # An expression without values, no expression at all, a list the file
    # ends before, a DaemonSet that does not exist: nothing.
    for daemonset in (
        "health-monitoring-agent-listless",
        "health-monitoring-agent-keyless",
        "health-monitoring-agent-last",
        "health-monitoring-agent-ghost",
    ):
        assert lib.hma_instance_types(HMA_TEMPLATE, daemonset) == [], daemonset
    # A block list ends at the first line that is not an item.
    assert lib.hma_instance_types(
        "kind: DaemonSet\n  name: a\n  - key: node.kubernetes.io/instance-type\n  values:\n  - ml.a\n  x: y\n  - ml.b\n",
        "a",
    ) == ["ml.a"]


def test_the_committed_agent_manifest_runs_upstreams_daemonsets(in_repo: Path) -> None:
    daemonsets = lib.extract_hma_daemonsets(HMA_MANIFEST)
    assert daemonsets == [
        "health-monitoring-agent",
        "health-monitoring-agent-non-nvidia",
        "health-monitoring-agent-non-accelerated",
    ]
    # The DaemonSets whose upstream lists the scan checks are GCO's NVIDIA
    # and Neuron agents, under the label values GCO gives those nodes.
    from gco.hyperpod_accelerators import AGENT_DAEMONSETS

    assert {
        AGENT_DAEMONSETS[accelerator]: accelerator
        for accelerator in lib.HMA_ACCELERATED_DAEMONSETS.values()
    } == lib.HMA_ACCELERATED_DAEMONSETS
    assert set(lib.HMA_ACCELERATED_DAEMONSETS) < set(daemonsets)
    # They select on the label, so the copy keeps no instance-type list.
    manifest = (in_repo / HMA_MANIFEST).read_text(encoding="utf-8")
    assert all(lib.hma_instance_types(manifest, daemonset) == [] for daemonset in daemonsets)


def test_extract_hma_catalog_families_reads_the_families_by_path(
    in_repo: Path, tmp_path: Path
) -> None:
    catalog = write(
        tmp_path / "accelerator_catalog.json",
        json.dumps(
            {
                "families": {
                    "g5": {"accelerator": "nvidia", "lifecycle": "active"},
                    "trn1": {"accelerator": "neuron"},
                    "odd": {"accelerator": 3},
                    "bare": "nvidia",
                }
            }
        ),
    )
    # A family without a string accelerator is left out.
    assert lib.extract_hma_catalog_families(catalog) == {"g5": "nvidia", "trn1": "neuron"}
    for text in ("{not json", "[]", '{"families": ["g5"]}', '{"other": {}}'):
        catalog.write_text(text, encoding="utf-8")
        assert lib.extract_hma_catalog_families(catalog) == {}, text
    assert lib.extract_hma_catalog_families(tmp_path / "missing.json") == {}
    committed = lib.extract_hma_catalog_families()
    assert committed and set(committed.values()) == {"nvidia", "neuron"}
    assert committed["p6-b200"] == "nvidia" and committed["trn2"] == "neuron"


def test_hma_instance_family_parses_as_the_hyperpod_label_does(in_repo: Path) -> None:
    from gco.hyperpod_accelerators import instance_family

    types = [
        "ml.g5.8xlarge",
        "ml.p6-b200.48xlarge",
        "ml.p6e-gb200.36xlarge",
        "g6e.xlarge",
        "ml.inf2",
        "",
        *(f"ml.{family}.48xlarge" for family in lib.extract_hma_catalog_families()),
    ]
    for instance_type in types:
        assert lib.hma_instance_family(instance_type) == instance_family(instance_type)
    assert lib.hma_instance_family("ml.p6-b200.48xlarge") == "p6-b200"


#: Shaped like the upstream template since the 1.0.3557.0 agent release: the
#: lists come from the values file, and a third DaemonSet excludes both.
HMA_VALUES_TEMPLATE = """---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
                      {{- toYaml .Values.nvidiaInstanceTypes | nindent 22 }}
      containers:
        - name: health-monitoring-agent
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-non-nvidia
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: node.kubernetes.io/instance-type
                    operator: In
                    values:
                      {{- toYaml .Values.missingInstanceTypes | nindent 22 }}
---
apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: health-monitoring-agent-non-accelerated
spec:
  template:
    spec:
      affinity:
        nodeAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
            nodeSelectorTerms:
              - matchExpressions:
                  - key: sagemaker.amazonaws.com/compute-type
                    operator: In
                    values:
                      - hyperpod
                  - key: node.kubernetes.io/instance-type
                    operator: NotIn
                    values:
                      {{- toYaml (concat .Values.nvidiaInstanceTypes .Values.neuronInstanceTypes) | nindent 22 }}
"""

HMA_VALUES = """namespace: "aws-hyperpod"
# Instance types that run the health-monitoring-agent DaemonSet (NVIDIA GPUs).
nvidiaInstanceTypes:
  - ml.p5.48xlarge
  - ml.g5.xlarge
neuronInstanceTypes:
  - ml.trn1.32xlarge
notAList: ml.p5.48xlarge
"""


def test_a_list_the_template_takes_from_the_values_file_is_read_there() -> None:
    assert lib.hma_instance_types(HMA_VALUES_TEMPLATE, "health-monitoring-agent", HMA_VALUES) == [
        "ml.p5.48xlarge",
        "ml.g5.xlarge",
    ]
    # A key the values file lacks, no values file, and an expression the scan
    # does not evaluate (the non-accelerated DaemonSet's): nothing.
    assert (
        lib.hma_instance_types(
            HMA_VALUES_TEMPLATE, "health-monitoring-agent-non-nvidia", HMA_VALUES
        )
        == []
    )
    assert lib.hma_instance_types(HMA_VALUES_TEMPLATE, "health-monitoring-agent") == []
    assert (
        lib.hma_instance_types(
            HMA_VALUES_TEMPLATE, "health-monitoring-agent-non-accelerated", HMA_VALUES
        )
        == []
    )


def test_hma_values_list_reads_one_top_level_list_of_strings() -> None:
    assert lib.hma_values_list(HMA_VALUES, "neuronInstanceTypes") == ["ml.trn1.32xlarge"]
    assert lib.hma_values_list(HMA_VALUES, "notAList") == []
    assert lib.hma_values_list(HMA_VALUES, "absent") == []
    assert lib.hma_values_list("- nvidiaInstanceTypes\n", "nvidiaInstanceTypes") == []
    assert lib.hma_values_list("key: [unclosed\n", "key") == []
    assert lib.hma_values_list("key:\n  - ml.a\n  - 3\n  - {x: y}\n", "key") == ["ml.a"]


def test_hma_daemonsets_names_each_daemonset_in_file_order(tmp_path: Path) -> None:
    assert lib.hma_daemonsets(HMA_VALUES_TEMPLATE) == [
        "health-monitoring-agent",
        "health-monitoring-agent-non-nvidia",
        "health-monitoring-agent-non-accelerated",
    ]
    # Other kinds are not listed, and neither is a DaemonSet whose name the
    # scan cannot find (it reads the metadata name two spaces in).
    template = write(tmp_path / "template.yaml", HMA_TEMPLATE)
    assert lib.extract_hma_daemonsets(template) == [
        "health-monitoring-agent",
        "health-monitoring-agent-non-nvidia",
        "health-monitoring-agent-listless",
        "health-monitoring-agent-keyless",
        "health-monitoring-agent-last",
    ]
    assert lib.hma_daemonsets("kind: DaemonSet\nmetadata:\n    name: nested\n") == []
    assert lib.extract_hma_daemonsets(tmp_path / "missing.yaml") == []


def test_extract_hma_default_tag(tmp_path: Path) -> None:
    helpers = write(
        tmp_path / "_helpers.tpl",
        '{{- define "health-monitoring-agent.imageUri" -}}\n'
        '{{- $imageTag := .Values.imageTag | default "1.0.2710.0_1.0.501.0" -}}\n{{- end }}\n',
    )
    assert lib.extract_hma_default_tag(helpers) == "1.0.2710.0_1.0.501.0"
    helpers.write_text("{{- $imageTag := .Values.imageTag -}}\n", encoding="utf-8")
    assert lib.extract_hma_default_tag(helpers) == ""
    assert lib.extract_hma_default_tag(tmp_path / "missing.tpl") == ""


def test_extract_hma_readme_regions_takes_the_first_matching_mention(tmp_path: Path) -> None:
    uri = "dkr.ecr.{0}.amazonaws.com/hyperpod-health-monitoring-agent:1.0.2710.0_1.0.501.0"
    readme = write(
        tmp_path / "readme.md",
        "- **Supported Regions and their ECR URIs**:\n  ```\n"
        f"  us-east-1 (US East (N. Virginia)):      111122223333.{uri.format('us-east-1')}\n"
        f"  eu-west-1 (Europe (Ireland)):           444455556666.{uri.format('eu-west-1')}\n"
        f"  us-east-1 (US East (N. Virginia)):      999999999999.{uri.format('us-east-1')}\n"
        f"  us-west-2 (US West (Oregon)):           111122223333.{uri.format('eu-west-1')}\n"
        "  ```\n"
        f"  helm install hma 111122223333.{uri.format('us-east-1')}\n",
    )
    # The repeated Region and the row whose URI names another Region drop out.
    assert lib.extract_hma_readme_regions(readme) == [
        "us-east-1|111122223333|1.0.2710.0_1.0.501.0",
        "eu-west-1|444455556666|1.0.2710.0_1.0.501.0",
    ]
    readme.write_text("# HyperPod Helm chart\n", encoding="utf-8")
    assert lib.extract_hma_readme_regions(readme) == []
    assert lib.extract_hma_readme_regions(tmp_path / "missing.md") == []


def test_extract_hma_region_accounts_reads_the_mapping_without_importing(
    in_repo: Path, tmp_path: Path
) -> None:
    module = write(
        tmp_path / "hyperpod_config.py",
        "from gco.config import load  # not importable here\n"
        'HEALTH_MONITORING_AGENT_TAG = "1.0.2710.0_1.0.501.0"\n'
        "HEALTH_MONITORING_AGENT_ACCOUNTS: Mapping[str, str] = {\n"
        '    "us-east-1": "111122223333",  # trailing comment\n'
        '    "us-gov-west-1": "444455556666",\n'
        "}\n"
        'OTHER_ACCOUNTS = {"eu-west-1": "777788889999"}\n',
    )
    assert lib.extract_hma_region_accounts(module) == [
        "us-east-1|111122223333",
        "us-gov-west-1|444455556666",
    ]
    module.write_text('HEALTH_MONITORING_AGENT_TAG = "1.0.0.0_1.0.0.0"\n', encoding="utf-8")
    assert lib.extract_hma_region_accounts(module) == []
    assert lib.extract_hma_region_accounts(tmp_path / "missing.py") == []
    committed = lib.extract_hma_region_accounts()
    assert any(row.startswith("us-east-1|") for row in committed)
    for row in committed:
        region, account = row.split("|")
        assert re.fullmatch(r"[a-z]{2}(-gov)?-[a-z]+-\d+", region) and re.fullmatch(
            r"\d{12}", account
        )
    tag = lib.extract_python_string_constant(
        "HEALTH_MONITORING_AGENT_TAG", "gco/hyperpod_config.py"
    )
    assert re.fullmatch(r"[0-9][0-9._]+", tag)


def test_fetch_hma_upstream_file_reads_one_raw_chart_file_per_name(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = lib.HMA_UPSTREAM_RAW_BASE_DEFAULT
    monkeypatch.delenv("HMA_UPSTREAM_RAW_BASE", raising=False)
    files = ("health-monitoring-agent.yaml", "values.yaml", "_helpers.tpl", "readme.md")
    answer(monkeypatch, **{name.replace(".", "__"): f"body of {name}\r\n" for name in files})
    assert lib.fetch_hma_upstream_file("template") == "body of health-monitoring-agent.yaml\n"
    assert lib.fetch_hma_upstream_file("values") == "body of values.yaml\n"
    assert lib.fetch_hma_upstream_file("helpers") == "body of _helpers.tpl\n"
    assert lib.fetch_hma_upstream_file("readme") == "body of readme.md\n"
    assert [call[-1] for call in logged(url_curl)] == [
        f"{base}/HyperPodHelmChart/charts/health-monitoring-agent/templates/health-monitoring-agent.yaml",
        f"{base}/HyperPodHelmChart/charts/health-monitoring-agent/values.yaml",
        f"{base}/HyperPodHelmChart/charts/health-monitoring-agent/templates/_helpers.tpl",
        f"{base}/readme.md",
    ]
    assert logged(url_curl)[0][:-1] == ["-fsSL", "--max-time", "20", *lib.SCAN_CURL_RETRY]
    assert lib.fetch_hma_upstream_file("chart") is None
    answer(monkeypatch)
    assert lib.fetch_hma_upstream_file("template") is None
    # A fork can point the lookup elsewhere.
    monkeypatch.setenv("HMA_UPSTREAM_RAW_BASE", "https://example.invalid/chart")
    answer(monkeypatch, readme__md="fork readme")
    assert lib.fetch_hma_upstream_file("readme") == "fork readme"
    assert logged(url_curl)[-1][-1] == "https://example.invalid/chart/readme.md"


# ── deprecated, archived and yanked packages ────────────────────────────────

#: Shaped like pip-compile's output: one-line and listed ``# via`` comments,
#: the ``(pyproject.toml)`` origin note, a marker, an extra, a stray comment
#: before the first pin and the trailing unsafe-packages block.
PIP_COMPILE_LOCK = """#
# This file is autogenerated by pip-compile with Python 3.14
#
    # via nothing-before-the-first-pin
boto3==1.44.15
    # via
    #   gco-cli
    #   gco-cli (pyproject.toml)
    #   moto
docutils==0.23.1
    # via rich-rst
exceptiongroup==1.3.1 ; python_version < "3.11"
    # via anyio
uvicorn[standard]==0.40.0

# The following packages are considered to be unsafe in a requirements file:
# pip
"""


def test_locked_python_pins_reads_each_pin_and_what_pulls_it_in(tmp_path: Path) -> None:
    lock = write(tmp_path / "requirements-lock.txt", PIP_COMPILE_LOCK)
    assert lib.locked_python_pins(lock) == [
        ("boto3", "1.44.15", ["gco-cli", "moto"]),
        ("docutils", "0.23.1", ["rich-rst"]),
        ("exceptiongroup", "1.3.1", ["anyio"]),
        ("uvicorn", "0.40.0", []),
    ]
    assert lib.locked_python_pins(tmp_path / "missing.txt") == []


def test_the_committed_lockfiles_parse_into_pins_and_packages(in_repo: Path) -> None:
    pins = lib.locked_python_pins()
    assert len(pins) > 100
    assert all(version and parents for _, version, parents in pins)
    for directory in lib.list_npm_package_dirs("."):
        packages = lib.locked_npm_packages(Path(directory, "package-lock.json"))
        assert packages and any(direct for *_, direct in packages), directory


def test_pypi_simple_page_asks_for_the_json_form_compressed(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, **{"/simple/rich-rst/": '{"files": []}'})
    assert lib.pypi_simple_page("Rich_RST").stdout == '{"files": []}'
    assert logged(url_curl) == [
        [
            "-fsSL",
            "--compressed",
            "-H",
            "Accept: application/vnd.pypi.simple.v1+json",
            "--max-time",
            "30",
            *lib.SCAN_CURL_RETRY,
            "https://pypi.org/simple/rich-rst/",
        ]
    ]


@pytest.mark.parametrize(
    ("filename", "version"),
    [
        ("docutils-0.23.1-py3-none-any.whl", "0.23.1"),
        ("pydantic_core-2.41.5-cp314-cp314-manylinux_2_17_x86_64.whl", "2.41.5"),
        ("pkg-1.0-1-py3-none-any.whl", "1.0"),
        ("Pkg-1.0RC1-py3-none-any.whl", "1.0rc1"),
        ("docutils-0.23.1.tar.gz", "0.23.1"),
        ("python-dateutil-2.9.0.zip", "2.9.0"),
        ("Pillow-13.0.0.tar.bz2", "13.0.0"),
        ("pkg-2.0.tgz", "2.0"),
        ("nameless.tar.gz", ""),
        ("pkg-1.0.egg", ""),
        ("bad.whl", ""),
    ],
)
def test_dist_file_version_reads_wheels_and_sdists(filename: str, version: str) -> None:
    assert lib.dist_file_version(filename) == version


def _simple_page(**fields: Any) -> str:
    return json.dumps({"meta": {"api-version": "1.4"}, "name": "pkg", **fields})


@pytest.mark.parametrize(
    ("page", "status"),
    [
        # PEP 792 statuses, with and without a reason, and a page naming none.
        (
            _simple_page(
                **{"project-status": {"status": "archived", "reason": "moved to pkg-ng"}},
                files=[{"filename": "pkg-1.0.tar.gz", "yanked": False}],
            ),
            ("archived", "moved to pkg-ng", None),
        ),
        (_simple_page(files=[{"filename": "pkg-1.0.tar.gz"}]), ("active", "", None)),
        (
            _simple_page(**{"project-status": {"status": "quarantined"}}, files=[]),
            ("quarantined", "", None),
        ),
        (
            _simple_page(**{"project-status": "archived"}, files=[]),
            ("active", "", None),
        ),
        # PEP 592: every file of the pinned release yanked, with a reason,
        # without one (true, or an empty string), or only some of them.
        (
            _simple_page(
                files=[
                    {"filename": "pkg-1.0.tar.gz", "yanked": True},
                    {"filename": "pkg-1.0-py3-none-any.whl", "yanked": "broken metadata"},
                    {"filename": "pkg-1.1.tar.gz", "yanked": False},
                ]
            ),
            ("active", "", "broken metadata"),
        ),
        (
            _simple_page(files=[{"filename": "pkg-1.0.tar.gz", "yanked": True}]),
            ("active", "", ""),
        ),
        (
            _simple_page(files=[{"filename": "pkg-1.0.tar.gz", "yanked": ""}]),
            ("active", "", ""),
        ),
        (
            _simple_page(
                files=[
                    {"filename": "pkg-1.0.tar.gz", "yanked": "broken"},
                    {"filename": "pkg-1.0-py3-none-any.whl", "yanked": False},
                ]
            ),
            ("active", "", None),
        ),
        # Another release yanked, and entries that name no file of the pin.
        (
            _simple_page(
                files=[{"filename": "pkg-0.9.tar.gz", "yanked": True}, "pkg-1.0.tar.gz", {}]
            ),
            ("active", "", None),
        ),
        # Not a Simple API page.
        ("<html></html>", None),
        ("[]", None),
        (_simple_page(files={"pkg-1.0.tar.gz": {}}), None),
    ],
)
def test_pypi_release_status_reads_the_project_status_and_a_yanked_release(
    page: str, status: tuple[str, str, str | None] | None
) -> None:
    assert lib.pypi_release_status(page, "1.0") == status


#: Shaped like a v3 package-lock.json: direct, scoped, aliased, nested and
#: duplicated installs, and every entry the registry lookup must skip.
NPM_LOCK = {
    "name": "tooling",
    "lockfileVersion": 3,
    "packages": {
        "": {
            "name": "tooling",
            "dependencies": {"@scope/pkg": "1.0.0"},
            "devDependencies": {"aws-cdk": "2.1149.0", "alias": "npm:real@1.0.0"},
            "optionalDependencies": ["not", "a", "map"],
        },
        # A nested copy at the direct version, read before the top-level one.
        "node_modules/z/node_modules/aws-cdk": {
            "version": "2.1149.0",
            "resolved": "https://registry.npmjs.org/aws-cdk/-/aws-cdk-2.1149.0.tgz",
        },
        "node_modules/aws-cdk": {
            "version": "2.1149.0",
            "resolved": "https://registry.npmjs.org/aws-cdk/-/aws-cdk-2.1149.0.tgz",
            "dev": True,
        },
        "node_modules/@scope/pkg": {
            "version": "1.0.0",
            "resolved": "https://registry.npmjs.org/@scope/pkg/-/pkg-1.0.0.tgz",
        },
        "node_modules/alias": {
            "name": "real",
            "version": "1.0.0",
            "resolved": "https://registry.npmjs.org/real/-/real-1.0.0.tgz",
        },
        "node_modules/a": {"version": "1.0.0"},
        "node_modules/b/node_modules/aws-cdk": {"version": "2.0.0"},
        "node_modules/c/node_modules/a": {"version": "1.0.0"},
        "node_modules/unnamed": {"name": "", "version": "3.0.0"},
        "node_modules/linked": {"link": True, "resolved": "packages/linked"},
        "node_modules/bundled": {"version": "1.0.0", "inBundle": True},
        "node_modules/from-git": {
            "version": "1.0.0",
            "resolved": "git+ssh://git@github.com/example/from-git.git#0123456",
        },
        "node_modules/unversioned": {"resolved": "https://registry.npmjs.org/x"},
        "node_modules/numeric": {"version": 3},
        "node_modules/odd": "not an entry",
    },
}


def test_locked_npm_packages_lists_each_registry_install_once(tmp_path: Path) -> None:
    lock = write(tmp_path / "package-lock.json", json.dumps(NPM_LOCK))
    assert lib.locked_npm_packages(lock) == [
        ("aws-cdk", "2.1149.0", True),
        ("@scope/pkg", "1.0.0", True),
        ("real", "1.0.0", True),
        ("a", "1.0.0", False),
        ("aws-cdk", "2.0.0", False),
        ("unnamed", "3.0.0", False),
    ]
    # No root entry: nothing is direct.
    rootless = {"packages": {"node_modules/a": {"version": "1.0.0"}}}
    assert lib.locked_npm_packages(write(lock, json.dumps(rootless))) == [("a", "1.0.0", False)]


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"packages": []}'])
def test_a_package_lock_without_the_packages_map_cannot_be_read(tmp_path: Path, text: str) -> None:
    assert lib.locked_npm_packages(write(tmp_path / "package-lock.json", text)) is None
    assert lib.locked_npm_packages(tmp_path / "missing.json") is None


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            '{"version": "2.88.2", "deprecated": "request has been deprecated"}',
            "request has been deprecated",
        ),
        ('{"version": "1.0.0"}', ""),
        ('{"version": "1.0.0", "deprecated": ""}', ""),
        ('{"version": "1.0.0", "deprecated": false}', ""),
        ('{"version": "1.0.0", "deprecated": true}', "deprecated"),
        ('{"error": "Not found"}', None),
        ("[]", None),
        ("not json", None),
    ],
)
def test_npm_deprecation_reads_one_version_documents_message(
    body: str, message: str | None
) -> None:
    assert lib.npm_deprecation(body) == message


@pytest.mark.parametrize(
    ("text", "deprecated"),
    [
        ("apiVersion: v2\nname: x\nversion: 1.41.3\ndeprecated: true\n", True),
        ("apiVersion: v2\nname: x\nversion: 1.0.0\n", False),
        ("apiVersion: v2\nversion: 1.0.0\ndeprecated: false\n", False),
        ('apiVersion: v2\nversion: 1.0.0\ndeprecated: "true"\n', False),
        ("apiVersion: v2\nname: x\n", None),
        ("- not\n- a chart\n", None),
        ("version: [unclosed\n", None),
    ],
)
def test_chart_deprecated_reads_the_flag_of_a_chart_yaml(
    text: str, deprecated: bool | None
) -> None:
    assert lib.chart_deprecated(text) is deprecated


def test_row_text_keeps_one_cell_on_one_line_without_pipes() -> None:
    assert lib.row_text("use x | or y\n  instead") == "use x / or y instead"
    long = lib.row_text("word " * 100)
    assert len(long) == 160 and long.endswith("…")
    assert lib.row_text("abcdef", limit=4) == "abc…"


# ── the command line the workflow steps run ─────────────────────────────────


def test_main_helm_installer_pins_prints_github_env_lines(
    in_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lib.main(["helm-installer-pins"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split("=", 1)[0] for line in lines] == [
        "HELM_VERSION",
        "HELM_SHA256",
        "KUBECTL_VERSION",
        "KUBECTL_SHA256",
    ]
    assert re.fullmatch(r"HELM_VERSION=v\d+\.\d+\.\d+", lines[0])


def test_main_helm_installer_pins_of_a_missing_dockerfile_prints_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lib.main(["helm-installer-pins", str(tmp_path / "Dockerfile")]) == 0
    assert capsys.readouterr().out == ""


def test_main_npm_commands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = npm_fixture(tmp_path / "repo")
    assert lib.main(["npm-package-dirs", str(root)]) == 0
    assert capsys.readouterr().out == "lambda/proxy\n.\n"
    assert lib.main(["npm-package-management", str(root)]) == 1
    assert (
        capsys.readouterr().out.splitlines()[0]
        == "lambda/proxy/package.json|missing package-lock.json"
    )
    managed = write(tmp_path / "managed/package.json", '{"packageManager": "npm@1.2.3"}').parent
    write(managed / "package-lock.json", "{}")
    write(managed / "deps.yml", "updates:\n  - package-ecosystem: npm\n    directory: /\n")
    assert lib.main(["npm-package-management", str(managed), "deps.yml"]) == 0
    assert capsys.readouterr().out == ""


def test_the_library_runs_as_a_script_for_the_workflow_steps(in_repo: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "lib_dependency_scan.py"), "npm-package-dirs"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "." in result.stdout.splitlines()
    refused = subprocess.run(
        [sys.executable, str(SCRIPTS / "lib_dependency_scan.py"), "no-such-command"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 2 and "invalid choice" in refused.stderr


# ── the remaining edges: tool wrappers, jq-like readers, odd inputs ─────────


def test_the_skopeo_and_helm_wrappers_carry_their_retries(
    bin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skopeo_calls = scripted(bin_dir, monkeypatch, "skopeo", stdout="tags")
    assert lib.skopeo("list-tags", "docker://busybox") == lib.Completed(0, "tags", "")
    assert logged(skopeo_calls) == [["list-tags", "--retry-times", "3", "docker://busybox"]]
    helm_calls = scripted(bin_dir, monkeypatch, "helm", status=1)
    assert lib.helm("show", "chart", "oci://example") == lib.Completed(1)
    assert logged(helm_calls) == [["show", "chart", "oci://example"]] * 3


def test_json_values_reads_a_whitespace_separated_stream() -> None:
    assert lib.json_values("") == []
    assert lib.json_values(' {"a": 1}\n[2] "x"\t null ') == [{"a": 1}, [2], "x", None]
    assert lib.json_values('{"a": 1} {') is None


def test_raw_output_prints_like_jq_minus_r() -> None:
    assert [lib.raw_output(value) for value in ("text", True, None, 3, 1.5)] == [
        "text",
        "true",
        "null",
        "3",
        "1.5",
    ]
    assert lib.raw_output({"a": ["é"]}) == '{\n  "a": [\n    "é"\n  ]\n}'


def test_json_lookup_follows_jq_alternative_rules() -> None:
    assert lib.json_lookup('{"a": {"b": "x"}}\n{"a": {"b": false}}\n{"a": null}', "a", "b") == (
        True,
        "x",
    )
    assert lib.json_lookup('{"a": {"b": 2}} {"a": {"b": [1]}}', "a", "b") == (True, "2\n[\n  1\n]")
    assert lib.json_lookup("not json", "a") == (False, "")
    # A step into a value that is not an object stops jq with what it printed.
    assert lib.json_lookup('{"a": "x"} {"a": [1]}', "a") == (True, "x\n[\n  1\n]")
    assert lib.json_lookup('{"a": {"b": "x"}} {"a": [1]}', "a", "b") == (False, "x")
    assert lib.json_lookup_value('{"a": [1]}', "a", "b") == ""
    assert lib.json_lookup_value('{"a": {"b": "y"}}', "a", "b") == "y"


def test_iterate_and_iterate_or_empty() -> None:
    assert lib.iterate([1, 2]) == [1, 2]
    assert lib.iterate({"a": 1}) == [1]
    with pytest.raises(lib.JsonFilterError):
        lib.iterate("x")
    assert lib.iterate_or_empty(None) == [] and lib.iterate_or_empty(False) == []
    assert lib.iterate_or_empty({"a": 1}) == [1] and lib.iterate_or_empty([3]) == [3]
    with pytest.raises(lib.JsonFilterError):
        lib.iterate_or_empty(5)
    with pytest.raises(lib.JsonFilterError):
        lib.json_field([1], "a")
    assert lib.json_field(None, "a") is None
    assert lib.universal_newlines("a\r\nb\rc\n") == "a\nb\nc\n"


def test_newer_same_variant_tag_keeps_the_best_candidate_seen() -> None:
    assert (
        lib.newer_same_variant_tag("1.0-slim", ["1.2-slim", "1.1-slim", "1.2-slim"]) == "1.2-slim"
    )


def test_extract_aurora_versions_is_empty_when_the_constants_file_lacks_the_pin(tree: Path) -> None:
    shadowed_tree(tree)
    write(tree / "constants.py", 'SOMETHING_ELSE = "16.6"\n')
    assert lib.extract_aurora_versions(tree / "regional_stack.py") == []


def test_extract_eks_addons_reads_constants_without_a_kube_proxy_mapping(tree: Path) -> None:
    shadowed_tree(tree)
    write(tree / "constants.py", 'EKS_ADDON_VPC_CNI = "v1.23.2-eksbuild.99"\n')
    assert lib.extract_eks_addons(tree / "regional_stack.py", "1.36") == [
        "vpc-cni|v1.23.2-eksbuild.99"
    ]


def test_a_keyword_argument_at_column_zero_is_not_a_constant(tmp_path: Path) -> None:
    # Inside an open call the "assignment" never closes its logical line at
    # depth zero; the reader takes everything to the end and refuses it.
    module = write(tmp_path / "m.py", 'CALL(\nIMAGE = "x")\nOTHER = 1\n')
    assert lib.extract_python_string_constant("IMAGE", module) == ""


def test_a_constants_module_that_cannot_be_read_has_no_constants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = write(tmp_path / "m.py", 'IMAGE = "x"\n')
    real = Path.read_text

    def refuse(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == module:
            raise PermissionError(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    assert lib.extract_python_string_constant("IMAGE", module) == ""


def test_a_block_values_list_may_run_to_the_end_of_its_document() -> None:
    text = "kind: DaemonSet\n  name: a\n  - key: node.kubernetes.io/instance-type\n    values:\n      - ml.a\n      - ml.b\n"
    assert lib.hma_instance_types(text, "a") == ["ml.a", "ml.b"]


def test_a_dependabot_npm_entry_without_a_directory_counts_for_nothing(tmp_path: Path) -> None:
    write(tmp_path / "package.json", '{"packageManager": "npm@1.2.3"}')
    write(tmp_path / "package-lock.json", "{}")
    write(
        tmp_path / ".github/dependabot.yml",
        "updates:\n  - package-ecosystem: npm\n    schedule: {}\n",
    )
    assert lib.check_npm_package_management(tmp_path) == [
        "package.json|missing Dependabot npm entry for /"
    ]


# ── deliberate holds ────────────────────────────────────────────────────────


def _hold(**overrides: str) -> Any:
    values = {
        "surface": "Docker Images",
        "subject": "python",
        "version": "3.15",
        "reason": "Held on purpose.",
        "clears_when": "Take it later.",
    }
    return lib.Hold(**{**values, **overrides})


def test_a_hold_covers_its_version_and_every_release_of_it_on_a_version_boundary() -> None:
    hold = _hold()
    for offered in ("3.15", "3.15.3-slim", "3.15rc1", "3.15-slim"):
        assert hold.covers(offered), offered
    for offered in ("3.150", "3.14.11-slim", "3.1", "", "v3.15"):
        assert not hold.covers(offered), offered
    assert _hold(version="PYTHON_3_15").covers("PYTHON_3_15")
    assert not _hold(version="global.moonshotai.kimi-k3.1").covers("global.moonshotai.kimi-k3.10")


def test_a_hold_records_its_fields_with_absent_ones_as_null() -> None:
    assert _hold(review_by="2027-01-31", docs="docs/MAINTENANCE.md#python-315").record() == {
        "version": "3.15",
        "reason": "Held on purpose.",
        "clears_when": "Take it later.",
        "review_by": "2027-01-31",
        "docs": "docs/MAINTENANCE.md#python-315",
        "source": "registry",
    }
    assert _hold(source="toolchain").record()["review_by"] is None
    assert _hold().record()["docs"] is None


HOLD_ENTRY = """  - surface: Docker Images
    subject: python
    version: "3.15"
    reason: Held on purpose.
    clears_when: Take it later.
    docs: docs/MAINTENANCE.md#python-315
    review_by: 2027-01-31
"""


def test_parse_dependency_holds_reads_each_entry_and_normalises_the_date() -> None:
    text = (
        "holds:\n"
        + HOLD_ENTRY
        + HOLD_ENTRY.replace('"3.15"', '"3.16"')
        .replace("review_by: 2027-01-31", 'review_by: "2027-02-28"')
        .replace("    docs: docs/MAINTENANCE.md#python-315\n", "")
    )
    holds, problems = lib.parse_dependency_holds(text)
    assert problems == []
    assert [(hold.version, hold.review_by, hold.docs) for hold in holds] == [
        ("3.15", "2027-01-31", "docs/MAINTENANCE.md#python-315"),
        ("3.16", "2027-02-28", ""),
    ]
    assert holds[0].source == "registry"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("holds: [\n", "is not valid YAML"),
        ("- 1\n", "must be a mapping with one key, holds, whose value is a list of entries"),
        ("holds: {}\n", "must be a mapping with one key, holds, whose value is a list of entries"),
        (
            "holds: []\nextra: 1\n",
            "must be a mapping with one key, holds, whose value is a list of entries",
        ),
    ],
)
def test_parse_dependency_holds_refuses_a_document_of_another_shape(
    text: str, problem: str
) -> None:
    assert lib.parse_dependency_holds(text) == ([], [problem])


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("  - surface: Docker Images\n", "  - surface: Docker Images\n    owner: me\n", "has unknown keys: owner"),
        ("    subject: python\n", "", "subject must be a non-empty, one-line string"),
        ("    subject: python\n", '    subject: ""\n', "subject must be a non-empty, one-line string"),
        ('    version: "3.15"\n', "    version: 3.15\n", "version must be a non-empty, one-line string"),
        ("    reason: Held on purpose.\n", '    reason: "one\\ntwo"\n', "reason must be a non-empty, one-line string"),
        ("    review_by: 2027-01-31\n", "", "review_by must be an ISO date (YYYY-MM-DD)"),
        ("    review_by: 2027-01-31\n", "    review_by: soon\n", "review_by must be an ISO date (YYYY-MM-DD)"),
        ("    review_by: 2027-01-31\n", '    review_by: "2027-02-30"\n', "review_by must be an ISO date (YYYY-MM-DD)"),
        ("    review_by: 2027-01-31\n", "    review_by: 2027-01-31 10:00:00\n", "review_by must be an ISO date (YYYY-MM-DD)"),
        ("    docs: docs/MAINTENANCE.md#python-315\n", "    docs: docs/MAINTENANCE.md\n", "docs must be a repository path with an anchor"),
        ("    docs: docs/MAINTENANCE.md#python-315\n", "    docs: 7\n", "docs must be a non-empty, one-line string"),
    ],
)  # fmt: skip
def test_parse_dependency_holds_names_the_entry_that_is_not_a_hold_and_keeps_the_rest(
    old: str, new: str, problem: str
) -> None:
    assert old in HOLD_ENTRY
    broken = HOLD_ENTRY.replace(old, new)
    holds, problems = lib.parse_dependency_holds("holds:\n" + broken + HOLD_ENTRY)
    assert [hold.version for hold in holds] == ["3.15"]
    assert len(problems) == 1 and problems[0].startswith(f"entry 1 {problem}"), problems


def test_parse_dependency_holds_refuses_an_entry_that_is_not_a_mapping_or_repeats_a_hold() -> None:
    holds, problems = lib.parse_dependency_holds(
        "holds:\n  - just text\n" + HOLD_ENTRY + HOLD_ENTRY
    )
    assert len(holds) == 1
    assert problems == ["entry 1 is not a mapping", "entry 3 repeats the hold of python 3.15"]


def test_load_dependency_holds_reads_the_registry_or_nothing(tmp_path: Path) -> None:
    assert lib.load_dependency_holds(tmp_path / "absent.yaml") == ([], [])
    registry = write(tmp_path / "holds.yaml", "holds:\n" + HOLD_ENTRY)
    holds, problems = lib.load_dependency_holds(registry)
    assert (len(holds), problems) == (1, [])
    registry.write_bytes(b"\xff\xfe")
    assert lib.load_dependency_holds(registry) == ([], ["cannot be read as UTF-8 text"])


def test_the_committed_hold_registry_parses_without_a_problem(in_repo: Path) -> None:
    holds, problems = lib.load_dependency_holds()
    assert problems == []
    assert holds and lib.DEPENDENCY_HOLDS == ".github/config/dependency-holds.yaml"


# ── engine versions the toolchain accepts ───────────────────────────────────


def _cfn_lint_rule(engine: str, versions: list[str]) -> dict[str, Any]:
    return {
        "if": {"properties": {"Engine": {"const": engine}}},
        "then": {"properties": {"EngineVersion": {"enum": versions}}},
    }


def test_engine_versions_of_reads_cfn_lint_and_the_compiled_validator_form() -> None:
    retired = {
        "if": {"properties": {"Engine": {"const": "aurora-postgresql"}, "EngineVersion": {"enum": ["9.6"]}}},
        "then": False,
    }  # fmt: skip
    cfn_lint = {
        "allOf": [_cfn_lint_rule("aurora-mysql", ["8.0"]), retired, _cfn_lint_rule("aurora-postgresql", ["17.11", 17])]
    }  # fmt: skip
    assert lib.engine_versions_of(cfn_lint, "aurora-postgresql") == ["17.11", "17"]
    compiled = {
        "type_name": "AWS::RDS::DBCluster",
        "all_of": [
            "a string beside the rules",
            {"if_then_else": [{"condition": {"properties": {"Engine": {"const": "aurora-postgresql"}}},
                               "then_schema": {"properties": {"EngineVersion": {"enum": ["17.11"]}}}}]},
        ],
    }  # fmt: skip
    assert lib.engine_versions_of(compiled, "aurora-postgresql") == ["17.11"]
    assert lib.engine_versions_of({"allOf": [retired]}, "aurora-postgresql") is None
    assert lib.engine_versions_of([cfn_lint], "neptune") is None


def test_cfn_lint_engine_versions_reads_the_file_at_the_release_tag(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = "aws_rds_dbcluster/engine_version.json"
    answer(monkeypatch, **{suffix: {"allOf": [_cfn_lint_rule("aurora-postgresql", ["17.11"])]}})
    assert lib.cfn_lint_engine_versions("1.64.0") == ["17.11"]
    assert lib.cfn_lint_engine_versions("v1.65.0", "aurora-mysql") is None
    urls = [call[-1] for call in logged(url_curl)]
    assert urls == [
        "https://raw.githubusercontent.com/aws-cloudformation/cfn-lint/v1.64.0/"
        + lib.CFN_LINT_ENGINE_VERSIONS,
        "https://raw.githubusercontent.com/aws-cloudformation/cfn-lint/v1.65.0/"
        + lib.CFN_LINT_ENGINE_VERSIONS,
    ]
    assert logged(url_curl)[0][:3] == ["-fsSL", "--max-time", "15"]
    answer(monkeypatch, **{suffix: "<html>moved</html>"})
    assert lib.cfn_lint_engine_versions("1.64.0") is None
    answer(monkeypatch)
    assert lib.cfn_lint_engine_versions("1.64.0") is None


def test_cfn_lint_release_tags_lists_published_releases_newest_first(
    github: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github_mode(monkeypatch, "ok")
    releases = [
        {"tag_name": "v1.66.0rc1", "prerelease": True},
        {"tag_name": "v1.65.1", "draft": True},
        {"tag_name": "v1.65.0"},
        {"tag_name": 7},
        "not a release",
        {"tag_name": "v1.64.0", "draft": False, "prerelease": False},
    ]
    monkeypatch.setenv("FAKE_GITHUB_BODY", json.dumps(releases))
    assert lib.cfn_lint_release_tags(3) == ["v1.65.0", "v1.64.0"]
    assert github.read_text(encoding="utf-8").split()[-1] == (
        "https://api.github.com/repos/aws-cloudformation/cfn-lint/releases?per_page=3"
    )
    for body in ('{"tag_name": "v1.64.0"}', "not json"):
        monkeypatch.setenv("FAKE_GITHUB_BODY", body)
        assert lib.cfn_lint_release_tags() is None
    github_mode(monkeypatch, "notfound")
    assert lib.cfn_lint_release_tags() is None


@pytest.mark.parametrize(
    ("stdout", "status", "expected"),
    [
        ('{"version": "2.279.0", "tarball": "/x/aws-cdk-lib@2.279.0.jsii.tgz"}', 0, ("2.279.0", "/x/aws-cdk-lib@2.279.0.jsii.tgz")),
        ('{"version": "2.279.0"}', 0, None),
        ("[1]", 0, None),
        ("not json", 0, None),
        ("", 1, None),
    ],
)  # fmt: skip
def test_installed_aws_cdk_lib_reads_the_interpreters_answer(
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    status: int,
    expected: tuple[str, str] | None,
) -> None:
    calls = scripted(bin_dir, monkeypatch, "py", stdout=stdout, status=status)
    assert lib.installed_aws_cdk_lib(str(bin_dir / "py")) == expected
    assert logged(calls) == [["-c", lib.AWS_CDK_LIB_TARBALL_PY]]


def test_the_installed_aws_cdk_lib_is_found_without_importing_it_and_its_validator_read() -> None:
    import importlib.metadata

    found = lib.installed_aws_cdk_lib(sys.executable)
    assert found is not None
    version, tarball = found
    assert version == importlib.metadata.version("aws-cdk-lib")
    assert Path(tarball).is_file()
    # The scan's read of the real validator: a release that moves the data
    # fails here first, not as an incomplete monthly scan.
    versions = lib.cdk_validator_engine_versions(tarball)
    assert versions and "17.11" in versions


def _validator_tarball(path: Path, module: bytes, name: str = lib.CDK_VALIDATOR_MODULE) -> Path:
    import io
    import tarfile

    with tarfile.open(path, "w:gz") as archive:
        member = tarfile.TarInfo(name)
        member.size = len(module)
        archive.addfile(member, io.BytesIO(module))
    return path


def test_cdk_validator_engine_versions_finds_the_schema_frame_among_the_modules_data(
    tmp_path: Path,
) -> None:
    from compression import zstd

    def frame(document: Any) -> bytes:
        return zstd.compress(json.dumps(document).encode())

    rule = {
        "condition": {"properties": {"Engine": {"const": "aurora-postgresql"}}},
        "then_schema": {"properties": {"EngineVersion": {"enum": ["17.10", "17.11"]}}},
    }
    schemas = {
        "AWS::RDS::DBCluster": {
            "type_name": "AWS::RDS::DBCluster",
            "all_of": [{"if_then_else": [rule]}],
        }
    }
    module = b"".join(
        [
            b"\0asm\x28\xb5\x2f\xfd not a frame",
            zstd.compress(b'text naming "AWS::RDS::DBCluster" that is not JSON'),
            frame(["AWS::RDS::DBCluster"]),
            frame({"AWS::RDS::DBCluster": ["Arn"]}),
            frame({"AWS::RDS::DBCluster": {"type_name": "AWS::RDS::DBCluster"}}),
            frame(schemas),
        ]
    )
    tarball = _validator_tarball(tmp_path / "ok.tgz", module)
    assert lib.cdk_validator_engine_versions(tarball) == ["17.10", "17.11"]
    assert lib.cdk_validator_engine_versions(tarball, "neptune") is None
    # A frame cut short is passed over.
    truncated = frame(schemas)
    tarball = _validator_tarball(tmp_path / "cut.tgz", truncated[: len(truncated) // 2])
    assert lib.cdk_validator_engine_versions(tarball) is None


def test_cdk_validator_engine_versions_is_none_for_anything_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tarfile

    assert lib.cdk_validator_engine_versions(tmp_path / "absent.tgz") is None
    assert lib.cdk_validator_engine_versions(write(tmp_path / "text.tgz", "not a tarball")) is None
    elsewhere = _validator_tarball(tmp_path / "other.tgz", b"\0asm", "package/README.md")
    assert lib.cdk_validator_engine_versions(elsewhere) is None
    directory = tmp_path / "dir.tgz"
    with tarfile.open(directory, "w:gz") as archive:
        member = tarfile.TarInfo(lib.CDK_VALIDATOR_MODULE)
        member.type = tarfile.DIRTYPE
        archive.addfile(member)
    assert lib.cdk_validator_engine_versions(directory) is None
    # An interpreter built without zstd cannot read the frames.
    good = _validator_tarball(tmp_path / "good.tgz", b"\0asm")
    import compression

    monkeypatch.delattr(compression, "zstd", raising=False)
    monkeypatch.setitem(sys.modules, "compression.zstd", None)
    assert lib.cdk_validator_engine_versions(good) is None


# ── release ages: the cooldown ──────────────────────────────────────────────


def test_release_time_reads_iso_times_as_aware_datetimes() -> None:
    utc = datetime.UTC
    assert lib.release_time("2026-12-21T09:57:24.377179Z") == datetime.datetime(
        2026, 12, 21, 9, 57, 24, 377179, tzinfo=utc
    )
    assert lib.release_time("2026-12-21T10:00:00+01:00") == datetime.datetime(
        2026, 12, 21, 9, 0, tzinfo=utc
    )
    assert lib.release_time("2026-12-21T09:00:00") == datetime.datetime(
        2026, 12, 21, 9, 0, tzinfo=utc
    )
    assert lib.release_time("yesterday") is None
    assert lib.release_time(1766311044) is None


def test_pypi_release_times_dates_each_final_unyanked_release_by_its_first_upload() -> None:
    files = [
        {"filename": "pyarrow-27.0.0-cp314-cp314-manylinux_2_28_x86_64.whl", "upload-time": "2026-12-21T10:00:00Z"},
        {"filename": "pyarrow-27.0.0.tar.gz", "upload-time": "2026-12-21T09:00:00Z"},
        {"filename": "pyarrow-27.0.0-cp315-cp315-win_amd64.whl"},
        {"filename": "pyarrow-26.0.2.tar.gz"},
        {"filename": "pyarrow-26.0.3.tar.gz", "yanked": "broken", "upload-time": "2026-12-01T00:00:00Z"},
        {"filename": "pyarrow-28.0.0rc1.tar.gz", "upload-time": "2026-12-22T00:00:00Z"},
        {"filename": "pyarrow-26.0.1.post1.tar.gz", "upload-time": "2026-11-01T00:00:00Z", "yanked": False},
        {"filename": "notes.txt"},
        "not a file",
    ]  # fmt: skip
    times = lib.pypi_release_times(json.dumps({"files": files}))
    assert times == {
        "27.0.0": datetime.datetime(2026, 12, 21, 9, 0, tzinfo=datetime.UTC),
        "26.0.2": None,
        "26.0.1.post1": datetime.datetime(2026, 11, 1, tzinfo=datetime.UTC),
    }
    assert lib.pypi_release_times("<html>") is None
    assert lib.pypi_release_times('{"files": {}}') is None
    assert lib.pypi_release_times("[]") is None


def test_npm_packument_asks_for_the_full_document_compressed(
    url_curl: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer(monkeypatch, **{"client-ssm": '{"name": "x"}'})
    assert lib.npm_packument("@aws-sdk/client-ssm").stdout == '{"name": "x"}'
    assert logged(url_curl) == [
        [
            "-fsSL", "--compressed", "--max-time", "30", *lib.SCAN_CURL_RETRY,
            "https://registry.npmjs.org/@aws-sdk%2Fclient-ssm",
        ]
    ]  # fmt: skip


def test_npm_release_times_dates_each_final_undeprecated_version() -> None:
    document = {
        "versions": {
            "2.1151.0": {"version": "2.1151.0"},
            "2.1150.0": {"version": "2.1150.0", "deprecated": "use 2.1151.0"},
            "2.1152.0-rc.1": {"version": "2.1152.0-rc.1"},
            "2.1149.0": "not a manifest",
            "2.1148.0": {},
        },
        "time": {"created": "2020-01-01T00:00:00Z", "2.1151.0": "2026-12-20T00:00:00.000Z", "2.1149.0": "x"},
    }  # fmt: skip
    assert lib.npm_release_times(json.dumps(document)) == {
        "2.1151.0": datetime.datetime(2026, 12, 20, tzinfo=datetime.UTC),
        "2.1149.0": None,
        "2.1148.0": None,
    }
    for body in ("nope", "[]", '{"versions": {}}', '{"versions": [], "time": {}}'):
        assert lib.npm_release_times(body) is None


def _at(days_ago: float) -> datetime.datetime:
    return NOW - datetime.timedelta(days=days_ago)


NOW = datetime.datetime(2026, 12, 22, 12, 0, tzinfo=datetime.UTC)


def test_choose_release_proposes_the_newest_release_old_enough_and_names_a_younger_one() -> None:
    releases = {
        "1.0.0": _at(90),
        "1.1.0": _at(30),
        "1.2.0": _at(8),
        "1.3.0": _at(2),
        "2.0.0": _at(1),
    }

    def choose(latest: str = "1.3.0", days: int = 7, held: str = "") -> Any:
        return lib.choose_release(
            "1.0.0",
            latest,
            releases,
            now=NOW,
            cooldown_days=days,
            covered=lambda version: bool(held) and version.startswith(held),
        )

    # 2.0.0 is newer than the registry's latest, so it is never considered.
    assert choose() == lib.ReleaseChoice("1.2.0", "1.3.0", 2)
    assert choose(days=1) == lib.ReleaseChoice("1.3.0")
    assert choose(days=0, latest="1.2.0") == lib.ReleaseChoice("1.2.0")
    assert choose(days=60) == lib.ReleaseChoice("", "1.3.0", 2)
    # A held release is passed over: the next one is proposed, the hold noted.
    assert choose(held="1.2") == lib.ReleaseChoice("1.1.0", "1.3.0", 2, ("1.2.0",))
    assert choose(held="1.") == lib.ReleaseChoice(held=("1.3.0", "1.2.0", "1.1.0"))
    # A release without a time leaves the choice unmade.
    releases["1.2.0"] = None
    assert choose() == lib.ReleaseChoice(undated=("1.2.0",))
    assert choose(held="1.2") == lib.ReleaseChoice("1.1.0", "1.3.0", 2, ("1.2.0",))
    assert (
        lib.choose_release(
            "9.0.0", "9.1.0", releases, now=NOW, cooldown_days=7, covered=lambda _version: False
        )
        == lib.ReleaseChoice()
    )
