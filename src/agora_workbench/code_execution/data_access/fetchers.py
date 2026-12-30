"""
Asset fetchers for different storage types.

Each fetcher handles data retrieval for a specific storage backend
(Blob, SQL, Delta Lake, etc.).

Authentication:
    Fetchers accept an ``AsyncTokenCredential`` (from ``azure.core``) which
    provides tokens for downstream Azure resources. In production this is
    typically backed by managed identity.
"""

import logging
import os
import re
import stat
import asyncio
import ipaddress
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any, TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from agora_workbench.data_lake.errors import (
    InvalidRequestError,
    PermissionDeniedError,
    TransferTimeoutError,
    UnsupportedOperationError,
)
from agora_workbench.data_lake.identity import (
    AzureBlobScope,
    is_reserved_provider_path,
    parse_azure_uri,
    sanitize_uri_for_display,
    validate_azure_object_path,
    validate_managed_revision_path,
)
from agora_workbench.data_lake.models import RequestContext
from agora_workbench.data_lake.transfer import (
    TransferDiagnostic,
    TransferOptions,
    TransferResult,
    _run_blocking_io,
    await_transfer,
    emit_transfer_diagnostic,
    stream_chunks_to_file,
)

if TYPE_CHECKING:
    from azure.core.credentials_async import AsyncTokenCredential
    from azure.storage.blob.aio import BlobServiceClient as AzureBlobServiceClient

BlobServiceClient: Any = None

LOGGER = logging.getLogger(__name__)
_LOCAL_READ_POLICIES: ContextVar[tuple[tuple["LocalFileFetcher", bool], ...]] = ContextVar(
    "agora_local_read_policies", default=()
)


class _RetainedDirectoryHandles:
    """Shared inode pins, initially owned by the snapshot's caller."""

    _directory_pins: dict[tuple[int, int], tuple[int, int]] = {}
    _pins_lock = Lock()

    def __init__(self):
        self._identities: list[tuple[int, int]] = []
        self._owners = 1
        self._lock = Lock()

    def _retain_directory(self, descriptor: int, identity: tuple[int, int]) -> None:
        with self._pins_lock:
            pin = self._directory_pins.get(identity)
            if pin is None:
                retained = os.dup(descriptor)
                try:
                    self._directory_pins[identity] = (retained, 1)
                except BaseException:
                    os.close(retained)
                    raise
            else:
                retained, owners = pin
                self._directory_pins[identity] = (retained, owners + 1)
        try:
            self._identities.append(identity)
        except BaseException:
            self._release_directory(identity)
            raise

    @classmethod
    def _release_directory(cls, identity: tuple[int, int]) -> None:
        with cls._pins_lock:
            descriptor, owners = cls._directory_pins[identity]
            if owners > 1:
                cls._directory_pins[identity] = (descriptor, owners - 1)
                return
            del cls._directory_pins[identity]
        with suppress(OSError):
            os.close(descriptor)

    def acquire(self) -> None:
        with self._lock:
            if not self._owners:
                raise PermissionError("Local source provenance is no longer retained.")
            self._owners += 1

    def require_retained(self) -> None:
        with self._lock:
            if not self._owners:
                raise PermissionError("Local source provenance is no longer retained.")

    def release(self) -> None:
        with self._lock:
            if not self._owners:
                return
            self._owners -= 1
            if self._owners:
                return
            identities, self._identities = self._identities, []
        for identity in identities:
            self._release_directory(identity)

    def __del__(self) -> None:
        for identity in getattr(self, "_identities", ()):
            with suppress(Exception):
                self._release_directory(identity)


@dataclass(frozen=True)
class _LocalReadSource:
    path: Path
    directories: frozenset[tuple[Path, int, int]]
    handles: _RetainedDirectoryHandles = field(compare=False, repr=False)


class _LocalReadProvenance:
    """One ownership share of possibly nested source snapshots."""

    def __init__(self):
        self._sources: set[_LocalReadSource] = set()

    def __iter__(self) -> Iterator[_LocalReadSource]:
        return iter(self._sources)

    def __bool__(self) -> bool:
        return bool(self._sources)

    def add(self, source: _LocalReadSource) -> None:
        if source not in self._sources:
            source.handles.acquire()
            try:
                self._sources.add(source)
            except BaseException:
                source.handles.release()
                raise

    def copy(self) -> "_LocalReadProvenance":
        copied = _LocalReadProvenance()
        try:
            for source in self:
                copied.add(source)
        except BaseException:
            copied.close()
            raise
        return copied

    def close(self) -> None:
        sources, self._sources = self._sources, set()
        for source in sources:
            source.handles.release()

    def __enter__(self) -> "_LocalReadProvenance":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()


