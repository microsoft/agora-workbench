"""Tests for the catalog MCP tools."""

import base64
import pytest
from unittest.mock import AsyncMock, MagicMock

from agora_workbench.data_lake.errors import InvalidRequestError
from agora_workbench.data_lake.execution import AssetFetcher, DataLakeDataManager

from ....data_access.catalog.config import CatalogConfig, SearchConfig
from ....data_access.catalog.db import CatalogDB
from ....catalog_tools import CatalogToolsContext, register_catalog_admin_tools, register_catalog_tools


@pytest.fixture
def db():
    """Create an in-memory catalog database with test data."""
    catalog_db = CatalogDB(db_path=":memory:", vec_dimensions=4)
    catalog_db.open()
    catalog_db.upsert_artifact(
        artifact_id="weather1",
        name="daily_obs.csv",
        storage_uri="/data/weather/daily_obs.csv",
        description="NOAA daily weather observations",
        domain="earthscience",
        source_type="local",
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
        indexed_at="2026-01-01T00:00:00Z",
        embedding=[0.0, 1.0, 0.0, 0.0],
    )
    yield catalog_db
    catalog_db.close()


@pytest.fixture
def mock_embedding_provider():
    provider = MagicMock()
    provider.embed = AsyncMock(return_value=[[0.9, 0.1, 0.0, 0.0]])
    provider.dimensions = 4
    return provider


@pytest.fixture
def ctx(db, mock_embedding_provider):
    config = CatalogConfig(search=SearchConfig(embedding_model="test"))
    return CatalogToolsContext(db=db, embedding_provider=mock_embedding_provider, config=config)


@pytest.fixture
def tools(ctx):
    """Register tools and capture the tool functions."""
    captured = {}
    mock_mcp = MagicMock()

    def capture_tool(name, description):
        def decorator(fn):
            captured[name] = fn
            return fn

        return decorator

    mock_mcp.tool = capture_tool
    register_catalog_tools(mock_mcp, ctx)
    return captured


class TestSearchData:
    """Tests for the search_data tool."""

    @pytest.mark.asyncio
    async def test_basic_search(self, tools):
        results = await tools["search_data"]("weather")
        assert len(results) >= 1
        assert any(r["id"] == "weather1" for r in results)

    @pytest.mark.asyncio
    async def test_domain_filter(self, tools):
        results = await tools["search_data"]("data", domain="powergrid")
        assert all(r.get("domain") == "powergrid" for r in results)

    @pytest.mark.asyncio
    async def test_top_limit(self, tools):
        results = await tools["search_data"]("data", top=1)
        assert len(results) <= 1


class TestGetArtifact:
    """Tests for the get_artifact tool."""

    @pytest.mark.asyncio
    async def test_existing_artifact(self, tools):
        result = await tools["get_artifact"]("weather1")
        assert result["name"] == "daily_obs.csv"
        assert result["domain"] == "earthscience"

    @pytest.mark.asyncio
    async def test_nonexistent_artifact(self, tools):
        result = await tools["get_artifact"]("nonexistent")
        assert "error" in result


