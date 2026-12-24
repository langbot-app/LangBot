# LangBot Documentation Resources

Plain-text snapshot of the LangBot product documentation (English only).
Images and image links were removed; no binary files are included.

Read the section you need below, then open the page with
`assistant_skill_read` and `resource: "<section>/<page>.txt"`, for
example `resource: "deploy/langbot/docker.txt"`.

## Layout

```text
resources/
├── INDEX.md
└── <section>/<page>.txt
```

## Sections

- `articles/` — 21 pages
- `deploy/` — 15 pages
- `develop/` — 5 pages
- `enterprise/` — 4 pages
- `faq/` — 34 pages
- `insight/` — 6 pages
- `plugin/` — 29 pages
- `recipes/` — 141 pages
- `usage/` — 43 pages
- `workshop/` — 7 pages

## articles

- `articles/community-bot-workflow-signups.txt` — Add sign-ups and a morning note to your community bot in one sentence
- `articles/connect-deepseek-to-wechat.txt` — How to Connect DeepSeek R1 to WeChat, Discord & Telegram in 5 Minutes (FREE)
- `articles/deploy-ai-bot-in-5-minutes.txt` — Deploy Your Own AI Bot to Discord, Telegram & WeChat in 5 Minutes
- `articles/dify-agent-discord-telegram-slack.txt` — Finally Got My Dify Agent Working in Discord, Telegram and Slack
- `articles/dify-langbot-github-release-briefing.txt` — Turn GitHub Releases into Telegram Briefings with Dify and LangBot
- `articles/dify-langbot-rag-knowledge-base.txt` — LangBot 4.6.0 External Knowledge Base Tutorial: Integrating Dify with LangBot for RAG-powered Conversations
- `articles/dify-langbot-support-triage.txt` — Route Support Questions in Discord and LINE with Dify and LangBot
- `articles/dify-langbot-writing-assistant.txt` — A Dify Writing Assistant for Discord and Telegram with GPT-6 Astra and LangBot
- `articles/dify-new-agent.txt` — Build your agent in Dify, put it in your team chat with LangBot
- `articles/github-trending-2026-12.txt` — LangBot Reaches #1 on GitHub Trending
- `articles/index.txt` — LangBot Articles
- `articles/langbot-cloud-multi-user-workspaces.txt` — The new LangBot Cloud is here — and multi-user Workspaces are now in open source
- `articles/langbot-plugin-system-deep-dive.txt` — Deep Dive into the LangBot Plugin System: Process Isolation, Event-Driven Hooks, and Component Architecture
- `articles/langbot-v4100-sandbox-skills.txt` — LangBot v4.10.0: Agentic Sandbox & Skills — Letting Your Agent Work Like a Developer
- `articles/langbot-v411-event-driven-agents.txt` — LangBot 4.11: Event-Driven Agents, Plugin Runners, and a Workspace Assistant
- `articles/langbot-v412-workflows.txt` — LangBot 4.12 workflows build themselves from one sentence
- `articles/langbot-v490-rag-plugin-architecture.txt` — LangBot v4.9.0: Full RAG Plugin Architecture — Knowledge Without Borders
- `articles/langflow-drag-and-drop-ai-bot.txt` — How I Built a Multi-Platform AI Bot with Langflow's Drag-and-Drop Workflows
- `articles/langtars-remote-pc-control-dify-n8n.txt` — LangTARS: Open-Source AI Agent for Remote PC Control — Works with Dify, n8n & 10+ Messaging Platforms
- `articles/n8n-multi-platform-ai-chatbot.txt` — How I Built a Multi-Platform AI Chatbot with n8n and LangBot
- `articles/welcome.txt` — Introducing the LangBot Blog

## deploy

- `deploy/alerts.txt` — Alerts
- `deploy/community-scripts.txt` — Community Deployment Scripts
- `deploy/langbot/docker.txt` — Docker Deployment
- `deploy/langbot/kubernetes.txt` — Kubernetes Deployment
- `deploy/langbot/manual.txt` — Manual Deployment
- `deploy/langbot/one-click/1panel.txt` — 1Panel Deployment
- `deploy/langbot/one-click/bt.txt` — aaPanel Deployment
- `deploy/langbot/one-click/fnos.txt` — fnOS Deployment
- `deploy/langbot/one-line.txt` — One-Line Install (Recommended)
- `deploy/langbot/package.txt` — Deploy with Package Manager
- `deploy/lbctl.txt` — Manage LangBot with lbctl
- `deploy/mcp-server.txt` — MCP server
- `deploy/settings.txt` — System Environment Settings
- `deploy/system-commands.txt` — System commands
- `deploy/update.txt` — Update LangBot

