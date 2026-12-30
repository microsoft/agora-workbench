"""App-layer authentication for Activity UI endpoints.

Follows the same architecture as ``code_execution.auth``:

- Abstract ``TokenValidator`` base class with async ``validate()`` method.
- ``EntraTokenValidator`` for production (PyJWT + JWKS, RS256, issuer/audience).
- ``NoOpTokenValidator`` for local development (accepts any token).

POST /events accepts managed-identity bearer tokens.
The validator checks signature, issuer, audience, expiry, and the ``roles``
claim containing ``ActivityEventWriter``.

GET /stream and /events/recent use a short-lived stream token (HMAC-SHA256)
delivered as an HttpOnly cookie. POST /stream-token requires an independently
validated Entra access token with the delegated ``Activity.Read`` scope and
the administrator-assigned ``ActivityEventReader`` role.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone

import jwt
from fastapi import HTTPException, Request, Response
from jwt import PyJWKClient

LOGGER = logging.getLogger(__name__)

# Microsoft identity platform OIDC configuration
_ENTRA_JWKS_URL_TEMPLATE = "https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"
_ENTRA_ISSUER_TEMPLATES = [
    "https://login.microsoftonline.com/{tenant_id}/v2.0",
    "https://sts.windows.net/{tenant_id}/",
]

_REQUIRED_ROLE = "ActivityEventWriter"
_REQUIRED_SCOPE = "Activity.Read"
_REQUIRED_READER_ROLE = "ActivityEventReader"


# ── Abstract base ────────────────────────────────────────────────────────────


class TokenValidationError(Exception):
    """Raised when token validation fails."""

    def __init__(self, message: str, status_code: int = 401):
        self.status_code = status_code
        super().__init__(message)


class TokenValidator(ABC):
    """Validates bearer tokens from incoming requests."""

    @abstractmethod
    async def validate(self, token: str) -> dict:
        """Validate a bearer token and return decoded claims.

        Raises:
            TokenValidationError: If the token is invalid.
        """
        raise NotImplementedError("Subclasses must implement validate().")


# ── Entra ID implementation ──────────────────────────────────────────────────


class EntraTokenValidator(TokenValidator):
    """Validates JWTs issued by Microsoft Entra ID using PyJWT.

    Fetches signing keys from the JWKS endpoint, verifies signature (RS256),
    and validates standard claims (exp, aud, iss) plus the ``roles`` claim.
    """

    def __init__(self, client_id: str, tenant_id: str, audience: str = ""):
        self._client_id = client_id
        self._tenant_id = tenant_id
        jwks_url = _ENTRA_JWKS_URL_TEMPLATE.format(tenant_id=tenant_id)
        self._jwks_client = PyJWKClient(jwks_url, cache_keys=True)
        # Accept multiple audience values (scoped URI, bare client ID, api:// prefix)
        self._valid_audiences: list[str] = []
        if audience:
            self._valid_audiences.append(audience)
        if client_id:
            self._valid_audiences.append(client_id)
            self._valid_audiences.append(f"api://{client_id}")
        self._valid_issuers = [t.format(tenant_id=tenant_id) for t in _ENTRA_ISSUER_TEMPLATES]

    async def _validate_token(self, token: str) -> dict:
        try:
            signing_key = await asyncio.to_thread(self._jwks_client.get_signing_key_from_jwt, token)
            payload = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=self._valid_audiences,
                issuer=self._valid_issuers,
                options={"require": ["exp"], "verify_exp": True, "verify_aud": True, "verify_iss": True},
            )
        except jwt.ExpiredSignatureError:
            raise TokenValidationError("Token is expired", status_code=401)
        except jwt.InvalidAudienceError:
            raise TokenValidationError("Token has invalid audience", status_code=401)
        except jwt.InvalidIssuerError:
            raise TokenValidationError("Token has invalid issuer", status_code=401)
        except jwt.PyJWKClientError as exc:
            LOGGER.error("JWKS key fetch failed: %s", exc)
            raise TokenValidationError(f"Failed to fetch signing keys: {exc}", status_code=401)
        except jwt.InvalidTokenError as exc:
            LOGGER.warning("Token validation failed: %s", exc)
            raise TokenValidationError(str(exc), status_code=401)

        return payload

    async def validate(self, token: str) -> dict:
        payload = await self._validate_token(token)
        # Check roles claim (normalize to list in case of unexpected type)
        roles = payload.get("roles", [])
        if not isinstance(roles, list):
            roles = [roles] if isinstance(roles, str) else []
        if _REQUIRED_ROLE not in roles:
            LOGGER.debug("Token missing required role %r, has: %s", _REQUIRED_ROLE, roles)
            raise TokenValidationError(f"Missing required role: {_REQUIRED_ROLE}", status_code=403)

        return payload


class EntraStreamReaderValidator(EntraTokenValidator):
    """Validate delegated browser access without granting event-writer privileges."""

    async def validate(self, token: str) -> dict:
        payload = await self._validate_token(token)
        scopes = payload.get("scp", "")
        if not isinstance(scopes, str) or _REQUIRED_SCOPE not in scopes.split():
            raise TokenValidationError(f"Missing required scope: {_REQUIRED_SCOPE}", status_code=403)
        roles = payload.get("roles", [])
        if not isinstance(roles, list) or _REQUIRED_READER_ROLE not in roles:
            raise TokenValidationError(f"Missing required role: {_REQUIRED_READER_ROLE}", status_code=403)
        subject = payload.get("oid") or payload.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise TokenValidationError("Token missing user identity", status_code=401)
        return payload


# ── No-op implementation (local dev) ─────────────────────────────────────────


class NoOpTokenValidator(TokenValidator):
    """Accepts any bearer token without validation.

    WARNING: Never use in production. Exists for local development only.
    """

    async def validate(self, token: str) -> dict:
        LOGGER.warning("NoOpTokenValidator: accepting token without validation (development mode)")
        # Try to decode payload for claims (no signature check)
        try:
            return jwt.decode(token, options={"verify_signature": False}) if token else {}
        except jwt.PyJWTError:
            return {}


# ── Factory ──────────────────────────────────────────────────────────────────


def create_token_validator(*, for_browser: bool = False) -> TokenValidator:
    """Create the appropriate TokenValidator based on environment configuration.

    Returns NoOpTokenValidator when ACTIVITY_UI_AUTH_DISABLED=true.
    Returns EntraTokenValidator when the tenant and either the audience or
    client ID are configured. Browser validation additionally requires the
    client ID and uses EntraStreamReaderValidator with only the UI client's audiences.
    Raises RuntimeError if auth is enabled but config is incomplete.
    """
    if os.getenv("ACTIVITY_UI_AUTH_DISABLED", "").lower() == "true":
        LOGGER.warning("Activity UI auth DISABLED — using NoOpTokenValidator")
        return NoOpTokenValidator()

    tenant_id = os.getenv("ENTRA_TENANT_ID", "")
    audience = os.getenv("ACTIVITY_UI_AUDIENCE", "")
    client_id = os.getenv("ACTIVITY_UI_CLIENT_ID", "")

    if not tenant_id or not (audience or client_id) or (for_browser and not client_id):
        raise RuntimeError(
            "Activity UI auth is enabled but not configured. "
            "Set ENTRA_TENANT_ID and ACTIVITY_UI_CLIENT_ID "
            "(ACTIVITY_UI_AUDIENCE alone supports event ingestion only), "
            "or set ACTIVITY_UI_AUTH_DISABLED=true for local development."
        )

    validator_type = EntraStreamReaderValidator if for_browser else EntraTokenValidator
    return validator_type(client_id=client_id, tenant_id=tenant_id, audience="" if for_browser else audience)


# ── FastAPI dependency ───────────────────────────────────────────────────────

# Validators are created lazily and reject incomplete production configuration.
_validator: TokenValidator | None = None
_browser_validator: TokenValidator | None = None


def _get_validator() -> TokenValidator:
    global _validator
    if _validator is None:
        _validator = create_token_validator()
    return _validator


def _get_browser_validator() -> TokenValidator:
    global _browser_validator
    if _browser_validator is None:
        _browser_validator = create_token_validator(for_browser=True)
    return _browser_validator


def browser_auth_config() -> dict:
    """Return public MSAL configuration; fail closed if browser auth is unconfigured."""
    if isinstance(_get_browser_validator(), NoOpTokenValidator):
        return {"enabled": False}
    client_id = os.environ["ACTIVITY_UI_CLIENT_ID"]
    return {
        "enabled": True,
        "clientId": client_id,
        "authority": f"https://login.microsoftonline.com/{os.environ['ENTRA_TENANT_ID']}",
        # Entra self-resource requests must identify the resource by its bare app GUID.
        "scope": f"{client_id}/{_REQUIRED_SCOPE}",
    }


async def require_browser_user(request: Request) -> str:
    """Authenticate the browser using a signed delegated token, never proxy identity headers."""
    validator = _get_browser_validator()
    if isinstance(validator, NoOpTokenValidator):
        return "anonymous"
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Missing bearer token")
    try:
        claims = await validator.validate(token.strip())
    except TokenValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    return claims.get("oid") or claims["sub"]


async def require_event_writer(request: Request) -> None:
    """FastAPI dependency that validates bearer tokens on /events.

    Raises HTTPException(401/403) on failure.
    """
    validator = _get_validator()

    # Extract bearer token
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        if isinstance(validator, NoOpTokenValidator):
            return
        raise HTTPException(status_code=401, detail="Missing bearer token")

    token = auth_header[7:]

    try:
        await validator.validate(token)
    except TokenValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


# ── Stream token (browser access to /stream and /events/recent) ──────────────

# Server-generated secret for HMAC-signed stream tokens.
# Rotates on restart — acceptable for short-lived tokens on single-replica.
_STREAM_TOKEN_SECRET: str = os.getenv("ACTIVITY_UI_STREAM_SECRET", "") or secrets.token_hex(32)
_STREAM_TOKEN_TTL_SECONDS = int(os.getenv("ACTIVITY_UI_STREAM_TOKEN_TTL", "300"))  # 5 min default
_STREAM_TOKEN_COOKIE = "activity_stream_token"
_STREAM_TOKEN_ALGORITHM = "HS256"


def mint_stream_token(subject: str, *, user_identity: str | None = None) -> str:
    """Create a short-lived HMAC stream token for browser SSE access."""
    now = time.time()
    payload = {
        "sub": subject,
        "user_identity": user_identity if user_identity is not None else subject,
        "purpose": "stream",
        "iat": int(now),
        "exp": int(now) + _STREAM_TOKEN_TTL_SECONDS,
    }
    return jwt.encode(payload, _STREAM_TOKEN_SECRET, algorithm=_STREAM_TOKEN_ALGORITHM)


def validate_stream_token(token: str) -> dict:
    """Validate a stream token. Returns claims or raises TokenValidationError."""
    try:
        claims = jwt.decode(
            token,
            _STREAM_TOKEN_SECRET,
            algorithms=[_STREAM_TOKEN_ALGORITHM],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.ExpiredSignatureError:
        raise TokenValidationError("Stream token expired", status_code=401)
    except jwt.MissingRequiredClaimError as exc:
        raise TokenValidationError(f"Stream token missing required claim: {exc}", status_code=401)
    except jwt.InvalidTokenError as exc:
        raise TokenValidationError(f"Invalid stream token: {exc}", status_code=401)

    if claims.get("purpose") != "stream":
        raise TokenValidationError("Token not valid for stream access", status_code=403)

    if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
        raise TokenValidationError("Stream token missing subject", status_code=401)
    if not isinstance(claims.get("user_identity"), str) or not claims["user_identity"].strip():
        raise TokenValidationError("Stream token missing owner identity; refresh the token", status_code=401)

    return claims


def stream_token_expiry(token: str) -> datetime | None:
    """Return the expiry time of a stream token (without full validation)."""
    try:
        claims = jwt.decode(
            token, _STREAM_TOKEN_SECRET, algorithms=[_STREAM_TOKEN_ALGORITHM], options={"verify_exp": False}
        )
        exp = claims.get("exp")
        return datetime.fromtimestamp(exp, tz=timezone.utc) if exp else None
    except jwt.InvalidTokenError:
        return None


def set_stream_token_cookie(response: Response, token: str) -> None:
    """Set the stream token as an HttpOnly, Secure, SameSite=Lax cookie."""
    response.set_cookie(
        key=_STREAM_TOKEN_COOKIE,
        value=token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=_STREAM_TOKEN_TTL_SECONDS,
        path="/",
    )


async def require_stream_reader(request: Request) -> dict:
    """FastAPI dependency that validates stream tokens on /stream and /events/recent.

    Checks the stream token cookie (HttpOnly, set by POST /stream-token).
    Falls back to query param for non-browser clients (e.g. curl for debugging).
    Returns validated claims dict.

    In NoOp mode (local dev), all requests are allowed.
    """
    validator = _get_validator()
    if isinstance(validator, NoOpTokenValidator):
        return {}

    # Check cookie first, then query param fallback
    token = request.cookies.get(_STREAM_TOKEN_COOKIE) or request.query_params.get("token")

    if not token:
        raise HTTPException(status_code=401, detail="Missing stream token")

    try:
        return validate_stream_token(token)
    except TokenValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
