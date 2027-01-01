# Architecture

This document maps the plugin SDK in `sdk/` of the LangBot monorepo (formerly the `langbot-plugin-sdk` repository). It explains the durable structure and cross-process contracts. For working rules, commands, and pitfalls, see `AGENTS.md`.

## What This Package Is

The plugin SDK is the infrastructure package behind LangBot's plugin and sandbox systems. It is published to PyPI as `langbot-plugin` (tags `sdk/vX.Y.Z`). Core source installs resolve their exact package requirement to this checkout's editable `sdk/`; the standalone Core PyPI package retains the published dependency.

The package has four roles:

- **Plugin SDK**: public APIs and entities imported by plugin authors.
- **CLI**: `lbp`, used to scaffold, run, debug, build, publish, and launch runtimes.
- **Plugin Runtime**: `lbp rt`, the host process that manages plugin packages and plugin processes.
- **Box Runtime**: `lbp box`, the sandbox runtime used by LangBot's Box subsystem.

The runtime code under `src/langbot_plugin/runtime/` is AGPL; the rest of the package is Apache 2.0.

## Repository Boundary

The SDK shares the LangBot repository but is versioned and released separately.

- LangBot Core (`../src/langbot/`) owns product behavior, HTTP API, web UI, platform adapters, pipeline execution, model/tool orchestration, persistence, skills integration, and the LangBot-side runtime connectors.
- The SDK (`sdk/`) owns plugin author APIs, shared message/event/context entities, the action RPC protocol, the execution-independent filesystem Skill store, `lbp`, Plugin Runtime implementation, and Box Runtime implementation.
- Plugins import this package directly; LangBot also imports it for shared entities and runtime protocols.

If a change alters shared entities, component contracts, action names/payloads, runtime behavior, or Box models, change and test SDK and Core together in one PR. Source-based Core deployments use that checkout directly; publishing the standalone Core PyPI package requires a matching SDK release first.

## Top-Level Layout

```text
sdk/
├── src/langbot_plugin/
│   ├── api/                  # Public plugin-author SDK
│   │   ├── definition/       # BasePlugin, components, manifests
│   │   ├── entities/         # Contexts, events, builtin platform/provider models
│   │   └── proxies/          # APIs exposed to plugin code
│   ├── cli/                  # `lbp` entrypoint and subcommands
│   ├── runtime/              # Plugin Runtime (`lbp rt`)
│   ├── box/                  # Box Runtime (`lbp box`)
│   ├── skill_store.py        # Execution-independent Skill package storage
│   ├── workspace.py          # Neutral Workspace namespace identity
│   ├── entities/io/          # Action RPC request/response/error/action models
│   ├── assets/               # Scaffolding templates and page SDK asset
│   └── utils/
├── docs/                     # Supplemental protocol/component docs
├── tests/                    # Unit and black-box tests
├── pyproject.toml
└── README.md
```

## Public Plugin SDK

Plugin-facing APIs live under `src/langbot_plugin/api/`.

- `definition/plugin.py` defines `BasePlugin`.
- `definition/components/` defines component base classes.
- `definition/components/manifest.py` defines component manifest models. Plugin
  manifests may set `execution.sharedRuntime: shared-runtime-v1` together with
  `execution.componentModel: stateless-v1`; omission keeps the legacy dedicated
  object model.
- `certification.py` defines optional ZIP-comment certification envelopes. It
  canonicalizes envelope JSON, normalizes the ZIP digest by removing the comment,
  and verifies the signed manifest identity and runtime profile without changing
  unsigned archive output. New certificates exist only for Cloud cross-tenant
  sharing of one Worker and one plugin/component singleton, not dedicated mode;
  older v1 claims without signed stateless component model cannot authorize sharing.
- `entities/` defines event/context/message/provider data models passed across LangBot, runtime, and plugin code.
- `proxies/` defines methods plugins can call back into LangBot, such as messaging, storage, model invocation, tools, RAG, and query-scoped APIs.

Plugins extend LangBot through seven component types:

- `Command`
- `Tool`
- `EventListener`
- `KnowledgeEngine`
- `Page`
- `Webhook` (public HTTP ingress; callers are verified by the plugin)
- `Runner` (Agent execution and event processing)

The CLI scaffolds components via `lbp comp <Type>`. Component templates live under `src/langbot_plugin/assets/templates/`; generation logic lives under `src/langbot_plugin/cli/gen/`.

## CLI Architecture

`lbp` is declared in `pyproject.toml` and enters at `src/langbot_plugin/cli:main`, implemented by `src/langbot_plugin/cli/__init__.py`.

Subcommands:

- `init`: scaffold a plugin project.
- `comp`: generate a plugin component.
- `run`: run/remote-debug a plugin against a Runtime debug server.
- `build`: package a plugin zip.
- `publish`: publish a plugin to the marketplace.
- `login` / `logout`: marketplace authentication.
- `rt`: launch the Plugin Runtime.
- `box`: launch the Box Runtime.
- `ver`: print package version.

Subcommand implementations live under `cli/commands/`, `cli/run/`, and `cli/gen/`. CLI i18n lives under `cli/locales/`.

## Action RPC Protocol

Streaming callers may send `stream_flow_control: 1` in the request envelope.
Supporting senders number data responses with `stream_index` starting at 1 and
allow eight unacknowledged frames per stream. After processing four frames, the
caller sends `__stream_ack` with the original `seq_id` and cumulative `index`,
using the original immutable installation context. The sender validates the
context and index before returning credit. ACK admission has its own bounded
capacity, separate from business actions and cancellation/heartbeat capacity.
Only that stream's producer waits for credit; the connection router never waits
on a consumer queue. Forwarding hops negotiate independently.

Each streamed frame is limited to 1 MiB of serialized UTF-8 and each receiving
buffer to 128 frames / 8 MiB. Oversize or legacy overflow is a terminal error,
never a silently dropped delta. Older senders ignore the optional request field;
without `stream_index`, callers send no ACKs and retain bounded legacy routing.
Older callers omit the field, so new senders retain legacy push behavior.
This compatibility does not provide backpressure on legacy hops; all hops must
be upgraded for end-to-end flow control. Unfinished/failed/closed consumers send
best-effort scoped cancellation, and producers explicitly close their iterators.
The wire timeout bounds idle reads and ACK waits, not arbitrary time spent by
application code processing a yielded value.

Event and tool calls propagate timeouts and caller cancellation from Core to
the Runtime and from the Runtime to the active plugin. Each hop sends a
best-effort `__cancel_action` for its own request sequence and installation
binding. For a batch, Core uses the first binding and the Runtime uses the
binding currently being dispatched. Closing a command stream also closes
the downstream iterators. Cancellation is cooperative and cannot undo
side effects a handler has already performed.

The runtime protocol is a bidirectional action RPC protocol over stdio or WebSocket. It is implemented by `runtime/io/handler.py` and data models under `entities/io/`.

Core opts into inline JSON decoding and envelope validation for ASCII text
messages up to 4 KiB on its Runtime control WebSocket. The reader yields
after each such message, including malformed input. Larger or non-ASCII
messages keep the bounded executor path. Other connections retain their
existing codec policy. This changes neither the wire format nor the
admission, installation binding, stream credit or cancellation checks.

