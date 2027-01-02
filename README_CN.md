<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-zh.png" width="100%" alt="LangBot — 让 AI 在对话里干活"></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-zh.png" width="100%" alt="LangBot — 让 AI 在对话里干活"></a>
</h1>

<div align="center">

<p>把 AI 助手接进微信、QQ、飞书、钉钉、Slack、Discord 等聊天软件，帮你照看社群、分担团队杂事、回答客户问题。开源，可以自己部署，也可以直接在线用。</p>

<a href="https://langbot.app">官网</a> ｜
<a href="https://langbot.app/docs/zh/insight/guide">文档</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_cn_cloud">在线使用</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_cn_market">扩展市场</a> ｜
<a href="https://langbot.app/zh/roadmap">路线图</a>

[English](README.md) / 简体中文 / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![QQ Group](https://img.shields.io/badge/%E7%A4%BE%E5%8C%BAQQ%E7%BE%A4-1030838208-blue)](https://qm.qq.com/q/IrlV8QFacU)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)
[![star](https://gitcode.com/RockChinQ/LangBot/star/badge.svg)](https://gitcode.com/RockChinQ/LangBot)

<div>
  <a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>
  <a href="https://hellogithub.com/repository/langbot-app/LangBot" target="_blank"><img src="https://abroad.hellogithub.com/v1/widgets/recommend.svg?rid=5ce8ae2aa4f74316bf393b57b952433c&claim_uid=gtmc6YWjMZkT21R" alt="Featured｜HelloGitHub" style="width: 250px; height: 54px;" width="250" height="54" /></a>
</div>

</div>

---

<p align="center">
<img src="res/langbot-overview-zh.png" alt="LangBot Web 管理后台，包含工作流画布、模型配置、监控统计和对话调试" width="720"/>
</p>

## 能帮你做什么

- **照看社群**：在 QQ 群、微信群或 Discord 里自动答疑、接话、提醒群规。新成员进来不知道怎么上手时，它也能按群里的资料直接回答。可以参考[5 分钟部署多平台 AI 机器人](https://langbot.app/zh/blog/deploy-ai-bot-in-5-minutes/)和[将 DeepSeek 接入微信、企业微信与 Discord](https://langbot.app/zh/blog/connect-deepseek-to-wechat/)。
- **团队助手**：接进飞书、钉钉、企业微信或 Slack，帮同事查内部文档、整理会议内容或处理日常事务。如果团队已经在 Dify 里搭好 Agent，也可以直接接到聊天群里用，见[让 Dify Agent 跑在 Discord、Telegram 和 Slack 上](https://langbot.app/zh/blog/dify-agent-discord-telegram-slack/)。
- **自动处理**：把定时提醒、报名登记、告警转发这类重复操作做成工作流，到点或收到事件就自动跑。可以直接连已有的 n8n 流程，也可以在画布上新建，见[用 n8n 构建多平台 AI 聊天机器人](https://langbot.app/zh/blog/n8n-multi-platform-ai-chatbot/)。
- **回答客户问题**：把产品手册、常见问题和价格表放进知识库，机器人在微信公众号或企微客服里回答价格、功能和常见问题。

---

## 快速开始

上手只要三步：选一个聊天软件，选一个 AI，发条消息试试。

### 在线使用（推荐）

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_cn_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_cn_cloud)

不用写代码，也不用自己买服务器。免费版可以直接用 LangBot Models，不需要自己准备模型 API Key，QQ 等平台扫码就能绑定。

### 桌面版（macOS / Windows）

用 macOS 或 Windows 的话，推荐直接装[桌面版](https://langbot.app/zh/desktop)。下载安装包，点一下就能跑起 LangBot，不用装 Python 和 Docker，启动、停止和升级都在启动器里操作。目前是 Beta 版。

桌面版只在这台电脑开机时运行。机器人需要全天在线的话，用上面的在线版，或者按下面的方式部署到服务器。

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot 桌面版启动器和 LangBot 快速开始窗口" width="720"/>
</p>

### 一行命令自部署

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

这条命令会安装命令行工具 [lbctl](https://github.com/langbot-app/langbot-cli)，并拉起 LangBot。默认采用原生方式部署，会自动准备好 Python，也可以选 Docker，全程不需要管理员权限。完成后打开 `http://localhost:5300`，之后运行 `lbctl upgrade` 就能升级。

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

需要 HTML 渲染服务时，请改用 `--profile all`。

### 更多部署方式

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.cn/products/app-store/langbot?utm_source=partner-langbot&utm_medium=referral&utm_campaign=202612-langbot-template&utm_content=readme-badge)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

其他方式见文档：[Docker](https://langbot.app/docs/zh/deploy/langbot/docker) · [手动部署](https://langbot.app/docs/zh/deploy/langbot/manual) · [宝塔面板](https://langbot.app/docs/zh/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/zh/deploy/langbot/kubernetes) · [飞牛 fnOS](https://langbot.app/docs/zh/deploy/langbot/one-click/fnos)

---

## 保持更新

点击[仓库首页](https://github.com/langbot-app/LangBot)右上角的 Star 和 Watch，有新版本和重要更新时就能收到通知。

![star gif](https://langbot.app/star.gif)

---

## 支持的聊天软件

### 官方维护

| 平台 | 说明 |
|---|---|
| QQ | 个人号、官方机器人（频道、私聊、群聊） |
| 微信 | 个人微信、微信公众号 |
| 企业微信 | 应用消息、对外客服、智能机器人 |
| 飞书 | 官方支持 |
| 钉钉 | 官方支持 |
| Discord | 官方支持 |
| Telegram | 官方支持 |
| Slack | 官方支持 |
| LINE | 官方支持 |

### 社区维护

以下适配器由社区维护，不在官方测试范围内：

- **KOOK**
- **Matrix**（可桥接 Signal、WhatsApp 等平台）
- **Mattermost**
- **Satori**
- **WhatsApp**（Business Cloud API）
- **Zalo**（Zalo Bot API）

各平台具体支持的消息类型和交互细节，见[完整平台说明](https://langbot.app/docs/zh/insight/platform-features)。

---

## 能接哪些 AI

LangBot 可以接入 OpenAI、Anthropic Claude、Google Gemini、DeepSeek、通义千问 / 阿里云百炼、智谱、Moonshot、xAI 等主流模型，也支持用 Ollama 和 LM Studio 跑本地模型。如果你已经在 Dify、Coze、n8n、Langflow 等工具里搭好了应用或流程，可以直接接进来，也能通过 MCP 接入外部工具。

完整的供应商列表见[文档](https://langbot.app/docs/zh/insight/features)。

---

## 能力一览

- **就在大家已经在用的聊天软件里**：不用让成员换工具，也不用装新 App，在一个后台里就能管理所有聊天软件上的机器人。
- **接上你已经在用的 AI**：模型可以直接选，Dify、Coze、n8n 里搭好的应用也能接进来；把文档导入知识库后，机器人就能按你的资料回答。
- **固定的活交给工作流**：在工作区里说一句需求，工作区助手会在画布上把流程搭好并试跑，你确认后再启用。

对话能力支持多轮上下文、工具调用、收发图片和文件、流式输出，以及隔离的代码沙箱。所有机器人、处理器（聊天 / Agent / 工作流）和知识库都在 Web 管理后台操作，不用手写配置文件，也可以多人协作管理。需要更多能力时，可以从[扩展市场](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_cn_market)安装插件、MCP 工具和 Skills，或者自己开发插件。详细说明见[特性文档](https://langbot.app/docs/zh/insight/features)。

### 用在正式业务

- **稳定运行**：支持异常处理、限速、访问控制和敏感词过滤。
- **可观测**：记录消息对话和模型调用日志，提供用量与成功率监控和告警。
- **分角色协作**：支持多人工作区，按配置、日常运营、只读等固定角色邀请成员，不用到处共享管理员密码。
- **数据导出**：有权限的成员可以把消息记录、调用日志和用户反馈导出为 CSV 文件。
- **许可与支持**：采用基于 Apache 2.0 的 [LangBot 社区许可证](LICENSE)，允许商用；为超过 5 家商业客户提供服务需取得书面授权。需要官方配合时，也提供企业支持服务。

---

## 让 AI 帮你部署和使用

如果你用 Claude Code、Codex、Cursor 这类 AI 编程助手，把下面这段提示词直接发给它，它会替你完成安装、配置和真实消息验证：

```text
请先阅读 https://langbot.app/llms.txt ，按照其中的官方指引帮助我部署和使用 LangBot，安装 LangBot CLI，并通过 CLI 配置和管理实例。结合我的目标和环境执行，优先复用已有实例，最后验证目标聊天平台上的真实消息回复。请用中文与我沟通。
```

仓库和工具链也已经为 AI 助手做好了配套：

- 内置 MCP Server：端点为 `/mcp`，采用 API Key 鉴权，在 Web 后台的「API 与 MCP」页面配置，可用于管理机器人、处理器、插件和模型。
- 命令行工具 `lbctl`：独立的 [LangBot CLI](https://github.com/langbot-app/langbot-cli)，让 Agent 在终端通过 Service API 管理运行中的实例。
- 仓库内 `skills/`：[`skills/`](skills/) 目录存放了插件开发、核心开发、端到端测试、部署以及操作 MCP Server 的指南。
- `AGENTS.md`：仓库根目录提供 [`AGENTS.md`](AGENTS.md)，说明代码结构和开发约定。
- `llms.txt`：官网发布了面向 AI 助手的指引文件（`https://langbot.app/llms.txt`）。
- LangBot Space MCP Server：[LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_cn_space) 提供 MCP Server，使用 Personal Access Token 鉴权，方便搜索和查看扩展市场里的插件、MCP 和 Skills。

---

## 社区

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)
[![QQ Group](https://img.shields.io/badge/%E7%A4%BE%E5%8C%BAQQ%E7%BE%A4-1030838208-blue)](https://qm.qq.com/q/IrlV8QFacU)

- [Discord 社区](https://discord.gg/wdNEHETs87)
- [QQ 社区群 1030838208](https://qm.qq.com/q/IrlV8QFacU)

---

## 贡献者

感谢所有[贡献者](https://github.com/langbot-app/LangBot/graphs/contributors)对 LangBot 的帮助：

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[文档源码](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## 赞助

如果 LangBot 对你有帮助，欢迎赞助项目，支持 LangBot 的持续开发与维护：

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [爱发电](https://ifdian.net/a/langbot)

<!--
## For Code Agents

If you're a code agent based on LLM, you should read [AGENTS.md](AGENTS.md) to understand the project structure and development process before you start any development.
-->
