"""
Base class for MCP servers providing shared HTTP hosting, auth middleware,
and standard endpoints.

Both CodeExecutionServer (kernel-backed) and ConnectorServer (proxy-only)
inherit from this to avoid divergence in their transport/auth layers.
"""

import logging
import os
from abc import ABC, abstractmethod
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlsplit

import uvicorn
from fastapi import HTTPException
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

if TYPE_CHECKING:
    from agora_workbench.code_execution.auth.base import AuthConfig

LOGGER = logging.getLogger(__name__)
ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR = "AGORA_ALLOW_UNAUTHENTICATED_REMOTE"


def _configured_allowed_hosts() -> set[str]:
    hosts = {host.strip().lower().strip("[]") for host in os.getenv("AGORA_ALLOWED_HOSTS", "").split(",")}
    allowed_hosts = set()
    for host in hosts:
        if not host or any(character in host for character in "*?[]"):
            continue
        if ":" in host:
            try:
                ip_address(host)
            except ValueError:
                continue
        allowed_hosts.add(host)
    return allowed_hosts


def _is_trusted_host(request: Request, bind_host: str) -> bool:
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or any(character.isspace() for character in hosts[0]):
        return False
    try:
        parsed = urlsplit(f"//{hosts[0]}")
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
        ):
            return False
        authority_host = hosts[0].rsplit(":", 1)[0] if parsed.port is not None else hosts[0]
        expected_host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        if authority_host.lower() != expected_host:
            return False
    except ValueError:
        return False

    trusted_hosts = _configured_allowed_hosts()
    normalized_bind_host = bind_host.strip().lower().strip("[]")
    # A wildcard listen address is not a trusted client-facing hostname.
    if normalized_bind_host not in {"", "0.0.0.0", "::"}:
        trusted_hosts.add(normalized_bind_host)
    return _is_loopback_bind_host(parsed.hostname) or parsed.hostname in trusted_hosts


def _is_same_origin(request: Request, source: str, *, is_referer: bool = False) -> bool:
    try:
        parsed = urlsplit(source)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or (not is_referer and (parsed.path or parsed.query or parsed.fragment))
        ):
            return False
        default_ports = {"http": 80, "https": 443}
        source_port = parsed.port if parsed.port is not None else default_ports[parsed.scheme]
        target_port = request.url.port if request.url.port is not None else default_ports[request.url.scheme]
        return (parsed.scheme, parsed.hostname, source_port) == (
            request.url.scheme,
            request.url.hostname,
            target_port,
        )
    except (ValueError, KeyError):
        return False


def _is_allowed_referer(source: str, allowed_origins: frozenset[str]) -> bool:
    if (
        not source.isascii()
        or any(ord(character) <= 32 or ord(character) == 127 for character in source)
        or "\\" in source
    ):
        return False
    try:
        parsed = urlsplit(source)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port == 0
        ):
            return False
        return f"{parsed.scheme}://{parsed.netloc}" in allowed_origins
    except ValueError:
        return False


def _is_loopback_bind_host(host: str) -> bool:
    normalized = host.strip()
    if normalized.lower() == "localhost":
        return True
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    try:
        address = ip_address(normalized)
    except ValueError:
        return False
    if getattr(address, "ipv4_mapped", None) is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def _allow_unauthenticated_remote_from_env() -> bool:
    raw_value = os.getenv(ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR, "")
    normalized = raw_value.strip().lower()
    if normalized in {"", "0", "false", "no", "off"}:
        return False
    if normalized in {"1", "true", "yes", "on"}:
        return True
    raise ValueError(
        f"Invalid {ALLOW_UNAUTHENTICATED_REMOTE_ENV_VAR}={raw_value!r} "
        "(expected one of: 1, true, yes, on, 0, false, no, off)."
    )


