# Changelog

All notable changes to Agora Workbench are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

In addition to the standard Keep a Changelog sections, a release may open with a `Breaking` section listing
changes that require action from existing users. Each entry there states who is affected and how to migrate.

## [Unreleased]

### Fixed

- Code validation now applies filesystem and process-call policies more consistently
  while preserving supported local helpers, lexical receiver bindings,
  fixed literal unpacking, and non-filesystem operations.
  Configured-interpreter metadata is prepared without blocking validation,
  concurrent initialization waits for metadata and assets to finish and can
  retry interrupted attempts, and startup failures retain their diagnostic details.
  Attribute updates invalidate shared receiver aliases conservatively. Migration
  guidance explains conservative provenance, data-derived receiver proofs,
  and unavailable-metadata handling
  ([#442](https://github.com/microsoft/agora-workbench/pull/442)).
- Submitted Python is validated against the target interpreter before execution,
  with consistent syntax diagnostics across foreground, background, and parallel
  execution modes
  ([#441](https://github.com/microsoft/agora-workbench/pull/441)).
- Code validation now handles supported Python workflows more consistently,
  with bounded provenance tracking and clearer execution trust documentation
  ([#440](https://github.com/microsoft/agora-workbench/pull/440)).
- Object-transfer request handling consistently enforces server-to-server use
  while preserving supported transfer clients
  ([#445](https://github.com/microsoft/agora-workbench/pull/445)).
- Development-mode HTTP validation checks browser origins and hosts while
  preserving native-client workflows and configured trusted-host behavior
  ([#447](https://github.com/microsoft/agora-workbench/pull/447)).

### Changed

- Documentation builds and publishing run in separate jobs, with repository
  write permissions limited to the Git-only publishing job
  ([#454](https://github.com/microsoft/agora-workbench/pull/454)).
- Documentation deployment validates inputs before building and verifies
  versioned build and publication behavior
  ([#457](https://github.com/microsoft/agora-workbench/pull/457)).
- Release package builds and candidate-installation checks no longer reuse a
  shared dependency cache; candidate refs, approval gates, and artifact handoffs
  remain unchanged
  ([#455](https://github.com/microsoft/agora-workbench/pull/455)).
- Kernel execution avoids recording cell history across supported execution
  modes while retaining in-session state and expression results
  ([#453](https://github.com/microsoft/agora-workbench/pull/453)).
- No-op authentication consistently uses the configured fixed development
  identity, with single-user semantics for local object transfers
  ([#449](https://github.com/microsoft/agora-workbench/pull/449)).
- Documentation deployment separates preparation from publication, including
  reusable-workflow handoffs, while preserving version history, aliases, and
  default-page behavior
  ([#444](https://github.com/microsoft/agora-workbench/pull/444)).

### Breaking

- Activity feeds and artifact downloads enforce user-scoped access. Update
  publishers and Activity UI together, and use token-aware clients for
  authenticated downloads. Cross-origin single-user development previews
  require explicitly allowing the local UI origin in `AuthConfig.allowed_origins`
  ([#452](https://github.com/microsoft/agora-workbench/pull/452)).
- Activity UI uses browser-based Entra sign-in instead of proxy identities.
  Existing deployments must rerun app-registration setup, assign the
  `ActivityEventReader` role to approved readers, and redeploy to configure the
  SPA callback and `Activity.Read` scope and replace prior EasyAuth interception.
  The former `ACTIVITY_UI_TRUST_PROXY_IDENTITY` setting no longer grants access
  ([#446](https://github.com/microsoft/agora-workbench/pull/446)).
- Execution kernels now require Python 3.11 or newer; rebuild older kernel
  environments before upgrading. Submitted code requires explicit receiver-result
  proofs for screened operations and uses the pre-loaded `agora_regex_compile(pattern, flags=0)`
  helper instead of `re.compile`. Migrate opaque domain operations to trusted
  tools or explicit server policies; see the
  [migration guide](docs/guide/server-options.md#submitted-code-screening-and-regex-migration)
  ([#442](https://github.com/microsoft/agora-workbench/pull/442)).
- Raw local asset references require explicit `allowed_local_roots`
  configuration in the session data-manager factory. Catalog-backed loading and
  configured startup assets remain available
  ([#456](https://github.com/microsoft/agora-workbench/pull/456)).
- Applications using the removed `register_catalog_tools()` helper must migrate
  discovery to `CatalogIntegration`. Raw SQL requires
  `register_catalog_admin_tools()` on a separately authenticated and authorized
  administrative surface
  ([#456](https://github.com/microsoft/agora-workbench/pull/456)).
- Activity UI stopped accepting proxy-provided identities by default; the
  subsequent browser sign-in migration above replaces the proxy opt-in
  ([#437](https://github.com/microsoft/agora-workbench/pull/437)).
- Batch Python-object export and collection now require explicit server opt-in;
  data-only batch summaries remain available
  ([#438](https://github.com/microsoft/agora-workbench/pull/438)).
- Development-mode deployments must explicitly enable object receipt;
  authenticated, owner-only object transfers remain supported
  ([#439](https://github.com/microsoft/agora-workbench/pull/439)).
- Server-to-server object transfers now require protocol v2; unversioned v1
  requests are no longer accepted. Upgrade older sending servers before
  receivers, and migrate custom senders to the current `ServerPublisher`, which
  already supplies the required headers and streaming body. Current peer
  configurations do not require changes. This change belongs in the next minor
  release, not a backward-compatible patch release
  ([#450](https://github.com/microsoft/agora-workbench/pull/450)).
- Browser clients of code-execution and connector servers must explicitly set
  `AuthConfig.allowed_origins` before using protected endpoints. Existing
  development-mode and server-to-server restrictions remain in effect.
  Custom object-transfer senders must supply `Content-Type: application/json`
  alongside v2 headers; current built-in senders already do so
  ([#448](https://github.com/microsoft/agora-workbench/pull/448)).

## [0.4.5] - 2026-11-10

### Added

- Parallel batches can declare `export_variable` to stage bounded Python-object
  snapshots and collect selected inputs into their recorded parent with the
  new `{name}_collect_batch` tool. Export-enabled terminal polls are repeatable,
  snapshots expire automatically, and identical collection retries return a
  bounded receipt. Parallel launch also accepts `execution_session_id` for
  explicit parent targeting. Router and gateway proxies expose the same contract
  ([#428](https://github.com/microsoft/agora-workbench/pull/428)).

### Fixed

- Temporary parallel-batch child sessions now reject independent execution
  and nested batches, preventing terminal polling from silently destroying
  unrelated work accepted in a child. Tool descriptions document the lifetime
  and supported result persistence. Follow-up execution must use the parent
  session; collect declared object exports into it or persist needed artifacts
  within the original batch code
  ([#427](https://github.com/microsoft/agora-workbench/pull/427)).
- Parallel execution tool descriptions, parameter schemas, and documentation
  now explain that input keys become top-level variables, must be valid Python
  identifiers rather than keywords, and do not create an automatic input
  mapping. They also clarify result-variable assignment and capture behavior
  for direct and connector-proxied tools
  ([#426](https://github.com/microsoft/agora-workbench/pull/426)).
- Code validation now allows unambiguous same-cell local functions and lambdas
  with filesystem-like names such as `walk`, `remove`, and `replace`.
  Unresolved bare filesystem calls remain blocked, and known filesystem
  aliases retain their existing restrictions
  ([#425](https://github.com/microsoft/agora-workbench/pull/425)).

## [0.4.4] - 2026-11-04

### Added

- Router-generated `execute_{name}_code` tools now accept an optional
  `execution_session_id` and forward it to the selected upstream, allowing
  callers to resume an explicit execution session through a router
  ([#423](https://github.com/microsoft/agora-workbench/pull/423)).

### Changed

- Updated the locked Authlib, dnspython, and Tornado dependencies
  ([#417](https://github.com/microsoft/agora-workbench/pull/417),
  [#418](https://github.com/microsoft/agora-workbench/pull/418),
  [#419](https://github.com/microsoft/agora-workbench/pull/419)).
- Component Detection now refreshes the dependency graph whenever dependency
  manifests change on `main` and explicitly includes `uv.lock`, preventing
  stale dependency versions from remaining in security reports
  ([#421](https://github.com/microsoft/agora-workbench/pull/421)).

### Fixed

- Kernel execution now treats the matching shell `execute_reply` as the
  authoritative outcome, reports aborted or missing replies as failures, and
  discards timed-out kernels before accepting later execution requests
  ([#420](https://github.com/microsoft/agora-workbench/pull/420)).
- Connector catalogs now preserve configured human-readable state descriptions
  across federation layers, including states referenced only by exported skills
  ([#422](https://github.com/microsoft/agora-workbench/pull/422)).

## [0.4.3] - 2026-10-27

### Fixed

- Programmatic tool tracing now captures its serialization and timing
  dependencies independently of the kernel user namespace, so ordinary user
  variables cannot corrupt traces or turn successful tool calls into failures
  ([#411](https://github.com/microsoft/agora-workbench/pull/411)).
- `check_job` now directs owners of parallel jobs to the corresponding
  `check_batch` call instead of reporting an active job as missing. Parallel
  execution tool descriptions also document the batch polling contract
  ([#412](https://github.com/microsoft/agora-workbench/pull/412)).
- The execute-code timeout parameter schema now resolves the configured maximum
  instead of exposing an unformatted placeholder
  ([#413](https://github.com/microsoft/agora-workbench/pull/413)).

## [0.4.2] - 2026-10-23

### Added

- `ServerConfig.kernel_environment` declares non-secret environment variables
  (for example `LD_LIBRARY_PATH`) for every kernel process, which no longer
  inherits the server environment. Framework-owned and code-injection
  variables are rejected. Seccomp kernels additionally validate configured
  loader search trees as immutable before startup and reject unreviewed
  loader/Python/Jupyter startup environment controls
  ([#403](https://github.com/microsoft/agora-workbench/issues/403)).

### Fixed

- A kernel process that dies during a foreground, adaptive, or background
  execution now fails the call promptly with its exit code or signal instead of
  hanging until the timeout. The dead kernel is evicted, keeping session outputs,
  so the next call starts a fresh kernel
  ([#403](https://github.com/microsoft/agora-workbench/issues/403)).

- Closing a parent session now cancels its parallel jobs, waits for child
  sessions to close, and retires batch state, including worker-thread closure
  ([#401](https://github.com/microsoft/agora-workbench/pull/401)).
- Background jobs cancelled by `close_session` or kernel teardown now emit
  exactly one failed `job_finished` activity event instead of none, and are
  finalized so they can be purged. Cancelling the activity waiter no longer
  cancels the background job it is waiting on.

## [0.4.1] - 2026-10-13

### Added

- `kernel_network_mode="seccomp"` provides a fail-closed IP-network boundary
  for 64-bit Linux runtimes that prohibit user/network namespace creation. It
  starts Jupyter over Unix IPC, hardens the pre-filter startup environment,
  applies a thread-synchronized libseccomp filter before exposing the kernel,
  rejects non-Unix sockets, new connections, and io_uring, and verifies that
  no IP socket descriptors remain open
  ([#390](https://github.com/microsoft/agora-workbench/pull/390)).
- Azure Container Apps deployment scaffolds install the libseccomp runtime and
  document image-baked, root-owned kernel environments for seccomp isolation.
  `ServerConfig.asset_cache_dir` keeps writable assets and transfer staging
  separate from the immutable Python environment
  ([#391](https://github.com/microsoft/agora-workbench/pull/391)).

### Fixed

- The scaffolded Azure Linux base image now builds uv kernel environments from
  the root-owned system Python so sealing `/opt/kernel-envs` satisfies seccomp
  startup validation
  ([#393](https://github.com/microsoft/agora-workbench/pull/393)).
- Foreground code-execution responses now include a bounded, argument-free
  summary of failed internal tool calls, including domain failures reported as
  `result.success=false`. Summaries use generic failure messages; raw error
  details remain in activity events. Background job responses remain trace-free
  ([#387](https://github.com/microsoft/agora-workbench/pull/387)).
- Code validation no longer treats literal separators or format specifications
  inside f-strings as standalone filesystem paths, avoiding false absolute-path
  and traversal errors for display strings such as `f"{done}/{total}"`
  ([#386](https://github.com/microsoft/agora-workbench/pull/386)).
- Code-execution kernels now start with a sanitized environment instead of
  inheriting the server process environment, and user assertion tokens are no
  longer exposed to executed code. Framework-owned asset and sidecar discovery
  values are passed explicitly
  ([#388](https://github.com/microsoft/agora-workbench/pull/388)).
- Isolated kernel networking now works when the Workbench server runs as a
  non-root user by mapping that identity to root only inside the subordinate
  user namespace while configuring loopback and dropping capabilities before
  kernel execution
  ([#389](https://github.com/microsoft/agora-workbench/pull/389)).

## [0.4.0] - 2026-10-08

### Breaking

- Code-execution MCP responses no longer include internal tool-call arguments
  or results. Agents receive only top-level execution output, while complete
  traces remain available to activity-event consumers
  ([#382](https://github.com/microsoft/agora-workbench/pull/382)).

  **Who is affected:** clients that read the `tool_calls` field from
  code-execution MCP responses.

  **To migrate:** consume the top-level execution output for Agent-facing
  behavior and use activity events when internal tool-call observability is
  required.

### Fixed

- Updated the locked `jupyter-server` dependency from 2.20.0 to 2.21.1 to
  resolve GHSA-c3mw-737p-c7g2 / CVE-2026-86049
  ([#384](https://github.com/microsoft/agora-workbench/pull/384)).

## [0.3.3] - 2026-10-06

### Added

- `ServerConfig.kernel_network_mode="isolated"` launches Jupyter kernels and
  their subprocesses in an empty Linux network namespace while preserving
  host-to-kernel communication over Unix IPC sockets and private in-kernel
  loopback. The opt-in boundary drops kernel namespace capabilities and fails
  closed when the runtime lacks its user/network namespace prerequisites
  ([#376](https://github.com/microsoft/agora-workbench/pull/376)).

### Fixed

- Direct `execute_{server}_code` tools no longer duplicate their serialized
  JSON result in both MCP text and structured content. Their plain-text return
  is now registered without FastMCP's redundant scalar output schema, matching
  connector tool behavior
  ([#379](https://github.com/microsoft/agora-workbench/pull/379)).

## [0.3.2] - 2026-09-29

### Fixed

- `load_{server}_skill` now returns Markdown references linked from a skill's
  local `references/` directory as part of the same self-contained response,
  while leaving code examples and missing, unreadable, or unsafe links
  unresolved ([#368](https://github.com/microsoft/agora-workbench/pull/368)).

## [0.3.1] - 2026-09-21

### Breaking

- MCP HTTP servers now bind to `127.0.0.1` by default, and no-op/open
  authentication refuses non-loopback binds unless the operator explicitly
  acknowledges an external network boundary. This prevents tutorials and
  default entrypoints from exposing unauthenticated code execution to adjacent
  hosts ([#366](https://github.com/microsoft/agora-workbench/pull/366)).

  **Who is affected:** deployments that relied on the previous implicit
  `0.0.0.0` default, plus no-op-auth containers or reverse-proxy deployments
  that intentionally bind to a non-loopback interface.

  **To migrate:** authenticated deployments should set `HOST=0.0.0.0` (or pass
  `host="0.0.0.0"`) explicitly. No-op/open-auth deployments must remain
  loopback-only or set `AGORA_ALLOW_UNAUTHENTICATED_REMOTE=1` (or pass
  `allow_unauthenticated_remote=True`) only when a loopback-only port mapping,
  authenticated reverse proxy, firewall, or equivalent boundary prevents
  untrusted access.

## [0.3.0] - 2026-09-16

### Breaking

- Azure SDKs and catalog vector dependencies are no longer installed by the
  base package in v0.3. Install `agora-workbench[azure]` for Entra, Blob
  Storage, and Azure AI Search integrations; install
  `agora-workbench[catalog-vector]` for sqlite-vec and the Azure OpenAI client,
  or install both extras for the previously bundled cloud/hybrid feature set.
  The unused `azure-data-tables` dependency was removed after confirming that
  no package code or deployment template imports it.
- Existing manually built or image-baked `uv` environments must include
  `.env_build_complete` in the configured `build_dir`. Version 0.3 treats a
  Python executable without that marker as an interrupted build. With
  `auto_build=True`, the incomplete directory is removed and rebuilt; with
  `auto_build=False`, server startup fails. Rebuild through
  `CodeExecutionServer.warm()` or create the marker only after dependencies and
  `additional_commands` have completed successfully.

### Added

- A backend-neutral data-lake API with stable artifact identities, local and
  Blob catalog providers, authoritative manifests, policy-aware discovery,
  bounded transfers, managed writes, revision history, reconciliation, and
  explicit resource ownership.
- `CatalogIntegration` for mounting caller-authorized catalogs on
  `CodeExecutionServer`, including fresh session-scoped custom storage
  fetchers and the `CatalogAwareDataManager` composition contract
  ([#360](https://github.com/microsoft/agora-workbench/pull/360)).
- A runnable Energy Systems custom-storage example that resolves catalog
  artifacts through an `energysystems://` locator and consumes the returned
  opaque `load_path` inside the PyPSA execution environment
  ([#361](https://github.com/microsoft/agora-workbench/pull/361)).

### Changed

- Keyword-only catalogs now require only SQLite FTS5: sqlite-vec is loaded and
  its vector table is created only when vector indexing, search, deletion, or
  direct vector-table SQL is selected. Existing vector rows are reconciled and
  deleted correctly after database reopen.
- Azure OpenAI catalog embeddings now use stable API version `2024-02-01`.
  `embedding_dimensions` is optional and omitted from requests by default so
  deployments that do not support shortened embeddings retain their service
  default. When explicitly configured, the same dimension must be supplied to
  `CatalogDB`; otherwise dimensions are inferred from the first embedding or
  an existing vector table.
- The unreleased preview hook `supports_catalog_references()` was replaced by
  the explicit `CatalogAwareDataManager.bind_catalog_resolver()` protocol.
  Custom managers that need executable catalog `load_path` values must
  implement that protocol; managers without it remain discovery-only.

### Fixed

- Server-to-server object transfers now preserve structured non-2xx receiver errors, including actionable status
  and hint information, instead of exposing only a generic HTTP error
  ([#343](https://github.com/microsoft/agora-workbench/issues/343)).

## [0.2.1] - 2026-09-09

### Fixed

- Connector tools no longer duplicate serialized JSON responses in FastMCP `structuredContent`. Router, gateway,
  and dispatcher tools now explicitly disable the synthesized scalar output schema, preserving the existing text
  payload while avoiding a second escaped copy wrapped in a `result` field
  ([#323](https://github.com/microsoft/agora-workbench/issues/323)).
- Adaptive code execution now rejects timeouts at or below the background-promotion threshold with an actionable
  error before creating a session, and adaptive server configuration rejects defaults or maximums that cannot
  survive promotion. Code-execution catalogs now publish effective timeout settings so routers, gateways, and
  dispatchers can tell callers to omit `timeout` for the upstream default and show the applicable maximum and
  promotion threshold instead of exposing an unexplained nullable value
  ([#322](https://github.com/microsoft/agora-workbench/issues/322)).
- Code-execution servers now register and launch a server-specific Jupyter kernelspec instead of sharing the
  global `tools-py` name, preventing servers that share a home directory from silently executing code in each
  other's Python environments. Kernelspec registration checks now use Jupyter's configured search paths, so
  `JUPYTER_DATA_DIR` is honored consistently by registration and execution
  ([#320](https://github.com/microsoft/agora-workbench/issues/320)).
- Azure service credential chains now try Managed Identity before local-development credentials, avoiding Azure
  CLI subprocess delays in deployed containers. The async chain falls back to the existing MSAL token-cache
  credential instead of invoking `az`, and blank or whitespace-only `DEFAULT_IDENTITY_CLIENT_ID` values now use
  the system-assigned identity rather than being passed as invalid user-assigned identity client IDs
  ([#319](https://github.com/microsoft/agora-workbench/issues/319)).

## [0.2.0] - 2026-08-17

### Breaking

- The connector CLI no longer falls back to no-op auth when no backend is configured. Starting without
  authentication is now an explicit opt-in via `CONNECTOR_ALLOW_NOOP_AUTH=1`; otherwise the connector exits with
  a configuration error, so a missing or misspelled `ENTRA_CLIENT_ID` fails the deployment instead of quietly
  starting it unprotected. Setting only one of `ENTRA_CLIENT_ID` / `ENTRA_TENANT_ID` is likewise now an error
  rather than silently selecting no-op auth
  ([#287](https://github.com/microsoft/agora-workbench/issues/287)).

  **Who is affected:** anyone starting `mcp-connector-server` without both `ENTRA_CLIENT_ID` and
  `ENTRA_TENANT_ID` set — typically local development and CI. A connector that previously started with a
  `No ENTRA_CLIENT_ID/ENTRA_TENANT_ID set` warning now exits with status 1.

  **To migrate:** set `CONNECTOR_ALLOW_NOOP_AUTH=1` to keep the old unauthenticated behaviour, or configure a
  real backend (`ENTRA_CLIENT_ID` + `ENTRA_TENANT_ID`, or `CONNECTOR_AUTH_FACTORY`). Deployments using the
  bundled Azure scripts are unaffected: `_deploy-common.sh` already requires both Entra variables.

### Added

- `SessionConfig.data_manager_factory` for supplying a customized `DataLakeDataManager` per session, and an
  optional `data_manager` argument on `Session`. A deployment needing a different credential, a custom artifact
  resolver, extra fetchers, or configuration derived from the session's `user_identity` / `user_token` no longer
  has to subclass `SessionManager` and replace `session.data_manager` after the fact — a workaround that leaked a
  temp cache directory per session, since `DataLakeDataManager` allocates one eagerly in its constructor. The
  factory receives a `SessionContext` and must return a fresh instance per session, because the session owns the
  manager and cleans it up ([#307](https://github.com/microsoft/agora-workbench/issues/307)).
- `CONNECTOR_AUTH_FACTORY` for pointing the connector CLI at a `"module.path:factory"` that returns a custom
  `AuthConfig`, and an optional `auth_config_factory` argument on `connector.cli.main()` so a downstream package
  can ship its own console script that reuses the CLI's environment parsing and server selection. Operators with
  an identity provider other than Entra ID no longer have to fork the CLI to use
  `mcp-connector-server` ([#287](https://github.com/microsoft/agora-workbench/issues/287)).

- `artifact_resolver` on `DataLakeDataManager`, plus an `ArtifactResolver` protocol and the built-in
  `SearchIndexArtifactResolver` it now delegates to. `<blob>id</blob>` tags previously required an Azure AI
  Search index to resolve, so deployments cataloging assets in a manifest, a database, or a REST service could
  not use them at all without overriding a private method. Omitting the argument builds the search-backed
  resolver from the environment exactly as before. The asset-tag guidance shown to the agent now sources its
  availability note from the resolver's `unavailable_reason` instead of naming `DATA_LAKE_SEARCH_ENDPOINT`
  unconditionally, so it stays accurate on other backends
  ([#306](https://github.com/microsoft/agora-workbench/issues/306)).

### Fixed

- Kernel teardown now claims its target atomically and can be awaited, so a session's resources are actually
  released when a caller says they are. `_shutdown_kernel` removed the session from the kernel registry *after*
  its awaits and every caller scheduled it as a bare `create_task`, which left four overlapping failures: a
  concurrent execute could be handed a kernel that was already being destroyed; a second close scheduled a
  duplicate teardown that died with `KeyError` as an unretrieved task exception; a teardown that resumed late
  could evict a *replacement* kernel and `rmtree` the live session's outputs directory; and
  `_cleanup_parallel_batch_sessions` reported a batch cleaned up while still holding every child kernel — and
  every child kernel's GPU memory. The kernel and all of its per-kernel state are now dropped in one synchronous
  step before the first await, teardowns coalesce onto a single strongly-referenced task whose failures are
  logged, `_get_or_create_kernel` waits for a pending teardown before building a replacement, and the new
  `aclose_session()` lets callers wait for the resources to be freed. `close_session()` keeps its synchronous
  signature and now returns the teardown task; called with no running event loop it warns naming
  `aclose_session()` rather than silently leaking the kernel through a `get_event_loop()` fallback that has been
  dead since Python 3.12 ([#314](https://github.com/microsoft/agora-workbench/issues/314)).
- Kernel bootstrap state is now keyed to the kernel process rather than the session id, so a session whose
  kernel is rebuilt gets its tool proxies and `AGORA_OUTPUT_DIR` preamble re-injected. Previously a session id
  outliving its kernel — after an idle-kernel cleanup, a request timeout, or an explicit close followed by reuse
  of the same logical id — left the replacement kernel bootstrapped in name only: the injection latch still held
  the session id, so no proxies were installed and every subsequent call to a tool helper raised `NameError`,
  while trace flushing tried to read a `ToolCallLog` that no longer existed. `SessionManager` now stamps each
  kernel with a unique, never-reused generation id and records bootstrap steps against it, so every teardown
  path — including any added later — invalidates that state without having to know it exists
  ([#311](https://github.com/microsoft/agora-workbench/issues/311)).
- `{name}_check_batch` and `{name}_cancel_batch` failed with `404: Batch '<id>' not found` for every valid batch,
  leaving results from `{name}_parallel_execute` unreachable. Both tools resolve the owning session from the batch
  status payload, which never carried `parent_session_id`, so the ownership check always failed. Because that
  payload is built before the check runs, a finished batch had its results computed and its child sessions and
  batch state cleaned up, then discarded rather than returned — so a second call reported the batch as genuinely
  missing ([#304](https://github.com/microsoft/agora-workbench/pull/304)).
- `{name}_check_batch` and `{name}_cancel_batch` now settle authorization before building a status payload.
  Building one retires a terminal batch, so a caller who supplied a batch id they did not own could close its
  child sessions and prune its state before being refused, destroying results the owner had not yet read
  ([#304](https://github.com/microsoft/agora-workbench/pull/304)).
- Registered data access blob fetchers independently of Azure AI Search configuration, and allowed callers to
  provide a storage credential directly, so fully qualified blob URLs can be fetched without configuring artifact
  ID resolution ([#305](https://github.com/microsoft/agora-workbench/issues/305)).
- The expired-session sweep now emits the same leaked-kernel warning as `close_session()` when it runs without a
  running event loop, instead of dropping the kernel silently. Only the scheduling helper can distinguish having
  nothing to tear down from having no loop to tear it down on, so the warning moved there and names the operation
  that hit it. It is the background path where silence hurts most, since nothing is watching it
  ([#317](https://github.com/microsoft/agora-workbench/pull/317)).

## [0.1.2] - 2026-08-05

### Added

- `agora-workbench-deploy skill` for installing the bundled `agora-workbench` agent skill into an agent's skills
  directory from the installed package, so consumers no longer need a source checkout to obtain it.
- `AuthConfig.protected_resource_metadata` for publishing RFC 9728 protected-resource metadata through the public
  auth contract, so any identity provider can describe itself instead of the server composing an Entra-shaped
  document. `create_entra_auth_config()` populates it automatically.

### Changed

- Moved the `agora-workbench` agent skill from the repository root into the `agora_workbench.skills` package so that
  it ships in the published wheel and source distribution.
- The scaffolded `docker/base.Dockerfile` installs `agora-workbench` from PyPI by default, so it builds from a
  consumer project root instead of requiring a workbench source checkout. Build against a checkout with
  `--build-arg AGORA_WORKBENCH_SOURCE=local`, and pin a release with `--build-arg AGORA_WORKBENCH_VERSION=<version>`.
- Servers now log a startup warning when authorization is required but no OAuth protected-resource metadata can be
  resolved, replacing a silent 404 from `/.well-known/oauth-protected-resource`.
- Reading `_client_id` / `_tenant_id` off a `TokenValidator` is deprecated in favour of
  `AuthConfig.protected_resource_metadata`. The fallback is retained for existing validators and is now documented
  on the `TokenValidator` ABC.
- The scaffolded `docker/base.Dockerfile` installs `uv` from a version-pinned PyPI release rather than piping an
  unversioned remote install script into a shell, so image builds of a given commit are reproducible and auditable.
  Override with `--build-arg UV_VERSION=<version>` ([#288](https://github.com/microsoft/agora-workbench/issues/288)).

### Fixed

- Included dotfile templates in the published wheel, so `agora-workbench-deploy init --target docker` no longer
  fails with `FileNotFoundError` on the missing `docker/.env.server.example` ([#286](https://github.com/microsoft/agora-workbench/issues/286)).
- Scaffolding now skips a template that is missing from the installed package with a warning instead of aborting
  partway through and leaving a half-written output directory.
- Corrected the scaffolded `docker/docker-compose.yml` `env_file` path, which pointed one directory above the
  `.env.server` the CLI and docs tell you to create.
- The Azure deploy scripts now locate the base image at its scaffolded `docker/base.Dockerfile` path (falling back
  to the legacy location), instead of silently skipping the base build and failing any server image that extends it.
- The private `_client_id` / `_tenant_id` probe on `TokenValidator` is now symmetric, so a validator exposing
  only `_tenant_id` contributes it instead of being silently ignored ([#289](https://github.com/microsoft/agora-workbench/issues/289)).

## [0.1.1] - 2026-07-30

### Added

- Trusted Publishing workflow for building validated release distributions and publishing them to PyPI.
- Pull request packaging checks and repeatable TestPyPI candidate deployments with clean-install smoke tests.
- `agora-workbench-deploy init --target activity-ui` for scaffolding the standalone monitoring service from the
  installed package.

### Changed

- Excluded tests, bytecode, and cache artifacts from wheel and source distributions.
- Updated installation guidance to use the released PyPI package while identifying bundled examples that require a
  source checkout.

## [0.1.0] - 2026-07-28

### Added

- `CodeExecutionServer` for running session-isolated Python kernels with uv, conda, or pip environments.
- Typed domain tool registration, searchable tool catalogs, reusable agent skills, and state-based workflow planning.
- Adaptive tool execution, explicit session reconnects, persistent session state, and helpers for publishing large outputs.
- Data catalogs with keyword and vector search across local files and Azure Blob Storage.
- File, object, and artifact transfer between kernels, agents, and trusted peer servers.
- `ConnectorServer` router and gateway modes for composing multiple MCP servers behind a unified endpoint.
- Unified cross-server state graphs with configurable bridge edges for multi-server workflow discovery.
- Sidecar process support for sharing expensive models and other process-global resources across kernel sessions.
- Streamable HTTP hosting with Bearer token middleware, Azure Entra ID authentication, and no-op development auth.
- `agora-workbench-deploy` scaffolding for Docker and Azure Container Apps deployments.
- A real-time activity UI with session-grouped events, artifact previews, and output downloads.
- Reference chemistry, geospatial, and energy-system servers demonstrating domain tools and skills.
- Tutorials for Microsoft Agent Framework, OpenAI Agents SDK, and GitHub Copilot SDK clients.
- User guides and generated API reference documentation for server construction, data access, deployment, and extension.
