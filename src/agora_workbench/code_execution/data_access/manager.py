"""
DataLakeDataManager for fetching and caching data assets.

This module provides the core manager that handles fetching assets from
DataLake-cataloged sources and caching them to disk for tool access.
"""

import asyncio
import hashlib
import inspect
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from collections.abc import Callable, Coroutine, Sequence
from contextlib import ExitStack, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO, TYPE_CHECKING
from urllib.parse import urlparse

from agora_workbench.data_lake import ResourceOwnership
from agora_workbench.data_lake.errors import (
    ArtifactNotFoundError,
    BackendUnavailableError,
    PermissionDeniedError,
    TransferTimeoutError,
    UnsupportedOperationError,
    UnsafePathError,
)
from agora_workbench.data_lake.identity import sanitize_uri_for_display
from agora_workbench.data_lake.models import RequestContext
from agora_workbench.data_lake.transfer import (
    TransferOptions,
    _run_blocking_io,
    await_transfer,
    check_transfer_cancelled,
    check_transfer_size,
    hash_file,
    safe_artifact_reference,
    stream_chunks_to_file,
)

from .. import agent_guidance
from ..types import AssetId
from .artifact_resolvers import ArtifactResolver, SearchIndexArtifactResolver
from .credentials import create_storage_credential
from .fetchers import AssetFetcher, BlobFetcher, LocalFileFetcher, _LocalReadProvenance

LOGGER = logging.getLogger(__name__)
_CATALOG_INTEGRATION_MANAGER_TOKEN = object()


def _catalog_integration_data_manager(**kwargs: Any) -> "DataLakeDataManager":
    """Build the integration-owned manager allowed to read managed revisions."""
    return DataLakeDataManager(_catalog_integration_token=_CATALOG_INTEGRATION_MANAGER_TOKEN, **kwargs)


if TYPE_CHECKING:
    from azure.core.credentials_async import AsyncTokenCredential


def _open_cached_file_no_follow(path: Path) -> BinaryIO:
    """Open one cached regular file without following symlinks where supported."""
    absolute_path = Path(os.path.abspath(os.fspath(path)))
    expected_identity: tuple[int, int] | None = None
    try:
        if os.name == "posix":
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            parent_fd = os.open(os.path.sep, flags)
            try:
                for part in absolute_path.parts[1:-1]:
                    entry_stat = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISDIR(entry_stat.st_mode):
                        raise UnsafePathError("Cached asset path component is not a directory.", operation="download")
                    next_fd = os.open(part, flags, dir_fd=parent_fd)
                    try:
                        opened_stat = os.fstat(next_fd)
                        if (opened_stat.st_dev, opened_stat.st_ino) != (entry_stat.st_dev, entry_stat.st_ino):
                            raise UnsafePathError(
                                "Cached asset path identity changed during open.", operation="download"
                            )
                    except BaseException:
                        os.close(next_fd)
                        raise
                    os.close(parent_fd)
                    parent_fd = next_fd

                def secure_opener(name: str, open_flags: int) -> int:
                    return os.open(
                        name,
                        open_flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                        dir_fd=parent_fd,
                    )

                cache_file = open(absolute_path.name, "rb", buffering=0, opener=secure_opener)
            finally:
                os.close(parent_fd)
        else:
            resolved_path = absolute_path.resolve(strict=True)
            if resolved_path != absolute_path:
                raise UnsafePathError("Cached asset path cannot contain symlinks.", operation="download")
            expected_stat = resolved_path.stat()
            expected_identity = (expected_stat.st_dev, expected_stat.st_ino)
            cache_file = resolved_path.open("rb", buffering=0)
        try:
            opened_stat = os.fstat(cache_file.fileno())
            if expected_identity is not None and (opened_stat.st_dev, opened_stat.st_ino) != expected_identity:
                raise UnsafePathError("Cached asset identity changed before open.", operation="download")
            if not stat.S_ISREG(opened_stat.st_mode):
                raise UnsafePathError("Cached asset must be a regular file.", operation="download")
            return cache_file
        except BaseException:
            cache_file.close()
            raise
    except UnsafePathError:
        raise
    except OSError as exc:
        raise UnsafePathError("Cached asset path could not be opened safely.", operation="download") from exc


