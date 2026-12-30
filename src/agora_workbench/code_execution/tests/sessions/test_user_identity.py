"""Tests for user identity propagation through sessions."""

import asyncio
import queue
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ...sessions import Session, SessionConfig, SessionManager
from ...sessions.network_isolation import SeccompKernelEnvironment


class TestUserIdentityInSessions:
    """Test user identity support in session management."""

    def test_session_with_user_identity(self):
        """Test creating a session with user identity."""
        session = Session(
            session_id="test-123",
            data={"test": "data"},
            session_type="test",
            user_identity="user@example.com",
            user_token="test-token",
            token_claims={},
        )

        assert session.user_identity == "user@example.com"
        assert session.session_id == "test-123"

    def test_session_info_includes_user_identity(self):
        """Test that get_info() includes user identity."""
        session = Session(
            session_id="test-789",
            data={"test": "data"},
            session_type="test",
            user_identity="admin@example.com",
            user_token="test-token",
            token_claims={},
        )

        info = session.get_info()
        assert "user_identity" in info
        assert info["user_identity"] == "admin@example.com"

    def test_session_manager_create_with_user_identity(self):
        """Test SessionManager creates session with user identity."""
        manager = SessionManager()

        session_id = manager.create_session(
            data={"test": "data"},
            user_identity="user1@example.com",
            user_token="test-token",
            metadata={"source": "test"},
            token_claims={},
        )

        session = manager.get_session(session_id)
        assert session.user_identity == "user1@example.com"

    def test_multiple_sessions_different_users(self):
        """Test creating multiple sessions with different user identities."""
        manager = SessionManager()

        session_id_1 = manager.create_session(
            data={"user": 1}, user_identity="user1@example.com", user_token="test-token", token_claims={}
        )
        session_id_2 = manager.create_session(
            data={"user": 2}, user_identity="user2@example.com", user_token="test-token", token_claims={}
        )
        session_id_3 = manager.create_session(
            data={"user": 3}, user_identity="user1@example.com", user_token="test-token", token_claims={}
        )

        session_1 = manager.get_session(session_id_1)
        session_2 = manager.get_session(session_id_2)
        session_3 = manager.get_session(session_id_3)

        assert session_1.user_identity == "user1@example.com"
        assert session_2.user_identity == "user2@example.com"
        assert session_3.user_identity == "user1@example.com"

    def test_session_user_identity_persists(self):
        """Test that user identity persists across session retrieval."""
        manager = SessionManager()

        session_id = manager.create_session(
            data={"initial": "data"},
            user_identity="persistent@example.com",
            user_token="test-token",
            token_claims={},
        )

        # Retrieve session multiple times
        session_1 = manager.get_session(session_id)
        session_2 = manager.get_session(session_id)

        assert session_1.user_identity == "persistent@example.com"
        assert session_2.user_identity == "persistent@example.com"


