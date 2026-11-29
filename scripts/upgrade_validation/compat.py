"""Can the previous release's ``gco upgrade`` load this commit's modules?

During ``gco upgrade`` the previous release's ``gco`` process checks this commit
out into its own tree and keeps running. The modules it has imported stay in
memory at the previous release. A module it imports later, from inside a
function (``from . import _image_mirror`` in a ``StackManager`` method), is read
from this commit's files, and so is everything that module imports in turn.
Upgrade validation from v9.4.0 stopped in its stack cycle on exactly that: this
commit's ``cli/_image_mirror.py`` imported ``project_cdk_json`` from
``cli.config``, and the ``cli.config`` in memory was v9.4.0's, which has no such
name.

:func:`check_upgrade_compatibility` finds that class of break offline:

1. An interpreter with the previous release's dependencies starts the previous
   release's CLI the way ``gco upgrade --yes`` starts it. It imports
   ``cli.main``, and with it every command module, runs the ``gco`` group's
   callback, parses the ``upgrade`` command's options (so option callbacks such
   as ``--enable``'s run), runs the imports in the upgrade command's own body,
   and imports ``cli.upgrade`` and ``cli.stacks``. Up to its stack cycle,
   ``gco upgrade`` loads nothing else: the previous release's
   ``cli/upgrade.py`` and ``cli/commands/upgrade_cmd.py`` are the reference.
   The interpreter runs with a clean environment, an empty home directory, and
   an audit hook that refuses every network connection and name lookup.
2. From the upgrade command and those callbacks it follows what the upgrade
   can run: every function a reached function names, every class it names
   with the class's special methods, and each method of a reached class whose
   name reached code reads off an object. A class that extends a library's
   class gets all its methods, because the library calls the ones it
   overrides. A function-level import in reached code of the previous release
   loads a module of this commit when the module is not in memory; that
   module's top level runs, and its reached functions are followed the same
   way, as is a module ``__getattr__`` an import or a read goes through.
   Imports inside ``if TYPE_CHECKING:`` and imports a ``try`` guards with an
   ``ImportError`` handler are left out.
3. It reports, with file and line, a name such a module imports from an
   in-memory module that does not have it (the v9.4.0 failure) or a submodule
   of an in-memory module that is not a package; a module, or a name, the
   previous release imports from this commit that this commit no longer has;
   and a call across the boundary that no longer binds. A call across the
   boundary is the previous release calling a function it imported from one of
   this commit's modules, or one of this commit's modules calling a function of
   an in-memory module, by name or through a module (``image_mirror.mirror()``).
   Its positional count and keyword names are bound against the other side's
   signature; a call with ``*args`` or ``**kwargs`` is not bound.

It does not check reading a module's attribute without calling it
(``config.DEFAULT_REGION``) or the arguments of a call on an object
(``manager.deploy()``, which it follows but does not bind). It does not see
imports made with ``importlib``, or third-party packages: the previous
release keeps the versions it imported in memory after the upgrade
reinstalls them. And it cannot see behavior changes, such as a function whose
signature still binds but that now does something else.

Usage: ``python -m scripts.upgrade_validation.compat --old-tree <dir> --new-tree
<dir> [--old-python <exe>]``. Exit status 0 means no problem, 1 at least one
(each is printed), and 2 that the check could not run.
"""

from __future__ import annotations

import argparse
import ast
import inspect
import json
import os
import subprocess
import sys
import tempfile
from collections import deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

#: The first-party top-level packages: what the upgrade's checkout replaces.
FIRST_PARTY_PACKAGES = ("cli", "gco", "gco_mcp")
#: Modules the previous release has in memory when its stack cycle starts,
#: whatever else its start-up loaded.
STARTUP_MODULES = ("cli.main", "cli.upgrade", "cli.stacks")
#: The ``gco`` arguments the probe parses, as the upgrade validation harness runs them.
UPGRADE_ARGS = ("upgrade", "--yes")
#: Wall-clock cap for each interpreter the check starts.
SUBPROCESS_TIMEOUT_SECONDS = 300.0
#: Where CONTRIBUTING.md states the rule this check enforces.
RULE_REFERENCE = "CONTRIBUTING.md, 'Code the Previous Release Loads During an Upgrade'"

#: Prefix of the one line of a subprocess's output that is its answer.
_MARKER = "gco-upgrade-compat: "

#: Runs first in every interpreter the check starts, so importing a module can
#: never reach the network: every connection and name lookup raises.
_NO_NETWORK = """
import sys

_NETWORK_EVENTS = frozenset(
    {
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyaddr",
        "socket.gethostbyname",
        "socket.getnameinfo",
        "socket.sendmsg",
        "socket.sendto",
    }
)


def _refuse_network(event, _arguments):
    if event in _NETWORK_EVENTS:
        raise OSError("the upgrade compatibility check allows no network access (" + event + ")")


sys.addaudithook(_refuse_network)
"""