## develop

- `develop/agent-context.txt` — AI Assistant Context
- `develop/artifacts.txt` — Artifact file API
- `develop/comp-arch.txt` — Component Architecture
- `develop/dev-config.txt` — Development Configuration
- `develop/plugin-runtime.txt` — Debugging Plugin Runtime, CLI, SDK

## enterprise

- `enterprise/overview.txt` — Enterprise Support
- `enterprise/procurement.txt` — Procurement and activation
- `enterprise/service-scope.txt` — Service scope and response
- `enterprise/submit-ticket.txt` — Submit a ticket

## faq

- `faq/access-control.txt` — How do I control who can use the bot (allowlist and denylist)?
- `faq/agent-platforms.txt` — How do I connect Dify, n8n, Coze, or other agent platforms?
- `faq/backup-migrate.txt` — How do I back up and migrate LangBot to a new server?
- `faq/cloud-vs-self-hosted.txt` — What is the difference between LangBot Cloud and self-hosting?
- `faq/coding-agents.txt` — Can I use Claude Code or Codex inside chat apps?
- `faq/commercial-use.txt` — Can I use LangBot for commercial purposes?
- `faq/context-memory.txt` — Does the bot remember conversation context? How do I reset it?
- `faq/data-privacy.txt` — Where is LangBot data stored? Are chat logs private?
- `faq/desktop-windows-mac.txt` — Does LangBot run on Windows or macOS? Is there a desktop app?
- `faq/group-trigger.txt` — Do I have to @mention the bot in groups? How do triggers work?
- `faq/image-voice-file.txt` — Can LangBot understand images, voice messages, and files?
- `faq/index.txt` — Frequently Asked Questions (FAQ)
- `faq/is-langbot-free.txt` — Is LangBot free? Open-source license and pricing
- `faq/knowledge-base.txt` — How do I make the bot answer from company documents (Knowledge Base / RAG)?
- `faq/mcp.txt` — Does LangBot support MCP (Model Context Protocol)?
- `faq/multiple-bots.txt` — Can one LangBot instance connect multiple bots and platforms?
- `faq/nas-panel-deploy.txt` — Can LangBot be deployed on NAS, 1Panel, Baota, or fnOS?
- `faq/no-api-key.txt` — Can I use LangBot without my own LLM API key?
- `faq/no-server-public-ip.txt` — Can I use LangBot without a server or public IP?
- `faq/persona-prompt.txt` — How do I set a persona and system prompt for my bot?
- `faq/personal-wechat.txt` — Can LangBot connect to personal WeChat? How does it differ from Official Account and WeCom?
- `faq/plugins.txt` — What are LangBot plugins and how do I install them?
- `faq/proactive-scheduled.txt` — Can LangBot send proactive or scheduled messages?
- `faq/qq-personal-vs-official.txt` — What is the difference between personal QQ (OneBot) and QQ Official Bot?
- `faq/reset-password.txt` — What should I do if I forget the LangBot admin password?
- `faq/streaming-long-reply.txt` — Does LangBot support streaming? Will long replies be truncated?
- `faq/supported-models.txt` — Which LLMs does LangBot support? Can I use DeepSeek, Qwen, or Ollama?
- `faq/supported-platforms.txt` — Which chat platforms does LangBot support?
- `faq/system-requirements.txt` — What server specs are required to deploy LangBot?
- `faq/upgrade.txt` — How do I upgrade LangBot? Will upgrading lose data?
- `faq/web-search.txt` — Can LangBot search the web?
- `faq/what-is-langbot.txt` — What is LangBot and what can it do?
- `faq/workflows.txt` — What are LangBot Workflows and what can they do?
- `faq/workspace-assistant.txt` — What is the LangBot Workspace Assistant?

## insight

- `insight/community.txt` — Community Resources
- `insight/data-collection-policy.txt` — Data Collection Policy
- `insight/features.txt` — Features
- `insight/guide.txt` — LangBot Documentation
- `insight/platform-features.txt` — Platform Feature Support
- `insight/troubleshooting.txt` — Troubleshooting

## plugin

