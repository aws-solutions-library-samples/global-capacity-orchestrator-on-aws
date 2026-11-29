"""The upgrade compatibility check (``scripts/upgrade_validation/compat.py``):
whether the previous release's ``gco upgrade``, its own modules still in
memory, can load this commit's modules during its stack cycle. Against small
synthetic previous-release and new trees in `tmp_path`, with the probe and
inspector interpreters really run: a name a newly loaded module imports from an
in-memory module that lacks it (relative and absolute imports, `from pkg import
submodule`, a plain `import`, transitive loading, the v9.4.0 `project_cdk_json`
failure), a submodule of an in-memory module that became a package, a module or
name the previous release imports that this commit renamed or removed, a call
either side makes across the boundary that no longer binds (`*args` calls not
bound, rebound names left alone), what the walk leaves out (unreached code,
`TYPE_CHECKING` and `ImportError`-guarded imports) and what it follows
(start-up callbacks, a library subclass's methods, methods by the names read
off objects, dispatch tables, a module `__getattr__`), a clean pair, the source
fallback when this interpreter cannot import a module, the failures that stop
the check (an import error, refused network access, no upgrade command, a
module from another tree, a timeout, no answer), and the command-line exit
statuses.

Each tree holds a miniature ``gco``: a Click group with an ``upgrade`` command
whose stack manager imports ``cli.mirror`` inside a method, the way v9.4.0's
stack manager imports the image mirror.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from scripts.upgrade_validation import compat

REPO_ROOT = Path(__file__).resolve().parent.parent


def _source(text: str) -> str:
    return textwrap.dedent(text).lstrip("\n")


#: The previous release: ``gco upgrade`` reaches ``StackManager.deploy_orchestrated``,
#: which imports ``cli.mirror`` (not in memory) and calls its ``run``.
PREVIOUS: dict[str, str] = {
    path: _source(text)
    for path, text in {
        "cli/__init__.py": "",
        "cli/main.py": """
            import click

            from .commands.upgrade_cmd import upgrade
            from .config import get_config


            @click.group()
            @click.option("--output", "-o", default=None)
            def cli(output):
                get_config()


            cli.add_command(upgrade)
        """,
        "cli/commands/__init__.py": "",
        "cli/commands/upgrade_cmd.py": """
            import click


            def _validate_enable(ctx, param, value):
                from gco.enablement import route

                return route(value)


            @click.command("upgrade")
            @click.option("--yes", is_flag=True)
            @click.option("--enable", multiple=True, callback=_validate_enable)
            def upgrade(yes, enable):
                from ..stacks import get_stack_manager
                from ..upgrade import run_stack_cycle

                run_stack_cycle(get_stack_manager())
        """,
        "cli/upgrade.py": """
            def run_stack_cycle(manager):
                manager.deploy_orchestrated()
        """,
        "cli/stacks.py": """
            class StackManager:
                def deploy_orchestrated(self):
                    from . import mirror

                    mirror.run(self)


            def get_stack_manager():
                return StackManager()
        """,
        "cli/config.py": """
            def get_config():
                return {}


            def project_dir():
                return "."
        """,
        "cli/mirror.py": """
            from .config import project_dir


            def run(manager):
                return project_dir()
        """,
        "gco/__init__.py": "",
        "gco/enablement.py": """
            def route(value):
                return dict(value)
        """,
    }.items()
}

#: Where ``StackManager.deploy_orchestrated`` imports and calls ``cli.mirror``.
IMPORT_LINE = 3
CALL_LINE = 5
#: The previous release's import that loads ``cli.mirror``, as problems name it.
LOADED = f"(loaded from the previous release's cli/stacks.py:{IMPORT_LINE})"


def _in_deploy(*lines: str) -> str:
    """The previous release's stack manager with ``lines`` after its call to ``mirror.run``."""
    extra = "".join(f"\n        {line}" for line in lines)
    return PREVIOUS["cli/stacks.py"].replace("mirror.run(self)", f"mirror.run(self){extra}")


def _write(root: Path, files: Mapping[str, str | None]) -> Path:
    for relative, text in files.items():
        if text is not None:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_source(text), encoding="utf-8")
    return root


def _trees(
    tmp_path: Path,
    new: Mapping[str, str | None] | None = None,
    previous: Mapping[str, str | None] | None = None,
) -> tuple[Path, Path]:
    """The previous release and this commit: the skeleton with each tree's changes.

    A ``None`` leaves the file out of that tree.
    """
    old_files: dict[str, str | None] = {**PREVIOUS, **(previous or {})}
    new_files = {**old_files, **(new or {})}
    return _write(tmp_path / "old", old_files), _write(tmp_path / "new", new_files)


def _check(
    tmp_path: Path,
    new: Mapping[str, str | None] | None = None,
    previous: Mapping[str, str | None] | None = None,
) -> compat.CompatReport:
    old_tree, new_tree = _trees(tmp_path, new, previous)
    return compat.check_upgrade_compatibility(old_tree=old_tree, new_tree=new_tree)