class BaseMCPServer(ABC):
    """Abstract base for MCP servers with shared HTTP hosting infrastructure.

    Subclasses must implement:
    - ``_startup()`` / ``_shutdown()``: lifecycle hooks
    - ``_health_payload()``: dict returned by GET /health
    - ``_catalog_payload()``: dict returned by GET /catalog
    - ``_extract_user_identity(token_data)``: extract user ID from claims

    Subclasses may override:
    - ``_create_middleware()``: to add or replace middleware layers
    - ``_add_custom_endpoints(app)``: to add server-specific routes
    - ``_auth_protected_paths()``: paths requiring Bearer auth
    - ``_auth_skip_paths()``: path prefixes that skip auth entirely
    """

    # These attributes must be set by subclass __init__
    mcp: FastMCP
    auth_config: "AuthConfig"
    entra_client_id: Optional[str]
    entra_tenant_id: Optional[str]

    def __init__(self) -> None:
        self._bind_host: str = "127.0.0.1"
        self._bind_port: int = 8000

    def _warn_if_oauth_metadata_unresolvable(self) -> None:
        """
        Warn when OAuth discovery will fail despite authorization being required.

        Without this, an unresolvable metadata document is silent at startup and
        only surfaces as a 404 from ``/.well-known/oauth-protected-resource`` for
        clients that rely on RFC 9728 discovery.
        """
        if not self.auth_config.require_authorization_header:
            return
        if self.auth_config.protected_resource_metadata is not None:
            return
        if self.entra_client_id and self.entra_tenant_id:
            return
        LOGGER.warning(
            "OAuth protected-resource metadata is unresolvable: authorization is required but neither "
            "AuthConfig.protected_resource_metadata nor Entra client/tenant IDs are configured. "
            "/.well-known/oauth-protected-resource will return 404 and OAuth discovery will fail for "
            "clients that depend on it."
        )

    # ========================================================================
    # Lifecycle (abstract)
    # ========================================================================

    @abstractmethod
    async def _startup(self) -> None:
        """Initialize server resources (called once before serving)."""
        raise NotImplementedError

    @abstractmethod
    async def _shutdown(self) -> None:
        """Clean up server resources."""
        raise NotImplementedError

    # ========================================================================
    # Endpoint payloads (abstract)
    # ========================================================================

    @abstractmethod
    async def _health_payload(self) -> dict[str, Any]:
        """Return the JSON body for GET /health."""
        raise NotImplementedError

    @abstractmethod
    async def _catalog_payload(self) -> dict[str, Any]:
        """Return the JSON body for GET /catalog."""
        raise NotImplementedError

    # ========================================================================
    # Auth helpers
    # ========================================================================

    @abstractmethod
    def _extract_user_identity(self, token_data: dict) -> Optional[str]:
        """Extract a unique user identity string from validated token claims."""
        raise NotImplementedError

    async def validate_token(self, token: str, request_path: str = "/mcp", request_method: str = "POST") -> dict:
        """Validate a bearer token using the configured TokenValidator.

        Returns decoded token claims if valid.
        Raises HTTPException if token is invalid.
        """
        from agora_workbench.code_execution.auth.base import TokenValidationError

        try:
            return await self.auth_config.token_validator.validate(
                token, request_path=request_path, request_method=request_method
            )
        except TokenValidationError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e))
        except HTTPException:
            raise
        except Exception as e:
            LOGGER.error("Token validation error: %s", e, exc_info=True)
            raise HTTPException(status_code=401, detail=f"Token validation failed: {e}")

    # ========================================================================
    # HTTP hosting
    # ========================================================================

    def _allows_unauthenticated_access(self) -> bool:
        return not self.auth_config.require_authorization_header or bool(
            getattr(self.auth_config.token_validator, "accepts_unvalidated_tokens", False)
        )

    def _validate_http_bind(self, host: str, allow_unauthenticated_remote: bool) -> None:
        if not self._allows_unauthenticated_access() or _is_loopback_bind_host(host):
            return
        if not allow_unauthenticated_remote:
            allow_unauthenticated_remote = _allow_unauthenticated_remote_from_env()
        if not allow_unauthenticated_remote:
            raise ValueError(
                f"Refusing to bind an unauthenticated MCP server to non-loopback host {host!r}. "
                "No-op/open authentication accepts requests without validating their identity, and this server "
                "may expose code execution. Bind to 127.0.0.1/::1, configure real authentication, or pass "
                "allow_unauthenticated_remote=True only after confirming an external network boundary prevents "
                "untrusted access."
            )
        LOGGER.warning(
            "Binding an unauthenticated MCP server to non-loopback host %r because an explicit insecure-network "
            "acknowledgement was provided. Ensure a firewall, loopback-only port mapping, or authenticated reverse "
            "proxy prevents untrusted access.",
            host,
        )

    async def run_http(
        self,
        host: str = "127.0.0.1",
        port: int = 8000,
        *,
        allow_unauthenticated_remote: bool = False,
    ) -> None:
        """Run the MCP server with StreamableHTTP transport."""
        self._validate_http_bind(host, allow_unauthenticated_remote)
        self._bind_host = host
        self._bind_port = port

        await self._startup()

        # FastMCP >=3.4.3 auto-enables DNS-rebinding protection when
        # settings.host is a localhost variant, rejecting requests whose Host
        # header isn't in a localhost allowlist (HTTP 421). This breaks
        # service-to-service /catalog fetches from connectors/routers over
        # internal hostnames. Only override when the current setting would
        # trigger protection and the actual bind host is non-localhost.
        import fastmcp as _fastmcp

        if _is_loopback_bind_host(_fastmcp.settings.host) and not _is_loopback_bind_host(host):
            _fastmcp.settings.host = host

        # Older FastMCP releases have no separate HTTP host allowlist.
        http_app_options: dict[str, Any] = {}
        allowed_hosts = _configured_allowed_hosts()
        if self._allows_unauthenticated_access() and allowed_hosts and hasattr(_fastmcp.settings, "http_allowed_hosts"):
            normalized_bind_host = host.strip().lower().strip("[]")
            if normalized_bind_host not in {"", "0.0.0.0", "::"}:
                allowed_hosts.add(normalized_bind_host)
            http_app_options["allowed_hosts"] = [*(_fastmcp.settings.http_allowed_hosts or []), *sorted(allowed_hosts)]

        # Build the Streamable HTTP app without changing FastMCP's protection mode.
        app = self.mcp.http_app(transport="streamable-http", **http_app_options)

        # Add middleware (outermost-last ordering per Starlette convention)
        for middleware_cls, middleware_kwargs in self._create_middleware():
            app.add_middleware(middleware_cls, **middleware_kwargs)

        # Add endpoints
        self._add_custom_endpoints(app)

        # Run with uvicorn
        config = uvicorn.Config(app, host=host, port=port, log_level="info", ws="wsproto")
        server = uvicorn.Server(config)
        await server.serve()

    # ========================================================================
    # Standard endpoints
    # ========================================================================

    def _add_custom_endpoints(self, app) -> None:
        """Add standard endpoints. Subclasses should call super() then add their own."""
        server = self

        async def health_check(request: Request):
            payload = await server._health_payload()
            return JSONResponse(payload)

        app.routes.append(Route("/health", health_check, methods=["GET"]))
        app.routes.append(Route("/healthz", health_check, methods=["GET"]))

        async def catalog(request: Request):
            payload = await server._catalog_payload()
            return JSONResponse(payload)

        app.routes.append(Route("/catalog", catalog, methods=["GET"]))

        # OAuth 2.0 Protected Resource Metadata (RFC 9728)
        async def protected_resource_metadata(request: Request):
            # Provider-supplied metadata wins, so any identity provider can
            # describe itself without the server composing a provider-specific
            # document from its own attributes. AuthConfig validates the document
            # on construction, so any non-None value is safe to serve as-is.
            configured = server.auth_config.protected_resource_metadata
            if configured is not None:
                return JSONResponse(configured)
            if not server.entra_client_id or not server.entra_tenant_id:
                # When no Entra IDs are configured (e.g. noop auth), return a
                # minimal valid metadata document indicating no authorization is
                # required. This prevents agents that attempt OAuth discovery
                # (e.g. gh cli) from erroring on a 404 while remaining
                # compatible with agents that skip discovery entirely.
                if not server.auth_config.require_authorization_header:
                    host = request.headers.get("host", "localhost")
                    scheme = request.url.scheme
                    resource_url = f"{scheme}://{host}"
                    return JSONResponse(
                        {
                            "resource": resource_url,
                            "authorization_servers": [],
                            "bearer_methods_supported": ["header"],
                        }
                    )
                return JSONResponse(
                    {"error": "OAuth protected-resource metadata is not available."},
                    status_code=404,
                )
            return JSONResponse(
                {
                    "resource": f"api://{server.entra_client_id}",
                    "authorization_servers": [f"https://login.microsoftonline.com/{server.entra_tenant_id}/v2.0"],
                    "scopes_supported": [f"api://{server.entra_client_id}/.default"],
                    "bearer_methods_supported": ["header"],
                }
            )

        app.routes.append(Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]))

        # OAuth Authorization Server Metadata (RFC 8414)
        # The Copilot CLI (and similar agents) probe these well-known endpoints
        # during OAuth discovery. When running with noop auth, return a minimal
        # valid metadata document so the client doesn't interpret a 404 as a
        # failed discovery and throw MCPOAuthError.
        async def oauth_authorization_server_metadata(request: Request):
            if not server.auth_config.require_authorization_header:
                host = request.headers.get("host", "localhost")
                scheme = request.url.scheme
                issuer = f"{scheme}://{host}"
                return JSONResponse(
                    {
                        "issuer": issuer,
                        "authorization_endpoint": f"{issuer}/authorize",
                        "token_endpoint": f"{issuer}/token",
                        "response_types_supported": ["code"],
                        "grant_types_supported": ["authorization_code"],
                    }
                )
            return JSONResponse(
                {"error": "OAuth authorization server metadata is not available."},
                status_code=404,
            )

        for path in [
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
        ]:
            app.routes.append(Route(path, oauth_authorization_server_metadata, methods=["GET"]))

    # ========================================================================
    # Auth middleware
    # ========================================================================

    def _auth_protected_paths(self) -> list[str]:
        """Paths that require Bearer token authentication (exact match).

        Subclasses can override to protect additional paths.
        """
        return ["/mcp"]

    def _auth_skip_prefixes(self) -> list[str]:
        """Path prefixes that skip authentication entirely.

        Subclasses can override to add more skip prefixes.
        """
        return ["/health", "/healthz", "/.well-known/", "/catalog"]

    def _auth_read_only_paths(self) -> list[str]:
        """Owner-checked read paths that may accept an explicitly allowed browser origin."""
        return []

    def _create_middleware(self) -> list[tuple[type, dict]]:
        """Create Starlette middleware list as (middleware_class, kwargs) tuples.

        The base implementation provides:
        - MCP session ID extraction middleware
        - Auth middleware (browser-origin checks and Bearer token validation)

        Subclasses can override to add additional middleware or change behavior.
        """
        from agora_workbench.code_execution.sessions.context import (
            AUTHENTICATED_USER_SCOPE_KEY,
            set_current_request_token,
            set_current_token_claims,
            set_current_user_identity,
        )

        middleware: list[tuple[type, dict]] = []
        server = self

        class MCPSessionMiddleware:
            """Extract MCP session ID from headers and store in ASGI scope."""

            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                if scope["type"] != "http":
                    await self.app(scope, receive, send)
                    return

                path = scope.get("path", "")
                if path == "/mcp":
                    headers = dict(scope.get("headers", []))
                    mcp_session_id = headers.get(b"mcp-session-id", b"").decode("utf-8")
                    scope["mcp_session_id"] = mcp_session_id or None

                await self.app(scope, receive, send)

        class AuthMiddleware:
            """Browser-origin protection and auth with RFC 9728 WWW-Authenticate."""

            def __init__(self, app, server_instance, www_authenticate, require_authorization_header):
                self.app = app
                self.server_instance = server_instance
                self.www_authenticate = www_authenticate.encode("utf-8") if www_authenticate else b""
                self.require_authorization_header = require_authorization_header
                self.allowed_origins = server_instance.auth_config.get_allowed_origins()

            async def __call__(self, scope, receive, send):
                if scope["type"] != "http":
                    await self.app(scope, receive, send)
                    return

                path = scope.get("path", "")

                # Skip auth for configured prefixes
                for prefix in self.server_instance._auth_skip_prefixes():
                    if path == prefix or path.startswith(prefix):
                        await self.app(scope, receive, send)
                        return

                # Check if path requires auth
                protected_paths = self.server_instance._auth_protected_paths()
                requires_auth = any(path == p or path.startswith(p) for p in protected_paths)

                if not requires_auth:
                    await self.app(scope, receive, send)
                    return

                request = Request(scope)
                unauthenticated_access = self.server_instance._allows_unauthenticated_access()
                if unauthenticated_access and not _is_trusted_host(request, self.server_instance._bind_host):
                    await JSONResponse(
                        {"error": "Untrusted Host header with unauthenticated access."},
                        status_code=421,
                    )(scope, receive, send)
                    return

                origins = [value for name, value in scope.get("headers", []) if name.lower() == b"origin"]
                if origins and (len(origins) != 1 or origins[0].decode("latin-1") not in self.allowed_origins):
                    await send(
                        {"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"text/plain")]}
                    )
                    await send({"type": "http.response.body", "body": b"Browser origin is not allowed."})
                    return

                # No-op identities cannot distinguish a trusted client from a
                # browser submitting a request on behalf of an unrelated site.
                if unauthenticated_access:
                    browser_headers = request.headers
                    fetch_sites = browser_headers.getlist("sec-fetch-site")
                    browser_origins = browser_headers.getlist("origin")
                    referers = browser_headers.getlist("referer")
                    trusted_read = (
                        bool(self.allowed_origins)
                        and request.method in {"GET", "HEAD"}
                        and any(
                            path == prefix or path.startswith(prefix)
                            for prefix in self.server_instance._auth_read_only_paths()
                        )
                        and len(browser_origins) <= 1
                        and len(referers) <= 1
                        and len(fetch_sites) <= 1
                        and bool(browser_origins or referers)
                        and all(origin in self.allowed_origins for origin in browser_origins)
                        and all(_is_allowed_referer(referer, self.allowed_origins) for referer in referers)
                        and (
                            not browser_origins
                            or not referers
                            or _is_allowed_referer(referers[0], frozenset(browser_origins))
                        )
                        and all(site in {"same-origin", "same-site", "cross-site", "none"} for site in fetch_sites)
                    )
                    if not trusted_read and (
                        any(site not in {"same-origin", "none"} for site in fetch_sites)
                        or any(not _is_same_origin(request, origin) for origin in browser_origins)
                        or any(not _is_same_origin(request, referer, is_referer=True) for referer in referers)
                    ):
                        await JSONResponse(
                            {"error": "Cross-origin requests are not allowed with unauthenticated access."},
                            status_code=403,
                        )(scope, receive, send)
                        return

                    if scope.get("method", "POST") == "POST":
                        content_types = browser_headers.getlist("content-type")
                        if (
                            len(content_types) != 1
                            or content_types[0].split(";", 1)[0].strip().lower() != "application/json"
                        ):
                            await JSONResponse(
                                {"error": "Unauthenticated requests require Content-Type: application/json."},
                                status_code=415,
                            )(scope, receive, send)
                            return

                headers = dict(scope.get("headers", []))
                auth_header = headers.get(b"authorization", b"").decode("utf-8")

                # Build 401 response headers
                resp_401_headers: list[tuple[bytes, bytes]] = [(b"content-type", b"text/plain")]
                if self.www_authenticate:
                    resp_401_headers.append((b"www-authenticate", self.www_authenticate))

                if auth_header and auth_header.startswith("Bearer "):
                    token = auth_header.removeprefix("Bearer ")
                elif self.require_authorization_header:
                    await send({"type": "http.response.start", "status": 401, "headers": resp_401_headers})
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"Missing or invalid Authorization header. Please provide a valid Bearer token.",
                        }
                    )
                    return
                else:
                    token = ""

                try:
                    request_method = scope.get("method", "POST")
                    token_data = await self.server_instance.validate_token(
                        token, request_path=path, request_method=request_method
                    )

                    user_identity = self.server_instance._extract_user_identity(token_data)
                    if not user_identity:
                        await send({"type": "http.response.start", "status": 401, "headers": resp_401_headers})
                        await send(
                            {
                                "type": "http.response.body",
                                "body": b"Token missing required user identity claims.",
                            }
                        )
                        return

                    # Store auth context for downstream handlers.
                    # When no Authorization header was provided (noop/open auth),
                    # use a synthetic placeholder so downstream code that forwards
                    # tokens (e.g. ServerPublisher) has a non-empty value.
                    set_current_request_token(token or "noop-dev-token")
                    set_current_token_claims(token_data)
                    set_current_user_identity(user_identity)
                    # MCP request metadata carries this scope into transport tasks
                    # that do not inherit the HTTP handler's ContextVars.
                    scope[AUTHENTICATED_USER_SCOPE_KEY] = user_identity

                except HTTPException as e:
                    resp_headers: list[tuple[bytes, bytes]] = [(b"content-type", b"text/plain")]
                    if e.status_code == 401 and self.www_authenticate:
                        resp_headers.append((b"www-authenticate", self.www_authenticate))
                    await send({"type": "http.response.start", "status": e.status_code, "headers": resp_headers})
                    await send({"type": "http.response.body", "body": e.detail.encode("utf-8")})
                    return

                except Exception as exc:
                    LOGGER.warning("Token validation failed: %s", exc, exc_info=True)
                    await send({"type": "http.response.start", "status": 401, "headers": resp_401_headers})
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"Authentication failed. Please provide a valid Bearer token.",
                        }
                    )
                    return

                await self.app(scope, receive, send)

        # MCPSessionMiddleware added first (runs outermost per Starlette convention)
        middleware.append((MCPSessionMiddleware, {}))

        # Resolve WWW-Authenticate value
        # When require_authorization_header is disabled (noop/open mode), skip
        # the WWW-Authenticate header entirely to avoid triggering OAuth discovery
        # flows in MCP clients.
        if not server.auth_config.require_authorization_header:
            www_authenticate = ""
        elif server.auth_config.www_authenticate_value:
            www_authenticate = server.auth_config.www_authenticate_value
        else:
            public_base_url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
            if public_base_url:
                metadata_url = f"{public_base_url}/.well-known/oauth-protected-resource"
            else:
                metadata_url = "/.well-known/oauth-protected-resource"
            www_authenticate = f'Bearer resource_metadata="{metadata_url}"'

        middleware.append(
            (
                AuthMiddleware,
                {
                    "server_instance": server,
                    "www_authenticate": www_authenticate,
                    "require_authorization_header": server.auth_config.require_authorization_header,
                },
            )
        )

        return middleware
