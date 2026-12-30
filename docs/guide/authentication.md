# Authentication options

Agora Workbench uses a pluggable authentication architecture. Three abstract interfaces form the contract, with built-in implementations for Azure Entra ID and a no-op mode for local development.

## Architecture

Authentication is configured via an `AuthConfig` dataclass that bundles three providers:

```python
@dataclass
class AuthConfig:
    token_validator: TokenValidator
    identity_extractor: IdentityExtractor
    credential_provider_factory: Optional[Callable[[str], CredentialProvider]] = None
    www_authenticate_value: str = ""
```

| Interface | Responsibility |
|-----------|----------------|
| `TokenValidator` | Validates bearer tokens, returns decoded claims |
| `IdentityExtractor` | Derives a unique user identity string from claims |
| `CredentialProvider` | Provides credentials for downstream resource access |
| `credential_provider_factory` | Optional callable `(user_token) → CredentialProvider` for per-session credentials |

## Built-in configurations

### No-op (local development)

Disables token validation and uses a synthetic identity. Shared browser-origin
checks still apply:

```python
from agora_workbench.code_execution.auth import create_noop_auth_config

server = CodeExecutionServer(
    server_config=config,
    auth_config=create_noop_auth_config(),
)
```

Every request uses the configured development identity (`dev-user@dev-tenant`
by default). Bearer tokens and their identity claims are ignored. Set
`default_user_id` and `default_tenant_id` on `create_noop_auth_config()` to choose
that fixed identity; token claims cannot override it. All callers
therefore share one identity; no-op mode cannot provide multi-user ownership
isolation. Use a validating `AuthConfig` when callers must be distinguished,
including deployments behind an authenticated reverse proxy.

Arbitrary-object receipt at `/object-transfer/receive` is disabled under no-op
or open authentication unless the operator sets
`ServerConfig.allow_unauthenticated_object_transfer=True` for trusted,
single-user development. This separate acknowledgement does not authenticate
callers and does not replace the remote-bind acknowledgement below.

!!! warning
    Never use no-op auth in production. It does not validate client identity.
    Servers using it default to loopback and refuse non-loopback binds. If a
    loopback-only container port mapping or authenticated reverse proxy provides
    the external security boundary, set `AGORA_ALLOW_UNAUTHENTICATED_REMOTE=1`
    (or pass `allow_unauthenticated_remote=True`) to acknowledge that responsibility.

Protected endpoints in no-op/open mode require a trusted `Host` header, even
when listening on `0.0.0.0` or `::`. Loopback addresses, `localhost`, and the
explicit non-wildcard bind hostname/address are trusted. For additional proxy
or internal service names, set `AGORA_ALLOWED_HOSTS` to a comma-separated list
of exact hostnames or IP addresses without ports (for example,
`AGORA_ALLOWED_HOSTS=mcp.internal,dev.example.com`). Wildcard hostname patterns
are not supported. Untrusted or malformed Host headers receive HTTP 421;
the remote-bind acknowledgement does not disable this check.
`run_http()` also includes these exact names in FastMCP's HTTP host allowlist
when that API is available, preserving any existing FastMCP host entries and
host/origin protection mode. This keeps loopback reverse-proxy access working
when FastMCP's own request guard is enabled.

These endpoints also reject cross-origin browser requests,
including opaque (`null`) origins and same-site requests from a different origin.
POST requests must use `Content-Type: application/json` (optionally with
a charset). Native MCP and server-to-server JSON clients can still omit the
Authorization header. These checks also apply when an arbitrary bearer token is
supplied; such a token does not authenticate a no-op client. Health, catalog, and
OAuth discovery endpoints remain available without these restrictions.

### Azure Entra ID

Full production auth with JWT validation, user identity extraction, and downstream credential provisioning:

Install the Azure SDK extra first:

```bash
python -m pip install "agora-workbench[azure]>=0.3.0"
```

```python
from agora_workbench.code_execution.auth.entra import create_entra_auth_config

server = CodeExecutionServer(
    server_config=config,
    auth_config=create_entra_auth_config(),
)
```

Required environment variables:

| Variable | Description |
|----------|-------------|
| `ENTRA_CLIENT_ID` | App registration client ID |
| `ENTRA_TENANT_ID` | Azure AD tenant ID |

## Downstream credential provisioning

MCP servers often need to access downstream Azure resources (Storage, AI Search, etc.). The built-in `EntraCredentialProvider` uses Azure Managed Identity:

- **User-assigned identity** — set `AZURE_CLIENT_ID` to the managed identity client ID
- **System-assigned identity** — leave `AZURE_CLIENT_ID` unset

```python
from agora_workbench.code_execution.auth.entra import EntraCredentialProvider

# Tokens for downstream access (e.g., Azure Storage)
provider = EntraCredentialProvider()  # uses AZURE_CLIENT_ID if set
token = await provider.get_token("https://storage.azure.com/.default")
```

