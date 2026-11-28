"""Each dependency version in pyproject.toml is written once for each way of installing it.

The rules, which the comment at the top of ``[project.optional-dependencies]``
states for contributors:

* A base dependency (``[project] dependencies``) is pinned there and nowhere
  else. Installing an extra installs the base dependencies too, so the extras
  name it bare.
* Any other group is installed with pip on its own (``pip install -e
  ".[<group>]"``), so it pins each package it adds. Two such groups that add
  the same package both pin it, to the same version.
* The ``image-*`` groups are installed only with ``requirements-lock.txt`` as
  the constraints file (the service Dockerfiles read them with ``tomllib``),
  so they name their packages bare and take the versions from the lock. A
  package no other group names keeps one pin, in the first image group that
  lists it, so regenerating the lock cannot move it.

The rules keep exactly the pins some install path needs, so the lock compiled
from the file does not depend on where a duplicate pin used to sit. The checks
run them over the real file and over small synthetic projects, one per way of
breaking them. The second half holds every Lambda ``requirements.txt`` pin to
the lock.
"""

from __future__ import annotations

import re
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: The section name the rules use for ``[project] dependencies``.
BASE = "[project] dependencies"

#: The Lambda builds that install a requirements.txt, each constrained by
#: requirements-lock.txt: the kubectl-applier-simple package the CLI builds
#: (``StackManager._build_kubectl_lambda``) and the two container images.
LOCKED_LAMBDA_REQUIREMENTS = (
    "lambda/helm-installer/requirements.txt",
    "lambda/kubectl-applier-simple/requirements.txt",
    "lambda/tls-certificate-manager/requirements.txt",
)