class _LocalReadCapture:
    def __init__(self, primary_locator: str):
        self.primary_locator = primary_locator
        self.sources = _LocalReadProvenance()
        self.primary_opened = False
        self.active = True
        self._lock = Lock()

    def record(self, source: _LocalReadSource, qualified_name: str | None) -> None:
        with self._lock:
            if self.active:
                self.sources.add(source)
                if qualified_name == self.primary_locator:
                    self.primary_opened = True

    def take_sources(self) -> _LocalReadProvenance:
        with self._lock:
            self.active = False
            sources, self.sources = self.sources, _LocalReadProvenance()
            return sources

    def close(self) -> None:
        with self._lock:
            self.active = False
            self.sources.close()


_LOCAL_READ_CAPTURES: ContextVar[tuple[_LocalReadCapture, ...]] = ContextVar("agora_local_read_captures", default=())


@dataclass
class _CatalogRead:
    """Revocable access to one fetcher's resolved locator for one operation."""

    fetcher: object
    locator: str
    active: bool = True


_CATALOG_READ: ContextVar[_CatalogRead | None] = ContextVar("agora_catalog_read", default=None)

# Tunable via environment variables for deployment-specific optimization.
# Parallel streams for large blob downloads (default: 4).
_BLOB_MAX_CONCURRENCY = int(os.getenv("MCP_BLOB_MAX_CONCURRENCY", "4"))
# Chunk size per range request in bytes (default: 4 MiB). The SDK may retain
# one chunk per concurrent request, so this is also part of the documented
# streaming memory budget.
_BLOB_CHUNK_SIZE = int(os.getenv("MCP_BLOB_CHUNK_SIZE", str(4 * 1024 * 1024)))
# Files smaller than this are fetched in a single GET (default: 4 MiB).
_BLOB_MAX_SINGLE_GET = int(os.getenv("MCP_BLOB_MAX_SINGLE_GET", str(4 * 1024 * 1024)))