@pytest.mark.parametrize("tool_name", ["search_data", "get_artifact"])
@pytest.mark.parametrize("scheme", ["local", "file", "colon", "prefixed-colon", "az", "abfss", "https"])
async def test_legacy_discovery_load_path_resolves_through_catalog(
    tools, ctx, tmp_path, monkeypatch, tool_name, scheme
):
    filename = "catalog-v1:local-file" if "colon" in scheme else "roundtrip.csv"
    source = tmp_path / filename
    source.write_bytes(b"payload")
    monkeypatch.chdir(tmp_path)
    local = scheme in {"local", "file", "colon", "prefixed-colon"}
    storage_uri = {
        "local": str(source),
        "file": source.as_uri(),
        "colon": filename,
        "prefixed-colon": f"./{filename}",
        "az": "az://account/container/roundtrip.csv",
        "abfss": "abfss://container@account.dfs.core.windows.net/roundtrip.csv",
        "https": "https://account.blob.core.windows.net/container/roundtrip.csv",
    }[scheme]
    ctx.db.upsert_artifact(
        artifact_id="roundtrip",
        source_id="roundtrip-source",
        name=filename,
        storage_uri=storage_uri,
        source_type="local" if local else "blob",
        indexed_at="2026-01-01T00:00:00Z",
        embedding=[1.0, 0.0, 0.0, 0.0],
    )
    if tool_name == "search_data":
        hits = await tools[tool_name]("")
        hit = next(hit for hit in hits if hit["id"] == "roundtrip")
    else:
        hit = await tools[tool_name]("roundtrip")
    if local:
        assert hit["load_path"] == f"<local>{storage_uri}</local>"
    else:
        assert hit["load_path"].startswith("<blob>") and hit["load_path"].endswith("</blob>")
        encoded_id = hit["load_path"].removeprefix("<blob>").removesuffix("</blob>")
        assert await ctx.artifact_resolver.resolve(encoded_id) == storage_uri

    fetched = []

    class CatalogFetcher(AssetFetcher):
        def can_handle(self, qualified_name):
            return qualified_name == storage_uri

        async def fetch(self, qualified_name):
            raise AssertionError("Expected streaming fetch")

        async def fetch_to_file(self, qualified_name, dest_path):
            fetched.append(qualified_name)
            dest_path.write_bytes(b"payload")
            return len(b"payload")

    manager = DataLakeDataManager(
        artifact_resolver=None if local else ctx.artifact_resolver,
        allowed_local_roots=[str(tmp_path)] if local else [],
        extra_fetchers=[] if local else [CatalogFetcher()],
        credential=MagicMock(),
    )
    try:
        cached = await manager.get_cache_path(hit["load_path"])
        assert cached.read_bytes() == b"payload"
        assert fetched == ([] if local else [storage_uri])
        if not local:
            with pytest.raises(InvalidRequestError, match="filesystem paths or file://"):
                await manager.get_cache_path(f"<local>{storage_uri}</local>")
            with pytest.raises(ValueError, match="Artifact not found"):
                await manager.get_cache_path("<blob>not-in-catalog</blob>")
        assert fetched == ([] if local else [storage_uri])
    finally:
        await manager.aclose()
    assert ctx.db.get_artifact("roundtrip") is not None


@pytest.mark.parametrize("tool_name", ["search_data", "get_artifact"])
@pytest.mark.parametrize("change", ["locator", "content-revision"])
async def test_remote_discovery_versions_cached_load_references(tools, ctx, tool_name, change):
    first_uri = "az://account/container/first.csv"
    second_uri = "az://account/container/second.csv" if change == "locator" else first_uri
    payloads = {first_uri: b"first"}

    def update(uri, revision):
        ctx.db.upsert_artifact(
            artifact_id="changing",
            source_id="changing-source",
            name="changing.csv",
            storage_uri=uri,
            source_type="blob",
            content_revision=revision,
            embedding=[1.0, 0.0, 0.0, 0.0],
        )

    async def discover():
        if tool_name == "get_artifact":
            return await tools[tool_name]("changing")
        return next(hit for hit in await tools[tool_name]("") if hit["id"] == "changing")

    class RemoteFetcher(AssetFetcher):
        def can_handle(self, qualified_name):
            return qualified_name in payloads

        async def fetch(self, qualified_name):
            return payloads[qualified_name]

        async def fetch_to_file(self, qualified_name, dest_path):
            payload = payloads[qualified_name]
            dest_path.write_bytes(payload)
            return len(payload)

    update(first_uri, "first")
    resolver = ctx.artifact_resolver
    manager = DataLakeDataManager(artifact_resolver=resolver, extra_fetchers=[RemoteFetcher()], credential=MagicMock())
    try:
        first = await discover()
        first_path = await manager.get_cache_path(first["load_path"])
        assert first_path.read_bytes() == b"first"
        assert (await discover())["load_path"] == first["load_path"]
        update(second_uri, "second")
        payloads[second_uri] = b"second"
        second = await discover()
        assert second["load_path"] != first["load_path"]
        assert "az://" not in second["load_path"]
        second_path = await manager.get_cache_path(second["load_path"])
        assert second_path.read_bytes() == b"second"
        assert await manager.get_cache_path(first["load_path"]) == first_path
        assert first_path.read_bytes() == b"first"
        encoded_id = first["load_path"].removeprefix("<blob>").removesuffix("</blob>")
        assert await resolver.resolve(encoded_id) == first_uri
        assert await resolver.resolve("changing") == second_uri
    finally:
        await manager.aclose()


