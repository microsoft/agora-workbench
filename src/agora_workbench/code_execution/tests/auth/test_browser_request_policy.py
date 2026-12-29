"""Shared browser-request policy and object-transfer media-type regressions."""

import base64
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import dill
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from agora_workbench.code_execution import CodeExecutionServer, ServerConfig
from agora_workbench.code_execution.auth import (
    AuthConfig,
    NoOpIdentityExtractor,
    TokenValidationError,
    TokenValidator,
    create_noop_auth_config,
)
from agora_workbench.code_execution.object_transfer import (
    STREAMING_TRANSFER_VERSION,
    STREAMING_TRANSFER_VERSION_HEADER,
)
from agora_workbench.connector import RouterServer
from agora_workbench.connector.models import RouterConfig, UpstreamConfig


class FixedTokenValidator(TokenValidator):
    async def validate(self, token: str, **kwargs) -> dict:
        if token != "test-token":
            raise TokenValidationError("Invalid test token")
        return {"oid": "test-user", "tid": "test-tenant"}


@pytest.fixture
def make_server(tmp_path):
    def create(auth_config, kind="code_execution"):
        if kind == "connector":
            return RouterServer(
                RouterConfig(
                    name="test",
                    upstreams=[UpstreamConfig(name="upstream", url="http://upstream.example/mcp")],
                ),
                auth_config=auth_config,
            )
        return CodeExecutionServer(
            server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
            auth_config=auth_config,
            working_dir=tmp_path,
        )

    return create


@pytest.fixture(params=["code_execution", "connector"])
def server(request, make_server):
    return make_server(create_noop_auth_config(), kind=request.param)


def _add_middleware(server, app):
    for middleware_cls, kwargs in server._create_middleware():
        app.add_middleware(middleware_cls, **kwargs)
    return app


def _test_app(server):
    handler = AsyncMock()

    async def endpoint(request):
        await handler()
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route(path, endpoint, methods=["GET", "POST"])
            for path in ["/mcp", "/health", "/healthz", "/catalog", "/.well-known/oauth-protected-resource"]
        ]
    )
    return _add_middleware(server, app), handler


@pytest.mark.unit
@pytest.mark.parametrize("require_header", [False, True])
@pytest.mark.parametrize("origin", [None, "https://trusted.example", "http://localhost:3000", "http://[::1]:8000"])
def test_programmatic_and_explicit_browser_clients_remain_supported(server, require_header, origin):
    server.auth_config = replace(
        server.auth_config,
        require_authorization_header=require_header,
        allowed_origins=("https://trusted.example", "http://localhost:3000", "http://[::1]:8000"),
    )
    headers = {"Authorization": "Bearer test-token"} if require_header else {}
    if origin is not None:
        headers["Origin"] = origin
    app, handler = _test_app(server)

    with TestClient(app) as client:
        response = client.post("/mcp", headers=headers)

    assert response.status_code == 200
    handler.assert_awaited_once()


@pytest.mark.unit
def test_browser_origins_are_denied_by_default_but_non_browser_clients_work(server):
    app, handler = _test_app(server)
    with TestClient(app) as client:
        rejected = client.post("/mcp", headers={"Origin": "http://testserver"})
        accepted = client.post("/mcp")

    assert rejected.status_code == 403
    assert accepted.status_code == 200
    handler.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.parametrize(
    "origins",
    [
        ["https://other.example"],
        ["null"],
        [""],
        ["https://trusted.example/path"],
        ["https://trusted.example.other"],
        ["https://trusted.example:444"],
        ["https://trusted.example https://other.example"],
        ["https://trusted.example", "https://other.example"],
        ["https://trusted.example", "https://trusted.example"],
    ],
)
def test_unapproved_or_ambiguous_origins_are_rejected_before_authentication(server, origins):
    server.auth_config = replace(server.auth_config, allowed_origins=("https://trusted.example",))
    server.validate_token = AsyncMock(side_effect=AssertionError("Must not validate the token"))
    headers = [("Origin", origin) for origin in origins] + [("Authorization", "Bearer test-token")]
    app, handler = _test_app(server)

    with TestClient(app) as client:
        response = client.post("/mcp", headers=headers)

    assert response.status_code == 403
    assert "www-authenticate" not in response.headers
    server.validate_token.assert_not_awaited()
    handler.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize("path", ["/health", "/healthz", "/catalog", "/.well-known/oauth-protected-resource"])
