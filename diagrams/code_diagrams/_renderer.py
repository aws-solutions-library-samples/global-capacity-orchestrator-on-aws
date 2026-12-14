"""pyflowchart + Playwright rendering helpers.

Splitting the rendering concerns out of
:mod:`diagrams.code_diagrams.generate` keeps the entry point small and
makes it easy to unit-test the path math without importing Playwright.
"""

from __future__ import annotations

import contextlib
import itertools
import math
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

from diagrams.code_diagrams._provenance import chart_key, embed_png_digest, html_digest_meta
from diagrams.code_diagrams._targets import Target


@dataclass(frozen=True)
class RenderedTarget:
    """Output paths produced for a single :class:`Target`.

    Paths are all absolute so callers don't need to know where the
    project root lives.
    """

    target: Target
    html_path: Path
    png_path: Path | None
    """``None`` if PNG rendering was skipped or failed."""
    digest: str
    """Digest of the drawn code the artifacts were rendered from."""


def render_all(
    *,
    targets: list[Target],
    project_root: Path,
    output_dir: Path,
    render_png: bool,
    digests: dict[str, str],
) -> list[RenderedTarget]:
    """Render every target, returning where each output landed.

    ``digests`` maps each target's ``source::function`` to the digest of the
    code it draws; it is embedded in the artifacts.
    """
    _require_pyflowchart()
    renderer = _make_png_renderer() if render_png else None
    try:
        results: list[RenderedTarget] = []
        for target in targets:
            result = _render_one(
                target=target,
                project_root=project_root,
                output_dir=output_dir,
                renderer=renderer,
                digest=digests[chart_key(target)],
            )
            results.append(result)
        return results
    finally:
        if renderer is not None:
            renderer.close()


def _render_one(
    *,
    target: Target,
    project_root: Path,
    output_dir: Path,
    renderer: _PlaywrightRenderer | None,
    digest: str,
) -> RenderedTarget:
    """Render a single target and return its output paths."""
    from pyflowchart import Flowchart, output_html  # local import: optional dep
    from pyflowchart.node import Node

    source_path = (project_root / target.source).resolve()
    source = source_path.read_text(encoding="utf-8")
    print(f"\n🧭 {target.source}::{target.function}")

    # pyflowchart names every node from one process-wide counter, so a chart's
    # DSL depended on how many charts the same run drew before it. Restarting
    # the counter makes each chart a function of its own source only.
    Node._node_id = itertools.count(0)
    # ``Flowchart.from_code`` handles simplification and the field selector
    # in one call; ``inner=True`` gives a control-flow chart of the body.
    flowchart = Flowchart.from_code(source, field=target.function, inner=target.inner)
    dsl = flowchart.flowchart()

    stem = _output_stem_for(target, output_dir=output_dir)
    html_path = stem.parent / f"{stem.name}.html"
    png_path = stem.parent / f"{stem.name}.png"
    html_path.parent.mkdir(parents=True, exist_ok=True)

    output_html(str(html_path), target.page_title(), dsl)
    # pyflowchart's HTML template includes trailing spaces on some generated
    # lines. Normalize every artifact here so regeneration remains compatible
    # with ``git diff --check`` across pyflowchart releases.
    html = _annotate_generated_html(html_path.read_text(encoding="utf-8"), digest=digest)
    html_path.write_text(
        "\n".join(line.rstrip() for line in html.splitlines()) + "\n",
        encoding="utf-8",
    )
    print(f"   ✓ HTML  {html_path.relative_to(project_root)}")

    # Never keep a PNG drawn from older code next to fresh HTML. Delete it
    # before either attempting a fresh render or returning HTML-only output, so
    # a failed or skipped PNG shows up as missing rather than as stale.
    if png_path.is_file():
        png_path.unlink()
        print(f"   🧹 PNG   removed stale {png_path.relative_to(project_root)}")

    if renderer is not None and renderer.render(html_path=html_path, png_path=png_path):
        png_path.write_bytes(embed_png_digest(png_path.read_bytes(), digest))
        print(f"   ✓ PNG   {png_path.relative_to(project_root)}")
        return RenderedTarget(target=target, html_path=html_path, png_path=png_path, digest=digest)

    # ``--skip-png``, Playwright unavailable, or a failed capture. The stale
    # artifact was removed above, so the contract reports the PNG as missing.
    return RenderedTarget(target=target, html_path=html_path, png_path=None, digest=digest)


