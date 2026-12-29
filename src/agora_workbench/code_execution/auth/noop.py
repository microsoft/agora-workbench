"""
No-op / development authentication implementations.

Provides auth implementations that bypass real token validation, suitable
for local development, testing, and environments without an identity
provider configured.
"""

import logging
import time
from typing import Optional

from .base import (
    AccessToken,
    AuthConfig,
    CredentialProvider,
    IdentityExtractor,
    TokenValidator,
)

LOGGER = logging.getLogger(__name__)


class NoOpTokenValidator(TokenValidator):
    """
    Accepts any bearer token without validation.

    **WARNING**: This should never be used in production. It exists solely
    for local development and integration testing where no identity provider
    is available.

    Always returns a synthetic claims dict with the configured development
    identity. Bearer tokens are ignored, including their identity claims.
    All callers share this identity; this is not multi-user authentication.
    """

    accepts_unvalidated_tokens = True

    def __init__(self, default_user_id: str = "dev-user", default_tenant_id: str = "dev-tenant"):
        self._default_user_id = default_user_id
        self._default_tenant_id = default_tenant_id

    async def validate(self, token: str, *, request_path: str = "/mcp", request_method: str = "POST") -> dict:
        LOGGER.warning("NoOpTokenValidator: accepting token without validation (development mode)")

        return {
            "oid": self._default_user_id,
            "tid": self._default_tenant_id,
            "sub": self._default_user_id,
            "name": "Development User",
            "preferred_username": "dev@localhost",
        }


class NoOpIdentityExtractor(IdentityExtractor):
    """
    Returns the configured development identity, ignoring all supplied claims.

    No-op mode is single-user: it does not establish caller identities or
    provide isolation between clients sharing the development server.
    """

    def __init__(self, default_identity: str = "dev-user@dev-tenant"):
        self._default = default_identity

    def extract(self, claims: dict) -> Optional[str]:
        return self._default


class NoOpCredentialProvider(CredentialProvider):
    """
    Returns a static/dummy token for downstream calls.

    Useful when the server does not need to call authenticated external
    services, or when running against local emulators (Azurite, etc.).
    """

    def __init__(self, static_token: str = "no-op-token"):
        self._token = static_token

    async def get_token(self, scope: str) -> AccessToken:
        LOGGER.debug(f"NoOpCredentialProvider: returning static token for scope {scope}")
        return AccessToken(self._token, int(time.time()) + 3600)


def create_noop_auth_config(
    default_user_id: str = "dev-user",
    default_tenant_id: str = "dev-tenant",
) -> AuthConfig:
    """
    Create an AuthConfig that bypasses real authentication.

    Suitable for:
    - Local development without Azure/identity provider
    - Integration tests
    - Trusted, single-user environments with an external access boundary

    Args:
        default_user_id: Fixed development user ID, independent of bearer tokens.
        default_tenant_id: Fixed development tenant ID, independent of bearer tokens.
            Bearer token claims are ignored; all callers share this identity.

    Returns:
        An AuthConfig with no-op implementations.
    """
    LOGGER.warning("Creating no-op auth configuration. This MUST NOT be used in production — tokens are not validated.")

    token_validator = NoOpTokenValidator(default_user_id=default_user_id, default_tenant_id=default_tenant_id)
    identity_extractor = NoOpIdentityExtractor(default_identity=f"{default_user_id}@{default_tenant_id}")

    def credential_factory(_user_token: str) -> CredentialProvider:
        return NoOpCredentialProvider()

    return AuthConfig(
        token_validator=token_validator,
        identity_extractor=identity_extractor,
        credential_provider_factory=credential_factory,
        www_authenticate_value="",
        require_authorization_header=False,
    )
