"""Owner capture at the activity publisher's queue boundary."""

import asyncio
import json
import queue
import time
from contextlib import asynccontextmanager
from contextvars import Context as TaskContext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp import Context
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.context import RequestContext
from mcp.types import RequestParams
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agora_workbench.code_execution import CodeExecutionServer, ServerConfig, ToolDefinition, ToolRegistry
from agora_workbench.code_execution.activity_publisher import ActivityPublisher
from agora_workbench.code_execution.auth import create_noop_auth_config
from agora_workbench.code_execution.catalog_tools import CatalogToolsContext, register_catalog_tools
from agora_workbench.code_execution.data_access.catalog import CatalogConfig
from agora_workbench.code_execution.sessions.context import (
    AUTHENTICATED_USER_SCOPE_KEY,
    get_current_user_identity,
    set_current_user_identity,
)
from agora_workbench.code_execution.skills import Skill
from agora_workbench.code_execution.tool_registry import StateTransition

pytestmark = pytest.mark.unit


def _register_trace_kernel(manager, session_id, trace):
    client = MagicMock()
    client.execute.return_value = "trace-msg"
    client.get_iopub_msg = AsyncMock(
        side_effect=[
            {
                "msg_type": "stream",
                "parent_header": {"msg_id": "trace-msg"},
                "content": {"name": "stdout", "text": json.dumps(trace)},
            },
            {"msg_type": "status", "parent_header": {"msg_id": "trace-msg"}, "content": {"execution_state": "idle"}},
            queue.Empty(),
        ]
    )
    client.get_shell_msg = AsyncMock(
        return_value={
            "msg_type": "execute_reply",
            "parent_header": {"msg_id": "trace-msg"},
            "content": {"status": "ok"},
        }
    )
    kernel = MagicMock(shutdown_kernel=AsyncMock(), cleanup_resources=AsyncMock())
    manager._kernels[session_id] = (kernel, client)
    manager._kernel_last_used[session_id] = time.time()
    manager._assign_kernel_generation(session_id)
    manager._kernel_session_generations[session_id] = manager._session_generations[session_id]
    return client


@pytest.fixture(autouse=True)
def identity_context():
    previous = get_current_user_identity()
    set_current_user_identity(None)
    yield
    set_current_user_identity(previous)


@pytest.mark.parametrize("event_type", ["job_finished", "code_executed", "code_failed", "batch_cancelled"])
@pytest.mark.parametrize("request_owner", [None, "request-owner@tenant"])
def test_server_captures_session_owner_independently_of_request_context(monkeypatch, event_type, request_owner):
    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    monkeypatch.setattr(
        "agora_workbench.code_execution.activity_publisher.get_http_request",
        lambda: Request({"type": "http", AUTHENTICATED_USER_SCOPE_KEY: request_owner}),
    )
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    server.session_manager = MagicMock()
    session = MagicMock(user_identity="alice@tenant")
    server.session_manager.get_session.return_value = session
    event = {"type": event_type, "session_id": "alice-session", "user_identity": "bob@tenant"}

    server.activity_publisher.publish_nowait(event)
    session.user_identity = "changed@tenant"

    assert server.activity_publisher._queue[0]["user_identity"] == "alice@tenant"
    assert event["user_identity"] == "bob@tenant"


async def test_concurrent_producers_capture_their_own_request_identity():
    publisher = ActivityPublisher(server_name="test", ui_url="http://activity-ui")

    async def publish_as(owner):
        set_current_user_identity(owner)
        await asyncio.sleep(0)
        publisher.publish_nowait({"type": "tool_search", "query": owner})

    await asyncio.gather(publish_as("alice@tenant"), publish_as("bob@tenant"))
    set_current_user_identity("drain-task@tenant")

    assert {event["query"]: event["user_identity"] for event in publisher._queue} == {
        "alice@tenant": "alice@tenant",
        "bob@tenant": "bob@tenant",
    }


@pytest.mark.parametrize("event_type", ["tool_search", "data_searched", "skill_loaded", "workflow_planned"])
def test_discovery_before_session_creation_keeps_the_request_owner(event_type):
    set_current_user_identity("alice@tenant")
    publisher = ActivityPublisher(
        server_name="test", ui_url="http://activity-ui", session_owner=MagicMock(side_effect=KeyError("not created"))
    )

    publisher.publish_nowait({"type": event_type, "session_id": "transport-session", "user_identity": "bob@tenant"})

    assert publisher._queue[0]["user_identity"] == "alice@tenant"


