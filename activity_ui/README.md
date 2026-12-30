# Activity UI

A small standalone web app that shows what your agent is doing on the
workbench MCP servers — the code it's writing, the tools it's calling, the
data it's pushing — in real time.

For BYOA users (Claude Code, Cursor, custom agents) who don't have a
chat-with-tool-trace UI built into their agent: this is the window into
the server side of the conversation.

## What it is

One FastAPI process in a Docker container. The main source files are:

| File | Role |
|---|---|
| [`server.py`](server.py) | FastAPI app — defines endpoints, in-memory event bus |
| [`auth.py`](auth.py) | Entra ID validation and browser stream-token handling |
| [`models.py`](models.py) | Pydantic `ActivityEvent` schema (the wire format) |
| [`static/index.html`](static/index.html) | The browser page — vanilla HTML/CSS/JS, no build step |

Endpoints:

| Endpoint | Purpose |
|---|---|
| `POST /events` | Ingest — MCP servers publish here |
| `GET /auth/config` | Public Entra browser sign-in configuration |
| `GET /auth/redirect` | MSAL authorization-code/PKCE callback |
| `POST /stream-token` | Exchange a validated delegated bearer token for an HttpOnly stream cookie |
| `GET /events/recent` | JSON snapshot of the 200-event ring buffer (browser fetches on load) |
| `GET /stream` | Server-Sent Events — browser tails for live updates |
| `GET /` | Serves `static/index.html` |
| `GET /healthz` | Liveness probe |

### Remote browser authentication

