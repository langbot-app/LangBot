# Explicit Box file export

A Runner calls `ctx.export_box_files(paths)` with a non-empty list of normalized
absolute paths inside its bound sandbox. The run's outbox is the recommended place
for deliverables. Writing a file alone does not deliver it; LocalAgent exposes an
`export_box_files` model tool and performs no final directory scan.

Core validates every selected file before registering any new handles. Missing,
unreadable, non-regular or symlinked paths, exceeded quotas and malformed runtime
responses fail the whole batch and retain its files. The selected-file reader runs
inside the existing Box with its original configuration and Workspace/generation
fencing. It opens directories and files without following symlinks and uses
nonblocking opens to avoid hanging on FIFOs.

The existing limits remain: 20 files and 50 MiB per call, 10 MiB per file, and
100 files / 50 MiB cumulatively per run. Raw SDK stdout is capped at 1 MiB per
stream including base64/JSON overhead, so transport may reject a batch below its
nominal file quotas. Only explicit SDK clipping notices are classified as
truncation; ordinary invalid JSON is not guessed to be a size failure. Quota
errors include the threshold, known actual value or lower bound, sandbox paths,
retention state and suggested action.

Successful acceptance returns opaque run-scoped handles and removes only selected
files whose content still matches the accepted bytes. Unselected files remain.
Cleanup failure is a warning on accepted handles; it must not cause duplicate
registration or delivery. Re-reading unchanged retained files reuses their IDs;
changed content or distinct source paths produces distinct handles. Already
submitted IDs are never returned for another delivery.

`message.completed.file_ids` attaches accepted files to automatic Pipeline output.
Explicit Agent replies use `ctx.reply_files()`. Platform-send failure after Core
acceptance terminates LocalAgent rather than regenerating or resending possibly
already-delivered files. Model export retries use ordinary paired tool-call
messages within the original tool/context/deadline budgets. There is no separate
two-attempt completion recovery loop. Streaming text already sent cannot be
retracted. Retention lasts only within the existing Box/run lifetime; expiry and
startup cleanup remain in effect.

## Runner contract

LocalAgent and the external Runner tools derive their `paths` schema from the
SDK's `ExportBoxArgs`. The schema advertises 1–20 paths. Core still checks
limits, normalized paths, duplicates, authorization and the current binding.
LocalAgent disallows extra tool arguments. The external adapter retains its
existing extra-field behavior. Neither tool chooses the other's reuse key.

Both SDK export calls normalize structured and bounded legacy Host diagnostics
at the Box proxy. Tool adapters can read `AgentAPIException.error` directly.
An explicit `box.export.invalid_response` is terminal even if optional
diagnostics were lost. A warning after acceptance is still a successful export.
Do not infer accepted files by name or replay the call.

## Coordinated dependency

Use the matching Core, SDK and LocalAgent together. Publish a matching SDK
before distributing these plugins. A previous SDK package with the same
version string may lack `RunnerContext.open_box` and `AgentInput.apply_box_imports`.

The internal directory-collection helpers retain their strict bounded reads and
host-permission fallback; they do not define the explicit Runner export API.

## Regression checks

```bash
uv run --no-sync pytest tests/unit_tests/box -q
uv run --no-sync pytest tests/integration/box/test_outbox_export.py -v -s
LANGBOT_LEGACY_PLUGIN_ROOT=/path/to/pinned/plugins uv run --no-sync pytest --required-suite local_agent -q
```

The Docker integration records uid/gid/mode, checks exact bytes from root-owned
0600 output using a non-root Core on Linux, verifies Box reuse and rejects
cross-run handle reuse. The required LocalAgent suite uses the integrity-checked
plugin source in `tests/fixtures/legacy_plugin_identity_sources.json`; Core,
Runtime, SQLite and Docker are real while the model and faults are scripted.
Cases cover selection, repair, streaming, tool-budget exhaustion, cleanup retry,
invalid response, timeout, real-ledger cancellation and no implicit export.

The opt-in `test_live_explicit_export.py` additionally needs dedicated
`BOX_LIVE_API_KEY` and `BOX_LIVE_MODEL` configuration. Its absence is a skip,
not evidence of a live-model acceptance run.

## ACP relay and reply identity

The ACP relay creates its WebSocket listener in an empty Context and captures `copy_context()` when each job registers its tool surface. MCP requests enter that job context only after socket ownership and job lookup succeed, and are dispatched concurrently so a slow tool call does not block pings or other jobs on the same daemon socket. Existing tool revocation and SDK invocation checks remain intact; no Core audit bypass is required. MCP descriptors sent to ACP always use `[{name, value}]` arrays for HTTP `headers` and stdio `env`, including when empty.

The daemon returns static discovery and Box delivery guidance in MCP `initialize.instructions`. Available tools are resolved for the current job on `tools/list`, and each call is authorized in the owning run's context.

The runner or host daemon checks the ACP agent's `agentInfo` from its `initialize` response before omitting the user-message fallback. Stable OpenCode v1.17.10 and later receive the original user message when bridge support for server instructions is confirmed. With `append-run-scope-prompt` enabled, the first prompt of a LangBot run carries brief discovery and Box guidance when the bridge omits server instructions or support is unconfirmed. Remote SSH stdio bridges keep this fallback because they load the SDK on the remote host. The host daemon script and the ACPAgentRunner plugin must both be updated for the daemon to apply this check.

Pipeline delivery prefers the original inbound event's Source ID over the rewritten working chain, falls back to the working Source when needed, and normalizes the missing-source sentinel to `None`. This keeps exported file replies bound to the platform callback cached by the adapter.
