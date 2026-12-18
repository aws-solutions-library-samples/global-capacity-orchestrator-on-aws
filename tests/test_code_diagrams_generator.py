"""The code-flowchart generator in `diagrams/code_diagrams/`: what a chart's
freshness is keyed to (the SHA-256 of the code it draws, so comments,
formatting, signatures and every other function in the file never count while a
docstring does, checked against pyflowchart's own output for every catalogued
target), the `provenance.json` manifest and its refusals, the digest each
chart's HTML (`<meta>`) and PNG (`tEXt` chunk) carries, staleness assessment
with every reason, the static source markers (exact grammar, placement,
idempotence, retired-marker pruning, the shared `MARKER_SOURCE_ROOTS`, shared
Lambda copies), the README index and the README of each chart directory, orphan
pruning, rendering with node names
that do not depend on earlier charts, the Playwright wrapper through fakes, and
`main()` end to end against a throwaway repository: a rerun with nothing stale
writes nothing, editing one charted function re-renders that chart alone, edits
elsewhere re-render nothing, a new chart in a charted file leaves its siblings
alone, a renderer-version bump or a mismatched artifact re-renders, and no run
consults Git.

No real Chromium is ever launched here. The Playwright wrapper is exercised
only through fakes, and every ``main()`` run is HTML-only or uses an injected
fake PNG renderer. pyflowchart itself is real.
"""

from __future__ import annotations

import ast
import builtins
import importlib
import io
import itertools
import json
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, PngImagePlugin

from diagrams.code_diagrams import _provenance, _readme, _renderer, _source_marker, generate
from diagrams.code_diagrams._provenance import (
    PNG_SIGNATURE,
    PROVENANCE_SCHEMA_VERSION,
    RENDERER_VERSION,
    Manifest,
    ManifestError,
    chart_digest,
    chart_key,
    current_digests,
    drawn_source,
    embed_png_digest,
    html_digest_meta,
    load_manifest,
    manifest_path,
    read_html_digests,
    read_png_digest,
    render_manifest,
    write_manifest,
)
from diagrams.code_diagrams._renderer import (
    RenderedTarget,
    _annotate_generated_html,
    _make_png_renderer,
    _output_stem_for,
    _PlaywrightRenderer,
    _render_one,
    _require_pyflowchart,
    _screenshot_scale,
    artifact_paths,
    prune_orphaned_artifacts,
    render_all,
    write_directory_readmes,
    write_readme,
)
from diagrams.code_diagrams._source_marker import (
    MARKER_BEGIN,
    MARKER_END,
    SENTINEL,
    _ruff_format,
    _update_file,
    existing_marker_block,
    marker_block_lines,
    strip_all_markers,
    strip_markers_from,
    upsert_markers,
)
from diagrams.code_diagrams._targets import TARGETS, Target
from gco.lambda_shared_sources import LAMBDA_SHARED_SOURCE_TARGETS

pytest.importorskip("pyflowchart")

ROOT = Path(__file__).resolve().parent.parent
_DIGEST_A = "a" * 64
_DIGEST_B = "b" * 64


def _tiny_png(**text: str) -> bytes:
    """A real 2x2 PNG, optionally with ``tEXt`` chunks, as Chromium would write one."""
    info = PngImagePlugin.PngInfo()
    for key, value in text.items():
        info.add_text(key, value)
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "white").save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


def _write(root: Path, relative: str, body: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _output_dir(root: Path) -> Path:
    return root / "diagrams" / "code_diagrams"


def _dsl(source: str, target: Target) -> str:
    """pyflowchart's DSL for ``target``, with node names counted from zero."""
    from pyflowchart import Flowchart
    from pyflowchart.node import Node

    Node._node_id = itertools.count(0)
    return str(Flowchart.from_code(source, field=target.function, inner=target.inner).flowchart())


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


class TestTargetSlug:
    """``Target.slug`` strips dots so dotted method names (``Cls.method``)
    produce filesystem-safe output stems."""

    def test_plain_function_name_is_unchanged(self) -> None:
        t = Target(source="x.py", function="lambda_handler")
        assert t.slug() == "lambda_handler"

    def test_dotted_method_becomes_underscore(self) -> None:
        t = Target(source="x.py", function="Foo.bar")
        assert t.slug() == "Foo_bar"

    def test_page_title_falls_back_to_the_selector(self) -> None:
        assert Target(source="x.py", function="Foo.bar").page_title() == "x.py::Foo.bar"
        assert Target(source="x.py", function="f", title="Flow").page_title() == "Flow"


class TestTargetsCatalogue:
    """Every entry in :data:`TARGETS` must resolve to a real source file
    with a matching top-level function — otherwise running the generator
    blows up mid-batch."""

    def test_all_source_files_exist(self) -> None:
        missing = [t.source for t in TARGETS if not (ROOT / t.source).is_file()]
        assert not missing, (
            f"TARGETS references non-existent source files: {missing!r}. "
            "Either fix the Target.source path or remove the entry."
        )

    def test_all_functions_are_valid_identifiers(self) -> None:
        """Function names are passed verbatim to ``pyflowchart`` which
        accepts ``Class.method`` syntax — we assert each dotted part is
        a valid Python identifier."""
        for t in TARGETS:
            parts = t.function.split(".")
            bad = [p for p in parts if not p.isidentifier()]
            assert not bad, (
                f"Target {t.source}::{t.function!r} has non-identifier "
                f"segment(s) {bad!r}. pyflowchart --field only accepts "
                "plain identifiers and dotted ``Class.method`` paths."
            )

    def test_every_selector_resolves_to_a_function_or_method(self) -> None:
        missing: list[str] = []
        for target in TARGETS:
            tree = ast.parse((ROOT / target.source).read_text(encoding="utf-8"))
            parts = target.function.split(".")
            nodes: list[ast.stmt] = tree.body
            for index, part in enumerate(parts):
                match = next(
                    (
                        node
                        for node in nodes
                        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                        and node.name == part
                    ),
                    None,
                )
                if match is None or (
                    index < len(parts) - 1 and not isinstance(match, ast.ClassDef)
                ):
                    missing.append(f"{target.source}:{target.function}")
                    break
                nodes = match.body if isinstance(match, ast.ClassDef) else []
        assert not missing, f"diagram selectors do not resolve: {missing}"

    def test_every_chart_has_a_digest(self) -> None:
        digests, problems = current_digests(ROOT, list(TARGETS))
        assert problems == {}
        assert set(digests) == {chart_key(target) for target in TARGETS}

    def test_every_chart_is_parseable_by_flowchart_js(self) -> None:
        """No label line may read as flowchart.js syntax, or the chart never renders.

        pyflowchart folds a multi-statement ``try`` body into one symbol whose
        label spans several lines. flowchart.js reads a continuation line that
        contains ``->``, ``=>``, or ``@>`` as a new flow or symbol and stops
        drawing, so no SVG (and no PNG) is produced and the canonical run fails
        after rendering everything else. A nested ``def ... -> None:`` inside
        such a body is the usual cause.
        """
        symbol = re.compile(
            r"^\w+=>(start|end|operation|inputoutput|subroutine|condition|parallel)(: |$)"
        )
        flow = re.compile(r"^\w+(\([\w, ]+\))?->\w+$")
        offenders: list[str] = []
        for target in TARGETS:
            source = (ROOT / target.source).read_text(encoding="utf-8")
            for line in _dsl(source, target).splitlines():
                if symbol.match(line) or flow.match(line):
                    continue
                if any(token in line for token in ("->", "=>", "@>")):
                    offenders.append(f"{target.source}:{target.function}: {line.strip()[:80]}")
        assert not offenders, "chart labels flowchart.js would parse as syntax:\n  " + "\n  ".join(
            offenders
        )

    def test_every_charted_source_lies_under_a_marker_root(self) -> None:
        """Pruning and the contract only walk the marker roots.

        A source charted anywhere else would keep a stale marker forever once
        it was retired, and the contract would never notice.
        """
        outside = [
            target.source
            for target in TARGETS
            if not _source_marker.is_marker_source(target.source)
        ]
        assert not outside, (
            f"charted sources outside MARKER_SOURCE_ROOTS: {outside}. Add their "
            "root to diagrams/code_diagrams/_source_marker.py::MARKER_SOURCE_ROOTS."
        )

    @pytest.mark.parametrize(
        ("relative", "expected"),
        [
            ("app.py", True),
            ("cli/jobs.py", True),
            ("gco/stacks/global_stack.py", True),
            ("gco_mcp/mission/engine.py", True),
            ("lambda/helm-installer/handler.py", True),
            ("scripts/upgrade_validation/actions.py", True),
            ("app.py.orig", False),
            ("gcox/module.py", False),
            ("scriptsx/module.py", False),
            ("tests/test_example.py", False),
            ("diagrams/code_diagrams/generate.py", False),
        ],
    )
    def test_marker_roots_match_whole_path_segments(self, relative: str, expected: bool) -> None:
        assert _source_marker.is_marker_source(relative) is expected

    def test_targets_and_output_stems_are_unique(self) -> None:
        identities = [(target.source, target.function) for target in TARGETS]
        stems = [
            _output_stem_for(target, output_dir=ROOT / "diagrams" / "code_diagrams")
            for target in TARGETS
        ]
        assert len(identities) == len(set(identities)), "duplicate diagram target"
        assert len(stems) == len(set(stems)), "diagram targets collide on an output stem"


# ---------------------------------------------------------------------------
# What a chart draws, and so what its freshness is keyed to
# ---------------------------------------------------------------------------

_SOURCE = '''"""Module docstring."""

import os


def helper():
    return 1


def charted(flag):
    """Docstring the chart draws."""
    if flag:
        return os.getcwd()
    return None


def outer():
    def inner():
        return 3

    return inner()


class Box:
    def method(self, items):
        for item in items:
            print(item)
        return items
'''
_CHARTED = Target(source="mod.py", function="charted")


def _same_chart(edited: str, target: Target = _CHARTED) -> bool:
    return chart_digest(target, edited) == chart_digest(target, _SOURCE)


class TestDrawnCode:
    """The digest covers exactly what pyflowchart draws for a target."""

    def test_comments_blank_lines_and_formatting_are_not_drawn(self) -> None:
        edited = _SOURCE.replace(
            "    if flag:\n        return os.getcwd()\n",
            "    # Explain the branch.\n\n    if (flag):  # trailing\n        return os.getcwd(\n        )\n",
        )
        assert edited != _SOURCE
        assert _same_chart(edited)

    def test_other_functions_and_module_code_are_not_drawn(self) -> None:
        edited = (
            _SOURCE.replace("return 1", "return 2")
            .replace("import os", "import os\nimport sys")
            .replace("for item in items", "for entry in items")
        )
        assert _same_chart(edited)

    def test_signature_and_decorators_are_not_drawn_for_a_body_chart(self) -> None:
        edited = _SOURCE.replace(
            "def charted(flag):", "@staticmethod\ndef charted(flag: bool = False) -> str | None:"
        )
        assert _same_chart(edited)

    def test_the_whole_definition_counts_when_inner_is_false(self) -> None:
        whole = Target(source="mod.py", function="charted", inner=False)
        edited = _SOURCE.replace("def charted(flag):", "def charted(flag: bool):")
        assert not _same_chart(edited, whole)
        assert chart_digest(whole, _SOURCE) != chart_digest(_CHARTED, _SOURCE)
        assert drawn_source(whole, _SOURCE).startswith("def charted(flag):\n")

    def test_a_docstring_is_drawn_so_editing_it_counts(self) -> None:
        assert "Docstring the chart draws." in _dsl(_SOURCE, _CHARTED)
        assert not _same_chart(_SOURCE.replace("the chart draws", "the chart shows"))

    def test_a_body_edit_counts(self) -> None:
        assert not _same_chart(_SOURCE.replace("return None", "return False"))

    def test_a_marker_block_is_a_comment_and_not_drawn(self) -> None:
        block = "\n".join(
            marker_block_lines([_CHARTED], project_root=Path("/r"), output_dir=Path("/r/d"))
        )
        assert _same_chart(_SOURCE.replace("import os\n", f"import os\n\n{block}\n"))

    def test_dotted_selectors_reach_methods_and_nested_functions(self) -> None:
        assert drawn_source(Target(source="mod.py", function="outer.inner"), _SOURCE) == "return 3"
        assert drawn_source(Target(source="mod.py", function="Box.method"), _SOURCE) == (
            "for item in items:\n    print(item)\nreturn items"
        )

    def test_the_last_of_two_definitions_wins_as_in_pyflowchart(self) -> None:
        from pyflowchart import Flowchart

        source = "def f():\n    return 1\n\n\ndef f():\n    return 2\n"
        assert drawn_source(Target(source="m.py", function="f"), source) == "return 2"
        drawn = Flowchart.find_field_from_ast(ast.parse(source), "f")
        assert ast.unparse(drawn.body[0]) == "return 2"

    @pytest.mark.parametrize("function", ["missing", "Box.missing", "missing.method", ""])
    def test_a_selector_that_names_nothing_is_an_error(self, function: str) -> None:
        with pytest.raises(LookupError, match="does not name a function or method"):
            drawn_source(Target(source="mod.py", function=function), _SOURCE)

    def test_no_catalogued_chart_depends_on_comments_or_layout(self) -> None:
        """The digest is sound for the real catalogue, not only for the toy module.

        Rewriting a source through ``ast.unparse`` drops every comment and
        reformats every line. If the digest ignored something pyflowchart
        draws, some chart's DSL would change here while its digest did not.
        """
        sources: dict[str, str] = {}
        for target in TARGETS:
            original = sources.setdefault(
                target.source, (ROOT / target.source).read_text(encoding="utf-8")
            )
            rewritten = ast.unparse(ast.parse(original))
            assert chart_digest(target, rewritten) == chart_digest(target, original), target
            assert _dsl(rewritten, target) == _dsl(original, target), target


def test_every_committed_html_page_is_what_the_generator_writes_now(tmp_path: Path) -> None:
    """Re-render each chart's HTML in memory and compare bytes with the committed page.

    The stdlib-only check compares digests, so it cannot notice a pyflowchart
    upgrade or a generator change that draws the same code differently. This
    does: when it fails for every chart, bump ``RENDERER_VERSION`` in
    ``diagrams/code_diagrams/_provenance.py`` and regenerate.
    """
    digests, problems = current_digests(ROOT, list(TARGETS))
    assert problems == {}
    for source in {target.source for target in TARGETS}:
        _write(tmp_path, source, (ROOT / source).read_text(encoding="utf-8"))
    differing = []
    for target in TARGETS:
        rendered = _render_one(
            target=target,
            project_root=tmp_path,
            output_dir=_output_dir(tmp_path),
            renderer=None,
            digest=digests[chart_key(target)],
        )
        committed, _png = artifact_paths(target, output_dir=_output_dir(ROOT))
        if rendered.html_path.read_bytes() != committed.read_bytes():
            differing.append(chart_key(target))
    assert not differing, (
        f"the generator now writes different HTML for {differing}. If a pyflowchart "
        "upgrade or a generator change did this, bump RENDERER_VERSION in "
        "diagrams/code_diagrams/_provenance.py; then run python diagrams/generate.py --code-only."
    )


class TestCurrentDigests:
    def test_charts_get_digests_or_the_reason_they_cannot_be_drawn(self, tmp_path: Path) -> None:
        _write(tmp_path, "mod.py", _SOURCE)
        _write(tmp_path, "broken.py", "def f(:\n")
        (tmp_path / "binary.py").write_bytes(b"\xff\xfe")
        targets = [
            _CHARTED,
            Target(source="mod.py", function="Box.method"),
            Target(source="mod.py", function="nope"),
            Target(source="broken.py", function="f"),
            Target(source="missing.py", function="f"),
            Target(source="binary.py", function="f"),
        ]

        digests, problems = current_digests(tmp_path, targets)

        assert digests == {
            "mod.py::charted": chart_digest(_CHARTED, _SOURCE),
            "mod.py::Box.method": chart_digest(targets[1], _SOURCE),
        }
        assert problems["mod.py::nope"] == "mod.py: 'nope' does not name a function or method"
        assert problems["broken.py::f"].startswith("cannot parse broken.py: ")
        assert problems["missing.py::f"].startswith("cannot read missing.py: ")
        assert problems["binary.py::f"].startswith("cannot read binary.py: ")
        assert len(problems) == 4

    def test_each_source_is_parsed_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(tmp_path, "mod.py", _SOURCE)
        parsed: list[str] = []
        real_parse = ast.parse

        def counting_parse(source: str, *args: Any, **kwargs: Any) -> ast.Module:
            parsed.append(source)
            return real_parse(source, *args, **kwargs)

        monkeypatch.setattr(_provenance.ast, "parse", counting_parse)
        current_digests(tmp_path, [_CHARTED, Target(source="mod.py", function="Box.method")])
        assert parsed == [_SOURCE]


# ---------------------------------------------------------------------------
# provenance.json
# ---------------------------------------------------------------------------


class TestManifest:
    @staticmethod
    def _root(tmp_path: Path) -> Path:
        manifest_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        return tmp_path

    def test_round_trip_in_a_stable_sorted_layout(self, tmp_path: Path) -> None:
        root = self._root(tmp_path)
        manifest = Manifest(renderer_version=1, charts={"b.py::g": _DIGEST_B, "a.py::f": _DIGEST_A})

        assert write_manifest(root, manifest) is True

        assert manifest_path(root).read_text(encoding="utf-8") == (
            "{\n"
            f'  "schema_version": {PROVENANCE_SCHEMA_VERSION},\n'
            '  "renderer_version": 1,\n'
            '  "charts": {\n'
            f'    "a.py::f": "{_DIGEST_A}",\n'
            f'    "b.py::g": "{_DIGEST_B}"\n'
            "  }\n"
            "}\n"
        )
        assert load_manifest(root) == manifest

    def test_an_identical_manifest_is_not_rewritten(self, tmp_path: Path) -> None:
        root = self._root(tmp_path)
        manifest = Manifest(renderer_version=1, charts={"a.py::f": _DIGEST_A})
        write_manifest(root, manifest)
        before = manifest_path(root).stat().st_mtime_ns

        assert write_manifest(root, manifest) is False
        assert manifest_path(root).stat().st_mtime_ns == before

    def test_a_reformatted_manifest_is_rewritten_in_the_stable_layout(self, tmp_path: Path) -> None:
        root = self._root(tmp_path)
        manifest = Manifest(renderer_version=1, charts={"a.py::f": _DIGEST_A})
        manifest_path(root).write_text(
            json.dumps({"charts": manifest.charts, "renderer_version": 1, "schema_version": 3}),
            encoding="utf-8",
        )
        assert load_manifest(root) == manifest

        assert write_manifest(root, manifest) is True
        assert manifest_path(root).read_text(encoding="utf-8") == render_manifest(manifest)

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            (None, r"^missing diagrams/code_diagrams/provenance\.json$"),
            ("{not json", r"^unreadable diagrams/code_diagrams/provenance\.json: "),
            (b"\xff\xfe", r"^unreadable diagrams/code_diagrams/provenance\.json: "),
            ("[]", "must hold a JSON object"),
            (
                {"schema_version": 2, "sources": {}},
                "has schema_version 2; this generator reads version 3",
            ),
            ({"schema_version": 3, "renderer_version": "1", "charts": {}}, "integer renderer"),
            ({"schema_version": 3, "renderer_version": True, "charts": {}}, "integer renderer"),
            ({"schema_version": 3, "renderer_version": 1, "charts": []}, "SHA-256 digest"),
            (
                {"schema_version": 3, "renderer_version": 1, "charts": {"a.py::f": "abc"}},
                "SHA-256 digest",
            ),
        ],
    )
    def test_an_unusable_manifest_says_why(
        self, tmp_path: Path, content: object, message: str
    ) -> None:
        root = self._root(tmp_path)
        if isinstance(content, bytes):
            manifest_path(root).write_bytes(content)
        elif isinstance(content, str):
            manifest_path(root).write_text(content, encoding="utf-8")
        elif content is not None:
            manifest_path(root).write_text(json.dumps(content), encoding="utf-8")

        with pytest.raises(ManifestError, match=message):
            load_manifest(root)


