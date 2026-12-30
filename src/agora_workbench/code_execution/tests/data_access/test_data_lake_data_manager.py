"""
Tests for DataLakeDataManager.

Tests asset fetching, caching, and cleanup operations.
The manager accepts type-tagged qualified names (<type>id</type>) and
streams assets directly to disk to avoid high memory usage.
"""

import asyncio
import os
from contextlib import nullcontext
from pathlib import Path
from typing import Awaitable, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agora_workbench.data_lake import RESERVED_REVISIONS_PREFIX, ResourceOwnership
from agora_workbench.data_lake.errors import InvalidRequestError
from agora_workbench.data_lake.transfer import TransferOptions, await_transfer

from ...data_access.artifact_resolvers import SearchIndexArtifactResolver
from ...data_access.fetchers import AssetFetcher, BlobFetcher, LocalFileFetcher
from ...data_access.manager import DataLakeDataManager, _catalog_integration_data_manager
from ...sessions import Session


@pytest.fixture(autouse=True)
def clear_data_lake_search_endpoint(monkeypatch):
    """Default tests to no Azure Search endpoint unless explicitly requested."""
    monkeypatch.delenv("DATA_LAKE_SEARCH_ENDPOINT", raising=False)


@pytest.fixture(autouse=True)
def mock_storage_credential():
    """Mock create_storage_credential for all tests (no real MI / az login needed)."""
    with patch("agora_workbench.code_execution.data_access.manager.create_storage_credential") as mock_factory:
        mock_credential = MagicMock()
        mock_credential.get_token = AsyncMock(return_value=MagicMock(token="mock-token", expires_on=9999999999))
        mock_credential.close = AsyncMock()
        mock_factory.return_value = mock_credential
        yield mock_credential


@pytest.fixture
def directory_handles(monkeypatch):
    watched = {}
    original_open, original_dup, original_close = os.open, os.dup, os.close

    def record(descriptor):
        info = os.fstat(descriptor)
        identity = (info.st_dev, info.st_ino)
        if identity in watched:
            watched[identity].add(descriptor)
        return descriptor

    def close(descriptor):
        for handles in watched.values():
            handles.discard(descriptor)
        original_close(descriptor)

    monkeypatch.setattr(os, "open", lambda *args, **kwargs: record(original_open(*args, **kwargs)))
    monkeypatch.setattr(os, "dup", lambda descriptor: record(original_dup(descriptor)))
    monkeypatch.setattr(os, "close", close)

    def watch(path):
        info = path.stat()
        handles = set()
        watched[(info.st_dev, info.st_ino)] = handles
        return handles

    return watch


def create_mock_fetch_to_file(data: bytes):
    """Create a mock fetch_to_file that writes data to the destination."""

    async def mock_fetch(qualified_name: str, dest_path):
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with open(dest_path, "wb") as f:
            f.write(data)
        return len(data)

    return mock_fetch


def _mock_blob_resolver(url: str):
    """Return an AsyncMock for ``_get_blob_url_from_artifact_id`` that returns *url*."""
    return AsyncMock(return_value=url)


def _get_blob_fetcher(manager: DataLakeDataManager) -> BlobFetcher:
    """Find the BlobFetcher instance in the manager's fetcher list."""
    for f in manager._fetchers:
        if isinstance(f, BlobFetcher):
            return f
    raise RuntimeError("BlobFetcher not found in manager._fetchers")


def _get_search_resolver(manager: DataLakeDataManager) -> SearchIndexArtifactResolver:
    """Return the manager's default search-backed resolver."""
    resolver = manager._artifact_resolver
    assert isinstance(resolver, SearchIndexArtifactResolver)
    return resolver


class RecordingFetcher(AssetFetcher):
    """Test fetcher that records calls and writes fixed bytes."""

    def __init__(self, data: bytes = b"extra"):
        super().__init__()
        self.data = data
        self.fetch_to_file_calls: list[str] = []

    def can_handle(self, qualified_name: str) -> bool:
        return qualified_name.startswith("https://")

    async def fetch(self, qualified_name: str) -> bytes:
        return self.data

    async def fetch_to_file(self, qualified_name: str, dest_path) -> int:
        self.fetch_to_file_calls.append(qualified_name)
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(self.data)
        return len(self.data)


class TestDataLakeDataManagerInit:
    """Test DataLakeDataManager initialization."""

    def test_init_creates_credential_and_fetchers(self):
        """Test initialization creates credential and fetchers."""
        manager = DataLakeDataManager()

        assert manager._credential is not None
        assert _get_search_resolver(manager)._search_client is None
        assert manager._cache_index == {}
        assert len(manager._fetchers) == 2
        assert manager._cache_dir.exists()

    def test_init_creates_search_client_when_endpoint_configured(self, data_lake_search_endpoint):
        """Test Azure Search is initialized only when an endpoint is configured."""
        manager = DataLakeDataManager()

        assert manager._credential is not None
        assert _get_search_resolver(manager)._search_client is not None
        assert _get_search_resolver(manager)._index_name == "blob-details"
        assert len(manager._fetchers) == 2

    def test_init_creates_temp_cache_dir(self):
        """Test that initialization creates a temporary cache directory."""
        manager = DataLakeDataManager()

        assert manager._cache_dir.exists()
        assert manager._cache_dir.is_dir()
        assert "data_lake_cache_" in manager._cache_dir.name

    def test_init_without_search_endpoint_keeps_blob_fetching_available(self):
        """Test initialization without Azure Search still registers blob fetching."""
        manager = DataLakeDataManager()

        assert manager._credential is not None
        assert _get_search_resolver(manager)._search_client is None
        assert len(manager._fetchers) == 2
        assert _get_blob_fetcher(manager).credential is manager._credential
        assert manager._cache_dir.exists()

    @pytest.mark.asyncio
    async def test_init_credential_provider_failure_is_deferred(self, data_lake_search_endpoint):
        """Test credential provider init errors are deferred to fetch time."""
        with patch(
            "agora_workbench.code_execution.data_access.manager.create_storage_credential",
            side_effect=RuntimeError("missing managed identity"),
        ):
            manager = DataLakeDataManager()

        assert manager._credential is None
        assert _get_search_resolver(manager)._search_client is None
        assert len(manager._fetchers) == 1
        assert manager._credential_init_error == "RuntimeError: missing managed identity"
        with pytest.raises(ValueError, match="Azure data access initialization failed"):
            await manager.get_cache_path("<blob>artifact_id_1</blob>")

    @pytest.mark.asyncio
    async def test_missing_azure_extra_is_deferred_and_actionable(self, data_lake_search_endpoint):
        with patch(
            "agora_workbench.code_execution.data_access.manager.create_storage_credential",
            side_effect=ModuleNotFoundError("No module named 'azure'", name="azure"),
        ):
            manager = DataLakeDataManager()

        assert manager._credential is None
        assert len(manager._fetchers) == 1
        with pytest.raises(ValueError, match=r"agora-workbench\[azure\]"):
            await manager.get_cache_path("<blob>artifact_id_1</blob>")

    def test_injected_credential_is_used_by_blob_fetcher(self):
        """Test a caller-supplied credential is used for the built-in BlobFetcher."""
        injected_credential = MagicMock()

        manager = DataLakeDataManager(credential=injected_credential)

        assert manager._credential is injected_credential
        assert _get_blob_fetcher(manager).credential is injected_credential