Remote readers use the [browser sign-in flow](#remote-authentication) below.
The application validates their delegated bearer tokens before issuing stream
cookies; proxy identity headers and the former
`ACTIVITY_UI_TRUST_PROXY_IDENTITY` setting do not grant browser access.
Local development with `ACTIVITY_UI_AUTH_DISABLED=true` remains unchanged and
must be limited to trusted users.

## Architecture

```
   Agent (Claude Code / Cursor / custom)
       │ MCP call
       ▼
   chemistry-server-1     earthscience-server-1     ...
       │                       │
       │ fire-and-forget HTTP POST to ACTIVITY_UI_URL/events
       ▼                       ▼
                 agora-activity Docker network
                              │
                              ▼
                       activity-ui-1
                       (FastAPI + ring buffer + SSE fan-out)
                              │ 127.0.0.1:8030 port mapping
                              ▼
                       your browser
```

Each MCP server publishes events fire-and-forget via the
[`ActivityPublisher`](../src/agora_workbench/code_execution/activity_publisher.py).
If `ACTIVITY_UI_URL` is unset, or the UI is down, publishes silently
no-op — tool execution is never blocked or failed by observability.

The activity-ui itself owns no agent state; it's a fan-out relay with
a small in-memory buffer.

With authentication enabled, event history, replay, and live delivery are scoped
to the reader's canonical `oid@tid` identity. Publishers capture `user_identity`
when enqueueing each event; the managed identity used to authenticate ingestion
is not the end-user identity. The UI combines the validated browser token's
user ID with the configured Entra tenant when issuing browser stream tokens. Deploy
updated publishers alongside the UI: ownerless events are rejected, and older
stream tokens must be refreshed. Proxy identity headers are never used to
select a reader's event ownership.

Artifact URLs require a bearer token accepted by the source MCP server and
ownership of the corresponding session. In authenticated deployments, ordinary
browser links and inline artifact previews cannot supply that token; use an
authenticated download client instead. The single-user, auth-disabled local
development setup retains direct browser downloads.
For inline previews when the local UI and MCP server use different ports,
explicitly add the UI's exact origin (for example `http://localhost:8080`) to the
MCP server's `AuthConfig.allowed_origins`. This permits only owner-checked
artifact `GET`/`HEAD` requests; execution and transfer policies are unchanged.

## Quickstart

Install Agora Workbench from PyPI when using it as a library or deployment CLI:

```bash
pip install "agora-workbench==0.4.1"
mkdir agora-monitoring
cd agora-monitoring
agora-workbench-deploy init --target activity-ui --output-dir .
```

```bash
# One-time per host:
docker network create agora-activity

# Start the UI (stays up across MCP-server restarts):
docker compose -f activity_ui/docker-compose.yml up -d --build
```

Open <http://127.0.0.1:8030>.

The bundled example servers still require a matching source checkout. For example:

```bash
git clone --branch v0.4.1 --depth 1 https://github.com/microsoft/agora-workbench.git
cd agora-workbench
docker build -f src/agora_workbench/deployment/templates/docker/base.Dockerfile -t mcp-server-base:local .
docker compose -f examples/servers/chemistry/docker-compose.yml up -d --build
```

Stop the UI when you don't need it:

```bash
docker compose -f activity_ui/docker-compose.yml down
```

MCP servers' publishes will fail silently after that — tool calls keep working.

## Wiring a new MCP server to publish events

In the server's `docker-compose.yml`, add two things:

```yaml
services:
  my-server:
    environment:
      # Reach the shared activity-ui by its service name.
      ACTIVITY_UI_URL: "http://activity-ui:8030"
    networks:
      - agora-activity

networks:
  agora-activity:
    external: true
```

That's it. The docker-compose template generated by `agora-workbench-deploy init`
ships with this wiring pre-written but commented out — uncomment the
`[activity-ui]` blocks to opt in.

If `ACTIVITY_UI_URL` is left unset, the publisher is a silent no-op.

## Event schema

All events are flat `ActivityEvent` dicts ([`models.py`](models.py)). The currently-fired event types:

| Type | Fired by | Carries |
|---|---|---|
| `code_executed` | Successful sync `execute_code`; successful parallel child | `code`, `stdout`, `stderr`, `success`, `duration_ms`, `tool_calls`, `session_id`, `batch_id` (parallel) |
| `code_failed` | Failed sync `execute_code`; failed/cancelled parallel child | Same fields with `success=false`, `error` |
| `job_started` | `execute_code(background=True)` | `code`, `job_id`, `session_id` |
| `job_finished` | Background job reaches a terminal state | `job_id`, `session_id`, `success`, `stdout`, `stderr`, `error`, `duration_ms` |
| `tool_search` | `search_{name}_tools` returns | `query`, `category`, `matched_tools`, `matched_skills`, `session_id`, `success` |
| `skill_loaded` | `load_{name}_skill` returns | `skill_name`, `session_id`, `success` |
| `workflow_planned` | `plan_{name}_workflow` returns | `domain`, `mode`, `current_state`, `target_state`, `tool_name`, `session_id` |
| `batch_cancelled` | `{name}_cancel_batch` succeeds or fails | `batch_id`, `session_id`, `success`, `error` |
| `object_sent` | `{name}_send` to a server destination | `transfer_id`, `data_ref`, `destination`, `session_id` |
| `object_received` | The receiving server's `/object-transfer/receive` endpoint | `transfer_id`, `variable_name`, `source_server`, `session_id` |

Every event also carries `server` (the MCP server's name) and `timestamp`
(unix seconds, set by the publisher).

The UI groups events by `session_id` in the feed. Events without a
`session_id` land in a `(no session)` bucket.

## Remote authentication

For remote deployments, leave `ACTIVITY_UI_AUTH_DISABLED` unset and configure
`ENTRA_TENANT_ID` and `ACTIVITY_UI_CLIENT_ID`. Optionally set
`ACTIVITY_UI_AUDIENCE` to an additional API audience for event publishers.
Browser access accepts only the UI client's audiences (`<client-id>` and
`api://<client-id>`), not this additional publisher audience.
Serve the UI over HTTPS: its stream cookie is Secure and HttpOnly.

The browser's **sign in** button uses a locally bundled Microsoft Authentication
Library (MSAL) and authorization code flow with PKCE. Configure the Entra app with:

- A **Single-page application** redirect URI of `https://<ui-host>/auth/redirect`
  (not a Web redirect URI).
- An exposed delegated permission `api://<client-id>/Activity.Read` requiring
  administrator consent (`type: Admin`) and v2 access tokens
  (`api.requestedAccessTokenVersion=2`).
- The `ActivityEventReader` app role with allowed member type **Users/Groups**,
  assigned only to approved feed readers.
- The existing `ActivityEventWriter` application role for publisher identities.

The same app registration acts as the SPA client and API resource. The browser
therefore requests `<client-id>/Activity.Read` using the bare application GUID,
as required by Entra for self-resource requests. Keep the exposed permission's
`api://<client-id>` App ID URI unchanged.

The Azure `setup-app-registrations.sh` and `deploy-server.sh` templates configure
these settings. When upgrading, rerun registration setup and redeploy with the
updated `activity-ui.bicep`, which disables the old EasyAuth interception. Neither
an EasyAuth token store nor a client secret is needed.

An administrator must approve `Activity.Read` and assign approved users or groups
to **Activity Event Reader** (`ActivityEventReader`) under **Enterprise
applications > Agora Activity UI > Users and groups** (or your chosen app name).
Setup creates the role but does not grant consent or assign any readers.
Tenant-wide scope consent alone does not grant feed access.

For existing registrations, setup upgrades `Activity.Read` to administrator
consent, briefly disabling it before changing its consent type. It preserves
the scope ID, other scopes, existing redirects, and publisher roles/assignments.
Existing viewers must receive the reader-role assignment even if they already
consented to the scope. After assignment, use **sign in** to acquire a fresh
token. To revoke reader access, remove the role assignment; already issued access
tokens and stream cookies remain valid until they expire.

If silent token renewal times out, the UI offers the **sign in** button again.
Interactive sign-in remains user-triggered; transient network failures continue
to retry without redirecting the browser.

An authorization denial refreshes the access token once. If access remains
forbidden, the UI stops automatic retries, explains that administrator approval
is needed, and offers **sign in**. That action starts a new authorization-code
request rather than reusing the cached token, so newly assigned reader roles
can take effect after sign-in completes.

`POST /stream-token` independently checks the Entra signature, tenant issuer,
audience, expiry, user identity, `Activity.Read` scope, and `ActivityEventReader`
role. It ignores proxy principal headers, including on direct requests.
`/events` separately requires `ActivityEventWriter`; `/stream` and `/events/recent`
require the short-lived stream cookie. Authorized readers see only events for
their canonical user-and-tenant identity; assign `ActivityEventReader` only to
intended viewers.

## Development

### Browser authentication assets

The generated MSAL bundles in `static/` are checked in, so Python and Docker
deployments do not need Node.js. After changing `browser/` or its dependencies:

```bash
npm --prefix activity_ui ci
npm --prefix activity_ui test
npm --prefix activity_ui run build
```

Commit the regenerated `static/auth.js` and `static/auth-redirect.js` with the
source changes. Authentication scripts, including the redirect bridge, are
served from the UI's own origin rather than a third-party CDN.

### Iterating on `static/index.html`

The static file is copied into the image at build time. After editing:

```bash
docker compose -f activity_ui/docker-compose.yml up -d --build
```

The chemistry/earthscience containers don't need to restart.

### Iterating on publish call sites

Publish calls live in `src/agora_workbench/code_execution/` — that source is
baked into the base image `mcp-server-base:local`. After editing, rebuild
the base, then the domain server:

```bash
docker build -f src/agora_workbench/deployment/templates/docker/base.Dockerfile -t mcp-server-base:local .
cd examples/servers/chemistry
docker compose up -d --build --force-recreate
```

This is a multi-stage Docker gotcha — `docker compose up --build` only
rebuilds the domain layer; locally-tagged base images don't auto-refresh.

### Smoke test without a real agent

You can POST synthetic events:

```bash
curl -X POST http://127.0.0.1:8030/events \
  -H 'Content-Type: application/json' \
  -d '{"type":"tool_search","server":"chemistry","query":"molecule","matched_tools":["parse_molecule","compute_descriptors"],"matched_skills":[],"session_id":"test-sess"}'
```

Then refresh the page in the browser. The event should appear in a
session block labeled `session test-ses…`.

## Limitations

These are intentional, not bugs:

- **No persistence.** Buffer is in-memory; restart of the activity-ui
  container clears history. Sessions and live publishes are unaffected.
- **Local compose disables auth.** The provided compose file binds to
  `127.0.0.1:8030` and sets `ACTIVITY_UI_AUTH_DISABLED=true` for single-user
  development. For remote deployment, configure browser Entra ID authentication;
  events contain agent code,
  stdout, and tool arguments.
- **No real-time intra-call streaming.** Events fire at MCP-tool-call
  boundaries, not while code is running. A long `execute_code` shows
  nothing until it completes, then the whole event lands.
- **No events for poll-shaped tools.** `check_job` and `check_batch`
  intentionally do not publish — they are just status reads. The
  underlying job/batch is summarised at lifecycle transitions
  (`job_started`/`job_finished`, `batch_cancelled`) instead.
- **No events for session-management tools.** `list_sessions`,
  `get_session_info`, `close_session`, `inspect_session` are
  housekeeping calls and do not surface in the feed.

## Files

```
activity_ui/
├── Dockerfile          # Python 3.12 Azure Linux image
├── docker-compose.yml  # Standalone service + agora-activity external network
├── requirements.txt    # fastapi, uvicorn, sse-starlette, pydantic
├── server.py           # FastAPI app, ring buffer, SSE fan-out
├── models.py           # ActivityEvent schema
├── static/
│   └── index.html      # The page (no build step)
└── README.md           # This file
```
