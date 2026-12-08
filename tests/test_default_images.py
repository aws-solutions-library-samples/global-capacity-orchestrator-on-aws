"""The default container image pins, the copies that follow them and the code that reads them.

``gco/stacks/default_images.json`` pins each default image once. This module
covers the loader in ``gco/stacks/default_images.py`` (what it accepts and
each error it raises), ``scripts/sync_image_refs.py`` (which references are
copies of a pin and which are on a tag that is not a copy, the paths it
leaves alone, ``--check`` and ``--write``) and the repository itself: every
copy outside the allowed paths is on its pinned tag, every other reference
to a pinned image is in an ``OTHER_TAGS`` path, every pin and every allowed
path is still in use, every RayCluster's ``spec.rayVersion`` names the Ray
pin's release, no reference names an official ``pytorch`` image (Docker Hub
publishes none), the code defaults read the pins, and the pins ship in the
wheel.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from gco.stacks import default_images
from gco.stacks.default_images import (
    DEFAULT_IMAGES,
    DefaultImage,
    default_image,
    load_default_images,
    parse_default_images,
)
from scripts import sync_image_refs
from scripts.sync_image_refs import (
    ALLOWED,
    OTHER_TAGS,
    WRITE_COMMAND,
    Allowed,
    ReferenceFinder,
    allowed_images,
    find_copies,
    find_other_tags,
    find_stale_copies,
    is_copy,
    spellings,
    tag_shape,
    tracked_files,
    write_pinned_tags,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pin(name: str, repository: str, tag: str) -> DefaultImage:
    return DefaultImage(name, repository, tag, f"The {name} image.")


#: A small set of pins for the script's tests, independent of the shipped file.
PINS: Mapping[str, DefaultImage] = {
    "vllm": _pin("vllm", "vllm/vllm-openai", "v0.32.0"),
    "python": _pin("python", "python", "3.14.9-slim"),
    "busybox": _pin("busybox", "busybox", "1.38.0"),
    "triton": _pin("triton", "nvcr.io/nvidia/tritonserver", "26.09-py3"),
}


def _entry(**changes: Any) -> dict[str, Any]:
    """A valid image entry with ``changes`` applied; a value of ``...`` drops the key."""
    entry: dict[str, Any] = {"repository": "busybox", "tag": "1.38.0", "description": "BusyBox."}
    entry.update(changes)
    return {key: value for key, value in entry.items() if value is not ...}


# ---------------------------------------------------------------------------
# The loader
# ---------------------------------------------------------------------------


def test_the_shipped_pins_load_with_their_references() -> None:
    # The names code and tests read; every other pin is held to a copy in the
    # tree by test_every_pin_has_a_copy_and_every_allowed_path_exists.
    assert {"vllm", "sglang", "triton", "busybox", "pytorch", "ray"} <= set(DEFAULT_IMAGES)
    for name, image in DEFAULT_IMAGES.items():
        assert image.name == name
        assert image.reference == f"{image.repository}:{image.tag}"
        assert default_image(name) == image.reference
    assert default_images.DEFAULT_IMAGES_PATH.name == "default_images.json"


def test_the_pins_are_read_only_and_an_unknown_name_is_a_key_error() -> None:
    with pytest.raises(TypeError):
        DEFAULT_IMAGES["new"] = _pin("new", "busybox", "1.0.0")  # type: ignore[index]
    with pytest.raises(KeyError):
        default_image("no-such-image")


def test_load_default_images_reads_the_given_file(tmp_path: Path) -> None:
    path = tmp_path / "pins.json"
    path.write_text(json.dumps({"_comment": "ignored", "images": {"box": _entry()}}))
    assert dict(load_default_images(path)) == {
        "box": DefaultImage("box", "busybox", "1.38.0", "BusyBox.")
    }


@pytest.mark.parametrize(
    ("document", "message"),
    [
        ([], "expected an object with a non-empty 'images' object"),
        ({}, "expected an object with a non-empty 'images' object"),
        ({"images": []}, "expected an object with a non-empty 'images' object"),
        ({"images": {}}, "expected an object with a non-empty 'images' object"),
        ({"images": {"Bad_Name": _entry()}}, "images.Bad_Name: a name is lowercase"),
        ({"images": {"box": "busybox:1.38.0"}}, "images.box: expected exactly the keys"),
        ({"images": {"box": _entry(description=...)}}, "expected exactly the keys"),
        ({"images": {"box": _entry(tags="1.0.0")}}, "expected exactly the keys"),
        ({"images": {"box": _entry(repository="BusyBox")}}, "box.repository: not an image"),
        ({"images": {"box": _entry(repository="busybox:1.0")}}, "not an image repository"),
        ({"images": {"box": _entry(repository=5)}}, "not an image repository"),
        ({"images": {"box": _entry(tag="latest")}}, "box.tag: not a release tag"),
        ({"images": {"box": _entry(tag="1.38.0 ")}}, "not a release tag"),
        ({"images": {"box": _entry(tag=1)}}, "not a release tag"),
        ({"images": {"box": _entry(description=" ")}}, "box.description: expected a non-empty"),
        ({"images": {"box": _entry(description=None)}}, "expected a non-empty string"),
    ],
)
def test_parse_default_images_rejects_a_malformed_document(document: object, message: str) -> None:
    with pytest.raises(ValueError, match=r"pins\.json") as excinfo:
        parse_default_images(document, source="pins.json")
    assert message in str(excinfo.value)


def test_parse_default_images_accepts_other_registries_and_tag_shapes() -> None:
    parsed = parse_default_images(
        {
            "images": {
                "triton": _entry(repository="nvcr.io/nvidia/tritonserver", tag="26.09-py3"),
                "mirror": _entry(repository="registry.example:5000/team/app", tag="v1.2.3rc1"),
            }
        },
        source="pins.json",
    )
    assert [image.reference for image in parsed.values()] == [
        "nvcr.io/nvidia/tritonserver:26.09-py3",
        "registry.example:5000/team/app:v1.2.3rc1",
    ]


# ---------------------------------------------------------------------------
# What counts as a copy of a pin
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "shape"),
    [
        ("v0.32.0", (3, "")),
        ("3.14.9-slim", (3, "-slim")),
        ("26.09-py3", (2, "-py0")),
        ("13.4.3-base-ubuntu24.04", (3, "-base-ubuntu0.0")),
        ("v0.6.1.post1", (3, "")),
        ("v0.33.0rc1", (3, "")),
        ("v0.10.1.1", (4, "")),
        ("latest", (0, "latest")),
        ("cuda12", (0, "cuda0")),
    ],
)
def test_tag_shape(tag: str, shape: tuple[int, str]) -> None:
    assert tag_shape(tag) == shape


@pytest.mark.parametrize(
    ("tag", "pinned", "copy"),
    [
        ("v0.32.0", "v0.32.0", True),
        ("v0.31.0", "v0.32.0", True),
        ("v1.0.0", "v0.32.0", True),
        ("0.31.0", "v0.32.0", True),
        ("v0.10.1.1", "v0.32.0", True),
        ("v0.6.1.post1", "v0.32.0", True),
        ("v1", "v0.32.0", False),
        ("latest", "v0.32.0", False),
        ("v0.32.0-cu129", "v0.32.0", False),
        ("3.13.4-slim", "3.14.9-slim", True),
        ("3.14-slim", "3.14.9-slim", False),
        ("3.14", "3.14.9-slim", False),
        ("3.14.9-slim-trixie", "3.14.9-slim", False),
        ("X.Y.Z-slim", "3.14.9-slim", False),
        ("13.4.2-base-ubuntu22.04", "13.4.3-base-ubuntu24.04", True),
        ("12.0-base", "13.4.3-base-ubuntu24.04", False),
        ("25.01-py3", "26.09-py3", True),
        ("1.38.0-musl", "1.38.0", False),
    ],
)
def test_is_copy(tag: str, pinned: str, copy: bool) -> None:
    assert is_copy(tag, pinned) is copy


@pytest.mark.parametrize(
    ("repository", "expected"),
    [
        (
            "python",
            (
                "python",
                "library/python",
                "docker.io/python",
                "docker.io/library/python",
                "public.ecr.aws/docker/library/python",
            ),
        ),
        ("vllm/vllm-openai", ("vllm/vllm-openai", "docker.io/vllm/vllm-openai")),
        ("nvcr.io/nvidia/tritonserver", ("nvcr.io/nvidia/tritonserver",)),
        ("registry:5000/team/app", ("registry:5000/team/app",)),
        ("localhost/team/app", ("localhost/team/app",)),
        (
            "public.ecr.aws/docker/library/mariadb",
            (
                "public.ecr.aws/docker/library/mariadb",
                "mariadb",
                "library/mariadb",
                "docker.io/mariadb",
                "docker.io/library/mariadb",
            ),
        ),
        ("public.ecr.aws/docker/library/team/app", ("public.ecr.aws/docker/library/team/app",)),
        ("public.ecr.aws/g4h4h0b5/neuron-monitor", ("public.ecr.aws/g4h4h0b5/neuron-monitor",)),
    ],
)
def test_spellings(repository: str, expected: tuple[str, ...]) -> None:
    assert spellings(repository) == expected


def test_a_pin_on_the_ecr_public_mirror_finds_the_docker_hub_spellings() -> None:
    pins = {"mariadb": _pin("mariadb", "public.ecr.aws/docker/library/mariadb", "11.8.9")}
    text = "image: mariadb:11.8.8\nimage: docker.io/library/mariadb:11.8.9\n"
    copies = ReferenceFinder(pins).copies("f", text)
    assert [(copy.repository, copy.stale) for copy in copies] == [
        ("mariadb", True),
        ("docker.io/library/mariadb", False),
    ]
    assert ReferenceFinder(pins).fix(text) == text.replace("11.8.8", "11.8.9")


def test_a_repository_pinned_twice_is_an_error() -> None:
    pins = {
        "python": _pin("python", "python", "3.14.9-slim"),
        "mirror": _pin("mirror", "public.ecr.aws/docker/library/python", "3.14.9-slim"),
    }
    with pytest.raises(ValueError, match=r"public\.ecr\.aws/docker/library/python is pinned twice"):
        ReferenceFinder(pins)


#: One line per case: the text, then the stale copy it holds (or None).
FINDER_CASES = [
    ("image: vllm/vllm-openai:v0.31.0", "vllm/vllm-openai:v0.31.0"),
    ('"image": "vllm/vllm-openai:v0.31.0",', "vllm/vllm-openai:v0.31.0"),
    ("Deploy vllm/vllm-openai:v0.31.0.", "vllm/vllm-openai:v0.31.0"),
    ("  -i vllm/vllm-openai:v0.31.0 \\", "vllm/vllm-openai:v0.31.0"),
    ("skopeo inspect docker://vllm/vllm-openai:v0.31.0", "vllm/vllm-openai:v0.31.0"),
    ('IMAGE="${IMAGE:-busybox:1.37.0}"', "busybox:1.37.0"),
    (
        "image=public.ecr.aws/docker/library/busybox:1.37.0",
        "public.ecr.aws/docker/library/busybox:1.37.0",
    ),
    ("FROM docker.io/library/python:3.13.4-slim", "docker.io/library/python:3.13.4-slim"),
    ("image: nvcr.io/nvidia/tritonserver:25.01-py3", "nvcr.io/nvidia/tritonserver:25.01-py3"),
    ("image: vllm/vllm-openai:v0.32.0", None),
    ("image: busybox:1.37.0@sha256:" + "a" * 64, None),
    ('"public.ecr.aws/docker/library/python:3.13.4-slim@"', None),
    ("image: public.ecr.aws/lambda/python:3.13", None),
    ("image: my-busybox:1.37.0", None),
    ("image: python:3.14-slim", None),
    ("FROM python:3.14-slim instead of python:3.14", None),
    ("image: vllm/vllm-openai:latest", None),
    ("image: vllm/vllm-openai:<tag>", None),
    ("image: nvcr.io/nvidia/tritonserver:26.09-py3-sdk", None),
]


@pytest.mark.parametrize(("text", "stale"), FINDER_CASES)
def test_the_finder_sees_each_spelling_and_skips_other_images(text: str, stale: str | None) -> None:
    copies = [copy for copy in ReferenceFinder(PINS).copies("f", text) if copy.stale]
    assert [f"{copy.repository}:{copy.tag}" for copy in copies] == ([stale] if stale else [])


def test_copies_report_their_line_and_whether_they_are_stale() -> None:
    text = "a: busybox:1.38.0\nb: busybox:1.37.0\n\nc: vllm/vllm-openai:v0.31.0\n"
    copies = ReferenceFinder(PINS).copies("docs/x.md", text)
    assert [(copy.line, copy.stale) for copy in copies] == [(1, False), (2, True), (4, True)]
    assert str(copies[1]) == "docs/x.md:2: busybox:1.37.0 (pinned: 1.38.0)"
    assert copies[2].image is PINS["vllm"]


def test_copies_of_allowed_images_are_left_out() -> None:
    text = "busybox:1.37.0 vllm/vllm-openai:v0.31.0"
    copies = ReferenceFinder(PINS).copies("f", text, allowed=frozenset({"busybox"}))
    assert [copy.image.name for copy in copies] == ["vllm"]


def test_fix_moves_only_copies_keeping_their_spelling() -> None:
    text = (
        "image: public.ecr.aws/docker/library/busybox:1.37.0\n"
        "image: busybox:1.37.0@sha256:" + "a" * 64 + "\n"
        "FROM python:3.14-slim, then python:3.13.4-slim.\n"
        "vllm/vllm-openai:v0.31.0 and vllm/vllm-openai:v0.32.0\n"
    )
    assert ReferenceFinder(PINS).fix(text) == (
        "image: public.ecr.aws/docker/library/busybox:1.38.0\n"
        "image: busybox:1.37.0@sha256:" + "a" * 64 + "\n"
        "FROM python:3.14-slim, then python:3.14.9-slim.\n"
        "vllm/vllm-openai:v0.32.0 and vllm/vllm-openai:v0.32.0\n"
    )
    assert ReferenceFinder(PINS).fix(text, allowed=frozenset(PINS)) == text


#: One line per case: the text, then its references on a tag that is not a
#: copy of the pin. Copies, stale or not, digest pins and other repositories
#: are not among them.
OTHER_TAG_CASES = [
    ("image: python:3.14-slim", ["python:3.14-slim"]),
    ("FROM python:3.14-slim instead of python:3.14", ["python:3.14-slim", "python:3.14"]),
    ("image: vllm/vllm-openai:latest", ["vllm/vllm-openai:latest"]),
    ("image: vllm/vllm-openai:v0.32.0-cu129", ["vllm/vllm-openai:v0.32.0-cu129"]),
    (
        "image: nvcr.io/nvidia/tritonserver:26.09-py3-sdk",
        ["nvcr.io/nvidia/tritonserver:26.09-py3-sdk"],
    ),
    ("image: busybox:1.38.0-musl", ["busybox:1.38.0-musl"]),
    ("the docker.io/library/python:X.Y.Z-slim base", ["docker.io/library/python:X.Y.Z-slim"]),
    ("image: vllm/vllm-openai:v0.31.0", []),
    ("image: vllm/vllm-openai:v0.32.0", []),
    ("image: busybox:1.38.0-musl@sha256:" + "a" * 64, []),
    ("image: my-busybox:latest", []),
    ("image: public.ecr.aws/lambda/python:3.13", []),
    ("image: vllm/vllm-openai:<tag>", []),
]


@pytest.mark.parametrize(("text", "others"), OTHER_TAG_CASES)
def test_the_finder_lists_the_references_on_a_tag_that_is_not_a_copy(
    text: str, others: list[str]
) -> None:
    found = ReferenceFinder(PINS).other_tags("f", text)
    assert [f"{other.repository}:{other.tag}" for other in found] == others


def test_other_tags_report_their_line_and_leave_out_allowed_images() -> None:
    text = "a: busybox:1.38.0\nb: busybox:latest\n\nc: python:3.14\n"
    others = ReferenceFinder(PINS).other_tags("docs/x.md", text)
    assert [(other.line, other.tag) for other in others] == [(2, "latest"), (4, "3.14")]
    assert str(others[1]) == "docs/x.md:4: python:3.14 (pinned: 3.14.9-slim; not a copy of it)"
    assert others[0].image is PINS["busybox"]
    allowed = ReferenceFinder(PINS).other_tags("f", text, allowed=frozenset({"busybox"}))
    assert [other.image.name for other in allowed] == ["python"]


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "allowed"),
    [
        ("tests/test_x.py", set(PINS)),
        ("tests/BATS/test_x.bats", set(PINS)),
        (".github/workflows/x.yml", set(PINS)),
        ("diagrams/code_diagrams/x.html", set(PINS)),
        ("Dockerfile.dev", set(PINS)),
        ("service_images/Dockerfile.health-monitor", set(PINS)),
        ("lambda/helm-installer/Dockerfile", set(PINS)),
        ("demo/deploy.cast", set(PINS)),
        ("docs/UPGRADING.md", set(PINS)),
        ("gco/stacks/default_images.json", set(PINS)),
        ("docs/INFERENCE.md", set()),
        ("examples/inference-vllm.yaml", set()),
        ("service_images/README.md", set()),
    ],
)
def test_allowed_images_by_path(path: str, allowed: set[str]) -> None:
    assert allowed_images(path, PINS) == allowed


def test_an_allowed_entry_can_name_some_images(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = Allowed("docs/history.md", "Names past tags.", frozenset({"python"}))
    monkeypatch.setattr(sync_image_refs, "ALLOWED", (entry,))
    assert allowed_images("docs/history.md", PINS) == {"python"}
    assert allowed_images("docs/other.md", PINS) == set()


def test_allowed_images_reads_the_entries_it_is_given() -> None:
    entries = (
        Allowed("docs/advice.md", "Compares two builds.", frozenset({"python"})),
        Allowed("docs/**", "Every image."),
    )
    assert allowed_images("docs/advice.md", PINS, entries) == set(PINS)
    assert allowed_images("docs/advice.md", PINS, entries[:1]) == {"python"}
    assert allowed_images("examples/job.yaml", PINS, entries) == set()
    assert allowed_images("docs/advice.md", PINS, ()) == set()


def test_every_allowed_and_other_tags_entry_has_a_reason() -> None:
    assert all(entry.reason.strip() for entry in (*ALLOWED, *OTHER_TAGS))


def test_tracked_files_lists_what_git_tracks(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("a\n")
    (tmp_path / "untracked.md").write_text("b\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "docs/a.md"], check=True)
    assert tracked_files(tmp_path) == ["docs/a.md"]


def _tree(root: Path, files: Mapping[str, str | bytes]) -> list[str]:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_bytes(content.encode("utf-8"))
    return list(files)


#: A small tree: stale copies in a doc (CRLF) and an example, a current one,
#: an allowed test, a binary file, a directory and a path that is gone.
TREE: Mapping[str, str | bytes] = {
    "docs/guide.md": "Run vllm/vllm-openai:v0.31.0\r\nor busybox:1.38.0.\r\n",
    "examples/job.yaml": "image: python:3.13.4-slim\n",
    "examples/current.yaml": "image: python:3.14.9-slim\n",
    "tests/test_old.py": 'IMAGE = "vllm/vllm-openai:v0.6.0"\n',
    "images/logo.png": b"\x89PNG\r\n\x1a\n\xff\xfe busybox:1.0.0",
}


def test_find_copies_reads_every_checked_text_file(tmp_path: Path) -> None:
    paths = [*_tree(tmp_path, TREE), "docs", "docs/deleted.md"]
    copies = find_copies(tmp_path, PINS, paths)
    assert [(copy.path, copy.line, copy.tag) for copy in copies] == [
        ("docs/guide.md", 1, "v0.31.0"),
        ("docs/guide.md", 2, "1.38.0"),
        ("examples/job.yaml", 1, "3.13.4-slim"),
        ("examples/current.yaml", 1, "3.14.9-slim"),
    ]
    stale = find_stale_copies(tmp_path, PINS, paths)
    assert [str(copy) for copy in stale] == [
        "docs/guide.md:1: vllm/vllm-openai:v0.31.0 (pinned: v0.32.0)",
        "examples/job.yaml:1: python:3.13.4-slim (pinned: 3.14.9-slim)",
    ]


def test_find_copies_defaults_to_the_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _tree(tmp_path, TREE)
    monkeypatch.setattr(sync_image_refs, "tracked_files", lambda root: paths)
    assert len(find_stale_copies(tmp_path, PINS)) == 2
    assert find_copies(tmp_path, PINS, []) == []


def test_write_pinned_tags_rewrites_stale_copies_only(tmp_path: Path) -> None:
    paths = _tree(tmp_path, TREE)
    assert write_pinned_tags(tmp_path, PINS, paths) == {
        "docs/guide.md": 1,
        "examples/job.yaml": 1,
    }
    assert (tmp_path / "docs/guide.md").read_bytes() == (
        b"Run vllm/vllm-openai:v0.32.0\r\nor busybox:1.38.0.\r\n"
    )
    assert (tmp_path / "examples/job.yaml").read_text() == "image: python:3.14.9-slim\n"
    assert (tmp_path / "tests/test_old.py").read_text() == TREE["tests/test_old.py"]
    assert find_stale_copies(tmp_path, PINS, paths) == []
    assert write_pinned_tags(tmp_path, PINS, paths) == {}


def test_write_pinned_tags_defaults_to_the_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _tree(tmp_path, TREE)
    monkeypatch.setattr(sync_image_refs, "tracked_files", lambda root: paths)
    assert sorted(write_pinned_tags(tmp_path, PINS)) == ["docs/guide.md", "examples/job.yaml"]


#: TREE plus references on a tag that is not a copy: the full Python image
#: beside a copy in a doc, a floating vLLM tag beside a stale copy in an
#: example, a doc that an OTHER_TAGS entry covers for Python (but not vLLM),
#: and the same tags in an allowed test and a binary file.
OTHER_TREE: Mapping[str, str | bytes] = {
    **TREE,
    "docs/build.md": "FROM python:3.14 or python:3.14.9-slim\n",
    "examples/serve.yaml": "image: vllm/vllm-openai:v0.31.0\nimage: vllm/vllm-openai:latest\n",
    "docs/advice.md": "Prefer python:3.14-slim to python:3.14, or vllm/vllm-openai:nightly.\n",
    "tests/test_other.py": 'IMAGE = "python:3.14"\n',
    "images/other.png": b"\x89PNG\r\n\x1a\n\xff\xfe python:3.14",
}
#: The OTHER_TAGS the tests scan OTHER_TREE with.
ADVICE = (
    Allowed("docs/advice.md", "Compares the slim and the full image.", frozenset({"python"})),
)


def test_find_other_tags_leaves_out_copies_and_the_covered_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync_image_refs, "OTHER_TAGS", ADVICE)
    paths = [*_tree(tmp_path, OTHER_TREE), "docs", "docs/deleted.md"]
    assert [str(other) for other in find_other_tags(tmp_path, PINS, paths)] == [
        "docs/build.md:1: python:3.14 (pinned: 3.14.9-slim; not a copy of it)",
        "examples/serve.yaml:2: vllm/vllm-openai:latest (pinned: v0.32.0; not a copy of it)",
        "docs/advice.md:1: vllm/vllm-openai:nightly (pinned: v0.32.0; not a copy of it)",
    ]
    # The covered doc's copies still follow their pins.
    (tmp_path / "docs/advice.md").write_text("python:3.13.4-slim and python:3.14\n")
    assert [copy.path for copy in find_stale_copies(tmp_path, PINS, ["docs/advice.md"])] == [
        "docs/advice.md"
    ]
    assert find_other_tags(tmp_path, PINS, ["docs/advice.md"]) == []


def test_find_other_tags_defaults_to_the_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _tree(tmp_path, OTHER_TREE)
    monkeypatch.setattr(sync_image_refs, "OTHER_TAGS", ())
    monkeypatch.setattr(sync_image_refs, "tracked_files", lambda root: paths)
    assert [other.path for other in find_other_tags(tmp_path, PINS)] == [
        "docs/build.md",
        "examples/serve.yaml",
        "docs/advice.md",
        "docs/advice.md",
        "docs/advice.md",
    ]


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A small checkout with two stale copies, scanned with ``PINS``."""
    paths = _tree(tmp_path, TREE)
    monkeypatch.setattr(sync_image_refs, "load_pins", lambda: PINS)
    monkeypatch.setattr(sync_image_refs, "tracked_files", lambda root: paths)
    return tmp_path


