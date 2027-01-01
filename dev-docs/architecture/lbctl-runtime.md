# External Coding Agent runtimes

A Workspace can select `runtime:<node>/<harness>` for an Agent or a Chat pipeline. The orchestrator owns the run ledger, resource snapshot, delivery, cancellation and timeout. The invoker sends this source to a connected lbctl process. Plugin Runners still use the Plugin Runtime. Core continues to use the shared Python entities internally. The execution machine needs lbctl and an approved local program.

## Native All-in-One

The native lbctl supervisor owns an optional in-process edge client under the existing instance lock. Local discovery reports program availability even when no program is approved. Approval pins the resolved executable and canonical launch digest in a private per-instance file. Discovery alone never grants launch permission. It reconciles approvals and the local API credential every two seconds, cancels and joins the old client on change, and stops it when Core exits. No credentials or grants are stored in the Core catalog. A failed or empty local runtime leaves Core and Plugin Runtime running.

The client registers as `local` at the instance's loopback port. It uses the existing single-Workspace local API key check and the same gateway, execution policy and run credentials as a standalone lbctl runtime. Separate machines can pair or use explicit policy. Custom and signed profiles use explicit policy. Existing Runner bindings are never changed automatically.

## Managed execution machines

Pairing is a machine handshake. It is available to workspace accounts with `runtime.operate`. It is excluded from model, workflow, plugin and MCP operation catalogs. Core issues a single-use five-minute invitation at `POST /api/v1/runtimes/pair`. A compare-and-update at `/pair/exchange` replaces its hash with the hash of a device credential. Only the runtime socket accepts this credential. The owner approves programs and paths locally. Metadata includes IDs and approval states, never paths or credentials.

The workspace-scoped `execution_runtimes` record stores the routing identity, display name, owner, sharing choice and last advertised inventory. The live gateway determines presence. A renamed machine retains its ID. New pairings get fresh IDs and cannot inherit saved bindings. Manual and native nodes retain their original workspace-scoped contract. Owner membership, program choice, active socket and device authorization are checked independently of the grants for an individual run.

The EBA event binding still resolves an existing Agent or Chat pipeline. Personal selection is restricted to the owner, and an event may execute only the saved binding. A selection always names one runtime and one program. Disconnecting terminates outstanding grants. Reconnect restores availability for future work. A socket acknowledgement never promises durable dispatch, cross-run file retention, automatic retries or recovery of a previous run's output. Those guarantees belong to Core's asynchronous dispatch and Artifact lifecycle.

### Browser setup

The WebUI generates an installation command containing only the instance address and local options. `lbctl setup` sends a machine label to `POST /api/v1/runtimes/device/start`. The operator connects a machine once. The browser cannot supply program IDs, executable paths or install instructions.

The browser receives a one-time link in a URL fragment. The CLI retains a separate polling secret. The visible code lets the operator compare both screens and grants no access by itself. A signed-in Workspace account with `runtime.operate` inspects and confirms the request through `device/inspect` and `device/confirm`. The machine is personal unless the operator chooses to share it. Confirmation claims the link before allocating an invitation. Only `device/poll` can redeem that invitation, once, through the same membership and revocation checks as manual pairing. The browser never sees the runtime credential.

An authenticated duplicate registration for the same key probes the existing connection only when it advertised `runtime_probe`. A matching `runtime.pong` within two seconds preserves it. The gateway admits up to eight simultaneous runs per peer. Only streamed output may reuse a successful authorization check for up to two seconds. Dispatch, privileged callbacks and completion still check live permissions. Explicit local revocation detaches the peer immediately.

Pending requests are bounded, expire in five minutes and live on the Core process that owns the gateway. Route the setup endpoints to that process. A restart during approval requires a new setup attempt. Once paired, the existing durable machine identity and ordinary outbound Runtime connection take over. No inbound callback port is required on the execution machine.

A setup profile discovers supported programs locally, including tools installed after connection. The CLI owns the built-in launch specs, adapter package versions and executable resolution. It prepares missing adapters in the user's private profile with npm lifecycle scripts disabled. Explicit local revocations take precedence over rediscovery. The existing Runtime registration supplies the inventory to Core. Manual pairing and explicit policies retain their approval rules. Use `--foreground` to skip login-service registration.

