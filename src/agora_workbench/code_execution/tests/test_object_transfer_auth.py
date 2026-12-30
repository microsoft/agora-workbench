"""Authentication and ownership regressions for arbitrary-object receipt."""

import base64
import hashlib
import json
import tempfile
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import dill
import httpx
import jwt
import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from .. import CodeExecutionServer, ServerConfig
from ..auth import AuthConfig, EntraIdentityExtractor, TokenValidator, create_noop_auth_config
from ..auth.base import TokenValidationError
from ..object_transfer import (
    STREAMING_TRANSFER_INFO_HEADER,
    STREAMING_TRANSFER_VERSION,
    STREAMING_TRANSFER_VERSION_HEADER,
    encode_streaming_transfer_info,
)

TEST_SIGNING_KEY = "object-transfer-tests-only-signing-key"


def _claims(user="owner"):
    return {
        "oid": user,
        "tid": "tenant",
        "aud": "transfer-tests",
        "iss": "https://issuer.example",
        "exp": int(time.time()) + 300,
    }


def _token(user="owner"):
    return jwt.encode(_claims(user), TEST_SIGNING_KEY, algorithm="HS256")


class _ValidatingTokens(TokenValidator):
    async def validate(self, token: str, *, request_path: str = "/mcp", request_method: str = "POST") -> dict:
        try:
            return jwt.decode(
                token,
                TEST_SIGNING_KEY,
                algorithms=["HS256"],
                audience="transfer-tests",
                issuer="https://issuer.example",
                options={"require": ["exp", "oid", "tid"]},
            )
        except jwt.PyJWTError as exc:
            raise TokenValidationError("Invalid bearer token") from exc


def _validating_auth():
    return AuthConfig(token_validator=_ValidatingTokens(), identity_extractor=EntraIdentityExtractor())


def _server(tmp_path, auth_config, *, allow_unauthenticated=False):
    server = CodeExecutionServer(
        server_config=ServerConfig(
            name="transfer_auth",
            description="Transfer authentication tests",
            type="uv",
            dependency_file="",
            auto_build=False,
            allow_unauthenticated_object_transfer=allow_unauthenticated,
        ),
        auth_config=auth_config,
        working_dir=tmp_path,
    )
    server.session_manager.get_session = Mock(
        return_value=SimpleNamespace(session_id="target-session", user_identity="owner@tenant", lifecycle_generation=1)
    )
    server.session_manager.session_resource_operation = Mock(return_value=nullcontext())
    server.session_manager.execute_code_for_session = AsyncMock(return_value=("", "", True, [], []))
    return server


def _app(server):
    app = server.mcp.http_app(transport="streamable-http")
    server._add_custom_endpoints(app)
    for middleware, kwargs in server._create_middleware():
        app.add_middleware(middleware, **kwargs)
    return app


def _request(data, session_id="target-session", *, streaming=True):
    metadata = {"source_server": "source", "transfer_id": "transfer-1"}
    headers = {"Content-Type": "application/json"}
    if streaming:
        headers.update(
            {
                STREAMING_TRANSFER_VERSION_HEADER: STREAMING_TRANSFER_VERSION,
                STREAMING_TRANSFER_INFO_HEADER: encode_streaming_transfer_info(
                    variable_name="received",
                    session_id=session_id,
                    metadata=metadata,
                    size_bytes=len(data),
                    checksum_sha256=hashlib.sha256(data).hexdigest(),
                ),
            }
        )
    return headers, json.dumps(
        {
            "variable_name": "received",
            "data": base64.b64encode(data).decode("ascii"),
            "metadata": metadata,
            "session_id": session_id,
        },
        separators=(",", ":"),
    ).encode()


@pytest.mark.parametrize("token_kind", ["empty", "opaque", "unsigned", "signed"])
async def test_noop_auth_ignores_all_token_supplied_identity_claims(token_kind):
    claims = {**_claims("another-user"), "roles": ["admin"]}
    token = {
        "empty": "",
        "opaque": "opaque-token",
        "unsigned": jwt.encode(claims, "", algorithm="none"),
        "signed": jwt.encode(claims, TEST_SIGNING_KEY, algorithm="HS256"),
    }[token_kind]
    auth = create_noop_auth_config(default_user_id="local-user", default_tenant_id="local-tenant")

    validated = await auth.token_validator.validate(token)

    assert auth.identity_extractor.extract(validated) == "local-user@local-tenant"
    assert "roles" not in validated


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("auth_mode", ["noop", "noop_with_required_header", "optional_header"])
def test_unauthenticated_receipt_requires_separate_operator_acknowledgement(
    tmp_path, monkeypatch, streaming, auth_mode
):
    auth = _validating_auth() if auth_mode == "optional_header" else create_noop_auth_config()
    auth.require_authorization_header = auth_mode == "noop_with_required_header"
    server = _server(tmp_path, auth)
    headers, body = _request(b"untrusted payload", streaming=streaming)
    headers["Authorization"] = f"Bearer {_token()}"
    body = body.replace(b'"metadata":{', b'"metadata":{"allow_unauthenticated_object_transfer":true,')
    monkeypatch.setenv("AGORA_ALLOW_UNAUTHENTICATED_REMOTE", "1")
    stream = Mock(side_effect=AssertionError("Denied transfers must not consume the body"))
    stage = Mock(side_effect=AssertionError("Denied transfers must not allocate staging files"))
    monkeypatch.setattr(Request, "stream", stream)

    with TestClient(_app(server), base_url="http://localhost") as client:
        monkeypatch.setattr(tempfile, "mkdtemp", stage)
        response = client.post("/object-transfer/receive", content=body, headers=headers)

    assert response.status_code == 403
    assert "validating authentication" in response.json()["error"]
    assert "allow_unauthenticated_object_transfer=True" in response.json()["hint"]
    stream.assert_not_called()
    stage.assert_not_called()
    server.session_manager.get_session.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("token_kind", ["missing", "unsigned", "wrong_signature"])
