"""Session manager with automatic cleanup."""

import asyncio
import inspect
import logging
import mimetypes
import os
import queue
import re
import shutil
import signal
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from threading import Condition, RLock
from typing import (
    Any,
    AsyncContextManager,
    AsyncIterator,
    Callable,
    Literal,
    Mapping,
    Optional,
    Tuple,
    TYPE_CHECKING,
    cast,
)

from jupyter_client.manager import AsyncKernelManager

from .session import Session, SessionContext, SessionResources
from .network_isolation import (
    cleanup_isolated_kernel,
    configure_isolated_kernel,
    configure_seccomp_kernel,
    install_seccomp_network_filter,
    validate_network_isolation_support,
    validate_seccomp_isolation_support,
    validate_seccomp_kernel_environment,
)
from .storage import InMemoryStorage, SessionStorageBackend
from .regex import install_regex_helper

# Display-data capture: priority of renderable MIME types to extract from
# Jupyter `display_data` / `execute_result` messages.  Higher priority first.
#
# `text/html` is deliberately NOT captured.  Kernel code is LLM-generated and
# therefore prompt-injectable from any document the agent reads; raw HTML
# rendered in the UI is a direct XSS vector.  If interactive HTML payloads
# (plotly, bokeh) are wanted later, render them via a sandboxed iframe — do
# not relax the policy here.
_DISPLAY_MIME_PRIORITY: Tuple[str, ...] = ("image/png", "image/svg+xml")

# Hard cap on total display-data bytes captured per execute, to keep activity
# events transportable.  matplotlib PNGs are typically <500 KB so 5 MB
# accommodates a few plots without risking an unbounded SSE payload.
_MAX_DISPLAY_BYTES_PER_EXECUTE: int = 5 * 1024 * 1024

# IPython colorizes tracebacks with ANSI SGR escape sequences when emitting
# `error` messages.  The activity UI is a browser <pre>, not a terminal, so
# the codes show up as garbage like ``␛[0;31m``.  Strip them at the source.
_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

# Kernel processes receive a deliberately small, non-credential subset of the
# host environment. Server-declared ``ServerConfig.kernel_environment`` values
# and framework-owned values such as asset and sidecar locations are added
# explicitly through ``configure_kernel_environment``.
_KERNEL_ENV_PASSTHROUGH = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "TEMP",
    "TMP",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
)


# Minimum seconds between kernel-process liveness probes while an execution is
# waiting on an empty iopub queue.
_KERNEL_LIVENESS_CHECK_INTERVAL_S = 1.0

# Shell replies are the authoritative execution outcome.  IOPub ``idle`` only
# means the kernel stopped processing the request and can accompany an
# ``aborted`` reply.
_EXECUTE_REPLY_TIMEOUT_S = 10.0


def _describe_kernel_exit(km: Any) -> str:
    """Best-effort description of a dead kernel process's exit status."""
    provisioner = getattr(km, "provisioner", None)
    process = getattr(provisioner, "process", None)
    returncode = getattr(process, "returncode", None)
    if not isinstance(returncode, int):
        return "exit status unavailable"

    def signal_name(number: int) -> str:
        try:
            return signal.Signals(number).name
        except ValueError:
            return f"signal {number}"

    if returncode < 0:
        return f"exit code {returncode}, {signal_name(-returncode)}"
    if returncode > 128:
        return f"exit code {returncode}, likely {signal_name(returncode - 128)}"
    return f"exit code {returncode}"


def _kernel_death_message(session_id: str, km: Any) -> str:
    return (
        f"Kernel process for session {session_id} exited unexpectedly ({_describe_kernel_exit(km)}) "
        "during execution; kernel state was lost and a fresh kernel will be started on the next call. "
        "Native-library crashes and out-of-memory kills are common causes."
    )


def _strip_ansi(text: str) -> str:
    return _ANSI_SGR_RE.sub("", text)


