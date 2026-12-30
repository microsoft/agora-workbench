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

Disables authentication entirely — all requests are accepted with a synthetic identity:

```python
from agora_workbench.code_execution.auth import create_noop_auth_config

server = CodeExecutionServer(
    server_config=config,
    auth_config=create_noop_auth_config(),
)
```

!!! warning
    Never use no-op auth in production. It accepts any request without validation.
    Servers using it default to loopback and refuse non-loopback binds. If a
    loopback-only container port mapping or authenticated reverse proxy provides
    the external security boundary, set `AGORA_ALLOW_UNAUTHENTICATED_REMOTE=1`
    (or pass `allow_unauthenticated_remote=True`) to acknowledge that responsibility.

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
- **Bypassed paths**: `/health`, `/.well-known/*` — no auth required
- **On success**: stores token, claims, and user identity in request context
- **On failure**: returns 401 with RFC 9728 `WWW-Authenticate` header for OAuth discovery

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
