# Multica Agent

Chat with a selected [Multica](https://github.com/multica-ai/multica) agent directly from LangBot.

[简体中文](readme/README_zh_Hans.md)

Each LangBot conversation is bound to one Multica chat session. A user message is
posted to that session, which runs the selected Multica agent; the runner waits for
the agent's reply and sends it back to the chat. The same conversation is visible
in the Multica web app under **Chat**.

## Files in a conversation

Current message attachments are uploaded to the target Multica chat session and bound when the chat task is submitted. The agent can use `multica attachment upload <filename>` during that task. LangBot returns the attachments Multica binds to that task’s assistant reply. Set `attachment-download-origin` to the exact HTTPS origin of your storage CDN if your Multica server redirects attachment downloads there. The Runner sends its Multica credentials only to the configured Multica server.

File return is enabled by default when the Host grants it for the run. Set `output-files-enabled` to false to turn off file return independently of input attachments. File transfer requires an SDK and service version supporting the APIs above.

## Runner ID

`plugin:langbot-team/MulticaAgent/default`

## Setup

1. In Multica, create a personal access token (Settings → API tokens, `mul_...`).
   Chats are created as the token's owner, so that user must be able to use the agent.
2. Copy the workspace UUID (`multica workspace list --output json`). For the agent,
   its name is enough; a UUID also works.
3. In a LangBot pipeline, choose the **Multica Agent** runner and fill in the fields
   below. The agent's runtime (Multica daemon) must be online to reply.

## Plugin settings

Set once per installation on the plugin's settings page.

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| language | select | no | en_US | Language of the plugin's own chat output: `en_US`, `zh_Hans`, `zh_Hant`, `ja_JP`, `es_ES`, `ru_RU`, `th_TH`, `vi_VN` |

- It only affects text this plugin writes: progress lines, command replies and error
  messages. The agent's answer and Multica's own error text are passed through as-is.
- It does not change LangBot's interface language, which is a Workspace setting.
- The 8 locales above are supported; any other value falls back to English. There is
  no "follow the Workspace language" option: that would need an extra Workspace
  permission that every installation must approve.

## Runner configuration

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| server-url | string | yes | https://api.multica.ai | Multica API URL; use your own server URL when self-hosting |
| api-token | secret | yes | '' | Multica personal access token (`mul_...`) |
| workspace-id | string | yes | '' | Multica workspace UUID |
| agent | string | no | '' | Default agent, **name or UUID**; required unless users pick one with `use` (see below) |
| agent-id | string | no | '' | **Deprecated** since 0.2.0. Agent UUID used as-is, only when `agent` is empty; existing 0.1.x pipelines keep working |
| allow-agent-switch | boolean | no | true | Allow `<prefix> use` to pick an agent per conversation |
| command-prefix | string | no | /multica | Prefix of the runner's chat commands |
| expand-issues | boolean | no | false | Show the title and overview of issues mentioned in a message (see below) |
| timeout | integer | no | 600 | Seconds to wait for a reply |
| poll-interval | number | no | 2 | Seconds between reply checks |
| progress-mode | select | no | messages | `messages`: each progress update is its own message, the answer comes last; `stream`: one message updated in place; `off`: only the answer (0.1.x behavior) |
| progress-interval | number | no | 15 | Minimum seconds (5-300) between "still running" updates |
| progress-max-messages | integer | no | 4 | Most progress messages per run in `messages` mode (1-20), answer not included |

### Choosing the agent by name

A UUID is used directly. Otherwise the runner looks up the token's unarchived agents
and picks the one whose name matches exactly (case-insensitive), or else the only
one whose name contains the text. The result is remembered for the conversation.
If several agents match, the run fails and lists numbered candidates; reply with
`/multica use <number>` or use the full ID. If none match, the first ten visible
agent names are listed.

## Chat commands

| Command | Effect |
| --- | --- |
| `/multica` | Show the current agent, session and commands |
| `/multica agents` | List the agents visible to the token, numbered, with short IDs |
| `/multica agents <keyword>` | List only agents whose name contains the keyword |
| `/multica find <keyword>` | Same as `agents <keyword>`; without a keyword it shows usage |
| `/multica use <name or id>` | Switch this conversation to another agent (new Multica session); an ambiguous name replies with numbered candidates |
| `/multica use <number>` | Pick by number from the latest `agents` / `find` / candidate list (valid for 10 minutes; the reply names the chosen agent) |
| `/multica new` | Start a new Multica chat session with the current agent |

`/multica` also shows the current `progress-mode` and `language`. A purely numeric `use` argument is
always read as a list number.

## Progress output

Multica exposes no task event stream: the runner can only observe the task lifecycle
(queued, running, finished) and how long it has waited. It cannot see which tools or
steps the agent is running, so progress never claims more than that.

With `progress-mode: messages` and `language: en_US`, a run looks like:

```
⏳ Submitted to Coder (task 3f2a9c1e)
▶️ Coder started
⏱ Still running · waited 45s
<the agent's answer, unprefixed>
```

A queued task reports `⏱ Queued · waited Ns` instead. "Still running" updates are sent
at most once per `progress-interval`, and a run sends at most `progress-max-messages`
progress messages (including the closing `⚠️ ...` line on timeout, cancellation or
failure) plus the answer. Some platforms cap how many replies one user message may
receive (QQ Official: 5), so keep `progress-max-messages` below that cap; the default 4
always leaves room for the answer.

In a Pipeline on a platform without streamed replies (QQ, OneBot, ...), each progress
message is delivered as its own reply only once LangBot Core includes
langbot-app/LangBot#2954; earlier Core versions deliver just the answer.

`progress-mode: stream` writes the same lines into one message and appends the answer
at its end. Platforms without streamed replies receive that message once, when the
run ends; use `messages` there.

## Mentioned issues

With `expand-issues` on, a message containing an issue identifier such as `LANG-123`
gets a card before the agent's answer:

```
📌 LANG-123 Fix login timeout
Status: In progress · Priority: High
Users are logged out after five minutes...
https://multica.ai/langbot-app/issues/LANG-123
```

- It uses the runner's own server URL, token and workspace. The identifier prefix is read
  from that workspace, so `GPT-5` or another workspace's `OPS-7` is ignored.
- A message with nothing but identifiers gets only the card; no agent task is started.
- It follows the normal message path: in groups, only messages that match a bot route and
  pass the group response rules reach the runner. To react without a mention, remove the
  "bot is @mentioned" filter from the group route and add the regular expression
  `.*LANG-\d+` to the group response rules. Messages with other text then also run the agent.
- At most 3 issues per message. Unknown issues are skipped, and a failed lookup (10 seconds
  at most) is only logged. In `messages` mode the card takes one `progress-max-messages` slot.
- The link is included for Multica Cloud only.
- Everyone who can talk to the bot can read any issue the token can see.

## Behavior notes

- Agent runs can take minutes; when `timeout` expires the run fails but the task
  keeps running in Multica and its reply stays visible there.
- Transient Multica errors are retried. Reads (agent list, reply checks) are retried
  on network errors, timeouts, 429 and 5xx, and a failed reply check never ends the
  run: polling continues until `timeout`. Creating a session or sending a message is
  resent only when the request provably never reached Multica (connection refused or
  503), so an agent task is never submitted twice.
- A reply that was not delivered is not lost. The runner records each submitted task
  in the conversation state, so if a run ends early (LangBot or the Plugin Runtime
  restarts, a network outage outlasts `timeout`), the next message in that
  conversation first delivers the late reply, marked `↩️`, then handles the new
  message. If the earlier task is still running, its reply follows once the new
  message's turn is done. Late replies older than 24 hours are dropped; `/multica new`
  discards a pending one. In `messages` mode a late reply uses one of the
  `progress-max-messages` slots, keeping the per-message reply cap.
- If the stored Multica session was deleted or archived, a new one is created and
  the message is resent once.
- An agent run that fails in Multica is reported as a failed LangBot run with the
  Multica failure text; a cancelled task reports `multica.no_reply`.
- Only text input is forwarded; attachments are not uploaded to Multica.
