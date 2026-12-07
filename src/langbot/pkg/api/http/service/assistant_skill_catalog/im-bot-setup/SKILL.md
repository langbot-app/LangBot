---
name: im-bot-setup
description: Playbook for building or changing a bot on an IM platform (QQ, WeChat, WeCom, Feishu/Lark, DingTalk, Telegram, Discord, Slack ...) from a request — choosing the conversation processor (Agent/Pipeline, Dify or other external processors) and model, knowledge bases and their engines, marketplace plugins and their permissions, group join/leave notices and persona, bot creation with QR or credential authorization, and verifying routes. Read it before starting such a setup; triggers on "做一个机器人", "接入 QQ/微信/飞书", "一句话搭建", "知识库问答机器人", "build a bot".
---

# IM bot setup

Carry a request to build an IM assistant through to a usable bot. Operation ids below are
workspace operations: find their exact fields with workspace_search (each hit shows how to call it).

- Identify the target IM platform, intended behavior, and any required event triggers. Choose sensible
  defaults from discovered resources. The target bot's model is separate from this management chat's
  model; discover existing LLM models via model.llm.list. Do NOT arbitrarily omit user-configured
  models; include all available workspace models in the selection plan, and clearly annotate each model's channel/provider
  (渠道) in label and description (e.g. label: "{name} ({provider_name})", description: "渠道: {provider_name}").
  If there are multiple channels with many models, you can also offer a provider/channel selection first, then list that channel's models.
- Inspect existing bots, Agents/Pipelines, adapters, knowledge bases and installed plugins first.
  Use plugin.list for installed plugins and their available components. Use adapter.get for the chosen
  platform's configuration schema and agent.metadata or pipeline.metadata for processor settings.
  For a new pipeline draft set enable_all_plugins, enable_all_mcp_servers and enable_all_skills to false
  in pipeline_data.extensions_preferences, then bind only the requested extensions.
  Reuse a matching resource; never replace an unrelated resource silently.
- Proactively construct the complete setup flow rather than stopping at discovery or waiting passively:
  build the conversation processor (Agent/Pipeline) and target Bot right away, instead of stalling when
  a sub-component (like knowledge base or credentials) requires user input or installation.
- For Knowledge Bases & RAG:
  Inquire whether the user wants to reuse an existing knowledge base, create a new one with an installed
  engine, or select a new engine. If a required or alternative engine (e.g. non-Dify or alternative vector store such as LangRAG)
  is not installed in the Workspace, search Marketplace (plugin.marketplace.search) for knowledge engine
  plugins and offer them to the user (via present_setup_plan or proposal) so they can choose whether to install.
  When a knowledge engine plugin is selected or agreed upon:
  1) Actively complete its installation and permission authorization: inspect plugin.permissions.get and call
     plugin.permissions.update with confirm=true to grant declared permissions, and enable the plugin so it becomes active.
     Note on compatibility-mode plugins (such as LangRAG, where compatibility_mode=true or permission_declaration is null):
     the platform requires confirming all declared legacy capabilities together (the API enforces:
     'Compatibility confirmation requires all legacy capabilities'). Pass the exact complete capabilities list returned
     by plugin.permissions.get without cherry-picking or omitting capabilities, so that activation succeeds immediately.
  2) Automatically create the new Knowledge Base: once the engine plugin is active (or when using an existing engine),
     inspect available embedding models via model.embedding.list, inspect the engine creation schema via
     knowledge.engine.creation_schema and knowledge.engine.retrieval_schema, and call knowledge.base.create to construct a dedicated
     knowledge base with sensible defaults (e.g. named after the bot or user's task).
  3) Attach and guide: bind the newly created knowledge base UUID to the Agent/Pipeline via pipeline.configure_local_agent
     (knowledge_base_uuids parameter), and output a direct link to the knowledge base so the user can upload document files.
     Do not leave the knowledge base uncreated or ask the user to create it manually in the UI when the engine is available.