def _sections(project: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """Every dependency list in declaration order, the base dependencies first."""
    sections = [(BASE, list(project.get("dependencies", [])))]
    sections.extend(
        (group, list(requirements))
        for group, requirements in project.get("optional-dependencies", {}).items()
    )
    return sections


def _identity(requirement: Requirement) -> str:
    """The name pins are counted under: the normalized name, plus any marker."""
    name = canonicalize_name(requirement.name)
    return f"{name}; {requirement.marker}" if requirement.marker else name


def _is_exact_pin(specifier: SpecifierSet) -> bool:
    (only, *rest) = list(specifier)
    return not rest and only.operator == "==" and "*" not in only.version


def _where_the_version_belongs(sections: list[str]) -> tuple[list[str], str]:
    """The sections that must pin a package named in ``sections``, and why."""
    if BASE in sections:
        return [BASE], "pip installs the base dependencies alone"
    pip_groups = [section for section in sections if not section.startswith("image-")]
    if pip_groups:
        return pip_groups, "pip can install that group on its own"
    return [sections[0]], "no other group pins it, so the lock would let it move"


def pin_problems(project: dict[str, Any]) -> list[str]:
    """Return one message per break of the single-pin rules in ``project``.

    ``project`` is the ``[project]`` table of a pyproject.toml. A requirement
    naming the project itself (``gco-cli[cdk,...]`` in the ``dev`` umbrella)
    selects other groups and is not a package, so it is skipped.
    """
    own_name = canonicalize_name(project["name"])
    mentions: dict[str, list[tuple[str, SpecifierSet]]] = defaultdict(list)
    for section, requirements in _sections(project):
        for raw in requirements:
            requirement = Requirement(raw)
            if canonicalize_name(requirement.name) != own_name:
                mentions[_identity(requirement)].append((section, requirement.specifier))

    problems: list[str] = []
    for package, entries in sorted(mentions.items()):
        sections = list(dict.fromkeys(section for section, _ in entries))
        if len(sections) < len(entries):
            problems.append(f"{package}: listed twice in one section")
        specifiers = dict(entries)
        pinned = [section for section in sections if specifiers[section]]
        problems.extend(
            f"{package}: {section} has {specifiers[section]}; a pin is one exact ==X.Y.Z"
            for section in pinned
            if not _is_exact_pin(specifiers[section])
        )
        versions = sorted({str(specifiers[section]) for section in pinned})
        if len(versions) > 1:
            problems.append(f"{package}: its pins disagree ({', '.join(versions)})")

        expected, reason = _where_the_version_belongs(sections)
        problems.extend(
            f"{package}: {section} pins it ({specifiers[section]}); name it bare there, "
            f"its version belongs in {', '.join(expected)}"
            for section in pinned
            if section not in expected
        )
        problems.extend(
            f"{package}: {section} names it without a version; pin it there ({reason})"
            for section in expected
            if not specifiers[section]
        )
    return problems


def test_each_dependency_version_is_written_once_per_install_path() -> None:
    """The committed pyproject.toml follows the single-pin rules."""
    with (PROJECT_ROOT / "pyproject.toml").open("rb") as pyproject_file:
        project = tomllib.load(pyproject_file)["project"]
    problems = pin_problems(project)
    assert not problems, (
        "pyproject.toml breaks the single-pin rules (see the comment at the top of "
        "[project.optional-dependencies]):\n" + "\n".join(problems)
    )


def _project(dependencies: list[str], **groups: list[str]) -> dict[str, Any]:
    return {"name": "gco-cli", "dependencies": dependencies, "optional-dependencies": groups}


@pytest.mark.parametrize(
    ("project", "expected"),
    [
        pytest.param(
            _project(["boto3==1.0.0"], **{"image-a": ["boto3", "botocore==1.0.0"]}),
            [],
            id="follows-the-rules",
        ),
        pytest.param(
            _project(["boto3==1.0.0"], **{"image-a": ["boto3==1.0.0"]}),
            [
                "boto3: image-a pins it (==1.0.0); name it bare there, its version "
                "belongs in [project] dependencies"
            ],
            id="second-pin-in-an-image-group",
        ),
        pytest.param(
            _project(["constructs==1.0.0"], cdk=["constructs==1.0.0"]),
            [
                "constructs: cdk pins it (==1.0.0); name it bare there, its version "
                "belongs in [project] dependencies"
            ],
            id="second-pin-in-an-extra",
        ),
        pytest.param(
            _project(["boto3"], **{"image-a": ["boto3==1.0.0"]}),
            [
                "boto3: image-a pins it (==1.0.0); name it bare there, its version "
                "belongs in [project] dependencies",
                "boto3: [project] dependencies names it without a version; pin it there "
                "(pip installs the base dependencies alone)",
            ],
            id="base-dependency-pinned-only-in-an-extra",
        ),
        pytest.param(
            _project([], dashboard=["pandas==3.0.0"], **{"metrics-parquet": ["pandas"]}),
            [
                "pandas: metrics-parquet names it without a version; pin it there "
                "(pip can install that group on its own)"
            ],
            id="extra-relying-on-another-extra",
        ),
        pytest.param(
            _project([], dashboard=["pandas==3.0.0"], test=["pandas==3.1.0"]),
            ["pandas: its pins disagree (==3.0.0, ==3.1.0)"],
            id="pins-disagree",
        ),
        pytest.param(
            _project([], typecheck=["uvloop==1.0.0"], **{"image-a": ["uvloop==1.0.0"]}),
            [
                "uvloop: image-a pins it (==1.0.0); name it bare there, its version "
                "belongs in typecheck"
            ],
            id="image-group-repeating-an-extra-pin",
        ),
        pytest.param(
            _project([], **{"image-a": ["botocore"], "image-b": ["botocore==1.0.0"]}),
            [
                "botocore: image-b pins it (==1.0.0); name it bare there, its version "
                "belongs in image-a",
                "botocore: image-a names it without a version; pin it there (no other "
                "group pins it, so the lock would let it move)",
            ],
            id="image-only-pin-outside-the-first-group",
        ),
        pytest.param(
            _project([], **{"image-a": ["starlette"], "image-b": ["starlette"]}),
            [
                "starlette: image-a names it without a version; pin it there (no other "
                "group pins it, so the lock would let it move)"
            ],
            id="bare-everywhere-would-float",
        ),
        pytest.param(
            _project(["boto3>=1.0.0"]),
            ["boto3: [project] dependencies has >=1.0.0; a pin is one exact ==X.Y.Z"],
            id="range-is-not-a-pin",
        ),
        pytest.param(
            _project(["boto3==1.*"]),
            ["boto3: [project] dependencies has ==1.*; a pin is one exact ==X.Y.Z"],
            id="wildcard-is-not-a-pin",
        ),
        pytest.param(
            _project(["boto3==1.0.0,<2"]),
            ["boto3: [project] dependencies has <2,==1.0.0; a pin is one exact ==X.Y.Z"],
            id="two-clauses-are-not-a-pin",
        ),
        pytest.param(
            _project(["boto3==1.0.0", "boto3==1.0.0"]),
            ["boto3: listed twice in one section"],
            id="listed-twice-in-one-section",
        ),
        pytest.param(
            _project(["uvloop==1.0.0; sys_platform != 'win32'"], **{"image-a": ["uvloop"]}),
            [
                "uvloop: image-a names it without a version; pin it there (no other group "
                "pins it, so the lock would let it move)"
            ],
            id="a-marker-is-part-of-the-identity",
        ),
        pytest.param(
            _project(
                ["fastmcp[tasks]==1.0.0"],
                mcp=["fastmcp[tasks]"],
                dev=["gco-cli[mcp]", "pre-commit==1.0.0"],
                **{"image-a": ["fastmcp"]},
            ),
            [],
            id="extras-and-the-self-reference",
        ),
    ],
)
def test_pin_rules_catch_each_break(project: dict[str, Any], expected: list[str]) -> None:
    assert pin_problems(project) == expected


def _locked_versions() -> dict[str, str]:
    """Package name -> version for every ``name==version`` line of the lock."""
    text = (PROJECT_ROOT / "requirements-lock.txt").read_text(encoding="utf-8")
    return {
        canonicalize_name(name): version
        for name, version in re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)", text, re.M)
    }


