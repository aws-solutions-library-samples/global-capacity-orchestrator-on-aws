"""Content-keyed freshness for the code flowcharts.

A chart is current when the code it draws has not changed since it was
rendered. That code is the charted function's body (or, for a target with
``inner=False``, the whole definition) as :func:`ast.unparse` prints it:
pyflowchart builds every label from the same ``ast.unparse`` text, so comments,
blank lines and formatting never reach a chart, while a docstring does
(pyflowchart draws it as the first box). Editing anything else in a charted file
leaves its charts current. A Python upgrade that prints some construct
differently changes the digest of every chart that uses it, which is right:
pyflowchart's labels change with it.

Each chart's SHA-256 of that text is recorded in ``provenance.json`` and embedded
in its HTML (a ``<meta>`` tag) and its PNG (a ``tEXt`` chunk), so the read-only
contract can show that every committed artifact was rendered from the current
source without rendering anything and with the standard library alone. No
commit SHA and no wall-clock time is recorded anywhere: a source change and its
regenerated charts go in one commit, and re-rendering unchanged source rewrites
nothing.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from diagrams.code_diagrams._targets import Target

#: Bump when a generator change alters the artifacts of unchanged sources: the
#: HTML template or annotation, the screenshot settings, or a pyflowchart
#: upgrade that draws differently. Every chart then counts as stale until the
#: whole catalogue is regenerated. A change to the digest itself needs no bump,
#: because it changes every recorded digest anyway.
RENDERER_VERSION = 1

PROVENANCE_MANIFEST_NAME = "provenance.json"

#: v1 recorded one catalogue-wide timestamp and commit, v2 a per-source digest
#: of the whole file plus its timestamp and commit; v3 records one digest of the
#: drawn code per chart and no timestamp or commit.
PROVENANCE_SCHEMA_VERSION = 3

#: The one command that regenerates every stale chart, from any checkout.
REGENERATION_COMMAND = "python diagrams/generate.py --code-only"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_DIGEST_KEYWORD = b"gco-source-digest"
_PNG_DIGEST_PREFIX = PNG_DIGEST_KEYWORD + b"\x00"
_IEND_CHUNK = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND"))
_HTML_DIGEST_META = '<meta name="gco-source-digest" content="{digest}">'
_HTML_DIGEST_RE = re.compile(r'<meta name="gco-source-digest" content="([^"]*)">')
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")

_Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


class ManifestError(RuntimeError):
    """``provenance.json`` is missing, unreadable, or not in the current layout."""


def chart_key(target: Target) -> str:
    """Return the ``source::function`` name a chart is recorded under."""
    return f"{target.source}::{target.function}"


def find_charted_node(tree: ast.Module, function: str) -> _Definition:
    """Return the definition pyflowchart charts for the selector ``function``.

    Mirrors ``pyflowchart.Flowchart.find_field_from_ast``: each dotted part
    names a function or class in the body of the previous one, and when a body
    defines a name twice the last definition wins. Unlike pyflowchart, a part
    that matches nothing is an error rather than a fallback to the enclosing
    scope.
    """
    parts = function.split(".")
    node = _named_definition(tree.body, parts[0], function)
    for part in parts[1:]:
        node = _named_definition(node.body, part, function)
    return node


def _named_definition(body: list[ast.stmt], name: str, function: str) -> _Definition:
    matches = [child for child in body if isinstance(child, _Definition) and child.name == name]
    if not matches:
        raise LookupError(f"{function!r} does not name a function or method")
    return matches[-1]


def drawn_source(target: Target, source: str) -> str:
    """Return the normalized code the chart for ``target`` is drawn from."""
    return _drawn(find_charted_node(ast.parse(source), target.function), inner=target.inner)


def chart_digest(target: Target, source: str) -> str:
    """SHA-256 of what the chart for ``target`` draws from ``source``."""
    return _digest(drawn_source(target, source), inner=target.inner)


def _drawn(node: _Definition, *, inner: bool) -> str:
    statements: list[ast.stmt] = node.body if inner else [node]
    return "\n".join(ast.unparse(statement) for statement in statements)


def _digest(drawn: str, *, inner: bool) -> str:
    return hashlib.sha256(f"inner={inner}\n{drawn}".encode()).hexdigest()


def current_digests(
    project_root: Path, targets: list[Target]
) -> tuple[dict[str, str], dict[str, str]]:
    """Return ``({chart: digest}, {chart: problem})`` for the working tree.

    A chart whose source cannot be read or parsed, or whose selector names
    nothing, gets a problem instead of a digest: regenerating cannot fix it.
    Each source is read and parsed once however many charts it feeds.
    """
    digests: dict[str, str] = {}
    problems: dict[str, str] = {}
    trees: dict[str, ast.Module | str] = {}
    for target in targets:
        if target.source not in trees:
            trees[target.source] = _parse(project_root, target.source)
        tree = trees[target.source]
        key = chart_key(target)
        if isinstance(tree, str):
            problems[key] = tree
            continue
        try:
            node = find_charted_node(tree, target.function)
        except LookupError as exc:
            problems[key] = f"{target.source}: {exc}"
            continue
        digests[key] = _digest(_drawn(node, inner=target.inner), inner=target.inner)
    return digests, problems


def _parse(project_root: Path, source: str) -> ast.Module | str:
    """Parse one charted source, or return why it cannot be parsed."""
    try:
        return ast.parse((project_root / source).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return f"cannot read {source}: {exc}"
    except SyntaxError as exc:
        return f"cannot parse {source}: {exc}"


@dataclass(frozen=True)
class Manifest:
    """The committed ``provenance.json``."""

    renderer_version: int
    charts: dict[str, str]
    """``{source::function: digest of the drawn code}``."""


def manifest_path(project_root: Path) -> Path:
    """Absolute path of the committed provenance manifest."""
    return project_root / "diagrams" / "code_diagrams" / PROVENANCE_MANIFEST_NAME


def load_manifest(project_root: Path) -> Manifest:
    """Read ``provenance.json``, or raise :class:`ManifestError` saying why not."""
    name = f"diagrams/code_diagrams/{PROVENANCE_MANIFEST_NAME}"
    try:
        raw = json.loads(manifest_path(project_root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ManifestError(f"missing {name}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"unreadable {name}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError(f"{name} must hold a JSON object")
    if raw.get("schema_version") != PROVENANCE_SCHEMA_VERSION:
        raise ManifestError(
            f"{name} has schema_version {raw.get('schema_version')!r}; "
            f"this generator reads version {PROVENANCE_SCHEMA_VERSION}"
        )
    renderer_version = raw.get("renderer_version")
    charts = raw.get("charts")
    if type(renderer_version) is not int:
        raise ManifestError(f"{name} must record an integer renderer_version")
    if not isinstance(charts, dict) or not all(
        isinstance(value, str) and _DIGEST_RE.fullmatch(value) for value in charts.values()
    ):
        raise ManifestError(f"{name} must map each source::function chart to a SHA-256 digest")
    return Manifest(renderer_version=renderer_version, charts=dict(charts))


def render_manifest(manifest: Manifest) -> str:
    """Return ``manifest`` as stable JSON: sorted, one chart per line."""
    document = {
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "renderer_version": manifest.renderer_version,
        "charts": dict(sorted(manifest.charts.items())),
    }
    return json.dumps(document, indent=2) + "\n"


def write_manifest(project_root: Path, manifest: Manifest) -> bool:
    """Write ``manifest`` unless the file already holds exactly that; return whether it did."""
    path = manifest_path(project_root)
    text = render_manifest(manifest).encode("utf-8")
    if path.is_file() and path.read_bytes() == text:
        return False
    path.write_bytes(text)
    return True


def html_digest_meta(digest: str) -> str:
    """The ``<meta>`` tag that records ``digest`` in a chart's HTML."""
    return _HTML_DIGEST_META.format(digest=digest)


