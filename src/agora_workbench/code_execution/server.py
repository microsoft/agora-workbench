"""
Base Code Execution Server for MCP.

This module provides a base class for creating MCP servers that execute
Python code in isolated environments with domain-specific packages.
"""

import asyncio
import inspect
import json
import keyword
import logging
import os
import subprocess
import time
import uuid
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Annotated, Any, Optional, TYPE_CHECKING

from fastapi import HTTPException
from fastmcp import Context, FastMCP
from jupyter_client.kernelspec import KernelSpecManager
from pydantic import Field
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from . import agent_guidance
from . import environment_builders
from . import asset_provisioner
from . import code_execution as execution_defaults
from . import batch_exports
from .code_extraction import insert_asset_preamble
from .sidecar import SidecarManager
from .code_execution_models import (
    CodeExecutionResult,
    ServerConfig,
    ToolCallRecord,
)
from .auth.base import AuthConfig
from agora_workbench.base import BaseMCPServer
from .data_access import AssetResolutionMiddleware
from .sessions import (
    KERNEL_BOOTSTRAP_TOOL_PROXIES,
    MaxSessionsReachedError,
    SessionConfig,
    SessionContext,
    SessionManager,
    SessionResources,
    SessionNotFound,
    get_current_session,
    set_current_session,
    get_current_request_token,
    set_current_request_token,
    get_current_user_identity,
    set_current_user_identity,
    get_current_token_claims,
    set_current_token_claims,
    register_session_meta_tools,
)
from .tool_proxy import (
    generate_tracing_infrastructure_code,
    generate_tool_proxies,
    generate_list_tools_code,
    FLUSH_SNIPPET,
)

if TYPE_CHECKING:
    from .catalog_integration import CatalogIntegration, CatalogSessionBinding
    from .data_access.publishers import AssetPublisher
    from .sessions import Session
    from .skills import Skill
    from .tool_registry import State, ToolRegistry
    from .tools.tool_search import ToolSearchBackend

# Configure logging
logging.basicConfig(level=logging.INFO)
logging.getLogger("azure.core.pipeline.policies.http_logging_policy").setLevel(logging.WARNING)
logging.getLogger("azure.identity").setLevel(logging.WARNING)
LOGGER = logging.getLogger(__name__)


class _SessionArtifactResponse(FileResponse):
    """Retain the authorized session generation until file delivery finishes."""

    def __init__(self, *args, resource_operation, **kwargs):
        super().__init__(*args, **kwargs)
        self._resource_operation = resource_operation

    async def __call__(self, scope, receive, send):
        async with AsyncExitStack() as resources:
            try:
                await resources.enter_async_context(self._resource_operation)
            except ValueError:
                await JSONResponse({"error": "artifact not found"}, status_code=404)(scope, receive, send)
                return
            # A path-send response could defer opening the file beyond this lease.
            if "http.response.pathsend" in scope.get("extensions", {}):
                scope = {
                    **scope,
                    "extensions": {
                        key: value for key, value in scope["extensions"].items() if key != "http.response.pathsend"
                    },
                }
            await super().__call__(scope, receive, send)


class _ParallelBatchResources:
    """Keep parallel batches owned by the parent session's cleanup lifecycle."""

    def __init__(self, server: "CodeExecutionServer") -> None:
        self.server = server
        self.batch_ids: set[str] = set()
        self._loop = asyncio.get_running_loop()
        self._cleanup_task: asyncio.Task[None] | None = None

    async def aclose(self) -> None:
        if not self.batch_ids and self._cleanup_task is None:
            return
        if self._cleanup_task is not None and self._cleanup_task.done():
            self._cleanup_task.result()
            return
        if asyncio.get_running_loop() is not self._loop:
            completion = asyncio.run_coroutine_threadsafe(self.aclose(), self._loop)
            await asyncio.shield(asyncio.wrap_future(completion))
            return
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._close_batches())
        # Retain and shield teardown so concurrent/cancelled waiters can rejoin it.
        await asyncio.shield(self._cleanup_task)

    async def _close_batches(self) -> None:
        for batch_id in tuple(self.batch_ids):
            try:
                await self.server._cancel_batch_payload(batch_id)
            except ValueError:
                # A concurrent check/cancel may already have retired this batch.
                if batch_id in self.server._parallel_batches:
                    raise


