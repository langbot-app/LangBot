# Application API foundation

The application package provides a callable business boundary inside Core. A
consumer supplies a trusted identity and operation arguments, then receives a
validated result or a stable application error. HTTP, MCP, the management
assistant and `lbctl` share this boundary through protocol adapters.

## Workspace assistant

The assistant reaches Workspace operations through three tools; what it builds
workflows with and how it reads the web is described in
`dev-docs/architecture/workflow-system.md`. `workspace_search` and `workspace_describe`
discover the caller's granted operations. `workspace_call` invokes them through
ApplicationAPI after the user approves any write. `present_setup_plan` collects
choices. The assistant validates the saved batch again at approval time.

Two account-only operations support this flow. `monitoring.operation_logs`
requires `audit.view` and returns filtered audit summaries with bounded changes
and integrity verdicts. `pipeline.configure_local_agent` requires
`resource.manage` and sets the pipeline's LocalAgent model, prompt, knowledge
bases and plugin binding. Both use assistant exposure.

## HTTP operation transport

`OperationsRouterGroup` exposes `/api/v1/operations` with `USER_TOKEN_OR_API_KEY`
authentication. Only the catalog GET uses `operation_catalog()`. An individual
GET uses `lookup_operation()` and builds schemas for the selected operation.
Both apply principal and permission filters and omit `exposure: none`.
POSTs look up the requested ID without generating catalog schemas. They can
invoke known IDs, including streaming operations omitted from discovery.
`execute()` and `stream()` enforce their existing principal, permission, input,
placement and audit rules. No operation handlers are duplicated in the transport.

POST input is a JSON object; empty bodies mean `{}`. Top-level `workspace` and
`workspace_uuid` selectors are ignored; only the authenticated `RequestContext`
selects the Workspace. Multipart/binary inputs retain dedicated HTTP routes.
Application errors preserve status, code, message and details. Streams serialize
each validated result as an SSE data frame, terminate with `done` on success or
`error` with `{code,msg}` on failure, and close the application iterator on disconnect.
Wrong execution modes fail with HTTP 400 before streaming starts.

Local Chroma and SeekDB embeddings use the validated model's Workspace for
admission. Both requesters propagate `BlockingWorkCapacityError` so the application
error mapper can return HTTP 429 (`blocking_work_capacity_exceeded`). Cancelling
the caller records one embedding error and propagates cancellation immediately.
The worker skips cancelled queued calls and finishes any inference already
running. Capacity is released when the worker drains each item.

The `operation.binary_base64` capability advertises recursive binary output
encoding: HTTP results and SSE events encode `bytes` and `bytearray` as standard
RFC 4648 base64 with padding, not URL-safe base64. Transport descriptions mark
binary output fields with `contentEncoding: base64`. Application handlers and
internal Python consumers retain their original binary values.

API keys can confirm plugin grants under the same `resource.manage` and per-grant
permission ceiling. Every requested grant is revalidated on API-key confirmation,
including retained grants; compatibility confirmation still requires the entire
legacy declaration. This does not allow API keys to grant processor operations.
Application audit records retain the confirming `api_key_uuid`.

See the public Service API overview in `docs/en/tags/readme.mdx` for requests,
response formats, SSE handling and capability negotiation.

## Where to put operation policy

When adding an operation, start with its registration. The dispatcher owns the
order of execution, tenant scope, authorization and audit completion. Use the
operation ID for lookup and trace identity. Keep decisions that depend on a
particular operation out of the dispatch loop.

* Use registration metadata for a policy shared by several operations.
  Workspace operations default to framework audit. Set `success_audit='handler'`
  only when the handler owns the decision to record a successful change. For
  example, saving unchanged governance settings produces no change event.
  Denials, failures and cancellations still go through the framework.
* Use a dedicated input contract or result adapter for a different payload
  shape. For example, the Pipeline write adapter reports ignored configuration
  keys. A service exposing `include_secret` must declare its required permission.
* Keep the authority for a call in trusted Host code. `authorization_order`
  determines which denial is reported when multiple checks would fail.
  Persistent run recovery requires explicit opt-in and the same Workspace
  and installation checks. These choices stay out of the wire schemas.
* Wire dependencies between layers at startup. The Box executor takes a
  delivery interface, and Core supplies the platform implementation. A
  dynamic import or a lookup through `ap` still creates a dependency.

