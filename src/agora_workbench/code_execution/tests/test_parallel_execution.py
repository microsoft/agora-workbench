import asyncio
import json
from types import SimpleNamespace

import pytest
from fastmcp import Client

from ..sessions import (
    set_current_request_token,
    set_current_token_claims,
    set_current_user_identity,
)

MAX_POLL_ATTEMPTS = 80

# Identity used by tests that exercise the authenticated MCP tool path.
TOOL_USER_IDENTITY = "test-user-oid@test-tenant-id"
TOOL_USER_TOKEN = "test-user-token"
TOOL_TOKEN_CLAIMS = {"oid": "test-user-oid", "tid": "test-tenant-id"}


def _set_tool_auth_context() -> None:
    """Populate the request-scoped auth context the batch tools verify against."""
    set_current_user_identity(TOOL_USER_IDENTITY)
    set_current_request_token(TOOL_USER_TOKEN)
    set_current_token_claims(TOOL_TOKEN_CLAIMS)


def _clear_tool_auth_context() -> None:
    set_current_user_identity(None)
    set_current_request_token(None)
    set_current_token_claims(None)


@pytest.mark.asyncio
async def test_parallel_execute_exposes_template_contract(test_server):
    async with Client(test_server.mcp) as client:
        tool = next(tool for tool in await client.list_tools() if tool.name == "test_parallel_execute")

    assert tool.description is not None
    assert "top-level variables" in tool.description
    assert "not inputs['key']" in tool.description
    assert "no inputs or input mapping is created automatically" in tool.description
    assert "valid Python identifiers, not keywords" in tool.description
    assert "Code must assign" in tool.description
    assert "result_variable (default: result)" in tool.description

    properties = tool.inputSchema["properties"]
    assert "result = value * 2" in properties["code"]["description"]
    assert "top-level variables" in properties["inputs"]["description"]
    assert "valid Python identifiers, not keywords" in properties["inputs"]["description"]
    assert "no such mapping is created automatically" in properties["inputs"]["description"]
    assert "code must assign" in properties["result_variable"]["description"]
    assert "missing" in properties["result_variable"]["description"]
    assert "empty string disables capture" in properties["result_variable"]["description"]
    assert properties["result_variable"]["default"] == "result"
    assert "snapshot" in properties["export_variable"]["description"]
    assert "disabled by default" in properties["export_variable"]["description"]
    assert "allow_unsafe_batch_exports" not in properties
    assert "Existing owned parent" in properties["execution_session_id"]["description"]


async def test_batch_object_collection_round_trips_between_real_kernels(test_server, monkeypatch):
    import dill

    monkeypatch.setattr(test_server.server_config, "allow_unsafe_batch_exports", True)

    def forbidden_server_deserialization(*_args, **_kwargs):
        pytest.fail("Object deserialization must happen in the destination kernel, not the server.")

    monkeypatch.setattr(dill, "load", forbidden_server_deserialization)
    parent_id = test_server.session_manager.create_session(
        data={},
        user_identity=TOOL_USER_IDENTITY,
        user_token=TOOL_USER_TOKEN,
        token_claims=TOOL_TOKEN_CLAIMS,
    )
    parent = test_server.session_manager.get_session(parent_id)
    try:
        launched = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="import pandas as pd\ncandidate = pd.DataFrame({'value': [value]})\nresult = {'score': value}",
            inputs=[{"value": 2}, {"value": 5}],
            timeout=30,
            result_variable="result",
            export_variable="candidate",
        )
        await asyncio.gather(*(test_server._parallel_jobs[job["job_id"]]["task"] for job in launched["jobs"]))
        for _ in range(2):
            payload = await test_server._check_batch_payload(launched["batch_id"])
            assert payload["status"] == "completed"
            assert payload["collection"]["staged_indices"] == [0, 1]
        for job in launched["jobs"]:
            with pytest.raises(ValueError):
                test_server.session_manager.get_session(job["session_id"])

        collected = await test_server._collect_batch_payload(launched["batch_id"], "candidates", indices=[1])
        assert collected["success"]
        _set_tool_auth_context()
        execute = (await test_server.mcp.get_tool("execute_test_code")).fn
        result = json.loads(
            await execute(
                ctx=SimpleNamespace(session_id=None),
                execution_session_id=collected["execution_session_id"],
                code="assert list(candidates) == [1]\nassert candidates[1]['value'].tolist() == [5]\nprint('usable')",
            )
        )
        assert result["success"]
        assert result["stdout"].strip() == "usable"
    finally:
        _clear_tool_auth_context()
        await test_server.session_manager.aclose_session(parent_id)


