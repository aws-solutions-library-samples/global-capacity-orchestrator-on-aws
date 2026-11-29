"""Where the CLI and the MCP server look for `cdk.json` (`gco/cdk_json_paths.py`), and which lookup each caller uses.

``working_directory_cdk_json`` (an explicit path, else the working
directory's ``cdk.json``) and ``nearest_cdk_json`` (the working directory or
the nearest parent holding one) replaced copies in the CLI and the MCP server.
The walk still has two copies in ``cli/stacks.py`` (``_find_cdk_json`` and
``StackManager._find_project_root``), which are checked against the helper
here until they call it. The last tests pin which lookup each command family
uses, because they differ: the status commands, preflights and offline policy
check read only the working directory, while the config edits walk up.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cli import cluster_ui, eks_capabilities, pcs_preflight, stacks
from cli.commands import jobs_cmd, stacks_cmd
from cli.managed_config import get_deployment_regions_status
from gco.cdk_json_paths import CDK_JSON, nearest_cdk_json, working_directory_cdk_json
from gco_mcp import cli_runner

_CONTEXT = {
    "project_name": "research",
    "deployment_regions": {
        "global": "us-east-2",
        "api_gateway": "us-east-2",
        "monitoring": "us-east-2",
        "regional": ["us-east-1"],
    },
    "job_validation_policy": {"allowed_namespaces": ["gco-jobs"]},
}


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A directory holding a cdk.json, with an empty ``sub/dir`` below it."""
    (tmp_path / CDK_JSON).write_text(json.dumps({"context": _CONTEXT}), encoding="utf-8")
    (tmp_path / "sub" / "dir").mkdir(parents=True)
    return tmp_path


class TestWorkingDirectoryCdkJson:
    def test_is_the_working_directorys_file_whether_or_not_it_exists(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        assert working_directory_cdk_json() == Path.cwd() / "cdk.json"
        assert not working_directory_cdk_json().exists()

    def test_an_explicit_path_wins(self, tmp_path: Path) -> None:
        explicit = tmp_path / "elsewhere.json"
        assert working_directory_cdk_json(explicit) is explicit


class TestNearestCdkJson:
    def test_finds_the_working_directorys_file(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout)
        assert nearest_cdk_json() == Path.cwd() / "cdk.json"

    def test_walks_up_from_a_subdirectory(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout / "sub" / "dir")
        assert nearest_cdk_json() == Path.cwd().parent.parent / "cdk.json"

    def test_starts_where_it_is_told(self, checkout: Path) -> None:
        assert nearest_cdk_json(checkout / "sub") == checkout / "cdk.json"

    def test_is_none_when_no_directory_up_to_the_root_holds_one(self, tmp_path: Path) -> None:
        assert nearest_cdk_json(tmp_path) is None

    def test_any_entry_named_cdk_json_counts(self, tmp_path: Path) -> None:
        """Like the copies it replaced, existence is enough (a directory counts)."""
        (tmp_path / "cdk.json").mkdir()
        assert nearest_cdk_json(tmp_path) == tmp_path / "cdk.json"


_LAYOUTS = ["in-the-working-directory", "in-a-parent", "nowhere"]


def _enter(layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "sub").mkdir()
    if layout != "nowhere":
        (tmp_path / "cdk.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path if layout == "in-the-working-directory" else tmp_path / "sub")


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_the_walks_left_in_cli_stacks_find_the_same_file(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``cli/stacks.py`` keeps two copies of the walk; they must agree with the helper."""
    _enter(layout, tmp_path, monkeypatch)
    nearest = nearest_cdk_json()
    assert stacks._find_cdk_json() == nearest
    root = stacks.StackManager._find_project_root(object())
    assert root == (nearest.parent if nearest is not None else Path.cwd())


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_the_mcp_server_roots_its_children_at_the_nearest_cdk_json(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enter(layout, tmp_path, monkeypatch)
    monkeypatch.delenv("GCO_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(cli_runner, "__file__", str(tmp_path / "site" / "gco_mcp" / "x.py"))
    nearest = nearest_cdk_json()
    expected = nearest.parent if nearest is not None else Path.cwd()
    assert cli_runner._resolve_project_root() == expected


class TestWhichLookupEachCallerUses:
    """From a subdirectory of a checkout, the readers miss cdk.json and the editors find it."""

    def test_the_status_and_preflight_readers_read_only_the_working_directory(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout / "sub" / "dir")
        missing = str(Path.cwd() / "cdk.json")
        with pytest.raises(RuntimeError, match=r"cdk\.json not found at") as cluster:
            cluster_ui.load_cdk_context()
        with pytest.raises(RuntimeError, match=r"cdk\.json not found at") as capabilities:
            eks_capabilities.load_eks_capabilities_config()
        with pytest.raises(pcs_preflight.PcsPreflightError, match=r"cdk\.json not found at") as pcs:
            pcs_preflight.load_pcs_config("us-east-1")
        with pytest.raises(FileNotFoundError, match=r"no cdk\.json at") as offline:
            jobs_cmd._cdk_job_validation_policy()
        for raised in (cluster, capabilities, pcs, offline):
            assert missing in str(raised.value)
        assert stacks_cmd._project_name() == "gco"

    def test_the_same_readers_find_it_in_the_checkout_root(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout)
        assert cluster_ui.load_cdk_context()["project_name"] == "research"
        assert eks_capabilities.load_eks_capabilities_config()["kro"]["enabled"] is False
        assert pcs_preflight.load_pcs_config("us-east-1")["enabled"] is False
        assert jobs_cmd._cdk_job_validation_policy()[0] == _CONTEXT["job_validation_policy"]
        assert stacks_cmd._project_name() == "research"

    def test_the_config_editors_walk_up(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout / "sub" / "dir")
        status = get_deployment_regions_status()
        assert status["config_path"] == str(Path.cwd().parent.parent / "cdk.json")
        assert status["regional"] == ["us-east-1"]