The lint job checks literal dynamic imports and direct operation-name branches
in the shared dispatchers. It cannot infer every runtime dependency. Review
changes to registration and test both the intended behavior and a control
operation that keeps the default. For audit changes, also check persisted
records over HTTP with the `p0_permissions` suite.

## Workspace operations

The `workspace.sandbox.update`, `.check` and `.test` operations accept an optional `e2b_source` through HTTP and MCP. Use `platform` without a draft for the managed sandbox, or `workspace` with a draft or saved BYO credentials. Selecting the platform keeps saved workspace credentials. Both platform checks are read-only. Only a workspace connection test can create a temporary sandbox. The settings response exposes pricing and availability in `platform_sandbox` without returning platform endpoints or keys.

Workspace sandbox reset is `workspace.sandbox.reset`, available to members, API keys and support administrators with `workspace.update` through `DELETE /api/v1/workspaces/current/sandbox`. It atomically removes this Workspace's backend, credential source, private E2B configuration and limit overrides. Repeated reset is supported. In-flight tasks retain their snapshots. The operation has `exposure='none'`, so MCP, Workspace assistant and plugin tools do not acquire it. The SDK proxy catalog is unchanged. `lbctl` requires `workspace.view` for its independent readback.

The CLI capability response also advertises the existing `plugin.permissions.get` operation. Permission approval continues to use the existing account-only confirmation path. `lbctl` reads requested/effective permissions and directs the user to the WebUI extensions page in the selected Workspace.

`ap.application_api.operation_catalog()` returns the explicit operation allowlist,
with version, permission, principal constraints, side effects, execution mode,
and JSON schemas for inputs and results. The catalog covers the existing
Workspace management capabilities:

| Area | Capabilities |
| --- | --- |
| Pipelines and agents | CRUD, metadata, extension configuration, migration preview/execute, diagnostic runs, run history and events |
| Workflows | CRUD, copy, options, test runs, run history, version history and restore, Workspace data tables and rows (`workflow.*`) |
| Scheduled tasks | CRUD, preview, pause/resume/archive, trigger, runs and cancellation, chat reminders (`schedule.*`) |
| Models and providers | LLM/embedding/rerank CRUD and tests, defaults, discovery, provider credential authorization |
| Bots and platforms | CRUD, routes and dry runs, messages, administrators, adapter metadata and credential setup sessions |
| Knowledge | Bases, ingestion tasks, files, retrieval, engine schemas and parser discovery |
| Extensions | Plugin marketplace search, installation/configuration/assets/logs, MCP servers/resources, skills and files, tools |
| Workspace | Current workspace, language, membership, invitations, API keys and webhooks |
| Operations | Monitoring and exports, governance and audit, task status, Box visibility, setup wizard and storage statistics |
| Conversations | Management-assistant conversations/runs and Pipeline chat history, reset, connections and broadcast |

Service-backed operations reuse existing business signatures to build strict
Pydantic inputs. Only methods explicitly listed in `service_operations.py` are
exposed; adding a public service method does not publish an operation. Domain
configuration objects remain dictionaries because their schemas are owned by
providers, plugins or the existing resource services. Those services retain
validation, quotas, secret placeholder restoration and runtime side effects.

```python
# context is established by a trusted authenticator, never from request JSON.
result = await ap.application_api.execute(
    'pipeline.get', context, {'pipeline_uuid': pipeline_uuid}
)

async for frame in ap.application_api.stream(
    'agent.debug.stream', context,
    {'agent_uuid': agent_uuid, 'payload': {'text': 'hello'}},
):
    consume(frame)
```

The Workspace comes only from `RequestContext`. Each invocation checks the
operation permission and the current execution binding/generation, then carries
that tenant and its message language through the business call. Additional
identity constraints remain where required by the business service: membership,
interactive provider authorization, assistant conversations and Pipeline
migration require an account. API-key grants are not replaced by the creator's
role. Authentication, key revocation/expiry and current account membership must
be resolved by the trusted caller before constructing the context.

Secret reads require the corresponding secret-management permission. Mutating
operations preserve the domain's existing authorization and resource ownership
checks. Audit recording uses the existing Workspace configuration and bounded
writer, with operation identity and outcome; raw arguments are not copied into
the generic trace. Queued tasks retain their Workspace/generation and revalidate
runtime admission before accessing plugins.

`ApplicationAPIException.error` carries `code`, `message`, `status_code` and
optional structured `details`. Protocol adapters map that object to their own
response shape. Invalid inputs and outputs fail explicitly. Cancellation is not
converted into success, and writes are never automatically retried. Pipeline
run timeouts retain the existing `unknown` outcome: a timeout does not establish
that execution failed or was rolled back.