async def test_batch_collection_can_retry_after_real_parent_background_job(test_server, monkeypatch):
    monkeypatch.setattr(test_server.server_config, "allow_unsafe_batch_exports", True)
    parent_id = test_server.session_manager.create_session(
        data={}, user_identity=TOOL_USER_IDENTITY, user_token=TOOL_USER_TOKEN, token_claims=TOOL_TOKEN_CLAIMS
    )
    parent = test_server.session_manager.get_session(parent_id)
    try:
        launched = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="candidate = {value}\nresult = value",
            inputs=[{"value": 9}],
            timeout=30,
            result_variable="result",
            export_variable="candidate",
        )
        await asyncio.gather(*(test_server._parallel_jobs[job["job_id"]]["task"] for job in launched["jobs"]))
        background = await test_server.session_manager.start_background_execution_for_session(
            session_id=parent_id, code="import time\ntime.sleep(0.5)", timeout=10
        )
        busy = await test_server._collect_batch_payload(launched["batch_id"], "candidates")
        assert busy["reason"] == "parent_busy"
        assert busy["job_id"] == background["job_id"]
        assert (await test_server._check_batch_payload(launched["batch_id"]))["collection"]["staged_indices"] == [0]
        final_job = await test_server.session_manager.await_background_job(background["job_id"])
        assert final_job is not None and final_job["status"] == "completed"
        collected = await test_server._collect_batch_payload(launched["batch_id"], "candidates")
        assert collected["success"]
        result = await test_server.execute_code_with_session("assert candidates == {0: {9}}", 10, parent_id)
        assert result.success
    finally:
        await test_server.session_manager.aclose_session(parent_id)


@pytest.mark.asyncio
async def test_inspect_session_payload_reports_namespace(test_server):
    session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )
    try:
        result = await test_server.execute_code_with_session("value = {'ok': True}", timeout=10, session_id=session_id)
        assert result.success

        payload = await test_server._inspect_session_payload(session_id)
        assert payload["session_id"] == session_id
        assert payload["status"] == "idle"
        assert "value" in payload["namespace"]
        assert payload["namespace"]["value"]["type"] == "dict"
        assert "ok" in payload["namespace"]["value"]["repr"]
    finally:
        test_server.session_manager.close_session(session_id)


@pytest.mark.asyncio
async def test_inspect_session_payload_reports_running_background_job(test_server, monkeypatch):
    session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )

    async def unexpected_namespace_probe(*args, **kwargs):
        pytest.fail("busy sessions must not be probed for their namespace")

    monkeypatch.setattr(test_server.session_manager, "_get_running_job_for_session", lambda _session_id: "j_1")
    monkeypatch.setattr(test_server.session_manager, "execute_code_for_session", unexpected_namespace_probe)

    try:
        payload = await test_server._inspect_session_payload(session_id)
        assert payload == {
            "session_id": session_id,
            "status": "busy",
            "job_id": "j_1",
            "job_status": "running",
            "namespace": {},
            "namespace_error": "Session busy — job j_1 is still running",
        }
    finally:
        test_server.session_manager.close_session(session_id)