class CodeExecutionServer(BaseMCPServer):
    """
    Base class for MCP code execution servers.

    Subclass this to create execution environments with specific Python
    interpreters and package sets. Each server exposes an MCP tool for
    executing code in its isolated environment.

    Security features:
    - Timeout enforcement
    - Separate process execution
    - Optional working directory isolation
    - Configurable resource limits (override in subclass)
    - Pluggable authentication (Entra ID, no-op/dev, or custom)
    - Managed identity for downstream Azure resource access

    Middleware Architecture:
    The server uses two layers of middleware at different levels of the stack:

    **Starlette Middleware (ASGI level, outermost layer):**
    Applied to the entire HTTP application before FastMCP processing. Added in
    _create_middleware() and registered via app.add_middleware() during serve().

    1. MCPSessionMiddleware (outermost):
       - Extracts Mcp-Session-Id header from requests to /mcp endpoint
       - Stores session ID in ASGI scope for downstream access
       - Enables session correlation across tool calls

    2. AuthMiddleware (inner):
       - Validates Bearer tokens on /mcp and /object-transfer/* endpoints using Entra ID
       - Extracts user identity (oid/sub) and token claims
       - Stores authenticated context (token, claims, user_identity)
       - Bypasses /health and /.well-known/* endpoints (no auth required)
       - Returns RFC 9728 WWW-Authenticate header on 401 for OAuth discovery

    **FastMCP Middleware (tool call level, innermost layer):**
    Applied to MCP tool calls after HTTP auth but before Pydantic validation.
    Added directly to the FastMCP instance:

    1. AssetResolutionMiddleware (added during __init__):
       - Resolves tagged asset references like <blob>id</blob> to local cache paths
       - Runs BEFORE Pydantic validation so Path parameters receive proper values

    Full execution flow:
    HTTP Request → MCPSessionMiddleware → AuthMiddleware → FastMCP routing →
    AssetResolutionMiddleware → Pydantic validation → Tool callback

    Constraints:
    - Asset resolution happens first, so asset parameters are properly typed

    Asset/Handle Injection Patterns:
    The server supports two different patterns for injecting assets and handles:

    1. **Auto-Extraction (execute_code_tool)**:
       - Handle IDs (h_xxxxxxxxxxxx) and asset tags (<type>id</type>) embedded as
         string literals in code are automatically detected via AST analysis.
       - Matched literals are replaced with synthetic variables that hold the
         resolved object (for handles) or a Path to the cached file (for assets).
       - Validation: References must appear as complete string literals in
         assignments, function arguments, return statements, or container
         literals (list/dict/tuple/set). Unresolvable references fail fast.

    2. **Middleware-Based Injection (domain tools)**:
       - Assets embedded in natural parameter values: grid_file="<blob>xyz</blob>"
       - Middleware extracts, validates, and resolves before Pydantic validation
       - Use case: LLM-driven tool calls where assets are encoded in argument values
       - Validation: AssetResolutionMiddleware
    """

    def __init__(
        self,
        server_config: ServerConfig,
        tool_registry: Optional["ToolRegistry"] = None,
        session_manager: Optional["SessionManager"] = None,
        auth_config: Optional["AuthConfig"] = None,
        working_dir: Optional[Path] = None,
        tool_search_backend: Optional["ToolSearchBackend"] = None,
        publishers: "Optional[list[AssetPublisher]]" = None,
        skills: "Optional[list[Skill]]" = None,
        states: "Optional[list[State]]" = None,
        catalog: "Optional[CatalogIntegration]" = None,
    ):
        """
        Initialize the code execution server.

        Args:
            server_config: Server configuration (environment, assets, execution policy, features)
            tool_registry: Optional ToolRegistry containing domain-specific tools
            session_manager: Optional SessionManager for stateful tool support (auto-created with defaults if None)
            auth_config: Authentication configuration providing token validation,
                identity extraction, and credential provisioning.
            working_dir: Working directory for code execution (None = temp dir per execution)
            tool_search_backend: Optional pre-configured ToolSearchBackend instance.
                If provided, this backend is used instead of creating one from config.
                Enables custom search backends (e.g. vector DB, Elasticsearch) without
                modifying the built-in factory.
            publishers: Optional list of :class:`~.data_access.AssetPublisher` instances
                that the ``{name}_send`` MCP tool will dispatch to.
                Publishers are routed by ``destination_name``; the first match wins.
                A :class:`~.data_access.GuiPublisher` is always prepended (see
                ``__init__``) so the send tool is registered unconditionally and
                the ``"user"`` destination works even when this list is ``None``.
            skills: Optional list of :class:`~.skills.Skill` objects for workflow planning
                and skill loading. Use :func:`~.skills.discover_skills` to scan a directory.
            states: Optional list of :class:`~.tool_registry.State` objects defining the
                domain's state vocabulary with descriptions and affordances.
            catalog: Optional policy-aware data catalog integration. When
                omitted, catalog lifecycle, tools, and session behavior remain
                unchanged.
        """
        super().__init__()
        self.server_config = server_config
        self.kernel_name = f"tools-py-{server_config.name}"
        self.tool_registry = tool_registry
        self.catalog = catalog

        # Sidecar processes (e.g. a shared model service). Lazily started in
        # _startup and stopped in _shutdown; no-op when none are declared.
        self._sidecar_manager = SidecarManager(server_config)

        self.skills: list["Skill"] = list(skills or [])
        self.states: list["State"] = list(states or [])
        self._state_affordances: dict[str, list[str]] = {s.token: s.affordances for s in self.states if s.affordances}
        self._tool_search_backends: list[Any] = []
        self._closed_tool_search_backends: set[int] = set()
        self._custom_tool_search_backend = tool_search_backend
        self._publishers: "list[AssetPublisher]" = list(publishers or [])
        self._closed_publishers: set[int] = set()
        self._activity_publisher_stopped = False
        self._parallel_jobs: dict[str, dict[str, Any]] = {}
        self._parallel_batches: dict[str, dict[str, Any]] = {}
        self._parallel_job_by_session: dict[str, str] = {}
        self._parallel_state_lock = asyncio.Lock()
        self._parallel_export_lock = asyncio.Lock()
        self._parallel_export_bytes = 0

        # GuiPublisher is always available so agents can use <gui>name</gui>
        # to make outputs downloadable without requiring external storage.
        from .data_access.publishers import GuiPublisher

        self._gui_publisher = GuiPublisher(public_url_fn=self.public_url)
        self._publishers.insert(0, self._gui_publisher)

        # Shared peer registry: name → base URL of peer servers reachable via
        # {name}_send(to=<peer>). Resolved once so the send tool can construct a
        # ServerPublisher on demand instead of requiring one pre-registered per peer.
        self._peer_registry: dict[str, str] = self._load_peer_registry()
        # Resolution: ServerConfig overrides env var; env var provides deployment default.
        if server_config.parallel_max_concurrency is not None:
            parallel_execute_max_concurrency = server_config.parallel_max_concurrency
        else:
            parallel_execute_max_concurrency_raw = os.getenv("PARALLEL_EXECUTE_MAX_CONCURRENCY", "0").strip()
            try:
                parallel_execute_max_concurrency = int(parallel_execute_max_concurrency_raw)
            except ValueError:
                LOGGER.warning(
                    "Invalid PARALLEL_EXECUTE_MAX_CONCURRENCY value %r; using default 0.",
                    parallel_execute_max_concurrency_raw,
                )
                parallel_execute_max_concurrency = 0
        self.parallel_max_concurrency = max(0, parallel_execute_max_concurrency)
        self._parallel_semaphore: Optional[asyncio.Semaphore] = (
            asyncio.Semaphore(self.parallel_max_concurrency) if self.parallel_max_concurrency > 0 else None
        )

        # Auto-create session manager with defaults if not provided
        if session_manager is None:
            _session_manager = SessionManager(
                SessionConfig(kernel_network_mode=server_config.kernel_network_mode or "inherit")
            )
            LOGGER.info("Created default SessionManager.")
        else:
            _session_manager = session_manager
            if (
                server_config.kernel_network_mode is not None
                and _session_manager.config.kernel_network_mode != server_config.kernel_network_mode
            ):
                LOGGER.warning(
                    "ServerConfig.kernel_network_mode=%s overrides the custom SessionManager setting %s.",
                    server_config.kernel_network_mode,
                    _session_manager.config.kernel_network_mode,
                )
                _session_manager.set_kernel_network_mode(server_config.kernel_network_mode)
        if _session_manager.config.kernel_network_mode in {"isolated", "seccomp"} and server_config.sidecars:
            raise ValueError("restricted kernel networking cannot be combined with loopback HTTP sidecars")

        self.session_manager = _session_manager
        self.session_manager.kernel_name = self.kernel_name

        # --- Authentication configuration ---
        if auth_config is None:
            raise ValueError(
                "auth_config is required. Use create_entra_auth_config() for Entra ID "
                "or create_noop_auth_config() for development."
            )
        self.auth_config = auth_config
        if self.catalog is not None:
            self._configure_catalog_sessions()

        # Entra client/tenant IDs for RFC 9728 OAuth protected-resource metadata.
        # Preferred source is auth_config.protected_resource_metadata; these attributes
        # remain for back-compat and for deployments that configure Entra IDs directly.
        # Resolution order: auth_config validator → ServerConfig → environment variable.
        #
        # Reading private validator attributes is a deprecated legacy convention, kept
        # for third-party validators written against it. Probed symmetrically so a
        # validator exposing only one of the two cannot raise or be partially ignored.
        self.entra_client_id: Optional[str] = getattr(auth_config.token_validator, "_client_id", None)
        self.entra_tenant_id: Optional[str] = getattr(auth_config.token_validator, "_tenant_id", None)
        if not self.entra_client_id:
            self.entra_client_id = server_config.entra_client_id or os.getenv("ENTRA_CLIENT_ID")
        if not self.entra_tenant_id:
            self.entra_tenant_id = server_config.entra_tenant_id or os.getenv("ENTRA_TENANT_ID")

        self._warn_if_oauth_metadata_unresolvable()

        self.max_timeout = server_config.max_timeout
        self.default_timeout = min(server_config.default_timeout, self.max_timeout)

        # Resolution: ServerConfig overrides env var; env var provides deployment default.
        if server_config.output_truncation_threshold is not None:
            self.output_truncation_threshold = server_config.output_truncation_threshold
        else:
            env_threshold = os.getenv("CODE_OUTPUT_TRUNCATION_THRESHOLD", "50000")
            normalized = env_threshold.strip().replace("_", "")
            try:
                parsed = int(normalized)
                if parsed < 0:
                    raise ValueError("threshold must be >= 0")
                self.output_truncation_threshold = parsed
            except ValueError:
                LOGGER.warning(
                    "Invalid CODE_OUTPUT_TRUNCATION_THRESHOLD=%r; using default 50000",
                    env_threshold,
                )
                self.output_truncation_threshold = 50_000

        self.working_dir = working_dir
        self._python_executable: Optional[Path] = None
        self._environment_init_lock = asyncio.Lock()
        self._environment_ready = False
        self._wildcard_exports_task: asyncio.Task | None = None
        self._kernel_wildcard_exports: dict[str, set[str]] = {}

        # Best-effort activity publisher (silent no-op when ACTIVITY_UI_URL is unset).
        from .activity_publisher import ActivityPublisher

        self.activity_publisher = ActivityPublisher(
            server_name=server_config.name,
            session_owner=lambda session_id: self.session_manager.get_session(session_id).user_identity,
            job_owner=lambda session_id, job_id: self.session_manager.get_background_job_owner(
                job_id, session_id=session_id
            ),
        )

        self.mcp = FastMCP(
            f"{server_config.name}-executor",
            instructions=server_config.server_description or server_config.description,
        )

        # AssetResolutionMiddleware resolves tagged asset references before Pydantic validation.
        self.mcp.add_middleware(AssetResolutionMiddleware(self))

        self._setup_tools()

    def _configure_catalog_sessions(self) -> None:
        """Compose catalog resolution around the existing session manager factory."""
        from agora_workbench.data_lake import ResourceOwnership

        from .catalog_integration import SessionCredential
        from .data_access.manager import _catalog_integration_data_manager

        assert self.catalog is not None
        existing_factory = self.session_manager.config.data_manager_factory

        def catalog_data_manager_factory(context):
            binding = self.catalog.bind_session(context, execution_references=existing_factory is None)
            custom_extensions = {}
            catalog_fetchers = []
            fetchers_transferred = False
            credential = None
            manager = None
            try:
                catalog_fetchers = self.catalog.create_fetchers(context)
                if existing_factory is None:
                    credential_factory = self.auth_config.credential_provider_factory
                    if credential_factory is not None:
                        credential = SessionCredential(
                            credential_factory(context.user_token),
                            provider_factory=credential_factory,
                        )
                        binding.add_owned_resource(credential)
                        binding.add_context_refresher(credential.prepare_context_refresh)
                    manager = _catalog_integration_data_manager(
                        credential=credential,
                        credential_ownership=ResourceOwnership.BORROWED,
                        artifact_resolver=binding.resolver,
                        extra_fetchers=catalog_fetchers,
                    )
                    fetchers_transferred = True

                    def prepare_cache_invalidation(_context):
                        return lambda: manager.invalidate_cache_entries(artifact_id_prefix="catalog-v1:")

                    binding.add_context_refresher(prepare_cache_invalidation)
                else:
                    custom_result = existing_factory(context)
                    if isinstance(custom_result, SessionResources):
                        manager = custom_result.data_manager
                        custom_extensions = dict(custom_result.extensions)
                    else:
                        manager = custom_result
                    if manager is None or not callable(getattr(manager, "cleanup", None)):
                        validation_error = TypeError(
                            "SessionConfig.data_manager_factory must return a data manager instance "
                            "with a cleanup() method."
                        )
                        raise validation_error
                    if "catalog" in custom_extensions:
                        collision = ValueError(
                            "SessionConfig.data_manager_factory extensions cannot use the reserved 'catalog' key."
                        )
                        raise collision
                    bind_catalog_resolver = getattr(manager, "bind_catalog_resolver", None)
                    if callable(bind_catalog_resolver):
                        bind_catalog_resolver(binding.resolver, fetchers=tuple(catalog_fetchers))
                        fetchers_transferred = True
                        binding.execution_references = True
                    elif catalog_fetchers:
                        raise TypeError(
                            "Catalog fetcher_factory requires a custom data manager that implements "
                            "bind_catalog_resolver(..., fetchers=...)."
                        )
                    if binding.execution_references:
                        invalidate_cache_entries = getattr(manager, "invalidate_cache_entries", None)
                        if not callable(invalidate_cache_entries):
                            raise TypeError(
                                "Data managers that support catalog execution references must define "
                                "invalidate_cache_entries()."
                            )

                        def prepare_custom_cache_invalidation(_context):
                            def invalidate_catalog_cache() -> None:
                                invalidate_cache_entries(artifact_id_prefix="catalog-v1:")

                            return invalidate_catalog_cache

                        binding.add_context_refresher(prepare_custom_cache_invalidation)
            except BaseException as exc:
                if not fetchers_transferred:
                    for fetcher in catalog_fetchers:
                        binding.schedule_resource_cleanup(fetcher)
                if existing_factory is None:
                    if manager is not None:
                        cleanup_error = self.session_manager.rollback_factory_resources(manager, {})
                        if cleanup_error is not None:
                            exc.add_note(f"Catalog data manager rollback also failed: {cleanup_error!r}")
                    elif credential is not None:
                        binding.schedule_resource_cleanup(credential)
                elif manager is not None or custom_extensions:
                    cleanup_error = self.session_manager.rollback_factory_resources(manager, custom_extensions)
                    if cleanup_error is not None:
                        exc.add_note(f"Data manager factory rollback also failed: {cleanup_error!r}")
                try:
                    binding.cleanup()
                except Exception as cleanup_error:
                    exc.add_note(f"Catalog binding rollback also failed: {cleanup_error}")
                raise
            return SessionResources(manager, {**custom_extensions, "catalog": binding})

        self.session_manager.config.data_manager_factory = catalog_data_manager_factory

    # ========================================================================
    # Environment Building
    # ========================================================================

    async def _ensure_environment(self):
        """Initialize interpreter, metadata and assets once; interrupted attempts can retry."""
        async with self._environment_init_lock:
            if self._environment_ready:
                return

            config = self.server_config

            expected_python = config.get_python_path()
            build_marker = config.get_build_dir() / ".env_build_complete"
            environment_complete = expected_python.exists() and (config.type != "uv" or build_marker.exists())
            if environment_complete:
                self._python_executable = expected_python
                LOGGER.info(f"Found existing environment: {self._python_executable}")
            elif config.auto_build:
                # Build environment if auto_build is enabled
                LOGGER.info(f"Building {config.type} environment: {config.name}")
                await self._build_environment(config)
                self._python_executable = config.get_python_path()
                LOGGER.info(f"Environment built successfully: {self._python_executable}")
            else:
                raise RuntimeError(
                    f"Python environment not found or incomplete at {expected_python} and auto_build is disabled. "
                    f"Either build the environment manually or set auto_build=True in ServerConfig."
                )

            if self._wildcard_exports_task is None or self._wildcard_exports_task.cancelled():
                self._wildcard_exports_task = asyncio.create_task(
                    asyncio.to_thread(execution_defaults._read_kernel_wildcard_exports, str(self._python_executable))
                )
                self._wildcard_exports_task.add_done_callback(
                    lambda task: task.exception() if not task.cancelled() else None
                )
            try:
                # Cancellation leaves the in-flight probe available to the next initializer.
                wildcard_exports = (await asyncio.shield(self._wildcard_exports_task)) or {}
            except Exception:
                self._wildcard_exports_task = None
                raise

            # Provision large assets before declaring the environment ready.
            if config.assets and config.auto_provision:
                await asset_provisioner.provision_assets(config)
            self._kernel_wildcard_exports = wildcard_exports
            self._environment_ready = True
            self._wildcard_exports_task = None

    async def _build_environment(self, config: ServerConfig):
        """Build the Python environment based on config."""
        build_dir = config.get_build_dir()

        # Write dependency file to the parent directory
        parent_dir = build_dir.parent
        parent_dir.mkdir(parents=True, exist_ok=True)

        # Write dependency file content to disk
        if config.type == "conda":
            filename = "environment.yml"
        elif config.type == "uv":
            filename = "requirements.txt"
        elif config.type == "pip":
            filename = "requirements.txt"
        else:
            filename = "requirements.txt"

        dep_file_path = parent_dir / filename
        dep_file_path.write_text(config.dependency_file)
        LOGGER.info(f"Wrote dependency file to {dep_file_path}")

        LOGGER.info(f"Building {config.type} environment in {build_dir}")

        if config.type == "uv":
            await self._build_uv_environment(config)
        elif config.type == "conda":
            await self._build_conda_environment(config)
        elif config.type == "pip":
            await self._build_pip_environment(config)
        else:
            raise ValueError(f"Unsupported environment type: {config.type}")

    async def _build_uv_environment(self, config: ServerConfig):
        """Build environment using uv."""
        await environment_builders.build_uv_environment(config)

    async def _build_conda_environment(self, config: ServerConfig):
        """Build environment using conda."""
        await environment_builders.build_conda_environment(config)

    async def _build_pip_environment(self, config: ServerConfig):
        """Build environment using Python venv + pip."""
        await environment_builders.build_pip_environment(config)

    async def warm(self) -> None:
        """Pre-initialize the execution environment without serving requests.

        Call this during Docker builds or process startup to avoid cold-start
        latency. It prepares the Python environment, provisions assets according
        to the ServerConfig (e.g. when auto_provision is enabled), and registers
        the execution kernel.
        """
        LOGGER.info(f"Warming environment: {self.server_config.name}")
        await self._ensure_environment()
        await self._register_kernel(kernel_name=self.kernel_name)
        LOGGER.info(f"✓ Environment '{self.server_config.name}' is warm and ready.")

    def main(self, *, default_host: str = "127.0.0.1", default_port: int = 8000) -> None:
        """CLI entrypoint that handles ``--warm``, ``--host``, and ``--port``.

        Call this from your server's ``if __name__ == "__main__"`` block to get
        standard flag handling without manual ``sys.argv`` parsing::

            server = MyDomainServer(...)
            server.main()

        Flags:
            --warm          Pre-initialize the environment and exit (no HTTP server).
            --host HOST     Bind address (default: default_host, or HOST env var).
            --port PORT     Bind port (default: default_port, or PORT env var).
            --allow-unauthenticated-remote
                            Permit open/no-op auth on a non-loopback bind.
            --no-allow-unauthenticated-remote
                            Disable an acknowledgement inherited from the environment.
        """
        import argparse

        from agora_workbench.base import ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR

        parser = argparse.ArgumentParser(
            description=f"{self.server_config.name} — CodeExecutionServer",
        )
        parser.add_argument(
            "--warm",
            action="store_true",
            help="Pre-initialize the environment and exit without starting the server.",
        )
        env_host = os.getenv("HOST")
        env_port = os.getenv("PORT")
        try:
            port_default = int(env_port) if env_port else default_port
        except ValueError:
            parser.error(f"Invalid PORT env var: {env_port!r} (must be an integer).")
        allow_remote_raw = os.getenv(ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR, "")
        normalized_allow_remote = allow_remote_raw.strip().lower()
        if normalized_allow_remote in {"", "0", "false", "no", "off"}:
            allow_remote_default = False
        elif normalized_allow_remote in {"1", "true", "yes", "on"}:
            allow_remote_default = True
        else:
            parser.error(
                f"Invalid {ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR}={allow_remote_raw!r} "
                "(expected one of: 1, true, yes, on, 0, false, no, off)."
            )

        parser.add_argument(
            "--host",
            default=env_host or default_host,
            help=f"Bind address (default: {default_host}, or HOST env var).",
        )
        parser.add_argument(
            "--port",
            type=int,
            default=port_default,
            help=f"Bind port (default: {default_port}, or PORT env var).",
        )
        parser.add_argument(
            "--allow-unauthenticated-remote",
            action=argparse.BooleanOptionalAction,
            default=allow_remote_default,
            help=(
                "Allow no-op/open authentication on a non-loopback bind. "
                f"Defaults from {ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR}; use the --no- form to override it."
            ),
        )
        args = parser.parse_args()

        if args.warm:
            asyncio.run(self.warm())
        else:
            asyncio.run(
                self.run_http(
                    host=args.host,
                    port=args.port,
                    allow_unauthenticated_remote=args.allow_unauthenticated_remote,
                )
            )

    # ========================================================================
    # Optional hooks - can be overridden by subclasses
    # ========================================================================

    def get_tool_name(self) -> str:
        """Get the MCP tool name. Override to customize."""
        return f"execute_{self.server_config.name}_code"

    def public_url(self) -> str:
        """Best-effort base URL for outbound references (e.g. download links).

        Falls back to ``http://localhost:<port>`` when called before
        :meth:`run_http` has stashed the bind host/port.  Callers that need
        the real externally-visible URL (containerized deployments behind a
        proxy / Ingress) should set ``SERVER_PUBLIC_URL`` instead — that env
        var takes precedence wherever this method is consulted.
        """
        host = getattr(self, "_bind_host", None) or "localhost"
        port = getattr(self, "_bind_port", None) or 8000
        # 0.0.0.0 is a bind address, not a reachable one.  Map it back to
        # localhost for outward-facing URLs; for non-localhost deployments
        # the operator should set SERVER_PUBLIC_URL explicitly.
        if host == "0.0.0.0":
            host = "localhost"
        return f"http://{host}:{port}"

    def preprocess_code(self, code: str) -> str:
        """
        Preprocess code before execution.

        Override to add imports, setup code, or modify the input.
        """
        return code

    # blacklists for default code validation tool
    _BLOCKED_FS_CALLS = execution_defaults._BLOCKED_FS_CALLS
    _BLOCKED_DANGEROUS_CALLS = execution_defaults._BLOCKED_DANGEROUS_CALLS
    _BLOCKED_MODULES = execution_defaults._BLOCKED_MODULES
    _ALLOWED_PATH_PREFIXES = execution_defaults._ALLOWED_PATH_PREFIXES

    def validate_code(self, code: str) -> tuple[bool, "Optional[str]"]:
        """
        Validate user-provided code before execution.
        This is a thin instance-method wrapper around the default implementation
        in `execution_defaults.validate_code`, which expects `self` as its first
        argument.

        Override to adjust behavior. Async execution handlers invoke this
        synchronous hook in a worker thread with the request context copied.
        """
        return execution_defaults.validate_code(self, code)

    def postprocess_result(self, result: CodeExecutionResult) -> CodeExecutionResult:
        """
        Postprocess execution result.

        Override to filter output, add metadata, or modify the result.
        """
        return result

    def _truncate_output_if_needed(self, result: CodeExecutionResult) -> CodeExecutionResult:
        """Truncate stdout/stderr if they exceed ``output_truncation_threshold``.

        When either stream is larger than the configured threshold, the excess
        content is removed and a guidance notice is appended that instructs the
        LLM to inspect large objects server-side (e.g. via targeted print
        statements or variable inspection) rather than pulling the full output
        through the MCP interface into the agent context.

        Args:
            result: The execution result to potentially truncate.

        Returns:
            The original result unchanged when both streams are within the
            threshold, or a new result with truncated streams and appended
            guidance notices.
        """
        threshold = self.output_truncation_threshold
        if threshold <= 0:
            return result

        _TRUNCATION_GUIDANCE = (
            " Store large results in variables and use targeted inspection "
            "(e.g. ``print(result[:200])``, ``len(result)``, ``type(result)``) "
            "to examine objects server-side without transferring the full output "
            "through the MCP interface."
        )

        new_stdout = result.stdout
        new_stderr = result.stderr

        if len(result.stdout) > threshold:
            notice = (
                f"\n[OUTPUT TRUNCATED: {len(result.stdout):,} characters exceeded the "
                f"{threshold:,} character limit.{_TRUNCATION_GUIDANCE}]"
            )
            new_stdout = result.stdout[:threshold] + notice
            LOGGER.info(
                "stdout truncated from %d to %d characters (threshold=%d)",
                len(result.stdout),
                len(new_stdout),
                threshold,
            )

        if len(result.stderr) > threshold:
            # Keep head + tail for stderr so Python tracebacks (which appear at
            # the end) remain visible after truncation.
            half = threshold // 2
            head = result.stderr[:half]
            tail = result.stderr[-half:] if half > 0 else ""
            notice = (
                f"\n[STDERR TRUNCATED: {len(result.stderr):,} characters exceeded the "
                f"{threshold:,} character limit.{_TRUNCATION_GUIDANCE}]\n"
            )
            new_stderr = head + notice + tail
            LOGGER.info(
                "stderr truncated from %d to %d characters (threshold=%d)",
                len(result.stderr),
                len(new_stderr),
                threshold,
            )

        if new_stdout is result.stdout and new_stderr is result.stderr:
            return result

        return result.model_copy(update={"stdout": new_stdout, "stderr": new_stderr})

    # ========================================================================
    # Authentication helper methods
    # ========================================================================

    def _extract_user_identity(self, token_data: dict) -> Optional[str]:
        """
        Extract a unique user identity string from validated token claims.

        Delegates to ``self.auth_config.identity_extractor``.

        Args:
            token_data: Decoded JWT token claims dict.

        Returns:
            A unique identity string, or ``None`` when required claims are missing.
        """
        return self.auth_config.identity_extractor.extract(token_data)

    def _clear_auth_context(self):
        """
        Clear authentication context variables after request completes.

        This clears the token, claims, user identity, and MCP session ID from
        context vars to prevent leakage between requests. Called after tool
        execution completes (in finally blocks).
        """
        set_current_request_token(None)
        set_current_token_claims(None)
        set_current_user_identity(None)

    def _restore_auth_context_for_mcp_session(self, session_id: Optional[str]):
        """
        Restore authentication context from a stored MCP session.

        StreamableHTTP processes tool executions in background tasks that don't
        inherit the ContextVars from the original HTTP request handler. This method
        restores the auth context (token, claims, user identity) from the session
        that was created during the initial connection.

        Args:
            session_id: The MCP transport session ID to restore context from.
                       If None or session not found, context is not modified.
        """
        if not session_id:
            LOGGER.debug("No session_id provided, skipping auth context restore")
            return

        # Check if context is already set (e.g., in same task as auth middleware)
        if get_current_user_identity():
            LOGGER.debug("Auth context already set, skipping restore")
            return

        try:
            session = self.session_manager.get_session(session_id)
            # Restore auth context from session
            set_current_user_identity(session.user_identity)
            set_current_request_token(session.user_token)
            # Restore cached token claims only if they have a valid, non-expired exp claim
            token_claims = getattr(session, "token_claims", None)
            if isinstance(token_claims, dict):
                exp = token_claims.get("exp")
                # Only trust cached claims if they have a valid, non-expired exp claim
                if isinstance(exp, (int, float)) and exp > time.time():
                    set_current_token_claims(token_claims)
                else:
                    LOGGER.warning(
                        f"Cached token claims for session {session_id[:8]} have missing or expired 'exp'; "
                        "skipping claims restore. Token will be re-validated if needed."
                    )
            LOGGER.debug(f"Restored auth context from session {session_id[:8]}")
        except Exception as e:
            # Session not found or other error - this is expected for new sessions
            LOGGER.debug(f"Could not restore auth context from session {session_id}: {e}")

    # ========================================================================
    # MCP Tool Setup
    # ========================================================================

    def _setup_code_execution_tool(self) -> None:
        """
        Set up the code execution tool for this server instance.
        Delegates to `execution_defaults.setup_code_execution_tool`, passing
        this instance as the first argument.
        """
        # Build code execution tool
        execute_code_tool = execution_defaults.build_tool(self)

        # FastMCP derives parameter descriptions from the callable's docstring,
        # so resolve dynamic values before registration.
        execute_code_doc = inspect.cleandoc(execute_code_tool.__doc__ or "").format(max_timeout=self.max_timeout)
        execute_code_tool.__doc__ = execute_code_doc

        # Build tool description from the domain config description + the resolved function docstring.
        tool_catalog = self._build_tool_catalog_summary()
        tool_description = (
            self.server_config.description
            + "\n\n"
            + execute_code_doc
            + "\n\n"
            + execution_defaults._build_disallowed_actions_description(self)
        )
        if tool_catalog:
            tool_description += "\n\n" + tool_catalog
        if self.catalog is not None:
            tool_description += (
                "\n\nData catalog: use search_data to discover caller-authorized artifacts. "
                "When a result includes load_path, paste that exact tagged reference into this tool; "
                "the session-scoped resolver fetches it before execution. If load_path is absent, "
                "the current session's custom data manager or policy does not support catalog resolution."
            )
        self.mcp.tool(
            name=self.get_tool_name(),
            description=tool_description,
            output_schema=None,
        )(execute_code_tool)

        check_job_tool = execution_defaults.build_check_job_tool(self)
        self.mcp.tool(
            name=f"{self.server_config.name}_check_job",
            description=(
                "Check status/output for a background code-execution job. "
                "Jobs are created when execution_mode is 'async_only' or when "
                "'adaptive' mode promotes a long-running execution to background."
            ),
        )(check_job_tool)

    def _setup_tools(self) -> None:
        """Set up MCP tools using FastMCP decorators."""
        # Setup general code execution tool
        self._setup_code_execution_tool()

        # Register server-side search (search_{name}_tools) and workflow/skill
        # tools (plan_{name}_workflow, load_{name}_skill).  These remain useful
        # for skill-only / wrapper-less BYOA servers (e.g. earthscience), so
        # they are not gated on tool_registry.  Each helper guards internally.
        self._setup_search_tool()
        self._setup_workflow_planning_tools()

        # Setup session management meta tools (prefixed with server name for uniqueness)
        register_session_meta_tools(
            self.mcp,
            self.session_manager,
            name_prefix=self.server_config.name,
            inspector=self._inspect_session_payload,
        )

        # Setup batch-parallel execution tools.
        self._setup_parallel_execution_tools()

        # Setup unified send tool (replaces push_object + publish_artifact)
        self._setup_send_tool()

        if self.catalog is not None:
            from .catalog_integration import register_catalog_discovery_tools

            register_catalog_discovery_tools(self, self.catalog)

    async def get_data_lake_capabilities(self, session: "Session") -> tuple[Any, ...]:
        """Return caller-effective catalog capabilities for application adapters."""
        if self.catalog is None:
            return ()
        binding: "CatalogSessionBinding | None" = session.extensions.get("catalog")
        if binding is None:
            return ()
        snapshot = binding.snapshot()
        try:
            return await self.catalog.capabilities(snapshot)
        finally:
            snapshot.close()

    # ========================================================================
    # Session Management Helpers
    # ========================================================================

    async def _verify_session_ownership(self, session: "Session", request_token: Optional[str]) -> bool:
        """
        Verify that the caller is authorized to access this session.

        Security check to prevent session hijacking. Validates that:
        1. Request has a valid authentication token
        2. Token contains matching user identity for session (``oid@tid``)

        Sessions are user-owned resources: any caller presenting a valid token
        for this API with a user identity (``oid@tid``) that matches the session
        owner is authorized.  Environment-level isolation (unique
        ``ENTRA_CLIENT_ID``/``ENTRA_TENANT_ID`` per deployment) provides the
        boundary between environments.

        Args:
            session: Session to validate access for
            request_token: Authentication token from current request

        Returns:
            True if caller is authorized, False otherwise
        """
        if request_token is None:
            LOGGER.warning("Session access attempt without authentication token")
            return False

        try:
            # Get cached token claims from context (already validated by AuthMiddleware)
            token_data = get_current_token_claims()
            claims_validated_here = not token_data
            if not token_data:
                # No cached claims - validate token now (e.g., in tests or direct calls)
                LOGGER.debug("Token claims not in context, validating token for ownership check")
                token_data = await self.validate_token(request_token)
            else:
                LOGGER.debug(f"Using cached token claims for ownership check (keys: {list(token_data.keys())})")

            # caller_app_id is captured for logging purposes only; app-level
            # allowlisting is not enforced — authorization is based solely on
            # token validity and matching user identity (oid@tid).
            caller_app_id = token_data.get("appid") or token_data.get("azp")

            # Verify user identity matches session
            # Extract composite user identity (oid@tid) from token
            token_user_id = self._extract_user_identity(token_data)

            if not token_user_id:
                LOGGER.warning("Token missing user identity claims (oid/sub and/or tid)")
                return False

            if token_user_id != session.user_identity:
                LOGGER.warning(
                    f"User identity mismatch: token user {token_user_id} "
                    f"doesn't match session user {session.user_identity} "
                    f"for session {session.session_id}"
                )
                return False

            if claims_validated_here:
                set_current_token_claims(token_data)
            LOGGER.debug(
                f"Session {session.session_id} access authorized for app {caller_app_id or 'delegated'} "
                f"(user: {session.user_identity})"
            )
            return True

        except Exception as e:
            LOGGER.error(
                f"Session ownership verification failed with {type(e).__name__}: {e}",
                exc_info=True,
            )
            return False

    @staticmethod
    def _max_sessions_error_payload(error: MaxSessionsReachedError) -> dict[str, Any]:
        """Build a typed, user-facing payload for session-capacity failures."""
        return {
            "success": False,
            "error_type": "max_sessions_reached",
            "error": str(error),
            "status_code": 429,
        }

    @staticmethod
    def _is_max_sessions_http_error(error: HTTPException) -> bool:
        """Whether an HTTPException represents the typed max-sessions failure."""
        return error.status_code == 429 and isinstance(error.detail, dict)

    @staticmethod
    def _refresh_session_token(session: "Session") -> None:
        """Update the session's stored token with the fresh token from the current request.

        Tokens issued by the identity provider expire (typically within minutes).
        The session captures a token at creation time, but subsequent requests
        carry a fresh token set by the authentication middleware in
        :func:`get_current_request_token`.  This helper propagates that fresh
        token into the session so that downstream code (object transfer, data
        access, kernel environment) always uses a valid credential.

        When the token changes the cached ``token_claims`` are also replaced
        with the claims from the current request context so that they stay
        consistent with the stored bearer token.

        The catalog-created manager refreshes its token-bound credential
        provider in place. A custom `SessionConfig.data_manager_factory` is not
        rebuilt, so a custom manager needing the current token should read it
        via `get_current_request_token()` at use time rather than caching it.
        """
        fresh_token = get_current_request_token()
        if fresh_token and fresh_token != session.user_token:
            # Keep token_claims in sync so cached claims match the new token.
            fresh_claims = get_current_token_claims()
            refreshed_claims = fresh_claims if fresh_claims is not None else session.token_claims
            catalog_binding = session.extensions.get("catalog")
            refresh_context = getattr(catalog_binding, "refresh_context", None)
            if callable(refresh_context):
                refresh_context(
                    SessionContext(
                        session_id=session.session_id,
                        user_identity=session.user_identity,
                        user_token=fresh_token,
                        token_claims=refreshed_claims,
                        session_type=session.session_type,
                        metadata=session.metadata,
                    )
                )
            session.user_token = fresh_token
            session.token_claims = refreshed_claims
            LOGGER.debug(f"Refreshed token for session {session.session_id[:8]}")

    async def _get_existing_session(self, session_id: str) -> "Session":
        """Load an existing execution session after validating caller ownership.

        Unlike transport-session lookup, this method never creates a session.
        It is used for explicit cross-agent reconnection, where a stale or
        invalid ID must fail instead of becoming a new empty kernel.
        """
        session = self.session_manager.get_session(session_id)
        request_token = get_current_request_token()
        if not await self._verify_session_ownership(session, request_token):
            raise PermissionError(f"Not authorized to access session {session_id}.")

        self._refresh_session_token(session)
        return session

    async def _get_or_create_session(self, tool_name: str, session_id: Optional[str] = None) -> "Session":
        """
        Get or create a session for tool execution.

        Prefers ContextVar-based session injection; otherwise auto-creates.
        User identity is extracted from the validated token in context.

        Args:
            tool_name: Name of the tool requesting the session (for logging)
            session_id: Optional session ID from transport

        Returns:
            Session object (existing or newly created)
        """
        # Get user identity from validated token claims in context
        user_identity = get_current_user_identity()
        user_token = get_current_request_token()
        token_claims = get_current_token_claims() or {}

        if not user_identity:
            raise RuntimeError(
                "No user identity in context. This indicates authentication middleware failed or was bypassed."
            )

        if user_token is None:
            raise RuntimeError(
                "No user token in context. This indicates authentication middleware failed or was bypassed."
            )

        # If transport provided a session_id, prefer it deterministically.
        if session_id:
            try:
                session = self.session_manager.get_session(session_id)
            except ValueError:
                try:
                    self.session_manager.create_session(
                        data={},
                        user_identity=user_identity,
                        user_token=user_token,
                        metadata={"type": "mcp_connection"},
                        session_id=session_id,
                        token_claims=token_claims,
                    )
                except MaxSessionsReachedError as e:
                    raise HTTPException(status_code=429, detail=self._max_sessions_error_payload(e)) from e
                return self.session_manager.get_session(session_id)
            request_token = get_current_request_token()
            if not await self._verify_session_ownership(session, request_token):
                raise PermissionError(f"Not authorized to access session {session_id}.")
            self._refresh_session_token(session)
            return session

        # Prefer ContextVar-based session injection
        try:
            session = get_current_session()
            LOGGER.debug(f"Using session {session.session_id} from context for '{tool_name}'")
            self._refresh_session_token(session)
            return session
        except SessionNotFound:
            pass

        # No session found - client didn't provide session_id, so auto-create
        try:
            auto_session_id = self.session_manager.create_session(
                data={},
                user_identity=user_identity,
                user_token=user_token,
                metadata={"type": "auto_created", "tool": tool_name},
                token_claims=token_claims,
            )
        except MaxSessionsReachedError as e:
            raise HTTPException(status_code=429, detail=self._max_sessions_error_payload(e)) from e
        session = self.session_manager.get_session(auto_session_id)
        LOGGER.info(f"Auto-created session {auto_session_id} for '{tool_name}' (no session_id in request)")
        return session

    # ========================================================================
    # Code Execution
    # ========================================================================

    def _validate_execution_session(self, session: "Session") -> None:
        """Keep temporary batch workers out of independent execution paths."""
        if session.metadata.get("type") == "parallel_child":
            raise ValueError(
                f"Session {session.session_id} is reserved for parallel batch {session.metadata['batch_id']} "
                "and cannot accept additional execution or nested batches. "
                f"Use parent session {session.metadata['parent_session_id']} or a new session for follow-up work. "
                f"Retrieve batch results with {self.server_config.name}_check_batch; "
                "child sessions are closed when the terminal batch status is retrieved or the batch is cancelled."
            )

    async def get_python_executable(self) -> str:
        """
        Return the path to the Python interpreter for this environment.

        This will automatically build the environment if needed and build_environment=True.
        """
        if self._python_executable and self._environment_ready:
            return str(self._python_executable)

        await self._ensure_environment()

        if not self._python_executable:
            raise RuntimeError("Failed to determine Python executable path")

        return str(self._python_executable)

    async def _register_kernel(self, kernel_name: Optional[str] = None):
        """
        Register the Python environment as a Jupyter kernel.

        Args:
            kernel_name: Name to register the kernel under. Defaults to this
                server's isolated kernel name.
        """
        if not self._python_executable:
            raise RuntimeError("Python executable not set - build environment first")

        kernel_name = kernel_name or self.kernel_name

        # Resolve through Jupyter so this check uses the same configured data
        # directories as installation and kernel startup.
        kernel_dir_raw = KernelSpecManager().find_kernel_specs().get(kernel_name)
        if kernel_dir_raw:
            kernel_dir = Path(kernel_dir_raw)
            kernel_json = kernel_dir / "kernel.json"
            if kernel_json.exists():
                import shutil

                try:
                    spec = json.loads(kernel_json.read_text())
                    existing_python = spec.get("argv", [None])[0]
                    if existing_python == str(self._python_executable):
                        LOGGER.info(f"Kernel '{kernel_name}' already registered at {kernel_dir}")
                        return
                    LOGGER.info(
                        f"Kernel '{kernel_name}' exists but points to stale path "
                        f"({existing_python}); re-registering with {self._python_executable}"
                    )
                except (json.JSONDecodeError, IndexError):
                    LOGGER.warning(f"Kernel '{kernel_name}' has invalid spec; re-registering")

                # Remove stale spec so ipykernel install can write a fresh one
                shutil.rmtree(kernel_dir)

        LOGGER.info(f"Registering Jupyter kernel '{kernel_name}' with Python: {self._python_executable}")

        # Run ipykernel install command
        result = subprocess.run(
            [
                str(self._python_executable),
                "-m",
                "ipykernel",
                "install",
                "--user",
                "--name",
                kernel_name,
                "--display-name",
                f"Python ({self.server_config.name})",
            ],
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            LOGGER.error(f"Failed to register kernel: {result.stderr}")
            raise RuntimeError(f"Kernel registration failed: {result.stderr}")

        LOGGER.info(f"Kernel '{kernel_name}' registered successfully")
        LOGGER.debug(f"Kernel install output: {result.stdout}")

    async def _ensure_kernel_for_bootstrap(self, session_id: str) -> None:
        """Replace a dead kernel before consulting generation-keyed bootstrap state."""
        working_dir = getattr(self, "working_dir", None)
        await self.session_manager.ensure_kernel_for_session(
            session_id,
            working_dir=str(working_dir) if working_dir else None,
        )

    async def _inject_tool_proxies(self, session_id: str) -> None:
        """
        Inject instrumented tool proxy functions into the kernel for a session.

        This is idempotent — injection state is recorded against the session's
        current *kernel generation*, so repeated calls against a live kernel
        are no-ops, while a kernel that has been restarted (idle cleanup,
        timeout recovery, explicit session close) is re-injected rather than
        being left without the proxy helpers.
        """
        if not self.tool_registry or not self.tool_registry.tools:
            return

        await self._ensure_kernel_for_bootstrap(session_id)

        if self.session_manager.is_kernel_bootstrapped(session_id, KERNEL_BOOTSTRAP_TOOL_PROXIES):
            return

        LOGGER.info(f"Injecting tool proxies into session {session_id}")

        # 1. Inject tracing infrastructure (ToolCallLog class)
        infra_code = generate_tracing_infrastructure_code()
        infra_result = await self._execute_code(infra_code, timeout=30)
        if not infra_result.success:
            LOGGER.error(f"Failed to inject tracing infrastructure: {infra_result.error}")
            raise RuntimeError(f"Tool proxy injection failed (infrastructure): {infra_result.error}")

        # 2. Inject tool proxy functions
        proxy_code = generate_tool_proxies(self.tool_registry)
        proxy_result = await self._execute_code(proxy_code, timeout=30)
        if not proxy_result.success:
            LOGGER.error(f"Failed to inject tool proxies: {proxy_result.error}")
            raise RuntimeError(f"Tool proxy injection failed (proxies): {proxy_result.error}")

        # 3. Inject list_tools() helper
        list_tools_code = generate_list_tools_code(self.tool_registry)
        list_result = await self._execute_code(list_tools_code, timeout=30)
        if not list_result.success:
            LOGGER.error(f"Failed to inject list_tools: {list_result.error}")
            raise RuntimeError(f"Tool proxy injection failed (list_tools): {list_result.error}")

        self.session_manager.mark_kernel_bootstrapped(session_id, KERNEL_BOOTSTRAP_TOOL_PROXIES)
        LOGGER.info(f"Successfully injected {len(self.tool_registry.tools)} tool proxies into session {session_id}")

    def _tool_tracing_active(self, session_id: Optional[str]) -> bool:
        """Whether the session's current kernel has live, traceable tool proxies.

        Guards the trace-flush step: the kernel-side ``ToolCallLog`` only
        exists while the proxies injected into *this* kernel generation are
        still resident, so a rebuilt kernel reports no active tracing until
        :meth:`_inject_tool_proxies` runs against it again.
        """
        if not self.tool_registry or not self.tool_registry.tools or not session_id:
            return False
        return self.session_manager.is_kernel_bootstrapped(session_id, KERNEL_BOOTSTRAP_TOOL_PROXIES)

    async def _execute_code(self, code: str, timeout: int) -> CodeExecutionResult:
        """
        Execute code in the environment's Python interpreter.

        Args:
            code: Python code to execute
            timeout: Execution timeout in seconds

        Returns:
            CodeExecutionResult with stdout, stderr, return value, etc.
        """
        # Validate code
        is_valid, error_msg = await execution_defaults.validate_code_async(self, code)
        if not is_valid:
            return CodeExecutionResult(success=False, error=error_msg)

        # Preprocess code
        code = self.preprocess_code(code)

        # Get session from ContextVar for kernel execution.
        session = get_current_session()
        session_id = session.session_id
        LOGGER.debug(f"Using session {session_id} for kernel execution")

        # Execute in Jupyter kernel
        try:
            start_time = time.monotonic()
            working_dir_str = str(self.working_dir) if self.working_dir else None
            stdout, stderr, success, displays, artifacts = await self.session_manager.execute_code_for_session(
                session_id=session_id, code=code, timeout=timeout, working_dir=working_dir_str
            )
            execution_time = time.monotonic() - start_time

            result = CodeExecutionResult(
                stdout=stdout,
                stderr=stderr,
                execution_time=execution_time,
                success=success,
                error=None if success else "Kernel execution failed",
                displays=displays,
                artifacts=artifacts,
            )

            result = self.postprocess_result(result)
            return result

        except Exception as e:
            LOGGER.error(f"Kernel execution error: {e}", exc_info=True)
            return CodeExecutionResult(success=False, error=f"Kernel execution failed: {e}", execution_time=0.0)

    async def _execute_code_background(self, code: str, timeout: int) -> dict[str, Any]:
        """
        Submit code for background execution in the session's current kernel.

        Returns:
            Dict with job_id/status/session_id
        """
        is_valid, error_msg = await execution_defaults.validate_code_async(self, code)
        if not is_valid:
            raise ValueError(error_msg)

        code = self.preprocess_code(code)
        session = get_current_session()
        session_id = session.session_id
        working_dir_str = str(self.working_dir) if self.working_dir else None
        result = await self.session_manager.start_background_execution_for_session(
            session_id=session_id, code=code, timeout=timeout, working_dir=working_dir_str
        )
        return result

    async def _execute_code_with_promotion(
        self, code: str, timeout: int, promotion_threshold_s: float
    ) -> "CodeExecutionResult | dict[str, Any]":
        """Execute code synchronously, promoting to a background job if it exceeds the threshold.

        Returns:
            CodeExecutionResult when execution completes within the threshold.
            dict (job handle with ``promoted=True``) when promoted to background.
        """
        # Validate and preprocess, matching the sync/background paths
        is_valid, error_msg = await execution_defaults.validate_code_async(self, code)
        if not is_valid:
            return CodeExecutionResult(success=False, error=error_msg)

        code = self.preprocess_code(code)

        session = get_current_session()
        session_id = session.session_id
        working_dir_str = str(self.working_dir) if self.working_dir else None

        start_time = time.monotonic()
        result = await self.session_manager.start_promoted_execution_for_session(
            session_id=session_id,
            code=code,
            timeout=timeout,
            promotion_threshold_s=promotion_threshold_s,
            working_dir=working_dir_str,
        )

        if isinstance(result, dict):
            # Promoted to background — return the job handle as-is
            return result

        # Completed within threshold — convert the tuple to CodeExecutionResult
        execution_time = time.monotonic() - start_time
        stdout, stderr, success, displays, artifacts = result
        execution_result = CodeExecutionResult(
            stdout=stdout,
            stderr=stderr,
            execution_time=execution_time,
            success=success,
            error=None if success else "Kernel execution failed",
            displays=displays,
            artifacts=artifacts,
        )
        execution_result = self.postprocess_result(execution_result)

        # Flush tool-call trace records, matching the sync path
        if self._tool_tracing_active(session.session_id if session else None):
            try:
                trace_result = await self._execute_code(FLUSH_SNIPPET, timeout=10)
                if trace_result.success and trace_result.stdout:
                    raw_calls = json.loads(trace_result.stdout.strip())
                    execution_result.tool_calls = [ToolCallRecord(**record) for record in raw_calls]
            except Exception as e:
                LOGGER.warning(f"Failed to extract tool call trace: {e}")

        return self._truncate_output_if_needed(execution_result)

    async def _execute_code_with_tracing(self, code: str, timeout: int) -> CodeExecutionResult:
        """
        Execute code and extract tool-call trace records from the kernel.

        Runs the agent's code, then flushes the kernel-side ToolCallLog
        to harvest structured tool-call records. The records are attached
        to the CodeExecutionResult.tool_calls field.

        Args:
            code: Python code to execute
            timeout: Execution timeout in seconds

        Returns:
            CodeExecutionResult with tool_calls populated from kernel trace log
        """
        # Run the agent's code
        result = await self._execute_code(code, timeout)

        # Only attempt trace extraction if the tool registry exists
        # and proxies are live in the current kernel (otherwise no tools to trace)
        session = get_current_session()
        if self._tool_tracing_active(session.session_id if session else None):
            try:
                trace_result = await self._execute_code(FLUSH_SNIPPET, timeout=10)
                if trace_result.success and trace_result.stdout:
                    raw_calls = json.loads(trace_result.stdout.strip())
                    result.tool_calls = [ToolCallRecord(**record) for record in raw_calls]
                    if result.tool_calls:
                        LOGGER.info(f"Extracted {len(result.tool_calls)} tool call(s) from execution")
            except Exception as e:
                LOGGER.warning(f"Failed to extract tool call trace: {e}")
                # Non-fatal — the code execution itself succeeded/failed independently

        return self._truncate_output_if_needed(result)

    def _build_tool_catalog_summary(self) -> str:
        """Build a summary of available tools for the execute_code description."""
        if not self.tool_registry or not self.tool_registry.tools:
            return ""

        lines = ["Available tool functions (call directly in your code):"]
        for td in self.tool_registry.tools:
            sig_parts = []
            for p in td.required_parameters:
                sig_parts.append(f"{p.name}: {p.type.__name__}")
            for p in td.optional_parameters:
                sig_parts.append(f"{p.name}: {p.type.__name__} = {p.default!r}")
            sig = ", ".join(sig_parts)
            lines.append(f"  - {td.name}({sig}): {td.description}")
        lines.append("")
        lines.append("Call list_tools() in your code for full signatures and documentation.")
        return "\n".join(lines)

    def _build_tool_infos(self) -> "list[Any]":
        """Convert the server's :class:`~tool_registry.ToolRegistry` entries to
        :class:`~code_execution.tools.tool_search.ToolInfo` objects suitable for indexing.

        Returns an empty list when no tool registry is configured.
        """
        from agora_workbench.code_execution.tools.tool_search import ToolInfo

        if not self.tool_registry:
            return []

        server_name = self.server_config.name

        # Load state→affordance phrases from the states passed to the server.
        state_aff_lookup: dict[str, list[str]] = dict(self._state_affordances)

        infos: list[ToolInfo] = []
        for td in self.tool_registry.tools:
            # Merge state-derived affordances (from produced states) with tool-specific ones.
            aff: list[str] = []
            seen_aff: set[str] = set()
            for state_token in sorted(td.state_transition.produces):
                for phrase in state_aff_lookup.get(state_token, []):
                    key = phrase.strip().lower()
                    if key not in seen_aff:
                        seen_aff.add(key)
                        aff.append(phrase)
            for phrase in td.affordances:
                key = phrase.strip().lower()
                if key not in seen_aff:
                    seen_aff.add(key)
                    aff.append(phrase)

            infos.append(
                ToolInfo(
                    name=td.name,
                    description=td.description,
                    server_name=server_name,
                    affordances=tuple(aff),
                    state_requires=tuple(sorted(td.state_transition.requires)),
                    state_produces=tuple(sorted(td.state_transition.produces)),
                )
            )
        return infos

    def _setup_search_tool(self) -> None:
        """Register ``search_{name}_tools`` as an MCP tool on this server.

        Builds a search index at startup over the server's own tool catalog
        (from :attr:`tool_registry`) and any discoverable skills.  The index
        is shared across all sessions and rebuilt on each server restart.

        The registered tool is named ``search_{server_name}_tools`` so that
        agents can distinguish catalogs when connected to multiple servers.
        """
        from agora_workbench.code_execution.tools.tool_search import ToolSearchResult
        from agora_workbench.code_execution.tools import create_tool_search_backend

        server_name = self.server_config.name
        tool_name = f"search_{server_name}_tools"

        tool_infos = self._build_tool_infos()

        # Use skills passed to the server constructor.
        skills_dicts = [
            {"name": s.name, "description": s.description, "domain": s.domain, "states": s.states} for s in self.skills
        ]

        if not tool_infos and not skills_dicts:
            LOGGER.debug(
                "No tools or skills to index for '%s'; skipping search_%s_tools registration.",
                server_name,
                server_name,
            )
            return

        if self._custom_tool_search_backend is not None:
            backend = self._custom_tool_search_backend
        else:
            backend = create_tool_search_backend(
                backend_type=self.server_config.tool_search_backend,
            )
        backend.index(tools=tool_infos, skills=skills_dicts, server_name=server_name)
        self._tool_search_backends.append(backend)

        LOGGER.info(
            "Server-side tool search index built for '%s' with %d tools and %d skills",
            server_name,
            len(tool_infos),
            len(skills_dicts),
        )

        async def search_server_tools(
            query: str, top: int = 5, category: str = "all", ctx: Optional[Context] = None
        ) -> str:
            """Search this server's tool and skill catalog by name or description.

            Use this tool to discover domain tools and skills. Results are
            grouped by type. Skills must be loaded via ``load_{name}_skill``
            before use; tools can be called directly.

            Args:
                query: Natural-language description or tool/skill name to search for.
                    Pass an empty string with ``top=999`` to retrieve the full
                    catalog.
                top: Maximum number of results to return per category (default 5).
                category: Filter results — ``"all"`` (default), ``"tools"``, or
                    ``"skills"``.

            Returns:
                JSON object with ``tools`` and ``skills`` arrays. Each result
                contains ``name``, ``server_name``, ``description``, ``type``,
                ``to_access``, ``score``, ``state_requires``, and ``state_produces``.
            """
            LOGGER.info(
                "search_%s_tools called with query=%r top=%d category=%r",
                server_name,
                query,
                top,
                category,
            )
            session_id = None
            if ctx:
                try:
                    session_id = ctx.session_id
                except (RuntimeError, AttributeError):
                    # Session context may be unavailable in some execution paths;
                    # keep session_id as None and continue with the search request.
                    LOGGER.debug("Unable to resolve session_id from context", exc_info=True)
            # Validate category
            if category not in ("all", "tools", "skills"):
                return json.dumps({"error": f"Invalid category '{category}'. Must be 'all', 'tools', or 'skills'."})
            try:
                results: list[ToolSearchResult] = await backend.search(query, top, category=category)
                # Group results by type
                tools_list = [r.model_dump() for r in results if r.type == "tool"]
                skills_list = [r.model_dump() for r in results if r.type == "skill"]
                query_label = repr(query) if query else "'' (catalog)"
                self.activity_publisher.publish_nowait(
                    {
                        "type": "tool_search",
                        "description": (
                            f"search {query_label} → {len(tools_list)} tool(s), {len(skills_list)} skill(s)"
                        ),
                        "query": query,
                        "category": category,
                        "matched_tools": [t.get("name", "") for t in tools_list],
                        "matched_skills": [s.get("name", "") for s in skills_list],
                        "session_id": session_id,
                        "success": True,
                    }
                )
                payload: dict[str, Any] = {"tools": tools_list, "skills": skills_list}
                if not tools_list and not skills_list:
                    payload["hint"] = agent_guidance.no_results_hint("tools", query)
                return json.dumps(payload)
            except Exception as exc:
                LOGGER.error(
                    "search_%s_tools failed for query %r: %s",
                    server_name,
                    query,
                    exc,
                    exc_info=True,
                )
                self.activity_publisher.publish_nowait(
                    {
                        "type": "tool_search",
                        "description": f"search '{query}' failed: {type(exc).__name__}",
                        "query": query,
                        "category": category,
                        "session_id": session_id,
                        "success": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                return json.dumps({"tools": [], "skills": [], "error": f"{type(exc).__name__}: {exc}"})

        self.mcp.tool(
            name=tool_name,
            description=(
                f"Search {server_name} domain tools and skills by name or description. "
                f"Returns matching results grouped into 'tools' and 'skills' arrays. "
                f"Skills contain step-by-step workflow instructions — load them with "
                f"load_{server_name}_skill. Use category='skills' to find only skills, "
                f"or category='tools' for only tools."
            ),
        )(search_server_tools)

    def _setup_workflow_planning_tools(self) -> None:
        """Register ``plan_{name}_workflow`` and ``load_{name}_skill`` as MCP tools.

        ``plan_{name}_workflow`` is only registered when state-annotated tools
        exist (tools with ``state_requires`` or ``state_produces``).

        ``load_{name}_skill`` is registered whenever discoverable skills exist,
        regardless of whether the state graph is available.  This ensures
        skills found via ``search_{name}_tools`` can always be loaded.
        """
        from agora_workbench.code_execution.tools import (
            create_plan_workflow_descriptor,
        )

        server_name = self.server_config.name
        tool_infos = self._build_tool_infos()

        has_state_tools = any(t.state_requires or t.state_produces for t in tool_infos)

        # Register plan_{name}_workflow only when state-annotated tools exist.
        if has_state_tools:
            # Convert Skill objects to the dict format StateGraph expects
            skills_dicts = [
                {
                    "name": s.name,
                    "description": s.description,
                    "domain": s.domain,
                    "states": s.states,
                    "abs_path": s.path,
                }
                for s in self.skills
            ]
            pw_descriptor = create_plan_workflow_descriptor(
                server_name=server_name,
                tools=tool_infos,
                domain_name=server_name,
                skills=skills_dicts,
                state_descriptions={s.token: s.description for s in self.states if s.description},
            )
            _pw_func = pw_descriptor.func

            async def _plan_workflow(
                domain: str = "",
                mode: str = "overview",
                current_state: str = "",
                target_state: str = "",
                tool_name: str = "",
                ctx: Optional[Context] = None,
            ) -> str:
                """Plan and navigate domain workflow states."""
                session_id = None
                if ctx:
                    try:
                        session_id = ctx.session_id
                    except (RuntimeError, AttributeError):
                        # Some contexts may not expose session_id; leave session_id as None.
                        session_id = None
                result = await _pw_func(
                    domain=domain,
                    mode=mode,
                    current_state=current_state,
                    target_state=target_state,
                    tool_name=tool_name,
                )
                desc_bits = [f"mode={mode}"]
                if domain:
                    desc_bits.append(f"domain={domain}")
                if current_state or target_state:
                    desc_bits.append(f"{current_state or '?'}→{target_state or '?'}")
                if tool_name:
                    desc_bits.append(f"tool={tool_name}")
                self.activity_publisher.publish_nowait(
                    {
                        "type": "workflow_planned",
                        "description": "plan_workflow " + " ".join(desc_bits),
                        "domain": domain or None,
                        "mode": mode,
                        "current_state": current_state or None,
                        "target_state": target_state or None,
                        "tool_name": tool_name or None,
                        "session_id": session_id,
                        "success": True,
                    }
                )
                return result

            self.mcp.tool(
                name=pw_descriptor.name,
                description=pw_descriptor.description,
            )(_plan_workflow)

            LOGGER.info(
                "Registered plan_%s_workflow (%d state-annotated tools)",
                server_name,
                len([t for t in tool_infos if t.state_requires or t.state_produces]),
            )

        # Register load_{name}_skill whenever skills are available.
        if self.skills:
            # Build a name→content index from the Skill objects
            _skill_index = {s.name: s.content for s in self.skills}

            async def _load_skill(skill_name: str, ctx: Optional[Context] = None) -> str:
                """Load a skill by name."""
                session_id = None
                if ctx:
                    try:
                        session_id = ctx.session_id
                    except (RuntimeError, AttributeError):
                        pass

                content = _skill_index.get(skill_name)
                if content is None:
                    available = sorted(_skill_index.keys())
                    result = json.dumps({"error": f"Skill '{skill_name}' not found.", "available_skills": available})
                else:
                    result = content

                self.activity_publisher.publish_nowait(
                    {
                        "type": "skill_loaded",
                        "description": f"load_skill {skill_name}",
                        "skill_name": skill_name,
                        "session_id": session_id,
                        "success": content is not None,
                    }
                )
                return result

            ls_tool_name = f"load_{server_name}_skill"
            ls_description = (
                f"Load a {server_name} skill by name. Returns the full skill "
                f"markdown so you can follow its instructions. Use "
                f"plan_{server_name}_workflow or search_{server_name}_tools to "
                f"discover available skill names."
            )
            self.mcp.tool(name=ls_tool_name, description=ls_description)(_load_skill)

            LOGGER.info("Registered load_%s_skill (%d skills available)", server_name, len(self.skills))
        elif not has_state_tools:
            LOGGER.debug(
                "No state-annotated tools or skills found for '%s'; skipping workflow planning registration.",
                server_name,
            )

    def _load_peer_registry(self) -> "dict[str, str]":
        """Resolve the peer registry (name → base URL) for dynamic send destinations.

        Merges ``ServerConfig.peer_registry`` with the ``AGORA_PEER_REGISTRY`` env
        var (inline JSON or a path to a JSON file; env takes precedence). The
        server's own name is dropped — a server never sends to itself. Only names
        present here are reachable, so the operator keeps a single allow-list and
        the agent cannot push to arbitrary URLs.
        """
        registry: dict[str, str] = {str(k): str(v) for k, v in (self.server_config.peer_registry or {}).items()}

        raw = os.getenv("AGORA_PEER_REGISTRY", "").strip()
        if raw:
            try:
                if raw.startswith("{"):
                    env_map = json.loads(raw)
                else:
                    with open(raw, encoding="utf-8") as f:
                        env_map = json.load(f)
                if isinstance(env_map, dict):
                    registry.update({str(k): str(v) for k, v in env_map.items()})
                else:
                    LOGGER.warning("AGORA_PEER_REGISTRY is not a JSON object; ignoring")
            except (OSError, ValueError) as exc:
                LOGGER.warning("Failed to load AGORA_PEER_REGISTRY (%r): %s", raw, exc)

        registry.pop(self.server_config.name, None)
        return registry

    def _setup_send_tool(self) -> None:
        """Register the unified ``{name}_send`` MCP tool.

        This tool replaces both ``{name}_push_object`` (server-to-server) and
        ``{name}_publish_artifact`` (blob/gui/local export) with a single
        agent-facing tool that routes via ``destination_name`` on registered
        publishers.

        Architecture:
            1. Destination Router — matches ``to`` param to a publisher
            2. Materializer — resolves ``data_ref`` from kernel variable or output file
            3. Calls ``publisher.publish(local_path, name, session_id)``
        """
        from .data_access.publishers import (
            GuiPublisher as _GuiPub,
            ObjectTransferError as _ObjectTransferError,
            ServerPublisher as _ServerPub,
        )

        server = self
        tool_name = f"{self.server_config.name}_send"

        # Build destination enum from registered publishers and validate uniqueness.
        destination_names: list[str] = []
        for p in self._publishers:
            dn = p.destination_name
            if dn in destination_names:
                raise ValueError(
                    f"Duplicate publisher destination_name '{dn}' registered on server "
                    f"'{self.server_config.name}'. Each publisher must have a unique "
                    f"destination_name. Conflicting publisher: {type(p).__name__}."
                )
            destination_names.append(dn)

        # Peers resolvable dynamically from the shared registry — destinations the
        # agent can use even though no ServerPublisher is pre-registered for them.
        registry_peer_names = [n for n in self._peer_registry if n not in destination_names]
        all_destination_names = destination_names + registry_peer_names

        async def send(
            ctx: Context,
            data_ref: str,
            to: str,
            name: str = "",
            path: str = "",
            session_id: str = "",
        ) -> str:
            """Send data from this server to a destination (peer server, blob, user, or local).

            The ``data_ref`` is resolved in order:
            1. If it matches a kernel variable name → serialize via dill to a temp file
            2. If it matches a file in ``AGORA_OUTPUT_DIR`` → use that file directly

            The ``to`` parameter selects the destination publisher by its logical name.

            Args:
                data_ref: Kernel variable name or filename in AGORA_OUTPUT_DIR.
                to: Logical destination name — a registered publisher or a peer in the server's registry.
                name: Optional rename at destination. Defaults to ``data_ref``.
                path: Optional destination path (for blob/local publishers that need paths).
                session_id: Target session ID (for server destinations; empty = auto-resolve).

            Returns:
                JSON result with success status and transfer details.
            """
            import json as _json
            import keyword
            import os
            import tempfile
            import uuid as _uuid

            from agora_workbench.data_lake.transfer import safe_artifact_reference

            from .object_transfer import MAX_TRANSFER_SIZE_BYTES

            transfer_id = _uuid.uuid4().hex

            # --- Destination Router ---
            # 1. Prefer a pre-registered publisher (user/blob/local/static peer).
            publisher = None
            for p in server._publishers:
                if p.destination_name == to:
                    publisher = p
                    break

            # 2. Fall back to the shared peer registry: construct a ServerPublisher
            #    on demand. Only registry names (operator allow-list) are reachable;
            #    the ServerPublisher still validates the URL before sending creds.
            #    trust_http=True: the registry URL's scheme was chosen by the
            #    operator, so a plain-HTTP peer need not also be listed in
            #    OBJECT_TRANSFER_TRUSTED_HTTP_HOSTS.
            if publisher is None:
                peer_url = server._peer_registry.get(to)
                if peer_url:
                    publisher = _ServerPub(server_name=to, target_url=peer_url, trust_http=True)

            if publisher is None:
                return _json.dumps(
                    {
                        "success": False,
                        "error": (f"Unknown destination '{to}'. Available destinations: {all_destination_names}"),
                    },
                    indent=2,
                )

            # --- Session resolution ---
            mcp_session_id = None
            if ctx:
                try:
                    mcp_session_id = ctx.session_id
                except (RuntimeError, AttributeError):
                    pass

            try:
                server._restore_auth_context_for_mcp_session(mcp_session_id)
                session = await server._get_or_create_session(tool_name, session_id=mcp_session_id)
            except HTTPException as e:
                if self._is_max_sessions_http_error(e):
                    return _json.dumps(e.detail, indent=2)
                return _json.dumps({"success": False, "error": str(e)}, indent=2)
            except Exception as e:
                return _json.dumps({"success": False, "error": f"Session error: {e}"}, indent=2)

            publish_activity = server.activity_publisher.bind_session(session)
            effective_name = name or data_ref
            # For path-based destinations (blob/local), use path if provided
            logical_name = path or effective_name

            # --- Materializer ---
            # Determine if data_ref is a kernel variable or an output file.
            # Strategy: check if it's a valid identifier (potential variable) first,
            # then try to resolve from kernel; fall back to output dir file.
            is_variable = data_ref.isidentifier() and not keyword.iskeyword(data_ref)
            materialized_path = None
            temp_path = None
            is_server_destination = isinstance(publisher, _ServerPub)

            # Server destinations only accept kernel variables (serialized pickles).
            # Sending raw output-dir files to a server would fail on deserialization.
            if is_server_destination:
                if not is_variable:
                    return _json.dumps(
                        {
                            "success": False,
                            "error": (
                                f"Server destination '{to}' requires a valid Python variable name "
                                f"as data_ref, but got '{data_ref}'. Use a kernel variable name."
                            ),
                        },
                        indent=2,
                    )
                # Validate that the effective target name is a valid Python identifier
                target_var_name = name or data_ref
                if not target_var_name.isidentifier() or keyword.iskeyword(target_var_name):
                    return _json.dumps(
                        {
                            "success": False,
                            "error": f"Invalid target variable name: '{target_var_name}'. Must be a valid Python identifier.",
                        },
                        indent=2,
                    )
                # path is not meaningful for server destinations
                logical_name = target_var_name

            resources = AsyncExitStack()
            try:
                await resources.enter_async_context(
                    server.session_manager.session_resource_operation(
                        session.session_id, expected_generation=session.lifecycle_generation
                    )
                )
                if is_variable:
                    # Try to serialize from kernel namespace
                    fd, temp_path = tempfile.mkstemp(prefix="_mcp_send_", suffix=".pkl")
                    os.close(fd)

                    serialize_code = (
                        f"import dill as __pkl__\n"
                        f"with open({temp_path!r}, 'wb') as __f__:\n"
                        f"    __pkl__.dump({data_ref}, __f__)\n"
                        f"del __pkl__, __f__\n"
                    )
                    working_dir_str = str(server.working_dir) if server.working_dir else None
                    (
                        stdout,
                        stderr,
                        success,
                        _displays,
                        _artifacts,
                    ) = await server.session_manager.execute_code_for_session(
                        session_id=session.session_id,
                        code=serialize_code,
                        timeout=60,
                        working_dir=working_dir_str,
                    )

                    if success and os.path.exists(temp_path) and os.path.getsize(temp_path) > 0:
                        materialized_path = Path(temp_path)
                    else:
                        # Distinguish "variable not found" (NameError) from
                        # serialization failures (dill errors, __getstate__ issues).
                        # Only fall through to file lookup on NameError.
                        error_text = stderr.strip() if stderr else ""
                        is_name_error = "NameError" in error_text

                        try:
                            os.unlink(temp_path)
                        except OSError:
                            LOGGER.debug("Failed to remove temp file %s during cleanup", temp_path, exc_info=True)
                        temp_path = None

                        if not is_name_error and error_text:
                            # Real serialization failure — report to agent
                            return _json.dumps(
                                {
                                    "success": False,
                                    "error": (f"Failed to serialize variable '{data_ref}' from kernel: {error_text}"),
                                },
                                indent=2,
                            )

                # If not materialized from kernel, try output directory
                if materialized_path is None:
                    record = server.session_manager.find_artifact_by_name(session.session_id, data_ref)
                    if record is not None:
                        materialized_path = record.path
                    else:
                        # Neither variable nor file found
                        error_detail = f"Cannot resolve '{data_ref}': "
                        if is_variable:
                            error_detail += (
                                "not found as a kernel variable or as a file in AGORA_OUTPUT_DIR. "
                                "Ensure the variable exists in the kernel namespace or the file "
                                "was written to AGORA_OUTPUT_DIR during a previous execute call."
                            )
                        else:
                            error_detail += (
                                "not a valid Python identifier and not found in AGORA_OUTPUT_DIR. "
                                "Provide a kernel variable name or a filename written to AGORA_OUTPUT_DIR."
                            )
                        return _json.dumps({"success": False, "error": error_detail}, indent=2)

                # --- Size check for server destinations ---
                if is_server_destination:
                    file_size = materialized_path.stat().st_size
                    if file_size > MAX_TRANSFER_SIZE_BYTES:
                        return _json.dumps(
                            {
                                "success": False,
                                "error": (
                                    f"Serialized object size ({file_size:,} bytes) exceeds "
                                    f"limit ({MAX_TRANSFER_SIZE_BYTES:,} bytes). "
                                    "Reduce the object size or split into smaller pieces."
                                ),
                            },
                            indent=2,
                        )

                # --- Publish ---
                # Create per-call copies to avoid race conditions with
                # concurrent requests mutating shared publisher state.
                import copy as _copy

                pub_instance = publisher

                if isinstance(publisher, _GuiPub):
                    # GuiPublisher needs the download token
                    record = server.session_manager.find_artifact_by_name(session.session_id, data_ref)
                    if record is not None:
                        pub_instance = _copy.copy(publisher)
                        pub_instance._download_token = record.token
                    else:
                        return _json.dumps(
                            {
                                "success": False,
                                "error": (
                                    f"Cannot send '{data_ref}' to 'user': artifact must be a file "
                                    "in AGORA_OUTPUT_DIR (not a kernel variable) for GUI download."
                                ),
                            },
                            indent=2,
                        )

                if isinstance(publisher, _ServerPub):
                    # ServerPublisher needs the bearer token and metadata
                    pub_instance = _copy.copy(publisher)
                    current_token = get_current_request_token() or session.user_token
                    pub_instance._user_token = current_token
                    pub_instance._source_server = server.server_config.name
                    pub_instance._transfer_id = transfer_id

                target_session = session_id if is_server_destination else session.session_id
                from agora_workbench.data_lake import RequestContext
                from .data_access.publishers import publish_compat

                remote_uri = await publish_compat(
                    pub_instance,
                    local_path=materialized_path,
                    name=logical_name,
                    session_id=target_session,
                    context=RequestContext(
                        request_id=transfer_id,
                        caller_id=session.user_identity,
                        attributes={"session_id": session.session_id},
                    ),
                )
                display_remote_uri = safe_artifact_reference(remote_uri)

                # --- Activity event ---
                # Activity event types: server destinations → object_sent,
                # file destinations → artifact_published.
                event_type = "object_sent" if is_server_destination else "artifact_published"
                publish_activity(
                    {
                        "type": event_type,
                        "description": f"send '{data_ref}' → {to}",
                        "transfer_id": transfer_id,
                        "data_ref": data_ref,
                        "destination": to,
                        "name": logical_name,
                        "session_id": session.session_id,
                        "success": True,
                        "remote_uri": display_remote_uri,
                    }
                )

                return _json.dumps(
                    {
                        "success": True,
                        "data_ref": data_ref,
                        "destination": to,
                        "name": logical_name,
                        "remote_uri": display_remote_uri,
                        "transfer_id": transfer_id,
                    },
                    indent=2,
                )

            except _ObjectTransferError as exc:
                error_payload = exc.to_payload()
                LOGGER.error("send tool failed: %s", error_payload["error"])
                publish_activity(
                    {
                        **error_payload,
                        "type": "object_sent",
                        "description": f"send '{data_ref}' → {to} failed: {type(exc).__name__}",
                        "transfer_id": transfer_id,
                        "data_ref": data_ref,
                        "destination": to,
                        "session_id": session.session_id if session else mcp_session_id,
                    }
                )
                return _json.dumps(error_payload, indent=2)
            except Exception as exc:
                safe_error = f"{type(exc).__name__}: {safe_artifact_reference(str(exc))}"
                LOGGER.error("send tool failed: %s", safe_error)
                event_type = "object_sent" if is_server_destination else "artifact_published"
                publish_activity(
                    {
                        "type": event_type,
                        "description": f"send '{data_ref}' → {to} failed: {type(exc).__name__}",
                        "transfer_id": transfer_id,
                        "data_ref": data_ref,
                        "destination": to,
                        "session_id": session.session_id if session else mcp_session_id,
                        "success": False,
                        "error": safe_error,
                    }
                )
                return _json.dumps(
                    {"success": False, "error": safe_error},
                    indent=2,
                )
            finally:
                try:
                    server._clear_auth_context()
                    # Clean up temp file if we created one
                    if temp_path:
                        try:
                            os.unlink(temp_path)
                        except OSError as cleanup_error:
                            LOGGER.debug("Failed to remove object-transfer temporary file: %s", cleanup_error)
                finally:
                    await resources.aclose()

        # Build dynamic description with available destinations
        dest_examples = []
        for p in self._publishers:
            dn = p.destination_name
            if isinstance(p, _ServerPub):
                dest_examples.append(
                    f'  {self.server_config.name}_send(data_ref="my_var", to="{dn}") — '
                    f"transfer variable to {dn} server's kernel"
                )
            elif isinstance(p, _GuiPub):
                dest_examples.append(
                    f'  {self.server_config.name}_send(data_ref="results.csv", to="user") — '
                    "make file downloadable in browser"
                )
            elif dn == "blob":
                dest_examples.append(
                    f'  {self.server_config.name}_send(data_ref="results.csv", to="blob", '
                    f'path="reports/results.csv") — upload to blob storage'
                )
            elif dn == "local":
                dest_examples.append(
                    f'  {self.server_config.name}_send(data_ref="output.csv", to="local") — copy to local filesystem'
                )

        for peer_name in registry_peer_names:
            dest_examples.append(
                f'  {self.server_config.name}_send(data_ref="my_var", to="{peer_name}") — '
                f"transfer variable to {peer_name} server's kernel (resolved via peer registry)"
            )

        examples_text = "\n".join(dest_examples)
        dest_list = ", ".join(f"'{d}'" for d in all_destination_names)

        description = (
            f"Send data from the {self.server_config.name} server to a destination. "
            "This is the unified tool for all data transfer — to peer servers, "
            "blob storage, local filesystem, or browser download.\n\n"
            f"Available destinations (to parameter): {dest_list}\n\n"
            "The `data_ref` parameter accepts either:\n"
            "- A Python variable name from the kernel namespace (for server-to-server transfers)\n"
            "- A filename written to AGORA_OUTPUT_DIR during a previous execute call\n\n"
            "Peer object transfers execute trusted reconstruction code in the receiving kernel outside "
            "submitted-code validation. The receiver requires validating authentication and matching session "
            "ownership; no-op/open-auth receipt requires a separate operator acknowledgement for trusted "
            "single-user development. Prefer portable data files for untrusted inputs.\n\n"
            "Examples:\n"
            f"{examples_text}\n\n"
            "Parameters:\n"
            "- data_ref (required): Kernel variable name or filename in AGORA_OUTPUT_DIR\n"
            f"- to (required): Destination name — one of: {dest_list}\n"
            "- name (optional): Rename at destination (defaults to data_ref)\n"
            "- path (optional): Full destination path (for blob/local destinations)\n"
            "- session_id (optional): Target session ID (for server destinations; auto-resolved if empty)"
        )

        self.mcp.tool(name=tool_name, description=description)(send)
        LOGGER.info(
            "Registered unified send tool: %s (static: %s, registry peers: %s)",
            tool_name,
            destination_names,
            registry_peer_names,
        )

    async def _inspect_session_payload(self, session_id: str) -> dict[str, Any]:
        """Inspect a session's namespace and background job status."""
        self.session_manager.get_session(session_id)

        async def get_job_state() -> tuple[Optional[str], Optional[str], bool]:
            background_job_id = self.session_manager._get_running_job_for_session(session_id)
            async with self._parallel_state_lock:
                latest_job_id = self._parallel_job_by_session.get(session_id)
                latest_job = self._parallel_jobs.get(latest_job_id or "")
                running_job = next(
                    (
                        job
                        for job in self._parallel_jobs.values()
                        if job["session_id"] == session_id and job["status"] == "running"
                    ),
                    None,
                )

            if background_job_id:
                return background_job_id, "running", True
            job = running_job or latest_job
            return (
                job["job_id"] if job else None,
                job["status"] if job else None,
                running_job is not None,
            )

        job_id, job_status, busy = await get_job_state()
        namespace: dict[str, Any] = {}
        namespace_error: Optional[str] = None

        if busy:
            namespace_error = f"Session busy — job {job_id} is still running"
        else:
            inspect_code = """
import json as __agora_json__

def __agora_safe_repr__(value, limit=300):
    try:
        text = repr(value)
    except Exception as exc:  # pragma: no cover - defensive
        text = f"<repr-error {type(exc).__name__}: {exc}>"
    if len(text) > limit:
        text = text[:limit] + "...<truncated>"
    return text

__agora_ns__ = {}
for __name__, __value__ in list(globals().items()):
    if __name__.startswith("_"):
        continue
    __agora_ns__[__name__] = {
        "type": type(__value__).__name__,
        "repr": __agora_safe_repr__(__value__),
    }

print(__agora_json__.dumps(__agora_ns__, sort_keys=True))
"""
            stdout, stderr, success, _displays, _artifacts = await self.session_manager.execute_code_for_session(
                session_id=session_id,
                code=inspect_code,
                timeout=10,
                working_dir=str(self.working_dir) if self.working_dir else None,
            )

            if success and stdout.strip():
                namespace = json.loads(stdout.strip().splitlines()[-1])
            elif not success:
                namespace_error = stderr.strip() or "Namespace inspection failed"
                job_id, job_status, busy = await get_job_state()

        payload = {
            "session_id": session_id,
            "status": "busy" if busy else "idle",
            "job_id": job_id,
            "job_status": job_status,
            "namespace": namespace,
        }
        if namespace_error:
            payload["namespace_error"] = namespace_error
        return payload

    def _build_parallel_input_bindings(self, input_values: dict[str, Any]) -> str:
        """Prepare input bindings before creating any child sessions."""
        lines: list[str] = []
        for key, value in input_values.items():
            if not isinstance(key, str) or not key.isidentifier() or keyword.iskeyword(key):
                raise ValueError(
                    f"Invalid input key '{key}'. Keys must be valid Python identifiers and not reserved keywords."
                )
            lines.append(f"{key} = {value!r}")

        return f"{chr(10).join(lines)}\n\n" if lines else ""

    async def _capture_result_variable(self, session_id: str, result_variable: str) -> Any:
        """Capture a result variable from a completed session."""
        if not result_variable:
            return None

        capture_code = f"""
import json as __agora_json__
if {result_variable!r} in globals():
    try:
        print("__AGORA_JSON__" + __agora_json__.dumps({result_variable}))
    except Exception:
        print("__AGORA_REPR__" + repr({result_variable}))
else:
    print("__AGORA_MISSING__")
"""
        stdout, _stderr, success, _displays, _artifacts = await self.session_manager.execute_code_for_session(
            session_id=session_id,
            code=capture_code,
            timeout=10,
            working_dir=str(self.working_dir) if self.working_dir else None,
        )
        if not success:
            return None

        for line in reversed(stdout.splitlines()):
            if line.startswith("__AGORA_JSON__"):
                payload = line[len("__AGORA_JSON__") :]
                try:
                    return json.loads(payload)
                except json.JSONDecodeError:
                    return payload
            if line.startswith("__AGORA_REPR__"):
                return line[len("__AGORA_REPR__") :]
            if line.startswith("__AGORA_MISSING__"):
                return None
        return None

    async def _run_parallel_job(
        self,
        *,
        job_id: str,
        session: "Session",
        code: str,
        input_bindings: str,
        timeout: int,
        result_variable: str,
        batch_id: str,
        semaphore: Optional[asyncio.Semaphore] = None,
    ) -> None:
        """Execute a parallel job in a dedicated session.

        If *semaphore* is provided the job waits to acquire it before starting
        execution, implementing server-wide concurrency limiting.  The semaphore
        is only released if it was successfully acquired, so a CancelledError
        raised while waiting does not release a slot that was never taken.
        """
        session_id = session.session_id
        publish_activity = self.activity_publisher.bind_session(session)
        try:
            # Capture admission before queuing so a reused ID cannot target another session.
            resource_operation = self.session_manager.session_resource_operation(
                session_id, expected_generation=session.lifecycle_generation
            )
            if semaphore is not None:
                # CancelledError raised here means the task was cancelled while
                # waiting for a free slot.  We haven't acquired anything, so the
                # except block below handles the status update and we propagate.
                await semaphore.acquire()
            try:
                async with resource_operation:
                    set_current_session(session)
                    await self._inject_tool_proxies(session_id)
                    result = None
                    if input_bindings and not code.strip():
                        code = input_bindings + code
                    elif input_bindings:
                        try:
                            tree = await execution_defaults._run_validation(
                                self, execution_defaults._parse_code_for_validation, self, code
                            )
                            code = insert_asset_preamble(code, input_bindings, tree)
                        except ValueError as exc:
                            result = CodeExecutionResult(success=False, error=str(exc))
                    if result is None:
                        result = await self._execute_code_with_tracing(code=code, timeout=timeout)
                    self.session_manager.update_session(session_id, session)

                    payload = (
                        await self._capture_result_variable(session_id, result_variable) if result.success else None
                    )
                    export = None
                    batch = self._parallel_batches[batch_id]
                    if batch.get("export_variable"):
                        export = (
                            await self._stage_parallel_export(batch, session_id, job_id)
                            if result.success
                            else {"status": "skipped", "reason": "execution_failed"}
                        )
                status = "completed" if result.success else "failed"
                async with self._parallel_state_lock:
                    self._parallel_jobs[job_id].update(
                        {
                            "status": status,
                            "completed_at": time.monotonic(),
                            "result": result.model_dump(),
                            "result_payload": payload,
                            "export": export,
                        }
                    )
                publish_activity(
                    {
                        "type": "code_executed" if result.success else "code_failed",
                        "description": f"Parallel job {job_id} {status}",
                        "code": code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                        "success": result.success,
                        "duration_ms": (result.execution_time or 0.0) * 1000.0,
                        "tool_calls": [tc.model_dump() for tc in result.tool_calls],
                        "error": result.error,
                        "session_id": session_id,
                        "job_id": job_id,
                        "batch_id": batch_id,
                        "displays": result.displays,
                    }
                )
            finally:
                if semaphore is not None:
                    semaphore.release()
                set_current_session(None)
        except asyncio.CancelledError:
            async with self._parallel_state_lock:
                self._parallel_jobs[job_id].update({"status": "cancelled", "completed_at": time.monotonic()})
            publish_activity(
                {
                    "type": "code_failed",
                    "description": f"Parallel job {job_id} cancelled",
                    "code": code,
                    "success": False,
                    "error": "cancelled",
                    "session_id": session_id,
                    "job_id": job_id,
                    "batch_id": batch_id,
                }
            )
            raise
        except Exception as exc:
            LOGGER.error("Parallel job %s failed: %s", job_id, exc, exc_info=True)
            async with self._parallel_state_lock:
                self._parallel_jobs[job_id].update(
                    {
                        "status": "failed",
                        "completed_at": time.monotonic(),
                        "result": CodeExecutionResult(success=False, error=str(exc)).model_dump(),
                    }
                )
            publish_activity(
                {
                    "type": "code_failed",
                    "description": f"Parallel job {job_id} failed",
                    "code": code,
                    "success": False,
                    "error": str(exc),
                    "session_id": session_id,
                    "job_id": job_id,
                    "batch_id": batch_id,
                }
            )

        finally:
            batch = self._parallel_batches.get(batch_id)
            if batch and batch.get("export_variable") and not batch.get("expiry_task"):
                if all(self._parallel_jobs[jid]["status"] != "running" for jid in batch["job_ids"]):
                    self._schedule_parallel_batch_expiry(batch, batch_exports.EXPORT_RETENTION_SECONDS)

    async def _stage_parallel_export(self, batch: dict[str, Any], session_id: str, job_id: str) -> dict[str, Any]:
        # Serialize snapshots sequentially so concurrent writers cannot exceed the shared disk budget.
        async with self._parallel_export_lock:
            self._require_batch_exports_enabled()
            count = sum(len(item.get("stages", {})) for item in self._parallel_batches.values())
            limit = min(
                batch_exports.MAX_TRANSFER_SIZE_BYTES,
                batch_exports.MAX_BATCH_EXPORT_BYTES - batch["export_bytes"],
                batch_exports.MAX_STAGED_EXPORT_BYTES - self._parallel_export_bytes,
            )
            if limit <= 0 or count >= batch_exports.MAX_STAGED_EXPORTS:
                return {"status": "too_large", "error": "Batch export storage capacity exhausted."}
            try:
                stage = batch_exports.ExportStage()
            except OSError:
                LOGGER.warning("Could not allocate a parallel export stage.", exc_info=True)
                return {"status": "failed", "error": "Could not allocate export storage."}
            index = self._parallel_jobs[job_id]["input_index"]
            batch["stages"][index] = stage
            batch["export_bytes"] += limit
            self._parallel_export_bytes += limit
            try:
                stdout, _stderr, success, _, _ = await self.session_manager.execute_code_for_session(
                    session_id=session_id,
                    code=batch_exports.build_export_code(batch["export_variable"], stage, limit),
                    timeout=min(60, self.max_timeout),
                    working_dir=str(self.working_dir) if self.working_dir else None,
                )
                outcome = batch_exports.parse_export_result(stdout) if success else {"status": "failed"}
                if outcome["status"] == "staged":
                    size = stage.size()
                    if size > limit:
                        outcome = {"status": "too_large"}
                    else:
                        batch["export_bytes"] -= limit - size
                        self._parallel_export_bytes -= limit - size
                        return {"status": "staged", "bytes": size}
            except asyncio.CancelledError:
                # The child may still be writing; retain its reservation until kernel teardown.
                raise
            except Exception:
                LOGGER.warning("Could not stage export for parallel job %s", job_id, exc_info=True)
                outcome = {"status": "failed"}
            try:
                stage.close()
            except OSError:
                LOGGER.warning("Could not remove a failed parallel export stage.", exc_info=True)
            finally:
                batch["stages"].pop(index, None)
                batch["export_bytes"] -= limit
                self._parallel_export_bytes -= limit
            outcome.setdefault(
                "error",
                "Export could not be staged. Fix the export variable, reduce its size, or export portable data "
                "inside the batch code and relaunch; child sessions cannot run repair code.",
            )
            return outcome

    def _schedule_parallel_batch_expiry(self, batch: dict[str, Any], seconds: float) -> None:
        previous = batch.get("expiry_task")
        if previous is not None and previous is not asyncio.current_task():
            previous.cancel()
        batch["expires_at"] = time.time() + seconds

        async def expire() -> None:
            await asyncio.sleep(seconds)
            try:
                await self._cancel_batch_payload(batch["batch_id"])
            except ValueError:
                pass

        batch["expiry_task"] = asyncio.create_task(expire())

    def _discard_parallel_exports(self, batch: dict[str, Any]) -> None:
        for stage in batch.get("stages", {}).values():
            try:
                stage.close()
            except OSError:
                LOGGER.warning("Could not remove a parallel export stage.", exc_info=True)
        batch.get("stages", {}).clear()
        self._parallel_export_bytes -= batch.get("export_bytes", 0)
        batch["export_bytes"] = 0

    async def _cleanup_parallel_batch_sessions(self, batch_id: str) -> None:
        """Close child sessions for a completed/cancelled batch once.

        Waits for each child kernel to actually shut down, so that a batch
        reported as cleaned up is not still holding N kernels' worth of
        resources (GPU memory in particular).
        """
        async with self._parallel_state_lock:
            batch = self._parallel_batches.get(batch_id)
            if not batch:
                return
            session_ids = [self._parallel_jobs[job_id]["session_id"] for job_id in batch["job_ids"]]
            cleanup_task = batch.get("cleanup_task")
            if cleanup_task is None:
                cleanup_task = asyncio.gather(
                    *(self.session_manager.aclose_session(session_id) for session_id in session_ids),
                    return_exceptions=True,
                )
                batch["cleanup_task"] = cleanup_task

        # Concurrent parent close/check/cancel must join the same child teardown.
        results = await asyncio.shield(cleanup_task)
        batch["cleanup_done"] = True
        for session_id, result in zip(session_ids, results):
            if isinstance(result, BaseException):
                LOGGER.debug("Failed to close parallel child session %s", session_id, exc_info=result)

    async def _prune_parallel_batch(self, batch_id: str) -> None:
        """Remove a terminal batch and its jobs from the in-memory registries.

        Called after the final payload has been returned to the caller so that
        long-lived servers don't accumulate completed/cancelled batch state.
        """
        async with self._parallel_state_lock:
            batch = self._parallel_batches.pop(batch_id, None)
            if batch:
                expiry = batch.get("expiry_task")
                if expiry is not None and expiry is not asyncio.current_task():
                    expiry.cancel()
                self._discard_parallel_exports(batch)
                batch["resources"].batch_ids.discard(batch_id)
                for job_id in batch["job_ids"]:
                    job = self._parallel_jobs.pop(job_id, None)
                    if job:
                        self._parallel_job_by_session.pop(job["session_id"], None)

    async def _get_batch_parent_session_id(self, batch_id: str) -> Optional[str]:
        """Return the session that owns a batch, without touching batch state.

        Authorization must be settled before any payload is built, because
        building one retires a terminal batch (closing child sessions and
        pruning the registries). Looking the owner up separately keeps an
        unauthorized caller from destroying results they cannot read.
        """
        async with self._parallel_state_lock:
            batch = self._parallel_batches.get(batch_id)
            return batch["parent_session_id"] if batch else None

    async def _get_parallel_job_batch_id(
        self,
        job_id: str,
        caller_identity: Optional[str] = None,
    ) -> Optional[str]:
        """Return an active parallel job's batch when the caller owns it."""
        async with self._parallel_state_lock:
            job = self._parallel_jobs.get(job_id)
            if not job:
                return None
            batch_id = job["batch_id"]
            batch = self._parallel_batches.get(batch_id)
            if not batch:
                return None
            parent_session_id = batch["parent_session_id"]

        try:
            parent_session = self.session_manager.get_session(parent_session_id)
        except ValueError:
            return None
        if caller_identity and parent_session.user_identity and caller_identity != parent_session.user_identity:
            return None
        return batch_id

    async def _check_batch_payload(self, batch_id: str) -> dict[str, Any]:
        batch = self._parallel_batches.get(batch_id)
        if batch and batch.get("export_variable"):
            async with batch["lifecycle_lock"]:
                return await self._build_parallel_batch_payload(batch_id)
        return await self._build_parallel_batch_payload(batch_id)

    async def _build_parallel_batch_payload(self, batch_id: str) -> dict[str, Any]:
        """Build aggregate status for a parallel batch."""
        async with self._parallel_state_lock:
            batch = self._parallel_batches.get(batch_id)
            if not batch:
                raise ValueError(f"Batch {batch_id} not found")
            if batch.get("receipt"):
                return batch["receipt"].copy()
            jobs = [self._parallel_jobs[job_id].copy() for job_id in batch["job_ids"]]
            parent_session_id = batch["parent_session_id"]

        running = 0
        completed = 0
        failed = 0
        job_payloads: list[dict[str, Any]] = []
        now = time.monotonic()
        for job in jobs:
            status = job["status"]
            if status == "running":
                running += 1
            elif status == "completed":
                completed += 1
            else:
                failed += 1

            item: dict[str, Any] = {
                "job_id": job["job_id"],
                "session_id": job["session_id"],
                "status": status,
                "input_index": job["input_index"],
            }
            if batch.get("export_variable"):
                item["export"] = job.get("export") or {
                    "status": "pending" if status == "running" else "skipped",
                    "reason": status,
                }
            if status == "running":
                item["elapsed_seconds"] = now - job["started_at"]
            if status in {"completed", "failed", "cancelled"}:
                item["result_variable"] = batch["result_variable"]
                item["result"] = job.get("result_payload")
                if job.get("result"):
                    item["execution"] = execution_defaults._agent_execution_payload(job["result"])
            job_payloads.append(item)

        if running > 0:
            batch_status = "running"
        elif failed > 0:
            batch_status = "partial_failure"
        else:
            batch_status = "completed"

        payload = {
            "batch_id": batch_id,
            "parent_session_id": parent_session_id,
            "status": batch_status,
            "completed": completed,
            "running": running,
            "failed": failed,
            "jobs": job_payloads,
        }
        if running == 0:
            await self._cleanup_parallel_batch_sessions(batch_id)
            if not batch.get("export_variable"):
                await self._prune_parallel_batch(batch_id)
        if batch.get("export_variable"):
            payload["retired"] = False
            payload["collection"] = {
                "status": "pending" if running == 0 else "waiting",
                "export_variable": batch["export_variable"],
                "staged_indices": sorted(batch["stages"]),
                "expires_at": batch.get("expires_at"),
                "collect_tool": f"{self.server_config.name}_collect_batch",
                "next_action": (
                    f"Choose staged input indices and call {self.server_config.name}_collect_batch"
                    "(batch_id=..., import_as=..., indices=...), "
                    f"or {self.server_config.name}_cancel_batch to discard."
                    if running == 0
                    else f"Poll {self.server_config.name}_check_batch until execution finishes."
                ),
            }
        return payload

    def _require_batch_exports_enabled(self) -> None:
        if self.server_config.allow_unsafe_batch_exports is not True:
            raise ValueError(
                "Batch object export and collection are disabled by server policy. "
                "Use result_variable summaries or portable data files instead. "
                "Only the server operator may enable allow_unsafe_batch_exports=True for trusted code; "
                "dill reconstruction can execute code outside submitted-code validation."
            )

    async def _parallel_execute_for_session(
        self,
        *,
        parent_session: "Session",
        code: str,
        inputs: list[dict[str, Any]],
        timeout: int,
        result_variable: str,
        export_variable: str = "",
    ) -> dict[str, Any]:
        """Start a parallel batch for a parent session."""
        self._validate_execution_session(parent_session)
        if timeout <= 0:
            raise ValueError("Timeout must be greater than 0 seconds.")
        timeout = min(timeout, self.max_timeout)

        if not isinstance(inputs, list) or not inputs:
            raise ValueError("'inputs' must be a non-empty list of dictionaries")
        if not all(isinstance(item, dict) for item in inputs):
            raise ValueError("Every entry in 'inputs' must be a dictionary")
        if not isinstance(result_variable, str) or (
            result_variable and (not result_variable.isidentifier() or keyword.iskeyword(result_variable))
        ):
            raise ValueError("'result_variable' must be a valid Python identifier")
        if not isinstance(export_variable, str) or (
            export_variable and (not export_variable.isidentifier() or keyword.iskeyword(export_variable))
        ):
            raise ValueError("'export_variable' must be a valid Python identifier")
        if export_variable:
            self._require_batch_exports_enabled()

        # Pre-validate all inputs before creating any sessions/tasks to avoid
        # orphaned child sessions and partial batch state on validation failure.
        bindings: list[str] = []
        for input_index, input_values in enumerate(inputs):
            try:
                bindings.append(self._build_parallel_input_bindings(input_values))
            except ValueError as exc:
                raise ValueError(f"Invalid inputs[{input_index}]: {exc}") from exc

        batch_id = f"b_{uuid.uuid4().hex[:12]}"
        jobs_out: list[dict[str, Any]] = []
        try:
            async with self._parallel_state_lock:
                stored_parent = self.session_manager.get_session(parent_session.session_id)
                if stored_parent.lifecycle_generation != parent_session.lifecycle_generation:
                    raise ValueError(f"Session {parent_session.session_id} was replaced or is closing")
                self._refresh_session_token(stored_parent)
                # Merge against the authorized snapshot's credential baseline, not the later reload.
                stored_parent._credential_token_at_lookup = parent_session._credential_token_at_lookup
                if export_variable:
                    pending = sum(
                        bool(batch.get("export_variable")) and not batch.get("receipt")
                        for batch in self._parallel_batches.values()
                    )
                    if pending >= batch_exports.MAX_PENDING_EXPORT_BATCHES:
                        raise ValueError("Too many pending export batches. Collect or cancel an existing batch first.")
                resources = self.session_manager.get_or_create_session_extension(
                    stored_parent.session_id,
                    "_agora_parallel_batches",
                    lambda: _ParallelBatchResources(self),
                    expected_generation=parent_session.lifecycle_generation,
                )
                stored_parent.extensions["_agora_parallel_batches"] = resources
                resources.batch_ids.add(batch_id)
                self._parallel_batches[batch_id] = {
                    "batch_id": batch_id,
                    "parent_session_id": parent_session.session_id,
                    "resources": resources,
                    "created_at": time.monotonic(),
                    "job_ids": [],
                    "result_variable": result_variable,
                    "cleanup_done": False,
                    "export_variable": export_variable,
                    "stages": {},
                    "export_bytes": 0,
                    "lifecycle_lock": asyncio.Lock(),
                }
                self.session_manager.update_session(
                    stored_parent.session_id, stored_parent, expected_generation=parent_session.lifecycle_generation
                )

                for input_index, input_bindings in enumerate(bindings):
                    child_session_id = self.session_manager.create_session(
                        data={},
                        user_identity=parent_session.user_identity,
                        user_token=stored_parent.user_token,
                        token_claims=stored_parent.token_claims,
                        metadata={
                            "type": "parallel_child",
                            "parent_session_id": parent_session.session_id,
                            "batch_id": batch_id,
                            "input_index": input_index,
                        },
                    )
                    job_id = f"j_{uuid.uuid4().hex[:12]}"
                    job_state = {
                        "job_id": job_id,
                        "batch_id": batch_id,
                        "session_id": child_session_id,
                        "input_index": input_index,
                        "status": "running",
                        "started_at": time.monotonic(),
                        "completed_at": None,
                        "result": None,
                        "result_payload": None,
                        "task": None,
                    }
                    self._parallel_jobs[job_id] = job_state
                    self._parallel_job_by_session[child_session_id] = job_id
                    self._parallel_batches[batch_id]["job_ids"].append(job_id)
                    jobs_out.append(
                        {
                            "job_id": job_id,
                            "session_id": child_session_id,
                            "status": "running",
                            "input_index": input_index,
                        }
                    )

                    task = asyncio.create_task(
                        self._run_parallel_job(
                            job_id=job_id,
                            session=self.session_manager.get_session(child_session_id),
                            code=code,
                            input_bindings=input_bindings,
                            timeout=timeout,
                            result_variable=result_variable,
                            batch_id=batch_id,
                            semaphore=self._parallel_semaphore,
                        )
                    )
                    job_state["task"] = task
        except BaseException:
            batch = self._parallel_batches.get(batch_id)
            if batch:
                # Prevent queued workers from executing before rollback can acquire its locks.
                for job_id in batch["job_ids"]:
                    task = self._parallel_jobs[job_id].get("task")
                    if task is not None:
                        task.cancel()
                cleanup = asyncio.create_task(self._cancel_batch_payload(batch_id))
                batch["launch_cleanup_task"] = cleanup
                try:
                    await asyncio.shield(cleanup)
                except ValueError:
                    if batch_id in self._parallel_batches:
                        raise
            raise
        payload = {"batch_id": batch_id, "parent_session_id": parent_session.session_id, "jobs": jobs_out}
        if export_variable:
            payload["export"] = {
                "variable": export_variable,
                "collect_tool": f"{self.server_config.name}_collect_batch",
                "retention_seconds": batch_exports.EXPORT_RETENTION_SECONDS,
                "max_object_bytes": batch_exports.MAX_TRANSFER_SIZE_BYTES,
                "max_batch_bytes": batch_exports.MAX_BATCH_EXPORT_BYTES,
            }
        return payload

    async def _cancel_batch_payload(self, batch_id: str) -> dict[str, Any]:
        batch = self._parallel_batches.get(batch_id)
        if batch and batch.get("export_variable"):
            async with batch["lifecycle_lock"]:
                return await self._cancel_parallel_batch(batch_id)
        return await self._cancel_parallel_batch(batch_id)

    async def _cancel_parallel_batch(self, batch_id: str) -> dict[str, Any]:
        """Cancel a parallel batch."""
        async with self._parallel_state_lock:
            batch = self._parallel_batches.get(batch_id)
            if not batch:
                raise ValueError(f"Batch {batch_id} not found")
            job_ids = list(batch["job_ids"])
            tasks = [self._parallel_jobs[job_id].get("task") for job_id in job_ids]
            session_ids = [self._parallel_jobs[job_id]["session_id"] for job_id in job_ids]

        for session_id in session_ids:
            kernel = self.session_manager._kernels.get(session_id)
            if kernel:
                km, _kc = kernel
                try:
                    interrupted = km.interrupt_kernel()
                    if inspect.isawaitable(interrupted):
                        await interrupted
                except Exception:
                    LOGGER.debug("Failed to interrupt kernel for session %s", session_id, exc_info=True)

        active_tasks = [task for task in tasks if task and not task.done()]
        for task in active_tasks:
            task.cancel()

        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        async with self._parallel_state_lock:
            for job_id in job_ids:
                job = self._parallel_jobs.get(job_id)
                # A task cancelled before its first step never runs its handler.
                if job is not None and job["status"] == "running":
                    job.update({"status": "cancelled", "completed_at": time.monotonic()})
        await self._cleanup_parallel_batch_sessions(batch_id)
        payload = await self._build_parallel_batch_payload(batch_id)
        await self._prune_parallel_batch(batch_id)
        if batch.get("export_variable"):
            payload["collection"] = {"status": "discarded"}
            payload["retired"] = True
        payload["status"] = "partial_failure" if payload.get("failed") else payload["status"]
        return payload

    async def _collect_batch_payload(
        self, batch_id: str, import_as: str, indices: list[int] | None = None, overwrite: bool = False
    ) -> dict[str, Any]:
        self._require_batch_exports_enabled()
        if not import_as.isidentifier() or keyword.iskeyword(import_as):
            raise ValueError("'import_as' must be a valid Python identifier")
        if indices is not None and (
            not indices
            or any(isinstance(index, bool) or not isinstance(index, int) or index < 0 for index in indices)
            or len(set(indices)) != len(indices)
        ):
            raise ValueError("'indices' must contain distinct non-negative input indices")
        request = (import_as, tuple(sorted(indices)) if indices is not None else None, overwrite)
        async with self._parallel_state_lock:
            batch = self._parallel_batches.get(batch_id)
            if not batch:
                raise ValueError(f"Batch {batch_id} not found (expired, discarded, or server restarted)")
            if not batch.get("export_variable"):
                raise ValueError("This batch did not declare export_variable. Relaunch with an export variable.")
            if batch.get("receipt"):
                if batch["collection_request"] == request:
                    return batch["receipt"].copy()
                return self._collection_error(batch, "already_collected", False, "Use the recorded collection receipt.")
            task = batch.get("collection_task")
            if task is not None and not task.done():
                if batch["collection_request"] != request:
                    return self._collection_error(
                        batch, "collection_in_progress", True, "Retry after the current collection finishes."
                    )
            else:
                batch["collection_request"] = request
                task = asyncio.create_task(self._collect_parallel_exports(batch, import_as, indices, overwrite))
                batch["collection_task"] = task
        # A disconnected caller must not lose the outcome or cause the same objects to be imported twice.
        return await asyncio.shield(task)

    @staticmethod
    def _collection_error(
        batch: dict[str, Any], reason: str, retryable: bool, next_action: str, **details: Any
    ) -> dict[str, Any]:
        return {
            "success": False,
            "status": "collection_failed",
            "batch_id": batch["batch_id"],
            "execution_session_id": batch["parent_session_id"],
            "reason": reason,
            "retryable": retryable,
            "retired": bool(batch.get("receipt")),
            "expires_at": batch.get("expires_at"),
            "next_action": next_action,
            **details,
        }

    async def _collect_parallel_exports(
        self, batch: dict[str, Any], import_as: str, indices: list[int] | None, overwrite: bool
    ) -> dict[str, Any]:
        async with batch["lifecycle_lock"]:
            self._require_batch_exports_enabled()
            if self._parallel_batches.get(batch["batch_id"]) is not batch:
                return self._collection_error(batch, "unavailable", False, "Relaunch the batch.")
            if any(self._parallel_jobs[jid]["status"] == "running" for jid in batch["job_ids"]):
                return self._collection_error(
                    batch,
                    "batch_running",
                    True,
                    f"Poll {self.server_config.name}_check_batch until execution finishes.",
                )
            payload = await self._build_parallel_batch_payload(batch["batch_id"])
            selected = sorted(batch["stages"]) if indices is None else sorted(indices)
            unavailable = [index for index in selected if index not in batch["stages"]]
            if unavailable or not selected:
                return self._collection_error(
                    batch,
                    "exports_unavailable",
                    False,
                    "Choose staged_indices from check_batch, or cancel and relaunch with portable export data.",
                    unavailable_indices=unavailable,
                    staged_indices=sorted(batch["stages"]),
                )
            parent_id = batch["parent_session_id"]
            busy_job = self.session_manager._get_running_job_for_session(parent_id)
            if busy_job:
                return self._collection_error(
                    batch,
                    "parent_busy",
                    True,
                    f"Poll {self.server_config.name}_check_job(job_id='{busy_job}'), then retry collect_batch.",
                    job_id=busy_job,
                    poll_tool=f"{self.server_config.name}_check_job",
                )
            try:
                code = batch_exports.build_collection_code(
                    {index: batch["stages"][index] for index in selected}, import_as, overwrite
                )
                stdout, stderr, success, _, _ = await self.session_manager.execute_code_for_session(
                    session_id=parent_id,
                    code=code,
                    timeout=min(60, self.max_timeout),
                    working_dir=str(self.working_dir) if self.working_dir else None,
                )
                if not success:
                    if "Session busy" in stderr:
                        busy_job = self.session_manager._get_running_job_for_session(parent_id)
                        return self._collection_error(
                            batch,
                            "parent_busy",
                            True,
                            (
                                f"Poll {self.server_config.name}_check_job(job_id='{busy_job}'), then retry collect_batch."
                                if busy_job
                                else "The background job has finished; retry collection."
                            ),
                            job_id=busy_job,
                            poll_tool=f"{self.server_config.name}_check_job",
                        )
                    return self._collection_error(
                        batch,
                        "parent_execution_failed",
                        True,
                        "Check the parent session, then retry collection or cancel the batch.",
                    )
                outcome = batch_exports.parse_export_result(stdout)
            except Exception:
                LOGGER.warning("Could not collect parallel batch %s", batch["batch_id"], exc_info=True)
                try:
                    self.session_manager.get_session(parent_id)
                except ValueError:
                    return self._collection_error(
                        batch, "parent_unavailable", False, "Create a new parent session and relaunch the batch."
                    )
                return self._collection_error(
                    batch,
                    "parent_execution_failed",
                    True,
                    "Check the parent session or cancel and relaunch with portable data.",
                )
            if outcome["status"] != "collected":
                reason = outcome["status"]
                guidance = (
                    "Choose another import_as, or explicitly set overwrite=True."
                    if reason == "destination_exists"
                    else "Retry with the failing input_index excluded, or cancel and relaunch with portable data."
                )
                return self._collection_error(batch, reason, True, guidance, input_index=outcome.get("input_index"))
            receipt = {
                "success": True,
                "status": "collected",
                "batch_id": batch["batch_id"],
                "parent_session_id": parent_id,
                "execution_session_id": parent_id,
                "variable": import_as,
                "imported_indices": selected,
                "skipped": [
                    {"input_index": job["input_index"], "status": job["status"], "export": job["export"]}
                    for job in payload["jobs"]
                    if job["input_index"] not in selected
                ],
                "retired": True,
                "next_action": (
                    f"Use {self.get_tool_name()}(execution_session_id='{parent_id}', code=...) "
                    f"to work with {import_as}[input_index]."
                ),
            }
            self._discard_parallel_exports(batch)
            for job_id in batch["job_ids"]:
                job = self._parallel_jobs.pop(job_id, None)
                if job:
                    self._parallel_job_by_session.pop(job["session_id"], None)
            batch["job_ids"] = []
            batch["cleanup_task"] = None
            batch["receipt"] = receipt
            self._schedule_parallel_batch_expiry(batch, batch_exports.RECEIPT_RETENTION_SECONDS)
            receipt["receipt_expires_at"] = batch["expires_at"]
            receipts = [item for item in self._parallel_batches.values() if item.get("receipt")]
            for old in receipts[: max(0, len(receipts) - batch_exports.MAX_COLLECTION_RECEIPTS)]:
                await self._prune_parallel_batch(old["batch_id"])
            self.activity_publisher.publish_nowait(
                {
                    "type": "object_received",
                    "description": f"Collected parallel batch exports into '{import_as}'",
                    "batch_id": batch["batch_id"],
                    "session_id": parent_id,
                    "variable_name": import_as,
                    "success": True,
                }
            )
            return receipt.copy()

    def _setup_parallel_execution_tools(self) -> None:
        """Register map-style parallel execution tools."""
        execute_name = f"{self.server_config.name}_parallel_execute"
        check_name = f"{self.server_config.name}_check_batch"
        cancel_name = f"{self.server_config.name}_cancel_batch"
        collect_name = f"{self.server_config.name}_collect_batch"
        export_policy = (
            "Batch object export and collection require the server operator's trusted-code opt-in "
            "allow_unsafe_batch_exports=True (disabled by default). dill reconstruction can execute code "
            "outside submitted-code validation. Use result_variable summaries or portable data files otherwise. "
        )

        async def parallel_execute(
            ctx: Context,
            code: Annotated[
                str,
                Field(
                    description=(
                        "Python template run once per input, e.g. 'result = value * 2' for inputs=[{'value': 2}]."
                    )
                ),
            ],
            inputs: Annotated[
                list[dict[str, Any]],
                Field(
                    description=(
                        "Non-empty list of dictionaries. Each dictionary's keys become top-level variables "
                        "before code runs; keys must be valid Python identifiers, not keywords. "
                        "Read them directly (e.g. value), not through an inputs or input mapping; "
                        "no such mapping is created automatically."
                    )
                ),
            ],
            timeout: int = 3600,
            result_variable: Annotated[
                str,
                Field(
                    description=(
                        "Name of the top-level variable code must assign to capture each job's result "
                        "(default: result). Must be a valid Python identifier, not a keyword. "
                        "If the variable is missing, the job's result is null. An empty string disables capture."
                    )
                ),
            ] = "result",
            export_variable: Annotated[
                str,
                Field(
                    description=(
                        "Optional top-level variable to snapshot with dill as each successful child finishes. "
                        "Requires the server operator's trusted-code opt-in allow_unsafe_batch_exports=True; "
                        "disabled by default because reconstruction can execute unvalidated code. "
                        "Use result_variable for small summaries and export_variable for objects to collect later. "
                        "Missing, failed, and too-large exports are reported separately from execution status. "
                        "Convert live handles to portable data inside code; children cannot run repair code later. "
                        "Empty disables exports and preserves one-time terminal polling."
                    )
                ),
            ] = "",
            execution_session_id: Annotated[
                Optional[str],
                Field(
                    description=(
                        "Existing owned parent execution session; unknown, expired, or batch-child IDs fail. "
                        "Omit to use the current MCP session. Launch always returns parent_session_id."
                    )
                ),
            ] = None,
        ) -> str:
            transport_session_id = None
            if ctx:
                try:
                    transport_session_id = ctx.session_id
                except (RuntimeError, AttributeError):
                    pass

            try:
                self._restore_auth_context_for_mcp_session(transport_session_id)
                if export_variable:
                    self._require_batch_exports_enabled()
                if execution_session_id is not None:
                    if not execution_session_id:
                        raise ValueError("execution_session_id must be a non-empty session id.")
                    parent_session = await self._get_existing_session(execution_session_id)
                else:
                    parent_session = await self._get_or_create_session(execute_name, session_id=transport_session_id)
                payload = await self._parallel_execute_for_session(
                    parent_session=parent_session,
                    code=code,
                    inputs=inputs,
                    timeout=timeout,
                    result_variable=result_variable,
                    export_variable=export_variable,
                )
                return json.dumps(payload, indent=2)
            except HTTPException as e:
                if self._is_max_sessions_http_error(e):
                    return json.dumps(e.detail, indent=2)
                LOGGER.error(f"Parallel execution setup failed: {e}", exc_info=True)
                return json.dumps({"success": False, "error": str(e)}, indent=2)
            except Exception as e:
                LOGGER.error(f"Parallel execution setup failed: {e}", exc_info=True)
                return json.dumps({"success": False, "error": str(e)}, indent=2)
            finally:
                self._clear_auth_context()

        async def _restore_auth_and_verify_batch_access(ctx: Context, batch_id: str) -> "Session":
            transport_session_id = None
            if ctx:
                try:
                    transport_session_id = ctx.session_id
                except (RuntimeError, AttributeError):
                    pass

            self._restore_auth_context_for_mcp_session(transport_session_id)
            parent_session_id = await self._get_batch_parent_session_id(batch_id)
            if not parent_session_id:
                raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found")
            parent_session = self.session_manager.get_session(parent_session_id)
            request_token = get_current_request_token()
            if not await self._verify_session_ownership(parent_session, request_token):
                raise HTTPException(status_code=403, detail="Not authorized to access this batch")
            return parent_session

        async def check_batch(ctx: Context, batch_id: str) -> str:
            try:
                await _restore_auth_and_verify_batch_access(ctx, batch_id)
                payload = await self._check_batch_payload(batch_id)
                return json.dumps(payload, indent=2)
            except Exception as e:
                LOGGER.error(f"check_batch failed for {batch_id}: {e}", exc_info=True)
                return json.dumps({"success": False, "error": str(e)}, indent=2)
            finally:
                self._clear_auth_context()

        async def cancel_batch(ctx: Context, batch_id: str) -> str:
            parent_session_id = None
            publish_activity = self.activity_publisher.publish_nowait
            try:
                parent_session = await _restore_auth_and_verify_batch_access(ctx, batch_id)
                parent_session_id = parent_session.session_id
                publish_activity = self.activity_publisher.bind_session(parent_session)
                payload = await self._cancel_batch_payload(batch_id)
                publish_activity(
                    {
                        "type": "batch_cancelled",
                        "description": f"cancel_batch {batch_id} ({payload.get('status')})",
                        "batch_id": batch_id,
                        "session_id": parent_session_id,
                        "success": True,
                    }
                )
                return json.dumps(payload, indent=2)
            except Exception as e:
                LOGGER.error(f"cancel_batch failed for {batch_id}: {e}", exc_info=True)
                publish_activity(
                    {
                        "type": "batch_cancelled",
                        "description": f"cancel_batch {batch_id} failed: {type(e).__name__}",
                        "batch_id": batch_id,
                        "session_id": parent_session_id,
                        "success": False,
                        "error": str(e),
                    }
                )
                return json.dumps({"success": False, "error": str(e)}, indent=2)
            finally:
                self._clear_auth_context()

        async def collect_batch(
            ctx: Context,
            batch_id: str,
            import_as: str,
            indices: Optional[list[int]] = None,
            overwrite: bool = False,
        ) -> str:
            """Load staged snapshots into the batch's recorded parent kernel.

            Args:
                batch_id: Export-enabled batch whose execution has finished.
                import_as: New parent variable name for a dictionary keyed by input_index.
                indices: Selected staged input indices; omit to collect all staged exports.
                    Other members are reported as skipped and discarded on success.
                overwrite: Explicitly allow replacing an existing parent variable.
            """
            try:
                self._require_batch_exports_enabled()
                await _restore_auth_and_verify_batch_access(ctx, batch_id)
                return json.dumps(await self._collect_batch_payload(batch_id, import_as, indices, overwrite), indent=2)
            except Exception as exc:
                LOGGER.error("collect_batch failed for %s: %s", batch_id, exc, exc_info=True)
                return json.dumps({"success": False, "error": str(exc)}, indent=2)
            finally:
                self._clear_auth_context()

        self.mcp.tool(
            name=execute_name,
            description=(
                "Execute the same code template across multiple input dictionaries in parallel. "
                "Each dictionary's keys become top-level variables; use bare names, not inputs['key']. "
                "Keys must be valid Python identifiers, not keywords; no inputs or input mapping is created "
                "automatically. Code must assign the top-level variable named by result_variable (default: result) "
                "to capture each job's result; a missing variable yields null, and an empty result_variable "
                "disables capture. "
                "A dedicated child session/kernel is created per input and run in background. "
                "Child sessions are temporary batch workers and cannot accept additional execution or nested batches. "
                "They are closed when a terminal batch status is retrieved, the batch is cancelled, "
                "or the parent session is closed. "
                "Set result_variable to return each child's value in jobs[].result "
                "(JSON when serializable, otherwise a repr string); results are not injected into the parent kernel. "
                "Files in child AGORA_OUTPUT_DIR directories are deleted during cleanup; "
                "persist needed files to durable storage within the batch code and return their references. "
                + export_policy
                + "When enabled, to collect Python object snapshots in the parent, declare export_variable at launch, "
                f"then read check_batch summaries and call {collect_name}. "
                "Export-enabled terminal polls close children but retain staged data for 15 minutes after execution "
                "finishes; repeated polls are safe. Per-object and per-batch limits are 256 MiB, with a shared "
                "1 GiB / 256-object server budget. Data is temporary, not durable, and is lost on server restart "
                "or parent closure. Collection copies objects; it does not migrate live runtime state. "
                f"Poll the returned batch_id with {check_name}; jobs[].job_id values are batch members "
                f"and are not accepted by {self.server_config.name}_check_job."
            ),
        )(parallel_execute)
        self.mcp.tool(
            name=check_name,
            description=(
                "Check aggregate status and available results for a parallel batch. "
                "Retrieving a terminal status closes all temporary child sessions, deletes their output files, "
                "and retires batches without exports; save those results, as later polls cannot retrieve them again. "
                f"With export_variable, repeated terminal polls retain snapshots until expires_at; call {collect_name} "
                f"to load selected staged_indices into the parent, or {cancel_name} to discard. "
                "Execution status and each job's export status are independent."
            ),
        )(check_batch)
        self.mcp.tool(
            name=cancel_name,
            description="Cancel running batch jobs, close child sessions, and discard any staged exports or receipt.",
        )(cancel_batch)
        self.mcp.tool(
            name=collect_name,
            description=(
                export_policy
                + "Collect snapshots declared by parallel_execute(export_variable=...) after batch execution finishes. "
                "The recorded parent receives import_as[input_index]; target sessions cannot be redirected. "
                "Omitted indices selects all staged exports; successful collection discards unselected exports. "
                "Existing destination names fail unless overwrite=True. Errors preserve snapshots until expires_at; "
                "parent_busy supplies check_job guidance, and load_failed identifies an index to exclude. "
                "The destination name is assigned only after all selected loads succeed, but deserialization "
                "side effects are not rolled back. Success returns execution_session_id for parent follow-up. "
                "Identical retries return a receipt without importing again (five minutes, at most 128 receipts "
                "per server); other requests after success cannot recollect consumed data. "
                "Closing the parent, cancel_batch, expiry, or server restart discards pending data."
            ),
            output_schema=None,
        )(collect_batch)

    # ========================================================================
    # Authentication
    # ========================================================================

    # ========================================================================
    # BaseMCPServer abstract implementations
    # ========================================================================

    async def _health_payload(self) -> dict[str, Any]:
        """Return health check payload."""
        return {
            "status": "healthy",
            "environment_ready": self._environment_ready,
        }

    async def _catalog_payload(self) -> dict[str, Any]:
        """Return tool catalog for connector aggregation."""
        tools_data = []
        if self.tool_registry:
            tools_data = [t.model_dump(mode="json") for t in self.tool_registry.tools]

        skills_data: list[dict[str, Any]] = [
            {
                "name": s.name,
                "description": s.description,
                "domain": s.domain,
                "states": s.states,
            }
            for s in self.skills
        ]

        payload = {
            "server_name": self.server_config.name,
            "tools": tools_data,
            "skills": skills_data,
            "state_descriptions": {s.token: s.description for s in self.states if s.description},
            "execution": {
                "mode": self.server_config.execution_mode,
                "default_timeout": self.default_timeout,
                "max_timeout": self.max_timeout,
                "promotion_threshold_s": self.server_config.promotion_threshold_s,
            },
        }
        if self.catalog is not None:
            payload["data_lake"] = {
                "configured": True,
                "discovery_tools": [
                    "search_data",
                    "get_artifact",
                    "list_domains",
                    "get_catalog_capabilities",
                ],
            }
        return payload

    # ========================================================================
    # Server Lifecycle
    # ========================================================================

    async def _initialize_tool_search_backends(self) -> None:
        """Initialize any async-capable tool search backends."""
        for backend in self._tool_search_backends:
            initialize = getattr(backend, "initialize", None)
            if callable(initialize):
                result = initialize()
                if inspect.isawaitable(result):
                    _ = await result

    async def _close_tool_search_backends(self) -> None:
        """Close registered tool search backends."""
        cancelled: asyncio.CancelledError | None = None
        for backend in self._tool_search_backends:
            cleanup_cancelled = await self._await_catalog_cleanup(
                self._close_tool_search_backend(backend),
                f"Tool-search backend {type(backend).__name__} shutdown",
            )
            cancelled = cancelled or cleanup_cancelled
        if cancelled is not None:
            raise cancelled

    async def _close_tool_search_backend(self, backend: Any) -> None:
        resource_id = id(backend)
        if resource_id in self._closed_tool_search_backends:
            return
        close = getattr(backend, "close", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                _ = await result
        self._closed_tool_search_backends.add(resource_id)

    async def _close_publisher(self, publisher: "AssetPublisher") -> None:
        resource_id = id(publisher)
        if resource_id in self._closed_publishers:
            return
        await publisher.close()
        self._closed_publishers.add(resource_id)

    async def _stop_activity_publisher(self) -> None:
        if self._activity_publisher_stopped:
            return
        await self.activity_publisher.stop()
        self._activity_publisher_stopped = True

    async def _startup(self):
        """Initialize environment and register kernel on server startup."""
        LOGGER.info("Initializing server...")

        try:
            if self.catalog is not None:
                await self.catalog.startup()

            # Build environment if needed
            await self._ensure_environment()

            # Expose asset cache directory via env var so kernel-side tool
            # implementations can locate pre-provisioned assets without hardcoding
            # paths. Keep it available to the server process and explicitly add it
            # to each kernel's sanitized environment below.
            cache_dir = self.server_config.get_cache_dir()
            os.environ.setdefault("MCP_ASSET_CACHE_DIR", str(cache_dir))

            # Launch declared sidecars now that the environment exists (env-Python
            # sidecars need the built kernel env). Each sidecar's base URL is
            # exported to the server environment for compatibility.
            await self._sidecar_manager.start_all()

            # Kernels receive only the server-declared kernel_environment and these
            # framework-owned values (which win) in addition to a small safe
            # baseline. They do not inherit the server's credentials.
            self.session_manager.configure_kernel_environment(
                {
                    **self.server_config.kernel_environment,
                    "MCP_ASSET_CACHE_DIR": str(cache_dir),
                    **{sidecar.url_env_var: sidecar.base_url() for sidecar in self.server_config.sidecars},
                }
            )

            # Register the environment as a Jupyter kernel
            await self._register_kernel(kernel_name=self.kernel_name)

            await self._initialize_tool_search_backends()

            # Start the activity publisher (no-op if ACTIVITY_UI_URL not set).
            # Wrapped defensively: observability must never block server startup.
            try:
                await self.activity_publisher.start()
            except Exception:
                LOGGER.warning("ActivityPublisher failed to start; continuing without it", exc_info=True)
        except BaseException as startup_error:
            rollback_cancellation = await self._await_catalog_cleanup(
                self._sidecar_manager.stop_all(),
                "Sidecar rollback",
            )
            cleanup_cancellation = await self._await_catalog_cleanup(
                self._close_tool_search_backends(),
                "Tool-search rollback",
            )
            rollback_cancellation = rollback_cancellation or cleanup_cancellation
            if self.catalog is not None:
                cleanup_cancellation = await self._await_catalog_cleanup(
                    self.catalog.shutdown(),
                    "Catalog rollback",
                    retry=self.catalog.shutdown,
                )
                rollback_cancellation = rollback_cancellation or cleanup_cancellation
            if rollback_cancellation is not None and not isinstance(startup_error, asyncio.CancelledError):
                startup_error.add_note(f"Startup rollback was cancelled: {rollback_cancellation!r}")
            raise

        LOGGER.info("Server initialization complete")

    async def _shutdown(self):
        """Clean up resources on server shutdown."""
        LOGGER.info("Shutting down server...")
        cancelled: asyncio.CancelledError | None = None
        try:
            cleanup_cancelled = await self._await_catalog_cleanup(
                self._sidecar_manager.stop_all(),
                "Sidecar shutdown",
            )
            cancelled = cancelled or cleanup_cancelled
            cleanup_cancelled = await self._await_catalog_cleanup(
                self._close_tool_search_backends(),
                "Tool-search shutdown",
            )
            cancelled = cancelled or cleanup_cancelled
            for publisher in self._publishers:
                cleanup_cancelled = await self._await_catalog_cleanup(
                    self._close_publisher(publisher),
                    f"Publisher {publisher.destination_name} shutdown",
                )
                cancelled = cancelled or cleanup_cancelled
            cleanup_cancelled = await self._await_catalog_cleanup(
                self._stop_activity_publisher(),
                "Activity publisher shutdown",
            )
            cancelled = cancelled or cleanup_cancelled
        finally:
            cleanup_cancelled = await self._await_catalog_cleanup(
                self.session_manager.aclose_all_sessions(),
                "Session shutdown",
            )
            cancelled = cancelled or cleanup_cancelled
            if self.catalog is not None:
                cleanup_cancelled = await self._await_catalog_cleanup(
                    self.catalog.shutdown(),
                    "Catalog shutdown",
                    retry=self.catalog.shutdown,
                )
                cancelled = cancelled or cleanup_cancelled
        LOGGER.info("Server shutdown complete")
        if cancelled is not None:
            raise cancelled

    @staticmethod
    async def _await_catalog_cleanup(
        awaitable: Any,
        label: str,
        *,
        retry: Any | None = None,
    ) -> asyncio.CancelledError | None:
        """Finish one catalog cleanup step even when server shutdown is cancelled."""
        task = asyncio.create_task(awaitable)
        cancelled: asyncio.CancelledError | None = None
        retry_factory = retry
        while True:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
                if not task.done():
                    continue
            except Exception:
                pass
            try:
                task.result()
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception as exc:
                LOGGER.warning("%s failed with %s; continuing", label, type(exc).__name__)
            else:
                break
            if retry_factory is None:
                break
            task = asyncio.create_task(retry_factory())
            retry_factory = None
        return cancelled

    def _add_custom_endpoints(self, app):
        """Add custom endpoints to FastMCP."""
        # Base class adds /health, /healthz, /catalog, /.well-known/oauth-protected-resource
        super()._add_custom_endpoints(app)

        # Artifact download endpoint: streams a file produced by an execute
        # under the session's outputs dir. The auth middleware validates the
        # caller, and the handler checks session ownership before looking up
        # the download token. Filename in the
        # URL is purely cosmetic so browser save-as picks a sensible default.
        async def download_artifact(request: Request):
            session_id = request.path_params["session_id"]
            token = request.path_params["token"]
            caller_identity = get_current_user_identity()
            if not caller_identity:
                return JSONResponse({"error": "authentication required"}, status_code=401)
            try:
                session = self.session_manager.get_session(session_id)
            except (KeyError, ValueError):
                return JSONResponse({"error": "artifact not found"}, status_code=404)
            if session.user_identity != caller_identity:
                return JSONResponse({"error": "not authorized to download this artifact"}, status_code=403)
            record = self.session_manager.get_artifact_record(session_id, token)
            if record is None:
                return JSONResponse(
                    {"error": "artifact not found"},
                    status_code=404,
                )
            return _SessionArtifactResponse(
                resource_operation=self.session_manager.session_resource_operation(
                    session_id, expected_generation=session.lifecycle_generation
                ),
                path=str(record.path),
                media_type=record.mime_type,
                filename=Path(record.name).name,
                headers={"Cache-Control": "private, no-store"},
            )

        app.routes.append(
            Route(
                "/artifacts/{session_id}/{token}/{filename:path}",
                download_artifact,
                methods=["GET"],
                name="download_artifact",
            )
        )

        # Add object transfer receive endpoint for server-to-server object transfer
        async def object_transfer_receive(request: Request):
            """Receive a serialized object from another MCP server.

            Requires Content-Type: application/json and protocol v2 headers with
            the transfer metadata, decoded size, and checksum, plus a compact
            streaming JSON body with:
                - variable_name (str): Python variable name to assign in the kernel namespace
                - data (str): Base64-encoded serialized object bytes
                - session_id (str, optional): Target session ID (uses first active
                  session owned by the caller if omitted)

            The endpoint is protected by the same auth middleware as /mcp.
            The authenticated user identity must match the target session owner.
            This server-to-server endpoint rejects browser requests carrying
            Origin or Sec-Fetch-Site, including in open-auth development mode.

            The received object is deserialized and injected directly into the
            target session's Jupyter kernel namespace so the agent can reference
            it by variable name in subsequent code execution calls.

            Reconstruction is trusted code execution outside submitted-code
            validation, not a data-only import. No-op/open authentication requires
            a separate operator acknowledgement for trusted single-user development.
            """
            if "origin" in request.headers or "sec-fetch-site" in request.headers:
                return JSONResponse(
                    {"success": False, "error": "Browser requests are not allowed for object transfer."},
                    status_code=403,
                )

            if self._allows_unauthenticated_access():
                if self.server_config.allow_unauthenticated_object_transfer is not True:
                    return JSONResponse(
                        {
                            "success": False,
                            "error": "Object transfer requires validating authentication.",
                            "hint": (
                                "Configure a validating AuthConfig, or set "
                                "ServerConfig.allow_unauthenticated_object_transfer=True only for "
                                "trusted, single-user development."
                            ),
                        },
                        status_code=403,
                    )
                LOGGER.warning(
                    "Accepting object transfer without validating authentication (trusted development only)."
                )

            import keyword
            import os
            import stat
            import tempfile

            from starlette.requests import ClientDisconnect

            from agora_workbench.data_lake import (
                RequestContext,
                TransferCancelledError,
                TransferChecksumError,
                TransferLimitError,
                TransferTimeoutError,
            )
            from agora_workbench.data_lake.transfer import TransferOptions

            from .object_transfer import (
                MAX_TRANSFER_SIZE_BYTES,
                STREAMING_TRANSFER_INFO_HEADER,
                STREAMING_TRANSFER_VERSION_HEADER,
                decode_streaming_transfer_info,
                validate_object_transfer_version,
                parse_transfer_correlation_metadata,
                receive_streaming_transfer,
                build_kernel_object_load_code,
            )

            transfer_version = request.headers.get(STREAMING_TRANSFER_VERSION_HEADER)
            try:
                validate_object_transfer_version(transfer_version)
            except ValueError as exc:
                return JSONResponse(
                    {"success": False, "error": str(exc)},
                    status_code=400,
                )
            content_types = request.headers.getlist("content-type")
            if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json":
                return JSONResponse(
                    {"success": False, "error": "Object transfer requires Content-Type: application/json."},
                    status_code=415,
                )
            stage_directory: Path | None = None
            stage_directory_fd: int | None = None
            stage_directory_identity: tuple[int, int] | None = None
            stage_file_fd: int | None = None
            stage_file_identity: tuple[int, int] | None = None
            temp_path: str | None = None

            def create_transfer_stage() -> Path:
                nonlocal stage_directory, stage_directory_fd, stage_directory_identity, temp_path
                stage_directory = Path(tempfile.mkdtemp(prefix="_mcp_transfer_receive_"))
                descriptor: int | None = None
                try:
                    entry_stat = stage_directory.lstat()
                    descriptor = os.open(
                        stage_directory,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
                    )
                    opened_stat = os.fstat(descriptor)
                    if (
                        not stat.S_ISDIR(entry_stat.st_mode)
                        or not stat.S_ISDIR(opened_stat.st_mode)
                        or (entry_stat.st_dev, entry_stat.st_ino) != (opened_stat.st_dev, opened_stat.st_ino)
                    ):
                        raise RuntimeError("Object transfer staging directory identity changed.")
                    stage_directory_fd = descriptor
                    descriptor = None
                    stage_directory_identity = (opened_stat.st_dev, opened_stat.st_ino)
                    temp_path = str(stage_directory / "payload.pkl")
                    return Path(temp_path)
                except BaseException:
                    if descriptor is not None:
                        os.close(descriptor)
                    try:
                        stage_directory.rmdir()
                    except FileNotFoundError:
                        # The failed initialization no longer owns a directory entry.
                        pass
                    except OSError:
                        LOGGER.warning(
                            "Could not remove failed object transfer staging directory.",
                            exc_info=True,
                        )
                    stage_directory = None
                    raise

            def pin_transfer_stage() -> os.stat_result:
                nonlocal stage_file_fd, stage_file_identity
                if stage_directory_fd is None:
                    raise RuntimeError("Object transfer staging directory is unavailable.")
                entry_stat = os.stat("payload.pkl", dir_fd=stage_directory_fd, follow_symlinks=False)
                if not stat.S_ISREG(entry_stat.st_mode):
                    raise RuntimeError("Object transfer staging file is not a regular file.")
                descriptor = os.open(
                    "payload.pkl",
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=stage_directory_fd,
                )
                opened_stat = os.fstat(descriptor)
                if not stat.S_ISREG(opened_stat.st_mode) or (entry_stat.st_dev, entry_stat.st_ino) != (
                    opened_stat.st_dev,
                    opened_stat.st_ino,
                ):
                    os.close(descriptor)
                    raise RuntimeError("Object transfer staging file identity changed.")
                stage_file_fd = descriptor
                stage_file_identity = (opened_stat.st_dev, opened_stat.st_ino)
                return opened_stat

            def discard_transfer_stage() -> None:
                nonlocal stage_directory_fd, stage_file_fd
                if stage_directory_fd is not None and stage_file_identity is not None:
                    try:
                        entry_stat = os.stat("payload.pkl", dir_fd=stage_directory_fd, follow_symlinks=False)
                        if (entry_stat.st_dev, entry_stat.st_ino) == stage_file_identity:
                            os.unlink("payload.pkl", dir_fd=stage_directory_fd)
                    except FileNotFoundError:
                        # The owned staging entry was already removed.
                        pass
                    except OSError:
                        LOGGER.warning("Could not safely remove object transfer staging file.", exc_info=True)
                if stage_file_fd is not None:
                    os.close(stage_file_fd)
                    stage_file_fd = None
                if stage_directory_fd is not None:
                    os.close(stage_directory_fd)
                    stage_directory_fd = None
                if stage_directory is not None and stage_directory_identity is not None:
                    try:
                        directory_stat = stage_directory.lstat()
                        if (directory_stat.st_dev, directory_stat.st_ino) == stage_directory_identity:
                            stage_directory.rmdir()
                    except FileNotFoundError:
                        # The private staging directory was already removed.
                        pass
                    except OSError:
                        LOGGER.warning("Could not safely remove object transfer staging directory.", exc_info=True)

            try:
                transfer_info = decode_streaming_transfer_info(request.headers.get(STREAMING_TRANSFER_INFO_HEADER, ""))
            except ValueError as exc:
                return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
            variable_name = transfer_info.get("variable_name")
            session_id = transfer_info.get("session_id")
            transfer_metadata = transfer_info.get("metadata") or {}
            expected_size = transfer_info.get("size_bytes")
            expected_sha256 = transfer_info.get("checksum_sha256")
            if (
                not isinstance(variable_name, str)
                or not isinstance(session_id, str)
                or not isinstance(transfer_metadata, dict)
                or isinstance(expected_size, bool)
                or not isinstance(expected_size, int)
                or expected_size < 0
                or expected_size > MAX_TRANSFER_SIZE_BYTES
                or not isinstance(expected_sha256, str)
            ):
                return JSONResponse(
                    {"success": False, "error": "Invalid streaming transfer metadata."},
                    status_code=400,
                )
            try:
                TransferOptions(expected_sha256=expected_sha256)
            except ValueError:
                return JSONResponse(
                    {"success": False, "error": "Invalid streaming transfer metadata."},
                    status_code=400,
                )

            try:
                source_server, transfer_id = parse_transfer_correlation_metadata(transfer_metadata)
            except ValueError as exc:
                discard_transfer_stage()
                return JSONResponse({"success": False, "error": str(exc)}, status_code=400)

            # Validate variable_name is a safe Python identifier
            if not variable_name.isidentifier() or keyword.iskeyword(variable_name):
                discard_transfer_stage()
                return JSONResponse(
                    {"success": False, "error": f"Invalid Python variable name: '{variable_name}'"},
                    status_code=400,
                )

            # Get the authenticated user identity from context (set by AuthMiddleware)
            caller_identity = get_current_user_identity()
            if not caller_identity:
                discard_transfer_stage()
                return JSONResponse(
                    {"success": False, "error": "Authentication required"},
                    status_code=401,
                )

            # Find target session
            session = None
            if session_id:
                try:
                    session = self.session_manager.get_session(session_id)
                except (ValueError, KeyError):
                    discard_transfer_stage()
                    return JSONResponse(
                        {"success": False, "error": f"Session '{session_id}' not found"},
                        status_code=404,
                    )
            else:
                # Use the first active session owned by the caller
                sessions = self.session_manager.list_sessions()
                for s_info in sessions:
                    try:
                        candidate = self.session_manager.get_session(s_info["session_id"])
                        if candidate.user_identity == caller_identity:
                            session = candidate
                            break
                    except (ValueError, KeyError):
                        continue

            if not session:
                discard_transfer_stage()
                return JSONResponse(
                    {
                        "success": False,
                        "error": "No active session found to receive the object",
                        "hint": "Initialize the destination server by invoking one of its tools, then retry the transfer.",
                    },
                    status_code=404,
                )

            # Verify session ownership: caller must own the target session
            if session.user_identity != caller_identity:
                discard_transfer_stage()
                LOGGER.warning(
                    f"Object transfer rejected: caller {caller_identity} does not own "
                    f"session {session.session_id} (owner: {session.user_identity})"
                )
                return JSONResponse(
                    {"success": False, "error": "Not authorized to write to this session"},
                    status_code=403,
                )

            publish_activity = self.activity_publisher.bind_session(session)
            # Inject the object into the kernel namespace via temp file
            if temp_path is None:
                create_transfer_stage()
            assert temp_path is not None
            try:
                # Bind import admission before upload waits so it cannot target a replacement session.
                resource_operation = self.session_manager.session_resource_operation(
                    session.session_id, expected_generation=session.lifecycle_generation
                )
                try:
                    await receive_streaming_transfer(
                        request.stream(),
                        Path(temp_path),
                        expected_size=expected_size,
                        expected_sha256=expected_sha256,
                        options=TransferOptions(
                            max_bytes=MAX_TRANSFER_SIZE_BYTES,
                            quota_bytes=MAX_TRANSFER_SIZE_BYTES,
                            expected_sha256=expected_sha256,
                        ),
                        context=RequestContext(
                            request_id=transfer_id,
                            caller_id=caller_identity,
                            attributes={"session_id": session.session_id},
                        ),
                        _destination_parent_fd=stage_directory_fd,
                        expected_variable_name=variable_name,
                        expected_session_id=session_id,
                        expected_metadata=transfer_metadata,
                    )
                    pinned_stat = pin_transfer_stage()
                except TransferLimitError:
                    return JSONResponse(
                        {"success": False, "error": "Decoded payload exceeds maximum transfer size"},
                        status_code=413,
                    )
                except TransferChecksumError:
                    return JSONResponse(
                        {"success": False, "error": "Decoded payload checksum did not match"},
                        status_code=400,
                    )
                except TransferTimeoutError:
                    return JSONResponse(
                        {"success": False, "error": "Object transfer receive timed out"},
                        status_code=408,
                    )
                except TransferCancelledError:
                    return JSONResponse(
                        {"success": False, "error": "Object transfer receive was cancelled"},
                        status_code=499,
                    )
                except ClientDisconnect:
                    return JSONResponse(
                        {"success": False, "error": "Object transfer client disconnected"},
                        status_code=499,
                    )
                except ValueError as exc:
                    return JSONResponse(
                        {"success": False, "error": str(exc)},
                        status_code=400,
                    )
                received_size = pinned_stat.st_size

                # Deserialize and assign in the kernel
                if stage_file_identity is None:
                    raise RuntimeError("Object transfer staging file identity is unavailable.")
                deserialize_code = build_kernel_object_load_code(variable_name, temp_path, stage_file_identity)
                working_dir_str = str(self.working_dir) if self.working_dir else None
                try:
                    async with resource_operation:
                        (
                            stdout,
                            stderr,
                            success,
                            _displays,
                            _artifacts,
                        ) = await self.session_manager.execute_code_for_session(
                            session_id=session.session_id,
                            code=deserialize_code,
                            timeout=60,
                            working_dir=working_dir_str,
                        )
                except ValueError as exc:
                    stderr, success = str(exc), False

                if not success:
                    error_msg = stderr.strip() or "Failed to inject variable into kernel"
                    LOGGER.error(
                        "object_transfer_receive: kernel injection failed for "
                        "session=%s variable=%s source=%s transfer_id=%s: %s",
                        session.session_id,
                        variable_name,
                        source_server,
                        transfer_id,
                        error_msg,
                    )
                    publish_activity(
                        {
                            "type": "object_received",
                            "description": (
                                f"Receive '{variable_name}' from "
                                f"{source_server or 'another server'} failed: kernel injection error"
                            ),
                            "transfer_id": transfer_id,
                            "variable_name": variable_name,
                            "source_server": source_server,
                            "session_id": session.session_id,
                            "success": False,
                            "error": error_msg,
                        }
                    )
                    # If the receiver kernel is missing a module needed to
                    # deserialize the object, surface that as an actionable
                    # hint so the agent can self-correct (push a portable
                    # representation: pandas DataFrame, dict, JSON, ...).
                    response_body: dict[str, Any] = {
                        "success": False,
                        "error": f"Kernel injection failed: {error_msg}",
                    }
                    if "ModuleNotFoundError" in error_msg:
                        response_body["hint"] = (
                            "The target server's Python environment does not have a "
                            "module needed to deserialize this object. Push a portable "
                            "representation instead (e.g. pandas DataFrame, dict, JSON, "
                            "or the framework's own export format) rather than the live "
                            "in-memory class instance."
                        )
                    return JSONResponse(response_body, status_code=500)

                publish_activity(
                    {
                        "type": "object_received",
                        "description": (f"Received '{variable_name}' from {source_server or 'another server'}"),
                        "transfer_id": transfer_id,
                        "variable_name": variable_name,
                        "source_server": source_server,
                        "session_id": session.session_id,
                        "success": True,
                    }
                )

                return JSONResponse(
                    {
                        "success": True,
                        "variable_name": variable_name,
                        "session_id": session.session_id,
                        "size_bytes": received_size,
                    }
                )
            except Exception as e:
                LOGGER.error(f"Failed to receive object transfer: {e}", exc_info=True)
                return JSONResponse(
                    {"success": False, "error": f"Failed to import object: {e}"},
                    status_code=500,
                )
            finally:
                discard_transfer_stage()

        app.routes.append(Route("/object-transfer/receive", object_transfer_receive, methods=["POST"]))

    def _auth_protected_paths(self) -> list[str]:
        """Paths requiring caller authentication, including transfer and artifact routes."""
        return ["/mcp", "/object-transfer/", "/artifacts/"]