Revision `0071_operation_log_unknown` accepts this outcome in the audit table.
Run the Cloud release migration before starting the updated runtime. SQLite
upgrades rebuild the log table, so allow space for the copy. Downgrade to
`0070` requires that no `unknown` rows remain. Changing a stored outcome
would invalidate its audit hash. A migration cannot recover earlier dropped
events.

Streaming scopes live in isolated producer tasks with bounded queues. Closing
an Agent debug stream cancels its execution. Management-assistant streaming
retains its existing detached-run behavior; use the explicit stop operation to
cancel an assistant run. Consumers should close partially consumed iterators
with `contextlib.aclosing`.

## Execution-context operations

`ExecutionAPI` publishes the existing Core business actions available to an
installed plugin or a running processor. Its catalog describes each action's
input/output schema, streaming mode and required plugin/run scope. It includes
model and RAG access, tools, event replies and platform actions, state/history,
run control and interactions, and Box/file operations.

```python
from langbot.pkg.api.application.execution import ExecutionAPI, ExecutionAPIContext

api = ExecutionAPI(ap)
catalog = api.catalog()
context = ExecutionAPIContext(binding=trusted_installation_binding, run_id=run_id)
result = await api.invoke(operation_id, context, arguments)
```

The caller must supply the trusted installation binding established by Core.
The foundation invokes the existing secured action dispatcher, preserving
installation revision/grant checks, active placement and frozen run resources.
A run-bound context also verifies that the run belongs to that installation's
Workspace and plugin. Arguments cannot override the run ID or fall back to the
legacy plugin path by omitting it. Plugin-only operations remain explicit and
cannot be called with a run-bound context. Stream isolation also prevents one
consumer's context from escaping into another consumer's task.

An `ExecutionOperation` can opt into `shared_admission=True` when its placement
and grant checks can share a short tenant transaction. The transaction closes
before the handler runs. Run-bound calls and calls with an audit correlation
keep separate checks. If the caller already owns a tenant transaction, admission
uses the existing session without nesting a unit of work. A permission denial
that the caller handles must not force a rollback of unrelated writes. This
internal setting stays out of the public catalog.

### LangRAG storage

Core decides the storage path when a knowledge base is initialized, including
the second save of a draft. Only LangRAG without an embedding model uses
`full_text`. The existing `vector_upsert` action accepts explicit null vectors
for that path and requires text and the processing file ID for each chunk.
Search and list expose only completed files in the current Workspace and base.
The SDK sends an empty query vector for a text query. The existing
`knowledge.vector` grant still applies. New LangRAG bases with an embedding
model use `hybrid` where full-text storage is available. Legacy and external
engines keep their existing indexing paths.

#### Incremental Markdown publication

Core can send a transient `previous_chunks` array in staged ingestion metadata
for a flat document of up to 16,384 chunks. Each entry contains the SHA-256
of the exact UTF-8 indexing input and its character count. An empty digest
means that the backing vector is missing. A cooperating LangRAG sends only
new chunks under the draft generation and reports `reused_chunks` ranges as
`[old_position, new_position, count]`. The total includes retained chunks.
The prior protocol still works when either peer lacks the extension.

The Host stores one model configuration fingerprint in the first chunk's
private metadata. Chroma and pgvector support exact identity lookup and
retirement. Core verifies vector existence and ownership and rechecks model
configuration at publication. Missing provenance, other adapters and unsupported
strategies fall back to rebuilding. A revision can retain old chunk IDs and
physical vector generations. The file generation still fences mutations.
File filters resolve all live generations. For LangRAG's filtered neighbor
lookup the Host supplies the current publication ID and logical position,
even if the backing vector
predates that publication. This keeps existing plugin releases compatible.
A concurrent publication changes the prefix and prevents stale matches.
Search hits and ordinary listings retain their real chunk IDs.

Inside the version compare-and-swap transaction, validate coverage, move
retained positions, remove superseded rows and promote the draft. After
commit delete only the retired vector IDs. Failure and cancellation discard
only the attempted generation.