def _problems(report: compat.CompatReport) -> list[str]:
    return [str(problem) for problem in report.problems]


def _where(report: compat.CompatReport) -> list[tuple[str, int]]:
    return [(problem.path, problem.line) for problem in report.problems]


# ─── A clean pair ───────────────────────────────────────────────────


class TestCleanPair:
    def test_an_unchanged_release_has_no_problem(self, tmp_path: Path) -> None:
        report = _check(tmp_path)

        assert report.ok and report.problems == ()
        assert report.loaded_modules == ("cli.mirror",)
        # mirror.run(self) one way, project_dir() the other.
        assert report.calls_checked == 2
        assert report.summary().startswith("No upgrade compatibility problems (")
        document = report.to_dict()
        assert document["ok"] is True and document["problems"] == []
        assert document["loaded_modules"] == ["cli.mirror"]
        assert document["previous_release_modules"] == report.previous_release_modules >= 8
        assert document["functions_followed"] == report.functions_followed > 0

    def test_the_probe_loads_what_the_upgrade_command_loads_first(self, tmp_path: Path) -> None:
        old_tree, _new_tree = _trees(tmp_path)

        probe = compat.probe_previous_release(old_tree.resolve(), sys.executable)

        # cli.main and its commands, the --enable callback's import, the
        # upgrade command's own imports, and the start-up modules.
        assert {
            "cli",
            "cli.main",
            "cli.commands.upgrade_cmd",
            "cli.config",
            "gco.enablement",
            "cli.stacks",
            "cli.upgrade",
        } <= set(probe.modules)
        assert "cli.mirror" not in probe.modules
        assert probe.command == ("cli.commands.upgrade_cmd", "upgrade")
        assert probe.callbacks == (
            ("cli.main", "cli"),
            ("cli.commands.upgrade_cmd", "_validate_enable"),
        )
        assert probe.modules["cli"].package and not probe.modules["cli.config"].package
        assert probe.modules["cli.config"].has("project_dir")
        assert not probe.modules["cli.config"].has("project_cdk_json")

    def test_the_trees_are_only_read(self, tmp_path: Path) -> None:
        _check(tmp_path)

        assert not list(tmp_path.rglob("__pycache__"))


# ─── Names a newly loaded module imports from memory ────────────────


class TestNamesFromMemory:
    def test_the_v940_failure_a_relative_import_of_a_name_memory_lacks(
        self, tmp_path: Path
    ) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from .config import project_cdk_json


                    def run(manager):
                        return project_cdk_json()
                """
            },
        )

        assert _problems(report) == [
            "cli/mirror.py:1: imports 'project_cdk_json' from cli.config, which the previous "
            f"release's cli.config does not have {LOADED}"
        ]
        assert not report.ok
        assert report.summary().startswith("1 upgrade compatibility problem(s) (")
        assert report.summary().endswith(f"The rule is in {compat.RULE_REFERENCE}.")

    def test_an_absolute_import_inside_a_function(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    def run(manager):
                        from cli.config import project_cdk_json

                        return project_cdk_json()
                """
            },
        )

        assert _where(report) == [("cli/mirror.py", 2)]
        assert "imports 'project_cdk_json' from cli.config" in report.problems[0].message

    def test_a_module_loaded_through_another_names_both_imports(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from . import helpers


                    def run(manager):
                        return helpers.read()
                """,
                "cli/helpers.py": """
                    from .config import newer


                    def read():
                        return newer()
                """,
            },
        )

        assert report.loaded_modules == ("cli.helpers", "cli.mirror")
        assert _problems(report) == [
            "cli/helpers.py:1: imports 'newer' from cli.config, which the previous release's "
            "cli.config does not have (loaded from the previous release's "
            f"cli/stacks.py:{IMPORT_LINE}, then cli/mirror.py:1)"
        ]

    def test_a_plain_import_of_a_new_package_loads_each_level(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    import cli.tools.paths as paths


                    def run(manager):
                        return paths.root()
                """,
                "cli/tools/__init__.py": "",
                "cli/tools/paths.py": """
                    from cli.config import project_cdk_json


                    def root():
                        return project_cdk_json()
                """,
            },
        )

        assert report.loaded_modules == ("cli.mirror", "cli.tools", "cli.tools.paths")
        assert _where(report) == [("cli/tools/paths.py", 1)]

    def test_a_namespace_package_on_the_way_has_no_source_to_read(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    import cli.plugins as plugins
                    from cli.plugins.paths import root


                    def run(manager):
                        return root(), plugins.__name__
                """,
                "cli/plugins/paths.py": """
                    from ..config import project_dir


                    def root():
                        return project_dir()
                """,
            },
        )

        assert report.ok
        assert report.loaded_modules == ("cli.mirror", "cli.plugins", "cli.plugins.paths")

    def test_a_namespace_package_in_memory_has_no_source_to_read(self, tmp_path: Path) -> None:
        main = PREVIOUS["cli/main.py"].replace(
            "from .config import get_config\n",
            "from .config import get_config\nfrom .ns.thing import VALUE\n",
        )

        report = _check(tmp_path, previous={"cli/main.py": main, "cli/ns/thing.py": "VALUE = 1\n"})

        assert report.ok and report.loaded_modules == ("cli.mirror",)

    def test_names_memory_has_import_and_their_calls_are_bound(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from . import config
                    from .config import project_dir as directory


                    def run(manager):
                        # Calling the module itself names no function to check.
                        config()
                        return config.project_dir(), directory()
                """
            },
        )

        assert report.ok
        # mirror.run, then config.project_dir and directory against memory.
        assert report.calls_checked == 3

    def test_a_new_submodule_of_an_in_memory_package_loads(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from cli import helpers


                    def run(manager):
                        return helpers.read()
                """,
                "cli/helpers.py": """
                    def read():
                        return 1
                """,
            },
        )

        assert report.ok and report.loaded_modules == ("cli.helpers", "cli.mirror")

    def test_a_submodule_of_an_in_memory_module_that_became_a_package(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/stacks.py": None,
                "cli/stacks/__init__.py": PREVIOUS["cli/stacks.py"],
                "cli/stacks/cdk_json.py": """
                    def read():
                        return {}
                """,
                "cli/mirror.py": """
                    from .stacks import cdk_json
                    from .stacks.cdk_json import read
                    import cli.stacks.cdk_json


                    def run(manager):
                        return read()
                """,
            },
        )

        assert _problems(report) == [
            f"cli/mirror.py:{line}: imports cli.stacks.cdk_json, but the previous release's "
            f"cli.stacks is a module, not a package {LOADED}"
            for line in (1, 2, 3)
        ]

    def test_this_commits_own_broken_imports_and_other_packages_are_left_alone(
        self, tmp_path: Path
    ) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    import json
                    import cli.nowhere
                    from cli.nowhere import thing
                    from json import dumps
                    from .config import *


                    def run(manager):
                        return dumps(json.loads("1"))
                """
            },
        )

        assert report.ok