- `plugin/certified-plugins.txt` — Certified plugins and shared runtime
- `plugin/compatibility.txt` — System Compatibility
- `plugin/dev/apis/agent-run.txt` — Context APIs
- `plugin/dev/apis/common.txt` — LangBot API
- `plugin/dev/apis/llm-requests.txt` — LLM request configuration
- `plugin/dev/apis/messages.txt` — Message Platform Entities
- `plugin/dev/apis/pipeline-events.txt` — Message Lifecycle Events and APIs
- `plugin/dev/apis/platform.txt` — Platform APIs
- `plugin/dev/apis/tech-details.txt` — Plugin Technical Details
- `plugin/dev/apis/workspace.txt` — Workspace API
- `plugin/dev/basic-info.txt` — Completing Plugin Configuration Information
- `plugin/dev/components/add.txt` — Adding Components
- `plugin/dev/components/command.txt` — Component: Command
- `plugin/dev/components/event-listener.txt` — Component: Event Listener
- `plugin/dev/components/knowledge-engine.txt` — Component: Knowledge Engine
- `plugin/dev/components/knowledge-retriever.txt` — Component: Knowledge Retriever
- `plugin/dev/components/page.txt` — Component: Page
- `plugin/dev/components/parser.txt` — Component: Parser
- `plugin/dev/components/runner.txt` — Component: Runner
- `plugin/dev/components/tool.txt` — Component: Tool
- `plugin/dev/components/webhook.txt` — Component: Webhook
- `plugin/dev/directory-structure.txt` — Plugin Directory Structure
- `plugin/dev/migration.txt` — Migration Guide
- `plugin/dev/permissions.txt` — Plugin permissions
- `plugin/dev/publish/github.txt` — Distribute Plugins via GitHub
- `plugin/dev/publish/market.txt` — Publish to Plugin Marketplace
- `plugin/dev/style.txt` — Code Style Guide
- `plugin/dev/tutor.txt` — Plugin Development Tutorial
- `plugin/plugin-intro.txt` — LangBot Plugins & Extensions

## recipes