#: Starts the previous release's CLI as ``gco upgrade --yes`` does, up to its
#: stack cycle, then reports every first-party module in memory and the
#: callbacks the command line ran. The upgrade command's own imports run in a
#: copy of its module's namespace, which resolves relative imports exactly as
#: the command does.
_PROBE = (
    _NO_NETWORK
    + """
import ast
import importlib
import inspect
import json
import textwrap

request = json.loads(sys.stdin.read())
arguments = request["arguments"]

import cli.main


def own_imports(nodes):
    for node in nodes:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        elif isinstance(node, ast.If) and getattr(node.test, "id", None) == "TYPE_CHECKING":
            yield from own_imports(node.orelse)
        elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield from own_imports(ast.iter_child_nodes(node))


def where(callback):
    function = inspect.unwrap(callback)
    return [getattr(function, "__module__", None) or "", function.__qualname__]


group = cli.main.cli
callbacks = []
context = group.make_context("gco", list(arguments))
with context:
    if group.callback is not None:
        callbacks.append(where(group.callback))
        context.invoke(group.callback, **context.params)
    command = group.get_command(context, arguments[0])
    if command is None:
        raise SystemExit("the previous release's cli.main.cli has no " + arguments[0] + " command")
    command.make_context(arguments[0], list(arguments[1:]), parent=context)
    callbacks.extend(where(option.callback) for option in command.params if option.callback)
    callback = inspect.unwrap(command.callback)
    module = sys.modules[callback.__module__]
    function = ast.parse(textwrap.dedent(inspect.getsource(callback))).body[0]
    body = ast.Module(body=list(own_imports(function.body)), type_ignores=[])
    exec(compile(body, module.__file__, "exec"), dict(vars(module)))
for name in request["startup"]:
    importlib.import_module(name)

modules = {}
for name, value in sorted(sys.modules.items()):
    if value is None or name.partition(".")[0] not in request["packages"]:
        continue
    namespace = vars(value)
    modules[name] = {
        "file": namespace.get("__file__"),
        "path": [str(entry) for entry in namespace["__path__"]] if "__path__" in namespace else None,
        "names": sorted(namespace),
        "dynamic": callable(namespace.get("__getattr__")),
    }
answer = {"modules": modules, "command": where(command.callback), "callbacks": callbacks}
print(request["marker"] + json.dumps(answer))
"""
)

#: Imports each requested module and reports whether the requested attribute
#: exists and, when it is callable, its signature.
_INSPECT = (
    _NO_NETWORK
    + """
import importlib
import inspect
import json

request = json.loads(sys.stdin.read())
answers = []
for target in request["targets"]:
    answer = {"file": None, "found": False, "parameters": None, "error": None}
    answers.append(answer)
    try:
        value = importlib.import_module(target["module"])
        answer["file"] = getattr(value, "__file__", None)
        for name in (target["attr"], target["member"]):
            if name is not None:
                value = getattr(value, name)
    except AttributeError:
        continue
    except BaseException as exc:
        answer["error"] = type(exc).__name__ + ": " + str(exc)
        continue
    answer["found"] = True
    if callable(value):
        try:
            signature = inspect.signature(value)
        except (TypeError, ValueError):
            continue
        answer["parameters"] = [
            [parameter.name, parameter.kind.name, parameter.default is not parameter.empty]
            for parameter in signature.parameters.values()
        ]
print(request["marker"] + json.dumps(answers))
"""
)

_ImportNode = ast.Import | ast.ImportFrom
_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
_ScopeNode = ast.Import | ast.ImportFrom | ast.Call | ast.Name | ast.Attribute
_ModuleKind = Literal["module", "package", "namespace"]


class CompatCheckError(RuntimeError):
    """The check could not run: a tree is missing or an interpreter failed."""


@dataclass(frozen=True)
class LoadedModule:
    """A first-party module the previous release has in memory at its stack cycle."""

    name: str
    file: Path | None
    package: bool
    names: frozenset[str]
    #: The module defines ``__getattr__``, so any name may import from it.
    dynamic: bool

    def has(self, name: str) -> bool:
        return name in self.names or self.dynamic


@dataclass(frozen=True)
class Problem:
    """One break, at the line of the tree that has it."""

    path: str
    line: int
    message: str
    #: The line is in the previous release, not in this commit.
    previous_release: bool = False

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}"
        if self.previous_release:
            where += " (previous release)"
        return f"{where}: {self.message}"


@dataclass(frozen=True)
class CompatReport:
    """What the check found."""

    #: First-party modules the previous release has in memory at its stack cycle.
    previous_release_modules: int
    #: Functions and methods, of either side, the upgrade can run.
    functions_followed: int
    #: This commit's modules the previous release loads during the cycle.
    loaded_modules: tuple[str, ...]
    #: Calls across the boundary whose callee was looked up.
    calls_checked: int
    problems: tuple[Problem, ...]
    #: What the check could only partly verify, and why.
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self) -> str:
        counts = (
            f"{self.previous_release_modules} previous-release modules in memory, "
            f"{self.functions_followed} functions followed, "
            f"{len(self.loaded_modules)} modules of this commit loaded, "
            f"{self.calls_checked} calls across"
        )
        if self.ok:
            return f"No upgrade compatibility problems ({counts})."
        return (
            f"{len(self.problems)} upgrade compatibility problem(s) ({counts}). "
            f"The rule is in {RULE_REFERENCE}."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "previous_release_modules": self.previous_release_modules,
            "functions_followed": self.functions_followed,
            "loaded_modules": list(self.loaded_modules),
            "calls_checked": self.calls_checked,
            "problems": [str(problem) for problem in self.problems],
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class _Target:
    """An object to look up: ``module.attr``, or ``module.attr.member``."""

    module: str
    attr: str
    member: str | None = None

    def dotted(self) -> str:
        return ".".join(part for part in (self.module, self.attr, self.member) if part)

    def sort_key(self) -> tuple[str, str, str]:
        return (self.module, self.attr, self.member or "")


@dataclass(frozen=True)
class _Answer:
    """What an interpreter found for one :class:`_Target`."""

    found: bool
    parameters: tuple[tuple[str, str, bool], ...] | None
    error: str | None


@dataclass(frozen=True)
class _Site:
    """A line in one of the two trees."""

    path: str
    line: int
    previous_release: bool


@dataclass(frozen=True)
class _Ref:
    """What an imported name is bound to, and on which side of the upgrade it lives.

    ``attr`` is ``None`` for a module. ``in_memory`` is ``True`` for an object
    in the previous release's memory and ``False`` for one this commit's files
    provide.
    """

    module: str
    attr: str | None
    in_memory: bool


@dataclass(frozen=True)
class _Call:
    site: _Site
    target: _Target
    positional: int
    keywords: tuple[str, ...]
    #: ``*args`` or ``**kwargs``: the callee must exist, but the call is not bound.
    starred: bool
    #: How the calling module is loaded, for a call in this commit's code.
    chain: str = ""


@dataclass(frozen=True)
class _Origin:
    """The import that loads a module of this commit."""

    site: _Site
    #: The module of this commit that holds the import; ``None`` for the previous release's.
    parent: str | None


@dataclass(frozen=True)
class _Source:
    """A parsed module of either tree."""

    module: str
    package: bool
    relative: str
    tree: ast.Module


@dataclass
class _Index:
    """The definitions of one parsed module, for following what its code names."""

    source: _Source
    in_memory: bool
    #: Module-level functions by name and methods by ``Class.method``.
    functions: dict[str, _FunctionNode] = field(default_factory=dict)
    classes: dict[str, ast.ClassDef] = field(default_factory=dict)
    #: Each class's methods: class qualified name -> method name -> function key.
    methods: dict[str, dict[str, str]] = field(default_factory=dict)
    #: What each module-level variable is assigned.
    variables: dict[str, list[ast.expr]] = field(default_factory=dict)
    #: First-party names the module's top-level imports bind.
    bindings: dict[str, _Ref] = field(default_factory=dict)
    #: Names its top-level imports bind to anything else.
    external: set[str] = field(default_factory=set)
    #: Names its top level binds other than by import.
    assigned: set[str] = field(default_factory=set)
    #: A ``*`` import or a module ``__getattr__``: any name may exist.
    open_ended: bool = False

    def defines(self, name: str) -> bool:
        """Whether the module's top level binds ``name``, read from its source."""
        return self.open_ended or name in self.assigned | self.external or name in self.bindings


# ─── Reading the trees ──────────────────────────────────────────────


def module_kind(tree: Path, name: str) -> _ModuleKind | None:
    """How ``name`` imports from ``tree``'s files, or ``None`` when it does not.

    A directory with an ``__init__.py`` is a package and wins over a module
    file of the same name; a directory without one is a namespace package.
    """
    base = tree.joinpath(*name.split("."))
    if (base / "__init__.py").is_file():
        return "package"
    if base.with_name(base.name + ".py").is_file():
        return "module"
    if base.is_dir():
        return "namespace"
    return None


def parse_module(tree: Path, path: Path, module: str, package: bool) -> _Source:
    try:
        parsed = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, ValueError) as exc:
        raise CompatCheckError(f"Could not read {path}: {exc}") from exc
    return _Source(module, package, path.relative_to(tree).as_posix(), parsed)