def test_invalid_authentication_rejects_receipt_before_body_or_staging(tmp_path, monkeypatch, streaming, token_kind):
    server = _server(tmp_path, _validating_auth())
    headers, body = _request(b"untrusted payload", streaming=streaming)
    if token_kind == "unsigned":
        headers["Authorization"] = "Bearer " + jwt.encode(_claims(), "", algorithm="none")
    elif token_kind == "wrong_signature":
        headers["Authorization"] = "Bearer " + jwt.encode(
            _claims(), "different-object-transfer-test-signing-key", algorithm="HS256"
        )
    stream = Mock(side_effect=AssertionError("Unauthenticated requests must not consume the body"))
    stage = Mock(side_effect=AssertionError("Unauthenticated requests must not allocate staging files"))
    monkeypatch.setattr(Request, "stream", stream)

    with TestClient(_app(server), base_url="http://localhost") as client:
        monkeypatch.setattr(tempfile, "mkdtemp", stage)
        response = client.post("/object-transfer/receive", content=body, headers=headers)

    assert response.status_code == 401
    stream.assert_not_called()
    stage.assert_not_called()
    server.session_manager.get_session.assert_not_called()
    server.session_manager.execute_code_for_session.assert_not_awaited()


def test_authenticated_receipt_rejects_a_different_session_owner(tmp_path):
    server = _server(tmp_path, _validating_auth())
    headers, body = _request(dill.dumps({"value": 1}))
    headers["Authorization"] = f"Bearer {_token('another-user')}"

    with TestClient(_app(server), base_url="http://localhost") as client:
        response = client.post("/object-transfer/receive", content=body, headers=headers)

    assert response.status_code == 403
    assert response.json()["error"] == "Not authorized to write to this session"
    server.session_manager.execute_code_for_session.assert_not_awaited()


@pytest.mark.parametrize("owner, expected_status", [("dev-user@dev-tenant", 200), ("owner@tenant", 403)])
def test_development_opt_in_uses_only_the_fixed_shared_identity(tmp_path, owner, expected_status):
    server = _server(tmp_path, create_noop_auth_config(), allow_unauthenticated=True)
    server.session_manager.get_session.return_value.user_identity = owner
    headers, body = _request(dill.dumps({"value": 1}))
    headers["Authorization"] = "Bearer " + jwt.encode(_claims(), "", algorithm="none")

    with TestClient(_app(server), base_url="http://localhost") as client:
        response = client.post("/object-transfer/receive", content=body, headers=headers)

    assert response.status_code == expected_status
    assert server.session_manager.execute_code_for_session.await_count == int(expected_status == 200)


async def test_authenticated_receipt_preserves_arbitrary_objects_in_the_owned_kernel(test_server, monkeypatch):
    monkeypatch.setattr(test_server, "auth_config", _validating_auth())
    token = _token()
    session_id = test_server.session_manager.create_session(
        data={}, user_identity="owner@tenant", user_token=token, token_claims=_claims()
    )
    data = dill.dumps({"values": {2, 3}, "double": lambda value: value * 2}, recurse=True)
    headers, body = _request(data, session_id)
    headers["Authorization"] = f"Bearer {token}"
    monkeypatch.setattr(
        dill, "load", Mock(side_effect=AssertionError("The hosting process must not deserialize objects"))
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(test_server)), base_url="http://localhost"
        ) as client:
            response = await client.post("/object-transfer/receive", content=body, headers=headers)

        assert response.status_code == 200, response.text
        assert response.json()["session_id"] == session_id
        stdout, stderr, success, _, _ = await test_server.session_manager.execute_code_for_session(
            session_id, "print(received['double'](6), sorted(received['values']))", timeout=10
        )
        assert success, stderr
        assert stdout.strip() == "12 [2, 3]"
        dill.load.assert_not_called()
    finally:
        await test_server.session_manager.aclose_session(session_id)
        test_server._clear_auth_context()
