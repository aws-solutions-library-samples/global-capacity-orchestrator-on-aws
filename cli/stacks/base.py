"""The state every part of :class:`cli.stacks.StackManager` shares.

``StackManagerBase`` holds the manager's configuration and project root, the
run-scoped CDK settings (extra ``--context`` pairs, extra environment for CDK
processes, a fixed stack list) and the registry of running CDK processes that
cancellation reads. The callback types of the strict (live-validation) deploy
and destroy paths are defined here so every module names them the same way.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from ..config import GCOConfig


#: The package logs under one name, as cli/stacks.py did before it became a
#: package: ``gco --verbose`` prints each record's logger name.
logger = logging.getLogger("cli.stacks")


StackAuthorizationCallback = Callable[[str, str, str], None]
CleanupOutcomeCallback = Callable[[str, dict[str, Any]], None]
ChangeSetPreparedCallback = Callable[[str, str, str, str, str], None]
PreparedChangeSetAuthority = Mapping[str, Mapping[str, Mapping[str, str]]]
EcrRepositoryCreatedCallback = Callable[[str, Mapping[str, Any]], None]


class _StackOperationSafetyKwargs(TypedDict):
    """Type-preserving keyword bundle shared by strict deploy and destroy calls."""

    allow_bootstrap: bool
    bootstrap_stacks: Mapping[str, Mapping[str, str]] | None
    expected_stack_ids: Mapping[str, str | None] | None
    prepared_change_sets: PreparedChangeSetAuthority | None
    authorize_stack: StackAuthorizationCallback | None
    strict_deployment_token: str | None
    on_change_set_prepared: ChangeSetPreparedCallback | None
    on_ecr_repository_created: EcrRepositoryCreatedCallback | None


class StackManagerBase:
    """Configuration, project root and run-scoped CDK settings of one manager."""

    def __init__(self, config: GCOConfig, project_root: Path | None = None):
        self.config = config
        self.project_root = project_root or self._find_project_root()
        # Resolve CDK only when a CDK-backed operation runs. CloudFormation-only
        # status/output commands must not require a local Node/CDK installation.
        self._cdk_path: str | None = None
        self._active_cdk_processes: dict[int, Any] = {}
        self._active_cdk_lock = Lock()
        self._cdk_cancel_event = Event()
        # Extra `--context key=value` pairs appended to every app-evaluating
        # CDK invocation (deploy/destroy/diff/list/synth). Set once via
        # set_extra_cdk_context; used by the live release validation harness
        # to force-enable optional Helm charts (helm_enabled_overrides) for a
        # run without mutating the checked-out cdk.json.
        self._extra_cdk_context: dict[str, str] = {}
        # Extra environment for every CDK child process (set_cdk_environment);
        # the live release validation harness points the CDK CLI's temporary
        # cloud assemblies (TMPDIR) at a run-scoped directory it removes.
        self._cdk_environment: dict[str, str] = {}
        # The stacks list_stacks answers instead of `cdk list` (set_stack_list);
        # the upgrade validation harness lists the stacks gco upgrade deploys.
        self._stack_list: list[str] | None = None

    def set_cdk_environment(self, environment: Mapping[str, str]) -> None:
        """Register environment variables for every subsequent CDK child process.

        They apply to the CDK CLI and what it spawns (the app synth, image
        builds), never to this process or to other children such as the
        Session Manager plugin, whose Unix socket path must stay short.
        """
        validated: dict[str, str] = {}
        for key, value in environment.items():
            if not key or "=" in key or "\0" in key or "\0" in str(value):
                raise ValueError(f"Invalid CDK environment variable: {key!r}")
            validated[str(key)] = str(value)
        self._cdk_environment = validated

    def set_stack_list(self, stacks: Sequence[str] | None) -> None:
        """Make :meth:`list_stacks` answer ``stacks`` instead of running ``cdk list``.

        For the upgrade validation harness. ``gco upgrade`` deploys this
        checkout's app under the base release's cdk.json, so the stacks the
        harness owns, and that a strict teardown must find in its target
        map, are that app's, not what ``cdk list`` synthesizes with this
        checkout's own cdk.json. ``None`` goes back to ``cdk list``.
        """
        self._stack_list = None if stacks is None else [str(stack) for stack in stacks]

    def set_extra_cdk_context(self, context: Mapping[str, str]) -> None:
        """Register `--context` pairs for every subsequent CDK invocation.

        Keys and values must be plain strings without shell metacharacters'
        risk (argv is passed as a list, never a shell string); a key that is
        empty or contains ``=`` is refused because it could not round-trip
        through the CDK CLI's ``key=value`` form unambiguously.
        """
        validated: dict[str, str] = {}
        for key, value in context.items():
            if not key or "=" in key:
                raise ValueError(f"Invalid CDK context key: {key!r}")
            validated[str(key)] = str(value)
        self._extra_cdk_context = validated

    def _find_project_root(self) -> Path:
        """The directory the CDK app runs from: the working directory, whose cdk.json it reads.

        ``gco`` refuses to run below a checkout's root
        (:func:`cli.config.refuse_below_checkout_root`), so for a command this
        holds a cdk.json of its own, as a checkout's root does, or is outside
        any checkout.
        """
        return Path.cwd()
