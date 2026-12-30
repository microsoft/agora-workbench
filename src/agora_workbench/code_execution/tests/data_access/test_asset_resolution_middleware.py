"""
Unit tests for AssetResolutionMiddleware.

Tests the middleware's ability to detect, resolve, and inject asset references
before FastMCP/Pydantic validation runs.
"""

import asyncio
import importlib
from contextlib import asynccontextmanager
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path

from agora_workbench.data_lake import RequestContext

from ...data_access.resolution import (
    AssetResolutionMiddleware,
    _resolved_assets,
)
from ...sessions import Session


def _patch_set_current_session():
    package_name = importlib.import_module(AssetResolutionMiddleware.__module__).__package__
    sessions_module = importlib.import_module(f"{package_name.rsplit('.', 1)[0]}.sessions")
    return patch.object(sessions_module, "set_current_session")


@pytest.fixture
def mock_server():
    """Create a mock CodeExecutionServer for testing."""
    server = MagicMock()
    server._restore_auth_context_for_mcp_session = MagicMock()
    server._clear_auth_context = MagicMock()
    server._get_or_create_session = AsyncMock()

    @asynccontextmanager
    async def session_resource_operation(_session_id):
        yield

    server.session_manager.session_resource_operation = session_resource_operation
    return server


@pytest.fixture
def mock_context():
    """Create a mock MiddlewareContext for testing."""
    context = MagicMock()
    context.message = MagicMock()
    context.message.name = "test_tool"
    context.message.arguments = {}
    context.fastmcp_context = MagicMock()
    context.fastmcp_context.session_id = "test-session-123"
    return context


@pytest.fixture
def mock_session():
    """Create a mock Session with data manager."""
    session = MagicMock(spec=Session)
    session.session_id = "test-session-123"
    session.data = {}
    session._asset_counter = 0
    session.object_store = MagicMock()
    session.object_store.store = MagicMock()
    session.data_manager = MagicMock()
    session.data_manager.get_cache_path = AsyncMock()
    session.extensions = {}
    return session