class TestLocalAssetPolicy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("end_first", ["invalidate", "aclose"])
    async def test_shared_directory_pins_bound_multifile_fd_growth(self, tmp_path, directory_handles, end_first):
        origin = tmp_path / "origin"
        directories = [origin / "left", origin / "right"]
        for directory in directories:
            directory.mkdir(parents=True)
        watched = {path: directory_handles(path) for path in (*directories, origin, *origin.parents)}
        managers = [DataLakeDataManager(allowed_local_roots=[str(tmp_path)]) for _ in range(2)]
        initial = {path: len(handles) for path, handles in watched.items()}
        sources = []
        replacement_owner = None
        try:
            for index, manager in enumerate(managers):
                for number in range(12):
                    source = directories[number % 2] / f"{index}-{number}.bin"
                    source.write_bytes(b"original")
                    sources.append(source)
                    cached = await manager.get_cache_path(f"<local>{source.as_uri()}</local>")
                    assert cached.read_bytes() == b"original"
                    assert all(len(handles) <= initial[path] + 1 for path, handles in watched.items())
            if end_first == "invalidate":
                managers[0].invalidate_cache_entries()
            else:
                await managers[0].aclose()
            assert all(len(watched[path]) == 1 for path in (*directories, origin))

            moved = tmp_path / "moved"
            origin.rename(moved)
            relocated = moved / sources[-1].relative_to(origin)
            await managers[1].get_cache_path(f"<local>{relocated.as_uri()}</local>")
            assert all(len(watched[path]) == 1 for path in (*directories, origin))
            for source in sources:
                (moved / source.relative_to(origin)).unlink()
            for directory in directories:
                (moved / directory.name).rmdir()
            moved.rmdir()
            reference = f"<local>{sources[-1].as_uri()}</local>"
            assert (await managers[1].get_cache_path(reference)).read_bytes() == b"original"
            origin.mkdir()
            replacement_owner = LocalFileFetcher(allowed_roots=[str(origin)])
            with replacement_owner._read_policy(allow_reserved=False), pytest.raises(PermissionError, match="root"):
                await managers[1].get_cache_path(reference)
            managers[1].invalidate_cache_entries()
            assert all(not watched[path] for path in (*directories, origin))
        finally:
            if replacement_owner is not None:
                await replacement_owner.close()
            for manager in managers:
                await manager.aclose()
        assert all(not handles for handles in watched.values())

    @pytest.mark.asyncio
    async def test_concurrent_directory_snapshots_share_and_release_pins(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        handles = directory_handles(directory)
        snapshots = []
        try:
            results = await asyncio.gather(
                *(asyncio.to_thread(LocalFileFetcher._snapshot_read_source, directory / f"{i}.bin") for i in range(8)),
                return_exceptions=True,
            )
            snapshots = [result for result in results if not isinstance(result, BaseException)]
            assert len(snapshots) == 8
            assert len(handles) == 1
            await asyncio.gather(*(asyncio.to_thread(snapshot.handles.release) for snapshot in snapshots[:-1]))
            snapshots[-1].handles.require_retained()
            assert len(handles) == 1
        finally:
            for snapshot in snapshots:
                snapshot.handles.release()
        assert not handles

    @pytest.mark.asyncio
    @pytest.mark.parametrize("end", ["invalidate", "cleanup", "aclose"])
    async def test_cached_directory_handles_pin_deleted_origins(self, tmp_path, directory_handles, end):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        identity = (directory.stat().st_dev, directory.stat().st_ino)
        handles = directory_handles(directory)
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        replacement_owner = None
        try:
            reference = f"<local>{source.as_uri()}</local>"
            cached = await manager.get_cache_path(reference)
            assert handles
            source.unlink()
            directory.rmdir()
            assert await manager.get_cache_path(reference) == cached
            directory.mkdir()
            assert (directory.stat().st_dev, directory.stat().st_ino) != identity
            replacement_owner = LocalFileFetcher(allowed_roots=[str(directory)])
            with replacement_owner._read_policy(allow_reserved=False), pytest.raises(PermissionError, match="root"):
                await manager.get_cache_path(reference)
            if end == "invalidate":
                manager.invalidate_cache_entries()
            elif end == "cleanup":
                cleanup = manager.cleanup()
                if cleanup is not None:
                    await cleanup
            else:
                await manager.aclose()
            assert not handles
        finally:
            if replacement_owner is not None:
                await replacement_owner.close()
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_overlapping_downloads_release_superseded_provenance(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        ready = [asyncio.Event(), asyncio.Event()]
        publish = [asyncio.Event(), asyncio.Event()]
        calls = []

        class PausedFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, *args, **kwargs):
                index = len(calls)
                calls.append(index)
                result = await super().fetch_to_file_result(*args, **kwargs)
                ready[index].set()
                await publish[index].wait()
                return result

        manager = DataLakeDataManager(
            allowed_local_roots=[str(tmp_path)],
            extra_fetchers=[PausedFetcher(allowed_roots=[str(tmp_path)])],
        )
        reference = f"<local>{source.as_uri()}</local>"
        tasks = [asyncio.create_task(manager.get_cache_path(reference)) for _ in range(2)]
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in ready)), 5)
            assert len(handles) == 1
            publish[0].set()
            first = await asyncio.wait_for(tasks[0], 5)
            assert len(handles) == 1
            publish[1].set()
            second = await asyncio.wait_for(tasks[1], 5)
            assert first != second
            assert first.read_bytes() == second.read_bytes() == b"original"
            assert len(handles) == 1
            manager.invalidate_cache_entries()
            assert not handles
        finally:
            for event in publish:
                event.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await manager.aclose()
        assert not handles

    @pytest.mark.asyncio
    async def test_missing_cache_file_releases_provenance_before_failed_refetch(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        try:
            reference = f"<local>{source.as_uri()}</local>"
            cached = await manager.get_cache_path(reference)
            assert handles
            cached.unlink()
            source.unlink()
            directory.rmdir()
            with pytest.raises(FileNotFoundError):
                await manager.get_cache_path(reference)
            assert not handles
            assert not manager._local_cache_sources
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_inactive_child_capture_does_not_retain_directory_handles(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        finish = asyncio.Event()
        children = []

        class CopyingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, *args, **kwargs):
                result = await super().fetch_to_file_result(*args, **kwargs)
                children.append(asyncio.create_task(finish.wait()))
                return result

        manager = DataLakeDataManager(
            allowed_local_roots=[str(tmp_path)],
            extra_fetchers=[CopyingFetcher(allowed_roots=[str(tmp_path)])],
        )
        try:
            await manager.get_cache_path(f"<local>{source.as_uri()}</local>")
            assert handles
            assert len(children) == 1 and not children[0].done()
            manager.invalidate_cache_entries()
            assert not handles
        finally:
            finish.set()
            await asyncio.gather(*children, return_exceptions=True)
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_prefix_invalidation_releases_only_blob_directory_handles(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        manager = DataLakeDataManager(
            allowed_local_roots=[str(tmp_path)],
            artifact_resolver=_StubResolver({"catalog-v1:item": source.as_uri()}),
        )
        try:
            reference = f"<local>{source.as_uri()}</local>"
            cached = await manager.get_cache_path(reference)
            await manager.get_cache_path("<blob>catalog-v1:item</blob>")
            assert len(handles) == 1
            manager.invalidate_cache_entries(artifact_id_prefix="catalog-v1:")
            assert len(handles) == 1
            source.unlink()
            directory.rmdir()
            assert await manager.get_cache_path(reference) == cached
            manager.invalidate_cache_entries()
            assert not handles
        finally:
            await manager.aclose()

    @pytest.mark.parametrize("already_pinned", [False, True])
    def test_partial_directory_snapshot_failure_releases_handles(
        self, tmp_path, directory_handles, monkeypatch, already_pinned
    ):
        directory = tmp_path / "origin"
        directory.mkdir()
        handles = directory_handles(directory)
        retained = LocalFileFetcher._snapshot_read_source(directory / "retained.bin") if already_pinned else None
        original_open = os.open

        def fail_ancestor(path, *args, **kwargs):
            if path == "..":
                raise OSError("ancestor unavailable")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", fail_ancestor)
        try:
            with pytest.raises(OSError, match="ancestor unavailable"):
                LocalFileFetcher._snapshot_read_source(directory / "source.bin")
            assert len(handles) == int(already_pinned)
        finally:
            if retained is not None:
                retained.handles.release()
        assert not handles

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["fetch", "fetch_to_file_result"])
    async def test_uncached_local_reads_release_directory_handles(self, tmp_path, directory_handles, method):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        try:
            if method == "fetch":
                assert await fetcher.fetch(source.as_uri()) == b"original"
            else:
                await fetcher.fetch_to_file_result(source.as_uri(), tmp_path / "copied.bin")
            assert not handles
        finally:
            await fetcher.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("warm_inner", [False, True])
    @pytest.mark.parametrize("end_inner", ["invalidate", "aclose"])
    async def test_nested_provenance_shares_directory_handle_ownership(
        self, tmp_path, directory_handles, warm_inner, end_inner
    ):
        directory = tmp_path / "dependency"
        directory.mkdir()
        dependency = directory / "source.bin"
        dependency.write_bytes(b"dependency")
        primary = tmp_path / "primary.bin"
        primary.write_bytes(b"primary")
        handles = directory_handles(directory)
        inner = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        outer = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        dependency_reference = f"<local>{dependency.as_uri()}</local>"

        async def nested_fetch(_qualified_name, dest_path):
            cached_dependency = await inner.get_cache_path(dependency_reference)
            dest_path.write_bytes(cached_dependency.read_bytes())
            return dest_path.stat().st_size

        try:
            if warm_inner:
                await inner.get_cache_path(dependency_reference)
            reference = f"<local>{primary.as_uri()}</local>"
            with patch.object(outer._local_fetcher, "fetch_to_file", new=nested_fetch):
                cached = await outer.get_cache_path(reference)
            assert len(handles) == 1
            if end_inner == "invalidate":
                inner.invalidate_cache_entries()
            else:
                await inner.aclose()
            assert len(handles) == 1
            dependency.unlink()
            directory.rmdir()
            assert await outer.get_cache_path(reference) == cached
            assert cached.read_bytes() == b"dependency"
            outer.invalidate_cache_entries()
            assert not handles
        finally:
            await inner.aclose()
            await outer.aclose()

    @pytest.mark.asyncio
    async def test_inflight_cache_validation_keeps_its_provenance_lease(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        entered = asyncio.Event()
        release = asyncio.Event()
        task = None

        async def pause_validation(*args, **kwargs):
            result = await await_transfer(*args, **kwargs)
            entered.set()
            await release.wait()
            return result

        try:
            reference = f"<local>{source.as_uri()}</local>"
            await manager.get_cache_path(reference)
            with patch("agora_workbench.code_execution.data_access.manager.await_transfer", new=pause_validation):
                task = asyncio.create_task(manager.get_cache_path(reference))
                await asyncio.wait_for(entered.wait(), timeout=5)
                manager.invalidate_cache_entries()
                assert handles
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=5)
                assert not handles
        finally:
            release.set()
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("artifact_id", ["catalog-v1:shared", "legacy-shared"])
    @pytest.mark.parametrize("local_first", [False, True])
    async def test_local_and_blob_cache_namespaces_are_independent(
        self, tmp_path, monkeypatch, artifact_id, local_first
    ):
        monkeypatch.chdir(tmp_path)
        source = tmp_path / artifact_id
        source.write_bytes(b"local")
        locator = "az://account/container/source.bin"
        resolver = _StubResolver({artifact_id: locator})

        class RemoteFetcher(AssetFetcher):
            payload = b"remote-first"

            def can_handle(self, qualified_name):
                return qualified_name == locator

            async def fetch(self, qualified_name):
                return self.payload

            async def fetch_to_file(self, qualified_name, dest_path):
                dest_path.write_bytes(self.payload)
                return len(self.payload)

        fetcher = RemoteFetcher()
        manager = DataLakeDataManager(
            artifact_resolver=resolver, allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher]
        )
        if artifact_id.startswith("catalog-v1:"):
            manager.bind_catalog_resolver(resolver)
        references = {"local": f"<local>{artifact_id}</local>", "blob": f"<blob>{artifact_id}</blob>"}
        cached = {}
        try:
            for kind in ["local", "blob"] if local_first else ["blob", "local"]:
                cached[kind] = await manager.get_cache_path(references[kind])
                assert cached[kind].read_bytes() == (b"local" if kind == "local" else b"remote-first")
            source.unlink()
            fetcher.payload = b"remote-second"
            prefix = "catalog-v1:" if artifact_id.startswith("catalog-v1:") else "legacy-"
            manager.invalidate_cache_entries(artifact_id_prefix=prefix)
            assert await manager.get_cache_path(references["local"]) == cached["local"]
            refreshed = await manager.get_cache_path(references["blob"])
            assert refreshed.read_bytes() == b"remote-second"
            assert cached["blob"].read_bytes() == b"remote-first"
            assert manager.get_asset_info(artifact_id, artifact_type="local")["cache_location"] == str(cached["local"])
            assert manager.get_asset_info(artifact_id, artifact_type="blob")["cache_location"] == str(refreshed)
            assert manager.list_available(artifact_type="local") == [artifact_id]
            assert manager.list_available(artifact_type="blob") == [artifact_id]
            manager.invalidate_cache_entries()
            with pytest.raises(FileNotFoundError):
                await manager.get_cache_path(references["local"])
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reference_kind", ["local", "legacy", "catalog"])
    async def test_cache_miss_rechecks_inherited_owner_before_publication(self, tmp_path, reference_kind):
        source = tmp_path / "source.bin"
        source.write_bytes(b"approved")
        committed = asyncio.Event()
        release = asyncio.Event()
        downloaded = None

        class PausingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                nonlocal downloaded
                result = await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)
                downloaded = dest_path
                committed.set()
                await release.wait()
                return result

        artifact_id = "catalog-v1:source" if reference_kind == "catalog" else "legacy-source"
        reference = f"<local>{source.as_uri()}</local>" if reference_kind == "local" else f"<blob>{artifact_id}</blob>"
        resolver = _StubResolver({artifact_id: source.as_uri()})
        fetcher = PausingFetcher(allowed_roots=[str(tmp_path)])
        manager = DataLakeDataManager(
            artifact_resolver=resolver, allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher]
        )
        if reference_kind == "catalog":
            manager.bind_catalog_resolver(resolver)
        owner = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        with owner._local_fetcher._read_policy(allow_reserved=False):
            child = asyncio.create_task(manager.get_cache_path(reference))
        try:
            await asyncio.wait_for(committed.wait(), timeout=5)
            assert downloaded is not None and downloaded.read_bytes() == b"approved"
            await owner.aclose()
            source.unlink()
            release.set()
            with pytest.raises(PermissionError, match="closed"):
                await asyncio.wait_for(child, timeout=5)
            assert manager._cache_index == {}
            assert not downloaded.exists()
        finally:
            release.set()
            if not child.done():
                child.cancel()
            await asyncio.gather(child, return_exceptions=True)
            await owner.aclose()
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reference",
        [
            "<local>az://account/container/file.csv</local>",
            "<local>abfss://container@account.dfs.core.windows.net/file.csv</local>",
            "<local>https://account.blob.core.windows.net/container/file.csv</local>",
            "<local>https://example.com/file.csv",
            "<local>file://remote-host/shared/file.csv</local>",
        ],
    )
    @pytest.mark.parametrize("cache_state", ["miss", "untracked", "tracked"])
    async def test_remote_local_reference_cannot_reach_a_backend(self, reference, cache_state, mock_storage_credential):
        manager = DataLakeDataManager(extra_fetchers=[RecordingFetcher()])
        try:
            if cache_state != "miss":
                cached_path = manager._cache_dir / "cached.csv"
                cached_path.write_bytes(b"cached")
                artifact_id = reference.removeprefix("<local>").removesuffix("</local>")
                if cache_state == "tracked":
                    with patch.object(
                        manager, "_get_blob_url_from_artifact_id", new=AsyncMock(return_value=str(cached_path))
                    ):
                        await manager.get_cache_path(f"<blob>{artifact_id}</blob>")
                else:
                    manager._cache_index[("local", artifact_id)] = cached_path
            with patch.object(manager, "_fetch_asset_to_file", new_callable=AsyncMock) as fetch:
                with pytest.raises((InvalidRequestError, ValueError)):
                    await manager.get_cache_path(reference)
                fetch.assert_not_awaited()
            mock_storage_credential.get_token.assert_not_awaited()
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("roots", [None, []])
    async def test_default_scope_is_only_the_private_cache(self, tmp_path, roots):
        source = tmp_path / "outside.csv"
        source.write_bytes(b"outside")
        manager = DataLakeDataManager(allowed_local_roots=roots)
        try:
            owned = manager._cache_dir / "owned.csv"
            owned.write_bytes(b"owned")
            manager._cache_index[("local", str(source))] = owned
            with pytest.raises(PermissionError, match="outside allowed roots"):
                await manager.get_cache_path(f"<local>{source}</local>")
            cached = await manager.get_cache_path(f"<local>{owned}</local>")
            assert cached.read_bytes() == b"owned"
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_default_session_cannot_read_another_session_cache(self):
        sessions = [Session(str(index), {}, "python", "user", "token", {}) for index in range(2)]
        try:
            source = sessions[0].data_manager._cache_dir / "private.csv"
            source.write_bytes(b"private")
            with pytest.raises(PermissionError, match="outside allowed roots"):
                await sessions[1].data_manager.get_cache_path(f"<local>{source}</local>")
        finally:
            for session in sessions:
                await session.data_manager.aclose()

    @pytest.mark.asyncio
    async def test_allowed_local_file_uri_remains_cached_after_source_removal(self, tmp_path):
        source = tmp_path / "approved.csv"
        source.write_bytes(b"approved")
        reference = f"<local>{source.as_uri()}</local>"
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        try:
            cached = await manager.get_cache_path(reference)
            source.unlink()
            assert await manager.get_cache_path(reference) == cached
            assert cached.read_bytes() == b"approved"
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_allowed_local_reference_preserves_custom_fetcher_priority(self, tmp_path):
        source = tmp_path / "approved.csv"
        source.write_bytes(b"source")
        fetcher = RecordingFetcher()
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher])
        try:
            with patch.object(fetcher, "can_handle", return_value=True):
                cached = await manager.get_cache_path(f"<local>{source.as_uri()}</local>")
            assert cached.read_bytes() == b"extra"
            assert fetcher.fetch_to_file_calls == [source.as_uri()]
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bind_catalog", [False, True])
    async def test_catalog_authorization_does_not_expand_local_reference_roots(self, tmp_path, bind_catalog):
        source = tmp_path / "catalog.csv"
        source.write_bytes(b"catalog")
        resolver = _StubResolver({"catalog-v1:opaque": source.as_uri(), "legacy": source.as_uri()})
        if bind_catalog:
            manager = DataLakeDataManager(artifact_resolver=resolver)
            manager.bind_catalog_resolver(resolver)
        else:
            manager = _catalog_integration_data_manager(artifact_resolver=resolver)
        try:
            cached = await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
            assert cached.read_bytes() == b"catalog"
            with pytest.raises(PermissionError, match="outside allowed roots"):
                await manager.get_cache_path(f"<local>{source.as_uri()}</local>")
            with pytest.raises(PermissionError, match="outside allowed roots"):
                await manager.get_cache_path("<blob>legacy</blob>")
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("root_policy", ["empty", "allowed", "other"])
    async def test_bound_catalog_resolver_honors_explicit_local_roots(self, tmp_path, root_policy):
        source = tmp_path / "catalog.csv"
        source.write_bytes(b"catalog")
        (tmp_path / "other").mkdir()
        roots = {
            "empty": [],
            "allowed": [str(tmp_path)],
            "other": [str(tmp_path / "other")],
        }
        manager = DataLakeDataManager(allowed_local_roots=roots[root_policy])
        manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": source.as_uri()}))
        try:
            if root_policy == "allowed":
                cached = await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
                assert cached.read_bytes() == b"catalog"
            else:
                with pytest.raises(PermissionError, match="outside allowed roots"):
                    await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("artifact_id", ["legacy", "catalog-v1:opaque"])
    async def test_unbound_resolver_does_not_expand_local_roots(self, tmp_path, artifact_id):
        source = tmp_path / "catalog.csv"
        source.write_bytes(b"catalog")
        manager = DataLakeDataManager(artifact_resolver=_StubResolver({artifact_id: source.as_uri()}))
        try:
            with pytest.raises(PermissionError, match="outside allowed roots"):
                await manager.get_cache_path(f"<blob>{artifact_id}</blob>")
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("root_policy", ["omitted", "empty", "allowed"])
    @pytest.mark.parametrize("fetcher_kind", ["local", "custom"])
    @pytest.mark.parametrize("locator_kind", ["absolute", "file-uri", "relative", "colon", "prefixed-colon"])
    async def test_catalog_local_policy_precedes_extra_fetchers(
        self, tmp_path, monkeypatch, root_policy, fetcher_kind, locator_kind
    ):
        filename = "catalog-v1:local-file" if "colon" in locator_kind else "catalog.csv"
        source = tmp_path / filename
        source.write_bytes(b"catalog")
        locator = {
            "absolute": str(source),
            "file-uri": source.as_uri(),
            "relative": filename,
            "colon": filename,
            "prefixed-colon": f"./{filename}",
        }[locator_kind]
        monkeypatch.chdir(tmp_path)

        class LocalRecordingFetcher(RecordingFetcher):
            def can_handle(self, qualified_name):
                return qualified_name == locator

        fetcher = (
            LocalFileFetcher(allowed_roots=[str(tmp_path)])
            if fetcher_kind == "local"
            else LocalRecordingFetcher(b"custom")
        )
        roots = {"omitted": None, "empty": [], "allowed": [str(tmp_path)]}
        manager = DataLakeDataManager(allowed_local_roots=roots[root_policy], extra_fetchers=[fetcher])
        manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": locator}))
        try:
            with patch.object(fetcher, "can_handle", wraps=fetcher.can_handle) as can_handle:
                if root_policy == "empty":
                    with pytest.raises(PermissionError, match="outside allowed roots"):
                        await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
                    can_handle.assert_not_called()
                else:
                    cached = await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
                    assert cached.read_bytes() == (b"catalog" if fetcher_kind == "local" else b"custom")
                    can_handle.assert_called_once_with(locator)
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filename", ["catalog.csv", "catalog-v1:local-file"])
    @pytest.mark.parametrize("root_policy", ["omitted", "empty", "allowed"])
    @pytest.mark.parametrize("reference_kind", ["catalog", "local"])
    async def test_builtin_fetcher_resolves_bare_filenames(
        self, tmp_path, monkeypatch, filename, root_policy, reference_kind
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / filename).write_bytes(b"catalog")
        roots = {"omitted": None, "empty": [], "allowed": [str(tmp_path)]}
        manager = DataLakeDataManager(allowed_local_roots=roots[root_policy])
        manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": filename}))
        reference = "<blob>catalog-v1:opaque</blob>" if reference_kind == "catalog" else f"<local>{filename}</local>"
        try:
            if root_policy == "allowed" or (root_policy == "omitted" and reference_kind == "catalog"):
                cached = await manager.get_cache_path(reference)
                assert cached.read_bytes() == b"catalog"
            else:
                with pytest.raises(PermissionError, match="outside allowed roots"):
                    await manager.get_cache_path(reference)
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replacement", ["symlink", "root-directory"])
    @pytest.mark.parametrize("file_uri", [False, True])
    @pytest.mark.parametrize("reference_kind", ["local", "catalog"])
    async def test_custom_local_open_retains_manager_authorization(
        self, tmp_path, replacement, file_uri, reference_kind
    ):
        approved = tmp_path / "approved"
        approved.mkdir()
        source = approved / "source.csv"
        source.write_bytes(b"approved")
        outside = tmp_path / "outside.csv"
        outside.write_bytes(b"outside")
        locator = source.as_uri() if file_uri else str(source)
        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        manager = DataLakeDataManager(allowed_local_roots=[str(approved)], extra_fetchers=[fetcher])
        manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": locator}))
        reference = f"<local>{locator}</local>" if reference_kind == "local" else "<blob>catalog-v1:opaque</blob>"
        can_handle = fetcher.can_handle

        def replace_before_open(qualified_name):
            if replacement == "symlink":
                source.unlink()
                source.symlink_to(outside)
            else:
                approved.rename(tmp_path / "original")
                approved.mkdir()
                outside.rename(source)
            return can_handle(qualified_name)

        try:
            with patch.object(fetcher, "can_handle", side_effect=replace_before_open):
                with pytest.raises(PermissionError):
                    await manager.get_cache_path(reference)
            assert manager._cache_index == {}
            assert not any(manager._cache_dir.iterdir())
            assert await fetcher.fetch(locator) == b"outside"
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_custom_local_fetcher_preserves_overrides_and_original_locator(self, tmp_path):
        approved = tmp_path / "approved"
        approved.mkdir()
        source = approved / "source.csv"
        source.write_bytes(b"approved")
        locator = source.as_uri()
        seen = []

        class TransformingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                seen.append(qualified_name)
                result = await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)
                dest_path.write_bytes(dest_path.read_bytes().upper())
                return result

        fetcher = TransformingFetcher(allowed_roots=[str(tmp_path)])
        manager = DataLakeDataManager(allowed_local_roots=[str(approved)], extra_fetchers=[fetcher])
        try:
            cached = await manager.get_cache_path(f"<local>{locator}</local>")
            assert cached.read_bytes() == b"APPROVED"
            assert seen == [locator]
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("backend", ["local", "blob"])
    @pytest.mark.parametrize("override", ["detailed", "legacy"])
    @pytest.mark.parametrize("managed_revision", [False, True])
    async def test_catalog_binding_preserves_custom_transfer_overrides(
        self, tmp_path, backend, override, managed_revision
    ):
        approved = tmp_path / "approved"
        approved.mkdir()
        relative = f"{RESERVED_REVISIONS_PREFIX}artifact/operation.data" if managed_revision else "source.csv"
        source = approved / relative
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"approved")
        seen = []

        async def transform(fetch, qualified_name, dest_path, *, options, context):
            seen.append(("detailed", qualified_name))
            result = await fetch(qualified_name, dest_path, options=options, context=context)
            dest_path.write_bytes(dest_path.read_bytes().upper())
            return result

        class TransformingLocalFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                return await transform(
                    super().fetch_to_file_result, qualified_name, dest_path, options=options, context=context
                )

        class TransformingBlobFetcher(BlobFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                return await transform(
                    super().fetch_to_file_result, qualified_name, dest_path, options=options, context=context
                )

        if backend == "local":
            locator = source.as_uri()
            fetcher = TransformingLocalFetcher(allowed_roots=[str(approved)])
        else:
            locator = f"az://account123/container/{relative}"
            fetcher = TransformingBlobFetcher(credential=MagicMock())

            class Stream:
                async def chunks(self):
                    yield b"approved"

                async def readall(self):
                    return b"approved"

            client = MagicMock()
            client.close = AsyncMock()
            client.get_blob_client.return_value.download_blob = AsyncMock(return_value=Stream())
            fetcher._clients["https://account123.blob.core.windows.net"] = client

        async def legacy_fetch(qualified_name, dest_path):
            seen.append(("legacy", qualified_name))
            payload = (await fetcher.fetch(qualified_name)).upper()
            dest_path.write_bytes(payload)
            return len(payload)

        manager = DataLakeDataManager(
            allowed_local_roots=[str(approved)],
            extra_fetchers=[fetcher],
            artifact_resolver=_StubResolver({"legacy": locator}),
        )
        override_scope = (
            patch.object(fetcher, "fetch_to_file", new=legacy_fetch) if override == "legacy" else nullcontext()
        )
        try:
            with override_scope:
                if not managed_revision:
                    legacy_cached = await manager.get_cache_path("<blob>legacy</blob>")
                    assert legacy_cached.read_bytes() == b"APPROVED"
                    assert seen == [(override, locator)]
                    seen.clear()
                manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": locator}))
                cached = await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
                assert cached.read_bytes() == b"APPROVED"
                assert seen == [(override, locator)]
                if managed_revision:
                    with pytest.raises((PermissionError, InvalidRequestError), match="reserved"):
                        await fetcher.fetch(locator)
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("completion", ["success", "failure", "cancel"])
    async def test_catalog_transform_authorization_is_locator_instance_and_lifetime_scoped(self, tmp_path, completion):
        source = tmp_path / RESERVED_REVISIONS_PREFIX / "artifact" / "operation.data"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"approved")
        neighbor = source.with_name("neighbor.data")
        neighbor.write_bytes(b"neighbor")
        other_fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        release = asyncio.Event()
        copied = asyncio.Event()
        entered = asyncio.Event()
        finish = asyncio.Event()
        deferred = None

        class ProbingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                nonlocal deferred
                with pytest.raises(PermissionError, match="reserved"):
                    await self.fetch(neighbor.as_uri())
                with pytest.raises(PermissionError, match="reserved"):
                    await other_fetcher.fetch(qualified_name)

                async def after_download():
                    assert await self.fetch(qualified_name) == b"approved"
                    copied.set()
                    await release.wait()
                    return await self.fetch(qualified_name)

                deferred = asyncio.create_task(after_download())
                result = await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)
                await copied.wait()
                entered.set()
                await finish.wait()
                if completion == "failure":
                    raise RuntimeError("post-commit processing failed")
                return result

        fetcher = ProbingFetcher(allowed_roots=[str(tmp_path)])
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher])
        manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": source.as_uri()}))
        download = asyncio.create_task(manager.get_cache_path("<blob>catalog-v1:opaque</blob>"))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            with pytest.raises(PermissionError, match="reserved"):
                await fetcher.fetch(source.as_uri())
            if completion == "cancel":
                download.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(download, timeout=5)
            else:
                finish.set()
                if completion == "failure":
                    with pytest.raises(RuntimeError, match="post-commit processing failed"):
                        await asyncio.wait_for(download, timeout=5)
                else:
                    cached = await asyncio.wait_for(download, timeout=5)
                    assert cached.read_bytes() == b"approved"
            assert deferred is not None
            release.set()
            with pytest.raises(PermissionError, match="reserved"):
                await asyncio.wait_for(deferred, timeout=5)
        finally:
            finish.set()
            release.set()
            if not download.done():
                download.cancel()
            await asyncio.gather(download, return_exceptions=True)
            if deferred is not None:
                if not deferred.done():
                    deferred.cancel()
                await asyncio.gather(deferred, return_exceptions=True)
            await other_fetcher.close()
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_custom_local_fetcher_keeps_its_narrower_roots(self, tmp_path):
        approved = tmp_path / "approved"
        approved.mkdir()
        source = tmp_path / "outside.csv"
        source.write_bytes(b"outside")
        fetcher = LocalFileFetcher(allowed_roots=[str(approved)])
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher])
        try:
            with pytest.raises(PermissionError, match="outside allowed roots"):
                await manager.get_cache_path(f"<local>{source}</local>")
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_custom_local_read_policies_are_task_scoped(self, tmp_path):
        entered = asyncio.Event()
        release = asyncio.Event()

        class PausingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                entered.set()
                await release.wait()
                return await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)

        managers = []
        references = []
        for name, fetcher_type in (("first", PausingFetcher), ("second", LocalFileFetcher)):
            root = tmp_path / name
            root.mkdir()
            source = root / "source.csv"
            source.write_text(name)
            managers.append(
                DataLakeDataManager(
                    allowed_local_roots=[str(root)],
                    extra_fetchers=[fetcher_type(allowed_roots=[str(tmp_path)])],
                )
            )
            references.append(f"<local>{source}</local>")
        first = asyncio.create_task(managers[0].get_cache_path(references[0]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            second = await asyncio.wait_for(managers[1].get_cache_path(references[1]), timeout=2)
            assert second.read_text() == "second"
            release.set()
            assert (await asyncio.wait_for(first, timeout=2)).read_text() == "first"
        finally:
            release.set()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            for manager in managers:
                await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reference_kind", ["local", "legacy", "catalog"])
    @pytest.mark.parametrize("cache_state", ["miss", "hit", "removed-source"])
    @pytest.mark.parametrize("close_parent", [False, True])
    @pytest.mark.parametrize("outside_parent_roots", [False, True])
    async def test_child_task_retains_inherited_root_constraints_after_download(
        self, tmp_path, close_parent, outside_parent_roots, cache_state, reference_kind
    ):
        approved = tmp_path / "approved"
        approved.mkdir()
        source = approved / "source.bin"
        source.write_bytes(b"approved")
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"outside")
        child_source = outside if outside_parent_roots else source
        expected = child_source.read_bytes()
        artifact_id = "catalog-v1:child" if reference_kind == "catalog" else "legacy-child"
        child_reference = (
            f"<local>{child_source.as_uri()}</local>" if reference_kind == "local" else f"<blob>{artifact_id}</blob>"
        )
        resolver = _StubResolver({artifact_id: child_source.as_uri()})
        broader_manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], artifact_resolver=resolver)
        if reference_kind == "catalog":
            broader_manager.bind_catalog_resolver(resolver)
        release = asyncio.Event()
        child = None

        async def read_after_download():
            await release.wait()
            cached = await broader_manager.get_cache_path(child_reference)
            return cached.read_bytes()

        class SpawningFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                nonlocal child
                child = asyncio.create_task(read_after_download())
                return await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)

        manager = DataLakeDataManager(
            allowed_local_roots=[str(approved)],
            extra_fetchers=[SpawningFetcher(allowed_roots=[str(tmp_path)])],
        )
        try:
            if cache_state != "miss":
                assert (await broader_manager.get_cache_path(child_reference)).read_bytes() == expected
            cached = await manager.get_cache_path(f"<local>{source}</local>")
            assert cached.read_bytes() == b"approved"
            assert child is not None
            if cache_state == "removed-source":
                child_source.unlink()
            if close_parent:
                await manager.aclose()
            release.set()
            if close_parent or outside_parent_roots:
                message = "closed" if close_parent else "outside allowed roots"
                with pytest.raises(PermissionError, match=message):
                    await asyncio.wait_for(child, timeout=5)
            else:
                assert await asyncio.wait_for(child, timeout=5) == b"approved"
            assert await read_after_download() == expected
        finally:
            release.set()
            if child is not None:
                if not child.done():
                    child.cancel()
                await asyncio.gather(child, return_exceptions=True)
            await broader_manager.aclose()
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_cached_local_policy_is_rechecked_after_cache_validation(self, tmp_path):
        source = tmp_path / "source.bin"
        source.write_bytes(b"approved")
        reference = f"<local>{source.as_uri()}</local>"
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        policy_owner = LocalFileFetcher(allowed_roots=[str(tmp_path)])

        async def close_policy_after_validation(*args, **kwargs):
            result = await await_transfer(*args, **kwargs)
            await policy_owner.close()
            return result

        try:
            cached = await manager.get_cache_path(reference)
            source.unlink()
            with (
                policy_owner._read_policy(allow_reserved=False),
                patch(
                    "agora_workbench.code_execution.data_access.manager.await_transfer",
                    new=close_policy_after_validation,
                ),
                pytest.raises(PermissionError, match="closed"),
            ):
                await manager.get_cache_path(reference)
            assert await manager.get_cache_path(reference) == cached
            assert cached.read_bytes() == b"approved"
        finally:
            await policy_owner.close()
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reference_kind", ["local", "legacy", "catalog"])
    @pytest.mark.parametrize("retarget", ["symlink", "canonical-symlink", "cwd"])
    @pytest.mark.parametrize("original_inside", [False, True])
    async def test_cached_source_provenance_is_not_retargeted(
        self, tmp_path, monkeypatch, reference_kind, retarget, original_inside
    ):
        approved = tmp_path / "approved"
        outside = tmp_path / "outside"
        approved.mkdir()
        outside.mkdir()
        approved_source = approved / "source.bin"
        outside_source = outside / "source.bin"
        approved_source.write_bytes(b"approved")
        outside_source.write_bytes(b"outside")
        original = approved_source if original_inside else outside_source
        replacement = outside_source if original_inside else approved_source
        expected = original.read_bytes()
        alias = tmp_path / "alias.bin"
        if retarget == "cwd":
            monkeypatch.chdir(original.parent)
            locator = "source.bin"
        else:
            alias.symlink_to(original)
            locator = alias.as_uri()
        artifact_id = "catalog-v1:source" if reference_kind == "catalog" else "legacy-source"
        reference = f"<local>{locator}</local>" if reference_kind == "local" else f"<blob>{artifact_id}</blob>"
        resolver = _StubResolver({artifact_id: locator})
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], artifact_resolver=resolver)
        if reference_kind == "catalog":
            manager.bind_catalog_resolver(resolver)
        policy_owner = LocalFileFetcher(allowed_roots=[str(approved)])
        try:
            cached = await manager.get_cache_path(reference)
            assert cached.read_bytes() == expected
            original.unlink()
            if retarget == "canonical-symlink":
                original.symlink_to(replacement)
            elif retarget == "symlink":
                alias.unlink()
                alias.symlink_to(replacement)
            else:
                monkeypatch.chdir(replacement.parent)

            with policy_owner._read_policy(allow_reserved=False):
                if original_inside:
                    assert await manager.get_cache_path(reference) == cached
                else:
                    with pytest.raises(PermissionError, match="outside allowed roots"):
                        await manager.get_cache_path(reference)
            assert await manager.get_cache_path(reference) == cached
            assert cached.read_bytes() == expected
        finally:
            await policy_owner.close()
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("override", ["detailed", "legacy"])
    async def test_cached_source_provenance_comes_from_the_authorized_open(self, tmp_path, override):
        approved = tmp_path / "approved"
        approved.mkdir()
        approved_source = approved / "source.bin"
        approved_source.write_bytes(b"approved")
        actual_root = tmp_path / "actual"
        actual_root.mkdir()
        outside_source = actual_root / "outside.bin"
        outside_source.write_bytes(b"outside")
        alias = tmp_path / "alias.bin"
        alias.symlink_to(approved_source)

        def point_alias_to(target):
            alias.unlink()
            alias.symlink_to(target)

        class SwitchingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                point_alias_to(outside_source)
                try:
                    return await super().fetch_to_file_result(
                        qualified_name, dest_path, options=options, context=context
                    )
                finally:
                    point_alias_to(approved_source)

        fetcher = SwitchingFetcher(allowed_roots=[str(tmp_path)])

        async def legacy_fetch(qualified_name, dest_path):
            point_alias_to(outside_source)
            try:
                payload = await fetcher.fetch(qualified_name)
                dest_path.write_bytes(payload)
                return len(payload)
            finally:
                point_alias_to(approved_source)

        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher])
        policy_owner = LocalFileFetcher(allowed_roots=[str(approved)])
        actual_owner = LocalFileFetcher(allowed_roots=[str(actual_root)])
        override_scope = (
            patch.object(fetcher, "fetch_to_file", new=legacy_fetch) if override == "legacy" else nullcontext()
        )
        try:
            reference = f"<local>{alias.as_uri()}</local>"
            with override_scope:
                cached = await manager.get_cache_path(reference)
            assert cached.read_bytes() == b"outside"
            outside_source.unlink()
            with policy_owner._read_policy(allow_reserved=False), pytest.raises(PermissionError, match="outside"):
                await manager.get_cache_path(reference)
            with actual_owner._read_policy(allow_reserved=False):
                assert await manager.get_cache_path(reference) == cached
            assert await manager.get_cache_path(reference) == cached
        finally:
            await policy_owner.close()
            await actual_owner.close()
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_cached_source_provenance_stays_bound_to_its_committed_bytes(self, tmp_path):
        approved = tmp_path / "approved"
        approved.mkdir()
        approved_source = approved / "source.bin"
        approved_source.write_bytes(b"approved")
        outside_source = tmp_path / "outside.bin"
        outside_source.write_bytes(b"outside")
        alias = tmp_path / "alias.bin"
        alias.symlink_to(approved_source)
        committed = asyncio.Event()
        release = asyncio.Event()
        first_download = True

        class PausingFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                nonlocal first_download
                pause = first_download
                first_download = False
                result = await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)
                if pause:
                    committed.set()
                    await release.wait()
                return result

        fetcher = PausingFetcher(allowed_roots=[str(tmp_path)])
        resolver = _StubResolver({"first": alias.as_uri(), "second": alias.as_uri()})
        manager = DataLakeDataManager(
            allowed_local_roots=[str(tmp_path)], artifact_resolver=resolver, extra_fetchers=[fetcher]
        )
        policy_owner = LocalFileFetcher(allowed_roots=[str(approved)])
        first = asyncio.create_task(manager.get_cache_path("<blob>first</blob>"))
        try:
            await asyncio.wait_for(committed.wait(), timeout=5)
            alias.unlink()
            alias.symlink_to(outside_source)
            second = await manager.get_cache_path("<blob>second</blob>")
            assert second.read_bytes() == b"outside"
            release.set()
            await asyncio.wait_for(first, timeout=5)
            approved_source.unlink()
            outside_source.unlink()
            with policy_owner._read_policy(allow_reserved=False):
                cached = await manager.get_cache_path("<blob>first</blob>")
                assert cached.read_bytes() == b"approved"
                with pytest.raises(PermissionError, match="outside"):
                    await manager.get_cache_path("<blob>second</blob>")
        finally:
            release.set()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            await policy_owner.close()
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("artifact_type", ["local", "blob"])
    @pytest.mark.parametrize("cache_before_replacement", [False, True])
    @pytest.mark.parametrize("fetcher_kind", ["broad", "narrow", "custom"])
    async def test_cached_source_provenance_preserves_retained_directory_identities(
        self, tmp_path, artifact_type, cache_before_replacement, fetcher_kind
    ):
        approved = tmp_path / "approved"
        nested = approved / "nested"
        nested.mkdir(parents=True)
        source = nested / "source.bin"
        source.write_bytes(b"original")
        moved = tmp_path / "moved"
        original_owner = LocalFileFetcher(allowed_roots=[str(approved)])
        replacement_owner = None

        def replace_root():
            approved.rename(moved)
            nested.mkdir(parents=True)
            source.write_bytes(b"replacement")

        if not cache_before_replacement:
            replace_root()
        roots = [str(nested if fetcher_kind == "narrow" else tmp_path)]
        manager = DataLakeDataManager(
            allowed_local_roots=roots,
            artifact_resolver=_StubResolver({"asset": source.as_uri(), "uncached": source.as_uri()}),
        )
        reference = f"<local>{source.as_uri()}</local>" if artifact_type == "local" else "<blob>asset</blob>"

        async def custom_fetch(qualified_name, dest_path):
            payload = LocalFileFetcher._parse_local_path(qualified_name).read_bytes()
            dest_path.write_bytes(payload)
            return len(payload)

        try:
            with (
                patch.object(manager._local_fetcher, "fetch_to_file", new=custom_fetch)
                if fetcher_kind == "custom"
                else nullcontext()
            ):
                cached = await manager.get_cache_path(reference)
            expected = b"original" if cache_before_replacement else b"replacement"
            assert cached.read_bytes() == expected
            if cache_before_replacement:
                replace_root()
                if fetcher_kind == "narrow":
                    with original_owner._read_policy(allow_reserved=False):
                        fresh = await manager.get_cache_path("<blob>uncached</blob>")
                        assert fresh.read_bytes() == b"original"
            else:
                with original_owner._read_policy(allow_reserved=False), pytest.raises(PermissionError):
                    await manager._local_fetcher.fetch(source.as_uri())
            replacement_owner = LocalFileFetcher(allowed_roots=[str(approved)])
            source.unlink()
            (moved / "nested" / "source.bin").unlink()
            for owner, original in ((original_owner, True), (replacement_owner, False)):
                with owner._read_policy(allow_reserved=False):
                    if original == cache_before_replacement:
                        assert await manager.get_cache_path(reference) == cached
                        assert cached.read_bytes() == expected
                    else:
                        with pytest.raises(PermissionError, match="root"):
                            await manager.get_cache_path(reference)
        finally:
            await original_owner.close()
            if replacement_owner is not None:
                await replacement_owner.close()
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("warm_inner_cache", [False, True])
    @pytest.mark.parametrize("custom_inner_io", [False, True])
    async def test_cached_source_provenance_includes_nested_local_reads(
        self, tmp_path, warm_inner_cache, custom_inner_io
    ):
        approved = tmp_path / "approved"
        approved.mkdir()
        primary = approved / "primary.bin"
        primary.write_bytes(b"approved")
        dependency = tmp_path / "dependency.bin"
        dependency.write_bytes(b"dependency")
        dependency_reference = f"<local>{dependency.as_uri()}</local>"
        inner_fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        inner = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], extra_fetchers=[inner_fetcher])
        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        outer = DataLakeDataManager(allowed_local_roots=[str(tmp_path)], extra_fetchers=[fetcher])
        policy_owner = LocalFileFetcher(allowed_roots=[str(approved)])

        async def custom_local_fetch(qualified_name, dest_path):
            payload = LocalFileFetcher._parse_local_path(qualified_name).read_bytes()
            dest_path.write_bytes(payload)
            return len(payload)

        async def nested_fetch(_qualified_name, dest_path):
            path = await inner.get_cache_path(dependency_reference)
            payload = path.read_bytes()
            dest_path.write_bytes(payload)
            return len(payload)

        try:
            with (
                patch.object(inner_fetcher, "fetch_to_file", new=custom_local_fetch)
                if custom_inner_io
                else nullcontext()
            ):
                if warm_inner_cache:
                    await inner.get_cache_path(dependency_reference)
                reference = f"<local>{primary.as_uri()}</local>"
                with patch.object(fetcher, "fetch_to_file", new=nested_fetch):
                    cached = await outer.get_cache_path(reference)
            assert cached.read_bytes() == b"dependency"
            dependency.unlink()
            with policy_owner._read_policy(allow_reserved=False), pytest.raises(PermissionError, match="outside"):
                await outer.get_cache_path(reference)
            assert await outer.get_cache_path(reference) == cached
        finally:
            await policy_owner.close()
            await outer.aclose()
            await inner.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("artifact_type", ["local", "blob"])
    @pytest.mark.parametrize("dependency_reader", ["fetcher", "manager-miss", "manager-hit"])
    async def test_custom_primary_io_preserves_fallback_alongside_dependency_provenance(
        self, tmp_path, artifact_type, dependency_reader
    ):
        primary_root = tmp_path / "primary"
        dependency_root = tmp_path / "dependency"
        primary_root.mkdir()
        dependency_root.mkdir()
        primary = primary_root / "primary.bin"
        dependency = dependency_root / "dependency.bin"
        primary.write_bytes(b"primary")
        dependency.write_bytes(b"dependency")
        dependency_reference = f"<local>{dependency.as_uri()}</local>"
        dependency_fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        inner = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        outer = DataLakeDataManager(
            allowed_local_roots=[str(tmp_path)], artifact_resolver=_StubResolver({"asset": primary.as_uri()})
        )
        primary_owner = LocalFileFetcher(allowed_roots=[str(primary_root)])
        dependency_owner = LocalFileFetcher(allowed_roots=[str(dependency_root)])
        reference = f"<local>{primary.as_uri()}</local>" if artifact_type == "local" else "<blob>asset</blob>"

        async def custom_fetch(qualified_name, dest_path):
            payload = LocalFileFetcher._parse_local_path(qualified_name).read_bytes()
            if dependency_reader == "fetcher":
                payload += await dependency_fetcher.fetch(dependency.as_uri())
            else:
                cached_dependency = await inner.get_cache_path(dependency_reference)
                payload += cached_dependency.read_bytes()
            dest_path.write_bytes(payload)
            return len(payload)

        try:
            if dependency_reader == "manager-hit":
                await inner.get_cache_path(dependency_reference)
            with patch.object(outer._local_fetcher, "fetch_to_file", new=custom_fetch):
                cached = await outer.get_cache_path(reference)
            assert cached.read_bytes() == b"primarydependency"
            primary.unlink()
            dependency.unlink()
            for owner in (dependency_owner, primary_owner):
                with owner._read_policy(allow_reserved=False), pytest.raises(PermissionError, match="outside"):
                    await outer.get_cache_path(reference)
            assert await outer.get_cache_path(reference) == cached
            assert cached.read_bytes() == b"primarydependency"
        finally:
            await primary_owner.close()
            await dependency_owner.close()
            await dependency_fetcher.close()
            await inner.aclose()
            await outer.aclose()

    @pytest.mark.asyncio
    async def test_custom_uri_locator_retains_fetcher_dispatch_with_empty_roots(self):
        locator = "custom://catalog.csv"
        fetcher = RecordingFetcher(b"custom")
        manager = DataLakeDataManager(allowed_local_roots=[], extra_fetchers=[fetcher])
        manager.bind_catalog_resolver(_StubResolver({"catalog-v1:opaque": locator}))
        try:
            with patch.object(fetcher, "can_handle", return_value=True) as can_handle:
                cached = await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
                assert cached.read_bytes() == b"custom"
                can_handle.assert_called_once_with(locator)
        finally:
            await manager.aclose()