@pytest.mark.parametrize("inherited_identity", [None, "stale-context@tenant"])
@pytest.mark.parametrize("existing_session", [False, True])
@pytest.mark.parametrize(
    ("tool_name", "arguments", "event_type"),
    [
        ("search_test_tools", {"query": "prepare"}, "tool_search"),
        ("search_data", {"query": "dataset"}, "data_searched"),
        ("load_test_skill", {"skill_name": "guide"}, "skill_loaded"),
        ("plan_test_workflow", {}, "workflow_planned"),
    ],
)
async def test_discovery_tasks_capture_validated_http_identity(
    monkeypatch, inherited_identity, existing_session, tool_name, arguments, event_type
):
    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    registry = ToolRegistry()
    registry.register_tool(
        ToolDefinition(
            name="prepare",
            description="Prepare data",
            module="test.tools",
            state_transition=StateTransition(produces=frozenset({"ready"})),
        )
    )
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
        tool_registry=registry,
        skills=[Skill(name="guide", content="Prepare the data.")],
    )
    monkeypatch.setattr(server, "validate_token", AsyncMock(side_effect=lambda token, **kwargs: {"sub": token}))
    monkeypatch.setattr(server, "_extract_user_identity", lambda claims: claims["sub"])
    server.session_manager = MagicMock()
    if existing_session:
        server.session_manager.get_session.return_value = SimpleNamespace(user_identity="session-owner@tenant")
    else:
        server.session_manager.get_session.side_effect = KeyError("No execution session yet")
    register_catalog_tools(
        server.mcp,
        CatalogToolsContext(
            db=MagicMock(search=MagicMock(return_value=[])), embedding_provider=None, config=CatalogConfig()
        ),
        activity_publisher=server.activity_publisher,
    )

    async def dispatch(request):
        async def run_tool():
            assert get_current_user_identity() == inherited_identity
            # The SDK carries the HTTP request in MCP metadata, independently
            # of the HTTP handler's task-local ContextVars.
            token = request_ctx.set(
                RequestContext(
                    request_id=1,
                    meta=None,
                    session=MagicMock(_fastmcp_state_prefix=None),
                    lifespan_context={},
                    request=request,
                )
            )
            try:
                async with Context(server.mcp):
                    tool = await server.mcp.get_tool(tool_name)
                    await tool.run(arguments)
            finally:
                request_ctx.reset(token)

        task_context = TaskContext()
        task_context.run(set_current_user_identity, inherited_identity)
        await asyncio.create_task(run_tool(), context=task_context)
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/mcp", dispatch, methods=["POST"])])
    for middleware, options in server._create_middleware():
        app.add_middleware(middleware, **options)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        responses = await asyncio.gather(
            *(
                client.post("/mcp", headers={"Authorization": f"Bearer {owner}", "mcp-session-id": "transport-session"})
                for owner in ("alice@tenant", "bob@tenant")
            )
        )

    assert all(response.status_code == 200 for response in responses)
    events = list(server.activity_publisher._queue)
    assert len(events) == 2
    assert {event["type"] for event in events} == {event_type}
    assert {event["user_identity"] for event in events} == {"alice@tenant", "bob@tenant"}
    assert all(event["session_id"] == "transport-session" for event in events)
    server.session_manager.get_session.assert_not_called()


@pytest.mark.parametrize("context_identity", [None, "stale-context@tenant"])
async def test_pre_session_execution_failure_uses_validated_request_owner(monkeypatch, context_identity):
    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    create_session = AsyncMock()
    monkeypatch.setattr(server, "_get_or_create_session", create_session)
    set_current_user_identity(context_identity)
    request = Request(
        {
            "type": "http",
            "headers": [(b"mcp-session-id", b"transport-session")],
            AUTHENTICATED_USER_SCOPE_KEY: "request-owner@tenant",
        }
    )
    token = request_ctx.set(
        RequestContext(
            request_id=1,
            meta=None,
            session=MagicMock(_fastmcp_state_prefix=None),
            lifespan_context={},
            request=request,
        )
    )
    try:
        async with Context(server.mcp):
            tool = await server.mcp.get_tool("execute_test_code")
            result = await tool.run({"code": "print('hello')", "timeout": 0})
    finally:
        request_ctx.reset(token)

    payload = json.loads(result.content[0].text)
    assert payload["success"] is False
    assert "Timeout must be greater than 0" in payload["error"]
    create_session.assert_not_awaited()
    event = server.activity_publisher._queue[0]
    assert event["type"] == "code_failed"
    assert event["session_id"] is None
    assert event["user_identity"] == "request-owner@tenant"


@pytest.mark.parametrize("observer_started", [False, True])
@pytest.mark.parametrize("replacement_owner", [None, "replacement@tenant"])
@pytest.mark.parametrize("tracing", [False, True])
async def test_closed_session_job_retains_terminal_activity_owner(
    monkeypatch, observer_started, replacement_owner, tracing
):
    import activity_ui.auth as ui_auth
    from activity_ui.server import create_app

    from agora_workbench.code_execution.code_execution import _publish_job_finished_when_done
    from agora_workbench.code_execution.sessions.manager import _BackgroundJob

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    manager = server.session_manager
    session_id = manager.create_session(data={}, user_identity="owner@tenant", user_token="token", token_claims={})
    if tracing:
        _register_trace_kernel(manager, session_id, [])
        monkeypatch.setattr(server, "_tool_tracing_active", lambda _sid: True)
    job = _BackgroundJob(
        job_id="job-1",
        session_id=session_id,
        msg_id="m1",
        timeout=600,
        start_time=time.monotonic(),
        user_identity="owner@tenant",
        kernel_generation=manager.get_kernel_generation(session_id),
    )
    job.task = asyncio.create_task(asyncio.Event().wait())
    manager._background_jobs[job.job_id] = job
    manager._session_running_jobs[session_id] = job.job_id
    observing = asyncio.Event()
    release = asyncio.Event()
    await_job = manager.await_background_job

    async def await_terminal(job_id):
        observing.set()
        result = await await_job(job_id)
        await release.wait()
        return result

    monkeypatch.setattr(manager, "await_background_job", await_terminal)
    task_context = TaskContext()
    task_context.run(set_current_user_identity, "stale-task@tenant")
    task_context.run(
        request_ctx.set,
        RequestContext(
            request_id=1,
            meta=None,
            session=MagicMock(),
            lifespan_context={},
            request=Request({"type": "http", AUTHENTICATED_USER_SCOPE_KEY: "request-owner@tenant"}),
        ),
    )
    observer = None
    try:
        if observer_started:
            observer = asyncio.create_task(
                _publish_job_finished_when_done(server, session_id, job.job_id), context=task_context
            )
            await asyncio.wait_for(observing.wait(), timeout=5)

        await manager.aclose_session(session_id)
        assert manager.storage.retrieve(session_id) is None
        if replacement_owner:
            manager.create_session(
                data={}, user_identity=replacement_owner, user_token="new-token", token_claims={}, session_id=session_id
            )
            if tracing:
                _register_trace_kernel(
                    manager, session_id, [{"tool_name": "replacement_tool", "args": {"private": "replacement data"}}]
                )
        if observer is None:
            observer = asyncio.create_task(
                _publish_job_finished_when_done(server, session_id, job.job_id), context=task_context
            )
        release.set()
        await asyncio.wait_for(observer, timeout=5)

        assert job.task.cancelled()
        assert len(server.activity_publisher._queue) == 1
        event = server.activity_publisher._queue[0]
        assert event["type"] == "job_finished"
        assert event["success"] is False
        assert "was closed while job" in event["error"]
        assert event["tool_calls"] == []
        monkeypatch.setattr(ui_auth, "_validator", MagicMock(validate=AsyncMock(return_value={})))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://ui") as ui:
            ingested = await ui.post("/events", json=event, headers={"Authorization": "Bearer writer-token"})
            assert ingested.status_code == 200
            for reader in ["owner@tenant", "replacement@tenant", "stale-task@tenant", "request-owner@tenant"]:
                token = ui_auth.mint_stream_token("reader", user_identity=reader)
                feed = await ui.get("/events/recent", params={"token": token})
                assert feed.status_code == 200
                assert [entry["job_id"] for entry in feed.json()] == ([job.job_id] if reader == "owner@tenant" else [])
    finally:
        release.set()
        if not job.task.done():
            job.task.cancel()
        await asyncio.gather(job.task, *([observer] if observer is not None else []), return_exceptions=True)
        await manager.aclose_session(session_id)