On the same connection, Core can encode a plain `ActionResponse` inline when a
bounded walk fits the 4 KiB budget, including JSON escaping, field names and
per-node work. This path reuses the standard serializer and yields before
sending. Requests, custom models, deep or oversized values and reserved
transport-control work retain their original executor paths.

Opt-in local diagnostics can also record process intervals independently of
request sampling. `utils.perf.record_process` takes a wall-clock start time and
duration in nanoseconds and never inherits a Run, trace or parent span. Core
uses this for full GC pauses and observation windows. Older SDKs still support
request tracing without these process intervals.

Request shape:

```json
{ "seq_id": 1, "action": "action_name", "data": {} }
```

Tenant-scoped control actions must carry a complete, trusted installation
binding without placing authority in the action payload:

```json
{
  "seq_id": 1,
  "action": "action_name",
  "data": {},
  "context": {
    "instance_uuid": "instance-id",
    "workspace_uuid": "workspace-id",
    "placement_generation": 1,
    "installation_uuid": "installation-id",
    "runtime_revision": 1,
    "artifact_digest": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  }
}
```

`SET_RUNTIME_CONFIG` is the instance-scoped handshake. It carries no Workspace
context and accepts this frozen payload:

```json
{
  "runtime_identity": {
    "instance_uuid": "instance-id",
    "runtime_id": "short-lived-runtime-id"
  },
  "worker_policy": {
    "max_cpus": 1.0,
    "max_memory_mb": 512,
    "max_pids": 128,
    "max_open_files": 256,
    "max_file_size_mb": 512,
    "max_concurrent_restarts": 1,
    "restart_failure_threshold": 8,
    "restart_failure_window_seconds": 30.0,
    "restart_circuit_open_seconds": 60.0,
    "require_hard_limits": true
  },
  "runtime_profile": "shared",
  "cloud_service_url": "https://space.langbot.app"
}
```

The Runtime identity and worker policy can be repeated exactly after a control
reconnect but cannot be changed for the life of the Runtime process. A new
authenticated control handler atomically supersedes the old handler; old
requests fail even if the old transport has not finished closing.

After the handshake, every tenant-scoped LangBot-to-Runtime action (including
file chunks) requires the complete immutable tuple
`(instance_uuid, workspace_uuid, placement_generation, installation_uuid,
runtime_revision, artifact_digest)`. Missing context, a different instance, or
an attempted generation/revision/artifact rebind fails closed. Instance-scoped
actions reject tenant context. Plugin payload fields are never authoritative
for these bindings.

In the `shared` profile, `PluginManager` indexes desired state by the complete
installation binding. Each desired-state entry has an additive
`execution_mode`: omission or `dedicated` preserves the historical one-process
per installation behavior, while `shared-runtime-v1` opts a certified
`shared-runtime-v1` installation into a digest-scoped worker pool. Core is
responsible for selecting `shared-runtime-v1` only after certification succeeds;
the Runtime never infers shared authority from tenant-controlled manifest data.
The instance-scoped `RECONCILE_PLUGIN_INSTALLATIONS`
action replays the authoritative set, while tenant-scoped
`APPLY_PLUGIN_INSTALLATION` and `REMOVE_PLUGIN_INSTALLATION` actions change one
installation. Newer placement generations or Runtime revisions fence the old
worker immediately; stale or cross-Workspace transitions fail closed.

Dedicated enabled installations remain owned by installation-scoped
Supervisors. A certified shared worker is keyed by the raw artifact digest and
currently has pool size one: the first slot attach starts it and the last slot
detach stops it. Installations sharing that process use one `BasePlugin` and one instance of each
component. Lightweight slots retain immutable config snapshots, Host authority,
revision and task ownership. Invocation-local context selects the slot; config
updates replace that snapshot without recreating components. Revision and
generation fencing remove the exact stale slot, cancel its in-flight actions,
and prevent background calls after detach.

Unexpected worker exit is recovered with bounded exponential backoff. Disable,
remove, placement generation changes, Runtime revision changes, and shutdown
fence the old Supervisor before it can relaunch, while reconcile and control
reconnect restore the authoritative desired set.

Restart attempts also pass through one Runtime-wide coordinator. Launches are
globally bounded until a worker completes initialization; repeated unexpected
exits in the configured window open a circuit. After cooldown, exactly one
half-open probe may launch, and it must remain stable before the circuit closes.
A child that does not become ready within 30 seconds is cancelled and reaped.
Aggregate coordinator counters are exposed through Runtime health without
installation or Workspace identity. Initial launches share the admission gate
but only retries by a supervisor count toward `restart_attempts_total`.
For each worker mode, `restart_backoff` reports the scheduled delay of the most
recent still-active wait (zero when none remain) and the cumulative scheduled
seconds across all waits, including those later cancelled.

Plugin packages are verified against `artifact_digest` and extracted once into
a read-only `artifacts/sha256/<digest>/code` tree. Installations may share that
code tree. Dedicated mode gives each installation a separate process and private
`home`, `tmp`, and `data` directories. Certified shared workers mount no
installation or tenant-writable directory; their writable scratch belongs to
the digest process and tenant state must go through Host actions. A dedicated
worker capability is bound to one complete installation tuple; its invocation
scope reads the plugin's own config (written by `INITIALIZE_PLUGIN`, so it is
visible in `initialize()`) and is not revoked when an action returns, so
background tasks started by `initialize()` or a handler keep Host authority for
that installation. Runner invocations nested inside it are still revoked when
the run ends. A shared worker
capability is additionally bound to its digest; after registration, every slot
RPC carries an exact current `InstallationBinding` and cannot select or rebind
tenant scope.

Before any desired-state artifact worker is launched, the Runtime prepares an
immutable dependency tree. The shared profile binds it to the verified artifact,
requirements bytes, Python ABI and installer schema. The OSS
profile can reuse the same plugin's tree across code-only releases when the
resolver and platform match. Each worker retains its exact artifact binding.
A stable per-artifact binding preserves the selected tree on offline replay.
Tombstoning retires the tree only after its last installation releases it.
The last OSS installation also releases the plugin's tracked trees and pip
caches from previous revisions.
The Runtime atomically publishes the tree under
`environments/sha256/<environment-digest>`. Concurrent installations reuse the
same ready tree. Failed or partial preparations are removed and reported as the
stable `dependency_prepare_failed` desired-state failure. Pip control options in
an artifact's `requirements.txt` are rejected because only Runtime configuration
may select indexes or trusted hosts.

The dependency admission path has one bounded historical ABI exception: nine
explicit `langbot-team` archive identities with exact raw SHA-256 digests and
`langbot-plugin==0.6.1` may use the Runtime-owned SDK **0.7.6** in `dedicated`
mode only. Artifact bytes are verified before extraction; a changed archive,
identity, requirement, Runtime version, or shared execution mode fails normal
SDK pin validation. This does not issue a certificate or change Core placement
eligibility, and it does not install an older SDK into a worker. Cache schema is
bumped so pre-exception dependency environments are never silently reused.

