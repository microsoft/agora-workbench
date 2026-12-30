"""Tests for the public ``CodeExecutionServer.warm`` API."""

import asyncio
import json
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from .. import AssetSpec, CodeExecutionServer, ServerConfig, SidecarConfig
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


@pytest.fixture
def environment_server(tmp_path):
    server = _make_server()
    server.server_config.build_dir = tmp_path / "environment"
    server.server_config.assets = [AssetSpec(name="model", source=str(tmp_path / "model"), destination="model")]

    async def build(config):
        python = config.get_python_path()
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("")
        (config.get_build_dir() / ".env_build_complete").touch()

    server._build_environment = AsyncMock(side_effect=build)
    server._register_kernel = AsyncMock()
    return server


class TestServerWarm:
    async def test_warm_and_startup_share_complete_initialization(self, environment_server, monkeypatch):
        from .. import asset_provisioner, code_execution

        server = environment_server
        build_entered, build_release = asyncio.Event(), asyncio.Event()
        probe_entered, assets_entered, assets_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        probe_release = threading.Event()
        assets_complete = False
        create_environment = server._build_environment.side_effect
        loop = asyncio.get_running_loop()

        async def build(config):
            build_entered.set()
            await build_release.wait()
            await create_environment(config)

        def probe(interpreter):
            loop.call_soon_threadsafe(probe_entered.set)
            assert probe_release.wait(10)
            return {"os": {"popen"}}

        async def provision(config):
            nonlocal assets_complete
            assets_entered.set()
            await assets_release.wait()
            assets_complete = True

        async def register(**kwargs):
            assert server._environment_ready and assets_complete
            assert server._kernel_wildcard_exports == {"os": {"popen"}}

        server._build_environment.side_effect = build
        server._register_kernel.side_effect = register
        server._sidecar_manager.start_all = AsyncMock()
        server._initialize_tool_search_backends = AsyncMock()
        server.activity_publisher.start = AsyncMock()
        monkeypatch.setenv("MCP_ASSET_CACHE_DIR", str(server.server_config.get_cache_dir()))
        probe_mock = MagicMock(side_effect=probe)
        provision_mock = AsyncMock(side_effect=provision)
        monkeypatch.setattr(code_execution, "_read_kernel_wildcard_exports", probe_mock)
        monkeypatch.setattr(asset_provisioner, "provision_assets", provision_mock)
        tasks = [asyncio.create_task(server.warm())]
        try:
            await asyncio.wait_for(build_entered.wait(), timeout=5)
            startup_entered = asyncio.Event()

            async def startup():
                startup_entered.set()
                await server._startup()

            tasks.append(asyncio.create_task(startup()))
            await asyncio.wait_for(startup_entered.wait(), timeout=5)
            assert server._build_environment.await_count == 1
            assert not server._environment_ready
            build_release.set()
            await asyncio.wait_for(probe_entered.wait(), timeout=5)
            assert not server._environment_ready
            server._register_kernel.assert_not_awaited()
            server._sidecar_manager.start_all.assert_not_awaited()
            provision_mock.assert_not_awaited()
            probe_release.set()
            await asyncio.wait_for(assets_entered.wait(), timeout=5)
            assert not server._environment_ready
            assert server._kernel_wildcard_exports == {}
            server._register_kernel.assert_not_awaited()
            server._sidecar_manager.start_all.assert_not_awaited()
            assets_release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
            await server._ensure_environment()
            server._build_environment.assert_awaited_once_with(server.server_config)
            probe_mock.assert_called_once_with(str(server.server_config.get_python_path()))
            provision_mock.assert_awaited_once_with(server.server_config)
            assert server._register_kernel.await_count == 2
            server._sidecar_manager.start_all.assert_awaited_once_with()
        finally:
            build_release.set()
            probe_release.set()
            assets_release.set()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)

    @pytest.mark.parametrize("stage", ["probe", "assets"])
    async def test_cancelled_initialization_retries_before_registering(self, environment_server, monkeypatch, stage):
        from .. import asset_provisioner, code_execution

        server = environment_server
        entered, probe_finished, assets_release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        probe_release = threading.Event()
        assets_complete = False
        loop = asyncio.get_running_loop()

        def probe(interpreter):
            if stage == "probe" and probe_mock.call_count == 1:
                loop.call_soon_threadsafe(entered.set)
                try:
                    assert probe_release.wait(10)
                finally:
                    loop.call_soon_threadsafe(probe_finished.set)
            return {"os": {"popen"}}

        async def provision(config):
            nonlocal assets_complete
            if stage == "assets" and provision_mock.await_count == 1:
                entered.set()
                await assets_release.wait()
            assets_complete = True

        async def register(**kwargs):
            assert server._environment_ready and assets_complete

        server._register_kernel.side_effect = register
        probe_mock = MagicMock(side_effect=probe)
        provision_mock = AsyncMock(side_effect=provision)
        monkeypatch.setattr(code_execution, "_read_kernel_wildcard_exports", probe_mock)
        monkeypatch.setattr(asset_provisioner, "provision_assets", provision_mock)
        initializing = asyncio.create_task(server._ensure_environment())
        retrying = None
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            initializing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await initializing
            assert not server._environment_ready
            assert server._kernel_wildcard_exports == {}
            assert not assets_complete
            server._register_kernel.assert_not_awaited()
            retry_entered = asyncio.Event()

            async def retry():
                retry_entered.set()
                await server.warm()

            retrying = asyncio.create_task(retry())
            await asyncio.wait_for(retry_entered.wait(), timeout=5)
            assert probe_mock.call_count == 1
            if stage == "probe":
                assert not retrying.done()
                assert not server._environment_ready
            probe_release.set()
            if stage == "probe":
                await asyncio.wait_for(probe_finished.wait(), timeout=5)
            await asyncio.wait_for(retrying, timeout=5)
            assert server._environment_ready
            assert server._kernel_wildcard_exports == {"os": {"popen"}}
            assert probe_mock.call_count == 1
            assert provision_mock.await_count == (1 if stage == "probe" else 2)
            server._build_environment.assert_awaited_once_with(server.server_config)
            server._register_kernel.assert_awaited_once_with(kernel_name=server.kernel_name)
        finally:
            probe_release.set()
            assets_release.set()
            initializing.cancel()
            await asyncio.gather(initializing, return_exceptions=True)
            if retrying is not None:
                await asyncio.wait_for(asyncio.gather(retrying, return_exceptions=True), timeout=10)

    async def test_failed_probe_can_retry(self, environment_server, monkeypatch):
        from .. import code_execution

        server = environment_server
        server.server_config.assets = []
        probe = MagicMock(side_effect=[RuntimeError("probe failed"), {"os": {"popen"}}])
        monkeypatch.setattr(code_execution, "_read_kernel_wildcard_exports", probe)
        with pytest.raises(RuntimeError, match="probe failed"):
            await server._ensure_environment()
        assert not server._environment_ready
        await server._ensure_environment()
        assert server._environment_ready
        assert server._kernel_wildcard_exports == {"os": {"popen"}}
        assert probe.call_count == 2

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

        monkeypatch.setattr(ServerConfig, "get_python_path", lambda self: Path(sys.executable))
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