def absolute_import(module: str, package: bool, node: ast.ImportFrom) -> str | None:
    """The module a ``from`` import in ``module`` reads, or ``None`` past the top level."""
    if not node.level:
        return node.module
    base = module if package else module.rpartition(".")[0]
    parts = base.split(".") if base else []
    if node.level - 1 >= len(parts):
        return None
    kept = parts[: len(parts) - (node.level - 1)]
    return ".".join([*kept, *([node.module] if node.module else [])])


def _first_party(name: str) -> bool:
    return name.partition(".")[0] in FIRST_PARTY_PACKAGES


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def catches_import_errors(node: ast.Try | ast.TryStar) -> bool:
    """Whether a handler names ``ImportError`` or ``ModuleNotFoundError``.

    A broader handler (``except Exception``) is not counted: it is there for
    other failures, and an import the upgrade breaks is still a break.
    """
    names = {"ImportError", "ModuleNotFoundError"}
    for handler in node.handlers:
        caught = handler.type
        options = caught.elts if isinstance(caught, ast.Tuple) else [caught]
        for option in options:
            if (isinstance(option, ast.Name) and option.id in names) or (
                isinstance(option, ast.Attribute) and option.attr in names
            ):
                return True
    return False


def scope_nodes(
    nodes: Iterable[ast.AST], *, into_functions: bool, guarded: bool = False
) -> Iterator[_ScopeNode]:
    """The imports, calls, and names read that run in a scope, in source order.

    A function's decorators and defaults run where it is defined; its body runs
    when it is called, so it is part of the scope only with ``into_functions``.
    ``if TYPE_CHECKING:`` bodies never run, and an import a ``try`` guards with
    an ``ImportError`` handler (``guarded``) has its own fallback.
    """
    for node in nodes:
        if isinstance(node, ast.Import | ast.ImportFrom):
            if not guarded:
                yield node
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            arguments = node.args
            yield from scope_nodes(
                [
                    *node.decorator_list,
                    *arguments.defaults,
                    *(default for default in arguments.kw_defaults if default is not None),
                ],
                into_functions=into_functions,
                guarded=guarded,
            )
            if into_functions:
                yield from scope_nodes(node.body, into_functions=True, guarded=guarded)
        elif isinstance(node, ast.If) and _is_type_checking(node.test):
            yield from scope_nodes(node.orelse, into_functions=into_functions, guarded=guarded)
        elif isinstance(node, ast.Try | ast.TryStar) and catches_import_errors(node):
            yield from scope_nodes(node.body, into_functions=into_functions, guarded=True)
            yield from scope_nodes(
                [*node.handlers, *node.orelse, *node.finalbody],
                into_functions=into_functions,
                guarded=guarded,
            )
        else:
            if isinstance(node, ast.Call) or (
                isinstance(node, ast.Name | ast.Attribute) and isinstance(node.ctx, ast.Load)
            ):
                yield node
            yield from scope_nodes(
                ast.iter_child_nodes(node), into_functions=into_functions, guarded=guarded
            )


def top_level_statements(nodes: Iterable[ast.stmt]) -> Iterator[ast.stmt]:
    """A module's or class's statements, with compound statements opened up.

    Function and class bodies are not opened, and ``if TYPE_CHECKING:`` bodies,
    which never run, are left out.
    """
    for node in nodes:
        yield node
        if isinstance(node, ast.If) and _is_type_checking(node.test):
            yield from top_level_statements(node.orelse)
        elif isinstance(node, ast.If | ast.For | ast.AsyncFor | ast.While):
            yield from top_level_statements([*node.body, *node.orelse])
        elif isinstance(node, ast.With | ast.AsyncWith):
            yield from top_level_statements(node.body)
        elif isinstance(node, ast.Try | ast.TryStar):
            handlers = [statement for handler in node.handlers for statement in handler.body]
            yield from top_level_statements([*node.body, *handlers, *node.orelse, *node.finalbody])