Workers in the shared Runtime profile launch through nsjail with policy-owned
cgroup CPU, memory, and
PID limits plus file/process rlimits. If `require_hard_limits` is true, missing
nsjail or cgroup v2 delegation makes configuration fail closed. The Runtime
nests every worker cgroup under its own cgroup (`langbot-runtime/` for its own
processes, `langbot-plugin-workers/` for sandboxes) so the container memory limit and accounting cover all
sandboxes; the workers subtree is capped at the Runtime cgroup's `memory.max`
minus `LANGBOT_PLUGIN_RUNTIME_MEMORY_RESERVE_MB` (default 2048). Each resident
worker attempt gets its own `worker-*/` parent for nsjail's `NSJAIL.<pid>`
leaf. Its hierarchical `memory.events` retains the OOM kill count after nsjail
reaps the child and removes the leaf. Dedicated worker processes inherit
`oom_score_adj=1000`; certified shared workers retain the Runtime's score.
Run the
Runtime container privileged in its private cgroup namespace and never
bind-mount the host `/sys/fs/cgroup`: delegation refuses the host root cgroup
because sandboxes there escape every container limit. Their dependency
tree is prepared in a separate nsjail and mounted read-only into the worker.
Artifact `.env` files are not loaded in the shared profile. The default
`oss_dev` profile prepares the same kind of persistent tree with direct pip and
adds it to the direct worker's import path, while keeping artifact `.env`
behavior for local open-source development. POSIX workers use stdio RPC. On
Windows, where asyncio cannot support the required subprocess and pipe behavior
together, the Runtime owns the worker process while the worker connects back to
the loopback WebSocket server with its one-use registration capability.
The Runtime waits for this immutable profile handshake before inspecting legacy
plugin state. A shared Runtime never scans, installs dependencies for, or
launches the global `data/plugins` tree; only apply/reconcile desired state may
start an installation worker.

Response shape:

```json
{ "seq_id": 1, "code": 0, "message": "success", "data": {}, "chunk_status": "continue" }
```

Core mechanics:

- `seq_id` correlates responses to requests.
- `context` carries trusted tenant/installation authority independently of
  plugin-controlled `data`; it is mandatory on tenant control actions.
- Messages with `action` are requests; messages with `code` are responses.
- Each peer may initiate requests on the same connection.
- `Handler.call_action()` waits for one response.
- `Handler.call_action_generator()` consumes streamed responses.
- Streaming emits `chunk_status: "continue"` chunks and ends with `"end"`.
- File transfer uses `CommonAction.FILE_CHUNK` with 16 KiB chunks encoded as
  base64 and stored under `data/temp/lbp/`. Authenticated Box INIT peers may
  offer and acknowledge `file_chunk_256k: true` to use fixed 256 KiB chunks;
  plugin channels and unacknowledged senders retain 16 KiB. The client prepares
  its larger receive limit before offering it, and each send fixes its chunk
  length for that transfer. Each connection direction admits one large file
  chunk through encoding and ACK at a time, so concurrent transfers cannot queue
  many large messages ahead of control actions. Other actions do not acquire this
  file-send lock. Waiting for this slot consumes the existing ACK timeout budget.
  Existing action admission and receive limits still apply.
  New transfer keys are high-entropy opaque capabilities;
  the receiver durably binds each capability to its exact authority namespace so
  a later read can recover that namespace after the action or handler ends. An
  explicit current context must still match, and the receiver never scans other
  namespaces. Legacy opaque basenames remain supported. Absolute paths,
  separators, `..`, and unsafe extensions are rejected.
- The transfer root is created and bound to one exact directory inode by walking
  every component from `/` without following links, so a swapped component cannot
  redirect a transfer. Deployments that deny inspecting the ancestors while still
  reaching the root itself (fnOS applications inside `/vol2/@appshare/...`,
  sandboxed containers) keep working: ancestors are opened path-only when a
  read-only open is refused, and a root whose ancestors are entirely denied is
  bound `O_NOFOLLOW` at the deepest reachable directory. Every component below
  that point, the root descriptor, and all later operations keep the same
  no-link, relative-only guarantees; the per-transfer drift check re-identifies
  the configured path the same way.

Action enums are the protocol contract:

- `CommonAction`
- `PluginToRuntimeAction`
- `RuntimeToPluginAction`
- `LangBotToRuntimeAction`
- `RuntimeToLangBotAction`
- `LangBotToBoxAction`

Do not duplicate action strings outside these enums.

## Plugin Runtime

`lbp rt` enters `runtime/app.py::main()` and builds `RuntimeApplication`.

Runtime graph:

```text
LangBot PluginRuntimeConnector
  ↔ control connection
  ↔ RuntimeApplication
  → PluginManager
  → PluginContainer(s)
  ↔ PluginConnectionHandler(s)
  ↔ plugin process(es)
```

Important modules:

- `runtime/app.py`: selects stdio vs WebSocket control transport, starts control/debug servers, launches plugin manager tasks.
- `runtime/context.py`: shared runtime context object.
- `runtime/settings.py`: runtime settings, including marketplace/cloud URL.
- `runtime/plugin/mgr.py`: plugin discovery, installation, dependency checks, launch, shutdown, event/tool/command/RAG/page dispatch.
- `runtime/plugin/container.py`: loaded plugin package, manifest, component containers, status.
- `runtime/io/handlers/control.py`: actions LangBot calls on the Runtime.
- `runtime/io/handlers/plugin.py`: actions the Runtime calls on plugin processes.
- `runtime/io/controllers/`: stdio/WebSocket server and client controllers.
- `runtime/io/connections/`: transport-specific connection implementations.

The Runtime has two external channels:

- **control channel**: LangBot ↔ Runtime, stdio or `:5400/control/ws` by default.
- **debug channel**: plugin dev process ↔ Runtime, WebSocket `:5401/plugin/debug/ws` by default.

Installed plugin processes do not authenticate with the shared debug key. For
each child launch, the Runtime reads the installed `manifest.yaml`, issues a
short-lived one-use registration capability bound to that author/name, and
passes only that capability to the child. The capability is consumed before
Host settings are requested, cannot be replayed, and the plugin must preserve
the same manifest identity after initialization. On Windows the child receives
an explicit environment allowlist, so Runtime and Box control secrets are not
inherited.

WebSocket control may use the high-entropy
`LANGBOT_PLUGIN_RUNTIME_CONTROL_TOKEN` in the
`X-LangBot-Plugin-Runtime-Token` handshake header. OSS defaults to no control
token when both LangBot and Runtime leave it unset; if either side configures
one, both sides must use the same value. The debug server instead accepts only
Workspace-scoped random credentials issued through the authenticated control
channel. Each Workspace gets a different token, valid for two hours, and
`lbp run` sends it in the `X-LangBot-Plugin-Debug-Key` handshake header
sessions. Windows production children use their one-use registration
capability in `X-LangBot-Plugin-Registration-Capability` instead. The
instance-scoped `SET_RUNTIME_CONFIG` handshake and per-action installation
bindings are authorization fences after transport authentication; neither is a
substitute for authenticating the peer.

