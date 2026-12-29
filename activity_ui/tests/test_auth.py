"""Tests for Activity UI app-layer auth on /events."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def _auth_disabled():
    """Disable auth for tests that don't need it."""
    with patch.dict("os.environ", {"ACTIVITY_UI_AUTH_DISABLED": "true"}):
        import activity_ui.auth as auth_mod

        auth_mod._validator = None  # Reset singleton
        yield
        auth_mod._validator = None


@pytest.fixture
def _auth_enabled():
    """Enable auth with test config."""
    env = {
        "ACTIVITY_UI_AUTH_DISABLED": "false",
        "ENTRA_TENANT_ID": "test-tenant-id",
        "ACTIVITY_UI_AUDIENCE": "api://test-audience",
        "ACTIVITY_UI_CLIENT_ID": "test-client-id",
    }
    with patch.dict("os.environ", env):
        import activity_ui.auth as auth_mod

        auth_mod._validator = None  # Reset singleton
        yield
        auth_mod._validator = None


@pytest.fixture
def client():
    """Fresh test client (re-creates app to pick up patched env)."""
    from activity_ui.server import create_app

    app = create_app()
    return TestClient(app)


class TestAuthDisabled:
    """When ACTIVITY_UI_AUTH_DISABLED=true, /events is open."""

    @pytest.mark.usefixtures("_auth_disabled")
    def test_post_events_no_token(self, client):
        resp = client.post(
            "/events",
            json={
                "type": "code_executed",
                "server": "test",
                "timestamp": time.time(),
                "event_type": "code_executed",
            },
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}

    @pytest.mark.usefixtures("_auth_disabled")
    def test_events_recent_open_without_token(self, client):
        """In dev mode, /events/recent is accessible without a stream token."""
        resp = client.get("/events/recent")
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_auth_disabled")
    def test_single_user_development_keeps_the_complete_feed(self, client):
        for owner in ["alice@tenant", "bob@tenant", None]:
            response = client.post("/events", json={"type": "code_executed", "server": "test", "user_identity": owner})
            assert response.status_code == 200

        assert len(client.get("/events/recent").json()) == 3


class TestAuthEnabled:
    """When auth is enabled, /events requires valid bearer token."""

    @pytest.mark.usefixtures("_auth_enabled")
    def test_post_events_no_token_returns_401(self, client):
        resp = client.post(
            "/events",
            json={
                "type": "code_executed",
                "server": "test",
                "timestamp": time.time(),
                "event_type": "code_executed",
            },
        )
        assert resp.status_code == 401

    @pytest.mark.usefixtures("_auth_enabled")
    def test_post_events_invalid_token_returns_401(self, client):
        resp = client.post(
            "/events",
            json={"type": "code_executed", "server": "test", "timestamp": time.time(), "event_type": "code_executed"},
            headers={"Authorization": "Bearer invalid.token.here"},
        )
        assert resp.status_code == 401


