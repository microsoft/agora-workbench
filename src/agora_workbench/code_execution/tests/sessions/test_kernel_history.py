"""Kernel execution must not automatically persist code in IPython history."""

import json
import queue
import sys
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from jupyter_client import AsyncKernelManager
from jupyter_client.kernelspec import KernelSpecManager
import pytest

from ...sessions import manager as manager_module
from ...sessions import SessionManager


@pytest.mark.unit
@pytest.mark.parametrize("execution_mode", ["foreground", "background", "promoted"])
async def test_execution_requests_disable_history_and_do_not_embed_tokens(tmp_path, monkeypatch, execution_mode):
    monkeypatch.setattr(manager_module, "_OUTPUTS_BASE_DIR", tmp_path)
    manager = SessionManager()
    session_id = manager.create_session({}, "user", "request-token-canary", {})
    kc = MagicMock()
    kc.execute.return_value = "history-message"
    kc.get_iopub_msg = AsyncMock(
        side_effect=[
            {
                "msg_type": "status",
                "parent_header": {"msg_id": "history-message"},
                "content": {"execution_state": "idle"},
            },
            queue.Empty,
        ]
    )
    kc.get_shell_msg = AsyncMock(
        return_value={
            "msg_type": "execute_reply",
            "parent_header": {"msg_id": "history-message"},
            "content": {"status": "ok"},
        }
    )
    monkeypatch.setattr(manager, "_get_or_create_kernel", AsyncMock(return_value=(MagicMock(), kc)))

    try:
        if execution_mode == "background":
            result = await manager.start_background_execution_for_session(session_id, "value = 42", timeout=5)
            job = manager._background_jobs[result["job_id"]]
            assert job.task is not None
            await job.task
            assert job.status == "completed"
        elif execution_mode == "promoted":
            result = await manager.start_promoted_execution_for_session(
                session_id, "value = 42", timeout=5, promotion_threshold_s=1
            )
            assert isinstance(result, tuple) and result[2] is True
        else:
            result = await manager.execute_code_for_session(session_id, "value = 42", timeout=5)
            assert result[2] is True

        kc.execute.assert_called_once()
        assert kc.execute.call_args.kwargs["store_history"] is False
        code = kc.execute.call_args.args[0]
        assert "value = 42" in code
        assert "request-token-canary" not in code
        assert "USER_ASSERTION_TOKEN" not in code
    finally:
        await manager.aclose_all_sessions()


@pytest.mark.integration
async def test_real_kernels_do_not_open_or_write_shared_history(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_module, "_OUTPUTS_BASE_DIR", tmp_path / "outputs")
    kernel_dir = tmp_path / "kernels" / "history-test"
    kernel_dir.mkdir(parents=True)
    (kernel_dir / "kernel.json").write_text(
        json.dumps(
            {
                "argv": [sys.executable, "-m", "ipykernel_launcher", "-f", "{connection_file}"],
                "display_name": "History regression kernel",
                "language": "python",
            }
        )
    )
    history_path = tmp_path / "shared-history.sqlite"
    ipython_dir = tmp_path / "ipython"
    profile_dir = ipython_dir / "profile_default"
    profile_dir.mkdir(parents=True)
    (profile_dir / "ipython_kernel_config.py").write_text(
        f"c = get_config()\nc.HistoryManager.enabled = True\nc.HistoryManager.hist_file = {str(history_path)!r}\n"
    )
    specs = KernelSpecManager(kernel_dirs=[str(kernel_dir.parent)], ensure_native_kernel=False)

    def create_kernel_manager(**kwargs):
        return AsyncKernelManager(
            **kwargs,
            kernel_spec_manager=specs,
            connection_file=str(tmp_path / f"connection-{uuid4().hex}.json"),
        )

    monkeypatch.setattr(manager_module, "AsyncKernelManager", create_kernel_manager)
    manager = SessionManager(kernel_name="history-test")
    manager.configure_kernel_environment({"HOME": str(tmp_path), "IPYTHONDIR": str(ipython_dir)})

    try:
        for owner in ("first-user", "second-user"):
            session_id = manager.create_session({}, owner, f"{owner}-token-canary", {})
            stdout, stderr, success, _, _ = await manager.execute_code_for_session(
                session_id,
                "assert get_ipython().history_manager.enabled is False\n"
                "assert list(get_ipython().history_manager.get_tail(10, include_latest=True)) == []\n"
                "assert 'USER_ASSERTION_TOKEN' not in __import__('os').environ\n"
                "value = 40\nprint(value)",
                timeout=20,
            )
            assert success, stderr
            assert stdout.strip() == "40"
            stdout, stderr, success, _, _ = await manager.execute_code_for_session(
                session_id, "value += 2\nvalue", timeout=20
            )
            assert success, stderr
            assert stdout.strip() == "42"

            _, kc = manager._kernels[session_id]
            reply = await kc.execute_interactive(
                "history_canary = 'explicit-history-request-canary'",
                store_history=True,
                allow_stdin=False,
                timeout=20,
                output_hook=lambda _message: None,
            )
            assert reply["content"]["status"] == "ok"
            assert not history_path.exists()
            assert not list(ipython_dir.rglob("history.sqlite*"))
    finally:
        await manager.aclose_all_sessions()

    assert not history_path.exists()
    assert not list(ipython_dir.rglob("history.sqlite*"))