@pytest.mark.parametrize("payload", [b"\xff", b"{", b'["changing",true]', b'["changing",0]'])
async def test_malformed_versioned_load_references_are_rejected(ctx, payload):
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    with pytest.raises(ValueError, match=r"^Invalid legacy catalog load reference\.$"):
        await ctx.artifact_resolver.resolve(f"legacy-catalog-v1:{encoded}")


class TestListDomains:
    """Tests for the list_domains tool."""

    @pytest.mark.asyncio
    async def test_returns_domains(self, tools):
        domains = await tools["list_domains"]()
        assert "earthscience" in domains
        assert "powergrid" in domains
        assert domains == sorted(domains)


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
        """Register legacy tools with an on-disk DB."""
        mock_provider = MagicMock()
        mock_provider.embed = AsyncMock(return_value=[[0.9, 0.1, 0.0, 0.0]])
        mock_provider.dimensions = 4
        config = CatalogConfig(search=SearchConfig(embedding_model="test"))
        ctx = CatalogToolsContext(db=file_db, embedding_provider=mock_provider, config=config)

        captured = {}
        mock_mcp = MagicMock()

        def capture_tool(name, description):
            def decorator(fn):
                captured[name] = fn
                return fn

            return decorator

        mock_mcp.tool = capture_tool
        register_catalog_tools(mock_mcp, ctx)
        return captured

    @pytest.fixture
    def admin_file_tools(self, file_db):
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
        result = await file_tools["query_catalog"]("DELETE FROM artifacts")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_max_rows(self, file_tools):
        results = await file_tools["query_catalog"]("SELECT * FROM artifacts", max_rows=1)
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_admin_query_catalog_selects_rows(self, admin_file_tools):
        results = await admin_file_tools["query_catalog"](
            "SELECT name, domain FROM artifacts ORDER BY name",
        )
        assert results == [
            {"name": "daily_obs.csv", "domain": "earthscience"},
            {"name": "transmission_lines.geojson", "domain": "powergrid"},
        ]

    @pytest.mark.asyncio
    async def test_admin_query_catalog_rejects_writes(self, admin_file_tools):
        with pytest.raises(ValueError, match="Write operations are not permitted"):
            await admin_file_tools["query_catalog"]("DELETE FROM artifacts")


def test_legacy_registration_preserves_all_v02_catalog_tools(ctx, caplog):
    captured = {}
    mock_mcp = MagicMock()

    def capture_tool(name, description):
        def decorator(fn):
            captured[name] = fn
            return fn

        return decorator

    mock_mcp.tool = capture_tool
    register_catalog_tools(mock_mcp, ctx)

    assert set(captured) == {"search_data", "query_catalog", "get_artifact", "list_domains"}
    assert "legacy unscoped catalog tools" in caplog.text


def test_admin_registration_exposes_only_query_catalog(ctx):
    captured = {}
    mock_mcp = MagicMock()

    def capture_tool(name, description):
        def decorator(fn):
            captured[name] = fn
            return fn

        return decorator

    mock_mcp.tool = capture_tool
    register_catalog_admin_tools(mock_mcp, ctx)

    assert set(captured) == {"query_catalog"}
