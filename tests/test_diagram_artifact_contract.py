"""The committed diagram catalogues and `python diagrams/generate.py --check`:
every code flowchart current against the digest of the code it draws (recorded
in `provenance.json` and embedded in each chart's HTML and PNG, never resolved
through Git, and with no commit or time recorded anywhere), exact artifact,
README index, chart-directory README and source-marker symmetry, the required
high-value flow subset,
Pillow verification and nonzero dimensions for every PNG, the fixed
six-stack/two-aggregate infrastructure catalogue, the reference figures drawn
from the manifests, and, over synthetic
catalogues, one precise diagnostic per broken invariant followed by the one
regeneration command. Edits outside a charted function, such as a comment, a
reformat or another function, keep the contract green. Also drives the CLI:
`--check` touches nothing and needs no CDK, site packages or environment
variables, and generation runs the code, infrastructure, API and reference
generators and then re-checks.
"""

from __future__ import annotations

import functools
import io
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image

import diagrams.generate as diagrams_generate
from diagrams.api_specs import generate as api_specs
from diagrams.code_diagrams._provenance import (
    RENDERER_VERSION,
    Manifest,
    chart_key,
    current_digests,
    embed_png_digest,
    html_digest_meta,
    manifest_path,
    write_manifest,
)
from diagrams.code_diagrams._readme import (
    GENERATED_NOTICE,
    render_directory_readmes,
    render_readme,
)
from diagrams.code_diagrams._renderer import artifact_paths
from diagrams.code_diagrams._source_marker import (
    MARKER_BEGIN,
    MARKER_END,
    SENTINEL,
    existing_marker_block,
    marker_block_lines,
)
from diagrams.code_diagrams._targets import TARGETS, Target
from diagrams.generate import (
    _marker_issues,
    _shared_source_copy_issues,
    check_diagram_contract,
)
from diagrams.infra_diagrams._catalog import INFRA_DIAGRAM_NAMES
from diagrams.reference_diagrams import generate as reference_diagrams
from diagrams.reference_diagrams._inventory import MANIFESTS
from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS

ROOT = Path(__file__).resolve().parents[1]
REGENERATE = "regenerate with `python diagrams/generate.py --code-only`"

_REQUIRED_HIGH_VALUE_TARGETS = {
    ("lambda/capacity-poller/handler.py", "lambda_handler"),
    ("lambda/helm-orchestrator/handler.py", "on_event"),
    ("lambda/traffic-dial-controller/handler.py", "lambda_handler"),
    ("gco/services/spot_price_gate.py", "SpotPriceGate.evaluate"),
    ("cli/commands/autopilot_cmd.py", "_plan"),
    ("gco_mcp/mission/swarm_runner.py", "SwarmRunner.run_to_completion"),
    (
        "gco/services/request_size_middleware.py",
        "RequestSizeLimitMiddleware.__call__",
    ),
    ("gco/services/webhook_dispatcher.py", "WebhookDispatcher._deliver_webhook"),
    ("gco/services/mooncake_pd_proxy.py", "_dispatch"),
    ("gco/services/health_monitor.py", "HealthMonitor.get_health_status"),
    (
        "gco/services/inference_monitor.py",
        "InferenceMonitor._reconcile_endpoint_authorized",
    ),
    ("cli/upgrade.py", "run_stack_cycle"),
    ("cli/stacks/change_sets.py", "ChangeSetMixin._execute_prepared_change_set"),
    ("lambda/proxy-shared/proxy_utils.py", "forward_request"),
    ("gco_mcp/local_data.py", "resolve_local_path"),
    (
        "scripts/live_release_validation/ownership/stacks.py",
        "_adopt_run_tagged_stacks",
    ),
    ("scripts/upgrade_validation/actions.py", "action_upgrade"),
}


# ---------------------------------------------------------------------------
# The committed repository
# ---------------------------------------------------------------------------


def test_committed_diagram_catalogues_are_structurally_current() -> None:
    """Every chart current; targets, artifacts, index and markers agree.

    Every issue string names the offending file and the last one the command
    that fixes it, so a CI reader never has to open the generator.
    """
    issues = check_diagram_contract(ROOT)
    assert not issues, "committed diagram catalogue is stale:\n  - " + "\n  - ".join(issues)