def read_html_digests(html: str) -> list[str]:
    """Every digest recorded in a chart's HTML (exactly one when well formed)."""
    return _HTML_DIGEST_RE.findall(html)


def embed_png_digest(png: bytes, digest: str) -> bytes:
    """Return ``png`` with a ``tEXt`` chunk recording ``digest`` just before ``IEND``.

    A digest chunk already present is replaced, so embedding is idempotent.
    """
    chunks = _png_chunks(png)
    if chunks is None or chunks[-1] != _IEND_CHUNK:
        raise ValueError("not a well-formed PNG that ends with its IEND chunk")
    kept = [chunk for chunk in chunks[:-1] if not _is_digest_chunk(chunk)]
    data = _PNG_DIGEST_PREFIX + digest.encode("ascii")
    text = struct.pack(">I", len(data)) + b"tEXt" + data
    text += struct.pack(">I", zlib.crc32(b"tEXt" + data))
    return PNG_SIGNATURE + b"".join(kept) + text + _IEND_CHUNK


def read_png_digest(png: bytes) -> str | None:
    """Return the digest a chart's PNG records, or ``None`` if it records none."""
    for chunk in _png_chunks(png) or []:
        if _is_digest_chunk(chunk):
            return chunk[8 + len(_PNG_DIGEST_PREFIX) : -4].decode("latin-1")
    return None


def _is_digest_chunk(chunk: bytes) -> bool:
    return chunk[4:8] == b"tEXt" and chunk[8:].startswith(_PNG_DIGEST_PREFIX)


def _png_chunks(png: bytes) -> list[bytes] | None:
    """Split a PNG into whole chunks (length, type, data, CRC); ``None`` if malformed."""
    if not png.startswith(PNG_SIGNATURE):
        return None
    chunks: list[bytes] = []
    offset = len(PNG_SIGNATURE)
    while offset < len(png):
        if offset + 12 > len(png):
            return None
        (length,) = struct.unpack(">I", png[offset : offset + 4])
        end = offset + 12 + length
        if end > len(png):
            return None
        chunks.append(png[offset:end])
        offset = end
    return chunks or None