- `recipes/claude/dingtalk.txt` — Build a DingTalk AI Bot with Claude
- `recipes/claude/discord.txt` — Build a Discord AI Bot with Claude
- `recipes/claude/kook.txt` — Build a KOOK AI Bot with Claude
- `recipes/claude/lark.txt` — Build a Lark (Feishu) AI Bot with Claude
- `recipes/claude/line.txt` — Build a LINE AI Bot with Claude
- `recipes/claude/mattermost.txt` — Build a Mattermost AI Bot with Claude
- `recipes/claude/qq-official.txt` — Build a QQ Official Bot AI Bot with Claude
- `recipes/claude/slack.txt` — Build a Slack AI Bot with Claude
- `recipes/claude/telegram.txt` — Build a Telegram AI Bot with Claude
- `recipes/claude/web-page.txt` — Build a a website chat widget AI Bot with Claude
- `recipes/claude/wechat-official-account.txt` — Build a WeChat Official Account AI Bot with Claude
- `recipes/claude/wecom.txt` — Build a WeCom (internal app) AI Bot with Claude
- `recipes/claude/wecombot.txt` — Build a WeCom Intelligent Bot AI Bot with Claude
- `recipes/claude/wecomcs.txt` — Build a WeCom Customer Service AI Bot with Claude
- `recipes/coze/dingtalk.txt` — Connect Coze to DingTalk
- `recipes/coze/discord.txt` — Connect Coze to Discord
- `recipes/coze/kook.txt` — Connect Coze to KOOK
- `recipes/coze/lark.txt` — Connect Coze to Lark (Feishu)
- `recipes/coze/line.txt` — Connect Coze to LINE
- `recipes/coze/mattermost.txt` — Connect Coze to Mattermost
- `recipes/coze/qq-official.txt` — Connect Coze to QQ Official Bot
- `recipes/coze/slack.txt` — Connect Coze to Slack
- `recipes/coze/telegram.txt` — Connect Coze to Telegram
- `recipes/coze/web-page.txt` — Connect Coze to a website chat widget
- `recipes/coze/wechat-official-account.txt` — Connect Coze to WeChat Official Account
- `recipes/coze/wecom.txt` — Connect Coze to WeCom (internal app)
- `recipes/coze/wecombot.txt` — Connect Coze to WeCom Intelligent Bot
- `recipes/coze/wecomcs.txt` — Connect Coze to WeCom Customer Service
- `recipes/deepseek/dingtalk.txt` — Build a DingTalk AI Bot with DeepSeek
- `recipes/deepseek/discord.txt` — Build a Discord AI Bot with DeepSeek
- `recipes/deepseek/kook.txt` — Build a KOOK AI Bot with DeepSeek
- `recipes/deepseek/lark.txt` — Build a Lark (Feishu) AI Bot with DeepSeek
- `recipes/deepseek/line.txt` — Build a LINE AI Bot with DeepSeek
- `recipes/deepseek/mattermost.txt` — Build a Mattermost AI Bot with DeepSeek
- `recipes/deepseek/qq-official.txt` — Build a QQ Official Bot AI Bot with DeepSeek
- `recipes/deepseek/slack.txt` — Build a Slack AI Bot with DeepSeek
- `recipes/deepseek/telegram.txt` — Build a Telegram AI Bot with DeepSeek
- `recipes/deepseek/web-page.txt` — Build a a website chat widget AI Bot with DeepSeek
- `recipes/deepseek/wechat-official-account.txt` — Build a WeChat Official Account AI Bot with DeepSeek
- `recipes/deepseek/wecom.txt` — Build a WeCom (internal app) AI Bot with DeepSeek
- `recipes/deepseek/wecombot.txt` — Build a WeCom Intelligent Bot AI Bot with DeepSeek
- `recipes/deepseek/wecomcs.txt` — Build a WeCom Customer Service AI Bot with DeepSeek
- `recipes/dify/dingtalk.txt` — Connect Dify to DingTalk
- `recipes/dify/discord.txt` — Connect Dify to Discord
- `recipes/dify/kook.txt` — Connect Dify to KOOK
- `recipes/dify/lark.txt` — Connect Dify to Lark (Feishu)
- `recipes/dify/line.txt` — Connect Dify to LINE
- `recipes/dify/mattermost.txt` — Connect Dify to Mattermost
- `recipes/dify/qq-official.txt` — Connect Dify to QQ Official Bot
- `recipes/dify/slack.txt` — Connect Dify to Slack
- `recipes/dify/telegram.txt` — Connect Dify to Telegram
- `recipes/dify/web-page.txt` — Connect Dify to a website chat widget
- `recipes/dify/wechat-official-account.txt` — Connect Dify to WeChat Official Account
- `recipes/dify/wecom.txt` — Connect Dify to WeCom (internal app)
- `recipes/dify/wecombot.txt` — Connect Dify to WeCom Intelligent Bot
- `recipes/dify/wecomcs.txt` — Connect Dify to WeCom Customer Service
- `recipes/gemini/dingtalk.txt` — Build a DingTalk AI Bot with Gemini
- `recipes/gemini/discord.txt` — Build a Discord AI Bot with Gemini
- `recipes/gemini/kook.txt` — Build a KOOK AI Bot with Gemini
- `recipes/gemini/lark.txt` — Build a Lark (Feishu) AI Bot with Gemini
- `recipes/gemini/line.txt` — Build a LINE AI Bot with Gemini
- `recipes/gemini/mattermost.txt` — Build a Mattermost AI Bot with Gemini
- `recipes/gemini/qq-official.txt` — Build a QQ Official Bot AI Bot with Gemini
- `recipes/gemini/slack.txt` — Build a Slack AI Bot with Gemini
- `recipes/gemini/telegram.txt` — Build a Telegram AI Bot with Gemini
- `recipes/gemini/web-page.txt` — Build a a website chat widget AI Bot with Gemini
- `recipes/gemini/wechat-official-account.txt` — Build a WeChat Official Account AI Bot with Gemini
- `recipes/gemini/wecom.txt` — Build a WeCom (internal app) AI Bot with Gemini
- `recipes/gemini/wecombot.txt` — Build a WeCom Intelligent Bot AI Bot with Gemini
- `recipes/gemini/wecomcs.txt` — Build a WeCom Customer Service AI Bot with Gemini
- `recipes/index.txt` — Integration Recipes
- `recipes/langflow/dingtalk.txt` — Connect Langflow to DingTalk
- `recipes/langflow/discord.txt` — Connect Langflow to Discord
- `recipes/langflow/kook.txt` — Connect Langflow to KOOK
- `recipes/langflow/lark.txt` — Connect Langflow to Lark (Feishu)
- `recipes/langflow/line.txt` — Connect Langflow to LINE
- `recipes/langflow/mattermost.txt` — Connect Langflow to Mattermost
- `recipes/langflow/qq-official.txt` — Connect Langflow to QQ Official Bot
- `recipes/langflow/slack.txt` — Connect Langflow to Slack
- `recipes/langflow/telegram.txt` — Connect Langflow to Telegram
- `recipes/langflow/web-page.txt` — Connect Langflow to a website chat widget
- `recipes/langflow/wechat-official-account.txt` — Connect Langflow to WeChat Official Account
- `recipes/langflow/wecom.txt` — Connect Langflow to WeCom (internal app)
- `recipes/langflow/wecombot.txt` — Connect Langflow to WeCom Intelligent Bot
- `recipes/langflow/wecomcs.txt` — Connect Langflow to WeCom Customer Service
- `recipes/n8n/dingtalk.txt` — Connect n8n to DingTalk
- `recipes/n8n/discord.txt` — Connect n8n to Discord
- `recipes/n8n/kook.txt` — Connect n8n to KOOK
- `recipes/n8n/lark.txt` — Connect n8n to Lark (Feishu)
- `recipes/n8n/line.txt` — Connect n8n to LINE
- `recipes/n8n/mattermost.txt` — Connect n8n to Mattermost
- `recipes/n8n/qq-official.txt` — Connect n8n to QQ Official Bot
- `recipes/n8n/slack.txt` — Connect n8n to Slack
- `recipes/n8n/telegram.txt` — Connect n8n to Telegram
- `recipes/n8n/web-page.txt` — Connect n8n to a website chat widget
- `recipes/n8n/wechat-official-account.txt` — Connect n8n to WeChat Official Account
- `recipes/n8n/wecom.txt` — Connect n8n to WeCom (internal app)
- `recipes/n8n/wecombot.txt` — Connect n8n to WeCom Intelligent Bot
- `recipes/n8n/wecomcs.txt` — Connect n8n to WeCom Customer Service
- `recipes/ollama/dingtalk.txt` — Build a DingTalk AI Bot with Ollama
- `recipes/ollama/discord.txt` — Build a Discord AI Bot with Ollama
- `recipes/ollama/kook.txt` — Build a KOOK AI Bot with Ollama
- `recipes/ollama/lark.txt` — Build a Lark (Feishu) AI Bot with Ollama
- `recipes/ollama/line.txt` — Build a LINE AI Bot with Ollama
- `recipes/ollama/mattermost.txt` — Build a Mattermost AI Bot with Ollama
- `recipes/ollama/qq-official.txt` — Build a QQ Official Bot AI Bot with Ollama
- `recipes/ollama/slack.txt` — Build a Slack AI Bot with Ollama
- `recipes/ollama/telegram.txt` — Build a Telegram AI Bot with Ollama
- `recipes/ollama/web-page.txt` — Build a a website chat widget AI Bot with Ollama
- `recipes/ollama/wechat-official-account.txt` — Build a WeChat Official Account AI Bot with Ollama
- `recipes/ollama/wecom.txt` — Build a WeCom (internal app) AI Bot with Ollama
- `recipes/ollama/wecombot.txt` — Build a WeCom Intelligent Bot AI Bot with Ollama
- `recipes/ollama/wecomcs.txt` — Build a WeCom Customer Service AI Bot with Ollama
- `recipes/openai/dingtalk.txt` — Build a DingTalk AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/discord.txt` — Build a Discord AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/kook.txt` — Build a KOOK AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/lark.txt` — Build a Lark (Feishu) AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/line.txt` — Build a LINE AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/mattermost.txt` — Build a Mattermost AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/qq-official.txt` — Build a QQ Official Bot AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/slack.txt` — Build a Slack AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/telegram.txt` — Build a Telegram AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/web-page.txt` — Build a a website chat widget AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/wechat-official-account.txt` — Build a WeChat Official Account AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/wecom.txt` — Build a WeCom (internal app) AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/wecombot.txt` — Build a WeCom Intelligent Bot AI Bot with OpenAI (ChatGPT models)
- `recipes/openai/wecomcs.txt` — Build a WeCom Customer Service AI Bot with OpenAI (ChatGPT models)
- `recipes/qwen/dingtalk.txt` — Build a DingTalk AI Bot with Qwen
- `recipes/qwen/discord.txt` — Build a Discord AI Bot with Qwen
- `recipes/qwen/kook.txt` — Build a KOOK AI Bot with Qwen
- `recipes/qwen/lark.txt` — Build a Lark (Feishu) AI Bot with Qwen
- `recipes/qwen/line.txt` — Build a LINE AI Bot with Qwen
- `recipes/qwen/mattermost.txt` — Build a Mattermost AI Bot with Qwen
- `recipes/qwen/qq-official.txt` — Build a QQ Official Bot AI Bot with Qwen
- `recipes/qwen/slack.txt` — Build a Slack AI Bot with Qwen
- `recipes/qwen/telegram.txt` — Build a Telegram AI Bot with Qwen
- `recipes/qwen/web-page.txt` — Build a a website chat widget AI Bot with Qwen
- `recipes/qwen/wechat-official-account.txt` — Build a WeChat Official Account AI Bot with Qwen
- `recipes/qwen/wecom.txt` — Build a WeCom (internal app) AI Bot with Qwen
- `recipes/qwen/wecombot.txt` — Build a WeCom Intelligent Bot AI Bot with Qwen
- `recipes/qwen/wecomcs.txt` — Build a WeCom Customer Service AI Bot with Qwen