def test_check_lists_each_stale_copy_and_names_the_write_command(
    tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {path: (tree / path).read_bytes() for path in TREE}
    assert sync_image_refs.main(["--check"], root=tree) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "docs/guide.md:1: vllm/vllm-openai:v0.31.0 (pinned: v0.32.0)",
        "examples/job.yaml:1: python:3.13.4-slim (pinned: 3.14.9-slim)",
    ]
    assert "2 reference(s) differ from gco/stacks/default_images.json" in err
    assert f"Update them with: {WRITE_COMMAND}" in err
    assert "needs an ALLOWED entry in scripts/sync_image_refs.py" in err
    assert {path: (tree / path).read_bytes() for path in TREE} == before


def test_write_then_check_passes(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert sync_image_refs.main(["--write"], root=tree) == 0
    assert capsys.readouterr().out.splitlines() == [
        "docs/guide.md: 1 reference(s) moved to the pinned tag",
        "examples/job.yaml: 1 reference(s) moved to the pinned tag",
        "Updated 2 reference(s) in 2 file(s).",
    ]
    assert sync_image_refs.main(["--check"], root=tree) == 0
    assert capsys.readouterr().out == (
        "Every copy of the 4 default images is on its pinned tag "
        "(gco/stacks/default_images.json).\n"
    )


@pytest.fixture
def other_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """OTHER_TREE as a checkout, scanned with ``PINS`` and ``ADVICE`` as OTHER_TAGS."""
    paths = _tree(tmp_path, OTHER_TREE)
    monkeypatch.setattr(sync_image_refs, "load_pins", lambda: PINS)
    monkeypatch.setattr(sync_image_refs, "tracked_files", lambda root: paths)
    monkeypatch.setattr(sync_image_refs, "OTHER_TAGS", ADVICE)
    return tmp_path


#: What --check and --write print for OTHER_TREE's references on another tag.
OTHER_TAG_LINES = [
    "docs/build.md:1: python:3.14 (pinned: 3.14.9-slim; not a copy of it)",
    "examples/serve.yaml:2: vllm/vllm-openai:latest (pinned: v0.32.0; not a copy of it)",
    "docs/advice.md:1: vllm/vllm-openai:nightly (pinned: v0.32.0; not a copy of it)",
]


def test_check_also_lists_the_references_on_a_tag_that_is_not_a_copy(
    other_tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {path: (other_tree / path).read_bytes() for path in OTHER_TREE}
    assert sync_image_refs.main(["--check"], root=other_tree) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "docs/guide.md:1: vllm/vllm-openai:v0.31.0 (pinned: v0.32.0)",
        "examples/job.yaml:1: python:3.13.4-slim (pinned: 3.14.9-slim)",
        "examples/serve.yaml:1: vllm/vllm-openai:v0.31.0 (pinned: v0.32.0)",
        *OTHER_TAG_LINES,
    ]
    assert "3 reference(s) differ from gco/stacks/default_images.json" in err
    assert "3 reference(s) name a default image on a tag that is not a copy of its pin" in err
    assert f"which {WRITE_COMMAND} cannot move" in err
    assert "give its path an OTHER_TAGS entry with the reason" in err
    assert {path: (other_tree / path).read_bytes() for path in OTHER_TREE} == before


def test_write_moves_the_copies_and_lists_what_it_cannot_move(
    other_tree: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert sync_image_refs.main(["--write"], root=other_tree) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "docs/guide.md: 1 reference(s) moved to the pinned tag",
        "examples/job.yaml: 1 reference(s) moved to the pinned tag",
        "examples/serve.yaml: 1 reference(s) moved to the pinned tag",
        "Updated 3 reference(s) in 3 file(s).",
        *OTHER_TAG_LINES,
    ]
    assert f"which {WRITE_COMMAND} cannot move" in err
    assert (other_tree / "examples/serve.yaml").read_text() == (
        "image: vllm/vllm-openai:v0.32.0\nimage: vllm/vllm-openai:latest\n"
    )
    # What is left for a person is what --check still reports.
    assert sync_image_refs.main(["--check"], root=other_tree) == 1
    out, err = capsys.readouterr()
    assert out.splitlines() == OTHER_TAG_LINES
    assert "differ from" not in err


@pytest.mark.parametrize("argv", [[], ["--check", "--write"]])
def test_exactly_one_mode_is_required(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        sync_image_refs.main(argv)
    assert excinfo.value.code == 2


@pytest.mark.parametrize("on_path", [True, False])
def test_load_pins_imports_gco_from_the_checkout(
    on_path: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = str(sync_image_refs.REPO_ROOT)
    paths = [entry for entry in sys.path if entry != root]
    monkeypatch.setattr(sys, "path", [root, *paths] if on_path else paths)
    assert sync_image_refs.load_pins() is DEFAULT_IMAGES
    assert sys.path.count(root) == 1


# ---------------------------------------------------------------------------
# The repository
# ---------------------------------------------------------------------------


def test_every_copy_of_a_default_image_is_on_its_pinned_tag() -> None:
    stale = find_stale_copies(REPO_ROOT, DEFAULT_IMAGES)
    assert not stale, (
        "These copies of a default image differ from gco/stacks/default_images.json:\n"
        + "\n".join(f"  {copy}" for copy in stale)
        + f"\nRun `{WRITE_COMMAND}`. A copy that must keep its tag (history, or a pin "
        "of its own) needs an ALLOWED entry in scripts/sync_image_refs.py."
    )


def test_every_pin_has_a_copy_and_every_allowed_path_exists() -> None:
    copied = {copy.image.name for copy in find_copies(REPO_ROOT, DEFAULT_IMAGES)}
    assert copied == set(DEFAULT_IMAGES), f"no copy of {sorted(set(DEFAULT_IMAGES) - copied)}"
    tracked = tracked_files(REPO_ROOT)
    for entry in ALLOWED:
        assert any(PurePosixPath(path).full_match(entry.glob) for path in tracked), entry.glob


def test_every_reference_to_a_default_image_on_another_kind_of_tag_is_allowed() -> None:
    others = find_other_tags(REPO_ROOT, DEFAULT_IMAGES)
    assert not others, (
        "These references name a default image on a tag that is not a copy of its pin "
        "(another variant, a shorter release number or none):\n"
        + "\n".join(f"  {other}" for other in others)
        + "\nPut each on the pinned tag, or give its path an OTHER_TAGS entry with the "
        "reason in scripts/sync_image_refs.py."
    )


def test_every_other_tags_entry_names_its_images_and_is_still_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_image_refs, "OTHER_TAGS", ())
    others = find_other_tags(REPO_ROOT, DEFAULT_IMAGES)
    for entry in OTHER_TAGS:
        assert entry.images, f"{entry.glob}: an OTHER_TAGS entry names its images"
        assert any(
            PurePosixPath(other.path).full_match(entry.glob) and other.image.name in entry.images
            for other in others
        ), f"{entry.glob} names no {sorted(entry.images)} image on another tag; drop its entry"


#: A RayCluster's ``spec.rayVersion``, quoted or not.
_RAY_VERSION_RE = re.compile(r"""\brayVersion:\s*['"]?(?P<version>[^'"\s]+)""")
#: The release number at the start of an image tag: ``2.59.0`` of ``2.59.0-py312``.
_TAG_RELEASE_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*")


def test_every_ray_version_names_the_ray_pin_release() -> None:
    # KubeRay needs spec.rayVersion to name the release the head and worker
    # images run. The sync script moves only the image references, so this
    # catches a rayVersion a Ray bump leaves behind.
    release = _TAG_RELEASE_RE.match(DEFAULT_IMAGES["ray"].tag)
    assert release is not None, DEFAULT_IMAGES["ray"].tag
    versions = {}
    for path in tracked_files(REPO_ROOT):
        if not path.endswith((".yaml", ".yml", ".md")) or "ray" in allowed_images(
            path, DEFAULT_IMAGES
        ):
            continue
        text = (REPO_ROOT / path).read_text(encoding="utf-8")
        for match in _RAY_VERSION_RE.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            versions[f"{path}:{line}"] = match["version"]
    assert versions, "no spec.rayVersion left to check; drop this test"
    stale = {where: version for where, version in versions.items() if version != release[0]}
    assert not stale, (
        f"spec.rayVersion must name the release of the ray pin ({release[0]}, "
        f"gco/stacks/default_images.json): {stale}"
    )


#: Docker Hub's official ``pytorch`` image, in any of its spellings.
_OFFICIAL_PYTORCH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:docker\.io/)?(?:library/)?pytorch:\w[\w.-]*"
)


