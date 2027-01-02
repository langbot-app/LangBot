# Architecture

This document is a map of LangBot's moving parts. It is intentionally more stable than a feature guide and more concrete than the README: when you need to change behavior, start here, then follow the file references into the code.

For agent-specific working rules, see `AGENTS.md`. For plugin-runtime and Box-runtime implementation details, also read the SDK map in [`sdk/ARCHITECTURE.md`](sdk/ARCHITECTURE.md).

## What LangBot Is

LangBot is an open-source platform for building production IM bots backed by LLMs, agents, RAG, plugins, MCP tools, and a web management panel.

At runtime, one LangBot process owns:

- a Quart/Hypercorn HTTP service and the built web UI on `:5300`;
- messaging-platform adapters such as Discord, Telegram, Slack, WeChat, QQ, WeCom, Lark, DingTalk, KOOK, LINE, Satori, Matrix, and HTTP/WebSocket bots;
- a pipeline engine that turns inbound platform messages into LLM/tool/plugin work and replies;
- persistence, storage, vector database, telemetry, monitoring, and configuration managers;
- bridges to the Plugin Runtime and Box Runtime provided by the plugin SDK (`sdk/`, package `langbot-plugin`);
- an MCP server at `/mcp` exposing a curated agent-facing subset of the service layer.

## Repository Boundary

LangBot is a monorepo whose parts are released independently.