@pytest.mark.asyncio
async def test_inspect_session_payload_reports_namespace_probe_error(test_server, monkeypatch):
    session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )

    async def failed_namespace_probe(*args, **kwargs):
        return "", "Namespace probe failed", False, [], []

    monkeypatch.setattr(test_server.session_manager, "execute_code_for_session", failed_namespace_probe)

    try:
        payload = await test_server._inspect_session_payload(session_id)
        assert payload == {
            "session_id": session_id,
            "status": "idle",
            "job_id": None,
            "job_status": None,
            "namespace": {},
            "namespace_error": "Namespace probe failed",
        }
    finally:
        test_server.session_manager.close_session(session_id)


@pytest.mark.asyncio
async def test_parallel_execute_for_session_returns_results(test_server):
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )
    parent = test_server.session_manager.get_session(parent_session_id)

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="result = {'double': value * 2}",
            inputs=[{"value": 2}, {"value": 3}],
            timeout=20,
            result_variable="result",
        )

        batch_id = payload["batch_id"]
        for _ in range(MAX_POLL_ATTEMPTS):
            status = await test_server._check_batch_payload(batch_id)
            if status["status"] != "running":
                break
            await asyncio.sleep(0.1)

        assert status["status"] == "completed"
        assert status["completed"] == 2
        assert status["failed"] == 0

        results_by_input = {job["input_index"]: job.get("result") for job in status["jobs"]}
        assert results_by_input[0]["double"] == 4
        assert results_by_input[1]["double"] == 6

        for job in status["jobs"]:
            assert "tool_calls" not in job["execution"]
            with pytest.raises(ValueError):
                test_server.session_manager.get_session(job["session_id"])
    finally:
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_future", [False, True])
@pytest.mark.parametrize(
    "prologue",
    [
        '"""module docs"""\nfrom __future__ import annotations\n',
        '"λ docs"; from __future__ import (annotations,);\n',
    ],
)
async def test_parallel_inputs_preserve_future_imports(test_server, parent_future, prologue):
    parent_id = test_server.session_manager.create_session(
        data={}, user_identity="test_user", user_token="test-token", token_claims={}
    )
    parent = test_server.session_manager.get_session(parent_id)
    code = prologue + (
        "try:\n    current_value = value\nexcept NameError:\n    current_value = 7\n"
        "def label(argument: Missing): pass\n"
        "assert current_value != 0\n"
        "result = {'value': current_value, 'annotation': label.__annotations__['argument']}"
    )
    try:
        if parent_future:
            initial = await test_server.execute_code_with_session(
                "from __future__ import barry_as_FLUFL", timeout=10, session_id=parent_id
            )
            assert initial.success is True, initial.error
        launched = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code=code,
            inputs=[{}, {"value": 3}],
            timeout=20,
            result_variable="result",
        )
        await asyncio.gather(*(test_server._parallel_jobs[job["job_id"]]["task"] for job in launched["jobs"]))
        status = await test_server._check_batch_payload(launched["batch_id"])

        assert status["jobs"][0]["status"] == "completed", status["jobs"][0].get("execution")
        assert status["jobs"][0]["result"] == {"value": 7, "annotation": "Missing"}
        assert status["jobs"][1]["status"] == "completed", status["jobs"][1].get("execution")
        assert status["jobs"][1]["result"] == {"value": 3, "annotation": "Missing"}
        assert status["status"] == "completed"
    finally:
        await test_server.session_manager.aclose_session(parent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["", " \n\t"])