### Per-Agent model choices

A client advertising `runtime_options: true` in its v1 hello can answer `POST /api/v1/runtimes/{runtime_id}/options`. A signed-in operator chooses an approved built-in program and optional provider and model IDs. Core checks machine visibility, correlates requests on that exact connection and rechecks access before replying. Each machine can serve two queries concurrently. lbctl reads the ACP catalog in a separate workspace without sending a prompt or run credentials. Neither endpoints nor provider secrets are part of the catalog.

The catalog may include `current_model` and `current_effort` independently. They describe the program’s current selection for a new session on that machine, after applying any requested provider and model. They do not describe a previous run. For Kimi, an explicit `__kimi_env_model__` selection can resolve to the actual model name without changing the saved selector. Missing or invalid values remain unknown, even if the adapter lists just one choice. A failed probe can still return local provider IDs without any current values. Reading a catalog never changes a saved binding.

Agent and Chat settings store `provider`, `model` and `effort` under `runner_config[runner_id]["runtime-options"]`. Empty selections keep the original session identity and omit the optional field on `run.start`. Explicit choices participate in session identity, require an upgraded client and are validated on the execution machine. Codex uses a process-local provider override. OpenCode selects a fully qualified model ID. The adapter must accept an explicit model and effort before the first prompt. Unsupported choices fail without retrying a different provider.

### Asynchronous file handoff

[Host event handoff](event-handoff.md) owns request IDs, input holds, claims and receipts. A saved Agent selects one execution machine. Admission and activation both check the original caller's machine access. At dispatch the gateway also requires the selected program on a live, authorized connection. Reconnecting a machine cannot replay an interrupted call.

The same `RunInputs` instance serves the SDK and the binary runtime transport. It validates requested byte ranges before fetching media and shares the complete snapshot for a platform reference. Explicit task inputs keep their original whole-read quota. Core checks the current run's grant for each slice, including cached bytes. Only bytes returned count toward the quota.

A private assignment can have a publication destination without a chat target. The child can register and explicitly commit selected files to that destination. Only the original authorized caller can recover the corresponding published IDs from the receipt. A subsequent run needs a fresh input grant. Local paths, temporary output handles and result page references do not transfer. The run commands do not grant an Agent the installation-only `agent.delegation.*` operations.

## Control channel

Use a single WebSocket on the existing Core origin at `/api/v1/runtimes/ws`. The daemon authenticates with its device credential or a Workspace bearer API key that has `runtime.operate`. An optional `X-Workspace-Id` must match. Cookies do not register a machine. The first message lists the node and supported harness IDs.

```json
{"type":"runtime.hello","version":1,"runtime_id":"desk","harnesses":["opencode"],"capabilities":["input_on_demand"]}
```

Core replies with `runtime.ready` and version 1. Only the intersection of the deployment catalog and the connected peer appears in the Runner selector. The lookup includes instance, Workspace and placement generation. It is independent of the installation list and retains no offline fallback. A second peer cannot replace a live registration. The daemon sends `runtime.ping` and Core responds with `runtime.pong`. Use a gateway that supports WebSocket upgrades and routes both control and run requests to the active Workspace instance.

A `run.start` frame carries the ID, short-lived bearer, expiry, harness spec, authorized resource descriptions, opaque session ID, selected MCP servers, prompt and attachment descriptors. No file bytes travel in the control frames. The peer streams `run.event` messages and sends one terminal result. Core constructs assistant messages and progress from the accepted fields. Arbitrary actions, replacement execution contexts and peer-supplied file handles are excluded. The gateway bounds frames, buffered results and run lifetime. A disconnected peer loses access to all its outstanding runs. There is no transparent replay.

### Turn projection

`runtime_invocation._turn_text` renders the Host-validated `ContextAccess.scheduled_task` and `turn_references` through the SDK turn renderer. Normal chat supplies text or text content parts. Scheduled and isolated delegated tasks may have no user text. In those cases the verified task carries the instruction, author and timing. A missing or inconsistent scheduler projection fails before dispatch. The configured session prompt and event metadata are separate from the rendered turn. Do not append the dynamic references again or reconstruct the instruction from raw event data.

