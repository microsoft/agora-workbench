"""Browser request defenses for protected endpoints using no-op/open auth."""

import base64
import hashlib
from unittest.mock import AsyncMock, MagicMock

import dill
import pytest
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
def http_server(tmp_path):
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=create_noop_auth_config(),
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


@pytest.mark.parametrize("path", ["/mcp", "/object-transfer/receive"])
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://unrelated.example"},
        {"Origin": "null"},
        {"Origin": "http://testserver:8001"},
        {"Origin": "https://testserver"},
        {"Origin": "http://testserver.unrelated.example"},
        {"Origin": "http://testserver@unrelated.example"},
        {"Origin": "http://testserver:invalid"},
        {"Origin": "http://testserver:0"},
        {"Origin": "http://testserver/path"},
        {"Origin": "http://testserver https://unrelated.example"},
        {"Referer": "https://unrelated.example/form"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_cross_origin_requests_are_rejected_before_body_parsing(http_server, monkeypatch, path, headers):
    server, app = http_server
    parse_body = AsyncMock(side_effect=AssertionError("Rejected requests must not parse the body"))
    monkeypatch.setattr("agora_workbench.code_execution.object_transfer.receive_legacy_streaming_transfer", parse_body)

    response = TestClient(app).post(path, content=b"{}", headers={"Content-Type": "application/json", **headers})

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

    response = TestClient(app).post(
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
                (b"origin", b"http://testserver"),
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
            "headers": [(b"host", b"testserver"), *headers],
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

    response = TestClient(app).post(path, content=b"{}", headers=headers)

    assert response.status_code == 415
    server.validate_token.assert_not_awaited()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "browser_headers",
    [
        {},
        {"Origin": "http://testserver", "Referer": "http://testserver/tools", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://testserver:80"},
        {"Referer": "http://testserver/tools", "Sec-Fetch-Site": "none"},
    ],
)
def test_trusted_json_object_transfer_preserves_no_header_clients(http_server, streaming, browser_headers):
    server, app = http_server
    data = dill.dumps({"value": 1})
    headers = {"Content-Type": "application/json; charset=utf-8", **browser_headers}
    if streaming:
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

    response = TestClient(app).post(
        "/object-transfer/receive",
        json={
            "variable_name": "received",
            "data": base64.b64encode(data).decode(),
            "metadata": {},
            "session_id": "session-1",
        },
        headers=headers,
    )

    assert response.status_code == 200, response.text
    assert response.json()["session_id"] == "session-1"
    server.session_manager.execute_code_for_session.assert_awaited_once()


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_native_mcp_requests_remain_supported(http_server, method):
    server, app = http_server

    headers = {"Content-Type": "application/json"} if method == "POST" else {}
    response = TestClient(app).request(method, "/mcp", headers=headers)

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
