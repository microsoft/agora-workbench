"""Authentication and ownership checks on artifact HTTP downloads."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from agora_workbench.code_execution import CodeExecutionServer, ServerConfig
from agora_workbench.code_execution.auth import (
    AuthConfig,
    IdentityExtractor,
    TokenValidationError,
    TokenValidator,
    create_noop_auth_config,
)

pytestmark = pytest.mark.unit


class _TokenValidator(TokenValidator):
    async def validate(self, token: str, *, request_path: str = "/mcp", request_method: str = "POST") -> dict:
        identities = {"owner-token": "alice@tenant", "other-token": "bob@tenant"}
        if token not in identities:
            raise TokenValidationError("Invalid token")
        return {"sub": identities[token]}


class _IdentityExtractor(IdentityExtractor):
    def extract(self, claims: dict) -> str:
        return claims["sub"]


def _artifact_app(tmp_path, auth_config, owner="alice@tenant"):
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=auth_config,
    )
    artifact = tmp_path / "result.txt"
    artifact.write_text("owner's artifact")
    server.session_manager = MagicMock()
    server.session_manager.get_session.return_value = SimpleNamespace(user_identity=owner)
    record = SimpleNamespace(path=artifact, name="result.txt", mime_type="text/plain")
    server.session_manager.get_artifact_record.side_effect = lambda sid, token: (
        record if token == "valid-token" else None
    )
    app = Starlette()
    server._add_custom_endpoints(app)
    for middleware_cls, middleware_kwargs in server._create_middleware():
        app.add_middleware(middleware_cls, **middleware_kwargs)
    return server, TestClient(app)


@pytest.fixture
def artifact_client(tmp_path):
    return _artifact_app(
        tmp_path, AuthConfig(token_validator=_TokenValidator(), identity_extractor=_IdentityExtractor())
    )


@pytest.mark.parametrize(("token", "status"), [(None, 401), ("invalid-token", 401), ("other-token", 403)])
@pytest.mark.parametrize("method", ["get", "head"])
def test_artifact_url_does_not_authorize_anonymous_or_other_users(artifact_client, token, status, method):
    server, client = artifact_client
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}

    response = getattr(client, method)("/artifacts/alice-session/valid-token/result.txt", headers=headers)

    assert response.status_code == status
    server.session_manager.get_artifact_record.assert_not_called()


def test_owner_can_download_an_artifact(artifact_client):
    server, client = artifact_client

    response = client.get(
        "/artifacts/alice-session/valid-token/result.txt", headers={"Authorization": "Bearer owner-token"}
    )

    assert response.status_code == 200
    assert response.text == "owner's artifact"
    assert response.headers["cache-control"] == "private, no-store"
    server.session_manager.get_artifact_record.assert_called_once_with("alice-session", "valid-token")


@pytest.mark.parametrize("missing_session", [False, True])
def test_owner_gets_not_found_for_unknown_session_or_token(artifact_client, missing_session):
    server, client = artifact_client
    if missing_session:
        server.session_manager.get_session.side_effect = KeyError("missing")

    response = client.get(
        "/artifacts/alice-session/unknown-token/result.txt", headers={"Authorization": "Bearer owner-token"}
    )

    assert response.status_code == 404


def test_single_user_noop_development_keeps_direct_downloads(tmp_path):
    _, client = _artifact_app(tmp_path, create_noop_auth_config(), owner="dev-user@dev-tenant")

    response = client.get("/artifacts/dev-session/valid-token/result.txt")

    assert response.status_code == 200