@pytest.mark.parametrize("replace_while_queued", [False, True])
async def test_terminal_trace_is_fenced_after_waiting_for_kernel_lock(monkeypatch, replace_while_queued):
    from agora_workbench.code_execution.code_execution import _publish_job_finished_when_done
    from agora_workbench.code_execution.sessions.manager import _BackgroundJob

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    manager = server.session_manager
    session_id = manager.create_session(data={}, user_identity="owner@tenant", user_token="token", token_claims={})
    client = _register_trace_kernel(manager, session_id, [{"tool_name": "original_tool"}])
    job = _BackgroundJob(
        job_id="job-1",
        session_id=session_id,
        msg_id="job-msg",
        timeout=60,
        start_time=time.monotonic(),
        user_identity="owner@tenant",
        kernel_generation=manager.get_kernel_generation(session_id),
        status="completed",
    )
    job.task = asyncio.create_task(asyncio.sleep(0))
    manager._background_jobs[job.job_id] = job
    monkeypatch.setattr(server, "_tool_tracing_active", lambda _sid: True)
    entered = asyncio.Event()
    kernel_lock = manager._kernel_execution_lock

    @asynccontextmanager
    async def observed_lock(sid):
        entered.set()
        async with kernel_lock(sid):
            yield

    observer = None
    replacement = None
    try:
        async with kernel_lock(session_id):
            monkeypatch.setattr(manager, "_kernel_execution_lock", observed_lock)
            observer = asyncio.create_task(_publish_job_finished_when_done(server, session_id, job.job_id))
            await asyncio.wait_for(entered.wait(), timeout=5)
            if replace_while_queued:
                await manager._shutdown_kernel(session_id, cleanup_artifacts=False)
                replacement = _register_trace_kernel(manager, session_id, [{"tool_name": "replacement_tool"}])
        await asyncio.wait_for(observer, timeout=5)
        calls = server.activity_publisher._queue[0]["tool_calls"]
        assert [call["tool_name"] for call in calls] == ([] if replace_while_queued else ["original_tool"])
        if replacement is not None:
            replacement.execute.assert_not_called()
        else:
            client.execute.assert_called_once()
    finally:
        if observer is not None:
            await asyncio.gather(observer, return_exceptions=True)
        await manager.aclose_session(session_id)


@pytest.mark.parametrize("replace_parent", [False, True])
@pytest.mark.parametrize("cancel_fails", [False, True])
async def test_cancel_retains_verified_owner_across_parent_teardown(monkeypatch, replace_parent, cancel_fails):
    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    manager = server.session_manager
    parent_id = manager.create_session(data={}, user_identity="owner@tenant", user_token="token", token_claims={})
    parent = manager.get_session(parent_id)
    monkeypatch.setattr(server, "_get_batch_parent_session_id", AsyncMock(return_value=parent_id))
    monkeypatch.setattr(server, "_verify_session_ownership", AsyncMock(return_value=True))

    async def cancel_payload(_batch_id):
        await manager.aclose_session(parent_id)
        parent.user_identity = "changed-after-verification@tenant"
        if replace_parent:
            manager.create_session(
                data={},
                user_identity="replacement@tenant",
                user_token="new-token",
                token_claims={},
                session_id=parent_id,
            )
        if cancel_fails:
            raise RuntimeError("Cancellation unavailable")
        return {"status": "cancelled", "parent_session_id": parent_id}

    monkeypatch.setattr(server, "_cancel_batch_payload", cancel_payload)
    set_current_user_identity("ambient@tenant")
    try:
        tool = await server.mcp.get_tool("test_cancel_batch")
        result = json.loads(await tool.fn(ctx=SimpleNamespace(session_id=None), batch_id="test-batch"))
        assert (result.get("success") is False) is cancel_fails
        event = server.activity_publisher._queue[0]
        assert event["success"] is (not cancel_fails)
        assert event["session_id"] == parent_id
        assert event["user_identity"] == "owner@tenant"
    finally:
        await manager.aclose_session(parent_id)


