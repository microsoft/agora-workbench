"""End-to-end safety guarantees for local and Azure transfer primitives."""

from __future__ import annotations

import asyncio
import builtins
import gc
import hashlib
import io
import logging
import os
import threading
import time
import tracemalloc
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agora_workbench.data_lake import (
    AzureBlobScope,
    InvalidRequestError,
    PermissionDeniedError,
    RequestContext,
    RESERVED_MANIFEST_PATH,
    RESERVED_OPERATIONS_PREFIX,
    RESERVED_RECEIPTS_PREFIX,
    RESERVED_REVISIONS_PREFIX,
    TransferCancelledError,
    TransferChecksumError,
    TransferLimitError,
    TransferOptions,
    TransferTimeoutError,
    UnsafePathError,
    UnsupportedOperationError,
    canonicalize_azure_uri,
    validate_managed_revision_path,
)
from agora_workbench.data_lake.transfer import (
    await_transfer,
    hash_file,
    safe_artifact_reference,
    safe_transfer_resource,
    stream_chunks_to_file,
)

from ...data_access.fetchers import AssetFetcher, BlobFetcher, LocalFileFetcher
from ...data_access.manager import DataLakeDataManager
from ...data_access import fetchers as fetchers_module
from ...data_access import manager as manager_module
from ...data_access import publishers as publishers_module
from agora_workbench.data_lake import transfer as transfer_module
from ...data_access.publishers import BlobPublisher, LocalFilePublisher, ServerPublisher, publish_compat


def _part_files(parent: Path) -> list[Path]:
    return list(parent.glob(".*.part"))


async def _consume_blob_upload(stream, **_kwargs):
    stream.read()


@pytest.mark.parametrize("chunk_size", [True, 1.5])
def test_transfer_options_reject_non_integer_chunk_sizes(chunk_size):
    with pytest.raises(ValueError, match="chunk_size"):
        TransferOptions(chunk_size=chunk_size)


@pytest.mark.parametrize("field", ["max_bytes", "quota_bytes"])
@pytest.mark.parametrize("value", [True, 1.5, float("nan")])
def test_transfer_options_reject_non_integer_size_bounds(field, value):
    with pytest.raises(ValueError, match=field):
        TransferOptions(**{field: value})


@pytest.mark.parametrize("timeout", [True, "1", float("nan"), float("inf"), 0, -1])
def test_transfer_options_reject_invalid_timeouts(timeout):
    with pytest.raises(ValueError, match="timeout_seconds"):
        TransferOptions(timeout_seconds=timeout)


def test_safe_artifact_reference_sanitizes_raw_and_tagged_uris():
    raw = "https://user:password@example.com/data?sig=secret#fragment"

    assert safe_artifact_reference(raw) == "https://example.com/data"
    assert safe_artifact_reference(f"<blob>{raw}</blob>") == "<blob>https://example.com/data</blob>"

    raw = "*" * 6 + "example.com/data?sig=secret#fragment"
    assert safe_artifact_reference(raw) == "example.com/data"
    assert safe_artifact_reference(f"<blob>{raw}</blob>") == "<blob>example.com/data</blob>"


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("https://storage.example.test", "https://storage.example.test"),
        ("http://127.0.0.1:10000/devstoreaccount1/", "http://127.0.0.1:10000/devstoreaccount1"),
        ("http://localhost:10000/devstoreaccount1", "http://localhost:10000/devstoreaccount1"),
    ],
)
def test_blob_fetcher_accepts_explicit_https_and_loopback_emulator_endpoints(endpoint, expected):
    fetcher = BlobFetcher(
        credential=MagicMock(),
        account_endpoints={"account123": endpoint},
    )

    assert fetcher._account_url("account123") == expected
    assert fetcher._account_url("otheraccount") == "https://otheraccount.blob.core.windows.net"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://storage.example.test",
        "ftp://127.0.0.1/storage",
        "https://user:password@storage.example.test",
        "https://storage.example.test?sig=secret",
        "https://storage.example.test/#fragment",
        "http://127.0.0.1:10000/../other",
        "http://127.0.0.1:10000/%2e%2e/other",
        "http://127.0.0.1:10000/%2E%2E%2Fother",
        "https://storage.example.test:not-a-port",
        "https://storage.example.test:0",
        "https://storage.example.test:65536",
    ],
)
def test_blob_fetcher_rejects_unsafe_explicit_endpoints(endpoint):
    with pytest.raises(ValueError):
        BlobFetcher(
            credential=MagicMock(),
            account_endpoints={"account123": endpoint},
        )
    assert (
        safe_artifact_reference("failed <broken s3://user:secret@example.com/data?token=secret retry")
        == "failed <broken s3://example.com/data retry"
    )
    embedded_uri = "failed <broken " + "s3" + "://" + "user:secret@" + "example.com/data?token=secret retry"
    assert safe_artifact_reference(embedded_uri) == "failed <broken s3://example.com/data retry"
    apostrophe_uri = "failed s3://user:sec" + "'ret@example.com/data?token=secret retry"
    assert safe_artifact_reference(apostrophe_uri) == "failed s3://example.com/data retry"
    quoted_uri = "failed 's3" + "://user:secret@example.com/data?token=secret' retry"
    assert safe_artifact_reference(quoted_uri) == "failed 's3://example.com/data' retry"
    redacted_marker = "failed <broken " + "*" * 6 + "example.com/data?token=secret retry"
    assert safe_artifact_reference(redacted_marker) == "failed <broken example.com/data retry"
    assert safe_artifact_reference("ordinary text?token=not-a-uri") == "ordinary text?token=not-a-uri"


def test_safe_transfer_resource_sanitizes_tagged_uri():
    tagged = "<blob>" + "https" + "://user:secret@example.com/data?sig=secret</blob>"

    assert safe_transfer_resource(tagged) == "<blob>https://example.com/data</blob>"


async def test_local_streaming_peak_memory_is_independent_of_file_size(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * (16 * 1024 * 1024))
    destination = tmp_path / "destination.bin"
    fetcher = LocalFileFetcher(allowed_roots=[str(tmp_path)])

    tracemalloc.start()
    try:
        result = await fetcher.fetch_to_file_result(
            str(source),
            destination,
            options=TransferOptions(chunk_size=64 * 1024, max_bytes=32 * 1024 * 1024),
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.bytes_transferred == source.stat().st_size
    assert destination.stat().st_size == source.stat().st_size
    assert peak < 2 * 1024 * 1024


async def test_portable_checksum_cleanup_does_not_follow_replaced_parent(tmp_path, monkeypatch, caplog):
    parent = tmp_path / "destination"
    parent.mkdir()
    displaced = tmp_path / "displaced"
    destination = parent / "result.bin"
    replacement_content = b"replacement-owned"

    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)

    async def chunks():
        yield b"wrong"
        parent.rename(displaced)
        parent.mkdir()
        temporary = next(displaced.glob(".*.part"))
        (parent / temporary.name).write_bytes(replacement_content)

    with caplog.at_level(logging.WARNING), pytest.raises(TransferChecksumError):
        await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(expected_sha256=hashlib.sha256(b"expected").hexdigest()),
            context=RequestContext(),
        )

    replacement_temporary = next(parent.glob(".*.part"))
    assert replacement_temporary.read_bytes() == replacement_content
    assert "Skipped unsafe transfer temporary cleanup" in caplog.text