Upgrade every Core sharing a database before rolling out the new LangRAG
plugin. Keep a coordinated database and vector backup. Rolling the plugin
back alone is supported. An older Core cannot resolve multiple physical
generations for one file. Before downgrading Core, quiesce edits and restore
a matching pre-upgrade backup or rebuild the affected files under the current
Core with a non-incremental plugin. Verify one physical generation per file.
Switching vector search off and on does not consolidate chunk IDs. A normal
save appends a revision and can prune history under the retention policy.

### Editing LangRAG documents

The Workspace assistant and MCP use the catalog operations for listing files, reading the current or a past revision, creating documents and replacing one unique passage. The assistant asks for approval on writes. Account and API key clients can use the operation endpoint directly, including full saves and version restores. `knowledge.document.edit` requires the exact old text and the expected version. Both the read and the final publication check the version.

A chat Agent gets the Host tool `knowledge_document` only on an incoming platform message. Its owner selects `config.editable_knowledge_base_uuids` from the active Runner's `knowledge-bases`. The Host intersects that list with resolved resources and checks the Runner's tool permissions and installation's `knowledge.read` grant. The tool uses the existing Runner tool protocol. The run snapshot and current Agent config must both authorize the target. A tool call builds a processor context scoped to one of `knowledge.file.list`, `knowledge.document.get`, `knowledge.document.create` and `knowledge.document.edit`. The tool cannot publish a full replacement, restore a version, delete a file or change index settings. Existing independently granted Workspace operations retain their own scopes.

### Rerank results

For plugins, Runners and workflows, `invoke_rerank` accepts only integer indices into the batch sent to the provider
(the first 64 documents at most). Each index keeps its highest score. Ties follow provider order at that score.
Core applies `top_k` to these distinct candidates and leaves any backfill to the caller.

### Workflow runs

A running workflow is the third trusted caller, next to an installation and a run: `WorkflowExecutionContext`, built by
Core from the stored definition. `ExecutionAPI.workflow_catalog()` lists its operations. Shared ids run the same code as
plugin actions (`capabilities.py`); scope `workflow` operations are absent from `catalog()`, so the SDK contract is
unchanged. Storage owner `workspace` is the plugins' workspace storage; `workflow` is private to one definition. State
operations read and write workflow memory. `call_application_operation` is limited to the operations in the saved graph.

## Scope and adoption

This foundation covers the Workspace and execution business capabilities listed
in its explicit catalogs. Plugin publishing to Space and Git synchronization
remain in their existing HTTP routes. Instance administration, account login/bootstrap, public ingress,
OAuth callbacks, transport assets and internal Runtime handshake/chunk/ping
messages remain with their owning boundaries. Composite HTTP response layouts
(such as a combined monitoring page) are consumer projections of these
operations. This does not add new platform APIs or new instance-level powers.

Existing routes do not call the new application dispatcher. No SDK protocol or `lbctl` command is
changed by this foundation.

Consumer adoption should verify the same operation through each selected
transport, including denied access, missing resources, invalid inputs,
cancellation and secret handling. The existing Core smoke exercises current
consumers; it does not by itself prove a new consumer integration.

## Agent-initiated plugin installation

`plugin.marketplace.search`, `plugin.install.marketplace` and `task.get` are exposed to plugins and processors
(`exposure='all'`). Installing is `dangerous`, so processor tool pickers show the sensitive-tool warning and it is
never part of a default tool set. `plugin.*` and `plugin.install.*` remain invalid wildcards because GitHub and local
installs stay assistant-only or unexposed.

For `PLUGIN` and `PROCESSOR` principals, `install_marketplace` additionally rejects `auto_confirm_permissions`, refuses
targets that already have an installation in the Workspace (upgrades and reinstalls stay with members), and honours
`plugin.enable_marketplace`. A new installation is persisted disabled until a member confirms its permissions.
`task.get` returns the stable public projection, including `pending_permission_confirmation`, to every principal except
accounts, support administrators and Core.

## Workspace language for plugins and Agents

`workspace.language.get` is exposed to plugins and processors (`exposure='all'`, risk `read`, permission
`workspace.view`). It returns the Workspace `message_language` (the value Core uses for backend messages and default
replies, default `en_US`) plus `supported_languages`, so plugins and Agent tools can localize their own output. It reads
the Workspace from the trusted context and accepts no arguments. `workspace.language.update` stays member/API-key only,
so `workspace.language.*` and `workspace.*` remain invalid wildcards. LocalAgent declares the operation; the SDK exposes it
as `workspace.workspace.language.get()`. HTTP (`GET /api/v1/workspaces/current/language`) and the MCP
`get_workspace_message_language` tool are unchanged.