@pytest.mark.parametrize("record_state", ["missing", "wrong_session", "unowned"])
async def test_terminal_job_cannot_borrow_unverified_ownership(monkeypatch, record_state):
    from agora_workbench.code_execution.sessions.manager import _BackgroundJob

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    manager = server.session_manager
    session_id = manager.create_session(data={}, user_identity="live-owner@tenant", user_token="token", token_claims={})
    if record_state != "missing":
        manager._background_jobs["job-1"] = _BackgroundJob(
            job_id="job-1",
            session_id="other-session" if record_state == "wrong_session" else session_id,
            msg_id="m1",
            timeout=600,
            start_time=time.monotonic(),
            user_identity="" if record_state == "unowned" else "job-owner@tenant",
        )
    set_current_user_identity("ambient@tenant")
    try:
        server.activity_publisher.publish_nowait(
            {"type": "job_finished", "session_id": session_id, "job_id": "job-1", "user_identity": "claimed@tenant"}
        )
        assert server.activity_publisher._queue[0]["user_identity"] is None
    finally:
        await manager.aclose_session(session_id)


def test_bound_session_publication_ignores_event_identity_metadata():
    from agora_workbench.code_execution.sessions import Session

    publisher = ActivityPublisher(server_name="test", ui_url="http://activity-ui")
    session = Session(
        session_id="verified-session",
        data={},
        session_type="test",
        user_identity="verified-owner@tenant",
        user_token="token",
        token_claims={},
    )
    publish = publisher.bind_session(session)
    session.user_identity = "changed-after-binding@tenant"
    set_current_user_identity("ambient@tenant")

    publish({"type": "batch_cancelled", "session_id": "forged-session", "user_identity": "forged@tenant"})

    assert publisher._queue[0]["session_id"] == "verified-session"
    assert publisher._queue[0]["user_identity"] == "verified-owner@tenant"


@pytest.mark.parametrize("transition", ["unchanged", "closed", "reused"])
@pytest.mark.parametrize("outcome", ["success", "error", "transfer_error", "cancelled"])
@pytest.mark.parametrize("wait_stage", ["publisher", "materializer"])
async def test_send_activity_retains_authorized_owner_during_publisher_await(
    monkeypatch, transition, outcome, wait_stage, session_storage
):
    import ast
    from pathlib import Path

    import activity_ui.auth as ui_auth
    from activity_ui.server import create_app

    from agora_workbench.code_execution.data_access.publishers import AssetPublisher, ObjectTransferError

    publishing = asyncio.Event()
    release = asyncio.Event()
    captured = []

    class PausingPublisher(AssetPublisher):
        @property
        def destination_name(self):
            return "delayed"

        def can_handle(self, destination):
            return destination == "delayed"

        async def publish(self, local_path, name, session_id):
            if wait_stage == "publisher":
                publishing.set()
                await release.wait()
            captured.append(local_path.read_text())
            if outcome == "error":
                raise RuntimeError("Publication unavailable")
            if outcome == "transfer_error":
                raise ObjectTransferError("peer", 503, {"success": False, "error": "Publication unavailable"})
            return "https://outputs.example/original-report.txt"

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(default_user_id="owner", default_tenant_id="tenant"),
        publishers=[PausingPublisher()],
    )
    manager = server.session_manager
    manager.config.data_manager_factory = lambda context: SimpleNamespace(cleanup=lambda: None)

    async def materialize(*, code, **kwargs):
        publishing.set()
        await release.wait()
        output = ast.literal_eval(ast.parse(code).body[1].items[0].context_expr.args[0])
        Path(output).write_text("original owner's artifact")
        return "", "", True, [], []

    monkeypatch.setattr(manager, "execute_code_for_session", materialize)
    session_id = manager.create_session(
        data={},
        user_identity="owner@tenant",
        user_token="owner-token",
        token_claims={"oid": "owner", "tid": "tenant", "exp": time.time() + 300},
    )
    artifact = manager._get_outputs_dir(session_id) / "report.txt"
    artifact.write_text("original owner's artifact")
    manager._register_artifacts_from_diff(session_id, {}, manager._snapshot_outputs_dir(session_id))
    sending = None
    try:
        tool = await server.mcp.get_tool("test_send")
        sending = asyncio.create_task(
            tool.fn(
                ctx=SimpleNamespace(session_id=session_id),
                data_ref="report.txt" if wait_stage == "publisher" else "payload",
                to="delayed",
            ),
            context=TaskContext(),
        )
        await asyncio.wait_for(publishing.wait(), timeout=5)
        if transition != "unchanged":
            manager.close_session(session_id)
            await manager.await_kernel_shutdown(session_id)
            with pytest.raises(ValueError):
                manager.get_session(session_id)
        if transition == "reused":
            with pytest.raises(ValueError):
                manager.create_session(
                    data={},
                    user_identity="replacement@tenant",
                    user_token="new-token",
                    token_claims={},
                    session_id=session_id,
                )
        if outcome == "cancelled":
            sending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sending
            assert not server.activity_publisher._queue
            return
        release.set()
        result = json.loads(await asyncio.wait_for(sending, timeout=5))

        assert captured == ["original owner's artifact"]
        assert result["success"] is (outcome == "success")
        assert len(server.activity_publisher._queue) == 1
        event = server.activity_publisher._queue[0]
        assert event["success"] is (outcome == "success")
        assert event["session_id"] == session_id
        if outcome == "success":
            assert event["remote_uri"] == result["remote_uri"]
        else:
            assert event["error"] == result["error"]

        monkeypatch.setattr(ui_auth, "_validator", MagicMock(validate=AsyncMock(return_value={})))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://ui") as ui:
            ingested = await ui.post("/events", json=event, headers={"Authorization": "Bearer writer-token"})
            assert ingested.status_code == 200
            visible_transfers = {}
            for reader in ["owner@tenant", "replacement@tenant"]:
                token = ui_auth.mint_stream_token("reader", user_identity=reader)
                feed = await ui.get("/events/recent", params={"token": token})
                assert feed.status_code == 200
                visible_transfers[reader] = [entry["transfer_id"] for entry in feed.json()]
            assert visible_transfers == {"owner@tenant": [event["transfer_id"]], "replacement@tenant": []}
    finally:
        release.set()
        if sending is not None:
            await asyncio.gather(sending, return_exceptions=True)
        await manager.aclose_session(session_id)