### Input modes

| Runner setting | Transport and local behavior |
| --- | --- |
| `on-demand-inputs` omitted or false | Core omits `input_mode`. The daemon preloads the granted files into a temporary inbox before launching the child. The CLI also accepts an explicit `preload`. |
| `on-demand-inputs: true` | Core requires `input_on_demand` on the live peer and sends `input_mode: "on-demand"`. Missing support rejects dispatch. The daemon lists each reference, name, size, MIME type and generated relative destination. The child uses `lbctl run input read REF --dest DEST` only for selected attachments. |

The CLI rejects unknown input modes. It creates new files exclusively under `LBCTL_RUN_DIR` and removes the run inbox on completion, failure or cancellation. An agent can retain copies elsewhere within its local OS permissions. An inbox path is never a grant to read a file in another run. The steering channel carries text and a delivery ID. Additional attachments need Host-issued input handles.

The daemon accepts eight outstanding runs per connection, including waiters. Turns in the same session run in arrival order. Queueing preserves the deadline and cancellation. Different sessions can execute concurrently.

The gateway forwards `run.cancel`. For steering, Core claims a persisted queue item, supplies a delivery ID, and expects `run.steer.ack` after the additional ACP turn. An unfinished delivery remains subject to Host recovery. The CLI keeps ACP session checkpoints on the execution machine. After a successful final prompt it closes stdin, drains trailing frames without replaying them, and gives the client up to two seconds to persist state before reclaiming the process tree. Cancellation still interrupts shutdown. Session identity includes the originating Core, Workspace, processor, Runner, conversation and actor. Local execution is subject to the operating-system permissions of the daemon user. Use a dedicated account for untrusted conversations.

## Trust and deployment

The catalog includes launch descriptions for Codex, Claude Code, OpenCode, Gemini, Kimi and Antigravity. To supply an additional static declaration, set `LANGBOT_HARNESS_DIR` to an administrator-managed directory and install one JSON file per ID. For example, `example.json` can contain the following declaration.

```json
{"id":"example","protocol":"acp-v1","command":"example-acp","args":[]}
```

A deployment may add a `signature` with `key_id` and Base64 `value`. Ed25519 verification uses an execution-machine public key and compact UTF-8 JSON of the four fields in the order above. Only the execution machine maps a command to an executable. An unsigned spec needs explicit local approval of that exact digest. A bad signature cannot downgrade to the local digest path. Neither Core nor the conversation controls the local root, system environment or executable path. Publisher keys and production signatures are distributed separately from the source tree.

## Release and migration

Run the release tool from the Core checkout. It signs only the reviewed built-in templates. It ignores `LANGBOT_HARNESS_DIR` while building, and verifies every file against the expected catalog and a separately supplied public key before publishing the local directory. The destination must be new. Inject a dedicated Ed25519 PKCS#8 PEM through stdin in the signing job. Keep that job separate from Core and the execution machine.

```sh
python -m scripts.build.sign_runtime_harnesses build ./harness-release --key-id release-1 --public-key publisher.b64 < /run/secrets/harness-signing.pem
python -m scripts.build.sign_runtime_harnesses verify ./harness-release --key-id release-1 --public-key publisher.b64
```

The public key file contains the Base64 encoding of the 32 raw public bytes. Verify the release before mounting the directory read-only as `LANGBOT_HARNESS_DIR`. Distribute the key through a trusted channel. Configure the execution machine's `public_keys` with the same key ID and value. For key rotation, provision the new public key first and remove the previous one after rollout. A signed review with `lbctl runtime trust ID --spec ID.json --policy policy.json --yes` removes an earlier unsigned pin for this ID.

| Harness ID | Executable and arguments | Adapter |
| --- | --- | --- |
| codex | `codex-acp` | `@agentclientprotocol/codex-acp` |
| claude-code | `claude-agent-acp` | `@agentclientprotocol/claude-agent-acp` |
| opencode | `opencode acp` | OpenCode |
| gemini | `gemini --acp` | Gemini CLI |
| kimi | `kimi acp` | Kimi CLI |
| antigravity | `agy acp` | Antigravity |