# ─── What the previous release imports from this commit ─────────────


class TestPreviousReleaseImports:
    def test_a_renamed_name(self, tmp_path: Path) -> None:
        stacks = PREVIOUS["cli/stacks.py"].replace(
            "from . import mirror\n\n        mirror.run(self)",
            "from .mirror import run\n\n        run(self)",
        )
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    def mirror_images(manager):
                        return manager
                """
            },
            {"cli/stacks.py": stacks},
        )

        # Not also "calls cli.mirror.run": the import fails before the call.
        assert _problems(report) == [
            f"cli/stacks.py:{IMPORT_LINE} (previous release): imports 'run' from cli.mirror, "
            "which this commit's cli.mirror does not define"
        ]
        assert report.problems[0].previous_release

    def test_a_removed_function(self, tmp_path: Path) -> None:
        report = _check(tmp_path, {"cli/mirror.py": "VALUE = 1\n"})

        assert _problems(report) == [
            f"cli/stacks.py:{CALL_LINE} (previous release): calls cli.mirror.run, which this "
            "commit removes"
        ]

    @pytest.mark.parametrize(
        "statement",
        ["from . import mirror", "import cli.mirror as mirror", "from .mirror import run"],
    )
    def test_a_removed_module(self, tmp_path: Path, statement: str) -> None:
        stacks = PREVIOUS["cli/stacks.py"].replace("from . import mirror", statement)

        report = _check(tmp_path, {"cli/mirror.py": None}, {"cli/stacks.py": stacks})

        assert _problems(report) == [
            f"cli/stacks.py:{IMPORT_LINE} (previous release): imports cli.mirror, which this "
            "commit removes"
        ]

    def test_a_removed_module_of_a_package_not_in_memory(self, tmp_path: Path) -> None:
        stacks = PREVIOUS["cli/stacks.py"].replace(
            "from . import mirror", "from .tools import mirror"
        )
        report = _check(
            tmp_path,
            {"cli/tools/mirror.py": None},
            {
                "cli/stacks.py": stacks,
                "cli/tools/__init__.py": "",
                "cli/tools/mirror.py": PREVIOUS["cli/mirror.py"].replace(".config", "..config"),
            },
        )

        assert _problems(report) == [
            f"cli/stacks.py:{IMPORT_LINE} (previous release): imports 'mirror' from cli.tools, "
            "which this commit's cli.tools does not define"
        ]

    def test_an_import_that_fails_in_the_previous_release_itself_is_not_reported(
        self, tmp_path: Path
    ) -> None:
        stacks = PREVIOUS["cli/stacks.py"].replace(
            "from . import mirror\n",
            "from . import mirror\n        from . import gone\n        import cli.config.deeper\n"
            "        import cli.missing\n        from .config import absent, project_dir\n"
            "        import json\n        from os import path\n",
        )

        report = _check(tmp_path, previous={"cli/stacks.py": stacks})

        assert report.ok


# ─── Calls across the boundary ──────────────────────────────────────


class TestCalls:
    def test_a_changed_signature_the_previous_release_calls(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    def run(manager, region, *, force=False):
                        return manager
                """
            },
        )

        assert _problems(report) == [
            f"cli/stacks.py:{CALL_LINE} (previous release): the call no longer binds to this "
            "commit's cli.mirror.run(manager, region, *, force=...): missing a required "
            "argument: 'region'"
        ]

    def test_a_changed_signature_this_commit_calls_in_memory(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from .config import project_dir


                    def run(manager):
                        return project_dir(strict=True)
                """
            },
        )

        assert _problems(report) == [
            "cli/mirror.py:5: the call does not bind to the previous release's "
            "cli.config.project_dir(): got an unexpected keyword argument 'strict' "
            f"{LOADED}"
        ]

    def test_a_call_through_a_module_to_a_function_memory_lacks(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from . import config


                    def run(manager):
                        return config.project_cdk_json()
                """
            },
        )

        assert _problems(report) == [
            "cli/mirror.py:5: calls cli.config.project_cdk_json, which the previous release "
            f"does not have {LOADED}"
        ]

    def test_a_call_at_a_new_modules_top_level(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from .config import project_dir

                    ROOT = project_dir("cdk.json")


                    def run(manager):
                        return ROOT
                """
            },
        )

        assert _where(report) == [("cli/mirror.py", 3)]
        assert "too many positional arguments" in report.problems[0].message

    def test_starred_calls_are_not_bound_but_their_callee_must_exist(self, tmp_path: Path) -> None:
        stacks = PREVIOUS["cli/stacks.py"].replace(
            "mirror.run(self)", "mirror.run(*[self])\n        mirror.gone(**{})"
        )
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    def run(manager, region):
                        return manager
                """
            },
            {"cli/stacks.py": stacks},
        )

        assert _problems(report) == [
            f"cli/stacks.py:{CALL_LINE + 1} (previous release): calls cli.mirror.gone, which "
            "this commit removes"
        ]

    def test_names_a_scope_rebinds_are_not_call_checked(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from .config import get_config, project_dir

                    get_config = dict


                    def run(manager, project_dir=None):
                        get_config(1, 2)
                        return project_dir(1, 2, 3)
                """
            },
        )

        assert report.ok

    def test_a_callee_without_a_signature_is_only_looked_up(self, tmp_path: Path) -> None:
        mirror = PREVIOUS["cli/mirror.py"] + _source(
            """

            VALUE = 3


            class _Odd:
                __signature__ = "not a signature"

                def __call__(self, *args):
                    return args


            Unsigned = _Odd()
            """
        )
        report = _check(
            tmp_path,
            {"cli/mirror.py": mirror},
            {"cli/stacks.py": _in_deploy("mirror.VALUE(1)", "mirror.Unsigned(1)")},
        )

        assert report.ok and report.calls_checked == 4


# ─── What the walk follows, and what it leaves out ──────────────────


class TestReach:
    def test_code_the_upgrade_never_runs_is_not_checked(self, tmp_path: Path) -> None:
        stacks = PREVIOUS["cli/stacks.py"] + _source(
            """


            def status_report():
                from . import status

                return status.read()
            """
        )
        mirror = PREVIOUS["cli/mirror.py"] + _source(
            """


            def unused():
                from .config import newer

                return newer()
            """
        )
        report = _check(
            tmp_path,
            {"cli/status.py": "from .config import newer\n", "cli/mirror.py": mirror},
            {"cli/stacks.py": stacks, "cli/status.py": "def read():\n    return 1\n"},
        )

        assert report.ok and report.loaded_modules == ("cli.mirror",)

    def test_type_checking_and_import_error_guards_are_left_out(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from typing import TYPE_CHECKING

                    from .config import project_dir

                    if TYPE_CHECKING:
                        from .config import Settings
                    else:
                        Settings = dict

                    try:
                        from .config import newer
                    except (ImportError, OSError):
                        newer = None
                    else:
                        from .config import get_config

                    try:
                        from .config import newest
                    except ModuleNotFoundError:
                        newest = None
                    finally:
                        pass


                    def run(manager):
                        return project_dir()
                """
            },
        )

        assert report.ok

    def test_a_broad_except_does_not_guard_an_import(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    try:
                        from .config import newer
                    except Exception:
                        newer = None
                    except:
                        newer = None


                    def run(manager):
                        return newer
                """
            },
        )

        assert _where(report) == [("cli/mirror.py", 2)]

    def test_start_up_callbacks_and_a_library_subclass_are_followed(self, tmp_path: Path) -> None:
        main = """
            import logging

            import click

            from .commands.upgrade_cmd import upgrade
            from .config import get_config


            class RedactionFilter(logging.Filter):
                def filter(self, record):
                    from . import redact

                    return True


            @click.group()
            def cli():
                logging.getLogger().addFilter(RedactionFilter())


            cli.add_command(upgrade)
        """
        report = _check(
            tmp_path,
            {"cli/redact.py": "from .config import newer\n"},
            {"cli/main.py": main, "cli/redact.py": ""},
        )

        assert _problems(report) == [
            "cli/redact.py:1: imports 'newer' from cli.config, which the previous release's "
            "cli.config does not have (loaded from the previous release's cli/main.py:11)"
        ]

    def test_a_callback_outside_the_previous_releases_functions_is_skipped(
        self, tmp_path: Path
    ) -> None:
        upgrade_cmd = PREVIOUS["cli/commands/upgrade_cmd.py"].replace(
            '@click.option("--yes", is_flag=True)',
            '@click.option("--yes", is_flag=True)\n'
            '@click.option("--remote", default="origin", callback=lambda _c, _p, value: value)',
        )

        report = _check(tmp_path, previous={"cli/commands/upgrade_cmd.py": upgrade_cmd})

        assert report.ok

    def test_methods_are_followed_by_the_names_read_off_objects(self, tmp_path: Path) -> None:
        stacks = _in_deploy(
            "helper = Helper()",
            "helper.later()",
            "helper.later()",
            "Typed().anything",
            "factory = get_stack_manager",
            '"-".join([])',
        ) + _source(
            """


            class Base:
                pass


            class Helper(Base, object):
                def later(self):
                    from . import late

                    return late.go()

                def unused(self):
                    from . import never

                    return never.go()

                class Inner:
                    def deeper(self):
                        return 1


            class Typed(dict[str, int]):
                def called_by_the_library(self):
                    from . import typed

                    return typed.go()
            """
        )
        upgrade = (
            PREVIOUS["cli/upgrade.py"] + "    from .stacks import Helper\n\n    return Helper\n"
        )
        new_module = "def go():\n    return 1\n"
        report = _check(
            tmp_path,
            {
                "cli/late.py": "from .config import newer\n\n\ndef go():\n    return newer\n",
                "cli/never.py": new_module,
                "cli/typed.py": new_module,
            },
            {"cli/stacks.py": stacks, "cli/upgrade.py": upgrade},
        )

        # A class with a base from outside the project gets every method: the
        # library calls the ones it overrides.
        assert report.loaded_modules == ("cli.late", "cli.mirror", "cli.typed")
        assert [problem.path for problem in report.problems] == ["cli/late.py"]

    def test_a_module_getattr_hook_is_followed_when_a_name_comes_from_it(
        self, tmp_path: Path
    ) -> None:
        lazy = """
            def __getattr__(name):
                from . import heavy

                return getattr(heavy, name)
        """
        report = _check(
            tmp_path,
            {
                "cli/mirror.py": """
                    from .lazy import Engine


                    def run(manager):
                        return Engine
                """,
                "cli/heavy.py": "from .config import newer\n\nEngine = 1\n",
            },
            {
                "cli/lazy.py": lazy,
                "cli/config.py": PREVIOUS["cli/config.py"] + "\nfrom . import lazy\n",
            },
        )

        assert [problem.path for problem in report.problems] == ["cli/heavy.py"]

    def test_names_read_off_a_module_and_dispatch_tables_are_followed(self, tmp_path: Path) -> None:
        stacks = _in_deploy("_HANDLERS['go']()", "_PLAIN.upper()") + _source(
            """


            def _go():
                from . import handler

                return handler.go()


            _HANDLERS = {"go": _go}
            _PLAIN = "text"
            """
        )
        report = _check(
            tmp_path,
            {"cli/handler.py": "from .config import newer\n\n\ndef go():\n    return newer\n"},
            {"cli/stacks.py": stacks},
        )

        assert [problem.path for problem in report.problems] == ["cli/handler.py"]


# ─── When this interpreter cannot import a module ───────────────────


class TestSourceFallback:
    def test_a_module_this_interpreter_cannot_import_is_read_from_its_source(
        self, tmp_path: Path
    ) -> None:
        stacks = PREVIOUS["cli/stacks.py"].replace(
            "from . import mirror\n",
            "from . import mirror\n        from .mirror import gone, run\n",
        )
        report = _check(
            tmp_path,
            {"cli/mirror.py": "import not_installed_anywhere\n" + PREVIOUS["cli/mirror.py"]},
            {"cli/stacks.py": stacks},
        )

        assert _problems(report) == [
            f"cli/stacks.py:{IMPORT_LINE + 1} (previous release): imports 'gone' from "
            "cli.mirror, which this commit's cli.mirror does not define"
        ]
        assert report.notes == (
            "Could not import this commit's cli.mirror here (ModuleNotFoundError: No module "
            "named 'not_installed_anywhere'); its names were read from its source and the "
            "calls into it were not bound",
        )
        assert report.to_dict()["notes"] == list(report.notes)

    def test_a_removed_function_is_found_from_the_source(self, tmp_path: Path) -> None:
        report = _check(tmp_path, {"cli/mirror.py": "import not_installed_anywhere\n"})

        assert _problems(report) == [
            f"cli/stacks.py:{CALL_LINE} (previous release): calls cli.mirror.run, which this "
            "commit removes"
        ]

    def test_an_open_ended_module_is_taken_to_define_every_name(self, tmp_path: Path) -> None:
        report = _check(
            tmp_path, {"cli/mirror.py": "import not_installed_anywhere\nfrom os.path import *\n"}
        )

        assert report.ok and len(report.notes) == 1


# ─── When the check cannot run ──────────────────────────────────────


class TestCannotRun:
    def test_a_tree_without_a_cli_package(self, tmp_path: Path) -> None:
        (tmp_path / "old").mkdir()

        with pytest.raises(compat.CompatCheckError, match=r"previous release's tree .* no cli"):
            compat.check_upgrade_compatibility(old_tree=tmp_path / "old", new_tree=tmp_path)

    def test_a_previous_release_that_does_not_start(self, tmp_path: Path) -> None:
        with pytest.raises(compat.CompatCheckError) as raised:
            _check(tmp_path, previous={"cli/config.py": "1 / 0\n"})

        message = str(raised.value)
        assert message.startswith("Starting the previous release's CLI failed (exit status 1):")
        assert message.endswith("ZeroDivisionError: division by zero")

    def test_network_access_is_refused(self, tmp_path: Path) -> None:
        main = PREVIOUS["cli/main.py"].replace(
            "import click\n",
            "import socket\n\nimport click\n\nsocket.getaddrinfo('localhost', 80)\n",
        )

        with pytest.raises(compat.CompatCheckError, match=r"allows no network access \(socket\."):
            _check(tmp_path, previous={"cli/main.py": main})

    def test_a_previous_release_without_an_upgrade_command(self, tmp_path: Path) -> None:
        main = PREVIOUS["cli/main.py"].replace("cli.add_command(upgrade)", "")

        with pytest.raises(compat.CompatCheckError, match=r"cli\.main\.cli has no upgrade command"):
            _check(tmp_path, previous={"cli/main.py": main})

    def test_an_upgrade_command_the_walk_cannot_find(self, tmp_path: Path) -> None:
        upgrade_cmd = PREVIOUS["cli/commands/upgrade_cmd.py"] + _source(
            """


            def _wrap():
                @click.command("upgrade")
                @click.option("--yes", is_flag=True)
                def upgrade(yes):
                    pass

                return upgrade


            upgrade = _wrap()
            """
        )

        with pytest.raises(compat.CompatCheckError, match=r"upgrade command, .*_wrap"):
            _check(tmp_path, previous={"cli/commands/upgrade_cmd.py": upgrade_cmd})

    def test_a_module_from_another_tree(self, tmp_path: Path) -> None:
        elsewhere = _write(tmp_path / "elsewhere" / "cli", {"extra.py": "X = 1\n"})
        main = PREVIOUS["cli/main.py"].replace(
            "from .config import get_config\n",
            "from .config import get_config\nfrom . import extra\n",
        )

        # The package's own module path already reaches the other tree.
        with pytest.raises(
            compat.CompatCheckError, match=r"release's cli was loaded from .*elsewhere"
        ):
            _check(
                tmp_path,
                previous={
                    "cli/__init__.py": f"__path__.append({str(elsewhere)!r})\n",
                    "cli/main.py": main,
                },
            )

    def test_this_commits_module_from_another_tree(self, tmp_path: Path) -> None:
        elsewhere = _write(tmp_path / "elsewhere" / "cli", {"mirror.py": PREVIOUS["cli/mirror.py"]})

        with pytest.raises(
            compat.CompatCheckError, match=r"cli\.mirror was imported from .*elsewhere"
        ):
            _check(tmp_path, {"cli/__init__.py": f"__path__.insert(0, {str(elsewhere)!r})\n"})

    def test_an_in_memory_module_the_inspector_cannot_import(self, tmp_path: Path) -> None:
        config = (
            "import sys\n\nif 'cli.main' not in sys.modules:\n"
            "    raise ImportError('import cli.main first')\n\n\n" + PREVIOUS["cli/config.py"]
        )

        with pytest.raises(
            compat.CompatCheckError,
            match=r"Could not inspect the previous release's cli\.config: ImportError: import",
        ):
            _check(tmp_path, previous={"cli/config.py": config})

    def test_a_source_that_does_not_parse(self, tmp_path: Path) -> None:
        with pytest.raises(compat.CompatCheckError, match=r"Could not read .*mirror\.py"):
            _check(tmp_path, {"cli/mirror.py": "def run(:\n"})

    def test_an_interpreter_that_does_not_exist(self, tmp_path: Path) -> None:
        old_tree, new_tree = _trees(tmp_path)

        with pytest.raises(compat.CompatCheckError, match=r"could not start .*no-python"):
            compat.check_upgrade_compatibility(
                old_tree=old_tree, new_tree=new_tree, old_python=tmp_path / "no-python"
            )

    def test_an_interpreter_that_runs_out_of_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def run(*_args: Any, **_kwargs: Any) -> None:
            raise subprocess.TimeoutExpired("python", compat.SUBPROCESS_TIMEOUT_SECONDS)

        monkeypatch.setattr(compat.subprocess, "run", run)

        with pytest.raises(compat.CompatCheckError, match="Probing did not finish within 300s"):
            compat.run_python(sys.executable, "", tree=tmp_path, request={}, purpose="Probing")

    @pytest.mark.parametrize(
        ("stdout", "stderr", "detail"),
        [
            ("", "", "no output"),
            ("partial\n", "", "partial"),
            ("", "line 1\nboom\n", "line 1\nboom"),
        ],
    )
    def test_an_interpreter_that_gives_no_answer(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        stdout: str,
        stderr: str,
        detail: str,
    ) -> None:
        monkeypatch.setattr(
            compat.subprocess,
            "run",
            lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 3, stdout, stderr),
        )

        with pytest.raises(compat.CompatCheckError) as raised:
            compat.run_python(sys.executable, "", tree=tmp_path, request={}, purpose="Probing")

        assert str(raised.value) == f"Probing failed (exit status 3):\n{detail}"


# ─── The interpreters' environment ──────────────────────────────────


class TestEnvironment:
    def test_the_environment_is_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_PROFILE", "operator")
        monkeypatch.setenv("TMPDIR", str(tmp_path))

        environment = compat._clean_environment(tmp_path / "tree", tmp_path / "home")

        assert environment == {
            "HOME": str(tmp_path / "home"),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(tmp_path / "tree"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONUTF8": "1",
            "TMPDIR": str(tmp_path),
        }
        monkeypatch.delenv("TMPDIR")
        assert "TMPDIR" not in compat._clean_environment(tmp_path, tmp_path)

    def test_the_old_python_starts_the_previous_release(self, tmp_path: Path) -> None:
        calls = tmp_path / "calls.log"
        wrapper = tmp_path / "old-python"
        wrapper.write_text(
            f'#!/bin/sh\necho started >> "{calls}"\nexec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        old_tree, new_tree = _trees(tmp_path)

        report = compat.check_upgrade_compatibility(
            old_tree=old_tree, new_tree=new_tree, old_python=wrapper
        )

        assert report.ok
        # The probe, then the look-up of the in-memory project_dir.
        assert calls.read_text(encoding="utf-8").splitlines() == ["started", "started"]


# ─── Reading source ─────────────────────────────────────────────────


def _parse(source: str) -> list[ast.stmt]:
    return ast.parse(_source(source)).body


class TestSourceReading:
    def test_module_kinds(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            {
                "pkg/__init__.py": "",
                "pkg/mod.py": "",
                "pkg/both.py": "",
                "pkg/both/__init__.py": "",
                "pkg/space/data.txt": "",
            },
        )

        assert compat.module_kind(tmp_path, "pkg") == "package"
        assert compat.module_kind(tmp_path, "pkg.mod") == "module"
        assert compat.module_kind(tmp_path, "pkg.both") == "package"
        assert compat.module_kind(tmp_path, "pkg.space") == "namespace"
        assert compat.module_kind(tmp_path, "pkg.missing") is None

    @pytest.mark.parametrize(
        ("module", "package", "statement", "expected"),
        [
            ("cli.stacks", False, "from .config import x", "cli.config"),
            ("cli.stacks", False, "from . import x", "cli"),
            ("cli", True, "from .config import x", "cli.config"),
            ("cli.a.b", False, "from ..config import x", "cli.config"),
            ("cli.stacks", False, "from cli.config import x", "cli.config"),
            ("cli.stacks", False, "from .. import x", None),
            ("top", False, "from . import x", None),
        ],
    )
    def test_relative_imports_resolve_against_the_importing_package(
        self, module: str, package: bool, statement: str, expected: str | None
    ) -> None:
        node = _parse(statement)[0]
        assert isinstance(node, ast.ImportFrom)

        assert compat.absolute_import(module, package, node) == expected

    def test_import_error_handlers(self) -> None:
        tries = [
            node
            for node in _parse(
                """
                try:
                    pass
                except builtins.ImportError:
                    pass
                try:
                    pass
                except (OSError, ValueError):
                    pass
                """
            )
            if isinstance(node, ast.Try)
        ]

        assert [compat.catches_import_errors(node) for node in tries] == [True, False]

    def test_top_level_statements_open_compound_statements(self) -> None:
        body = _parse(
            """
            for item in range(1):
                A = 1
            else:
                B = 1
            while False:
                C = 1
            with open("x") as handle:
                D = 1
            try:
                E = 1
            except OSError:
                F = 1
            if TYPE_CHECKING:
                G = 1
            else:
                H = 1
            def function():
                I = 1
            """
        )
        names = {
            target.id
            for statement in compat.top_level_statements(body)
            if isinstance(statement, ast.Assign)
            for target in statement.targets
            if isinstance(target, ast.Name)
        }

        assert names == {"A", "B", "C", "D", "E", "F", "H"}

    def test_assigned_names(self) -> None:
        body = _parse(
            """
            import os
            value = 1
            del gone
            try:
                pass
            except OSError as error:
                pass
            def function(argument):
                local = 1
            class Shape:
                attribute = 1
            """
        )

        assert compat.assigned_names(body, into_functions=False) == {
            "value",
            "gone",
            "error",
            "function",
            "Shape",
        }
        assert compat.assigned_names(body, into_functions=True) == {
            "value",
            "gone",
            "error",
            "function",
            "argument",
            "local",
            "Shape",
        }

    def test_assignment_targets(self) -> None:
        body = _parse(
            """
            first, (second, third) = 1, (2, 3)
            annotated: int = 4
            declared: int
            counter += 1
            """
        )

        assert [name for node in body for name, _value in compat._assignment_targets(node)] == [
            "first",
            "second",
            "third",
            "annotated",
            "counter",
        ]

    def test_decorators_and_defaults_run_where_a_function_is_defined(self) -> None:
        body = _parse(
            """
            @decorate(option)
            async def function(value=default(), *, keyword=other(), plain=None):
                import json
                inside()
            """
        )

        def names(nodes: list[Any]) -> list[str]:
            return [node.id for node in nodes if isinstance(node, ast.Name)]

        outside = list(compat.scope_nodes(body, into_functions=False))
        inside = list(compat.scope_nodes(body, into_functions=True))

        assert names(outside) == ["decorate", "option", "default", "other"]
        assert names(inside) == [*names(outside), "inside"]
        assert not any(isinstance(node, ast.Import) for node in outside)
        assert any(isinstance(node, ast.Import) for node in inside)

    def test_a_signature_an_interpreter_could_not_describe(self) -> None:
        call = compat._Call(
            site=compat._Site("cli/x.py", 1, False),
            target=compat._Target("cli.x", "f"),
            positional=1,
            keywords=(),
            starred=False,
        )
        keyword = "POSITIONAL_OR_KEYWORD"

        assert compat.signature_of([("x", "NOT_A_KIND", False)]) is None
        assert compat.signature_of([("x", keyword, True), ("y", keyword, False)]) is None
        assert compat.binding_error(call, [("x", "NOT_A_KIND", False)]) is None
        assert compat.binding_error(call, [("x", keyword, False)]) is None

    def test_a_problem_reads_as_its_location_and_message(self) -> None:
        assert str(compat.Problem("cli/a.py", 3, "breaks")) == "cli/a.py:3: breaks"
        assert (
            str(compat.Problem("cli/a.py", 3, "breaks", previous_release=True))
            == "cli/a.py:3 (previous release): breaks"
        )


# ─── The command line ───────────────────────────────────────────────


class TestMain:
    def test_a_clean_pair_exits_zero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        old_tree, new_tree = _trees(tmp_path)

        assert compat.main(["--old-tree", str(old_tree), "--new-tree", str(new_tree)]) == 0

        assert capsys.readouterr().out.startswith("No upgrade compatibility problems (")

    def test_problems_exit_one_and_are_printed_with_their_lines(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        old_tree, new_tree = _trees(
            tmp_path,
            {"cli/mirror.py": "import not_installed_anywhere\nfrom .config import newer\n"},
        )

        status = compat.main(
            [
                "--old-tree",
                str(old_tree),
                "--new-tree",
                str(new_tree),
                "--old-python",
                sys.executable,
            ]
        )

        lines = capsys.readouterr().out.splitlines()
        assert status == 1
        assert lines[0].startswith("cli/mirror.py:2: imports 'newer' from cli.config")
        assert lines[1].startswith(f"cli/stacks.py:{CALL_LINE} (previous release): calls")
        assert lines[2].startswith("note: Could not import this commit's cli.mirror here")
        assert lines[3].startswith("2 upgrade compatibility problem(s) (")

    def test_a_check_that_cannot_run_exits_two(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert compat.main(["--old-tree", str(tmp_path), "--new-tree", str(tmp_path)]) == 2

        assert capsys.readouterr().err.startswith("error: The previous release's tree ")

    def test_the_module_runs_as_a_script(self, tmp_path: Path) -> None:
        old_tree, new_tree = _trees(tmp_path)

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.upgrade_validation.compat",
                "--old-tree",
                str(old_tree),
                "--new-tree",
                str(new_tree),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith("No upgrade compatibility problems (")