async def _assert_activity_event_visibility(monkeypatch, event, *, key="job_id"):
    import activity_ui.auth as ui_auth
    from activity_ui.server import create_app

    monkeypatch.setattr(ui_auth, "_validator", MagicMock(validate=AsyncMock(return_value={})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://ui") as ui:
        response = await ui.post("/events", json=event, headers={"Authorization": "Bearer writer-token"})
        assert response.status_code == 200
        visible_events = {}
        for reader in ["owner@tenant", "replacement@tenant"]:
            token = ui_auth.mint_stream_token("reader", user_identity=reader)
            feed = await ui.get("/events/recent", params={"token": token})
            assert feed.status_code == 200
            visible_events[reader] = [entry[key] for entry in feed.json()]
        assert visible_events == {"owner@tenant": [event[key]], "replacement@tenant": []}


@pytest.mark.parametrize("closing", [False, True])
@pytest.mark.parametrize("outcome", ["success", "execution_failure", "http_error", "exception", "cancelled"])
async def test_acquired_execution_activity_retains_owner_during_close(monkeypatch, closing, outcome, session_storage):
    from fastapi import HTTPException

    from agora_workbench.code_execution.code_execution_models import CodeExecutionResult

    started, release = asyncio.Event(), asyncio.Event()

    async def execute(code, timeout):
        started.set()
        await release.wait()
        if outcome == "http_error":
            raise HTTPException(status_code=502, detail="Provider unavailable")
        if outcome == "exception":
            raise RuntimeError("Provider failed")
        return CodeExecutionResult(
            success=outcome != "execution_failure",
            stdout="owner-output",
            execution_time=0.1,
            error="Execution failed" if outcome == "execution_failure" else None,
        )

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(default_user_id="owner", default_tenant_id="tenant"),
    )
    monkeypatch.setattr(server, "_execute_code_with_tracing", execute)
    manager = server.session_manager
    session_id = manager.create_session(
        data={},
        user_identity="owner@tenant",
        user_token="owner-token",
        token_claims={"oid": "owner", "tid": "tenant", "exp": time.time() + 300},
    )
    execution = close = None
    try:
        tool = await server.mcp.get_tool("execute_test_code")
        execution = asyncio.create_task(
            tool.fn(ctx=SimpleNamespace(session_id=session_id), code="print('owner code')", timeout=10),
            context=TaskContext(),
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        if closing:
            manager.close_session(session_id)
            close = asyncio.create_task(manager.aclose_session(session_id))
            with pytest.raises(ValueError, match="still closing"):
                manager.create_session(
                    data={},
                    user_identity="replacement@tenant",
                    user_token="new-token",
                    token_claims={},
                    session_id=session_id,
                )
        if outcome == "cancelled":
            execution.cancel()
            with pytest.raises(asyncio.CancelledError):
                await execution
            assert not server.activity_publisher._queue
        else:
            release.set()
            result = json.loads(await asyncio.wait_for(execution, timeout=5))
            assert result["success"] is (outcome == "success" and not closing)
            assert result["session_id"] == session_id
            assert len(server.activity_publisher._queue) == 1
            event = server.activity_publisher._queue[0]
            assert event["success"] is result["success"]
            assert event["code"] == "print('owner code')"
            await _assert_activity_event_visibility(monkeypatch, event, key="session_id")
        if close is not None:
            await asyncio.wait_for(close, timeout=5)
    finally:
        release.set()
        if execution is not None:
            await asyncio.gather(execution, return_exceptions=True)
        if close is not None:
            await asyncio.gather(close, return_exceptions=True)
        await manager.aclose_session(session_id)


@pytest.mark.parametrize(
    ("producer", "explicit_session"),
    [
        ("execution", False),
        ("execution", True),
        ("parallel", False),
        ("parallel", True),
        ("send_file", False),
        ("send_variable", False),
    ],
)
async def test_execution_binding_rejects_replacement_during_authorization(
    monkeypatch, explicit_session, producer, session_storage
):
    from agora_workbench.code_execution.code_execution_models import CodeExecutionResult
    from agora_workbench.code_execution.data_access.publishers import AssetPublisher
    from agora_workbench.code_execution.sessions import set_current_request_token

    started, release = asyncio.Event(), asyncio.Event()
    published = []

    class RecordingPublisher(AssetPublisher):
        @property
        def destination_name(self):
            return "recording"

        def can_handle(self, destination):
            return destination == "recording"

        async def publish(self, local_path, name, session_id):
            published.append(local_path.read_bytes())
            return "https://outputs.example/report.txt"

    async def validate(token):
        assert token == "fresh-token"
        started.set()
        await release.wait()
        return {"oid": "owner", "tid": "tenant", "exp": time.time() + 300}

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
        publishers=[RecordingPublisher()],
    )
    monkeypatch.setattr(server, "validate_token", validate)
    execute = AsyncMock(return_value=CodeExecutionResult(success=True, stdout="replacement output", execution_time=0.1))
    monkeypatch.setattr(server, "_execute_code_with_tracing", execute)
    manager = server.session_manager
    materialize = AsyncMock(return_value=("", "NameError", False, [], []))
    monkeypatch.setattr(manager, "execute_code_for_session", materialize)
    session_id = manager.create_session(data={}, user_identity="owner@tenant", user_token="old-token", token_claims={})
    execution = None
    try:
        sending = producer.startswith("send_")
        tool = await server.mcp.get_tool(
            "test_send" if sending else "execute_test_code" if producer == "execution" else "test_parallel_execute"
        )
        task_context = TaskContext()
        task_context.run(set_current_user_identity, "owner@tenant")
        task_context.run(set_current_request_token, "fresh-token")
        arguments = {
            "ctx": SimpleNamespace(session_id=None if explicit_session else session_id),
            "code": "print('owner code')",
            "timeout": 10,
            "execution_session_id": session_id if explicit_session else None,
        }
        if producer == "parallel":
            arguments.update(inputs=[{}], result_variable="", export_variable="")
        data_ref = "payload" if producer == "send_variable" else "report.txt"
        if sending:
            arguments = {"ctx": SimpleNamespace(session_id=session_id), "data_ref": data_ref, "to": "recording"}
        execution = asyncio.create_task(tool.fn(**arguments), context=task_context)
        await asyncio.wait_for(started.wait(), timeout=5)
        await manager.aclose_session(session_id)
        manager.create_session(
            data={}, user_identity="replacement@tenant", user_token="new-token", token_claims={}, session_id=session_id
        )
        artifact = manager._get_outputs_dir(session_id) / data_ref
        artifact.write_text("replacement's private data")
        manager._register_artifacts_from_diff(session_id, {}, manager._snapshot_outputs_dir(session_id))
        release.set()
        result = json.loads(await asyncio.wait_for(execution, timeout=5))
        execute.assert_not_awaited()
        materialize.assert_not_awaited()
        assert not published
        assert result["success"] is False
        replacement = manager.get_session(session_id)
        assert replacement.user_identity == "replacement@tenant"
        assert replacement.user_token == "new-token"
        if producer == "execution" or sending:
            assert len(server.activity_publisher._queue) == 1
            await _assert_activity_event_visibility(monkeypatch, server.activity_publisher._queue[0], key="session_id")
        else:
            assert not server.activity_publisher._queue
            assert not server._parallel_jobs
    finally:
        release.set()
        if execution is not None:
            await asyncio.gather(execution, return_exceptions=True)
        await manager.aclose_session(session_id)


@pytest.mark.parametrize("transition", ["unchanged", "closed", "reused"])
@pytest.mark.parametrize("outcome", ["success", "kernel_failure", "cancelled"])
async def test_streamed_transfer_binds_owner_and_never_imports_into_replacement(
    monkeypatch, transition, outcome, session_storage
):
    import base64
    import hashlib

    import dill

    from agora_workbench.code_execution.object_transfer import (
        STREAMING_TRANSFER_INFO_HEADER,
        STREAMING_TRANSFER_VERSION,
        STREAMING_TRANSFER_VERSION_HEADER,
        encode_streaming_transfer_info,
    )

    started, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(default_user_id="owner", default_tenant_id="tenant"),
    )
    manager = server.session_manager
    session_id = manager.create_session(
        data={}, user_identity="owner@tenant", user_token="owner-token", token_claims={}
    )
    original_client = _register_trace_kernel(manager, session_id, [])
    if outcome == "kernel_failure":
        original_client.get_shell_msg.return_value["content"] = {
            "status": "error",
            "ename": "ValueError",
            "evalue": "Import failed",
        }
    data = dill.dumps({"owner": "original"})
    metadata = {"source_server": "source", "transfer_id": "transfer-1", "user_identity": "replacement@tenant"}
    body = json.dumps(
        {
            "variable_name": "received",
            "data": base64.b64encode(data).decode(),
            "metadata": metadata,
            "session_id": session_id,
        },
        separators=(",", ":"),
    ).encode()

    async def stream():
        started.set()
        await release.wait()
        yield body

    app = Starlette()
    server._add_custom_endpoints(app)
    for middleware, options in server._create_middleware():
        app.add_middleware(middleware, **options)
    request = None
    replacement_client = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://server") as client:
            request = asyncio.create_task(
                client.post(
                    "/object-transfer/receive",
                    content=stream(),
                    headers={
                        "Authorization": "Bearer owner-token",
                        "Content-Type": "application/json",
                        STREAMING_TRANSFER_VERSION_HEADER: STREAMING_TRANSFER_VERSION,
                        STREAMING_TRANSFER_INFO_HEADER: encode_streaming_transfer_info(
                            variable_name="received",
                            session_id=session_id,
                            metadata=metadata,
                            size_bytes=len(data),
                            checksum_sha256=hashlib.sha256(data).hexdigest(),
                        ),
                    },
                )
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            if transition != "unchanged":
                await asyncio.wait_for(manager.aclose_session(session_id), timeout=5)
            if transition == "reused":
                manager.create_session(
                    data={},
                    user_identity="replacement@tenant",
                    user_token="new-token",
                    token_claims={},
                    session_id=session_id,
                )
                replacement_client = _register_trace_kernel(manager, session_id, [])
            if outcome == "cancelled":
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                assert not server.activity_publisher._queue
            else:
                release.set()
                response = await asyncio.wait_for(request, timeout=5)
                success = outcome == "success" and transition == "unchanged"
                assert response.status_code == (200 if success else 500), response.text
                assert response.json()["success"] is success
                assert len(server.activity_publisher._queue) == 1
                event = server.activity_publisher._queue[0]
                assert event["success"] is success
                assert event["variable_name"] == "received"
                await _assert_activity_event_visibility(monkeypatch, event, key="transfer_id")
            if transition != "unchanged" or outcome == "cancelled":
                original_client.execute.assert_not_called()
            if replacement_client is not None:
                replacement_client.execute.assert_not_called()
    finally:
        release.set()
        if request is not None:
            await asyncio.gather(request, return_exceptions=True)
        await manager.aclose_session(session_id)


@pytest.mark.parametrize("transition", ["unchanged", "closed", "reused"])
@pytest.mark.parametrize("outcome", ["success", "execution_failure", "capture_error", "cancelled"])
async def test_parallel_activity_retains_owner_while_waiting_to_publish(
    monkeypatch, transition, outcome, session_storage
):
    waiting = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(default_user_id="owner", default_tenant_id="tenant"),
    )
    manager = server.session_manager
    server._parallel_state_lock = state_lock = ObservedLock()
    parent_id = manager.create_session(
        data={},
        user_identity="owner@tenant",
        user_token="owner-token",
        token_claims={"oid": "owner", "tid": "tenant", "exp": time.time() + 300},
    )
    display_data = "<svg xmlns='http://www.w3.org/2000/svg'><text>owner-display</text></svg>"
    code = f"print('owner-output')\nfrom IPython.display import SVG, display\ndisplay(SVG({display_data!r}))"
    if outcome == "execution_failure":
        code += "\nraise ValueError('owner-error')"
    if outcome == "capture_error":
        monkeypatch.setattr(server, "_capture_result_variable", AsyncMock(side_effect=RuntimeError("capture failed")))
    worker = None
    holding_lock = False
    try:
        tool = await server.mcp.get_tool("test_parallel_execute")
        launched = json.loads(
            await tool.fn(
                ctx=SimpleNamespace(session_id=parent_id),
                code=code,
                inputs=[{}],
                timeout=10,
                result_variable="result" if outcome == "capture_error" else "",
                export_variable="",
            )
        )
        job = server._parallel_jobs[launched["jobs"][0]["job_id"]]
        child_id = job["session_id"]
        worker = job["task"]
        client = _register_trace_kernel(manager, child_id, [])
        messages = [
            {"msg_type": "stream", "content": {"name": "stdout", "text": "owner-output\n"}},
            {"msg_type": "display_data", "content": {"data": {"image/svg+xml": display_data}, "metadata": {}}},
        ]
        if outcome == "execution_failure":
            messages.append({"msg_type": "error", "content": {"traceback": ["ValueError: owner-error"]}})
        messages.append({"msg_type": "status", "content": {"execution_state": "idle"}})
        client.get_iopub_msg.side_effect = [
            {**message, "parent_header": {"msg_id": "trace-msg"}} for message in messages
        ] + [queue.Empty()]

        await state_lock.acquire()
        holding_lock = True
        await asyncio.wait_for(waiting.wait(), timeout=5)
        if transition != "unchanged":
            await asyncio.wait_for(manager.aclose_session(child_id), timeout=5)
        if transition == "reused":
            manager.create_session(
                data={},
                user_identity="replacement@tenant",
                user_token="new-token",
                token_claims={},
                session_id=child_id,
            )
        if outcome == "cancelled":
            worker.cancel()
        holding_lock = False
        state_lock.release()
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            await asyncio.wait_for(worker, timeout=5)

        assert job["status"] == (
            "completed" if outcome == "success" else "cancelled" if outcome == "cancelled" else "failed"
        )
        assert len(server.activity_publisher._queue) == 1
        event = server.activity_publisher._queue[0]
        assert event["session_id"] == child_id
        assert event["job_id"] == job["job_id"]
        assert event["code"] == code
        assert event["success"] is (outcome == "success")
        if outcome in {"success", "execution_failure"}:
            assert event["stdout"] == "owner-output\n"
            assert event["displays"][0]["data"] == display_data
        elif outcome == "cancelled":
            assert event["error"] == "cancelled"
        else:
            assert event["error"] == "capture failed"
        await _assert_activity_event_visibility(monkeypatch, event)
    finally:
        if holding_lock:
            state_lock.release()
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await manager.aclose_session(parent_id)


