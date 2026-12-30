"""Browser request defenses for protected endpoints using no-op/open auth."""

import asyncio
import base64
import hashlib
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import dill
import fastmcp
import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agora_workbench.code_execution import CodeExecutionServer, ServerConfig
from agora_workbench.code_execution.auth import create_noop_auth_config
from agora_workbench.code_execution.object_transfer import (
    STREAMING_TRANSFER_INFO_HEADER,
    STREAMING_TRANSFER_VERSION,
    STREAMING_TRANSFER_VERSION_HEADER,
    encode_streaming_transfer_info,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def http_server(tmp_path, monkeypatch):
    monkeypatch.delenv("AGORA_ALLOWED_HOSTS", raising=False)
    server = CodeExecutionServer(
        server_config=ServerConfig(
            name="test",
            type="uv",
            description="Test",
            dependency_file="# Test",
            allow_unauthenticated_object_transfer=True,
        ),
        auth_config=replace(create_noop_auth_config(), allowed_origins=("http://localhost", "http://localhost:80")),
        working_dir=tmp_path,
    )
    server.validate_token = AsyncMock(wraps=server.validate_token)
    server.session_manager = MagicMock()
    server.session_manager.get_session.return_value = MagicMock(
        session_id="session-1", user_identity="dev-user@dev-tenant"
    )
    server.session_manager.execute_code_for_session = AsyncMock(return_value=("", "", True, [], []))
    server.activity_publisher = MagicMock()
    server._health_payload = AsyncMock(return_value={"status": "ok"})

    async def mcp_handler(request):
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/mcp", mcp_handler, methods=["GET", "POST", "DELETE"])])
    server._add_custom_endpoints(app)
    for middleware_cls, middleware_kwargs in server._create_middleware():
        app.add_middleware(middleware_cls, **middleware_kwargs)
    return server, app


@pytest.mark.parametrize("bind_host", ["127.0.0.1", "0.0.0.0", "::"])
@pytest.mark.parametrize("path", ["/mcp", "/object-transfer/receive"])
@pytest.mark.parametrize("browser_request", [False, True])
def test_untrusted_host_is_rejected_before_authentication(http_server, bind_host, path, browser_request):
    server, app = http_server
    server._bind_host = bind_host
    headers = {"Content-Type": "application/json"}
    if browser_request:
        headers.update(
            {
                "Origin": "http://untrusted.example",
                "Referer": "http://untrusted.example/tools",
                "Sec-Fetch-Site": "same-origin",
            }
        )

    response = TestClient(app, base_url="http://untrusted.example").post(path, content=b"{}", headers=headers)

    assert response.status_code == 421
    server.validate_token.assert_not_awaited()
    server.session_manager.get_session.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize(
    ("bind_host", "allowed_hosts", "host", "status"),
    [
        ("0.0.0.0", "", "localhost:8000", 200),
        ("0.0.0.0", "", "127.0.0.2:8000", 200),
        ("::", "", "[::1]:8000", 200),
        ("::", "", "[::ffff:127.0.0.1]:8000", 200),
        ("server.internal", "", "SERVER.INTERNAL:8000", 200),
        ("10.0.0.5", "", "10.0.0.5:8000", 200),
        ("0.0.0.0", " server.internal, Proxy.Example ", "proxy.example:9000", 200),
        ("0.0.0.0", "server.internal", "server.internal:8000", 200),
        ("::", "[2001:db8::1]", "[2001:db8::1]:8000", 200),
        ("0.0.0.0", "server.internal", "server.internal.untrusted.example:8000", 421),
        ("0.0.0.0", "*", "untrusted.example:8000", 421),
        ("0.0.0.0", "", "0.0.0.0:8000", 421),
        ("::", "", "[::]:8000", 421),
    ],
)
def test_host_trust_uses_loopback_or_explicit_configuration(
    http_server, monkeypatch, bind_host, allowed_hosts, host, status
):
    server, app = http_server
    server._bind_host = bind_host
    monkeypatch.setenv("AGORA_ALLOWED_HOSTS", allowed_hosts)
    origin = f"http://{host}"
    server.auth_config.allowed_origins = (origin,)

    response = TestClient(app, base_url="http://localhost").post(
        "/mcp",
        json={},
        headers={"Host": host, "Origin": origin, "Referer": f"{origin}/tools", "Sec-Fetch-Site": "same-origin"},
    )

    assert response.status_code == status
    if status == 200:
        server.validate_token.assert_awaited_once()
    else:
        server.validate_token.assert_not_awaited()


@pytest.mark.parametrize(
    "hosts",
    [
        [],
        [b"localhost", b"untrusted.example"],
        [b"localhost", b"localhost"],
        [b"localhost:invalid"],
        [b"localhost:65536"],
        [b"localhost/untrusted"],
        [b"localhost?"],
        [b"[::1]untrusted"],
        [b"user@localhost"],
        [b" localhost"],
    ],
)
async def test_invalid_host_does_not_consume_the_body(http_server, hosts):
    server, app = http_server
    receive = AsyncMock(side_effect=AssertionError("Rejected requests must not consume the body"))
    send = AsyncMock()

    await app(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/object-transfer/receive",
            "headers": [(b"host", host) for host in hosts] + [(b"content-type", b"application/json")],
            "query_string": b"",
        },
        receive,
        send,
    )

    assert send.call_args_list[0].args[0]["status"] == 421
    receive.assert_not_awaited()
    server.validate_token.assert_not_awaited()