An OSS-only exception permits legacy knowledge `FILE_CHUNK` replies carrying
`ActionContext`: the active, configured control connection must target the local
instance and already-bound Workspace/generation, and its installation capability
must exactly match a live registered plugin connection. Payload scope is ignored.
Shared transfers still require a complete binding; candidate artifact pretransfer
validates that binding without activating desired state. Transfer ownership and
tenant-visible plugin containers/log routing remain installation scoped even
when several slots use one process.

Legacy OSS plugins are stored under `data/plugins/{author}__{name}`. Runtime
plugin processes normally run as separate Python processes and connect back via
stdio or debug WebSocket. Shared workers instead use the digest-addressed
artifact tree and installation-private paths described above. RPC transfer files
created inside a shared worker use its private writable tmp mount; files accepted
by the Supervisor are stored in an installation-private Runtime directory and
enforce the instance file-size policy.

## Box Runtime

Runner plugins choose reuse keys and decide when to acquire, bind and transfer
files. The Host checks Workspace policy and placement. The Runtime owns the actual
allocation. A logical Box ID can be reused. Each newly created allocation has a
fresh `session_generation`, independent of the Workspace's `placement_generation`.
Bound commands and file requests must match the current binding. A generation
check prevents late cleanup from releasing a replacement.

[Durable workspace storage](src/langbot_plugin/box/workspace_storage.py) separates
local directories and operator-mounted volumes from the sandbox execution backend.
`SessionWorkspace` in `box/workspace_binding.py` tracks partial preparation,
bind identity and the volume handle through startup. A failed start can leave a
writer behind. Keep its reservation until recovery can prove that cleanup is safe.
After a confirmed stop, release the mount and remove an owned temporary directory.
Named durable workspaces survive a normal stop. The Runtime coordinates their
owner locks, reset and checkpoints through `box/durable_workspaces.py`.
`SessionWorkspace.managed_mount` reserves a managed file lease only after the
provider journal records a new writer. Once bound, the same typed file RPC
handles read, write and list operations under the session generation across
local directories, mounted volumes and remote sandboxes. Only the selected
backend knows how the guest accesses those files.
`retains_workspace_on_timeout` tells Core whether the successor may contain edits
to earlier inputs. This covers named workspaces and actual managed file leases.
Core checks retained bytes before reuse and can re-import authorized inputs into
a fresh directory. File-pool pressure may evict an idle lease before its TTL.
A mounted provider verifies exclusive access, mount identity and native quotas.
Its feature name must match in INIT and status. A failed mount never selects
local storage. Core gets static provider capabilities from `workspace_profiles()`. A directory
provider binds its own handle with `prepare_bind`. A pending start keeps that
handle when recovery needs it. `WorkspaceOperation` validates file and version
requests independently of the storage provider. See the [storage contract](../dev-docs/review/box-architecture.md)
and [provider tests](tests/box/test_workspace_storage.py).

Transfer payloads are assembled through private, inode-bound staging files and are
published with no-overwrite links only after the final chunk succeeds. Durable owner
records include the published payload device/inode identity, so reads and deletion
fail closed if a canonical name is replaced. The transfer root assumes no untrusted
process can mutate its directories with the same Unix UID: such a mutator can rename
an owned inode to an unknowable name, which cannot be recovered safely. The SDK
reports that condition as local filesystem corruption, retains owner authority, and
never treats it as successful cleanup or as cross-tenant access.

A Runner can read granted inputs, register output bytes, inspect registered files
and request publication or a reply without opening a Box. The public proxy
exposes these actions on one invocation. Each operation has its own Host checks.

For simple file exchange, iterate `ctx.files.inputs()` and call
`await ctx.files.add(name, content, mime_type=...)` for each final result.
`Runner.invoke` owns this selection and closes the producer before delivery.
Only successful completion can attach results to the Pipeline message, reply
to an authorized event, or publish to a private caller. Each selection follows
one route. The SDK binds producer adapters to the same `RunOutputDelivery`
as `ctx.files.add`. These adapters identify the files to register.

- `agent_tools.run_files.remote_outputs` accepts provider-authenticated bytes and
  stable upstream IDs. Publication-only tasks require an explicit filename list.
- `agent_tools.run_files.local_outputs` pins the run directory, drains accepted
  reads and closes the directory before delivery. A file must be explicitly selected.
- `async_asset_gateway.register_assets` binds a workflow output source when supplied
  with `workflow_outputs=True` and the provider error prefix. Close the selection
  before checking the provider's completion signal, then revoke the registration.

`Runner.invoke` owns terminal handling even when a source binds after a text delta.
A retained source is closed on error or cancellation. Independent integrations
that manage their own event stream can still use the low-level `for_run` and
`finish` pair. Calling `finish` on an automatically bound source is rejected.
The SDK exposes `RunFile` metadata, with `BoxFile` retained as an import alias.
`output_read` or `run_outputs` permits reading a registered handle.
Reply and publication require `run_outputs` and their respective destination
grant. A sandbox grant alone cannot enable any of them.

A run binds one Box before native sandbox tools or transfers to and from its filesystem. The Host does not
choose a conversation scope or stage attachments before starting the Runner. Input
references retain the original attachment metadata; import yields paths specific to
the run. Output export requires an explicit list of normalized absolute sandbox file paths
and returns opaque handles scoped to the current run. File creation alone does
not deliver an attachment. Core validates the selected batch before accepting it,
then removes only the accepted files; unselected files remain. A cleanup warning
is carried on the returned BoxFile handles and does not mean export failed.
Upgrade Core, Box Runtime, Plugin Runtime, SDK and LocalAgent together.
`ctx.open_box()` uses one authorized Host action. Selected export reads
`selected_ids` directly and never falls back to a second export.
`message.completed.file_ids` attaches explicitly exported files to Pipeline output;
Agents send them explicitly with `ctx.reply_files()`, subject to event reply permission.
Runners can keep one `ctx.planned_box_files()` result for the run. The Host
issues input destinations and an outbox without opening a Box. On first use,
`await plan.open(ctx, reuse_key_factory)` coalesces acquisition, checks the
binding and opts into Host-side staging for literal paths. The Host resolves
refs from its own plan. A Box file operation ensures the scoped outbox exists
on first use in each generation. Dynamic paths and Hosts without a plan use
explicit imports. To reflect an explicit import in the input model, call
`ctx.input.apply_box_imports(await ctx.import_box_attachments())`.
The update matches input refs, leaves unmatched attachments and model content
alone, and is optional. The Runner still chooses when to import and how to
present files. Export tools share `ExportBoxArgs`. On export failure, inspect
`AgentAPIException.error` for the code, retryability and details. The SDK
preserves the versioned text diagnostic for text-only tools. An invalid
selection receipt never authorizes another export.
The Pipeline wrapper never scans a Box. Binding ends with the run. The reusable
Box remains subject to Runtime idle expiry. Processes and container-local state
end with the allocation. Keeping files does not resume an interrupted command.

`lbp box` enters `box/server.py::main()` and serves `BoxRuntime` through action RPC.

Box graph:

