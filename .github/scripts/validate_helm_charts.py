"""Validate every Helm chart (name, version) pinned in charts.yaml.

Confirms that each chart entry in ``lambda/helm-installer/charts.yaml`` is a
real, installable Helm chart at the pinned version — i.e. the
``(chart, version)`` combination is something Helm can actually pull and
render for a cluster, not a typo or a tag that never shipped. The
helm-installer Lambda trusts these pins blindly at deploy time, so a bad pin
today only surfaces as a failed ``helm upgrade --install`` mid-deploy; this
check moves that failure left into CI.

Two layers, matching what each CI stage can afford:

  Structural (offline, always): pure-Python checks on the parsed YAML — no
    network, no ``helm`` binary. Every entry needs a ``chart``, a SemVer-ish
    ``version`` and a ``repo_url``; an ``oci://`` ``repo_url`` must set
    ``use_oci: true`` (and vice-versa); a classic HTTP(S) repo needs a
    ``repo_name`` for ``helm repo add``. Catches the obvious mistakes before
    spending a network round-trip.

  Online (needs ``helm`` + network): for every chart, build the *same*
    reference the installer Lambda builds (see ``handler.install_chart``),
    then

      * ``helm show chart <ref> --version <ver>`` — proves Helm can pull the
        chart metadata at exactly the pinned version; and
      * ``helm template <ref> --version <ver> --values <configured>`` —
        proves the chart renders to Kubernetes manifests (installable) with
        the values ``charts.yaml`` ships.

    Two retry layers ride out intermittent registry failures instead of
    forcing a manual job rerun. Inner: every network-touching helm call
    (repo add/update, show chart, template) goes through ``_run_with_retry``
    — a fixed number of attempts with exponential backoff, first success
    wins. Outer: charts still failing after the first sweep get a bounded
    number of re-passes (default one more, ~30s later) behind a fresh
    ``helm repo add`` + index refresh, covering outages that outlast a
    single command's retry window. A genuinely bad pin fails every attempt
    of every pass and still surfaces.

By default *every* chart in the file is validated, including entries with
``enabled: false``: those are toggled on via ``cdk.json``, so their pinned
``(name, version)`` must be valid too.

Four lockstep contracts ride along (each with an offline half that always
runs and an online half): the AWS Load Balancer Controller chart against the
Gateway API CRD bundles the helm-installer pins, the Kubeflow Trainer chart
against the shipped ``torch-distributed`` runtime, the ``slinky-slurm``
slurmrestd image against ``SLURM_API_VERSION`` in ``gco/slurm_config.py``
(the online half runs ``slurmrestd -d list`` inside the pinned image, so it
needs a container runtime: ``docker`` by default, ``--container-runtime``
for podman/finch), and Volcano's pinned image tags against the Volcano
chart's release (the online half reads the chart's ``appVersion``). Online
only, the CRDs the helm-installer owns are checked against the pinned charts
(``validate_installer_crd_pins``): kube-prometheus-stack's Operator CRD files
and ``appVersion``, the Kubeflow Trainer chart's bundled JobSet CRD, the
``crds/`` files of the load balancer controller and KubeRay charts, and the
versions Kueue's CRDs serve against ``stored_version_migration``. Every chart
that would install a CRD from a ``crds/`` directory must leave it to the
installer (``validate_crds_directory_ownership``): ``skip_crds: true`` and
pins holding exactly those CRDs.

Usage::

    # Structural only (no helm needed):
    python3 .github/scripts/validate_helm_charts.py --mode offline

    # Full check (requires helm + docker on PATH, and network) — the CI gate:
    python3 .github/scripts/validate_helm_charts.py --mode online

    # Same, with another container runtime for the slurmrestd image (the
    # repo-wide GCO_CONTAINER_RUNTIME variable sets the default):
    python3 .github/scripts/validate_helm_charts.py --mode online --container-runtime finch

    # Auto: structural always, online when helm happens to be installed:
    python3 .github/scripts/validate_helm_charts.py

    # Point at a non-default charts.yaml (used by the test suite):
    python3 .github/scripts/validate_helm_charts.py --charts /path/to/charts.yaml

    # Emit one chart's pinned reference / shipped values (consumed by the
    # integration:kind:examples-smoke job so its `helm install` uses the
    # exact pins and values the installer Lambda would — no copies in CI):
    python3 .github/scripts/validate_helm_charts.py --emit-ref mlflow
    python3 .github/scripts/validate_helm_charts.py --emit-values mlflow

Exit codes::

    0  all validated charts are well-formed (and, when online, resolvable
       + renderable at their pinned versions)
    1  one or more charts failed validation
    2  unexpected I/O / argument error (charts.yaml missing or unparseable,
       or --mode online requested without a helm binary or container runtime)

The module is importable from the test suite — call ``validate_structure()``,
``build_refs()`` or ``validate_online()`` directly to exercise the logic
against fixtures.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import os
import re
import shutil
import subprocess  # used only to invoke the pinned `helm` binary with fixed argv
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

# charts.yaml lives next to the helm-installer Lambda handler. This script is
# .github/scripts/validate_helm_charts.py, so the repo root is two parents up.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CHARTS = _REPO_ROOT / "lambda" / "helm-installer" / "charts.yaml"

# Lenient SemVer-ish matcher for the pinned chart ``version``. Helm requires
# SemVer2 chart versions, so anything failing this is guaranteed to fail a real
# ``helm ... --version`` resolve too — we just catch it offline first. Accepts
# an optional leading "v" (cert-manager / aws-efa tag their charts that way)
# and an optional pre-release / build-metadata suffix.
_VERSION_RE = re.compile(r"^v?\d+(?:\.\d+){1,2}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


@dataclass(frozen=True)
class ChartRef:
    """Everything needed to resolve one ``charts.yaml`` entry with Helm."""

    name: str
    chart: str
    version: str
    repo_name: str
    repo_url: str
    use_oci: bool
    namespace: str
    enabled: bool
    values: dict[str, Any]

    def reference(self) -> str:
        """Build the Helm chart reference exactly like ``handler.install_chart``.

        OCI charts are addressed by their full ``oci://.../<chart>`` URL;
        classic HTTP(S) repos are addressed as ``<repo_name>/<chart>`` after
        the repo has been added with ``helm repo add``.
        """
        if self.use_oci:
            return f"{self.repo_url}/{self.chart}"
        return f"{self.repo_name}/{self.chart}"


def load_charts(path: Path) -> dict[str, Any]:
    """Parse ``charts.yaml`` and return the ``charts:`` mapping.

    Raises ``FileNotFoundError`` when the file is absent and ``ValueError``
    when the top-level ``charts:`` mapping is missing or malformed; ``main()``
    turns both into exit code 2.
    """
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    charts = data.get("charts")
    if not isinstance(charts, dict):
        raise ValueError("missing or malformed top-level 'charts:' mapping")
    return charts


def validate_structure(charts: dict[str, Any], *, enabled_only: bool = False) -> list[str]:
    """Return a list of structural problems (empty == all well-formed).

    These are the offline, pure-Python checks: enough to guarantee we can even
    build a Helm reference for each entry and that OCI/classic metadata is
    self-consistent. Every returned string names the offending chart so the
    failure is actionable from the CI log alone.
    """
    errors: list[str] = []
    if not charts:
        return ["charts.yaml contains no chart entries under 'charts:'"]

    for name, cfg in charts.items():
        if not isinstance(cfg, dict):
            errors.append(f"{name}: entry is not a mapping")
            continue
        if enabled_only and not cfg.get("enabled", False):
            continue

        chart = cfg.get("chart")
        version = cfg.get("version")
        repo_url = cfg.get("repo_url")
        repo_name = cfg.get("repo_name")
        use_oci = bool(cfg.get("use_oci", False))

        if not (isinstance(chart, str) and chart.strip()):
            errors.append(f"{name}: missing or empty 'chart'")

        if not (isinstance(version, str) and version.strip()):
            errors.append(f"{name}: missing or empty 'version'")
        elif not _VERSION_RE.fullmatch(version.strip()):
            errors.append(f"{name}: version {version!r} is not a valid SemVer chart version")

        if not (isinstance(repo_url, str) and repo_url.strip()):
            errors.append(f"{name}: missing or empty 'repo_url'")
        else:
            is_oci_url = repo_url.startswith("oci://")
            if is_oci_url and not use_oci:
                errors.append(f"{name}: repo_url is oci:// but use_oci is not set to true")
            if use_oci and not is_oci_url:
                errors.append(
                    f"{name}: use_oci is true but repo_url {repo_url!r} is not an oci:// URL"
                )
            if not use_oci and not is_oci_url:
                if not repo_url.startswith(("http://", "https://")):
                    errors.append(
                        f"{name}: classic repo_url {repo_url!r} must be http(s):// or oci://"
                    )
                if not (isinstance(repo_name, str) and repo_name.strip()):
                    errors.append(f"{name}: non-OCI chart needs a 'repo_name' for 'helm repo add'")

    return errors


def build_refs(charts: dict[str, Any], *, enabled_only: bool = False) -> list[ChartRef]:
    """Build a ``ChartRef`` for every entry well-formed enough to resolve.

    Entries too malformed to build a reference (no chart / version / repo_url,
    or a classic repo with no repo_name) are skipped here — ``validate_structure``
    already reports them, so there is no point trying to hit Helm for them.
    """
    refs: list[ChartRef] = []
    for name, cfg in charts.items():
        if not isinstance(cfg, dict):
            continue
        if enabled_only and not cfg.get("enabled", False):
            continue

        chart = cfg.get("chart")
        version = cfg.get("version")
        repo_url = cfg.get("repo_url")
        use_oci = bool(cfg.get("use_oci", False))
        repo_name = cfg.get("repo_name") or ""

        if not (isinstance(chart, str) and chart.strip()):
            continue
        if not (isinstance(version, str) and version.strip()):
            continue
        if not (isinstance(repo_url, str) and repo_url.strip()):
            continue
        if not use_oci and not str(repo_name).strip():
            continue

        values = cfg.get("values")
        refs.append(
            ChartRef(
                name=str(name),
                chart=chart.strip(),
                version=version.strip(),
                repo_name=str(repo_name).strip(),
                repo_url=repo_url.strip(),
                use_oci=use_oci,
                namespace=str(cfg.get("namespace", "default")),
                enabled=bool(cfg.get("enabled", False)),
                values=values if isinstance(values, dict) else {},
            )
        )
    return refs


def _run(cmd: list[str], env: dict[str, str], *, timeout: int = 120) -> tuple[int, str, str]:
    """Run a command with a fixed argv (never a shell), returning (rc, out, err).

    A subprocess timeout maps to ``(-1, "", "timeout: ...")`` so callers get a
    uniform failure contract instead of an exception — mirrors the same pattern
    in the helm-installer Lambda's ``run_helm``.
    """
    try:
        proc = (
            subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit - fixed argv, no shell=True
                cmd,
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout,
                check=False,
            )
        )
    except subprocess.TimeoutExpired as exc:
        return -1, "", f"timeout: command exceeded {exc.timeout}s"
    return proc.returncode, proc.stdout, proc.stderr


def _run_with_retry(
    cmd: list[str],
    env: dict[str, str],
    *,
    attempts: int = 4,
    base_delay: float = 2.0,
    max_delay: float = 20.0,
    timeout: int = 120,
    verbose: bool = False,
    description: str = "",
) -> tuple[int, str, str]:
    """Run a network-touching helm command up to ``attempts`` times; first success wins.

    The command is retried on any non-zero exit, regardless of why it failed:
    the first attempt that succeeds (rc 0) is returned immediately, and if none
    do, the last failure is returned. Between attempts we sleep an exponentially
    growing delay (``base_delay`` doubling each round, capped at ``max_delay``)
    to give a blipping registry a moment to recover.

    This is the guard against intermittent registry failures (timeouts, resets,
    5xx) that otherwise force a manual rerun of the ``integration:helm:charts-valid``
    job. A genuinely bad pin fails on every attempt and still surfaces, just a
    few seconds later.
    """
    result: tuple[int, str, str] = (1, "", "")
    for attempt in range(1, attempts + 1):
        result = _run(cmd, env, timeout=timeout)
        if result[0] == 0:
            return result
        if attempt < attempts:
            delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
            if verbose:
                label = description or " ".join(cmd)
                print(
                    f"  attempt {attempt}/{attempts} failed, retrying in "
                    f"{delay:.1f}s — {label}: {_tail(result[2], 200)}"
                )
            time.sleep(delay)
    return result


def _helm_env(helm_home: Path) -> dict[str, str]:
    """Return an environment that isolates Helm's cache/config/data in a temp dir.

    Keeps the check hermetic: it never reads or clobbers a developer's real
    ``helm repo`` list, and CI starts from a clean slate every run.
    """
    env = os.environ.copy()
    env["HELM_CACHE_HOME"] = str(helm_home / "cache")
    env["HELM_CONFIG_HOME"] = str(helm_home / "config")
    env["HELM_DATA_HOME"] = str(helm_home / "data")
    return env


def _tail(text: str, limit: int = 400) -> str:
    """Trim helm stderr to the last ``limit`` chars so reports stay readable."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "..." + text[-limit:]


