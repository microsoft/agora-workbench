"""Tests for Activity UI app-layer auth on /events."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient


@pytest.fixture
def _auth_disabled():
    """Disable auth for tests that don't need it."""
    with patch.dict("os.environ", {"ACTIVITY_UI_AUTH_DISABLED": "true"}):
        import activity_ui.auth as auth_mod

        auth_mod._validator = None  # Reset singleton
        auth_mod._browser_validator = None
        yield
        auth_mod._validator = None
        auth_mod._browser_validator = None


@pytest.fixture
def _auth_enabled():
    """Enable auth with test config."""
    env = {
        "ACTIVITY_UI_AUTH_DISABLED": "false",
        "ENTRA_TENANT_ID": "test-tenant-id",
        "ACTIVITY_UI_AUDIENCE": "api://test-audience",
        "ACTIVITY_UI_CLIENT_ID": "test-client-id",
        "ACTIVITY_UI_TRUST_PROXY_IDENTITY": "false",
    }
    with patch.dict("os.environ", env):
        import activity_ui.auth as auth_mod

        auth_mod._validator = None  # Reset singleton
        auth_mod._browser_validator = None
        yield
        auth_mod._validator = None
        auth_mod._browser_validator = None


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def browser_token(_auth_enabled, signing_key, monkeypatch):
    """Use real JWT validation with a local key in place of the network JWKS lookup."""
    import activity_ui.auth as auth_mod

    for validator in (auth_mod._get_browser_validator(), auth_mod._get_validator()):
        monkeypatch.setattr(
            validator._jwks_client, "get_signing_key_from_jwt", lambda _: SimpleNamespace(key=signing_key.public_key())
        )

    def mint(overrides=None, omit=(), key=signing_key, algorithm="RS256"):
        claims = {
            "iss": "https://login.microsoftonline.com/test-tenant-id/v2.0",
            "aud": "test-client-id",
            "sub": "test-user-sub",
            "oid": "test-user-oid",
            "scp": "Activity.Read",
            "roles": ["ActivityEventReader"],
            "iat": int(time.time()),
            "exp": int(time.time()) + 600,
        }
        claims.update(overrides or {})
        for claim in omit:
            claims.pop(claim, None)
        return jwt.encode(claims, key, algorithm=algorithm)

    return mint


@pytest.fixture
def _trusted_proxy(_auth_enabled):
    with patch.dict("os.environ", {"ACTIVITY_UI_TRUST_PROXY_IDENTITY": "true"}):
        yield