# ---------------------------------------------------------------------------
# The digest each artifact carries
# ---------------------------------------------------------------------------


class TestArtifactDigests:
    def test_html_meta_round_trip(self) -> None:
        html = f"<head>{html_digest_meta(_DIGEST_A)}</head>"
        assert read_html_digests(html) == [_DIGEST_A]
        assert read_html_digests("<head></head>") == []

    def test_png_digest_round_trip_keeps_the_image_valid(self) -> None:
        original = _tiny_png()
        embedded = embed_png_digest(original, _DIGEST_A)

        assert read_png_digest(embedded) == _DIGEST_A
        assert read_png_digest(original) is None
        with Image.open(io.BytesIO(embedded)) as image:
            image.verify()
        with Image.open(io.BytesIO(embedded)) as image, Image.open(io.BytesIO(original)) as plain:
            assert image.tobytes() == plain.tobytes()
            assert image.text["gco-source-digest"] == _DIGEST_A

    def test_embedding_again_replaces_the_digest_and_keeps_other_text(self) -> None:
        once = embed_png_digest(_tiny_png(Software="Chromium"), _DIGEST_A)
        twice = embed_png_digest(once, _DIGEST_B)

        assert read_png_digest(twice) == _DIGEST_B
        assert twice.count(b"gco-source-digest") == 1
        with Image.open(io.BytesIO(twice)) as image:
            assert image.text == {"Software": "Chromium", "gco-source-digest": _DIGEST_B}
        assert embed_png_digest(twice, _DIGEST_B) == twice

    @pytest.mark.parametrize(
        "png",
        [
            b"not a png",
            PNG_SIGNATURE,
            _tiny_png()[:-3],
            _tiny_png()[:20],
            _tiny_png()[:33],
        ],
        ids=["no-signature", "no-chunks", "truncated-iend", "truncated-chunk", "no-iend"],
    )
    def test_a_malformed_png_is_refused_and_records_nothing(self, png: bytes) -> None:
        with pytest.raises(ValueError, match="not a well-formed PNG"):
            embed_png_digest(png, _DIGEST_A)
        assert read_png_digest(png) is None


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_TEMPLATE = (
    '<html>\n<head>\n        <meta charset="utf-8">\n</head>\n'
    '<body>\n        <div id="canvas"></div>\n</body>\n</html>\n'
)


class TestAnnotateGeneratedHtml:
    def test_records_the_digest_and_wraps_only_the_canvas(self) -> None:
        html = _annotate_generated_html(_TEMPLATE, digest=_DIGEST_A)

        assert (
            '        <meta charset="utf-8">\n'
            f'        <meta name="gco-source-digest" content="{_DIGEST_A}">\n'
        ) in html
        assert (
            '        <div id="generated-artifact" style="display: inline-block; padding: 12px;'
            ' background: #fff;">\n'
            '          <div id="canvas"></div>\n'
            "        </div>\n"
        ) in html
        assert read_html_digests(html) == [_DIGEST_A]
        assert "Generated" not in html
        assert "commit" not in html

    def test_unrecognised_template_is_refused(self) -> None:
        """A pyflowchart template change must fail loudly, not silently drop the digest."""
        with pytest.raises(RuntimeError, match="no longer matches the annotator"):
            _annotate_generated_html("<html><body></body></html>", digest=_DIGEST_A)