def _chart_version_from_show(show_output: str) -> str | None:
    """Extract the ``version`` field from ``helm show chart`` YAML output."""
    try:
        meta = yaml.safe_load(show_output)
    except yaml.YAMLError:
        return None
    if isinstance(meta, dict):
        version = meta.get("version")
        if isinstance(version, str):
            return version
    return None


def _versions_match(resolved: str, requested: str) -> bool:
    """Compare versions ignoring a leading ``v`` on either side."""
    return resolved.lstrip("v") == requested.lstrip("v")


def _render_chart(
    ref: ChartRef,
    ref_str: str,
    helm_binary: str,
    env: dict[str, str],
    *,
    verbose: bool = False,
) -> str | None:
    """``helm template`` the chart with its shipped values; return an error or None.

    Rendering with the exact ``values`` block from ``charts.yaml`` proves the
    chart is installable *as GCO configures it*, not just with upstream
    defaults. No cluster is contacted, but templating a remote ``--version``
    ref still pulls the chart from its registry, so it goes through
    ``_run_with_retry`` to ride out the same transient blips as the resolve
    step.
    """
    args = [
        helm_binary,
        "template",
        ref.name,
        ref_str,
        "--version",
        ref.version,
        "--namespace",
        ref.namespace,
    ]

    values_path: str | None = None
    if ref.values:
        fd, values_path = tempfile.mkstemp(suffix=".yaml", prefix=f"{ref.name}-values-")
        try:
            # fdopen takes ownership of fd; the with-block closes it on any exit,
            # so a failing dump must NOT close it again (that raised EBADF and
            # masked the real error). Remove the half-written file instead.
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.safe_dump(ref.values, fh)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(values_path)
            raise
        args.extend(["--values", values_path])

    try:
        rc, _out, err = _run_with_retry(
            args,
            env,
            timeout=180,
            verbose=verbose,
            description=f"helm template {ref.name}",
        )
    finally:
        if values_path:
            with contextlib.suppress(OSError):
                os.remove(values_path)

    if rc != 0:
        return f"chart failed to render (helm template): {_tail(err)}"
    return None


def _sync_classic_repos(
    classic: dict[str, str],
    helm_binary: str,
    env: dict[str, str],
    *,
    verbose: bool = False,
) -> list[str]:
    """``helm repo add`` every classic repo and refresh the index once.

    Returns error strings for repos that could not be added. The index
    refresh is network-bound too — it goes through the same retry so a blip
    there doesn't cascade into spurious "cannot resolve" errors downstream.
    """
    errors: list[str] = []
    for repo_name, repo_url in classic.items():
        rc, _out, err = _run_with_retry(
            [helm_binary, "repo", "add", repo_name, repo_url, "--force-update"],
            env,
            verbose=verbose,
            description=f"helm repo add {repo_name}",
        )
        if rc != 0:
            errors.append(f"helm repo add {repo_name} ({repo_url}) failed: {_tail(err)}")
    if classic:
        _run_with_retry(
            [helm_binary, "repo", "update"],
            env,
            timeout=180,
            verbose=verbose,
            description="helm repo update",
        )
    return errors


def _validate_refs(
    refs: list[ChartRef],
    helm_binary: str,
    env: dict[str, str],
    *,
    skip_template: bool = False,
    verbose: bool = False,
) -> dict[str, list[str]]:
    """Resolve + render each chart; return ``{chart name: [errors]}`` for failures."""
    failures: dict[str, list[str]] = {}
    for ref in refs:
        ref_str = ref.reference()
        label = f"{ref.name} {ref.version} ({ref_str})"
        chart_errors: list[str] = []

        rc, out, err = _run_with_retry(
            [helm_binary, "show", "chart", ref_str, "--version", ref.version],
            env,
            verbose=verbose,
            description=f"helm show chart {ref.name}",
        )
        if rc != 0:
            chart_errors.append(
                f"{ref.name}: helm cannot resolve {ref_str} at version "
                f"{ref.version!r}: {_tail(err)}"
            )
            if verbose:
                print(f"FAIL  resolve  {label}")
            failures[ref.name] = chart_errors
            continue

        resolved = _chart_version_from_show(out)
        if resolved and not _versions_match(resolved, ref.version):
            chart_errors.append(
                f"{ref.name}: requested version {ref.version!r} but helm resolved {resolved!r}"
            )
        if verbose:
            print(f"ok    resolve  {label}")

        if not skip_template:
            render_error = _render_chart(ref, ref_str, helm_binary, env, verbose=verbose)
            if render_error:
                chart_errors.append(f"{ref.name}: {render_error}")
                if verbose:
                    print(f"FAIL  render   {label}")
            elif verbose:
                print(f"ok    render   {label}")

        if chart_errors:
            failures[ref.name] = chart_errors
    return failures


def validate_online(
    refs: list[ChartRef],
    *,
    helm_binary: str = "helm",
    skip_template: bool = False,
    verbose: bool = False,
    passes: int = 2,
    repass_delay: float = 30.0,
) -> list[str]:
    """Resolve (and, unless skipped, render) each chart at its pinned version.

    Returns a list of human-readable error strings (empty == every chart is
    resolvable and renderable). Runs against an isolated Helm home so it is
    safe to invoke on a developer machine.

    Retry model, outer layer: the per-command retry in ``_run_with_retry``
    rides out blips that clear within one command's ~40-second attempt
    window, but a registry outage lasting a few minutes fails several charts
    on every inner attempt and used to fail the job (observed live: a rerun
    of the unchanged job passed). So after the first sweep, the charts that
    failed get up to ``passes - 1`` additional sweeps, each preceded by a
    ``repass_delay`` pause and a fresh repo add + index refresh. Only
    failures that survive every pass are reported; a genuinely bad pin fails
    every pass and still surfaces.
    """
    errors: list[str] = []
    if not refs:
        return errors

    with tempfile.TemporaryDirectory(prefix="gco-helm-validate-") as tmp:
        env = _helm_env(Path(tmp))
        classic = {ref.repo_name: ref.repo_url for ref in refs if not ref.use_oci}

        repo_errors = _sync_classic_repos(classic, helm_binary, env, verbose=verbose)
        failures = _validate_refs(
            refs, helm_binary, env, skip_template=skip_template, verbose=verbose
        )

        for extra_pass in range(2, max(passes, 1) + 1):
            if not failures and not repo_errors:
                break
            if verbose:
                print(
                    f"re-pass {extra_pass}/{passes}: retrying "
                    f"{len(failures)} failed chart(s) in {repass_delay:.0f}s "
                    "(fresh repo index)"
                )
            time.sleep(repass_delay)
            repo_errors = _sync_classic_repos(classic, helm_binary, env, verbose=verbose)
            retry_refs = [ref for ref in refs if ref.name in failures]
            failures = _validate_refs(
                retry_refs, helm_binary, env, skip_template=skip_template, verbose=verbose
            )

        errors.extend(repo_errors)
        for ref in refs:
            errors.extend(failures.get(ref.name, []))

    return errors


# ---------------------------------------------------------------------------
# Gateway API / aws-load-balancer-controller lockstep
#
# The controller is built against an exact ``sigs.k8s.io/gateway-api`` release
# (declared in its go.mod) and its own gateway CRDs ship per controller tag.
# GCO pins three coupled artifacts in two different files:
#
#   * the aws-load-balancer-controller chart version (charts.yaml, this file's
#     usual input),
#   * the ``gateway-api-standard-vX.Y.Z`` CRD bundle, and
#   * the ``aws-lbc-gateway-vX.Y.Z`` CRD bundle
#     (both in lambda/helm-installer/handler.py PINNED_GATEWAY_CRD_BUNDLES).
#
# When the chart moved to 3.5.0 while the standard bundle stayed at v1.5.0,
# the controller silently stopped reconciling gateways — nothing failed until
# the live release validation deployed the pair. These checks encode the
# contract so the drift fails CI instead:
#
#   offline: the aws-lbc-gateway bundle version must equal the pinned chart
#     version (they ship from the same controller tag).
#   online: the controller tag's go.mod names its required gateway-api
#     release; the pinned standard bundle must be at least that (major.minor).
# ---------------------------------------------------------------------------

_HANDLER_PATH = _REPO_ROOT / "lambda" / "helm-installer" / "handler.py"
_LBC_CHART_KEY = "aws-load-balancer-controller"
_GATEWAY_API_BUNDLE_RE = re.compile(r'name="gateway-api-standard-v(\d+\.\d+\.\d+)"')
_LBC_BUNDLE_RE = re.compile(r'name="aws-lbc-gateway-v(\d+\.\d+\.\d+)"')
_GO_MOD_GATEWAY_API_RE = re.compile(r"^\s*sigs\.k8s\.io/gateway-api\s+v(\d+\.\d+\.\d+)", re.M)
_LBC_GO_MOD_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/kubernetes-sigs/"
    "aws-load-balancer-controller/v{version}/go.mod"
)
_GO_MOD_FETCH_ATTEMPTS = 3
_GO_MOD_FETCH_TIMEOUT_SECONDS = 15


def parse_pinned_gateway_bundles(handler_source: str) -> tuple[str | None, str | None]:
    """Return (gateway-api standard bundle version, aws-lbc bundle version)."""
    gateway_api = _GATEWAY_API_BUNDLE_RE.search(handler_source)
    lbc = _LBC_BUNDLE_RE.search(handler_source)
    return (
        gateway_api.group(1) if gateway_api else None,
        lbc.group(1) if lbc else None,
    )


