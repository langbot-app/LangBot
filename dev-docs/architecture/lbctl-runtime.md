# External Coding Agent runtimes

A Workspace can select `runtime:<node>/<harness>` for an Agent or a Chat pipeline. The orchestrator owns the run ledger, resource snapshot, delivery, cancellation and timeout. The invoker sends this source to a connected lbctl process. Plugin Runners still use the Plugin Runtime. Core continues to use the shared Python entities internally. The execution machine needs lbctl and an approved local program.

## Native All-in-One

The native lbctl supervisor owns an optional in-process edge client under the existing instance lock. It starts idle. Local discovery only looks up built-in ACP programs in the interactive owner's PATH. Approval pins the resolved executable and canonical launch digest in a private per-instance file. The service never discovers new executables from its own PATH. It reconciles approvals and the local API credential every two seconds, cancels and joins the old client on change, and stops it when Core exits. No credentials or grants are stored in the Core catalog. A failed or empty local runtime leaves Core and Plugin Runtime running.

The client registers as `local` at the instance's loopback port. It uses the existing single-Workspace local API key check and the same gateway, execution policy and run credentials as a standalone lbctl runtime. Separate machines, custom and signed profiles still use explicit policies. Existing Runner bindings are never changed automatically.

## Control channel

Use a single WebSocket on the existing Core origin at `/api/v1/runtimes/ws`. The daemon authenticates with a Workspace bearer API key that has `runtime.operate`. An optional `X-Workspace-Id` must match. Cookies do not register a machine. The first message lists the node and supported harness IDs.

```json
{"type":"runtime.hello","version":1,"runtime_id":"desk","harnesses":["opencode"]}
```

Core replies with `runtime.ready` and version 1. Only the intersection of the deployment catalog and the connected peer appears in the Runner selector. The lookup includes instance, Workspace and placement generation. It is independent of the installation list and retains no offline fallback. A second peer cannot replace a live registration. The daemon sends `runtime.ping` and Core responds with `runtime.pong`. Use a gateway that supports WebSocket upgrades and routes both control and run requests to the active Workspace instance.

A `run.start` frame carries the ID, short-lived bearer, expiry, harness spec, authorized resource descriptions, opaque session ID, selected MCP servers, prompt and attachment descriptors. No file bytes travel in the control frames. The peer streams `run.event` messages and sends one terminal result. Core constructs assistant messages and progress from the accepted fields. Arbitrary actions, replacement execution contexts and peer-supplied file handles are excluded. The gateway bounds frames, buffered results and run lifetime. A disconnected peer loses access to all its outstanding runs. There is no transparent replay.

The daemon accepts eight outstanding runs per connection, including waiters. Turns in the same session run in arrival order. Queueing preserves the deadline and cancellation. Different sessions can execute concurrently.

The gateway forwards `run.cancel`. For steering, Core claims a persisted queue item, supplies a delivery ID, and expects `run.steer.ack` after the additional ACP turn. An unfinished delivery remains subject to Host recovery. The CLI keeps ACP session checkpoints on the execution machine. After a successful final prompt it closes stdin, drains trailing frames without replaying them, and gives the client up to two seconds to persist state before reclaiming the process tree. Cancellation still interrupts shutdown. Session identity includes the originating Core, Workspace, processor, Runner, conversation and actor. Local execution is subject to the operating-system permissions of the daemon user. Use a dedicated account for untrusted conversations.

## Trust and deployment

The catalog includes Codex, Claude Code, OpenCode, Gemini and Kimi launch descriptions. To supply an additional static declaration, set `LANGBOT_HARNESS_DIR` to an administrator-managed directory and install one JSON file per ID. For example, `example.json` can contain the following declaration.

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

The Python Codex, Claude Code and ACP Runners and their private SDK transport have been removed. Core does not alias old plugin IDs to runtime IDs. See the [migration table](../../docs/en/deploy/lbctl.mdx#migrate-from-the-retired-python-runners) for executable names and target IDs. Before upgrading, back up the old configuration and test a parallel Agent on an approved node. Review grants, MCP servers and working-directory assumptions. Check file replies, versioned knowledge access and follow-up prompts before changing message bindings. Old bindings, vendor session IDs and SSH settings do not migrate automatically. Restore the matching plugin and SDK versions together if rolling back.

## Run operations

The daemon supplies the child with the run credential and a short usage guide. The child uses `lbctl run` and POST requests under `/api/v1/runtimes/runs/{run_id}/{operation}`. The HTTP controller verifies the live connection and token, then repeats the authorization check after reading the bounded request. ExecutionAPI uses the same live Host session for all operations.

| Operations | Authority and effect |
| --- | --- |
| `resources.list`, `knowledge.list`, `skill.list` | Project the frozen run resources without provider settings. |
| `input.read` | Only the run's registered references. Read by offset and length. The HTTP binary response reports the total size in `X-File-Size`. |
| `output.upload`, `reply.files` | Reuse the existing output registry, upload IDs, quota and explicit delivery checks. Chat queues accepted handles for the completed message. An Agent needs the event reply grant. |
| `history.list` | Read only the original Workspace, bot, conversation and thread. |
| `knowledge.search`, `knowledge.read`, `knowledge.edit` | Require a granted knowledge base. Editing also uses the existing document tool and its live version and permission checks. |
| `tool.call`, `workspace.call` | Resolve the original tool source or invoke the selected operation through a processor context. Platform tools retain their event targeting. |
| `interaction.request` | Request a decision from the triggering actor. A missing or expired response does not approve the operation. |
| `skill.read` | Pin the revision in the run ledger and verify the immutable manifest before creating a per-run local projection. |

An MCP launch command can only come from local policy. Explicit remote HTTP/SSE configuration is visible to the selected machine. Do not place management credentials in the prompt or MCP descriptors. Running a tool can still invoke a server-side plugin if the Workspace granted it.

## Verification

Build the paired CLI on Linux. Set `LANGBOT_TEST_LBCTL` to its absolute path. Run the following tests from the Core checkout.

```sh
uv run --no-sync pytest tests/unit_tests/agent/test_harness_release.py tests/unit_tests/agent/test_runtime_operations.py tests/integration/api/test_runtime_gateway.py
uv run --no-sync pytest tests/e2e/test_lbctl_runtime.py
```

For the HTTP Bot test, also set `LANGBOT_PLUGIN_WHEELHOUSE` to a directory of prefetched Runner dependency wheels as in the external Runner protocol workflow. Run `uv run --no-sync pytest tests/e2e/test_lbctl_knowledge.py tests/e2e/test_runtime_file_delivery.py`. This installs LangRAG as the knowledge engine and checks read-only access, stale versions, persisted edits and retrieval after reindexing.

The cross-repository runtime test starts a loopback Core with the Plugin Runtime and Box disabled, a real lbctl process and a deterministic ACP peer. Test signatures come from an ephemeral key. The test covers the local transport contract. Validate each installed vendor adapter and the deployment gateway separately before migrating an existing Runner.
