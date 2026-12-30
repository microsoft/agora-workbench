"""MCP tools for server-side catalog search."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional, TYPE_CHECKING

from fastmcp import Context

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from agora_workbench.data_lake.protocols import ArtifactResolver

from . import agent_guidance
from .data_access.catalog import CatalogConfig, CatalogDB
from .data_access.catalog.embeddings import EmbeddingProvider
from .data_access.fetchers import LocalFileFetcher

LOGGER = logging.getLogger(__name__)
_LEGACY_REFERENCE_PREFIX = "legacy-catalog-v1:"


def _legacy_load_path(artifact_id: str, storage_uri: str, revision: int) -> str:
    if LocalFileFetcher.is_local_reference(storage_uri):
        return f"<local>{storage_uri}</local>"
    payload = json.dumps([artifact_id, revision], separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"<blob>{_LEGACY_REFERENCE_PREFIX}{encoded}</blob>"


class _LegacyCatalogArtifactResolver:
    """Resolve legacy catalog IDs without taking ownership of the shared DB."""

    unavailable_reason = None

    def __init__(self, db: CatalogDB):
        self._db = db

    async def resolve(self, artifact_id: str) -> str:
        revision = None
        if artifact_id.startswith(_LEGACY_REFERENCE_PREFIX):
            encoded = artifact_id.removeprefix(_LEGACY_REFERENCE_PREFIX)
            try:
                payload = json.loads(
                    base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
                )
                if (
                    not isinstance(payload, list)
                    or len(payload) != 2
                    or not isinstance(payload[0], str)
                    or not payload[0]
                    or type(payload[1]) is not int
                    or payload[1] < 1
                ):
                    raise ValueError
                artifact_id, revision = payload
            except (TypeError, ValueError):
                raise ValueError("Invalid legacy catalog load reference.") from None
        record = self._db.get_artifact(artifact_id, revision=revision)
        if record is None or not record.storage_uri:
            raise ValueError("Artifact not found in the legacy catalog.")
        return record.storage_uri


@dataclass
class CatalogToolsContext:
    """Holds the initialized catalog state for tool handlers."""

    db: CatalogDB
    embedding_provider: Optional[EmbeddingProvider]
    config: CatalogConfig

    @property
    def artifact_resolver(self) -> ArtifactResolver:
        """Create a session resolver for this unscoped catalog's load paths."""
        return _LegacyCatalogArtifactResolver(self.db)