For local development without managed identity, use `create_noop_auth_config()` which provides a `NoOpCredentialProvider` that returns synthetic tokens.

## Middleware behavior

The `AuthMiddleware` (Starlette level) runs on every request:

- **Protected paths**: `/mcp`, `/object-transfer/*`, `/artifacts/*` — require valid bearer token
- **Browser origins**: protected paths reject requests with an `Origin` header unless
  explicitly listed in `AuthConfig.allowed_origins`, including in no-op mode
- **Bypassed paths**: `/health`, `/healthz`, `/catalog`, `/.well-known/*` — no auth required
- **On success**: stores token, claims, and user identity in request context
- **On failure**: rejects disallowed browser origins with 403 before token validation;
  authentication failures return 401 with RFC 9728 `WWW-Authenticate` for OAuth discovery

### Browser clients

Both code-execution and connector servers deny requests carrying `Origin` on
protected endpoints by default. Programmatic MCP and server-to-server clients
without `Origin` continue to work unchanged. The server does not infer a trusted
origin from the request's `Host` header.

Server operators can explicitly allow a browser application's origin in their
auth configuration, using either a custom `AuthConfig` or `dataclasses.replace`
with a built-in configuration:

```python
from dataclasses import replace

from agora_workbench.code_execution.auth import create_entra_auth_config

auth_config = replace(
    create_entra_auth_config(),
    allowed_origins=("https://workbench.example.com", "http://localhost:3000"),
)
```

Entries must match the browser's serialized HTTP(S) origin exactly: scheme, host,
and non-default port, with no trailing slash or path. Wildcards and opaque
`Origin: null` are not supported; malformed or duplicate Origin headers are
rejected. Configure origins before starting the server; middleware takes a
validated snapshot at initialization. This policy does not enable CORS, relax
transport-level host/origin checks, or replace authentication. Browser clients
may also need appropriate CORS configuration at their HTTP hosting boundary.

The allowlist does not override no-op/open-mode Host or JSON requirements,
or the same-origin and Fetch Metadata restrictions on execution and transfer
routes. An explicitly configured UI origin may make owner-checked artifact
`GET`/`HEAD` requests for local previews, including when the UI uses another port.
Requests must identify that configured origin through `Origin` or `Referer`;
conflicting browser metadata is rejected. Other same-origin browser requests
still require an explicitly configured origin when they carry `Origin`.
Object transfer remains server-to-server only: requests with `Origin` or
`Sec-Fetch-Site` are rejected even when the origin is configured.

Object-transfer requests additionally require `Content-Type: application/json`
(parameters such as `charset=utf-8` are accepted), alongside the required v2
protocol headers. Missing, duplicate, or other media types on v2 requests return
415 before the body is read or staged. The built-in senders already supply the
required JSON type.

The validated identity also travels with MCP HTTP request metadata. Discovery and
other sessionless activity remain caller-owned even before an execution session
exists or when a StreamableHTTP tool task does not inherit the HTTP handler's
context variables.
For this activity, validated request metadata takes precedence over an
inherited identity; context variables are used only when that metadata is absent.
Session-bound execution activity continues to use the session owner instead.
Execution and received-object activity capture ownership after authorization,
before further asynchronous work. Only failures before session acquisition use
request ownership. Incoming imports retain their original session-generation
admission across upload waits.
Session lookups capture the manager's lifecycle generation before authorization
awaits. Admission checks that generation, not Python object identity, so storage
backends may return copied or deserialized sessions without weakening reuse fencing.
Failed batch cancellations use caller ownership until the batch's parent session
has been authorized; later failures retain that verified session's ownership.
That ownership is captured before cancellation awaits cleanup, including when
the parent session is closed or its ID is reused during cancellation.
Send activity also captures the authorized session's ownership before awaiting
artifact materialization or publication. Both run under the captured generation's
resource lease, preventing ID reuse and resource cleanup until publication ends,
including failure or cancellation. Artifact downloads acquire the same admission
before opening the file and retain it throughout delivery, including HEAD and range
responses; stale responses fail closed if the ID was reused before admission.
Parallel batch cleanup registration is persisted before workers start, including
when storage returns independent session snapshots.
The manager also retains these cleanup resources by lifecycle generation, so an
overlapping execution's older snapshot cannot erase them. Parent registration
preserves the validated request's token and claims together; older managed snapshot
updates cannot roll back a concurrently saved credential refresh.
Catalog authorization and downstream credentials are rebound to the selected
pair before a session save; existing in-flight catalog snapshots retain their
own authorization view.
Parallel jobs bind their child session's owner before concurrency waits and
retain it through terminal publication, including failures and cancellation.
Their execution and result extraction share a generation-bound session lease.
Terminal background-job activity uses the job's retained owner snapshot, so
session teardown or reuse of its ID does not change the terminal event's owner.
Background-job trace reads are restricted to the job's original live kernel
generation and are skipped after teardown or replacement.