class TestStreamToken:
    """Stream token minting and validation for /stream and /events/recent."""

    @pytest.mark.usefixtures("_auth_enabled")
    def test_stream_no_token_returns_401(self, client):
        """Without a stream token, /stream returns 401."""
        with client.stream("GET", "/stream") as resp:
            assert resp.status_code == 401

    @pytest.mark.usefixtures("_auth_enabled")
    def test_events_recent_no_token_returns_401(self, client):
        """Without a stream token, /events/recent returns 401."""
        resp = client.get("/events/recent")
        assert resp.status_code == 401

    @pytest.mark.usefixtures("_auth_enabled")
    def test_stream_token_mint_and_use(self, client):
        """POST /stream-token sets cookie; /events/recent accepts it."""
        # Mint a stream token (simulating EasyAuth-protected path)
        mint_resp = client.post(
            "/stream-token",
            headers={"X-MS-CLIENT-PRINCIPAL-ID": "test-user-oid"},
        )
        assert mint_resp.status_code == 200
        assert mint_resp.headers.get("cache-control") == "no-store"

        # The cookie should be set
        assert "activity_stream_token" in mint_resp.cookies

        # Use the cookie to access /events/recent
        token = mint_resp.cookies["activity_stream_token"]
        resp = client.get("/events/recent", cookies={"activity_stream_token": token})
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_auth_enabled")
    def test_stream_token_query_param_fallback(self, client):
        """Stream token can be passed as query param for non-browser clients."""
        import activity_ui.auth as auth_mod

        token = auth_mod.mint_stream_token("test-user")
        resp = client.get(f"/events/recent?token={token}")
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_auth_enabled")
    def test_stream_token_expired(self, client):
        """Expired stream token returns 401."""
        import activity_ui.auth as auth_mod
        import jwt as pyjwt

        # Mint a token that's already expired
        payload = {
            "sub": "test-user",
            "purpose": "stream",
            "iat": int(time.time()) - 600,
            "exp": int(time.time()) - 1,
        }
        expired_token = pyjwt.encode(payload, auth_mod._STREAM_TOKEN_SECRET, algorithm="HS256")
        resp = client.get(f"/events/recent?token={expired_token}")
        assert resp.status_code == 401

    @pytest.mark.usefixtures("_auth_enabled")
    def test_stream_token_wrong_purpose(self, client):
        """Token with wrong purpose claim is rejected."""
        import activity_ui.auth as auth_mod
        import jwt as pyjwt

        payload = {
            "sub": "test-user",
            "purpose": "other",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        }
        bad_token = pyjwt.encode(payload, auth_mod._STREAM_TOKEN_SECRET, algorithm="HS256")
        resp = client.get(f"/events/recent?token={bad_token}")
        assert resp.status_code == 403

    @pytest.mark.usefixtures("_auth_enabled")
    def test_stream_token_bad_signature(self, client):
        """Token signed with wrong secret is rejected."""
        import jwt as pyjwt

        payload = {
            "sub": "test-user",
            "purpose": "stream",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        }
        bad_token = pyjwt.encode(payload, "wrong-secret", algorithm="HS256")
        resp = client.get(f"/events/recent?token={bad_token}")
        assert resp.status_code == 401


class TestHealthEndpoints:
    """Health endpoints are always open."""

    @pytest.mark.usefixtures("_auth_enabled")
    def test_health(self, client):
        assert client.get("/health").status_code == 200

    @pytest.mark.usefixtures("_auth_enabled")
    def test_healthz(self, client):
        assert client.get("/healthz").status_code == 200


@pytest.fixture
def _trusted_writer(_auth_enabled):
    import activity_ui.auth as auth_mod

    with patch.object(auth_mod._get_validator(), "validate", new=AsyncMock(return_value={})):
        yield


