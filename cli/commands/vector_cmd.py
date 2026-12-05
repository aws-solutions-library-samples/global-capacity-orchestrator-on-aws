"""``gco vector`` — operate the globally replicated vector store.

Thin click veneer over :class:`cli.vector_store.VectorStoreClient`:
``status`` (table/replica/index state), ``ingest`` (upload documents to
the corpus prefix; the S3-triggered Lambda does the chunking and
embedding), and ``search`` (similarity query, optionally against a
specific replica region). Requires the opt-in vector-store add-on
deployed with the global stack (``vector_store.enabled`` in cdk.json).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from gco.vector_search import SEARCH_VECTORS_MAX_TOP_K

_VECTOR_UNAVAILABLE_HINT = (
    "The vector store is not available. The table, index, and ingest pipeline "
    "ship with the global stack when vector_store.enabled is true in cdk.json "
    "(off by default): enable it and run 'gco stacks deploy {global_stack}', or "
    "wait a few minutes for the vector index to finish building after the "
    "first deployment. 'gco vector status' shows where things stand."
)


def _config() -> Any:
    """Return the CLI's merged configuration (cdk.json, config file, ``GCO_*``).

    The root ``gco`` group stores it on the context; the ``vector`` group
    invoked on its own (tests) loads it the same way.
    """
    from ..config import GCOConfig, get_config

    return click.get_current_context().find_object(GCOConfig) or get_config()


def _emit_json(payload: Any, *, err: bool = False) -> None:
    """Emit ``payload`` as a single JSON line (datetime/Path safe)."""
    from ..output import emit_structured_document

    emit_structured_document(
        payload,
        output_format="json",
        rendered=json.dumps(payload, default=str),
        err=err,
    )


def _emit_error(code: str, details: dict[str, Any] | None = None) -> None:
    """Emit a structured error envelope to stderr."""
    payload: dict[str, Any] = {"code": code}
    if details is not None:
        payload["details"] = details
    _emit_json(payload, err=True)


def _exit_unavailable(err: Exception) -> None:
    """Print the deployment hint and a structured envelope, then exit 1."""
    click.echo(_VECTOR_UNAVAILABLE_HINT.format(global_stack=_config().global_stack_name), err=True)
    _emit_error("vector_store_unavailable", {"message": str(err)})
    raise SystemExit(1)


def _build_client(query_region: str | None = None) -> Any:
    """Construct the store client (SSM-lazy; free until first use).

    The project name and global Region come from the CLI configuration, so
    ``gco vector`` reads the deployment every other command addresses: the
    SSM names the global stack publishes in its own Region, and that
    Region's table unless ``query_region`` names a replica. The corpus
    prefix, embedding model and width are not passed: the client reads the
    values that deployment's global stack publishes next to the names, the
    ones its ingest Lambda runs with, rather than this checkout's cdk.json.
    """
    from ..vector_store import VectorStoreClient

    config = _config()
    return VectorStoreClient(
        project_name=config.project_name,
        global_region=config.global_region,
        query_region=query_region,
    )


@click.group("vector")
def vector() -> None:
    """Semantic search over an S3-ingested document corpus.

    The corpus lives in the ``{project}-vector-store`` DynamoDB global
    table (opt-in: vector_store.enabled), replicated to every deployment
    region so workloads and searches read locally. Drop .txt/.md/.jsonl
    files under the corpus prefix of the cluster-shared bucket — or use
    'gco vector ingest' — and the ingest Lambda chunks, embeds, and
    stores them.

    The commands read the deployment the CLI configuration names: the
    project_name and deployment_regions.global of cdk.json (or the config
    file, GCO_PROJECT_NAME and GCO_GLOBAL_REGION). They upload under the
    corpus prefix, and embed queries with the model and width, that the
    deployment's global stack publishes from its vector_store block.
    """


@vector.command("status")
@click.option(
    "--region",
    default=None,
    help="Region whose replica to describe (default: the global region).",
)
@click.option(
    "--output",
    type=click.Choice(["json", "table"]),
    default="json",
    show_default=True,
    help="Output format.",
)
def vector_status_cmd(region: str | None, output: str) -> None:
    """Show table, replica, and vector-index state."""
    from ..vector_store import VectorStoreUnavailableError

    try:
        status = _build_client(query_region=region).status()
    except VectorStoreUnavailableError as err:
        _exit_unavailable(err)
    except Exception as err:  # CLI boundary: envelope, don't traceback
        _emit_error("vector_status_failed", {"message": str(err)})
        raise SystemExit(1) from None

    if output == "table":
        click.echo(f"  table:        {status['table_name']} ({status['table_status']})")
        click.echo(f"  index:        {status['index_name']} ({status['index_status']})")
        click.echo(f"  region:       {status['region']}")
        click.echo(f"  items:        {status['item_count']}")
        for replica in status["replicas"]:
            click.echo(f"  replica:      {replica['region']} ({replica['status']})")
        if status["index_status"] not in ("ACTIVE",):
            click.echo(
                "  note:         searches answer ValidationException until the "
                "index is ACTIVE (several minutes after first deploy)"
            )
    else:
        _emit_json(status)


@vector.command("ingest")
@click.argument("files", nargs=-1, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--demo",
    is_flag=True,
    help="Ingest the checkout's docs/*.md as a self-contained demo corpus (requires a source checkout).",
)
@click.option(
    "--wait",
    is_flag=True,
    help=(
        "Wait until every uploaded document is searchable (up to 5 minutes); exits 1 if "
        "the wait times out."
    ),
)
@click.option(
    "--output",
    type=click.Choice(["json", "table"]),
    default="json",
    show_default=True,
    help="Output format.",
)
def vector_ingest_cmd(files: tuple[Path, ...], demo: bool, wait: bool, output: str) -> None:
    """Upload FILES (.txt/.md/.jsonl) to the corpus for ingestion.

    Uploading IS ingestion: the S3 event notification invokes the ingest
    Lambda, which chunks, embeds, and writes the items; global-table
    replication then fans them out to every replica region.

    Each file uploads to the corpus prefix (the deployed
    vector_store.corpus_prefix) plus its file name (the directory is
    dropped), so ingesting a name that is already in the corpus replaces
    that document, overwriting its chunks in place. Two FILES with the same
    name are refused before anything is uploaded, and so is every file
    when the deployment has no vector store.
    """
    from ..vector_store import (
        VectorStoreUnavailableError,
        demo_corpus_paths,
    )

    if demo and files:
        _emit_error("vector_ingest_invalid_args", {"message": "--demo takes no FILES"})
        raise SystemExit(2)
    if not demo and not files:
        _emit_error(
            "vector_ingest_invalid_args",
            {"message": "give at least one file, or use --demo"},
        )
        raise SystemExit(2)

    try:
        paths = demo_corpus_paths() if demo else list(files)
        summary = _build_client().ingest(paths, wait_timeout_seconds=300 if wait else 0)
    except VectorStoreUnavailableError as err:
        _exit_unavailable(err)
    except Exception as err:  # CLI boundary: envelope, don't traceback
        _emit_error("vector_ingest_failed", {"message": str(err)})
        raise SystemExit(1) from None

    if output == "table":
        click.echo(f"  bucket:   {summary['bucket']}")
        for key in summary["uploaded"]:
            count = (summary.get("chunks_by_source") or {}).get(key)
            suffix = f"  ({count} chunks)" if count is not None else ""
            click.echo(f"  uploaded: {key}{suffix}")
        if summary.get("timed_out"):
            click.echo(
                "  note:     wait timed out before every document became "
                "searchable; ingestion continues in the background "
                "('gco vector status' to check)"
            )
        elif not wait:
            click.echo("  note:     ingestion continues asynchronously (--wait to block)")
    else:
        _emit_json(summary)
    if summary.get("timed_out"):
        raise SystemExit(1)


@vector.command("search")
@click.argument("query")
@click.option(
    "--top-k",
    # DynamoDB's SearchVectors returns at most this many results, and the
    # service rejects a larger count the way it rejects an index still building.
    type=click.IntRange(1, SEARCH_VECTORS_MAX_TOP_K),
    default=5,
    show_default=True,
    help="Number of similar chunks to return.",
)
@click.option(
    "--source",
    default=None,
    help="Only return chunks from this source document (full S3 key).",
)
@click.option(
    "--region",
    default=None,
    help="Region whose replica to query (default: the global region).",
)
@click.option(
    "--output",
    type=click.Choice(["json", "table"]),
    default="json",
    show_default=True,
    help="Output format.",
)
def vector_search_cmd(
    query: str, top_k: int, source: str | None, region: str | None, output: str
) -> None:
    """Search the corpus for chunks similar to QUERY."""
    from ..vector_store import VectorStoreUnavailableError

    try:
        results = _build_client(query_region=region).search(query, top_k=top_k, source=source)
    except VectorStoreUnavailableError as err:
        _exit_unavailable(err)
    except Exception as err:  # CLI boundary: envelope, don't traceback
        _emit_error("vector_search_failed", {"message": str(err)})
        raise SystemExit(1) from None

    if output == "table":
        header = f"  {'SCORE':>6}  {'SOURCE':<44}  {'CHUNK':>5}  TEXT"
        click.echo(header)
        click.echo("  " + "-" * (len(header) - 2))
        for entry in results:
            score = entry.get("score")
            score_text = f"{score:.3f}" if isinstance(score, (int, float)) else "-"
            source_text = (entry.get("source") or "")[:44]
            chunk = entry.get("chunk_index", "-")
            text = " ".join(str(entry.get("text") or "").split())[:120]
            click.echo(f"  {score_text:>6}  {source_text:<44}  {chunk:>5}  {text}")
    else:
        _emit_json({"results": results})
