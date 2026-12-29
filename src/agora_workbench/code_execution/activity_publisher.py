"""Fire-and-forget HTTP publisher that ships activity events to the UI service.

Behaviour:

- If ``ACTIVITY_UI_URL`` is unset, every ``publish()`` is a silent no-op.
- Otherwise events are buffered in an in-memory queue and drained by a
  background task that POSTs them to ``{ACTIVITY_UI_URL}/events``.
- HTTP failures are logged at DEBUG level and dropped — observability must
  never affect the hot path of code execution.
- The queue is bounded; overflow drops the *oldest* events (a backed-up UI
  shouldn't be allowed to OOM the server).

Wire it into ``CodeExecutionServer``:

.. code-block:: python

    self.activity_publisher = ActivityPublisher(server_name=config.name)
    # in your async startup:
    await self.activity_publisher.start()
    # later, when something happens:
    self.activity_publisher.publish_nowait({"type": "code_executed", ...})
    # on shutdown:
    await self.activity_publisher.stop()
"""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import time
from typing import Any, Callable, Optional, TYPE_CHECKING

import httpx
from fastmcp.server.dependencies import get_http_request

from agora_workbench.code_execution.sessions.context import AUTHENTICATED_USER_SCOPE_KEY, get_current_user_identity

if TYPE_CHECKING:
    from agora_workbench.code_execution.sessions import Session

LOGGER = logging.getLogger(__name__)

DEFAULT_QUEUE_SIZE = 500
DEFAULT_TIMEOUT_SECONDS = 2.0


class ActivityPublisher:
    """Posts activity events to the UI sidecar; silently no-ops if not configured."""

    def __init__(
        self,
        server_name: str,
        ui_url: Optional[str] = None,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        session_owner: Optional[Callable[[str], Optional[str]]] = None,
        job_owner: Optional[Callable[[str, str], Optional[str]]] = None,
    ) -> None:
        self.server_name = server_name
        self.ui_url = (ui_url if ui_url is not None else os.getenv("ACTIVITY_UI_URL", "")).rstrip("/")
        # Entra audience for token acquisition (activity UI app registration).
        # When set, the publisher acquires a managed-identity token for this scope.
        self._audience = os.getenv("ACTIVITY_UI_AUDIENCE", "")
        self._credential: Any = None
        self._queue: collections.deque[dict[str, Any]] = collections.deque(maxlen=queue_size)
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._client: Optional[httpx.AsyncClient] = None
        self._timeout = timeout_seconds
        self._stopped = False
        self._session_owner = session_owner
        self._job_owner = job_owner

    @property
    def enabled(self) -> bool:
        return bool(self.ui_url)

    async def start(self) -> None:
        if not self.enabled:
            LOGGER.debug("ActivityPublisher disabled (ACTIVITY_UI_URL not set)")
            return
        if self._task is not None:
            return
        self._client = httpx.AsyncClient(timeout=self._timeout)
        # Initialize managed identity credential if audience is configured.
        if self._audience:
            try:
                from azure.identity.aio import DefaultAzureCredential

                self._credential = DefaultAzureCredential()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("ActivityPublisher: failed to init credential, publishing without auth: %s", exc)
        self._task = asyncio.create_task(self._drain_loop(), name="activity-publisher-drain")
        LOGGER.info("ActivityPublisher → %s", self.ui_url)

    async def stop(self) -> None:
        self._stopped = True
        self._wake.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=self._timeout + 0.5)
            except asyncio.TimeoutError:
                self._task.cancel()
        if self._client is not None:
            await self._client.aclose()
        if self._credential is not None:
            await self._credential.close()

    def publish_nowait(self, event: dict[str, Any]) -> None:
        """Enqueue an event for delivery. Always safe; never raises."""
        if not self.enabled:
            return
        user_identity = get_current_user_identity()
        # Discovery can precede an execution session and belongs to the caller.
        request_scoped = event.get("type") in {"tool_search", "data_searched", "skill_loaded", "workflow_planned"}
        # Early execution failures also belong to the caller, before a session exists.
        if request_scoped or not event.get("session_id"):
            try:
                user_identity = get_http_request().scope.get(AUTHENTICATED_USER_SCOPE_KEY, user_identity)
            except RuntimeError:
                # Local calls may have neither HTTP request metadata nor a session.
                pass
        if not request_scoped and event.get("session_id"):
            try:
                if self._job_owner is not None and event.get("type") == "job_finished" and event.get("job_id"):
                    # Retained job ownership survives session teardown and ID reuse.
                    user_identity = self._job_owner(event["session_id"], event["job_id"])
                elif self._session_owner is not None:
                    user_identity = self._session_owner(event["session_id"])
            except Exception:  # noqa: BLE001 - observability must not affect execution
                user_identity = None
                LOGGER.debug("ActivityPublisher could not resolve event owner", exc_info=True)
        self._enqueue_owned(event, user_identity)

    def bind_session(self, session: "Session") -> Callable[[dict[str, Any]], None]:
        """Capture ownership for delayed activity from an already-authorized session."""
        session_id, user_identity = session.session_id, session.user_identity

        def publish(event: dict[str, Any]) -> None:
            self._enqueue_owned({**event, "session_id": session_id}, user_identity)

        return publish

    def _enqueue_owned(self, event: dict[str, Any], user_identity: Optional[str]) -> None:
        if not self.enabled:
            return
        event = dict(event)
        # Capture ownership in the producing task, not the shared drain task.
        event["user_identity"] = user_identity
        event.setdefault("server", self.server_name)
        event.setdefault("timestamp", time.time())
        # deque with maxlen drops the oldest automatically — that's what we want.
        self._queue.append(event)
        self._wake.set()

    async def _drain_loop(self) -> None:
        assert self._client is not None
        url = f"{self.ui_url}/events"
        while not self._stopped:
            if not self._queue:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                self._wake.clear()
                continue

            # Acquire auth header if credential is available.
            headers: dict[str, str] = {}
            if self._credential and self._audience:
                try:
                    token = await self._credential.get_token(f"{self._audience}/.default")
                    headers["Authorization"] = f"Bearer {token.token}"
                except Exception as exc:  # noqa: BLE001
                    LOGGER.debug("ActivityPublisher token acquisition failed: %s", exc)

            event = self._queue.popleft()
            try:
                await self._client.post(url, json=event, headers=headers)
            except Exception as exc:  # noqa: BLE001 - intentional broad: observability is best-effort
                LOGGER.debug("ActivityPublisher POST failed: %s", exc)