def _annotate_generated_html(html: str, *, digest: str) -> str:
    """Record the drawn-code digest and wrap the canvas for the screenshot.

    The ``<meta>`` tag lets the read-only contract match the page to the
    source it was drawn from. The wrapper gives the PNG a white, padded
    background; it holds nothing but the chart, so the PNG changes only when
    the drawing does.
    """
    charset = '        <meta charset="utf-8">'
    canvas = '        <div id="canvas"></div>'
    if charset not in html or canvas not in html:
        raise RuntimeError("pyflowchart HTML template no longer matches the annotator")

    artifact = "\n".join(
        [
            '        <div id="generated-artifact" style="display: inline-block; padding: 12px; background: #fff;">',
            '          <div id="canvas"></div>',
            "        </div>",
        ],
    )
    return html.replace(charset, f"{charset}\n        {html_digest_meta(digest)}", 1).replace(
        canvas, artifact, 1
    )


def _output_stem_for(target: Target, *, output_dir: Path) -> Path:
    """Compute the output path stem for ``target`` (no suffix).

    The output mirrors the source layout so large trees stay navigable.
    For a source at ``lambda/analytics-presigned-url/handler.py`` with
    function ``lambda_handler``, the stem is
    ``<output_dir>/lambda/analytics-presigned-url/handler.lambda_handler``
    (callers add ``.html`` / ``.png`` themselves; we cannot use
    :meth:`Path.with_suffix` here because ``.lambda_handler`` would be
    interpreted as a suffix and stripped).
    """
    src = Path(target.source)
    return output_dir / src.parent / f"{src.stem}.{target.slug()}"


def artifact_paths(target: Target, *, output_dir: Path) -> tuple[Path, Path]:
    """Return the ``(html, png)`` paths of ``target``'s chart."""
    stem = _output_stem_for(target, output_dir=output_dir)
    return stem.parent / f"{stem.name}.html", stem.parent / f"{stem.name}.png"