```text
LangBot BoxService
  ↔ BoxRuntimeConnector
  ↔ BoxServerHandler
  → BoxRuntime
  → Backend session(s)
  → Docker, nsjail, E2B, OpenSandbox, or explicit unsafe host process
```

Important modules:

- `box/server.py`: CLI entrypoint, aiohttp WebSocket routes, `BoxServerHandler` action registration.
- `box/runtime.py` coordinates execution, idle expiry, cleanup and the Runtime identity lock.
- `box/session_registry.py` defines the session record and owns the live, creating, closing and failed-start indexes. Its synchronous transitions run under the registry lock. The per-ID operation lock serializes creation and deletion. Provider I/O runs outside the registry lock.
- `box/session_acquisition.py` checks effective mounts, reuse, generation and placement, then acquires resources and publishes the resulting session. Acquisition uses the injected Runtime for provider and capacity operations. It imports session state directly from the registry.
- `box/execution.py` separates the immutable `EnvironmentSpec` used for reuse from each `ExecutionRequest`. EXEC keeps one command's environment out of backend startup. `BoxSpec` remains the wire format.
- `box/capacity.py` reserves slots, compute units and managed-process starts. `box/runtime_admission.py` verifies Workspace grants and normalizes managed requests.
- `box/turn_holds.py` tracks individual turns. `box/managed_e2b_lifecycle.py` coordinates pause and resume for both managed remote providers.
- `box/artifact_cache.py`: Workspace-scoped verified packages, atomic read-only publication, session pins and capacity/idle GC under the Runtime identity data root.
- `box/models.py`: generic `BoxSpec`/read-only mount contracts, execution results, managed-process specs.
- `box/client.py`: action-RPC client used by LangBot-side connector/service.
- `box/actions.py`: `LangBotToBoxAction` enum.
- `box/backend.py` defines the execution contract and managed lifecycle policies.
- `box/host_backend.py`: explicit non-sandboxed host-process backend for
  trusted local development.
- `box/nsjail_backend.py`: nsjail backend.
- `box/e2b_backend.py`: E2B backend.
- `box/opensandbox_backend.py` implements self-hosted and platform-managed OpenSandbox.
- `skill_store.py`: generic Skill package CRUD, revision, and read-only resource helpers; it does not start or connect to Box.
- `box/security.py`: path/security helper logic.

Default Box WebSocket endpoints on port `5410`:

- `/rpc/ws`: action RPC control channel.
- `/v1/sessions/{session_id}/managed-process/ws`: legacy default process stdio relay.
- `/v1/sessions/{session_id}/managed-process/{process_id}/ws`: named process stdio relay.

### Capacity, holds and mixed versions

`STATUS.capacity.remaining` is a snapshot of free running slots, bounded by the
Workspace and Runtime limits. A new allocation must also pass unit, queue and
provider checks. An existing compatible session can be reused at zero free slots.
A paused allocation releases a running slot while preserving ownership. Managed
OpenSandbox also keeps its global memory reservation until confirmed deletion.
Creation attempts, failed starts and unconfirmed cleanup continue to consume
capacity. When a pending recovery record and a retry refer to the same
allocation, they share one reservation until the provider confirms cleanup.
Cancelling the retry leaves the pending record in charge of that slot.
Read [the lifecycle tests](tests/box/test_session_lifecycle.py) for
examples of competing Workspaces.

INIT negotiates capabilities per connection. A peer supporting
`managed_turn_lease` can request a renewable hold of 1–300 seconds. Core requests
120 seconds and renews every 40 seconds. A renewal requires a live hold on the
same generation and cannot create or wake a session. Expiry releases that hold
only. Pause still waits for all turns, active commands, transfer leases and
managed processes to finish. A live renewable hold prevents ordinary idle
expiry. Admission and provider deadlines still apply. Legacy holds keep the
explicit release and normal idle or admission expiry rules.

Use `conditional_session_delete` for generation-bound deletion. With an older
Runtime, defer this cleanup to idle expiry. A separate GET and DELETE cannot
atomically check ownership. `managed_process_generation` extends generation checks
to managed-process operations and relay attachment.

With `managed_process_receipt`, use `require_process_absent` on start and
retain the `process_generation` returned by start or initial discovery. Send
both `expected_session_generation` and `expected_process_generation` on
subsequent probes and stops. Send the two generations in the corresponding
relay headers on attachment. An old receipt cannot target a same-name restart
inside a live session. A caller with a receipt must reject a downgrade.
Process startup holds a session lease through publication. A failed or
interrupted stop leaves a still-running process discoverable.

### Typed file operations

The public client exports `parse_file_request`, `FileRequest`,
`FILE_READ_MAX_BYTES` and `FILE_MUTATIONS`. Core and Runtime use the same set
of mutating operations for path, mount and receipt checks. The operation
determines this property locally. Callers cannot set it in a request.
The `typed_file_operations` capability selects one
`FILE_OPERATION` action. Its two fields are `session` (the bound session's
policy and generation) and `operation` (a discriminated union). Sending
`cmd`, `env`, `workdir` or recovery fields on this action is invalid.

| Operation | Request and result rules |
| --- | --- |
| `stat` | Report kind, size in bytes and modification time in nanoseconds. |
| `list` | Sort names and return up to 1,000 per page. Start at zero and use the returned `next_offset`. A scan over 100,000 entries fails explicitly. A page does not freeze a mutable directory. |
| `read` | Read text from a one-based line offset or base64 from a zero-based byte offset. Read at most 2,048 bytes per file page. |
| `write`, `edit` | Write or append text or base64 data, or replace a single unambiguous UTF-8 match. Published artifacts are read-only. |
| `glob`, `grep` | Apply bounded matching, traversal and result limits. |

The Runtime checks each artifact root against the mounted revisions before
dispatch. All providers share execution admission, session locking, quota,
cancellation and timeout retirement. Host runs an isolated SDK worker with the
Runtime interpreter. Docker launches the fixed worker with Python 3 inside
the container. Both pass file data over stdin. Command-only adapters require
Python 3 and reject encoded commands above 120 KiB before execution. New
providers can implement `execute_file_operation` directly. Both ends check
the result against the original request. An invalid mutation receipt has an
unknown outcome and cannot be replayed automatically.

### Run file batches

A Runtime advertising `typed_file_batches` accepts three additional requests on
`FILE_OPERATION`. These are internal to transfers and stay outside the native
file tools. Each request carries one validated IO scope and requires the bound
session generation. The client and server validate receipts independently.

| Operation | Request and effect |
| --- | --- |
| `snapshot` | Copy one ordered selection into a temporary directory derived from the IO scope and a fresh snapshot ID. Return indices, opaque filenames, sizes and SHA-256 digests. Core downloads the files through the existing authenticated transfer channel. |
| `discard_snapshot` | Remove only the temporary directory for this scope and ID after checking its recovery journal. Retain unexpected or replaced entries. |
| `delete_matching` | Compare the accepted digests and current file identities before removing sources. Also used to roll back an incomplete inbox upload. |

