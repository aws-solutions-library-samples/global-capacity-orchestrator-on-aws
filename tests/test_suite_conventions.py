"""Conventions the test suite keeps about module names, shared fakes and imports between modules.

* No new test module is named ``*_coverage.py``, ``*_gap_coverage.py``,
  ``*_extended.py`` or ``*_edge_cases.py``: tests go in the main test module of
  the code they exercise. The modules named that way before this guard are
  listed below; the list may only shrink.
* A ``Test*`` class or ``test_*`` function imported from another test module is
  bound to a private name, because pytest collects every such name a module
  holds and would run those tests a second time.
* A helper that builds a botocore ``ClientError`` calls
  ``tests._aws.client_error``, an ``aws_cdk.App`` stand-in for
  ``ConfigLoader`` is ``tests._config_fakes.ContextApp``, and a test that needs
  a plain Click ``CliRunner`` takes the ``runner`` fixture from
  ``tests/conftest.py``, instead of a copy in each module.

Each check parses the test modules (nothing is imported or run) and fails with
the offending names, so the fix is mechanical.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Iterator
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent

_COVERAGE_STYLE_NAME = re.compile(r"test_\w+_(?:gap_coverage|coverage|extended|edge_cases)\.py")

#: Modules whose name says what they check (that documentation, a route table
#: or a coverage report covers something), not that they fill coverage gaps.
_NAMED_FOR_WHAT_THEY_CHECK = frozenset(
    {
        "test_api_docs_coverage.py",
        "test_bats_readme_coverage.py",
        "test_check_bash_coverage.py",
        "test_ci_scripts_readme_coverage.py",
        "test_docs_coverage.py",
        "test_gateway_route_coverage.py",
        "test_health_check_coverage.py",
    }
)

#: Modules written to raise coverage of, or extend, another module's tests,
#: from before this guard. When you change one, move its tests into the main
#: test module of the code they exercise and delete the entry.
_COVERAGE_GAP_MODULES = frozenset(
    {
        "test_capacity_advisor_coverage.py",
        "test_capacity_checker_coverage.py",
        "test_capacity_cmd_coverage.py",
        "test_cli_command_gap_coverage.py",
        "test_cli_coverage.py",
        "test_costs_cmd_extended.py",
        "test_cross_region_aggregator_extended.py",
        "test_files_extended.py",
        "test_health_api_extended.py",
        "test_health_monitor_extended.py",
        "test_images_cli_extended.py",
        "test_inference_endpoint_lifecycle_edge_cases.py",
        "test_inference_extended.py",
        "test_inference_manager_extended.py",
        "test_inference_monitor_reconciliation_edge_cases.py",
        "test_job_submission_and_service_api_edge_cases.py",
        "test_jobs_dag_extended.py",
        "test_kubectl_helpers_extended.py",
        "test_lambda_handlers_extended.py",
        "test_long_task_gap_coverage.py",
        "test_manifest_api_coverage.py",
        "test_manifest_api_extended.py",
        "test_manifest_processor_extended.py",
        "test_mcp_extended_coverage.py",
        "test_mcp_reader_judge_residual_coverage.py",
        "test_mcp_resource_residual_coverage.py",
        "test_mcp_runtime_residual_coverage.py",
        "test_mcp_tool_residual_coverage.py",
        "test_mcp_tool_wrapper_gap_coverage.py",
        "test_metric_readers_files_coverage.py",
        "test_mission_coverage.py",
        "test_mission_engine_sampling_edge_cases.py",
        "test_mission_sandbox_and_validation_edge_cases.py",
        "test_mission_swarm_cli_and_scaffolding_edge_cases.py",
        "test_mission_swarm_mcp_tool_edge_cases.py",
        "test_models_extended.py",
        "test_mooncake_pd_proxy_coverage.py",
        "test_nodepools_extended.py",
        "test_output_extended.py",
        "test_proxy_utils_extended.py",
        "test_regional_stack_feature_gap_coverage.py",
        "test_stack_config_lifecycle_and_asset_edge_cases.py",
        "test_stacks_extended.py",
        "test_stacks_extended_coverage.py",
        "test_swarm_runner_reconciliation_edge_cases.py",
        "test_task_status_coverage.py",
        "test_tasks_cmd_coverage.py",
        "test_tool_metrics_coverage.py",
    }
)

#: ``try_get_context`` stand-ins that differ from ``ContextNode`` on purpose.
_OWN_CONTEXT_NODES = frozenset(
    {
        # Shows that the loader skips the unknown-key check for a node without
        # get_all_context, which ContextNode has.
        ("test_config_loader.py", "_BareNode"),
    }
)


def _test_modules() -> list[Path]:
    modules = sorted(TESTS_DIR.glob("test_*.py"))
    assert len(modules) > 100, f"sanity floor: only discovered {len(modules)} test modules"
    return modules


@functools.cache
def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


@functools.cache
def _definitions(
    path: Path,
) -> tuple[list[ast.FunctionDef | ast.AsyncFunctionDef], list[ast.ClassDef]]:
    """The functions and the classes a test module defines, at any depth."""
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    classes: list[ast.ClassDef] = []
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            functions.append(node)
        elif isinstance(node, ast.ClassDef):
            classes.append(node)
    return functions, classes


def _own_nodes(scope: ast.FunctionDef | ast.AsyncFunctionDef) -> Iterator[ast.AST]:
    """Yield the nodes of a function body, without entering the functions and classes in it."""
    pending: list[ast.AST] = list(scope.body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            pending.extend(ast.iter_child_nodes(node))


def _string_keys(node: ast.expr) -> dict[str, ast.expr]:
    """The entries of a dict display whose keys are string constants."""
    if not isinstance(node, ast.Dict):
        return {}
    return {
        key.value: value
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _is_plain_client_error(node: ast.AST) -> bool:
    """Whether ``node`` is ``return ClientError(...)`` with the response ``client_error`` builds.

    That is ``{"Error": ...}``, optionally with ``ResponseMetadata``, where the
    error is a variable or a dict of ``Code`` and ``Message``. A response with
    other fields is not a copy of ``client_error``.
    """
    if not (isinstance(node, ast.Return) and isinstance(node.value, ast.Call)):
        return False
    func = node.value.func
    if getattr(func, "id", getattr(func, "attr", None)) != "ClientError":
        return False
    response = _string_keys(node.value.args[0]) if node.value.args else {}
    error = response.get("Error")
    if error is None or not response.keys() <= {"Error", "ResponseMetadata"}:
        return False
    return isinstance(error, ast.Name) or (
        isinstance(error, ast.Dict) and _string_keys(error).keys() <= {"Code", "Message"}
    )


def test_no_new_coverage_named_test_modules() -> None:
    known = _NAMED_FOR_WHAT_THEY_CHECK | _COVERAGE_GAP_MODULES
    new = [
        path.name
        for path in _test_modules()
        if _COVERAGE_STYLE_NAME.fullmatch(path.name) and path.name not in known
    ]
    assert not new, (
        "Test modules named *_coverage.py, *_gap_coverage.py, *_extended.py or "
        "*_edge_cases.py are not accepted:\n "
        + "\n ".join(new)
        + "\nAdd the tests to the main test module of the code they exercise instead "
        "(for example tests/test_storage.py for cli/storage.py). A module whose subject "
        "is coverage itself, such as a guard that documentation covers the code, belongs "
        "in _NAMED_FOR_WHAT_THEY_CHECK in tests/test_suite_conventions.py."
    )


def test_the_coverage_named_lists_name_existing_modules_only() -> None:
    listed = _NAMED_FOR_WHAT_THEY_CHECK | _COVERAGE_GAP_MODULES
    gone = sorted(listed - {path.name for path in _test_modules()})
    assert not gone, (
        "Listed in tests/test_suite_conventions.py but no longer in tests/ "
        "(delete the entries):\n " + "\n ".join(gone)
    )
    unmatched = sorted(name for name in listed if not _COVERAGE_STYLE_NAME.fullmatch(name))
    assert not unmatched, f"Listed names the naming rule does not match: {unmatched}"
    assert not _NAMED_FOR_WHAT_THEY_CHECK & _COVERAGE_GAP_MODULES


def test_test_classes_imported_from_other_test_modules_are_not_collected_again() -> None:
    collected_again = [
        f"{path.name}:{statement.lineno}: from {statement.module} import {alias.name}"
        for path in _test_modules()
        for statement in _tree(path).body
        if isinstance(statement, ast.ImportFrom) and (statement.module or "").startswith("tests.")
        for alias in statement.names
        if (alias.asname or alias.name).startswith(("Test", "test_"))
    ]
    assert not collected_again, (
        "pytest collects every Test* class and test_* function a test module holds, so "
        "these imports run another module's tests again:\n "
        + "\n ".join(collected_again)
        + "\nImport under a private name (import TestX as _XFixtures) or move the shared "
        "code into a tests/_*.py helper module."
    )


def test_client_error_builders_use_the_shared_helper() -> None:
    copies = [
        f"{path.name}:{node.lineno}: {node.name}"
        for path in _test_modules()
        for node in _definitions(path)[0]
        if any(_is_plain_client_error(child) for child in _own_nodes(node))
    ]
    assert not copies, (
        "These helpers build a botocore ClientError by hand:\n "
        + "\n ".join(copies)
        + "\nReturn tests._aws.client_error(code, message=..., operation=...) instead."
    )


def test_config_loader_app_stand_ins_use_the_shared_fake() -> None:
    copies = [
        f"{path.name}:{node.lineno}: {node.name}"
        for path in _test_modules()
        for node in _definitions(path)[1]
        if (path.name, node.name) not in _OWN_CONTEXT_NODES
        and any(
            isinstance(item, ast.FunctionDef) and item.name == "try_get_context"
            for item in node.body
        )
    ]
    assert not copies, (
        "These classes re-implement the cdk App node ConfigLoader reads:\n "
        + "\n ".join(copies)
        + "\nBuild the loader on tests._config_fakes.ContextApp(context) instead."
    )


def test_the_own_context_nodes_still_exist() -> None:
    present = {(path.name, node.name) for path in _test_modules() for node in _definitions(path)[1]}
    gone = sorted(_OWN_CONTEXT_NODES - present)
    assert not gone, f"Delete these _OWN_CONTEXT_NODES entries: {gone}"


def _is_plain_cli_runner_fixture(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether ``function`` is a fixture whose body only returns ``CliRunner()``."""
    decorators = [ast.unparse(decorator) for decorator in function.decorator_list]
    body = [
        statement
        for statement in function.body
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant))
    ]
    return (
        any(decorator.startswith("pytest.fixture") for decorator in decorators)
        and len(body) == 1
        and isinstance(body[0], ast.Return)
        and ast.unparse(body[0].value or ast.Constant(None)) == "CliRunner()"
    )


def test_cli_runner_fixtures_come_from_conftest() -> None:
    copies = [
        f"{path.name}:{node.lineno}: {node.name}"
        for path in _test_modules()
        for node in _definitions(path)[0]
        if _is_plain_cli_runner_fixture(node)
    ]
    assert not copies, (
        "These fixtures repeat the runner fixture tests/conftest.py provides:\n "
        + "\n ".join(copies)
        + "\nDelete them and take the runner fixture as a test argument."
    )