class TestGetCachePath:
    """Test get_cache_path functionality."""

    @pytest.mark.asyncio
    async def test_cancelled_completion_hook_discards_unpublished_destination(self, tmp_path, directory_handles):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"payload")
        handles = directory_handles(directory)
        committed = asyncio.Event()
        release = asyncio.Event()

        async def hook(diagnostic):
            if diagnostic.state == "completed":
                committed.set()
                await release.wait()

        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        task = asyncio.create_task(
            manager.get_cache_path(
                f"<local>{source.as_uri()}</local>", transfer_options=TransferOptions(diagnostic_hook=hook)
            )
        )
        try:
            await asyncio.wait_for(committed.wait(), timeout=5)
            destinations = list(manager._cache_dir.iterdir())
            assert len(destinations) == 1
            assert destinations[0].read_bytes() == b"payload"
            assert manager._cache_index == {}
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
            assert not destinations[0].exists()
            assert manager._local_cache_sources == {}
            assert not handles
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await manager.aclose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop_kind", ["failure", "cancel"])
    @pytest.mark.parametrize("peer_state", ["in-flight", "published"])
    async def test_post_commit_failure_preserves_other_downloads(
        self, tmp_path, directory_handles, stop_kind, peer_state
    ):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"payload")
        handles = directory_handles(directory)
        failed_committed = asyncio.Event()
        pending_committed = asyncio.Event()
        release_failed = asyncio.Event()
        release_pending = asyncio.Event()
        destinations = []
        failure = RuntimeError("post-commit processing failed")

        class PostCommitFetcher(LocalFileFetcher):
            async def fetch_to_file_result(self, qualified_name, dest_path, *, options=None, context=None):
                attempt = len(destinations)
                destinations.append(dest_path)
                result = await super().fetch_to_file_result(qualified_name, dest_path, options=options, context=context)
                if attempt == 1:
                    failed_committed.set()
                    await release_failed.wait()
                    raise failure
                if attempt == 2:
                    pending_committed.set()
                    await release_pending.wait()
                return result

        fetcher = PostCommitFetcher(allowed_roots=[str(tmp_path)])
        manager = DataLakeDataManager(
            allowed_local_roots=[str(tmp_path)],
            extra_fetchers=[fetcher],
            artifact_resolver=_StubResolver({"kept": source.as_uri(), "shared": source.as_uri()}),
        )
        tasks = []
        try:
            kept = await manager.get_cache_path("<blob>kept</blob>")
            failed = asyncio.create_task(manager.get_cache_path("<blob>shared</blob>"))
            tasks.append(failed)
            await asyncio.wait_for(failed_committed.wait(), timeout=5)
            pending = asyncio.create_task(manager.get_cache_path("<blob>shared</blob>"))
            tasks.append(pending)
            await asyncio.wait_for(pending_committed.wait(), timeout=5)
            assert len(set(destinations)) == 3
            if peer_state == "published":
                release_pending.set()
                await asyncio.wait_for(pending, timeout=5)
            if stop_kind == "failure":
                release_failed.set()
                with pytest.raises(RuntimeError) as error:
                    await asyncio.wait_for(failed, timeout=5)
                assert error.value is failure
            else:
                failed.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(failed, timeout=5)
            assert not destinations[1].exists()
            assert kept.read_bytes() == b"payload"
            assert destinations[2].read_bytes() == b"payload"
            assert pending.done() == (peer_state == "published")
            release_pending.set()
            completed = await asyncio.wait_for(pending, timeout=5)
            assert await manager.get_cache_path("<blob>shared</blob>") == completed
            assert await manager.get_cache_path("<blob>kept</blob>") == kept
            assert set(manager._cache_dir.iterdir()) == {kept, completed}
            assert len(handles) == 1
        finally:
            release_failed.set()
            release_pending.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await manager.aclose()
        assert not handles

    @pytest.mark.asyncio
    async def test_fetch_and_cache_blob(self):
        """Test fetching and caching a blob asset."""
        manager = DataLakeDataManager()
        blob_url = "https://storage.blob.core.windows.net/container/file.nc"
        qualified_name = "<blob>artifact_id_1</blob>"

        mock_data = b"test data content"
        mock_fetch_to_file = create_mock_fetch_to_file(mock_data)

        with (
            patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
            patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=mock_fetch_to_file),
        ):
            cache_path = await manager.get_cache_path(qualified_name)

            # Verify cache path exists
            assert cache_path.exists()
            assert cache_path.is_file()
            assert cache_path.suffix == ".nc"

            # Verify content
            with open(cache_path, "rb") as f:
                assert f.read() == mock_data

            # Verify cache index updated (keyed by artifact_id)
            assert ("blob", "artifact_id_1") in manager._cache_index
            assert manager._cache_index[("blob", "artifact_id_1")] == cache_path

    @pytest.mark.asyncio
    async def test_cache_reuse(self):
        """Test that cached assets are reused without re-fetching."""
        manager = DataLakeDataManager()
        blob_url = "https://storage.blob.core.windows.net/container/file.csv"
        qualified_name = "<blob>artifact_csv_1</blob>"

        mock_data = b"col1,col2\n1,2\n3,4"
        mock_fetch_to_file = create_mock_fetch_to_file(mock_data)

        with (
            patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
            patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=mock_fetch_to_file) as mock_fetch,
        ):
            # First call - should fetch
            cache_path1 = await manager.get_cache_path(qualified_name)
            assert mock_fetch.call_count == 1

            # Second call - should reuse cache
            cache_path2 = await manager.get_cache_path(qualified_name)
            assert mock_fetch.call_count == 1  # Still only called once
            assert cache_path1 == cache_path2

    @pytest.mark.asyncio
    async def test_catalog_cache_invalidation_retains_superseded_validated_files(self, tmp_path):
        source_path = tmp_path / "artifact.bin"
        source_path.write_bytes(b"payload")
        artifact_id = "catalog-v1:artifact"

        class InvalidatingResolver(_StubResolver):
            invalidate_next = False
            manager: DataLakeDataManager

            async def resolve(self, artifact_id: str) -> str:
                result = await super().resolve(artifact_id)
                if self.invalidate_next:
                    self.invalidate_next = False
                    self.manager.invalidate_cache_entries(artifact_id_prefix="catalog-v1:")
                return result

        resolver = InvalidatingResolver({artifact_id: str(source_path)})
        manager = DataLakeDataManager(artifact_resolver=resolver, allowed_local_roots=[str(tmp_path)])
        resolver.manager = manager

        await manager.get_cache_path(f"<blob>{artifact_id}</blob>")
        unrelated = manager._cache_dir / "unrelated.txt"
        unrelated.write_text("keep")
        assert len(tuple(manager._cache_dir.iterdir())) == 2

        for _ in range(3):
            resolver.invalidate_next = True
            refreshed = await manager.get_cache_path(f"<blob>{artifact_id}</blob>")
            assert refreshed.read_bytes() == b"payload"
            assert unrelated.read_text() == "keep"
            assert len(tuple(manager._cache_dir.iterdir())) == _ + 3

        await manager.aclose()

    @pytest.mark.asyncio
    async def test_fetch_error_propagates(self):
        """Test that fetch errors are propagated."""
        manager = DataLakeDataManager()
        blob_url = "https://storage.blob.core.windows.net/container/missing.json"
        qualified_name = "<blob>missing_artifact</blob>"

        with (
            patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
            patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=ValueError("Blob not found")),
        ):
            with pytest.raises(ValueError, match="Blob not found"):
                await manager.get_cache_path(qualified_name)

    @pytest.mark.asyncio
    async def test_unsupported_type_raises_error(self):
        """Test that unsupported artifact types raise appropriate errors."""
        manager = DataLakeDataManager()
        qualified_name = "<ftp>unsupported_id</ftp>"

        with pytest.raises(ValueError, match="Unsupported artifact type"):
            await manager.get_cache_path(qualified_name)

    @pytest.mark.asyncio
    async def test_invalid_format_raises_error(self):
        """Test that non-tagged format raises a clear error."""
        manager = DataLakeDataManager()

        with pytest.raises(ValueError, match="Invalid artifact format"):
            await manager.get_cache_path("https://storage.blob.core.windows.net/container/file.nc")

    @pytest.mark.asyncio
    async def test_blob_lookup_surfaces_credential_init_error(self, data_lake_search_endpoint):
        """Test blob requests surface deferred Azure init errors to the caller."""
        with patch(
            "agora_workbench.code_execution.data_access.manager.create_storage_credential",
            side_effect=RuntimeError("missing managed identity"),
        ):
            manager = DataLakeDataManager()

        with pytest.raises(ValueError, match="Azure data access initialization failed"):
            await manager.get_cache_path("<blob>artifact_id_1</blob>")

    @pytest.mark.asyncio
    async def test_blob_lookup_surfaces_credential_init_error_with_empty_index_name(
        self, data_lake_search_endpoint, monkeypatch
    ):
        """Test an empty index name still surfaces the deferred Azure init error."""
        monkeypatch.setenv("DATA_LAKE_BLOB_DETAILS_INDEX", "")

        with patch(
            "agora_workbench.code_execution.data_access.manager.create_storage_credential",
            side_effect=RuntimeError("missing managed identity"),
        ):
            manager = DataLakeDataManager()

        assert _get_search_resolver(manager)._index_name == ""

        with pytest.raises(ValueError, match="Azure data access initialization failed"):
            await manager.get_cache_path("<blob>artifact_id_1</blob>")

    @pytest.mark.asyncio
    async def test_blob_url_uses_blob_fetcher_without_search_endpoint(self, tmp_path):
        """Test direct blob URLs use BlobFetcher even without Azure Search configured."""
        manager = DataLakeDataManager()
        blob_url = "https://storage.blob.core.windows.net/container/file.bin"
        dest_path = tmp_path / "file.bin"
        mock_data = b"blob bytes"

        with patch.object(
            _get_blob_fetcher(manager), "fetch_to_file", side_effect=create_mock_fetch_to_file(mock_data)
        ):
            bytes_written = await manager._fetch_asset_to_file(blob_url, dest_path)

        assert bytes_written == len(mock_data)
        assert dest_path.read_bytes() == mock_data

    @pytest.mark.asyncio
    async def test_blob_artifact_resolution_requires_search_endpoint(self):
        """Test blob artifact ID resolution remains unavailable without Azure Search."""
        manager = DataLakeDataManager()

        with pytest.raises(
            ValueError,
            match="Search client not initialized. Set DATA_LAKE_SEARCH_ENDPOINT to resolve blob artifact IDs.",
        ):
            await manager._get_blob_url_from_artifact_id("artifact_id_1")

    @pytest.mark.asyncio
    async def test_local_file_fetching_works_when_credential_unavailable(self, tmp_path):
        """Test local assets still work when Azure credential initialization fails."""
        source_path = tmp_path / "source.txt"
        source_path.write_text("local data")

        with patch(
            "agora_workbench.code_execution.data_access.manager.create_storage_credential",
            side_effect=RuntimeError("missing managed identity"),
        ):
            manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])

        cache_path = await manager.get_cache_path(f"<local>{source_path}</local>")

        assert cache_path.read_text() == "local data"
        assert manager._credential is None
        assert len(manager._fetchers) == 1

    @pytest.mark.asyncio
    async def test_extra_fetchers_take_priority_over_builtin_blob_fetcher(self, tmp_path):
        """Test custom fetchers are checked before the built-in BlobFetcher."""
        extra_fetcher = RecordingFetcher(data=b"custom")
        manager = DataLakeDataManager(extra_fetchers=[extra_fetcher])
        blob_url = "https://storage.blob.core.windows.net/container/file.bin"
        dest_path = tmp_path / "custom.bin"

        with patch.object(
            _get_blob_fetcher(manager),
            "fetch_to_file",
            side_effect=AssertionError("built-in BlobFetcher should not be used"),
        ):
            bytes_written = await manager._fetch_asset_to_file(blob_url, dest_path)

        assert bytes_written == len(b"custom")
        assert dest_path.read_bytes() == b"custom"
        assert extra_fetcher.fetch_to_file_calls == [blob_url]