async def test_portable_timeout_cleanup_does_not_follow_replaced_parent(tmp_path, monkeypatch, caplog):
    parent = tmp_path / "destination"
    parent.mkdir()
    displaced = tmp_path / "displaced"
    destination = parent / "result.bin"
    replacement_content = b"replacement-owned"

    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)

    async def chunks():
        yield b"partial"
        parent.rename(displaced)
        parent.mkdir()
        temporary = next(displaced.glob(".*.part"))
        (parent / temporary.name).write_bytes(replacement_content)
        await asyncio.Event().wait()

    with caplog.at_level(logging.WARNING), pytest.raises(TransferTimeoutError):
        await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(timeout_seconds=0.05),
            context=RequestContext(),
        )

    replacement_temporary = next(parent.glob(".*.part"))
    assert replacement_temporary.read_bytes() == replacement_content
    assert "Skipped unsafe transfer temporary cleanup" in caplog.text


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (TransferOptions(max_bytes=3), TransferLimitError),
        (TransferOptions(expected_sha256="0" * 64), TransferChecksumError),
    ],
)
async def test_local_download_failure_preserves_destination_and_cleans_partial(tmp_path, options, error):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    destination = tmp_path / "destination.bin"
    destination.write_bytes(b"previous")

    with pytest.raises(error):
        await LocalFileFetcher([str(tmp_path)]).fetch_to_file(
            str(source),
            destination,
            options=options,
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []


async def test_local_download_cancellation_preserves_destination_and_context(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    destination = tmp_path / "destination.bin"
    destination.write_bytes(b"previous")
    cancellation = asyncio.Event()
    cancellation.set()
    context = RequestContext(request_id="request-1", caller_id="caller-1")
    diagnostics = []

    with pytest.raises(TransferCancelledError):
        await LocalFileFetcher([str(tmp_path)]).fetch_to_file_result(
            str(source),
            destination,
            options=TransferOptions(cancellation_event=cancellation, diagnostic_hook=diagnostics.append),
            context=context,
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []
    assert diagnostics[0].context is context
    assert diagnostics[-1].context is context
    assert diagnostics[-1].state == "failed"


async def test_timeout_cleans_partial_and_preserves_existing_destination(tmp_path):
    destination = tmp_path / "destination.bin"
    destination.write_bytes(b"previous")

    async def slow_chunks():
        yield b"first"
        await asyncio.sleep(0.05)
        yield b"second"

    with pytest.raises(TransferTimeoutError):
        await stream_chunks_to_file(
            slow_chunks(),
            destination,
            options=TransferOptions(timeout_seconds=0.01),
            context=RequestContext(),
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []


async def test_timeout_interrupts_blocking_destination_fsync_and_cleans_partial(tmp_path, monkeypatch):
    destination = tmp_path / "destination.bin"
    destination.write_bytes(b"previous")

    async def chunks():
        yield b"payload"

    def slow_fsync(_descriptor):
        time.sleep(0.05)

    monkeypatch.setattr(transfer_module.os, "fsync", slow_fsync)

    with pytest.raises(TransferTimeoutError):
        await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(timeout_seconds=0.01),
            context=RequestContext(),
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []


async def test_external_cancellation_drains_blocking_destination_io_before_cleanup(tmp_path, monkeypatch):
    destination = tmp_path / "destination.bin"
    started = threading.Event()
    release = threading.Event()

    async def chunks():
        yield b"payload"

    def blocked_fsync(_descriptor):
        started.set()
        assert release.wait(timeout=1)

    monkeypatch.setattr(transfer_module.os, "fsync", blocked_fsync)
    transfer = asyncio.create_task(
        stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(),
            context=RequestContext(),
        )
    )
    assert await asyncio.to_thread(started.wait, 1)

    transfer.cancel()
    await asyncio.sleep(0)
    assert not transfer.done()
    release.set()

    with pytest.raises(asyncio.CancelledError):
        _ = await transfer
    assert not destination.exists()
    assert _part_files(tmp_path) == []


async def test_timeout_interrupts_blocking_hash_read():
    class SlowSource(io.BytesIO):
        def read(self, _size):
            time.sleep(0.05)
            return super().read(_size)

    with pytest.raises(TransferTimeoutError):
        await hash_file(
            SlowSource(b""),
            options=TransferOptions(timeout_seconds=0.01),
            context=RequestContext(),
            operation="upload",
        )


async def test_local_fetch_timeout_drains_slow_read_and_preserves_destination(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    destination = tmp_path / "destination.bin"
    destination.write_bytes(b"previous")
    original_read = fetchers_module.os.read

    def slow_read(descriptor, size):
        time.sleep(0.05)
        return original_read(descriptor, size)

    monkeypatch.setattr(fetchers_module.os, "read", slow_read)
    fetcher = LocalFileFetcher([str(tmp_path)])
    try:
        with pytest.raises(TransferTimeoutError):
            await fetcher.fetch_to_file_result(
                str(source),
                destination,
                options=TransferOptions(timeout_seconds=0.01),
            )
    finally:
        await fetcher.close()

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []


async def test_local_fetch_cooperative_cancellation_drains_slow_read(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    destination = tmp_path / "destination.bin"
    cancellation = asyncio.Event()
    read_started = threading.Event()
    original_read = fetchers_module.os.read

    def slow_read(descriptor, size):
        read_started.set()
        time.sleep(0.05)
        return original_read(descriptor, size)

    monkeypatch.setattr(fetchers_module.os, "read", slow_read)
    fetcher = LocalFileFetcher([str(tmp_path)])
    transfer = asyncio.create_task(
        fetcher.fetch_to_file_result(
            str(source),
            destination,
            options=TransferOptions(timeout_seconds=None, cancellation_event=cancellation),
        )
    )
    assert await asyncio.to_thread(read_started.wait, 1)
    cancellation.set()

    try:
        with pytest.raises(TransferCancelledError):
            _ = await transfer
    finally:
        await fetcher.close()

    assert not destination.exists()
    assert _part_files(tmp_path) == []


async def test_local_publisher_timeout_drains_slow_fsync_and_cleans_partial(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"

    def slow_fsync(_descriptor):
        time.sleep(0.05)

    monkeypatch.setattr(publishers_module.os, "fsync", slow_fsync)

    with pytest.raises(TransferTimeoutError):
        await LocalFilePublisher(output_root).publish(
            source,
            "result.bin",
            "session",
            options=TransferOptions(timeout_seconds=0.01),
        )

    assert not (output_root / "session" / "result.bin").exists()
    assert _part_files(output_root / "session") == []


async def test_local_publisher_temp_collision_preserves_unowned_file(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"new content")
    output_root = tmp_path / "outputs"
    session_dir = output_root / "session"
    session_dir.mkdir(parents=True)
    temporary = session_dir / ".result.bin.collision.part"
    temporary.write_bytes(b"other process")
    monkeypatch.setattr(publishers_module.secrets, "token_hex", lambda _size: "collision")

    with pytest.raises(FileExistsError):
        await LocalFilePublisher(output_root).publish(source, "result.bin", "session")

    assert temporary.read_bytes() == b"other process"
    assert not (session_dir / "result.bin").exists()


async def test_non_posix_unrestricted_local_transfer_fallbacks_remain_functional(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")

    async def chunks():
        yield b"payload"

    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)
    destination = tmp_path / "destination.bin"
    await stream_chunks_to_file(
        chunks(),
        destination,
        options=TransferOptions(),
        context=RequestContext(),
    )
    assert destination.read_bytes() == b"payload"

    monkeypatch.setattr(publishers_module, "_USE_POSIX_DIR_FDS", False)
    output_root = tmp_path / "outputs"
    publisher = LocalFilePublisher(output_root)
    published = await publisher.publish(source, "published.bin", "session")
    assert Path(published).read_bytes() == b"payload"


async def test_non_posix_stream_rejects_preexisting_symlink_parent(tmp_path, monkeypatch):
    safe = tmp_path / "safe"
    outside = tmp_path / "outside"
    safe.mkdir()
    outside.mkdir()
    (safe / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)

    async def chunks():
        yield b"payload"

    with pytest.raises(UnsafePathError, match="must not contain symlinks"):
        await stream_chunks_to_file(
            chunks(),
            safe / "link" / "result.bin",
            options=TransferOptions(),
            context=RequestContext(),
        )

    assert list(outside.iterdir()) == []


async def test_non_posix_local_publisher_replaces_final_symlink_entry_not_target(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"new")
    output_root = tmp_path / "outputs"
    target = output_root / "target.bin"
    destination = output_root / "session" / "result.bin"
    destination.parent.mkdir(parents=True)
    target.write_bytes(b"original")
    destination.symlink_to(target)
    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)
    monkeypatch.setattr(publishers_module, "_USE_POSIX_DIR_FDS", False)
    publisher = LocalFilePublisher(output_root)

    await publisher.publish(source, "result.bin", "session")

    assert not destination.is_symlink()
    assert destination.read_bytes() == b"new"
    assert target.read_bytes() == b"original"


async def test_non_posix_local_publisher_rejects_parent_swap_during_creation(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"
    output_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)
    monkeypatch.setattr(publishers_module, "_USE_POSIX_DIR_FDS", False)
    publisher = LocalFilePublisher(output_root)
    original_mkdir = Path.mkdir
    swapped = False

    def mkdir_then_swap(path, *args, **kwargs):
        nonlocal swapped
        result = original_mkdir(path, *args, **kwargs)
        if path == output_root / "session" and not swapped:
            swapped = True
            path.rename(output_root / "original-session")
            path.symlink_to(outside, target_is_directory=True)
        return result

    monkeypatch.setattr(Path, "mkdir", mkdir_then_swap)

    with pytest.raises(UnsafePathError, match="changed during creation"):
        await publisher.publish(source, "result.bin", "session")

    assert swapped
    assert list(outside.iterdir()) == []


async def test_non_posix_local_publisher_rejects_replaced_existing_root(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"
    output_root.mkdir()
    monkeypatch.setattr(transfer_module, "_USE_POSIX_DIR_FDS", False)
    monkeypatch.setattr(publishers_module, "_USE_POSIX_DIR_FDS", False)
    publisher = LocalFilePublisher(output_root)
    output_root.rename(tmp_path / "original-outputs")
    output_root.mkdir()

    with pytest.raises(UnsafePathError, match="identity changed"):
        await publisher.publish(source, "result.bin", "session")

    assert not (output_root / "session" / "result.bin").exists()


async def test_non_posix_local_publisher_rejects_root_replaced_by_symlink(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"
    monkeypatch.setattr(publishers_module, "_USE_POSIX_DIR_FDS", False)
    publisher = LocalFilePublisher(output_root)
    await publisher.publish(source, "initial.bin", "session")
    original_root = tmp_path / "original-outputs"
    output_root.rename(original_root)
    output_root.symlink_to(original_root, target_is_directory=True)

    with pytest.raises(UnsafePathError, match="must not be a symlink"):
        await publisher.publish(source, "result.bin", "session")

    assert not (original_root / "session" / "result.bin").exists()


def test_blob_publisher_rejects_non_posix_secure_staging(tmp_path, monkeypatch):
    monkeypatch.setattr(publishers_module, "_USE_POSIX_DIR_FDS", False)

    with pytest.raises(UnsupportedOperationError, match="secure staging"):
        BlobPublisher(
            "https://account123.blob.core.windows.net",
            "container",
            staging_dir=tmp_path / "staging",
        )


async def test_non_posix_allowed_root_fetch_is_explicitly_unsupported(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    fetcher = LocalFileFetcher([str(tmp_path)])
    monkeypatch.setattr(fetchers_module.os, "name", "nt")
    try:
        with pytest.raises(UnsupportedOperationError, match="POSIX"):
            fetcher._open_checked(str(source))
    finally:
        await fetcher.close()


async def test_stream_cancellation_closes_stalled_provider_iterator(tmp_path):
    cancellation = asyncio.Event()
    started = asyncio.Event()
    closed = asyncio.Event()

    class StalledChunks:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await asyncio.Event().wait()
            raise StopAsyncIteration

        async def aclose(self):
            closed.set()

    transfer = asyncio.create_task(
        stream_chunks_to_file(
            StalledChunks(),
            tmp_path / "destination.bin",
            options=TransferOptions(timeout_seconds=None, cancellation_event=cancellation),
            context=RequestContext(),
        )
    )
    await started.wait()
    cancellation.set()

    with pytest.raises(TransferCancelledError):
        _ = await transfer
    assert closed.is_set()
    assert not (tmp_path / "destination.bin").exists()
    assert _part_files(tmp_path) == []


async def test_provider_timeout_without_configured_deadline_is_not_masked(tmp_path):
    async def provider_request():
        raise TimeoutError("provider deadline")

    with pytest.raises(TransferTimeoutError, match="Provider transfer timed out"):
        await await_transfer(
            provider_request(),
            TransferOptions(timeout_seconds=None),
            operation="download",
        )

    async def timed_out_chunks():
        raise TimeoutError("provider deadline")
        yield b""  # pragma: no cover

    with pytest.raises(TransferTimeoutError, match="Provider transfer timed out"):
        await stream_chunks_to_file(
            timed_out_chunks(),
            tmp_path / "destination.bin",
            options=TransferOptions(timeout_seconds=None),
            context=RequestContext(),
        )


async def test_await_transfer_cancels_provider_on_timeout_and_external_cancellation():
    async def run_case(*, timeout_seconds, cancel_outer):
        provider_started = asyncio.Event()
        provider_finished = asyncio.Event()

        async def provider():
            provider_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                provider_finished.set()

        operation = asyncio.create_task(
            await_transfer(
                provider(),
                TransferOptions(timeout_seconds=timeout_seconds),
                operation="upload",
            )
        )
        await provider_started.wait()
        if cancel_outer:
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                _ = await operation
        else:
            with pytest.raises(TransferTimeoutError):
                _ = await operation
        assert provider_finished.is_set()

    await run_case(timeout_seconds=0.01, cancel_outer=False)
    await run_case(timeout_seconds=None, cancel_outer=True)


async def test_await_transfer_prefers_completed_provider_over_simultaneous_cancellation():
    cancellation = asyncio.Event()

    async def provider():
        cancellation.set()
        return "committed"

    assert (
        await await_transfer(
            provider(),
            TransferOptions(timeout_seconds=None, cancellation_event=cancellation),
            operation="upload",
        )
        == "committed"
    )


async def test_transfer_cancellation_after_final_chunk_prevents_commit(tmp_path):
    destination = tmp_path / "destination.bin"
    destination.write_bytes(b"previous")
    cancellation = asyncio.Event()

    async def chunks():
        yield b"complete"
        cancellation.set()

    with pytest.raises(TransferCancelledError):
        await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(cancellation_event=cancellation),
            context=RequestContext(),
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []


async def test_transfer_rejects_symlinked_destination_parent(tmp_path):
    safe = tmp_path / "safe"
    outside = tmp_path / "outside"
    safe.mkdir()
    outside.mkdir()
    (safe / "link").symlink_to(outside, target_is_directory=True)

    async def chunks():
        yield b"content"

    with pytest.raises((OSError, UnsafePathError)):
        await stream_chunks_to_file(
            chunks(),
            safe / "link" / "destination.bin",
            options=TransferOptions(),
            context=RequestContext(),
        )

    assert list(outside.iterdir()) == []


async def test_local_fetcher_rejects_traversal_and_symlink_escape(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (allowed / "link.txt").symlink_to(outside)
    fetcher = LocalFileFetcher([str(allowed)])

    with pytest.raises(PermissionError, match="outside allowed roots"):
        await fetcher.fetch_to_file(str(allowed / ".." / "outside.txt"), tmp_path / "copy-a")
    with pytest.raises(PermissionError, match="outside allowed roots"):
        await fetcher.fetch_to_file(str(allowed / "link.txt"), tmp_path / "copy-b")

    assert not (tmp_path / "copy-a").exists()
    assert not (tmp_path / "copy-b").exists()


async def test_local_fetcher_rejects_reserved_component_and_allowed_root_directory(tmp_path):
    reserved = tmp_path / ".agora"
    reserved.mkdir()
    (reserved / "manifest.json").write_text("{}")
    fetcher = LocalFileFetcher([str(tmp_path)])

    with pytest.raises(PermissionError, match="reserved"):
        await fetcher.fetch_to_file(str(reserved / "manifest.json"), tmp_path / "copy")
    with pytest.raises(PermissionError, match="regular file"):
        await fetcher.fetch_to_file(str(tmp_path), tmp_path / "directory-copy")

    await fetcher.close()


async def test_local_fetcher_root_swap_after_containment_uses_retained_verified_root(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    source = allowed / "data.bin"
    source.write_bytes(b"trusted")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.bin").write_bytes(b"attacker")
    fetcher = LocalFileFetcher([str(allowed)])
    original_check = fetcher._resolve_and_check

    def swap_after_check(qualified_name):
        checked = original_check(qualified_name)
        allowed.rename(tmp_path / "allowed-original")
        allowed.symlink_to(outside, target_is_directory=True)
        return checked

    monkeypatch.setattr(fetcher, "_resolve_and_check", swap_after_check)
    destination = tmp_path / "destination.bin"

    await fetcher.fetch_to_file(str(source), destination)

    assert destination.read_bytes() == b"trusted"
    await fetcher.close()


async def test_local_fetcher_rejects_real_directory_swap_during_traversal(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    trusted = allowed / "nested"
    trusted.mkdir(parents=True)
    source = trusted / "data.bin"
    source.write_bytes(b"trusted")
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / "data.bin").write_bytes(b"attacker")
    fetcher = LocalFileFetcher([str(allowed)])
    original_open = fetchers_module.os.open
    swapped = False

    def swap_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "nested" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            trusted.rename(allowed / "original-nested")
            replacement.rename(trusted)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(fetchers_module.os, "open", swap_before_open)

    with pytest.raises(PermissionError, match="identity changed"):
        fetcher._open_checked(str(source))

    assert swapped
    await fetcher.close()


async def test_local_fetcher_closes_source_when_destination_setup_fails(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    safe = tmp_path / "safe"
    outside = tmp_path / "outside"
    safe.mkdir()
    outside.mkdir()
    (safe / "link").symlink_to(outside, target_is_directory=True)
    fetcher = LocalFileFetcher([str(tmp_path)])
    checked_path, descriptor = fetcher._open_checked(str(source))
    monkeypatch.setattr(fetcher, "_open_checked", lambda _qualified_name: (checked_path, descriptor))

    with pytest.raises((OSError, UnsafePathError)):
        await fetcher.fetch_to_file(str(source), safe / "link" / "destination.bin")

    with pytest.raises(OSError):
        os.fstat(descriptor)
    await fetcher.close()


def test_local_fetcher_finalizer_closes_retained_root_descriptors(tmp_path):
    fetcher = LocalFileFetcher([str(tmp_path)])
    descriptor = fetcher._allowed_root_fds[0]

    del fetcher
    gc.collect()

    with pytest.raises(OSError):
        os.fstat(descriptor)


async def test_local_publisher_rejects_symlink_parent_before_writing(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"
    outside = tmp_path / "outside"
    output_root.mkdir()
    outside.mkdir()
    (output_root / "session").symlink_to(outside, target_is_directory=True)

    with pytest.raises((OSError, UnsafePathError)):
        await LocalFilePublisher(output_root).publish(source, "result.bin", "session")

    assert list(outside.iterdir()) == []
    assert _part_files(outside) == []


async def test_local_publisher_rejects_root_replaced_by_symlink_after_construction(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"
    output_root.mkdir()
    publisher = LocalFilePublisher(output_root)
    original_root = tmp_path / "outputs-original"
    output_root.rename(original_root)
    outside = tmp_path / "outside"
    outside.mkdir()
    output_root.symlink_to(outside, target_is_directory=True)

    with pytest.raises((OSError, UnsafePathError)):
        await publisher.publish(source, "result.bin", "session")

    assert list(outside.iterdir()) == []
    await publisher.close()


async def test_local_publisher_rejects_existing_root_replaced_before_first_publish(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"
    output_root.mkdir()
    publisher = LocalFilePublisher(output_root)
    original_root = tmp_path / "outputs-original"
    output_root.rename(original_root)
    output_root.mkdir()

    with pytest.raises(UnsafePathError, match="replaced"):
        await publisher.publish(source, "result.bin", "session")

    assert list(output_root.iterdir()) == []
    assert list(original_root.iterdir()) == []
    await publisher.close()


async def test_local_publisher_rejects_absent_root_component_swapped_before_open(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "missing" / "outputs"
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    publisher = LocalFilePublisher(output_root)
    original_open = publishers_module.os.open
    swapped = False

    def swap_created_component_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "missing" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            (tmp_path / "missing").rename(tmp_path / "created-root-component")
            replacement.rename(tmp_path / "missing")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(publishers_module.os, "open", swap_created_component_before_open)

    with pytest.raises(UnsafePathError, match="identity changed"):
        await publisher.publish(source, "result.bin", "session")

    assert swapped
    assert publisher._root_identity is None
    assert not (tmp_path / "missing" / "outputs" / "session" / "result.bin").exists()
    await publisher.close()


async def test_local_publisher_rejects_configured_anchor_path_replacement(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    configured_parent = tmp_path / "configured"
    output_root = configured_parent / "outputs"
    output_root.mkdir(parents=True)
    publisher = LocalFilePublisher(output_root)
    displaced_parent = tmp_path / "configured-original"
    configured_parent.rename(displaced_parent)
    (configured_parent / "outputs").mkdir(parents=True)

    with pytest.raises(UnsafePathError, match="ancestor was replaced"):
        await publisher.publish(source, "result.bin", "session")

    assert not (configured_parent / "outputs" / "session" / "result.bin").exists()
    assert not (displaced_parent / "outputs" / "session" / "result.bin").exists()
    await publisher.close()


@pytest.mark.parametrize("publisher_kind", ["local", "blob"])
async def test_publishers_reject_source_paths_with_symlinked_parent(tmp_path, publisher_kind):
    actual = tmp_path / "actual"
    actual.mkdir()
    source = actual / "source.bin"
    source.write_bytes(b"secret")
    linked = tmp_path / "linked"
    linked.symlink_to(actual, target_is_directory=True)
    source_through_link = linked / "source.bin"

    if publisher_kind == "local":
        publisher = LocalFilePublisher(tmp_path / "outputs")
        with pytest.raises(OSError):
            await publisher.publish(source_through_link, "result.bin", "session")
        assert not (tmp_path / "outputs" / "session" / "result.bin").exists()
        await publisher.close()
    else:
        blob_client = MagicMock()
        blob_client.upload_blob = AsyncMock(side_effect=_consume_blob_upload)
        service_client = MagicMock()
        service_client.get_blob_client.return_value = blob_client
        service_client.close = AsyncMock()
        publisher = BlobPublisher(
            "https://account123.blob.core.windows.net",
            "container",
            staging_dir=tmp_path / "staging",
        )
        publisher._client = service_client
        with pytest.raises(OSError):
            await publisher.publish(source_through_link, "result.bin", "session")
        blob_client.upload_blob.assert_not_awaited()


async def test_publishers_reject_provider_reserved_names_before_side_effects(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    local_root = tmp_path / "local"
    blob = BlobPublisher("https://account123.blob.core.windows.net", "container")
    blob._client = MagicMock(side_effect=AssertionError("network must not be touched"))

    with pytest.raises(ValueError, match="reserved"):
        await LocalFilePublisher(local_root).publish(source, ".agora/manifest.json", "session")
    with pytest.raises(ValueError, match="reserved"):
        await blob.publish(source, ".agora/operations/op-1", "session")

    assert not local_root.exists()


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (TransferOptions(max_bytes=3), TransferLimitError),
        (TransferOptions(expected_sha256="0" * 64), TransferChecksumError),
    ],
)
async def test_local_publisher_failure_has_no_visible_or_partial_output(tmp_path, options, error):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"

    with pytest.raises(error):
        await LocalFilePublisher(output_root).publish(
            source,
            "result.bin",
            "session",
            options=options,
        )

    assert not (output_root / "session" / "result.bin").exists()
    assert _part_files(output_root / "session") == []


async def test_local_publisher_partial_cleanup_failure_preserves_primary_error(tmp_path, monkeypatch, caplog):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"
    original_unlink = publishers_module.os.unlink

    def fail_partial_unlink(path, *args, **kwargs):
        if str(path).endswith(".part"):
            raise PermissionError("injected partial cleanup failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(publishers_module.os, "unlink", fail_partial_unlink)

    with caplog.at_level(logging.WARNING), pytest.raises(TransferChecksumError):
        await LocalFilePublisher(output_root).publish(
            source,
            "result.bin",
            "session",
            options=TransferOptions(expected_sha256="0" * 64),
        )

    assert not (output_root / "session" / "result.bin").exists()
    assert "Could not remove failed local publish temporary file" in caplog.text


async def test_local_publisher_success_does_not_retry_partial_cleanup(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"
    original_unlink = publishers_module.os.unlink
    unlinked_names = []

    def recording_unlink(path, *args, **kwargs):
        unlinked_names.append(path)
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(publishers_module.os, "unlink", recording_unlink)

    await LocalFilePublisher(output_root).publish(source, "result.bin", "session")

    assert unlinked_names == []
    assert (output_root / "session" / "result.bin").read_bytes() == b"content"


async def test_local_conditional_publish_succeeds_when_post_link_cleanup_fails(tmp_path, monkeypatch, caplog):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    output_root = tmp_path / "outputs"

    def fail_unlink(*args, **kwargs):
        raise PermissionError("injected temporary cleanup failure")

    monkeypatch.setattr(publishers_module.os, "unlink", fail_unlink)

    with caplog.at_level(logging.WARNING):
        _, result = await LocalFilePublisher(output_root).publish_with_result(
            source,
            "result.bin",
            "session",
            options=TransferOptions(create_exclusive=True),
        )

    assert result.created is True
    assert (output_root / "session" / "result.bin").read_bytes() == b"content"
    assert "Could not remove committed local publish temporary file" in caplog.text


def test_blob_scope_validates_account_container_prefix_and_reserved_names():
    scope = AzureBlobScope.from_uri("https://account123.blob.core.windows.net/container/data/")
    assert scope.contains("account123", "container", "data/file.csv")
    assert not scope.contains("account123", "container", "data")
    assert not scope.contains("account123", "container", "database/file.csv")
    assert not scope.contains("otheraccount", "container", "data/file.csv")
    inclusive_scope = AzureBlobScope("account123", "container", "data")
    assert inclusive_scope.contains("account123", "container", "data")
    for malformed_prefix in ("/", "///"):
        with pytest.raises(InvalidRequestError, match="empty or dot segments"):
            AzureBlobScope("account123", "container", malformed_prefix)

    with pytest.raises(InvalidRequestError, match="account name is malformed"):
        AzureBlobScope.from_uri("az://x/container/data")
    with pytest.raises(InvalidRequestError, match="container name is malformed"):
        AzureBlobScope.from_uri("az://account123/a/data")
    for malformed in ("container/path", "container?query", "container#fragment"):
        with pytest.raises(InvalidRequestError, match="container name is malformed"):
            AzureBlobScope("account123", malformed)
    with pytest.raises(InvalidRequestError, match="account name is malformed"):
        AzureBlobScope("account123/path", "container")
    assert RESERVED_MANIFEST_PATH == ".agora/manifest.json"
    assert RESERVED_OPERATIONS_PREFIX == ".agora/operations/"
    assert RESERVED_REVISIONS_PREFIX == ".agora/revisions/"
    assert RESERVED_RECEIPTS_PREFIX == ".agora/receipts/"
    assert validate_managed_revision_path(".agora/revisions/op-1/data.bin") == (".agora/revisions/op-1/data.bin")
    with pytest.raises(InvalidRequestError, match="revisions prefix"):
        validate_managed_revision_path(".agora/operations/op-1")


@pytest.mark.parametrize("container", ["container/path", "container?query", "container#fragment"])
def test_blob_publisher_rejects_raw_malformed_container(container):
    with pytest.raises(InvalidRequestError, match="container name is malformed"):
        BlobPublisher("https://account123.blob.core.windows.net", container)


@pytest.mark.parametrize(
    "account_url",
    [
        "https://user@account123.blob.core.windows.net",
        "https://user:password@account123.blob.core.windows.net",
        "https://@account123.blob.core.windows.net",
    ],
)
def test_blob_publisher_rejects_account_url_userinfo(account_url):
    with pytest.raises(ValueError, match="credential-free"):
        BlobPublisher(account_url, "container")


async def test_local_publisher_rejects_zero_progress_descriptor_write(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"
    monkeypatch.setattr("agora_workbench.code_execution.data_access.publishers.os.write", lambda *_args: 0)

    with pytest.raises(OSError, match="no write progress"):
        await LocalFilePublisher(output_root).publish(source, "result.bin", "session")

    assert not (output_root / "session" / "result.bin").exists()
    assert _part_files(output_root / "session") == []


def test_transfer_object_metadata_is_copied_immutable_and_rejects_credential_keys():
    metadata = {"agora_operation_id": "operation-1"}
    options = TransferOptions(object_metadata=metadata)
    metadata["agora_operation_id"] = "changed"

    assert options.object_metadata == {"agora_operation_id": "operation-1"}
    with pytest.raises(TypeError):
        options.object_metadata["other"] = "value"  # type: ignore[index]
    with pytest.raises(ValueError, match="credential-bearing"):
        TransferOptions(object_metadata={"authorization-token": "secret"})
    for key in ("api-key", "apikey", "access_key", "private-key", "connection-string"):
        with pytest.raises(ValueError, match="credential-bearing"):
            TransferOptions(object_metadata={key: "secret"})
    with pytest.raises(ValueError, match="non-empty"):
        TransferOptions(object_metadata={"agora_operation_id": ""})
    with pytest.raises(ValueError, match="URI values"):
        TransferOptions(
            object_metadata={"source": "https://account123.blob.core.windows.net/container/data?sig=secret"}
        )
    with pytest.raises(ValueError, match="URI values"):
        TransferOptions(
            object_metadata={"source": "copied from https://account123.blob.core.windows.net/container/data?sig=secret"}
        )
    apostrophe_userinfo_uri = "https://user:sec" + "'ret@account123.blob.core.windows.net/container/data?sig=secret"
    with pytest.raises(ValueError, match="URI values"):
        TransferOptions(object_metadata={"source": apostrophe_userinfo_uri})
    with pytest.raises(ValueError, match="URI values"):
        TransferOptions(object_metadata={"source": "https://user:secret@example.com/data"})
    redacted_locator = "*" * 6 + "example.com/data?sig=secret"
    with pytest.raises(ValueError, match="redacted locator"):
        TransferOptions(object_metadata={"source": f"copied from {redacted_locator} during migration"})
    assert TransferOptions(object_metadata={"description": "quality ****** stars"}).object_metadata
    assert TransferOptions(object_metadata={"description": "multiply *** values"}).object_metadata
    assert TransferOptions(
        object_metadata={"source": "abfss://container@account123.dfs.core.windows.net/data"}
    ).object_metadata


async def test_stream_writer_retries_short_writes_and_hashes_committed_bytes(tmp_path, monkeypatch):
    destination = tmp_path / "destination.bin"
    original_open = builtins.open

    class ShortWriter:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._wrapped.close()

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

        def write(self, data):
            return self._wrapped.write(data[:2])

    monkeypatch.setattr(
        transfer_module,
        "open",
        lambda *args, **kwargs: ShortWriter(original_open(*args, **kwargs)),
        raising=False,
    )

    async def chunks():
        yield b"complete"

    result = await stream_chunks_to_file(
        chunks(),
        destination,
        options=TransferOptions(chunk_size=8),
        context=RequestContext(),
    )

    assert destination.read_bytes() == b"complete"
    assert result.bytes_transferred == len(b"complete")
    assert result.checksum_sha256 == hashlib.sha256(b"complete").hexdigest()


async def test_stream_writer_fails_and_cleans_up_when_write_makes_no_progress(tmp_path, monkeypatch):
    destination = tmp_path / "destination.bin"
    original_open = builtins.open

    class StalledWriter:
        def __init__(self, wrapped):
            self._wrapped = wrapped

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self._wrapped.close()

        def __getattr__(self, name):
            return getattr(self._wrapped, name)

        def write(self, data):
            return 0

    monkeypatch.setattr(
        transfer_module,
        "open",
        lambda *args, **kwargs: StalledWriter(original_open(*args, **kwargs)),
        raising=False,
    )

    async def chunks():
        yield b"content"

    with pytest.raises(OSError, match="no write progress"):
        await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(),
            context=RequestContext(),
        )

    assert not destination.exists()
    assert _part_files(tmp_path) == []


async def test_conditional_stream_succeeds_when_post_link_cleanup_fails(tmp_path, monkeypatch, caplog):
    destination = tmp_path / "destination.bin"

    async def chunks():
        yield b"content"

    def fail_unlink(*args, **kwargs):
        raise PermissionError("injected temporary cleanup failure")

    monkeypatch.setattr(transfer_module.os, "unlink", fail_unlink)

    with caplog.at_level(logging.WARNING):
        result = await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(create_exclusive=True),
            context=RequestContext(),
        )

    assert result.created is True
    assert destination.read_bytes() == b"content"
    assert "Could not remove committed transfer temporary file" in caplog.text


async def test_stream_temp_collision_preserves_unowned_file(tmp_path, monkeypatch):
    destination = tmp_path / "destination.bin"
    temporary = tmp_path / ".destination.bin.collision.part"
    temporary.write_bytes(b"other process")
    monkeypatch.setattr(transfer_module.secrets, "token_hex", lambda _size: "collision")

    async def chunks():
        yield b"new content"

    with pytest.raises(FileExistsError):
        await stream_chunks_to_file(
            chunks(),
            destination,
            options=TransferOptions(),
            context=RequestContext(),
        )

    assert temporary.read_bytes() == b"other process"
    assert not destination.exists()


@pytest.mark.parametrize(
    "uri",
    [
        "az://account123/container/data/file.csv",
        "https://account123.blob.core.windows.net/container/data/file.csv",
        "https://account123.dfs.core.windows.net/container/data/file.csv",
        "abfss://container@account123.dfs.core.windows.net/data/file.csv",
    ],
)
def test_supported_blob_uri_forms_remain_compatible(uri):
    assert canonicalize_azure_uri(uri) == "az://account123/container/data/file.csv"


def test_blob_fetcher_accepts_valid_percent_encoded_object_names():
    fetcher = BlobFetcher(credential=MagicMock())

    assert fetcher._parse_blob_url("az://account123/container/folder/file%20name.csv") == (
        "account123",
        "container",
        "folder/file name.csv",
    )


@pytest.mark.parametrize(
    "uri",
    [
        "az://account123/container/data%2Fescape.csv",
        "az://account123/container/data/%2e%2e/escape.csv",
        "az://account123/container/data/%",
    ],
)
def test_blob_uri_rejects_ambiguous_encoded_paths(uri):
    with pytest.raises(InvalidRequestError):
        canonicalize_azure_uri(uri)


async def test_blob_fetcher_rejects_prefix_and_reserved_paths_before_network(tmp_path):
    fetcher = BlobFetcher(
        credential=MagicMock(),
        allowed_locations=["az://account123/container/data"],
    )
    fetcher._get_client = MagicMock(side_effect=AssertionError("network must not be touched"))

    with pytest.raises(PermissionDeniedError):
        await fetcher.fetch_to_file(
            "az://account123/container/database/file.csv",
            tmp_path / "outside.bin",
        )
    with pytest.raises(InvalidRequestError, match="reserved"):
        await fetcher.fetch_to_file(
            "az://account123/container/.agora/manifest.json",
            tmp_path / "reserved.bin",
            options=TransferOptions(allow_reserved=True),
        )


@pytest.mark.parametrize(
    "reserved_path",
    [
        RESERVED_MANIFEST_PATH,
        f"{RESERVED_OPERATIONS_PREFIX}operation.json",
        f"{RESERVED_RECEIPTS_PREFIX}receipt.json",
        ".agora/other/provider-state.json",
    ],
)
async def test_trusted_catalog_blob_fetch_rejects_non_revision_provider_state(tmp_path, reserved_path):
    fetcher = BlobFetcher(credential=MagicMock())
    fetcher._get_client = MagicMock(side_effect=AssertionError("network must not be touched"))

    with pytest.raises(InvalidRequestError, match="revisions prefix"):
        await fetcher._fetch_catalog_to_file_result(
            f"az://account123/container/{reserved_path}",
            tmp_path / "denied.bin",
        )


async def test_trusted_catalog_blob_fetch_accepts_only_managed_revision_and_raw_stays_denied(tmp_path):
    class Stream:
        async def chunks(self):
            yield b"managed revision"

    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(return_value=Stream())
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    fetcher = BlobFetcher(
        credential=MagicMock(),
        allowed_locations=["az://account123/container/.agora/revisions/"],
    )
    fetcher._clients["https://account123.blob.core.windows.net"] = service_client
    revision_uri = f"az://account123/container/{RESERVED_REVISIONS_PREFIX}artifact/operation.data"
    destination = tmp_path / "revision.bin"

    result = await fetcher._fetch_catalog_to_file_result(revision_uri, destination)

    assert result.bytes_transferred == len(b"managed revision")
    assert destination.read_bytes() == b"managed revision"
    with pytest.raises(InvalidRequestError, match="reserved"):
        await fetcher.fetch_to_file(revision_uri, tmp_path / "raw-denied.bin")


@pytest.mark.parametrize(
    "reserved_path",
    [
        RESERVED_MANIFEST_PATH,
        f"{RESERVED_OPERATIONS_PREFIX}operation.json",
        f"{RESERVED_RECEIPTS_PREFIX}receipt.json",
        ".agora/other/provider-state.json",
    ],
)
async def test_trusted_catalog_local_fetch_rejects_non_revision_provider_state(tmp_path, reserved_path):
    root = tmp_path / "lake"
    source = root / reserved_path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("provider state")
    fetcher = LocalFileFetcher(allowed_roots=[str(root)])

    with pytest.raises(InvalidRequestError, match="revisions prefix"):
        await fetcher._fetch_catalog_to_file_result(
            str(source),
            tmp_path / "denied.bin",
        )


async def test_trusted_catalog_local_fetch_accepts_only_managed_revision_and_raw_stays_denied(tmp_path):
    root = tmp_path / "lake"
    source = root / RESERVED_REVISIONS_PREFIX / "artifact" / "operation.data"
    source.parent.mkdir(parents=True)
    source.write_text("managed revision")
    fetcher = LocalFileFetcher(allowed_roots=[str(root)])
    destination = tmp_path / "revision.bin"

    result = await fetcher._fetch_catalog_to_file_result(str(source), destination)

    assert result.bytes_transferred == len("managed revision")
    assert destination.read_text() == "managed revision"
    with pytest.raises(PermissionError, match="reserved"):
        await fetcher.fetch_to_file(str(source), tmp_path / "raw-denied.bin")


async def test_standalone_catalog_shaped_resolver_does_not_receive_managed_revision_trust(tmp_path):
    source = tmp_path / RESERVED_REVISIONS_PREFIX / "artifact" / "operation.data"
    source.parent.mkdir(parents=True)
    source.write_text("provider revision")

    class ArbitraryResolver:
        unavailable_reason = None

        async def resolve(self, artifact_id):
            assert artifact_id == "catalog-v1:opaque"
            return str(source)

    manager = DataLakeDataManager(
        credential=MagicMock(),
        artifact_resolver=ArbitraryResolver(),
        allowed_local_roots=[str(tmp_path)],
    )
    try:
        assert not manager._catalog_managed_revision_access
        with pytest.raises(PermissionError, match="reserved"):
            await manager.get_cache_path("<blob>catalog-v1:opaque</blob>")
    finally:
        await manager.aclose()


async def test_blob_fetcher_diagnostics_cover_stream_acquisition_failure(tmp_path):
    diagnostics = []
    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(side_effect=RuntimeError("authentication failed"))
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    fetcher = BlobFetcher(credential=MagicMock())
    fetcher._clients["https://account123.blob.core.windows.net"] = service_client

    with pytest.raises(RuntimeError, match="authentication failed"):
        await fetcher.fetch_to_file(
            "az://account123/container/data.bin",
            tmp_path / "blob.bin",
            options=TransferOptions(diagnostic_hook=diagnostics.append),
        )

    assert [diagnostic.state for diagnostic in diagnostics] == ["started", "failed"]


async def test_blob_streaming_checksum_cleanup_and_credential_safe_diagnostics(tmp_path, caplog):
    class Stream:
        async def chunks(self):
            yield b"abc"
            yield b"def"

    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(return_value=Stream())
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    fetcher = BlobFetcher(credential=MagicMock())
    fetcher._clients["https://account123.blob.core.windows.net"] = service_client
    destination = tmp_path / "blob.bin"

    with caplog.at_level(logging.INFO), pytest.raises(TransferChecksumError):
        await fetcher.fetch_to_file(
            "https://account123.blob.core.windows.net/container/data.bin?sig=DO_NOT_LOG",
            destination,
            options=TransferOptions(expected_sha256="0" * 64),
        )

    assert not destination.exists()
    assert _part_files(tmp_path) == []
    assert "DO_NOT_LOG" not in caplog.text


@pytest.mark.parametrize(
    ("options", "error"),
    [
        (TransferOptions(max_bytes=3), TransferLimitError),
        (TransferOptions(timeout_seconds=0.01), TransferTimeoutError),
    ],
)
async def test_blob_streaming_limit_and_timeout_clean_partial(tmp_path, options, error):
    class Stream:
        async def chunks(self):
            yield b"abcd"
            await asyncio.sleep(0.05)
            yield b"efgh"

    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(return_value=Stream())
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    fetcher = BlobFetcher(credential=MagicMock())
    fetcher._clients["https://account123.blob.core.windows.net"] = service_client
    destination = tmp_path / "blob.bin"
    destination.write_bytes(b"previous")

    with pytest.raises(error):
        await fetcher.fetch_to_file(
            "az://account123/container/data.bin",
            destination,
            options=options,
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(tmp_path) == []


async def test_blob_streaming_cancellation_cleans_partial(tmp_path):
    cancellation = asyncio.Event()

    class Stream:
        async def chunks(self):
            yield b"abcd"
            cancellation.set()
            yield b"efgh"

    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(return_value=Stream())
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    fetcher = BlobFetcher(credential=MagicMock())
    fetcher._clients["https://account123.blob.core.windows.net"] = service_client
    destination = tmp_path / "blob.bin"

    with pytest.raises(TransferCancelledError):
        await fetcher.fetch_to_file(
            "az://account123/container/data.bin",
            destination,
            options=TransferOptions(cancellation_event=cancellation),
        )

    assert not destination.exists()
    assert _part_files(tmp_path) == []


async def test_blob_fetcher_preserves_create_exclusive_at_local_commit(tmp_path):
    class Stream:
        async def chunks(self):
            yield b"new content"

    blob_client = MagicMock()
    blob_client.download_blob = AsyncMock(return_value=Stream())
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    fetcher = BlobFetcher(credential=MagicMock())
    fetcher._clients["https://account123.blob.core.windows.net"] = service_client
    destination = tmp_path / "blob.bin"
    destination.write_bytes(b"existing")

    with pytest.raises(FileExistsError):
        await fetcher.fetch_to_file(
            "az://account123/container/data.bin",
            destination,
            options=TransferOptions(create_exclusive=True),
        )

    assert destination.read_bytes() == b"existing"
    assert _part_files(tmp_path) == []


async def test_blob_publisher_streams_file_and_returns_auditable_result(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    uploaded = bytearray()

    async def upload(stream, **kwargs):
        assert kwargs == {"overwrite": True}
        while chunk := stream.read(2):
            uploaded.extend(chunk)
            await asyncio.sleep(0)

    blob_client = MagicMock()
    blob_client.upload_blob = upload
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        prefix="published",
    )
    publisher._client = service_client
    context = RequestContext(request_id="operation-1", caller_id="caller-1")

    uri, result = await publisher.publish_with_result(
        source,
        "result.bin",
        "session",
        options=TransferOptions(expected_sha256=hashlib.sha256(b"payload").hexdigest(), chunk_size=2),
        context=context,
    )

    assert bytes(uploaded) == b"payload"
    assert uri == "https://account123.blob.core.windows.net/container/published/session/result.bin"
    assert result.context is context
    assert result.resource == "az://account123/container/published/session/result.bin"


async def test_blob_publisher_returns_encoded_https_locator(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")

    async def upload(stream, **_kwargs):
        assert stream.read() == b"payload"

    blob_client = MagicMock()
    blob_client.upload_blob = upload
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher("https://account123.blob.core.windows.net", "container")
    publisher._client = service_client

    uri = await publisher.publish(source, "file name?.csv", "session")

    assert uri == "https://account123.blob.core.windows.net/container/session/file%20name%3F.csv"


async def test_blob_publisher_uploads_immutable_snapshot_and_reports_uploaded_checksum(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"original")
    uploaded = bytearray()

    async def upload(stream, **kwargs):
        source.write_bytes(b"changed-and-larger")
        while chunk := stream.read(2):
            uploaded.extend(chunk)

    blob_client = MagicMock()
    blob_client.upload_blob = upload
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher("https://account123.blob.core.windows.net", "container")
    publisher._client = service_client

    _, result = await publisher.publish_with_result(
        source,
        "result.bin",
        "session",
        options=TransferOptions(max_bytes=len(b"original"), quota_bytes=len(b"original"), chunk_size=2),
    )

    assert bytes(uploaded) == b"original"
    assert result.bytes_transferred == len(uploaded)
    assert result.checksum_sha256 == hashlib.sha256(uploaded).hexdigest()
    assert list(tmp_path.glob(".*.upload")) == []


async def test_blob_publisher_rejects_successful_short_snapshot_read(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")

    async def upload(stream, **_kwargs):
        assert stream.read(3) == b"pay"

    blob_client = MagicMock()
    blob_client.upload_blob = upload
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher("https://account123.blob.core.windows.net", "container")
    publisher._client = service_client

    with pytest.raises(OSError, match="complete immutable upload snapshot"):
        await publisher.publish_with_result(source, "result.bin", "session")


async def test_blob_publisher_stages_outside_read_only_source_directory(tmp_path):
    source_dir = tmp_path / "read-only-source"
    source_dir.mkdir()
    source = source_dir / "source.bin"
    source.write_bytes(b"payload")
    staging = tmp_path / "publisher-staging"
    uploaded = bytearray()

    async def upload(stream, **kwargs):
        uploaded.extend(stream.read())

    blob_client = MagicMock()
    blob_client.upload_blob = upload
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        staging_dir=staging,
    )
    publisher._client = service_client
    source_dir.chmod(0o555)
    try:
        _, result = await publisher.publish_with_result(source, "result.bin", "session")
    finally:
        source_dir.chmod(0o755)

    assert bytes(uploaded) == b"payload"
    assert result.checksum_sha256 == hashlib.sha256(b"payload").hexdigest()
    assert list(source_dir.glob(".*.upload")) == []
    assert list(staging.glob("*.upload")) == []


@pytest.mark.parametrize("checksum_matches", [True, False])
async def test_blob_snapshot_cleanup_failure_preserves_primary_outcome_and_closes_staging_fd(
    tmp_path,
    monkeypatch,
    caplog,
    checksum_matches,
):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    staging = tmp_path / "staging"
    blob_client = MagicMock()
    blob_client.upload_blob = AsyncMock(side_effect=_consume_blob_upload)
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    service_client.close = AsyncMock()
    publisher = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        staging_dir=staging,
    )
    publisher._client = service_client
    opened_staging_fds = []
    original_open_staging = publisher._open_verified_staging_root
    original_unlink = publishers_module.os.unlink

    def record_open_staging():
        descriptor = original_open_staging()
        opened_staging_fds.append(descriptor)
        return descriptor

    def fail_snapshot_unlink(path, *args, **kwargs):
        if str(path).endswith(".upload"):
            raise PermissionError("injected snapshot cleanup failure")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(publisher, "_open_verified_staging_root", record_open_staging)
    monkeypatch.setattr(publishers_module.os, "unlink", fail_snapshot_unlink)
    options = TransferOptions(
        expected_sha256=hashlib.sha256(b"payload" if checksum_matches else b"different").hexdigest()
    )

    with caplog.at_level(logging.WARNING):
        if checksum_matches:
            _, result = await publisher.publish_with_result(source, "result.bin", "session", options=options)
            assert result.checksum_sha256 == hashlib.sha256(b"payload").hexdigest()
        else:
            with pytest.raises(TransferChecksumError):
                await publisher.publish_with_result(source, "result.bin", "session", options=options)

    assert "Could not remove BlobPublisher snapshot" in caplog.text
    assert len(opened_staging_fds) == 1
    with pytest.raises(OSError):
        os.fstat(opened_staging_fds[0])
    monkeypatch.setattr(publishers_module.os, "unlink", original_unlink)
    for snapshot in staging.glob("*.upload"):
        snapshot.unlink()
    await publisher.close()


async def test_blob_publisher_cancels_upload_before_closing_snapshot(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    upload_started = asyncio.Event()
    upload_cancelled_with_open_stream = asyncio.Event()

    async def upload(stream, **kwargs):
        upload_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            assert stream.read(1) == b"p"
            upload_cancelled_with_open_stream.set()

    blob_client = MagicMock()
    blob_client.upload_blob = upload
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    service_client.close = AsyncMock()
    publisher = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        staging_dir=tmp_path / "staging",
    )
    publisher._client = service_client

    publish_task = asyncio.create_task(publisher.publish(source, "result.bin", "session"))
    await upload_started.wait()
    publish_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await publish_task

    assert upload_cancelled_with_open_stream.is_set()
    assert list((tmp_path / "staging").glob("*.upload")) == []
    await publisher.close()


async def test_blob_publisher_rejects_replaced_staging_root(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    staging = tmp_path / "staging"
    publisher = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        staging_dir=staging,
    )
    original_staging = tmp_path / "staging-original"
    staging.rename(original_staging)
    outside = tmp_path / "outside"
    outside.mkdir()
    staging.symlink_to(outside, target_is_directory=True)

    with pytest.raises((OSError, UnsafePathError)):
        await publisher.publish(source, "result.bin", "session")

    assert list(outside.iterdir()) == []
    assert list(original_staging.iterdir()) == []
    await publisher.close()


@pytest.mark.parametrize(
    "metadata",
    [
        {"agora-operation-id": "operation-1"},
        {
            "agora-operation-id": "operation-1",
            "agora_operation_id": "different-operation",
        },
    ],
)
async def test_blob_publisher_rejects_metadata_keys_unsupported_by_azure(tmp_path, metadata):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    publisher = BlobPublisher("https://account123.blob.core.windows.net", "container")
    publisher._client = MagicMock()

    with pytest.raises(ValueError, match="Azure Blob metadata keys"):
        await publisher.publish_with_result(
            source,
            "result.bin",
            "session",
            options=TransferOptions(object_metadata=metadata),
        )

    publisher._client.get_blob_client.assert_not_called()


async def test_blob_conditional_create_seam_uses_create_only_precondition(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    blob_client = MagicMock()
    blob_client.upload_blob = AsyncMock(side_effect=_consume_blob_upload)
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher("https://account123.blob.core.windows.net", "container")
    publisher._client = service_client
    context = RequestContext(request_id="operation-1", caller_id="caller-1")

    _, result = await publisher.publish_with_result(
        source,
        "result.bin",
        "session",
        options=TransferOptions(
            create_exclusive=True,
            object_metadata={"agora_operation_id": "operation-1"},
        ),
        context=context,
    )

    assert blob_client.upload_blob.await_args.kwargs == {
        "overwrite": False,
        "if_none_match": "*",
        "metadata": {"agora_operation_id": "operation-1"},
    }
    assert result.created is True
    assert result.context is context
    assert result.object_metadata == {"agora_operation_id": "operation-1"}


async def test_reserved_blob_write_requires_explicit_trusted_option(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    blob_client = MagicMock()
    blob_client.upload_blob = AsyncMock(side_effect=_consume_blob_upload)
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        prefix=RESERVED_REVISIONS_PREFIX.rstrip("/"),
    )
    publisher._client = service_client

    with pytest.raises(InvalidRequestError, match="reserved"):
        await publisher.publish_with_result(source, "data.bin", "operation-1")

    uri, result = await publisher.publish_with_result(
        source,
        "data.bin",
        "operation-1",
        options=TransferOptions(
            create_exclusive=True,
            allow_reserved=True,
            object_metadata={"agora_operation_id": "operation-1"},
        ),
    )

    assert uri.endswith("/.agora/revisions/operation-1/data.bin")
    assert result.created is True


@pytest.mark.parametrize(
    "reserved_path",
    [
        RESERVED_MANIFEST_PATH,
        f"{RESERVED_OPERATIONS_PREFIX}operation-1",
        f"{RESERVED_RECEIPTS_PREFIX}operation-1",
    ],
)
async def test_trusted_reserved_write_option_only_allows_revision_paths(tmp_path, reserved_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    blob_client = MagicMock()
    blob_client.upload_blob = AsyncMock()
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    service_client.close = AsyncMock()
    blob = BlobPublisher(
        "https://account123.blob.core.windows.net",
        "container",
        staging_dir=tmp_path / "staging",
    )
    blob._client = service_client
    local = LocalFilePublisher(tmp_path / "outputs")
    options = TransferOptions(allow_reserved=True)

    with pytest.raises(InvalidRequestError, match="revisions prefix"):
        await blob.publish(source, reserved_path, "", options=options)
    with pytest.raises(InvalidRequestError, match="revisions prefix"):
        await local.publish(source, reserved_path, "", options=options)

    blob_client.upload_blob.assert_not_awaited()
    assert not (tmp_path / "outputs" / reserved_path).exists()
    await blob.close()
    await local.close()


async def test_local_conditional_create_does_not_replace_existing_object(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"new")
    output = tmp_path / "outputs" / "session" / "result.bin"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"existing")
    publisher = LocalFilePublisher(tmp_path / "outputs")

    with pytest.raises(FileExistsError):
        await publisher.publish_with_result(
            source,
            "result.bin",
            "session",
            options=TransferOptions(create_exclusive=True),
        )

    assert output.read_bytes() == b"existing"
    assert _part_files(output.parent) == []
    await publisher.close()


async def test_local_publisher_rejects_real_directory_swap_during_destination_traversal(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"
    session = output_root / "session"
    session.mkdir(parents=True)
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    publisher = LocalFilePublisher(output_root)
    original_open = publishers_module.os.open
    swapped = False

    def swap_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "session" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            session.rename(output_root / "original-session")
            replacement.rename(session)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(publishers_module.os, "open", swap_before_open)

    with pytest.raises(UnsafePathError, match="identity changed"):
        await publisher.publish(source, "result.bin", "session")

    assert swapped
    assert not (session / "result.bin").exists()
    await publisher.close()


async def test_local_publisher_cancellation_after_copy_prevents_commit(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    destination = tmp_path / "outputs" / "session" / "result.bin"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"previous")
    cancellation = asyncio.Event()
    original_copy = publishers_module._copy_local_descriptors

    async def copy_then_cancel(*args, **kwargs):
        result = await original_copy(*args, **kwargs)
        cancellation.set()
        return result

    monkeypatch.setattr(publishers_module, "_copy_local_descriptors", copy_then_cancel)
    publisher = LocalFilePublisher(tmp_path / "outputs")

    with pytest.raises(TransferCancelledError):
        await publisher.publish(
            source,
            "result.bin",
            "session",
            options=TransferOptions(cancellation_event=cancellation),
        )

    assert destination.read_bytes() == b"previous"
    assert _part_files(destination.parent) == []
    await publisher.close()


async def test_local_publisher_rejects_parent_moved_out_of_configured_root_during_copy(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    output_root = tmp_path / "outputs"
    session = output_root / "session"
    session.mkdir(parents=True)
    displaced_root = tmp_path / "outputs-displaced"
    publisher = LocalFilePublisher(output_root)
    original_copy = publishers_module._copy_local_descriptors

    async def copy_then_move_root(*args, **kwargs):
        result = await original_copy(*args, **kwargs)
        output_root.rename(displaced_root)
        (output_root / "session").mkdir(parents=True)
        return result

    monkeypatch.setattr(publishers_module, "_copy_local_descriptors", copy_then_move_root)

    with pytest.raises(UnsafePathError, match="root (ancestor )?was replaced|outside the configured root"):
        await publisher.publish(source, "result.bin", "session")

    assert not (output_root / "session" / "result.bin").exists()
    assert not (displaced_root / "session" / "result.bin").exists()
    assert _part_files(displaced_root / "session") == []
    await publisher.close()


async def test_local_publisher_rejects_unsupported_object_metadata_before_write(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"new")
    publisher = LocalFilePublisher(tmp_path / "outputs")

    with pytest.raises(UnsupportedOperationError, match="object metadata"):
        await publisher.publish_with_result(
            source,
            "result.bin",
            "session",
            options=TransferOptions(object_metadata={"agora_operation_id": "operation-1"}),
        )

    assert not (tmp_path / "outputs").exists()
    await publisher.close()


async def test_blob_publisher_rejects_size_and_checksum_before_remote_side_effect(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    blob_client = MagicMock()
    blob_client.upload_blob = AsyncMock()
    service_client = MagicMock()
    service_client.get_blob_client.return_value = blob_client
    publisher = BlobPublisher("https://account123.blob.core.windows.net", "container")
    publisher._client = service_client

    with pytest.raises(TransferLimitError):
        await publisher.publish(source, "result.bin", "session", options=TransferOptions(max_bytes=3))
    with pytest.raises(TransferChecksumError):
        await publisher.publish(
            source,
            "result.bin",
            "session",
            options=TransferOptions(expected_sha256="0" * 64),
        )

    blob_client.upload_blob.assert_not_awaited()


async def test_server_publisher_enforces_limits_cancellation_and_checksum_before_peer_request(tmp_path, monkeypatch):
    source = tmp_path / "object.pkl"
    source.write_bytes(b"serialized")
    publisher = ServerPublisher("peer", target_url="https://peer.example")
    publisher._user_token = "token"
    client_factory = MagicMock()
    monkeypatch.setattr("httpx.AsyncClient", client_factory)

    with pytest.raises(TransferLimitError):
        await publisher.publish(source, "value", "", options=TransferOptions(max_bytes=3))

    cancellation = asyncio.Event()
    cancellation.set()
    with pytest.raises(TransferCancelledError):
        await publisher.publish(
            source,
            "value",
            "",
            options=TransferOptions(cancellation_event=cancellation),
        )

    with pytest.raises(TransferChecksumError):
        await publisher.publish(
            source,
            "value",
            "",
            options=TransferOptions(expected_sha256="0" * 64),
        )

    client_factory.assert_not_called()


async def test_unsupported_streaming_capability_is_explicit(tmp_path):
    publisher = ServerPublisher("peer", target_url="https://peer.example")
    with pytest.raises(UnsupportedOperationError, match="bounded file publishing"):
        await publisher.publish_with_result(tmp_path / "unused", "value", "")

    class LegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b""

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            return 0

        def can_handle(self, qualified_name: str) -> bool:
            return True

    with pytest.raises(UnsupportedOperationError, match="bounded streaming"):
        await LegacyFetcher().fetch_to_file_result("custom://object", tmp_path / "object")


async def test_default_manager_rejects_arbitrary_remote_urls_without_disclosure(tmp_path):
    manager = DataLakeDataManager(credential=None)
    try:
        with pytest.raises(UnsupportedOperationError) as exc:
            await manager._fetch_asset_to_file(
                "https://example.com/file.csv?token=DO_NOT_DISCLOSE",
                tmp_path / "file.csv",
            )
        assert "DO_NOT_DISCLOSE" not in str(exc.value)
        assert exc.value.resource_id == "https://example.com/file.csv"
    finally:
        await manager.aclose()


async def test_manager_revalidates_cached_file_against_per_call_transfer_options(tmp_path):
    cached = tmp_path / "cached.bin"
    cached.write_bytes(b"content")
    manager = DataLakeDataManager(credential=None)
    manager._cache_index[("blob", "cached-id")] = cached
    try:
        with pytest.raises(TransferLimitError):
            await manager.get_cache_path(
                "<blob>cached-id</blob>",
                transfer_options=TransferOptions(max_bytes=1),
            )
        with pytest.raises(TransferLimitError):
            await manager.get_cache_path(
                "<blob>cached-id</blob>",
                transfer_options=TransferOptions(max_bytes=None, quota_bytes=1),
            )
        with pytest.raises(TransferChecksumError):
            await manager.get_cache_path(
                "<blob>cached-id</blob>",
                transfer_options=TransferOptions(expected_sha256="0" * 64),
            )
        cancellation = asyncio.Event()
        cancellation.set()
        with pytest.raises(TransferCancelledError):
            await manager.get_cache_path(
                "<blob>cached-id</blob>",
                transfer_options=TransferOptions(cancellation_event=cancellation),
            )

        result = await manager.get_cache_path(
            "<blob>cached-id</blob>",
            transfer_options=TransferOptions(expected_sha256=hashlib.sha256(b"content").hexdigest()),
        )
        assert result == cached
        assert cached.read_bytes() == b"content"
    finally:
        await manager.aclose()


async def test_manager_cache_hit_uses_defaults_and_skips_hash_without_checksum(tmp_path, monkeypatch):
    cached = tmp_path / "cached.bin"
    cached.write_bytes(b"content")
    manager = DataLakeDataManager(credential=None, transfer_options=TransferOptions(max_bytes=1))
    manager._cache_index[("blob", "cached-id")] = cached
    hash_file = AsyncMock(side_effect=AssertionError("cache hit must not hash without an expected checksum"))
    monkeypatch.setattr(manager_module, "hash_file", hash_file)
    try:
        with pytest.raises(TransferLimitError):
            await manager.get_cache_path("<blob>cached-id</blob>")
        hash_file.assert_not_awaited()

        manager._transfer_options = TransferOptions(max_bytes=100)
        result = await manager.get_cache_path("<blob>cached-id</blob>")
        assert result == cached
        hash_file.assert_not_awaited()
    finally:
        await manager.aclose()


async def test_manager_uses_detailed_builtin_fetcher_and_enforces_transfer_options(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    manager = DataLakeDataManager(
        credential=None,
        allowed_local_roots=[str(tmp_path)],
    )
    try:
        with pytest.raises(TransferLimitError):
            await manager._fetch_asset_to_file(
                str(source),
                tmp_path / "destination.bin",
                transfer_options=TransferOptions(max_bytes=1),
            )
    finally:
        await manager.aclose()


async def test_manager_cache_hit_rejects_symlinked_cache_entry(tmp_path):
    outside = tmp_path / "secret.bin"
    outside.write_bytes(b"secret")
    cached = tmp_path / "cached.bin"
    cached.symlink_to(outside)
    manager = DataLakeDataManager(credential=None)
    manager._cache_index[("blob", "cached-id")] = cached
    try:
        with pytest.raises(UnsafePathError, match="opened safely"):
            await manager.get_cache_path("<blob>cached-id</blob>")
    finally:
        await manager.aclose()


async def test_manager_legacy_fetcher_failure_preserves_existing_destination(tmp_path):
    class FailingLegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b""

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            Path(dest_path).write_bytes(b"partial")
            raise RuntimeError("failed")

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    manager = DataLakeDataManager(extra_fetchers=[FailingLegacyFetcher()])
    destination = tmp_path / "cached.bin"
    destination.write_bytes(b"committed")
    try:
        with pytest.raises(RuntimeError, match="failed"):
            await manager._fetch_asset_to_file("legacy://object", destination)
        assert destination.read_bytes() == b"committed"
        assert list(tmp_path.glob(".*.legacy-part")) == []
    finally:
        await manager.aclose()


async def test_manager_legacy_staging_collision_preserves_unowned_file(tmp_path, monkeypatch):
    class LegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b""

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            raise AssertionError("colliding staging path must not be handed to the provider")

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    monkeypatch.setattr(manager_module.secrets, "token_hex", lambda _size: "collision")
    manager = DataLakeDataManager(extra_fetchers=[LegacyFetcher()])
    destination = tmp_path / "cached.bin"
    colliding_stage: Path | None = None
    original_mkdtemp = manager_module.tempfile.mkdtemp

    def create_colliding_stage(*args, **kwargs):
        nonlocal colliding_stage
        directory = Path(original_mkdtemp(*args, **kwargs))
        colliding_stage = directory / "collision.legacy-part"
        colliding_stage.write_bytes(b"other process")
        return str(directory)

    monkeypatch.setattr(manager_module.tempfile, "mkdtemp", create_colliding_stage)
    try:
        with pytest.raises(FileExistsError):
            await manager._fetch_asset_to_file("legacy://object", destination)
        assert colliding_stage is not None
        assert colliding_stage.read_bytes() == b"other process"
        assert not destination.exists()
        colliding_stage.unlink()
        colliding_stage.parent.rmdir()
    finally:
        await manager.aclose()


async def test_manager_legacy_fetcher_stages_outside_symlinked_destination_parent(tmp_path):
    staged_path: Path | None = None

    class LegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b"content"

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            nonlocal staged_path
            staged_path = Path(dest_path)
            staged_path.write_bytes(b"content")
            return len(b"content")

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    outside = tmp_path / "outside"
    outside.mkdir()
    redirected_parent = tmp_path / "redirected"
    redirected_parent.symlink_to(outside, target_is_directory=True)
    manager = DataLakeDataManager(extra_fetchers=[LegacyFetcher()])
    try:
        with pytest.raises(UnsafePathError):
            await manager._fetch_asset_to_file("legacy://object", redirected_parent / "cached.bin")
        assert staged_path is not None
        assert staged_path.is_relative_to(manager._cache_dir)
        assert list(outside.iterdir()) == []
    finally:
        await manager.aclose()


async def test_manager_legacy_fetcher_enforces_transfer_options_before_commit(tmp_path):
    class LegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b"content"

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            Path(dest_path).write_bytes(b"content")
            return len(b"content")

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    manager = DataLakeDataManager(extra_fetchers=[LegacyFetcher()])
    existing = tmp_path / "existing.bin"
    existing.write_bytes(b"existing")
    try:
        with pytest.raises(TransferLimitError):
            await manager._fetch_asset_to_file(
                "legacy://oversized",
                existing,
                transfer_options=TransferOptions(max_bytes=1),
            )
        assert existing.read_bytes() == b"existing"

        with pytest.raises(TransferChecksumError):
            await manager._fetch_asset_to_file(
                "legacy://checksum",
                existing,
                transfer_options=TransferOptions(expected_sha256="0" * 64),
            )
        assert existing.read_bytes() == b"existing"

        with pytest.raises(FileExistsError):
            await manager._fetch_asset_to_file(
                "legacy://exclusive",
                existing,
                transfer_options=TransferOptions(create_exclusive=True),
            )
        assert existing.read_bytes() == b"existing"

        cancellation = asyncio.Event()
        cancellation.set()
        with pytest.raises(TransferCancelledError):
            await manager._fetch_asset_to_file(
                "legacy://cancelled",
                tmp_path / "cancelled.bin",
                transfer_options=TransferOptions(cancellation_event=cancellation),
            )
        assert not (tmp_path / "cancelled.bin").exists()
        assert list(tmp_path.glob(".*.legacy-part")) == []
    finally:
        await manager.aclose()


async def test_manager_legacy_fetcher_rejects_staging_symlink_swap_before_commit(tmp_path, monkeypatch):
    staged_path: Path | None = None

    class LegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b"content"

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            nonlocal staged_path
            staged_path = Path(dest_path)
            staged_path.write_bytes(b"content")
            return len(b"content")

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"external")
    displaced_stage = tmp_path / "displaced-stage.bin"
    destination = tmp_path / "cached.bin"
    original_check_transfer_size = manager_module.check_transfer_size
    swapped = False

    def swap_after_validation(size, options, **kwargs):
        nonlocal swapped
        original_check_transfer_size(size, options, **kwargs)
        if not swapped:
            assert staged_path is not None
            staged_path.rename(displaced_stage)
            staged_path.symlink_to(outside)
            swapped = True

    monkeypatch.setattr(manager_module, "check_transfer_size", swap_after_validation)
    manager = DataLakeDataManager(extra_fetchers=[LegacyFetcher()])
    try:
        with pytest.raises(UnsafePathError, match="identity changed before commit"):
            await manager._fetch_asset_to_file("legacy://swapped", destination)
        assert swapped
        assert not destination.exists()
        assert outside.read_bytes() == b"external"
        assert displaced_stage.read_bytes() == b"content"
        assert staged_path is not None
        assert staged_path.is_symlink()
        assert staged_path.resolve() == outside
        staged_path.unlink()
        staged_path.parent.rmdir()
    finally:
        await manager.aclose()


async def test_manager_legacy_fetcher_timeout_drains_before_temp_cleanup(tmp_path):
    provider_started = asyncio.Event()
    provider_drained = asyncio.Event()
    temp_existed_while_draining = False

    class BlockingLegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b""

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            nonlocal temp_existed_while_draining
            Path(dest_path).write_bytes(b"partial")
            provider_started.set()
            try:
                await asyncio.Future()
            finally:
                temp_existed_while_draining = Path(dest_path).exists()
                provider_drained.set()

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    manager = DataLakeDataManager(extra_fetchers=[BlockingLegacyFetcher()])
    destination = tmp_path / "destination.bin"
    try:
        with pytest.raises(TransferTimeoutError):
            await manager._fetch_asset_to_file(
                "legacy://blocked",
                destination,
                transfer_options=TransferOptions(timeout_seconds=0.01),
            )
        assert provider_started.is_set()
        assert provider_drained.is_set()
        assert temp_existed_while_draining
        assert not destination.exists()
        assert list(tmp_path.glob(".*.legacy-part")) == []
    finally:
        await manager.aclose()


async def test_manager_legacy_fetcher_cancellation_drains_before_temp_cleanup(tmp_path):
    provider_started = asyncio.Event()
    provider_drained = asyncio.Event()
    temp_existed_while_draining = False
    cancellation = asyncio.Event()

    class BlockingLegacyFetcher(AssetFetcher):
        async def fetch(self, qualified_name: str):
            return b""

        async def fetch_to_file(self, qualified_name: str, dest_path, **kwargs):
            nonlocal temp_existed_while_draining
            Path(dest_path).write_bytes(b"partial")
            provider_started.set()
            try:
                await asyncio.Future()
            finally:
                temp_existed_while_draining = Path(dest_path).exists()
                provider_drained.set()

        def can_handle(self, qualified_name: str) -> bool:
            return qualified_name.startswith("legacy://")

    manager = DataLakeDataManager(extra_fetchers=[BlockingLegacyFetcher()])
    destination = tmp_path / "destination.bin"
    transfer = asyncio.create_task(
        manager._fetch_asset_to_file(
            "legacy://blocked",
            destination,
            transfer_options=TransferOptions(cancellation_event=cancellation),
        )
    )
    try:
        await provider_started.wait()
        cancellation.set()
        with pytest.raises(TransferCancelledError):
            await asyncio.wait_for(transfer, timeout=1)
        assert provider_drained.is_set()
        assert temp_existed_while_draining
        assert not destination.exists()
        assert list(tmp_path.glob(".*.legacy-part")) == []
    finally:
        await manager.aclose()


async def test_diagnostic_hook_failures_never_change_transfer_semantics(tmp_path, caplog):
    def failing_hook(diagnostic):
        raise RuntimeError(f"hook failed at {diagnostic.state}")

    source = tmp_path / "source.bin"
    source.write_bytes(b"content")
    destination = tmp_path / "destination.bin"
    options = TransferOptions(diagnostic_hook=failing_hook)

    with caplog.at_level(logging.WARNING):
        result = await LocalFileFetcher([str(tmp_path)]).fetch_to_file_result(
            str(source),
            destination,
            options=options,
        )
    assert result.bytes_transferred == len(b"content")
    assert destination.read_bytes() == b"content"
    assert "Transfer diagnostic hook failed" in caplog.text

    with pytest.raises(TransferLimitError):
        await LocalFileFetcher([str(tmp_path)]).fetch_to_file_result(
            str(source),
            tmp_path / "failed.bin",
            options=TransferOptions(max_bytes=1, diagnostic_hook=failing_hook),
        )

    async def self_cancelling_hook(diagnostic):
        raise asyncio.CancelledError

    cancelled_hook_destination = tmp_path / "cancelled-hook.bin"
    await LocalFileFetcher([str(tmp_path)]).fetch_to_file_result(
        str(source),
        cancelled_hook_destination,
        options=TransferOptions(diagnostic_hook=self_cancelling_hook),
    )
    assert cancelled_hook_destination.read_bytes() == b"content"


async def test_publish_compat_supports_legacy_three_argument_publisher(tmp_path):
    class LegacyPublisher:
        async def publish(self, local_path: Path, name: str, session_id: str) -> str:
            return f"{local_path}:{name}:{session_id}"

    source = tmp_path / "source.bin"
    context = RequestContext(request_id="request-1")

    result = await publish_compat(
        LegacyPublisher(),
        local_path=source,
        name="value",
        session_id="session",
        context=context,
    )

    assert result == f"{source}:value:session"


async def test_publish_compat_caches_stable_type_capabilities(tmp_path, monkeypatch):
    class LegacyPublisher:
        async def publish(self, local_path: Path, name: str, session_id: str) -> str:
            return f"{local_path}:{name}:{session_id}"

    publisher = LegacyPublisher()
    source = tmp_path / "source.bin"
    original_signature = publishers_module.inspect.signature
    calls = 0

    def counting_signature(callable_object):
        nonlocal calls
        calls += 1
        return original_signature(callable_object)

    publishers_module._publish_capabilities.cache_clear()
    monkeypatch.setattr(publishers_module.inspect, "signature", counting_signature)

    for _ in range(2):
        await publish_compat(
            publisher,
            local_path=source,
            name="value",
            session_id="session",
        )

    assert calls == 1


async def test_publish_compat_rechecks_dynamic_instance_callable(tmp_path):
    class DynamicPublisher:
        modern = False

        @property
        def publish(self):
            if self.modern:

                async def modern(local_path, name, session_id, *, options=None, context=None):
                    return f"modern:{options is not None}:{context is not None}"

                return modern

            async def legacy(local_path, name, session_id):
                return f"legacy:{local_path}:{name}:{session_id}"

            return legacy

    publisher = DynamicPublisher()
    source = tmp_path / "source.bin"
    legacy = await publish_compat(publisher, local_path=source, name="value", session_id="session")
    publisher.modern = True
    modern = await publish_compat(
        publisher,
        local_path=source,
        name="value",
        session_id="session",
        options=TransferOptions(),
        context=RequestContext(),
    )

    assert legacy.startswith("legacy:")
    assert modern == "modern:True:True"


async def test_publish_compat_falls_back_to_legacy_when_signature_is_unavailable(tmp_path, monkeypatch):
    class LegacyPublisher:
        async def publish(self, local_path: Path, name: str, session_id: str) -> str:
            return f"{local_path}:{name}:{session_id}"

    publisher = LegacyPublisher()
    source = tmp_path / "source.bin"
    publishers_module._publish_capabilities.cache_clear()
    monkeypatch.setattr(
        publishers_module.inspect,
        "signature",
        MagicMock(side_effect=ValueError("signature unavailable")),
    )

    result = await publish_compat(
        publisher,
        local_path=source,
        name="value",
        session_id="session",
        options=TransferOptions(),
        context=RequestContext(),
    )

    assert result == f"{source}:value:session"