def _write_charted_source(tmp_path: Path) -> Target:
    (tmp_path / "example.py").write_text(
        "def f(flag):\n    if flag:\n        return 1\n    return 2\n\n\n"
        "def g(items):\n    for item in items:\n        print(item)\n",
        encoding="utf-8",
    )
    return Target(source="example.py", function="f", title="Example flow")


class _FakePngRenderer:
    """Stand-in for ``_PlaywrightRenderer`` that writes a real PNG without Chromium."""

    def __init__(self, *, succeed: bool = True) -> None:
        self.succeed = succeed
        self.rendered: list[tuple[Path, Path]] = []
        self.closed = False

    def render(self, *, html_path: Path, png_path: Path) -> bool:
        self.rendered.append((html_path, png_path))
        if self.succeed:
            png_path.write_bytes(_tiny_png())
        return self.succeed

    def close(self) -> None:
        self.closed = True


class TestRenderOne:
    def test_html_only_render_removes_the_stale_png_and_records_the_digest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pyflowchart

        (tmp_path / "example.py").write_text("def f():\n    return True\n", encoding="utf-8")
        output_dir = tmp_path / "diagrams" / "code_diagrams"
        target = Target(source="example.py", function="f")
        _html, stale_png = artifact_paths(target, output_dir=output_dir)
        stale_png.parent.mkdir(parents=True)
        stale_png.write_bytes(b"older-png")

        class FakeFlowchart:
            @classmethod
            def from_code(cls, code: str, *, field: str, inner: bool) -> FakeFlowchart:
                assert "def f" in code
                assert field == "f"
                assert inner is True
                return cls()

            def flowchart(self) -> str:
                return "st=>start: Start"

        def fake_output_html(path: str, title: str, _dsl: str) -> None:
            assert title == "example.py::f"
            Path(path).write_text(_TEMPLATE, encoding="utf-8")

        monkeypatch.setattr(pyflowchart, "Flowchart", FakeFlowchart)
        monkeypatch.setattr(pyflowchart, "output_html", fake_output_html)

        result = _render_one(
            target=target,
            project_root=tmp_path,
            output_dir=output_dir,
            renderer=None,
            digest=_DIGEST_A,
        )

        assert result == RenderedTarget(
            target=target, html_path=result.html_path, png_path=None, digest=_DIGEST_A
        )
        assert not stale_png.exists()
        assert read_html_digests(result.html_path.read_text(encoding="utf-8")) == [_DIGEST_A]

    def test_node_names_do_not_depend_on_earlier_charts(self, tmp_path: Path) -> None:
        """pyflowchart counts node names process-wide; each chart restarts the count.

        Without the restart a chart drawn after others got different node names
        than the same chart drawn alone, so an incremental run and a full run
        wrote different bytes for unchanged code.
        """
        first = _write_charted_source(tmp_path)
        other = Target(source="example.py", function="g")
        output_dir = tmp_path / "diagrams" / "code_diagrams"

        def render(target: Target) -> bytes:
            result = _render_one(
                target=target,
                project_root=tmp_path,
                output_dir=output_dir,
                renderer=None,
                digest=_DIGEST_A,
            )
            return result.html_path.read_bytes()

        alone = render(first)
        render(other)
        assert render(first) == alone