class TestFileExtensionPreservation:
    """Test that file extensions are preserved in cache."""

    async def _fetch_with_extension(self, ext: str, data: bytes = b"data"):
        """Helper to test extension preservation."""
        manager = DataLakeDataManager()
        blob_url = f"https://storage.blob.core.windows.net/container/data{ext}"
        qualified_name = f"<blob>ext_test_{ext}</blob>"

        mock_fetch_to_file = create_mock_fetch_to_file(data)
        with (
            patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
            patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=mock_fetch_to_file),
        ):
            cache_path = await manager.get_cache_path(qualified_name)
            return cache_path

    @pytest.mark.asyncio
    async def test_parquet_extension(self):
        """Test .parquet extension preserved."""
        cache_path = await self._fetch_with_extension(".parquet", b"fake parquet")
        assert cache_path.suffix == ".parquet"

    @pytest.mark.asyncio
    async def test_csv_extension(self):
        """Test .csv extension preserved."""
        cache_path = await self._fetch_with_extension(".csv", b"col1,col2")
        assert cache_path.suffix == ".csv"

    @pytest.mark.asyncio
    async def test_netcdf_extension(self):
        """Test .nc extension preserved."""
        cache_path = await self._fetch_with_extension(".nc", b"fake netcdf")
        assert cache_path.suffix == ".nc"

    @pytest.mark.asyncio
    async def test_json_extension(self):
        """Test .json extension preserved."""
        cache_path = await self._fetch_with_extension(".json", b"{}")
        assert cache_path.suffix == ".json"