The [batch contract](src/langbot_plugin/box/file_batches.py) bounds a selection
to 20 files, 10 MiB each and 50 MiB in total. Core can request smaller limits.
The Runtime runs its own [guest worker](src/langbot_plugin/box/selected_files.py)
under the normal execution lock, admission, quota and timeout policies. Backends
still need Python 3 in the guest. The worker command has a 120 KiB limit.

[Box selection limits](src/langbot_plugin/entities/box.py) are shared by the
Runner tool schema and Runtime. [The public protocol](src/langbot_plugin/box/protocol.py)
continues to expose the same constants.
The POSIX worker hashes in 256 KiB chunks while writing a temporary snapshot
or checking a source before deletion. The selected-file response contains a
manifest. File bytes travel through the authenticated transfer channel.

For a peer without the new capability, the SDK client selects the same worker
over the existing generation-bound `EXEC` protocol before sending anything.
It never switches protocols or replays a mutation after dispatch. Core keeps
accepted handles on cleanup failure. See [Box file export](../dev-docs/BOX_OUTBOX_EXPORT.md).

### Skills and file transfer

The Skill store keeps an authoritative registry in an `(instance, workspace)`
namespace. Each successful publication validates a complete staging tree,
computes one `sha256-tree-v1` digest, atomically installs an immutable revision,
and only then advances the registry pointer. Updates require the current
`base_revision`; deletion removes the pointer while retaining revisions for
active or recoverable runs. Former mutable package directories are only a
one-time online-upgrade import source.

`publication_inventory` strictly enumerates current registrations and all retained
versions for offline Core import, including deleted registrations. All old writers
must be stopped; corrupt or unsafe sources abort rather than disappearing.
`export_skill_publication` and `restore_skill_publication` preserve an exact
publication across disposable stores without changing its tree revision.
Core's optional database repository uses these helpers for temporary CRUD and
verified legacy execution caches. In database/network mode, Agent resource listings
validate the authoritative immutable manifest without blob IO; content reads still
verify complete archive bytes in memory without restoring a tree. Core privately
retains successful reads' immutable ZIP bytes in a process-local 32 MiB/256-entry
LRU; this is a retained-cache budget, not an in-flight memory limit, and adds no
user configuration. Every read rechecks database scope, generation, version and
content-ref metadata, then archive SHA, full ZIP/CRC and per-file SHA. Listing,
activation and cached reads are not source-storage health checks: verified cached
bytes can survive source unavailability or corruption. Cold reads after restart or
eviction fetch and validate the source again; database failure, revoked access and
missing version/content-ref records still reject reads. Runtime validation and GC
are unchanged. Its database CAS owns the authoritative catalog.

The `PREPARE_ARTIFACT` action accepts a generic manifest/tree digest and a completed
namespace-owned archive transfer. Cache hits still require the trusted current
Workspace context and admission. `BoxSpec.artifact_mounts` references only digests;
Runtime resolves them into its own read-only mounts and protects them until session
cleanup finishes. It does not resolve a Core path or expose its cache host path.
In explicit network mode, Core sends authorized pinned references directly for
native execution. Runtime cache acquisition verifies them before any user command
starts. A typed missing/invalid-cache preflight error permits one preparation and
retry; backend, timeout, cancellation and session failures never permit replay.
Network INIT explicitly acknowledges this contract. Core still uses the Host-only
preparation seam for cache recovery. Draft publication requests `directory_archive=true` through the
existing download/file-chunk protocol. Runtime creates the bounded ZIP in memory,
with no sandbox snapshot, under the session lease and execution lock. Complete
replacement drafts check the current database revision and final CAS without
reading or restoring the old package; history and `created_at` are retained. The network
INIT response acknowledges directory archive support. See
[Runtime artifact cache](../dev-docs/BOX_ARTIFACT_CACHE.md) for limits and ownership.

Digest-addressed packages use the reserved `/opt/langbot-artifacts/<digest>`
namespace. The Runtime resolves the mount sources under its own data directory.
Docker pre-mounts a read-only cache and atomically populates verified revisions
before execution. E2B seals and
verifies packages before publishing stable digest projections. These packages can
be added after a Box is acquired, without replacing the session. nsjail applies
all mounts independently per execution. Fixed ordinary host mounts still reject
incompatible reuse; a conflict never implicitly destroys the existing session.
The unsafe host development backend maps each execution's paths without claiming
filesystem isolation. Cached artifacts are shared within a Box, just like its
Workspace; version pinning is not isolation between commands sharing that Box. Box
has no Skill model, CRUD API, or `SKILL.md` knowledge in its normal path; it only
validates and mounts artifacts. Copy-based backends prepare a digest-specific
staging tree, verify the complete manifest, and publish it before projecting the
mount path, so partial transfers and removed-file residue cannot be executed.
Core and the Box Runtime SDK are upgraded in lockstep; Box deliberately rejects
retired Skill-aware payload fields instead of carrying a mixed-version bridge.
Sandbox sessions and managed processes use an
`(instance, workspace, placement_generation)` namespace. Authenticated tenant
RPCs advance a monotonic generation fence, cancel in-flight older RPCs, and
retire older sessions. Managed-process relay handshakes carry Workspace and
generation in authenticated headers; an attached relay closes as soon as that
generation becomes stale.

Run-bound tool calls propagate scoped cancellation through Plugin Runtime to Box
EXEC. Cancellation cleanup uses the original request scope and remains bounded
when cancellation repeats or the invocation is revoked.
Cancelling an active execution retires its sandbox, as a command timeout does.
Cancelling a queued execution leaves the active sandbox alone. Only a confirmed
timeout retirement can authorize a conditional successor. A timeout never
authorizes replay of the original command.
Failed cleanup keeps the session fenced until a later acquire/delete retries it.
Docker foreign-UID workspace cleanup uses the stopped container's immutable image
in a restricted helper, retaining daemon user namespaces. Pending helpers must be
confirmed retired on every retry before the workspace root can be removed. This
path requires Docker 25+, image Python 3 and no declared image volumes; denied or
unmapped ownership retains the fence rather than weakening isolation.
An uncertain backend startup retains its workspace and consumes capacity. Even
with idle expiry disabled, Runtime retries probes with backoff. It releases the
slot only after confirming the attempt never started or stopped and cleaning the
private directory or durable start marker. A restart cannot prove consumers exited.
Transfer leases and active commands belong to a session incarnation. Late completion
cannot affect a replacement using the same session ID.
Run IO cleanup accepts only one scope component and removes its inbox, outbox and
temporary snapshots inside an existing session, without creating a replacement.

There is no supported `python -m langbot_plugin.box` entrypoint; use `lbp box`.

Box ownership is stable across restarts. `box/identity.py` resolves a configured
or persisted instance ID and holds its local ownership lock. Startup cleanup
only removes resources owned by that ID; RPC initialization cannot change it.
See [Box instance identity](docs/box-instance-identity.md) for configuration,
deployment persistence, and shared-daemon upgrade requirements.

## Platform compute metering