async def _get_execute_reply(
    kc: "AsyncKernelClient",
    msg_id: str,
    timeout: float = _EXECUTE_REPLY_TIMEOUT_S,
) -> Optional[dict[str, Any]]:
    """Return the matching shell ``execute_reply``, or ``None`` on timeout."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            msg = await kc.get_shell_msg(timeout=min(remaining, 0.5))
        except (queue.Empty, asyncio.TimeoutError):
            continue
        if msg.get("msg_type") != "execute_reply":
            continue
        if msg.get("parent_header", {}).get("msg_id") != msg_id:
            continue
        return msg.get("content", {})


def _execute_reply_failure(reply: Optional[dict[str, Any]]) -> Optional[str]:
    """Describe a non-successful shell reply."""
    if reply is None:
        return "Kernel did not return an execution result."
    status = reply.get("status")
    if status == "ok":
        return None
    if status == "aborted":
        return "Execution was aborted by the kernel."
    if status == "error":
        error_name = reply.get("ename")
        error_value = reply.get("evalue")
        if error_name and error_value:
            return f"{error_name}: {error_value}"
        if error_name:
            return str(error_name)
        return "Execution failed in the kernel."
    return f"Kernel returned an unexpected execution status: {status!r}."


def _append_stderr_message(parts: list[str], message: str) -> None:
    """Append a diagnostic without merging it into preceding stderr text."""
    if parts and not parts[-1].endswith("\n"):
        parts.append("\n")
    parts.append(message)


def _current_asyncio_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _extract_display(data: dict, metadata: dict) -> Optional[dict]:
    """Pick the richest renderable representation from a Jupyter display payload.

    Returns a dict suitable for the Activity UI:

        {"mime_type": "image/png", "data": "<base64>", "metadata": {...}}

    or ``None`` if the payload has no renderable image / HTML / SVG.
    Plain-text representations are intentionally NOT returned — they are
    already captured into stdout by the caller.
    """
    if not data:
        return None
    for mime in _DISPLAY_MIME_PRIORITY:
        if mime in data:
            return {"mime_type": mime, "data": data[mime], "metadata": metadata or {}}
    return None


if TYPE_CHECKING:
    from jupyter_client.asynchronous.client import AsyncKernelClient

    from ..data_access.manager import DataLakeDataManager


LOGGER = logging.getLogger(__name__)


_MAX_COMPLETED_JOBS = 200
_COMPLETED_JOB_TTL_SECONDS = 3600.0  # 1 hour

# Well-known keys for :meth:`SessionManager.mark_kernel_bootstrapped`.  Each
# names a piece of one-time setup that lives in the kernel process and is
# therefore invalidated whenever the kernel is rebuilt.
KERNEL_BOOTSTRAP_OUTPUTS = "outputs_preamble"
KERNEL_BOOTSTRAP_TOOL_PROXIES = "tool_proxies"

# Artifact pipeline: each session gets a dedicated outputs subdirectory inside
# the container/host.  Files written there during an execute become artifacts:
# the session manager registers them with a UUID token, the MCP server exposes
# a streaming download endpoint keyed on that token, and the activity UI shows
# a download row.  No agent tool call is required — discovery happens by
# diffing the directory snapshot taken before/after each execute.
_OUTPUTS_BASE_DIR = Path(os.environ.get("AGORA_OUTPUTS_BASE_DIR", str(Path.home() / "agora-outputs")))

# File names ignored when scanning the outputs dir.  Suffix match (`.pyc`,
# `.pyo`) and exact-component match (`__pycache__`, `.ipynb_checkpoints`).
# Hidden files (starting with `.`) are also ignored to avoid surfacing
# editor swap files, lock files, etc.
_ARTIFACT_DENY_SUFFIXES: Tuple[str, ...] = (".pyc", ".pyo")
_ARTIFACT_DENY_COMPONENTS: Tuple[str, ...] = ("__pycache__", ".ipynb_checkpoints")

# Per-artifact size cap.  Activity events carry only metadata, so the cap
# isn't about event size — it's about avoiding registering accidental
# multi-gigabyte artifacts that the user didn't mean to expose.
_MAX_ARTIFACT_SIZE_BYTES: int = 500 * 1024 * 1024  # 500 MB


@dataclass
class _ArtifactRecord:
    """In-memory mapping from download token to a file on disk.

    Lives on ``SessionManager._session_artifacts[session_id][token]``.  The
    HTTP download endpoint looks the file up by (session_id, token) and
    streams it from ``path``; the URL's filename component is purely
    cosmetic and not used for the lookup.
    """

    token: str
    path: Path
    name: str
    size_bytes: int
    mime_type: str
    modified_at: float


class MaxSessionsReachedError(RuntimeError):
    """Raised when creating a session would exceed the configured session limit."""


@dataclass
class _BackgroundJob:
    """Internal state for a background kernel execution."""

    job_id: str
    session_id: str
    msg_id: str
    timeout: float
    start_time: float
    user_identity: str = ""
    status: str = "running"
    stdout_parts: list[str] = field(default_factory=list)
    stderr_parts: list[str] = field(default_factory=list)
    success: bool = True
    iopub_error_received: bool = False
    error: Optional[str] = None
    completed_at: Optional[float] = None
    task: Optional[asyncio.Task] = None
    # Pre-execute snapshot of the session's outputs dir, captured at
    # submit time; the terminal handler diffs against the post-execute
    # snapshot to surface new/modified files as artifacts.  Mirrors the
    # before/after pattern in :meth:`_execute_code_locked`.
    outputs_before: dict[str, Tuple[int, float]] = field(default_factory=dict)
    artifacts: list[dict] = field(default_factory=list)
    # Generation of the kernel executing this job, so a dead kernel is evicted
    # only if it has not already been replaced.
    kernel_generation: Optional[int] = None


class SessionConfig:
    """Configuration for session manager."""

    def __init__(
        self,
        max_sessions: int = 100,
        timeout_minutes: int = 30,
        cleanup_interval_seconds: int = 300,  # 5 minutes
        storage_backend: Optional[SessionStorageBackend] = None,
        data_manager_factory: Optional[Callable[[SessionContext], "DataLakeDataManager | SessionResources"]] = None,
        kernel_network_mode: Literal["inherit", "isolated", "seccomp"] = "inherit",
    ):
        """
        Initialize session manager configuration.

        Args:
            max_sessions: Maximum number of concurrent sessions.
            timeout_minutes: Idle time after which a session is cleaned up.
            cleanup_interval_seconds: Minimum interval between cleanup sweeps.
            storage_backend: Optional session storage backend.
            data_manager_factory: Optional callable invoked once per session to
                build its :class:`DataLakeDataManager`, receiving a
                :class:`SessionContext` describing the session being created.
                Use it to supply a customized manager — a different credential,
                a custom artifact resolver, extra fetchers, or configuration
                derived from ``user_identity`` / ``user_token``.
                When the server mounts a catalog, ``DataLakeDataManager``
                instances are automatically bound to its caller-scoped
                resolver through the ``CatalogAwareDataManager`` protocol.

                The factory **must return a fresh data manager or
                :class:`SessionResources` bundle per call**. The session takes
                ownership of the manager and extensions and cleans them up when
                the session ends, so returning shared resources would let the
                first session torn down destroy resources still in use by
                others.

                When omitted, each session builds a default
                ``DataLakeDataManager()``, matching previous behavior.

                A factory that returns ``None`` — or any object without a
                ``cleanup()`` method — raises ``TypeError`` from
                ``create_session``, rather than silently falling back to the
                default manager.
            kernel_network_mode: ``"inherit"`` lets kernels use the host network.
                ``"isolated"`` launches each kernel in an empty Linux network
                namespace and uses Unix IPC sockets for Jupyter communication.
                ``"seccomp"`` starts Jupyter over Unix IPC sockets, then installs
                an irreversible syscall filter that permits Unix-domain socket
                creation and socket pairs while rejecting IP sockets and new
                connections.
        """
        self.max_sessions = max_sessions
        self.timeout = timedelta(minutes=timeout_minutes)
        self.cleanup_interval = timedelta(seconds=cleanup_interval_seconds)
        self.storage_backend = storage_backend or InMemoryStorage()
        self.data_manager_factory = data_manager_factory
        if kernel_network_mode not in ("inherit", "isolated", "seccomp"):
            raise ValueError("kernel_network_mode must be 'inherit', 'isolated', or 'seccomp'")
        self.kernel_network_mode = kernel_network_mode


class SessionManager:
    """Manages the lifecycle of code-execution sessions and their Jupyter kernels.

    Responsibilities include session creation, retrieval, timeout-based cleanup,
    kernel provisioning (one ``AsyncKernelManager`` per session), background-job
    tracking, and artifact registration for the ``/artifacts`` download endpoint.

    Thread-safety is provided by an internal ``RLock`` for session-lifecycle
    mutations and per-session ``asyncio.Lock`` instances for kernel access.
    """

    def _touch_session_if_present(self, session_id: str) -> bool:
        """Atomically refresh a session's last-activity timestamp if it still exists."""
        with self._session_lifecycle_lock:
            session_for_keepalive = self.storage.retrieve(session_id)
            if session_for_keepalive is None:
                return False
            session_for_keepalive.touch()
            self.storage.store(session_id, session_for_keepalive)
            return True

    def __init__(self, config: Optional[SessionConfig] = None, kernel_name: str = "tools-py"):
        self.config = config or SessionConfig()
        self.kernel_name = kernel_name
        self.storage = self.config.storage_backend
        self._last_cleanup = datetime.now()
        self._session_lifecycle_lock = RLock()
        self._session_lifecycle_condition = Condition(self._session_lifecycle_lock)
        self._closing_session_ids: set[str] = set()
        self._closing_sessions: dict[str, Session] = {}
        timeout_seconds = self.config.timeout.total_seconds()
        self.execution_session_keepalive_seconds = max(0.5, min(timeout_seconds / 10.0, 60.0))

        # session_id -> (KernelManager, KernelClient)
        self._kernels: dict[str, Tuple[AsyncKernelManager, "AsyncKernelClient"]] = {}
        self._kernel_last_used: dict[str, float] = {}  # session_id -> timestamp
        self._kernel_environment: dict[str, str] = {}
        self._kernel_session_generations: dict[str, int | None] = {}
        self._kernel_network_isolation_validated = False
        self._kernel_network_isolation_error: str | None = None
        self._kernel_network_isolation_lock = asyncio.Lock()
        self._kernel_ipc_dirs: dict[AsyncKernelManager, Path] = {}
        # Per-session lock that serializes execute_code_for_session calls so the
        # shared Jupyter kernel client (single iopub queue) cannot be raced by
        # concurrent callers (e.g. four parallel push_object MCP calls).
        self._kernel_execute_locks: dict[str, asyncio.Lock] = {}
        self._kernel_execute_lock_users: dict[str, int] = {}
        self._kernel_execute_drained: dict[str, asyncio.Event] = {}
        self._retired_kernel_execute_locks: set[str] = set()
        self._session_resource_users: dict[str, int] = {}
        self._session_resources_drained: dict[str, asyncio.Event] = {}
        self._pending_session_resource_cleanup: dict[str, Session] = {}
        self._session_resource_cleanup_tasks: dict[str, asyncio.Task[None]] = {}
        self._session_owned_cleanup_tasks: dict[str, set[asyncio.Task[None]]] = {}
        self._background_jobs: dict[str, _BackgroundJob] = {}
        self._session_running_jobs: dict[str, str] = {}
        # Artifact pipeline state: the token -> record map used by the HTTP
        # download endpoint.
        self._session_artifacts: dict[str, dict[str, _ArtifactRecord]] = {}

        # Kernel bootstrap tracking.  Every kernel process gets a globally
        # unique, monotonically increasing *generation* id when it is started.
        # One-time bootstrap work (the AGORA_OUTPUT_DIR preamble, tool proxy
        # injection, ...) is recorded against that generation rather than
        # against the session id, so a session whose kernel is rebuilt is
        # re-bootstrapped automatically.  Because generations are never
        # reused, correctness does not depend on any teardown path
        # remembering to clear this state -- the entries below are dropped in
        # :meth:`_shutdown_kernel` purely to bound memory.
        self._kernel_generation_seq: int = 0
        self._kernel_generations: dict[str, int] = {}  # session_id -> generation
        self._kernel_bootstrap_state: dict[int, set[str]] = {}  # generation -> completed keys

        # In-flight kernel teardowns, so concurrent closes coalesce onto one
        # task instead of racing, callers can await teardown, and the task is
        # strongly referenced for its lifetime (an unreferenced task may be
        # garbage-collected mid-flight).
        self._kernel_shutdown_tasks: dict[str, "asyncio.Task[None]"] = {}
        self._kernel_start_tasks: dict[str, dict[asyncio.Task[Any], int]] = {}
        self._resource_cleanup_tasks: set[asyncio.Task[None]] = set()
        self._background_lease_release_tasks: set[asyncio.Task[None]] = set()
        self._resource_cleanup_errors: list[Exception] = []
        self._resource_cleanup_cancellations: list[asyncio.CancelledError] = []
        self._session_generation_seq = 0
        self._session_generations: dict[str, int] = {}
        self._session_lifecycle_extensions: dict[int, dict[str, Any]] = {}

        LOGGER.info(
            f"Initialized SessionManager: max_sessions={self.config.max_sessions}, "
            f"timeout={self.config.timeout.total_seconds() / 60}min, "
            f"kernel_network_mode={self.config.kernel_network_mode}"
        )

    def configure_kernel_environment(self, variables: Mapping[str, str]) -> None:
        """Set framework-owned, non-secret environment values for future kernels."""
        with self._session_lifecycle_lock:
            self._kernel_environment = {str(name): str(value) for name, value in variables.items()}

    def _build_kernel_environment(self) -> dict[str, str]:
        env = {name: os.environ[name] for name in _KERNEL_ENV_PASSTHROUGH if name in os.environ}
        with self._session_lifecycle_lock:
            env.update(self._kernel_environment)
        return env

    def set_kernel_network_mode(self, kernel_network_mode: Literal["inherit", "isolated", "seccomp"]) -> None:
        """Change the launch policy only when no kernel can retain the old policy."""
        if kernel_network_mode not in ("inherit", "isolated", "seccomp"):
            raise ValueError("kernel_network_mode must be 'inherit', 'isolated', or 'seccomp'")

        with self._session_lifecycle_lock:
            if self.config.kernel_network_mode == kernel_network_mode:
                return
            active_session_ids = sorted(
                set(self._kernels) | {session_id for session_id, starts in self._kernel_start_tasks.items() if starts}
            )
            if active_session_ids:
                raise RuntimeError(
                    "cannot change kernel_network_mode while kernels are running or starting: "
                    f"{', '.join(active_session_ids)}"
                )
            self.config.kernel_network_mode = kernel_network_mode
            self._kernel_network_isolation_validated = False
            self._kernel_network_isolation_error = None

    def create_session(
        self,
        data: Any,
        user_identity: str,
        user_token: str,
        token_claims: dict,
        metadata: Optional[dict] = None,
        session_id: Optional[str] = None,
    ) -> str:
        """
        Create a new session and return its ID.

        Args:
            data: The data/object to store in the session
            user_identity: User identity (Entra ID, email, etc.)
            user_token: User's bearer token for authentication
            metadata: Optional metadata dict
            session_id: Optional custom session ID (default: UUID)
            token_claims: Cached JWT claims for the user token.
                Stored on the session so that background tasks can restore
                the full auth context without re-validating the token.

        Returns:
            Session ID string

        Note:
            When ``SessionConfig.data_manager_factory`` is configured it is
            invoked here, once per session, and the resulting manager is passed
            to the ``Session``. The session owns it and cleans it up.

        Raises:
            MaxSessionsReachedError: If the session limit has been reached.
            TypeError: If a configured ``data_manager_factory`` returns
                something that is not a usable data manager.
        """
        # Run periodic cleanup
        self._maybe_cleanup()

        with self._session_lifecycle_lock:
            # Generate session ID
            if session_id is None:
                session_id = str(uuid.uuid4())
            else:
                while session_id in self._closing_session_ids:
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        self._session_lifecycle_condition.wait()
                    else:
                        raise ValueError(f"Session {session_id} is still closing; retry after cleanup completes.")
                if self.storage.retrieve(session_id) is not None:
                    raise ValueError(f"Session {session_id} already exists.")

            # Enforce max sessions limit
            self._enforce_max_sessions()

            # Build a customized data manager when a factory is configured, so
            # the Session never constructs (and immediately discards) a default
            # one — DataLakeDataManager allocates a temp cache dir eagerly.
            data_manager = None
            extensions: dict[str, Any] = {}
            if self.config.data_manager_factory is not None:
                factory_result = self.config.data_manager_factory(
                    SessionContext(
                        session_id=session_id,
                        user_identity=user_identity,
                        user_token=user_token,
                        token_claims=token_claims,
                        session_type="default",
                        metadata=metadata or {},
                    )
                )
                if isinstance(factory_result, SessionResources):
                    data_manager = factory_result.data_manager
                    extensions = dict(factory_result.extensions)
                else:
                    data_manager = factory_result
                # Validate eagerly. A factory returning None is the dangerous
                # case: Session would fall back to building a default manager,
                # silently discarding the customization, so the mistake would
                # surface later as unexplained default behaviour instead of an
                # error at the point of the bug.
                if data_manager is None or not callable(getattr(data_manager, "cleanup", None)):
                    error = TypeError(
                        "SessionConfig.data_manager_factory must return a data manager instance with a "
                        f"cleanup() method, but it returned {type(data_manager).__name__}. Returning None "
                        "would silently fall back to a default DataLakeDataManager and discard the "
                        "customization the factory exists to provide."
                    )
                    cleanup_error = self._cleanup_unclaimed_session_resources(data_manager, extensions)
                    if cleanup_error is not None:
                        error.add_note(f"Factory resource rollback also failed: {cleanup_error!r}")
                    raise error

            # Create session
            session = None
            try:
                session = Session(
                    session_id=session_id,
                    data=data,
                    session_type="default",
                    user_identity=user_identity,
                    user_token=user_token,
                    token_claims=token_claims,
                    metadata=metadata,
                    data_manager=data_manager,
                    extensions=extensions if self.config.data_manager_factory is not None else None,
                )

                # Store
                self.storage.store(session_id, session)
            except BaseException as creation_error:
                if session is None:
                    cleanup_error = self._cleanup_unclaimed_session_resources(data_manager, extensions)
                else:
                    try:
                        self._start_session_cleanup(session)
                    except BaseException as exc:
                        cleanup_error = exc
                    else:
                        cleanup_error = None
                if cleanup_error is not None:
                    creation_error.add_note(f"Factory resource rollback also failed: {cleanup_error!r}")
                raise
            self._session_generation_seq += 1
            self._session_generations[session_id] = self._session_generation_seq
            self._retired_kernel_execute_locks.discard(session_id)

            # Create the per-session outputs directory.  Done eagerly so the
            # kernel can write to it on the very first execute.  Failure to
            # create is non-fatal: artifact discovery just becomes a no-op for
            # this session.
            try:
                self._get_outputs_dir(session_id).mkdir(parents=True, exist_ok=True)
            except OSError:
                LOGGER.warning(
                    "Could not create outputs dir for session %s under %s; "
                    "artifact download will be disabled for this session.",
                    session_id,
                    _OUTPUTS_BASE_DIR,
                    exc_info=True,
                )

        LOGGER.info(f"Created session {session_id} (total={self.storage.count()})")

        return session_id

    def get_session(self, session_id: str) -> Session:
        """
        Get a session by ID, updating its access time.

        Returns:
            Session object

        Raises:
            ValueError: If session not found or expired
        """
        self._maybe_cleanup()

        with self._session_lifecycle_lock:
            session = self.storage.retrieve(session_id)

            if session is None:
                raise ValueError(
                    f"Session {session_id} not found. It may have expired or been "
                    f"cleaned up. Active sessions: {self.storage.count()}"
                )

            # Update access time
            session.touch()
            session._lifecycle_generation = self._adopt_session_generation_locked(session_id)
            session._credential_token_at_lookup = session.user_token
            session.extensions.update(self._session_lifecycle_extensions.get(session.lifecycle_generation, {}))
            self.storage.store(session_id, session)

        return session

    def update_session(self, session_id: str, session: Session, *, expected_generation: Optional[int] = None) -> None:
        """Save a snapshot without losing lifecycle resources or a concurrent credential refresh."""
        if expected_generation is None:
            expected_generation = session.lifecycle_generation or None
        with self._session_lifecycle_lock:
            if expected_generation is not None:
                self.validate_session_generation(session_id, expected_generation)
            stored = self.storage.retrieve(session_id)
            if stored is None:
                raise ValueError(f"Session {session_id} not found")

            # A completed older request must not roll back a concurrently saved credential pair.
            user_token, token_claims = session.user_token, session.token_claims
            if (
                session._credential_token_at_lookup is not None
                and stored.user_token != session._credential_token_at_lookup
            ):
                user_token, token_claims = stored.user_token, stored.token_claims
            generation = self._session_generations.get(session_id)
            if generation is not None:
                session.extensions.update(self._session_lifecycle_extensions.get(generation, {}))
            session.refresh_credentials(user_token, token_claims)
            session.touch()
            self.storage.store(session_id, session)
            session._credential_token_at_lookup = session.user_token

    def get_or_create_session_extension(
        self, session_id: str, name: str, factory: Callable[[], Any], *, expected_generation: int
    ) -> Any:
        """Retain a framework-owned extension independently of stored session snapshots."""
        with self._session_lifecycle_lock:
            self.validate_session_generation(session_id, expected_generation)
            extensions = self._session_lifecycle_extensions.setdefault(expected_generation, {})
            if name not in extensions:
                extensions[name] = factory()
            return extensions[name]

    def update_status(self, session_id: str, status: str) -> None:
        """Update the status of a session."""
        with self._session_lifecycle_lock:
            session = self.get_session(session_id)
            session.update_status(status)
            self.storage.store(session_id, session)

    def close_session(self, session_id: str) -> "Optional[asyncio.Task[None]]":
        """
        Explicitly close a session.

        Attempts to clean up resources first. If cleanup fails, the session
        is still deleted to prevent session accumulation, but the error is logged.

        Kernel teardown is asynchronous. This method schedules it and returns
        the task, so the session is removed from storage immediately but its
        kernel process may still be running when the call returns. Callers that
        need the kernel's resources actually released — GPU memory, for
        instance — should use :meth:`aclose_session` instead, or await the
        returned task.

        Args:
            session_id: ID of the session to close

        Returns:
            The teardown task, or ``None`` when there was no kernel to tear
            down or no running event loop to schedule it on.
        """
        return self._close_session_sync(session_id, caller="close_session()")

    def _close_session_sync(
        self,
        session_id: str,
        *,
        caller: str,
        expected_generation: int | None = None,
    ) -> "Optional[asyncio.Task[None]]":
        """Shared synchronous close path with caller-specific diagnostics."""
        shutdown_task, session = self._claim_session_close(
            session_id,
            caller=caller,
            expected_generation=expected_generation,
        )
        if session:
            cleanup_failed = False
            try:
                self._start_session_cleanup(session)
            except asyncio.CancelledError:
                cleanup_failed = True
                LOGGER.warning(
                    "Cleanup of session %s was cancelled; retained cleanup tasks will be drained later.",
                    session_id,
                )
            except Exception as e:
                cleanup_failed = True
                LOGGER.error(
                    f"Error during cleanup of session {session_id}: {e}. "
                    f"Session was removed, but resources may be leaked."
                )
            finally:
                self._finalize_closed_session(session_id)
            if cleanup_failed:
                LOGGER.warning(f"Closed session {session_id} with failed cleanup (remaining={self.storage.count()})")
            else:
                LOGGER.info(f"Closed session {session_id} (remaining={self.storage.count()})")

        return shutdown_task

    def _cleanup_unclaimed_session_resources(
        self,
        data_manager: object | None,
        extensions: dict[str, Any],
    ) -> BaseException | None:
        """Transfer factory-created resources into normal tracked cleanup."""

        class _NoopDataManager:
            def cleanup(self) -> None:
                return None

        cleanup_session = Session(
            session_id=f"unclaimed-{uuid.uuid4()}",
            data={},
            session_type="cleanup",
            user_identity="",
            user_token="",
            token_claims={},
            data_manager=cast(
                Any,
                (
                    data_manager
                    if data_manager is not None
                    and any(callable(getattr(data_manager, method, None)) for method in ("aclose", "cleanup", "close"))
                    else _NoopDataManager()
                ),
            ),
            extensions=extensions,
        )
        try:
            self._start_session_cleanup(cleanup_session)
        except asyncio.CancelledError as exc:
            return exc
        except Exception as exc:
            return exc
        return None

    def rollback_factory_resources(
        self,
        data_manager: object | None,
        extensions: dict[str, Any],
    ) -> BaseException | None:
        """Roll back resources from a factory result that cannot be retained."""
        return self._cleanup_unclaimed_session_resources(data_manager, extensions)

    def _start_session_cleanup(self, session: Session) -> None:
        """Start all sync-path cleanup and retain any asynchronous work."""
        with self._session_lifecycle_lock:
            if self._session_resource_users.get(session.session_id, 0) or self._kernel_execute_lock_users.get(
                session.session_id, 0
            ):
                self._pending_session_resource_cleanup[session.session_id] = session
                return
        try:
            session.cleanup()
        finally:
            self._track_session_cleanup_tasks(session)

    def _schedule_session_cleanup_after_operations(self, session: Session) -> asyncio.Task[None]:
        existing = self._session_resource_cleanup_tasks.get(session.session_id)
        if existing is not None and not existing.done():
            return existing
        self._pending_session_resource_cleanup.pop(session.session_id, None)
        task = asyncio.get_running_loop().create_task(self._cleanup_session_after_operations(session))
        self._session_resource_cleanup_tasks[session.session_id] = task
        self._resource_cleanup_tasks.add(task)
        task.add_done_callback(partial(self._on_session_resource_cleanup_done, session.session_id, session))
        return task

    def _on_session_resource_cleanup_done(
        self,
        session_id: str,
        session: Session,
        task: asyncio.Task[None],
    ) -> None:
        if self._session_resource_cleanup_tasks.get(session_id) is task:
            self._session_resource_cleanup_tasks.pop(session_id, None)
        self._on_resource_cleanup_done(task)
        self._finalize_closed_session(session_id)

    async def _cleanup_session_after_operations(self, session: Session) -> None:
        execute_event = self._kernel_execute_drained.get(session.session_id)
        if execute_event is not None:
            await execute_event.wait()
        event = self._session_resources_drained.get(session.session_id)
        if event is not None:
            await event.wait()
        try:
            await session.aclose()
        finally:
            self._track_session_cleanup_tasks(session)

    def _track_session_cleanup_tasks(self, session: Session) -> tuple[asyncio.Task[None], ...]:
        """Transfer session-owned cleanup tasks into the manager's strong-reference set."""
        tasks = session.take_cleanup_tasks()
        for task in tasks:
            self._session_owned_cleanup_tasks.setdefault(session.session_id, set()).add(task)
            self._resource_cleanup_tasks.add(task)
            task.add_done_callback(partial(self._on_session_owned_cleanup_done, session.session_id, session))
        return tasks

    def _on_session_owned_cleanup_done(
        self,
        session_id: str,
        session: Session | None,
        task: asyncio.Task[None],
    ) -> None:
        session_tasks = self._session_owned_cleanup_tasks.get(session_id)
        if session_tasks is not None:
            session_tasks.discard(task)
            if not session_tasks:
                self._session_owned_cleanup_tasks.pop(session_id, None)
        self._on_resource_cleanup_done(task)
        if session is not None:
            self._finalize_closed_session(session_id)

    async def _await_session_owned_cleanup(self, session_id: str) -> None:
        """Wait for every asynchronous cleanup task owned by one session."""
        errors: list[Exception] = []
        cancelled: asyncio.CancelledError | None = None
        while tasks := tuple(self._session_owned_cleanup_tasks.get(session_id, ())):
            results = await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)
            for task, result in zip(tasks, results):
                self._on_session_owned_cleanup_done(session_id, self._closing_sessions.get(session_id), task)
                if isinstance(result, asyncio.CancelledError):
                    cancelled = cancelled or result
                elif isinstance(result, Exception):
                    errors.append(result)
        if cancelled is not None:
            if errors:
                cancelled.add_note(str(ExceptionGroup("Additional resource cleanup failures.", errors)))
            raise cancelled
        if errors:
            raise ExceptionGroup(f"Session {session_id} resource cleanup failed.", errors)

    def _on_resource_cleanup_done(self, task: asyncio.Task[None]) -> None:
        if task not in self._resource_cleanup_tasks:
            return
        self._resource_cleanup_tasks.discard(task)
        if task.cancelled():
            self._resource_cleanup_cancellations.append(asyncio.CancelledError())
            return
        error = task.exception()
        if isinstance(error, Exception):
            self._resource_cleanup_errors.append(error)

    async def await_resource_cleanup(self) -> None:
        """Wait for all async cleanup started by synchronous session closure."""
        errors: list[Exception] = []
        cancelled: asyncio.CancelledError | None = None
        while self._resource_cleanup_tasks:
            tasks = tuple(self._resource_cleanup_tasks)
            try:
                await asyncio.gather(
                    *(asyncio.shield(task) for task in tasks),
                    return_exceptions=True,
                )
            except asyncio.CancelledError:
                # Cleanup continues under shield. Do not drop strong references:
                # the next drain must still observe and await these tasks.
                raise
            for task in tasks:
                self._on_resource_cleanup_done(task)
        for session_id, tasks in tuple(self._session_owned_cleanup_tasks.items()):
            tasks.difference_update(task for task in tuple(tasks) if task.done())
            if not tasks:
                self._session_owned_cleanup_tasks.pop(session_id, None)
                self._finalize_closed_session(session_id)
        errors.extend(self._resource_cleanup_errors)
        self._resource_cleanup_errors.clear()
        if self._resource_cleanup_cancellations:
            cancelled = self._resource_cleanup_cancellations[0]
            self._resource_cleanup_cancellations.clear()
        if cancelled is not None:
            if errors:
                cancelled.add_note(str(ExceptionGroup("Additional resource cleanup failures.", errors)))
            raise cancelled
        if errors:
            raise ExceptionGroup("Session resource cleanup failed.", errors)

    def _claim_session_close(
        self,
        session_id: str,
        *,
        caller: str,
        expected_generation: int | None = None,
        expected_closing_session: Session | None = None,
    ) -> tuple["Optional[asyncio.Task[None]]", "Optional[Session]"]:
        """Cancel work, schedule kernel teardown, and remove session ownership."""
        with self._session_lifecycle_lock:
            closing_generation = self._session_generations.get(session_id)
            if expected_closing_session is not None:
                if self._closing_sessions.get(session_id) is expected_closing_session:
                    shutdown_task = self._kernel_shutdown_tasks.get(session_id)
                    if shutdown_task is None or shutdown_task.done():
                        shutdown_task = self._schedule_kernel_shutdown(
                            session_id,
                            caller=caller,
                            cleanup_artifacts=False,
                            wait_for_executions=True,
                        )
                    return shutdown_task, None
                return None, None
            if expected_generation is not None and self._session_generations.get(session_id) != expected_generation:
                return None, None
            session = self.storage.retrieve(session_id)
            if session is not None:
                if closing_generation is not None:
                    session.extensions.update(self._session_lifecycle_extensions.get(closing_generation, {}))
                self._closing_session_ids.add(session_id)
                self._closing_sessions[session_id] = session
                try:
                    self.storage.delete(session_id)
                except BaseException:
                    self._closing_session_ids.discard(session_id)
                    self._closing_sessions.pop(session_id, None)
                    self._session_lifecycle_condition.notify_all()
                    raise
                self._session_generations.pop(session_id, None)
                if closing_generation is not None:
                    self._session_lifecycle_extensions.pop(closing_generation, None)
                self._retire_kernel_execute_lock(session_id)
            running_job_id = self._get_running_job_for_session(session_id)
            if running_job_id:
                job = self._background_jobs.get(running_job_id)
                if job:
                    job.success = False
                    job.error = f"Session {session_id} was closed while job {running_job_id} was running"
                    job.status = "failed"
                    self._mark_job_finished(job)
                    if job.task and not job.task.done():
                        job.task.cancel()

            shutdown_task = self._schedule_kernel_shutdown(
                session_id,
                caller=caller,
                cleanup_artifacts=False,
                wait_for_executions=True,
                expected_session_generation=closing_generation,
            )
        return shutdown_task, session

    def _finalize_closed_session(self, session_id: str) -> None:
        with self._session_lifecycle_lock:
            session = self._closing_sessions.get(session_id)
            shutdown_task = self._kernel_shutdown_tasks.get(session_id)
            shutdown_in_progress_elsewhere = (
                shutdown_task is not None and not shutdown_task.done() and shutdown_task is not _current_asyncio_task()
            )
            if (
                session is None
                or session_id in self._kernels
                or any(not task.done() for task in self._kernel_start_tasks.get(session_id, ()))
                or shutdown_in_progress_elsewhere
                or self._kernel_execute_lock_users.get(session_id, 0)
                or self._session_resource_users.get(session_id, 0)
                or session_id in self._pending_session_resource_cleanup
                or (
                    (resource_cleanup := self._session_resource_cleanup_tasks.get(session_id)) is not None
                    and not resource_cleanup.done()
                )
                or any(not task.done() for task in self._session_owned_cleanup_tasks.get(session_id, ()))
            ):
                return
        session.claim_session_file_cleanup()
        self._cleanup_session_artifacts(session_id)
        self._release_closing_session_id_if_safe(session_id, session)

    def _release_closing_session_id_if_safe(self, session_id: str, session: Session) -> None:
        if not session.session_file_cleanup_claimed():
            session.claim_session_file_cleanup()
        if not session.session_file_cleanup_claimed():
            return
        with self._session_lifecycle_condition:
            shutdown_task = self._kernel_shutdown_tasks.get(session_id)
            shutdown_in_progress_elsewhere = (
                shutdown_task is not None and not shutdown_task.done() and shutdown_task is not _current_asyncio_task()
            )
            if (
                session_id in self._kernels
                or shutdown_in_progress_elsewhere
                or self._kernel_execute_lock_users.get(session_id, 0)
                or self._session_resource_users.get(session_id, 0)
                or session_id in self._pending_session_resource_cleanup
                or (
                    (resource_cleanup := self._session_resource_cleanup_tasks.get(session_id)) is not None
                    and not resource_cleanup.done()
                )
                or any(not task.done() for task in self._session_owned_cleanup_tasks.get(session_id, ()))
            ):
                return
            self._closing_session_ids.discard(session_id)
            if self._closing_sessions.get(session_id) is session:
                self._closing_sessions.pop(session_id, None)
            self._session_lifecycle_condition.notify_all()

    async def aclose_session(
        self,
        session_id: str,
        *,
        expected_generation: int | None = None,
        expected_closing_session: Session | None = None,
    ) -> None:
        """Close a session and wait for its kernel to actually shut down.

        The awaitable counterpart to :meth:`close_session`. Prefer this
        wherever the kernel's resources must be released before proceeding —
        freeing GPU memory, tearing down a batch's child sessions, or
        reclaiming capacity before starting new work.
        """
        shutdown_task, session = self._claim_session_close(
            session_id,
            caller="aclose_session()",
            expected_generation=expected_generation,
            expected_closing_session=expected_closing_session,
        )
        cleanup_task: asyncio.Task[None] | None = None
        if session is not None:
            cleanup_task = self._schedule_session_cleanup_after_operations(session)
        elif expected_generation is None or expected_closing_session is not None:
            with self._session_lifecycle_lock:
                cleanup_task = self._session_resource_cleanup_tasks.get(session_id)
                pending_session = self._pending_session_resource_cleanup.get(session_id)
                closing_session = self._closing_sessions.get(session_id)
            if cleanup_task is None and pending_session is not None:
                session = pending_session
                cleanup_task = self._schedule_session_cleanup_after_operations(session)
            elif cleanup_task is not None or self._session_owned_cleanup_tasks.get(session_id):
                session = closing_session

        async def finish_cleanup() -> None:
            cleanup_error: BaseException | None = None
            try:
                if cleanup_task is not None:
                    _ = await cleanup_task
                await self._await_session_owned_cleanup(session_id)
            except asyncio.CancelledError as exc:
                cleanup_error = exc
            except Exception as exc:
                cleanup_error = exc
            finally:
                if session is not None:
                    self._track_session_cleanup_tasks(session)
                    self._finalize_closed_session(session_id)
            if shutdown_task is not None:
                _ = await shutdown_task
            else:
                await self.await_kernel_shutdown(session_id)
            if cleanup_error is not None:
                raise cleanup_error

        completion = asyncio.create_task(finish_cleanup())
        cancelled: asyncio.CancelledError | None = None
        try:
            while True:
                try:
                    await asyncio.shield(completion)
                    break
                except asyncio.CancelledError as exc:
                    cancelled = cancelled or exc
                    if completion.done():
                        break
        finally:
            if cancelled is not None:
                if completion.done() and not completion.cancelled():
                    try:
                        completion.result()
                    except BaseException as cleanup_error:
                        cancelled.add_note(f"Session cleanup also failed: {cleanup_error!r}")
                raise cancelled

    async def aclose_all_sessions(self) -> None:
        """Close every active session and wait for all kernel/resource teardown."""
        with self._session_lifecycle_lock:
            sessions: list[tuple[str, int | None, Session | None]] = [
                (session_id, self._adopt_session_generation_locked(session_id), None)
                for session_id in self.storage.list_all()
            ]
            active_session_ids = {session_id for session_id, _, _ in sessions}
            sessions.extend(
                (session_id, None, session)
                for session_id, session in self._closing_sessions.items()
                if session_id not in active_session_ids
            )
        tasks = []
        for session_id, generation, closing_session in sessions:
            kwargs: dict[str, Any] = {"expected_generation": generation}
            if closing_session is not None:
                kwargs["expected_closing_session"] = closing_session
            tasks.append(asyncio.create_task(self.aclose_session(session_id, **kwargs)))
        outer_cancellation: asyncio.CancelledError | None = None
        results: list[BaseException | None] = []
        if tasks:
            completion = asyncio.gather(*tasks, return_exceptions=True)
            try:
                while True:
                    try:
                        results = list(await asyncio.shield(completion))
                        break
                    except asyncio.CancelledError as exc:
                        outer_cancellation = outer_cancellation or exc
                        if completion.done():
                            results = list(completion.result())
                            break
            finally:
                for (session_id, _, _), task in zip(sessions, tasks):
                    if task.done() and not task.cancelled() and task.exception() is not None:
                        LOGGER.error("Failed to close session %s: %s", session_id, task.exception())
        errors: list[Exception] = [
            RuntimeError(f"Failed to close session {session_id}: {result}")
            for (session_id, _, _), result in zip(sessions, results)
            if isinstance(result, Exception)
        ]
        failed_session_ids = {
            session_id for (session_id, _, _), result in zip(sessions, results) if isinstance(result, Exception)
        }
        cancelled = next(
            (result for result in results if isinstance(result, asyncio.CancelledError)),
            outer_cancellation,
        )
        while self._kernel_shutdown_tasks:
            shutdowns = tuple(self._kernel_shutdown_tasks.values())
            try:
                await asyncio.gather(*(asyncio.shield(task) for task in shutdowns), return_exceptions=True)
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
        resource_cleanup = asyncio.create_task(self.await_resource_cleanup())
        while True:
            try:
                await asyncio.shield(resource_cleanup)
                break
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
                if resource_cleanup.done():
                    break
            except Exception as exc:
                errors.append(exc)
                break
        with self._session_lifecycle_lock:
            remaining_session_ids = sorted(self._closing_sessions)
        for _ in range(3):
            if not remaining_session_ids:
                break
            retry_sessions = []
            with self._session_lifecycle_lock:
                retry_sessions = [
                    (session_id, self._closing_sessions[session_id])
                    for session_id in remaining_session_ids
                    if session_id in self._closing_sessions
                ]
            retry_tasks = [
                asyncio.create_task(self.aclose_session(session_id, expected_closing_session=closing_session))
                for session_id, closing_session in retry_sessions
            ]
            retry_results: list[BaseException | None] = []
            if retry_tasks:
                completion = asyncio.gather(*retry_tasks, return_exceptions=True)
                while True:
                    try:
                        retry_results = list(await asyncio.shield(completion))
                        break
                    except asyncio.CancelledError as exc:
                        cancelled = cancelled or exc
                        if completion.done():
                            retry_results = list(completion.result())
                            break
            for (session_id, _), result in zip(retry_sessions, retry_results):
                if isinstance(result, asyncio.CancelledError):
                    cancelled = cancelled or result
                elif isinstance(result, Exception) and session_id not in failed_session_ids:
                    errors.append(RuntimeError(f"Failed to close session {session_id}: {result}"))
                    failed_session_ids.add(session_id)
            with self._session_lifecycle_lock:
                remaining_session_ids = sorted(self._closing_sessions)
        unreported_session_ids = [
            session_id for session_id in remaining_session_ids if session_id not in failed_session_ids
        ]
        if unreported_session_ids:
            errors.append(RuntimeError(f"Session teardown did not complete for: {', '.join(unreported_session_ids)}"))
        if cancelled is not None:
            if errors:
                cancelled.add_note(str(ExceptionGroup("Additional session cleanup failures.", errors)))
            raise cancelled
        if errors:
            raise ExceptionGroup("One or more sessions failed to close.", errors)

    # ========================================================================
    # Jupyter Kernel Management
    # ========================================================================

    async def _ensure_kernel_network_isolation_support(self) -> None:
        if self._kernel_network_isolation_validated:
            return
        if self._kernel_network_isolation_error is not None:
            raise RuntimeError(self._kernel_network_isolation_error)

        async with self._kernel_network_isolation_lock:
            if self._kernel_network_isolation_validated:
                return
            if self._kernel_network_isolation_error is not None:
                raise RuntimeError(self._kernel_network_isolation_error)
            try:
                validator = (
                    validate_seccomp_isolation_support
                    if self.config.kernel_network_mode == "seccomp"
                    else validate_network_isolation_support
                )
                await asyncio.to_thread(validator)
            except RuntimeError as exc:
                self._kernel_network_isolation_error = str(exc)
                raise
            self._kernel_network_isolation_validated = True

    async def _get_or_create_kernel(
        self,
        session_id: str,
        working_dir: Optional[str] = None,
        user_identity: Optional[str] = None,
    ) -> Tuple:
        """Get existing kernel for session or create a new one.

        Args:
            session_id: Session identifier.
            working_dir: Optional working directory for the kernel process.
            user_identity: User identity string to expose as ``USER_IDENTITY``
                in the kernel environment.
        """
        # A teardown claims its kernel synchronously, so the registry can only
        # still hold an entry here if no teardown has started. Waiting for one
        # already in flight avoids building a replacement alongside a kernel
        # that is still releasing its resources.
        with self._session_lifecycle_lock:
            session_generation = self._session_generations.get(session_id)
            if session_generation is None:
                if session_id in self._closing_session_ids or self.storage.retrieve(session_id) is None:
                    raise ValueError(f"Session {session_id} does not exist.")
                # Pluggable storage may be pre-populated before this manager
                # starts. Adopt such sessions lazily under the lifecycle lock.
                session_generation = self._adopt_session_generation_locked(session_id)
        while True:
            await self.await_kernel_shutdown(session_id)

            with self._session_lifecycle_lock:
                if self._session_generations.get(session_id) != session_generation:
                    raise ValueError(f"Session {session_id} was closed before its kernel could start.")
                existing_kernel = self._kernels.get(session_id)
                kernel_session_generation = self._kernel_session_generations.get(session_id)
                reusable_kernel = existing_kernel is not None and (
                    session_generation is None
                    or kernel_session_generation is None
                    or kernel_session_generation == session_generation
                )
                stale_shutdown = (
                    self._schedule_kernel_shutdown(
                        session_id,
                        caller="_get_or_create_kernel()",
                        cleanup_artifacts=False,
                    )
                    if existing_kernel is not None and not reusable_kernel
                    else None
                )
            if existing_kernel is None or not reusable_kernel:
                break

            # A registered kernel whose process died (native crash, OOM kill)
            # must be replaced rather than handed out again.
            kernel_alive = await self._kernel_process_is_alive(existing_kernel[0])
            with self._session_lifecycle_lock:
                if self._session_generations.get(session_id) != session_generation:
                    raise ValueError(f"Session {session_id} was closed while checking its kernel.")
                if self._kernels.get(session_id) is not existing_kernel:
                    # Torn down or replaced while probing; re-evaluate.
                    continue
                if kernel_alive:
                    LOGGER.debug(f"Reusing kernel for session {session_id}")
                    self._kernel_last_used[session_id] = time.time()
                    return existing_kernel
                running_job_id = self._get_running_job_for_session(session_id)
                running_job = self._background_jobs.get(running_job_id) if running_job_id is not None else None
                current_kernel_generation = self._kernel_generations.get(session_id)
                if running_job is not None and running_job.kernel_generation == current_kernel_generation:
                    # The collector owns crash diagnosis and artifact finalization
                    # for this generation. Replacing it here would cancel that task
                    # through teardown and overwrite the richer terminal result.
                    raise RuntimeError(f"Session busy — job {running_job_id} is still running")
                LOGGER.warning(
                    "Kernel process for session %s is no longer running (%s); replacing it",
                    session_id,
                    _describe_kernel_exit(existing_kernel[0]),
                )
                stale_shutdown = self._schedule_kernel_shutdown(
                    session_id,
                    caller="_get_or_create_kernel()",
                    cleanup_artifacts=False,
                )
            break
        if stale_shutdown is not None:
            # Drain the captured teardown under a shield so a cancelled
            # kernel-start request cannot cancel the shared task and leave the
            # old kernel running after its registry entry was already claimed.
            # Repeated cancellation must not return before it finishes, mirroring
            # the shielded drain loops used for session and rollback cleanup.
            stale_cancelled: asyncio.CancelledError | None = None
            while True:
                try:
                    _ = await asyncio.shield(stale_shutdown)
                    break
                except asyncio.CancelledError as exc:
                    stale_cancelled = stale_cancelled or exc
                    if stale_shutdown.done():
                        break
            if stale_cancelled is not None:
                raise stale_cancelled

        # Start new kernel
        LOGGER.info(f"Starting new Jupyter kernel for session {session_id}")
        kernel_manager = AsyncKernelManager(kernel_name=self.kernel_name)
        ipc_dir: Path | None = None

        # Start from a sanitized environment rather than inheriting credentials
        # and deployment metadata from the server process.
        env = self._build_kernel_environment()
        try:
            python_argv0 = kernel_manager.kernel_spec.argv[0]
            python_path = Path(python_argv0)
            bin_dir = python_path.parent
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"

            # Helpful hints for tooling that inspects these.
            prefix = bin_dir.parent
            if (prefix / "conda-meta").exists():
                env.setdefault("CONDA_PREFIX", str(prefix))
                env.setdefault("CONDA_DEFAULT_ENV", str(prefix.name))
            else:
                env.setdefault("VIRTUAL_ENV", str(prefix))
        except Exception:
            LOGGER.debug("Kernelspec inspection failed; using sanitized PATH", exc_info=True)

        if user_identity is not None:
            env["USER_IDENTITY"] = user_identity
        else:
            env.pop("USER_IDENTITY", None)

        kernel_client = None
        kernel_start_attempted = False
        registered = False
        launch_working_dir = working_dir
        seccomp_working_dir: str | None = None
        current_task = asyncio.current_task()
        if current_task is None:
            raise RuntimeError("Kernel startup requires an asyncio task.")
        with self._session_lifecycle_lock:
            if self._session_generations.get(session_id) != session_generation:
                raise ValueError(f"Session {session_id} was closed before its kernel could start.")
            self._kernel_start_tasks.setdefault(session_id, {})[current_task] = session_generation
        try:
            if self.config.kernel_network_mode == "isolated":
                await self._ensure_kernel_network_isolation_support()
                ipc_dir = configure_isolated_kernel(kernel_manager)
                self._kernel_ipc_dirs[kernel_manager] = ipc_dir
            elif self.config.kernel_network_mode == "seccomp":
                await self._ensure_kernel_network_isolation_support()
                for variable in (
                    "PYTHONHOME",
                    "PYTHONPATH",
                    "PYTHONSTARTUP",
                    "PYTHONUSERBASE",
                    "PYTHONNOUSERSITE",
                    "IPYTHONDIR",
                    "JUPYTER_CONFIG_DIR",
                    "JUPYTER_CONFIG_PATH",
                    "JUPYTER_PATH",
                ):
                    env.pop(variable, None)
                env["PYTHONNOUSERSITE"] = "1"
                seccomp_environment = await asyncio.to_thread(
                    validate_seccomp_kernel_environment,
                    kernel_manager,
                    env,
                )
                ipc_dir = configure_seccomp_kernel(kernel_manager, seccomp_environment)
                self._kernel_ipc_dirs[kernel_manager] = ipc_dir
                seccomp_working_dir = str(Path(working_dir or os.getcwd()).resolve())
                launch_working_dir = str(ipc_dir)
                env["IPYTHONDIR"] = str(ipc_dir / "ipython")
                env["JUPYTER_CONFIG_DIR"] = str(ipc_dir / "jupyter")

            kernel_start_attempted = True
            await kernel_manager.start_kernel(
                env=env,
                cwd=launch_working_dir,
                extra_arguments=["--HistoryManager.enabled=False"],
            )
            kernel_client = kernel_manager.client()
            kernel_client.start_channels()
            await kernel_client.wait_for_ready()
            await install_regex_helper(kernel_client)
            if seccomp_working_dir is not None:
                await install_seccomp_network_filter(kernel_client, seccomp_working_dir)

            # Store in registry
            with self._session_lifecycle_lock:
                session_is_current = self._session_generations.get(session_id) == session_generation
                if session_is_current:
                    self._kernels[session_id] = (kernel_manager, kernel_client)
                    self._kernel_last_used[session_id] = time.time()
                    self._assign_kernel_generation(session_id)
                    self._kernel_session_generations[session_id] = session_generation
                    registered = True
            if not session_is_current:
                raise ValueError(f"Session {session_id} was closed while its kernel was starting.")
        except BaseException:
            if not registered:

                async def rollback_kernel_start() -> None:
                    try:
                        if kernel_client is not None:
                            kernel_client.stop_channels()
                    finally:
                        try:
                            if kernel_start_attempted:
                                try:
                                    await kernel_manager.shutdown_kernel(now=True)
                                finally:
                                    await kernel_manager.cleanup_resources()
                        finally:
                            cleanup_isolated_kernel(self._kernel_ipc_dirs.pop(kernel_manager, ipc_dir))

                cleanup = asyncio.create_task(rollback_kernel_start())
                while True:
                    try:
                        _ = await asyncio.shield(cleanup)
                        break
                    except asyncio.CancelledError:
                        if cleanup.done():
                            break
                        continue
                    except Exception:
                        LOGGER.error("Failed to clean up kernel startup for session %s", session_id, exc_info=True)
                        break
            raise
        finally:
            with self._session_lifecycle_lock:
                starts = self._kernel_start_tasks.get(session_id)
                if starts is not None:
                    starts.pop(current_task, None)
                    if not starts:
                        self._kernel_start_tasks.pop(session_id, None)
                self._finalize_closed_session(session_id)

        LOGGER.info(f"Kernel started for session {session_id}")
        return kernel_manager, kernel_client

    def _assign_kernel_generation(self, session_id: str) -> int:
        """Stamp a freshly started kernel with a new, never-reused generation id."""
        self._kernel_generation_seq += 1
        generation = self._kernel_generation_seq
        previous = self._kernel_generations.get(session_id)
        if previous is not None:
            self._kernel_bootstrap_state.pop(previous, None)
        self._kernel_generations[session_id] = generation
        return generation

    def _discard_kernel_generation(self, session_id: str) -> None:
        """Forget the session's kernel generation and its bootstrap record.

        Memory hygiene only: generation ids are never reused, so a stale entry
        can never be mistaken for a live kernel's.
        """
        generation = self._kernel_generations.pop(session_id, None)
        if generation is not None:
            self._kernel_bootstrap_state.pop(generation, None)

    async def _kernel_process_is_alive(self, km: AsyncKernelManager) -> bool:
        """Probe the kernel process; probe failures are treated as alive."""
        try:
            result = km.is_alive()
            if inspect.isawaitable(result):
                result = await result
        except Exception:
            LOGGER.debug("Kernel liveness probe failed", exc_info=True)
            return True
        return bool(result)

    async def _evict_dead_kernel(self, session_id: str, kernel_generation: Optional[int]) -> None:
        """Tear down a session's dead kernel so the next call starts a fresh one.

        Only the kernel of ``kernel_generation`` is evicted; a replacement that
        is already registered is left alone. Session outputs and artifacts are
        preserved. Callers must already have recorded any background job's
        terminal state (and cleared the session's running-job marker) so the
        teardown neither overwrites it nor cancels the calling collector, and
        must not wait for the session's execution lock to drain (callers may
        hold it).
        """
        shutdown, joined_existing = self._schedule_kernel_eviction(session_id, kernel_generation)
        await self._await_kernel_eviction(session_id, shutdown, joined_existing)

    def _schedule_kernel_eviction(
        self,
        session_id: str,
        kernel_generation: Optional[int],
    ) -> tuple[Optional[asyncio.Task[None]], bool]:
        """Register generation-specific teardown before any caller can reuse the kernel."""
        with self._session_lifecycle_lock:
            existing_shutdown = self._kernel_shutdown_tasks.get(session_id)
            joined_existing = existing_shutdown is not None and not existing_shutdown.done()
            if kernel_generation is not None and self._kernel_generations.get(session_id) == kernel_generation:
                shutdown = self._schedule_kernel_shutdown(
                    session_id,
                    caller="kernel eviction",
                    cleanup_artifacts=False,
                )
            else:
                shutdown = existing_shutdown
        return shutdown, joined_existing

    async def _await_kernel_eviction(
        self,
        session_id: str,
        shutdown: Optional[asyncio.Task[None]],
        joined_existing: bool,
    ) -> None:
        """Wait for teardown unless it may be blocked on the caller's execution lease."""
        if shutdown is None:
            return
        if joined_existing:
            # Close-path teardown may be waiting for the execution lease held by
            # this caller. Let it finish after the lease is released.
            return
        try:
            await asyncio.shield(shutdown)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.debug("Dead kernel eviction for session %s failed", session_id, exc_info=True)

    async def _discard_timed_out_kernel(
        self,
        session_id: str,
        km: AsyncKernelManager,
        kernel_generation: Optional[int],
    ) -> None:
        """Interrupt and discard a timed-out kernel before accepting more code."""
        shutdown, joined_existing = self._schedule_kernel_eviction(session_id, kernel_generation)
        try:
            await km.interrupt_kernel()
        except Exception:
            LOGGER.warning("Failed to interrupt timed-out kernel for session %s", session_id, exc_info=True)
        await self._await_kernel_eviction(session_id, shutdown, joined_existing)

    def get_kernel_generation(self, session_id: str) -> Optional[int]:
        """Return the generation id of the session's current kernel.

        Generation ids are globally unique and monotonically increasing across
        the lifetime of this manager: restarting a session's kernel always
        yields a strictly greater id, and an id is never reused. Callers can
        therefore cache per-kernel state keyed on this value and detect a
        rebuilt kernel by comparing against the value they captured.

        Returns ``None`` when the session has no live kernel.
        """
        return self._kernel_generations.get(session_id)

    def is_kernel_bootstrapped(self, session_id: str, key: str) -> bool:
        """Whether ``key`` has been completed against the session's *current* kernel.

        Returns ``False`` when the session has no kernel, or when its kernel
        has been rebuilt since the bootstrap step ran.
        """
        generation = self._kernel_generations.get(session_id)
        if generation is None:
            return False
        return key in self._kernel_bootstrap_state.get(generation, frozenset())

    def mark_kernel_bootstrapped(self, session_id: str, key: str) -> bool:
        """Record that ``key`` has been completed against the current kernel.

        Returns ``False`` (and records nothing) when the session has no live
        kernel, so the caller's work will be retried against the next one.
        """
        generation = self._kernel_generations.get(session_id)
        if generation is None:
            return False
        self._kernel_bootstrap_state.setdefault(generation, set()).add(key)
        return True

    def _get_running_job_for_session(self, session_id: str) -> Optional[str]:
        """Return a running background job id for the session, if any."""
        job_id = self._session_running_jobs.get(session_id)
        if not job_id:
            return None

        job = self._background_jobs.get(job_id)
        if not job or job.status != "running":
            self._session_running_jobs.pop(session_id, None)
            return None
        return job_id

    def _mark_job_finished(self, job: _BackgroundJob) -> None:
        """Finalize a background job state and clear session busy markers."""
        job.completed_at = time.monotonic()
        if self._session_running_jobs.get(job.session_id) == job.job_id:
            self._session_running_jobs.pop(job.session_id, None)
        self._purge_old_completed_jobs()

    def _purge_old_completed_jobs(self) -> None:
        """Remove completed/failed jobs that exceed the TTL or max-retained count."""
        now = time.monotonic()
        to_delete = [
            jid
            for jid, j in self._background_jobs.items()
            if j.status != "running"
            and j.completed_at is not None
            and (now - j.completed_at) > _COMPLETED_JOB_TTL_SECONDS
        ]
        for jid in to_delete:
            del self._background_jobs[jid]

        finished = sorted(
            ((jid, j) for jid, j in self._background_jobs.items() if j.status != "running"),
            key=lambda x: x[1].completed_at or 0.0,
        )
        excess = len(finished) - _MAX_COMPLETED_JOBS
        if excess > 0:
            for jid, _ in finished[:excess]:
                del self._background_jobs[jid]

    # ------------------------------------------------------------------
    # Artifact pipeline
    # ------------------------------------------------------------------

    def _get_outputs_dir(self, session_id: str) -> Path:
        """Per-session subdir under :data:`_OUTPUTS_BASE_DIR`."""
        return _OUTPUTS_BASE_DIR / session_id

    def _prepare_outputs_preamble(self, session_id: str) -> str:
        """Inject AGORA_OUTPUT_DIR setup into the kernel once per kernel.

        Sets both the env var (so subprocess and library code see it) and a
        bare ``AGORA_OUTPUT_DIR`` symbol in the kernel namespace (so the
        agent can ``df.to_csv(f"{AGORA_OUTPUT_DIR}/x.csv")`` without an
        ``import os``).  Subsequent executes return empty; the kernel
        already has these set.

        Scoped to the kernel rather than the session because both live in the
        kernel process: if the session's kernel is rebuilt, the replacement
        starts with a blank namespace and needs the preamble again.
        """
        if self.is_kernel_bootstrapped(session_id, KERNEL_BOOTSTRAP_OUTPUTS):
            return ""
        outputs_dir = str(self._get_outputs_dir(session_id))
        self.mark_kernel_bootstrapped(session_id, KERNEL_BOOTSTRAP_OUTPUTS)
        return (
            "import os as __agora_os__\n"
            f"__agora_os__.environ['AGORA_OUTPUT_DIR'] = {outputs_dir!r}\n"
            f"AGORA_OUTPUT_DIR = {outputs_dir!r}\n"
            f"def agora_output(__name: str) -> str:\n"
            f'    """Return the full path for a file under AGORA_OUTPUT_DIR."""\n'
            f"    import os as _os\n"
            f"    return _os.path.join(AGORA_OUTPUT_DIR, __name)\n"
            "del __agora_os__\n"
        )

    def _is_denylisted_artifact(self, path: Path) -> bool:
        """Skip caches, hidden files, and known-noise filenames."""
        if path.name.startswith("."):
            return True
        if path.suffix in _ARTIFACT_DENY_SUFFIXES:
            return True
        if any(part in _ARTIFACT_DENY_COMPONENTS for part in path.parts):
            return True
        return False

    def _snapshot_outputs_dir(self, session_id: str) -> dict[str, Tuple[int, float]]:
        """Return ``{relative_path: (size, mtime)}`` for files in the outputs dir.

        Used to diff before/after each execute and identify new or modified
        artifacts.  Returns empty if the dir doesn't exist (session whose
        mkdir failed at create time, or a path-misconfigured deployment).
        """
        outputs_dir = self._get_outputs_dir(session_id)
        if not outputs_dir.is_dir():
            return {}
        snapshot: dict[str, Tuple[int, float]] = {}
        for path in outputs_dir.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(outputs_dir)
            if self._is_denylisted_artifact(rel):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            snapshot[str(rel)] = (stat.st_size, stat.st_mtime)
        return snapshot

    def _register_artifacts_from_diff(
        self,
        session_id: str,
        before: dict[str, Tuple[int, float]],
        after: dict[str, Tuple[int, float]],
    ) -> list[dict]:
        """Diff two snapshots and register each new/changed file as an artifact.

        Returns a list of metadata dicts suitable for the
        ``CodeExecutionResult.artifacts`` field.  The dicts contain a
        ``download_token`` placeholder rather than a fully-qualified URL —
        URL composition happens in the MCP server layer where the public
        base URL is known.
        """
        outputs_dir = self._get_outputs_dir(session_id)
        registry = self._session_artifacts.setdefault(session_id, {})
        records: list[dict] = []
        for rel_path, after_info in after.items():
            if before.get(rel_path) == after_info:
                continue  # unchanged
            size_bytes, mtime = after_info
            if size_bytes > _MAX_ARTIFACT_SIZE_BYTES:
                LOGGER.warning(
                    "Skipping artifact %s in session %s: %d bytes exceeds cap %d",
                    rel_path,
                    session_id,
                    size_bytes,
                    _MAX_ARTIFACT_SIZE_BYTES,
                )
                continue
            token = uuid.uuid4().hex
            record = _ArtifactRecord(
                token=token,
                path=outputs_dir / rel_path,
                name=rel_path,
                size_bytes=size_bytes,
                mime_type=mimetypes.guess_type(rel_path)[0] or "application/octet-stream",
                modified_at=mtime,
            )
            registry[token] = record
            records.append(
                {
                    "name": rel_path,
                    "size_bytes": size_bytes,
                    "mime_type": record.mime_type,
                    "modified_at": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
                    "download_token": token,
                }
            )
        return records

    def get_artifact_record(self, session_id: str, token: str) -> Optional[_ArtifactRecord]:
        """Look up an artifact for the download endpoint.

        Returns ``None`` for unknown sessions/tokens *and* for tokens whose
        backing file has been removed — both surface as 404 at the HTTP
        layer.
        """
        record = self._session_artifacts.get(session_id, {}).get(token)
        if record is None:
            return None
        if not record.path.is_file():
            return None
        return record

    def find_artifact_by_name(self, session_id: str, artifact_name: str) -> Optional[_ArtifactRecord]:
        """Find a registered artifact by its relative name within a session.

        Looks up a previously registered artifact (i.e. one that was discovered
        during a snapshot-diff after an execute) by its relative filename.  This
        is used by the publish pipeline to resolve the local path of an artifact
        before pushing it to remote storage.

        Args:
            session_id: The session that owns the artifact.
            artifact_name: Relative filename as registered (e.g. ``"results.csv"``
                or ``"subdir/report.pdf"``).

        Returns:
            The :class:`_ArtifactRecord` if found and the backing file still
            exists, otherwise ``None``.
        """
        registry = self._session_artifacts.get(session_id, {})
        for record in registry.values():
            if record.name == artifact_name:
                if record.path.is_file():
                    return record
                return None
        return None

    def _cleanup_session_artifacts(self, session_id: str) -> None:
        """Drop the token map and remove the on-disk outputs dir."""
        self._session_artifacts.pop(session_id, None)
        outputs_dir = self._get_outputs_dir(session_id)
        if outputs_dir.exists():
            try:
                shutil.rmtree(outputs_dir, ignore_errors=True)
            except OSError:
                LOGGER.warning("Failed to remove outputs dir for session %s", session_id, exc_info=True)

    def _finalize_background_artifacts(self, job: _BackgroundJob) -> None:
        """Diff the outputs dir against the pre-execute snapshot and record
        new/modified files on the job.

        Best-effort: snapshot or registration failures are logged and leave
        ``job.artifacts`` empty rather than failing the job — matches the
        foreground path's behavior in :meth:`_execute_code_locked`.  Skipped
        when the session has already been cleaned up (the outputs dir is
        gone, so the snapshot would be empty anyway).
        """
        try:
            outputs_after = self._snapshot_outputs_dir(job.session_id)
            job.artifacts = self._register_artifacts_from_diff(job.session_id, job.outputs_before, outputs_after)
        except Exception:
            LOGGER.warning(
                "Background artifact discovery failed for session %s job %s",
                job.session_id,
                job.job_id,
                exc_info=True,
            )

    async def _collect_background_job(
        self,
        job: _BackgroundJob,
        km: AsyncKernelManager,
        kc: "AsyncKernelClient",
    ) -> None:
        """Collect iopub messages for a running background execution."""
        keepalive_interval_seconds = self.execution_session_keepalive_seconds
        last_keepalive = job.start_time - keepalive_interval_seconds
        last_liveness_check = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if now - last_keepalive >= keepalive_interval_seconds:
                    if not self._touch_session_if_present(job.session_id):
                        job.success = False
                        job.error = (
                            f"Session {job.session_id} was cleaned up while execution was in progress. "
                            "Please create a new session and retry."
                        )
                        job.status = "failed"
                        self._mark_job_finished(job)
                        return
                    last_keepalive = now

                if now - job.start_time > job.timeout:
                    job.success = False
                    job.error = f"Execution timeout after {job.timeout}s"
                    job.status = "failed"
                    # Capture anything written before the interrupt fired.
                    self._finalize_background_artifacts(job)
                    self._mark_job_finished(job)
                    await self._discard_timed_out_kernel(job.session_id, km, job.kernel_generation)
                    return

                try:
                    msg = await kc.get_iopub_msg(timeout=1.0)
                except queue.Empty:
                    if time.monotonic() - last_liveness_check >= _KERNEL_LIVENESS_CHECK_INTERVAL_S:
                        last_liveness_check = time.monotonic()
                        if not await self._kernel_process_is_alive(km):
                            job.success = False
                            job.error = _kernel_death_message(job.session_id, km)
                            job.status = "failed"
                            LOGGER.error("%s (background job %s)", job.error, job.job_id)
                            self._finalize_background_artifacts(job)
                            # Finish the job before evicting so the teardown
                            # does not overwrite its error or cancel this task.
                            self._mark_job_finished(job)
                            await self._evict_dead_kernel(job.session_id, job.kernel_generation)
                            return
                    continue

                msg_type = msg["msg_type"]
                content = msg.get("content", {})
                parent_id = msg.get("parent_header", {}).get("msg_id")

                if parent_id != job.msg_id:
                    continue

                if msg_type == "stream":
                    stream_name = content.get("name", "stdout")
                    text = content.get("text", "")
                    if stream_name == "stdout":
                        job.stdout_parts.append(text)
                    elif stream_name == "stderr":
                        job.stderr_parts.append(text)
                elif msg_type == "error":
                    traceback = "\n".join(content.get("traceback", []))
                    job.stderr_parts.append(_strip_ansi(traceback))
                    job.success = False
                    job.iopub_error_received = True
                elif msg_type == "execute_result":
                    data = content.get("data", {})
                    text_result = data.get("text/plain", "")
                    if text_result:
                        job.stdout_parts.append(text_result)
                elif msg_type == "status" and content.get("execution_state") == "idle":
                    while True:
                        try:
                            trailing_msg = await asyncio.wait_for(kc.get_iopub_msg(timeout=0.2), timeout=0.5)
                        except (queue.Empty, asyncio.TimeoutError):
                            break
                        r_type = trailing_msg["msg_type"]
                        r_content = trailing_msg.get("content", {})
                        r_parent = trailing_msg.get("parent_header", {}).get("msg_id")
                        if r_parent != job.msg_id:
                            continue
                        if r_type == "stream":
                            txt = r_content.get("text", "")
                            if r_content.get("name") == "stdout":
                                job.stdout_parts.append(txt)
                            elif r_content.get("name") == "stderr":
                                job.stderr_parts.append(txt)
                        elif r_type == "execute_result":
                            data = r_content.get("data", {})
                            t = data.get("text/plain", "")
                            if t:
                                job.stdout_parts.append(t)
                        elif r_type == "error":
                            traceback = "\n".join(r_content.get("traceback", []))
                            job.stderr_parts.append(_strip_ansi(traceback))
                            job.success = False
                            job.iopub_error_received = True
                    reply_failure = _execute_reply_failure(await _get_execute_reply(kc, job.msg_id))
                    if reply_failure is not None:
                        job.success = False
                        job.error = reply_failure
                        if not job.iopub_error_received:
                            _append_stderr_message(job.stderr_parts, reply_failure)
                    break

            job.status = "completed" if job.success else "failed"
            self._kernel_last_used[job.session_id] = time.time()
            self._finalize_background_artifacts(job)
            self._mark_job_finished(job)
        except Exception as e:
            job.success = False
            job.error = f"Background job failed: {e}"
            job.stderr_parts.append(str(e))
            job.status = "failed"
            self._finalize_background_artifacts(job)
            self._mark_job_finished(job)

    async def _collect_background_job_with_resources(
        self,
        job: _BackgroundJob,
        km: AsyncKernelManager,
        kc: "AsyncKernelClient",
        resource_operation: Any,
    ) -> None:
        try:
            await self._collect_background_job(job, km, kc)
        finally:
            await resource_operation.__aexit__(None, None, None)

    def _start_background_job_collector(
        self,
        job: _BackgroundJob,
        km: AsyncKernelManager,
        kc: "AsyncKernelClient",
        resource_operation: Any,
    ) -> asyncio.Task[None]:
        """Start a collector and release its lease even if cancelled before first execution."""
        started = False

        async def collect() -> None:
            nonlocal started
            started = True
            await self._collect_background_job_with_resources(job, km, kc, resource_operation)

        task = asyncio.create_task(collect())

        def release_unstarted_collector(_completed: asyncio.Task[None]) -> None:
            if not started:
                release_task = asyncio.create_task(resource_operation.__aexit__(None, None, None))
                self._background_lease_release_tasks.add(release_task)
                self._session_owned_cleanup_tasks.setdefault(job.session_id, set()).add(release_task)
                self._resource_cleanup_tasks.add(release_task)
                release_task.add_done_callback(partial(self._on_session_owned_cleanup_done, job.session_id, None))
                release_task.add_done_callback(self._background_lease_release_tasks.discard)

        task.add_done_callback(release_unstarted_collector)
        return task

    async def start_background_execution_for_session(
        self, session_id: str, code: str, timeout: float, working_dir: Optional[str] = None
    ) -> dict[str, str]:
        """Start execution and return immediately with a background job id."""
        async with self.session_resource_operation(session_id):
            async with self._kernel_execution_lock(session_id):
                return await self._start_background_execution_for_session(session_id, code, timeout, working_dir)

    async def _start_background_execution_for_session(
        self, session_id: str, code: str, timeout: float, working_dir: Optional[str] = None
    ) -> dict[str, str]:
        try:
            session = self.get_session(session_id)
            user_identity = session.user_identity
        except ValueError:
            raise ValueError(
                f"Session {session_id} is no longer available (expired or cleaned up). "
                "Please create a new session and retry."
            ) from None

        running_job_id = self._get_running_job_for_session(session_id)
        if running_job_id:
            raise RuntimeError(f"Session busy — job {running_job_id} is still running")

        km, kc = await self._get_or_create_kernel(session_id, working_dir, user_identity=user_identity)
        kernel_generation = self.get_kernel_generation(session_id)
        code = self._prepare_outputs_preamble(session_id) + code
        outputs_before = self._snapshot_outputs_dir(session_id)
        msg_id = kc.execute(code, store_history=False)

        job_id = f"j_{uuid.uuid4().hex[:12]}"
        job = _BackgroundJob(
            job_id=job_id,
            session_id=session_id,
            msg_id=msg_id,
            timeout=timeout,
            start_time=time.monotonic(),
            user_identity=user_identity,
            outputs_before=outputs_before,
            kernel_generation=kernel_generation,
        )
        resource_operation = self.session_resource_operation(session_id)
        await resource_operation.__aenter__()
        try:
            job.task = self._start_background_job_collector(job, km, kc, resource_operation)
        except BaseException:
            await resource_operation.__aexit__(None, None, None)
            raise
        self._background_jobs[job_id] = job
        self._session_running_jobs[session_id] = job_id

        return {"job_id": job_id, "status": job.status, "session_id": session_id}

    async def start_promoted_execution_for_session(
        self,
        session_id: str,
        code: str,
        timeout: float,
        promotion_threshold_s: float,
        working_dir: Optional[str] = None,
    ) -> "Tuple[str, str, bool, list[dict], list[dict]] | dict[str, Any]":
        """Execute code synchronously, promoting to a background job if it exceeds the threshold.

        Starts executing like the normal foreground path. If the kernel reaches
        ``idle`` within *promotion_threshold_s* seconds the result is returned
        as a ``(stdout, stderr, success, displays, artifacts)`` tuple — identical
        to :meth:`execute_code_for_session`.  If the threshold expires while the
        kernel is still busy, the in-flight execution is registered as a
        :class:`_BackgroundJob` and a job-handle dict is returned instead.

        Args:
            session_id: Session identifier.
            code: Python code to execute.  This method applies the outputs
                preamble internally (same as the foreground path), so
                callers should pass the raw user code — **not** pre-preambled.
            timeout: Total execution timeout in seconds.
            promotion_threshold_s: Seconds to wait before promoting.
            working_dir: Optional working directory for the kernel.

        Returns:
            Either the 5-tuple ``(stdout, stderr, success, displays, artifacts)``
            when the execution completes within the threshold, or a dict with
            ``job_id``, ``status``, ``session_id``, and ``promoted=True``.
        """
        if timeout <= promotion_threshold_s:
            raise ValueError(
                f"timeout ({timeout}s) must be greater than promotion_threshold_s ({promotion_threshold_s}s)"
            )
        async with self.session_resource_operation(session_id):
            return await self._start_promoted_execution_for_session(
                session_id,
                code,
                timeout,
                promotion_threshold_s,
                working_dir,
            )

    async def _start_promoted_execution_for_session(
        self,
        session_id: str,
        code: str,
        timeout: float,
        promotion_threshold_s: float,
        working_dir: Optional[str] = None,
    ) -> "Tuple[str, str, bool, list[dict], list[dict]] | dict[str, Any]":
        try:
            session = self.get_session(session_id)
            user_identity = session.user_identity
        except ValueError:
            return (
                "",
                (
                    f"Session {session_id} is no longer available (expired or cleaned up). "
                    "Please create a new session and retry."
                ),
                False,
                [],
                [],
            )

        running_job_id = self._get_running_job_for_session(session_id)
        if running_job_id:
            return "", f"Session busy — job {running_job_id} is still running", False, [], []

        async with self._kernel_execution_lock(session_id):
            running_job_id = self._get_running_job_for_session(session_id)
            if running_job_id:
                return "", f"Session busy — job {running_job_id} is still running", False, [], []
            km, kc = await self._get_or_create_kernel(session_id, working_dir, user_identity=user_identity)
            kernel_generation = self.get_kernel_generation(session_id)
            code = self._prepare_outputs_preamble(session_id) + code
            outputs_before = self._snapshot_outputs_dir(session_id)
            msg_id = kc.execute(code, store_history=False)

            # --- Collect iopub messages for up to promotion_threshold_s ---
            stdout_parts: list[str] = []
            stderr_parts: list[str] = []
            displays: list[dict] = []
            displays_bytes = 0
            success = True
            iopub_error_received = False
            completed = False

            def _maybe_capture_display(content_data: dict, content_meta: dict) -> None:
                nonlocal displays_bytes
                entry = _extract_display(content_data, content_meta)
                if entry is None:
                    return
                size = len(entry["data"]) if isinstance(entry["data"], (str, bytes)) else 0
                if displays_bytes + size > _MAX_DISPLAY_BYTES_PER_EXECUTE:
                    return
                displays_bytes += size
                displays.append(entry)

            start_time = time.monotonic()
            deadline = start_time + promotion_threshold_s
            last_liveness_check = start_time
            kernel_died = False

            while True:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    break  # threshold reached, promote

                try:
                    msg = await asyncio.wait_for(
                        kc.get_iopub_msg(timeout=min(remaining, 1.0)),
                        timeout=remaining + 0.5,
                    )
                except (queue.Empty, asyncio.TimeoutError):
                    if time.monotonic() - last_liveness_check >= _KERNEL_LIVENESS_CHECK_INTERVAL_S:
                        last_liveness_check = time.monotonic()
                        if not await self._kernel_process_is_alive(km):
                            kernel_died = True
                            break
                    if time.monotonic() >= deadline:
                        break
                    continue

                msg_type = msg["msg_type"]
                content = msg.get("content", {})
                parent_id = msg.get("parent_header", {}).get("msg_id")
                if parent_id != msg_id:
                    continue

                if msg_type == "stream":
                    stream_name = content.get("name", "stdout")
                    text = content.get("text", "")
                    if stream_name == "stdout":
                        stdout_parts.append(text)
                    elif stream_name == "stderr":
                        stderr_parts.append(text)
                elif msg_type == "error":
                    traceback = "\n".join(content.get("traceback", []))
                    stderr_parts.append(_strip_ansi(traceback))
                    success = False
                    iopub_error_received = True
                elif msg_type == "execute_result":
                    data = content.get("data", {})
                    text_result = data.get("text/plain", "")
                    if text_result:
                        stdout_parts.append(text_result)
                    _maybe_capture_display(data, content.get("metadata", {}))
                elif msg_type in ("display_data", "update_display_data"):
                    data = content.get("data", {})
                    text_result = data.get("text/plain", "")
                    if text_result:
                        stdout_parts.append(text_result)
                    _maybe_capture_display(data, content.get("metadata", {}))
                elif msg_type == "status" and content.get("execution_state") == "idle":
                    # Drain trailing messages
                    while True:
                        try:
                            trailing_msg = await asyncio.wait_for(kc.get_iopub_msg(timeout=0.2), timeout=0.5)
                        except (queue.Empty, asyncio.TimeoutError, Exception):
                            break
                        r_type = trailing_msg["msg_type"]
                        r_content = trailing_msg.get("content", {})
                        r_parent = trailing_msg.get("parent_header", {}).get("msg_id")
                        if r_parent != msg_id:
                            continue
                        if r_type == "stream":
                            txt = r_content.get("text", "")
                            if r_content.get("name") == "stdout":
                                stdout_parts.append(txt)
                            elif r_content.get("name") == "stderr":
                                stderr_parts.append(txt)
                        elif r_type == "execute_result":
                            data = r_content.get("data", {})
                            t = data.get("text/plain", "")
                            if t:
                                stdout_parts.append(t)
                            _maybe_capture_display(data, r_content.get("metadata", {}))
                        elif r_type in ("display_data", "update_display_data"):
                            data = r_content.get("data", {})
                            t = data.get("text/plain", "")
                            if t:
                                stdout_parts.append(t)
                            _maybe_capture_display(data, r_content.get("metadata", {}))
                        elif r_type == "error":
                            traceback = "\n".join(r_content.get("traceback", []))
                            stderr_parts.append(_strip_ansi(traceback))
                            success = False
                            iopub_error_received = True
                    reply_failure = _execute_reply_failure(await _get_execute_reply(kc, msg_id))
                    if reply_failure is not None:
                        success = False
                        if not iopub_error_received:
                            _append_stderr_message(stderr_parts, reply_failure)
                    completed = True
                    break

            if kernel_died:
                return await self._fail_execution_on_dead_kernel(
                    session_id=session_id,
                    km=km,
                    kernel_generation=kernel_generation,
                    stdout_parts=stdout_parts,
                    stderr_parts=stderr_parts,
                    displays=displays,
                    outputs_before=outputs_before,
                )

            if completed:
                # Finished within threshold — return as normal foreground result
                stdout = "".join(stdout_parts)
                stderr = "".join(stderr_parts)
                self._kernel_last_used[session_id] = time.time()
                try:
                    outputs_after = self._snapshot_outputs_dir(session_id)
                    artifacts = self._register_artifacts_from_diff(session_id, outputs_before, outputs_after)
                except Exception:
                    LOGGER.warning("Artifact discovery failed for session %s", session_id, exc_info=True)
                    artifacts = []
                return stdout, stderr, success, displays, artifacts

            # --- Promote to background job ---
            job_id = f"j_{uuid.uuid4().hex[:12]}"
            job = _BackgroundJob(
                job_id=job_id,
                session_id=session_id,
                msg_id=msg_id,
                timeout=timeout,
                start_time=start_time,
                user_identity=user_identity or "",
                stdout_parts=stdout_parts,
                stderr_parts=stderr_parts,
                success=success,
                iopub_error_received=iopub_error_received,
                outputs_before=outputs_before,
                kernel_generation=kernel_generation,
            )
            resource_operation = self.session_resource_operation(session_id)
            await resource_operation.__aenter__()
            try:
                job.task = self._start_background_job_collector(job, km, kc, resource_operation)
            except BaseException:
                await resource_operation.__aexit__(None, None, None)
                raise
            self._background_jobs[job_id] = job
            self._session_running_jobs[session_id] = job_id

            return {
                "job_id": job_id,
                "status": "running",
                "session_id": session_id,
                "promoted": True,
            }

    def check_background_job(self, job_id: str, caller_identity: Optional[str] = None) -> dict[str, Any]:
        """Return current status/output for a background job.

        Args:
            job_id: Background job identifier.
            caller_identity: When provided, the caller's user identity is compared to
                the identity that submitted the job. Both a missing job and an identity
                mismatch raise ``ValueError("Job {job_id} not found")`` so that callers
                cannot use differing error messages to probe whether a job ID exists.
        """
        job = self._background_jobs.get(job_id)
        if not job:
            raise ValueError(f"Job {job_id} not found")

        if caller_identity and job.user_identity and caller_identity != job.user_identity:
            raise ValueError(f"Job {job_id} not found")

        now = time.monotonic()
        elapsed_seconds = (job.completed_at or now) - job.start_time
        result: dict[str, Any] = {
            "job_id": job.job_id,
            "session_id": job.session_id,
            "status": job.status,
            "elapsed_seconds": round(elapsed_seconds, 3),
        }

        if job.status == "running":
            result["stdout"] = "".join(job.stdout_parts)
            result["stderr"] = "".join(job.stderr_parts)
            return result

        result["stdout"] = "".join(job.stdout_parts)
        result["stderr"] = "".join(job.stderr_parts)
        result["success"] = job.success
        if job.error:
            result["error"] = job.error
        # Artifacts are populated by _finalize_background_artifacts when the
        # job reaches a terminal state; carry them here without download URLs
        # — URL composition happens in the MCP server layer where the public
        # base URL is known (matches the foreground path's contract).
        result["artifacts"] = list(job.artifacts)
        return result

    def get_background_job_owner(self, job_id: str, *, session_id: str) -> Optional[str]:
        """Return the retained submitter identity only for the job's own session."""
        job = self._background_jobs.get(job_id)
        if job is None or job.session_id != session_id:
            return None
        return job.user_identity or None

    async def execute_code_for_job_kernel(
        self, job_id: str, *, session_id: str, code: str, timeout: float
    ) -> Optional[Tuple[str, str, bool, list[dict], list[dict]]]:
        """Execute only in a retained job's live kernel, never starting a replacement."""
        job = self._background_jobs.get(job_id)
        if job is None or job.session_id != session_id or job.kernel_generation is None:
            return None
        generation = job.kernel_generation
        try:
            async with self.session_resource_operation(session_id):
                async with self._kernel_execution_lock(session_id):
                    if self._get_running_job_for_session(session_id):
                        return None
                    return await self._execute_code_locked(
                        session_id=session_id,
                        code=code,
                        timeout=timeout,
                        working_dir=None,
                        user_identity=job.user_identity,
                        expected_kernel_generation=generation,
                    )
        except ValueError:
            return None

    async def await_background_job(self, job_id: str) -> Optional[dict[str, Any]]:
        """Wait for a background job's task to reach a terminal state, then return its status.

        Returns ``None`` if the job was never registered or has already been purged.
        Used by the activity publisher to emit ``job_finished`` events. A task that
        raised or was cancelled (for example by ``close_session``) is terminal: the
        snapshot reflects the status recorded by the collector or by the canceller.
        Cancelling this waiter does not cancel the underlying job.
        """
        job = self._background_jobs.get(job_id)
        if job is None or job.task is None:
            return None
        task = job.task
        # asyncio.wait neither re-raises the task's outcome nor cancels the task
        # when this waiter is cancelled: a job cancelled by close/teardown still
        # reaches a terminal snapshot, and cancelling the waiter leaves the job running.
        await asyncio.wait((task,))
        if not task.cancelled() and task.exception() is not None:
            LOGGER.debug("Background job task raised for job_id=%s", job_id, exc_info=task.exception())
        try:
            return self.check_background_job(job_id)
        except ValueError:
            return None

    def _get_kernel_execute_lock(self, session_id: str) -> asyncio.Lock:
        """Get-or-create the asyncio.Lock that serializes kernel access for *session_id*.

        A Jupyter kernel client has a single iopub queue; running ``kc.execute``
        and draining replies from two coroutines at once causes one coroutine to
        consume the other's ``status: idle`` reply, which leaves the loser
        spinning until its timeout fires.  Serializing here is correct because
        the kernel only processes one execute at a time anyway.
        """
        with self._session_lifecycle_lock:
            lock = self._kernel_execute_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._kernel_execute_locks[session_id] = lock
            return lock

    @asynccontextmanager
    async def _kernel_execution_lock(self, session_id: str) -> AsyncIterator[None]:
        """Retain a session's execute lock until every captured caller releases it."""
        with self._session_lifecycle_lock:
            lock = self._get_kernel_execute_lock(session_id)
            event = self._kernel_execute_drained.get(session_id)
            if event is None:
                event = asyncio.Event()
                self._kernel_execute_drained[session_id] = event
            event.clear()
            self._kernel_execute_lock_users[session_id] = self._kernel_execute_lock_users.get(session_id, 0) + 1
            if session_id not in self._session_generations:
                self._retired_kernel_execute_locks.add(session_id)
        try:
            async with lock:
                yield
        finally:
            pending_cleanup: Session | None = None
            with self._session_lifecycle_lock:
                remaining = self._kernel_execute_lock_users[session_id] - 1
                if remaining:
                    self._kernel_execute_lock_users[session_id] = remaining
                else:
                    self._kernel_execute_lock_users.pop(session_id, None)
                    drained = self._kernel_execute_drained.pop(session_id, None)
                    if drained is not None:
                        drained.set()
                    if (
                        session_id in self._retired_kernel_execute_locks
                        and self._kernel_execute_locks.get(session_id) is lock
                    ):
                        self._kernel_execute_locks.pop(session_id, None)
                        self._retired_kernel_execute_locks.discard(session_id)
                    pending_cleanup = self._pending_session_resource_cleanup.get(session_id)
            if pending_cleanup is not None:
                self._schedule_session_cleanup_after_operations(pending_cleanup)
            self._finalize_closed_session(session_id)

    def validate_session_generation(self, session_id: str, expected_generation: Optional[int]) -> None:
        """Reject admission if a captured lookup no longer belongs to this lifecycle."""
        with self._session_lifecycle_lock:
            if (
                expected_generation is None
                or self._session_generations.get(session_id) != expected_generation
                or session_id in self._closing_session_ids
                or self.storage.retrieve(session_id) is None
            ):
                raise ValueError(f"Session {session_id} not found or is closing")

    def session_resource_operation(
        self, session_id: str, *, expected_generation: Optional[int] = None
    ) -> AsyncContextManager[None]:
        """Keep resources alive, optionally pinning a generation captured before authorization."""
        session_generation = expected_generation
        if session_generation is None:
            with self._session_lifecycle_lock:
                session_generation = self._session_generations.get(session_id)
                if (
                    session_generation is None
                    and session_id not in self._closing_session_ids
                    and self.storage.retrieve(session_id) is not None
                ):
                    session_generation = self._adopt_session_generation_locked(session_id)

        @asynccontextmanager
        async def operation() -> AsyncIterator[None]:
            with self._session_lifecycle_lock:
                self.validate_session_generation(session_id, session_generation)
                event = self._session_resources_drained.get(session_id)
                if event is None:
                    event = asyncio.Event()
                    self._session_resources_drained[session_id] = event
                event.clear()
                self._session_resource_users[session_id] = self._session_resource_users.get(session_id, 0) + 1
            try:
                yield
            finally:
                pending_cleanup: Session | None = None
                with self._session_lifecycle_lock:
                    remaining = self._session_resource_users[session_id] - 1
                    if remaining:
                        self._session_resource_users[session_id] = remaining
                    else:
                        self._session_resource_users.pop(session_id, None)
                        drained = self._session_resources_drained.pop(session_id, None)
                        if drained is not None:
                            drained.set()
                        pending_cleanup = self._pending_session_resource_cleanup.get(session_id)
                if pending_cleanup is not None:
                    self._schedule_session_cleanup_after_operations(pending_cleanup)
                self._finalize_closed_session(session_id)

        return operation()

    def _adopt_session_generation_locked(self, session_id: str) -> int:
        """Return a session lifecycle generation, assigning one while the lifecycle lock is held."""
        session_generation = self._session_generations.get(session_id)
        if session_generation is None:
            self._session_generation_seq += 1
            session_generation = self._session_generation_seq
            self._session_generations[session_id] = session_generation
        return session_generation

    def _retire_kernel_execute_lock(self, session_id: str) -> None:
        """Reclaim a closed session's lock once callers that captured it drain."""
        if self._kernel_execute_lock_users.get(session_id, 0):
            self._retired_kernel_execute_locks.add(session_id)
        else:
            self._kernel_execute_locks.pop(session_id, None)
            self._retired_kernel_execute_locks.discard(session_id)

    async def ensure_kernel_for_session(
        self,
        session_id: str,
        working_dir: Optional[str] = None,
    ) -> None:
        """Ensure the session has a live kernel before checking kernel-local state."""
        resource_operation = self.session_resource_operation(session_id)
        await resource_operation.__aenter__()
        try:
            session = self.get_session(session_id)
            async with self._kernel_execution_lock(session_id):
                await self._get_or_create_kernel(
                    session_id,
                    working_dir,
                    user_identity=session.user_identity,
                )
        finally:
            await resource_operation.__aexit__(None, None, None)

    async def get_compiler_flags_for_session(self, session_id: str) -> int:
        """Read an idle kernel's compiler state without running submitted code."""
        async with self.session_resource_operation(session_id):
            async with self._kernel_execution_lock(session_id):
                running_job_id = self._get_running_job_for_session(session_id)
                if running_job_id:
                    raise ValueError(f"Session busy — job {running_job_id} is still running")
                kernel = self._kernels.get(session_id)
                if kernel is None or not await self._kernel_process_is_alive(kernel[0]):
                    return 0
                _, kc = kernel
                # Import statements ignore user-global __import__; discard the temporary alias during evaluation.
                probe_name = f"__agora_compiler_flags_{uuid.uuid4().hex}"
                expression = f"{probe_name}.get_ipython().user_ns.pop({probe_name!r}).get_ipython().compile.flags"
                msg_id = kc.execute(
                    f"import IPython as {probe_name}",
                    silent=True,
                    store_history=False,
                    allow_stdin=False,
                    user_expressions={"compiler_flags": expression},
                )
                try:
                    async with asyncio.timeout(_EXECUTE_REPLY_TIMEOUT_S):
                        while True:
                            message = await kc.get_iopub_msg(timeout=_EXECUTE_REPLY_TIMEOUT_S)
                            if (
                                message.get("parent_header", {}).get("msg_id") == msg_id
                                and message.get("msg_type") == "status"
                                and message.get("content", {}).get("execution_state") == "idle"
                            ):
                                break
                        reply = await _get_execute_reply(kc, msg_id)
                except (queue.Empty, TimeoutError) as exc:
                    raise ValueError("Unable to read the execution kernel's compiler state.") from exc
                if reply is None or _execute_reply_failure(reply) is not None:
                    raise ValueError("Unable to read the execution kernel's compiler state.")
                expression = reply.get("user_expressions", {}).get("compiler_flags", {})
                text = expression.get("data", {}).get("text/plain", "")
                if (
                    expression.get("status") != "ok"
                    or not isinstance(text, str)
                    or len(text) > 10
                    or not text.isdecimal()
                ):
                    raise ValueError("Invalid execution kernel compiler state.")
                flags = int(text)
                if flags > 0x7FFFFFFF:
                    raise ValueError("Invalid execution kernel compiler state.")
                return flags

    async def execute_code_for_session(
        self, session_id: str, code: str, timeout: float, working_dir: Optional[str] = None
    ) -> Tuple[str, str, bool, list[dict], list[dict]]:
        """
        Execute code in the session's Jupyter kernel.

        Concurrent calls for the same ``session_id`` are serialized by a
        per-session asyncio.Lock so they cannot race on the shared
        Jupyter ``KernelClient`` iopub stream.

        Args:
            session_id: Session identifier
            code: Python code to execute
            timeout: Execution timeout in seconds
            working_dir: Optional working directory for kernel

        Returns:
            Tuple of ``(stdout, stderr, success, displays, artifacts)``.
            ``displays`` contains rich-output payloads emitted by the kernel,
            with MIME type, data, and metadata fields. ``artifacts`` contains
            metadata for each new or modified file under the session output
            directory, including its name, size, MIME type, modification time,
            and download token.
        """
        resource_operation = self.session_resource_operation(session_id)
        try:
            await resource_operation.__aenter__()
        except ValueError:
            return (
                "",
                (
                    f"Session {session_id} is no longer available (expired or cleaned up). "
                    "Please create a new session and retry."
                ),
                False,
                [],
                [],
            )
        try:
            return await self._execute_code_for_admitted_session(session_id, code, timeout, working_dir)
        finally:
            await resource_operation.__aexit__(None, None, None)

    async def _execute_code_for_admitted_session(
        self, session_id: str, code: str, timeout: float, working_dir: Optional[str]
    ) -> Tuple[str, str, bool, list[dict], list[dict]]:
        """Execute after admitting a session resource lease."""
        # Look up session to get the user identity, ensuring session
        # access goes through the manager (cleanup, expiry check, touch).
        try:
            session = self.get_session(session_id)
            user_identity = session.user_identity
        except ValueError:
            return (
                "",
                (
                    f"Session {session_id} is no longer available (expired or cleaned up). "
                    "Please create a new session and retry."
                ),
                False,
                [],
                [],
            )

        running_job_id = self._get_running_job_for_session(session_id)
        if running_job_id:
            return "", f"Session busy — job {running_job_id} is still running", False, [], []

        async with self._kernel_execution_lock(session_id):
            running_job_id = self._get_running_job_for_session(session_id)
            if running_job_id:
                return "", f"Session busy — job {running_job_id} is still running", False, [], []
            return await self._execute_code_locked(
                session_id=session_id,
                code=code,
                timeout=timeout,
                working_dir=working_dir,
                user_identity=user_identity,
            )

    async def _execute_code_locked(
        self,
        *,
        session_id: str,
        code: str,
        timeout: float,
        working_dir: Optional[str],
        user_identity: Optional[str],
        expected_kernel_generation: Optional[int] = None,
    ) -> Tuple[str, str, bool, list[dict], list[dict]]:
        """Inner kernel-execution body; runs under :meth:`_get_kernel_execute_lock`."""
        if expected_kernel_generation is None:
            km, kc = await self._get_or_create_kernel(session_id, working_dir, user_identity=user_identity)
            kernel_generation = self.get_kernel_generation(session_id)
        else:
            with self._session_lifecycle_lock:
                if (
                    self.get_kernel_generation(session_id) != expected_kernel_generation
                    or session_id not in self._kernels
                    or session_id in self._closing_session_ids
                    or self._kernel_session_generations.get(session_id) != self._session_generations.get(session_id)
                ):
                    return "", "Original background-job kernel is no longer available.", False, [], []
                km, kc = self._kernels[session_id]
                kernel_generation = expected_kernel_generation
        code = self._prepare_outputs_preamble(session_id) + code

        # Snapshot the outputs dir before executing so we can diff against
        # the post-execute state and surface only files this execute created
        # or modified.
        outputs_before = self._snapshot_outputs_dir(session_id)

        # Execute code
        msg_id = kc.execute(code, store_history=False)

        stdout_parts = []
        stderr_parts = []
        displays: list[dict] = []
        displays_bytes = 0
        success = True
        iopub_error_received = False

        def _maybe_capture_display(content_data: dict, content_meta: dict) -> None:
            """Append a renderable display payload to ``displays`` if room remains."""
            nonlocal displays_bytes
            entry = _extract_display(content_data, content_meta)
            if entry is None:
                return
            size = len(entry["data"]) if isinstance(entry["data"], (str, bytes)) else 0
            if displays_bytes + size > _MAX_DISPLAY_BYTES_PER_EXECUTE:
                LOGGER.warning(
                    "Dropping kernel display payload (%s, %d bytes): per-execute cap %d bytes reached",
                    entry["mime_type"],
                    size,
                    _MAX_DISPLAY_BYTES_PER_EXECUTE,
                )
                return
            displays_bytes += size
            displays.append(entry)

        start_time = time.monotonic()
        keepalive_interval_seconds = self.execution_session_keepalive_seconds
        last_keepalive = start_time - keepalive_interval_seconds
        last_liveness_check = start_time

        # Collect output messages
        while True:
            now = time.monotonic()
            if now - last_keepalive >= keepalive_interval_seconds:
                if not self._touch_session_if_present(session_id):
                    return (
                        "",
                        (
                            f"Session {session_id} was cleaned up while execution was in progress. "
                            "Please create a new session and retry."
                        ),
                        False,
                        [],
                        [],
                    )
                last_keepalive = now

            if time.monotonic() - start_time > timeout:
                await self._discard_timed_out_kernel(session_id, km, kernel_generation)
                return "", f"Execution timeout after {timeout}s", False, [], []

            try:
                msg = await kc.get_iopub_msg(timeout=1.0)
            except queue.Empty:
                if time.monotonic() - last_liveness_check >= _KERNEL_LIVENESS_CHECK_INTERVAL_S:
                    last_liveness_check = time.monotonic()
                    if not await self._kernel_process_is_alive(km):
                        return await self._fail_execution_on_dead_kernel(
                            session_id=session_id,
                            km=km,
                            kernel_generation=kernel_generation,
                            stdout_parts=stdout_parts,
                            stderr_parts=stderr_parts,
                            displays=displays,
                            outputs_before=outputs_before,
                        )
                continue

            msg_type = msg["msg_type"]
            content = msg.get("content", {})
            parent_id = msg.get("parent_header", {}).get("msg_id")

            # Only process messages from our execution
            if parent_id != msg_id:
                continue

            # Handle different message types
            if msg_type == "stream":
                stream_name = content.get("name", "stdout")
                text = content.get("text", "")
                if stream_name == "stdout":
                    stdout_parts.append(text)
                elif stream_name == "stderr":
                    stderr_parts.append(text)

            elif msg_type == "error":
                # Execution error
                traceback = "\n".join(content.get("traceback", []))
                stderr_parts.append(_strip_ansi(traceback))
                success = False
                iopub_error_received = True

            elif msg_type == "execute_result":
                # Result of expression: capture the text/plain repr to stdout
                # AND any renderable rich-output (image/png, svg, html) as a
                # display payload.
                data = content.get("data", {})
                text_result = data.get("text/plain", "")
                if text_result:
                    stdout_parts.append(text_result)
                _maybe_capture_display(data, content.get("metadata", {}))

            elif msg_type in ("display_data", "update_display_data"):
                # Rich output from explicit display(...) calls or implicit
                # matplotlib emit.  The text/plain rep (e.g. "<Figure size
                # 800x600 with 1 Axes>") goes to stdout so the agent has
                # context that a figure was produced; the image / svg / html
                # rep goes to the displays list for the activity UI.
                data = content.get("data", {})
                text_result = data.get("text/plain", "")
                if text_result:
                    stdout_parts.append(text_result)
                _maybe_capture_display(data, content.get("metadata", {}))

            elif msg_type == "status":
                # Execution state changed
                state = content.get("execution_state")
                if state == "idle":
                    # Execution complete — drain any remaining iopub
                    # messages that may still be in-flight (e.g. a
                    # stdout stream message produced by print() that
                    # arrived after the idle status).
                    while True:
                        try:
                            trailing_msg = await asyncio.wait_for(kc.get_iopub_msg(timeout=0.2), timeout=0.5)
                        except (queue.Empty, asyncio.TimeoutError, Exception):
                            break
                        r_type = trailing_msg["msg_type"]
                        r_content = trailing_msg.get("content", {})
                        r_parent = trailing_msg.get("parent_header", {}).get("msg_id")
                        if r_parent != msg_id:
                            continue
                        if r_type == "stream":
                            txt = r_content.get("text", "")
                            if r_content.get("name") == "stdout":
                                stdout_parts.append(txt)
                            elif r_content.get("name") == "stderr":
                                stderr_parts.append(txt)
                        elif r_type == "execute_result":
                            data = r_content.get("data", {})
                            t = data.get("text/plain", "")
                            if t:
                                stdout_parts.append(t)
                            _maybe_capture_display(data, r_content.get("metadata", {}))
                        elif r_type in ("display_data", "update_display_data"):
                            data = r_content.get("data", {})
                            t = data.get("text/plain", "")
                            if t:
                                stdout_parts.append(t)
                            _maybe_capture_display(data, r_content.get("metadata", {}))
                        elif r_type == "error":
                            traceback = "\n".join(r_content.get("traceback", []))
                            stderr_parts.append(_strip_ansi(traceback))
                            success = False
                            iopub_error_received = True
                    reply_failure = _execute_reply_failure(await _get_execute_reply(kc, msg_id))
                    if reply_failure is not None:
                        success = False
                        if not iopub_error_received:
                            _append_stderr_message(stderr_parts, reply_failure)
                    break

        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)

        self._kernel_last_used[session_id] = time.time()

        # Diff outputs dir post-execute and register any new/modified files
        # as artifacts.  Failures here must not fail the execute itself —
        # the kernel already ran successfully; artifact surfacing is best-
        # effort observability.
        try:
            outputs_after = self._snapshot_outputs_dir(session_id)
            artifacts = self._register_artifacts_from_diff(session_id, outputs_before, outputs_after)
        except Exception:
            LOGGER.warning("Artifact discovery failed for session %s", session_id, exc_info=True)
            artifacts = []

        return stdout, stderr, success, displays, artifacts

    async def _fail_execution_on_dead_kernel(
        self,
        *,
        session_id: str,
        km: AsyncKernelManager,
        kernel_generation: Optional[int],
        stdout_parts: list[str],
        stderr_parts: list[str],
        displays: list[dict],
        outputs_before: dict[str, Tuple[int, float]],
    ) -> Tuple[str, str, bool, list[dict], list[dict]]:
        """Build a foreground failure result for a dead kernel and evict it.

        Runs while the caller holds the session's execution lock, which the
        eviction therefore must not wait for.
        """
        message = _kernel_death_message(session_id, km)
        LOGGER.error(message)
        try:
            outputs_after = self._snapshot_outputs_dir(session_id)
            artifacts = self._register_artifacts_from_diff(session_id, outputs_before, outputs_after)
        except Exception:
            LOGGER.warning("Artifact discovery failed for session %s", session_id, exc_info=True)
            artifacts = []
        await self._evict_dead_kernel(session_id, kernel_generation)
        stderr = "".join(stderr_parts)
        if stderr and not stderr.endswith("\n"):
            stderr += "\n"
        return "".join(stdout_parts), stderr + message, False, displays, artifacts

    async def _shutdown_kernel(
        self,
        session_id: str,
        *,
        cleanup_artifacts: bool = True,
        expected_session_generation: int | None = None,
        expected_kernel_generation: int | None = None,
    ):
        """Shut down the session's current kernel and drop its registry state.

        The kernel is *claimed* synchronously: the registry entry and every
        piece of per-kernel state are removed before the first ``await``, and
        the popped ``(manager, client)`` pair is what this call is responsible
        for. Two consequences matter:

        - A concurrent :meth:`_get_or_create_kernel` cannot hand out a kernel
          that is already being torn down, because the entry is gone before
          this coroutine suspends.
        - A second teardown for the same session finds nothing to claim and
          returns immediately, so it can neither double-cancel the job nor
          evict whatever kernel occupies that session id by the time it runs.

        Idempotent: calling it for a session with no kernel is a no-op.
        """
        with self._session_lifecycle_lock:
            current_kernel_generation = self._kernel_generations.get(session_id)
            if expected_kernel_generation is not None and current_kernel_generation != expected_kernel_generation:
                LOGGER.debug("Skipping stale kernel teardown for session %s", session_id)
                return
            entry = self._kernels.pop(session_id, None)
            if entry is None:
                LOGGER.debug("No kernel to shut down for session %s", session_id)
                return

            km, kc = entry
            claimed_session_generation = self._kernel_session_generations.get(session_id)
            # Drop the rest of the per-kernel state in the same synchronous step.
            # Deferring any of it past an await would risk clobbering the state of
            # a *replacement* kernel started for this session in the meantime.
            self._kernel_last_used.pop(session_id, None)
            self._kernel_session_generations.pop(session_id, None)
            self._discard_kernel_generation(session_id)
        artifacts_dir_to_remove: Path | None = None
        if cleanup_artifacts:
            with self._session_lifecycle_lock:
                current_session_generation = self._session_generations.get(session_id)
                cleanup_session_generation = (
                    expected_session_generation
                    if expected_session_generation is not None
                    else claimed_session_generation
                )
                if current_session_generation is None or (
                    cleanup_session_generation is not None and current_session_generation == cleanup_session_generation
                ):
                    self._session_artifacts.pop(session_id, None)
                    outputs_dir = self._get_outputs_dir(session_id)
                    if outputs_dir.exists():
                        claimed_dir = outputs_dir.with_name(f".{outputs_dir.name}.cleanup-{uuid.uuid4().hex}")
                        try:
                            outputs_dir.rename(claimed_dir)
                        except OSError:
                            LOGGER.warning("Failed to claim outputs dir for session %s", session_id, exc_info=True)
                        else:
                            artifacts_dir_to_remove = claimed_dir
        if artifacts_dir_to_remove is not None:
            try:
                shutil.rmtree(artifacts_dir_to_remove, ignore_errors=True)
            except OSError:
                LOGGER.warning("Failed to remove outputs dir for session %s", session_id, exc_info=True)

        running_job_id = self._get_running_job_for_session(session_id)
        if running_job_id:
            job = self._background_jobs.get(running_job_id)
            if job:
                # Record the terminal state before cancelling so waiters woken by the
                # cancellation never observe a cancelled job still marked "running".
                job.success = False
                job.error = f"Kernel for session {session_id} was shut down while job {running_job_id} was running"
                job.status = "failed"
                self._mark_job_finished(job)
                if job.task and not job.task.done():
                    job.task.cancel()
                    try:
                        await job.task
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        LOGGER.debug("Background job task cleanup failed during kernel shutdown", exc_info=True)

        LOGGER.info(f"Shutting down kernel for session {session_id}")
        try:
            kc.stop_channels()
            await km.shutdown_kernel(now=True)
            await km.cleanup_resources()
        except Exception as e:
            LOGGER.error(f"Error shutting down kernel for {session_id}: {e}")
        finally:
            cleanup_isolated_kernel(self._kernel_ipc_dirs.pop(km, None))

    def _schedule_kernel_shutdown(
        self,
        session_id: str,
        *,
        caller: str = "close_session()",
        cleanup_artifacts: bool = True,
        wait_for_executions: bool = False,
        expected_session_generation: int | None = None,
    ) -> "Optional[asyncio.Task[None]]":
        """Start teardown for a session's kernel, or join one already running.

        Returns the task so callers can await it, or ``None`` when there is no
        running event loop (see :meth:`close_session`) or nothing to tear down.
        The task is kept in :attr:`_kernel_shutdown_tasks` for its lifetime so
        it cannot be garbage-collected mid-flight, and its failures are logged
        rather than surfacing as an unretrieved task exception.

        Args:
            session_id: Session whose kernel should be torn down.
            caller: Operation name used in the no-running-loop warning. Only
                this method can tell the two ``None`` results apart -- nothing
                to tear down (benign) versus no loop to tear it down on (a
                leak) -- so it owns the warning rather than each caller
                re-deriving it.
        """
        existing = self._kernel_shutdown_tasks.get(session_id)
        if existing is not None and not existing.done():
            return existing

        kernel_starts = tuple(
            task
            for task, generation in self._kernel_start_tasks.get(session_id, {}).items()
            if expected_session_generation is None or generation == expected_session_generation
        )
        if session_id not in self._kernels and not kernel_starts:
            return None

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            LOGGER.warning(
                "%s could not tear down the kernel for session %s: no running event loop. "
                "The kernel process is still running and the session entry is about to be "
                "dropped, so nothing will reclaim it automatically. It does stay registered "
                "under that session id, so aclose_session(%r) from async code still tears it "
                "down. Better, drive SessionManager from async code throughout: "
                "aclose_session() waits for teardown, and close_session() returns the task to await.",
                caller,
                session_id,
                session_id,
            )
            return None

        kernel_session_generation = self._kernel_session_generations.get(session_id)
        expected_kernel_generation = self._kernel_generations.get(session_id)

        async def shutdown_and_finalize() -> None:
            async def drain_executions_and_shutdown() -> None:
                if kernel_starts:
                    await asyncio.gather(
                        *(asyncio.shield(start) for start in kernel_starts),
                        return_exceptions=True,
                    )
                if wait_for_executions:
                    execute_drained = self._kernel_execute_drained.get(session_id)
                    if execute_drained is not None:
                        await execute_drained.wait()
                await self._shutdown_kernel(
                    session_id,
                    cleanup_artifacts=cleanup_artifacts,
                    expected_session_generation=kernel_session_generation,
                    expected_kernel_generation=expected_kernel_generation,
                )

            teardown = asyncio.create_task(drain_executions_and_shutdown())
            cancelled: asyncio.CancelledError | None = None
            try:
                while True:
                    try:
                        await asyncio.shield(teardown)
                        break
                    except asyncio.CancelledError as exc:
                        cancelled = cancelled or exc
                        if teardown.done():
                            break
            finally:
                self._finalize_closed_session(session_id)
            if cancelled is not None:
                raise cancelled

        task = loop.create_task(shutdown_and_finalize())
        self._kernel_shutdown_tasks[session_id] = task
        task.add_done_callback(partial(self._on_kernel_shutdown_done, session_id))
        return task

    def _on_kernel_shutdown_done(self, session_id: str, task: "asyncio.Task[None]") -> None:
        """Release the task reference and surface any failure."""
        if self._kernel_shutdown_tasks.get(session_id) is task:
            del self._kernel_shutdown_tasks[session_id]
        if task.cancelled():
            LOGGER.warning("Kernel shutdown for session %s was cancelled", session_id)
            return
        exc = task.exception()
        if exc is not None:
            LOGGER.error("Kernel shutdown for session %s failed: %s", session_id, exc, exc_info=exc)

    async def await_kernel_shutdown(self, session_id: str) -> None:
        """Wait for any in-flight teardown of this session's kernel to finish.

        No-op when none is running. Shielded, so a cancelled caller does not
        cancel the teardown itself; failures are already reported by the
        done-callback, so awaiting is purely for sequencing.
        """
        task = self._kernel_shutdown_tasks.get(session_id)
        if task is None or task.done():
            return
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.debug("Awaited kernel shutdown for session %s failed", session_id, exc_info=True)

    async def cleanup_idle_kernels(self, max_idle_time: float = 3600.0):
        """Cleanup kernels that have been idle for too long."""
        now = time.time()
        with self._session_lifecycle_lock:
            idle_sessions = [
                (
                    sid,
                    self._kernel_session_generations.get(sid),
                    self._kernel_generations.get(sid),
                )
                for sid, last_used in self._kernel_last_used.items()
                if now - last_used > max_idle_time
            ]

        for session_id, session_generation, kernel_generation in idle_sessions:
            LOGGER.info(f"Cleaning up idle kernel for session {session_id}")
            joined_shutdown: "Optional[asyncio.Task[None]]" = None
            async with self._kernel_execution_lock(session_id):
                with self._session_lifecycle_lock:
                    last_used = self._kernel_last_used.get(session_id)
                    if (
                        last_used is None
                        or time.time() - last_used <= max_idle_time
                        or self._kernel_session_generations.get(session_id) != session_generation
                        or self._kernel_generations.get(session_id) != kernel_generation
                    ):
                        continue
                    existing_shutdown = self._kernel_shutdown_tasks.get(session_id)
                    joined_existing = existing_shutdown is not None and not existing_shutdown.done()
                    shutdown_task = self._schedule_kernel_shutdown(
                        session_id,
                        caller="cleanup_idle_kernels()",
                    )
                if shutdown_task is None:
                    continue
                if joined_existing:
                    # A teardown started elsewhere may be waiting for executions to
                    # drain, and this sweep's own execute-lock lease keeps that drain
                    # from completing. Join it only after releasing the lease.
                    joined_shutdown = shutdown_task
                else:
                    _ = await asyncio.shield(shutdown_task)
            if joined_shutdown is not None:
                _ = await asyncio.shield(joined_shutdown)

    # ========================================================================
    # Session Listing and Cleanup
    # ========================================================================

    def list_sessions(self) -> list[dict[str, Any]]:
        """
        List all active sessions with metadata.

        Returns:
            List of session info dicts
        """
        self._maybe_cleanup()

        sessions = self.storage.list_all()

        result = []
        for session in sessions.values():
            result.append(session.get_info())

        return result

    def _maybe_cleanup(self):
        """Run cleanup if interval has elapsed."""
        now = datetime.now()
        if now - self._last_cleanup > self.config.cleanup_interval:
            self._cleanup_expired()
            self._last_cleanup = now

    def _cleanup_expired(self):
        """Remove expired sessions and their kernels."""
        now = datetime.now()
        with self._session_lifecycle_lock:
            sessions = self.storage.list_all()
            expired = []
            for session_id, session in sessions.items():
                if now - session.last_accessed <= self.config.timeout:
                    continue
                generation = self._session_generations.get(session_id)
                if generation is None:
                    self._session_generation_seq += 1
                    generation = self._session_generation_seq
                    self._session_generations[session_id] = generation
                expired.append((session_id, generation))

        for session_id, generation in expired:
            self._close_session_sync(
                session_id,
                caller="Expired-session cleanup",
                expected_generation=generation,
            )

    def _enforce_max_sessions(self):
        """
        Reject new session creation if the limit has been reached.

        Raises:
            MaxSessionsReachedError: If the number of active sessions is at or above
                the configured maximum.  The caller should surface this as
                a user-visible error so the client can close an existing
                session and retry.
        """
        if self.storage.count() >= self.config.max_sessions:
            raise MaxSessionsReachedError(
                f"Maximum number of sessions ({self.config.max_sessions}) reached. "
                f"Please close an existing session before creating a new one."
            )