def _remove_legacy_staging_if_owned(path: Path, expected_identity: tuple[int, int] | None) -> None:
    """Remove a regular legacy staging entry only while its observed identity is unchanged."""
    if expected_identity is None:
        return
    try:
        entry_stat = path.stat(follow_symlinks=False)
        entry_identity = (entry_stat.st_dev, entry_stat.st_ino)
        if not stat.S_ISREG(entry_stat.st_mode) or entry_identity != expected_identity:
            LOGGER.warning("Skipped cleanup of replaced legacy transfer staging entry: %s", path.name)
            return
        with _open_cached_file_no_follow(path) as staged_file:
            opened_stat = os.fstat(staged_file.fileno())
            if (opened_stat.st_dev, opened_stat.st_ino) != entry_identity:
                LOGGER.warning("Skipped cleanup of changed legacy transfer staging entry: %s", path.name)
                return
        final_stat = path.stat(follow_symlinks=False)
        if (final_stat.st_dev, final_stat.st_ino) != entry_identity or not stat.S_ISREG(final_stat.st_mode):
            LOGGER.warning("Skipped cleanup of changed legacy transfer staging entry: %s", path.name)
            return
        path.unlink()
    except FileNotFoundError:
        return
    except UnsafePathError:
        LOGGER.warning("Skipped unsafe legacy transfer staging cleanup for %s.", path.name, exc_info=True)
    except OSError:
        LOGGER.warning("Could not safely remove legacy transfer staging entry %s.", path.name, exc_info=True)


def _validate_artifact_resolver(resolver: ArtifactResolver) -> None:
    """Fail fast on a resolver missing part of the protocol.

    ``unavailable_reason`` is consumed while formatting errors, where a missing
    attribute would be swallowed rather than reported, so both members are
    checked up front instead.
    """
    missing = [
        name
        for name in ("resolve", "unavailable_reason")
        # Probe the class first so a property is detected as a descriptor rather
        # than evaluated; a resolver whose property raises is still well-formed,
        # and validation must not surface that error as a construction failure.
        if not hasattr(type(resolver), name) and not hasattr(resolver, name)
    ]
    if missing:
        raise TypeError(
            f"artifact_resolver must implement the ArtifactResolver protocol; "
            f"{type(resolver).__name__} is missing: {', '.join(missing)}"
        )


def _resource_aclose(
    resource: object,
    method_names: tuple[str, ...],
) -> Callable[[], Coroutine[Any, Any, None]] | None:
    """Normalize the first supported lifecycle method to an async close."""
    for method_name in method_names:
        lifecycle_method = getattr(resource, method_name, None)
        if not callable(lifecycle_method):
            continue

        async def close() -> None:
            result = lifecycle_method()
            if inspect.isawaitable(result):
                _ = await result

        return close
    return None


def _resolver_aclose(resolver: object) -> Callable[[], Coroutine[Any, Any, None]] | None:
    """Return a resolver's optional ``aclose`` as a coroutine function."""
    return _resource_aclose(resolver, ("aclose",))


def _fetcher_aclose(fetcher: object) -> Callable[[], Coroutine[Any, Any, None]] | None:
    """Return a fetcher's supported lifecycle method as a coroutine function."""
    return _resource_aclose(fetcher, ("aclose", "close", "cleanup"))