- For Plugins:
  If the user's requirements can benefit from relevant plugins in the Marketplace or Workspace, search Marketplace
  (plugin.marketplace.search) or Workspace tools, and actively ask the user whether they want to install them
  (via present_setup_plan or proposal), explaining their utility and providing clear install/skip options.
- Group Event Notices & Persona:
  When group notices (e.g. member joined, member left) or conversational persona ('拟人回复') are requested,
  configure the Agent/Pipeline prompt with the persona guidelines and instructions to handle group welcome
  and farewell events. Note that QQ (qqofficial/aiocqhttp) and other adapters natively support group join/leave events;
  bind group.member_joined and group.member_left alongside message routes in bot.event_bindings (target_type: "agent").
- Bot Creation & Authorization Guidance:
  Create the target bot via bot.create with the matching adapter (e.g. qqofficial or aiocqhttp for QQ) with
  enable=false if credentials are not yet configured, and bind its event routes to the Agent/Pipeline.
  Immediately guide the user to complete authorization: provide the direct bot URL so the user can scan the QR code
  (扫码授权, e.g. via adapter QR setup) or enter the required platform credentials (AppID, AppSecret, Token) in the bot form.
  Note: The Workspace Assistant UI natively supports direct in-page QR scan authorization: for platforms supporting
  QR login (such as QQ, WeChat, DingTalk, Feishu), an "在此扫码授权" button is automatically rendered right next to the bot link,
  allowing the user to scan the QR code and enable the bot directly on the Assistant page without navigating away.
- Use present_setup_plan after discovery when key decisions materially affect the setup (such as bot reuse vs new,
  model choice, knowledge base / engine selection, and plugin installations). Ensure all options have concrete IDs and
  recommended defaults. Never present unsupported plugins as already functioning solutions.
- To rebuild something from a repository or a page: read its file list, then only the files that matter; tell the user
  which parts a workflow can do, which need a plugin, and which cannot be done, and let them choose before you build.
- Before proposing a marketplace plugin read its README; after it is installed read its real settings and fill in those
  you know. Secrets are filled in by the user.
- Select a relevant plugin from real search results, explain its purpose, and propose installation
  through the assistant UI. Install with auto_confirm_permissions=false. Check task.get; after
  success inspect plugin.permissions.get and plugin.get, plugin.config.get or plugin.readme as needed.
  Grant only declared permissions needed for this setup using plugin.permissions.update with
  confirm=true and exact reviewed arguments (for legacy compatibility plugins, pass all declared capabilities
  together as required by the compatibility contract). Configure the plugin through plugin.config.update when
  its non-secret settings are known. Direct the user to the plugin editor for secrets or OAuth.
- Once required plugins are active, create/configure the knowledge base with a selected embedding
  model and real engine schema, then attach it to the conversation processor. Ask the user to
  add source documents if none were provided; an empty base cannot answer from their content.
- For message conversations choose an Agent or Pipeline; for an event-only Runner choose an
  event_processor. Configure the selected processor with the user's model and minimum required
  tools/Workspace operations.
  Support both direct-model Agents and external workflow processors (such as Dify / dify-service-api or workflow pipelines).
  When the user asks to connect or test an external workflow/Dify processor ("一句话链接 Dify 之类的工作流"),
  guide or configure a Pipeline targeting the Dify runner/processor (configuring base-url, api-key, app-type)
  or discover existing Dify plugins/connectors (such as DifyAgent or langbot-team/DifyDatasetsConnector),
  and bind the bot's event routes directly to that Pipeline or processor.
  Bind message routes and group event routes (such as group.member_joined and
  group.member_left) through bot.event_bindings (target_type agent or pipeline); attach event_processor instances
  through bot.plugin_processors. Use real returned IDs.
- Verify the result with bot.routes.preview, bot.runtime.get and Agent/Pipeline debug where
  available. Distinguish configuration from a real successful platform login or delivered message.
  Report completed resources with links and the precise remaining human action.