**Deprecated connection path.** CodexAgent, ClaudeCodeAgent and ACPAgentRunner remain installable. Their SDK-to-harness transports (local process, SSH and daemon) receive no new features. Preserve the original plugin IDs, configuration, session state, packaging and regression coverage. This deprecation does not apply to LocalAgent, the SDK as a whole or other plugin Runners.

The saved ID determines the transport. A `plugin:` binding continues to use the Plugin Runtime even when an equivalent program appears on a paired machine. A `runtime:` binding stays pinned to its machine. Disconnecting either side never redirects a turn. Test a separate Agent and verify permissions, file exchange and follow-up prompts before changing an existing binding. Threads and credentials are not transferred. Removal requires a separate decision.

### Rolling back Core

Record the original schema revision and back up the database and plugin packages before upgrading. Rolling back the AgenticRAG configuration restores business data only. Stop all writers and restore the matching schema before starting an older Core.

Revision `0083_merge_runtime_models` joins two previously deployed branches. To roll back to exactly one parent, name the branch to remove. Targeting either parent ID directly leaves two heads that an older Core cannot read.

| Required schema | Alembic downgrade target |
| --- | --- |
| `0082_drop_model_abilities` | `0082_runtime_pairing@0081_editor_revisions` |
| `0082_runtime_pairing` | `0082_drop_model_abilities@0081_editor_revisions` |
| `0081_editor_revisions` or earlier | The recorded revision |

Before removing runtime pairing, revoke all paired credentials. Revoked devices disappear from inventory, and their ownership records reserve the IDs until downgrade. Active, pending and missing credentials block this downgrade. Reverting model flag removal restores the column with empty lists. To recover previous flags or an incomplete pairing, restore a coordinated backup and account for subsequent writes. Verify the single expected revision before restarting. Never stamp an older revision onto a newer schema.

## Run operations

The daemon supplies the child with the run credential and a short usage guide. The child uses `lbctl run` and POST requests under `/api/v1/runtimes/runs/{run_id}/{operation}`. The HTTP controller verifies the live connection and token, then repeats the authorization check after reading the bounded request. ExecutionAPI uses the same live Host session for all operations.

The operator can check the local command set offline using `lbctl schema --command run -o json`. Clients without `run.tool.describe`, `run.workspace.describe` or `run.result.read` need upgrading to use those operations. Old protocol v1 runtimes that omit `capabilities` still work with the default preload mode. Upgrade both sides for the extended contract and reconnect the runtime. Command availability and the peer capability handshake are independent of the current run's grants.

| Operations | Authority and effect |
| --- | --- |
| `resources.list`, `knowledge.list`, `skill.list` | Project the frozen run resources without provider settings. Both `run.start.resources` and `resources.list` include the boolean `output_reply` and advertise `output_commit: true` only when publication is authorized. The CLI tailors its temporary guide to these destinations. |
| `input.read` | Only the run's registered references. Read by offset with an optional length. The client lets Core choose the default size for each source, up to 4 MiB per stream chunk or a whole bound file of up to 10 MiB. It treats references as opaque and verifies `X-File-Size` and the byte count. |
| `output.upload` | Requires an output destination. Register a temporary file. The CLI returns its handle in `data.file.id`. Reuse an upload ID only with identical name, MIME type and bytes. |
| `reply.files` | Requires `output_reply`. Chat queues accepted handles for the completed message. An Agent needs the event reply grant. If message policy suppresses the reply, Core returns 403 and leaves the handle unsubmitted. An unconfirmed delivery must be reconciled before retrying. |
| `output.commit` | Only when `resources.list` advertises `output_commit`. Accepts 1–100 distinct registered file IDs. The same `commit_run_files` operation as the SDK checks the run, current lease and frozen publication policy. The sender cannot set a recipient. A receipt lists only live files published to the requesting principal. Uploads and chat replies alone are excluded. |
| `history.list` | Read only the original Workspace, bot, conversation and thread. |
| `knowledge.search`, `knowledge.read`, `knowledge.edit` | Require retrieval access to the requested knowledge base. Editing additionally uses the document tool and its live version and write permission checks. |
| `tool.describe`, `workspace.describe` | Accept only `name` or `operation_id` respectively. Tool detail requires a detail grant and a valid frozen source. Workspace detail resolves the selected operation in the current processor context. The response exposes `parameters` or `input_schema` without executing the operation. |
| `tool.call`, `workspace.call` | Resolve the original tool source or invoke the selected operation through a processor context. Platform tools retain their event targeting. The optional `knowledge` tool is read-only. Its `knowledge-tool-enabled` setting defaults to false and cannot grant access to additional bases or document edits. |
| `result.read` | Page the original JSON response of an oversized tool or Workspace call within the issuing live run. Requires its private `result_ref` and an active output grant. |
| `interaction.request` | Request a decision from the triggering actor. A missing or expired response does not approve the operation. |
| `skill.read` | Pin the revision in the run ledger and verify the immutable manifest before creating a per-run local projection. |