@pytest.mark.parametrize("transition", ["closed", "reused"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_queued_parallel_activity_keeps_owner_without_executing_replacement(
    monkeypatch, transition, cancelled, session_storage
):
    from agora_workbench.code_execution.code_execution_models import CodeExecutionResult

    waiting = asyncio.Event()

    class ObservedSemaphore(asyncio.Semaphore):
        async def acquire(self):
            waiting.set()
            return await super().acquire()

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    manager = server.session_manager
    server._parallel_semaphore = semaphore = ObservedSemaphore(0)
    execute = AsyncMock(return_value=CodeExecutionResult(success=True, stdout="replacement output"))
    monkeypatch.setattr(server, "_execute_code_with_tracing", execute)
    parent_id = manager.create_session(data={}, user_identity="owner@tenant", user_token="owner-token", token_claims={})
    worker = None
    try:
        launched = await server._parallel_execute_for_session(
            parent_session=manager.get_session(parent_id),
            code="print('owner code')",
            inputs=[{}],
            timeout=10,
            result_variable="",
        )
        job = server._parallel_jobs[launched["jobs"][0]["job_id"]]
        child_id = job["session_id"]
        worker = job["task"]
        await asyncio.wait_for(waiting.wait(), timeout=5)
        await manager.aclose_session(child_id)
        if transition == "reused":
            manager.create_session(
                data={},
                user_identity="replacement@tenant",
                user_token="new-token",
                token_claims={},
                session_id=child_id,
            )
        if cancelled:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            semaphore.release()
            await asyncio.wait_for(worker, timeout=5)
        execute.assert_not_awaited()
        assert job["status"] == ("cancelled" if cancelled else "failed")
        assert semaphore.locked() is cancelled
        assert len(server.activity_publisher._queue) == 1
        event = server.activity_publisher._queue[0]
        assert event["success"] is False
        assert event["session_id"] == child_id
        await _assert_activity_event_visibility(monkeypatch, event)
    finally:
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await manager.aclose_session(parent_id)


@pytest.mark.parametrize("context_identity", [None, "stale-context@tenant"])
@pytest.mark.parametrize("outcome", ["missing_batch", "access_denied", "cancellation_failed", "cancelled"])
async def test_cancellation_activity_is_visible_only_to_its_trusted_owner(monkeypatch, context_identity, outcome):
    import activity_ui.auth as ui_auth
    from activity_ui.server import create_app

    monkeypatch.setenv("ACTIVITY_UI_URL", "http://activity-ui")
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
    )
    monkeypatch.setattr(server, "validate_token", AsyncMock(return_value={"sub": "caller@tenant"}))
    monkeypatch.setattr(server, "_extract_user_identity", lambda claims: claims["sub"])
    monkeypatch.setattr(
        server,
        "_get_batch_parent_session_id",
        AsyncMock(return_value=None if outcome == "missing_batch" else "parent-session"),
    )
    monkeypatch.setattr(server, "_verify_session_ownership", AsyncMock(return_value=outcome != "access_denied"))
    cancel_payload = (
        AsyncMock(return_value={"status": "cancelled", "parent_session_id": "parent-session"})
        if outcome == "cancelled"
        else AsyncMock(side_effect=RuntimeError("Cancellation unavailable"))
    )
    monkeypatch.setattr(server, "_cancel_batch_payload", cancel_payload)
    parent = SimpleNamespace(session_id="parent-session", user_identity="session-owner@tenant")
    server.session_manager = MagicMock()

    def get_session(session_id):
        if session_id == "parent-session":
            return parent
        raise KeyError("No execution session for this transport")

    server.session_manager.get_session.side_effect = get_session

    async def dispatch(request):
        async def run_tool():
            assert get_current_user_identity() == context_identity
            token = request_ctx.set(
                RequestContext(
                    request_id=1,
                    meta=RequestParams.Meta(user_identity="forged@tenant"),
                    session=MagicMock(_fastmcp_state_prefix=None),
                    lifespan_context={},
                    request=request,
                )
            )
            try:
                async with Context(server.mcp):
                    tool = await server.mcp.get_tool("test_cancel_batch")
                    result = await tool.run({"batch_id": "test-batch"})
                    return JSONResponse(json.loads(result.content[0].text))
            finally:
                request_ctx.reset(token)

        task_context = TaskContext()
        task_context.run(set_current_user_identity, context_identity)
        return await asyncio.create_task(run_tool(), context=task_context)

    app = Starlette(routes=[Route("/mcp", dispatch, methods=["POST"])])
    for middleware, options in server._create_middleware():
        app.add_middleware(middleware, **options)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await asyncio.create_task(
            client.post(
                "/mcp",
                headers={
                    "Authorization": "Bearer caller-token",
                    "mcp-session-id": "fresh-transport",
                    "user_identity": "forged@tenant",
                },
            ),
            context=TaskContext(),
        )

    assert response.status_code == 200
    authorized = outcome in {"cancellation_failed", "cancelled"}
    if outcome == "cancelled":
        assert response.json()["status"] == "cancelled"
    else:
        assert response.json()["success"] is False
        expected_error = {
            "missing_batch": "404: Batch 'test-batch' not found",
            "access_denied": "403: Not authorized to access this batch",
            "cancellation_failed": "Cancellation unavailable",
        }
        assert response.json()["error"] == expected_error[outcome]
    if authorized:
        cancel_payload.assert_awaited_once_with("test-batch")
    else:
        cancel_payload.assert_not_awaited()
    assert len(server.activity_publisher._queue) == 1
    event = server.activity_publisher._queue[0]
    assert event["type"] == "batch_cancelled"
    assert event["success"] is (outcome == "cancelled")

    monkeypatch.setattr(ui_auth, "_validator", MagicMock(validate=AsyncMock(return_value={})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://ui") as ui:
        ingested = await ui.post("/events", json=event, headers={"Authorization": "Bearer writer-token"})
        assert ingested.status_code == 200
        owner = "session-owner@tenant" if authorized else "caller@tenant"
        for reader in ["caller@tenant", "session-owner@tenant", "stale-context@tenant", "forged@tenant"]:
            token = ui_auth.mint_stream_token("reader", user_identity=reader)
            feed = await ui.get("/events/recent", params={"token": token})
            assert feed.status_code == 200
            assert [entry["batch_id"] for entry in feed.json()] == (["test-batch"] if reader == owner else [])
    assert event["session_id"] == ("parent-session" if authorized else None)


@pytest.mark.parametrize("context_identity", [None, "context-owner@tenant"])
@pytest.mark.parametrize("with_request", [False, True])
@pytest.mark.parametrize("event_type", ["tool_search", "code_failed"])
def test_request_activity_without_validated_metadata_uses_only_context_identity(
    with_request, context_identity, event_type
):
    set_current_user_identity(context_identity)
    publisher = ActivityPublisher(server_name="test", ui_url="http://activity-ui")
    request = Request({"type": "http", "headers": [(b"user_identity", b"alice@tenant")]}) if with_request else None
    token = request_ctx.set(
        RequestContext(request_id=1, meta=None, session=MagicMock(), lifespan_context={}, request=request)
    )
    try:
        publisher.publish_nowait({"type": event_type, "user_identity": "alice@tenant"})
    finally:
        request_ctx.reset(token)

    assert publisher._queue[0]["user_identity"] == context_identity


@pytest.mark.parametrize("failure", [KeyError("closed"), RuntimeError("unavailable")])
def test_unresolvable_session_cannot_supply_an_untrusted_owner(failure):
    set_current_user_identity("another-request@tenant")
    publisher = ActivityPublisher(
        server_name="test", ui_url="http://activity-ui", session_owner=MagicMock(side_effect=failure)
    )

    publisher.publish_nowait({"type": "job_finished", "session_id": "closed", "user_identity": "alice@tenant"})

    assert publisher._queue[0]["user_identity"] is None
