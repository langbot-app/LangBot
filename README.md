<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p>Bring AI assistants into Slack, Discord, Telegram, WeChat, QQ, Lark and other chat apps to look after your community, take routine work off your team and answer customer questions. Open source: host it yourself or use it online.</p>

<a href="https://langbot.app">Website</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Docs</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_cloud">Use Online</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_market">Extension Marketplace</a> ｜
<a href="https://langbot.app/en/roadmap">Roadmap</a>

English / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="LangBot web dashboard showing the workflow editor, live debug chat, monitoring, and model settings" width="720"/>
</p>

## What LangBot Can Do

- **Look after your community**: Answer questions, join discussions and help keep order in Discord, Telegram or QQ groups. When new members ask where to begin, the bot replies using your community docs. See [deploy a multi-platform AI bot in 5 minutes](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) and [connect DeepSeek to WeChat, Discord, and Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Help your team**: Connect to Slack, Lark, DingTalk or WeCom so teammates can search internal docs, summarize discussions or handle routine requests inside chat. Already built an agent in Dify? Connect it straight to your channels by following [run a Dify Agent in Discord, Telegram, and Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **Automate routine tasks**: Run scheduled reminders, event sign-ups and alert forwarding as workflows triggered by time or platform events. You can connect existing n8n flows or build steps on LangBot's visual canvas; see [build an n8n-powered chatbot](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Answer customer questions**: Put your product guides, FAQs and pricing into a knowledge base so the bot answers common questions in WeCom customer service or a WeChat Official Account.

---

## Quick Start

Getting started takes three steps: pick a chat app, choose an AI, and send a test message.

### LangBot Cloud (Recommended)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_cloud)

No code to write and no server to rent. The free tier includes LangBot Models so you do not need your own API key, and platforms like QQ connect with a QR scan.

### Desktop App (macOS / Windows)

On macOS or Windows, we recommend the [desktop app](https://langbot.app/en/desktop). Download the installer, open it, and LangBot is running. You do not need to install Python or Docker, and you start, stop and upgrade LangBot from the launcher. It is currently in beta.

The desktop app only runs while your computer is on. For a bot that stays online around the clock, use LangBot Cloud above or deploy to a server with the options below.

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot Desktop launcher next to the LangBot quick start window" width="720"/>
</p>

### One-Line Self-Hosting

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

This installs [lbctl](https://github.com/langbot-app/langbot-cli), the LangBot CLI, and starts LangBot natively (Python is set up automatically) or with Docker. No admin rights are required. When it finishes, open `http://localhost:5300`. Run `lbctl upgrade` whenever you want to update.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

Use `--profile all` instead to include the HTML renderer.

### More Deployment Options

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

See the docs for [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Manual](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Stay Updated

Click Star and Watch in the top-right corner of the [repository](https://github.com/langbot-app/LangBot) to follow new releases and updates.

![star gif](https://langbot.app/star.gif)

---

## Supported Chat Apps

### Officially Maintained

| Platform | Notes |
|---|---|
| Discord | Official support |
| Telegram | Official support |
| Slack | Official support |
| LINE | Official support |
| QQ | Personal account and Official Bot (channels, DMs, group chats) |
| WeChat | Personal WeChat and Official Account |
| WeCom | App messages, Customer Service, AI Bot |
| Lark | Official support |
| DingTalk | Official support |

### Community Maintained

These adapters are maintained by the community and sit outside official testing coverage:

- **KOOK**
- **Matrix** (can bridge to Signal, WhatsApp and more)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

For per-platform details such as streaming and media support, see [Platform Features](https://langbot.app/docs/en/insight/platform-features).

---

## Supported AI Models and Tools

Connect major cloud models including OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot and xAI, or run local models through Ollama and LM Studio. You can also plug in existing apps from Dify, Coze, n8n and Langflow, and connect external tools over MCP.

See the full list of supported providers in the [documentation](https://langbot.app/docs/en/insight/features).

---

## Capabilities

- **In the chat apps people already use**: Nobody has to switch tools or install a new app, and you manage all chat apps from one dashboard.
- **Works with the AI you already have**: Choose a model directly, connect an existing Dify, Coze or n8n app, or load your own documents into a knowledge base.
- **Workflows for repeatable tasks**: Tell the Workspace assistant what you want to automate, and it builds the flow on the canvas, runs a test and enables it after you confirm.

Conversations support multi-turn context, tool calling, images and files, streaming responses and an isolated code sandbox. You manage bots, processors (Chat / Agent / Workflow) and knowledge bases from the web dashboard without editing config files by hand, and invite teammates to collaborate. To add more capabilities, install plugins, MCP servers and Skills from the [extension marketplace](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_market), or write your own plugin. More details are in [Features](https://langbot.app/docs/en/insight/features).

### Built for Business and Team Operations

- **Reliable runtime**: Exception handling, rate limiting, access control and sensitive-word filtering.
- **Observability**: Message history, model call logs, usage and success-rate monitoring, and alerts.
- **Role-based collaboration**: Multi-user workspaces with fixed roles (configuration, daily operations, read-only) and member invitations, so nobody has to share an admin password.
- **Data export**: Authorized members can export message records, model call logs and user feedback to CSV.
- **License and support**: Source code is available under the [LangBot Community License](LICENSE), based on Apache 2.0. Commercial use is allowed; serving more than 5 commercial customers requires written authorization. Enterprise support is available when your team needs direct backing.

---

## Let AI Agents Deploy and Manage LangBot

If you use coding agents such as Claude Code, Codex or Cursor, copy this prompt so the agent can install, configure and verify LangBot for you:

```text
Read https://langbot.app/llms.txt first and follow its official guidance to help me deploy and use LangBot, install the LangBot CLI, and configure and manage my instance with the CLI. Adapt to my goals and environment, reuse an existing instance when possible, and verify a real message and reply on my target chat app. Reply in English.
```

The repository and tooling also expose structured interfaces for agents:

- **Built-in MCP Server**: Exposes an `/mcp` endpoint authenticated with an API key (configured under **API & MCP** in the web dashboard) for managing bots, processors, plugins and models.
- **CLI (`lbctl`)**: The standalone [LangBot CLI](https://github.com/langbot-app/langbot-cli) lets agents operate a running instance from the terminal through the Service API.
- **In-repo `skills/`**: The [`skills/`](skills/) directory covers plugin development, core development, end-to-end testing, deployment and MCP usage.
- **`AGENTS.md`**: Ships in the repository ([`AGENTS.md`](AGENTS.md)) with architecture notes and development conventions.
- **`llms.txt`**: Machine-readable instructions for AI agents at `https://langbot.app/llms.txt`.
- **LangBot Space MCP Server**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_space) provides an MCP server (authenticated with a Personal Access Token) so agents can search and inspect plugins, MCP servers and Skills in the extension marketplace.

---

## Community

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Discord Community](https://discord.gg/wdNEHETs87)

---

## Contributors

Thanks to all [contributors](https://github.com/langbot-app/LangBot/graphs/contributors) who have helped make LangBot better:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Documentation source](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## Sponsor

If LangBot is useful to you, please consider sponsoring the project. Your support helps fund its ongoing development and maintenance:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)

<!--
## For Code Agents

If you're a code agent based on LLM, you should read [AGENTS.md](AGENTS.md) to understand the project structure and development process before you start any development.
-->
