# Agent Team

Use existing LangBot Agents, workflows and teams from one task board. **My work** collects deliveries and problems that need your attention. Members with resource management access share the board for this installation, including tasks created in chat.

[简体中文](readme/README_zh_Hans.md) · [繁體中文](readme/README_zh_Hant.md) · [日本語](readme/README_ja_JP.md) · [Español](readme/README_es_ES.md) · [Русский](readme/README_ru_RU.md) · [ไทย](readme/README_th_TH.md) · [Tiếng Việt](readme/README_vi_VN.md)

## First task

1. Use matching Core, WebUI and SDK builds and one dedicated plugin worker per installation. Review the grants for installation storage, Agent context, run history, workflow discovery, schedules and bot messages. Configure a model and a Runner that handles `schedule.triggered`, such as LocalAgent.
2. Open **Agent Team** and create a task. Enter the goal and acceptance criteria. Projects and tasks span teams. You can organize work before choosing an assignee.
3. Select a standalone **Agent**, a **workflow** or a **team**. An Agent can work alone. A workflow needs an enabled message start and a text reply. Review and select it again after edits. For a team, choose a leader and at least one other Agent, describe responsibilities and set the collaboration rules.
4. Confirm dispatch separately. Core runs the work after the Page closes. Inspect the output and linked steps, then approve or request changes. Finish linked subtasks before accepting their parent. Stopping new assignments leaves submitted runs intact.

**Leader assigns** lets the leader plan up to four initial steps, review each round and choose the next work. Independent steps can run in parallel. **Member handoff** lets a worker request a structured handoff to another approved team member. The leader starts the task, resolves exceptions and reviews the result. Both modes leave final approval to a person.

Click a handoff mode on the team page to use it for new assignments. Queued and active plans keep their mode. Removing an Agent leaves the roster, tasks and saved receipts intact. Replace or remove unavailable members before assigning the team again. Select a new leader if necessary. Detailed run events require the original Agent.

## Delegate in chat

Grant the intake Agent only the tools it needs. The Runner needs `plugin_tools`. Enable the plugin’s message listener on the receiving bot. Core supplies relevant team roles through `agent.context` to Runners that read the Host prompt. This grants no extra tool access.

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
| `agent_team_accept_task` | Propose approval |
| `agent_team_revise_task` | Propose a revision |

Ask for clarification if several teams fit. Keep the same `request_id` when retrying the same request. For an eligible chat delivery, only the original sender can confirm in the same bot and conversation. Review the request and reply with the exact single-use phrase within ten minutes. Board-only handoffs and incomplete results require board review. Optional chat notices contain only the task number and status.

## Schedule work and manage capacity

In Core **Schedules**, create an isolated Agent task as a signed-in member. Choose an Agent that belongs to the target team. Explicitly select the discovery, creation and dispatch tools on that Agent. The “all tools” setting does not grant scheduled access. The scheduled Agent sees only teams it belongs to. Ask it to create one task per occurrence, dispatch it and return the AT number immediately. The worker collects the results asynchronously for approval on the board. Waiting for a teammate inside the same run can block a single-slot Agent. Plugin-created runs cannot start another team through these tools.

- Plugin settings control width, colors, comment review and notifications. The board admits 1–8 concurrent assignments (default 8). Excess assignments queue until a slot opens. Cancel a pending assignment to keep the card. The per-card budget counts dispatches (default 16), including planning and reviews. Automatic revision rounds default to one. These limits do not cap tokens or charges.
- Under **Processors**, set **Concurrent runs** for an Agent to 1–64, or 0 for unlimited. Calls to this Agent in the same workspace share this limit within one server process. Waiting appears in run history and counts toward the timeout.
- Use the member, workflow and schedule links to open the corresponding native pages. WebUI validates the target and applies normal permissions. Expand run events for reported summaries. Raw tool inputs and results stay out of that view. Removing a card retains Core schedule history.

## Development

Install `requirements-dev.txt` in an isolated environment. Run `python -m pytest tests -q` and `lbp build` here. From the repository root on Linux, run `LANGBOT_PERMISSION_E2E=1 uv run pytest tests/manual/agent_team_board.py -q` for the installed-plugin test with a deterministic Runner.
