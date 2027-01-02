<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>讓 AI 在對話裡幹活</strong></p>

<p>把 AI 助手接進微信、QQ、飛書、釘釘、Slack、Discord 等聊天軟體，幫你照看社群、分擔團隊雜事、回答客戶問題。開源，可以自己部署，也可以直接線上使用。</p>

<a href="https://langbot.app">官網</a> ｜
<a href="https://langbot.app/docs/zh/insight/guide">文件</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_tw_cloud">線上使用</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_tw_market">擴充市場</a> ｜
<a href="https://langbot.app/zh/roadmap">路線圖</a>

[English](README.md) / [简体中文](README_CN.md) / 繁體中文 / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![QQ Group](https://img.shields.io/badge/%E7%A4%BE%E5%8C%BAQQ%E7%BE%A4-1030838208-blue)](https://qm.qq.com/q/IrlV8QFacU)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview-zh.png" alt="LangBot Web 管理後台，包含工作流畫布、模型設定、監控統計和對話除錯" width="720"/>
</p>

## 能幫你做什麼

- **照看社群**：在 QQ 群、微信群或 Discord 裡自動答疑、接話、提醒群規。新成員進來不知道怎麼上手時，它也能依照群裡的資料直接回答。可以參考[5 分鐘部署多平台 AI 機器人](https://langbot.app/zh/blog/deploy-ai-bot-in-5-minutes/)和[將 DeepSeek 接入微信、企業微信與 Discord](https://langbot.app/zh/blog/connect-deepseek-to-wechat/)。
- **團隊助手**：接進飛書、釘釘、企業微信或 Slack，幫同事查內部文件、整理會議內容或處理日常事務。如果團隊已經在 Dify 裡搭好 Agent，也可以直接接到聊天群裡用，見[讓 Dify Agent 跑在 Discord、Telegram 和 Slack 上](https://langbot.app/zh/blog/dify-agent-discord-telegram-slack/)。
- **自動處理**：把定時提醒、報名登記、告警轉發這類重複操作做成工作流，到點或收到事件就自動執行。可以直接連既有的 n8n 流程，也可以在畫布上新建，見[用 n8n 建構多平台 AI 聊天機器人](https://langbot.app/zh/blog/n8n-multi-platform-ai-chatbot/)。
- **回答客戶問題**：把產品手冊、常見問題和價格表放進知識庫，機器人在企業微信客服或微信公眾號裡回答價格、功能和常見問題。

---

## 快速開始

上手只要三步：選一個聊天軟體，選一個 AI，發一則訊息試試。

### 線上使用（推薦）

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tw_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tw_cloud)

不用寫程式，也不用自己買伺服器。免費版可以直接使用 LangBot Models，不需要自己準備模型 API Key，QQ 等平台掃碼就能綁定。

### 桌面版（macOS / Windows）

用 macOS 或 Windows 的話，推薦直接安裝[桌面版](https://langbot.app/zh/desktop)。下載安裝檔，點一下就能跑起 LangBot，不用安裝 Python 和 Docker，啟動、停止和升級都在啟動器裡操作。目前是 Beta 版。

桌面版只在這台電腦開機時執行。機器人需要全天在線的話，用上面的線上版，或者按下面的方式部署到伺服器。

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot 桌面版啟動器和 LangBot 快速開始視窗" width="720"/>
</p>

### 一行指令自行部署

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

這條指令會安裝命令列工具 [lbctl](https://github.com/langbot-app/langbot-cli)，並啟動 LangBot。預設採用原生方式部署，會自動準備好 Python，也可以選 Docker，全程不需要管理員權限。完成後開啟 `http://localhost:5300`，之後執行 `lbctl upgrade` 就能升級。

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

若需要 HTML 算圖服務，請改用 `--profile all`。

### 更多部署方式

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.cn/products/app-store/langbot?utm_source=partner-langbot&utm_medium=referral&utm_campaign=202612-langbot-template&utm_content=readme-badge)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

其他方式見文件： [Docker](https://langbot.app/docs/zh/deploy/langbot/docker) · [手動部署](https://langbot.app/docs/zh/deploy/langbot/manual) · [寶塔面板](https://langbot.app/docs/zh/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/zh/deploy/langbot/kubernetes) · [飛牛 fnOS](https://langbot.app/docs/zh/deploy/langbot/one-click/fnos)

---

## 保持更新

點擊[倉庫首頁](https://github.com/langbot-app/LangBot)右上角的 Star 和 Watch，有新版本和重要更新時就能收到通知。

![star gif](https://langbot.app/star.gif)

---

## 支援的聊天軟體

### 官方維護

| 平台 | 說明 |
|---|---|
| QQ | 個人號、官方機器人（頻道、私聊、群聊） |
| 微信 | 個人微信、微信公眾號 |
| 企業微信 | 應用訊息、對外客服、智慧機器人 |
| 飛書 | 官方支援 |
| 釘釘 | 官方支援 |
| Discord | 官方支援 |
| Telegram | 官方支援 |
| Slack | 官方支援 |
| LINE | 官方支援 |

### 社群維護

以下適配器由社群維護，不在官方測試範圍內：

- **KOOK**
- **Matrix**（可橋接 Signal、WhatsApp 等平台）
- **Mattermost**
- **Satori**
- **WhatsApp**（Business Cloud API）
- **Zalo**（Zalo Bot API）

各平台具體支援的訊息類型和互動細節，見[完整平台說明](https://langbot.app/docs/zh/insight/platform-features)。

---

## 能接哪些 AI

LangBot 可以接入 OpenAI、Anthropic Claude、Google Gemini、DeepSeek、通義千問 / 阿里雲百煉、智譜、Moonshot、xAI 等主流模型，也支援用 Ollama 和 LM Studio 執行本機模型。如果你已經在 Dify、Coze、n8n、Langflow 等工具裡搭好了應用或流程，可以直接接進來，也能透過 MCP 接入外部工具。

完整的供應商列表見[文件](https://langbot.app/docs/zh/insight/features)。

---

## 能力一覽

- **就在大家已經在用的聊天軟體裡**：不用讓成員換工具，也不用裝新 App，在一個後台裡就能管理所有聊天軟體上的機器人。
- **接上你已經在用的 AI**：模型可以直接選，Dify、Coze、n8n 裡搭好的應用也能接進來；把文件匯入知識庫後，機器人就能依照你的資料回答。
- **固定的活交給工作流**：在工作區裡說一句需求，工作區助手會在畫布上把流程搭好並試跑，你確認後再啟用。

對話能力支援多輪上下文、工具呼叫、收發圖片和檔案、串流輸出，以及隔離的程式碼沙箱。所有機器人、處理器（聊天 / Agent / 工作流）和知識庫都在 Web 管理後台操作，不用手寫設定檔，也可以多人協作管理。需要更多能力時，可以從[擴充市場](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tw_market)安裝外掛、MCP 工具和 Skills，或者自己開發外掛。詳細說明見[特性文件](https://langbot.app/docs/zh/insight/features)。

### 用在正式業務

- **穩定執行**：支援例外處理、限速、存取控制和敏感詞過濾。
- **可觀測**：記錄訊息對話和模型呼叫日誌，提供用量與成功率監控和告警。
- **分角色協作**：支援多人工作區，按設定、日常營運、唯讀等固定角色邀請成員，不用到處共享管理員密碼。
- **資料匯出**：有權限的成員可以把訊息記錄、呼叫日誌和使用者回饋匯出為 CSV 檔案。
- **授權與支援**：採用基於 Apache 2.0 的 [LangBot 社群授權條款](LICENSE)，允許商用；為超過 5 家商業客戶提供服務需取得書面授權。需要官方配合時，也提供企業支援服務。

---

## 讓 AI 幫你部署和使用

如果你用 Claude Code、Codex、Cursor 這類 AI 程式設計助手，把下面這段提示詞直接發給它，它會替你完成安裝、設定和真實訊息驗證：

```text
請先閱讀 https://langbot.app/llms.txt ，依照其中的官方指引幫助我部署和使用 LangBot，安裝 LangBot CLI，並透過 CLI 設定和管理實例。結合我的目標和環境執行，優先重用既有實例，最後驗證目標聊天平台上的真實訊息回覆。請用繁體中文與我溝通。
```

倉庫和工具鏈也為 AI 助手做好了配套：

- **內建 MCP Server**：端點為 `/mcp`，採用 API Key 驗證，在 Web 後台的「API 與 MCP」頁面設定，可用於管理機器人、處理器、外掛和模型。
- **命令列工具 `lbctl`**：獨立的 [LangBot CLI](https://github.com/langbot-app/langbot-cli)，讓 Agent 在終端機透過 Service API 管理執行中的實例。
- **倉庫內 `skills/`**：[`skills/`](skills/) 目錄存放了外掛開發、核心開發、端對端測試、部署以及操作 MCP Server 的指南。
- **`AGENTS.md`**：倉庫根目錄提供 [`AGENTS.md`](AGENTS.md)，說明程式碼結構和開發約定。
- **`llms.txt`**：官網發布了給 AI 助手的指引檔案（`https://langbot.app/llms.txt`）。
- **LangBot Space MCP Server**：[LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_tw_space) 提供 MCP Server，使用 Personal Access Token 驗證，方便搜尋和查看擴充市場裡的外掛、MCP 和 Skills。

---

## 社群

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)
[![QQ Group](https://img.shields.io/badge/%E7%A4%BE%E5%8C%BAQQ%E7%BE%A4-1030838208-blue)](https://qm.qq.com/q/IrlV8QFacU)

- [Discord 社群](https://discord.gg/wdNEHETs87)
- [QQ 社群 1030838208](https://qm.qq.com/q/IrlV8QFacU)

---

## 貢獻者

感謝所有[貢獻者](https://github.com/langbot-app/LangBot/graphs/contributors)對 LangBot 的幫助：

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[文件原始碼](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## 贊助

如果 LangBot 對你有幫助，歡迎贊助專案，支持 LangBot 的持續開發與維護：

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [愛發電](https://ifdian.net/a/langbot)