def prune_orphaned_artifacts(*, targets: list[Target], output_dir: Path) -> list[Path]:
    """Delete generated HTML/PNG files that no longer have a target.

    Only full-catalog runs call this helper. Restricting cleanup to the two
    generated suffixes, and to the generated README of a directory that no
    longer holds a chart, preserves the generator source, the index, and
    unrelated files while removing renamed-source trees and retired targets.
    Empty directories left behind by those artifacts are removed bottom-up.
    """
    from diagrams.code_diagrams._readme import orphaned_directory_readmes

    expected: set[Path] = set()
    for target in targets:
        expected.update(artifact_paths(target, output_dir=output_dir))

    removed: list[Path] = []
    for artifact in sorted(
        path
        for path in output_dir.rglob("*")
        if path.is_file() and path.suffix in {".html", ".png"}
    ):
        if artifact not in expected:
            artifact.unlink()
            removed.append(artifact)
            print(f"   🧹 removed obsolete artifact {artifact.relative_to(output_dir)}")
    for readme in orphaned_directory_readmes(targets, output_dir=output_dir):
        readme.unlink()
        removed.append(readme)
        print(f"   🧹 removed obsolete README {readme.relative_to(output_dir)}")

    directories = sorted(
        (path for path in output_dir.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for directory in directories:
        if directory.name == "__pycache__":
            continue
        with contextlib.suppress(OSError):
            directory.rmdir()

    return removed


def write_readme(targets: list[Target], *, output_dir: Path) -> bool:
    """(Re)generate ``code_diagrams/README.md``; return whether it changed."""
    from diagrams.code_diagrams._readme import render_readme

    readme_path = output_dir / "README.md"
    content = render_readme(targets, output_dir=output_dir)
    if readme_path.is_file() and readme_path.read_text(encoding="utf-8") == content:
        return False
    readme_path.write_text(content, encoding="utf-8")
    print(f"\n📝 Wrote {readme_path}")
    return True


def write_directory_readmes(targets: list[Target], *, output_dir: Path) -> list[Path]:
    """(Re)generate the README of every chart directory; return the ones written."""
    from diagrams.code_diagrams._readme import render_directory_readmes

    written: list[Path] = []
    for path, content in render_directory_readmes(targets, output_dir=output_dir).items():
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(path)
    if written:
        print(f"📝 Wrote {len(written)} chart directory README(s) under {output_dir}")
    return written


def _require_pyflowchart() -> None:
    try:
        import pyflowchart  # noqa: F401
    except ImportError as exc:
        sys.exit(
            "pyflowchart is not installed. Install the project's "
            "``diagrams`` extra: ``pip install -e '.[diagrams]'``. "
            f"(underlying error: {exc})"
        )


def _screenshot_scale(width: float, height: float) -> float:
    """Bound Chromium screenshots by both dimension and total pixel area."""
    max_css_dimension = 8_000
    max_css_area = 20_000_000
    return min(
        1.0,
        max_css_dimension / max(width, height),
        math.sqrt(max_css_area / (width * height)),
    )


class _PlaywrightRenderer:
    """Thin wrapper that keeps a single Playwright browser alive.

    We intentionally open/close the browser at the batch boundary (not
    per-target) so rendering dozens of targets doesn't pay the ~1s
    browser start-up cost each time.
    """

    def __init__(self) -> None:  # pragma: no cover - requires browser
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch()

    def render(self, *, html_path: Path, png_path: Path) -> bool:
        """Screenshot the flowchart SVG from ``html_path`` into ``png_path``.

        Returns ``True`` on success.
        """
        # ``Error`` is Playwright's base exception; ``TimeoutError`` subclasses
        # it. We catch both so a single un-renderable diagram degrades to
        # HTML-only (``png_path=None``) instead of aborting the whole batch.
        from playwright.sync_api import Error as PlaywrightError  # pragma: no cover
        from playwright.sync_api import TimeoutError as PwTimeout  # pragma: no cover

        page = self._browser.new_page(
            viewport={"width": 2400, "height": 1800},
            device_scale_factor=2,
        )
        try:
            page.goto(html_path.absolute().as_uri())
            # flowchart.js renders into ``<div id="canvas">`` — wait for
            # the first child SVG node before screenshotting. Otherwise
            # we capture the empty pre-render container.
            page.wait_for_function(
                "document.querySelector('#canvas svg') !== null",
                timeout=30_000,
            )
            page.wait_for_timeout(500)  # give layout a beat to settle
            locator = page.locator("#canvas svg")
            box = locator.bounding_box()
            # Chromium rejects screenshots above roughly 32k physical pixels
            # on either axis. A CSS transform changes only painting, not the
            # element bounds Playwright passes to captureScreenshot, so resize
            # the SVG viewport itself. The viewBox preserves all chart content.
            # The area cap also avoids allocating several hundred megapixels
            # for unusually wide-and-tall control-flow charts.
            factor = _screenshot_scale(box["width"], box["height"]) if box is not None else 1.0
            if box is not None and factor < 1.0:
                locator.evaluate(
                    """(svg, size) => {
                        if (!svg.hasAttribute('viewBox')) {
                            svg.setAttribute(
                                'viewBox',
                                `0 0 ${size.sourceWidth} ${size.sourceHeight}`,
                            );
                        }
                        svg.setAttribute('width', size.width);
                        svg.setAttribute('height', size.height);
                        svg.style.width = `${size.width}px`;
                        svg.style.height = `${size.height}px`;
                    }""",
                    {
                        "sourceWidth": box["width"],
                        "sourceHeight": box["height"],
                        "width": box["width"] * factor,
                        "height": box["height"] * factor,
                    },
                )
                page.wait_for_timeout(100)
            page.locator("#generated-artifact").screenshot(path=str(png_path))
            return True
        except PwTimeout as exc:
            warnings.warn(
                f"Playwright timed out rendering {html_path}: {exc}",
                stacklevel=2,
            )
            return False
        except PlaywrightError as exc:
            # Most common cause: the flowchart is taller/wider than
            # Chromium's maximum screenshot dimensions (~32k px), so
            # ``Page.captureScreenshot`` returns "Unable to capture
            # screenshot". The interactive HTML is still written and
            # remains the primary artifact for these large diagrams.
            warnings.warn(
                f"Playwright could not screenshot {html_path} "
                f"(diagram may exceed Chromium's max size): {exc}",
                stacklevel=2,
            )
            return False
        finally:
            page.close()

    def close(self) -> None:
        """Shut down the browser and Playwright driver."""
        try:
            self._browser.close()
        finally:
            self._pw.stop()


def _make_png_renderer() -> _PlaywrightRenderer | None:
    """Best-effort Playwright initialisation.

    Returns ``None`` (with a warning) if Playwright or its browsers
    aren't installed, so the generator still produces the interactive
    HTML even in environments that can't run Chromium.
    """
    try:
        return _PlaywrightRenderer()
    except ImportError:
        warnings.warn(
            "Playwright not installed — skipping PNG rendering. "
            "Install with ``pip install -e '.[diagrams]'`` and then "
            "``playwright install chromium``.",
            stacklevel=2,
        )
        return None
    except Exception as exc:  # pragma: no cover - environment dependent
        warnings.warn(
            f"Playwright failed to start ({exc}) — skipping PNG rendering. "
            "Run ``playwright install chromium`` to fetch the browser.",
            stacklevel=2,
        )
        return None