def test_host_validation_with_real_mcp_transport(http_server, monkeypatch):
    server, _ = http_server
    server._bind_host = "0.0.0.0"
    monkeypatch.setenv("AGORA_ALLOWED_HOSTS", "proxy.example")
    server.auth_config.allowed_origins = ("http://localhost", "http://proxy.example")
    app = server.mcp.http_app(transport="streamable-http", stateless_http=True)
    for middleware_cls, middleware_kwargs in server._create_middleware():
        app.add_middleware(middleware_cls, **middleware_kwargs)

    with TestClient(app, base_url="http://localhost") as client:
        for host, status in [("localhost", 200), ("proxy.example", 200), ("untrusted.example", 421)]:
            response = client.post(
                "/mcp",
                headers={"Host": host, "Origin": f"http://{host}", "Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
            assert response.status_code == status


@pytest.mark.parametrize("protection", [False, "auto", True])
async def test_loopback_http_transport_preserves_configured_hosts_and_protections(http_server, monkeypatch, protection):
    if not all(
        hasattr(fastmcp.settings, name)
        for name in ("http_host_origin_protection", "http_allowed_hosts", "http_allowed_origins")
    ):
        pytest.skip("Installed FastMCP does not expose HTTP host/origin protection settings")
    server, _ = http_server
    server._startup = AsyncMock()
    server.auth_config.allowed_origins = ("http://proxy.example:8000",)
    monkeypatch.setenv("AGORA_ALLOWED_HOSTS", "proxy.example, *, blocked.example:8000")
    monkeypatch.setattr(fastmcp.settings, "http_host_origin_protection", protection)
    monkeypatch.setattr(fastmcp.settings, "http_allowed_hosts", ["operator.example"])
    monkeypatch.setattr(fastmcp.settings, "http_allowed_origins", None)
    server_cls = uvicorn.Server
    running_server = None

    def create_server(config):
        nonlocal running_server
        running_server = server_cls(config)
        return running_server

    monkeypatch.setattr("agora_workbench.base.uvicorn.Server", create_server)
    serving = asyncio.create_task(server.run_http(host="127.0.0.1", port=0))
    try:
        async with asyncio.timeout(10):
            while running_server is None or not running_server.started:
                if serving.done():
                    await serving
                    pytest.fail("HTTP server stopped before becoming ready")
                await asyncio.sleep(0.01)
        port = running_server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            for host, origin, status in [
                ("127.0.0.1", None, 200),
                ("proxy.example", "proxy.example", 200),
                ("untrusted.example", "untrusted.example", 421),
                ("proxy.example", "untrusted.example", 403),
                ("operator.example", None, 421),
            ]:
                headers = {"Host": f"{host}:8000", "Accept": "application/json, text/event-stream"}
                if origin is not None:
                    headers["Origin"] = f"http://{origin}:8000"
                response = await client.post(
                    "/mcp",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-11-25",
                            "capabilities": {},
                            "clientInfo": {"name": "test", "version": "1"},
                        },
                    },
                )
                assert response.status_code == status, (host, origin, response.text)
            response = await client.get("/health", headers={"Host": "operator.example"})
            assert response.status_code == 200
            for host in ["untrusted.example", "blocked.example"]:
                response = await client.get("/health", headers={"Host": host})
                assert response.status_code == (200 if protection is False else 421)
        assert fastmcp.settings.http_allowed_hosts == ["operator.example"]
    finally:
        if running_server is not None:
            running_server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)