Artifact downloads additionally require the authenticated caller to own the
referenced session. A download URL alone no longer grants access. In authenticated
deployments, use a download client that supplies a bearer token accepted by the
source MCP server; ordinary browser links and image requests do not attach one.
Direct browser downloads remain available in single-user no-op development mode.
For inline previews from a local UI on another port, explicitly allow that UI's
origin before constructing the MCP server:

```python
from dataclasses import replace

from agora_workbench.code_execution.auth import create_noop_auth_config

auth_config = replace(
    create_noop_auth_config(),
    allowed_origins=("http://localhost:8080",),
)
```

Only artifact `GET`/`HEAD` requests receive this read-only exception. Session
ownership, trusted-host checks, and execution/transfer restrictions still apply.

## Custom auth implementations

Implement the three interfaces to integrate with any identity provider:

```python
from agora_workbench.code_execution.auth.base import (
    AccessToken,
    AuthConfig,
    CredentialProvider,
    IdentityExtractor,
    TokenValidator,
)

class MyTokenValidator(TokenValidator):
    async def validate(self, token: str, **kwargs) -> dict:
        # Validate JWT signature, expiry, audience
        claims = verify_token(token)
        return claims

class MyIdentityExtractor(IdentityExtractor):
    def extract(self, claims: dict) -> str | None:
        # Return a unique user identifier
        return claims.get("sub")

class MyCredentialProvider(CredentialProvider):
    async def get_token(self, scope: str) -> AccessToken:
        # Acquire token for downstream resource
        token = await my_token_source(scope)
        return AccessToken(token=token.value, expires_on=token.expires)

my_auth = AuthConfig(
    token_validator=MyTokenValidator(),
    identity_extractor=MyIdentityExtractor(),
    credential_provider_factory=lambda user_token: MyCredentialProvider(),
)

server = CodeExecutionServer(server_config=config, auth_config=my_auth)
```

### Using a custom AuthConfig with the connector CLI

Connector servers (`mcp-connector-server`) select their backend from the environment, so a custom `AuthConfig` can be injected without forking the CLI. Point `CONNECTOR_AUTH_FACTORY` at a `"module.path:factory"` returning an `AuthConfig`:

```python
# my_pkg/auth.py
from agora_workbench.code_execution.auth import AuthConfig

def create_auth_config() -> AuthConfig:
    return AuthConfig(
        token_validator=MyTokenValidator(),
        identity_extractor=MyIdentityExtractor(),
        protected_resource_metadata={"resource": "https://my-connector.example.com"},
    )
```

```bash
export CONNECTOR_AUTH_FACTORY="my_pkg.auth:create_auth_config"
mcp-connector-server
```

The attribute may be dotted (`my_pkg.auth:Backend.create`) to reach a classmethod. The package providing it must be installed in the connector's environment; if it can't be imported, the resolved attribute is missing, or the factory returns something other than an `AuthConfig`, the connector fails to start with an explicit error rather than falling back to another backend.

Alternatively, a downstream package can ship its own console script that reuses all of the CLI's environment parsing and server selection:

```python
# my_pkg/console.py
from agora_workbench.connector.cli import main

def run() -> None:
    main(auth_config_factory=create_auth_config)
```

An explicitly passed `auth_config_factory` takes precedence over `CONNECTOR_AUTH_FACTORY`, which takes precedence over the Entra ID variables.

### Connector auth resolution order

`build_auth_config()` selects a backend in this order:

| Precedence | Backend | Selected by |
|------------|---------|-------------|
| 1 | Caller-supplied factory | `main(auth_config_factory=...)` |
| 2 | Custom factory | `CONNECTOR_AUTH_FACTORY="module.path:factory"` |
| 3 | Entra ID | `ENTRA_CLIENT_ID` **and** `ENTRA_TENANT_ID` |
| 4 | No-op | `CONNECTOR_ALLOW_NOOP_AUTH=1` |

!!! warning "Unauthenticated startup is opt-in"
    If none of the above is configured, the connector **exits with a configuration error** instead of starting with authentication disabled. This means a missing or misspelled `ENTRA_CLIENT_ID` fails the deployment rather than quietly running unprotected. Setting only one of the two Entra variables is also an error. For local development, set `CONNECTOR_ALLOW_NOOP_AUTH=1` to explicitly request no-op auth.

## Agent-side credentials

On the agent side (client connecting to MCP servers), `auth/auth.py` provides a `ChainedTokenCredential` that tries in order:

1. `AzureCliCredential` — for local development (`az login`)
2. `ManagedIdentityCredential` — for deployed Azure resources