## usage

- `usage/knowledge/readme.txt` — Knowledge Base
- `usage/mcp/readme.txt` — MCP Server
- `usage/models/readme.txt` — Models
- `usage/pipelines/coze.txt` — Integrating Coze API
- `usage/pipelines/deerflow.txt` — Using DeerFlow with LangBot
- `usage/pipelines/dify.txt` — Using Dify with LangBot
- `usage/pipelines/katonic.txt` — Using Katonic with LangBot
- `usage/pipelines/langflow.txt` — Using Langflow with LangBot
- `usage/pipelines/n8n.txt` — Using n8n with LangBot
- `usage/pipelines/readme.txt` — Chat
- `usage/pipelines/weknora.txt` — Using WeKnora with LangBot
- `usage/platforms/dingtalk.txt` — DingTalk
- `usage/platforms/discord.txt` — Discord
- `usage/platforms/http-bot.txt` — HTTP Bot
- `usage/platforms/kook.txt` — KOOK
- `usage/platforms/lark.txt` — Feishu
- `usage/platforms/line.txt` — LINE
- `usage/platforms/mattermost.txt` — Mattermost
- `usage/platforms/proactive-messages.txt` — Proactive messages
- `usage/platforms/push-links.txt` — Push links
- `usage/platforms/qq/aiocqhttp/lagrange.txt` — Lagrange
- `usage/platforms/qq/aiocqhttp/llonebot.txt` — LiteLoaderQQNT
- `usage/platforms/qq/aiocqhttp/napcat.txt` — NapCat
- `usage/platforms/qq/official_webhook.txt` — QQ Official Bot API (Webhook)
- `usage/platforms/readme.txt` — Bots
- `usage/platforms/satori/llonebot.txt` — Lucky Lilla Desktop
- `usage/platforms/slack.txt` — Slack
- `usage/platforms/telegram.txt` — Telegram
- `usage/platforms/webpage.txt` — Web Page Bot
- `usage/platforms/wechat/weixin.txt` — Personal WeChat (OpenClaw)
- `usage/platforms/wecom/wecom.txt` — WeCom
- `usage/platforms/wecom/wecombot.txt` — WeCom Intelligent Bot
- `usage/platforms/wecom/wecomcs.txt` — WeCom Customer Service
- `usage/platforms/whatsapp.txt` — WhatsApp
- `usage/platforms/wxoa.txt` — WeChat Official Account
- `usage/platforms/zalo.txt` — Zalo Bot
- `usage/publish.txt` — Publish and share to LangBot Space
- `usage/sandbox/config.txt` — Sandbox Configuration
- `usage/sandbox/readme.txt` — Sandbox
- `usage/sandbox/runtime-relationships.txt` — Runtimes and Extensions
- `usage/skills/readme.txt` — Skills
- `usage/workflows.txt` — Workflows
- `usage/workspace-assistant.txt` — Workspace Assistant

## workshop

- `workshop/302ai-integration.txt` — Integrating Models with 302 AI
- `workshop/impl-platform-adapter.txt` — Implementing a Message Platform Adapter
- `workshop/mcp-details.txt` — MCP Ecosystem Details
- `workshop/network-details.txt` — Network Configuration Details
- `workshop/newapi-integration.txt` — Integrating LangBot with New API
- `workshop/ppio-integration.txt` — Integrating Models with PPIO Cloud API
- `workshop/production/proxy-and-ssl.txt` — Configure HTTP Reverse Proxy or Access LangBot Through Gateway