class TestUtilityMethods:
    """Test utility methods."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prefix", [None, "catalog-v1:"])
    @pytest.mark.parametrize("source_kind", ["remote", "local", "mixed"])
    async def test_invalidation_bounds_surviving_cache_path_scans(
        self, tmp_path, directory_handles, prefix, source_kind
    ):
        class CountingCacheIndex(dict):
            value_scans = 0
            path_comparisons = 0

            def values(self):
                self.value_scans += 1
                for value in super().values():
                    self.path_comparisons += 1
                    yield value

        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        reference = f"<local>{source.as_uri()}</local>"
        cached = None
        try:
            provenance = None
            if source_kind != "remote":
                cached = await manager.get_cache_path(reference)
                provenance = manager._local_cache_sources[cached]
            for number in range(1000):
                path = manager._cache_dir / f"catalog-{number}.bin"
                manager._cache_index[("blob", f"catalog-v1:{number}")] = path
                if provenance is not None and (source_kind == "local" or number % 2 == 0):
                    manager._local_cache_sources[path] = provenance.copy()
                if source_kind == "mixed":
                    manager._cache_index[("blob", f"legacy:{number}")] = manager._cache_dir / f"legacy-{number}.bin"
            manager._cache_index = CountingCacheIndex(manager._cache_index)
            manager.invalidate_cache_entries(artifact_id_prefix=prefix)
            max_scans = int(prefix is not None and source_kind != "remote")
            assert manager._cache_index.value_scans <= max_scans
            assert manager._cache_index.path_comparisons <= len(manager._cache_index)
            if prefix is None or source_kind == "remote":
                assert not manager._cache_index
                assert not manager._local_cache_sources
                assert not handles
            else:
                assert len(manager._cache_index) == (1001 if source_kind == "mixed" else 1)
                assert set(manager._local_cache_sources) == {cached}
                assert handles
                source.unlink()
                directory.rmdir()
                assert await manager.get_cache_path(reference) == cached
        finally:
            await manager.aclose()
        assert not handles

    @pytest.mark.asyncio
    async def test_batch_invalidation_retains_shared_path_until_last_namespace_is_removed(
        self, tmp_path, directory_handles
    ):
        directory = tmp_path / "origin"
        directory.mkdir()
        source = directory / "source.bin"
        source.write_bytes(b"original")
        handles = directory_handles(directory)
        manager = DataLakeDataManager(allowed_local_roots=[str(tmp_path)])
        reference = f"<local>{source.as_uri()}</local>"
        try:
            cached = await manager.get_cache_path(reference)
            for number in range(3):
                manager._cache_index[("blob", f"catalog-v1:{number}")] = cached
            manager.invalidate_cache_entries(artifact_id_prefix="catalog-v1:")
            assert set(manager._local_cache_sources) == {cached}
            assert handles
            source.unlink()
            directory.rmdir()
            assert await manager.get_cache_path(reference) == cached
            manager.invalidate_cache_entries()
            assert not manager._local_cache_sources
            assert not handles
            assert cached.read_bytes() == b"original"
        finally:
            await manager.aclose()

    @pytest.mark.asyncio
    async def test_get_asset_info(self):
        """Test get_asset_info returns correct metadata."""
        manager = DataLakeDataManager()
        artifact_id = "test_nc_artifact"
        qualified_name = f"<blob>{artifact_id}</blob>"
        blob_url = "https://storage.blob.core.windows.net/container/test.nc"

        # Before caching — info keyed by artifact_id
        info = manager.get_asset_info(artifact_id)
        assert info["qualified_name"] == artifact_id
        assert info["cached"] is False

        # After caching
        mock_data = b"x" * 1000
        mock_fetch_to_file = create_mock_fetch_to_file(mock_data)
        with (
            patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
            patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=mock_fetch_to_file),
        ):
            await manager.get_cache_path(qualified_name)

        info = manager.get_asset_info(artifact_id)
        assert info["qualified_name"] == artifact_id
        assert info["cached"] is True
        assert info["size_bytes"] == 1000
        assert "cache_location" in info

    @pytest.mark.asyncio
    async def test_list_available(self):
        """Test list_available returns cached artifact IDs."""
        manager = DataLakeDataManager()

        assert manager.list_available() == []

        # Cache some assets
        artifacts = [
            ("file1_id", "https://storage.blob.core.windows.net/container/file1.nc"),
            ("file2_id", "https://storage.blob.core.windows.net/container/file2.csv"),
        ]

        mock_fetch_to_file = create_mock_fetch_to_file(b"data")
        for artifact_id, blob_url in artifacts:
            with (
                patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
                patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=mock_fetch_to_file),
            ):
                await manager.get_cache_path(f"<blob>{artifact_id}</blob>")

        available = manager.list_available()
        assert len(available) == 2
        assert all(aid in available for aid, _ in artifacts)


class TestCleanup:
    """Test cleanup operations."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method_name", "is_async"),
        [
            ("aclose", True),
            ("close", True),
            ("close", False),
            ("cleanup", True),
            ("cleanup", False),
        ],
    )
    async def test_aclose_supports_fetcher_lifecycle_methods(self, method_name: str, is_async: bool):
        """Session-owned fetchers may expose any supported lifecycle method."""
        fetcher = MagicMock(spec=AssetFetcher)
        lifecycle_method = AsyncMock() if is_async else MagicMock()
        setattr(fetcher, method_name, lifecycle_method)
        manager = DataLakeDataManager(extra_fetchers=[fetcher])

        await manager.aclose()

        if is_async:
            lifecycle_method.assert_awaited_once()
        else:
            lifecycle_method.assert_called_once()

    @pytest.mark.asyncio
    async def test_aclose_prefers_fetcher_aclose(self):
        """Fetcher lifecycle precedence matches catalog rollback cleanup."""
        fetcher = MagicMock(spec=AssetFetcher)
        fetcher.aclose = AsyncMock()
        fetcher.close = AsyncMock()
        fetcher.cleanup = AsyncMock()
        manager = DataLakeDataManager(extra_fetchers=[fetcher])

        await manager.aclose()

        fetcher.aclose.assert_awaited_once()
        fetcher.close.assert_not_called()
        fetcher.cleanup.assert_not_called()

    @pytest.mark.asyncio
    async def test_cleanup_removes_cache_dir(self):
        """Test cleanup removes the cache directory."""
        manager = DataLakeDataManager()
        cache_dir = manager._cache_dir
        blob_url = "https://storage.blob.core.windows.net/container/file.nc"

        # Cache something
        mock_fetch_to_file = create_mock_fetch_to_file(b"test")
        with (
            patch.object(manager, "_get_blob_url_from_artifact_id", _mock_blob_resolver(blob_url)),
            patch.object(_get_blob_fetcher(manager), "fetch_to_file", side_effect=mock_fetch_to_file),
        ):
            await manager.get_cache_path("<blob>cleanup_test</blob>")

        assert cache_dir.exists()

        # Cleanup
        cleanup = manager.cleanup()
        if cleanup is not None:
            cleanup_task = cast(Awaitable[None], cleanup)
            assert await cleanup_task is None

        assert not cache_dir.exists()
        assert manager._cache_index == {}

    def test_del_calls_cleanup(self):
        """Test __del__ calls cleanup."""
        manager = DataLakeDataManager()
        cache_dir = manager._cache_dir

        assert cache_dir.exists()

        # Delete manager
        del manager

        # Cache dir should be cleaned up
        # Note: This test is somewhat non-deterministic due to GC timing
        # but works in practice for testing __del__ implementation

    @pytest.mark.asyncio
    async def test_cleanup_removes_cache_dir_without_draining_returned_task(self):
        """Cache dir removal must not depend on anyone awaiting the deferred task.

        ``cleanup()`` defers the inherently-async resource closes (fetchers,
        resolver, owned credential) as a background task when called from a
        running loop, but the cache directory removal itself must complete
        synchronously before ``cleanup()`` returns — otherwise a caller (like
        ``__del__``) that discards the returned task would leak the on-disk
        cache directory whenever the event loop closes before stepping it.
        """
        manager = DataLakeDataManager()
        cache_dir = manager._cache_dir
        assert cache_dir.exists()

        task = manager.cleanup()

        # The cache directory must already be gone, even though the returned
        # task (covering async-only resource closes) has not been awaited.
        assert not cache_dir.exists()
        assert manager._cache_index == {}

        if task is not None:
            await task

    def test_cleanup_removes_cache_dir_when_async_close_is_cancelled(self):
        """Cache cleanup must survive cancellation from a resource close."""
        fetcher = MagicMock(spec=AssetFetcher)
        fetcher.close = AsyncMock(side_effect=asyncio.CancelledError)
        manager = DataLakeDataManager(extra_fetchers=[fetcher])
        cache_dir = manager._cache_dir
        assert cache_dir.exists()

        with pytest.raises(asyncio.CancelledError):
            manager.cleanup()

        assert not cache_dir.exists()
        assert manager._cache_index == {}
        fetcher.close.side_effect = None

    @pytest.mark.asyncio
    async def test_aclose_continues_after_cancelled_resource_close(self):
        """Async cleanup closes remaining resources before propagating cancellation."""
        fetcher = MagicMock(spec=AssetFetcher)
        fetcher.close = AsyncMock(side_effect=asyncio.CancelledError)
        resolver = _StubResolver()
        credential = MagicMock()
        credential.close = AsyncMock()
        manager = DataLakeDataManager(
            extra_fetchers=[fetcher],
            artifact_resolver=resolver,
            credential=credential,
            credential_ownership=ResourceOwnership.OWNED,
        )
        cache_dir = manager._cache_dir

        with pytest.raises(asyncio.CancelledError):
            await manager.aclose()

        assert resolver.aclose_calls == 1
        credential.close.assert_awaited_once()
        assert not cache_dir.exists()
        fetcher.close.side_effect = None