def test_lambda_build_requirements_are_pinned_at_their_locked_versions() -> None:
    """Every package a Lambda build installs directly is in the lock at that version.

    The builds install requirements.txt with requirements-lock.txt as a
    constraints file. A pin the lock disagrees with makes pip refuse to
    resolve, and a package the lock does not list would leave that package's
    own dependencies outside the lock, so both fail here first. The tuple is
    held to the builds: the kubectl-applier package plus every Lambda image.
    """
    images = {
        f"lambda/{path.parent.name}/requirements.txt"
        for path in (PROJECT_ROOT / "lambda").glob("*/Dockerfile")
        if not path.parent.name.endswith("-build")
    }
    assert set(LOCKED_LAMBDA_REQUIREMENTS) == images | {
        "lambda/kubectl-applier-simple/requirements.txt"
    }

    locked = _locked_versions()
    assert locked["boto3"]  # the parser reads the lock's pins
    problems = []
    for relative_path in LOCKED_LAMBDA_REQUIREMENTS:
        for raw_line in (PROJECT_ROOT / relative_path).read_text(encoding="utf-8").splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            requirement = Requirement(line)
            name = canonicalize_name(requirement.name)
            pins = [spec.version for spec in requirement.specifier if spec.operator == "=="]
            if len(requirement.specifier) != 1 or len(pins) != 1:
                problems.append(f"{relative_path}: {line} is not one exact == pin")
            elif locked.get(name) != pins[0]:
                problems.append(
                    f"{relative_path}: {line}, but requirements-lock.txt has "
                    f"{name}=={locked.get(name, '<missing>')}"
                )

    assert not problems, "Lambda pins disagree with the lock:\n" + "\n".join(problems)
