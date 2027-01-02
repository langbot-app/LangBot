<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>ИИ-агенты, которые работают в ваших чатах</strong></p>

<p>Подключите ИИ-ассистентов к Slack, Discord, Telegram, WeChat, QQ, Lark и другим мессенджерам, чтобы они помогали с сообществом, снимали с команды рутину и отвечали на вопросы клиентов. Открытый исходный код: разверните у себя или пользуйтесь онлайн.</p>

<a href="https://langbot.app">Сайт</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Документация</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_ru_cloud">Онлайн-версия</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_ru_market">Маркетплейс расширений</a> ｜
<a href="https://langbot.app/en/roadmap">Дорожная карта</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / Русский / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="Веб-панель LangBot: редактор сценариев, отладочный чат, мониторинг и настройки моделей" width="720"/>
</p>

## Что умеет LangBot

- **Помогать сообществу**: Отвечает на вопросы, поддерживает разговор и напоминает о правилах в группах Discord, Telegram или QQ. Когда новичок спрашивает, с чего начать, бот отвечает по материалам вашего сообщества. См. [развернуть мультиплатформенного ИИ-бота за 5 минут](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) и [подключить DeepSeek к WeChat, Discord и Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Помогать команде**: Подключите его к Slack, Lark, DingTalk или WeCom, и коллеги смогут искать внутренние документы, подводить итоги обсуждений и решать повседневные задачи прямо в чате. Если у вас уже есть агент в Dify, подключите его к своим каналам — см. [запуск агента Dify в Discord, Telegram и Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **Автоматизировать рутину**: Превратите напоминания по расписанию, запись участников и пересылку оповещений в сценарии, которые запускаются по времени или по событию. Можно подключить готовые процессы n8n или собрать шаги на визуальном холсте LangBot — см. [чат-бот на n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Отвечать на вопросы клиентов**: Загрузите руководства по продукту, частые вопросы и цены в базу знаний, и бот будет отвечать на типовые вопросы в службе поддержки WeCom или в официальном аккаунте WeChat.

---

## Быстрый старт

Начать можно в три шага: выберите мессенджер, выберите ИИ и отправьте тестовое сообщение.

### LangBot Cloud (рекомендуем)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ru_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ru_cloud)

Не нужно писать код и арендовать сервер. В бесплатный тариф входит LangBot Models, поэтому собственный ключ API не нужен, а такие платформы, как QQ, подключаются по QR-коду.

### Приложение для компьютера (macOS / Windows)

Если у вас macOS или Windows, советуем поставить [приложение для компьютера](https://langbot.app/en/desktop). Скачайте установщик, откройте его, и LangBot уже работает. Python и Docker ставить не нужно, а запуск, остановка и обновление доступны прямо в лаунчере. Сейчас это бета-версия.

Приложение работает, только пока включён компьютер. Если бот должен быть на связи круглосуточно, используйте LangBot Cloud (выше) или разверните его на сервере одним из способов ниже.

<p align="center">
<img src="res/langbot-desktop.png" alt="Лаунчер LangBot Desktop и окно быстрого старта LangBot" width="720"/>
</p>

### Установка у себя одной командой

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

Команда устанавливает [lbctl](https://github.com/langbot-app/langbot-cli) — CLI для LangBot — и запускает LangBot нативно (Python подготавливается автоматически) или через Docker. Права администратора не нужны. После установки откройте `http://localhost:5300`. Для обновления выполните `lbctl upgrade`.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

Чтобы также запустить сервис рендеринга HTML, используйте `--profile all`.

### Другие способы развертывания

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

Подробнее в документации: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Вручную](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Следите за обновлениями

Нажмите Star и Watch в правом верхнем углу [репозитория](https://github.com/langbot-app/LangBot), чтобы узнавать о новых версиях и обновлениях.

![star gif](https://langbot.app/star.gif)

---

## Поддерживаемые мессенджеры

### Официальная поддержка

| Платформа | Примечание |
|---|---|
| Discord | Официальная поддержка |
| Telegram | Официальная поддержка |
| Slack | Официальная поддержка |
| LINE | Официальная поддержка |
| QQ | Личный аккаунт и официальный бот (каналы, личные сообщения, группы) |
| WeChat | Личный WeChat и официальный аккаунт |
| WeCom | Сообщения приложений, служба поддержки, ИИ-бот |
| Lark | Официальная поддержка |
| DingTalk | Официальная поддержка |

### Поддержка сообщества

Эти адаптеры поддерживает сообщество, официальные тесты их не покрывают:

- **KOOK**
- **Matrix** (мосты в Signal, WhatsApp и другие)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

Подробности по каждой платформе — в разделе [Возможности платформ](https://langbot.app/docs/en/insight/platform-features).

---

## Какие ИИ можно подключить

Подключайте основные облачные модели — OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot и xAI — или запускайте локальные модели через Ollama и LM Studio. Готовые приложения из Dify, Coze, n8n и Langflow тоже подключаются, а внешние инструменты — через MCP.

Полный список провайдеров — в [документации](https://langbot.app/docs/en/insight/features).

---

## Возможности

- **В мессенджерах, которыми уже пользуются**: Никому не нужно менять инструменты или ставить новое приложение, а все мессенджеры управляются из одной панели.
- **С ИИ, который у вас уже есть**: Выберите модель, подключите готовое приложение Dify, Coze или n8n или загрузите свои документы в базу знаний.
- **Сценарии для повторяющихся задач**: Расскажите ассистенту рабочего пространства, что нужно автоматизировать: он соберет сценарий на холсте, проверит его и включит после вашего подтверждения.

Диалоги поддерживают контекст на несколько ходов, вызов инструментов, изображения и файлы, потоковые ответы и изолированную песочницу для кода. Ботами, обработчиками (чат / агент / сценарий) и базами знаний вы управляете в веб-панели без ручного редактирования конфигов и можете приглашать коллег. Для новых возможностей устанавливайте плагины, MCP-серверы и Skills из [маркетплейса расширений](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ru_market) или пишите свои плагины. Подробнее — в разделе [Возможности](https://langbot.app/docs/en/insight/features).

### Для рабочих задач бизнеса и команд

- **Стабильная работа**: Обработка исключений, ограничение частоты запросов, контроль доступа и фильтрация запрещенных слов.
- **Наблюдаемость**: История сообщений, журналы вызовов моделей, мониторинг использования и доли успешных ответов, оповещения.
- **Работа по ролям**: Многопользовательские рабочие пространства с фиксированными ролями (настройка, ежедневная работа, только чтение) и приглашениями — без общего пароля администратора.
- **Экспорт данных**: Участники с нужными правами могут выгрузить в CSV историю сообщений, журналы вызовов моделей и отзывы пользователей.
- **Лицензия и поддержка**: [Лицензия сообщества LangBot](LICENSE) на основе Apache 2.0, коммерческое использование разрешено; для обслуживания более 5 коммерческих клиентов требуется письменное разрешение. При необходимости доступна корпоративная поддержка.

---

## Доверьте развертывание и управление ИИ-агенту

Если вы пользуетесь агентами для программирования, например Claude Code, Codex или Cursor, скопируйте этот запрос — агент сам установит, настроит и проверит LangBot:

```text
Сначала прочитай https://langbot.app/llms.txt и по официальной инструкции оттуда помоги мне развернуть и использовать LangBot: установи LangBot CLI, настрой экземпляр и управляй им через CLI. Учитывай мои цели и окружение, используй уже существующий экземпляр, если он есть, и в конце проверь настоящее сообщение и ответ в нужном мессенджере. Отвечай мне на русском.
```

Репозиторий и инструменты тоже готовы к работе с агентами:

- **Встроенный MCP-сервер**: Эндпоинт `/mcp` с аутентификацией по ключу API (настраивается в разделе **API & MCP** веб-панели) для управления ботами, обработчиками, плагинами и моделями.
- **CLI (`lbctl`)**: Отдельный [LangBot CLI](https://github.com/langbot-app/langbot-cli) позволяет агентам управлять работающим экземпляром из терминала через Service API.
- **`skills/` в репозитории**: Каталог [`skills/`](skills/) описывает разработку плагинов и ядра, сквозное тестирование, развертывание и работу с MCP.
- **`AGENTS.md`**: В репозитории есть [`AGENTS.md`](AGENTS.md) с описанием архитектуры и правил разработки.
- **`llms.txt`**: Инструкции для ИИ-агентов опубликованы по адресу `https://langbot.app/llms.txt`.
- **MCP-сервер LangBot Space**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_ru_space) предоставляет MCP-сервер (аутентификация по Personal Access Token) для поиска и просмотра плагинов, MCP-серверов и Skills в маркетплейсе.

---

## Сообщество

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Сообщество в Discord](https://discord.gg/wdNEHETs87)

---

## Участники

Спасибо всем [участникам](https://github.com/langbot-app/LangBot/graphs/contributors), которые помогают делать LangBot лучше:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Исходники документации](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## Спонсорство

Если LangBot вам полезен, поддержите проект как спонсор. Ваша поддержка помогает финансировать его дальнейшую разработку и сопровождение:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
