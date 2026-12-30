"""
Tests for LocalFileFetcher class.

Tests path handling, allowed_roots sandboxing, fetch, and fetch_to_file.
"""

import pytest

from agora_workbench.data_lake.errors import InvalidRequestError

from ...data_access.fetchers import LocalFileFetcher


class TestLocalFileFetcherCanHandle:
    """Tests for LocalFileFetcher.can_handle()."""

    def test_handles_absolute_path(self):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle("/data/weather/obs.csv") is True

    def test_handles_relative_path_dot_slash(self):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle("./data/weather/obs.csv") is True

    def test_handles_relative_path_dot_dot_slash(self):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle("../data/weather/obs.csv") is True

    def test_handles_file_uri(self):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle("file:///data/weather/obs.csv") is True

    def test_rejects_https_url(self):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle("https://storage.blob.core.windows.net/container/file") is False

    def test_rejects_abfss_url(self):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle("abfss://container@storage.dfs.core.windows.net/path") is False

    @pytest.mark.parametrize("path", ["data/weather/obs.csv", "catalog.csv", "catalog-v1:local-file"])
    def test_handles_bare_relative_path(self, path):
        fetcher = LocalFileFetcher()
        assert fetcher.can_handle(path) is True

    def test_credential_is_none(self):
        fetcher = LocalFileFetcher()
        assert fetcher.credential is None


class TestLocalFileFetcherFetch:
    """Tests for LocalFileFetcher.fetch()."""

    @pytest.mark.asyncio
    async def test_fetch_reads_file_contents(self, tmp_path):
        test_file = tmp_path / "test.csv"
        test_file.write_bytes(b"col1,col2\na,b\n")

        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        data = await fetcher.fetch(str(test_file))
        assert data == b"col1,col2\na,b\n"

    @pytest.mark.asyncio
    async def test_fetch_handles_file_uri(self, tmp_path):
        test_file = tmp_path / "test.csv"
        test_file.write_bytes(b"hello")

        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        data = await fetcher.fetch(f"file://{test_file}")
        assert data == b"hello"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["fetch", "fetch_to_file"])
    async def test_fetch_after_close_fails_with_a_lifecycle_error(self, tmp_path, method):
        source = tmp_path / "source.bin"
        source.write_bytes(b"approved")
        destination = tmp_path / "destination.bin"
        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        await fetcher.close()

        with pytest.raises(PermissionError, match="closed"):
            if method == "fetch":
                await fetcher.fetch(str(source))
            else:
                await fetcher.fetch_to_file(str(source), destination)

        assert not destination.exists()

    @pytest.mark.asyncio
    async def test_fetch_raises_for_missing_file(self, tmp_path):
        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        with pytest.raises(FileNotFoundError, match="Local file not found"):
            await fetcher.fetch(str(tmp_path / "missing.csv"))

    @pytest.mark.parametrize(
        "reference", ["az://account/container/file", "https://account.blob.core.windows.net/c/file"]
    )
    async def test_fetch_rejects_non_local_reference(self, tmp_path, reference):
        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        with pytest.raises(InvalidRequestError, match="Local asset references"):
            await fetcher.fetch(reference)

    @pytest.mark.asyncio
    async def test_fetch_allowed_roots_permits_valid_path(self, tmp_path):
        test_file = tmp_path / "data" / "test.csv"
        test_file.parent.mkdir(parents=True)
        test_file.write_bytes(b"ok")

        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        data = await fetcher.fetch(str(test_file))
        assert data == b"ok"

    @pytest.mark.asyncio
    async def test_fetch_allowed_roots_blocks_outside_path(self, tmp_path):
        allowed_dir = tmp_path / "allowed"
        allowed_dir.mkdir()
        outside_file = tmp_path / "secret.txt"
        outside_file.write_bytes(b"secret")

        fetcher = LocalFileFetcher(allowed_roots=[str(allowed_dir)])
        with pytest.raises(PermissionError, match="outside allowed roots"):
            await fetcher.fetch(str(outside_file))

    @pytest.mark.asyncio
    async def test_fetch_allowed_roots_blocks_traversal(self, tmp_path):
        allowed_dir = tmp_path / "allowed"
        allowed_dir.mkdir()
        outside_file = tmp_path / "secret.txt"
        outside_file.write_bytes(b"secret")

        fetcher = LocalFileFetcher(allowed_roots=[str(allowed_dir)])
        # Try path traversal
        traversal_path = str(allowed_dir / ".." / "secret.txt")
        with pytest.raises(PermissionError, match="outside allowed roots"):
            await fetcher.fetch(traversal_path)


class TestLocalFileFetcherFetchToFile:
    """Tests for LocalFileFetcher.fetch_to_file()."""

    @pytest.mark.asyncio
    async def test_fetch_to_file_copies_content(self, tmp_path):
        source = tmp_path / "source.csv"
        source.write_bytes(b"col1,col2\n1,2\n")
        dest = tmp_path / "output" / "dest.csv"

        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        bytes_written = await fetcher.fetch_to_file(str(source), dest)

        assert bytes_written == 14
        assert dest.read_bytes() == b"col1,col2\n1,2\n"

    @pytest.mark.asyncio
    async def test_fetch_to_file_creates_parent_dirs(self, tmp_path):
        source = tmp_path / "source.txt"
        source.write_bytes(b"data")
        dest = tmp_path / "a" / "b" / "c" / "out.txt"

        fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])
        await fetcher.fetch_to_file(str(source), dest)

        assert dest.exists()
        assert dest.read_bytes() == b"data"

    @pytest.mark.asyncio
    async def test_fetch_to_file_respects_allowed_roots(self, tmp_path):
        allowed_dir = tmp_path / "allowed"
        allowed_dir.mkdir()
        outside_file = tmp_path / "secret.txt"
        outside_file.write_bytes(b"secret")
        dest = tmp_path / "out.txt"

        fetcher = LocalFileFetcher(allowed_roots=[str(allowed_dir)])
        with pytest.raises(PermissionError, match="outside allowed roots"):
            await fetcher.fetch_to_file(str(outside_file), dest)


class TestLocalFileFetcherNoRoots:
    """Unconfigured local fetching must fail closed."""

    @pytest.mark.parametrize("roots", [None, []])
    @pytest.mark.asyncio
    async def test_no_roots_denies_fetch(self, tmp_path, roots):
        test_file = tmp_path / "anywhere.txt"
        test_file.write_bytes(b"anything")

        fetcher = LocalFileFetcher(allowed_roots=roots)
        with pytest.raises(PermissionError, match="Local file access is disabled"):
            await fetcher.fetch(str(test_file))

    @pytest.mark.parametrize("roots", [None, []])
    @pytest.mark.asyncio
    async def test_no_roots_leaves_destination_unchanged(self, tmp_path, roots):
        test_file = tmp_path / "anywhere.txt"
        test_file.write_bytes(b"anything")

        destination = tmp_path / "destination.txt"
        destination.write_bytes(b"keep")
        fetcher = LocalFileFetcher(allowed_roots=roots)
        with pytest.raises(PermissionError, match="Local file access is disabled"):
            await fetcher.fetch_to_file(str(test_file), destination)
        assert destination.read_bytes() == b"keep"
