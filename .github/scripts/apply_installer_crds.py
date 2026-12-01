"""Apply and validate the CRDs the helm installer owns, with the installer's code.

The helm installer Lambda (``lambda/helm-installer/handler.py``) owns the CRDs
of the charts whose ``crds/`` directories Helm installs once and never
upgrades (the charts with ``skip_crds: true`` in ``charts.yaml``). Before each
such chart's Helm step it applies pinned, digest-verified files server-side
and waits until they are Established (``_apply_chart_crds``), and Helm runs
with ``--skip-crds``. Release validation then proves the live CRDs
(``_validate_crd_bundles``): exact identities, Established, the release
annotation where the files carry one and, for the unmarked ones
(``match_live_schema``), each live CRD's versions and schemas against the
pinned file.

The handler's unit tests mock kubectl, so this script runs that code against
a real API server, the kind clusters of ``integration-tests.yml``: for each
chart named on the command line it imports the handler from its file, runs
``_apply_chart_crds`` with the chart's ``charts.yaml`` entry, then
``_validate_crd_bundles`` for the bundles it applied under a deadline, and
prints the evidence of both steps. Nothing is reimplemented: the download,
digest check, apply, wait and comparison are the handler's. ``run_kubectl``
calls the ``kubectl`` on ``PATH`` with the given kubeconfig.

A bundle download that fails at the connection level (a ``urllib3`` error)
retries the chart's whole step, which server-side apply makes idempotent;
any other failure (an HTTP status other than 200, a size or digest mismatch,
a kubectl error, a CRD that is not Established, a schema that differs) fails
at once.

Usage::

    python3 .github/scripts/apply_installer_crds.py \\
        --kubeconfig "${HOME}/.kube/config" kube-prometheus-stack

    python3 .github/scripts/apply_installer_crds.py \\
        --kubeconfig "${HOME}/.kube/config" aws-load-balancer-controller kuberay-operator

Exit codes::

    0  every chart's CRDs were applied, became Established and validated
    1  an apply, wait or validation failed (printed as a ``::error::`` line)
    2  usage error: a missing kubeconfig, a chart that is not in charts.yaml,
       or one the installer applies no CRDs for or runs without --skip-crds
"""

from __future__ import annotations

import argparse
import functools
import importlib.util
import logging
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from urllib3.exceptions import HTTPError as DownloadError

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HANDLER_PATH = _REPO_ROOT / "lambda" / "helm-installer" / "handler.py"

#: Seconds the validation of one chart's bundles may take, the deadline
#: ``_validate_crd_bundles`` caps each kubectl call to.
DEFAULT_VALIDATION_TIMEOUT_SECONDS = 300
#: Attempts per chart when a bundle download fails at the connection level.
DEFAULT_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 10.0

Sleeper = Callable[[float], None]


class UsageError(ValueError):
    """The command line names something the installer does not apply CRDs for."""