def test_no_reference_names_an_official_pytorch_image() -> None:
    # Docker Hub publishes no official pytorch image (library/pytorch is a
    # 404), so the API guide's Jobs on pytorch:latest named an image no node
    # can pull. PyTorch's images are pytorch/pytorch, whose pin the copies
    # follow; a reference without the namespace is not one of them.
    offenders = []
    for path in tracked_files(REPO_ROOT):
        if "pytorch" in allowed_images(path, DEFAULT_IMAGES):
            continue
        try:
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        offenders += [
            f"{path}:{text.count(chr(10), 0, match.start()) + 1}: {match[0]}"
            for match in _OFFICIAL_PYTORCH_RE.finditer(text)
        ]
    assert not offenders, (
        f"Docker Hub has no official pytorch image; name {default_image('pytorch')}: {offenders}"
    )


@pytest.mark.parametrize(
    ("text", "official"),
    [
        ('"image": "pytorch:latest"', True),
        ("image: docker.io/library/pytorch:2.13.0", True),
        ("library/pytorch:2.13.0", True),
        ("image: pytorch/pytorch:2.13.0-cuda13.0-cudnn9-runtime", False),
        ("docker.io/pytorch/pytorch:latest", False),
        ("torch-distributed runtime on pytorch: the trainer", False),
    ],
)
def test_the_official_pytorch_pattern(text: str, official: bool) -> None:
    assert bool(_OFFICIAL_PYTORCH_RE.search(text)) is official


def test_the_code_defaults_read_the_pins() -> None:
    from cli.files import _helper_pod_manifest
    from cli.images import _DISAGGREGATED_DEFAULT_IMAGE
    from gco.stacks.constants import MOONCAKE_MASTER_DEFAULT_IMAGE

    assert MOONCAKE_MASTER_DEFAULT_IMAGE == _DISAGGREGATED_DEFAULT_IMAGE == default_image("vllm")
    manifest = json.loads(
        _helper_pod_manifest(
            pod_name="gco-list-helper-x",
            namespace="gco-jobs",
            pvc_name="claim",
            mount_path="/efs",
            app_label="gco-list-helper",
        )
    )
    assert manifest["spec"]["containers"][0]["image"] == default_image("busybox")


def test_the_pins_ship_in_the_wheel() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = pyproject["tool"]["setuptools"]["package-data"]
    assert default_images.DEFAULT_IMAGES_PATH.name in package_data["gco.stacks"]