async def test_http_app_without_host_allowlist_api_remains_supported(http_server, monkeypatch):
    server, app = http_server
    server._startup = AsyncMock()
    monkeypatch.setenv("AGORA_ALLOWED_HOSTS", "proxy.example")
    monkeypatch.delattr(fastmcp.settings, "http_allowed_hosts", raising=False)

    def legacy_http_app(*, transport):
        return app

    monkeypatch.setattr(server.mcp, "http_app", legacy_http_app)
    serve = AsyncMock()
    monkeypatch.setattr("uvicorn.Server.serve", serve)

    await server.run_http(host="127.0.0.1")

    serve.assert_awaited_once()


@pytest.mark.parametrize("path", ["/mcp", "/object-transfer/receive"])
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://unrelated.example"},
        {"Origin": "null"},
        {"Origin": "http://localhost:8001"},
        {"Origin": "https://localhost"},
        {"Origin": "http://localhost.unrelated.example"},
        {"Origin": "http://localhost@unrelated.example"},
        {"Origin": "http://localhost:invalid"},
        {"Origin": "http://localhost:0"},
        {"Origin": "http://localhost/path"},
        {"Origin": "http://localhost https://unrelated.example"},
        {"Referer": "https://unrelated.example/form"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_cross_origin_requests_are_rejected_before_body_parsing(http_server, monkeypatch, path, headers):
    server, app = http_server
    parse_body = AsyncMock(side_effect=AssertionError("Rejected requests must not parse the body"))
    monkeypatch.setattr("agora_workbench.code_execution.object_transfer.receive_streaming_transfer", parse_body)

    response = TestClient(app, base_url="http://localhost").post(
        path, content=b"{}", headers={"Content-Type": "application/json", **headers}
    )

    assert response.status_code == 403
    server.validate_token.assert_not_awaited()
    parse_body.assert_not_awaited()
    server.session_manager.get_session.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize("require_header", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("bearer_token", [None, "opaque-token"])
def test_cross_site_plain_text_post_is_rejected_with_or_without_noop_bearer(
    http_server, require_header, streaming, bearer_token
):
    server, app = http_server
    server.auth_config.require_authorization_header = require_header
    headers = {
        "Origin": "https://unrelated.example",
        "Content-Type": "text/plain",
    }
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if streaming:
        headers[STREAMING_TRANSFER_VERSION_HEADER] = STREAMING_TRANSFER_VERSION

    response = TestClient(app, base_url="http://localhost").post(
        "/object-transfer/receive",
        content=b"{}",
        headers=headers,
    )

    assert response.status_code == 403
    server.validate_token.assert_not_awaited()
    server.session_manager.list_sessions.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ([(b"origin", b"https://unrelated.example"), (b"content-type", b"text/plain")], 403),
        ([(b"content-type", b"text/plain")], 415),
        ([(b"content-type", b"application/json"), (b"content-type", b"text/plain")], 415),
        (
            [
                (b"origin", b"https://unrelated.example"),
                (b"origin", b"http://localhost"),
                (b"content-type", b"application/json"),
                (STREAMING_TRANSFER_VERSION_HEADER.encode(), STREAMING_TRANSFER_VERSION.encode()),
            ],
            403,
        ),
    ],
)
async def test_rejected_requests_do_not_consume_the_body(http_server, headers, status):
    server, app = http_server
    receive = AsyncMock(side_effect=AssertionError("Rejected requests must not consume the body"))
    send = AsyncMock()

    await app(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": "/object-transfer/receive",
            "headers": [(b"host", b"localhost"), *headers],
            "query_string": b"",
        },
        receive,
        send,
    )

    assert send.call_args_list[0].args[0]["status"] == status
    receive.assert_not_awaited()
    server.validate_token.assert_not_awaited()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize("path", ["/mcp", "/object-transfer/receive"])