def test_public_discovery_remains_available_to_browsers(server, path):
    server.auth_config = replace(server.auth_config, require_authorization_header=True)
    server.validate_token = AsyncMock(side_effect=AssertionError("Public routes must not validate tokens"))
    app, handler = _test_app(server)

    with TestClient(app) as client:
        response = client.get(path, headers={"Origin": "https://other.example"})

    assert response.status_code == 200
    handler.assert_awaited_once()
    server.validate_token.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "null",
        "file://host",
        "https://user:password@trusted.example",
        "https://trusted.example/",
        "https://trusted.example?query=1",
        "https://trusted.example#fragment",
        "https://trusted.example:bad",
        "https://trusted.example:65536",
        "https://trusted.example\x00",
    ],
)
def test_invalid_operator_origin_configuration_fails_early(origin):
    with pytest.raises(ValueError, match="AuthConfig.allowed_origins"):
        replace(create_noop_auth_config(), allowed_origins=(origin,))


@pytest.mark.unit
def test_origin_configuration_is_revalidated_when_middleware_starts(server):
    app, _ = _test_app(server)
    server.auth_config.allowed_origins = ("null",)

    with pytest.raises(ValueError, match="AuthConfig.allowed_origins"), TestClient(app):
        pass


def _transfer_app(server):
    server.session_manager = MagicMock()
    server.session_manager.get_session.return_value = MagicMock(
        session_id="test-session", user_identity="test-user@test-tenant"
    )
    server.session_manager.execute_code_for_session = AsyncMock(return_value=("", "", True, [], []))
    server.activity_publisher = MagicMock()
    app = server.mcp.http_app(transport="streamable-http")
    server._add_custom_endpoints(app)
    return _add_middleware(server, app)


@pytest.mark.unit
def test_noop_browser_transfer_is_rejected_before_body_staging_or_kernel_access(make_server, monkeypatch):
    server = make_server(create_noop_auth_config())
    server.validate_token = AsyncMock(side_effect=AssertionError("Must not validate the token"))
    app = _transfer_app(server)
    stream = MagicMock(side_effect=AssertionError("Must not read the body"))
    monkeypatch.setattr(Request, "stream", stream)

    with TestClient(app) as client, patch("tempfile.mkdtemp") as stage:
        response = client.post(
            "/object-transfer/receive",
            content=b'{"variable_name":"received","data":""}',
            headers={"Origin": "https://other.example", "Content-Type": "text/plain"},
        )

    assert response.status_code == 403
    server.validate_token.assert_not_awaited()
    stream.assert_not_called()
    stage.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize("version", [None, STREAMING_TRANSFER_VERSION])
@pytest.mark.parametrize(
    "content_types",
    [
        [],
        ["text/plain"],
        ["application/x-www-form-urlencoded"],
        ["multipart/form-data"],
        ["application/json", "text/plain"],
    ],
)
def test_transfer_requires_one_json_content_type_before_processing(make_server, monkeypatch, version, content_types):
    server = make_server(AuthConfig(token_validator=FixedTokenValidator(), identity_extractor=NoOpIdentityExtractor()))
    app = _transfer_app(server)
    stream = MagicMock(side_effect=AssertionError("Must not read the body"))
    monkeypatch.setattr(Request, "stream", stream)
    headers = [("Content-Type", content_type) for content_type in content_types]
    headers.append(("Authorization", "Bearer test-token"))
    if version is not None:
        headers.append((STREAMING_TRANSFER_VERSION_HEADER, version))

    with TestClient(app) as client, patch("tempfile.mkdtemp") as stage:
        response = client.post(
            "/object-transfer/receive", content=b'{"variable_name":"received","data":""}', headers=headers
        )

    assert response.status_code == 415
    assert response.json()["success"] is False
    stream.assert_not_called()
    stage.assert_not_called()
    server.session_manager.get_session.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.parametrize("origin", [None, "https://trusted.example"])
def test_authorized_json_transfer_remains_available_to_configured_clients(make_server, origin):
    server = make_server(
        AuthConfig(
            token_validator=FixedTokenValidator(),
            identity_extractor=NoOpIdentityExtractor(),
            allowed_origins=("https://trusted.example",),
        )
    )
    app = _transfer_app(server)
    headers = {"Authorization": "Bearer test-token"}
    if origin is not None:
        headers["Origin"] = origin

    with TestClient(app) as client:
        response = client.post(
            "/object-transfer/receive",
            json={
                "variable_name": "received",
                "session_id": "test-session",
                "metadata": {},
                "data": base64.b64encode(dill.dumps({"value": 1})).decode(),
            },
            headers=headers,
        )

    assert response.status_code == 200, response.text
    server.session_manager.execute_code_for_session.assert_awaited_once()