class DataLakeDataManager:
    """
    Manages data asset retrieval and caching for code execution sessions.

    Fetches data assets from DataLake-cataloged sources and caches them
    to disk in their original format. Tools receive Path objects and handle
    loading the data as needed.

    Authentication uses a credential chain (``create_storage_credential``):
    the mounted ``az login`` MSAL cache for local development, falling back to
    managed identity in production, for downstream Azure resources
    (Storage, AI Search).

    Blob artifact IDs are resolved through a pluggable ``ArtifactResolver``,
    defaulting to Azure AI Search; see ``artifact_resolvers.py``.

    Supports:
    - Azure Blob Storage (abfss://, az://, https://)
    - Local filesystem (absolute paths, relative paths, file:// URIs)
    """

    def __init__(
        self,
        allowed_local_roots: list[str] | None = None,
        extra_fetchers: list[AssetFetcher] | None = None,
        credential: "AsyncTokenCredential | None" = None,
        artifact_resolver: ArtifactResolver | None = None,
        transfer_options: TransferOptions | None = None,
        credential_ownership: ResourceOwnership = ResourceOwnership.BORROWED,
        _catalog_integration_token: object | None = None,
    ):
        """
        Initialize the data manager.

        Uses a credential chain (``az login`` MSAL cache locally, managed
        identity in production) for Azure Blob access unless a credential is
        provided. Blob URL fetching is available whenever a credential can be
        initialized. Blob artifact ID resolution is delegated to an
        ``ArtifactResolver``; the default one queries Azure AI Search and so
        additionally requires ``DATA_LAKE_SEARCH_ENDPOINT``.

        Args:
            allowed_local_roots: Additional directory paths the local file
                fetcher may read from, besides this manager's private cache.
                If ``None`` or empty, caller-supplied local references are
                limited to the private cache. Explicit roots, including an
                empty list, also constrain catalog-resolved local paths.
            extra_fetchers: Optional list of additional ``AssetFetcher``
                instances to register. These are checked *before* the
                built-in fetchers (local file, blob), allowing custom
                fetchers to override default handling for specific URL
                schemes or patterns.
            credential: Optional async token credential to use for Azure Blob
                Storage and Azure AI Search access. When omitted, the manager
                creates the same storage credential chain as before, resolving
                ``AZURE_CLIENT_ID`` for user-assigned managed identity binding.
            artifact_resolver: Optional resolver turning ``<blob>id</blob>``
                identifiers into fetchable URLs, for deployments whose catalog
                is not an Azure AI Search index. When omitted, a
                ``SearchIndexArtifactResolver`` is built from the environment,
                preserving existing behavior. A supplied resolver is used as-is
                and is *not* given the manager's credential, so it must arrange
                its own authentication.
            transfer_options: Default bounded-transfer policy used when a call
                does not provide an explicit override.
            credential_ownership: Whether the manager closes a supplied
                credential. Existing callers retain borrowed semantics by
                default; integrations that create one credential per session
                can explicitly transfer ownership.

        Raises:
            TypeError: If ``artifact_resolver`` does not implement the
                ``ArtifactResolver`` protocol.
        """
        if artifact_resolver is not None:
            _validate_artifact_resolver(artifact_resolver)

        self._cache_dir = Path(tempfile.mkdtemp(prefix="data_lake_cache_"))
        self._cache_index: dict[tuple[str, str], Path] = {}
        self._local_cache_sources: dict[Path, _LocalReadProvenance] = {}
        self._cache_generation = 0
        self._full_cache_generation = 0
        self._transfer_options = transfer_options or TransferOptions()
        self._catalog_managed_revision_access = _catalog_integration_token is _CATALOG_INTEGRATION_MANAGER_TOKEN
        self._catalog_resolved_local_paths = allowed_local_roots is None

        self._credential_init_error: str | None = None
        self._credential: "AsyncTokenCredential | None" = None
        self._owns_credential = credential is None or credential_ownership is ResourceOwnership.OWNED

        # Initialize fetchers — custom fetchers take priority over built-ins
        self._fetchers: list[AssetFetcher] = list(extra_fetchers or [])
        self._local_fetcher = LocalFileFetcher(allowed_roots=[str(self._cache_dir), *(allowed_local_roots or [])])
        self._fetchers.append(self._local_fetcher)

        try:
            if credential is not None:
                self._credential = credential
            else:
                mi_client_id = (os.getenv("AZURE_CLIENT_ID") or "").strip() or None
                # MSAL cache (mounted az login) locally, managed identity in
                # production. Pass the AZURE_CLIENT_ID-resolved id through so
                # prod keeps binding to the same user-assigned identity.
                self._credential = create_storage_credential(client_id=mi_client_id)
        except ImportError as e:
            self._credential_init_error = f"{type(e).__name__}: {e}"
            LOGGER.info(
                "Azure SDK is not installed; cloud data access is disabled. "
                "Install the 'agora-workbench[azure]' extra to enable it."
            )
        except (RuntimeError, TypeError, ValueError) as e:
            self._credential_init_error = f"{type(e).__name__}: {e}"
            LOGGER.warning(f"Failed to initialize Azure storage credential: {e}")

        if self._credential is not None:
            self._fetchers.append(BlobFetcher(credential=self._credential))

        if artifact_resolver is not None:
            self._artifact_resolver: ArtifactResolver = artifact_resolver
        else:
            # The deferred credential error is handed over so the resolver can
            # explain *why* it is unavailable rather than blaming configuration.
            self._artifact_resolver = SearchIndexArtifactResolver.from_env(
                credential=self._credential,
                credential_init_error=self._credential_init_error,
            )
        self._catalog_artifact_resolver: ArtifactResolver | None = None

    def bind_catalog_resolver(
        self,
        resolver: ArtifactResolver,
        *,
        fetchers: Sequence[AssetFetcher] = (),
    ) -> None:
        """Attach a caller-scoped catalog resolver and its backend fetchers.

        Catalog references are routed to *resolver* while legacy blob artifact
        IDs continue to use the manager's existing resolver. Supplied fetchers
        become session-owned and take priority over previously configured
        fetchers. Ownership transfers only after this method returns
        successfully.

        Binding enables catalog-only access to provider-owned revisions and,
        unless explicit local roots were configured, catalog-resolved local
        paths. Legacy resolvers and caller-supplied local references retain
        their existing restrictions.
        """
        _validate_artifact_resolver(resolver)
        if self._catalog_artifact_resolver is not None and self._catalog_artifact_resolver is not resolver:
            raise RuntimeError("A catalog resolver is already bound to this data manager.")
        existing_fetchers = {id(fetcher) for fetcher in self._fetchers}
        if len({id(fetcher) for fetcher in fetchers}) != len(fetchers):
            raise ValueError("Catalog fetchers must be distinct instances.")
        if any(id(fetcher) in existing_fetchers for fetcher in fetchers):
            raise ValueError("Catalog fetchers are already registered with this data manager.")
        self._catalog_artifact_resolver = resolver
        self._fetchers[0:0] = list(fetchers)
        self._catalog_managed_revision_access = True

    def _asset_tag_guidance(self) -> str:
        """Asset-tag guidance for the agent, annotated by the resolver's readiness."""
        try:
            resolver = self._catalog_artifact_resolver or self._artifact_resolver
            unavailable_reason = resolver.unavailable_reason
        except Exception as e:
            # This runs while building an error message; a misbehaving
            # third-party resolver must not mask the failure being reported.
            LOGGER.debug(f"Artifact resolver failed to report availability: {e}")
            unavailable_reason = None

        return agent_guidance.asset_tag_format(unavailable_reason)

    async def _get_blob_url_from_artifact_id(self, artifact_id: str) -> str:
        """
        Retrieve a blob storage URL from an artifact_id via the configured resolver.

        Retained as a thin delegate for backward compatibility; caching is the
        resolver's responsibility.

        Args:
            artifact_id: Opaque artifact identifier from a ``<blob>`` tag

        Returns:
            The blob storage URL (e.g. ``https://account.blob.core.windows.net/container/path``)

        Raises:
            ValueError: If the artifact cannot be resolved or resolution is unavailable
        """
        resolver = (
            self._catalog_artifact_resolver
            if artifact_id.startswith("catalog-v1:") and self._catalog_artifact_resolver is not None
            else self._artifact_resolver
        )
        return await resolver.resolve(artifact_id)

    async def get_cache_path(
        self,
        qualified_name: "AssetId",
        *,
        context: RequestContext | None = None,
        transfer_options: TransferOptions | None = None,
    ) -> Path:
        """
        Get the filesystem path where the asset is cached.

        Ensures the asset is fetched and cached to disk in its original format,
        then returns the path. This allows kernel subprocesses to load the
        asset directly.

        Args:
            qualified_name: Type-tagged artifact format <type>base64_id</type>
                          Examples: <blob>id</blob>, <sql>id</sql>

        Returns:
            Path to the cached file

        Raises:
            ValueError: If not in tagged format, unsupported type, or artifact not found
        """
        # Extract artifact type and ID from tagged format
        artifact_match = re.match(r"^<(\w+)>([^<>]+)</\1>$", qualified_name.strip())
        if not artifact_match:
            # Fallback: accept unclosed tags like "<blob>id" (LLM sometimes omits closing tag)
            artifact_match = re.match(r"^<(\w+)>([^<>]+)$", qualified_name.strip())
        if not artifact_match:
            raise ValueError(
                "Invalid artifact format - expected <type>id</type>. "
                f"{self._asset_tag_guidance()} {agent_guidance.DISCOVER_DATA}"
            )

        artifact_type = artifact_match.group(1)
        artifact_id = artifact_match.group(2)
        if artifact_type not in {"blob", "local"}:
            raise ValueError(f"Unsupported artifact type: {artifact_type}. {self._asset_tag_guidance()}")
        if artifact_type == "local":
            LocalFileFetcher._parse_local_path(artifact_id)
        cache_key = (artifact_type, artifact_id)
        cache_generation = self._cache_generation
        full_cache_generation = self._full_cache_generation
        generation_scoped = artifact_type == "blob" and artifact_id.startswith("catalog-v1:")

        def cache_was_invalidated() -> bool:
            return full_cache_generation != self._full_cache_generation or (
                generation_scoped and cache_generation != self._cache_generation
            )

        display_id = sanitize_uri_for_display(artifact_id) if "://" in artifact_id else artifact_id
        LOGGER.info("Resolving %s artifact: %s", artifact_type, display_id)

        # Check the tag-specific cache namespace. A concurrent
        # authorization refresh invalidates catalog entries; retry once against
        # the new generation, then fall through to a fresh resolution.
        for _ in range(2):
            cache_path = self._cache_index.get(cache_key)
            if cache_path is None:
                break
            if not cache_path.exists():
                self._remove_validated_cache_entry(cache_key, cache_path)
                break
            validated_cache_path = cache_path
            options = transfer_options or self._transfer_options
            with self._lease_local_provenance(validated_cache_path) as local_sources:

                def validate_local_sources() -> None:
                    if artifact_type == "local" and not local_sources:
                        self._local_fetcher.validate_reference(artifact_id)
                        raise PermissionError("Cached local source provenance is unavailable.")
                    for local_source in local_sources:
                        if artifact_type == "local":
                            self._local_fetcher._validate_source_provenance(local_source, allow_reserved=False)
                        LocalFileFetcher._validate_read_policy_provenance(local_source)

                if generation_scoped:
                    try:
                        await self._get_blob_url_from_artifact_id(artifact_id)
                    except Exception as exc:
                        if cache_was_invalidated():
                            cache_generation = self._cache_generation
                            full_cache_generation = self._full_cache_generation
                            continue
                        if not isinstance(exc, (ArtifactNotFoundError, PermissionDeniedError, PermissionError)):
                            raise
                        self._remove_validated_cache_entry(cache_key, validated_cache_path)
                        try:
                            validated_cache_path.unlink(missing_ok=True)
                        except OSError:
                            LOGGER.debug(
                                "Failed to remove unauthorized catalog cache entry %s",
                                validated_cache_path,
                                exc_info=True,
                            )
                        raise

                if not cache_was_invalidated():
                    validate_local_sources()

                async def validate_cached_file() -> tuple[int, int]:
                    check_transfer_cancelled(options, operation="download", resource=str(validated_cache_path))
                    cache_file = await _run_blocking_io(
                        lambda: _open_cached_file_no_follow(validated_cache_path),
                        options=options,
                        operation="download",
                        resource=str(validated_cache_path),
                    )
                    try:
                        file_stat = await _run_blocking_io(
                            lambda: os.fstat(cache_file.fileno()),
                            options=options,
                            operation="download",
                            resource=str(validated_cache_path),
                        )
                        check_transfer_size(
                            file_stat.st_size,
                            options,
                            operation="download",
                            resource=str(validated_cache_path),
                        )
                        if options.expected_sha256 is not None:
                            await hash_file(
                                cache_file,
                                options=options,
                                context=context or RequestContext(),
                                operation="download",
                                resource=str(validated_cache_path),
                            )
                        return file_stat.st_dev, file_stat.st_ino
                    finally:
                        await _run_blocking_io(cache_file.close)

                try:
                    await await_transfer(
                        validate_cached_file(),
                        options,
                        operation="download",
                        resource=str(validated_cache_path),
                    )
                except Exception:
                    if not cache_was_invalidated():
                        raise
                else:
                    if not cache_was_invalidated():
                        validate_local_sources()
                        for local_source in local_sources:
                            LocalFileFetcher._record_read_provenance(local_source)
                        LOGGER.debug(f"Asset already cached: {cache_path}")
                        return cache_path
                self._remove_validated_cache_entry(cache_key, validated_cache_path)
            cache_generation = self._cache_generation
            full_cache_generation = self._full_cache_generation

        for fetch_attempt in range(2):
            # Route to appropriate resolver based on artifact type
            if artifact_type == "blob":
                resource_url = await self._get_blob_url_from_artifact_id(artifact_id)
            elif artifact_type == "local":
                # Local artifacts: the artifact_id is the file path itself
                self._local_fetcher.validate_reference(artifact_id)
                resource_url = artifact_id
            else:
                raise ValueError(f"Unsupported artifact type: {artifact_type}. {self._asset_tag_guidance()}")

            # Fetch and cache the asset
            LOGGER.debug(f"Fetching and caching {artifact_type} asset")
            # A concurrent transfer must not replace bytes associated with another provenance snapshot.
            cache_path = self._get_cache_file_path(
                resource_url,
                cache_salt=f"{full_cache_generation}:{cache_generation if generation_scoped else ''}:{secrets.token_hex(8)}",
            )

            with ExitStack() as provenance_owners:
                trusted_catalog_reference = self._catalog_managed_revision_access and generation_scoped
                fallback_source = None
                if LocalFileFetcher.is_local_reference(resource_url):
                    fallback_path = (
                        LocalFileFetcher._parse_local_path(resource_url).resolve()
                        if trusted_catalog_reference and self._catalog_resolved_local_paths
                        else self._local_fetcher._validate_reference(
                            resource_url, allow_reserved=trusted_catalog_reference
                        )
                    )
                    LocalFileFetcher._validate_read_policy_references(str(fallback_path))
                    fallback_source = LocalFileFetcher._snapshot_read_source(fallback_path)
                    provenance_owners.callback(fallback_source.handles.release)

                # Only a captured primary open supersedes the custom-I/O fallback.
                try:
                    with LocalFileFetcher._capture_read_provenance(resource_url) as read_capture:
                        bytes_written = await self._fetch_asset_to_file(
                            resource_url,
                            cache_path,
                            context=context,
                            transfer_options=transfer_options,
                            trusted_catalog_reference=trusted_catalog_reference,
                        )
                        local_sources = provenance_owners.enter_context(read_capture.take_sources())
                except BaseException:
                    # This attempt owns only its unique, not-yet-published destination.
                    with suppress(OSError):
                        cache_path.unlink(missing_ok=True)
                    raise
                if not read_capture.primary_opened and fallback_source is not None:
                    local_sources.add(fallback_source)

                if cache_was_invalidated():
                    cache_path.unlink(missing_ok=True)
                    if fetch_attempt == 1:
                        raise BackendUnavailableError(
                            "Catalog authorization changed repeatedly during download.",
                            resource_id=safe_artifact_reference(artifact_id),
                            operation="download",
                        )
                    cache_generation = self._cache_generation
                    full_cache_generation = self._full_cache_generation
                    continue

                try:
                    for local_source in local_sources:
                        if LocalFileFetcher.is_local_reference(resource_url) and not (
                            trusted_catalog_reference and self._catalog_resolved_local_paths
                        ):
                            self._local_fetcher._validate_source_provenance(
                                local_source, allow_reserved=trusted_catalog_reference
                            )
                        LocalFileFetcher._validate_read_policy_provenance(local_source)
                except BaseException:
                    with suppress(OSError):
                        cache_path.unlink(missing_ok=True)
                    raise

                # Publish immutable provenance and bytes in the matching tag namespace.
                old_path = self._cache_index.get(cache_key)
                if local_sources:
                    self._local_cache_sources[cache_path] = local_sources.copy()
                self._cache_index[cache_key] = cache_path
                if old_path is not None and old_path != cache_path:
                    self._discard_local_provenance(old_path)
                for local_source in local_sources:
                    LocalFileFetcher._record_read_provenance(local_source)

                LOGGER.debug(f"Cached asset to disk ({bytes_written} bytes)")
                return cache_path

        raise AssertionError("bounded cache fetch loop exited unexpectedly")

    def _remove_validated_cache_entry(
        self,
        cache_key: tuple[str, str],
        path: Path,
    ) -> None:
        """Forget an invalidated cache entry without deleting a path in use."""
        if self._cache_index.get(cache_key) == path:
            self._cache_index.pop(cache_key, None)
        self._discard_local_provenance(path)

    def _lease_local_provenance(self, path: Path) -> _LocalReadProvenance:
        provenance = self._local_cache_sources.get(path)
        return provenance.copy() if provenance is not None else _LocalReadProvenance()

    def _discard_local_provenance(self, path: Path) -> None:
        if path not in self._local_cache_sources:
            return
        if path not in self._cache_index.values():
            provenance = self._local_cache_sources.pop(path, None)
            if provenance is not None:
                provenance.close()

    def _clear_local_provenance(self) -> None:
        for provenance in self._local_cache_sources.values():
            provenance.close()
        self._local_cache_sources.clear()

    async def _fetch_asset_to_file(
        self,
        qualified_name: str,
        dest_path: Path,
        *,
        context: RequestContext | None = None,
        transfer_options: TransferOptions | None = None,
        trusted_catalog_reference: bool = False,
    ) -> int:
        """
        Fetch asset and stream directly to file using appropriate fetcher.

        Args:
            qualified_name: Asset URL
            dest_path: Destination file path

        Returns:
            Number of bytes written
        """
        with ExitStack() as read_policies:
            if LocalFileFetcher.is_local_reference(qualified_name) and not (
                trusted_catalog_reference and self._catalog_resolved_local_paths
            ):
                self._local_fetcher._validate_reference(qualified_name, allow_reserved=trusted_catalog_reference)
                read_policies.enter_context(self._local_fetcher._read_policy(allow_reserved=trusted_catalog_reference))
            return await self._dispatch_asset_to_file(
                qualified_name,
                dest_path,
                context=context,
                transfer_options=transfer_options,
                trusted_catalog_reference=trusted_catalog_reference,
                read_policies=read_policies,
            )

    async def _dispatch_asset_to_file(
        self,
        qualified_name: str,
        dest_path: Path,
        *,
        context: RequestContext | None,
        transfer_options: TransferOptions | None,
        trusted_catalog_reference: bool,
        read_policies: ExitStack,
    ) -> int:
        # Find appropriate fetcher
        for fetcher in self._fetchers:
            if fetcher.can_handle(qualified_name):
                LOGGER.info(
                    "Using %s for %s",
                    fetcher.__class__.__name__,
                    sanitize_uri_for_display(qualified_name) if "://" in qualified_name else qualified_name,
                )
                if trusted_catalog_reference and self._catalog_resolved_local_paths and fetcher is self._local_fetcher:
                    # Authorize this resolved locator without widening caller-supplied local references.
                    source = LocalFileFetcher._parse_local_path(qualified_name).resolve()
                    catalog_fetcher = LocalFileFetcher(allowed_roots=[str(source.parent)])
                    try:
                        result = await catalog_fetcher._fetch_catalog_to_file_result(
                            qualified_name,
                            dest_path,
                            options=transfer_options or self._transfer_options,
                            context=context or RequestContext(),
                        )
                    finally:
                        await catalog_fetcher.close()
                    return result.bytes_transferred
                if trusted_catalog_reference:
                    if isinstance(fetcher, AssetFetcher):
                        read_policies.enter_context(fetcher._catalog_read(qualified_name))
                    catalog_fetch = getattr(fetcher, "_fetch_catalog_to_file_result", None)
                    if callable(catalog_fetch) and "fetch_to_file" not in getattr(fetcher, "__dict__", {}):
                        result = await catalog_fetch(
                            qualified_name,
                            dest_path,
                            options=transfer_options or self._transfer_options,
                            context=context or RequestContext(),
                        )
                        return result.bytes_transferred
                detailed_fetch = getattr(fetcher, "fetch_to_file_result", None)
                detailed_implementation = getattr(type(fetcher), "fetch_to_file_result", None)
                if (
                    "fetch_to_file" not in getattr(fetcher, "__dict__", {})
                    and callable(detailed_fetch)
                    and detailed_implementation is not AssetFetcher.fetch_to_file_result
                ):
                    result = await detailed_fetch(
                        qualified_name,
                        dest_path,
                        options=transfer_options or self._transfer_options,
                        context=context or RequestContext(),
                    )
                    return result.bytes_transferred
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                staging_directory = Path(tempfile.mkdtemp(prefix="legacy_fetch_", dir=self._cache_dir))
                temporary_path = staging_directory / f"{secrets.token_hex(8)}.legacy-part"
                options = transfer_options or self._transfer_options
                started = time.monotonic()
                staged_identity: tuple[int, int] | None = None
                try:
                    staging_fd = os.open(
                        temporary_path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                    )
                    try:
                        staging_stat = os.fstat(staging_fd)
                        staged_identity = (staging_stat.st_dev, staging_stat.st_ino)
                    finally:
                        os.close(staging_fd)
                    await await_transfer(
                        fetcher.fetch_to_file(qualified_name, temporary_path),
                        options,
                        operation="download",
                        resource=qualified_name,
                    )
                    elapsed = time.monotonic() - started
                    remaining_timeout = None if options.timeout_seconds is None else options.timeout_seconds - elapsed
                    if remaining_timeout is not None and remaining_timeout <= 0:
                        raise TransferTimeoutError(
                            f"Transfer exceeded the configured {options.timeout_seconds:g}-second timeout.",
                            resource_id=safe_artifact_reference(qualified_name),
                            operation="download",
                        )
                    validation_options = replace(options, timeout_seconds=remaining_timeout)
                    check_transfer_cancelled(validation_options, operation="download", resource=qualified_name)
                    with _open_cached_file_no_follow(temporary_path) as source:
                        file_stat = os.fstat(source.fileno())
                        staged_identity = (file_stat.st_dev, file_stat.st_ino)
                        check_transfer_size(
                            file_stat.st_size,
                            validation_options,
                            operation="download",
                            resource=qualified_name,
                        )
                        current_stat = temporary_path.stat(follow_symlinks=False)
                        if (
                            not stat.S_ISREG(current_stat.st_mode)
                            or (current_stat.st_dev, current_stat.st_ino) != staged_identity
                        ):
                            raise UnsafePathError(
                                "Legacy fetcher output identity changed before commit.",
                                operation="download",
                            )

                        async def staged_chunks():
                            while True:
                                chunk = await _run_blocking_io(
                                    lambda: source.read(validation_options.chunk_size),
                                    options=validation_options,
                                    operation="download",
                                    resource=qualified_name,
                                )
                                if not chunk:
                                    break
                                yield chunk

                        result = await stream_chunks_to_file(
                            staged_chunks(),
                            dest_path,
                            options=validation_options,
                            context=context or RequestContext(),
                            operation="download",
                            resource=qualified_name,
                        )
                        return result.bytes_transferred
                finally:
                    _remove_legacy_staging_if_owned(temporary_path, staged_identity)
                    try:
                        staging_directory.rmdir()
                    except FileNotFoundError:
                        # The private staging directory was already removed.
                        pass
                    except OSError:
                        LOGGER.warning(
                            "Could not remove legacy transfer staging directory %s.",
                            staging_directory.name,
                            exc_info=True,
                        )

        raise UnsupportedOperationError(
            "No configured fetcher supports this storage locator. "
            "Supported built-in formats are local paths, file:// URIs, and Azure Blob/ADLS "
            "(az://, abfss://, Blob/DFS https://).",
            resource_id=sanitize_uri_for_display(qualified_name) if "://" in qualified_name else qualified_name,
            operation="download",
        )

    def _get_cache_file_path(self, qualified_name: str, *, cache_salt: str | None = None) -> Path:
        """
        Get cache file path for an asset, preserving original extension.

        Args:
            qualified_name: Asset URL

        Returns:
            Path with appropriate extension based on file type
        """
        cache_key = qualified_name if cache_salt is None else f"{cache_salt}\0{qualified_name}"
        name_hash = hashlib.sha256(cache_key.encode()).hexdigest()

        # Parse URL to extract path component
        parsed = urlparse(qualified_name)
        url_path = Path(parsed.path)
        ext = url_path.suffix if url_path.suffix else ".dat"

        return self._cache_dir / f"{name_hash}{ext}"

    def get_asset_info(self, qualified_name: str, *, artifact_type: str | None = None) -> dict:
        """
        Get information about a cached asset.

        Args:
            qualified_name: Asset identifier
            artifact_type: Optional local/blob namespace. When omitted, prefer
                a blob entry and fall back to an unambiguous local entry.

        Returns:
            Dict with asset metadata
        """
        namespace = artifact_type or ("blob" if ("blob", qualified_name) in self._cache_index else "local")
        cache_path = self._cache_index.get((namespace, qualified_name))
        info = {
            "qualified_name": safe_artifact_reference(qualified_name),
            "cached": cache_path is not None,
        }

        if cache_path is not None:
            if cache_path.exists():
                info["size_bytes"] = cache_path.stat().st_size
                info["cache_location"] = str(cache_path)

        return info

    def list_available(self, *, artifact_type: str | None = None) -> list[str]:
        """
        List assets available in this session's cache.

        Args:
            artifact_type: Optional local/blob namespace filter.

        Returns:
            List of qualified names currently cached
        """
        return [artifact_id for namespace, artifact_id in self._cache_index if artifact_type in (None, namespace)]

    def invalidate_cache_entries(self, *, artifact_id_prefix: str | None = None) -> None:
        """Forget cached artifacts matching a resolver namespace.

        Prefix invalidation leaves local-tag entries intact; full invalidation
        forgets both local and resolver-backed entries.

        Entries are removed from the index so a subsequent lookup must pass
        through resolution and authorization again. Their files remain until
        session cleanup because a kernel may still be opening a previously
        returned path. Provenance release shares one surviving-path snapshot
        across the batch instead of walking the cache for every removed entry.
        """
        self._cache_generation += 1
        if artifact_id_prefix is None:
            self._full_cache_generation += 1
            self._cache_index.clear()
            self._clear_local_provenance()
            return
        keys = [
            cache_key
            for cache_key in self._cache_index
            if cache_key[0] == "blob" and cache_key[1].startswith(artifact_id_prefix)
        ]
        local_paths = set()
        for cache_key in keys:
            path = self._cache_index.pop(cache_key)
            if self._local_cache_sources and path in self._local_cache_sources:
                local_paths.add(path)
        if local_paths:
            retained_paths = set(self._cache_index.values())
            for path in local_paths - retained_paths:
                self._local_cache_sources.pop(path).close()

    def cleanup(self) -> asyncio.Task[None] | None:
        """
        Clean up cache directory, credentials, and resources.

        Removes the temporary cache directory if it was created by this manager.
        Call this when the session is ending to free up disk space.

        The cache directory removal (and index clearing) always completes
        synchronously before this method returns — it does not depend on an
        event loop draining a deferred task. Only the inherently-async
        resource closes (fetchers, resolver, owned credential) are deferred
        as a task when a loop is already running; that task is returned so a
        caller (e.g. ``__del__``) can retain or await it, but losing it never
        leaks the on-disk cache directory.
        """
        self._cache_index.clear()
        self._clear_local_provenance()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        task: asyncio.Task[None] | None = None
        try:
            if loop is not None:
                task = loop.create_task(self._aclose_async_resources())
            else:
                asyncio.run(self._aclose_async_resources())
        finally:
            self._remove_cache_dir()
        return task

    async def aclose(self) -> None:
        """Async cleanup — preferred over sync cleanup() when inside an event loop."""
        self._cache_index.clear()
        self._clear_local_provenance()
        try:
            await self._aclose_async_resources()
        finally:
            self._remove_cache_dir()

    async def _aclose_async_resources(self) -> None:
        """Close fetchers, resolver, and owned credential (async-only resources)."""
        cancelled = False

        # Close fetchers (releases pooled connections)
        for fetcher in self._fetchers:
            fetcher_close = _fetcher_aclose(fetcher)
            if fetcher_close is None:
                continue
            try:
                await fetcher_close()
            except asyncio.CancelledError:
                cancelled = True
            except Exception as e:
                LOGGER.debug(f"Error closing fetcher {fetcher.__class__.__name__}: {e}")

        resolver_close = _resolver_aclose(getattr(self, "_artifact_resolver", None))
        if resolver_close is not None:
            try:
                await resolver_close()
            except asyncio.CancelledError:
                cancelled = True
            except Exception as e:
                LOGGER.debug(f"Error closing artifact resolver: {e}")

        if hasattr(self, "_credential") and self._credential is not None and self._owns_credential:
            try:
                await self._credential.close()
            except asyncio.CancelledError:
                cancelled = True
            except Exception as e:
                LOGGER.debug(f"Error closing credential: {e}")

        if cancelled:
            raise asyncio.CancelledError

    def _remove_cache_dir(self) -> None:
        if self._cache_dir and self._cache_dir.exists():
            try:
                shutil.rmtree(self._cache_dir)
                LOGGER.info(f"Cleaned up cache directory: {self._cache_dir}")
            except Exception as e:
                LOGGER.warning(f"Failed to clean up cache directory: {e}")

    def __del__(self):
        """Cleanup on garbage collection."""
        try:
            self.cleanup()
        except Exception as e:
            LOGGER.exception(f"Error during DataLakeDataManager cleanup: {e}")