def assigned_names(nodes: Iterable[ast.AST], *, into_functions: bool) -> set[str]:
    """Names a scope binds other than by import: parameters, targets, definitions.

    Class bodies bind in their own namespace, so they are not opened.
    """
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            names.add(node.id)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
            if isinstance(node, ast.ClassDef) or not into_functions:
                continue
        names |= assigned_names(ast.iter_child_nodes(node), into_functions=into_functions)
    return names


def _assignment_targets(node: ast.stmt) -> Iterator[tuple[str, ast.expr]]:
    """``(name, value)`` for each plain name a module-level assignment binds."""
    if isinstance(node, ast.Assign):
        pairs = [(target, node.value) for target in node.targets]
    elif isinstance(node, ast.AnnAssign | ast.AugAssign) and node.value is not None:
        pairs = [(node.target, node.value)]
    else:
        return
    for target, value in pairs:
        for name in ast.walk(target):
            if isinstance(name, ast.Name):
                yield name.id, value


def _call_shape(node: ast.Call) -> tuple[int, tuple[str, ...], bool]:
    """Positional count, keyword names, and whether ``*args``/``**kwargs`` appear."""
    starred = any(isinstance(argument, ast.Starred) for argument in node.args) or any(
        keyword.arg is None for keyword in node.keywords
    )
    keywords = tuple(keyword.arg for keyword in node.keywords if keyword.arg is not None)
    return len(node.args), keywords, starred


def _dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


# ─── The two interpreters ───────────────────────────────────────────


def _clean_environment(tree: Path, home: Path) -> dict[str, str]:
    """Only the tree on the module path, an empty home, and no user site-packages."""
    environment = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(tree),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
    }
    if os.environ.get("TMPDIR"):
        environment["TMPDIR"] = os.environ["TMPDIR"]
    return environment