@pytest.fixture
def client():
    """Fresh test client (re-creates app to pick up patched env)."""
    from activity_ui.server import create_app

    app = create_app()
    return TestClient(app, base_url="https://testserver")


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
    def test_anonymous_stream_token_in_explicit_dev_mode(self, client):
        import activity_ui.auth as auth_mod

        response = client.post("/stream-token", headers={"X-MS-CLIENT-PRINCIPAL-ID": "untrusted"})
        assert response.status_code == 200
        assert auth_mod.validate_stream_token(response.cookies["activity_stream_token"])["sub"] == "anonymous"
        assert client.get("/auth/config").json() == {"enabled": False}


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
    @pytest.mark.parametrize("trust_proxy", [None, "false", "yes"])
    def test_untrusted_identity_header_cannot_mint_token(self, client, monkeypatch, trust_proxy):
        if trust_proxy is None:
            monkeypatch.delenv("ACTIVITY_UI_TRUST_PROXY_IDENTITY", raising=False)
        else:
            monkeypatch.setenv("ACTIVITY_UI_TRUST_PROXY_IDENTITY", trust_proxy)

        response = client.post("/stream-token", headers={"X-MS-CLIENT-PRINCIPAL-ID": "untrusted-user"})

        assert response.status_code == 401
        assert "activity_stream_token" not in response.cookies
        assert client.get("/events/recent").status_code == 401

    @pytest.mark.usefixtures("_trusted_proxy")
    @pytest.mark.parametrize("subject", [None, "", "   ", "proxy-user"])
    def test_legacy_proxy_flag_does_not_authorize_identity_headers(self, client, subject):
        headers = {} if subject is None else {"X-MS-CLIENT-PRINCIPAL-ID": subject}
        response = client.post("/stream-token", headers=headers)

        assert response.status_code == 401
        assert "activity_stream_token" not in response.cookies

    @pytest.mark.usefixtures("_auth_disabled")
    def test_local_development_mints_anonymous_token(self, client, monkeypatch):
        import activity_ui.auth as auth_mod

        monkeypatch.delenv("ACTIVITY_UI_TRUST_PROXY_IDENTITY", raising=False)
        response = client.post("/stream-token")

        assert response.status_code == 200
        assert auth_mod.validate_stream_token(response.cookies["activity_stream_token"])["sub"] == "anonymous"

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

    @pytest.mark.parametrize("audience", ["test-client-id", "api://test-client-id"])
    def test_stream_token_mint_and_use(self, client, browser_token, audience):
        """POST /stream-token sets cookie; /events/recent accepts it."""
        import activity_ui.auth as auth_mod

        mint_resp = client.post(
            "/stream-token",
            headers={
                "Authorization": f"Bearer {browser_token({'aud': audience})}",
                "X-MS-CLIENT-PRINCIPAL-ID": "forged-user",
            },
        )
        assert mint_resp.status_code == 200
        assert mint_resp.headers.get("cache-control") == "no-store"

        # The cookie should be set
        assert "activity_stream_token" in mint_resp.cookies
        assert auth_mod.validate_stream_token(mint_resp.cookies["activity_stream_token"])["sub"] == "test-user-oid"
        cookie = mint_resp.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie

        # Use the cookie to access /events/recent
        resp = client.get("/events/recent")
        assert resp.status_code == 200

        # A browser reader must not acquire publisher privileges.
        assert (
            client.post("/events", json={}, headers={"Authorization": f"Bearer {browser_token()}"}).status_code == 403
        )

    @pytest.mark.parametrize("audience", ["test-client-id", "api://test-client-id", "api://test-audience"])
    def test_publisher_authentication_is_preserved(self, client, browser_token, audience):
        token = browser_token({"aud": audience, "roles": ["ActivityEventWriter"]}, omit=("scp",))
        response = client.post(
            "/events",
            headers={"Authorization": f"Bearer {token}"},
            json={"type": "code_executed", "server": "test", "timestamp": time.time()},
        )
        assert response.status_code == 200

    @pytest.mark.usefixtures("_auth_enabled")
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"X-MS-CLIENT-PRINCIPAL-ID": "forged-user"},
            {
                "X-MS-CLIENT-PRINCIPAL-ID": "forged-user",
                "X-MS-CLIENT-PRINCIPAL": "eyJhdXRoX3R5cCI6ImFhZCIsImNsYWltcyI6W119",
            },
            {"X-MS-TOKEN-AAD-ID-TOKEN": "unvalidated-proxy-token"},
            {"Authorization": "Bearer "},
        ],
    )
    def test_untrusted_headers_cannot_mint_or_read(self, client, headers):
        response = client.post("/stream-token", headers=headers)
        assert response.status_code == 401
        assert "set-cookie" not in response.headers
        assert client.get("/events/recent", headers=headers).status_code == 401
        with client.stream("GET", "/stream", headers=headers) as response:
            assert response.status_code == 401

    @pytest.mark.parametrize(
        ("overrides", "omit", "status"),
        [
            ({"exp": int(time.time()) - 60}, (), 401),
            ({}, ("exp",), 401),
            ({"aud": "another-application"}, (), 401),
            ({"aud": "api://test-audience"}, (), 401),
            ({"iss": "https://login.microsoftonline.com/another-tenant/v2.0"}, (), 401),
            ({}, ("oid", "sub"), 401),
            ({"scp": "OtherActivity.Read"}, (), 403),
            ({"scp": ["Activity.Read"]}, (), 403),
            ({}, ("roles",), 403),
            ({"roles": []}, (), 403),
            ({"roles": ["ActivityEventWriter"]}, (), 403),
            ({"roles": ["OtherActivityEventReader"]}, (), 403),
            ({"roles": "ActivityEventReader"}, (), 403),
            ({"roles": {"ActivityEventReader": True}}, (), 403),
            ({}, ("scp",), 403),
            ({"roles": ["ActivityEventWriter"]}, ("scp",), 403),
        ],
    )
    def test_browser_token_claims_are_enforced(self, client, browser_token, overrides, omit, status):
        response = client.post(
            "/stream-token", headers={"Authorization": f"Bearer {browser_token(overrides, omit=omit)}"}
        )
        assert response.status_code == status
        assert "set-cookie" not in response.headers

    def test_browser_token_signature_is_verified(self, client, browser_token):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = browser_token(key=other_key)
        response = client.post("/stream-token", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401
        assert "set-cookie" not in response.headers

    def test_browser_token_algorithm_is_restricted(self, client, browser_token):
        token = browser_token(key="not-an-entra-signing-key-" * 2, algorithm="HS256")
        assert client.post("/stream-token", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    def test_browser_token_uses_subject_when_oid_missing(self, client, browser_token):
        import activity_ui.auth as auth_mod

        response = client.post("/stream-token", headers={"Authorization": f"Bearer {browser_token(omit=('oid',))}"})
        assert response.status_code == 200
        assert auth_mod.validate_stream_token(response.cookies["activity_stream_token"])["sub"] == "test-user-sub"

    @pytest.mark.usefixtures("_auth_enabled")
    def test_public_browser_auth_configuration(self, client):
        response = client.get("/auth/config")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "enabled": True,
            "clientId": "test-client-id",
            "authority": "https://login.microsoftonline.com/test-tenant-id",
            "scope": "test-client-id/Activity.Read",
        }

    @pytest.mark.usefixtures("_auth_enabled")
    def test_missing_browser_config_does_not_fall_back_to_headers(self, client, monkeypatch):
        monkeypatch.delenv("ACTIVITY_UI_CLIENT_ID")
        with pytest.raises(RuntimeError, match="auth is enabled but not configured"):
            client.post("/stream-token", headers={"X-MS-CLIENT-PRINCIPAL-ID": "forged-user"})

    def test_redirect_bridge_is_not_cached(self, client):
        response = client.get("/auth/redirect")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "/static/auth-redirect.js" in response.text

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