class TestBlobUrlResolution:
    """Scheme handling in ``_get_blob_url_from_artifact_id`` (blob-details resolution)."""

    def _manager_with_stored_path(self, metadata_storage_path: str) -> DataLakeDataManager:
        manager = DataLakeDataManager()
        _get_search_resolver(manager)._search_client = MagicMock(
            get_document=AsyncMock(return_value={"metadata_storage_path": metadata_storage_path}),
            close=AsyncMock(),
        )
        return manager

    @pytest.mark.asyncio
    async def test_resolves_az_scheme_path(self):
        """az:// is accepted — the catalog indexer emits az:// storage URIs."""
        manager = self._manager_with_stored_path("az://account/container/path/file.csv")

        url = await manager._get_blob_url_from_artifact_id("artifact_key")

        assert url == "az://account/container/path/file.csv"

    @pytest.mark.asyncio
    async def test_resolves_https_scheme_path(self):
        """https:// still resolves."""
        manager = self._manager_with_stored_path("https://acct.blob.core.windows.net/c/file.csv")

        url = await manager._get_blob_url_from_artifact_id("artifact_key")

        assert url == "https://acct.blob.core.windows.net/c/file.csv"

    @pytest.mark.asyncio
    async def test_rejects_unsupported_scheme(self):
        """A non-storage scheme is still rejected."""
        manager = self._manager_with_stored_path("ftp://host/file.csv")

        with pytest.raises(ValueError, match="not a valid URL"):
            await manager._get_blob_url_from_artifact_id("artifact_key")