def run_python(
    python: str, script: str, *, tree: Path, request: Mapping[str, Any], purpose: str
) -> Any:
    """Run ``script`` from ``tree`` with ``request`` on stdin; return its JSON answer."""
    with tempfile.TemporaryDirectory(prefix="gco-upgrade-compat-") as home:
        try:
            # nosemgrep: dangerous-subprocess-use-audit, python.django.security.injection.command.subprocess-injection.subprocess-injection - fixed argv list, never a shell; the interpreter is the harness's own or the caller's --old-python
            result = subprocess.run(
                [python, "-c", script],
                cwd=tree,
                env=_clean_environment(tree, Path(home)),
                input=json.dumps({**request, "marker": _MARKER}),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise CompatCheckError(
                f"{purpose} did not finish within {SUBPROCESS_TIMEOUT_SECONDS:.0f}s"
            ) from exc
        except OSError as exc:
            raise CompatCheckError(f"{purpose} could not start {python}: {exc}") from exc
    for line in reversed(result.stdout.splitlines()):
        if line.startswith(_MARKER):
            return json.loads(line.removeprefix(_MARKER))
    output = (result.stderr or result.stdout).strip().splitlines()
    detail = "\n".join(output[-10:]) or "no output"
    raise CompatCheckError(f"{purpose} failed (exit status {result.returncode}):\n{detail}")


def _outside(paths: Iterable[str | None], tree: Path) -> str | None:
    """The first of ``paths`` that is not inside ``tree``, if any."""
    for path in paths:
        if path is not None and not Path(os.path.realpath(path)).is_relative_to(tree):
            return path
    return None


@dataclass(frozen=True)
class _Probe:
    """The previous release's state at the start of its stack cycle."""

    modules: dict[str, LoadedModule]
    #: ``(module, qualified name)`` of the upgrade command's function.
    command: tuple[str, str]
    #: The other callbacks its command line ran: the group's and the options'.
    callbacks: tuple[tuple[str, str], ...]


def probe_previous_release(old_tree: Path, python: str) -> _Probe:
    """Start the previous release's CLI as ``gco upgrade`` does and record its memory."""
    answer = run_python(
        python,
        _PROBE,
        tree=old_tree,
        request={
            "arguments": list(UPGRADE_ARGS),
            "startup": list(STARTUP_MODULES),
            "packages": list(FIRST_PARTY_PACKAGES),
        },
        purpose="Starting the previous release's CLI",
    )
    modules: dict[str, LoadedModule] = {}
    for name, entry in answer["modules"].items():
        outside = _outside([entry["file"], *(entry["path"] or [])], old_tree)
        if outside is not None:
            raise CompatCheckError(
                f"The previous release's {name} was loaded from {outside}, outside {old_tree}; "
                "use an interpreter that does not put another checkout ahead of the tree"
            )
        modules[name] = LoadedModule(
            name=name,
            file=Path(entry["file"]) if entry["file"] else None,
            package=entry["path"] is not None,
            names=frozenset(entry["names"]),
            dynamic=bool(entry["dynamic"]),
        )
    module, qualname = answer["command"]
    callbacks = tuple((str(owner), str(name)) for owner, name in answer["callbacks"])
    return _Probe(modules, (str(module), str(qualname)), callbacks)


def inspect_targets(
    tree: Path, python: str, targets: Iterable[_Target], *, purpose: str
) -> dict[_Target, _Answer]:
    """Look each target up in a fresh interpreter that imports from ``tree``."""
    wanted = sorted(set(targets), key=_Target.sort_key)
    if not wanted:
        return {}
    answers = run_python(
        python,
        _INSPECT,
        tree=tree,
        request={
            "targets": [
                {"module": target.module, "attr": target.attr, "member": target.member}
                for target in wanted
            ]
        },
        purpose=purpose,
    )
    found: dict[_Target, _Answer] = {}
    for target, answer in zip(wanted, answers, strict=True):
        outside = _outside([answer["file"]], tree)
        if outside is not None:
            raise CompatCheckError(f"{target.module} was imported from {outside}, outside {tree}")
        parameters = answer["parameters"]
        found[target] = _Answer(
            found=bool(answer["found"]),
            parameters=(
                None
                if parameters is None
                else tuple(
                    (str(name), str(kind), bool(default)) for name, kind, default in parameters
                )
            ),
            error=answer["error"],
        )
    return found


# ─── Signatures ─────────────────────────────────────────────────────


class _Default:
    """Stands in for a parameter's default value, which the check never needs."""

    def __repr__(self) -> str:
        return "..."


def signature_of(parameters: Sequence[tuple[str, str, bool]]) -> inspect.Signature | None:
    """The signature an interpreter described, or ``None`` when it is not a valid one."""
    try:
        return inspect.Signature(
            [
                inspect.Parameter(
                    name,
                    getattr(inspect.Parameter, kind),
                    default=_Default() if has_default else inspect.Parameter.empty,
                )
                for name, kind, has_default in parameters
            ]
        )
    except AttributeError, TypeError, ValueError:
        return None


def binding_error(call: _Call, parameters: Sequence[tuple[str, str, bool]]) -> str | None:
    """Why ``call`` does not bind to the signature; ``None`` if it does or cannot be told."""
    signature = signature_of(parameters)
    if signature is None or call.starred:
        return None
    try:
        signature.bind(*([None] * call.positional), **dict.fromkeys(call.keywords))
    except TypeError as exc:
        return f"{call.target.dotted()}{signature}: {exc}"
    return None


# ─── The analysis ───────────────────────────────────────────────────


@dataclass
class _Analysis:
    """Follows the upgrade from the previous release's command into this commit's modules."""

    old_tree: Path
    new_tree: Path
    loaded: Mapping[str, LoadedModule]
    problems: dict[tuple[bool, str, int, str], Problem] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    #: Every module the walk can read, by ``(in memory, name)``.
    indexes: dict[tuple[bool, str], _Index] = field(default_factory=dict)
    #: How each module of this commit that the upgrade loads is loaded.
    origins: dict[str, _Origin] = field(default_factory=dict)
    #: Scopes to run: a reached function, or a loaded module's top level (``None``).
    queue: deque[tuple[_Index, str | None]] = field(default_factory=deque)
    #: Functions and classes reached, by ``(in memory, module, qualified name)``.
    reached: set[tuple[bool, str, str]] = field(default_factory=set)
    reached_classes: set[tuple[bool, str, str]] = field(default_factory=set)
    #: Module names already followed, read from inside the module or from outside.
    resolved: set[tuple[bool, str, str, bool]] = field(default_factory=set)
    #: Attribute names reached code reads off objects.
    attributes: set[str] = field(default_factory=set)
    #: Names the previous release imports from this commit's modules.
    lookups: list[tuple[_Site, _Target]] = field(default_factory=list)
    #: Calls from the previous release into this commit's code.
    forward_calls: list[_Call] = field(default_factory=list)
    #: Calls from this commit's code into the previous release's memory.
    reverse_calls: list[_Call] = field(default_factory=list)

    def report(self, site: _Site, message: str) -> None:
        key = (site.previous_release, site.path, site.line, message)
        self.problems.setdefault(key, Problem(site.path, site.line, message, site.previous_release))

    def chain(self, module: str) -> str:
        """The imports that bring ``module`` into the upgrade, for a problem in it."""
        hops: list[str] = []
        current: str | None = module
        while current is not None:
            origin = self.origins[current]
            hops.append(f"{origin.site.path}:{origin.site.line}")
            current = origin.parent
        first, *rest = reversed(hops)
        later = "".join(f", then {hop}" for hop in rest)
        return f" (loaded from the previous release's {first}{later})"

    # ── how an import resolves in the previous release's process ──

    def blocking_module(self, name: str) -> str | None:
        """An in-memory parent of ``name`` that is a module, so ``name`` cannot import."""
        parts = name.split(".")
        for index in range(1, len(parts)):
            parent = self.loaded.get(".".join(parts[:index]))
            if parent is not None and not parent.package:
                return parent.name
        return None

    def from_new_tree(self, name: str) -> bool:
        """Whether ``name`` is not in memory and imports from this commit's files."""
        if name in self.loaded or self.blocking_module(name) is not None:
            return False
        parts = name.split(".")
        return all(
            ".".join(parts[:index]) in self.loaded
            or module_kind(self.new_tree, ".".join(parts[:index])) is not None
            for index in range(1, len(parts) + 1)
        )

    def ref(self, module: str, attr: str | None) -> _Ref | None:
        """What ``from module import attr``, or ``import module`` with ``None``, binds."""
        memory = self.loaded.get(module)
        if attr is None:
            if memory is not None:
                return _Ref(module, None, in_memory=True)
            return _Ref(module, None, in_memory=False) if self.from_new_tree(module) else None
        submodule = f"{module}.{attr}"
        if memory is not None and memory.has(attr):
            if submodule in self.loaded:
                return _Ref(submodule, None, in_memory=True)
            return _Ref(module, attr, in_memory=True)
        if self.from_new_tree(submodule):
            return _Ref(submodule, None, in_memory=False)
        if memory is None and self.from_new_tree(module):
            return _Ref(module, attr, in_memory=False)
        return None

    def bindings(self, source: _Source, node: _ImportNode) -> tuple[dict[str, _Ref], set[str]]:
        """What an import binds: first-party names with their targets, and the other names."""
        bound: dict[str, _Ref] = {}
        external: set[str] = set()
        if isinstance(node, ast.Import):
            for alias in node.names:
                module = alias.name if alias.asname else alias.name.partition(".")[0]
                local = alias.asname or module
                ref = self.ref(module, None) if _first_party(alias.name) else None
                if ref is None:
                    external.add(local)
                else:
                    bound[local] = ref
            return bound, external
        target = absolute_import(source.module, source.package, node)
        for alias in node.names:
            local = alias.asname or alias.name
            ref = (
                self.ref(target, alias.name)
                if target is not None and _first_party(target) and alias.name != "*"
                else None
            )
            if ref is None:
                external.add(local)
            else:
                bound[local] = ref
        return bound, external

    # ── reading modules ──

    def index(self, source: _Source, *, in_memory: bool) -> _Index:
        """Read a module's definitions and its top-level imports."""
        index = _Index(source, in_memory)
        self.indexes[(in_memory, source.module)] = index
        index.assigned = assigned_names(source.tree.body, into_functions=False)
        for node in top_level_statements(source.tree.body):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                index.functions[node.name] = node
            elif isinstance(node, ast.ClassDef):
                self.index_class(index, node, node.name)
            for name, value in _assignment_targets(node):
                index.variables.setdefault(name, []).append(value)
        for found in scope_nodes(source.tree.body, into_functions=False):
            if isinstance(found, ast.Import | ast.ImportFrom):
                bound, external = self.bindings(source, found)
                index.bindings.update(bound)
                index.external |= external
                index.open_ended |= any(alias.name == "*" for alias in found.names)
        index.open_ended |= "__getattr__" in index.functions
        return index

    def index_class(self, index: _Index, node: ast.ClassDef, qualname: str) -> None:
        index.classes[qualname] = node
        methods = index.methods.setdefault(qualname, {})
        for statement in top_level_statements(node.body):
            if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
                methods[statement.name] = f"{qualname}.{statement.name}"
                index.functions[methods[statement.name]] = statement
            elif isinstance(statement, ast.ClassDef):
                self.index_class(index, statement, f"{qualname}.{statement.name}")

    def load(self, name: str, origin: _Origin) -> None:
        """Load ``name``, and each parent package not in memory, from this commit's files."""
        parts = name.split(".")
        for count in range(1, len(parts) + 1):
            module = ".".join(parts[:count])
            if module in self.loaded or module in self.origins:
                continue
            self.origins[module] = origin
            base = self.new_tree.joinpath(*parts[:count])
            kind = module_kind(self.new_tree, module)
            if kind == "namespace":
                continue
            path = base / "__init__.py" if kind == "package" else base.with_name(base.name + ".py")
            index = self.index(
                parse_module(self.new_tree, path, module, kind == "package"), in_memory=False
            )
            self.queue.append((index, None))

    # ── following what reached code names ──

    def reach_function(self, index: _Index, qualname: str) -> None:
        key = (index.in_memory, index.source.module, qualname)
        if key not in self.reached:
            self.reached.add(key)
            self.queue.append((index, qualname))

    def reach_class(self, index: _Index, qualname: str) -> None:
        """A class the upgrade uses: its special methods, its bases, and methods read so far.

        A class that extends a library's class gets all its methods: the
        library calls the ones it overrides (a logging filter's ``filter``).
        """
        key = (index.in_memory, index.source.module, qualname)
        if key in self.reached_classes:
            return
        self.reached_classes.add(key)
        node = index.classes[qualname]
        every = any(not self.first_party_base(index, base) for base in node.bases)
        for name, function in index.methods[qualname].items():
            if every or _dunder(name) or name in self.attributes:
                self.reach_function(index, function)
        self.references(index, {}, set(), scope_nodes(node.bases, into_functions=False))

    @staticmethod
    def first_party_base(index: _Index, base: ast.expr) -> bool:
        """Whether a base class is ``object`` or one of this project's classes."""
        if isinstance(base, ast.Attribute):
            base = base.value
        if not isinstance(base, ast.Name):
            return False
        return base.id == "object" or base.id in index.classes or base.id in index.bindings

    def reach_attribute(self, name: str) -> None:
        """An attribute read off an object: that method of every class reached."""
        if name in self.attributes:
            return
        self.attributes.add(name)
        for in_memory, module, qualname in sorted(self.reached_classes):
            index = self.indexes[(in_memory, module)]
            function = index.methods[qualname].get(name)
            if function is not None:
                self.reach_function(index, function)

    def reach_name(self, index: _Index, name: str, *, from_outside: bool) -> None:
        """A name of ``index``'s module: from its own code, or read off the module."""
        key = (index.in_memory, index.source.module, name, from_outside)
        if key in self.resolved:
            return
        self.resolved.add(key)
        if name in index.functions:
            self.reach_function(index, name)
        elif name in index.classes:
            self.reach_class(index, name)
        elif name in index.variables:
            values = index.variables[name]
            self.references(index, {}, set(), scope_nodes(values, into_functions=False))
        elif name in index.bindings:
            self.reach_ref(index.bindings[name])
        elif from_outside and "__getattr__" in index.functions:
            self.reach_function(index, "__getattr__")

    def reach_ref(self, ref: _Ref) -> None:
        index = self.indexes.get((ref.in_memory, ref.module))
        if index is not None and ref.attr is not None:
            self.reach_name(index, ref.attr, from_outside=True)

    def references(
        self,
        index: _Index,
        local: Mapping[str, _Ref],
        external: set[str],
        nodes: Iterable[_ScopeNode],
    ) -> None:
        """Follow the names and attributes a scope of ``index``'s module reads."""
        for node in nodes:
            if isinstance(node, ast.Name):
                if node.id in local:
                    self.reach_ref(local[node.id])
                elif node.id not in external:
                    self.reach_name(index, node.id, from_outside=False)
            elif isinstance(node, ast.Attribute):
                self.read_attribute(index, local, external, node)

    def read_attribute(
        self, index: _Index, local: Mapping[str, _Ref], external: set[str], node: ast.Attribute
    ) -> None:
        receiver = node.value
        if isinstance(receiver, ast.Constant):
            return
        if isinstance(receiver, ast.Name):
            if receiver.id in external or (
                receiver.id not in local and receiver.id in index.external
            ):
                return
            ref = local.get(receiver.id) or index.bindings.get(receiver.id)
            if ref is not None and ref.attr is None:
                module = self.indexes.get((ref.in_memory, ref.module))
                if module is not None:
                    self.reach_name(module, node.attr, from_outside=True)
                return
        self.reach_attribute(node.attr)

    # ── the previous release's function-level imports ──

    def previous_import(self, source: _Source, node: _ImportNode) -> None:
        """Check a function-level import of the previous release, loading what it reads.

        Only what this commit changed is reported: an import that would fail
        in the previous release on its own is that release's, not this one's.
        """
        site = _Site(source.relative, node.lineno, previous_release=True)
        origin = _Origin(site, parent=None)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _first_party(alias.name):
                    self.previous_module(site, origin, alias.name)
            return
        target = absolute_import(source.module, source.package, node)
        if target is None or not _first_party(target):
            return
        if not self.previous_module(site, origin, target):
            return
        memory = self.loaded.get(target)
        # A function cannot ``import *``, so every name here is a real one.
        for alias in node.names:
            submodule = f"{target}.{alias.name}"
            if memory is not None and memory.has(alias.name):
                self.through_getattr(memory, alias.name)
            elif self.from_new_tree(submodule):
                self.load(submodule, origin)
            elif memory is None:
                self.lookups.append((site, _Target(target, alias.name)))
            elif module_kind(self.old_tree, submodule) is not None:
                self.report(site, f"imports {submodule}, which this commit removes")

    def previous_module(self, site: _Site, origin: _Origin, name: str) -> bool:
        """Whether the previous release can import ``name``; load it if it reads this commit."""
        if name in self.loaded:
            return True
        if self.from_new_tree(name):
            self.load(name, origin)
            return True
        if self.blocking_module(name) is None and module_kind(self.old_tree, name) is not None:
            self.report(site, f"imports {name}, which this commit removes")
        return False

    def through_getattr(self, memory: LoadedModule, name: str) -> None:
        """A name only the module's ``__getattr__`` provides: the import runs the hook."""
        if name not in memory.names:
            self.reach_ref(_Ref(memory.name, name, in_memory=True))

    # ── this commit's modules ──

    def new_import(self, source: _Source, node: _ImportNode) -> None:
        """Check an import of one of this commit's modules, loading what it reads."""
        site = _Site(source.relative, node.lineno, previous_release=False)
        origin = _Origin(site, parent=source.module)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _first_party(alias.name):
                    self.new_module(source, site, origin, alias.name)
            return
        target = absolute_import(source.module, source.package, node)
        if target is None or not _first_party(target):
            return
        if not self.new_module(source, site, origin, target):
            return
        memory = self.loaded.get(target)
        for alias in node.names:
            submodule = f"{target}.{alias.name}"
            if alias.name == "*":
                continue
            if memory is not None and memory.has(alias.name):
                self.through_getattr(memory, alias.name)
            elif self.from_new_tree(submodule):
                self.load(submodule, origin)
            elif memory is None:
                continue
            elif not memory.package and module_kind(self.new_tree, submodule) is not None:
                self.report(
                    site,
                    f"imports {submodule}, but the previous release's {target} is a module, "
                    f"not a package{self.chain(source.module)}",
                )
            else:
                self.report(
                    site,
                    f"imports {alias.name!r} from {target}, which the previous release's "
                    f"{target} does not have{self.chain(source.module)}",
                )

    def new_module(self, source: _Source, site: _Site, origin: _Origin, name: str) -> bool:
        """Whether ``name`` imports in the previous release's process; load it if it is new."""
        if name in self.loaded:
            return True
        blocker = self.blocking_module(name)
        if blocker is not None:
            self.report(
                site,
                f"imports {name}, but the previous release's {blocker} is a module, not a "
                f"package{self.chain(source.module)}",
            )
            return False
        if not self.from_new_tree(name):
            # This commit's own import is broken; its own tests report that.
            return False
        self.load(name, origin)
        return True

    # ── calls ──

    def calls(
        self, index: _Index, nodes: Iterable[_ScopeNode], bindings: Mapping[str, _Ref]
    ) -> None:
        """Record the calls through ``bindings`` to objects on the other side of the upgrade."""
        source = index.source
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            if isinstance(function, ast.Name):
                local, member = function.id, None
            elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
                local, member = function.value.id, function.attr
            else:
                continue
            ref = bindings.get(local)
            if ref is None or ref.in_memory is index.in_memory:
                continue
            if ref.attr is None:
                if member is None:
                    continue
                target = _Target(ref.module, member)
            else:
                target = _Target(ref.module, ref.attr, member)
            positional, keywords, starred = _call_shape(node)
            call = _Call(
                site=_Site(source.relative, node.lineno, index.in_memory),
                target=target,
                positional=positional,
                keywords=keywords,
                starred=starred,
                chain="" if index.in_memory else self.chain(source.module),
            )
            (self.forward_calls if index.in_memory else self.reverse_calls).append(call)

    # ── the walk ──

    def run_scope(self, index: _Index, qualname: str | None) -> None:
        """One reached function or method, or the top level of a module of this commit."""
        if qualname is None:
            nodes = list(scope_nodes(index.source.tree.body, into_functions=False))
            shadowed: set[str] = set()
        else:
            function = index.functions[qualname]
            nodes = list(scope_nodes(function.body, into_functions=True))
            shadowed = assigned_names([function.args, *function.body], into_functions=True)
        local: dict[str, _Ref] = {}
        external: set[str] = set()
        for node in nodes:
            if isinstance(node, ast.Import | ast.ImportFrom):
                if index.in_memory:
                    self.previous_import(index.source, node)
                else:
                    self.new_import(index.source, node)
                if qualname is not None:
                    bound, other = self.bindings(index.source, node)
                    local.update(bound)
                    external |= other
        # The previous release's top-level imports bound its own objects when
        # it loaded; only what a function imports itself can reach this commit.
        live = (
            dict(local)
            if index.in_memory
            else {name: ref for name, ref in index.bindings.items() if name not in index.assigned}
            | local
        )
        self.calls(index, nodes, {name: ref for name, ref in live.items() if name not in shadowed})
        self.references(index, local, external, nodes)

    def walk(self, probe: _Probe) -> None:
        """Follow the upgrade from its command and callbacks to everything it can reach."""
        for loaded in self.loaded.values():
            if loaded.file is not None and loaded.file.suffix == ".py":
                self.index(
                    parse_module(self.old_tree, loaded.file, loaded.name, loaded.package),
                    in_memory=True,
                )
        roots = [probe.command, *probe.callbacks]
        for number, (module, qualname) in enumerate(roots):
            index = self.indexes.get((True, module))
            if index is not None and qualname in index.functions:
                self.reach_function(index, qualname)
            elif number == 0:
                raise CompatCheckError(
                    f"Could not find the previous release's upgrade command, {module}.{qualname}"
                )
        while self.queue:
            self.run_scope(*self.queue.popleft())

    # ── what the interpreters found ──

    def unimportable(self, module: str, error: str) -> _Index | None:
        """Note a module of this commit the running interpreter cannot import."""
        self.notes.setdefault(
            module,
            f"Could not import this commit's {module} here ({error}); its names were read "
            "from its source and the calls into it were not bound",
        )
        return self.indexes.get((False, module))

    def evaluate(
        self, new_answers: Mapping[_Target, _Answer], old_answers: Mapping[_Target, _Answer]
    ) -> None:
        """Report what the two interpreters found missing or no longer binding."""
        missing: set[tuple[str, str]] = set()
        for site, target in self.lookups:
            answer = new_answers[target]
            found = answer.found
            if answer.error is not None:
                index = self.unimportable(target.module, answer.error)
                found = index is not None and index.defines(target.attr)
            if not found:
                missing.add((target.module, target.attr))
                self.report(
                    site,
                    f"imports {target.attr!r} from {target.module}, which this commit's "
                    f"{target.module} does not define",
                )
        for call in self.forward_calls:
            if (call.target.module, call.target.attr) in missing:
                # The import already failed, so the call never happens.
                continue
            answer = new_answers[call.target]
            found = answer.found
            if answer.error is not None:
                index = self.unimportable(call.target.module, answer.error)
                found = index is not None and index.defines(call.target.attr)
            error = None if answer.parameters is None else binding_error(call, answer.parameters)
            if not found:
                self.report(call.site, f"calls {call.target.dotted()}, which this commit removes")
            elif error is not None:
                self.report(call.site, f"the call no longer binds to this commit's {error}")
        for call in self.reverse_calls:
            answer = old_answers[call.target]
            if answer.error is not None:
                raise CompatCheckError(
                    f"Could not inspect the previous release's {call.target.module}: {answer.error}"
                )
            error = None if answer.parameters is None else binding_error(call, answer.parameters)
            if not answer.found:
                self.report(
                    call.site,
                    f"calls {call.target.dotted()}, which the previous release does not have"
                    f"{call.chain}",
                )
            elif error is not None:
                self.report(
                    call.site,
                    f"the call does not bind to the previous release's {error}{call.chain}",
                )


def check_upgrade_compatibility(
    *, old_tree: Path, new_tree: Path, old_python: str | os.PathLike[str] | None = None
) -> CompatReport:
    """Check that the previous release at ``old_tree`` can upgrade to ``new_tree``.

    ``old_python`` is an interpreter with the previous release's dependencies
    (by default the running one). This commit's modules are inspected with the
    running interpreter, which must have this commit's dependencies.
    """
    old_root = Path(os.path.realpath(old_tree))
    new_root = Path(os.path.realpath(new_tree))
    for label, root in (("previous release's", old_root), ("new", new_root)):
        if module_kind(root, "cli") != "package":
            raise CompatCheckError(f"The {label} tree {root} has no cli package")
    old_interpreter = sys.executable if old_python is None else os.fspath(old_python)
    probe = probe_previous_release(old_root, old_interpreter)
    analysis = _Analysis(old_root, new_root, probe.modules)
    analysis.walk(probe)
    new_answers = inspect_targets(
        new_root,
        sys.executable,
        [target for _site, target in analysis.lookups]
        + [call.target for call in analysis.forward_calls],
        purpose="Inspecting this commit's modules",
    )
    old_answers = inspect_targets(
        old_root,
        old_interpreter,
        [call.target for call in analysis.reverse_calls],
        purpose="Inspecting the previous release's modules",
    )
    analysis.evaluate(new_answers, old_answers)
    return CompatReport(
        previous_release_modules=len(analysis.loaded),
        functions_followed=len(analysis.reached),
        loaded_modules=tuple(sorted(analysis.origins)),
        calls_checked=len(analysis.forward_calls) + len(analysis.reverse_calls),
        problems=tuple(analysis.problems[key] for key in sorted(analysis.problems)),
        notes=tuple(analysis.notes[module] for module in sorted(analysis.notes)),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.upgrade_validation.compat",
        description=(
            "Check that the previous release's gco upgrade can load this commit's modules "
            "while its own stay in memory."
        ),
    )
    parser.add_argument(
        "--old-tree",
        required=True,
        type=Path,
        help="checkout of the previous release, the tree gco upgrade starts in",
    )
    parser.add_argument(
        "--new-tree",
        required=True,
        type=Path,
        help="checkout of this commit, the release gco upgrade checks out",
    )
    parser.add_argument(
        "--old-python",
        help="interpreter with the previous release's dependencies (default: this one)",
    )
    args = parser.parse_args(argv)
    try:
        report = check_upgrade_compatibility(
            old_tree=args.old_tree, new_tree=args.new_tree, old_python=args.old_python
        )
    except CompatCheckError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for problem in report.problems:
        print(problem)
    for note in report.notes:
        print(f"note: {note}")
    print(report.summary())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