class AssetFetcher(ABC):
    """Base class for asset fetchers.

    ``fetch`` is a full-memory convenience. Use ``fetch_to_file`` (or
    ``fetch_to_file_result`` when diagnostics are needed) for bounded-memory
    transfer.
    """

    def __init__(self, credential: "AsyncTokenCredential | None" = None):
        """
        Initialize fetcher with an optional async token credential.

        Args:
            credential: An ``AsyncTokenCredential`` that provides tokens for
                       downstream Azure resources (e.g. ManagedIdentityCredential).
                       May be ``None`` for fetchers that don't require credentials
                       (e.g. local filesystem).
        """
        self.credential = credential

    @contextmanager
    def _catalog_read(self, qualified_name: str) -> Iterator[None]:
        authorization = _CatalogRead(self, qualified_name)
        token = _CATALOG_READ.set(authorization)
        try:
            yield
        finally:
            # Child tasks may retain a copied context after this operation returns.
            authorization.active = False
            _CATALOG_READ.reset(token)

    def _is_catalog_read(self, qualified_name: str) -> bool:
        authorization = _CATALOG_READ.get()
        return (
            authorization is not None
            and authorization.active
            and authorization.fetcher is self
            and authorization.locator == qualified_name
        )

    @abstractmethod
    async def fetch(self, qualified_name: str) -> Any:
        """
        Fetch asset data into memory.

        Args:
            qualified_name: DataLake asset qualified name

        Returns:
            Raw data (bytes, DataFrame, etc.)
        """
        pass

    @abstractmethod
    async def fetch_to_file(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> int:
        """
        Fetch asset data and stream directly to a file.

        Streams data to disk to avoid loading large assets into memory.

        Args:
            qualified_name: DataLake asset qualified name
            dest_path: Destination file path (Path object or string)

        Returns:
            Number of bytes written
        """
        pass

    async def fetch_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> TransferResult:
        """Return detailed transfer diagnostics when the fetcher supports them."""
        raise UnsupportedOperationError(
            f"{type(self).__name__} does not implement bounded streaming.",
            operation="download",
        )

    @abstractmethod
    def can_handle(self, qualified_name: str) -> bool:
        """
        Check if this fetcher can handle the given qualified name.

        Args:
            qualified_name: DataLake asset qualified name

        Returns:
            True if this fetcher supports the asset type
        """
        pass


class BlobFetcher(AssetFetcher):
    """
    Fetcher for Azure Blob Storage / ADLS Gen2 assets.

    Maintains a per-account client cache to amortize TCP/TLS handshake and
    token acquisition costs across multiple fetches.
    """

    # Azure Storage scope for token acquisition
    STORAGE_SCOPE = "https://storage.azure.com/.default"

    def __init__(
        self,
        credential: "AsyncTokenCredential | None" = None,
        *,
        allowed_locations: list[str | AzureBlobScope] | None = None,
        account_endpoints: Mapping[str, str] | None = None,
    ):
        super().__init__(credential=credential)
        # Cache of account_url -> BlobServiceClient for connection reuse
        self._clients: dict[str, "AzureBlobServiceClient"] = {}
        self._allowed_scopes = tuple(
            value if isinstance(value, AzureBlobScope) else AzureBlobScope.from_uri(value)
            for value in (allowed_locations or [])
        )
        self._account_endpoints = {
            account.lower(): self._validate_account_endpoint(account, endpoint)
            for account, endpoint in (account_endpoints or {}).items()
        }

    @staticmethod
    def _validate_account_endpoint(account: str, endpoint: str) -> str:
        """Validate an explicit caller-owned service endpoint for one account."""
        normalized_account = AzureBlobScope(account, "endpoint").account
        if account != normalized_account:
            raise ValueError("Blob endpoint account keys must be non-empty lowercase names.")
        parsed = urlsplit(endpoint)
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Blob service endpoints cannot contain credentials, query strings, or fragments.")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Blob service endpoints must use a valid port.") from exc
        if port == 0:
            raise ValueError("Blob service endpoint ports must be between 1 and 65535.")
        if parsed.scheme == "http":
            hostname = parsed.hostname
            try:
                loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback = hostname == "localhost"
            if not loopback:
                raise ValueError("Plain HTTP Blob service endpoints are limited to loopback emulators.")
        elif parsed.scheme != "https":
            raise ValueError("Blob service endpoints must use HTTPS or loopback HTTP.")
        if any(segment in {".", ".."} for segment in unquote(parsed.path).split("/")):
            raise ValueError("Blob service endpoint paths cannot contain dot segments.")
        return endpoint.rstrip("/")

    def _account_url(self, account: str) -> str:
        return self._account_endpoints.get(account, f"https://{account}.blob.core.windows.net")

    def _get_client(self, account_url: str) -> "AzureBlobServiceClient":
        """Get or create a long-lived BlobServiceClient for the given account."""
        if account_url not in self._clients:
            client_class = BlobServiceClient
            if client_class is None:
                try:
                    from azure.storage.blob.aio import BlobServiceClient as client_class
                except ImportError as exc:
                    raise RuntimeError("Azure Blob fetching requires the 'agora-workbench[azure]' extra.") from exc
            self._clients[account_url] = client_class(
                account_url=account_url,
                credential=self.credential,
                max_single_get_size=_BLOB_MAX_SINGLE_GET,
                max_chunk_get_size=_BLOB_CHUNK_SIZE,
            )
        return self._clients[account_url]

    async def close(self) -> None:
        """Close all cached blob service clients."""
        for client in self._clients.values():
            await client.close()
        self._clients.clear()

    def can_handle(self, qualified_name: str) -> bool:
        """Check if this is a blob storage URL."""
        if qualified_name.startswith("abfss://"):
            return True

        if qualified_name.startswith("az://"):
            # az://account/container/blob — the scheme emitted by the catalog
            # indexer. Structural validation happens in _parse_blob_url.
            return True

        if qualified_name.startswith("https://"):
            # Properly parse URL and check hostname to avoid substring injection
            try:
                parsed = urlsplit(qualified_name)
                hostname = parsed.netloc.lower()
                return hostname.endswith(".blob.core.windows.net") or hostname.endswith(".dfs.core.windows.net")
            except Exception:
                return False

        return False

    async def fetch(self, qualified_name: str) -> bytes:
        """
        Fetch data from Azure Blob Storage.

        Supports:
        - abfss://container@storage.dfs.core.windows.net/path/to/file
        - az://account/container/path/to/file
        - https://storage.blob.core.windows.net/container/path/to/file

        Args:
            qualified_name: Blob URL

        Returns:
            Raw bytes of the file

        Raises:
            azure.core.exceptions.ClientAuthenticationError: If access is denied
        """
        # Parse the URL first to sanitize for logging (removes query params like SAS tokens)
        storage_account, container, blob_path = self._parse_blob_url(qualified_name)
        self._require_allowed(
            storage_account, container, blob_path, allow_reserved=self._is_catalog_read(qualified_name)
        )
        sanitized_url = f"{storage_account}/{container}/{blob_path}"
        LOGGER.info(f"Fetching blob asset: {sanitized_url}")

        # Get or create authenticated client (connection reuse)
        account_url = self._account_url(storage_account)
        client = self._get_client(account_url)
        blob_client = client.get_blob_client(container=container, blob=blob_path)

        # Download blob data with parallel range requests
        stream = await blob_client.download_blob(max_concurrency=_BLOB_MAX_CONCURRENCY)
        data = await stream.readall()

        LOGGER.info(f"Successfully fetched {len(data)} bytes from {sanitized_url}")
        return data

    async def fetch_to_file(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> int:
        """
        Fetch blob data and stream directly to a file.

        Streams data in chunks to avoid loading large files into memory.
        Uses parallel range requests for improved throughput on large blobs.

        Args:
            qualified_name: Blob URL
            dest_path: Destination file path

        Returns:
            Number of bytes written

        Raises:
            azure.core.exceptions.ClientAuthenticationError: If access is denied
        """
        result = await self.fetch_to_file_result(
            qualified_name,
            dest_path,
            options=options,
            context=context,
        )
        return result.bytes_transferred

    async def fetch_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> TransferResult:
        """Download one Blob object with bounded memory and atomic local commit."""
        return await self._fetch_to_file_result(
            qualified_name,
            dest_path,
            options=options,
            context=context,
            allow_reserved=self._is_catalog_read(qualified_name),
        )

    async def _fetch_catalog_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> TransferResult:
        """Download a locator returned by an authorized catalog resolver."""
        with self._catalog_read(qualified_name):
            return await self.fetch_to_file_result(qualified_name, dest_path, options=options, context=context)

    async def _fetch_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None,
        context: RequestContext | None,
        allow_reserved: bool,
    ) -> TransferResult:
        options = options or TransferOptions()
        context = context or RequestContext()
        storage_account, container, blob_path = self._parse_blob_url(qualified_name)
        self._require_allowed(
            storage_account,
            container,
            blob_path,
            allow_reserved=allow_reserved,
        )
        sanitized_url = sanitize_uri_for_display(qualified_name)
        LOGGER.info("Streaming blob asset to file: %s", sanitized_url)
        inner_options = TransferOptions(
            max_bytes=options.max_bytes,
            quota_bytes=options.quota_bytes,
            timeout_seconds=None,
            chunk_size=options.chunk_size,
            expected_sha256=options.expected_sha256,
            cancellation_event=options.cancellation_event,
            create_exclusive=options.create_exclusive,
        )
        await emit_transfer_diagnostic(
            options,
            TransferDiagnostic("download", "started", context, sanitized_url),
        )

        async def download() -> TransferResult:
            account_url = self._account_url(storage_account)
            client = self._get_client(account_url)
            blob_client = client.get_blob_client(container=container, blob=blob_path)
            stream = await await_transfer(
                blob_client.download_blob(max_concurrency=_BLOB_MAX_CONCURRENCY),
                inner_options,
                operation="download",
                resource=sanitized_url,
            )
            return await stream_chunks_to_file(
                stream.chunks(),
                dest_path,
                options=inner_options,
                context=context,
                operation="download",
                resource=sanitized_url,
            )

        try:
            if options.timeout_seconds is None:
                result = await download()
            else:
                async with asyncio.timeout(options.timeout_seconds):
                    result = await download()
        except TimeoutError as exc:
            message = (
                "Provider transfer timed out."
                if options.timeout_seconds is None
                else f"Transfer exceeded the configured {options.timeout_seconds:g}-second timeout."
            )
            error = TransferTimeoutError(
                message,
                resource_id=sanitized_url,
                operation="download",
            )
            await emit_transfer_diagnostic(
                options,
                TransferDiagnostic("download", "failed", context, sanitized_url, error_type=type(error).__name__),
            )
            raise error from exc
        except BaseException as exc:
            await emit_transfer_diagnostic(
                options,
                TransferDiagnostic("download", "failed", context, sanitized_url, error_type=type(exc).__name__),
            )
            raise
        await emit_transfer_diagnostic(
            options,
            TransferDiagnostic(
                "download",
                "completed",
                context,
                sanitized_url,
                result.bytes_transferred,
                result.checksum_sha256,
            ),
        )
        LOGGER.info("Successfully streamed %d bytes from %s", result.bytes_transferred, sanitized_url)
        return result

    def _require_allowed(
        self,
        account: str,
        container: str,
        blob_path: str,
        *,
        allow_reserved: bool = False,
    ) -> None:
        validated_path = validate_azure_object_path(blob_path, allow_reserved=allow_reserved)
        if allow_reserved and is_reserved_provider_path(validated_path):
            validate_managed_revision_path(validated_path)
        if self._allowed_scopes and not any(
            scope.contains(account, container, blob_path) for scope in self._allowed_scopes
        ):
            raise PermissionDeniedError(
                "Azure Blob object is outside the fetcher's configured account/container/prefix.",
                operation="download",
            )

    def _parse_blob_url(self, url: str) -> tuple[str, str, str]:
        """Parse and decode one supported Azure Blob locator."""
        scheme = urlsplit(url).scheme.lower()
        if scheme not in {"az", "abfss", "https"}:
            raise ValueError(f"Unsupported blob URL format: {sanitize_uri_for_display(url)}")
        try:
            account, container, blob_path = parse_azure_uri(url)
        except InvalidRequestError as exc:
            raise ValueError(
                f"{exc}. Expected az://account/container/path, "
                "abfss://container@account.dfs.core.windows.net/path, or Azure Blob/DFS HTTPS."
            ) from exc
        if scheme == "az" and not blob_path:
            raise ValueError("Malformed az URL. Expected az://account/container/path.")
        return account, container, blob_path


