<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>채팅 안에서 일하는 AI 에이전트</strong></p>

<p>Slack, Discord, Telegram, LINE, WeChat, QQ, Lark 등 채팅 앱에 AI 어시스턴트를 붙여 커뮤니티를 돌보고, 팀의 반복 업무를 덜고, 고객 질문에 답하게 하세요. 오픈소스이며 직접 설치하거나 온라인으로 바로 쓸 수 있습니다.</p>

<a href="https://langbot.app">웹사이트</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">문서</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_ko_cloud">온라인으로 사용</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_ko_market">확장 마켓</a> ｜
<a href="https://langbot.app/en/roadmap">로드맵</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / 한국어 / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="워크플로 캔버스, 디버그 채팅, 모니터링, 모델 설정이 있는 LangBot 웹 대시보드" width="720"/>
</p>

## LangBot으로 할 수 있는 일

- **커뮤니티 돌보기**: Discord, Telegram, QQ 그룹에서 질문에 답하고 대화에 참여하며 규칙을 안내합니다. 새로 들어온 사람이 어디서부터 시작해야 하는지 물으면 커뮤니티 자료를 바탕으로 답합니다. [5분 만에 멀티 플랫폼 AI 봇 배포하기](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/)와 [DeepSeek를 WeChat, Discord, Telegram에 연결하기](https://langbot.app/en/blog/connect-deepseek-to-wechat/)를 참고하세요.
- **팀 어시스턴트**: Slack, Lark, DingTalk, WeCom에 연결하면 동료들이 채팅 안에서 사내 문서를 찾고, 논의를 요약하고, 일상적인 요청을 처리할 수 있습니다. Dify로 만든 에이전트가 있다면 그대로 채널에 연결하세요. [Dify 에이전트를 Discord, Telegram, Slack에서 실행하기](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/)를 참고하세요.
- **반복 업무 자동화**: 정기 알림, 참가 신청, 알림 전달 같은 반복 작업을 워크플로로 만들어 정해진 시간이나 이벤트에 맞춰 자동으로 실행합니다. 기존 n8n 플로를 연결하거나 LangBot 캔버스에서 새로 만들 수 있습니다. [n8n으로 챗봇 만들기](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/)를 참고하세요.
- **고객 질문에 답하기**: 제품 안내서, 자주 묻는 질문, 가격표를 지식 베이스에 넣어 두면 WeCom 고객 서비스나 WeChat 공식 계정에서 흔한 질문에 답합니다.

---

## 빠른 시작

시작은 세 단계면 됩니다. 채팅 앱을 고르고, AI를 고르고, 테스트 메시지를 보내 보세요.

### LangBot Cloud (추천)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ko_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ko_cloud)

코드를 쓸 필요도, 서버를 빌릴 필요도 없습니다. 무료 플랜에 LangBot Models가 포함되어 있어 모델 API 키가 따로 필요 없고, QQ 같은 플랫폼은 QR 코드만 스캔하면 연결됩니다.

### 데스크톱 앱 (macOS / Windows)

macOS나 Windows를 쓴다면 [데스크톱 앱](https://langbot.app/en/desktop)을 추천합니다. 설치 파일을 내려받아 실행하면 LangBot이 바로 실행됩니다. Python이나 Docker를 설치할 필요가 없고, 시작, 중지, 업그레이드는 런처에서 합니다. 지금은 베타 버전입니다.

데스크톱 앱은 컴퓨터가 켜져 있는 동안에만 실행됩니다. 봇이 항상 온라인이어야 한다면 위의 LangBot Cloud를 쓰거나 아래 방법으로 서버에 배포하세요.

<p align="center">
<img src="res/langbot-desktop.png" alt="LangBot 데스크톱 런처와 LangBot 빠른 시작 창" width="720"/>
</p>

### 명령 한 줄로 직접 설치

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

이 명령은 LangBot CLI인 [lbctl](https://github.com/langbot-app/langbot-cli)을 설치하고 LangBot을 네이티브 방식(Python 자동 준비) 또는 Docker로 실행합니다. 관리자 권한은 필요 없습니다. 설치가 끝나면 `http://localhost:5300`을 열고, 업데이트할 때는 `lbctl upgrade`를 실행하세요.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

HTML 렌더링 서비스도 시작하려면 `--profile all`을 사용하세요.

### 다른 배포 방법

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

자세한 내용은 문서를 참고하세요: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [수동 설치](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## 소식 받기

[저장소](https://github.com/langbot-app/LangBot) 오른쪽 위의 Star와 Watch를 누르면 새 릴리스와 업데이트 소식을 받을 수 있습니다.

![star gif](https://langbot.app/star.gif)

---

## 지원하는 채팅 앱

### 공식 유지보수

| 플랫폼 | 비고 |
|---|---|
| Discord | 공식 지원 |
| Telegram | 공식 지원 |
| Slack | 공식 지원 |
| LINE | 공식 지원 |
| QQ | 개인 계정, 공식 봇(채널, DM, 그룹) |
| WeChat | 개인 WeChat, 공식 계정 |
| WeCom | 앱 메시지, 고객 서비스, AI 봇 |
| Lark | 공식 지원 |
| DingTalk | 공식 지원 |

### 커뮤니티 유지보수

아래 어댑터는 커뮤니티가 유지보수하며 공식 테스트 대상이 아닙니다:

- **KOOK**
- **Matrix** (Signal, WhatsApp 등과 브리지 가능)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

플랫폼별 세부 지원 내용은 [플랫폼별 기능](https://langbot.app/docs/en/insight/platform-features)을 참고하세요.

---

## 연결할 수 있는 AI

OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot, xAI 같은 주요 클라우드 모델에 연결하거나, Ollama와 LM Studio로 로컬 모델을 실행할 수 있습니다. Dify, Coze, n8n, Langflow로 만든 앱도 그대로 연결하고, MCP로 외부 도구도 쓸 수 있습니다.

지원 공급자 전체 목록은 [문서](https://langbot.app/docs/en/insight/features)에 있습니다.

---

## 기능 한눈에 보기

- **이미 쓰고 있는 채팅 앱 안에서**: 도구를 바꾸거나 새 앱을 설치할 필요가 없고, 모든 채팅 앱의 봇을 하나의 대시보드에서 관리합니다.
- **이미 쓰고 있는 AI 그대로**: 모델을 고르거나, 기존 Dify, Coze, n8n 앱을 연결하거나, 내 문서를 지식 베이스에 넣으면 됩니다.
- **반복 작업은 워크플로로**: 워크스페이스 어시스턴트에게 자동화하고 싶은 일을 말하면 캔버스에 플로를 만들고 테스트한 뒤, 확인을 받아 활성화합니다.

대화는 여러 턴의 맥락, 도구 호출, 이미지와 파일, 스트리밍 응답, 격리된 코드 샌드박스를 지원합니다. 봇, 프로세서(채팅 / 에이전트 / 워크플로), 지식 베이스는 모두 웹 대시보드에서 관리하므로 설정 파일을 직접 쓸 필요가 없고, 팀원을 초대해 함께 관리할 수 있습니다. 더 필요한 기능은 [확장 마켓](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ko_market)에서 플러그인, MCP 서버, Skills를 설치하거나 직접 플러그인을 만들 수 있습니다. 자세한 내용은 [기능 문서](https://langbot.app/docs/en/insight/features)를 참고하세요.

### 실제 업무와 팀 운영을 위한 기능

- **안정적인 운영**: 예외 처리, 속도 제한, 접근 제어, 금칙어 필터링.
- **관측 가능성**: 메시지 기록, 모델 호출 로그, 사용량과 성공률 모니터링, 알림.
- **역할별 협업**: 고정 역할(설정, 일상 운영, 읽기 전용)과 멤버 초대를 지원하는 다중 사용자 워크스페이스. 관리자 비밀번호를 공유할 필요가 없습니다.
- **데이터 내보내기**: 권한이 있는 멤버는 메시지 기록, 모델 호출 로그, 사용자 피드백을 CSV로 내보낼 수 있습니다.
- **라이선스와 지원**: Apache 2.0 기반의 [LangBot 커뮤니티 라이선스](LICENSE)로 상업적 사용이 가능합니다. 5곳을 초과하는 상업 고객에게 서비스를 제공하려면 서면 허가가 필요합니다. 필요하면 기업 지원 서비스도 이용할 수 있습니다.

---

## AI 에이전트에게 배포와 관리를 맡기기

Claude Code, Codex, Cursor 같은 코딩 에이전트를 쓴다면 아래 프롬프트를 복사해 주세요. 설치, 설정, 실제 메시지 확인까지 대신 진행합니다:

```text
먼저 https://langbot.app/llms.txt 를 읽고, 그 공식 안내에 따라 LangBot 배포와 사용을 도와주세요. LangBot CLI를 설치하고 CLI로 인스턴스를 설정하고 관리해 주세요. 내 목표와 환경에 맞춰 진행하고, 기존 인스턴스가 있으면 다시 사용하고, 마지막으로 대상 채팅 앱에서 실제 메시지와 답장을 확인해 주세요. 한국어로 답해 주세요.
```

저장소와 도구도 에이전트가 쓰기 좋게 준비되어 있습니다:

- **내장 MCP Server**: API 키로 인증하는 `/mcp` 엔드포인트입니다(웹 대시보드의 **API & MCP**에서 설정). 봇, 프로세서, 플러그인, 모델을 관리할 수 있습니다.
- **CLI (`lbctl`)**: 독립 실행형 [LangBot CLI](https://github.com/langbot-app/langbot-cli)로 에이전트가 터미널에서 Service API를 통해 실행 중인 인스턴스를 다룹니다.
- **저장소의 `skills/`**: [`skills/`](skills/) 디렉터리에 플러그인 개발, 코어 개발, E2E 테스트, 배포, MCP 사용 가이드가 있습니다.
- **`AGENTS.md`**: 저장소에 포함된 [`AGENTS.md`](AGENTS.md)에 구조와 개발 규칙이 정리되어 있습니다.
- **`llms.txt`**: AI 에이전트용 안내를 `https://langbot.app/llms.txt`에 공개합니다.
- **LangBot Space MCP Server**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ko_space)의 MCP 서버(Personal Access Token 인증)로 확장 마켓의 플러그인, MCP 서버, Skills를 검색하고 살펴볼 수 있습니다.

---

## 커뮤니티

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Discord 커뮤니티](https://discord.gg/wdNEHETs87)

---

## 기여자

LangBot을 함께 만들어 준 모든 [기여자](https://github.com/langbot-app/LangBot/graphs/contributors)께 감사드립니다:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[문서 소스](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## 후원

LangBot이 도움이 되었다면 프로젝트 후원을 고려해 주세요. 여러분의 후원은 지속적인 개발과 유지보수에 큰 힘이 됩니다:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