async def test_parallel_inputs_preserve_blank_templates(test_server, code):
    parent_id = test_server.session_manager.create_session(
        data={}, user_identity="test_user", user_token="test-token", token_claims={}
    )
    parent = test_server.session_manager.get_session(parent_id)
    try:
        launched = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code=code,
            inputs=[{"result": 3}],
            timeout=20,
            result_variable="result",
        )
        await asyncio.gather(*(test_server._parallel_jobs[job["job_id"]]["task"] for job in launched["jobs"]))
        status = await test_server._check_batch_payload(launched["batch_id"])

        assert status["jobs"][0]["status"] == "completed", status["jobs"][0].get("execution")
        assert status["jobs"][0]["result"] == 3
    finally:
        await test_server.session_manager.aclose_session(parent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,input_values,error",
    [
        ("value = 1\nfrom __future__ import annotations\ncandidate = value", {"value": 3}, "SyntaxError"),
        ("from __future__ import annotations\nimport os\nos.listdir('.')", {"value": 3}, "not allowed"),
        ("from __future__ import annotations\ncandidate = value", {"value": "/etc/private.csv"}, "outside the allowed"),
    ],
)
async def test_parallel_future_bindings_preserve_validation(test_server, monkeypatch, code, input_values, error):
    monkeypatch.setattr(test_server.server_config, "allow_unsafe_batch_exports", True)
    parent_id = test_server.session_manager.create_session(
        data={}, user_identity="test_user", user_token="test-token", token_claims={}
    )
    parent = test_server.session_manager.get_session(parent_id)
    try:
        launched = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code=code,
            inputs=[input_values],
            timeout=20,
            result_variable="candidate",
            export_variable="candidate",
        )
        await asyncio.gather(*(test_server._parallel_jobs[job["job_id"]]["task"] for job in launched["jobs"]))
        status = await test_server._check_batch_payload(launched["batch_id"])

        assert status["failed"] == 1
        assert status["completed"] == 0
        assert status["jobs"][0]["status"] == "failed"
        assert error in status["jobs"][0]["execution"]["error"]
        assert status["jobs"][0]["export"] == {"status": "skipped", "reason": "execution_failed"}
    finally:
        await test_server.session_manager.aclose_session(parent_id)


