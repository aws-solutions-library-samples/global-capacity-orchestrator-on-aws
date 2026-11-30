"""Where `gco` and the MCP server look for `cdk.json` (`gco/cdk_json_paths.py`): the working directory's, with every command but a help page refused below a GCO checkout's root.

``is_checkout_root`` decides what marks a checkout's root (``cdk.json`` beside
``app.py`` and the ``gco`` package, so an unrelated project's ``cdk.json``
does not count) and ``enclosing_checkout_root`` finds the checkout a
directory without a ``cdk.json`` is below. ``gco``'s group callback refuses
such a directory with one line naming the root, for every command and before
any of them does any work, while help pages still answer: ``gco --help``,
``gco --version`` and a command's ``--help`` before any ``--``, each with the
help option names Click gives that command (``cli.output.asks_for_help``);
outside any checkout, beside an unrelated project's ``cdk.json``, and in a
directory the MCP server names with ``set_project_root``, nothing is
refused. The ``gco`` function ``scripts/setup-dev-alias.sh`` writes repeats
the rule in shell, and its files, message and help option are pinned to
these. The last tests pin which lookup each command family uses: the CLI
configuration, the status commands, the preflights, the offline policy
check, the stack manager and the config edits all read the working
directory's ``cdk.json`` (an explicit ``--config-path`` as given), and only
the MCP server's project root walks up to the nearest one. The server's
``GCO_PROJECT_ROOT`` follows the rule: a directory below a checkout's root
with no ``cdk.json`` of its own (the checkout's ``gco_mcp/``, a relative
path, a symlink) means the checkout's root, with one warning naming both, so
a ``gco`` child, this checkout's CLI, runs there instead of refusing; any
other directory is used as given.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from cli import cluster_ui, eks_capabilities, pcs_preflight, stacks
from cli import config as cli_config
from cli.commands import jobs_cmd, stacks_cmd
from cli.config import get_config, refuse_below_checkout_root, set_project_root
from cli.errors import GCOError
from cli.main import cli
from cli.managed_config import ManagedConfigError, get_deployment_regions_status
from cli.output import StructuredOutputGroup, asks_for_help
from gco.cdk_json_paths import (
    CDK_JSON,
    CHECKOUT_ROOT_FILES,
    enclosing_checkout_root,
    is_checkout_root,
    nearest_cdk_json,
    run_from_checkout_root,
    working_directory_cdk_json,
)
from gco_mcp import cli_runner

ROOT = Path(__file__).resolve().parent.parent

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


def _write_cdk_json(directory: Path, context: dict[str, object]) -> Path:
    path = directory / CDK_JSON
    path.write_text(json.dumps({"context": context}), encoding="utf-8")
    return path


def _make_checkout(root: Path, context: dict[str, object] | None = None) -> Path:
    """Make ``root`` a GCO checkout's root: cdk.json beside app.py and the gco package."""
    (root / "gco").mkdir(parents=True, exist_ok=True)
    (root / "gco" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app.py").write_text("", encoding="utf-8")
    _write_cdk_json(root, _CONTEXT if context is None else context)
    return root


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A GCO checkout's root holding ``_CONTEXT``, with an empty ``sub/dir`` below it."""
    root = _make_checkout(tmp_path / "checkout")
    (root / "sub" / "dir").mkdir(parents=True)
    return root


@pytest.fixture
def clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No user config file and no ``GCO_*`` settings, so cdk.json alone sets the project."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("GCO_PROJECT_NAME", "GCO_DEFAULT_REGION", "GCO_GLOBAL_REGION"):
        monkeypatch.delenv(name, raising=False)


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


class TestIsCheckoutRoot:
    def test_cdk_json_beside_app_py_and_the_gco_package(self, checkout: Path) -> None:
        assert CHECKOUT_ROOT_FILES == ("cdk.json", "app.py", "gco/__init__.py")
        assert is_checkout_root(checkout)

    @pytest.mark.parametrize("missing", CHECKOUT_ROOT_FILES)
    def test_every_file_is_needed(self, missing: str, checkout: Path) -> None:
        """An unrelated CDK app has a cdk.json and often an app.py, but no gco package."""
        (checkout / missing).unlink()
        assert not is_checkout_root(checkout)

    @pytest.mark.parametrize("name", CHECKOUT_ROOT_FILES)
    def test_a_directory_by_a_files_name_does_not_count(self, name: str, checkout: Path) -> None:
        (checkout / name).unlink()
        (checkout / name).mkdir()
        assert not is_checkout_root(checkout)

    def test_a_subdirectory_is_not_one(self, checkout: Path) -> None:
        assert not is_checkout_root(checkout / "sub")


class TestEnclosingCheckoutRoot:
    def test_a_subdirectory_is_below_the_checkouts_root(self, checkout: Path) -> None:
        assert enclosing_checkout_root(checkout / "sub" / "dir") == checkout
        assert enclosing_checkout_root(checkout / "sub") == checkout

    def test_defaults_to_the_working_directory(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout / "sub")
        assert enclosing_checkout_root() == checkout

    def test_the_root_itself_is_not_below_it(self, checkout: Path) -> None:
        assert enclosing_checkout_root(checkout) is None

    def test_a_directory_with_its_own_cdk_json_is_not_refused(self, checkout: Path) -> None:
        """Like the checkout's .github/oidc_provider, a CDK app of its own; a directory counts too."""
        _write_cdk_json(checkout / "sub", {})
        assert enclosing_checkout_root(checkout / "sub") is None
        (checkout / "sub" / "dir" / "cdk.json").mkdir()
        assert enclosing_checkout_root(checkout / "sub" / "dir") is None

    def test_an_unrelated_projects_cdk_json_higher_up_does_not_count(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        (project / "src").mkdir(parents=True)
        _write_cdk_json(project, {})
        (project / "app.py").write_text("", encoding="utf-8")
        assert enclosing_checkout_root(project / "src") is None

    def test_the_walk_goes_past_an_unrelated_cdk_json_to_the_checkout(self, checkout: Path) -> None:
        _write_cdk_json(checkout / "sub", {})
        assert enclosing_checkout_root(checkout / "sub" / "dir") == checkout

    def test_of_nested_checkouts_the_nearest_counts(self, checkout: Path) -> None:
        inner = _make_checkout(checkout / "sub" / "worktree")
        (inner / "docs").mkdir()
        assert enclosing_checkout_root(inner / "docs") == inner
        assert enclosing_checkout_root(inner) is None

    def test_outside_any_checkout_there_is_none(self, tmp_path: Path) -> None:
        assert enclosing_checkout_root(tmp_path) is None


def test_the_dev_container_function_applies_the_same_rule() -> None:
    """``scripts/setup-dev-alias.sh`` repeats the rule in shell; tests/BATS runs that function.

    Its container sees only the working directory, so the function refuses on
    the host: when the directory has no cdk.json and a parent holds every
    file of ``CHECKOUT_ROOT_FILES``, with the line gco prints.
    """
    script = (ROOT / "scripts" / "setup-dev-alias.sh").read_text(encoding="utf-8")
    assert '[ ! -e "\\$PWD/cdk.json" ]' in script
    assert " && ".join(f'[ -f "\\$_gco_root/{name}" ]' for name in CHECKOUT_ROOT_FILES) in script
    line = f"✗ {run_from_checkout_root(Path('%s'), Path('%s'))}\\n"
    assert f'printf \'{line}\' "\\$_gco_here" "\\$_gco_root" "\\$_gco_root" >&2' in script


def _help_option_names(command: click.Command, ctx: click.Context) -> set[tuple[str, ...]]:
    """The help option names Click gives ``command`` and each command below it."""
    names = {tuple(command.get_help_option_names(ctx)) if command.add_help_option else ()}
    if isinstance(command, click.Group):
        for name in command.list_commands(ctx):
            subcommand = command.get_command(ctx, name)
            assert subcommand is not None
            sub_ctx = subcommand.context_class(
                subcommand, parent=ctx, info_name=name, **subcommand.context_settings
            )
            names |= _help_option_names(subcommand, sub_ctx)
    return names


def test_every_command_takes_help_as_its_only_help_option() -> None:
    """No command sets help option names of its own, so the dev-container function looks for ``--help``.

    The CLI reads each command's names from Click (``cli.output.asks_for_help``);
    the shell function cannot, and skips its refusal for ``--help`` alone.
    """
    root_ctx = cli.context_class(cli, info_name="gco", **cli.context_settings)
    assert _help_option_names(cli, root_ctx) == {("--help",)}
    script = (ROOT / "scripts" / "setup-dev-alias.sh").read_text(encoding="utf-8")
    assert "--help|--version) _gco_eager=1 ;;" in script
    assert "--help) _gco_eager=1; break ;;" in script


def test_the_refusal_is_one_line_naming_the_root() -> None:
    assert run_from_checkout_root(Path("/work/gco/docs"), Path("/work/gco")) == (
        "/work/gco/docs is inside the GCO checkout at /work/gco; "
        "run gco from /work/gco, where its cdk.json is."
    )
    assert run_from_checkout_root(Path("/a/b"), Path("/a"), "the harness") == (
        "/a/b is inside the GCO checkout at /a; run the harness from /a, where its cdk.json is."
    )


# =============================================================================
# The refusal: gco's group callback, before any command does any work
# =============================================================================


#: A command from several families: configuration, the stack manager, a
#: config edit (with an explicit --config-path too), the dashboard with an
#: explicit --project-dir, a status command, the upgrade, and a group invoked
#: without its subcommand. The last ask for no help page: a --help after a --
#: is an argument, one given as a root option's value is that value, and
#: --version is the root group's option alone.
_COMMANDS = [
    ["config-cmd", "show"],
    ["stacks", "deploy-all", "-y"],
    ["stacks", "regions", "add", "us-west-2", "-y"],
    ["stacks", "regions", "list", "--config-path", "../../cdk.json"],
    ["dashboard", "start", "--project-dir", "../.."],
    ["status"],
    ["upgrade", "--check"],
    ["-o", "json", "jobs", "list"],
    ["stacks"],
    ["stacks", "status", "gco-us-east-1", "--", "--help"],
    ["--config", "--help", "status"],
    ["stacks", "--version"],
]

#: Help pages: a group, a nested group, a leaf, a leaf after its arguments
#: and options, after the root options and the -- that ends them, and a
#: group's --help before its command's name.
_HELP_PAGES = [
    ["stacks", "--help"],
    ["stacks", "regions", "--help"],
    ["stacks", "regions", "add", "--help"],
    ["stacks", "deploy", "gco-us-east-1", "-y", "--help"],
    ["-v", "-r", "us-east-1", "--", "stacks", "synth", "--help"],
    ["stacks", "--help", "deploy"],
]


class TestGcoRefusesBelowACheckoutRoot:
    @pytest.mark.parametrize("command", _COMMANDS, ids=" ".join)
    def test_every_command_refuses_before_doing_any_work(
        self, command: list[str], checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        here = checkout / "sub" / "dir"
        monkeypatch.chdir(here)
        before = (checkout / "cdk.json").read_bytes()
        with patch("cli.main.get_config", side_effect=AssertionError("configuration was read")):
            result = CliRunner().invoke(cli, command)
        assert result.exit_code == 1, result.output
        assert result.stdout == ""
        assert result.stderr == (
            f"✗ {Path.cwd()} is inside the GCO checkout at {checkout.resolve()}; "
            f"run gco from {checkout.resolve()}, where its cdk.json is.\n"
        )
        assert (checkout / "cdk.json").read_bytes() == before

    @pytest.mark.parametrize("option", ["--help", "--version"])
    def test_help_and_version_answer_everywhere(
        self, option: str, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout / "sub" / "dir")
        result = CliRunner().invoke(cli, [option])
        assert result.exit_code == 0, result.output
        assert "inside the GCO checkout" not in result.output
        assert ("Usage: " if option == "--help" else "version") in result.stdout

    @pytest.mark.parametrize("command", _HELP_PAGES, ids=" ".join)
    def test_a_commands_help_answers_with_the_page_it_prints_at_the_root(
        self, command: list[str], checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A help page reads no configuration, so it answers anywhere, as ``gco --help`` does."""
        monkeypatch.chdir(checkout)
        at_the_root = CliRunner().invoke(cli, command)
        monkeypatch.chdir(checkout / "sub" / "dir")
        before = (checkout / "cdk.json").read_bytes()
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0, result.output
        assert result.stderr == ""
        assert result.stdout.startswith("Usage: ")
        assert result.stdout == at_the_root.stdout
        assert (checkout / "cdk.json").read_bytes() == before

    def test_at_the_root_the_command_reads_the_checkouts_cdk_json(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch, clean_environment: None
    ) -> None:
        monkeypatch.chdir(checkout)
        result = CliRunner().invoke(cli, ["-o", "json", "config-cmd", "get", "project_name"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"project_name": "research"}

    @pytest.mark.parametrize("layout", ["outside-any-checkout", "below-an-unrelated-cdk-json"])
    def test_elsewhere_the_defaults_apply_as_before(
        self,
        layout: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        clean_environment: None,
    ) -> None:
        here = tmp_path / "work" / "src"
        here.mkdir(parents=True)
        if layout == "below-an-unrelated-cdk-json":
            _write_cdk_json(tmp_path / "work", {"project_name": "unrelated"})
        monkeypatch.chdir(here)
        result = CliRunner().invoke(cli, ["-o", "json", "config-cmd", "get", "project_name"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"project_name": "gco"}

    def test_a_directory_with_its_own_cdk_json_reads_that_one(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch, clean_environment: None
    ) -> None:
        _write_cdk_json(checkout / "sub", {"project_name": "oidc"})
        monkeypatch.chdir(checkout / "sub")
        result = CliRunner().invoke(cli, ["-o", "json", "config-cmd", "get", "project_name"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"project_name": "oidc"}


class TestRefuseBelowCheckoutRoot:
    def test_raises_the_cli_error_naming_the_root(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(checkout / "sub")
        with pytest.raises(GCOError) as raised:
            refuse_below_checkout_root()
        assert raised.value.exit_code == 1
        assert raised.value.message == run_from_checkout_root(Path.cwd(), checkout.resolve())

    def test_a_directory_the_mcp_server_names_is_used_as_given(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch, clean_environment: None
    ) -> None:
        """The server's working directory may be anywhere; it reads the root it resolved."""
        monkeypatch.chdir(checkout / "sub" / "dir")
        set_project_root(checkout / "sub")
        try:
            refuse_below_checkout_root()
            assert get_config().project_name == "gco"
            set_project_root(checkout)
            refuse_below_checkout_root()
            assert get_config().project_name == "research"
        finally:
            set_project_root(None)
        assert cli_config._project_root is None

    @pytest.mark.parametrize("where", ["root", "outside"])
    def test_nothing_is_refused_at_the_root_or_outside_a_checkout(
        self, where: str, checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        outside = tmp_path / "home"
        outside.mkdir()
        monkeypatch.chdir(checkout if where == "root" else outside)
        refuse_below_checkout_root()


def _help_cli() -> tuple[click.Group, list[bool]]:
    """A root group like gco's whose commands have help option names of their own.

    The root sets ``-h`` and ``--help``, which ``inherits`` and its ``leaf``
    take over; ``own`` sets ``--usage`` alone, ``bare`` has none, and ``host``
    loses ``-h`` to its own option. The callback records what
    :func:`asks_for_help` answers.
    """
    answers: list[bool] = []

    @click.group(
        cls=StructuredOutputGroup, context_settings={"help_option_names": ["-h", "--help"]}
    )
    @click.pass_context
    def root(ctx: click.Context) -> None:
        answers.append(asks_for_help(ctx))

    @root.group()
    @click.option("--profile")
    def inherits(profile: str | None) -> None:
        """A group with an option that takes a value."""

    @inherits.command()
    @click.argument("words", nargs=-1)
    def leaf(words: tuple[str, ...]) -> None:
        click.echo(f"leaf ran with {list(words)}")

    @root.command(context_settings={"help_option_names": ["--usage"]})
    def own() -> None:
        click.echo("own ran")

    @root.command(add_help_option=False)
    @click.argument("words", nargs=-1)
    def bare(words: tuple[str, ...]) -> None:
        click.echo(f"bare ran with {list(words)}")

    @root.command()
    @click.option("-h", "--host")
    def host(host: str | None) -> None:
        click.echo(f"host ran with {host}")

    return root, answers


class TestAsksForHelp:
    """``cli.output.asks_for_help`` takes each command's help option names from Click.

    Where it answers yes, Click prints that command's help page; where it
    answers no, Click runs the command or rejects the command line.
    """

    @pytest.mark.parametrize(
        "args",
        [
            ["inherits", "-h"],
            ["inherits", "--help"],
            ["inherits", "leaf", "-h"],
            ["inherits", "--profile", "dev", "leaf", "a", "--help"],
            ["inherits", "-h", "leaf"],
            ["own", "--usage"],
            ["host", "-h", "example.com", "--help"],
        ],
        ids=" ".join,
    )
    def test_a_help_option_of_the_command_it_is_given_to_asks_for_help(
        self, args: list[str]
    ) -> None:
        root, answers = _help_cli()
        result = CliRunner().invoke(root, args)
        assert answers == [True]
        assert result.exit_code == 0, result.output
        assert result.stdout.startswith("Usage: ")

    @pytest.mark.parametrize(
        ("args", "exit_code", "output"),
        [
            (["inherits", "leaf", "a"], 0, "leaf ran with ['a']"),
            (["inherits", "leaf", "--", "-h"], 0, "leaf ran with ['-h']"),
            (["own"], 0, "own ran"),
            (["own", "-h"], 2, "No such option '-h'"),
            (["bare", "--help"], 2, "No such option '--help'"),
            (["bare", "--", "--help"], 0, "bare ran with ['--help']"),
            (["host", "-h", "example.com"], 0, "host ran with example.com"),
        ],
        ids=lambda value: " ".join(value) if isinstance(value, list) else None,
    )
    def test_anything_else_does_not(self, args: list[str], exit_code: int, output: str) -> None:
        root, answers = _help_cli()
        result = CliRunner().invoke(root, args)
        assert answers == [False]
        assert result.exit_code == exit_code, result.output
        assert output in result.output

    def test_the_root_groups_own_help_never_reaches_the_callback(self) -> None:
        root, answers = _help_cli()
        result = CliRunner().invoke(root, ["-h"])
        assert result.exit_code == 0
        assert answers == []

    def test_a_context_the_group_resolved_no_command_in_asks_for_none(self) -> None:
        root, _answers = _help_cli()
        assert asks_for_help(click.Context(root)) is False


# =============================================================================
# Which lookup each caller uses
# =============================================================================


_LAYOUTS = ["in-the-working-directory", "in-a-parent", "nowhere"]


def _enter(layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "sub").mkdir()
    if layout != "nowhere":
        (tmp_path / "cdk.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path if layout == "in-the-working-directory" else tmp_path / "sub")


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_the_stack_manager_reads_the_working_directorys_cdk_json(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CDK app runs from the working directory and the toggles edit its cdk.json."""
    _enter(layout, tmp_path, monkeypatch)
    own = Path.cwd() / "cdk.json"
    assert stacks._find_cdk_json() == (own if layout == "in-the-working-directory" else None)
    assert stacks.StackManager._find_project_root(object()) == Path.cwd()


@pytest.mark.parametrize("layout", _LAYOUTS)
def test_the_mcp_server_roots_its_children_at_the_nearest_cdk_json(
    layout: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's own project-root resolution still walks up; its children run from the root."""
    _enter(layout, tmp_path, monkeypatch)
    monkeypatch.delenv("GCO_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(cli_runner, "__file__", str(tmp_path / "site" / "gco_mcp" / "x.py"))
    nearest = nearest_cdk_json()
    expected = nearest.parent if nearest is not None else Path.cwd()
    assert cli_runner._resolve_project_root() == expected


def _moved_up_warning(directory: Path, root: Path) -> str:
    """What the MCP server prints when ``GCO_PROJECT_ROOT`` names ``directory`` below ``root``."""
    return (
        f"gco-mcp: GCO_PROJECT_ROOT names {directory}, which is inside the GCO checkout at "
        f"{root} and has no cdk.json, so gco would refuse to run there; using {root}.\n"
    )


class TestTheMcpServersProjectRootSetting:
    """``GCO_PROJECT_ROOT`` follows the rule ``gco`` applies to its working directory.

    Every ``gco`` child runs from the server's project root, so a directory
    below a checkout's root with no cdk.json of its own, where each child
    would refuse to run, means that checkout's root, with one warning that
    names both. Any other directory is used as given.
    """

    @pytest.fixture(autouse=True)
    def _installed_server(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A server outside any checkout, so the setting alone decides."""
        monkeypatch.setattr(cli_runner, "__file__", str(tmp_path / "site" / "gco_mcp" / "x.py"))

    @pytest.mark.parametrize("below", ["gco_mcp", "sub", "sub/dir"])
    def test_a_directory_below_a_checkouts_root_means_the_root(
        self,
        below: str,
        checkout: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A checkout's gco_mcp/ is the natural value for an MCP client's configuration."""
        directory = checkout / below
        directory.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("GCO_PROJECT_ROOT", str(directory))
        root = checkout.resolve()
        assert cli_runner._resolve_project_root() == root
        assert capsys.readouterr().err == _moved_up_warning(directory.resolve(), root)

    def test_a_relative_path_or_a_symlink_is_resolved_first(
        self,
        checkout: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """The rule applies to the directory the children would run in."""
        root = checkout.resolve()
        link = tmp_path / "link-to-sub"
        link.symlink_to(checkout / "sub", target_is_directory=True)
        monkeypatch.setenv("GCO_PROJECT_ROOT", str(link))
        assert cli_runner._resolve_project_root() == root
        monkeypatch.chdir(checkout)
        monkeypatch.setenv("GCO_PROJECT_ROOT", "sub/dir")
        assert cli_runner._resolve_project_root() == root
        assert capsys.readouterr().err == (
            _moved_up_warning(root / "sub", root) + _moved_up_warning(root / "sub" / "dir", root)
        )

    @pytest.mark.parametrize(
        "where", ["the root", "own cdk.json", "outside any checkout", "unrelated project"]
    )
    def test_any_other_directory_is_used_as_given(
        self,
        where: str,
        checkout: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        if where == "the root":
            directory = checkout
        elif where == "own cdk.json":
            directory = checkout / "sub"
            _write_cdk_json(directory, {"project_name": "own"})
        elif where == "outside any checkout":
            directory = tmp_path / "elsewhere"
            directory.mkdir()
        else:  # an unrelated CDK app's subdirectory: no gco package beside its cdk.json
            (tmp_path / "project" / "src").mkdir(parents=True)
            _write_cdk_json(tmp_path / "project", {})
            directory = tmp_path / "project" / "src"
        monkeypatch.setenv("GCO_PROJECT_ROOT", str(directory))
        assert cli_runner._resolve_project_root() == directory.resolve()
        assert capsys.readouterr().err == ""

    def test_the_gco_children_run_from_the_checkouts_root(
        self,
        checkout: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        clean_environment: None,
    ) -> None:
        """End to end, with this checkout's CLI: the child answers instead of refusing."""
        gco = tmp_path / "bin" / "gco"
        gco.parent.mkdir()
        gco.write_text(
            f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
            "from cli.main import main\nmain()\n",
            encoding="utf-8",
        )
        gco.chmod(0o755)
        monkeypatch.setattr(cli_runner, "_gco_executable", lambda: str(gco))
        monkeypatch.setenv("GCO_PROJECT_ROOT", str(checkout / "sub"))
        monkeypatch.setattr(cli_runner, "PROJECT_ROOT", cli_runner._resolve_project_root())

        answer = cli_runner._run_cli("config-cmd", "get", "project_name")
        assert json.loads(answer) == {"project_name": "research"}

        # Run from the subdirectory as given, as before, every child refused.
        monkeypatch.setattr(cli_runner, "PROJECT_ROOT", checkout / "sub")
        refused = json.loads(cli_runner._run_cli("config-cmd", "get", "project_name"))
        refusal = run_from_checkout_root((checkout / "sub").resolve(), checkout.resolve())
        assert refused == {"error": f"✗ {refusal}", "exit_code": 1}


class TestWhichLookupEachCallerUses:
    """Every command reads the working directory's cdk.json; below a checkout's root none runs."""

    def test_from_a_subdirectory_every_reader_misses_the_checkouts_cdk_json(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch, clean_environment: None
    ) -> None:
        """What the commands would read there, called past the group callback's refusal."""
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
        assert get_config().project_name == "gco"
        assert stacks._find_cdk_json() is None
        assert stacks.StackManager._find_project_root(object()) == Path.cwd()
        with pytest.raises(ManagedConfigError, match=r"not found in the current directory\. "):
            get_deployment_regions_status()

    def test_at_the_checkouts_root_every_reader_finds_it(
        self, checkout: Path, monkeypatch: pytest.MonkeyPatch, clean_environment: None
    ) -> None:
        monkeypatch.chdir(checkout)
        assert cluster_ui.load_cdk_context()["project_name"] == "research"
        assert eks_capabilities.load_eks_capabilities_config()["kro"]["enabled"] is False
        assert pcs_preflight.load_pcs_config("us-east-1")["enabled"] is False
        assert jobs_cmd._cdk_job_validation_policy()[0] == _CONTEXT["job_validation_policy"]
        assert stacks_cmd._project_name() == "research"
        assert get_config().project_name == "research"
        assert stacks._find_cdk_json() == Path.cwd() / "cdk.json"
        assert stacks.StackManager._find_project_root(object()) == Path.cwd()
        status = get_deployment_regions_status()
        assert status["config_path"] == str(Path.cwd() / "cdk.json")
        assert status["regional"] == ["us-east-1"]

    def test_an_explicit_config_path_is_used_as_given(
        self, checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Wherever it is: here a cdk.json in a subdirectory, read from outside the checkout."""
        regions = dict.fromkeys(("global", "api_gateway", "monitoring"), "eu-west-1")
        explicit = _write_cdk_json(
            checkout / "sub", {"deployment_regions": {**regions, "regional": ["eu-west-1"]}}
        )
        outside = tmp_path / "home"
        outside.mkdir()
        monkeypatch.chdir(outside)
        status = get_deployment_regions_status(config_path=explicit)
        assert status["config_path"] == str(explicit)
        assert status["regional"] == ["eu-west-1"]
