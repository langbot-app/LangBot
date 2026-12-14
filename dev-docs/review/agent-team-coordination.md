# Agent Team coordination and boundaries

## Workspace tasks

A dedicated plugin worker serializes changes to one installation board. The revision is checked on writes. A project can be empty and a card can remain unassigned. The card may target an existing Agent, a team or an enabled message workflow. The service checks the workflow UUID and update time before dispatch and again when matching its receipt. A linked child inherits the project. The parent and child have independent statuses.

The Page lists resources using granted Workspace operations. A member with resource management permission can view the board. Page requests do not provide a trusted author identity. Do not present this installation-wide view as a personal data boundary. The iframe receives no conversation digests, notification addresses or pending dispatch payloads. The WebUI accepts a short list of resource types and IDs from its active frame during a user gesture. Navigation neither runs a task nor edits settings.

## How assignments progress

The [Multica squad guide](https://github.com/multica-ai/multica/blob/1f2345461c319549e8cd9b8671c808f15b557a91/apps/docs/content/docs/squads.mdx) informed the distinction between leader decisions and member handoffs. LangBot retains dependency-aware parallel work and a final review by the leader. The worker snapshots the approved roster, roles, rules and collaboration mode when coordination begins. The team page only changes the mode for new assignments. A queued assignment keeps the mode selected at submission. The worker validates the roster at dispatch and again at dequeue. Removing a saved Agent leaves team and card history intact. A plan uses up to four initial steps, numbered roster slots and backward-only dependencies. Two independent members can run at once. One member cannot run concurrent steps within a card.

- **Leader assigns.** The leader reviews the result of a wave before the next wave. It can continue the plan, reassign a pending step, append a step, request revision, or ask a human for help. A revision reopens affected downstream dependencies. A successful final review completes the task automatically.
- **Member handoff.** A structured result can hand the deliverable to another roster slot. Text mentions never authorize execution. Self-delegation, invalid destinations, missing or incomplete results, and excessive back-and-forth go back to the leader. A pair can make at most three direct handoffs and a plan can grow to eight steps. The leader reviews the final result.
- **Budgets.** Installation concurrency covers submissions awaiting acknowledgement and running receipts. Full capacity queues new work in installation storage before submission. The worker first reads existing receipts, then considers queued cards in arrival order before advancing active plans. A stopped queue entry cannot dispatch. Each saved submission, including uncertain ones, counts against the per-card dispatch limit. Checkpoints do not consume the separate automatic revision allowance. These limits do not cap tokens or charges.

A submission persists the reference before the outbound call. An uncertain receipt requires reconciliation with a matching Core schedule. Never blindly replay it. Stop prevents future assignments and lets accepted work drain. The runtime needs a single active worker per installation. This design does not guarantee exactly-once external effects after a storage outage.

The separate Core concurrency setting is shared across entry points for one Workspace and Agent on a single Core process. Admission is FIFO at Runner entry. A queued run stays owned by its Core while waiting. Its time counts toward existing deadlines. It is projected as queued to the UI. Multiple Core processes do not share this queue.

## Identity and origin

Core accepts context only from enabled providers that declare and hold the agent.context grant. Each provider sees the resolved Agent and only its own callable tool names. The returned system context lasts one turn and is read through the Runner prompt API. A Runner that never reads the Host prompt will not consume it. For an Agent in several teams, ordinary conversations get compact membership information without unrelated team rules. Scheduled team assignments instead carry the relevant frozen task instructions, role and dependency results. A follow-up includes the original team rules. The member preview cannot predict the final run-specific tool grants.

Native LangBot schedules handle recurring requests. For an isolated Agent schedule created by an authenticated member, Core stamps the creator independently of the action payload. The Agent can use explicitly selected tools under the Runner's grants. Only teams containing the selected Agent are discoverable in that turn. A digest of the task, occurrence and Agent scopes retries and isolates later occurrences. The caller dispatches and returns, freeing its Runner slot. The team collects the deliverables asynchronously on the board.

Internal plugin schedules are one-shot assignments. The Host verifies the installation grant and intersects requested callbacks with Agent configuration and the installation's own tool catalog. Team callbacks remain limited to commenting on the current worker's own active step. Assignments separately request the six built-in sandbox tools. A Runner receives only the intersection with the saved Agent selection, tool catalog and installation grants. The scheduling plugin has no direct Box access. Coordination decisions happen inside the bounded board state machine. The LocalAgent Runner treats the internal task body as data and does not ask the model to start a user conversation. Unmarked, API-key or unrelated schedules do not receive the member-schedule grant.

## Temporary sandbox sharing

The board uses the top-level card UUID for every coordinated step and retry. A standalone subtask has its own UUID. A member can explicitly select project sharing on a new top-level board card before dispatch. Only opted-in cards use a hash of the project label, and their project is fixed once work starts. Chat-created tasks cannot select a project scope. Schedule receipts must match the original scope. Files in the live sandbox are separate from the board's stored results.

The Host enforces the [scheduled sandbox contract](../architecture/scheduled-conversations.md#isolated-sandbox-scope) for direct assignments and Agent nodes of isolated workflows. The required capability is `schedule.sandbox`. Confirm it after upgrading the coordinated SDK and plugin. Revoke it to prevent the next scoped invocation.

## Conversation and status changes

The intake Agent discovers teams by name, responsibilities and roles and sends an exact team ID. The plugin never scans task text for routing keywords. Discovery does not expose private rules. Sender, bot and conversation limit access to tool-originated tasks. Creation and dispatch are separate operations. A user can supplement unstarted work without dispatching it.

Successful standalone Agent, team and workflow runs set the task to `done`. Existing delivered cards use the same state. The internal review of team steps remains part of the plan. The board accepts `todo`, `in_progress` and `done` through a revision-checked status update. Pending follow-ups, submissions, queued tasks and active executions lock the status. A manual change never starts work, sends a notification, fabricates a receipt or restores the dispatch budget. To restart a completed task, reopen it and dispatch separately. Each new plan retains the previous plan and its receipts for inspection.

Board-only output is withheld from the originating chat. Notifications are opt-in status-only replies to a live bot conversation. Consume the return route before an outbound call and never replay an uncertain send automatically.

## Execution visibility and verification

Receipt references resolve the exact scheduled Agent and event. A missing Agent run link can be matched across up to three recent pages of the same Agent using the exact schedule event ID. The projection contains event types, times, sequence numbers, stage codes, progress, tool names, opaque pairing, failure states and reported usage. The Page shows the reported stages without estimating overall completion or displaying percentages. It excludes raw tool inputs and outputs. No model usage is inferred from elapsed time. The active-time timeline combines overlapping intervals. Workflow receipts retain node summaries and the pinned execution ID.

Run plugin unit tests in both the released SDK environment and the in-tree SDK environment. Run the [installed test](../../tests/manual/agent_team_board.py) with LANGBOT_PERMISSION_E2E=1 on an isolated Linux host. The test uses SQLite, a real Plugin Runtime, an offline Runner and local WebSocket queues. It covers independent tasks, native member scheduling, tool scope, duplicate calls, status routing, manual status changes, intermediate decisions, feedback, workflow execution, roster repair after Agent deletion and switching handoff modes. Provider quality, charges, third-party platform delivery and distributed admission require separate validation.
