"""Authentication and ownership checks on artifact HTTP downloads."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse
from starlette.testclient import TestClient

from agora_workbench.code_execution import CodeExecutionServer, ServerConfig
from agora_workbench.code_execution.auth import (
    AuthConfig,
    IdentityExtractor,
    TokenValidationError,
    TokenValidator,
    create_noop_auth_config,
)
from agora_workbench.code_execution.sessions.context import get_current_user_identity, set_current_user_identity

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
    server.session_manager.get_session.return_value = SimpleNamespace(user_identity=owner, lifecycle_generation=1)
    record = SimpleNamespace(path=artifact, name="result.txt", mime_type="text/plain")
    server.session_manager.get_artifact_record.side_effect = lambda sid, token: (
        record if token == "valid-token" else None
    )
    app = Starlette()
    server._add_custom_endpoints(app)
    for middleware_cls, middleware_kwargs in server._create_middleware():
        app.add_middleware(middleware_cls, **middleware_kwargs)
    return server, TestClient(app, base_url="http://localhost")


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


@pytest.mark.parametrize("method", ["get", "head"])
@pytest.mark.parametrize("browser_source", ["referer", "origin", "both"])
def test_explicitly_trusted_ui_origin_can_preview_local_artifacts(tmp_path, method, browser_source):
    auth = create_noop_auth_config()
    auth.allowed_origins = ("http://localhost:8080",)
    server, client = _artifact_app(tmp_path, auth, owner="dev-user@dev-tenant")
    headers = {"Sec-Fetch-Site": "same-site", "Sec-Fetch-Dest": "image"}
    if browser_source != "origin":
        headers["Referer"] = "http://localhost:8080/feed"
    if browser_source != "referer":
        headers["Origin"] = "http://localhost:8080"

    response = getattr(client, method)("/artifacts/dev-session/valid-token/result.txt", headers=headers)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    server.session_manager.get_artifact_record.assert_called_once()


@pytest.mark.parametrize(
    "headers",
    [
        {"Referer": "http://localhost:8081/feed", "Sec-Fetch-Site": "same-site"},
        {"Referer": "https://localhost:8080/feed", "Sec-Fetch-Site": "same-site"},
        {"Referer": "http://localhost:8080.attacker.example/feed", "Sec-Fetch-Site": "cross-site"},
        {"Referer": "http://user@localhost:8080/feed", "Sec-Fetch-Site": "same-site"},
        {"Referer": "http://localhost:8080/feed", "Origin": "http://other.example", "Sec-Fetch-Site": "cross-site"},
        {"Referer": "http://other.example/feed", "Origin": "http://localhost:8080", "Sec-Fetch-Site": "cross-site"},
        {"Referer": "http://localhost:8080/feed", "Sec-Fetch-Site": "invalid"},
        {"Sec-Fetch-Site": "same-site"},
        [("Referer", "http://localhost:8080/feed"), ("Referer", "http://localhost:8080/other")],
        [
            ("Referer", "http://localhost:8080/feed"),
            ("Sec-Fetch-Site", "same-site"),
            ("Sec-Fetch-Site", "cross-site"),
        ],
        {"Referer": "http://127.0.0.1:8080/feed", "Origin": "http://localhost:8080", "Sec-Fetch-Site": "same-site"},
    ],
)
def test_artifact_preview_origin_opt_in_rejects_untrusted_or_inconsistent_metadata(tmp_path, headers):
    auth = create_noop_auth_config()
    auth.allowed_origins = ("http://localhost:8080", "http://127.0.0.1:8080")
    server, client = _artifact_app(tmp_path, auth, owner="dev-user@dev-tenant")

    response = client.get("/artifacts/dev-session/valid-token/result.txt", headers=headers)

    assert response.status_code == 403
    server.session_manager.get_artifact_record.assert_not_called()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("post", "/mcp"),
        ("get", "/mcp"),
        ("post", "/object-transfer/receive"),
        ("post", "/artifacts/session/token/file"),
    ],
)
def test_trusted_preview_origin_does_not_relax_execution_or_transfer_policy(tmp_path, method, path):
    auth = create_noop_auth_config()
    auth.allowed_origins = ("http://localhost:8080",)
    server, client = _artifact_app(tmp_path, auth, owner="dev-user@dev-tenant")

    response = getattr(client, method)(
        path,
        headers={
            "Referer": "http://localhost:8080/feed",
            "Origin": "http://localhost:8080",
            "Sec-Fetch-Site": "same-site",
        },
    )

    assert response.status_code == 403
    server.session_manager.get_artifact_record.assert_not_called()


@pytest.mark.parametrize("configured,owner", [(False, "dev-user@dev-tenant"), (True, "other-user@tenant")])
def test_local_previews_require_origin_opt_in_and_session_ownership(tmp_path, configured, owner):
    auth = create_noop_auth_config()
    if configured:
        auth.allowed_origins = ("http://localhost:8080",)
    server, client = _artifact_app(tmp_path, auth, owner=owner)

    response = client.get(
        "/artifacts/other-session/valid-token/result.txt",
        headers={"Referer": "http://localhost:8080/feed", "Sec-Fetch-Site": "same-site"},
    )

    assert response.status_code == 403
    server.session_manager.get_artifact_record.assert_not_called()


@pytest.mark.parametrize("token,status", [(None, 401), ("other-token", 403), ("owner-token", 200)])
def test_trusted_preview_origin_still_requires_authenticated_owner(tmp_path, token, status):
    auth = AuthConfig(
        token_validator=_TokenValidator(),
        identity_extractor=_IdentityExtractor(),
        allowed_origins=("http://localhost:8080",),
    )
    server, client = _artifact_app(tmp_path, auth)
    headers = {
        "Origin": "http://localhost:8080",
        "Referer": "http://localhost:8080/feed",
        "Sec-Fetch-Site": "same-site",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    response = client.get("/artifacts/alice-session/valid-token/result.txt", headers=headers)

    assert response.status_code == status
    if status != 200:
        server.session_manager.get_artifact_record.assert_not_called()


@pytest.fixture
async def live_artifacts(session_storage):
    server = CodeExecutionServer(
        server_config=ServerConfig(name="test", type="uv", description="Test", dependency_file="# Test"),
        auth_config=AuthConfig(token_validator=_TokenValidator(), identity_extractor=_IdentityExtractor()),
    )
    manager = server.session_manager
    manager.config.data_manager_factory = lambda context: SimpleNamespace(cleanup=lambda: None)
    session_id = manager.create_session(
        data={}, user_identity="alice@tenant", user_token="owner-token", token_claims={}
    )
    artifact = manager._get_outputs_dir(session_id) / "result.txt"
    artifact.write_text("owner's artifact")
    record = manager._register_artifacts_from_diff(session_id, {}, manager._snapshot_outputs_dir(session_id))[0]
    url = f"/artifacts/{session_id}/{record['download_token']}/result.txt"
    app = Starlette()
    server._add_custom_endpoints(app)
    for middleware_cls, middleware_kwargs in server._create_middleware():
        app.add_middleware(middleware_cls, **middleware_kwargs)
    try:
        yield server, app, session_id, artifact, url
    finally:
        await manager.aclose_all_sessions()


@pytest.mark.parametrize("delivery", ["get", "head", "range", "error", "cancelled", "body", "body_cancelled"])
async def test_artifact_delivery_retains_generation_until_completion(monkeypatch, live_artifacts, delivery):
    server, app, session_id, artifact, url = live_artifacts
    manager = server.session_manager
    started, release = asyncio.Event(), asyncio.Event()
    deliver = FileResponse.__call__

    async def delayed_delivery(response, scope, receive, send):
        if delivery.startswith("body"):

            async def delayed_body(message):
                if message["type"] == "http.response.body":
                    started.set()
                    await release.wait()
                await send(message)

            await deliver(response, scope, receive, delayed_body)
            return
        started.set()
        await release.wait()
        if delivery == "error":
            raise RuntimeError("Delivery unavailable")
        await deliver(response, scope, receive, send)

    monkeypatch.setattr(FileResponse, "__call__", delayed_delivery)
    headers = {"Authorization": "Bearer owner-token"}
    if delivery == "range":
        headers["Range"] = "bytes=0-4"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://server") as client:
        request = asyncio.create_task(client.request("HEAD" if delivery == "head" else "GET", url, headers=headers))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            manager.close_session(session_id)
            await manager.await_kernel_shutdown(session_id)
            reused = False
            try:
                manager.create_session(
                    data={},
                    user_identity="bob@tenant",
                    user_token="other-token",
                    token_claims={},
                    session_id=session_id,
                )
            except ValueError:
                pass
            else:
                reused = True
                artifact.parent.mkdir(parents=True, exist_ok=True)
                artifact.write_text("replacement's private artifact")

            if delivery in {"cancelled", "body_cancelled"}:
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            else:
                release.set()
                if delivery == "error":
                    with pytest.raises(RuntimeError, match="Delivery unavailable"):
                        await request
                else:
                    response = await asyncio.wait_for(request, timeout=5)
                    assert response.status_code == (206 if delivery == "range" else 200)
                    assert response.text == (
                        "" if delivery == "head" else "owner" if delivery == "range" else "owner's artifact"
                    )
                    assert response.headers["content-length"] == str(
                        5 if delivery == "range" else len("owner's artifact")
                    )
            assert not reused
            await manager.aclose_session(session_id)
            manager.create_session(
                data={}, user_identity="bob@tenant", user_token="other-token", token_claims={}, session_id=session_id
            )
            assert manager.get_session(session_id).user_identity == "bob@tenant"
        finally:
            release.set()
            await asyncio.gather(request, return_exceptions=True)


async def test_artifact_delivery_does_not_delegate_a_session_path_beyond_its_lease(live_artifacts):
    _, app, _, _, url = live_artifacts

    async def pathsend_server(scope, receive, send):
        scope = {**scope, "extensions": {**scope.get("extensions", {}), "http.response.pathsend": {}}}

        async def send_bytes(message):
            assert message["type"] != "http.response.pathsend"
            await send(message)

        await app(scope, receive, send_bytes)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=pathsend_server), base_url="http://server"
    ) as client:
        response = await client.get(url, headers={"Authorization": "Bearer owner-token"})
    assert response.status_code == 200
    assert response.text == "owner's artifact"


async def test_artifact_response_rejects_reuse_before_delivery_admission(live_artifacts):
    server, app, session_id, artifact, url = live_artifacts
    manager = server.session_manager
    endpoint = next(route.endpoint for route in app.routes if route.name == "download_artifact")
    token = url.split("/")[3]
    previous = get_current_user_identity()
    set_current_user_identity("alice@tenant")
    try:
        response = await endpoint(Request({"type": "http", "path_params": {"session_id": session_id, "token": token}}))
    finally:
        set_current_user_identity(previous)
    await manager.aclose_session(session_id)
    manager.create_session(
        data={}, user_identity="bob@tenant", user_token="other-token", token_claims={}, session_id=session_id
    )
    artifact.write_text("replacement's private artifact")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=response), base_url="http://server") as client:
        delivered = await client.get(url)
    assert delivered.status_code == 404
    assert "replacement" not in delivered.text