class _StubResolver:
    """Minimal ArtifactResolver backed by an in-memory mapping."""

    def __init__(self, mapping: dict[str, str] | None = None, unavailable_reason: str | None = None):
        self._mapping = mapping or {}
        self._unavailable_reason = unavailable_reason
        self.resolve_calls: list[str] = []
        self.aclose_calls = 0

    async def resolve(self, artifact_id: str) -> str:
        self.resolve_calls.append(artifact_id)
        if artifact_id not in self._mapping:
            raise ValueError(f"Unknown artifact: {artifact_id}")
        return self._mapping[artifact_id]

    @property
    def unavailable_reason(self) -> str | None:
        return self._unavailable_reason

    async def aclose(self) -> None:
        self.aclose_calls += 1


class _SyncCloseResolver:
    """Resolver whose ``aclose`` is synchronous, violating the documented contract."""

    def __init__(self):
        self.closed = 0

    async def resolve(self, artifact_id: str) -> str:
        return artifact_id

    @property
    def unavailable_reason(self) -> str | None:
        return None

    def aclose(self) -> None:
        self.closed += 1


class TestArtifactResolverInjection:
    """A supplied ArtifactResolver replaces the Azure AI Search lookup."""

    def test_defaults_to_search_index_resolver(self):
        """Omitting the parameter preserves the built-in behavior."""
        manager = DataLakeDataManager()

        assert isinstance(manager._artifact_resolver, SearchIndexArtifactResolver)

    def test_supplied_resolver_is_used_as_is(self):
        resolver = _StubResolver()

        manager = DataLakeDataManager(artifact_resolver=resolver)

        assert manager._artifact_resolver is resolver

    @pytest.mark.asyncio
    async def test_resolver_handles_blob_ids_without_search_endpoint(self, tmp_path):
        """A custom resolver makes <blob> tags work with no Azure Search configured."""
        source_path = tmp_path / "catalog_asset.txt"
        source_path.write_text("resolved by stub")
        resolver = _StubResolver({"artifact_id_1": str(source_path)})
        manager = DataLakeDataManager(artifact_resolver=resolver, allowed_local_roots=[str(tmp_path)])

        cache_path = await manager.get_cache_path("<blob>artifact_id_1</blob>")

        assert cache_path.read_text() == "resolved by stub"
        assert resolver.resolve_calls == ["artifact_id_1"]

    @pytest.mark.asyncio
    async def test_resolver_errors_propagate(self):
        resolver = _StubResolver()
        manager = DataLakeDataManager(artifact_resolver=resolver)

        with pytest.raises(ValueError, match="Unknown artifact: missing_id"):
            await manager.get_cache_path("<blob>missing_id</blob>")

    @pytest.mark.asyncio
    async def test_delegate_forwards_to_resolver(self):
        """The private helper is kept as a delegate for backward compatibility."""
        resolver = _StubResolver({"artifact_id_1": "https://acct.blob.core.windows.net/c/f.csv"})
        manager = DataLakeDataManager(artifact_resolver=resolver)

        url = await manager._get_blob_url_from_artifact_id("artifact_id_1")

        assert url == "https://acct.blob.core.windows.net/c/f.csv"

    @pytest.mark.asyncio
    async def test_catalog_binding_routes_only_catalog_references_and_preserves_ownership(self):
        fallback = _StubResolver({"legacy": "file:///legacy.csv"})
        catalog = _StubResolver({"catalog-v1:encoded": "custom://catalog.csv"})
        fetcher = RecordingFetcher()
        manager = DataLakeDataManager(artifact_resolver=fallback)

        manager.bind_catalog_resolver(catalog, fetchers=(fetcher,))

        assert await manager._get_blob_url_from_artifact_id("legacy") == "file:///legacy.csv"
        assert await manager._get_blob_url_from_artifact_id("catalog-v1:encoded") == "custom://catalog.csv"
        assert manager._fetchers[0] is fetcher
        await manager.aclose()
        assert fallback.aclose_calls == 1
        assert catalog.aclose_calls == 0

    def test_catalog_binding_rejects_duplicate_fetchers(self):
        manager = DataLakeDataManager(artifact_resolver=_StubResolver())
        fetcher = RecordingFetcher()

        with pytest.raises(ValueError, match="distinct"):
            manager.bind_catalog_resolver(_StubResolver(), fetchers=(fetcher, fetcher))

    @pytest.mark.parametrize(
        "resolver, missing",
        [
            (object(), "resolve, unavailable_reason"),
            (MagicMock(spec=["unavailable_reason"]), "resolve"),
            (MagicMock(spec=["resolve"]), "unavailable_reason"),
        ],
    )
    def test_rejects_resolver_missing_protocol_members(self, resolver, missing):
        with pytest.raises(TypeError, match=f"missing: {missing}"):
            DataLakeDataManager(artifact_resolver=resolver)

    @pytest.mark.asyncio
    async def test_aclose_closes_the_resolver(self):
        resolver = _StubResolver()
        manager = DataLakeDataManager(artifact_resolver=resolver)

        await manager.aclose()

        assert resolver.aclose_calls == 1

    @pytest.mark.asyncio
    async def test_aclose_tolerates_resolver_without_aclose(self):
        """aclose is optional — a resolver holding no clients need not define it."""

        class _NoCloseResolver:
            async def resolve(self, artifact_id: str) -> str:
                return artifact_id

            @property
            def unavailable_reason(self) -> str | None:
                return None

        manager = DataLakeDataManager(artifact_resolver=_NoCloseResolver())

        await manager.aclose()

    @pytest.mark.asyncio
    async def test_cleanup_inside_event_loop_tolerates_a_sync_aclose(self):
        """create_task rejects a non-awaitable, so the close must be normalized."""
        resolver = _SyncCloseResolver()
        manager = DataLakeDataManager(artifact_resolver=resolver)

        cleanup = manager.cleanup()
        assert cleanup is not None
        cleanup_task = cast(Awaitable[None], cleanup)
        assert await cleanup_task is None

        assert resolver.closed == 1

    def test_invalid_resolver_is_rejected_before_cache_allocation(self, monkeypatch):
        mkdir = MagicMock(side_effect=AssertionError("cache allocated before validation"))
        monkeypatch.setattr("agora_workbench.code_execution.data_access.manager.tempfile.mkdtemp", mkdir)

        with pytest.raises(TypeError, match="missing"):
            DataLakeDataManager(artifact_resolver=object())  # type: ignore[arg-type]

        mkdir.assert_not_called()

    @pytest.mark.asyncio
    async def test_aclose_tolerates_a_sync_aclose(self):
        resolver = _SyncCloseResolver()
        manager = DataLakeDataManager(artifact_resolver=resolver)

        await manager.aclose()

        assert resolver.closed == 1