def gateway_api_requirement_from_go_mod(go_mod_text: str) -> str | None:
    """Return the gateway-api release the controller's go.mod declares."""
    match = _GO_MOD_GATEWAY_API_RE.search(go_mod_text)
    return match.group(1) if match else None


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def fetch_lbc_go_mod(controller_version: str) -> str:
    """Fetch the controller tag's go.mod, retrying transient HTTP failures."""
    import urllib.error
    import urllib.request

    if not re.fullmatch(r"\d+\.\d+\.\d+", controller_version):
        raise RuntimeError(
            f"refusing go.mod fetch for non-semver controller version {controller_version!r}"
        )
    url = _LBC_GO_MOD_URL_TEMPLATE.format(version=controller_version)
    last_error: Exception | None = None
    for attempt in range(1, _GO_MOD_FETCH_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(  # nosec B310  # nosemgrep: dynamic-urllib-use-detected - fixed https://raw.githubusercontent.com template; the only variable is a strictly semver-validated version segment, so no scheme or host injection is possible
                url, timeout=_GO_MOD_FETCH_TIMEOUT_SECONDS
            ) as response:
                return str(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt < _GO_MOD_FETCH_ATTEMPTS:
                time.sleep(2**attempt)
    raise RuntimeError(f"could not fetch {url}: {last_error}")


def validate_gateway_lockstep(
    charts: dict[str, Any],
    *,
    handler_source: str | None = None,
    go_mod_fetcher: Any = None,
    online: bool = False,
    require_entry: bool = True,
) -> list[str]:
    """Check the chart / CRD-bundle lockstep contract; return error strings.

    Offline: the ``aws-lbc-gateway`` bundle version must equal the pinned
    chart version. Online (adds one HTTPS fetch): the pinned standard
    gateway-api bundle must satisfy the requirement in the controller tag's
    go.mod. With ``require_entry`` (the default, used for the repository's
    real charts.yaml) a missing chart entry or renamed handler constants are
    reported rather than skipped — this guard exists precisely for refactors
    that move them. ``main()`` disables ``require_entry`` for explicitly
    supplied ``--charts`` fixture files that legitimately omit the entry.
    """
    errors: list[str] = []
    entry = charts.get(_LBC_CHART_KEY)
    if not isinstance(entry, dict) or not entry.get("version"):
        if require_entry:
            return [f"gateway lockstep: no {_LBC_CHART_KEY!r} entry with a version in charts.yaml"]
        return []
    chart_version = str(entry["version"]).lstrip("v")

    if handler_source is None:
        try:
            handler_source = _HANDLER_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            return [f"gateway lockstep: cannot read {_HANDLER_PATH}: {exc}"]

    gateway_api_pin, lbc_pin = parse_pinned_gateway_bundles(handler_source)
    if gateway_api_pin is None or lbc_pin is None:
        return [
            "gateway lockstep: PINNED_GATEWAY_CRD_BUNDLES in "
            "lambda/helm-installer/handler.py no longer names a "
            "'gateway-api-standard-vX.Y.Z' and an 'aws-lbc-gateway-vX.Y.Z' "
            "bundle; update this check alongside any rename"
        ]

    if lbc_pin != chart_version:
        errors.append(
            f"gateway lockstep: aws-lbc-gateway CRD bundle v{lbc_pin} does not match "
            f"the pinned {_LBC_CHART_KEY} chart {chart_version} — the controller's "
            "gateway CRDs ship per controller tag; bump both together "
            "(charts.yaml + PINNED_GATEWAY_CRD_BUNDLES in lambda/helm-installer/handler.py)"
        )

    if not online:
        return errors

    fetcher = go_mod_fetcher or fetch_lbc_go_mod
    try:
        go_mod_text = fetcher(chart_version)
    except RuntimeError as exc:
        errors.append(f"gateway lockstep: {exc}")
        return errors

    required = gateway_api_requirement_from_go_mod(go_mod_text)
    if required is None:
        errors.append(
            f"gateway lockstep: go.mod for {_LBC_CHART_KEY} v{chart_version} does not "
            "declare sigs.k8s.io/gateway-api — upstream layout changed; update this check"
        )
        return errors

    if _version_tuple(gateway_api_pin)[:2] < _version_tuple(required)[:2]:
        errors.append(
            f"gateway lockstep: {_LBC_CHART_KEY} {chart_version} is built against "
            f"gateway-api v{required} (its go.mod), but the pinned standard CRD bundle "
            f"is v{gateway_api_pin}. Upgrading the controller without its Gateway API "
            "CRDs silently stops gateway reconciliation (caught live, 2026-08). Bump "
            "'gateway-api-standard' in lambda/helm-installer/handler.py to at least "
            f"v{required} in the same change"
        )
    return errors


# ---------------------------------------------------------------------------
# Kubeflow Trainer runtime / example / docs lockstep
#
# The kubeflow-trainer chart delivers its built-in ClusterTrainingRuntime
# blueprints through a post-install hook Job (an unpinned run-time network
# fetch), so GCO disables that hook and ships the ``torch-distributed``
# runtime itself — extracted verbatim from the pinned chart into
# ``post-helm-kubeflow-trainer-runtimes.yaml`` with three documented
# deviations (``automountServiceAccountToken: false``, NoNewPrivs on the
# ``node`` container and a ``kubernetes.io/arch: amd64`` node selector).
# Three more surfaces
# repeat the runtime's pinned trainer image so users see exactly what runs:
#
#   * the shipped runtime manifest (the source of truth in-repo),
#   * ``examples/kubeflow-trainjob.yaml`` ``spec.trainer.image`` (listed
#     explicitly so the image-trust gate validates it), and
#   * the ``docs/DISTRIBUTED_TRAINING.md`` TrainJob snippet.
#
# A chart version bump that skips re-extraction would silently run a stale
# runtime (or torchrun wiring) against a newer controller. These checks
# encode the contract so the drift fails CI instead:
#
#   offline: the shipped runtime manifest, the example and every
#     ``pytorch/pytorch`` image mentioned in the distributed-training doc
#     agree on one image.
#   online: rendering the *pinned* chart with its runtime delivery enabled
#     must reproduce the shipped runtime — image called out explicitly,
#     full spec compared after applying the documented deviations, and the
#     upstream ``trainer.kubeflow.org/*`` labels preserved (the
#     ``webhook-validation: disabled`` label is what keeps webhook warm-up
#     from flaking the apply).
# ---------------------------------------------------------------------------

_TRAINER_CHART_KEY = "kubeflow-trainer"
_TRAINER_RUNTIME_NAME = "torch-distributed"
_TRAINER_RUNTIME_MANIFEST = (
    _REPO_ROOT
    / "lambda"
    / "kubectl-applier-simple"
    / "manifests"
    / "post-helm-kubeflow-trainer-runtimes.yaml"
)
_TRAINJOB_EXAMPLE = _REPO_ROOT / "examples" / "kubeflow-trainjob.yaml"
_DISTRIBUTED_TRAINING_DOC = _REPO_ROOT / "docs" / "DISTRIBUTED_TRAINING.md"
# Only pytorch/pytorch mentions are lockstep-bound: the doc may legitimately
# show other registries' images, but a pytorch/pytorch tag that differs from
# the shipped runtime is exactly the stale-doc drift this check exists for.
_DOC_PYTORCH_IMAGE_RE = re.compile(r"image:\s*(pytorch/pytorch:\S+)")
# The runtime labels GCO must carry verbatim: framework selection and the
# upstream pre-validation marker that exempts the built-in runtime from
# webhook admission (losing it reintroduces webhook warm-up flakes).
_TRAINER_RUNTIME_LOCKSTEP_LABELS = (
    "trainer.kubeflow.org/framework",
    "trainer.kubeflow.org/webhook-validation",
)


def parse_shipped_torch_runtime(manifest_text: str) -> dict[str, Any] | None:
    """Return the one ``torch-distributed`` runtime in the shipped manifest.

    ``None`` when the manifest does not contain exactly one
    ``ClusterTrainingRuntime`` named ``torch-distributed`` — the caller turns
    that into an "update this check" error rather than guessing.
    """
    try:
        docs = [doc for doc in yaml.safe_load_all(manifest_text) if isinstance(doc, dict)]
    except yaml.YAMLError:
        return None
    runtimes = [
        doc
        for doc in docs
        if doc.get("kind") == "ClusterTrainingRuntime"
        and (doc.get("metadata") or {}).get("name") == _TRAINER_RUNTIME_NAME
    ]
    return runtimes[0] if len(runtimes) == 1 else None


def upstream_torch_runtime_from_render(render_text: str) -> dict[str, Any] | None:
    """Extract the ``torch-distributed`` runtime from a rendered chart.

    The chart ships its runtimes as multi-doc YAML inside the
    ``*runtimes-installer`` ConfigMap's ``runtimes.yaml`` key (the payload its
    hook Job would kubectl-apply); this digs the runtime out of that payload.
    """
    try:
        docs = [doc for doc in yaml.safe_load_all(render_text) if isinstance(doc, dict)]
    except yaml.YAMLError:
        return None
    for doc in docs:
        if doc.get("kind") != "ConfigMap":
            continue
        name = str((doc.get("metadata") or {}).get("name") or "")
        if not name.endswith("runtimes-installer"):
            continue
        payload = (doc.get("data") or {}).get("runtimes.yaml")
        if not isinstance(payload, str):
            continue
        try:
            runtimes = [item for item in yaml.safe_load_all(payload) if isinstance(item, dict)]
        except yaml.YAMLError:
            return None
        for runtime in runtimes:
            if (
                runtime.get("kind") == "ClusterTrainingRuntime"
                and (runtime.get("metadata") or {}).get("name") == _TRAINER_RUNTIME_NAME
            ):
                return runtime
    return None


def trainer_node_image(runtime: dict[str, Any]) -> str | None:
    """Return the trainer image of a runtime's ``node`` replicated Job."""
    template_spec = ((runtime.get("spec") or {}).get("template") or {}).get("spec") or {}
    jobs = template_spec.get("replicatedJobs")
    if not isinstance(jobs, list):
        return None
    for job in jobs:
        if not isinstance(job, dict) or job.get("name") != "node":
            continue
        pod_spec = (((job.get("template") or {}).get("spec") or {}).get("template") or {}).get(
            "spec"
        ) or {}
        containers = pod_spec.get("containers")
        if not isinstance(containers, list):
            return None
        for container in containers:
            if isinstance(container, dict) and container.get("name") == "node":
                image = container.get("image")
                return image if isinstance(image, str) else None
    return None


def example_trainer_image(example_text: str) -> str | None:
    """Return ``spec.trainer.image`` from the TrainJob example manifest."""
    try:
        docs = [doc for doc in yaml.safe_load_all(example_text) if isinstance(doc, dict)]
    except yaml.YAMLError:
        return None
    for doc in docs:
        if doc.get("kind") == "TrainJob":
            image = ((doc.get("spec") or {}).get("trainer") or {}).get("image")
            return image if isinstance(image, str) else None
    return None


def doc_pytorch_images(doc_text: str) -> list[str]:
    """Return every ``pytorch/pytorch`` image the doc's snippets mention."""
    return _DOC_PYTORCH_IMAGE_RE.findall(doc_text)


def _apply_documented_runtime_deviations(upstream_spec: dict[str, Any]) -> dict[str, Any]:
    """Return the upstream runtime spec with GCO's sanctioned deviations applied.

    Exactly three deviations from verbatim extraction are documented in the
    manifest header, all on the ``node`` pod template:

    - ``automountServiceAccountToken: false`` (the same security default
      both submission paths inject into user Jobs),
    - ``securityContext.allowPrivilegeEscalation: false`` on the ``node``
      container (NoNewPrivs; the platform's manifest policy already rejects
      an explicit ``true``), and
    - ``nodeSelector`` ``kubernetes.io/arch: amd64`` (the runtime's
      ``pytorch/pytorch`` image is published for linux/amd64 only, and GCO's
      CPU and GPU NodePools also launch arm64 nodes). Revisit it when an
      image bump brings an arm64 build.

    Anything else that differs from upstream is drift and must fail — a new
    deliberate deviation belongs here *and* in the manifest header, in the
    same change.
    """
    adjusted = copy.deepcopy(upstream_spec)
    jobs = ((adjusted.get("template") or {}).get("spec") or {}).get("replicatedJobs")
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict) or job.get("name") != "node":
            continue
        pod_spec = (((job.get("template") or {}).get("spec") or {}).get("template") or {}).get(
            "spec"
        )
        if not isinstance(pod_spec, dict):
            continue
        pod_spec["automountServiceAccountToken"] = False
        node_selector = pod_spec.setdefault("nodeSelector", {})
        if isinstance(node_selector, dict):
            node_selector["kubernetes.io/arch"] = "amd64"
        for container in pod_spec.get("containers") or []:
            if isinstance(container, dict) and container.get("name") == "node":
                security = container.setdefault("securityContext", {})
                if isinstance(security, dict):
                    security["allowPrivilegeEscalation"] = False
    return adjusted


def fetch_upstream_torch_runtime(
    entry: dict[str, Any], helm_binary: str = "helm"
) -> dict[str, Any]:
    """Render the pinned chart with runtime delivery enabled; return the runtime.

    Runs against an isolated Helm home (same hermetic setup as the resolve /
    render pass) and rides the shared retry ladder, so registry blips do not
    fail the job. Raises ``RuntimeError`` with an actionable message when the
    chart cannot be rendered or no longer ships the runtime where this check
    expects it.
    """
    refs = build_refs({_TRAINER_CHART_KEY: entry})
    if not refs:
        raise RuntimeError(
            f"cannot build a Helm reference from the {_TRAINER_CHART_KEY!r} charts.yaml entry"
        )
    ref = refs[0]
    with tempfile.TemporaryDirectory(prefix="gco-trainer-lockstep-") as tmp:
        env = _helm_env(Path(tmp))
        if not ref.use_oci:
            _sync_classic_repos({ref.repo_name: ref.repo_url}, helm_binary, env)
        rc, out, err = _run_with_retry(
            [
                helm_binary,
                "template",
                ref.name,
                ref.reference(),
                "--version",
                ref.version,
                "--namespace",
                ref.namespace,
                "--set",
                "runtimes.torchDistributed.enabled=true",
            ],
            env,
            timeout=180,
            description="helm template kubeflow-trainer (runtime delivery enabled)",
        )
    if rc != 0:
        raise RuntimeError(
            f"helm template {ref.reference()} at {ref.version!r} (with "
            f"runtimes.torchDistributed.enabled=true) failed: {_tail(err)}"
        )
    runtime = upstream_torch_runtime_from_render(out)
    if runtime is None:
        raise RuntimeError(
            f"chart {ref.version} no longer ships a 'runtimes-installer' ConfigMap "
            f"containing ClusterTrainingRuntime {_TRAINER_RUNTIME_NAME!r} — upstream "
            "runtime delivery changed; update this check alongside the re-extraction"
        )
    return runtime


def validate_trainer_runtime_lockstep(
    charts: dict[str, Any],
    *,
    manifest_text: str | None = None,
    example_text: str | None = None,
    doc_text: str | None = None,
    online: bool = False,
    runtime_fetcher: Any = None,
    helm_binary: str = "helm",
    require_entry: bool = True,
) -> list[str]:
    """Check the trainer runtime / example / docs lockstep; return error strings.

    Offline: the shipped runtime manifest, the TrainJob example and the
    distributed-training doc must agree on the trainer image. Online (adds
    one chart render): the shipped runtime must reproduce what the pinned
    chart ships — byte-identical spec after the documented deviations, with
    the trainer image compared explicitly for an actionable message. With
    ``require_entry`` (the default, used for the repository's real
    charts.yaml) a missing chart entry is reported rather than skipped;
    ``main()`` disables it for ``--charts`` fixture files.
    """
    errors: list[str] = []
    entry = charts.get(_TRAINER_CHART_KEY)
    if not isinstance(entry, dict) or not entry.get("version"):
        if require_entry:
            return [
                f"trainer runtime lockstep: no {_TRAINER_CHART_KEY!r} entry with a "
                "version in charts.yaml"
            ]
        return []

    if manifest_text is None:
        try:
            manifest_text = _TRAINER_RUNTIME_MANIFEST.read_text(encoding="utf-8")
        except OSError as exc:
            return [f"trainer runtime lockstep: cannot read {_TRAINER_RUNTIME_MANIFEST}: {exc}"]
    if example_text is None:
        try:
            example_text = _TRAINJOB_EXAMPLE.read_text(encoding="utf-8")
        except OSError as exc:
            return [f"trainer runtime lockstep: cannot read {_TRAINJOB_EXAMPLE}: {exc}"]
    if doc_text is None:
        try:
            doc_text = _DISTRIBUTED_TRAINING_DOC.read_text(encoding="utf-8")
        except OSError as exc:
            return [f"trainer runtime lockstep: cannot read {_DISTRIBUTED_TRAINING_DOC}: {exc}"]

    shipped = parse_shipped_torch_runtime(manifest_text)
    if shipped is None:
        return [
            "trainer runtime lockstep: post-helm-kubeflow-trainer-runtimes.yaml no "
            f"longer contains exactly one ClusterTrainingRuntime named "
            f"{_TRAINER_RUNTIME_NAME!r}; update this check alongside any restructure"
        ]
    shipped_image = trainer_node_image(shipped)
    if not shipped_image:
        return [
            "trainer runtime lockstep: the shipped torch-distributed runtime has no "
            "containers[name=node] image; update this check alongside any restructure"
        ]

    example_image = example_trainer_image(example_text)
    if example_image != shipped_image:
        errors.append(
            f"trainer runtime lockstep: examples/kubeflow-trainjob.yaml pins "
            f"spec.trainer.image {example_image!r} but the shipped torch-distributed "
            f"runtime pins {shipped_image!r} — the example deliberately lists the "
            "runtime's image so the image-trust gate validates exactly what runs; "
            "bump both together"
        )
    for doc_image in dict.fromkeys(doc_pytorch_images(doc_text)):
        if doc_image != shipped_image:
            errors.append(
                f"trainer runtime lockstep: docs/DISTRIBUTED_TRAINING.md shows "
                f"{doc_image!r} but the shipped torch-distributed runtime pins "
                f"{shipped_image!r} — update the doc snippet in the same change"
            )

    if not online:
        return errors

    fetcher = runtime_fetcher or fetch_upstream_torch_runtime
    try:
        upstream = fetcher(entry, helm_binary)
    except RuntimeError as exc:
        errors.append(f"trainer runtime lockstep: {exc}")
        return errors

    upstream_image = trainer_node_image(upstream)
    if upstream_image != shipped_image:
        errors.append(
            f"trainer runtime lockstep: chart {entry.get('version')} ships "
            f"torch-distributed with image {upstream_image!r} but "
            f"post-helm-kubeflow-trainer-runtimes.yaml pins {shipped_image!r} — "
            "re-extract the runtime from the pinned chart (helm template --set "
            "runtimes.torchDistributed.enabled=true) and bump the example + doc "
            "images in the same change"
        )
    expected_spec = _apply_documented_runtime_deviations(upstream.get("spec") or {})
    if expected_spec != (shipped.get("spec") or {}):
        errors.append(
            f"trainer runtime lockstep: the shipped torch-distributed runtime spec "
            f"differs from what chart {entry.get('version')} ships (beyond the "
            "documented deviations in _apply_documented_runtime_deviations) — the manifest "
            "header's contract is 'same bytes'; re-extract it from the pinned chart "
            "or record a new sanctioned deviation in both the manifest header and "
            "_apply_documented_runtime_deviations"
        )
    shipped_labels = (shipped.get("metadata") or {}).get("labels") or {}
    upstream_labels = (upstream.get("metadata") or {}).get("labels") or {}
    for label in _TRAINER_RUNTIME_LOCKSTEP_LABELS:
        if shipped_labels.get(label) != upstream_labels.get(label):
            errors.append(
                f"trainer runtime lockstep: label {label!r} is "
                f"{shipped_labels.get(label)!r} in the shipped runtime but "
                f"{upstream_labels.get(label)!r} upstream — these labels carry "
                "upstream semantics (framework selection / webhook pre-validation) "
                "and must be preserved verbatim"
            )
    return errors


# ---------------------------------------------------------------------------
# Slurm REST API version lockstep
#
# Every GCO surface that talks to slurmrestd addresses one OpenAPI plugin
# version (``/slurm/<version>/...``): the API client behind ``/api/v1/slurm``,
# the ``gco slurm`` CLI through it, ``examples/slurm-cluster-job.yaml`` and the
# live-validation probe (both call slurmrestd directly from inside the
# cluster) and the API doc's sample payload. The pin is
# ``SLURM_API_VERSION`` in ``gco/slurm_config.py``, beside the image tag it
# moves with.
#
# The version is a property of the Slurm release the ``slinky-slurm`` images
# are built from: each release ships its newest ``data_parser`` plugin plus
# the three before it and drops the oldest, so bumping the image tag in
# charts.yaml without re-checking the pin eventually leaves the API addressing
# a version the image no longer serves — every request 404s. Negotiating the
# version at runtime is deliberately not the fix: request and response bodies
# differ between plugin versions, so the client is written against exactly
# one. These checks encode the contract so the drift fails CI instead:
#
#   offline: every surface that repeats the pin names the same version as
#     ``gco/slurm_config.py``.
#   online: ``slurmrestd -d list`` inside the pinned slurmrestd image names
#     the plugin versions it ships; the pin must be one of them. Needs a
#     container runtime (``docker`` on the CI runner; ``--container-runtime``
#     for podman/finch). A newer served version is noted, not an error:
#     moving to it is a deliberate re-check of the body shapes.
# ---------------------------------------------------------------------------

_SLURM_CHART_KEY = "slinky-slurm"
_SLURM_CONFIG_MODULE = _REPO_ROOT / "gco" / "slurm_config.py"
# The files that repeat the pin outside gco/slurm_config.py. The route module
# is included for the comment that records which version's job_desc_msg shape
# the submission body was written against.
_SLURM_API_VERSION_SURFACES: tuple[Path, ...] = (
    _REPO_ROOT / "examples" / "slurm-cluster-job.yaml",
    _REPO_ROOT / "scripts" / "live_release_validation" / "manifests" / "slurm-smoke-job.yaml",
    _REPO_ROOT / "docs" / "API.md",
    _REPO_ROOT / "gco" / "services" / "api_routes" / "slurm.py",
)
_SLURM_API_VERSION_PIN_RE = re.compile(r'^SLURM_API_VERSION\s*=\s*"(v\d+\.\d+\.\d+)"', re.MULTILINE)
# slurmrestd plugin versions are v0.0.NN; any such token in a Slurm surface is
# a repeat of the pin (nothing else in those files is versioned that way).
_SLURM_API_VERSION_MENTION_RE = re.compile(r"\bv0\.0\.\d+\b")
# One line per plugin in the ``slurmrestd -d list`` output ("data_parser/v0.0.44").
_SLURMRESTD_PLUGIN_RE = re.compile(r"data_parser/(v\d+\.\d+\.\d+)")


def parse_slurm_api_version(config_source: str) -> str | None:
    """Return the ``SLURM_API_VERSION`` pin from ``gco/slurm_config.py`` source."""
    match = _SLURM_API_VERSION_PIN_RE.search(config_source)
    return match.group(1) if match else None


def slurm_api_version_mentions(text: str) -> list[tuple[int, str]]:
    """Return ``(line_number, version)`` for every slurmrestd version token in ``text``."""
    return [
        (number, match.group(0))
        for number, line in enumerate(text.splitlines(), start=1)
        for match in _SLURM_API_VERSION_MENTION_RE.finditer(line)
    ]


def parse_served_slurm_api_versions(listing: str) -> set[str]:
    """Return the data_parser plugin versions a ``slurmrestd -d list`` listing names."""
    return set(_SLURMRESTD_PLUGIN_RE.findall(listing))


def slurmrestd_image(entry: dict[str, Any]) -> str | None:
    """Return ``repository:tag`` of the slurmrestd image a ``slinky-slurm`` entry pins."""
    values = entry.get("values") or {}
    restapi = values.get("restapi") or {}
    image = (restapi.get("slurmrestd") or {}).get("image")
    if not isinstance(image, dict) or not image.get("repository") or not image.get("tag"):
        return None
    return f"{image['repository']}:{image['tag']}"


def _plugin_sort_key(version: str) -> tuple[int, ...]:
    return _version_tuple(version.lstrip("v"))


def _repo_relative(path: Path) -> str:
    """Display form of a surface path: repo-relative when under the repo root."""
    try:
        return str(path.relative_to(_REPO_ROOT))
    except ValueError:
        return str(path)


def fetch_served_slurm_api_versions(image: str, container_runtime: str = "docker") -> set[str]:
    """Run ``slurmrestd -d list`` inside the pinned image; return the versions it ships.

    The pull + run rides the shared retry ladder so a registry blip does not
    fail the job. The container gets no network (the listing is local to the
    binary). Raises ``RuntimeError`` with an actionable message when the image
    cannot run or no longer prints a plugin listing where this check expects
    it.
    """
    cmd = [
        container_runtime,
        "run",
        "--rm",
        "--network",
        "none",
        "--entrypoint",
        "slurmrestd",
        image,
        "-d",
        "list",
    ]
    rc, out, err = _run_with_retry(
        cmd,
        os.environ.copy(),
        timeout=600,
        description=f"{container_runtime} run {image} slurmrestd -d list",
    )
    if rc != 0:
        raise RuntimeError(
            f"{container_runtime} run {image} (slurmrestd -d list) failed: {_tail(err or out)}"
        )
    versions = parse_served_slurm_api_versions(out + "\n" + err)
    if not versions:
        raise RuntimeError(
            f"slurmrestd -d list in {image} printed no data_parser/vX.Y.Z plugin lines — "
            "upstream output changed; update this check alongside the new format"
        )
    return versions


def validate_slurm_api_version_lockstep(
    charts: dict[str, Any],
    *,
    config_source: str | None = None,
    surface_texts: dict[str, str] | None = None,
    online: bool = False,
    versions_fetcher: Any = None,
    container_runtime: str = "docker",
    require_entry: bool = True,
) -> list[str]:
    """Check the slurmrestd API version lockstep; return error strings.

    Offline: every surface that repeats ``SLURM_API_VERSION`` (the example
    job, the live-validation probe, the API doc and the route module's shape
    note) names the version pinned in ``gco/slurm_config.py``. Online (adds
    one image pull + run): the slurmrestd image pinned in charts.yaml must
    serve that version. With ``require_entry`` (the default, used for the
    repository's real charts.yaml) a missing chart entry is reported rather
    than skipped; ``main()`` disables it for ``--charts`` fixture files.
    ``surface_texts`` maps a display name to file text (tests); ``None``
    reads the repository files.
    """
    errors: list[str] = []
    entry = charts.get(_SLURM_CHART_KEY)
    if not isinstance(entry, dict) or not entry.get("version"):
        if require_entry:
            return [
                f"slurm api lockstep: no {_SLURM_CHART_KEY!r} entry with a version in charts.yaml"
            ]
        return []

    if config_source is None:
        try:
            config_source = _SLURM_CONFIG_MODULE.read_text(encoding="utf-8")
        except OSError as exc:
            return [f"slurm api lockstep: cannot read {_SLURM_CONFIG_MODULE}: {exc}"]
    pin = parse_slurm_api_version(config_source)
    if pin is None:
        return [
            'slurm api lockstep: gco/slurm_config.py no longer defines SLURM_API_VERSION = "vX.Y.Z"; '
            "update this check alongside any rename"
        ]

    if surface_texts is None:
        surface_texts = {}
        for path in _SLURM_API_VERSION_SURFACES:
            try:
                surface_texts[_repo_relative(path)] = path.read_text(encoding="utf-8")
            except OSError as exc:
                return [f"slurm api lockstep: cannot read {path}: {exc}"]
    for name, text in surface_texts.items():
        for line, version in slurm_api_version_mentions(text):
            if version != pin:
                errors.append(
                    f"slurm api lockstep: {name}:{line} names slurmrestd {version} but "
                    f"SLURM_API_VERSION in gco/slurm_config.py is {pin} — every surface "
                    "addresses one plugin version; update them in the same change"
                )

    if not online:
        return errors

    image = slurmrestd_image(entry)
    if image is None:
        errors.append(
            f"slurm api lockstep: charts.yaml {_SLURM_CHART_KEY}.values.restapi.slurmrestd.image "
            "no longer pins a repository and tag; update this check alongside any restructure"
        )
        return errors

    fetcher = versions_fetcher or fetch_served_slurm_api_versions
    try:
        served = fetcher(image, container_runtime)
    except RuntimeError as exc:
        errors.append(f"slurm api lockstep: {exc}")
        return errors

    served_list = ", ".join(sorted(served, key=_plugin_sort_key))
    if pin not in served:
        errors.append(
            f"slurm api lockstep: {image} serves data_parser plugin version(s) {served_list} "
            f"but SLURM_API_VERSION is {pin} — the GCO API would get 404 for every Slurm "
            "request. Bump SLURM_API_VERSION in gco/slurm_config.py (and the surfaces that "
            "repeat it) to a version the image ships, re-checking the request and response "
            "shapes gco/services/slurm_client.py and api_routes/slurm.py rely on"
        )
        return errors

    newer = [
        v
        for v in sorted(served, key=_plugin_sort_key)
        if _plugin_sort_key(v) > _plugin_sort_key(pin)
    ]
    if newer:
        print(
            f"note: {image} serves SLURM_API_VERSION {pin} and also newer plugin version(s) "
            f"{', '.join(newer)}; the newest stays supported longest across Slurm releases, "
            "moving to it is a deliberate re-check of the body shapes (not required now)."
        )
    return errors


# ---------------------------------------------------------------------------
# Volcano image / chart lockstep
#
# charts.yaml pins Volcano's image tag (``volcano.values.basic.image_tag_version``)
# instead of taking the chart's default, because ``gco images mirror`` copies
# exactly that tag into ECR. The chart's templates are written for its own
# release's components, though. Chart 1.16.0 registers the PodGroup validating
# webhook for UPDATE as well as CREATE, and the v1.15.2 webhook manager the
# pin still named answered every UPDATE with "unsupported operation UPDATE".
# The scheduler could then never move a PodGroup to Inqueue, so no Volcano Job
# got its pods. These checks hold the tags to the chart's release:
#
#   offline: every pinned tag (``image_tag_version`` and any non-empty
#     ``<component>_image_tag_version`` override, which the chart prefers) is
#     ``v<chart version>``.
#   online: the chart's ``appVersion`` (``helm show chart``) is the chart
#     version, the convention the offline half relies on.
# ---------------------------------------------------------------------------

_VOLCANO_CHART_KEY = "volcano"
_VOLCANO_TAG_KEY_RE = re.compile(r"(?:[a-z]+_)*image_tag_version")


def volcano_image_tags(entry: dict[str, Any]) -> dict[str, str]:
    """Return ``{values.basic key: tag}`` for every image tag a ``volcano`` entry pins.

    The chart uses a ``<component>_image_tag_version`` override only when it
    is a non-empty string, so empty overrides are left out.
    """
    basic = (entry.get("values") or {}).get("basic")
    if not isinstance(basic, dict):
        return {}
    return {
        str(key): str(value).strip()
        for key, value in basic.items()
        if _VOLCANO_TAG_KEY_RE.fullmatch(str(key)) and str(value or "").strip()
    }


def chart_app_version_from_show(show_output: str) -> str | None:
    """Extract the ``appVersion`` field from ``helm show chart`` YAML output."""
    try:
        meta = yaml.safe_load(show_output)
    except yaml.YAMLError:
        return None
    if isinstance(meta, dict):
        app_version = meta.get("appVersion")
        if isinstance(app_version, str) and app_version.strip():
            return app_version.strip()
    return None


def fetch_volcano_app_version(entry: dict[str, Any], helm_binary: str = "helm") -> str:
    """Return the pinned ``volcano`` chart's ``appVersion``, read with ``helm show chart``.

    Runs against an isolated Helm home and rides the shared retry ladder, like
    the trainer check. Raises ``RuntimeError`` with an actionable message when
    the chart cannot be resolved or declares no ``appVersion``.
    """
    refs = build_refs({_VOLCANO_CHART_KEY: entry})
    if not refs:
        raise RuntimeError(
            f"cannot build a Helm reference from the {_VOLCANO_CHART_KEY!r} charts.yaml entry"
        )
    ref = refs[0]
    with tempfile.TemporaryDirectory(prefix="gco-volcano-lockstep-") as tmp:
        env = _helm_env(Path(tmp))
        if not ref.use_oci:
            _sync_classic_repos({ref.repo_name: ref.repo_url}, helm_binary, env)
        rc, out, err = _run_with_retry(
            [helm_binary, "show", "chart", ref.reference(), "--version", ref.version],
            env,
            description=f"helm show chart {ref.name} (appVersion)",
        )
    if rc != 0:
        raise RuntimeError(
            f"helm show chart {ref.reference()} at {ref.version!r} failed: {_tail(err)}"
        )
    app_version = chart_app_version_from_show(out)
    if app_version is None:
        raise RuntimeError(
            f"chart {ref.version} declares no appVersion; update this check alongside "
            "whatever now names the images the chart was released with"
        )
    return app_version


def validate_volcano_image_lockstep(
    charts: dict[str, Any],
    *,
    online: bool = False,
    app_version_fetcher: Any = None,
    helm_binary: str = "helm",
    require_entry: bool = True,
) -> list[str]:
    """Check that Volcano's pinned image tags match its chart; return error strings.

    Offline: every image tag the ``volcano`` entry pins is ``v<chart version>``.
    Online (adds one ``helm show chart``): the chart's ``appVersion`` is its
    version, so the offline rule names the images the chart was released
    with. With ``require_entry`` (the default, used for the repository's real
    charts.yaml) a missing chart entry is reported rather than skipped;
    ``main()`` disables it for ``--charts`` fixture files.
    """
    entry = charts.get(_VOLCANO_CHART_KEY)
    if not isinstance(entry, dict) or not entry.get("version"):
        if require_entry:
            return [
                f"volcano image lockstep: no {_VOLCANO_CHART_KEY!r} entry with a version "
                "in charts.yaml"
            ]
        return []

    version = str(entry["version"]).strip().lstrip("v")
    tags = volcano_image_tags(entry)
    if not tags:
        return [
            "volcano image lockstep: charts.yaml volcano.values.basic pins no "
            "image_tag_version; gco images mirror reads it to know which tag to copy"
        ]
    expected = f"v{version}"
    errors = [
        f"volcano image lockstep: charts.yaml volcano.values.basic.{key} is {tag!r} but "
        f"the chart is {version}; pin {expected!r} in the same change. The chart's "
        "templates are written for its own release's components: chart 1.16.0's PodGroup "
        "webhook made a v1.15.2 webhook manager reject every PodGroup update"
        for key, tag in sorted(tags.items())
        if tag != expected
    ]
    if not online:
        return errors

    fetcher = app_version_fetcher or fetch_volcano_app_version
    try:
        app_version = fetcher(entry, helm_binary)
    except RuntimeError as exc:
        errors.append(f"volcano image lockstep: {exc}")
        return errors
    if app_version.lstrip("v") != version:
        errors.append(
            f"volcano image lockstep: chart {version} declares appVersion {app_version}, "
            f"so its images are not tagged v<chart version>; pin "
            f"'v{app_version.lstrip('v')}' and change this check to compare against appVersion"
        )
    return errors


# ---------------------------------------------------------------------------
# Installer-owned CRD pins
#
# The helm installer applies CRDs that Helm would leave stale, and migrates
# stored versions Helm would trip over, from pins in
# lambda/helm-installer/handler.py and charts.yaml:
#   * kube-prometheus-stack: PROMETHEUS_OPERATOR_CRDS_CHART_VERSION,
#     PROMETHEUS_OPERATOR_VERSION and PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES,
#     the Operator release's single-CRD files, which the chart copies into
#     charts/crds/crds/ with a one-line source comment;
#   * kubeflow-trainer: JOBSET_CRDS_CHART_VERSION, JOBSET_VERSION and
#     PINNED_JOBSET_CRD_BUNDLES, the CRD file of the bundled JobSet subchart;
#   * aws-load-balancer-controller and kuberay-operator:
#     LBC_CRDS_CHART_VERSION and KUBERAY_CRDS_CHART_VERSION, and their
#     CHART_CRDS_DIRECTORY_BUNDLES, the upstream copies of the charts' crds/
#     files at the chart's tag;
#   * kueue: stored_version_migration.served_versions, the versions every
#     kueue.x-k8s.io CRD of the chart serves.
# A chart bump that leaves one of them behind deploys the old CRDs under the
# new controller, or migrates against the wrong versions. Online only (the
# installer tests pin the version pairing offline): pull each pinned chart
# and compare its Chart.yaml and CRD files with the pins, downloading each
# pinned file through the installer's own size and SHA-256 verification.

_KPS_CHART_KEY = "kube-prometheus-stack"
_KUEUE_CHART_KEY = "kueue"
_KPS_CRD_DIR = Path("charts") / "crds" / "crds"
_JOBSET_SUBCHART_DIR = Path("charts") / "jobset"
#: Charts whose own crds/ files the installer pins as the upstream files at
#: the chart's tag, with the handler constant naming the chart version.
_CRDS_DIRECTORY_PIN_CHARTS = (
    (_LBC_CHART_KEY, "LBC_CRDS_CHART_VERSION"),
    ("kuberay-operator", "KUBERAY_CRDS_CHART_VERSION"),
)


def load_installer(path: Path = _HANDLER_PATH) -> Any:
    """Import the helm installer's handler for its pins and manifest helpers.

    The import runs module-level definitions only (constants, classes,
    functions): no AWS client, kubeconfig, Helm or kubectl call happens until
    a function runs, and this script runs none of the Lambda's entry points.
    The handler's directory is on ``sys.path`` only for its one local import
    (``eks_bearer_token``), and the root-logger level it sets is restored.
    """
    import importlib.util
    import logging

    spec = importlib.util.spec_from_file_location("_gco_helm_installer_pins", path)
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


def pull_chart(entry: dict[str, Any], chart_key: str, helm_binary: str, dest: Path) -> Path:
    """``helm pull --untar`` the pinned chart under ``dest``; return its directory."""
    refs = build_refs({chart_key: entry})
    if not refs:
        raise RuntimeError(
            f"cannot build a Helm reference from the {chart_key!r} charts.yaml entry"
        )
    ref = refs[0]
    env = _helm_env(dest / "helm-home")
    if not ref.use_oci:
        _sync_classic_repos({ref.repo_name: ref.repo_url}, helm_binary, env)
    untar_dir = dest / "chart"
    rc, _out, err = _run_with_retry(
        [
            helm_binary,
            "pull",
            ref.reference(),
            "--version",
            ref.version,
            "--untar",
            "--untardir",
            str(untar_dir),
        ],
        env,
        timeout=180,
        description=f"helm pull {ref.name}",
    )
    if rc != 0:
        raise RuntimeError(f"helm pull {ref.reference()} at {ref.version!r} failed: {_tail(err)}")
    chart_dir = untar_dir / ref.chart
    if not (chart_dir / "Chart.yaml").is_file():
        raise RuntimeError(f"helm pull {ref.reference()} left no {ref.chart}/Chart.yaml")
    return chart_dir


def render_chart(entry: dict[str, Any], chart_key: str, helm_binary: str, dest: Path) -> str:
    """Pull the pinned chart and ``helm template`` it with its charts.yaml values."""
    chart_dir = pull_chart(entry, chart_key, helm_binary, dest)
    return _template_pulled_chart(entry, chart_key, chart_dir, helm_binary, dest)


def _template_pulled_chart(
    entry: dict[str, Any],
    chart_key: str,
    chart_dir: Path,
    helm_binary: str,
    dest: Path,
    *extra_args: str,
) -> str:
    """``helm template`` a pulled chart with its charts.yaml values (no cluster)."""
    values_path = dest / "values.yaml"
    values = entry.get("values")
    values_path.write_text(yaml.safe_dump(values if isinstance(values, dict) else {}), "utf-8")
    rc, out, err = _run(
        [
            helm_binary,
            "template",
            chart_key,
            str(chart_dir),
            "--namespace",
            str(entry.get("namespace", "default")),
            "--values",
            str(values_path),
            *extra_args,
        ],
        _helm_env(dest / "helm-home"),
        timeout=180,
    )
    if rc != 0:
        raise RuntimeError(f"helm template of the pulled {chart_key} chart failed: {_tail(err)}")
    return out


def crds_directory_crds(
    entry: dict[str, Any], chart_key: str, helm_binary: str, dest: Path, load_documents: Any
) -> set[str]:
    """Names of the CRDs the chart installs from ``crds/`` directories with GCO's values.

    The CRDs ``helm template --include-crds`` renders, minus those plain
    ``helm template`` renders: Helm adds the ``crds/`` of the chart and of
    every subchart its values enable, the objects it installs only once.
    """
    chart_dir = pull_chart(entry, chart_key, helm_binary, dest)
    plain = _template_pulled_chart(entry, chart_key, chart_dir, helm_binary, dest)
    with_crds = _template_pulled_chart(
        entry, chart_key, chart_dir, helm_binary, dest, "--include-crds"
    )
    rendered = set(_crd_names(with_crds.encode("utf-8"), load_documents))
    return rendered - set(_crd_names(plain.encode("utf-8"), load_documents))


def fetch_pinned_bundle(installer: Any, bundle: Any) -> bytes:
    """Download one pinned bundle the way the installer image's build does.

    The download is retried with the build's bounded backoff (an HTTP status
    other than 200, or a connection, TLS or read error such as the reset
    raw.githubusercontent.com sometimes answers), and the bytes then pass the
    installer's size, SHA-256 and inventory checks, which are not retried.
    """
    body = installer._download_crd_bundle_with_retries(bundle)
    installer._verify_crd_bundle(bundle, body)
    return bytes(body)


def _chart_metadata(chart_dir: Path) -> dict[str, Any]:
    metadata = yaml.safe_load((chart_dir / "Chart.yaml").read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise RuntimeError(f"{chart_dir.name}/Chart.yaml is not a mapping")
    return metadata


def _yaml_files(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(directory.glob("*.yaml"))}


def _crd_names(data: bytes, load_documents: Any) -> list[str]:
    return [
        str((document.get("metadata") or {}).get("name", ""))
        for document in load_documents(data.decode("utf-8"))
        if isinstance(document, dict) and document.get("kind") == "CustomResourceDefinition"
    ]


def compare_chart_crds(
    label: str,
    chart_files: dict[str, bytes],
    pinned: list[tuple[str, str, bytes]],
    load_documents: Any,
    *,
    source_comment: bool = False,
) -> list[str]:
    """Compare a chart's CRD files with pinned ``(name, url, bytes)`` bundles.

    Files and bundles pair by CRD name, and each must hold exactly one CRD,
    so the two sets of CRDs must be the same. A paired file must be the
    pinned bytes; with ``source_comment`` it may instead be the single line
    ``# <bundle URL>`` followed by the pinned bytes, the line
    kube-prometheus-stack adds to every file it copies, and nothing else.
    """
    errors: list[str] = []
    in_chart: dict[str, tuple[str, bytes]] = {}
    for path, data in sorted(chart_files.items()):
        names = _crd_names(data, load_documents)
        if len(names) != 1:
            errors.append(f"{label}: chart file {path} holds {len(names)} CRDs, expected one")
            continue
        in_chart[names[0]] = (path, data)
    in_pins: dict[str, tuple[str, str, bytes]] = {}
    for bundle_name, url, body in pinned:
        names = _crd_names(body, load_documents)
        if len(names) != 1:
            errors.append(f"{label}: pinned bundle {bundle_name} holds {len(names)} CRDs")
            continue
        in_pins[names[0]] = (bundle_name, url, body)

    unpinned = sorted(set(in_chart) - set(in_pins))
    if unpinned:
        errors.append(
            f"{label}: the chart ships CRDs no pinned bundle covers: {', '.join(unpinned)}"
        )
    dropped = sorted(set(in_pins) - set(in_chart))
    if dropped:
        errors.append(
            f"{label}: pinned bundles cover CRDs the chart does not ship: {', '.join(dropped)}"
        )
    for crd in sorted(set(in_chart) & set(in_pins)):
        path, data = in_chart[crd]
        bundle_name, url, body = in_pins[crd]
        allowed = [body]
        if source_comment:
            allowed.append(f"# {url}\n".encode() + body)
        if data not in allowed:
            beyond = " beyond its one-line source comment" if source_comment else ""
            errors.append(
                f"{label}: chart file {path} ({crd}) differs from pinned bundle "
                f"{bundle_name}{beyond}; re-pin it in lambda/helm-installer/handler.py"
            )
    return errors


def served_versions_by_crd(
    render_text: str, api_group: str, load_documents: Any
) -> dict[str, list[str]]:
    """Return ``{CRD name: sorted served versions}`` for the group's rendered CRDs."""
    served: dict[str, list[str]] = {}
    for document in load_documents(render_text):
        if not isinstance(document, dict) or document.get("kind") != "CustomResourceDefinition":
            continue
        spec = document.get("spec") or {}
        if spec.get("group") != api_group:
            continue
        name = str((document.get("metadata") or {}).get("name", ""))
        served[name] = sorted(
            str(version.get("name"))
            for version in spec.get("versions") or []
            if isinstance(version, dict) and version.get("served")
        )
    return served


def _pin_entry(charts: dict[str, Any], key: str, label: str, require_entry: bool) -> Any:
    """Return the chart entry, or the error list to report when it is unusable."""
    entry = charts.get(key)
    if isinstance(entry, dict) and entry.get("version"):
        return entry
    if require_entry:
        return [f"{label}: no {key!r} entry with a version in charts.yaml"]
    return []


def _kube_prometheus_stack_pin_errors(
    entry: dict[str, Any], installer: Any, helm_binary: str, puller: Any, fetcher: Any
) -> list[str]:
    label = "kube-prometheus-stack CRD pins"
    errors: list[str] = []
    pinned_chart = installer.PROMETHEUS_OPERATOR_CRDS_CHART_VERSION
    if str(entry["version"]) != pinned_chart:
        errors.append(
            f"{label}: charts.yaml pins {entry['version']} but handler.py pins the CRDs of "
            f"chart {pinned_chart} (PROMETHEUS_OPERATOR_CRDS_CHART_VERSION); bump them together"
        )
    with tempfile.TemporaryDirectory(prefix="gco-crd-pins-") as tmp:
        try:
            chart_dir = puller(entry, _KPS_CHART_KEY, helm_binary, Path(tmp))
            app_version = str(_chart_metadata(chart_dir).get("appVersion", ""))
            chart_files = _yaml_files(chart_dir / _KPS_CRD_DIR)
            pinned = [
                (bundle.name, bundle.url, fetcher(installer, bundle))
                for bundle in installer.PINNED_PROMETHEUS_OPERATOR_CRD_BUNDLES
            ]
        except Exception as exc:
            return [*errors, f"{label}: {exc}"]
    operator = installer.PROMETHEUS_OPERATOR_VERSION
    if app_version.lstrip("v") != operator:
        errors.append(
            f"{label}: chart {entry['version']} ships Operator {app_version} (appVersion) but "
            f"PROMETHEUS_OPERATOR_VERSION is {operator}; re-pin the CRD bundles to its release"
        )
    errors.extend(
        compare_chart_crds(
            label, chart_files, pinned, installer._load_manifest_documents, source_comment=True
        )
    )
    return errors


def _trainer_jobset_pin_errors(
    entry: dict[str, Any], installer: Any, helm_binary: str, puller: Any, fetcher: Any
) -> list[str]:
    label = "kubeflow-trainer JobSet CRD pin"
    errors: list[str] = []
    pinned_chart = installer.JOBSET_CRDS_CHART_VERSION
    if str(entry["version"]) != pinned_chart:
        errors.append(
            f"{label}: charts.yaml pins {entry['version']} but handler.py pins the JobSet CRD "
            f"of chart {pinned_chart} (JOBSET_CRDS_CHART_VERSION); bump them together"
        )
    with tempfile.TemporaryDirectory(prefix="gco-crd-pins-") as tmp:
        try:
            chart_dir = puller(entry, _TRAINER_CHART_KEY, helm_binary, Path(tmp))
            subchart = chart_dir / _JOBSET_SUBCHART_DIR
            app_version = str(_chart_metadata(subchart).get("appVersion", ""))
            chart_files = _yaml_files(subchart / "crds")
            pinned = [
                (bundle.name, bundle.url, fetcher(installer, bundle))
                for bundle in installer.PINNED_JOBSET_CRD_BUNDLES
            ]
        except Exception as exc:
            return [*errors, f"{label}: {exc}"]
    if app_version.lstrip("v") != installer.JOBSET_VERSION:
        errors.append(
            f"{label}: chart {entry['version']} bundles JobSet {app_version} but JOBSET_VERSION "
            f"is {installer.JOBSET_VERSION}; re-pin PINNED_JOBSET_CRD_BUNDLES to its release"
        )
    errors.extend(
        compare_chart_crds(label, chart_files, pinned, installer._load_manifest_documents)
    )
    return errors


def _kueue_served_version_errors(
    entry: dict[str, Any], installer: Any, helm_binary: str, renderer: Any
) -> list[str]:
    label = "kueue stored-version migration"
    migration = entry.get("stored_version_migration")
    if not isinstance(migration, dict):
        return []
    api_group = str(migration.get("api_group", ""))
    expected = sorted({str(version) for version in migration.get("served_versions") or []})
    with tempfile.TemporaryDirectory(prefix="gco-crd-pins-") as tmp:
        try:
            rendered = renderer(entry, _KUEUE_CHART_KEY, helm_binary, Path(tmp))
            served = served_versions_by_crd(rendered, api_group, installer._load_manifest_documents)
        except Exception as exc:
            return [f"{label}: {exc}"]
    if not served:
        return [f"{label}: chart {entry['version']} renders no {api_group!r} CRDs"]
    mismatched = {
        name: versions for name, versions in sorted(served.items()) if versions != expected
    }
    if not mismatched:
        return []
    details = "; ".join(f"{name} serves {versions}" for name, versions in mismatched.items())
    return [
        f"{label}: charts.yaml stored_version_migration.served_versions is {expected}, but in "
        f"chart {entry['version']} {details}; set it to the versions every {api_group} CRD "
        "serves (the migration keeps objects only at those versions)"
    ]


def compare_crd_files(
    label: str, chart_files: dict[str, bytes], pinned: list[tuple[str, str, bytes]]
) -> list[str]:
    """Compare a chart's ``crds/`` files with pinned ``(name, url, bytes)`` bundles.

    Each pinned bundle is the upstream copy of one chart file and carries its
    file name as the last segment of its URL, so files and bundles pair by
    file name: every file must be pinned, every pin must still be a file of
    the chart, and each pair must be the same bytes.
    """
    errors: list[str] = []
    by_file = {url.rsplit("/", 1)[-1]: (name, body) for name, url, body in pinned}
    unpinned = sorted(set(chart_files) - set(by_file))
    if unpinned:
        errors.append(f"{label}: crds/ files no pinned bundle covers: {', '.join(unpinned)}")
    dropped = sorted(set(by_file) - set(chart_files))
    if dropped:
        errors.append(
            f"{label}: pinned bundles name files the chart's crds/ no longer has: "
            f"{', '.join(dropped)}"
        )
    for file_name in sorted(set(chart_files) & set(by_file)):
        bundle_name, body = by_file[file_name]
        if chart_files[file_name] != body:
            errors.append(
                f"{label}: chart file crds/{file_name} differs from pinned bundle "
                f"{bundle_name}; re-pin it in lambda/helm-installer/handler.py"
            )
    return errors


def _crds_directory_pin_errors(
    entry: dict[str, Any],
    chart_key: str,
    version_constant: str,
    installer: Any,
    helm_binary: str,
    puller: Any,
    fetcher: Any,
) -> list[str]:
    """Check one chart's ``crds/`` pins: the chart version, then the files' bytes."""
    label = f"{chart_key} crds/ pins"
    errors: list[str] = []
    pinned_chart = getattr(installer, version_constant)
    if str(entry["version"]) != pinned_chart:
        errors.append(
            f"{label}: charts.yaml pins {entry['version']} but handler.py pins the crds/ "
            f"files of chart {pinned_chart} ({version_constant}); bump them together"
        )
    with tempfile.TemporaryDirectory(prefix="gco-crd-pins-") as tmp:
        try:
            chart_dir = puller(entry, chart_key, helm_binary, Path(tmp))
            chart_files = _yaml_files(chart_dir / "crds")
            pinned = [
                (bundle.name, bundle.url, fetcher(installer, bundle))
                for bundle in installer.CHART_CRDS_DIRECTORY_BUNDLES[chart_key]
            ]
        except Exception as exc:
            return [*errors, f"{label}: {exc}"]
    errors.extend(compare_crd_files(label, chart_files, pinned))
    return errors


def validate_crds_directory_ownership(
    charts: dict[str, Any],
    *,
    online: bool = False,
    helm_binary: str = "helm",
    require_entry: bool = True,
    installer_loader: Any = None,
    crd_lister: Any = None,
    bundle_fetcher: Any = None,
) -> list[str]:
    """Fail for every chart that would install a CRD from a ``crds/`` directory unowned.

    Helm installs ``crds/`` on a first install and never upgrades it, so a
    chart that starts shipping one leaves every running cluster with its
    first CRDs. For each chart, the CRDs ``helm template --include-crds``
    adds with GCO's values must be none, or the chart must set ``skip_crds:
    true`` and the installer's ``CHART_CRDS_DIRECTORY_BUNDLES`` for it must
    hold exactly those CRDs. Online only, and only for the repository's
    charts.yaml (``require_entry``), whose charts the installer's pins belong
    to: one pull and two local renders per chart, and one download per pin.
    """
    if not (online and require_entry):
        return []
    label = "crds/ ownership"
    try:
        installer = (installer_loader or load_installer)()
    except Exception as exc:
        return [f"{label}: cannot import lambda/helm-installer/handler.py: {exc}"]
    lister = crd_lister or crds_directory_crds
    fetcher = bundle_fetcher or fetch_pinned_bundle
    owned = installer.CHART_CRDS_DIRECTORY_BUNDLES
    errors: list[str] = []
    for ref in build_refs(charts):
        entry = charts[ref.name]
        with tempfile.TemporaryDirectory(prefix="gco-crds-dir-") as tmp:
            try:
                added = lister(
                    entry, ref.name, helm_binary, Path(tmp), installer._load_manifest_documents
                )
                pinned = {
                    name
                    for bundle in owned.get(ref.name, ())
                    for name in _crd_names(
                        fetcher(installer, bundle), installer._load_manifest_documents
                    )
                }
            except Exception as exc:
                errors.append(f"{label}: {ref.name}: {exc}")
                continue
        if ref.name not in owned:
            if added:
                errors.append(
                    f"{label}: {ref.name} {ref.version} installs CRDs from a crds/ directory "
                    f"({', '.join(sorted(added))}), which Helm never upgrades; pin them in "
                    "lambda/helm-installer/handler.py (CHART_CRDS_DIRECTORY_BUNDLES and "
                    "_apply_chart_crds) and set skip_crds: true in charts.yaml"
                )
            continue
        if entry.get("skip_crds") is not True:
            errors.append(
                f"{label}: {ref.name}: the installer applies its crds/ CRDs but charts.yaml "
                "does not set skip_crds: true, so Helm also installs them on a first install"
            )
            continue
        missing = sorted(added - pinned)
        stale = sorted(pinned - added)
        if missing or stale:
            errors.append(
                f"{label}: {ref.name} {ref.version} installs {', '.join(missing) or 'no other'} "
                f"CRDs from crds/ beyond the installer's pins, and the pins hold "
                f"{', '.join(stale) or 'no other'} CRDs the chart's crds/ does not; make "
                "CHART_CRDS_DIRECTORY_BUNDLES hold exactly the chart's crds/ CRDs"
            )
    return errors


def validate_installer_crd_pins(
    charts: dict[str, Any],
    *,
    online: bool = False,
    helm_binary: str = "helm",
    require_entry: bool = True,
    installer_loader: Any = None,
    chart_puller: Any = None,
    chart_renderer: Any = None,
    bundle_fetcher: Any = None,
) -> list[str]:
    """Check the installer's CRD pins against the pinned charts; return error strings.

    Online only: one ``helm pull`` each for kube-prometheus-stack,
    kubeflow-trainer, aws-load-balancer-controller and kuberay-operator, a
    pull and local ``helm template`` for Kueue, and one download per pinned
    bundle. With ``require_entry`` (the repository's real charts.yaml) a
    missing chart entry is reported; ``main()`` disables it for ``--charts``
    fixture files.
    """
    if not online:
        return []
    entries = {
        key: _pin_entry(charts, key, label, require_entry)
        for key, label in (
            (_KPS_CHART_KEY, "kube-prometheus-stack CRD pins"),
            (_TRAINER_CHART_KEY, "kubeflow-trainer JobSet CRD pin"),
            (_KUEUE_CHART_KEY, "kueue stored-version migration"),
            *((key, f"{key} crds/ pins") for key, _constant in _CRDS_DIRECTORY_PIN_CHARTS),
        )
    }
    errors = [error for value in entries.values() if isinstance(value, list) for error in value]
    present = {key: value for key, value in entries.items() if isinstance(value, dict)}
    if not present:
        return errors
    try:
        installer = (installer_loader or load_installer)()
    except Exception as exc:
        return [
            *errors,
            f"installer CRD pins: cannot import lambda/helm-installer/handler.py: {exc}",
        ]
    puller = chart_puller or pull_chart
    fetcher = bundle_fetcher or fetch_pinned_bundle
    if _KPS_CHART_KEY in present:
        errors.extend(
            _kube_prometheus_stack_pin_errors(
                present[_KPS_CHART_KEY], installer, helm_binary, puller, fetcher
            )
        )
    if _TRAINER_CHART_KEY in present:
        errors.extend(
            _trainer_jobset_pin_errors(
                present[_TRAINER_CHART_KEY], installer, helm_binary, puller, fetcher
            )
        )
    if _KUEUE_CHART_KEY in present:
        errors.extend(
            _kueue_served_version_errors(
                present[_KUEUE_CHART_KEY], installer, helm_binary, chart_renderer or render_chart
            )
        )
    for key, version_constant in _CRDS_DIRECTORY_PIN_CHARTS:
        if key in present:
            errors.extend(
                _crds_directory_pin_errors(
                    present[key], key, version_constant, installer, helm_binary, puller, fetcher
                )
            )
    return errors


def emit_chart_ref(charts: dict[str, Any], chart_name: str) -> tuple[str, str]:
    """Return ``(text, error)`` for --emit-ref.

    The emitted line is "<helm-ref> <version> <namespace> <repo_url>",
    space-separated so shell callers can consume it with a plain
    ``read -r ref version namespace repo_url``. The reference is built by the
    same ``ChartRef.reference()`` the online validator uses, which mirrors
    ``handler.install_chart`` — the CI job installs exactly what the
    installer Lambda would. ``repo_url`` rides along for classic (non-OCI)
    charts, whose reference is ``<repo_name>/<chart>`` and only resolves
    after ``helm repo add <repo_name> <repo_url>`` (or via
    ``helm pull <chart> --repo <repo_url>``); for OCI charts it is the
    ``oci://`` base already embedded in the reference.
    """
    refs = {ref.name: ref for ref in build_refs(charts)}
    ref = refs.get(chart_name)
    if ref is None:
        known = ", ".join(sorted(refs)) or "(none)"
        return "", f"chart {chart_name!r} not found in charts.yaml (known: {known})"
    return f"{ref.reference()} {ref.version} {ref.namespace} {ref.repo_url}", ""


def emit_chart_values(charts: dict[str, Any], chart_name: str) -> tuple[str, str]:
    """Return ``(yaml_text, error)`` for --emit-values.

    Fails when the values still carry a ``{{TOKEN}}`` deployment placeholder:
    charts.yaml values are the deploy-time *fallback* and must be
    standalone-installable (the regional stack only ever layers additional
    overrides on top). A token here would mean the fallback contract broke —
    better to fail the emit than install a chart with a literal ``{{...}}``.
    """
    refs = {ref.name: ref for ref in build_refs(charts)}
    ref = refs.get(chart_name)
    if ref is None:
        known = ", ".join(sorted(refs)) or "(none)"
        return "", f"chart {chart_name!r} not found in charts.yaml (known: {known})"
    text = yaml.safe_dump(ref.values, default_flow_style=False, sort_keys=False)
    if "{{" in text:
        tokens = sorted(set(re.findall(r"\{\{[A-Z0-9_]+\}\}", text)))
        return "", (
            f"{chart_name}: values contain deployment tokens {tokens} — "
            "charts.yaml values must be standalone-installable fallbacks"
        )
    return text, ""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--charts",
        type=Path,
        default=_DEFAULT_CHARTS,
        help="Path to charts.yaml (defaults to lambda/helm-installer/charts.yaml).",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "offline", "online"),
        default="auto",
        help=(
            "auto (default): structural checks always, online checks when helm "
            "is on PATH. offline: structural only. online: require helm and run "
            "the resolve/render checks (fail if helm is missing)."
        ),
    )
    parser.add_argument(
        "--skip-template",
        action="store_true",
        help="Online mode only: resolve each chart but skip the helm template render.",
    )
    parser.add_argument(
        "--enabled-only",
        action="store_true",
        help="Validate only charts with enabled: true (default: validate every entry).",
    )
    parser.add_argument(
        "--helm-binary",
        default="helm",
        help="Helm executable to use (default: 'helm' on PATH).",
    )
    parser.add_argument(
        "--container-runtime",
        default=os.environ.get("GCO_CONTAINER_RUNTIME", "docker"),
        help=(
            "Container CLI used by the online slurmrestd API-version check to run the "
            "pinned slurmrestd image (default: $GCO_CONTAINER_RUNTIME or 'docker'; podman "
            "and finch work too). Required by --mode online; auto mode skips that one check "
            "when it is missing."
        ),
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Print a per-chart resolve/render line during the online pass.",
    )
    emit = parser.add_mutually_exclusive_group()
    emit.add_argument(
        "--emit-ref",
        metavar="CHART",
        help=(
            "Print '<helm-ref> <version> <namespace>' for one charts.yaml entry "
            "and exit (query mode for CI jobs that helm-install the pinned chart)."
        ),
    )
    emit.add_argument(
        "--emit-values",
        metavar="CHART",
        help=(
            "Print the shipped values block for one charts.yaml entry as YAML "
            "and exit; fails if the values carry {{TOKEN}} placeholders."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    try:
        charts = load_charts(args.charts)
    except FileNotFoundError:
        print(f"ERROR: charts file not found: {args.charts}", file=sys.stderr)
        return 2
    except (yaml.YAMLError, ValueError) as exc:
        print(f"ERROR: could not parse {args.charts}: {exc}", file=sys.stderr)
        return 2

    if args.emit_ref or args.emit_values:
        emitter = emit_chart_ref if args.emit_ref else emit_chart_values
        text, error = emitter(charts, args.emit_ref or args.emit_values)
        if error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 2
        print(text, end="" if text.endswith("\n") else "\n")
        return 0

    errors = validate_structure(charts, enabled_only=args.enabled_only)

    helm_available = shutil.which(args.helm_binary) is not None
    run_online = False
    if args.mode == "online":
        if not helm_available:
            print(
                f"ERROR: --mode online requires the '{args.helm_binary}' binary on PATH.",
                file=sys.stderr,
            )
            return 2
        run_online = True
    elif args.mode == "auto":
        run_online = helm_available
        if not helm_available:
            print(
                "note: 'helm' not found on PATH; running structural checks only. "
                "Pass --mode online in CI to require the resolve/render checks."
            )

    # The slurmrestd API-version check runs the pinned image, so its online
    # half additionally needs a container runtime: required alongside helm in
    # --mode online, skipped with a note in auto mode.
    run_slurm_online = run_online
    if run_online and shutil.which(args.container_runtime) is None:
        if args.mode == "online":
            print(
                f"ERROR: --mode online requires the '{args.container_runtime}' binary on PATH "
                "(the slurmrestd API-version check runs the pinned slurmrestd image; pass "
                "--container-runtime podman|finch for another runtime).",
                file=sys.stderr,
            )
            return 2
        run_slurm_online = False
        print(
            f"note: '{args.container_runtime}' not found on PATH; skipping the online "
            "slurmrestd API-version check. Pass --mode online in CI to require it "
            "(--container-runtime selects podman/finch)."
        )

    # Fixture chart files passed via --charts may legitimately omit the
    # controller / trainer / Slurm / Volcano entries; the repository's real
    # charts.yaml may not.
    is_default_charts = args.charts.resolve() == _DEFAULT_CHARTS.resolve()
    errors.extend(
        validate_gateway_lockstep(
            charts,
            online=run_online,
            require_entry=is_default_charts,
        )
    )
    errors.extend(
        validate_trainer_runtime_lockstep(
            charts,
            online=run_online,
            helm_binary=args.helm_binary,
            require_entry=is_default_charts,
        )
    )
    errors.extend(
        validate_slurm_api_version_lockstep(
            charts,
            online=run_slurm_online,
            container_runtime=args.container_runtime,
            require_entry=is_default_charts,
        )
    )
    errors.extend(
        validate_volcano_image_lockstep(
            charts,
            online=run_online,
            helm_binary=args.helm_binary,
            require_entry=is_default_charts,
        )
    )
    errors.extend(
        validate_installer_crd_pins(
            charts,
            online=run_online,
            helm_binary=args.helm_binary,
            require_entry=is_default_charts,
        )
    )
    errors.extend(
        validate_crds_directory_ownership(
            charts,
            online=run_online,
            helm_binary=args.helm_binary,
            require_entry=is_default_charts,
        )
    )

    refs = build_refs(charts, enabled_only=args.enabled_only)
    if run_online:
        errors.extend(
            validate_online(
                refs,
                helm_binary=args.helm_binary,
                skip_template=args.skip_template,
                verbose=args.verbose,
            )
        )

    if errors:
        print()
        print(f"ERROR: {len(errors)} Helm chart validation problem(s) found:")
        for err in errors:
            print(f"  - {err}")
        print()
        print(
            "Fix the pinned chart name/version in lambda/helm-installer/charts.yaml "
            "so every entry is a real, installable Helm chart."
        )
        return 1

    scope = "enabled" if args.enabled_only else "all"
    if run_online:
        rendered = "" if args.skip_template else " + rendered"
        print(
            f"OK: {len(refs)} Helm chart(s) ({scope}) are well-formed and "
            f"resolvable{rendered} at their pinned versions."
        )
    else:
        print(f"OK: {len(refs)} Helm chart(s) ({scope}) are structurally valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