Only a `MeteredSandboxBackend` can advertise the usage protocol. It checks the
platform connection before startup and confirms that the allocation is running
at the requested size. The SDK retains version 1 event encoding for compatibility.
Workspace-funded E2B does not emit platform usage. Managed OpenSandbox uses
version 2 with a signed account binding and an explicit provider in each event.
It verifies the image, ownership marker, running state, whole vCPUs and memory
before bootstrap. Each size check first reads the current hard limits via
execd's file API when the read-only cgroup v1 or v2 mount matches execd's
own group. Missing or inconclusive limits fall back to provider metrics.
A confirmed size mismatch fails immediately. No limits are cached across
checks. Box checks the network policy again after resume.
A self-hosted OpenSandbox account cannot accept a Cloud grant.

`box/usage.py` creates a `SessionMeter` only for a versioned, ephemeral
platform session. It retains the original config revision across reuse. Each
checkpoint commits whole seconds through the last confirmed timestamp. Pause
and stop round up the remaining fraction once. Resume resets the time origin
after confirmation and keeps the same event sequence. A session lock protects
confirmation and the durable outbox commit. Failed writes leave the cursor in
place. Core forwards the existing event ID and resource fields to Space,
which applies the price, minimum charge and ledger deduplication.

For managed OpenSandbox, each receipt also carries the allocation's
`session_generation` and `cumulative_active_ms`. Box sums confirmed intervals
before rounding the running total up to milliseconds. Each successful outbox
commit advances both the window index and that total. Space charges the
difference against the highest cumulative amount settled for that generation.
The paused retention limit is `limits.opensandbox_pause_ttl_sec` (120 by
default), counted from the pause and independent of the Runtime-wide
`session_ttl_sec`, which bounds running idle time. An explicit, shorter
per-session `idle_ttl_sec` or capacity reclamation can end it sooner. Before
pausing, the backend extends the provider lease to cover the retention.

Managed OpenSandbox files can outlive compute. Core reserves `assistant` for its
assistant service (including network-off turns); Agent `global` files never
participate in assistant reset. Box derives volume ownership from instance,
workspace and logical session, independent of placement and network mode.
The SQLite lease journal under the locked runtime data directory records the
slot, last use and provider recovery receipt. Deletion waits for confirmation
that the writer is gone. Failed cleanup keeps its reservation. Storage is not
metered; compute still passes through unit admission and provider recovery.
Retention is best effort: when the workspace or node reservation is full, the
least recently used lease without a live writer is fenced and deleted to make
room; a failed deletion keeps its reservation for the reaper.

### Managed assistant checkpoints

With `assistant_workspace_checkpoints` enabled, the admission-controlled
OpenSandbox file pool can also advertise `managed_workspace_checkpoints`.
This requires turn release, a locked POSIX Runtime and access to guest-owned
files (UID 65534, or root with permission to restore UID/GID 65534).
The last quiescent assistant turn stops compute instead of retaining a paused
allocation. A live or uncertain recovery owner fences both capture and restore.
Other sessions keep their existing pause and file-retention policy.

Core uses the same checkpoint RPC and tenant ContentStore as local durable
workspaces. Each page rechecks admission and the platform account. The Runtime
resolves the reserved assistant directory from its own lease journal. It never
accepts a client path. A restored tree occupies a quota-counted slot, stages
outside the mounted subdirectory and is published only when complete.
One pool writer marker stays beside the private Runtime lease journal. A
tenant-specific writer ID derived from it survives eviction and restart.
`require_workspace_files` prevents a concurrent eviction from silently
starting an empty project.
An expired cache is restored from the latest successful checkpoint on demand.
Core records a pending generation before allowing edits and clears it with
the successful checkpoint publication. The assistant can retry a failed
capture while the files are present. If the cache expires first, it reports
`recovery_required` and blocks automatic opening. Only an explicit restore of
the last confirmed checkpoint or a project reset permits further work.
Each transfer pins its own slot during file IO. Shutdown drains admitted pages
before releasing Runtime ownership.

Both idle eviction and expiration fence their selected leases in the journal
before removing directories. Successful removals release their reservations
in a second transaction. Even if the operator later increases the TTL, a
partially removed directory stays fenced. If a reduced limit is already
exceeded, the pool rejects new allocations until reservations fall within the
limit. Active and unconfirmed owners keep their existing slots. Cancelling
the reaper waits for the current pool write to finish. Before releasing the
Runtime identity, shutdown drains pending pool cleanup and fences later writes
from the old Runtime. A session-only shutdown keeps the identity.

### Recovery and rollback

Keep one writer per persisted Box identity and data directory. Stop the old
Runtime before starting its replacement. Preserve the original instance ID,
recovery key source, Workspace owner names, volume receipts and both SQLite
journals across upgrades and rollbacks.

- `box/managed_recovery.py` records the original provider before a create and
  verifies ownership before removal, even after the default backend changes.
  The existing `e2b-recovery/<instance>/sessions.sqlite3` path and `sessions`
  rows remain readable by older workers. A missing provider means E2B.
  `reservations_v1` stores sealed unit counts bound to each exact receipt in
  the same transaction. Recovery can admit work against the remaining budget.
  Missing, unreadable or stale evidence keeps the available unit budget unknown
  until cleanup confirms removal. Check `recovery.unknown_reservations`.
- `usage/<instance>.sqlite3` keeps the original `pending` event and ACK format.
  For version 2, `confirmed_windows_v1` stages the last provider-confirmed interval.
  Committing whole seconds also moves any fraction to the next event ID in one
  transaction. Startup under the identity lock promotes valid staged events once.
  Invalid records remain for investigation. Check `checkpoint.recovered` and
  `checkpoint.corrupt`. Time after the last durable confirmation is unknown and
  cannot be inferred from the restart time.
- An older Runtime ignores the two auxiliary tables. It can deliver pending
  events but cannot finalize staged intervals. Preserve those tables until a
  compatible Runtime can reconcile them. Do not reset event IDs, recreate
  volumes or run both versions concurrently to force recovery.

[Recovery tests](tests/box/test_recovery_accounting.py) exercise old receipt
shapes, interrupted writes, mixed-version ACKs and a process killed between
confirmation and finalization.

### Provisioning a managed file pool (Linux Docker provider)

Use one 4096 MiB ext4 loop filesystem per slot on a single Box node. This
enforces ENOSPC without ext4 project quotas on the parent disk. The default
64 GiB pool reserves 16 slots and leaves about 97 GiB of the 161 GiB available
on the target host for the host and container layers. Each workspace may
reserve ten slots. Provision a dedicated pool for each Runtime; keep its
lease journal with it across restarts.

1. For each index from zero to `node_disk_quota_mb / 4096 - 1`, create a fresh
   Docker local volume `langbot-slot-<index>` and an empty 4096 MiB image
   (`fallocate -l 4G` on a new file). Format that image with `mkfs.ext4 -m 0`.
2. Mount the image with `loop,nodev,nosuid` on the empty local volume's
   `docker volume inspect --format '{{.Mountpoint}}'` directory. Bind-mount
   that filesystem into Box at `$LANGBOT_MANAGED_WORKSPACE_POOL/langbot-slot-<index>`.
   Persist the mounts and order them before Box startup. Only Box sees the
   pool; it needs neither Docker access nor mount privileges. Do not put the
   journal or any administrative files on a slot filesystem.