@pytest.mark.usefixtures("_trusted_writer")
class TestOwnerIsolation:
    @pytest.mark.parametrize("reader", ["alice@test-tenant-id", "bob@test-tenant-id", "alice@other-tenant"])
    def test_recent_events_only_include_the_reader_owner(self, client, reader):
        import activity_ui.auth as auth_mod

        for owner in ["alice@test-tenant-id", "bob@test-tenant-id", "alice@other-tenant"]:
            response = client.post(
                "/events",
                headers={"Authorization": "Bearer writer-token"},
                json={
                    "id": owner,
                    "type": "artifact_published",
                    "server": "test",
                    "user_identity": owner,
                    "saved_files": [{"download_url": f"https://server.example/artifacts/{owner}/token/file"}],
                    "remote_uri": f"https://server.example/artifacts/{owner}/token/image.png",
                },
            )
            assert response.status_code == 200

        token = auth_mod.mint_stream_token("reader", user_identity=reader)
        response = client.get("/events/recent", params={"token": token})

        assert response.status_code == 200
        assert [event["id"] for event in response.json()] == [reader]
        assert response.headers["cache-control"] == "no-store"

    def test_ingest_rejects_ownerless_events(self, client):
        response = client.post(
            "/events",
            headers={"Authorization": "Bearer writer-token"},
            json={"type": "code_executed", "server": "test"},
        )

        assert response.status_code == 422

    def test_proxy_identity_is_scoped_to_the_configured_tenant(self, client):
        import activity_ui.auth as auth_mod

        response = client.post("/stream-token", headers={"X-MS-CLIENT-PRINCIPAL-ID": "alice"})

        assert response.status_code == 200
        claims = auth_mod.validate_stream_token(response.cookies["activity_stream_token"])
        assert claims["user_identity"] == "alice@test-tenant-id"

    def test_stream_token_requires_a_proxy_identity(self, client):
        assert client.post("/stream-token").status_code == 401

    @pytest.mark.parametrize("subject", [None, "", " "])
    def test_owner_claim_does_not_replace_a_valid_subject(self, client, subject):
        import activity_ui.auth as auth_mod
        import jwt

        payload = {
            "purpose": "stream",
            "user_identity": "alice@test-tenant-id",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        }
        if subject is not None:
            payload["sub"] = subject
        token = jwt.encode(payload, auth_mod._STREAM_TOKEN_SECRET, algorithm="HS256")

        assert client.get("/events/recent", params={"token": token}).status_code == 401

    @pytest.mark.parametrize("endpoint", ["/events/recent", "/stream"])
    @pytest.mark.parametrize("owner", [None, "", []])
    def test_legacy_or_invalid_owner_tokens_require_refresh(self, client, endpoint, owner):
        import activity_ui.auth as auth_mod
        import jwt

        payload = {"sub": "alice", "purpose": "stream", "iat": int(time.time()), "exp": int(time.time()) + 300}
        if owner is not None:
            payload["user_identity"] = owner
        token = jwt.encode(payload, auth_mod._STREAM_TOKEN_SECRET, algorithm="HS256")

        response = client.get(endpoint, params={"token": token})

        assert response.status_code == 401

    def test_stream_replay_uses_the_validated_owner(self, client, monkeypatch):
        import json

        import activity_ui.auth as auth_mod
        import activity_ui.server as server_mod
        from starlette.responses import StreamingResponse

        async def first_event(generator):
            try:
                yield json.dumps(await anext(generator))
            finally:
                await generator.aclose()

        monkeypatch.setattr(
            server_mod, "EventSourceResponse", lambda generator: StreamingResponse(first_event(generator))
        )
        for owner in ["bob@test-tenant-id", "alice@test-tenant-id"]:
            client.post(
                "/events",
                headers={"Authorization": "Bearer writer-token"},
                json={"type": "code_executed", "server": "test", "user_identity": owner},
            )
        token = auth_mod.mint_stream_token("alice", user_identity="alice@test-tenant-id")

        response = client.get("/stream", params={"token": token})

        assert response.status_code == 200
        assert json.loads(response.json()["data"])["user_identity"] == "alice@test-tenant-id"
        assert not client.app.state.bus._subscribers


async def test_event_bus_filters_history_live_delivery_and_reconnects():
    from activity_ui.models import ActivityEvent
    from activity_ui.server import EventBus

    bus = EventBus()
    for owner in ["alice@tenant", "bob@tenant", None]:
        await bus.publish(ActivityEvent(type="code_executed", server="test", user_identity=owner))

    alice = await bus.subscribe("alice@tenant")
    bob = await bus.subscribe("bob@tenant")
    assert alice.get_nowait().user_identity == "alice@tenant"
    assert bob.get_nowait().user_identity == "bob@tenant"
    assert alice.empty() and bob.empty()

    for owner in ["alice@tenant", "bob@tenant", None]:
        await bus.publish(ActivityEvent(type="job_finished", server="test", user_identity=owner))

    assert alice.get_nowait().user_identity == "alice@tenant"
    assert bob.get_nowait().user_identity == "bob@tenant"
    assert alice.empty() and bob.empty()
    await bus.unsubscribe(alice)
    reconnected = await bus.subscribe("alice@tenant")
    assert [reconnected.get_nowait().user_identity for _ in range(reconnected.qsize())] == ["alice@tenant"] * 2
    assert all(event.user_identity == "alice@tenant" for event in bus.snapshot("alice@tenant"))
    assert len(bus.snapshot(None)) == 6
    await bus.unsubscribe(bob)
    await bus.unsubscribe(reconnected)