- `LangBot/` is the main product: backend, web UI, platform adapters, pipeline engine, HTTP API, MCP server, RAG, persistence, skills integration, and the bridge code that talks to runtimes.
- `LangBot/plugins/` contains the official plugin catalog (`Runner/`, `KnowledgeEngine/`, `misc/`). Sources share this checkout; each plugin retains independent tests, dependencies, versioning, packaging and Marketplace publication. Core wheels, sdists, Docker contexts, release ZIPs and fnOS packages exclude this tree. See `plugins/RELEASING.md` and `plugins/MIGRATION.md`.
- `LangBot/sdk/` is published independently to PyPI as `langbot-plugin` (tags `sdk/vX.Y.Z`, no GitHub Release). Core's `uv` source maps its exact package requirement to editable `sdk/`; checkouts, Docker, release ZIPs and fnOS use this coordinated source. The standalone Core wheel excludes SDK code and retains the published PyPI dependency. The SDK contains plugin developer APIs, shared entities, `lbp`, the Plugin Runtime (`lbp rt`), and the Box Runtime (`lbp box`). See `sdk/RELEASING.md`. It was imported from the archived `langbot-app/langbot-plugin-sdk` repository at v0.7.24 (`sdk/SOURCE.json`).
- [`langbot-cli`](https://github.com/langbot-app/langbot-cli) is a separately released `lbctl` client for managing a running Workspace through the HTTP Service API; it is not part of the LangBot server or the SDK's `lbp` CLI.
- Plugins import SDK APIs from `langbot_plugin.*`; the LangBot main process imports the same package for shared entities and runtime protocols.

If a change modifies SDK entities, component APIs, action protocols, `lbp rt`, or `lbp box`, change `sdk/` and the Core bridge in one PR, run the SDK tests in `sdk/`, and test Core through standard root `uv sync`. Source deployments can use the coordinated change immediately; publishing the standalone Core PyPI package still requires a matching SDK release and Core pin. Independently deployed Runtimes and plugins retain their own installation and compatibility requirements.

## Startup Path

The process entrypoint is small and layered:

1. `main.py` delegates to `langbot.__main__.main()`. On Linux the Core server uses uvloop when installed to reduce cross-thread wakeup costs. Other platforms, environments without uvloop, and the migration command use the default asyncio event loop. The entrypoint does not change the process-wide loop policy. After application shutdown, the entrypoint uses `asyncio.Runner` to cancel and join remaining tasks before closing the loop. This lets WebSocket handlers and their workers release context-local state in the tasks that acquired it.
2. `src/langbot/__main__.py` parses `--standalone-runtime`, `--standalone-box`, and `--debug`, checks dependencies, generates missing config/data files, and calls `pkg.core.boot.main()`.
3. `pkg/core/boot.py` executes startup stages in order: `LoadConfigStage`, `GenKeysStage`, `SetupLoggerStage`, `BuildAppStage`, `ShowNotesStage`.
4. `BuildAppStage` constructs the `Application` object by wiring managers, services, runtime connectors, and controllers.
5. `Application.run()` starts the platform manager, query controller, HTTP controller, telemetry/cleanup loops, and plugin initialization.

The central runtime object is `pkg/core/app.py::Application`. It is a service locator for long-lived managers. That is not elegant, but it is the current architectural center; most subsystems receive `ap: Application` and collaborate through it.

### Cloud startup

Directory refresh starts when the initial snapshot commits. The projector reads directory-owned Workspaces, execution states and memberships in chunks of 500 within the existing directory transaction. The 60-second default freshness gate remains active throughout startup.

`WorkspaceService.read_active_workspaces` closes instance discovery before up to four readers open a separate tenant transaction for each Workspace. During `BuildAppStage`, each reader validates placement, then reads startup metadata, enabled Bots, pipelines, knowledge bases, MCP servers and plugin settings. Managers consume those rows under the corresponding tenant scope and periodically yield to the directory task. Live reloads read current tenant data.

Only the plugin replay fields and their validated bindings survive the build stage. The first shared Plugin Runtime connection checks current placement under the reconciliation lock. New, moved or locally modified Workspaces get fresh tenant reads. A failed first connection discards the snapshot. Reconnects read all active Workspaces again. See [Cloud startup performance](dev-docs/architecture/startup-performance.md).

Cloud Bot supervisors start progressively. Lifetime listeners share eight launch slots, each held for up to 125 ms. Adapters that return on connection have eight separate launch slots. They release their slot after at most 2 seconds and have a further 30 seconds to connect before normal retry handling takes over. OneBot forward connections and retries share eight slots for pre-connect placement checks and release them before dialing. Idle placement probes share three slots, leaving database capacity for directory refresh and runtime reconciliation. Inbound events and outgoing actions still validate current placement.

## Top-Level Layout

```text
LangBot/
├── main.py                         # Entrypoint shim
├── pyproject.toml                  # Python package, deps, local SDK source
├── src/langbot/
│   ├── __main__.py                 # CLI entrypoint and boot handoff
│   ├── pkg/
│   │   ├── core/                   # Application, boot stages, task manager
│   │   ├── api/                    # HTTP API + MCP server mount
│   │   ├── platform/               # IM adapters and runtime bot manager
│   │   ├── pipeline/               # Message routing and pipeline stages
│   │   ├── provider/               # Model providers and Host-owned tools
│   │   ├── agent/                  # Agent/Runner orchestration and run state
│   │   ├── workflow/               # Workflow processor engine (graph, flow walker, steps)
│   │   ├── schedule/               # Scheduled tasks and chat reminders
│   │   ├── plugin/                 # LangBot-side Plugin Runtime connector/handler
│   │   ├── box/                    # LangBot-side Box service/connector
│   │   ├── skill/                  # Skill metadata/activation integration
│   │   ├── rag/ , vector/          # Knowledge-base and vector DB integration
│   │   ├── persistence/            # SQLAlchemy/SQLModel and Alembic migrations
│   │   ├── storage/                # Local/S3 file storage abstraction
│   │   └── config/, entity/, utils/, telemetry/, survey/
│   ├── libs/                       # Vendored third-party platform SDKs
│   └── templates/                  # Default config and component metadata
├── web/                            # Vite + React Router + shadcn/ui + Tailwind SPA
├── docker/                         # Deployment manifests
├── skills/                         # In-repo agent skills, single source of truth
└── tests/                          # Unit/integration/e2e/manual tests
```

## The Runtime Graph

The most useful mental model is this graph:

```text
Platform adapter
  → RuntimeBot
  → MessageAggregator
  → QueryPool
  → Controller
  → RuntimePipeline
  → PipelineStage chain
  → Runner orchestrator / ToolManager / PluginRuntimeConnector / BoxService
  → response via adapter
```

The HTTP and MCP surfaces are parallel entrypoints into the same service layer:

```text
HTTP client / Web UI
  → Quart route group
  → api/http/service/*
  → Application managers / persistence / runtime connectors

MCP client
  → /mcp mount
  → api/mcp/server.py tools
  → the same service layer directly
```

## Message Flow

Inbound platform messages enter through adapter-specific SDK callbacks. The common path is:

1. A platform adapter under `pkg/platform/sources/` converts platform-specific events into SDK message/event entities.
2. `RuntimeBot` in `pkg/platform/botmgr.py` selects the route, creates the entry `Query`, binds the bot message policy and fires `*MessageReceived`. Plugin commands match next and run directly; other messages are discarded, pushed to webhooks, handed to an Agent or a workflow, or sent to the message aggregator for a Chat (pipeline). See [Bot message policy and message lifecycle](dev-docs/architecture/message-policy.md).
3. `MessageAggregator` batches/normalizes messages before adding a `Query` to `QueryPool`.
4. `Controller` in `pkg/pipeline/controller.py` selects queries subject to global pipeline concurrency and per-session concurrency.
5. `RuntimePipeline` in `pkg/pipeline/pipelinemgr.py` runs configured pipeline stages using a responsibility-chain style executor that supports generator stages.
6. The chat stage emits plugin events and projects the current query into the Runner Host orchestrator. The selected plugin Runner returns streaming or final results while the Host owns authorization, tools, telemetry, and conversation history.
7. Output stages send text, cards, chunks, files, or error notices back through the original platform adapter.

Pipeline components are registered by decorators and package import side effects. When adding a new stage, loader, runner, or adapter, check the corresponding preregistration mechanism instead of inventing a second registry.

## Workflows

Workflows are a processor kind alongside Chats (Pipelines), Agents and plugin event
processors. A graph holds one start step per trigger (message, command, platform
event, schedule, webhook); `Bot.event_bindings` route message and platform events to
a Workspace-owned workflow (`target_type: workflow`), and commands, schedules and
webhooks start it directly. `WorkflowService` (`api/http/service/workflow.py`) runs
`workflow/flow.py`, which walks one path (branches, loops, delays) and reaches
LangBot only through the Execution API (`api/application/workflow_operations.py`).
Runs, steps, versions and data tables are persisted; runs appear in monitoring as
source `workflow`, in the in-flight bar, in logs and in telemetry. Manual HTTP/MCP
test runs require runtime-operation permission and collect replies without sending
through a bot. See `dev-docs/architecture/workflow-system.md`.

## Platform Layer

Platform code lives under `pkg/platform/`.

- `botmgr.py` owns runtime bots, routing rules, event logging, webhook pushing, and adapter lifecycle.
- Bots store `message_policy` (trigger, safety, general output and plugin enablement; routes may override it) and exclusive Agent/Pipeline/Workflow routes in `event_bindings` and independent plugin subscriptions in `plugin_processors` (`processor_uuid`, `enabled`). Subscriptions resolve event patterns from the installed Runner and fan out alongside the primary route. Configuration, state, debug and run logs belong to the reusable processor instance.
- `sources/` contains adapter implementations. Each adapter subclasses `langbot_plugin.api.definition.abstract.platform.adapter.AbstractMessagePlatformAdapter` from the SDK.
- Core reads platform manifests without importing unused adapters. The first Bot to need a cold SDK starts an import on a dedicated single worker. Other cold starts wait on Core and check their saved configuration again before submitting work. Cached adapters and runtime lookups do not wait for imports. An admitted import may finish and populate the class cache after its caller leaves. Before registering a Bot, Core rechecks its saved state under the runtime lock. Feishu registration explicitly requests its SDK on the default executor. Both import paths expose the Core loop to SDKs that capture it during import.
- Platform entities such as `MessageChain`, `Image`, `At`, `Voice`, and events come from the SDK (`sdk/`, `langbot_plugin`), not from Core.
- `pkg/platform/image_urls.py` renews image references in authorized monitoring/history responses and before Host model attempts without downloading. The shared resource URL catalog persists renewed URLs behind stable references. OneBot connection-local state in `adapters/aiocqhttp/image_urls.py` identifies the implementation lazily and reuses NapCat credentials until their returned TTL expires. Other implementations use standard `get_msg` when the URL's creation or last successful check is at least 30 minutes old. URLs can be shared across Workspaces; bot ownership checks, credentials and original message identities remain scoped to their connection.

The platform layer should translate between external platform APIs and LangBot's shared message/event model. It should not contain LLM-provider logic or pipeline business logic.

## Pipeline Layer

Pipeline code lives under `pkg/pipeline/`.

Important pieces:

- `pool.py::QueryPool` stores pending queries and cached in-flight queries for plugin backward-compatible calls.
- `controller.py::Controller` schedules query processing and enforces concurrency.
- `pipelinemgr.py::RuntimePipeline` materializes database pipeline config into a runtime stage chain.
- `process/handlers/chat.py::ChatMessageHandler` is the main LLM conversation handler.
- Stage families include response rules, banned sessions, content filters, preprocessors, rate limits, message truncation, long text handling, response-back, and wrappers. Response rules, access control, filters, rate limits, long text and response-back delegate to the shared `pkg/message_policy/` runtime so Agent and command delivery apply the same bot policy.
- The pipeline is called **Chat** in user-facing text; identifiers keep `pipeline`.

Pipelines are configuration-driven. Prefer adding a stage or extending an existing stage family over hard-coding behavior in platform adapters.

## Agents, Providers, RAG, and Tools

Agent orchestration lives under `pkg/agent/`; model providers and tools live under `pkg/provider/`.

- `modelmgr/` manages configured model providers and requesters.
- `pkg/agent/runner/` discovers plugin Runner components, resolves bindings, constructs run-scoped context/resources, and records execution state.
- [Reliable Agent handoff](dev-docs/architecture/event-handoff.md) uses the existing event, binding, run ledger and Artifact references for private asynchronous Host requests.
- `tools/toolmgr.py` aggregates tools from native tools, plugin tools, external MCP servers, and skill-authoring tools.
- `tools/loaders/mcp.py` is the MCP client side: external MCP servers that LangBot connects to for agent tools.
- RAG lives across `pkg/rag/`, `pkg/vector/`, model services, and plugin KnowledgeEngine actions.

Do not confuse LangBot's MCP client side with LangBot's own MCP server at `/mcp`; they are different surfaces.

### Connected Coding Agents

Runners named `runtime:<node>/<harness>` use the [lbctl runtime gateway](dev-docs/architecture/lbctl-runtime.md). A live Workspace connection supplies execution capacity. The same orchestrator owns the grants, interaction state, run ledger and result stream. HTTP run callbacks pass through ExecutionAPI. No Python Runner installation is required on this path.

## Plugin System

The plugin system crosses the repo boundary.

In this repo:

- `pkg/plugin/connector.py` connects LangBot to the Plugin Runtime over stdio or WebSocket.
- `pkg/plugin/handler.py` exposes LangBot actions to the runtime and calls runtime actions for plugin operations.
- `pkg/provider/tools/loaders/plugin.py` exposes plugin Tool components to LLM runners.
- EventListener hooks are bot message lifecycle hooks: `RuntimeBot` emits `*MessageReceived` / `*CommandSent` and platform notifications, Chat stages and Agent delivery emit normal-message and response events, and only Chat emits prompt-processing events. Plugins are enabled per bot through `message_policy.plugins`.
- Webhook components are public ingress: `api/http/controller/groups/plugin_webhooks.py` serves `/plugins/webhooks/<installation_uuid>/<name>[/<path>]` without authentication, resolves the Workspace from the connector's desired-state projection (never request headers, like `/bots/<bot_uuid>`), and forwards the raw request (≤1 MiB, no `Cookie`) through `webhook_request` under that installation's binding and tenant scope. `pkg/plugin/webhook_ingress.py` owns per-installation admission and the response header policy: plugin responses share the WebUI origin, so they always carry a sandbox CSP. The plugin verifies the caller. URLs are listed by the `plugin.webhooks` operation (HTTP, MCP, assistant, plugins, lbctl).
- [Certified plugin policy](dev-docs/architecture/certified-plugins.md) defines Core's archive-fact, admission, and tenant-log-visibility boundary; the SDK remains responsible for certificate verification.

In `sdk/`:

- `src/langbot_plugin/api/` defines `BasePlugin`, component base classes, message/event entities, contexts, proxies, and manifests.
- `src/langbot_plugin/runtime/` implements `lbp rt`, plugin discovery, dependency installation, process launching, and control/debug connections.
- `src/langbot_plugin/entities/io/` defines the action protocol shared by LangBot, runtime, and plugin processes.

The Plugin Runtime supports stdio and WebSocket control transports. Direct local LangBot runs spawn the runtime over stdio on every OS, Windows included. Containerized/standalone deployments connect over WebSocket using `plugin.runtime_ws_url` and `--standalone-runtime`.

## Runner files

A third-party Runner can iterate `ctx.files.inputs()` and select final bytes with
`await ctx.files.add(...)`. The SDK completes that selection on success. See the
[working example](tests/e2e/utils/public_file_runner.py) and [file contract](dev-docs/architecture/artifacts.md).
The Host binds the run and destination. Chat files travel with the completed message.
Direct replies from plugins and lbctl share `agent/runner/runtime_files.reply_to_event`.
Publication requires its own grant and a policy-selected recipient.

Working directories stay with the executor. A Box can mount its durable workspace,
an execution machine can reuse its session directory, and a remote service can
operate without exposing a filesystem. Only selected inputs and outputs cross this
boundary. The tenant Workspace remains the authorization scope.

## Box Runtime and Skills

For lifecycle ownership, deployment and rollback, see [Box lifecycle](dev-docs/architecture/box-lifecycle.md).

Core owns Workspace settings, entitlement projection, retention and transfer limits,
and turn ownership. Core reads deployment policy through `pkg/box/config.py` and
Workspace settings through `pkg/box/settings.py`. Box Runtime advertises capabilities
during INIT and enforces physical capacity, process limits and filesystem boundaries.

Runner plugins choose sandbox enablement, reuse-key interpolation, acquisition,
binding, and explicit file import/export. The Host exposes authenticated resource
APIs (`get_box_status`, `list_boxes`, `acquire_box`) and run-bound operations
(`bind_box`, `import_box_attachments`, `export_box_files`). Box Runtime
owns backend lifecycle and atomically enforces capacity on acquisition. Reusing an existing
Box is allowed when no additional capacity remains.

The Host attaches one `agent.runner.run_context.RunContext` to the current Query.
It owns the admitted sources, input snapshots, read budgets and output registry.
The SDK and runtime gateway resolve the same invocation through
`Query._run_context`. The assistant can pass the context directly. File reads,
registration, delivery and path planning leave `RunContext.box` unset.
The first sandbox request attaches a `box.binding.BoxContext`. Concurrent
requests share initialization. The Host captures the private workspace owner
at admission and pins the backend on first use, or earlier for selected MCP
stdio sessions that require it. Imports and exports check the binding,
session generation and directory quotas. Closing rejects new work before
cleanup locks are acquired. Release detaches the Box and its credentials.
A later invocation on the same Query receives fresh file handles and budgets.

`BoxScope` identifies an owner. A binding stores one immutable `SessionHandle`
for a specific incarnation. `ctx.open_box()` sends one run-scoped action to
the Host. The Host serializes opens and binds, checks the creation receipt
against a direct lookup, and returns only the confirmed binding. A conflicting
key fails before allocation. A failed bind does not imply that a shared
environment can be deleted. Explicit listing and binding remain available.
Workflow steps pin one generation and never adopt a timeout successor.

Runtime status counts running slots, including in-flight starts and cleanup.
Core can only narrow the reported availability. Status reads never increase
the node limit. New self-hosted configuration sets
`box.allow_workspace_capacity_expansion` to false. An absent key retains the
previous policy on settings changes and acquisition. The atomic admission
decision also checks resource units and the creation queue.

Turn holds keep a managed environment available across commands. With
`managed_turn_lease`, Core requests a 120-second lease and renews confirmed holds
every 40 seconds. Renewals cannot create, wake or reacquire sessions. Waiting
for an interaction rotates the token, and finish stops renewal before release.
Each in-flight operation remains counted separately. Unleased clients keep
their existing release and idle-expiry behavior.

A run binds one Box before native sandbox tools or file transfer. The Host does not
choose a conversation scope or stage attachments before starting the Runner. Input
references retain the original attachment metadata; import yields paths specific to
the run. Output export requires explicit normalized absolute sandbox file paths and returns
opaque handles scoped to that run. The selected files are validated as one batch
before registration; successful export removes only those files, and cleanup
failure is a warning with accepted handles retained. Writing an outbox file alone
does not deliver it. `message.completed.file_ids` attaches explicitly exported
files to Pipeline output. Agents send them with `ctx.reply_files()`, subject to
event reply permission. The Pipeline wrapper never scans a Box. The Runner
uses `selected_ids` to distinguish the current batch from earlier pending
files. A malformed or missing selection is terminal. Closing
a run fences file access before cleanup, then releases its holds. A reusable
session may outlive its run. Runtime removes temporary storage after confirmed
stop. Named volumes and managed file leases have separate retention policies.

Network runs bind a Runtime session generation. External deletion, TTL expiry
and unrelated replacement fence both execution and file transfer, even when
the Box ID is reused. Stale cleanup leaves the replacement intact.
Only a trusted Runtime `command_timeout` retirement permits an open run to
recover its binding. Runtime checks the retired generation and Workspace
placement before creating or returning its recorded successor. Core rechecks
the run, placement, Box ID, backend and configuration revision before adopting
that generation. A command rejected before execution for that retirement may
be retried once. Timed-out commands and commands with unknown outcomes are
never automatically replayed. Before publishing the recovered environment to
the next operation, Core restores successfully imported inputs at their prior
paths. Retained files must match their original digests. User edits are never
overwritten during recovery. Intermediate results in lost temporary storage
cannot be recreated this way.

Native file tools pass a typed request to the public SDK client. The
`typed_file_operations` RPC carries session policy and one validated operation.
Core never sends a guest script for these tools. Runtime checks generation,
mounts, admission, quotas and timeouts under the same lifecycle as EXEC.
Each provider chooses its own adapter. A file result bypasses command preview
formatting. An ambiguous write or edit cannot be automatically replayed.
Process probes, stops and relay connections pin both session and process
generations so a delayed request cannot reach a same-name restart.

Box is the optional sandbox subsystem used by native execution tools, stdio MCP servers, agent-side skill authoring, and managed processes. Skill storage and read-only access are Core responsibilities and remain available without Box. Core and Box communicate exclusively over authenticated RPC; Core never shares a filesystem with Box and user host mounts are not supported.

In this repo:

- `pkg/box/service.py` is the application-facing facade for exec, sessions, managed processes, status, reconnects, and sandbox profiles.
- `pkg/box/backend_policy.py` applies deployment defaults and checks Runtime capabilities for the selected Workspace. Assistant and private Agent operations share the storage policy for backend compatibility, SDK support and mount requirements. A conflicting storage advertisement blocks acquisition and retirement. Core retains control of authorization and Cloud admission. Runners keep the existing Box calls.
- `pkg/box/billing.py` checks the Runtime billing protocol, balance and pricing revision for platform-funded compute. It reports confirmed windows to Space and acknowledges only accepted batches. The backend policy maps the signed connection to provider-specific options. Workspace and deployment credentials do not create platform usage events. Every Cloud session still requires a fresh admission grant. Only OpenSandbox is registered for platform funding. The SDK retains the original E2B usage codec for compatibility. Managed OpenSandbox verifies the signed account binding against the Box deployment and only accepts platform funding. The Runner cannot supply a connection, billing revision or credentials.
- BoxService's internal `prepare_skill_artifact` seam checks a pinned repository publication and prepares the Runtime's own verified cache over authenticated RPC. Each execution composes artifact references from authorized run pins; user execution payloads cannot choose cache digests or host mounts. See [Runtime artifact cache](dev-docs/BOX_ARTIFACT_CACHE.md).
- [Outbox export failures](dev-docs/BOX_OUTBOX_EXPORT.md) documents bounded reads, permission fallback, and cleanup after Runner acceptance.
- `pkg/box/connector.py` connects to the Box Runtime over stdio when Core launches it (Windows, Linux and macOS alike), or over WebSocket for Docker, `--standalone-box`, or an explicit `box.runtime.endpoint`. The rule is shared with the Plugin Runtime connector through `ManagedRuntimeConnector.select_runtime_transport()`.
- Core-launched Box subprocesses receive a stable `LANGBOT_BOX_INSTANCE_ID`:
  explicit `box.instance_id`, then the environment override, then Core's instance
  UUID. Standalone Box identity is fixed before RPC initialization; configure it
  at launch with `--instance-id` or `LANGBOT_BOX_INSTANCE_ID`, or persist its
  generated identity with `LANGBOT_BOX_DATA_DIR`. Box Runtime owns its private
  workspaces, artifact cache, and Docker artifact projections under
  `LANGBOT_BOX_DATA_DIR`. Each deployment needs its own data directory and
  identity. The runtime holds an identity lock, so Kubernetes uses Recreate
  rather than overlapping two owners during rollout. INIT cannot reassign Box
  ownership.
- `pkg/provider/tools/loaders/native.py` is the Core orchestration seam: the
  Skill loader supplies pinned artifact references for execution, and all native
  workspace file tools (`read`/`write`/`edit`/`glob`/`grep`) execute inside Box.
  `mcp_stdio.py` and execution-backed tools depend on Box availability.
- `pkg/skill/repository.py` is the fenced Workspace boundary for filesystem or database persistence. Database catalogs and retained versions live in `skill_registry`/`skill_versions`; package bytes use the shared database/named-S3 `pkg/storage/content.py` store. Metadata and resource reads do not materialize a persistent local cache and send exact publications to Box over RPC. Updates use a database `base_revision` CAS in the same tenant transaction as version/content writes. The filesystem backend retains the SDK `SkillStore` behavior. See [Skill persistence](dev-docs/SKILL_PERSISTENCE.md).
- `pkg/skill/manager.py` caches the Core repository catalog for progressive disclosure. Activation and read-only resource tools do not require Box; script execution and Workspace mutation still do.

Sandbox sessions, Runtime-owned private workspaces, and managed processes are
generation-scoped. LangBot validates the current execution binding before an MCP
stdio relay attach and sends the Workspace/generation binding in authenticated
headers, so a placement cutover retires stale processes and closes
already-attached relays.

In `sdk/`:

- `src/langbot_plugin/box/server.py` implements `lbp box` and the WebSocket endpoints on `:5410`.
- `src/langbot_plugin/box/runtime.py` owns sandbox sessions, Runtime-private workspaces, artifact cache mounts, quotas, and managed processes.
- `backend.py`, `nsjail_backend.py`, `e2b_backend.py` and `opensandbox_backend.py` implement sandbox backends. OpenSandbox uses Runtime-owned connection settings. Assistant and private Agent workspaces can use Docker named volumes or remote lifecycle API snapshots. Only Box resolves the service account and image for the trusted Workspace. Network policy and storage capabilities travel through Box RPC.
- `src/langbot_plugin/skill_store.py` is consumed by Core, not Box. Activation
  pins the first revision for a run in Host-owned run ledger metadata; instructions,
  resource reads, execution mounts, and revision-scoped dependency state use that
  exact publication. A new run refreshes the Workspace catalog and resolves the
  current revision, ignoring old conversation activation state. Lost in-memory
  pins in an active authorized run are reloaded from its ledger. After a Core
  process restart, expired run sessions cannot call tools: the Host rejects them
  rather than silently resolving a new version. This does not add automatic run resumption. Core mounts only activated and authorized Skills. Published
  trees are never agent write targets: authoring happens in Workspace drafts and
  an explicit registration/update atomically publishes the next revision. Core
  turns authorized content digests into generic read-only artifact references;
  Box does not understand Skill names, metadata, revisions, files, or CRUD.

Skill execution paths include the publication digest (`/opt/langbot-artifacts/<digest>`).
Docker mounts a read-only cache when creating the Box and atomically adds
verified packages before execution; E2B seals and verifies a private staging copy
before publishing a stable projection. nsjail applies the requested mounts in a
separate namespace for each execution. Activating a Skill after acquiring a Box
therefore does not recreate the session or stop its managed processes.

A shared Box remains a Workspace filesystem sharing boundary: its commands can
see previously materialized packages. Run pins prevent revision switching; they
are not access isolation between mutually untrusted programs in the same Box.
Use package-relative script paths or the path returned by activation. Core tools
translate legacy `/workspace/.skills/<name>` command paths to the run's digest
path, but do not rewrite paths embedded inside scripts. Published packages remain
read-only; use writable drafts and the existing per-run outbox for output.

Skill storage uses `skills.root`. Box execution config lives under `box:`:
`box.enabled`, `box.backend`, `box.runtime.endpoint`, and `box.local.*`. Start
LangBot with `--standalone-box` when connecting to an externally launched Box
runtime.

Box operates exclusively in network private workspace mode without requiring any
shared Core/Box filesystem or user host mounts. Deprecated keys
(`file_transfer_mode`, `workspace_mode`, `local_mounts`, and
`local.{host_root,default_workspace,allowed_mount_roots,skills_root}`) are logged
as warnings and ignored on upgrade. Runtime must acknowledge network workspace
support during INIT. Draft registration archives a bounded, link-free directory
inside Box, downloads it through the authenticated file protocol, then validates
and publishes once with the existing revision CAS. Run completion removes only
that run's inbox, outbox and snapshots through Runtime; drafts and other runs
remain. Fresh-install defaults and offline legacy import are selected during
startup as described in the persistence contract.

## HTTP API, Web UI, and MCP Server

The [Application API foundation](dev-docs/architecture/application-api.md) provides
versioned Workspace and execution-context operations for future consumer adoption.
Existing HTTP/MCP/assistant entrypoints retain their current service paths.

`pkg/api/http/controller/main.py` builds a Quart app, registers route groups, serves the built SPA, and wraps the ASGI app with the MCP dispatcher.

- HTTP route groups live under `pkg/api/http/controller/groups/`.
- Service-layer logic lives under `pkg/api/http/service/`.
- The built web UI is served from the frontend build path with SPA fallback.
- The MCP server lives under `pkg/api/mcp/` and is mounted at `/mcp`.
- The MCP mount binds authenticated request identity only. Each tool opens its own Workspace persistence scope in the session manager's execution task, before language lookup or service access; database scopes must not be inherited from the ASGI dispatcher.

The MCP server intentionally exposes a curated subset of the API. Tools call service classes directly rather than making HTTP requests back into LangBot.

Maintenance rule: when adding, removing, or changing an HTTP endpoint that should be agent-accessible, update the matching MCP tool and the relevant in-repo skill under `skills/` in the same pass.

## Persistence and Configuration

Persistence is centered on `pkg/persistence/mgr.py`.

- SQLite is the default database; PostgreSQL is supported.
- Independent single-workspace OSS reads on pooled file SQLite use one fixed, UUID-bound SELECT for the Workspace directory and execution state. Each binding check reads a fresh snapshot and applies the same lifecycle, generation, and fence checks. Caller-owned transactions keep their session and pending changes. A separate fixed metadata lookup can use the same connection path under an explicit matching Workspace scope. Plugin admission and reconciliation also use fresh parameterized reads for installation flags, individual settings and the ordered Workspace directory. Other scopes and backends retain the scoped read path.
- File SQLite retains up to 15 workers across adjacent bursts and reuses recently returned connections first. Once more than five connections have been in use together, 30 seconds without parallel borrowing allows the WAL pool to retire when all connections are back. New checkouts go to a fresh pool while old workers close. Shutdown waits for that cleanup. Shared in-memory databases never retire on idle.
- Every SQLite connection sets a 30-second `busy_timeout` for concurrent writer bursts and a 64 MiB `journal_size_limit`, including connections recreated after migration or pool disposal. SQLite's default automatic checkpoint policy and synchronous setting remain unchanged. The limit reduces retained WAL space when the WAL resets; it does not cap active transactions or WAL pinned by readers. Online maintenance does not periodically force checkpoints or truncate WAL files. Diagnose persistent excess growth by checking checkpoint progress and actual transaction lifetimes, then shorten the responsible transaction rather than forcing readers to finish.
- After schema initialization and migration, every SQLite startup completes `wal_checkpoint(TRUNCATE)` before runtime setup and producers start. Lock waits allow up to 60 seconds; checkpoint I/O may take longer. An incomplete checkpoint fails startup without undoing successful migrations, and the next startup retries even at schema head. The connection busy timeout is restored afterward. PostgreSQL is unaffected.
- SQLite files use incremental auto-vacuum. Migration `0042_sqlite_incremental_vacuum` converts existing files before producers start, with a verified backup and restoration on conversion failure when a full rebuild is required. Fresh files enable the format before creating tables. Monitoring cleanup reclaims free pages in independent adaptive batches (1–512 pages, starting at 8, targeting 25 ms), pausing 250 ms between batches and starting no new batches after a two-second round budget. Busy writers take priority. No full `VACUUM` or forced WAL checkpoint runs during online cleanup.
- Models live under `pkg/entity/persistence/`.
- `pkg/persistence/media.py::MediaReferenceText` validates bound conversation payloads on ORM/Core writes while preserving the existing TEXT schema and string API. It rejects recognized structured inline images: retained images go through `MediaCache.externalize_chain_dump()` before serialization, while metadata-only snapshots and transcripts use `redact_inline_images()`. Reads and comparisons preserve historical values for incremental cleanup. Runtime/adapter messages, arbitrary diagnostic text, and opaque strings are outside this contract.
- `pkg/persistence/resource_urls.py` interns structured resource URL fields in retained messages, history and monitoring at the typed SQL boundary, in the source transaction. `MediaReferenceJSON` preserves native JSON monitoring details. Payloads store opaque references to the global `resource_urls` catalog; typed SQL reads and comparisons expand them to current URLs, preserving API shapes and source-record authorization. Configuration URLs and URLs in free text are excluded. Catalog lookups use only the primary-key and URL-hash unique indexes. Successful refreshes overwrite the current URL and persist the check time even when standard `get_msg` returns the same URL. Converging URLs retain only ID redirects, with no old URL. PostgreSQL row locks serialize concurrent refreshes. SQLite serializes refreshes per engine without holding a write transaction during upstream calls, then checks the catalog snapshot in a short immediate write transaction so another engine's newer result is not overwritten. Bounded in-memory aliases let reused Runner payloads resolve old URLs without retaining those URLs in the database. Migration `0041_resource_urls` normalizes existing payloads using their source creation timestamps before producers start; downgrade expands references before dropping the catalog.
- Timezone-less SQL `DateTime` columns store UTC-naive values on both backends. Normalize aware values with `pkg/persistence/datetime_utils.py::as_naive_utc` at the bind boundary, including deadlines, leases, event times, and query/retention cutoffs; do not merely strip an offset. Existing naive rows represent UTC. Restore UTC awareness for application comparisons and epoch serialization. Runner ledger/event/transcript stores follow this existing schema contract without a data migration or changes to journal/tenant authorization.
- Fresh schemas are created from current metadata, then Alembic migrations run to head. LangBot 4.x does not upgrade 3.x databases.
- New schema changes use Alembic under `pkg/persistence/alembic/versions/`; there is no legacy migration chain in 4.x.

Configuration starts from `src/langbot/templates/config.yaml` and is generated into `data/config.yaml` on first run. Fresh files select database Skill/content persistence and network Box transfer; old explicit choices and missing-key legacy behavior remain compatible. Before producers start, scoped legacy publications and local assets import with database-owned progress and fencing, retaining old sources; see [Skill persistence](dev-docs/SKILL_PERSISTENCE.md). Most long-lived managers read from `ap.instance_config.data`.

Storage maintenance applies `storage.media_cache.retention_days` to both CAS files and historical inline images. Inline image expiry uses the owning record's creation time and preserves text, URLs, and record identity. It does not backfill CAS. `pkg/storage/inline_media_cleanup.py` processes one payload row at a time, with a per-table limit of 100 indexed candidates or 8 MiB of JSON characters per maintenance pass (one oversized row may exceed the latter limit). Run events lack a Workspace column, so their candidate cursor also advances past foreign or missing records; payloads are loaded only after checking Workspace ownership. Durable Workspace metadata cursors and timestamp/identity indexes keep completed history out of subsequent scans; newly written history must retain its actual creation timestamp. Updates and cursor advancement commit together. Invalid historical JSON is preserved. SQLite pages become reusable after payload removal; the database file is not automatically vacuumed by this task.

### Conversation summary boundary

`MonitoringService` delegates all interactive session lists to `SessionSummaryReader` in `pkg/persistence/`. The reader selects public columns from `monitoring_sessions` without history joins or repairs, keeping list cost independent of historical payload size. Sessions describe conversations, not executions; API filter semantics are documented in [LangBot MCP Operations](skills/skills/langbot-mcp-ops/SKILL.md#unified-execution-monitoring).

`SessionSummaryWriter` updates summaries in the source write's Workspace transaction. Each distinct message record counts once, including assistant and failure records. A platform `message.received` event contributes only while no non-assistant message matches its event ID or legacy message ID. Replays add no credit; late links retire ingress credit once, including across group/topic sessions. Observed start/activity timestamps never shrink the session's time range. Live writes and offline initialization share the same source mapping.

All display fields come from one source snapshot, including empty values. Missing names display the user ID instead of inheriting another record's name. Non-assistant sources outrank assistant sources, followed by timestamp and binary source-key order. Processor filters match the selected snapshot. Immutable message winners fold into `base_snapshot`; uncovered ingress retains a replaceable `candidate_snapshot` on its receipt. Covering or transferring ingress restores the remaining winner atomically, without reading history.

Receipts and event anchors are Workspace-scoped and expire in bounded batches under history retention. Expiry preserves counters and seals any uncovered ingress snapshot into the base in the same transaction. Summaries are deleted only after their receipts are gone. Deduplication and late linking are guaranteed within this retention window.

Migration `0040_session_summaries` marks historical Workspaces as pending. OSS startup automatically completes `SessionSummaryBackfill` before starting HTTP or message producers, then continues in the same process; no manual backfill or additional container restart is needed. Batches and progress commit together, so an interrupted startup resumes from its cursor. Initialization is bounded, never selects message bodies or variables, and preserves historical counts as a lower bound when source history has expired. Invalid or oversized required metadata stops startup for diagnosis. Fresh databases and completed initialization skip history scanning; pending source writes remain blocked. There is no request-time or background repair.

Cloud startup skips the per-Workspace summary scan. Each source write still requires initialized summaries in its tenant transaction and fails closed while initialization is pending. For Cloud deployment or manual maintenance, stop **all** writers, back up the database, apply the migration, and run the command below for each pending Workspace before starting services. Set the named environment variable to a `sqlite+aiosqlite` or `postgresql+asyncpg` database URL; SQLite must point to an existing file. The connection must have access to the migrated schema and Workspace.

```bash
uv run python -m langbot.pkg.persistence.session_summary_backfill \
  --workspace WORKSPACE_UUID --writers-stopped \
  --database-url-env LANGBOT_SUMMARY_DATABASE_URL
```

## Frontend

The frontend lives in `web/` and is a Vite SPA using React Router 7, shadcn/ui, Tailwind CSS, and pnpm. It is not Next.js, despite some historical filenames.

In development, `pnpm dev` serves the UI on `:3000` and reads `VITE_API_BASE_URL` to call the backend on `:5300`. In production, the built frontend is packaged into the Python distribution and served by the backend.

Keep frontend API behavior aligned with `pkg/api/http/service/` and route groups. User-facing strings must go through the existing i18n setup.

## Agent-Facing Surfaces

LangBot is deliberately agent-friendly. The agent-facing surfaces are part of the architecture, not extra docs.

- `skills/` is the single source of truth for in-repo skills.
- `pkg/api/mcp/server.py` exposes the LangBot MCP server at `/mcp`.
- `lbctl` calls the authenticated HTTP Service API from a terminal; its source and releases live in `langbot-cli`.
- `api.global_api_key` authenticates API/MCP access without a browser login.
- `AGENTS.md` and `ARCHITECTURE.md` tell coding agents how the repo works.

When one of these changes, update the others if the behavior or contract changed. API, MCP tools, and skills are one system; drift is a bug.

## Where to Change Things

- New HTTP API: add/adjust a service in `pkg/api/http/service/`, a route group in `pkg/api/http/controller/groups/`, tests, and MCP/skills if agent-accessible.
- New platform adapter: add a `pkg/platform/sources/*` adapter, component metadata/templates as needed, i18n, docs, and tests/smoke coverage.
- New pipeline behavior: add or extend a pipeline stage family under `pkg/pipeline/`; avoid putting pipeline rules in adapters.
- New LLM provider/requester: work under `pkg/provider/modelmgr/` and related service/UI surfaces.
- New LLM tool source: extend `pkg/provider/tools/loaders/` and `ToolManager` intentionally.
- New plugin component/API/protocol: change `sdk/` in the same PR as the LangBot bridge code; release the SDK before publishing the standalone Core PyPI package that needs it.
- New Box capability: change both `pkg/box/` and `sdk/src/langbot_plugin/box/`, plus config and tests.
- New database schema: add an Alembic migration.

## Design Biases

- Keep platform translation, pipeline orchestration, provider execution, and runtime protocols separate.
- Reuse existing registries and service layers instead of adding parallel paths.
- Prefer small, explicit agent surfaces over exposing every internal API.
- Treat cross-repo contracts with the SDK as public interfaces.
- Test behavior at the narrowest useful layer first, then add integration/e2e coverage for runtime or platform changes.

## Documentation repositories

The public documentation site lives in `docs/` and is built with Node.js 24 and Fumapress. Internal design and review notes live in `dev-docs/`. The landing site keeps its `docs` submodule path but tracks LangBot `master`, building from the nested `docs/` directory. The old `langbot-app/langbot-docs` repository can be archived; publication never writes to it. See `dev-docs/DOCS_MIGRATION.md` for publication and cutover details.