class LocalFileFetcher(AssetFetcher):
    """
    Fetcher for local filesystem paths.

    Handles absolute paths, relative paths, and ``file://`` URIs.
    No credentials are required.

    Security:
        An ``allowed_roots`` list restricts which directories the fetcher
        may read from.  Every resolved path is checked against these roots
        before opening a file. If *allowed_roots* is empty, local file
        access is disabled.
    """

    def __init__(self, allowed_roots: list[str] | None = None):
        """
        Initialize the local file fetcher.

        Args:
            allowed_roots: Optional list of directory paths that the fetcher
                is allowed to read from.  Paths are resolved to absolute form.
                If ``None`` or empty, local file access is disabled.
        """
        super().__init__(credential=None)
        self._closed = False
        self._allowed_roots: list[Path] = [Path(r).resolve() for r in (allowed_roots or [])]
        self._allowed_root_fds: list[int] = []
        self._allowed_root_identities: list[tuple[int, int]] = []
        if os.name == "posix":
            try:
                for root in self._allowed_roots:
                    descriptor = os.open(
                        root,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                    )
                    stat_result = os.fstat(descriptor)
                    self._allowed_root_fds.append(descriptor)
                    self._allowed_root_identities.append((stat_result.st_dev, stat_result.st_ino))
            except BaseException:
                for descriptor in self._allowed_root_fds:
                    os.close(descriptor)
                self._allowed_root_fds.clear()
                self._allowed_root_identities.clear()
                raise

    async def close(self) -> None:
        """Close retained trusted allowed-root descriptors."""
        self._close_root_descriptors()

    def _close_root_descriptors(self) -> None:
        """Idempotently release retained allowed-root descriptors."""
        self._closed = True
        descriptors = tuple(getattr(self, "_allowed_root_fds", ()))
        self._allowed_root_fds = []
        self._allowed_root_identities = []
        for descriptor in descriptors:
            with suppress(OSError):
                os.close(descriptor)

    def __del__(self) -> None:
        """Defensively release retained descriptors when explicit cleanup is missed."""
        with suppress(Exception):
            self._close_root_descriptors()

    def can_handle(self, qualified_name: str) -> bool:
        """Check if this is a local filesystem path."""
        return self.is_local_reference(qualified_name)

    @staticmethod
    def is_local_reference(qualified_name: str) -> bool:
        """Treat filenames as local unless they carry an explicit scheme:// prefix."""
        return qualified_name.startswith("file://") or re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", qualified_name) is None

    @contextmanager
    def _read_policy(self, *, allow_reserved: bool) -> Iterator[None]:
        """Apply these retained roots to nested local opens in the current task."""
        token = _LOCAL_READ_POLICIES.set((*_LOCAL_READ_POLICIES.get(), (self, allow_reserved)))
        try:
            yield
        finally:
            _LOCAL_READ_POLICIES.reset(token)

    @staticmethod
    @contextmanager
    def _capture_read_provenance(primary_locator: str) -> Iterator[_LocalReadCapture]:
        capture = _LocalReadCapture(primary_locator)
        token = _LOCAL_READ_CAPTURES.set((*_LOCAL_READ_CAPTURES.get(), capture))
        try:
            yield capture
        finally:
            capture.close()
            _LOCAL_READ_CAPTURES.reset(token)

    @staticmethod
    def _record_read_provenance(source: _LocalReadSource, *, qualified_name: str | None = None) -> None:
        for capture in _LOCAL_READ_CAPTURES.get():
            capture.record(source, qualified_name)

    @staticmethod
    def _snapshot_read_source(path: Path, *, parent_fd: int | None = None) -> _LocalReadSource:
        """Retain directory ancestry; the caller must release the initial handle ownership."""
        handles = _RetainedDirectoryHandles()
        if os.name != "posix":
            return _LocalReadSource(path, frozenset(), handles)
        flags = (
            getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        directory = path.parent
        if parent_fd is None:
            for directory in path.parents:
                try:
                    current = os.open(directory, flags)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                break
            else:
                return _LocalReadSource(path, frozenset(), handles)
        else:
            current = os.dup(parent_fd)
        identities = set()
        try:
            while True:
                directory_stat = os.fstat(current)
                identities.add((directory, directory_stat.st_dev, directory_stat.st_ino))
                handles._retain_directory(current, (directory_stat.st_dev, directory_stat.st_ino))
                if directory == directory.parent:
                    break
                # Preserve this open's ancestry, not a pooled pin's mount-specific context.
                next_fd = os.open("..", flags, dir_fd=current)
                os.close(current)
                current = next_fd
                directory = directory.parent
            return _LocalReadSource(path, frozenset(identities), handles)
        except BaseException:
            handles.release()
            raise
        finally:
            os.close(current)

    async def fetch(self, qualified_name: str) -> bytes:
        """
        Read a local file into memory.

        Args:
            qualified_name: Local file path or ``file://`` URI.

        Returns:
            Raw bytes of the file.

        Raises:
            FileNotFoundError: If the file does not exist.
            PermissionError: If the resolved path is outside *allowed_roots*.
        """
        path, descriptor = (
            self._open_checked(qualified_name, allow_reserved=True)
            if self._is_catalog_read(qualified_name)
            else self._open_checked(qualified_name)
        )
        LOGGER.info(f"Reading local file: {path}")
        with os.fdopen(descriptor, "rb", closefd=True) as input_file:
            data = input_file.read()
        LOGGER.info(f"Read {len(data)} bytes from {path}")
        return data

    async def fetch_to_file(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> int:
        """
        Copy a local file to *dest_path*.

        Args:
            qualified_name: Local file path or ``file://`` URI.
            dest_path: Destination file path.

        Returns:
            Number of bytes written.

        Raises:
            FileNotFoundError: If the source file does not exist.
            PermissionError: If the resolved path is outside *allowed_roots*.
        """
        result = await self.fetch_to_file_result(
            qualified_name,
            dest_path,
            options=options,
            context=context,
        )
        return result.bytes_transferred

    async def fetch_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> TransferResult:
        """Copy a local file through a descriptor that cannot follow symlinks."""
        return await self._fetch_to_file_result(
            qualified_name,
            dest_path,
            options=options,
            context=context,
            allow_reserved=self._is_catalog_read(qualified_name),
        )

    async def _fetch_catalog_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None = None,
        context: RequestContext | None = None,
    ) -> TransferResult:
        """Copy a provider-owned locator returned by an authorized catalog."""
        with self._catalog_read(qualified_name):
            return await self.fetch_to_file_result(qualified_name, dest_path, options=options, context=context)

    async def _fetch_to_file_result(
        self,
        qualified_name: str,
        dest_path: Any,
        *,
        options: TransferOptions | None,
        context: RequestContext | None,
        allow_reserved: bool,
    ) -> TransferResult:
        options = options or TransferOptions()
        context = context or RequestContext()
        source, descriptor = (
            self._open_checked(qualified_name, allow_reserved=True)
            if allow_reserved
            else self._open_checked(qualified_name)
        )
        LOGGER.info("Streaming local file to cache: %s", source)

        async def chunks():
            input_descriptor = os.dup(descriptor)
            try:
                while True:
                    chunk = await _run_blocking_io(
                        lambda: os.read(input_descriptor, options.chunk_size),
                        options=options,
                        operation="download",
                        resource=str(source),
                    )
                    if not chunk:
                        break
                    yield chunk
            finally:
                await _run_blocking_io(lambda: os.close(input_descriptor))

        try:
            return await stream_chunks_to_file(
                chunks(),
                dest_path,
                options=options,
                context=context,
                operation="download",
                resource=str(source),
            )
        finally:
            os.close(descriptor)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_and_check(self, qualified_name: str) -> Path:
        """Resolve an ordinary caller-supplied local path."""
        return self._resolve_and_check_with_policy(qualified_name, allow_reserved=False)

    def _resolve_catalog_path_and_check(self, qualified_name: str) -> Path:
        """Resolve a provider-owned path returned by an authorized catalog."""
        return self._resolve_and_check_with_policy(qualified_name, allow_reserved=True)

    def _resolve_and_check_with_policy(self, qualified_name: str, *, allow_reserved: bool) -> Path:
        """Resolve the path and validate against allowed roots."""
        path = self._validate_reference(qualified_name, allow_reserved=allow_reserved)
        if not path.exists():
            raise FileNotFoundError(f"Local file not found: {path}")
        return path

    def validate_reference(self, qualified_name: str) -> Path:
        """Authorize a local reference even when its contents are already cached."""
        path = self._validate_reference(qualified_name, allow_reserved=False)
        self._validate_read_policy_references(qualified_name)
        return path

    @staticmethod
    def _validate_read_policy_references(qualified_name: str) -> None:
        """Check inherited restrictions without requiring the source to exist."""
        for fetcher, allow_reserved in _LOCAL_READ_POLICIES.get():
            fetcher._validate_reference(qualified_name, allow_reserved=allow_reserved)

    @staticmethod
    def _validate_read_policy_provenance(source: _LocalReadSource) -> None:
        for fetcher, allow_reserved in _LOCAL_READ_POLICIES.get():
            fetcher._validate_source_provenance(source, allow_reserved=allow_reserved)

    def _validate_source_provenance(self, source: _LocalReadSource, *, allow_reserved: bool) -> None:
        source.handles.require_retained()
        self._validate_resolved_path(source.path, allow_reserved=allow_reserved)
        if os.name == "posix":
            root_index = next(
                index for index, root in enumerate(self._allowed_roots) if self._is_within(source.path, root)
            )
            root = self._allowed_roots[root_index]
            device, inode = self._allowed_root_identities[root_index]
            if (root, device, inode) not in source.directories:
                raise PermissionError("Local source provenance does not match the retained allowed root.")

    def _validate_reference(self, qualified_name: str, *, allow_reserved: bool) -> Path:
        if self._closed:
            raise PermissionError("Local file fetcher is closed; retained-root authorization is unavailable.")
        if not self.is_local_reference(qualified_name):
            raise InvalidRequestError(
                "Local asset references must be filesystem paths or file:// URIs.",
                operation="download",
            )
        if not self._allowed_roots:
            raise PermissionError("Local file access is disabled; configure allowed_roots explicitly.")
        path = self._parse_local_path(qualified_name).resolve()
        return self._validate_resolved_path(path, allow_reserved=allow_reserved)

    def _validate_resolved_path(self, path: Path, *, allow_reserved: bool) -> Path:
        """Authorize a canonical source snapshot without resolving it again."""
        if self._closed:
            raise PermissionError("Local file fetcher is closed; retained-root authorization is unavailable.")
        if not self._allowed_roots:
            raise PermissionError("Local file access is disabled; configure allowed_roots explicitly.")
        if not any(self._is_within(path, root) for root in self._allowed_roots):
            raise PermissionError("Local asset path is outside allowed roots.")
        reserved_path = next(
            (
                "/".join(path.parts[index:])
                for index in range(len(path.parts))
                if is_reserved_provider_path("/".join(path.parts[index:]))
            ),
            None,
        )
        if reserved_path is not None:
            if not allow_reserved:
                raise PermissionError("Local asset path is reserved for provider metadata.")
            validate_managed_revision_path(reserved_path)

        return path

    def _open_checked(self, qualified_name: str, *, allow_reserved: bool = False) -> tuple[Path, int]:
        """Open a contained regular file without following path-component symlinks."""
        if self._closed:
            raise PermissionError("Local file fetcher is closed; retained-root authorization is unavailable.")
        if self._allowed_roots and os.name != "posix":
            raise UnsupportedOperationError(
                "Secure allowed-root local fetching requires POSIX descriptor-relative path operations.",
                operation="download",
            )
        path = (
            self._resolve_catalog_path_and_check(qualified_name)
            if allow_reserved
            else self._resolve_and_check(qualified_name)
        )
        if not self._allowed_roots:
            raise PermissionError("Local file access is disabled; configure allowed_roots explicitly.")
        else:
            root_index = next(index for index, root in enumerate(self._allowed_roots) if self._is_within(path, root))
            root = self._allowed_roots[root_index]
            relative = path.relative_to(root)
            if not relative.parts:
                raise PermissionError("Local asset must be a regular file.")
            current = os.dup(self._allowed_root_fds[root_index])
            stat_result = os.fstat(current)
            if (stat_result.st_dev, stat_result.st_ino) != self._allowed_root_identities[root_index]:
                os.close(current)
                raise PermissionError("Configured allowed root identity changed.")
            try:
                for part in relative.parts[:-1]:
                    entry_stat = os.stat(part, dir_fd=current, follow_symlinks=False)
                    if not stat.S_ISDIR(entry_stat.st_mode):
                        raise PermissionError("Local asset path component must be a directory.")
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=current,
                    )
                    try:
                        opened_stat = os.fstat(next_fd)
                        if (opened_stat.st_dev, opened_stat.st_ino) != (entry_stat.st_dev, entry_stat.st_ino):
                            raise PermissionError("Local asset directory identity changed during traversal.")
                    except BaseException:
                        os.close(next_fd)
                        raise
                    os.close(current)
                    current = next_fd
                entry_stat = os.stat(relative.parts[-1], dir_fd=current, follow_symlinks=False)
                descriptor = os.open(
                    relative.parts[-1],
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=current,
                )
                try:
                    opened_stat = os.fstat(descriptor)
                    if (opened_stat.st_dev, opened_stat.st_ino) != (entry_stat.st_dev, entry_stat.st_ino):
                        raise PermissionError("Local asset identity changed during traversal.")
                    source = self._snapshot_read_source(path, parent_fd=current)
                except BaseException:
                    os.close(descriptor)
                    raise
            finally:
                os.close(current)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise PermissionError("Local asset must be a regular file.")
            self._check_read_policies(path, descriptor)
            self._record_read_provenance(source, qualified_name=qualified_name)
        except BaseException:
            os.close(descriptor)
            raise
        finally:
            source.handles.release()
        return path, descriptor

    def _check_read_policies(self, path: Path, descriptor: int) -> None:
        policies = _LOCAL_READ_POLICIES.get()
        if not policies:
            return
        # Each retained-root check opens independently; don't recursively apply the stack.
        token = _LOCAL_READ_POLICIES.set(())
        capture_token = _LOCAL_READ_CAPTURES.set(())
        try:
            source_stat = os.fstat(descriptor)
            for fetcher, allow_reserved in policies:
                if fetcher is self:
                    continue
                _, authorized_descriptor = fetcher._open_checked(str(path), allow_reserved=allow_reserved)
                try:
                    authorized_stat = os.fstat(authorized_descriptor)
                finally:
                    os.close(authorized_descriptor)
                if (source_stat.st_dev, source_stat.st_ino) != (authorized_stat.st_dev, authorized_stat.st_ino):
                    raise PermissionError("Local asset source does not match the authorized root descriptor.")
        finally:
            _LOCAL_READ_CAPTURES.reset(capture_token)
            _LOCAL_READ_POLICIES.reset(token)

    @staticmethod
    def _parse_local_path(qualified_name: str) -> Path:
        if not LocalFileFetcher.is_local_reference(qualified_name):
            raise InvalidRequestError(
                "Local asset references must be filesystem paths or file:// URIs.",
                operation="download",
            )
        if "\x00" in qualified_name:
            raise ValueError("Local file path contains a NUL byte.")
        if not qualified_name.startswith("file://"):
            return Path(qualified_name)
        parsed = urlsplit(qualified_name)
        if parsed.query or parsed.fragment:
            raise ValueError("Local file URI must not contain a query or fragment.")
        if parsed.netloc not in {"", "localhost"}:
            raise ValueError("Local file URI authority must be empty or localhost.")
        decoded = unquote(parsed.path)
        if "\x00" in decoded:
            raise ValueError("Local file URI contains a NUL byte.")
        return Path(decoded)

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        """Check if *path* is under *root* (both must be resolved)."""
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False
