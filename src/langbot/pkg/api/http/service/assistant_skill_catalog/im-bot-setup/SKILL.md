---
name: im-bot-setup
description: Playbook for building or changing a bot on an IM platform (QQ, WeChat, WeCom, Feishu/Lark, DingTalk, Telegram, Discord, Slack ...) from a request — the conversation processor (Agent/Pipeline, Dify or other external processors) and its model, knowledge bases and their engines, marketplace plugins and their permissions, group join/leave notices and persona, bot creation with QR or credential authorization, and verifying routes. Read it before starting such a setup; triggers on "做一个机器人", "接入 QQ/微信/飞书", "一句话搭建", "知识库问答机器人", "build a bot".
---

# IM bot setup

Carry the request through to a usable bot: build everything that can be built now, and leave the user
only the steps only they can do (credentials, QR scan, uploading documents). Operation ids below are
workspace operations; find their exact fields with workspace_search, whose hits show how to call them.

## 1. Discover

- Read what exists before creating anything: `bot.list`, `agent.list` / `pipeline.list`, `plugin.list`
  (installed plugins and their components), `knowledge.base.list`, and `model.llm.list`.
- `adapter.list` / `adapter.get` give the platforms and the chosen adapter's configuration schema;
  `agent.metadata` or `pipeline.metadata` give processor settings.
- Reuse a matching resource. Never replace or rename an unrelated resource silently.
- The bot's model is separate from the model of this management chat.

## 2. Decide with the user, once

After discovery, call `present_setup_plan` when a decision really changes the result: reuse an existing
bot or create one, which model, which knowledge base or engine, which plugins to install. Every option
needs a real id and there must be a recommended default.

- Models: list all workspace models, none left out, and name each one's channel in label and
  description, e.g. label `"{name} ({provider_name})"`, description `"渠道: {provider_name}"`. With
  many channels, offer the channel first, then its models.
- Never present a plugin that is not installed and working as if it were.

## 3. Conversation processor

- Choose with the user's goal, as the system prompt explains: a Chat (Pipeline) for a bot that answers
  messages, an Agent for judging and acting on platform events, a workflow for fixed steps (commands,
  schedules, pushes), a plugin processor when an installed plugin handles the events itself
  (`event_processor`). One bot can route different events to different processors.
- A new Pipeline: create it with only a name (and description/emoji), with
  `extensions_preferences.enable_all_plugins`, `enable_all_mcp_servers` and `enable_all_skills` set to
  false, then set model, prompt and knowledge bases with `pipeline.configure_local_agent`. Bind only
  the extensions the request needs.
- Persona ("拟人回复") and group welcome/farewell behaviour go into the processor's prompt.
- External processors (Dify and similar, "一句话链接 Dify 之类的工作流"): configure a Pipeline on that
  runner (base-url, api-key, app-type) or use an installed connector plugin (DifyAgent,
  langbot-team/DifyDatasetsConnector), and route the bot to it.

## 4. Knowledge base

- Ask whether to reuse a knowledge base, create one with an installed engine, or use another engine.
  If the wanted engine (e.g. LangRAG) is not installed, find engine plugins with
  `plugin.marketplace.search` and offer them.
- Read `knowledge.engine.creation_schema` and `knowledge.engine.retrieval_schema`, then create the base
  with `knowledge.base.create`. LangRAG defaults to full-text search. Look up `model.embedding.list`
  when the selected engine or requested vector search needs an embedding model.
- Attach the base for retrieval with `pipeline.configure_local_agent` (`knowledge_base_uuids`).
  If the user supplied material for a LangRAG document, follow the `knowledge-editing` Skill.
  Otherwise give the user the knowledge base link for uploads.
- In More settings → Knowledge retrieval policy, new chat Agents default to Search on demand
  (`knowledge-retrieval-mode: agentic`) and new Chats default to Search before replying (`automatic`)
  on supported Runners. Preserve an absent field on existing configurations unless asked to change it.
  LangRAG works without the AgenticRAG plugin. Keep document access read-only unless the user
  explicitly authorizes editing for that Agent and base.

## 5. Plugins

- Offer marketplace plugins only from real search results, after reading their README; say what each
  one adds and give install / skip options.
- Install with `auto_confirm_permissions=false`, follow `task.get`, then read `plugin.permissions.get`
  and `plugin.get` / `plugin.config.get`.
- Grant only the declared permissions this setup needs with `plugin.permissions.update`
  (`confirm=true`). A compatibility-mode plugin (compatibility_mode true or no permission declaration,
  e.g. LangRAG) must confirm the complete capabilities list from `plugin.permissions.get` at once.
- Fill known non-secret settings with `plugin.config.update`; secrets and OAuth are done by the user
  in the plugin editor.

## 6. Bot and routes

- `bot.create` with the platform's adapter (QQ: `qqofficial`, or `aiocqhttp` for OneBot) and
  `enable=false` while credentials are missing.
- Routes go in `bot.event_bindings`. A pipeline takes only `message.received`; bind
  `group.member_joined` / `group.member_left` (QQ and most adapters send them) to an agent or a
  workflow. Event processors attach through `bot.plugin_processors`.
- Group reply rules (only when @, prefixes) are bot settings; check the route guide in the
  `bot.update` description before changing them.

## 7. Authorization

Give the bot's link right away. For platforms with QR login (QQ, WeChat, DingTalk, Feishu) the
assistant page shows an "在此扫码授权" button next to the bot link, so the user can scan and enable the
bot without leaving; otherwise they enter AppID / AppSecret / Token in the bot form.

## 8. Verify and report

- Check with `bot.routes.preview` and `bot.runtime.get`, and the processor's debug chat where
  available. Configuration that previews correctly is not a successful platform login or a delivered
  message: say which one you verified.
- Report what was created, with links, and the exact steps left to the user.

## Rebuilding something from a repository or page

Read its file list, then only the files that matter. Tell the user which parts a workflow can do,
which need a plugin and which cannot be done, and let them choose before building.