3. Box requests a PVC with `create_if_not_exists=false` and a fresh lease
   subdirectory as `sub_path`; Docker mounts only that directory at `/workspace`.
   Box verifies the mounted device/inode before user commands run. Expiry
   removes the lease directory; the empty backing filesystem stays in the pool.

## Backend Selection

`box/provider_registry.py` owns the provider profiles, explicit and default
selection, configuration, activation and discovery. Workspace credentials
create scoped provider instances outside the shared cache. A configuration
change invalidates in-flight discovery and readiness results. A provider
reports its supported limits and explains why a request is unavailable.
`SessionRegistry` owns transitions between active, pausing, paused and
unknown pause outcomes. After a provider confirms pause, cancellation cannot
interrupt the corresponding registry update.

The Runtime selects a `BaseSandboxBackend` and routes a trusted Workspace
through `for_workspace`. Existing backends use the same instance and return
no extra status fields by default. An explicit-only provider cannot join
automatic selection. Scoped probes bypass the shared status cache. On reuse
the Runtime compares the image resolved by the backend with the running image.
Each backend reports the resource limits it can enforce. Docker checks its CPU
setting and nsjail checks cgroup delegation. The same `session_spec` rules
apply at creation and reuse. E2B extends the provider lease where managed
commands need headroom while retaining the Runtime's original idle deadline.

`ManagedLifecycle` declares how a provider pauses, reserves units, uses an
optional file pool and handles uncertain outcomes. Workspace-funded E2B retains
an uncertain pause for reconciliation. Managed OpenSandbox retires an
unverified pause or resume and keeps capacity reserved until deletion succeeds.
The Runtime applies these policies while retaining control of all state
transitions. [Boundary tests](tests/box/test_runtime_backend_boundaries.py)
derive provider names from `BoxSpec` and check the coordinating modules.

`VolumeSandboxBackend` binds a provider to the storage handle it accepts.
The Runtime checks that binding before starting a writer or resetting storage,
keeps the owner lock and stops active writers before deletion. The backend
owns attach, recovery and deletion through its own service or volume driver.
Local bind mounts and managed E2B admission keep their existing lifecycles.

Box can execute through multiple sandbox backends:

- Docker/Podman through the local CLI backend path.
- nsjail for local Linux sandboxing.
- E2B for remote cloud sandboxes.
- OpenSandbox for explicitly selected remote sessions. Only Box Runtime
  reads its service key file and resolves the image. The optional SDK streams
  bounded command output. New sandboxes set `EXECD_API_GRACE_SHUTDOWN=0s`
  to remove execd's post-command delay. Box applies a static network policy
  before execution and still reads the entire foreground stream through EOF.
  Each workspace profile reuses SDK connection settings and its TLS context
  after rereading the key file. Each SDK resource owns its transport. Sandbox
  clients use a shorter initial backoff for retryable requests during startup
  and operation. Management clients keep the default retry policy. Readiness
  and egress validation still precede command execution.
  Within a Runtime, calls to the same service can run concurrently. For Docker
  deployments that stall peer streams during container removal, normal removal
  waits up to 500 ms for current data calls and incoming data calls wait up to
  one second for active removals. These are bounded scheduling hints. They
  never replay commands, gate warm pauses or delay an interrupted session's kill.
  Timeouts, cancellation and interrupted streams retire the sandbox.
  The provider lease bounds orphan lifetime after a crash.
  Transfers stage bytes outside the command user's workspace and use the same
  descriptor-relative helpers as local Box. Single-file transfers send only
  the functions needed for that direction. Verified artifacts are atomically
  published as root-owned read-only trees.
  With `workspace_storage.provider=opensandbox` and the process-level
  `LANGBOT_OPENSANDBOX_DOCKER_VOLUMES=1` opt-in, Box provisions one Docker
  volume per durable owner. OpenSandbox attaches this existing PVC to
  `/workspace` without permission to create or remove it. The private
  `.opensandbox` receipt records its random ownership label and placement.
  A missing, mismatched or attached volume blocks replacement and deletion.
  For an unconfirmed start, preserve the receipt and inspect the associated
  OpenSandbox creation and Docker consumers before any manual reconciliation.
  Reset verifies the owner again and removes only the detached volume.
  The alternative `LANGBOT_OPENSANDBOX_STORAGE=snapshot` keeps a versioned
  receipt on Box and uses the lifecycle API exclusively. A unique attempt ID
  prevents replay after an ambiguous create. Checkpoints are matched to the
  source and attempt before the previous snapshot is discarded. A paused
  container retains its source image until it is gone. Changes in CPU or memory
  require a fresh restore. The Runtime never resumes interrupted execution.
  The Runtime journals a snapshot attempt before submission, persists the
  verified Ready checkpoint, then records release and successful cleanup
  together. A cleanup failure leaves the new checkpoint and old references
  available for reconciliation. A paused writer that expires during renewal
  can recover from its verified snapshot. Uncertain renewal failures propagate.
  Unknown ownership or an uncheckpointed missing sandbox blocks recovery.
  The optional workspace routing file is read at startup. A host-controlled
  probe uses the trusted Workspace ID and bypasses the shared detection cache.
  Runner payloads cannot supply endpoints, keys or arbitrary images.
- Host processes for explicitly opted-in, trusted local development without
  sandbox isolation.

LangBot sends Box config during initialization. Backend selection is controlled by LangBot's `box.backend` config (`local`, `docker`, `nsjail`, `e2b`, `opensandbox`, `host`) and the Box runtime's backend availability probes. `host` is never auto-selected and does not participate in the `local` fallback.

A false “no backend” often means Docker exists but the user cannot access the Docker socket. nsjail inside containers requires host cgroup namespace for cgroup v2 limits if hard memory/pid/cpu enforcement is expected.

## Coordinated Core and SDK Development

When changing shared contracts:

1. Change `sdk/` and the Core bridge in the same branch.
2. Run `uv sync --dev` from the repository root to install Core and its editable local SDK.
3. Run Core and its Runtimes with `uv run main.py`, `uv run lbp rt` or `uv run lbp box`.
4. Exercise the exact path changed: plugin stdio, plugin WebSocket, `lbp run`, Plugin Runtime, or Box Runtime.

The instance-scoped Runtime handshake and complete `InstallationBinding`
require coordinated Core and Runtime capabilities. A separately deployed
Runtime must install the matching checkout or a compatible published SDK;
Core's local source does not upgrade another process's environment. Independent
plugin environments retain their declared SDK support. The standalone Core
PyPI package remains subject to the release gate in `RELEASING.md`.

The SDK `AGENTS.md` keeps the short command checklist; this file keeps the structural map.

## Design Biases

- Keep plugin-author SDK APIs stable and explicit.
- Treat action enums and Pydantic models as cross-process API contracts.
- Keep runtime process management separate from LangBot product logic.
- Keep Box limited to generic sandbox/session/mount semantics; Skill policy and
  package orchestration belong to LangBot Core.
- Prefer tests around protocol shape and black-box CLI behavior when changing runtime boundaries.