class TestRenderOneWithRenderer:
    """``_render_one`` with a PNG renderer present (real pyflowchart, fake Playwright)."""

    def test_successful_png_render_records_the_digest(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A successful screenshot yields a PNG carrying the digest and a titled HTML page."""
        target = _write_charted_source(tmp_path)
        output_dir = tmp_path / "diagrams" / "code_diagrams"
        renderer = _FakePngRenderer()

        result = _render_one(
            target=target,
            project_root=tmp_path,
            output_dir=output_dir,
            renderer=renderer,
            digest=_DIGEST_A,
        )

        assert result.png_path == output_dir / "example.f.png"
        assert read_png_digest(result.png_path.read_bytes()) == _DIGEST_A
        assert renderer.rendered == [(output_dir / "example.f.html", output_dir / "example.f.png")]
        html = result.html_path.read_text(encoding="utf-8")
        assert "<title>Example flow</title>" in html
        assert read_html_digests(html) == [_DIGEST_A]
        assert all(line == line.rstrip() for line in html.splitlines())
        assert html.endswith("\n")
        out = capsys.readouterr().out
        assert "✓ PNG   diagrams/code_diagrams/example.f.png" in out
        assert "removed stale" not in out

    def test_failed_png_render_degrades_to_html_only(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A renderer that returns ``False`` leaves HTML in place and records no PNG."""
        target = _write_charted_source(tmp_path)
        output_dir = tmp_path / "diagrams" / "code_diagrams"

        result = _render_one(
            target=target,
            project_root=tmp_path,
            output_dir=output_dir,
            renderer=_FakePngRenderer(succeed=False),
            digest=_DIGEST_A,
        )

        assert result.png_path is None
        assert result.html_path.is_file()
        assert not (output_dir / "example.f.png").exists()
        assert "✓ PNG" not in capsys.readouterr().out


class TestRenderAll:
    """The batch owns exactly one renderer and always closes it."""

    def test_html_only_batch_never_creates_a_renderer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``render_png=False`` must not even attempt Playwright start-up."""
        target = _write_charted_source(tmp_path)
        monkeypatch.setattr(
            _renderer,
            "_make_png_renderer",
            lambda: pytest.fail("no renderer may be created for an HTML-only batch"),
        )

        results = render_all(
            targets=[target],
            project_root=tmp_path,
            output_dir=tmp_path / "diagrams" / "code_diagrams",
            render_png=False,
            digests={chart_key(target): _DIGEST_A},
        )

        assert [result.png_path for result in results] == [None]
        assert results[0].html_path.is_file()
        assert results[0].digest == _DIGEST_A

    def test_png_batch_shares_one_renderer_and_closes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every target in the batch reuses the same renderer, closed once at the end."""
        _write_charted_source(tmp_path)
        fake = _FakePngRenderer()
        monkeypatch.setattr(_renderer, "_make_png_renderer", lambda: fake)
        targets = [
            Target(source="example.py", function="f"),
            Target(source="example.py", function="g"),
        ]

        results = render_all(
            targets=targets,
            project_root=tmp_path,
            output_dir=tmp_path / "diagrams" / "code_diagrams",
            render_png=True,
            digests={chart_key(targets[0]): _DIGEST_A, chart_key(targets[1]): _DIGEST_B},
        )

        assert [result.png_path.name for result in results if result.png_path] == [
            "example.f.png",
            "example.g.png",
        ]
        assert [
            read_png_digest(result.png_path.read_bytes()) for result in results if result.png_path
        ] == [_DIGEST_A, _DIGEST_B]
        assert len(fake.rendered) == 2
        assert fake.closed

    def test_renderer_is_closed_even_when_a_target_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mid-batch exception still shuts the browser down."""
        fake = _FakePngRenderer()
        monkeypatch.setattr(_renderer, "_make_png_renderer", lambda: fake)
        target = Target(source="missing.py", function="f")

        with pytest.raises(FileNotFoundError):
            render_all(
                targets=[target],
                project_root=tmp_path,
                output_dir=tmp_path / "diagrams" / "code_diagrams",
                render_png=True,
                digests={chart_key(target): _DIGEST_A},
            )

        assert fake.closed
        assert fake.rendered == []


class TestOutputStemFor:
    """``_output_stem_for`` must mirror the source layout and survive the
    dotted-function edge case. ``Path.with_suffix`` treats ``.handler`` as
    a suffix and strips it, which is why the renderer hand-builds the stem.
    """

    def test_stem_mirrors_source_tree(self, tmp_path: Path) -> None:
        t = Target(source="lambda/example/handler.py", function="lambda_handler")
        stem = _output_stem_for(t, output_dir=tmp_path)
        assert stem == tmp_path / "lambda/example/handler.lambda_handler"

    def test_dotted_function_does_not_get_stripped(self, tmp_path: Path) -> None:
        t = Target(source="cli/main.py", function="cli.run")
        stem = _output_stem_for(t, output_dir=tmp_path)
        # Slug collapses the dot; ``.run`` must NOT be interpreted as a suffix.
        assert stem == tmp_path / "cli/main.cli_run"
        assert stem.name.endswith("cli_run")

    def test_artifact_paths_append_both_suffixes(self, tmp_path: Path) -> None:
        """Regression guard for the ``with_suffix`` bug that would have
        produced ``handler.html`` instead of ``handler.lambda_handler.html``."""
        t = Target(source="lambda/x/handler.py", function="lambda_handler")
        html_path, png_path = artifact_paths(t, output_dir=tmp_path)
        assert html_path == tmp_path / "lambda/x/handler.lambda_handler.html"
        assert png_path == tmp_path / "lambda/x/handler.lambda_handler.png"


class TestScreenshotScale:
    def test_small_diagram_is_not_resized(self) -> None:
        assert _screenshot_scale(2_000, 1_000) == 1.0

    def test_area_cap_applies_even_below_legacy_dimension_threshold(self) -> None:
        scale = _screenshot_scale(14_000, 14_000)
        assert 0 < scale < 1
        assert (14_000 * scale) * (14_000 * scale) <= 20_000_000

    def test_dimension_cap_applies_to_extremely_wide_diagrams(self) -> None:
        scale = _screenshot_scale(20_000, 1_000)
        assert 20_000 * scale <= 8_000


# ---------------------------------------------------------------------------
# Source markers
# ---------------------------------------------------------------------------


class TestMarkerBlock:
    def test_the_block_names_each_chart_and_the_command_and_nothing_else(
        self, tmp_path: Path
    ) -> None:
        targets = [
            Target(source="cli/jobs.py", function="JobManager.submit"),
            Target(source="cli/jobs.py", function="logs"),
        ]
        assert marker_block_lines(
            targets, project_root=tmp_path, output_dir=_output_dir(tmp_path)
        ) == [
            MARKER_BEGIN,
            "# Flowchart(s) generated from this file:",
            "#   * ``JobManager.submit`` -> ``diagrams/code_diagrams/cli/jobs.JobManager_submit.html``",
            "#     (PNG: ``diagrams/code_diagrams/cli/jobs.JobManager_submit.png``)",
            "#   * ``logs`` -> ``diagrams/code_diagrams/cli/jobs.logs.html``",
            "#     (PNG: ``diagrams/code_diagrams/cli/jobs.logs.png``)",
            "# After changing one of these functions, run "
            "``python diagrams/generate.py --code-only``.",
            MARKER_END,
        ]

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("import os\n", None),
            (f"{MARKER_BEGIN}\n# body\n{MARKER_END}\n", [MARKER_BEGIN, "# body", MARKER_END]),
            (f"{MARKER_END}\n{MARKER_BEGIN}\n", None),
            (f"{MARKER_BEGIN}\n{MARKER_BEGIN}\n{MARKER_END}\n", None),
            (f"{MARKER_BEGIN}\n{MARKER_END}\n{MARKER_END}\n", None),
        ],
        ids=["absent", "one", "reversed", "two-begins", "two-ends"],
    )
    def test_existing_block_is_read_only_when_well_formed(
        self, source: str, expected: list[str] | None
    ) -> None:
        assert existing_marker_block(source) == expected


class TestUpsertMarkers:
    """Insert once, then run again — the second pass must change nothing."""

    def test_ruff_format_failure_is_not_reported_as_generation_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        source = _write(tmp_path, "example.py", "def example():\n    return True\n")
        monkeypatch.setattr(
            _source_marker.subprocess,
            "run",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                subprocess.CalledProcessError(2, args[0])
            ),
        )
        with pytest.raises(subprocess.CalledProcessError):
            _ruff_format([source], project_root=tmp_path)

    @staticmethod
    def _upsert(root: Path, targets: list[Target]) -> list[Path]:
        return upsert_markers(targets, project_root=root, output_dir=_output_dir(root))

    def test_inserts_block_after_module_docstring_and_imports(self, tmp_path: Path) -> None:
        """With a docstring + real imports, the marker sits below the
        imports so ruff's import sorter doesn't treat it as a section
        boundary that forces reordering of surrounding import statements."""
        src_path = _write(
            tmp_path,
            "mymod/handler.py",
            '"""Handler docstring."""\n\nimport os\n\n\ndef f():\n    return os.getcwd()\n',
        )

        assert self._upsert(tmp_path, [Target(source="mymod/handler.py", function="f")]) == [
            src_path
        ]

        updated = src_path.read_text(encoding="utf-8")
        docstring_end = updated.index('"""Handler docstring."""') + len('"""Handler docstring."""')
        import_start = updated.index("import os")
        marker_start = updated.index(MARKER_BEGIN)
        def_start = updated.index("def f():")
        assert docstring_end < import_start < marker_start < def_start
        assert "Generated" not in updated

    def test_rerun_writes_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A current block is left alone, so ruff never runs again either."""
        src_path = _write(tmp_path, "mymod/handler.py", '"""Docstring."""\n\ndef f():\n    pass\n')
        target = Target(source="mymod/handler.py", function="f")
        self._upsert(tmp_path, [target])
        first = src_path.read_bytes()
        formatted: list[object] = []
        monkeypatch.setattr(_source_marker, "_ruff_format", lambda *a, **k: formatted.append(a))

        assert self._upsert(tmp_path, [target]) == []

        assert src_path.read_bytes() == first
        assert formatted == []
        assert first.decode().count(MARKER_BEGIN) == 1

    def test_handles_missing_docstring(self, tmp_path: Path) -> None:
        """Files without a module docstring still get a marker — at the top."""
        src_path = _write(tmp_path, "mymod/nodoc.py", "def f():\n    pass\n")
        self._upsert(tmp_path, [Target(source="mymod/nodoc.py", function="f")])
        updated = src_path.read_text(encoding="utf-8")
        marker_idx = updated.index(MARKER_BEGIN)
        assert marker_idx < updated.index("def f():")
        assert updated[:marker_idx].strip() == ""

    def test_collapses_multi_target_sources_into_one_block(self, tmp_path: Path) -> None:
        src_path = _write(
            tmp_path,
            "multi/handler.py",
            '"""Multi-handler docstring."""\n\ndef alpha():\n    pass\n\ndef beta():\n    pass\n',
        )
        self._upsert(
            tmp_path,
            [
                Target(source="multi/handler.py", function="alpha"),
                Target(source="multi/handler.py", function="beta"),
            ],
        )
        updated = src_path.read_text(encoding="utf-8")
        assert updated.count(MARKER_BEGIN) == 1
        assert "``alpha``" in updated
        assert "``beta``" in updated

    def test_marker_survives_future_imports_and_regular_imports(self, tmp_path: Path) -> None:
        src_path = _write(
            tmp_path,
            "mymod/fut.py",
            '"""Docstring."""\n\nfrom __future__ import annotations\n\n'
            "import os\n\n\ndef f():\n    return os.getcwd()\n",
        )
        self._upsert(tmp_path, [Target(source="mymod/fut.py", function="f")])
        updated = src_path.read_text(encoding="utf-8")
        future_idx = updated.index("from __future__ import annotations")
        import_idx = updated.index("import os")
        marker_idx = updated.index(MARKER_BEGIN)
        def_idx = updated.index("def f():")
        assert future_idx < import_idx < marker_idx < def_idx

    def test_an_out_of_date_block_is_replaced_below_the_imports(self, tmp_path: Path) -> None:
        """A block from an older generator (other text, other place) is moved, not duplicated."""
        src_path = _write(
            tmp_path,
            "mymod/handler.py",
            '"""Handler docstring."""\n'
            f"# <{SENTINEL}> BEGIN - stale\n"
            "# Generated at (UTC): 2026-01-01T00:00:00Z\n"
            f"# <{SENTINEL}> END\n"
            "\nimport os\n\n\ndef f():\n    return os.getcwd()\n",
        )
        target = Target(source="mymod/handler.py", function="f")
        self._upsert(tmp_path, [target])
        updated = src_path.read_text(encoding="utf-8")
        assert updated.count(f"# <{SENTINEL}> BEGIN") == 1
        assert updated.index("import os") < updated.index(MARKER_BEGIN)
        assert existing_marker_block(updated) == marker_block_lines(
            [target], project_root=tmp_path, output_dir=_output_dir(tmp_path)
        )


class TestUpdateFile:
    """The paths a normal regeneration never takes."""

    _BLOCK = [MARKER_BEGIN, "# Flowchart(s) generated from this file:", MARKER_END]

    def test_reinserting_an_identical_block_writes_nothing(self, tmp_path: Path) -> None:
        source_path = _write(tmp_path, "pkg/mod.py", "import os\n\n\ndef func():\n    return os\n")
        assert (
            _update_file(source_path=source_path, block_lines=self._BLOCK, project_root=tmp_path)
            is True
        )
        after_first = source_path.read_text(encoding="utf-8")
        assert (
            _update_file(source_path=source_path, block_lines=self._BLOCK, project_root=tmp_path)
            is False
        )
        assert source_path.read_text(encoding="utf-8") == after_first

    def test_a_file_that_is_only_imports_appends_at_the_end(self, tmp_path: Path) -> None:
        source_path = _write(tmp_path, "pkg/mod.py", "import os\nimport sys\n")
        _update_file(source_path=source_path, block_lines=self._BLOCK, project_root=tmp_path)
        marked = source_path.read_text(encoding="utf-8")
        assert marked.startswith("import os\nimport sys\n")
        assert SENTINEL in marked

    def test_a_prelude_with_no_trailing_newline_still_marks_up(self, tmp_path: Path) -> None:
        source_path = _write(tmp_path, "pkg/mod.py", "import os")
        _update_file(source_path=source_path, block_lines=self._BLOCK, project_root=tmp_path)
        assert SENTINEL in source_path.read_text(encoding="utf-8")

    def test_a_file_with_no_prelude_marks_at_the_top(self, tmp_path: Path) -> None:
        source_path = _write(tmp_path, "pkg/mod.py", "x = 1\n")
        _update_file(source_path=source_path, block_lines=self._BLOCK, project_root=tmp_path)
        assert source_path.read_text(encoding="utf-8").startswith(f"\n{MARKER_BEGIN}")

    def test_ruff_format_warns_and_returns_when_ruff_is_absent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Missing ruff degrades to a warning; generation still has to succeed."""
        monkeypatch.setitem(sys.modules, "ruff", None)
        real_import = builtins.__import__

        def _no_ruff(name: str, *args: object, **kwargs: object) -> object:
            if name == "ruff":
                raise ImportError("no ruff")
            return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(builtins, "__import__", _no_ruff)
        ran: list[object] = []
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))

        with pytest.warns(UserWarning, match="ruff is not installed"):
            _ruff_format([tmp_path / "pkg" / "mod.py"], project_root=tmp_path)

        assert ran == [], "ruff was invoked despite being unimportable"


class TestStripMarkers:
    """``strip_markers_from`` + ``strip_all_markers`` implement the cleanup path."""

    _MARKED = f'"""doc."""\n# <{SENTINEL}> BEGIN\n# <{SENTINEL}> END\n\ndef f():\n    pass\n'

    def test_strip_markers_from_removes_block(self) -> None:
        src = (
            '"""doc."""\n\nimport os\n\n'
            f"{MARKER_BEGIN}\n"
            "# Flowchart(s) generated from this file:\n"
            f"{MARKER_END}\n\n"
            "def f():\n    return os.getcwd()\n"
        )
        stripped = strip_markers_from(src)
        assert SENTINEL not in stripped
        # Run-away ``\n{4,}`` sequences collapse to two blank lines, the PEP 8
        # spacing ruff format keeps between top-level definitions.
        assert "\n\n\n\n" not in stripped

    def test_strip_markers_noop_when_absent(self) -> None:
        src = '"""doc."""\n\nimport os\n\ndef f():\n    return os.getcwd()\n'
        assert strip_markers_from(src) == src

    def test_strip_all_markers_walks_standard_roots(self, tmp_path: Path) -> None:
        """Every marker root is walked; bundle dirs and other paths are not."""
        walked = (
            "app.py",
            "cli/jobs.py",
            "gco/stacks/global_stack.py",
            "lambda/helm-installer/handler.py",
            "scripts/upgrade_validation/actions.py",
        )
        for relative in walked:
            _write(tmp_path, relative, self._MARKED)
        bundled = _write(tmp_path, "lambda/helm-installer-build/handler.py", self._MARKED)
        outside = _write(tmp_path, "tests/helper.py", self._MARKED)
        (tmp_path / "gco" / "odd.py").mkdir()

        assert strip_all_markers(tmp_path) == 5

        for relative in walked:
            assert SENTINEL not in (tmp_path / relative).read_text(encoding="utf-8")
        assert SENTINEL in bundled.read_text(encoding="utf-8")
        assert SENTINEL in outside.read_text(encoding="utf-8")

    def test_strip_all_markers_walks_a_checkout_whose_path_names_a_bundle(
        self, tmp_path: Path
    ) -> None:
        """The bundle skip applies inside the project, never to the checkout's own path."""
        root = tmp_path / "helm-installer-build" / "checkout"
        marked = _write(root, "gco/jobs.py", f"import os\n\n{MARKER_BEGIN}\n{MARKER_END}\n")
        bundled = _write(root, "lambda/helm-installer-build/copy.py", marked.read_text())
        assert strip_all_markers(root) == 1
        assert SENTINEL not in marked.read_text(encoding="utf-8")
        assert SENTINEL in bundled.read_text(encoding="utf-8")

    def test_a_bare_sentinel_mention_is_not_treated_as_a_block(self, tmp_path: Path) -> None:
        """Only a complete BEGIN/END block is strippable."""
        mentions = _write(
            tmp_path,
            "gco/prose.py",
            f'"""A module that merely talks about {SENTINEL} blocks."""\n\nimport os\n',
        )
        before = mentions.read_text(encoding="utf-8")
        assert strip_all_markers(tmp_path) == 0
        assert mentions.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# README index
# ---------------------------------------------------------------------------


class TestRenderReadme:
    """The index is a pure function of the catalogue."""

    def test_groups_by_top_level_then_directory(self, tmp_path: Path) -> None:
        rendered = _readme.render_readme(
            [
                Target(source="lambda/a/h.py", function="f"),
                Target(source="cli/commands/c.py", function="g", title="Command"),
                Target(source="lambda/b/h.py", function="f"),
                Target(source="app.py", function="main"),
            ],
            output_dir=tmp_path,
        )
        assert rendered.index("### `app.py/`") < rendered.index("### `cli/`")
        assert rendered.index("### `cli/`") < rendered.index("### `lambda/`")
        assert rendered.index("- **`lambda/a/`**") < rendered.index("- **`lambda/b/`**")
        assert "- **`./`**" in rendered
        assert (
            "  - Command &mdash; `cli/commands/c.py::g` &mdash; "
            "[HTML](./cli/commands/c.g.html) · [PNG](./cli/commands/c.g.png)"
        ) in rendered
        assert "  - `f` &mdash; `lambda/a/h.py::f` &mdash; [HTML](./lambda/a/h.f.html)" in rendered
        assert rendered.endswith("[PNG](./lambda/b/h.f.png)\n")

    def test_records_no_time_or_commit_and_documents_the_setup(self, tmp_path: Path) -> None:
        rendered = _readme.render_readme([], output_dir=tmp_path)
        assert "Generated at" not in rendered
        assert "commit:" not in rendered.lower()
        assert not re.search(r"\b[0-9a-f]{40}\b", rendered)
        assert "playwright install chromium" in rendered
        assert "python diagrams/generate.py --code-only" in rendered

    def test_write_readme_writes_only_when_the_index_changes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        targets = [Target(source="cli/alpha.py", function="f")]
        assert write_readme(targets, output_dir=tmp_path) is True
        assert f"Wrote {tmp_path / 'README.md'}" in capsys.readouterr().out
        assert (tmp_path / "README.md").read_text(encoding="utf-8") == _readme.render_readme(
            targets, output_dir=tmp_path
        )
        assert write_readme(targets, output_dir=tmp_path) is False
        assert capsys.readouterr().out == ""


class TestDirectoryReadmes:
    """Each chart directory's README is a pure function of the catalogue, like the index."""

    _TARGETS = [
        Target(source="app.py", function="main"),
        Target(source="lambda/b/h.py", function="f", title="B | handler"),
        Target(source="cli/c.py", function="K.run"),
        Target(source="lambda/a/deep/h.py", function="g"),
        Target(source="lambda/b/h.py", function="g"),
        Target(source="lambda/a/h.py", function="f", title="A handler"),
    ]

    @staticmethod
    def _intro(directory: str, to_project: str, to_catalogue: str) -> list[str]:
        return [
            f"# Code Flowcharts: `{directory}/`",
            "",
            _readme.GENERATED_NOTICE,
            "",
            "Control-flow diagrams of the charted functions under "
            f"[`{directory}/`]({to_project}{directory}/), generated from the source.",
            f"[`diagrams/code_diagrams/README.md`]({to_catalogue}README.md) indexes every chart "
            "and explains how the charts are regenerated and kept current.",
            "",
            "## Table of Contents",
            "",
        ]

    def test_every_directory_down_to_a_chart_is_listed_with_its_own_charts(self) -> None:
        directories = _readme.chart_directories(self._TARGETS)
        assert list(directories) == ["cli", "lambda", "lambda/a", "lambda/a/deep", "lambda/b"]
        assert directories["lambda"] == []
        assert [target.function for target in directories["lambda/b"]] == ["f", "g"]
        assert _readme.chart_directories(self._TARGETS[:1]) == {}

    def test_a_directory_of_charts_lists_each_with_its_source_and_files(
        self, tmp_path: Path
    ) -> None:
        rendered = _readme.render_directory_readmes(self._TARGETS, output_dir=tmp_path)
        assert list(rendered) == [
            tmp_path / directory / "README.md"
            for directory in ("cli", "lambda", "lambda/a", "lambda/a/deep", "lambda/b")
        ]
        assert rendered[tmp_path / "lambda" / "b" / "README.md"].split("\n") == [
            *self._intro("lambda/b", "../../../../", "../../"),
            "- [Charts](#charts)",
            "",
            "## Charts",
            "",
            "Each chart is an interactive HTML page and a PNG of the same diagram.",
            "",
            "| Chart | Source | Function | Files |",
            "|-------|--------|----------|-------|",
            "| B \\| handler | [`h.py`](../../../../lambda/b/h.py) | `f` "
            "| [HTML](h.f.html) · [PNG](h.f.png) |",
            "| `g` | [`h.py`](../../../../lambda/b/h.py) | `g` | [HTML](h.g.html) · [PNG](h.g.png) |",
            "",
        ]
        assert (
            "| `K.run` | [`c.py`](../../../cli/c.py) | `K.run` "
            "| [HTML](c.K_run.html) · [PNG](c.K_run.png) |"
        ) in rendered[tmp_path / "cli" / "README.md"]

    def test_a_directory_between_the_root_and_the_charts_lists_its_subdirectories(
        self, tmp_path: Path
    ) -> None:
        rendered = _readme.render_directory_readmes(self._TARGETS, output_dir=tmp_path)
        assert rendered[tmp_path / "lambda" / "README.md"].split("\n") == [
            *self._intro("lambda", "../../../", "../"),
            "- [Subdirectories](#subdirectories)",
            "",
            "## Subdirectories",
            "",
            "| Directory | Charts |",
            "|-----------|-------:|",
            "| [`a/`](a/README.md) | 2 |",
            "| [`b/`](b/README.md) | 2 |",
            "",
        ]
        both = rendered[tmp_path / "lambda" / "a" / "README.md"]
        assert "- [Charts](#charts)\n- [Subdirectories](#subdirectories)\n\n## Charts\n" in both
        assert both.endswith(
            "| A handler | [`h.py`](../../../../lambda/a/h.py) | `f` "
            "| [HTML](h.f.html) · [PNG](h.f.png) |\n"
            "\n"
            "## Subdirectories\n"
            "\n"
            "| Directory | Charts |\n"
            "|-----------|-------:|\n"
            "| [`deep/`](deep/README.md) | 1 |\n"
        )

    def test_the_index_carries_the_notice_that_marks_a_generated_readme(
        self, tmp_path: Path
    ) -> None:
        assert _readme.GENERATED_NOTICE in _readme.render_readme([], output_dir=tmp_path)

    def test_readmes_are_written_only_when_they_change(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        written = write_directory_readmes(self._TARGETS, output_dir=tmp_path)
        assert written == list(_readme.render_directory_readmes(self._TARGETS, output_dir=tmp_path))
        assert f"Wrote 5 chart directory README(s) under {tmp_path}" in capsys.readouterr().out
        assert write_directory_readmes(self._TARGETS, output_dir=tmp_path) == []
        assert capsys.readouterr().out == ""
        assert write_directory_readmes(self._TARGETS[:-1], output_dir=tmp_path) == [
            tmp_path / "lambda" / "README.md",
            tmp_path / "lambda" / "a" / "README.md",
        ]

    def test_only_a_generated_readme_without_charts_is_an_orphan(self, tmp_path: Path) -> None:
        targets = [Target(source="cli/alpha.py", function="f")]
        write_directory_readmes(targets, output_dir=tmp_path)
        index = _write(tmp_path, "README.md", _readme.render_readme(targets, output_dir=tmp_path))
        notice = f"# Old\n\n{_readme.GENERATED_NOTICE}\n"
        between = _write(tmp_path, "gco/README.md", notice)
        retired = _write(tmp_path, "gco/old/README.md", notice)
        by_hand = _write(tmp_path, "notes/README.md", "# Notes\n")
        assert _readme.orphaned_directory_readmes(targets, output_dir=tmp_path) == [
            between,
            retired,
        ]
        assert prune_orphaned_artifacts(targets=targets, output_dir=tmp_path) == [between, retired]
        assert not (tmp_path / "gco").exists()
        assert index.is_file() and by_hand.is_file()
        assert (tmp_path / "cli" / "README.md").is_file()


# ---------------------------------------------------------------------------
# Staleness
# ---------------------------------------------------------------------------


def _seed_catalogue(root: Path, targets: list[Target]) -> Path:
    """Lay out a current catalogue for ``targets`` whose sources exist under ``root``."""
    output_dir = _output_dir(root)
    output_dir.mkdir(parents=True, exist_ok=True)
    digests, problems = current_digests(root, targets)
    assert problems == {}
    for target in targets:
        html_path, png_path = artifact_paths(target, output_dir=output_dir)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(
            f"<html><head>{html_digest_meta(digests[chart_key(target)])}"
            f"<title>{target.page_title()}</title></head></html>\n",
            encoding="utf-8",
        )
        png_path.write_bytes(embed_png_digest(_tiny_png(), digests[chart_key(target)]))
    write_manifest(root, Manifest(renderer_version=RENDERER_VERSION, charts=digests))
    return output_dir


class TestAssessCharts:
    _TARGETS = [_CHARTED, Target(source="mod.py", function="Box.method", title="Box")]

    @pytest.fixture
    def root(self, tmp_path: Path) -> Path:
        _write(tmp_path, "mod.py", _SOURCE)
        _seed_catalogue(tmp_path, self._TARGETS)
        return tmp_path

    def _assess(self, root: Path, targets: list[Target] | None = None) -> generate.CatalogueState:
        return generate.assess_charts(
            project_root=root, output_dir=_output_dir(root), targets=targets or self._TARGETS
        )

    def test_a_current_catalogue_has_nothing_to_do(self, root: Path) -> None:
        state = self._assess(root)
        assert (state.manifest_problem, state.problems, state.stale, state.retired) == (
            None,
            {},
            {},
            [],
        )
        assert state.manifest == load_manifest(root)

    @staticmethod
    def _rewrite_html(root: Path, target: Target, old: str, new: str) -> None:
        html_path, _png = artifact_paths(target, output_dir=_output_dir(root))
        html_path.write_text(html_path.read_text(encoding="utf-8").replace(old, new))

    @pytest.mark.parametrize(
        ("edit", "reason"),
        [
            (
                lambda root, target: (root / "mod.py").write_text(
                    _SOURCE.replace("return None", "return False")
                ),
                "the code it draws changed",
            ),
            (
                lambda root, target: artifact_paths(target, output_dir=_output_dir(root))[
                    0
                ].unlink(),
                "its HTML is missing",
            ),
            (
                lambda root, target: TestAssessCharts._rewrite_html(
                    root, target, 'content="', 'content="0'
                ),
                "its HTML was rendered from other code",
            ),
            (
                lambda root, target: TestAssessCharts._rewrite_html(
                    root, target, "<title>", "<title>Old "
                ),
                "its HTML carries another title",
            ),
            (
                lambda root, target: artifact_paths(target, output_dir=_output_dir(root))[
                    1
                ].unlink(),
                "its PNG is missing",
            ),
            (
                lambda root, target: artifact_paths(target, output_dir=_output_dir(root))[
                    1
                ].write_bytes(embed_png_digest(_tiny_png(), _DIGEST_B)),
                "its PNG was rendered from other code",
            ),
        ],
        ids=["code", "html-missing", "html-digest", "html-title", "png-missing", "png-digest"],
    )
    def test_each_reason_a_chart_is_stale(
        self, root: Path, edit: Callable[[Path, Target], object], reason: str
    ) -> None:
        edit(root, _CHARTED)
        assert self._assess(root).stale == {"mod.py::charted": reason}

    def test_a_chart_without_a_manifest_entry_is_stale(self, root: Path) -> None:
        extra = Target(source="mod.py", function="helper")
        state = self._assess(root, [*self._TARGETS, extra])
        assert state.stale == {"mod.py::helper": "it has no entry in provenance.json"}

    def test_retired_entries_are_listed(self, root: Path) -> None:
        state = self._assess(root, [_CHARTED])
        assert state.retired == ["mod.py::Box.method"]
        assert state.stale == {}

    def test_a_chart_that_cannot_be_drawn_is_a_problem_not_stale(self, root: Path) -> None:
        state = self._assess(root, [*self._TARGETS, Target(source="mod.py", function="gone")])
        assert state.problems == {
            "mod.py::gone": "mod.py: 'gone' does not name a function or method"
        }
        assert state.stale == {}

    def test_without_a_manifest_every_chart_is_stale(self, root: Path) -> None:
        manifest_path(root).unlink()
        state = self._assess(root)
        assert state.manifest is None
        assert state.manifest_problem == "missing diagrams/code_diagrams/provenance.json"
        assert state.stale == dict.fromkeys(
            ("mod.py::charted", "mod.py::Box.method"), state.manifest_problem
        )
        assert state.retired == []

    def test_another_renderer_version_makes_every_chart_stale(self, root: Path) -> None:
        manifest = load_manifest(root)
        write_manifest(
            root, Manifest(renderer_version=RENDERER_VERSION + 1, charts=manifest.charts)
        )
        state = self._assess(root)
        assert state.manifest_problem == (
            f"provenance.json records renderer version {RENDERER_VERSION + 1} but the generator "
            f"is version {RENDERER_VERSION}, so every chart must be re-rendered"
        )
        assert set(state.stale) == {"mod.py::charted", "mod.py::Box.method"}


# ---------------------------------------------------------------------------
# Shared Lambda copies, retired markers and the allowed-marker set
# ---------------------------------------------------------------------------


class TestSyncSharedLambdaCopies:
    """The generator propagates canonical shared sources to their copies.

    ``upsert_markers`` rewrites the pyflowchart header inside canonical shared
    Lambda sources when their charts change; without this sync the checked-in
    copies were left one header behind — the exact drift
    ``tests/test_lambda_shared_sources.py`` rejects.
    """

    @staticmethod
    def _tree(tmp_path: Path) -> Path:
        for source_rel, target_rels in LAMBDA_SHARED_SOURCE_TARGETS.items():
            _write(tmp_path, source_rel, "# canonical v2\n")
            for target_rel in target_rels:
                _write(tmp_path, target_rel, "# stale v1\n")
        return tmp_path

    def test_drifted_copies_are_rewritten_to_canonical_bytes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._tree(tmp_path)
        generate._sync_shared_lambda_copies(root)
        for source_rel, target_rels in LAMBDA_SHARED_SOURCE_TARGETS.items():
            for target_rel in target_rels:
                assert (root / target_rel).read_bytes() == (root / source_rel).read_bytes()
        copies = sum(len(copies) for copies in LAMBDA_SHARED_SOURCE_TARGETS.values())
        assert f"Refreshed {copies} shared Lambda copies." in capsys.readouterr().out

    def test_one_drifted_copy_is_reported_in_the_singular(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = self._tree(tmp_path)
        generate._sync_shared_lambda_copies(root)
        capsys.readouterr()
        canonical, copies = next(iter(LAMBDA_SHARED_SOURCE_TARGETS.items()))
        (root / copies[0]).write_bytes(b"# drifted\n")
        generate._sync_shared_lambda_copies(root)
        assert "Refreshed 1 shared Lambda copy." in capsys.readouterr().out
        assert (root / copies[0]).read_bytes() == (root / canonical).read_bytes()

    def test_identical_copies_are_left_untouched(self, tmp_path: Path) -> None:
        root = self._tree(tmp_path)
        generate._sync_shared_lambda_copies(root)
        stats = {
            target_rel: (root / target_rel).stat().st_mtime_ns
            for target_rels in LAMBDA_SHARED_SOURCE_TARGETS.values()
            for target_rel in target_rels
        }
        generate._sync_shared_lambda_copies(root)
        for target_rel, mtime in stats.items():
            assert (root / target_rel).stat().st_mtime_ns == mtime, target_rel

    def test_missing_canonical_or_consumer_directory_is_skipped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        generate._sync_shared_lambda_copies(tmp_path)
        canonical, copies = next(iter(LAMBDA_SHARED_SOURCE_TARGETS.items()))
        _write(tmp_path, canonical, "# canonical\n")
        generate._sync_shared_lambda_copies(tmp_path)
        for copy in copies:
            assert not (tmp_path / copy).exists()
        assert "Synced shared copy" not in capsys.readouterr().out


class TestPruneRetiredMarkers:
    """Only genuinely retired sources lose their marker blocks."""

    _MARKED = (
        '"""Example."""\n\n'
        f"{MARKER_BEGIN}\n"
        "# Flowchart(s) generated from this file:\n"
        "#   * ``f`` -> ``diagrams/code_diagrams/x.f.html``\n"
        "#     (PNG: ``diagrams/code_diagrams/x.f.png``)\n"
        f"{MARKER_END}\n"
        "\n"
        "def f():\n    return True\n"
    )

    def test_retired_source_is_stripped(self, tmp_path: Path) -> None:
        retired = _write(tmp_path, "cli/retired.py", self._MARKED)
        assert generate.prune_retired_markers(tmp_path, charted=set()) == 1
        assert SENTINEL not in retired.read_text(encoding="utf-8")

    def test_charted_source_is_left_untouched(self, tmp_path: Path) -> None:
        charted = _write(tmp_path, "cli/charted.py", self._MARKED)
        before = charted.read_bytes()
        assert generate.prune_retired_markers(tmp_path, charted={"cli/charted.py"}) == 0
        assert charted.read_bytes() == before

    def test_shared_lambda_copies_survive(self, tmp_path: Path) -> None:
        """The copies are legitimate marker carriers, not retired sources."""
        canonical = "lambda/proxy-shared/proxy_utils.py"
        _write(tmp_path, canonical, self._MARKED)
        copy_paths = [
            _write(tmp_path, copy, self._MARKED) for copy in LAMBDA_SHARED_SOURCE_TARGETS[canonical]
        ]
        allowed = generate.marker_allowed_sources([Target(source=canonical, function="f")])
        assert generate.prune_retired_markers(tmp_path, charted=allowed) == 0
        for path in copy_paths:
            assert SENTINEL in path.read_text(encoding="utf-8")

    def test_packaged_build_trees_and_outside_paths_are_skipped(self, tmp_path: Path) -> None:
        vendored = _write(tmp_path, "lambda/kubectl-applier-simple-build/vendored.py", self._MARKED)
        outside = _write(tmp_path, "tests/helper.py", self._MARKED)
        (tmp_path / "gco" / "odd.py").mkdir(parents=True)
        before = (vendored.read_bytes(), outside.read_bytes())
        assert generate.prune_retired_markers(tmp_path, charted=set()) == 0
        assert (vendored.read_bytes(), outside.read_bytes()) == before

    def test_retired_script_source_is_stripped(self, tmp_path: Path) -> None:
        retired = _write(tmp_path, "scripts/live_release_validation/retired.py", self._MARKED)
        assert generate.prune_retired_markers(tmp_path, charted=set()) == 1
        assert SENTINEL not in retired.read_text(encoding="utf-8")

    def test_only_the_marker_roots_are_walked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pruning never descends into .venv, node_modules or .worktrees."""
        retired = _write(tmp_path, "gco/retired.py", self._MARKED)
        _write(tmp_path, ".venv/lib/site.py", self._MARKED)
        _write(tmp_path, ".worktrees/other/cli/retired.py", self._MARKED)
        walked: list[Path] = []
        original_rglob = Path.rglob

        def recording_rglob(self: Path, pattern: str, **kwargs: Any) -> Iterator[Path]:
            walked.append(self)
            return original_rglob(self, pattern, **kwargs)

        monkeypatch.setattr(Path, "rglob", recording_rglob)
        assert generate.prune_retired_markers(tmp_path, charted=set()) == 1
        assert SENTINEL not in retired.read_text(encoding="utf-8")
        allowed = {tmp_path / root for root in _source_marker.MARKER_SOURCE_ROOTS}
        assert walked and set(walked) <= allowed

    def test_a_checkout_under_a_build_directory_is_still_pruned(self, tmp_path: Path) -> None:
        root = tmp_path / "workspace" / "gco-build"
        retired = _write(root, "cli/retired.py", self._MARKED)
        assert generate.prune_retired_markers(root, charted=set()) == 1
        assert SENTINEL not in retired.read_text(encoding="utf-8")

    def test_unmarked_sources_and_bare_mentions_are_never_rewritten(self, tmp_path: Path) -> None:
        plain = _write(tmp_path, "cli/plain.py", "def f():\n    return True\n")
        prose = _write(tmp_path, "cli/prose.py", f'"""Talks about {SENTINEL} blocks."""\n')
        before = (plain.read_bytes(), prose.read_bytes())
        assert generate.prune_retired_markers(tmp_path, charted=set()) == 0
        assert (plain.read_bytes(), prose.read_bytes()) == before


class TestMarkerAllowedSources:
    """The generator and the contract checker must agree on marker carriers."""

    def test_charted_canonical_pulls_in_its_copies(self) -> None:
        canonical, copies = next(iter(LAMBDA_SHARED_SOURCE_TARGETS.items()))
        allowed = generate.marker_allowed_sources([Target(source=canonical, function="f")])
        assert canonical in allowed
        assert set(copies) <= allowed

    def test_uncharted_canonical_contributes_nothing(self) -> None:
        allowed = generate.marker_allowed_sources([Target(source="cli/unrelated.py", function="f")])
        assert allowed == {"cli/unrelated.py"}


class TestPruneOrphanedArtifacts:
    def test_untracked_artifacts_and_their_empty_directories_are_removed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Only ``.html``/``.png`` files without a target go; everything else survives."""
        output_dir = _output_dir(tmp_path)
        keep = Target(source="cli/alpha.py", function="f")
        kept_html, kept_png = artifact_paths(keep, output_dir=output_dir)
        kept_html.parent.mkdir(parents=True)
        kept_html.write_text("<html></html>", encoding="utf-8")
        kept_png.write_bytes(_tiny_png())
        orphan_dir = output_dir / "gco" / "old"
        orphan_dir.mkdir(parents=True)
        orphan_html = orphan_dir / "old.f.html"
        orphan_png = orphan_dir / "old.f.png"
        orphan_html.write_text("<html></html>", encoding="utf-8")
        orphan_png.write_bytes(_tiny_png())
        readme = output_dir / "README.md"
        readme.write_text("# index\n", encoding="utf-8")
        pycache = output_dir / "__pycache__"
        pycache.mkdir()

        removed = prune_orphaned_artifacts(targets=[keep], output_dir=output_dir)

        assert sorted(removed) == [orphan_html, orphan_png]
        assert kept_html.is_file() and kept_png.is_file() and readme.is_file()
        assert not (output_dir / "gco").exists()
        assert pycache.is_dir()
        out = capsys.readouterr().out
        assert "removed obsolete artifact gco/old/old.f.html" in out

    def test_current_catalogue_is_left_untouched(self, tmp_path: Path) -> None:
        keep = Target(source="cli/alpha.py", function="f")
        html_path, _png = artifact_paths(keep, output_dir=_output_dir(tmp_path))
        html_path.parent.mkdir(parents=True)
        html_path.write_text("<html></html>", encoding="utf-8")
        assert prune_orphaned_artifacts(targets=[keep], output_dir=_output_dir(tmp_path)) == []
        assert html_path.is_file()


# ---------------------------------------------------------------------------
# The Playwright wrapper (no browser is ever launched)
# ---------------------------------------------------------------------------


class _FakeLocator:
    """Minimal ``playwright.sync_api.Locator`` double."""

    def __init__(
        self,
        box: dict[str, float] | None = None,
        *,
        screenshot_error: Exception | None = None,
    ) -> None:
        self.box = box
        self.screenshot_error = screenshot_error
        self.evaluate_calls: list[object] = []
        self.screenshots: list[str] = []

    def bounding_box(self) -> dict[str, float] | None:
        return self.box

    def evaluate(self, script: str, arg: object) -> None:
        self.evaluate_calls.append(arg)

    def screenshot(self, *, path: str) -> None:
        if self.screenshot_error is not None:
            raise self.screenshot_error
        Path(path).write_bytes(_tiny_png())
        self.screenshots.append(path)


class _FakePage:
    """Minimal ``playwright.sync_api.Page`` double."""

    def __init__(
        self,
        *,
        svg: _FakeLocator,
        artifact: _FakeLocator,
        wait_error: Exception | None = None,
    ) -> None:
        self.locators = {"#canvas svg": svg, "#generated-artifact": artifact}
        self.wait_error = wait_error
        self.visited: list[str] = []
        self.waits: list[int] = []
        self.closed = False

    def goto(self, url: str) -> None:
        self.visited.append(url)

    def wait_for_function(self, expression: str, *, timeout: int) -> None:
        if self.wait_error is not None:
            raise self.wait_error

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.waits.append(milliseconds)

    def locator(self, selector: str) -> _FakeLocator:
        return self.locators[selector]

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    """Minimal ``playwright.sync_api.Browser`` double."""

    def __init__(self, page: _FakePage, *, close_error: Exception | None = None) -> None:
        self.page = page
        self.close_error = close_error
        self.closed = False

    def new_page(self, **_kwargs: object) -> _FakePage:
        return self.page

    def close(self) -> None:
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


class _FakeDriver:
    """Minimal ``sync_playwright().start()`` handle double."""

    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


def _renderer_with(browser: _FakeBrowser, driver: _FakeDriver | None = None) -> Any:
    """Build a ``_PlaywrightRenderer`` around fakes without running ``__init__``."""
    renderer: Any = object.__new__(_PlaywrightRenderer)
    renderer._browser = browser
    renderer._pw = driver if driver is not None else _FakeDriver()
    return renderer


class TestRequirePyflowchart:
    def test_installed_pyflowchart_passes_silently(self) -> None:
        _require_pyflowchart()

    def test_missing_pyflowchart_exits_with_an_install_hint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "pyflowchart", None)
        with pytest.raises(SystemExit) as excinfo:
            _require_pyflowchart()
        message = str(excinfo.value.code)
        assert "pyflowchart is not installed" in message
        assert "pip install -e '.[diagrams]'" in message


class TestPlaywrightRenderer:
    """``render``/``close`` driven through fakes; Chromium is never started."""

    @staticmethod
    def _paths(tmp_path: Path) -> tuple[Path, Path]:
        html_path = tmp_path / "example.f.html"
        html_path.write_text("<html></html>", encoding="utf-8")
        return html_path, tmp_path / "example.f.png"

    def test_small_diagram_is_screenshotted_at_native_size(self, tmp_path: Path) -> None:
        svg = _FakeLocator({"x": 0, "y": 0, "width": 1_200, "height": 800})
        artifact = _FakeLocator()
        page = _FakePage(svg=svg, artifact=artifact)
        renderer = _renderer_with(_FakeBrowser(page))
        html_path, png_path = self._paths(tmp_path)

        assert renderer.render(html_path=html_path, png_path=png_path) is True

        assert page.visited == [html_path.absolute().as_uri()]
        assert svg.evaluate_calls == []
        assert page.waits == [500]
        assert artifact.screenshots == [str(png_path)]
        assert page.closed

    def test_missing_bounding_box_falls_back_to_native_size(self, tmp_path: Path) -> None:
        svg = _FakeLocator(None)
        page = _FakePage(svg=svg, artifact=_FakeLocator())
        renderer = _renderer_with(_FakeBrowser(page))
        html_path, png_path = self._paths(tmp_path)

        assert renderer.render(html_path=html_path, png_path=png_path) is True
        assert svg.evaluate_calls == []
        assert png_path.is_file()

    def test_oversized_diagram_is_shrunk_before_the_screenshot(self, tmp_path: Path) -> None:
        svg = _FakeLocator({"x": 0, "y": 0, "width": 20_000, "height": 1_000})
        page = _FakePage(svg=svg, artifact=_FakeLocator())
        renderer = _renderer_with(_FakeBrowser(page))
        html_path, png_path = self._paths(tmp_path)

        assert renderer.render(html_path=html_path, png_path=png_path) is True

        assert svg.evaluate_calls == [
            {
                "sourceWidth": 20_000,
                "sourceHeight": 1_000,
                "width": pytest.approx(8_000),
                "height": pytest.approx(400),
            }
        ]
        assert page.waits == [500, 100]

    def test_timeout_degrades_to_html_only_with_a_warning(self, tmp_path: Path) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        artifact = _FakeLocator()
        page = _FakePage(
            svg=_FakeLocator(), artifact=artifact, wait_error=PlaywrightTimeout("no svg after 30s")
        )
        renderer = _renderer_with(_FakeBrowser(page))
        html_path, png_path = self._paths(tmp_path)

        with pytest.warns(UserWarning, match=r"timed out rendering .*example.f.html"):
            assert renderer.render(html_path=html_path, png_path=png_path) is False

        assert artifact.screenshots == []
        assert not png_path.exists()
        assert page.closed

    def test_screenshot_failure_degrades_to_html_only_with_a_warning(self, tmp_path: Path) -> None:
        from playwright.sync_api import Error as PlaywrightError

        artifact = _FakeLocator(screenshot_error=PlaywrightError("Unable to capture screenshot"))
        page = _FakePage(
            svg=_FakeLocator({"x": 0, "y": 0, "width": 10, "height": 10}), artifact=artifact
        )
        renderer = _renderer_with(_FakeBrowser(page))
        html_path, png_path = self._paths(tmp_path)

        with pytest.warns(UserWarning, match=r"could not screenshot .*max size.*Unable to capture"):
            assert renderer.render(html_path=html_path, png_path=png_path) is False

        assert not png_path.exists()
        assert page.closed

    def test_close_shuts_the_browser_then_the_driver(self) -> None:
        driver = _FakeDriver()
        browser = _FakeBrowser(_FakePage(svg=_FakeLocator(), artifact=_FakeLocator()))
        _renderer_with(browser, driver).close()
        assert browser.closed
        assert driver.stopped

    def test_close_stops_the_driver_even_if_the_browser_refuses_to_close(self) -> None:
        driver = _FakeDriver()
        browser = _FakeBrowser(
            _FakePage(svg=_FakeLocator(), artifact=_FakeLocator()),
            close_error=RuntimeError("browser gone"),
        )
        with pytest.raises(RuntimeError, match="browser gone"):
            _renderer_with(browser, driver).close()
        assert driver.stopped


class TestMakePngRenderer:
    def test_missing_playwright_warns_and_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _no_playwright(self: object) -> None:
            raise ImportError("No module named 'playwright'")

        monkeypatch.setattr(_PlaywrightRenderer, "__init__", _no_playwright)

        with pytest.warns(UserWarning, match="Playwright not installed"):
            assert _make_png_renderer() is None

    def test_available_playwright_returns_the_renderer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_PlaywrightRenderer, "__init__", lambda self: None)
        assert isinstance(_make_png_renderer(), _PlaywrightRenderer)


class TestFilterTargets:
    _A = Target(source="cli/a.py", function="f")
    _B = Target(source="gco/b.py", function="g")
    _C = Target(source="lambda/c.py", function="h")

    def test_requested_targets_are_returned_in_catalogue_order(self) -> None:
        selected = generate._filter_targets(
            [self._A, self._B, self._C], ["lambda/c.py:h", "cli/a.py:f"]
        )
        assert selected == [self._A, self._C]

    def test_no_request_selects_a_copy_of_the_whole_catalogue(self) -> None:
        catalogue = [self._A, self._B]
        selected = generate._filter_targets(catalogue, None)
        assert selected == catalogue
        assert selected is not catalogue

    def test_unknown_targets_abort(self) -> None:
        with pytest.raises(
            SystemExit, match=r"Unknown target\(s\): \['cli/a.py:nope', 'zzz.py:f'\]"
        ):
            generate._filter_targets([self._A], ["cli/a.py:nope", "zzz.py:f", "cli/a.py:f"])


# ---------------------------------------------------------------------------
# main(): the CLI end to end against a throwaway repository
# ---------------------------------------------------------------------------


class _FakeRepo:
    """A throwaway project layout that ``main()`` can regenerate end to end.

    ``main()`` derives both the project root and the output directory from the
    generator module's ``__file__``, so that global is pointed into ``tmp_path``
    and the catalogue is swapped for tiny charted sources. ``subprocess.run``
    allows ``ruff format`` only (recorded, not run), so any Git call fails the
    test. PNG rendering goes through an injected :class:`_FakePngRenderer`;
    when none is injected the run behaves as if Playwright were unavailable.
    """

    ALPHA = Target(source="cli/alpha.py", function="f")
    ALPHA_G = Target(source="cli/alpha.py", function="g")
    BETA = Target(source="lambda/beta/handler.py", function="handler", title="Beta handler")
    SOURCES = {
        "cli/alpha.py": (
            "import os\n\n\ndef f(flag):\n    if flag:\n"
            "        return os.getcwd()\n    return None\n\n\n"
            "def g(flag):\n    return not flag\n"
        ),
        "lambda/beta/handler.py": (
            '"""Beta Lambda."""\n\n\ndef handler(event):\n'
            "    for item in event:\n        print(item)\n    return True\n"
        ),
    }

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch
        self.root = tmp_path / "repo"
        self.output_dir = _output_dir(self.root)
        self.output_dir.mkdir(parents=True)
        for relative, body in self.SOURCES.items():
            _write(self.root, relative, body)
        self.ruff_calls: list[list[str]] = []
        self.png_renderer: _FakePngRenderer | None = None
        self.png_renderer_requested = False
        monkeypatch.setattr(generate, "__file__", str(self.output_dir / "generate.py"))
        self.use_targets([self.ALPHA, self.BETA])
        monkeypatch.setattr(subprocess, "run", self._fake_run)
        monkeypatch.setattr(_renderer, "_make_png_renderer", self._make_png_renderer)

    def use_targets(self, targets: list[Target]) -> None:
        """Swap the catalogue seen by both the generator and the contract."""
        self.monkeypatch.setattr(generate, "TARGETS", targets)
        self.monkeypatch.setattr(importlib.import_module("diagrams.generate"), "TARGETS", targets)

    def _fake_run(self, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if args[1:4] == ["-m", "ruff", "format"]:
            self.ruff_calls.append(args)
            return subprocess.CompletedProcess(args, 0)
        raise AssertionError(f"unexpected subprocess: {args}")

    def _make_png_renderer(self) -> _FakePngRenderer | None:
        self.png_renderer_requested = True
        return self.png_renderer

    def edit(self, relative: str, old: str, new: str) -> None:
        path = self.root / relative
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")

    def artifact(self, target: Target, suffix: str) -> Path:
        html_path, png_path = artifact_paths(target, output_dir=self.output_dir)
        return html_path if suffix == "html" else png_path

    def manifest(self) -> dict[str, str]:
        return load_manifest(self.root).charts

    def snapshot(self) -> dict[Path, tuple[bytes, int]]:
        return {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.root.rglob("*")
            if path.is_file()
        }

    def contract_issues(self) -> list[str]:
        contract = importlib.import_module("diagrams.generate")
        return list(
            contract.check_diagram_contract(self.root, infra=False, api=False, reference=False)
        )

    def run(self, *argv: str, png: bool = True) -> None:
        self.png_renderer = _FakePngRenderer() if png else None
        self.png_renderer_requested = False
        self.ruff_calls.clear()
        self.monkeypatch.setattr(sys, "argv", ["generate.py", *argv])
        generate.main()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeRepo:
    return _FakeRepo(tmp_path, monkeypatch)


def _rendered(repo: _FakeRepo) -> list[Target]:
    """Targets the last run drew a PNG for, in order."""
    assert repo.png_renderer is not None
    paths = {repo.artifact(t, "png"): t for t in generate.TARGETS}
    return [paths[png] for _html, png in repo.png_renderer.rendered]


class TestMainCli:
    """``main()`` end to end: flags, incremental selection, and every output it owns."""

    def test_require_png_with_skip_png_is_a_usage_error(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as excinfo:
            repo.run("--require-png", "--skip-png")
        assert excinfo.value.code == 2
        assert "--require-png cannot be combined with --skip-png" in capsys.readouterr().err
        assert not manifest_path(repo.root).exists()

    def test_strip_markers_only_strips_and_exits(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        alpha = repo.root / "cli" / "alpha.py"
        alpha.write_text(f"import os\n\n{MARKER_BEGIN}\n{MARKER_END}\n\ndef f(flag):\n    pass\n")

        repo.run("--strip-markers")

        out = capsys.readouterr().out
        assert "✅ Stripped markers from 1 file(s)." in out
        assert SENTINEL not in alpha.read_text(encoding="utf-8")
        assert not repo.png_renderer_requested
        assert not manifest_path(repo.root).exists()
        assert not (repo.output_dir / "README.md").exists()

    def test_a_first_run_writes_everything_and_a_rerun_writes_nothing(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """HTML, PNG, markers, manifest and index, with no stamp anywhere; then a no-op."""
        orphan = repo.output_dir / "gco" / "retired.f.html"
        orphan.parent.mkdir(parents=True)
        orphan.write_text("<html></html>", encoding="utf-8")

        repo.run("--require-png")

        out = capsys.readouterr().out
        assert "Mode         : incremental" in out
        assert "Targets      : 2 of 2 selected" in out
        assert "Every chart is stale: missing diagrams/code_diagrams/provenance.json" in out
        assert "✅ Code flowchart generation complete!" in out
        digests, _ = current_digests(repo.root, [repo.ALPHA, repo.BETA])
        for target in (repo.ALPHA, repo.BETA):
            html = repo.artifact(target, "html").read_text(encoding="utf-8")
            assert read_html_digests(html) == [digests[chart_key(target)]]
            assert "Generated" not in html
            png = repo.artifact(target, "png").read_bytes()
            assert read_png_digest(png) == digests[chart_key(target)]
            source = (repo.root / target.source).read_text(encoding="utf-8")
            assert existing_marker_block(source) == marker_block_lines(
                [target], project_root=repo.root, output_dir=repo.output_dir
            )
        assert repo.png_renderer is not None and repo.png_renderer.closed
        assert not orphan.exists() and not orphan.parent.exists()
        assert repo.manifest() == digests
        assert load_manifest(repo.root).renderer_version == RENDERER_VERSION
        assert (repo.output_dir / "README.md").read_text(encoding="utf-8") == (
            _readme.render_readme([repo.ALPHA, repo.BETA], output_dir=repo.output_dir)
        )
        assert {
            path: path.read_text(encoding="utf-8")
            for path in repo.output_dir.rglob("README.md")
            if path.parent != repo.output_dir
        } == _readme.render_directory_readmes([repo.ALPHA, repo.BETA], output_dir=repo.output_dir)
        assert len(repo.ruff_calls) == 1
        assert set(repo.ruff_calls[0][5:]) == set(repo.SOURCES)
        assert repo.contract_issues() == []

        before = repo.snapshot()
        repo.run("--require-png")

        out = capsys.readouterr().out
        assert "Targets      : 0 of 2 selected" in out
        assert "✅ Every chart is already current; nothing to re-render." in out
        assert not repo.png_renderer_requested
        assert repo.ruff_calls == []
        assert repo.snapshot() == before

    def test_editing_one_charted_function_re_renders_that_chart_alone(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Its sibling in the same file, the other file, the marker and the index stay put."""
        repo.use_targets([repo.ALPHA, repo.ALPHA_G, repo.BETA])
        repo.run()
        before = repo.snapshot()
        manifest = repo.manifest()
        capsys.readouterr()

        repo.edit("cli/alpha.py", "return not flag", "return flag is None")
        repo.run()

        out = capsys.readouterr().out
        assert "Targets      : 1 of 3 selected" in out
        assert "     - cli/alpha.py::g (the code it draws changed)" in out
        assert _rendered(repo) == [repo.ALPHA_G]
        after = repo.snapshot()
        changed = {path for path in after if after[path] != before.get(path)}
        assert changed == {
            repo.root / "cli" / "alpha.py",
            repo.artifact(repo.ALPHA_G, "html"),
            repo.artifact(repo.ALPHA_G, "png"),
            manifest_path(repo.root),
        }
        assert {k: v for k, v in repo.manifest().items() if k != "cli/alpha.py::g"} == {
            k: v for k, v in manifest.items() if k != "cli/alpha.py::g"
        }
        assert repo.ruff_calls == []
        assert repo.contract_issues() == []

    def test_edits_outside_charted_code_re_render_nothing(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Comments, formatting, imports and new functions leave every chart current."""
        repo.run()
        capsys.readouterr()
        repo.edit("cli/alpha.py", "    if flag:\n", "    # Why.\n\n    if (flag):  # really\n")
        repo.edit("cli/alpha.py", "import os\n", "import os\nimport sys\n")
        repo.edit(
            "lambda/beta/handler.py", "def handler", "def helper():\n    return 1\n\n\ndef handler"
        )
        sources = {
            path: path.read_bytes()
            for path in (repo.root / "cli/alpha.py", repo.root / "lambda/beta/handler.py")
        }
        before = repo.snapshot()

        repo.run()

        assert "nothing to re-render" in capsys.readouterr().out
        assert not repo.png_renderer_requested
        assert repo.snapshot() == before
        assert {path: path.read_bytes() for path in sources} == sources
        assert repo.contract_issues() == []

    def test_charting_another_function_of_a_charted_file_draws_only_the_new_chart(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The file's marker gains a line; its existing chart is not re-rendered."""
        repo.run()
        alpha_artifacts = {s: repo.artifact(repo.ALPHA, s).read_bytes() for s in ("html", "png")}
        capsys.readouterr()
        repo.use_targets([repo.ALPHA, repo.ALPHA_G, repo.BETA])

        repo.run()

        assert (
            "     - cli/alpha.py::g (it has no entry in provenance.json)" in capsys.readouterr().out
        )
        assert _rendered(repo) == [repo.ALPHA_G]
        assert {s: repo.artifact(repo.ALPHA, s).read_bytes() for s in ("html", "png")} == (
            alpha_artifacts
        )
        source = (repo.root / "cli" / "alpha.py").read_text(encoding="utf-8")
        assert "``g`` -> ``diagrams/code_diagrams/cli/alpha.g.html``" in source
        assert repo.ruff_calls != []
        assert repo.contract_issues() == []

    def test_retiring_a_chart_removes_its_artifacts_marker_line_and_entry(
        self, repo: _FakeRepo
    ) -> None:
        repo.use_targets([repo.ALPHA, repo.ALPHA_G, repo.BETA])
        repo.run()
        repo.use_targets([repo.ALPHA, repo.BETA])

        repo.run()

        assert _rendered(repo) == []
        assert not repo.artifact(repo.ALPHA_G, "html").exists()
        assert not repo.artifact(repo.ALPHA_G, "png").exists()
        assert "cli/alpha.py::g" not in repo.manifest()
        assert "``g``" not in (repo.root / "cli" / "alpha.py").read_text(encoding="utf-8")
        assert repo.contract_issues() == []

    def test_retiring_the_last_chart_of_a_directory_removes_the_directory(
        self, repo: _FakeRepo
    ) -> None:
        """Its generated README goes with its artifacts, so nothing keeps the directory."""
        repo.run()
        assert (repo.output_dir / "lambda" / "beta" / "README.md").is_file()
        repo.use_targets([repo.ALPHA])
        repo.run()
        assert not (repo.output_dir / "lambda").exists()
        assert (repo.output_dir / "cli" / "README.md").is_file()
        assert repo.contract_issues() == []

    def test_an_artifact_from_other_code_is_re_rendered(self, repo: _FakeRepo) -> None:
        """A PNG or HTML left behind by a bad merge is caught by its embedded digest."""
        repo.run()
        repo.artifact(repo.BETA, "png").write_bytes(embed_png_digest(_tiny_png(), _DIGEST_B))
        assert any("its PNG was rendered from other code" in i for i in repo.contract_issues())

        repo.run()

        assert _rendered(repo) == [repo.BETA]
        assert repo.contract_issues() == []

    def test_a_renderer_version_bump_re_renders_every_chart(
        self, repo: _FakeRepo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo.run()
        capsys.readouterr()
        monkeypatch.setattr(generate, "RENDERER_VERSION", RENDERER_VERSION + 1)

        repo.run()

        assert "Every chart is stale: provenance.json records renderer version" in (
            capsys.readouterr().out
        )
        assert _rendered(repo) == [repo.ALPHA, repo.BETA]
        assert load_manifest(repo.root).renderer_version == RENDERER_VERSION + 1

    def test_skip_png_writes_html_only_and_removes_stale_pngs(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stale = repo.artifact(repo.ALPHA, "png")
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b"older-png")

        repo.run("--skip-png", png=False)

        out = capsys.readouterr().out
        assert not repo.png_renderer_requested
        assert "removed stale diagrams/code_diagrams/cli/alpha.f.png" in out
        assert not stale.exists()
        assert repo.artifact(repo.BETA, "html").is_file()
        assert not repo.artifact(repo.BETA, "png").exists()
        assert "cli/alpha.py::f (its PNG is missing)" in "\n".join(repo.contract_issues())

        repo.run()

        assert _rendered(repo) == [repo.ALPHA, repo.BETA]
        assert repo.contract_issues() == []

    @pytest.mark.parametrize("succeed", [None, False])
    def test_require_png_aborts_before_recording_anything_when_a_png_is_missing(
        self, repo: _FakeRepo, succeed: bool | None
    ) -> None:
        """Playwright unavailable or a failed capture fails a canonical run early."""
        repo.png_renderer = None if succeed is None else _FakePngRenderer(succeed=False)
        repo.monkeypatch.setattr(sys, "argv", ["generate.py", "--require-png"])

        with pytest.raises(SystemExit) as excinfo:
            generate.main()

        assert excinfo.value.code == (
            "Canonical generation requires every PNG; missing: "
            "['cli/alpha.py:f', 'lambda/beta/handler.py:handler']"
        )
        assert repo.artifact(repo.ALPHA, "html").is_file()
        assert not manifest_path(repo.root).exists()
        assert not (repo.output_dir / "README.md").exists()
        assert SENTINEL not in (repo.root / "cli" / "alpha.py").read_text(encoding="utf-8")
        assert repo.ruff_calls == []

    def test_skip_marker_leaves_sources_byte_identical(self, repo: _FakeRepo) -> None:
        repo.run("--skip-marker")
        for relative, body in repo.SOURCES.items():
            assert (repo.root / relative).read_text(encoding="utf-8") == body
        assert repo.ruff_calls == []
        assert set(repo.manifest()) == {"cli/alpha.py::f", "lambda/beta/handler.py::handler"}
        assert (repo.output_dir / "README.md").is_file()

    def test_explicit_target_re_renders_a_current_chart_without_pruning(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo.run()
        capsys.readouterr()
        orphan = repo.output_dir / "gco" / "retired.f.html"
        orphan.parent.mkdir(parents=True)
        orphan.write_text("<html></html>", encoding="utf-8")
        before = repo.snapshot()

        repo.run("--target", "lambda/beta/handler.py:handler")

        out = capsys.readouterr().out
        assert "Mode         : full" in out
        assert "     - lambda/beta/handler.py::handler (requested)" in out
        assert _rendered(repo) == [repo.BETA]
        assert orphan.is_file()
        after = repo.snapshot()
        assert {path: data for path, (data, _mtime) in after.items()} == {
            path: data for path, (data, _mtime) in before.items()
        }

    def test_explicit_target_needs_a_usable_manifest(self, repo: _FakeRepo) -> None:
        with pytest.raises(SystemExit, match=r"A --target run cannot record that"):
            repo.run("--target", "cli/alpha.py:f")
        assert not repo.png_renderer_requested

    def test_all_flag_re_renders_a_current_catalogue(
        self, repo: _FakeRepo, capsys: pytest.CaptureFixture[str]
    ) -> None:
        repo.run()
        capsys.readouterr()

        repo.run("--all")

        out = capsys.readouterr().out
        assert "Mode         : full" in out
        assert "Targets      : 2 of 2 selected" in out
        assert _rendered(repo) == [repo.ALPHA, repo.BETA]

    def test_unknown_target_is_rejected_before_any_work(self, repo: _FakeRepo) -> None:
        with pytest.raises(SystemExit, match=r"Unknown target\(s\): \['nope.py:f'\]"):
            repo.run("--target", "nope.py:f")
        assert not repo.png_renderer_requested
        assert not repo.artifact(repo.ALPHA, "html").exists()

    def test_a_chart_that_cannot_be_drawn_aborts_before_rendering(self, repo: _FakeRepo) -> None:
        repo.use_targets([repo.ALPHA, Target(source="cli/alpha.py", function="gone")])
        with pytest.raises(SystemExit, match=r"cli/alpha.py::gone: cli/alpha.py: 'gone' does not"):
            repo.run()
        assert not repo.png_renderer_requested
        assert not manifest_path(repo.root).exists()