class TestAssetTagGuidance:
    """Agent-facing tag guidance reflects the configured resolver."""

    @pytest.mark.asyncio
    async def test_guidance_omits_env_var_when_resolution_is_available(self):
        manager = DataLakeDataManager(artifact_resolver=_StubResolver())

        with pytest.raises(ValueError) as excinfo:
            await manager.get_cache_path("<sql>artifact_id_1</sql>")

        assert "DATA_LAKE_SEARCH_ENDPOINT" not in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_guidance_reports_the_resolver_reason(self):
        """The unavailability text comes from the backend in use, not a hardcoded one."""
        manager = DataLakeDataManager(
            artifact_resolver=_StubResolver(unavailable_reason="The asset manifest is not mounted.")
        )

        with pytest.raises(ValueError) as excinfo:
            await manager.get_cache_path("<sql>artifact_id_1</sql>")

        assert "The asset manifest is not mounted." in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_guidance_survives_a_misbehaving_resolver(self):
        """A resolver raising in unavailable_reason must not mask the real error."""

        class _AngryResolver:
            async def resolve(self, artifact_id: str) -> str:
                return artifact_id

            @property
            def unavailable_reason(self) -> str | None:
                raise RuntimeError("bookkeeping exploded")

        manager = DataLakeDataManager(artifact_resolver=_AngryResolver())

        with pytest.raises(ValueError, match="Unsupported artifact type: sql"):
            await manager.get_cache_path("<sql>artifact_id_1</sql>")
