# Browser activity delivery

`adapters/websocket/` and `adapters/web_page_bot/` retain the saved `websocket`
and `web_page_bot` IDs and reuse the frozen browser transport. Discovery selects
these manifests, while the existing Core legacy-to-EBA bridge remains responsible
for inbound event conversion. The registered WebSocket adapter owns inbound dispatch. It copies
stream and reply routing per turn and keeps the session history and listener
capacity shared. Every Dashboard File or Voice using an upload_document key
requires an available listener and a successful consumption transaction before
recording history or dispatching the event. Check the reserved listener before
consumption and again after storage I/O, before committing. Rejection or
rollback leaves the key available for retry. Persistent files exchange their
aliases for read leases.

The root transaction determines acceptance. Allocate the history number and
append without yielding, so a concurrent message or reset cannot reuse a
pending number. Reset clears published history. A pending upload accepted
after reset joins the new history. A failed history update or broadcast is
logged and does not suppress delivery of an accepted document. This is an
in-process handoff. Once COMMIT begins, shutdown or cancellation can interrupt
delivery. Do not restore consumed keys or automatically resend the message.

Trusted upload references stay on Host objects. Legacy inline media are read once
per key for each message, and an image preview keeps its original key.

The registered route is exercised by
`tests/integration/storage/test_dashboard_registered_websocket.py`.
The attachment and session isolation tests in `tests/unit_tests/platform/`
also cover repeated keys and per-turn embed routing.

An authenticated, tab-scoped Pipeline Debug Chat includes `tool_failed: true`
on its assistant reply if a Runner tool invocation reports an error, even when
the model goes on to answer. The bit is present in the streamed reply and its
history entry, not a new message or a failed-run signal. It contains no tool
output or error details. Embedded widgets and unscoped sessions are unchanged.

The Host-only optional `reply_progress` hook emits:

```json
{"type":"activity","session_type":"person","data":{"content":"Searching docs","timestamp":"...","is_final":false}}
```

Frames are scoped by trusted placement, pipeline, chat type and exact browser
session. Full connection queues skip progress instead of evicting replies.
No message ID, history entry, stream index or completion signal is allocated.
The Page Bot delegates to its workspace-bound WebSocket adapter.
Debug Chat and the embedded widget render text in a separate live status area;
answers, reset, disconnect and session changes clear it, with a 30-second expiry.
Older clients ignore the new event. No Workspace/Execution API operation is added.

Validation (2026-12-03): Linux unit/transport isolation and discovery tests,
existing browser attachment/session regressions, client unit tests and Chromium
UI tests with simulated WebSocket frames. These are not real platform or
standalone Plugin Runtime acceptance. Local user services remain stopped.

Candidate base: `010c5b732` (`feat/workflow`); Core and SDK source from that
checkout, Linux Python 3.12 and Chromium in isolated Docker containers.
The broad platform/API run covered 1,622 cases: 1,615 passed initially, six
failed and one existing case was skipped. Discovery metadata assertions and
a Slack HTTP test's external-DNS dependency were corrected; all 94 cases in
the affected suites then passed. Frontend: 273 unit tests, production build,
and three Chromium tests passed. `tests.manual.workflow_smoke` passed against
a temporary Core database (signed HTTP and OneBot/workflow protocol paths).
The browser tests use simulated frames, not a live LLM or external platform.

Commands:

```sh
uv run --no-sync pytest tests/unit_tests/platform tests/unit_tests/test_pipeline_activity.py tests/unit_tests/workflow/test_activity.py tests/unit_tests/api/service/test_cli_diagnostics.py tests/unit_tests/api/test_websocket_chat_uow.py tests/integration/api/test_application_resources.py -q
uv run --no-sync pytest tests/unit_tests/platform/test_omni_mainline_parity.py tests/unit_tests/platform/test_slack_media.py -q
uv run --no-sync python -m tests.manual.workflow_smoke
uv run --no-sync python scripts/check_module_graph.py
# web/:
pnpm test:unit
pnpm build
pnpm exec playwright test tests/e2e/activity-progress.spec.ts tests/e2e/debug-socket-ownership.spec.ts
```

### Outbound dialog addresses

Explicit sends use the same per-dialog history and response frames as normal
replies. A qualified person/group launcher carries a pipeline and a dialog:
an embed client UUID4 or the server-issued Debug Chat ID. A debug destination
must identify a live dialog or one retained in this adapter's history; the
public connect/history/reset endpoints still accept only client UUID4 IDs.
Socket-backed legacy launcher IDs must resolve in the current placement. A
bare pipeline addresses the sessionless chat of the requested kind, not all
sessions. Invalid launchers fail before allocating history or broadcasting.
The diagnostic CLI may still use a fresh UUID4 dialog without opening a socket.