def load_installer(path: Path = _HANDLER_PATH) -> Any:
    """Import the helm installer's handler from its file.

    The same import as ``load_installer`` in ``validate_helm_charts.py``: the
    module-level definitions run, no AWS client is created, the handler's
    directory is on ``sys.path`` only for its one local import
    (``eks_bearer_token``), and the root-logger level it sets is restored.
    """
    spec = importlib.util.spec_from_file_location("_gco_helm_installer_crds", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    root = logging.getLogger()
    level = root.level
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
        root.setLevel(level)
    return module


def chart_config(installer: Any, chart_name: str) -> dict[str, Any]:
    """The chart's ``charts.yaml`` entry, once it is one the installer owns CRDs for."""
    config = installer.load_charts_config().get("charts", {}).get(chart_name)
    if not isinstance(config, dict):
        raise UsageError(f"{chart_name}: no such chart in lambda/helm-installer/charts.yaml")
    if chart_name not in installer.CHART_CRDS_DIRECTORY_BUNDLES or not installer._owns_pinned_crds(
        chart_name, config
    ):
        raise UsageError(f"{chart_name}: the helm installer applies no CRDs for this chart")
    if config.get("skip_crds") is not True:
        raise UsageError(
            f"{chart_name}: charts.yaml does not set skip_crds: true, so the installer's Helm "
            "step installs the chart's crds/ and a --skip-crds install would not match it"
        )
    return config


def pinned_bundles(installer: Any) -> dict[str, Any]:
    """Every pinned CRD bundle the handler defines (its ``PINNED_*_CRD_BUNDLES``), by name."""
    return {
        bundle.name: bundle
        for attribute, value in vars(installer).items()
        if attribute.startswith("PINNED_") and attribute.endswith("_CRD_BUNDLES")
        for bundle in value
    }


def apply_and_validate(
    installer: Any,
    chart_name: str,
    config: dict[str, Any],
    kubeconfig: str,
    timeout_seconds: float,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Run the installer's CRD step for one chart, then validate what it applied.

    Returns the bundles applied (in order) and the validation's evidence.
    """
    applied = installer._apply_chart_crds(chart_name, kubeconfig, config)
    if not applied:
        raise RuntimeError("the installer's CRD step applied nothing")
    by_name = pinned_bundles(installer)
    bundles = tuple(by_name[item["bundle"]] for item in applied)
    deadline = time.monotonic() + timeout_seconds
    validated = installer._validate_crd_bundles(bundles, kubeconfig, deadline)
    return list(bundles), validated


def _checks(bundle: Any) -> str:
    """What the release validation compared for ``bundle``."""
    checks = ["identities", "Established"]
    if bundle.version_annotation is not None:
        name, value = bundle.version_annotation
        checks.append(f"{name}={value}")
    if bundle.match_live_schema:
        checks.append("live versions and schemas")
    return ", ".join(checks)


def report(chart_name: str, bundles: list[Any], validated: list[dict[str, Any]]) -> list[str]:
    """Evidence lines for one chart: each bundle's live inventory and the checks it passed."""
    lines = [
        f"{chart_name}: applied {len(bundles)} pinned CRD bundle(s) server-side "
        f"(field manager gco-helm-installer), all Established, and validated them live:"
    ]
    for bundle, evidence in zip(bundles, validated, strict=True):
        lines.append(
            f"  {evidence['bundle']}: {evidence['object_count']} object(s), "
            f"{evidence['crd_count']} CRD(s), sha256 {evidence['sha256']}; "
            f"checked {_checks(bundle)}"
        )
    return lines


def _with_retries(
    step: Callable[[], tuple[list[Any], list[dict[str, Any]]]],
    chart_name: str,
    attempts: int,
    sleep: Sleeper,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Run ``step``, again after a connection-level download failure."""
    attempt = 1
    while True:
        try:
            return step()
        except DownloadError as exc:
            if attempt >= attempts:
                raise RuntimeError(
                    f"a CRD bundle download failed {attempts} time(s): {exc}"
                ) from exc
            delay = RETRY_DELAY_SECONDS * attempt
            print(
                f"::warning::{chart_name}: a CRD bundle download failed "
                f"(attempt {attempt}/{attempts}), retrying in {delay:g}s: {exc}",
                flush=True,
            )
            sleep(delay)
            attempt += 1


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value}")
    return number


def main(
    argv: Sequence[str] | None = None,
    *,
    loader: Callable[[], Any] = load_installer,
    sleep: Sleeper = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Apply and validate the CRDs the helm installer owns for each chart, "
            "with the installer's own code."
        )
    )
    parser.add_argument("charts", nargs="+", metavar="CHART", help="charts.yaml chart name")
    parser.add_argument(
        "--kubeconfig", required=True, help="kubeconfig of the cluster to apply the CRDs to"
    )
    parser.add_argument(
        "--timeout-seconds",
        type=_positive_int,
        default=DEFAULT_VALIDATION_TIMEOUT_SECONDS,
        help="deadline of each chart's validation (default: %(default)s)",
    )
    parser.add_argument(
        "--attempts",
        type=_positive_int,
        default=DEFAULT_ATTEMPTS,
        help="attempts per chart when a download fails to connect (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if not Path(args.kubeconfig).is_file():
        print(f"::error::kubeconfig {args.kubeconfig} does not exist", flush=True)
        return 2

    installer = loader()
    try:
        configs = {chart: chart_config(installer, chart) for chart in args.charts}
    except UsageError as exc:
        print(f"::error::{exc}", flush=True)
        return 2

    # The handler logs every kubectl call and its output at INFO; show them.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    for chart, config in configs.items():
        step = functools.partial(
            apply_and_validate, installer, chart, config, args.kubeconfig, args.timeout_seconds
        )
        try:
            bundles, validated = _with_retries(step, chart, args.attempts, sleep)
        except Exception as exc:
            # The handler's own message: which bundle, and what kubectl or the
            # comparison reported.
            print(f"::error::{chart}: installer CRD step failed: {exc}", flush=True)
            return 1
        print("\n".join(report(chart, bundles, validated)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