class TestUserTokenKernelPropagation:
    """Test that user token and identity are propagated to the Jupyter kernel."""

    def _make_mock_kernel(self):
        """Create a mock kernel manager and client pair."""
        km = MagicMock()
        km.kernel_spec.argv = ["/usr/bin/python"]
        km.kernel_spec.metadata = {}
        km.start_kernel = AsyncMock()
        km.interrupt_kernel = MagicMock()
        km.shutdown_kernel = AsyncMock()
        km.cleanup_resources = AsyncMock()

        kc = MagicMock()
        kc.start_channels = MagicMock()
        kc.wait_for_ready = AsyncMock()
        kc.stop_channels = MagicMock()
        kc.execute.return_value = "bootstrap"
        kc.get_shell_msg = AsyncMock(
            return_value={"parent_header": {"msg_id": "bootstrap"}, "content": {"status": "ok"}}
        )

        km.client = MagicMock(return_value=kc)
        return km, kc

    @pytest.mark.asyncio
    async def test_configured_kernel_name_is_used(self):
        manager = SessionManager(kernel_name="tools-py-alpha")
        manager.create_session({}, "user", "token", {}, session_id="sess-kernel-name")
        km, kc = self._make_mock_kernel()

        with patch(
            "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
            return_value=km,
        ) as mock_kernel_manager:
            await manager._get_or_create_kernel("sess-kernel-name")

        mock_kernel_manager.assert_called_once_with(kernel_name="tools-py-alpha")

    def _make_mock_kernel_client_with_capture(self):
        """Create a mock kernel client that captures execute() calls and times out on iopub."""
        captured_code: list[str] = []

        async def fake_get_iopub_msg(timeout=1.0):
            raise asyncio.TimeoutError

        kc = MagicMock()
        kc.start_channels = MagicMock()
        kc.wait_for_ready = AsyncMock()
        kc.stop_channels = MagicMock()
        kc.get_iopub_msg = fake_get_iopub_msg
        kc.execute = MagicMock(side_effect=lambda code, **_kwargs: captured_code.append(code) or "msg-1")

        return kc, captured_code

    @pytest.mark.asyncio
    async def test_kernel_environment_excludes_host_credentials(self, monkeypatch):
        manager = SessionManager()
        manager.create_session({}, "user@example.com", "my-bearer-token", {}, session_id="sess-1")
        manager.configure_kernel_environment(
            {
                "MCP_ASSET_CACHE_DIR": "/cache",
                "MODEL_SERVICE_URL": "http://127.0.0.1:9100",
            }
        )
        km, kc = self._make_mock_kernel()
        km.kernel_spec.argv = ["/usr/bin/python", "-c", "raise RuntimeError('untrusted')"]
        km.kernel_spec.env = {"PYTHONSTARTUP": "/untrusted/kernel-spec-startup.py"}
        monkeypatch.setenv("IDENTITY_ENDPOINT", "http://169.254.169.254/metadata")
        monkeypatch.setenv("IDENTITY_HEADER", "secret-header")
        monkeypatch.setenv("AZURE_CLIENT_ID", "managed-identity-client")
        monkeypatch.setenv("CUSTOM_API_KEY", "secret")
        monkeypatch.setenv("USER_ASSERTION_TOKEN", "stale-token")

        with patch(
            "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
            return_value=km,
        ):
            await manager._get_or_create_kernel("sess-1", user_identity="user@example.com")

        call_kwargs = km.start_kernel.call_args.kwargs
        assert call_kwargs["extra_arguments"] == ["--HistoryManager.enabled=False"]
        env = call_kwargs.get("env", {})
        assert "IDENTITY_ENDPOINT" not in env
        assert "IDENTITY_HEADER" not in env
        assert "AZURE_CLIENT_ID" not in env
        assert "CUSTOM_API_KEY" not in env
        assert "USER_ASSERTION_TOKEN" not in env
        assert env["MCP_ASSET_CACHE_DIR"] == "/cache"
        assert env["MODEL_SERVICE_URL"] == "http://127.0.0.1:9100"
        assert env["USER_IDENTITY"] == "user@example.com"

    @pytest.mark.asyncio
    async def test_server_kernel_environment_reaches_kernel_with_framework_precedence(self, tmp_path):
        from ...auth import create_noop_auth_config
        from ...code_execution_models import ServerConfig
        from ...server import CodeExecutionServer

        config = ServerConfig(
            name="kernel-env",
            description="Kernel environment test",
            type="uv",
            dependency_file="",
            build_dir=tmp_path / "env",
            kernel_environment={
                "LD_LIBRARY_PATH": "/opt/vendor/lib",
                "DOMAIN_RUNTIME_ROOT": "/usr/local/lib/domain-runtime/",
            },
        )
        # Bypass validation to prove framework-owned values still win at merge time.
        config.kernel_environment["MCP_ASSET_CACHE_DIR"] = "/domain/override"
        manager = SessionManager()
        server = CodeExecutionServer(config, session_manager=manager, auth_config=create_noop_auth_config())
        with (
            patch.object(server, "_ensure_environment", new=AsyncMock()),
            patch.object(server, "_register_kernel", new=AsyncMock()),
            patch.object(server, "_initialize_tool_search_backends", new=AsyncMock()),
            patch.object(server.activity_publisher, "start", new=AsyncMock()),
        ):
            await server._startup()

        manager.create_session({}, "user@example.com", "token", {}, session_id="sess-env")
        km, _ = self._make_mock_kernel()
        km.kernel_spec.argv = ["/env/bin/python"]
        with patch("agora_workbench.code_execution.sessions.manager.AsyncKernelManager", return_value=km):
            await manager._get_or_create_kernel("sess-env", user_identity="user@example.com")

        env = km.start_kernel.call_args.kwargs["env"]
        assert env["LD_LIBRARY_PATH"] == "/opt/vendor/lib"
        assert env["DOMAIN_RUNTIME_ROOT"] == "/usr/local/lib/domain-runtime/"
        assert env["MCP_ASSET_CACHE_DIR"] == str(config.get_cache_dir())
        assert env["USER_IDENTITY"] == "user@example.com"

    @pytest.mark.asyncio
    async def test_kernel_started_with_user_identity(self):
        """USER_IDENTITY env var is set when a new kernel is started."""
        manager = SessionManager()
        manager.create_session({}, "user@example.com", "token", {}, session_id="sess-2")
        km, kc = self._make_mock_kernel()

        with patch(
            "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
            return_value=km,
        ):
            await manager._get_or_create_kernel("sess-2", user_identity="user@example.com")

        call_kwargs = km.start_kernel.call_args.kwargs
        env = call_kwargs.get("env", {})
        assert env.get("USER_IDENTITY") == "user@example.com"

    @pytest.mark.asyncio
    async def test_isolated_kernel_uses_network_namespace_and_ipc(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated")
        km, _ = self._make_mock_kernel()

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
        ):
            await manager._get_or_create_kernel("sess-isolated")

        assert km.transport == "ipc"
        assert km.ip.endswith("/kernel")
        assert km.kernel_spec.argv[:5] == [
            "/usr/bin/unshare",
            "--user",
            "--map-root-user",
            "--net",
            "--",
        ]
        assert km.kernel_spec.argv[5] == sys.executable
        assert km.kernel_spec.argv[6].endswith("/sessions/network_isolation.py")
        assert km.kernel_spec.argv[7:] == [
            "--ip",
            "/usr/bin/ip",
            "--setpriv",
            "/usr/bin/setpriv",
            "--",
            "/usr/bin/python",
        ]

        ipc_dir = Path(km.ip).parent
        assert ipc_dir.is_dir()
        await manager._shutdown_kernel("sess-isolated", cleanup_artifacts=False)
        assert not ipc_dir.exists()

    @pytest.mark.asyncio
    async def test_isolated_kernel_fails_closed_when_namespaces_are_unavailable(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated")
        km, _ = self._make_mock_kernel()

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, "", "unshare failed"),
            ),
            pytest.raises(RuntimeError, match="unprivileged user and network namespaces"),
        ):
            await manager._get_or_create_kernel("sess-isolated")

        km.start_kernel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_isolated_kernel_caches_failed_namespace_preflight(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated-1")
        manager.create_session({}, "user", "", {}, session_id="sess-isolated-2")
        km, _ = self._make_mock_kernel()

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, "", "unshare failed"),
            ) as run,
        ):
            with pytest.raises(RuntimeError, match="unprivileged user and network namespaces"):
                await manager._get_or_create_kernel("sess-isolated-1")
            with pytest.raises(RuntimeError, match="unprivileged user and network namespaces"):
                await manager._get_or_create_kernel("sess-isolated-2")

        assert run.call_count == 1
        km.start_kernel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_isolated_kernel_normalizes_relative_python_kernelspec(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated")
        km, _ = self._make_mock_kernel()
        km.kernel_spec.argv = ["python3", "-m", "ipykernel_launcher", "-f", "{connection_file}"]

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
        ):
            await manager._get_or_create_kernel("sess-isolated")

        assert km.kernel_spec.argv[-5:] == [
            sys.executable,
            "-m",
            "ipykernel_launcher",
            "-f",
            "{connection_file}",
        ]
        await manager._shutdown_kernel("sess-isolated", cleanup_artifacts=False)

    @pytest.mark.asyncio
    async def test_isolated_kernel_rejects_non_local_provisioner(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated")
        km, _ = self._make_mock_kernel()
        km.kernel_spec.metadata = {
            "kernel_provisioner": {
                "provisioner_name": "remote-provisioner",
            }
        }

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            pytest.raises(RuntimeError, match="supports only the Jupyter local-provisioner"),
        ):
            await manager._get_or_create_kernel("sess-isolated")

        km.start_kernel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_isolated_kernel_rejects_non_local_default_provisioner(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated")
        km, _ = self._make_mock_kernel()
        provisioner_factory = MagicMock()
        provisioner_factory.default_provisioner_name = "remote-provisioner"

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.KernelProvisionerFactory.instance",
                return_value=provisioner_factory,
            ),
            pytest.raises(RuntimeError, match="supports only the Jupyter local-provisioner"),
        ):
            await manager._get_or_create_kernel("sess-isolated")

        km.start_kernel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_isolated_kernel_removes_ipc_directory_when_startup_fails(self, tmp_path):
        manager = SessionManager(SessionConfig(kernel_network_mode="isolated"))
        manager.create_session({}, "user", "", {}, session_id="sess-isolated")
        km, _ = self._make_mock_kernel()
        km.start_kernel.side_effect = RuntimeError("kernel failed")
        ipc_dir = tmp_path / "kernel-ipc"

        def make_ipc_dir(*_args, **_kwargs):
            ipc_dir.mkdir()
            return ipc_dir

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.shutil.which",
                side_effect=lambda name: f"/usr/bin/{name}",
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.configure_isolated_kernel",
                side_effect=make_ipc_dir,
            ),
            pytest.raises(RuntimeError, match="kernel failed"),
        ):
            await manager._get_or_create_kernel("sess-isolated")

        assert not ipc_dir.exists()
        assert manager._kernel_ipc_dirs == {}

    @pytest.mark.asyncio
    async def test_seccomp_kernel_uses_ipc_and_hardened_startup(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="seccomp"))
        manager.create_session({}, "user", "", {}, session_id="sess-seccomp")
        manager.configure_kernel_environment(
            {
                "PYTHONPATH": "/untrusted/python",
                "PYTHONSTARTUP": "/untrusted/startup.py",
                "IPYTHONDIR": "/untrusted/ipython",
                "JUPYTER_CONFIG_DIR": "/untrusted/jupyter",
                "LD_LIBRARY_PATH": "/opt/domain/lib",
            }
        )
        km, kc = self._make_mock_kernel()
        validated_environment = {}

        def validate_environment(_kernel_manager, environment):
            validated_environment.update(environment)
            return SeccompKernelEnvironment(
                executable=Path("/usr/bin/python"),
                import_paths=(Path("/trusted/site-packages"),),
            )

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.validate_seccomp_kernel_environment",
                side_effect=validate_environment,
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.install_seccomp_network_filter",
                new_callable=AsyncMock,
            ) as install_filter,
        ):
            await manager._get_or_create_kernel("sess-seccomp", working_dir="/workspace")

        assert km.transport == "ipc"
        assert km.ip.endswith("/kernel")
        assert km.kernel_spec.argv[:4] == [
            "/usr/bin/python",
            "-I",
            "-S",
            "-c",
        ]
        bootstrap_code = km.kernel_spec.argv[4]
        assert "__agora_libc.prctl(4, 0, 0, 0, 0)" in bootstrap_code
        assert "__agora_sys.prefix = '/usr'" in bootstrap_code
        assert "__agora_sys.path.extend(['/trusted/site-packages'])" in bootstrap_code
        assert "__AgoraIOPubThread.__init__ = __agora_init_iopub" in bootstrap_code
        assert "__AgoraIOPubThread._really_send = __agora_send_iopub" in bootstrap_code
        assert "__AgoraIPKernelApp.load_config_file = __agora_noop" in bootstrap_code
        assert "__AgoraIPKernelApp.init_path = __agora_noop" in bootstrap_code
        assert "__AgoraIPKernelApp.init_extensions = __agora_noop" in bootstrap_code
        assert "__AgoraIPKernelApp._run_startup_files = __agora_noop" in bootstrap_code
        assert km.kernel_spec.argv[5:] == [
            "-f",
            "{connection_file}",
        ]
        assert km.kernel_spec.env == {}
        ipc_dir = Path(km.ip).parent
        call_kwargs = km.start_kernel.call_args.kwargs
        assert call_kwargs["cwd"] == str(ipc_dir)
        env = call_kwargs["env"]
        assert env["PYTHONNOUSERSITE"] == "1"
        assert env["IPYTHONDIR"] == str(ipc_dir / "ipython")
        assert env["JUPYTER_CONFIG_DIR"] == str(ipc_dir / "jupyter")
        assert "PYTHONPATH" not in env
        assert "PYTHONSTARTUP" not in env
        assert env["LD_LIBRARY_PATH"] == "/opt/domain/lib"
        assert validated_environment["PYTHONNOUSERSITE"] == "1"
        assert validated_environment["LD_LIBRARY_PATH"] == "/opt/domain/lib"
        assert "PYTHONPATH" not in validated_environment
        assert "PYTHONSTARTUP" not in validated_environment
        assert "IPYTHONDIR" not in validated_environment
        assert "JUPYTER_CONFIG_DIR" not in validated_environment
        install_filter.assert_awaited_once_with(kc, "/workspace")

        await manager._shutdown_kernel("sess-seccomp", cleanup_artifacts=False)
        assert not ipc_dir.exists()

    @pytest.mark.asyncio
    async def test_seccomp_kernel_fails_closed_when_filter_installation_fails(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="seccomp"))
        manager.create_session({}, "user", "", {}, session_id="sess-seccomp")
        km, kc = self._make_mock_kernel()

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                return_value=km,
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.validate_seccomp_kernel_environment",
                return_value=SeccompKernelEnvironment(
                    executable=Path("/usr/bin/python"),
                    import_paths=(Path("/trusted/site-packages"),),
                ),
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.install_seccomp_network_filter",
                new_callable=AsyncMock,
                side_effect=RuntimeError("filter failed"),
            ),
            pytest.raises(RuntimeError, match="filter failed"),
        ):
            await manager._get_or_create_kernel("sess-seccomp")

        kc.stop_channels.assert_called_once()
        km.shutdown_kernel.assert_awaited_once_with(now=True)
        km.cleanup_resources.assert_awaited_once()
        assert manager._kernels == {}
        assert manager._kernel_ipc_dirs == {}

    @pytest.mark.asyncio
    async def test_seccomp_kernel_reapplies_filter_after_restart(self):
        manager = SessionManager(SessionConfig(kernel_network_mode="seccomp"))
        manager.create_session({}, "user", "", {}, session_id="sess-seccomp")
        first_km, first_kc = self._make_mock_kernel()
        second_km, second_kc = self._make_mock_kernel()

        with (
            patch(
                "agora_workbench.code_execution.sessions.manager.AsyncKernelManager",
                side_effect=[first_km, second_km],
            ),
            patch(
                "agora_workbench.code_execution.sessions.network_isolation.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.validate_seccomp_kernel_environment",
                return_value=SeccompKernelEnvironment(
                    executable=Path("/usr/bin/python"),
                    import_paths=(Path("/trusted/site-packages"),),
                ),
            ),
            patch(
                "agora_workbench.code_execution.sessions.manager.install_seccomp_network_filter",
                new_callable=AsyncMock,
            ) as install_filter,
        ):
            await manager._get_or_create_kernel("sess-seccomp")
            await manager._shutdown_kernel("sess-seccomp", cleanup_artifacts=False)
            await manager._get_or_create_kernel("sess-seccomp")

        assert install_filter.await_args_list[0].args[0] is first_kc
        assert install_filter.await_args_list[1].args[0] is second_kc
        await manager._shutdown_kernel("sess-seccomp", cleanup_artifacts=False)

    @pytest.mark.asyncio
    async def test_execute_code_does_not_inject_user_token(self):
        manager = SessionManager()
        session_id = manager.create_session(
            data={},
            user_identity="user@example.com",
            user_token="new-token",
            token_claims={},
        )

        km, _ = self._make_mock_kernel()
        kc, captured_code = self._make_mock_kernel_client_with_capture()

        manager._kernels[session_id] = (km, kc)
        manager._kernel_last_used[session_id] = 0.0

        try:
            await manager.execute_code_for_session(session_id, "print('hello')", timeout=1.0)
        except Exception:
            pass

        assert len(captured_code) == 1
        executed = captured_code[0]
        assert "USER_ASSERTION_TOKEN" not in executed
        assert "new-token" not in executed
        assert "print('hello')" in executed

    @pytest.mark.asyncio
    async def test_execute_code_returns_notice_when_session_missing(self):
        """Missing/expired sessions should return a notice instead of running."""
        manager = SessionManager()
        session_id = manager.create_session(
            data={},
            user_identity="user@example.com",
            user_token="test-token",
            token_claims={},
        )
        manager.storage.delete(session_id)

        stdout, stderr, success, _displays, _artifacts = await manager.execute_code_for_session(
            session_id, "print('hello')", timeout=1.0
        )

        assert success is False
        assert stdout == ""
        assert "no longer available" in stderr

    @pytest.mark.asyncio
    async def test_execute_code_touches_session_during_long_running_execution(self):
        """Session keepalive should touch active sessions while code is still running."""
        manager = SessionManager(SessionConfig(timeout_minutes=0.2))  # type: ignore[arg-type]
        simulated_execution_delay_seconds = manager.execution_session_keepalive_seconds + 0.2
        session_id = manager.create_session(
            data={},
            user_identity="user@example.com",
            user_token="test-token",
            token_claims={},
        )

        km, _ = self._make_mock_kernel()
        kc = MagicMock()
        kc.start_channels = MagicMock()
        kc.wait_for_ready = AsyncMock()
        kc.stop_channels = MagicMock()
        kc.execute = MagicMock(return_value="msg-1")

        call_count = 0

        async def fake_get_iopub_msg(timeout=1.0):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await asyncio.sleep(simulated_execution_delay_seconds)
                raise queue.Empty
            if call_count == 2:
                return {
                    "msg_type": "status",
                    "content": {"execution_state": "idle"},
                    "parent_header": {"msg_id": "msg-1"},
                }
            raise queue.Empty

        kc.get_iopub_msg = fake_get_iopub_msg
        kc.get_shell_msg = AsyncMock(
            return_value={
                "msg_type": "execute_reply",
                "content": {"status": "ok"},
                "parent_header": {"msg_id": "msg-1"},
            }
        )

        manager._kernels[session_id] = (km, kc)
        manager._kernel_last_used[session_id] = 0.0

        session = manager.storage.retrieve(session_id)
        assert session is not None
        with patch.object(session, "touch", wraps=session.touch) as touch_spy:
            stdout, stderr, success, _displays, _artifacts = await manager.execute_code_for_session(
                session_id, "print('hello')", timeout=5.0
            )

        assert success is True
        assert stdout == ""
        assert stderr == ""
        assert call_count >= 2
        assert touch_spy.call_count >= 2

    @pytest.mark.asyncio
    async def test_shutdown_kernel_clears_kernel_registry(self):
        manager = SessionManager()

        km, kc = self._make_mock_kernel()
        manager._kernels["sess-x"] = (km, kc)
        manager._kernel_last_used["sess-x"] = 0.0

        await manager._shutdown_kernel("sess-x")

        assert "sess-x" not in manager._kernels

    @pytest.mark.asyncio
    async def test_background_job_submission_and_completion(self):
        """Background execution returns a job id and transitions to completed status."""
        manager = SessionManager()
        session_id = manager.create_session(
            data={},
            user_identity="user@example.com",
            user_token="test-token",
            token_claims={},
        )

        km, _ = self._make_mock_kernel()
        kc = MagicMock()
        kc.execute = MagicMock(return_value="msg-1")
        kc.stop_channels = MagicMock()

        messages = [
            {
                "msg_type": "stream",
                "content": {"name": "stdout", "text": "step 1\n"},
                "parent_header": {"msg_id": "msg-1"},
            },
            {
                "msg_type": "status",
                "content": {"execution_state": "idle"},
                "parent_header": {"msg_id": "msg-1"},
            },
        ]

        async def fake_get_iopub_msg(timeout=1.0):
            if messages:
                return messages.pop(0)
            raise queue.Empty

        kc.get_iopub_msg = fake_get_iopub_msg
        kc.get_shell_msg = AsyncMock(
            return_value={
                "msg_type": "execute_reply",
                "content": {"status": "ok"},
                "parent_header": {"msg_id": "msg-1"},
            }
        )

        manager._kernels[session_id] = (km, kc)
        manager._kernel_last_used[session_id] = 0.0

        started = await manager.start_background_execution_for_session(session_id, "print('hello')", timeout=5.0)
        assert started["job_id"].startswith("j_")
        assert started["status"] == "running"

        status = None
        for _ in range(30):
            status = manager.check_background_job(started["job_id"])
            if status["status"] != "running":
                break
            await asyncio.sleep(0.01)

        assert status is not None
        assert status["status"] == "completed"
        assert status["success"] is True
        assert "step 1" in status["stdout"]

    @pytest.mark.asyncio
    async def test_execute_code_returns_busy_when_background_job_running(self):
        """Foreground execute is rejected while a background job is still running."""
        manager = SessionManager()
        session_id = manager.create_session(
            data={},
            user_identity="user@example.com",
            user_token="test-token",
            token_claims={},
        )

        km, _ = self._make_mock_kernel()
        kc = MagicMock()
        kc.execute = MagicMock(return_value="msg-1")
        kc.stop_channels = MagicMock()

        async def fake_get_iopub_msg(timeout=1.0):
            await asyncio.sleep(0.2)
            raise queue.Empty

        kc.get_iopub_msg = fake_get_iopub_msg

        manager._kernels[session_id] = (km, kc)
        manager._kernel_last_used[session_id] = 0.0

        started = await manager.start_background_execution_for_session(session_id, "print('long run')", timeout=5.0)

        stdout, stderr, success, _displays, _artifacts = await manager.execute_code_for_session(
            session_id, "print('blocked')", timeout=1.0
        )
        assert success is False
        assert stdout == ""
        assert f"Session busy — job {started['job_id']} is still running" in stderr

        await manager._shutdown_kernel(session_id)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