def register_catalog_tools(
    mcp: "FastMCP",
    ctx: CatalogToolsContext,
    activity_publisher: Any = None,
) -> None:
    """Register catalog search tools on a FastMCP server instance.

    When *activity_publisher* is provided, ``search_data`` emits a
    ``data_searched`` activity event so the search step shows up in the GUI.

    The synchronous ``CatalogDB`` is not yet a caller-aware ``CatalogProvider``
    adapter. This compatibility surface is unscoped and is appropriate only
    where every registered artifact is already authorized to every caller.
    Configure session data managers with ``artifact_resolver=ctx.artifact_resolver``
    to resolve the returned ``load_path`` references against this same catalog.
    """
    registration_state = getattr(mcp, "__dict__", {}).get("_agora_catalog_tool_mode")
    if registration_state is not None:
        raise RuntimeError(
            f"Catalog tools are already registered in {registration_state!r} mode. "
            "Legacy register_catalog_tools() cannot be combined with CatalogIntegration. "
            "Use register_catalog_admin_tools() on a separately authorized administrative "
            "MCP surface if query_catalog compatibility is required."
        )
    setattr(mcp, "_agora_catalog_tool_mode", "legacy-unscoped")

    LOGGER.warning(
        "Registering legacy unscoped catalog tools. All catalog metadata, including raw read-only SQL, "
        "will be visible to every caller with tool access; read-only SQL is not caller authorization."
    )

    async def search_data(
        query: str,
        domain: Optional[str] = None,
        source_type: Optional[str] = None,
        top: int = 10,
        mcp_ctx: Optional[Context] = None,
    ) -> list[dict]:
        """Search the data catalog for artifacts matching a query.

        Uses hybrid keyword + vector search to find relevant data files. To load
        a hit, paste its ``load_path`` (``<local>...</local>`` for local files or
        ``<blob>...</blob>`` for remote catalog artifacts) into
        ``execute_*_code``; the platform fetches it and substitutes a local path.

        If the result list is empty, no data matched — broaden or rephrase the
        query, drop the ``domain`` / ``source_type`` filter, or call
        ``list_domains`` to see what is available. Do not fall back to reading
        files by hardcoded path.

        Args:
            query: Natural language search query.
            domain: Optional domain filter (e.g., 'earthscience', 'powergrid').
            source_type: Optional storage type filter ('local' or 'blob').
            top: Maximum number of results to return (default 10).

        Returns:
            List of matching artifacts with metadata and relevance scores
            (empty when nothing matched).
        """
        # Compute query embedding (skipped for keyword-only / BM25 catalogs)
        query_embedding: Optional[list[float]] = None
        if query.strip() and ctx.embedding_provider is not None:
            embeddings = await ctx.embedding_provider.embed([query])
            query_embedding = embeddings[0]

        results = ctx.db.search(
            query=query,
            query_embedding=query_embedding,
            domain=domain,
            source_type=source_type,
            top=top,
            hybrid_alpha=ctx.config.search.hybrid_alpha,
        )
        hits = [r.to_dict() for r in results]
        for hit in hits:
            if hit.get("storage_uri"):
                hit["load_path"] = _legacy_load_path(hit["id"], hit["storage_uri"], hit["current_revision"])
        if activity_publisher is not None:
            # Tag the event with the calling MCP session so the UI groups the
            # search under the same lane as that conversation's other events.
            # Mirrors the tool_search handler; ctx.session_id equals the kernel
            # session id (the transport session_id seeds both).
            session_id = None
            if mcp_ctx is not None:
                try:
                    session_id = mcp_ctx.session_id
                except (RuntimeError, AttributeError):
                    LOGGER.debug("Unable to resolve session_id from context", exc_info=True)
            query_label = repr(query) if query else "'' (all)"
            activity_publisher.publish_nowait(
                {
                    "type": "data_searched",
                    "description": f"search data {query_label} → {len(hits)} dataset(s)",
                    "query": query,
                    "matched_artifacts": [h.get("name", "") for h in hits],
                    "session_id": session_id,
                    "success": True,
                }
            )
        return hits

    async def get_artifact(artifact_id: str) -> dict:
        """Get detailed metadata for a specific artifact by ID.

        Args:
            artifact_id: The unique identifier of the artifact.

        Returns:
            Full artifact metadata including storage URI, domain, and description.
        """
        record = ctx.db.get_artifact(artifact_id)
        if record is None:
            return {
                "error": f"Artifact not found: {artifact_id}. {agent_guidance.DISCOVER_DATA} "
                "and use the 'id' from a search_data hit."
            }
        data = record.to_dict()
        if data.get("storage_uri"):
            data["load_path"] = _legacy_load_path(data["id"], data["storage_uri"], data["current_revision"])
        return data

    async def list_domains() -> list[str]:
        """List all available data domains in the catalog.

        Returns:
            Sorted list of unique domain names.
        """
        return ctx.db.list_domains()

    async def query_catalog(sql: str, max_rows: int = 100) -> list[dict] | dict:
        """Run a read-only SQL query against the data catalog database.

        Use this for structured filtering, aggregation, or exploration that
        goes beyond what search_data provides.

        Available tables:
          - artifacts (id, source_id, logical_path, name, storage_uri,
                       description, domain, source_type, content_type,
                       size_bytes, indexed_at, current_revision,
                       content_revision, metadata_revision, checksum_sha256,
                       deleted_at)
          - artifact_revisions (retained historical records and tombstones)
          - artifact_aliases (namespaced compatibility/import aliases)
          - artifacts_fts (FTS5 virtual table: name, description, domain)
            Usage: SELECT * FROM artifacts_fts WHERE artifacts_fts MATCH 'query'

        This legacy surface is unscoped. Read-only mode prevents writes but
        does not provide row-, source-, artifact-, or caller-level authorization.

        Args:
            sql: A SELECT query to execute. Write operations are rejected.
            max_rows: Maximum number of rows to return (default 100).

        Returns:
            List of result row dictionaries, or an error dict.
        """
        try:
            return ctx.db.execute_readonly(sql, max_rows=max_rows)
        except Exception as exc:
            return {"error": str(exc)}

    mcp.tool(
        name="search_data",
        description=(
            "Search the data catalog for files and datasets matching a natural-language query. "
            "Each result includes a `load_path` — paste that exact string into your "
            "execute_*_code (e.g. `pypsa.Network(load_path)` or `pd.read_csv(load_path)`) to load "
            "the file: the platform fetches it into the session cache and substitutes a local Path. "
            "Use the `load_path`, not a raw `storage_uri` or artifact `id`, so the platform can "
            "resolve and fetch the asset. Supports filtering by domain and storage type."
        ),
    )(search_data)

    mcp.tool(
        name="query_catalog",
        description=(
            "Run a read-only SQL query against the data catalog. "
            "Use for structured filtering (e.g., by content_type, size_bytes), "
            "aggregations, or exploration beyond natural language search. "
            "Table: artifacts (id, source_id, logical_path, name, storage_uri, "
            "description, domain, source_type, content_type, size_bytes, indexed_at, "
            "current_revision, content_revision, metadata_revision, checksum_sha256, deleted_at). "
            "History: artifact_revisions. Compatibility mappings: artifact_aliases. "
            "FTS5 table: artifacts_fts (MATCH queries on name, description, domain). "
            "Legacy unscoped surface: read-only mode prevents writes but does not authorize callers "
            "or filter metadata."
        ),
    )(query_catalog)

    mcp.tool(
        name="get_artifact",
        description=(
            "Get detailed metadata for a specific data artifact by its ID, including a "
            "`load_path` you paste into execute_*_code to load the file."
        ),
    )(get_artifact)

    mcp.tool(
        name="list_domains",
        description="List all available data domains in the catalog (e.g., 'earthscience', 'powergrid').",
    )(list_domains)

    LOGGER.info("Registered catalog tools: search_data, query_catalog, get_artifact, list_domains")


def register_catalog_admin_tools(mcp: "FastMCP", ctx: CatalogToolsContext) -> None:
    """Register privileged catalog administration tools.

    Mount this extension only on an administrative MCP surface with independent
    access control. SQLite read-only mode prevents writes; it does not enforce
    row-, artifact-, source-, or caller-level authorization.
    """
    registration_state = getattr(mcp, "__dict__", {}).get("_agora_catalog_tool_mode")
    if registration_state is not None:
        raise RuntimeError(
            f"Catalog tools are already registered in {registration_state!r} mode. "
            "register_catalog_admin_tools() requires a separate administrative MCP surface."
        )
    setattr(mcp, "_agora_catalog_tool_mode", "admin")

    async def query_catalog(sql: str, max_rows: int = 100) -> list[dict]:
        """Run raw read-only SQL against catalog metadata."""
        return ctx.db.execute_readonly(sql, max_rows=max_rows)

    mcp.tool(
        name="query_catalog",
        description=(
            "Administrative extension: run raw read-only SQL against the catalog. "
            "This tool must be exposed only on a separately authorized administrative surface."
        ),
    )(query_catalog)
    LOGGER.info("Registered privileged catalog tool: query_catalog")
