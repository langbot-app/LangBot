# Agent Team

Use existing LangBot Agents, workflows and teams from one task board. **My work** collects deliveries and problems that need your attention. Members with resource management access share the board for this installation, including tasks created in chat.

[简体中文](readme/README_zh_Hans.md) · [繁體中文](readme/README_zh_Hant.md) · [日本語](readme/README_ja_JP.md) · [Español](readme/README_es_ES.md) · [Русский](readme/README_ru_RU.md) · [ไทย](readme/README_th_TH.md) · [Tiếng Việt](readme/README_vi_VN.md)

## First task

1. Use matching Core, WebUI and SDK builds and one dedicated plugin worker per installation. Review the grants for installation storage, Agent context, run history, workflow discovery, schedules and bot messages. Configure a model and a Runner that handles `schedule.triggered`, such as LocalAgent.
2. Open **Agent Team** and create a task. Enter the goal and expected output. Projects and tasks span teams. You can organize work before choosing an assignee.
3. Select a standalone **Agent**, a **workflow** or a **team**. An Agent can work alone. A workflow needs an enabled message start and a text reply. Review and select it again after edits. For a team, choose a leader and at least one other Agent, describe responsibilities and set the collaboration rules.
4. Confirm dispatch separately. The task continues after the page closes. Successful runs finish automatically. Stopping further assignments leaves submitted runs intact.

Open a task and use the status menu under its title to choose **To do**, **In progress** or **Done**. Each change saves immediately. Parent and child tasks have independent statuses. Changing status preserves results and dispatch counts. To run again, reopen the task and dispatch it separately. Status changes are locked while a request is queued, being submitted, running or awaiting a queued follow-up.

**Leader assigns** lets the leader plan up to four initial steps, review each round and choose the next work. Independent steps can run in parallel. **Member handoff** lets a worker request a structured handoff to another approved team member. The leader starts the task, resolves exceptions and reviews the result.

Click a handoff mode on the team page to use it for new assignments. Queued and active plans keep their mode. Removing an Agent leaves the roster, tasks and saved receipts intact. Replace or remove unavailable members before assigning the team again. Select a new leader if necessary. Detailed run events require the original Agent.

## Configure memory and sandbox sharing separately

LongTermMemory and PowerContext isolate memory by task card by default. To share across cards, choose the same project and set **Memory** to **Shared in project** on each trusted card before dispatch. Set **Sandbox** to **This task only** to isolate files and processes. Older cards and cards sharing only a sandbox keep separate memories.

Delegate tools as described below. For LongTermMemory, bind the same memory KB to the members and use `remember` and `recall_memory`. For PowerContext, use `powercontext_remember` and `powercontext_recall`. Both use the scope verified by the Host. The chat `scope_id` setting has no effect here. Automatic recall is controlled by `auto_recall_enabled` and `auto_recall`, respectively. It requires `agent.context` and `agent.context.query` on the provider and a callable read tool for the member. Disabling automatic recall leaves authorized tool calls available.

In **New task** or **Task properties**, choose **Sandbox** before starting work. **This task only** lets the leader, workers, retries and Agent nodes in the task's workflow use the same temporary files and processes. Subtask cards start separately. To share across cards, choose the same project and **Shared in project** on each trusted card. A project name alone never joins a shared sandbox. The scope is fixed once work starts.

Choose **Separate for each Agent** on a top-level board card to give the leader and each worker their own temporary `/workspace`. The same Agent can reuse its files on that card while its Box is alive. Different Agents can safely use identical filenames. Pass the results themselves in handoffs because paths are local to each Agent. This setting does not change memory or board visibility. Workflows use task or project sharing.

Use the matching Host, SDK and Plugin Runtime and grant Agent Team `schedule.create` and `schedule.sandbox`. Enable the sandbox for LocalAgent and select only the necessary tools on each Agent. The board scope overrides the ordinary reuse template for these runs. A global-only plan cannot isolate tasks. In a shared sandbox, keep parallel outputs in distinct files and pass their paths to the next worker. Save important results before idle cleanup.

## Use other plugins’ tools in team tasks

Grant Agent Team `schedule.plugin_tools`. In its settings add one `author/plugin:tool_name` per item under `delegated_plugin_tools`, such as `example/Notes:find_note`. The list starts empty and accepts up to 25 tools. Use the matching Core, SDK and Runtime. Older SDKs omit these requests.

The provider in this workspace must list the name in `spec.permissions.scheduled_tools`. Explicitly select the same tool on each eligible Agent and grant its Runner `plugin_tools`. Automatic selection alone grants no scheduled access. These settings apply to the leader and team members. Standalone Agent cards and workflows keep their own selections.

