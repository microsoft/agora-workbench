"""Privileged MCP tools for server-side catalog administration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import FastMCP

from .data_access.catalog import CatalogConfig, CatalogDB
from .data_access.catalog.embeddings import EmbeddingProvider

LOGGER = logging.getLogger(__name__)


@dataclass
class CatalogToolsContext:
    """Holds the initialized catalog state for tool handlers."""

    db: CatalogDB
    embedding_provider: Optional[EmbeddingProvider]
    config: CatalogConfig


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