@pytest.mark.asyncio
async def test_parallel_execute_cancellation(test_server):
    """Cancel a running batch and assert all jobs are cancelled and sessions closed."""
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )
    parent = test_server.session_manager.get_session(parent_session_id)

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="import time; time.sleep(30)",
            inputs=[{"x": 1}, {"x": 2}],
            timeout=60,
            result_variable="",
        )
        batch_id = payload["batch_id"]
        job_session_ids = [job["session_id"] for job in payload["jobs"]]

        # Give tasks a moment to start before cancelling.
        await asyncio.sleep(0.5)

        cancel_result = await test_server._cancel_batch_payload(batch_id)

        assert cancel_result["running"] == 0
        for job in cancel_result["jobs"]:
            assert job["status"] in {"cancelled", "failed"}

        # All child sessions should be closed after cancellation.
        for session_id in job_session_ids:
            with pytest.raises(ValueError):
                test_server.session_manager.get_session(session_id)
    finally:
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_parallel_execute_job_failure_partial_failure(test_server):
    """A failing job in a batch produces a partial_failure aggregate status."""
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )
    parent = test_server.session_manager.get_session(parent_session_id)

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code=("if value == 0:\n    raise RuntimeError('intentional failure')\nresult = value * 2"),
            inputs=[{"value": 0}, {"value": 3}],
            timeout=20,
            result_variable="result",
        )

        batch_id = payload["batch_id"]
        for _ in range(MAX_POLL_ATTEMPTS):
            status = await test_server._check_batch_payload(batch_id)
            if status["status"] != "running":
                break
            await asyncio.sleep(0.1)

        assert status["status"] == "partial_failure"
        assert status["failed"] == 1
        assert status["completed"] == 1

        # Child sessions should be cleaned up after the batch finishes.
        for job in status["jobs"]:
            with pytest.raises(ValueError):
                test_server.session_manager.get_session(job["session_id"])
    finally:
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_parallel_execute_invalid_input_key_leaves_no_orphans(test_server):
    """An invalid input key should raise before creating any sessions or batch state."""
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity="test_user",
        user_token="test-token",
        token_claims={},
    )
    parent = test_server.session_manager.get_session(parent_session_id)
    sessions_before = {s["session_id"] for s in test_server.session_manager.list_sessions()}
    batches_before = set(test_server._parallel_batches.keys())

    try:
        with pytest.raises(ValueError, match="inputs\\[1\\]"):
            await test_server._parallel_execute_for_session(
                parent_session=parent,
                code="result = x",
                inputs=[{"x": 1}, {"not-an-identifier": 2}],
                timeout=10,
                result_variable="result",
            )

        # No new sessions or batch state should have been created.
        sessions_after = {s["session_id"] for s in test_server.session_manager.list_sessions()}
        assert sessions_after == sessions_before
        assert set(test_server._parallel_batches.keys()) == batches_before
    finally:
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_check_batch_tool_returns_results(test_server):
    """The registered check_batch MCP tool must return batch results.

    Regression test: the tool resolves the owning session from the
    ``_check_batch_payload`` result, so omitting ``parent_session_id`` from that
    payload made every call fail with a spurious 404. The other tests in this
    module call ``_check_batch_payload`` directly and cannot catch that.
    """
    _set_tool_auth_context()
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity=TOOL_USER_IDENTITY,
        user_token=TOOL_USER_TOKEN,
        token_claims=TOOL_TOKEN_CLAIMS,
    )
    parent = test_server.session_manager.get_session(parent_session_id)
    check_batch = (await test_server.mcp.get_tool("test_check_batch")).fn

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="result = {'double': value * 2}",
            inputs=[{"value": 2}, {"value": 3}],
            timeout=20,
            result_variable="result",
        )
        batch_id = payload["batch_id"]

        for _ in range(MAX_POLL_ATTEMPTS):
            _set_tool_auth_context()
            status = json.loads(await check_batch(None, batch_id))
            assert status.get("success") is not False, f"check_batch failed: {status.get('error')}"
            if status["status"] != "running":
                break
            await asyncio.sleep(0.1)

        assert status["status"] == "completed"
        assert status["completed"] == 2
        assert status["failed"] == 0
        assert status["parent_session_id"] == parent_session_id

        results_by_input = {job["input_index"]: job.get("result") for job in status["jobs"]}
        assert results_by_input[0]["double"] == 4
        assert results_by_input[1]["double"] == 6
    finally:
        _clear_tool_auth_context()
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_check_job_directs_parallel_jobs_to_check_batch(test_server):
    """check_job must identify the batch polling tool for an owned parallel job."""
    _set_tool_auth_context()
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity=TOOL_USER_IDENTITY,
        user_token=TOOL_USER_TOKEN,
        token_claims=TOOL_TOKEN_CLAIMS,
    )
    parent = test_server.session_manager.get_session(parent_session_id)
    check_job = (await test_server.mcp.get_tool("test_check_job")).fn
    batch_id = None

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="import time\ntime.sleep(30)\nresult = value",
            inputs=[{"value": 1}],
            timeout=60,
            result_variable="result",
        )
        batch_id = payload["batch_id"]
        job_id = payload["jobs"][0]["job_id"]

        _set_tool_auth_context()
        status = json.loads(await check_job(None, job_id))

        assert status["success"] is False
        assert batch_id in status["error"]
        assert f"test_check_batch(batch_id='{batch_id}')" in status["error"]
    finally:
        if batch_id in test_server._parallel_batches:
            await test_server._cancel_batch_payload(batch_id)
        _clear_tool_auth_context()
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_check_job_does_not_reveal_parallel_batch_to_other_users(test_server):
    """Parallel job guidance must preserve the existing no-existence-probing behavior."""
    _set_tool_auth_context()
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity=TOOL_USER_IDENTITY,
        user_token=TOOL_USER_TOKEN,
        token_claims=TOOL_TOKEN_CLAIMS,
    )
    parent = test_server.session_manager.get_session(parent_session_id)
    check_job = (await test_server.mcp.get_tool("test_check_job")).fn
    batch_id = None

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="import time\ntime.sleep(30)\nresult = value",
            inputs=[{"value": 1}],
            timeout=60,
            result_variable="result",
        )
        batch_id = payload["batch_id"]
        job_id = payload["jobs"][0]["job_id"]

        set_current_user_identity("other-user-oid@other-tenant-id")
        status = json.loads(await check_job(None, job_id))

        assert status == {"success": False, "error": f"Job {job_id} not found"}
        assert batch_id not in status["error"]
    finally:
        if batch_id in test_server._parallel_batches:
            await test_server._cancel_batch_payload(batch_id)
        _clear_tool_auth_context()
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_cancel_batch_tool_cancels_running_batch(test_server):
    """The registered cancel_batch MCP tool must cancel a running batch."""
    _set_tool_auth_context()
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity=TOOL_USER_IDENTITY,
        user_token=TOOL_USER_TOKEN,
        token_claims=TOOL_TOKEN_CLAIMS,
    )
    parent = test_server.session_manager.get_session(parent_session_id)
    cancel_batch = (await test_server.mcp.get_tool("test_cancel_batch")).fn

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="import time\ntime.sleep(30)\nresult = value",
            inputs=[{"value": 1}, {"value": 2}],
            timeout=60,
            result_variable="result",
        )

        # Give tasks a moment to start before cancelling.
        await asyncio.sleep(0.5)

        _set_tool_auth_context()
        status = json.loads(await cancel_batch(None, payload["batch_id"]))

        assert status.get("success") is not False, f"cancel_batch failed: {status.get('error')}"
        assert status["running"] == 0
        for job in status["jobs"]:
            assert job["status"] in {"cancelled", "failed"}
    finally:
        _clear_tool_auth_context()
        test_server.session_manager.close_session(parent_session_id)


