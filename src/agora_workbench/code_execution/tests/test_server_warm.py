"""Tests for the public ``CodeExecutionServer.warm`` API."""

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from .. import CodeExecutionServer, ServerConfig, SidecarConfig
from ..auth import create_noop_auth_config


def _make_server(name: str = "test_warm") -> CodeExecutionServer:
    config = ServerConfig(
        name=name,
        description="Test environment",
        type="uv",
        dependency_file="# empty",
    )
    return CodeExecutionServer(
        server_config=config,
        auth_config=create_noop_auth_config(),
    )


class TestServerWarm:
    async def test_export_initialization_does_not_block_validation_or_event_loop(self, monkeypatch):
        from .. import code_execution

        server = _make_server()
        server._build_environment = AsyncMock()
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def probe(interpreter):
            assert interpreter == str(server.server_config.get_python_path())
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return {"os": {"popen"}}

        monkeypatch.setattr(code_execution, "_read_kernel_wildcard_exports", probe)
        initializing = asyncio.create_task(server._ensure_environment())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            assert not initializing.done()
            assert server.validate_code("print('ready')") == (True, None)
            release.set()
            await initializing
            assert server._kernel_wildcard_exports == {"os": {"popen"}}
        finally:
            release.set()
            await initializing

    async def test_export_probe_failure_is_conservative(self, monkeypatch):
        from .. import code_execution

        server = _make_server()
        server._build_environment = AsyncMock()
        monkeypatch.setattr(code_execution, "_read_kernel_wildcard_exports", lambda interpreter: None)
        await server._ensure_environment()
        assert server._kernel_wildcard_exports == {}

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_warm_prepares_environment_and_registers_kernel(self):
        server = _make_server()
        server._ensure_environment = AsyncMock()
        server._register_kernel = AsyncMock()

        result = await server.warm()

        assert result is None
        server._ensure_environment.assert_awaited_once_with()
        server._register_kernel.assert_awaited_once_with(kernel_name="tools-py-test_warm")

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_startup_configures_only_framework_kernel_environment(self, monkeypatch: pytest.MonkeyPatch):
        server = _make_server()
        server.server_config.sidecars = [
            SidecarConfig(
                name="model",
                command=["-m", "model_service"],
                url_env_var="MODEL_SERVICE_URL",
                port=9100,
            )
        ]
        monkeypatch.delenv("MCP_ASSET_CACHE_DIR", raising=False)
        server._ensure_environment = AsyncMock()
        server._sidecar_manager.start_all = AsyncMock()
        server._register_kernel = AsyncMock()
        server._initialize_tool_search_backends = AsyncMock()
        server.activity_publisher.start = AsyncMock()

        await server._startup()

        assert server.session_manager._kernel_environment == {
            "MCP_ASSET_CACHE_DIR": str(server.server_config.get_cache_dir()),
            "MODEL_SERVICE_URL": "http://127.0.0.1:9100",
        }

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_incomplete_uv_environment_is_rebuilt(self, tmp_path: Path):
        build_dir = tmp_path / "uv"
        python_path = build_dir / "bin" / "python"
        python_path.parent.mkdir(parents=True)
        python_path.write_text("")
        config = ServerConfig(
            name="incomplete",
            description="Incomplete environment",
            type="uv",
            dependency_file="# empty",
            build_dir=build_dir,
            auto_build=True,
        )
        server = CodeExecutionServer(
            server_config=config,
            auth_config=create_noop_auth_config(),
        )
        server._build_environment = AsyncMock()

        await server._ensure_environment()

        server._build_environment.assert_awaited_once_with(config)
        assert server._python_executable == python_path

    @pytest.mark.unit
    def test_servers_use_distinct_kernel_names(self):
        alpha = _make_server("alpha")
        beta = _make_server("beta")

        assert alpha.kernel_name == "tools-py-alpha"
        assert beta.kernel_name == "tools-py-beta"
        assert alpha.session_manager.kernel_name == alpha.kernel_name
        assert beta.session_manager.kernel_name == beta.kernel_name

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_registration_check_honors_jupyter_data_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        server = _make_server()
        server._python_executable = Path("/env/bin/python")
        kernel_dir = tmp_path / "kernels" / server.kernel_name
        kernel_dir.mkdir(parents=True)
        (kernel_dir / "kernel.json").write_text(
            json.dumps(
                {
                    "argv": [str(server._python_executable), "-m", "ipykernel_launcher", "-f", "{connection_file}"],
                    "display_name": "Python (test_warm)",
                    "language": "python",
                }
            )
        )
        monkeypatch.setenv("JUPYTER_DATA_DIR", str(tmp_path))

        with patch("agora_workbench.code_execution.server.subprocess.run") as mock_run:
            await server._register_kernel(server.kernel_name)

        mock_run.assert_not_called()