@pytest.mark.asyncio
class TestAssetResolutionMiddleware:
    """Test suite for AssetResolutionMiddleware."""

    async def test_no_assets_to_resolve(self, mock_server, mock_context):
        """Test that middleware passes through when no assets need resolution."""
        mock_context.message.arguments = {
            "param1": "regular_string",
            "param2": 123,
            "param3": True,
        }

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        result = await middleware.on_call_tool(mock_context, call_next)

        assert result == "result"
        call_next.assert_called_once_with(mock_context)
        assert _resolved_assets.get() == []

    async def test_single_asset_resolution(self, mock_server, mock_context, mock_session):
        """Test resolution of a single asset parameter."""
        mock_context.message.arguments = {
            "grid_file": "<blob>aHR0cHM6Ly9ncmlk</blob>",
            "other_param": "value",
        }

        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/grid.nc")

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            result = await middleware.on_call_tool(mock_context, call_next)

        assert result == "result"

        # Verify asset was resolved
        mock_session.data_manager.get_cache_path.assert_called_once()
        (asset_id,) = mock_session.data_manager.get_cache_path.call_args.args
        context = mock_session.data_manager.get_cache_path.call_args.kwargs["context"]
        assert asset_id == "<blob>aHR0cHM6Ly9ncmlk</blob>"
        assert context == RequestContext(request_id="test-session-123")

        # Verify argument was replaced with cache path
        assert mock_context.message.arguments["grid_file"] == "/cache/grid.nc"
        assert mock_context.message.arguments["other_param"] == "value"

        # Verify metadata was stored
        resolved = _resolved_assets.get()
        assert len(resolved) == 1
        assert resolved[0][0] == "grid_file"  # param_name

    async def test_multiple_assets_resolution(self, mock_server, mock_context, mock_session):
        """Test resolution of multiple asset parameters in a single call."""
        mock_context.message.arguments = {
            "grid_file": "<blob>aHR0cHM6Ly9ncmlk</blob>",
            "config_file": "<blob>Y29uZmlnLmpzb24=</blob>",
            "regular_param": "not_an_asset",
        }

        mock_server._get_or_create_session.return_value = mock_session

        # Mock returns paths based on which parameter is being resolved
        cache_paths_by_id = {
            "<blob>aHR0cHM6Ly9ncmlk</blob>": Path("/cache/grid.nc"),
            "<blob>Y29uZmlnLmpzb24=</blob>": Path("/cache/config.json"),
        }

        async def mock_get_cache_path(asset_id, **kwargs):
            return cache_paths_by_id.get(asset_id, Path("/cache/unknown.nc"))

        mock_session.data_manager.get_cache_path.side_effect = mock_get_cache_path

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            result = await middleware.on_call_tool(mock_context, call_next)

        assert result == "result"

        # Verify both assets were resolved
        assert mock_session.data_manager.get_cache_path.call_count == 2

        # Verify arguments were replaced
        assert mock_context.message.arguments["grid_file"] == "/cache/grid.nc"
        assert mock_context.message.arguments["config_file"] == "/cache/config.json"
        assert mock_context.message.arguments["regular_param"] == "not_an_asset"

        # Verify metadata for both assets
        resolved = _resolved_assets.get()
        assert len(resolved) == 2

    async def test_asset_resolution_failure(self, mock_server, mock_context, mock_session):
        """Test proper error handling when asset resolution fails."""
        mock_context.message.arguments = {
            "grid_file": "<blob>invalid_asset_id</blob>",
        }

        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.side_effect = Exception("Asset not found")

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock()

        with _patch_set_current_session():
            with pytest.raises(RuntimeError, match="Failed to resolve DataLake asset"):
                await middleware.on_call_tool(mock_context, call_next)

        # Verify cleanup was called
        mock_server._clear_auth_context.assert_called_once()

    @pytest.mark.parametrize("closed", [True, False], ids=["closed", "unclosed"])
    @pytest.mark.parametrize("path_kind", ["absolute", "uri", "traversal", "encoded-uri"])
    async def test_default_session_rejects_local_assets_without_injection(
        self, mock_server, mock_context, tmp_path, path_kind, closed
    ):
        source = tmp_path / "host.txt"
        source.write_text("host data")
        child = tmp_path / "child"
        child.mkdir()
        path = {
            "absolute": str(source),
            "uri": source.as_uri(),
            "traversal": str(child / ".." / source.name),
            "encoded-uri": f"{child.as_uri()}/%2e%2e/{source.name}",
        }[path_kind]
        reference = f"<local>{path}" + ("</local>" if closed else "")
        arguments = {"asset": reference, "note": "ordinary text"}
        mock_context.message.arguments = arguments.copy()
        with patch(
            "agora_workbench.code_execution.data_access.manager.create_storage_credential", side_effect=ImportError
        ):
            session = Session("local-test", {}, "test", "user@tenant", "token", {})
        mock_server._get_or_create_session.return_value = session
        call_next = AsyncMock()
        try:
            with _patch_set_current_session(), patch.object(session.object_store, "store") as store:
                with pytest.raises(RuntimeError, match="Failed to resolve DataLake asset") as exc:
                    await AssetResolutionMiddleware(mock_server).on_call_tool(mock_context, call_next)
            assert isinstance(exc.value.__cause__, PermissionError)
            call_next.assert_not_awaited()
            store.assert_not_called()
            assert mock_context.message.arguments == arguments
            assert session._asset_counter == 0
            assert list(session.data_manager._cache_dir.iterdir()) == []
            mock_server._clear_auth_context.assert_called_once()
        finally:
            await session.aclose()

    async def test_session_lookup_failure_clears_auth_context(self, mock_server, mock_context):
        mock_context.message.arguments = {"grid_file": "<blob>test</blob>"}
        mock_server._get_or_create_session.side_effect = ValueError("session unavailable")

        with pytest.raises(ValueError, match="session unavailable"):
            await AssetResolutionMiddleware(mock_server).on_call_tool(mock_context, AsyncMock())

        mock_server._clear_auth_context.assert_called_once()

    async def test_cancellation_during_resolution_clears_auth_context(
        self,
        mock_server,
        mock_context,
        mock_session,
    ):
        mock_context.message.arguments = {"grid_file": "<blob>test</blob>"}
        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.side_effect = asyncio.CancelledError()

        with _patch_set_current_session():
            with pytest.raises(asyncio.CancelledError):
                await AssetResolutionMiddleware(mock_server).on_call_tool(mock_context, AsyncMock())

        mock_server._clear_auth_context.assert_called_once()

    async def test_resource_lease_covers_downstream_tool_execution(
        self,
        mock_server,
        mock_context,
        mock_session,
    ):
        mock_context.message.arguments = {"grid_file": "<blob>test</blob>"}
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/test")
        lease_active = False
        session_resolved = False

        async def get_session(_tool_name, *, session_id):
            nonlocal session_resolved
            assert session_id == "test-session-123"
            session_resolved = True
            return mock_session

        @asynccontextmanager
        async def session_resource_operation(_session_id):
            nonlocal lease_active
            assert session_resolved
            lease_active = True
            try:
                yield
            finally:
                lease_active = False

        def assert_lease(_context):
            assert lease_active
            return "result"

        mock_server._get_or_create_session.side_effect = get_session
        mock_server.session_manager.session_resource_operation = session_resource_operation
        call_next = AsyncMock(side_effect=assert_lease)
        with _patch_set_current_session():
            assert await AssetResolutionMiddleware(mock_server).on_call_tool(mock_context, call_next) == "result"
        assert not lease_active

    async def test_catalog_request_snapshot_covers_resolution_and_tool_execution(
        self,
        mock_server,
        mock_context,
        mock_session,
    ):
        mock_context.message.arguments = {"grid_file": "<blob>test</blob>"}
        mock_server._get_or_create_session.return_value = mock_session

        snapshot_active = False

        class _SnapshotContext:
            def __enter__(self):
                nonlocal snapshot_active
                snapshot_active = True

            def __exit__(self, *_args):
                nonlocal snapshot_active
                snapshot_active = False
                return False

        class _Resolver:
            def bind_request_snapshot(self):
                return _SnapshotContext()

        catalog_binding = MagicMock()
        catalog_binding.resolver = _Resolver()
        mock_session.extensions = {"catalog": catalog_binding}

        async def _get_cache_path(_asset_id, **_kwargs):
            assert snapshot_active
            return Path("/cache/test")

        def _call_next(_context):
            assert snapshot_active
            return "result"

        mock_session.data_manager.get_cache_path.side_effect = _get_cache_path
        call_next = AsyncMock(side_effect=_call_next)

        with _patch_set_current_session():
            assert await AssetResolutionMiddleware(mock_server).on_call_tool(mock_context, call_next) == "result"
        assert not snapshot_active

    @pytest.mark.parametrize(
        "secret_uri",
        [
            "https://user:password@example.com/data?sig=secret#fragment",
            "*" * 6 + "example.com/data?sig=secret#fragment",
            "s3://bucket/object?token=secret#fragment",
        ],
    )
    async def test_asset_resolution_failure_redacts_uri_credentials(
        self,
        mock_server,
        mock_context,
        mock_session,
        secret_uri,
    ):
        """Agent-facing resolution failures must not expose credentials from causes."""
        mock_context.message.arguments = {"grid_file": f"<blob>{secret_uri}</blob>"}
        mock_server._get_or_create_session.return_value = mock_session
        original_error = RuntimeError(f"provider failed for {secret_uri}")
        mock_session.data_manager.get_cache_path.side_effect = original_error

        middleware = AssetResolutionMiddleware(mock_server)

        with _patch_set_current_session():
            with pytest.raises(RuntimeError) as exc_info:
                await middleware.on_call_tool(mock_context, AsyncMock())

        assert "password" not in str(exc_info.value)
        assert "secret" not in str(exc_info.value)
        assert "?" not in str(exc_info.value)
        assert exc_info.value.__cause__ is original_error

    async def test_different_asset_types(self, mock_server, mock_context, mock_session):
        """Test resolution of different asset types (blob, sql, etc.)."""
        mock_context.message.arguments = {
            "blob_file": "<blob>YmxvYl9pZA==</blob>",
            "sql_query": "<sql>c3FsX3F1ZXJ5X2lk</sql>",
            "delta_table": "<delta>ZGVsdGFfdGFibGU=</delta>",
        }

        mock_server._get_or_create_session.return_value = mock_session

        cache_paths = {
            "<blob>YmxvYl9pZA==</blob>": Path("/cache/blob.nc"),
            "<sql>c3FsX3F1ZXJ5X2lk</sql>": Path("/cache/query_results.csv"),
            "<delta>ZGVsdGFfdGFibGU=</delta>": Path("/cache/delta_table.parquet"),
        }

        async def mock_get_cache_path(asset_id, **kwargs):
            return cache_paths[asset_id]

        mock_session.data_manager.get_cache_path.side_effect = mock_get_cache_path

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            result = await middleware.on_call_tool(mock_context, call_next)

        assert result == "result"

        # Verify all asset types were resolved
        assert mock_context.message.arguments["blob_file"] == "/cache/blob.nc"
        assert mock_context.message.arguments["sql_query"] == "/cache/query_results.csv"
        assert mock_context.message.arguments["delta_table"] == "/cache/delta_table.parquet"

    async def test_session_setup_and_cleanup(self, mock_server, mock_context, mock_session):
        """Test that session and auth context are properly set up and cleaned up."""
        mock_context.message.arguments = {"param": "<blob>test</blob>"}

        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/test")

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session() as mock_set_session:
            await middleware.on_call_tool(mock_context, call_next)

        # Verify session was set and cleared
        assert mock_set_session.call_count == 2
        mock_set_session.assert_any_call(mock_session)
        mock_set_session.assert_any_call(None)

        # Verify auth context was restored and cleared
        mock_server._restore_auth_context_for_mcp_session.assert_called_once()
        mock_server._clear_auth_context.assert_called_once()

    async def test_empty_arguments(self, mock_server, mock_context):
        """Test handling of None or empty arguments."""
        mock_context.message.arguments = None

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        result = await middleware.on_call_tool(mock_context, call_next)

        assert result == "result"
        assert _resolved_assets.get() == []

    async def test_session_id_extraction(self, mock_server, mock_context, mock_session):
        """Test extraction of session ID from FastMCP context."""
        mock_context.message.arguments = {"asset": "<blob>test</blob>"}
        mock_context.fastmcp_context.session_id = "custom-session-456"

        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/test")

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            await middleware.on_call_tool(mock_context, call_next)

        # Verify session was created with correct session_id
        mock_server._restore_auth_context_for_mcp_session.assert_called_once_with("custom-session-456")

    async def test_missing_context_session_id_falls_back_to_unscoped_session(
        self,
        mock_server,
        mock_context,
        mock_session,
    ):
        class MissingSessionContext:
            @property
            def session_id(self):
                raise AttributeError("session unavailable")

        mock_context.message.arguments = {"asset": "<blob>test</blob>"}
        mock_context.fastmcp_context = MissingSessionContext()
        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/test")

        with _patch_set_current_session():
            await AssetResolutionMiddleware(mock_server).on_call_tool(mock_context, AsyncMock(return_value="result"))

        mock_server._restore_auth_context_for_mcp_session.assert_called_once_with(None)
        mock_server._get_or_create_session.assert_awaited_once_with("test_tool", session_id=None)

    async def test_asset_counter_increments(self, mock_server, mock_context, mock_session):
        """Test that asset counter increments for each resolution."""
        mock_context.message.arguments = {
            "asset1": "<blob>first</blob>",
            "asset2": "<blob>second</blob>",
        }

        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/file")

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            await middleware.on_call_tool(mock_context, call_next)

        # Verify counter was incremented twice
        assert mock_session._asset_counter == 2

    async def test_object_store_metadata(self, mock_server, mock_context, mock_session):
        """Test that asset metadata is stored in session object store."""
        asset_id = "<blob>test_asset_id</blob>"
        cache_path = "/cache/test.nc"

        mock_context.message.arguments = {"grid": asset_id}
        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path(cache_path)

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            await middleware.on_call_tool(mock_context, call_next)

        # Verify metadata was stored
        mock_session.object_store.store.assert_called_once()
        call_args = mock_session.object_store.store.call_args

        # Check that the stored metadata contains qualified_name and cache_path
        stored_key = call_args[0][0]
        stored_metadata = call_args[0][1]

        assert stored_key.startswith("_asset_grid_")
        assert stored_metadata["qualified_name"] == asset_id
        assert stored_metadata["cache_path"] == cache_path

    async def test_arguments_copy_not_mutated(self, mock_server, mock_context, mock_session):
        """Test that original arguments are copied before mutation."""
        original_args = {
            "asset": "<blob>test</blob>",
            "other": "value",
        }
        mock_context.message.arguments = original_args.copy()

        mock_server._get_or_create_session.return_value = mock_session
        mock_session.data_manager.get_cache_path.return_value = Path("/cache/test")

        middleware = AssetResolutionMiddleware(mock_server)
        call_next = AsyncMock(return_value="result")

        with _patch_set_current_session():
            await middleware.on_call_tool(mock_context, call_next)

        # Verify context.message.arguments was updated (not the original)
        assert mock_context.message.arguments["asset"] == "/cache/test"
        assert mock_context.message.arguments["other"] == "value"