@pytest.mark.asyncio
async def test_check_batch_tool_rejects_other_users_without_discarding_results(test_server):
    """An unauthorized check_batch call must not consume the owner's batch.

    Building a status payload retires a terminal batch (closing child sessions
    and pruning the registries), so authorization has to be settled before the
    payload is built. Otherwise anyone reaching the tool with a batch id could
    destroy results they are not allowed to read.
    """
    _set_tool_auth_context()
    parent_session_id = test_server.session_manager.create_session(
        data={},
        user_identity=TOOL_USER_IDENTITY,
        user_token=TOOL_USER_TOKEN,
        token_claims=TOOL_TOKEN_CLAIMS,
    )
    parent = test_server.session_manager.get_session(parent_session_id)
    check_batch = (await test_server.mcp.get_tool("test_check_batch")).fn

    try:
        payload = await test_server._parallel_execute_for_session(
            parent_session=parent,
            code="result = {'double': value * 2}",
            inputs=[{"value": 2}, {"value": 3}],
            timeout=20,
            result_variable="result",
        )
        batch_id = payload["batch_id"]
        job_ids = [job["job_id"] for job in payload["jobs"]]

        # Wait for the jobs to finish by reading job state directly: polling via
        # _check_batch_payload would itself retire the batch.
        for _ in range(MAX_POLL_ATTEMPTS):
            if all(test_server._parallel_jobs[job_id]["status"] != "running" for job_id in job_ids):
                break
            await asyncio.sleep(0.1)

        # A caller from a different tenant/user must be refused.
        set_current_user_identity("other-user-oid@other-tenant-id")
        set_current_request_token("other-user-token")
        set_current_token_claims({"oid": "other-user-oid", "tid": "other-tenant-id"})

        denied = json.loads(await check_batch(None, batch_id))
        assert denied.get("success") is False
        assert "Not authorized" in denied["error"]

        # The rightful owner can still retrieve the results.
        _set_tool_auth_context()
        status = json.loads(await check_batch(None, batch_id))

        assert status.get("success") is not False, f"owner lost access to the batch: {status.get('error')}"
        assert status["status"] == "completed"
        assert status["completed"] == 2
    finally:
        _clear_tool_auth_context()
        test_server.session_manager.close_session(parent_session_id)