@pytest.mark.parametrize(
    "content_type",
    [
        None,
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=test",
        "application/jsonp",
        "application/json, text/plain",
    ],
)
def test_non_json_posts_are_rejected_even_without_browser_headers(http_server, path, content_type):
    server, app = http_server
    headers = {} if content_type is None else {"Content-Type": content_type}

    response = TestClient(app, base_url="http://localhost").post(path, content=b"{}", headers=headers)

    assert response.status_code == 415
    server.validate_token.assert_not_awaited()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize(
    ("browser_headers", "expected_status"),
    [
        ({}, 200),
        ({"Origin": "http://localhost", "Referer": "http://localhost/tools", "Sec-Fetch-Site": "same-origin"}, 403),
        ({"Origin": "http://localhost:80"}, 403),
        ({"Referer": "http://localhost/tools", "Sec-Fetch-Site": "none"}, 403),
    ],
)
def test_object_transfer_keeps_native_clients_and_rejects_browser_headers(
    http_server, browser_headers, expected_status
):
    server, app = http_server
    data = dill.dumps({"value": 1})
    headers = {"Content-Type": "application/json; charset=utf-8", **browser_headers}
    headers.update(
        {
            STREAMING_TRANSFER_VERSION_HEADER: STREAMING_TRANSFER_VERSION,
            STREAMING_TRANSFER_INFO_HEADER: encode_streaming_transfer_info(
                variable_name="received",
                session_id="session-1",
                metadata={},
                size_bytes=len(data),
                checksum_sha256=hashlib.sha256(data).hexdigest(),
            ),
        }
    )

    response = TestClient(app, base_url="http://localhost").post(
        "/object-transfer/receive",
        json={
            "variable_name": "received",
            "data": base64.b64encode(data).decode(),
            "metadata": {},
            "session_id": "session-1",
        },
        headers=headers,
    )

    assert response.status_code == expected_status, response.text
    if expected_status == 200:
        assert response.json()["session_id"] == "session-1"
        server.session_manager.execute_code_for_session.assert_awaited_once()
    else:
        server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_native_mcp_requests_remain_supported(http_server, method):
    server, app = http_server

    headers = {"Content-Type": "application/json"} if method == "POST" else {}
    response = TestClient(app, base_url="http://localhost").request(method, "/mcp", headers=headers)

    assert response.status_code == 200
    server.validate_token.assert_awaited_once()


@pytest.mark.parametrize("path", ["/health", "/.well-known/oauth-protected-resource"])
def test_public_endpoints_are_not_subject_to_browser_restrictions(http_server, path):
    server, app = http_server

    response = TestClient(app).get(
        path, headers={"Origin": "https://unrelated.example", "Sec-Fetch-Site": "cross-site"}
    )

    assert response.status_code == 200
    server.validate_token.assert_not_awaited()
