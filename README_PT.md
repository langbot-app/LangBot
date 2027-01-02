<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>Agentes de IA que trabalham nos seus chats</strong></p>

<p>Leve assistentes de IA para Slack, Discord, Telegram, WeChat, QQ, Lark e outros apps de chat para cuidar da sua comunidade, tirar o trabalho rotineiro da sua equipe e responder às perguntas dos clientes. Código aberto: hospede você mesmo ou use online.</p>

<a href="https://langbot.app">Site</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Documentação</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_pt_cloud">Usar online</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_pt_market">Loja de extensões</a> ｜
<a href="https://langbot.app/en/roadmap">Roadmap</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / Português / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="Painel web do LangBot com o editor de fluxos de trabalho, o chat de depuração, o monitoramento e as configurações de modelos" width="720"/>
</p>

## O que o LangBot faz

- **Cuidar da sua comunidade**: Responde perguntas, participa das conversas e ajuda a manter a ordem em grupos do Discord, Telegram ou QQ. Quando alguém novo pergunta por onde começar, o bot responde com base na documentação da sua comunidade. Veja [como implantar um bot de IA multiplataforma em 5 minutos](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) e [como conectar o DeepSeek ao WeChat, Discord e Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Ajudar a sua equipe**: Conecte ao Slack, Lark, DingTalk ou WeCom para que seus colegas pesquisem documentos internos, resumam discussões ou resolvam pedidos do dia a dia sem sair do chat. Já tem um agente no Dify? Conecte-o direto aos seus canais seguindo [como rodar um agente do Dify no Discord, Telegram e Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **Automatizar tarefas rotineiras**: Transforme lembretes agendados, inscrições em eventos e encaminhamento de alertas em fluxos de trabalho disparados por horário ou por eventos da plataforma. Você pode conectar fluxos do n8n que já existem ou montar as etapas no canvas visual do LangBot; veja [como criar um chatbot com n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Responder às perguntas dos clientes**: Coloque seus guias de produto, perguntas frequentes e preços em uma base de conhecimento para que o bot responda às dúvidas comuns no atendimento ao cliente do WeCom ou em uma conta oficial do WeChat.

---

## Início rápido

Começar leva três passos: escolha um app de chat, escolha uma IA e envie uma mensagem de teste.

### LangBot Cloud (recomendado)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_pt_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_pt_cloud)

Sem escrever código e sem alugar servidor. O plano gratuito inclui o LangBot Models, então você não precisa de uma chave de API própria, e plataformas como o QQ se conectam com a leitura de um QR code.

### App para desktop (macOS / Windows)

No macOS ou no Windows, recomendamos o [app para desktop](https://langbot.app/en/desktop). Baixe o instalador, abra e o LangBot já está rodando. Não é preciso instalar Python nem Docker, e você inicia, para e atualiza o LangBot pelo launcher. Por enquanto está em beta.

O app para desktop só roda enquanto o computador está ligado. Se o bot precisa ficar online o tempo todo, use o LangBot Cloud (acima) ou implante em um servidor com as opções abaixo.

<p align="center">
<img src="res/langbot-desktop.png" alt="Launcher do LangBot Desktop ao lado da janela de início rápido do LangBot" width="720"/>
</p>

### Auto-hospedagem com um comando

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

Isso instala o [lbctl](https://github.com/langbot-app/langbot-cli), a CLI do LangBot, e inicia o LangBot de forma nativa (o Python é configurado automaticamente) ou com Docker. Não é preciso ter permissão de administrador. Quando terminar, abra `http://localhost:5300`. Para atualizar, execute `lbctl upgrade`.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

Para incluir o serviço de renderização de HTML, use `--profile all`.

### Mais formas de implantar

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

Veja na documentação: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Manual](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Fique por dentro

Clique em Star e Watch no canto superior direito do [repositório](https://github.com/langbot-app/LangBot) para acompanhar novas versões e novidades.

![star gif](https://langbot.app/star.gif)

---

## Apps de chat compatíveis

### Mantidos oficialmente

| Plataforma | Notas |
|---|---|
| Discord | Suporte oficial |
| Telegram | Suporte oficial |
| Slack | Suporte oficial |
| LINE | Suporte oficial |
| QQ | Conta pessoal e bot oficial (canais, mensagens diretas, grupos) |
| WeChat | WeChat pessoal e conta oficial |
| WeCom | Mensagens de aplicativo, atendimento ao cliente, bot de IA |
| Lark | Suporte oficial |
| DingTalk | Suporte oficial |

### Mantidos pela comunidade

Estes adaptadores são mantidos pela comunidade e ficam fora da cobertura de testes oficial:

- **KOOK**
- **Matrix** (pode fazer ponte com Signal, WhatsApp e outros)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

Para detalhes de cada plataforma, como streaming e suporte a mídia, veja [Recursos por plataforma](https://langbot.app/docs/en/insight/platform-features).

---

## Modelos e ferramentas de IA compatíveis

Conecte os principais modelos em nuvem, como OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot e xAI, ou rode modelos locais com Ollama e LM Studio. Você também pode conectar aplicativos que já tem no Dify, Coze, n8n e Langflow, e ferramentas externas via MCP.

A lista completa de provedores está na [documentação](https://langbot.app/docs/en/insight/features).

---

## Recursos

- **Nos apps de chat que as pessoas já usam**: Ninguém precisa trocar de ferramenta nem instalar um app novo, e você gerencia todos os apps de chat em um único painel.
- **Funciona com a IA que você já tem**: Escolha um modelo, conecte um aplicativo do Dify, Coze ou n8n que já existe ou carregue seus documentos em uma base de conhecimento.
- **Fluxos de trabalho para tarefas repetitivas**: Diga ao assistente do espaço de trabalho o que você quer automatizar: ele monta o fluxo no canvas, executa um teste e o ativa depois da sua confirmação.

As conversas têm contexto de vários turnos, chamadas de ferramentas, imagens e arquivos, respostas em streaming e um sandbox de código isolado. Bots, processadores (Chat / Agente / Fluxo de trabalho) e bases de conhecimento são gerenciados no painel web, sem editar arquivos de configuração à mão, e você pode convidar colegas para colaborar. Para adicionar mais recursos, instale plugins, servidores MCP e Skills pela [loja de extensões](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_pt_market) ou escreva o seu próprio plugin. Mais detalhes em [Recursos](https://langbot.app/docs/en/insight/features).

### Feito para a operação de empresas e equipes

- **Execução confiável**: Tratamento de exceções, limite de taxa, controle de acesso e filtro de palavras sensíveis.
- **Observabilidade**: Histórico de mensagens, logs de chamadas de modelos, monitoramento de uso e de taxa de sucesso, e alertas.
- **Colaboração por funções**: Espaços de trabalho multiusuário com funções fixas (configuração, operação diária, somente leitura) e convites de membros, sem ninguém precisar compartilhar a senha de administrador.
- **Exportação de dados**: Membros autorizados podem exportar para CSV os registros de mensagens, os logs de chamadas de modelos e o feedback dos usuários.
- **Licença e suporte**: [Licença Comunitária do LangBot](LICENSE), baseada na Apache 2.0, com uso comercial permitido; prestar serviços a mais de 5 clientes comerciais exige autorização por escrito. Suporte empresarial disponível quando a sua equipe precisar.

---

## Deixe agentes de IA implantarem e gerenciarem o LangBot

Se você usa agentes de programação como Claude Code, Codex ou Cursor, copie este prompt para que o agente instale, configure e verifique o LangBot para você:

```text
Leia primeiro https://langbot.app/llms.txt e siga a orientação oficial para me ajudar a implantar e usar o LangBot, instalar a CLI do LangBot e configurar e gerenciar a minha instância com a CLI. Adapte-se aos meus objetivos e ao meu ambiente, reutilize uma instância existente quando possível e verifique uma mensagem e uma resposta reais no app de chat escolhido. Responda em português.
```

O repositório e as ferramentas também oferecem interfaces estruturadas para agentes:

- **Servidor MCP integrado**: Expõe o endpoint `/mcp`, autenticado por chave de API (configurada em **API & MCP** no painel web), para gerenciar bots, processadores, plugins e modelos.
- **CLI (`lbctl`)**: A [CLI do LangBot](https://github.com/langbot-app/langbot-cli) permite que agentes operem uma instância em execução pelo terminal, por meio da Service API.
- **`skills/` no repositório**: O diretório [`skills/`](skills/) cobre desenvolvimento de plugins, desenvolvimento do núcleo, testes de ponta a ponta, implantação e uso de MCP.
- **`AGENTS.md`**: Incluído no repositório ([`AGENTS.md`](AGENTS.md)), com notas de arquitetura e convenções de desenvolvimento.
- **`llms.txt`**: Instruções para agentes de IA em `https://langbot.app/llms.txt`.
- **Servidor MCP do LangBot Space**: O [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_pt_space) oferece um servidor MCP (autenticado com um Personal Access Token) para que agentes pesquisem e consultem plugins, servidores MCP e Skills da loja de extensões.

---

## Comunidade

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Comunidade no Discord](https://discord.gg/wdNEHETs87)

---

## Contribuidores

Obrigado a todos os [contribuidores](https://github.com/langbot-app/LangBot/graphs/contributors) que ajudaram a melhorar o LangBot:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Código-fonte da documentação](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## Patrocínio

Se o LangBot é útil para você, considere patrocinar o projeto. Seu apoio ajuda a financiar o desenvolvimento e a manutenção contínuos:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
