"""Fixed-identity development authentication and session ownership regressions."""

import base64
import hashlib
from unittest.mock import AsyncMock, MagicMock

import dill
import jwt
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from ... import CodeExecutionServer, ServerConfig
from ...auth import NoOpIdentityExtractor, NoOpTokenValidator, create_noop_auth_config
from ...object_transfer import (
    STREAMING_TRANSFER_INFO_HEADER,
    STREAMING_TRANSFER_VERSION,
    STREAMING_TRANSFER_VERSION_HEADER,
    encode_streaming_transfer_info,
)
from ...sessions import get_current_token_claims, get_current_user_identity


@pytest.fixture(params=["", "opaque-token", "unsigned", "signed"])
def caller_token(request):
    claims = {"oid": "other-user", "tid": "other-tenant", "sub": "other-user", "roles": ["admin"]}
    if request.param == "unsigned":
        return jwt.encode(claims, "", algorithm="none")
    if request.param == "signed":
        return jwt.encode(claims, "caller-controlled-key-" * 2, algorithm="HS256")
    return request.param


@pytest.mark.unit
async def test_noop_validator_ignores_bearer_claims(caller_token):
    validator = NoOpTokenValidator(default_user_id="local-user", default_tenant_id="local-tenant")

    claims = await validator.validate(caller_token)

    assert claims["oid"] == claims["sub"] == "local-user"
    assert claims["tid"] == "local-tenant"
    assert "roles" not in claims


@pytest.mark.unit
@pytest.mark.parametrize(
    "claims",
    [
        {"oid": "other-user", "tid": "other-tenant"},
        {"sub": "other-user", "iss": "https://login.microsoftonline.com/other-tenant/v2.0"},
    ],
)
def test_noop_extractor_never_derives_identity_from_claims(claims):
    assert NoOpIdentityExtractor().extract(claims) == "dev-user@dev-tenant"
    assert NoOpIdentityExtractor(default_identity="local-owner").extract(claims) == "local-owner"


@pytest.fixture
def development_server(monkeypatch, tmp_path):
    server = CodeExecutionServer(
        server_config=ServerConfig(
            name="noop-identity",
            type="uv",
            description="Test",
            dependency_file="# Test",
            allow_unauthenticated_object_transfer=True,
        ),
        auth_config=create_noop_auth_config(default_user_id="local-user", default_tenant_id="local-tenant"),
        working_dir=tmp_path,
    )
    monkeypatch.setattr(
        server.session_manager, "execute_code_for_session", AsyncMock(return_value=("", "", True, [], []))
    )
    monkeypatch.setattr(server, "activity_publisher", MagicMock())
    return server


@pytest.fixture
def client(development_server):
    async def current_identity(request):
        return JSONResponse({"identity": get_current_user_identity(), "claims": get_current_token_claims()})

    app = Starlette(routes=[Route("/mcp", current_identity, methods=["POST"])])
    development_server._add_custom_endpoints(app)
    for middleware, kwargs in development_server._create_middleware():
        app.add_middleware(middleware, **kwargs)
    with TestClient(app, base_url="http://localhost") as client:
        yield client


@pytest.mark.unit
def test_middleware_uses_only_configured_development_identity(client, caller_token):
    headers = {"Authorization": f"Bearer {caller_token}"} if caller_token else {}

    response = client.post("/mcp", json={}, headers=headers)

    assert response.status_code == 200
    assert response.json()["identity"] == "local-user@local-tenant"
    assert response.json()["claims"]["oid"] == "local-user"
    assert "roles" not in response.json()["claims"]


@pytest.mark.unit
@pytest.mark.parametrize("explicit_session", [False, True])
def test_object_transfer_cannot_select_another_owner_with_bearer_claims(
    client, development_server, caller_token, explicit_session
):
    session_id = development_server.session_manager.create_session(
        data={}, user_identity="other-user@other-tenant", user_token="other-token", token_claims={}
    )
    data = dill.dumps({"value": 1})
    payload = {"variable_name": "received", "data": base64.b64encode(data).decode(), "metadata": {}}
    if explicit_session:
        payload["session_id"] = session_id
    headers = {"Authorization": f"Bearer {caller_token}"} if caller_token else {}
    headers.update(
        {
            STREAMING_TRANSFER_VERSION_HEADER: STREAMING_TRANSFER_VERSION,
            STREAMING_TRANSFER_INFO_HEADER: encode_streaming_transfer_info(
                variable_name="received",
                session_id=session_id if explicit_session else "",
                metadata={},
                size_bytes=len(data),
                checksum_sha256=hashlib.sha256(data).hexdigest(),
            ),
        }
    )

    response = client.post("/object-transfer/receive", json=payload, headers=headers)

    assert response.status_code == (403 if explicit_session else 404)
    development_server.session_manager.execute_code_for_session.assert_not_awaited()
    development_server.activity_publisher.publish_nowait.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("explicit_session", [False, True])
def test_fixed_development_owner_can_still_receive_objects(client, development_server, caller_token, explicit_session):
    session_id = development_server.session_manager.create_session(
        data={}, user_identity="local-user@local-tenant", user_token="dev-token", token_claims={}
    )
    data = dill.dumps({"value": 1})
    headers = {"Authorization": f"Bearer {caller_token}"} if caller_token else {}
    headers.update(
        {
            STREAMING_TRANSFER_VERSION_HEADER: STREAMING_TRANSFER_VERSION,
            STREAMING_TRANSFER_INFO_HEADER: encode_streaming_transfer_info(
                variable_name="received",
                session_id=session_id if explicit_session else "",
                metadata={},
                size_bytes=len(data),
                checksum_sha256=hashlib.sha256(data).hexdigest(),
            ),
        }
    )

    response = client.post(
        "/object-transfer/receive",
        json={
            "variable_name": "received",
            "data": base64.b64encode(data).decode(),
            "metadata": {},
            "session_id": session_id if explicit_session else "",
        },
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["session_id"] == session_id
    development_server.session_manager.execute_code_for_session.assert_awaited_once()
