"""Tests for the catalog MCP tools."""

import pytest
from unittest.mock import MagicMock

from ....data_access.catalog.config import CatalogConfig, SearchConfig
from ....data_access.catalog.db import CatalogDB
from ....catalog_tools import CatalogToolsContext, register_catalog_admin_tools


class TestQueryCatalog:
    """Tests for the privileged query_catalog extension."""

    @pytest.fixture
    def file_db(self, tmp_path):
        """On-disk DB required for read-only connections."""
        db_path = tmp_path / "catalog.db"
        catalog_db = CatalogDB(db_path=str(db_path), vec_dimensions=4)
        catalog_db.open()
        catalog_db.upsert_artifact(
            artifact_id="weather1",
            name="daily_obs.csv",
            storage_uri="/data/weather/daily_obs.csv",
            description="NOAA daily weather observations",
            domain="earthscience",
            source_type="local",
            content_type="text/csv",
            size_bytes=2048,
            indexed_at="2026-01-01T00:00:00Z",
            embedding=[1.0, 0.0, 0.0, 0.0],
        )
        catalog_db.upsert_artifact(
            artifact_id="grid1",
            name="transmission_lines.geojson",
            storage_uri="/data/grid/lines.geojson",
            description="US power grid transmission lines",
            domain="powergrid",
            source_type="local",
            content_type="application/geo+json",
            size_bytes=10000000,
            indexed_at="2026-01-01T00:00:00Z",
            embedding=[0.0, 1.0, 0.0, 0.0],
        )
        yield catalog_db
        catalog_db.close()

    @pytest.fixture
    def file_tools(self, file_db):
        """Register the privileged SQL extension with an on-disk DB."""
        config = CatalogConfig(search=SearchConfig(embedding_model="none"))
        ctx = CatalogToolsContext(db=file_db, embedding_provider=None, config=config)
        captured = {}
        mock_mcp = MagicMock()

        def capture_tool(name, description):
            def decorator(fn):
                captured[name] = fn
                return fn

            return decorator

        mock_mcp.tool = capture_tool
        register_catalog_admin_tools(mock_mcp, ctx)
        return captured

    @pytest.mark.asyncio
    async def test_select_query(self, file_tools):
        results = await file_tools["query_catalog"]("SELECT name, domain FROM artifacts ORDER BY name")
        assert len(results) == 2
        assert results[0]["name"] == "daily_obs.csv"

    @pytest.mark.asyncio
    async def test_filter_by_content_type(self, file_tools):
        results = await file_tools["query_catalog"]("SELECT name FROM artifacts WHERE content_type = 'text/csv'")
        assert len(results) == 1
        assert results[0]["name"] == "daily_obs.csv"

    @pytest.mark.asyncio
    async def test_aggregation(self, file_tools):
        results = await file_tools["query_catalog"]("SELECT domain, COUNT(*) as cnt FROM artifacts GROUP BY domain")
        assert len(results) == 2

    @pytest.mark.asyncio
    async def test_rejects_write(self, file_tools):
        with pytest.raises(ValueError, match="Write operations are not permitted"):
            await file_tools["query_catalog"]("DELETE FROM artifacts")

    @pytest.mark.asyncio
    async def test_max_rows(self, file_tools):
        results = await file_tools["query_catalog"]("SELECT * FROM artifacts", max_rows=1)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_admin_query_catalog_selects_rows(self, file_tools):
        results = await file_tools["query_catalog"](
            "SELECT name, domain FROM artifacts ORDER BY name",
        )
        assert results == [
            {"name": "daily_obs.csv", "domain": "earthscience"},
            {"name": "transmission_lines.geojson", "domain": "powergrid"},
        ]

    def test_admin_registration_exposes_only_query_catalog(self, file_tools):
        assert set(file_tools) == {"query_catalog"}