An MCP launch command can only come from local policy. Explicit remote HTTP/SSE configuration is visible to the selected machine. Do not place management credentials in the prompt or MCP descriptors. Running a tool can still invoke a server-side plugin if the Workspace granted it.

### Large operation results

Core executes a tool or Workspace call once. Responses up to 16 KiB of compact UTF-8 JSON stay inline. For larger responses, `runtime_results.fit` returns a bounded preview and reason. A saved response includes `result_ref`, `offset: 0` and `read_with: "result.read"`. Private results use the run output registry and quotas, remain outside the set of deliverable files and cannot be committed. Existing Artifact reads request a smaller range instead of duplicating the file. Missing authorization, storage failure or an exhausted quota can leave a preview without a reference. Never repeat the original action just to obtain the missing bytes.

Pass `result_ref` to `lbctl run result read --json '{"result_ref":"REF","offset":0,"limit":8192}'`. The offset starts at zero and the limit defaults to 8192 characters, with a permitted range of 1–16384. Concatenate `data.text` in order, advance by the supplied `data.next_offset` until null, then parse the complete JSON. Core charges the serialized page against the run's content-read budget and revalidates ownership and the lease even on cache hits.

A direct file reply may fail after the platform has received the bytes. Core
returns HTTP 502 with `file_delivery_unconfirmed` in that case. The paired CLI
preserves it as `error.server_code` with `error.type=result_unknown` and exit 7.
Check the original conversation before any further action. A pipeline `queued`
receipt confirms selection only.

## Verification

Build the paired CLI on Linux. Set `LANGBOT_TEST_LBCTL` to its absolute path. Run the following tests from the Core checkout.

```sh
uv run --no-sync pytest tests/unit_tests/agent/test_harness_release.py tests/unit_tests/agent/test_runtime_operations.py tests/integration/api/test_runtime_gateway.py
uv run --no-sync pytest tests/e2e/test_lbctl_runtime.py
```

For the HTTP Bot test, also set `LANGBOT_PLUGIN_WHEELHOUSE` to a directory of prefetched Runner dependency wheels as in the external Runner protocol workflow. Run `uv run --no-sync pytest tests/e2e/test_lbctl_knowledge.py tests/e2e/test_runtime_file_delivery.py`. This installs LangRAG as the knowledge engine and checks read-only access, stale versions, persisted edits and retrieval after reindexing.

The cross-repository runtime test starts a loopback Core with the Plugin Runtime and Box disabled, a real lbctl process and a deterministic ACP peer. Test signatures come from an ephemeral key. The test covers the local transport contract. Validate each installed vendor adapter and the deployment gateway separately before migrating an existing Runner.

The paired variant inspects the CLI's offline schema. A baseline client with none of the three additional commands exercises the original preload and resume checks. A partially updated command set fails the test. With all three available, the paired run also checks selective download, tool and Workspace schemas, denial of an ungranted operation, recovery of a multibyte Skill through result pages and rejection of the old reference on the next turn. Report the client revision alongside the result to distinguish these scopes.