## Delegate in chat

Grant the intake Agent only the tools it needs. The Runner needs `plugin_tools`. LangBot supplies relevant team roles through `agent.context` to Runners that read the Host prompt. This grants no extra tool access.

Chat tools create team tasks. Use the board for a standalone Agent or workflow. For example, ask the bot to have the research team summarize user feedback, dispatch the work and return its AT number.

| Tool | Purpose |
| --- | --- |
| `agent_team_list_teams` | Discover team IDs, responsibilities and member roles |
| `agent_team_create_task` | Create a team task using the chosen ID |
| `agent_team_create_subtask` | Create a linked task |
| `agent_team_supplement_task` | Add requirements before dispatch |
| `agent_team_dispatch_task` | Start work with target `team` or a member ID |
| `agent_team_list_tasks` | Find your tasks in this conversation, optionally using `needs_me` |
| `agent_team_get_task` | Read progress and available results |
| `agent_team_comment_task` | Comment and optionally prompt leader review |

Ask for clarification if several teams fit. Reuse the same `request_id` when retrying a request. Optional notifications contain only the task number and status.

## Schedule work and manage capacity

In **Schedules**, create an isolated Agent task as a signed-in member. Choose an Agent that belongs to the target team. Explicitly select the discovery, creation and dispatch tools on that Agent. The “all tools” setting does not grant scheduled access. The scheduled Agent sees only teams it belongs to. Ask it to create one task per occurrence, dispatch it and return the AT number immediately. The worker collects the results asynchronously on the board. Waiting for a teammate inside the same run can block a single-slot Agent. Plugin-created runs cannot start another team through these tools.

- Plugin settings control width, colors, comment review and notifications. The board admits 1–8 concurrent assignments (default 8). Excess assignments queue until a slot opens. Cancel a pending assignment to keep the card. The per-card budget counts dispatches (default 16), including planning and reviews. Automatic revision rounds default to one. These limits do not cap tokens or charges.
- Under **Processors**, set **Concurrent runs** for an Agent to 1–64, or 0 for unlimited. Calls to this Agent in the same workspace share this limit within one server process. Waiting appears in run history and counts toward the timeout.
- Use the member, workflow and schedule links to open the corresponding native pages. WebUI validates the target and applies normal permissions. Expand run events for reported summaries. Raw tool inputs and results stay out of that view. Removing a card retains Core schedule history.

## Development

Install `requirements-dev.txt` in an isolated environment. Run `python -m pytest tests -q` and `lbp build` here. From the repository root on Linux, run `LANGBOT_PERMISSION_E2E=1 uv run pytest tests/manual/agent_team_board.py -q` for the installed-plugin test with a deterministic Runner.

## Work groups (1.1)

Group progress is off by default. Use a dedicated worker and matching Core, plugin runtime and SDK. Confirm the additional read-only `bot.read` capability and `bot.message.send`. Existing unbound teams keep their original notification behavior.

1. In a test group, configure mention-only routes to tool-capable Agents. Give the leader the team discovery, creation, dispatch, status and comment tools. Give a member bot only discovery, status and comment tools. Require an explicit human instruction and task number for corrections. Ignore other bots.
2. Open the team page and select **Work group → Bind group**. Select a single bot with role labels or a distinct enabled bot per Agent on one adapter. Enter the platform group ID as seen by each bot. All bots must be in the same intended group and able to send proactively. IDs may be app-specific. Verify them before saving. The plugin cannot prove two different IDs refer to the same physical group.
3. Enter trusted user IDs per bot for shared status and corrections. These grant no right to read briefs, comments or results from someone else's card or to dispatch it. A blank list leaves the creator in control through the original bot. Use bot routing rules to restrict **creation** separately. Only the leader bot can start new group cards for this team.
4. Ask the leader to create and dispatch a task. Mention a member bot with the AT number and a correction, or specify the role to the leader. The comment tool takes an optional exact member ID. The next eligible member turn and leader review receive the latest eight relevant comments. Running turns are immutable. Enable comment review for bounded leader follow-ups.

Only new group cards dispatched through the tools send milestones. A binding enables these independently of ordinary final receipts. Only task numbers, names and fixed stages are sent automatically. Failed acknowledgements are counted, never automatically replayed. Changes to the roster or leader remove the binding. Rebinding uses new private coordinates and does not migrate previous cards. Disable the binding to stop further sharing. Private chats and board-only assignments never broadcast.