def test_code_only_check_has_no_cdk_or_site_package_dependency() -> None:
    result = subprocess.run(
        [sys.executable, "-S", "diagrams/generate.py", "--check", "--code-only"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "Diagram artifact contract is current"


def test_the_committed_catalogue_records_no_commit_or_time() -> None:
    """Content-keyed provenance only: a stamp would need a second commit again."""
    stamp = re.compile(
        r"Generated at \(UTC\)|Generated from Git commit|gco-generated-at|gco-source-commit"
    )
    sha = re.compile(r"\b[0-9a-f]{40}\b")
    output_dir = ROOT / "diagrams" / "code_diagrams"
    offenders: list[str] = []
    for source in diagrams_generate.marker_allowed_sources(TARGETS):
        block = existing_marker_block((ROOT / source).read_text(encoding="utf-8"))
        assert block is not None, source
        if any(stamp.search(line) or sha.search(line) for line in block):
            offenders.append(source)
    for document in (*sorted(output_dir.rglob("README.md")), manifest_path(ROOT)):
        text = document.read_text(encoding="utf-8")
        if stamp.search(text) or sha.search(text):
            offenders.append(document.relative_to(ROOT).as_posix())
    offenders.extend(
        html.relative_to(ROOT).as_posix()
        for html in sorted(output_dir.rglob("*.html"))
        if stamp.search(html.read_text(encoding="utf-8"))
    )
    assert not offenders, f"generation stamps are back in: {offenders}"


def test_required_high_value_code_flows_remain_catalogued() -> None:
    catalog = {(target.source, target.function) for target in TARGETS}
    assert catalog >= _REQUIRED_HIGH_VALUE_TARGETS


def test_committed_pngs_are_valid_with_nonzero_dimensions() -> None:
    """Pillow must parse and verify every committed generated PNG."""
    paths = sorted((ROOT / "diagrams" / "code_diagrams").rglob("*.png"))
    paths += sorted((ROOT / "diagrams" / "infra_diagrams").glob("*.png"))
    assert len(paths) == len(TARGETS) + len(INFRA_DIAGRAM_NAMES)

    # Whole-architecture views are intentionally large. Disable Pillow's
    # generic web-upload bomb heuristic for these trusted local artifacts;
    # verify() streams and CRC-checks PNG chunks without allocating a full
    # multi-hundred-megapixel pixel buffer.
    previous_limit = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = None
    try:
        for path in paths:
            assert path.stat().st_size > 0, path
            with Image.open(path) as image:
                assert image.format == "PNG", path
                assert image.width > 0 and image.height > 0, path
                image.verify()
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit


def test_infrastructure_catalog_has_six_stack_and_two_aggregate_views() -> None:
    assert INFRA_DIAGRAM_NAMES == (
        "global-stack",
        "api-gateway-stack",
        "regional-stack",
        "regional-api-stack",
        "monitoring-stack",
        "analytics-stack",
        "full-architecture",
        "full-architecture-detailed",
    )


# ---------------------------------------------------------------------------
# Synthetic catalogues: one broken invariant per test
# ---------------------------------------------------------------------------

_BODY = (
    '"""Example."""\n\n{marker}\n\n\ndef f(flag):\n    if flag:\n        return 1\n    return 2\n'
)


def _tiny_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _write_catalogue(root: Path, sources: list[str]) -> list[Target]:
    """Lay out a contract-valid catalogue charting ``f`` in each of ``sources``.

    Built with the generator's own helpers (marker block, digests, manifest,
    index), so only the rendering itself is faked.
    """
    output_dir = root / "diagrams" / "code_diagrams"
    output_dir.mkdir(parents=True, exist_ok=True)
    targets = [Target(source=source, function="f") for source in sources]
    for target in targets:
        block = marker_block_lines([target], project_root=root, output_dir=output_dir)
        path = root / target.source
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_BODY.format(marker="\n".join(block)), encoding="utf-8")
    digests, problems = current_digests(root, targets)
    assert problems == {}
    for target in targets:
        digest = digests[chart_key(target)]
        html_path, png_path = artifact_paths(target, output_dir=output_dir)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(
            f"<html><head>{html_digest_meta(digest)}<title>{target.page_title()}</title></head>"
            "</html>\n",
            encoding="utf-8",
        )
        png_path.write_bytes(embed_png_digest(_tiny_png(), digest))
    write_manifest(root, Manifest(renderer_version=RENDERER_VERSION, charts=digests))
    (output_dir / "README.md").write_text(
        render_readme(targets, output_dir=output_dir), encoding="utf-8"
    )
    for path, text in render_directory_readmes(targets, output_dir=output_dir).items():
        path.write_text(text, encoding="utf-8")
    return targets


def _edit(path: Path, old: str, new: str) -> None:
    """Replace ``old`` with ``new`` in ``path``; fail loudly if ``old`` is absent."""
    text = path.read_text(encoding="utf-8")
    assert old in text, f"{old!r} not found in {path}"
    path.write_text(text.replace(old, new), encoding="utf-8")


class TestCodeCatalogue:
    """Each broken code-catalogue invariant yields one precise issue, then the remedy."""

    @pytest.fixture
    def root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        self.targets = _write_catalogue(tmp_path, ["alpha.py", "cli/beta.py"])
        monkeypatch.setattr(diagrams_generate, "TARGETS", self.targets)
        assert self._issues(tmp_path) == []
        return tmp_path

    @staticmethod
    def _issues(root: Path) -> list[str]:
        return check_diagram_contract(root, infra=False, api=False, reference=False)

    def test_edits_outside_the_charted_function_keep_the_catalogue_current(
        self, root: Path
    ) -> None:
        """Comments, formatting, imports and other functions are not what a chart draws."""
        _edit(root / "alpha.py", "    if flag:\n", "    # Say why.\n\n    if (flag):  # here\n")
        _edit(root / "alpha.py", '"""Example."""\n', '"""Example."""\n\nimport os\n')
        _edit(root / "cli" / "beta.py", "def f(", "def helper():\n    return 0\n\n\ndef f(")
        assert self._issues(root) == []

    def test_a_change_to_what_a_chart_draws_makes_it_stale(self, root: Path) -> None:
        _edit(root / "alpha.py", "return 2", "return 3")
        assert self._issues(root) == [
            "stale code flowchart: alpha.py::f (the code it draws changed)",
            REGENERATE,
        ]

    @pytest.mark.parametrize(
        ("break_artifact", "reason"),
        [
            (lambda html, png: png.unlink(), "its PNG is missing"),
            (
                lambda html, png: png.write_bytes(embed_png_digest(_tiny_png(), "0" * 64)),
                "its PNG was rendered from other code",
            ),
            (lambda html, png: html.unlink(), "its HTML is missing"),
            (
                lambda html, png: html.write_text(f"<html>{html_digest_meta('0' * 64)}</html>"),
                "its HTML was rendered from other code",
            ),
            (
                lambda html, png: _edit(html, "<title>alpha.py::f", "<title>Old"),
                "its HTML carries another title",
            ),
        ],
        ids=["png-missing", "png-digest", "html-missing", "html-digest", "html-title"],
    )
    def test_an_artifact_that_does_not_match_its_source_is_stale(
        self, root: Path, break_artifact: Callable[[Path, Path], object], reason: str
    ) -> None:
        html_path, png_path = artifact_paths(
            self.targets[0], output_dir=root / "diagrams" / "code_diagrams"
        )
        break_artifact(html_path, png_path)
        assert self._issues(root) == [f"stale code flowchart: alpha.py::f ({reason})", REGENERATE]

    def test_orphan_artifacts_are_named_by_repository_path(self, root: Path) -> None:
        (root / "diagrams" / "code_diagrams" / "stray.html").write_text("<html></html>")
        (root / "diagrams" / "code_diagrams" / "cli" / "old.g.png").write_bytes(_tiny_png())
        assert self._issues(root) == [
            "orphan code artifact: diagrams/code_diagrams/cli/old.g.png",
            "orphan code artifact: diagrams/code_diagrams/stray.html",
            REGENERATE,
        ]

    def test_the_index_must_be_exactly_as_generated(self, root: Path) -> None:
        readme = root / "diagrams" / "code_diagrams" / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
        assert self._issues(root) == [
            "stale code flowchart index: diagrams/code_diagrams/README.md",
            REGENERATE,
        ]
        readme.unlink()
        assert self._issues(root) == [
            "stale code flowchart index: diagrams/code_diagrams/README.md",
            REGENERATE,
        ]

    def test_a_chart_directory_readme_must_be_exactly_as_generated(self, root: Path) -> None:
        readme = root / "diagrams" / "code_diagrams" / "cli" / "README.md"
        issues = [
            "stale code flowchart directory README: diagrams/code_diagrams/cli/README.md",
            REGENERATE,
        ]
        readme.write_text(readme.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
        assert self._issues(root) == issues
        readme.unlink()
        assert self._issues(root) == issues

    def test_a_generated_readme_where_no_chart_is_left_is_an_orphan(self, root: Path) -> None:
        """Only a README the generator wrote: one written by hand is not its to report."""
        output_dir = root / "diagrams" / "code_diagrams"
        (output_dir / "gco" / "old").mkdir(parents=True)
        (output_dir / "gco" / "old" / "README.md").write_text(
            f"# Code Flowcharts: `gco/old/`\n\n{GENERATED_NOTICE}\n", encoding="utf-8"
        )
        (output_dir / "notes").mkdir()
        (output_dir / "notes" / "README.md").write_text("# Notes\n", encoding="utf-8")
        assert self._issues(root) == [
            "orphan code flowchart directory README: diagrams/code_diagrams/gco/old/README.md",
            REGENERATE,
        ]

    def test_a_missing_marker_is_named(self, root: Path) -> None:
        (root / "alpha.py").write_text(
            "def f(flag):\n    if flag:\n        return 1\n    return 2\n"
        )
        assert self._issues(root) == ["source marker missing: alpha.py", REGENERATE]

    def test_an_old_stamped_marker_is_out_of_date(self, root: Path) -> None:
        _edit(
            root / "alpha.py",
            f"{MARKER_BEGIN}\n",
            f"{MARKER_BEGIN}\n# Generated at (UTC): 2026-09-01T12:00:00Z\n",
        )
        assert self._issues(root) == [
            "source marker out of date: alpha.py: expected "
            "'# Flowchart(s) generated from this file:', "
            "found '# Generated at (UTC): 2026-09-01T12:00:00Z'",
            REGENERATE,
        ]

    def test_a_truncated_marker_is_out_of_date(self, root: Path) -> None:
        _edit(root / "alpha.py", "# After changing one of these functions", "# After")
        issues = self._issues(root)
        assert issues[0].startswith(
            "source marker out of date: alpha.py: expected '# After changing"
        )
        assert issues[1:] == [REGENERATE]

    def test_a_marker_that_lost_its_end_line_is_reported_once(self, root: Path) -> None:
        text = (root / "alpha.py").read_text(encoding="utf-8")
        (root / "alpha.py").write_text(text.replace(f"{MARKER_END}\n", "# trailing\n"))
        issues = self._issues(root)
        assert issues == [
            "source marker delimiters invalid: alpha.py "
            "(expected one BEGIN line, then one END line, and no other mention)",
            REGENERATE,
        ]

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda text: text + f"# see {SENTINEL} above\n",
            lambda text: text.replace(f"{MARKER_END}\n", f"{MARKER_END}\n{MARKER_END}\n"),
        ],
        ids=["third-mention", "two-ends"],
    )
    def test_extra_delimiters_are_invalid(self, root: Path, mutate: Callable[[str], str]) -> None:
        path = root / "alpha.py"
        path.write_text(mutate(path.read_text(encoding="utf-8")))
        assert self._issues(root)[0].startswith("source marker delimiters invalid: alpha.py")

    def test_retired_markers_are_reported_only_for_eligible_files(self, root: Path) -> None:
        """Markers in uncharted sources are retired; build output and other paths are skipped."""
        marker = f"{MARKER_BEGIN}\n{MARKER_END}\n"
        (root / "app.py").write_text(marker, encoding="utf-8")
        (root / "cli").mkdir(exist_ok=True)
        (root / "cli" / "retired.py").write_text(marker, encoding="utf-8")
        (root / "cli" / "clean.py").write_text("x = 1\n", encoding="utf-8")
        (root / "gco" / "odd.py").mkdir(parents=True)
        (root / "lambda" / "x-build").mkdir(parents=True)
        (root / "lambda" / "x-build" / "handler.py").write_text(marker, encoding="utf-8")
        (root / "scripts" / "harness").mkdir(parents=True)
        (root / "scripts" / "harness" / "retired.py").write_text(marker, encoding="utf-8")
        (root / "tests").mkdir()
        (root / "tests" / "helper.py").write_text(marker, encoding="utf-8")
        assert self._issues(root) == [
            "retired source marker: app.py",
            "retired source marker: cli/retired.py",
            "retired source marker: scripts/harness/retired.py",
            REGENERATE,
        ]

    def test_a_missing_manifest_is_one_issue_not_one_per_chart(self, root: Path) -> None:
        manifest_path(root).unlink()
        assert self._issues(root) == [
            "missing diagrams/code_diagrams/provenance.json",
            REGENERATE,
        ]

    def test_a_renderer_version_bump_is_one_issue(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "diagrams.code_diagrams.generate.RENDERER_VERSION", RENDERER_VERSION + 1
        )
        assert self._issues(root) == [
            f"provenance.json records renderer version {RENDERER_VERSION} but the generator is "
            f"version {RENDERER_VERSION + 1}, so every chart must be re-rendered",
            REGENERATE,
        ]

    def test_a_retired_chart_left_in_the_manifest_is_named(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(diagrams_generate, "TARGETS", self.targets[:1])
        for path in artifact_paths(self.targets[1], output_dir=root / "diagrams" / "code_diagrams"):
            path.unlink()
        (root / "diagrams" / "code_diagrams" / "cli" / "README.md").unlink()
        (root / "diagrams" / "code_diagrams" / "README.md").write_text(
            render_readme(self.targets[:1], output_dir=root / "diagrams" / "code_diagrams")
        )
        assert self._issues(root) == [
            "provenance.json records a chart that is no longer in _targets.py: cli/beta.py::f",
            "retired source marker: cli/beta.py",
            REGENERATE,
        ]

    def test_a_chart_that_cannot_be_drawn_names_its_cause(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gone = Target(source="gone.py", function="f")
        monkeypatch.setattr(diagrams_generate, "TARGETS", [*self.targets, gone])
        issues = self._issues(root)
        assert issues[0].startswith("chart cannot be drawn: gone.py::f: cannot read gone.py: ")
        assert "stale code flowchart index: diagrams/code_diagrams/README.md" in issues
        assert issues[-1] == REGENERATE

    def test_a_cannot_be_drawn_chart_alone_offers_no_regeneration(
        self, root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regenerating cannot fix a selector that names nothing, so no remedy line."""
        _edit(root / "alpha.py", "def f(flag):", "def renamed(flag):")
        assert self._issues(root) == [
            "chart cannot be drawn: alpha.py::f: alpha.py: 'f' does not name a function or method"
        ]

    def test_a_checkout_under_a_build_directory_is_still_checked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only a "-build" directory inside the project is skipped, never the checkout's path."""
        root = tmp_path / "workspace" / "gco-build"
        targets = _write_catalogue(root, ["alpha.py"])
        monkeypatch.setattr(diagrams_generate, "TARGETS", targets)
        marker = f"{MARKER_BEGIN}\n{MARKER_END}\n"
        (root / "cli").mkdir(exist_ok=True)
        (root / "cli" / "retired.py").write_text(marker, encoding="utf-8")
        (root / "lambda" / "x-build").mkdir(parents=True)
        (root / "lambda" / "x-build" / "handler.py").write_text(marker, encoding="utf-8")
        assert self._issues(root) == ["retired source marker: cli/retired.py", REGENERATE]

    def test_shared_source_copies_carry_the_canonical_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Byte-identical copies of a charted shared source are neither retired nor drifted."""
        source = "lambda/proxy-shared/proxy_utils.py"
        targets = _write_catalogue(tmp_path, [source])
        monkeypatch.setattr(diagrams_generate, "TARGETS", targets)
        canonical = (tmp_path / source).read_bytes()
        for copy in LAMBDA_SHARED_SOURCE_TARGETS[source]:
            copy_path = tmp_path / copy
            copy_path.parent.mkdir(parents=True, exist_ok=True)
            copy_path.write_bytes(canonical)
        assert check_diagram_contract(tmp_path, infra=False, api=False, reference=False) == []

        drifted = LAMBDA_SHARED_SOURCE_TARGETS[source][0]
        (tmp_path / drifted).write_bytes(canonical + b"# local tweak\n")
        assert check_diagram_contract(tmp_path, infra=False, api=False, reference=False) == [
            f"shared source copy drifted: {drifted} != {source}",
            REGENERATE,
        ]


class TestSharedSourceCopies:
    """Charted shared Lambda sources need byte-identical checked-in copies."""

    def test_missing_canonical_source_is_reported_once(self, tmp_path: Path) -> None:
        source = "lambda/proxy-shared/proxy_utils.py"
        assert _shared_source_copy_issues(tmp_path, {source}) == [
            f"missing canonical shared source: {source}"
        ]

    def test_every_missing_copy_is_named(self, tmp_path: Path) -> None:
        source = "lambda/proxy-shared/proxy_utils.py"
        canonical = tmp_path / source
        canonical.parent.mkdir(parents=True)
        canonical.write_bytes(b"canonical\n")
        assert _shared_source_copy_issues(tmp_path, {source}) == [
            f"missing shared source copy: {copy}" for copy in LAMBDA_SHARED_SOURCE_TARGETS[source]
        ]

    def test_uncharted_shared_sources_are_ignored(self, tmp_path: Path) -> None:
        assert _shared_source_copy_issues(tmp_path, set()) == []
        assert _shared_source_copy_issues(tmp_path, {"gco/unrelated.py"}) == []


class TestMarkerIssues:
    """``_marker_issues`` compares one block line by line with the expected block."""

    _EXPECTED = [MARKER_BEGIN, "# Flowchart(s) generated from this file:", MARKER_END]

    def test_a_matching_block_has_no_issues(self) -> None:
        source = "import os\n\n" + "\n".join(self._EXPECTED) + "\n"
        assert _marker_issues(source, self._EXPECTED, "thing.py") == []

    def test_a_longer_block_names_the_first_extra_line(self) -> None:
        source = "\n".join([*self._EXPECTED[:2], "# extra", self._EXPECTED[2]]) + "\n"
        assert _marker_issues(source, self._EXPECTED, "thing.py") == [
            f"source marker out of date: thing.py: expected {MARKER_END!r}, found '# extra'"
        ]

    def test_a_shorter_block_names_the_missing_line(self) -> None:
        source = "\n".join([self._EXPECTED[0], self._EXPECTED[2]]) + "\n"
        assert _marker_issues(source, self._EXPECTED, "thing.py") == [
            "source marker out of date: thing.py: expected "
            f"'# Flowchart(s) generated from this file:', found {MARKER_END!r}"
        ]


class TestInfrastructureCatalogue:
    """``code=False`` checks only the infrastructure PNG catalogue."""

    _PNG = b"\x89PNG\r\n\x1a\n"

    def _write(self, root: Path) -> Path:
        output_dir = root / "diagrams" / "infra_diagrams"
        output_dir.mkdir(parents=True, exist_ok=True)
        for name in INFRA_DIAGRAM_NAMES:
            (output_dir / f"{name}.png").write_bytes(self._PNG)
        return output_dir

    def test_complete_catalogue_is_clean(self, tmp_path: Path) -> None:
        self._write(tmp_path)
        assert check_diagram_contract(tmp_path, code=False, api=False, reference=False) == []

    def test_absent_catalogue_reports_every_expected_png(self, tmp_path: Path) -> None:
        assert check_diagram_contract(tmp_path, code=False, api=False, reference=False) == [
            f"missing infrastructure artifact: {name}"
            for name in sorted(f"{name}.png" for name in INFRA_DIAGRAM_NAMES)
        ]

    def test_orphans_and_graphviz_sidecars_are_reported(self, tmp_path: Path) -> None:
        output_dir = self._write(tmp_path)
        (output_dir / "stray.png").write_bytes(self._PNG)
        (output_dir / "global-stack.dot").write_text("digraph {}\n", encoding="utf-8")
        assert check_diagram_contract(tmp_path, code=False, api=False, reference=False) == [
            "orphan infrastructure artifact: stray.png",
            "transient Graphviz sidecar: global-stack.dot",
        ]


# ---------------------------------------------------------------------------
# ``python diagrams/generate.py`` CLI
# ---------------------------------------------------------------------------

_CODE_GENERATOR_ARGV = [sys.executable, "diagrams/code_diagrams/generate.py", "--require-png"]
_INFRA_GENERATOR_ARGV = [sys.executable, "diagrams/infra_diagrams/generate.py", "--stack", "all"]
_API_GENERATOR_ARGV = [sys.executable, "diagrams/api_specs/generate.py"]
_REFERENCE_GENERATOR_ARGV = [sys.executable, "diagrams/reference_diagrams/generate.py"]

_API_DOCUMENT = {
    "openapi": "3.1.0",
    "info": {"title": "Fake API", "version": "1.0.0"},
    "paths": {"/ping": {"get": {"summary": "Ping", "responses": {"200": {"description": "OK"}}}}},
}
_API_ZENSICAL = '[project]\nsite_url = "https://example.test/site/"\nrepo_url = "https://example.test/org/repo"\n'


def _write_api_catalogue(root: Path) -> Path:
    """One committed OpenAPI document plus the sheets rendered from it."""
    (root / "docs" / "openapi").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "openapi" / "fake-service.json").write_text(
        json.dumps(_API_DOCUMENT, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (root / "zensical.toml").write_text(_API_ZENSICAL, encoding="utf-8")
    api_specs.write_outputs(root)
    return root / "diagrams" / "api_specs"


def _write_reference_catalogue(root: Path) -> Path:
    """One NodePool and one platform service, plus the figures drawn from them."""
    manifests = root / MANIFESTS
    manifests.mkdir(parents=True, exist_ok=True)
    (manifests / "40-nodepool-gpu.yaml").write_text(
        "kind: NodePool\nmetadata:\n  name: gpu-pool\nspec:\n  requirements:\n"
        '    - key: "eks.amazonaws.com/instance-family"\n      values: ["g5"]\n',
        encoding="utf-8",
    )
    (manifests / "30-health-monitor.yaml").write_text(
        "kind: Deployment\nmetadata:\n  name: health-monitor\n  namespace: gco-system\n",
        encoding="utf-8",
    )
    reference_diagrams.write_outputs(root)
    return root / reference_diagrams.OUTPUT_DIR


class _CliHarness:
    """Run ``main()`` against a fake repository with child processes recorded.

    ``ROOT`` is redirected so generator children would run in ``root``;
    ``check_diagram_contract`` is bound to ``root`` because its default
    project root is captured at definition time; ``subprocess.run`` is
    replaced by a recorder that honours ``check=True`` semantics.
    """

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.calls: list[tuple[list[str], dict[str, object]]] = []
        self.child_returncode = 0
        self._monkeypatch = monkeypatch
        monkeypatch.setattr(diagrams_generate, "ROOT", root)
        monkeypatch.setattr(
            diagrams_generate,
            "check_diagram_contract",
            functools.partial(check_diagram_contract, root),
        )
        monkeypatch.setattr(diagrams_generate.subprocess, "run", self._run)

    def _run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((list(argv), kwargs))
        if kwargs.get("check") and self.child_returncode:
            raise subprocess.CalledProcessError(self.child_returncode, list(argv))
        return subprocess.CompletedProcess(list(argv), self.child_returncode)

    def main(self, *argv: str) -> None:
        self._monkeypatch.setattr(sys, "argv", ["generate.py", *argv])
        diagrams_generate.main()

    def with_code_catalogue(self) -> None:
        targets = _write_catalogue(self.root, ["alpha.py"])
        self._monkeypatch.setattr(diagrams_generate, "TARGETS", targets)

    def with_infra_catalogue(self) -> Path:
        output_dir = self.root / "diagrams" / "infra_diagrams"
        output_dir.mkdir(parents=True, exist_ok=True)
        for name in INFRA_DIAGRAM_NAMES:
            (output_dir / f"{name}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        return output_dir

    def with_api_catalogue(self) -> Path:
        return _write_api_catalogue(self.root)

    def with_reference_catalogue(self) -> Path:
        return _write_reference_catalogue(self.root)


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _CliHarness:
    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    monkeypatch.delenv("GCO_DIAGRAM_SOURCE_COMMIT", raising=False)
    return _CliHarness(tmp_path, monkeypatch)


class TestCliCheck:
    """``--check`` verifies the checkout without launching any generator."""

    def test_current_catalogues_print_confirmation_and_exit_zero(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_code_catalogue()
        cli.with_infra_catalogue()
        cli.with_api_catalogue()
        cli.with_reference_catalogue()
        before = {path: path.read_bytes() for path in cli.root.rglob("*") if path.is_file()}
        cli.main("--check")
        out, err = capsys.readouterr()
        assert out == "Diagram artifact contract is current\n"
        assert err == ""
        assert cli.calls == []
        assert {path: path.read_bytes() for path in cli.root.rglob("*") if path.is_file()} == before

    def test_each_issue_is_printed_to_stderr_before_exit_one(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_code_catalogue()
        infra = cli.with_infra_catalogue()
        api = cli.with_api_catalogue()
        figures = cli.with_reference_catalogue()
        _edit(cli.root / "alpha.py", "return 2", "return 3")
        (infra / "global-stack.png").unlink()
        (infra / "regional-stack.dot").write_text("digraph {}\n", encoding="utf-8")
        (api / "fake-service.md").write_text("# edited by hand\n", encoding="utf-8")
        (figures / "gco-architecture-security.svg").write_text("<svg/>\n", encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            cli.main("--check")
        assert exc.value.code == 1
        out, err = capsys.readouterr()
        assert out == ""
        assert err == (
            "ERROR: stale code flowchart: alpha.py::f (the code it draws changed)\n"
            f"ERROR: {REGENERATE}\n"
            "ERROR: missing infrastructure artifact: global-stack.png\n"
            "ERROR: transient Graphviz sidecar: regional-stack.dot\n"
            "ERROR: stale API spec sheet: diagrams/api_specs/fake-service.md\n"
            f"ERROR: regenerate with `{api_specs.REGENERATION_COMMAND}`\n"
            "ERROR: stale reference figure: images/gco-architecture-security.svg\n"
            f"ERROR: regenerate with `{reference_diagrams.REGENERATION_COMMAND}`\n"
        )
        assert cli.calls == []

    def test_code_only_ignores_the_infrastructure_catalogue(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_code_catalogue()
        cli.main("--check", "--code-only")
        assert capsys.readouterr().out == "Diagram artifact contract is current\n"

    def test_infra_only_ignores_the_code_catalogue(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_infra_catalogue()
        cli.main("--check", "--infra-only")
        assert capsys.readouterr().out == "Diagram artifact contract is current\n"

    def test_api_only_ignores_the_other_catalogues(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_api_catalogue()
        cli.main("--check", "--api-only")
        assert capsys.readouterr().out == "Diagram artifact contract is current\n"

    def test_reference_only_ignores_the_other_catalogues(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_reference_catalogue()
        cli.main("--check", "--reference-only")
        assert capsys.readouterr().out == "Diagram artifact contract is current\n"

    def test_an_unrenderable_api_catalogue_is_one_issue_not_a_traceback(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cli.with_code_catalogue()
        cli.with_infra_catalogue()
        cli.with_reference_catalogue()
        with pytest.raises(SystemExit) as exc:
            cli.main("--check")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert err.startswith("ERROR: API spec sheets cannot be rendered: ")
        assert err.count("ERROR:") == 1

    def test_reference_figures_that_cannot_be_drawn_are_one_issue_not_a_traceback(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A checkout without the manifests the regional figure is drawn from."""
        cli.with_code_catalogue()
        cli.with_infra_catalogue()
        cli.with_api_catalogue()
        with pytest.raises(SystemExit) as exc:
            cli.main("--check")
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert err.startswith("ERROR: reference figures cannot be drawn: ")
        assert err.count("ERROR:") == 1

    def test_selecting_both_families_is_a_usage_error(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as exc:
            cli.main("--check", "--code-only", "--infra-only")
        assert exc.value.code == 2
        assert "not allowed with argument" in capsys.readouterr().err
        assert cli.calls == []


class TestCliGeneration:
    """Without ``--check`` the CLI delegates to the generators, then re-verifies."""

    def test_default_runs_the_code_infra_api_and_reference_generators_from_root(
        self, cli: _CliHarness, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No SOURCE_DATE_EPOCH or commit is needed; a clean tree returns quietly."""
        cli.with_code_catalogue()
        cli.with_infra_catalogue()
        cli.with_api_catalogue()
        cli.with_reference_catalogue()
        assert cli.main() is None
        assert cli.calls == [
            (_CODE_GENERATOR_ARGV, {"cwd": cli.root, "check": True}),
            (_INFRA_GENERATOR_ARGV, {"cwd": cli.root, "check": True}),
            (_API_GENERATOR_ARGV, {"cwd": cli.root, "check": True}),
            (_REFERENCE_GENERATOR_ARGV, {"cwd": cli.root, "check": True}),
        ]
        assert capsys.readouterr() == ("", "")

    def test_code_only_runs_just_the_code_generator(self, cli: _CliHarness) -> None:
        cli.with_code_catalogue()
        cli.main("--code-only")
        assert cli.calls == [(_CODE_GENERATOR_ARGV, {"cwd": cli.root, "check": True})]

    def test_infra_only_runs_just_the_infrastructure_generator(self, cli: _CliHarness) -> None:
        cli.with_infra_catalogue()
        cli.main("--infra-only")
        assert cli.calls == [(_INFRA_GENERATOR_ARGV, {"cwd": cli.root, "check": True})]

    def test_api_only_runs_just_the_api_generator(self, cli: _CliHarness) -> None:
        cli.with_api_catalogue()
        cli.main("--api-only")
        assert cli.calls == [(_API_GENERATOR_ARGV, {"cwd": cli.root, "check": True})]

    def test_reference_only_runs_just_the_reference_generator(self, cli: _CliHarness) -> None:
        cli.with_reference_catalogue()
        cli.main("--reference-only")
        assert cli.calls == [(_REFERENCE_GENERATOR_ARGV, {"cwd": cli.root, "check": True})]

    def test_failing_generator_surfaces_as_called_process_error(self, cli: _CliHarness) -> None:
        """A non-zero child aborts before the next generator or the re-check run."""
        cli.with_code_catalogue()
        cli.with_infra_catalogue()
        cli.with_api_catalogue()
        cli.child_returncode = 3
        with pytest.raises(subprocess.CalledProcessError) as exc:
            cli.main()
        assert exc.value.returncode == 3
        assert exc.value.cmd == _CODE_GENERATOR_ARGV
        assert [argv for argv, _ in cli.calls] == [_CODE_GENERATOR_ARGV]

    def test_drift_left_behind_by_generators_is_a_runtime_error(self, cli: _CliHarness) -> None:
        """Successful children followed by a stale tree fail with every issue joined."""
        cli.with_code_catalogue()
        infra = cli.with_infra_catalogue()
        cli.with_api_catalogue()
        cli.with_reference_catalogue()
        (infra / "global-stack.png").unlink()
        (infra / "global-stack.dot").write_text("digraph {}\n", encoding="utf-8")
        with pytest.raises(RuntimeError) as exc:
            cli.main()
        assert str(exc.value) == (
            "diagram generation completed with structural drift: "
            "missing infrastructure artifact: global-stack.png; "
            "transient Graphviz sidecar: global-stack.dot"
        )
        assert [argv for argv, _ in cli.calls] == [
            _CODE_GENERATOR_ARGV,
            _INFRA_GENERATOR_ARGV,
            _API_GENERATOR_ARGV,
            _REFERENCE_GENERATOR_ARGV,
        ]
