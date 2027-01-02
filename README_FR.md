<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>Des agents IA qui travaillent dans vos conversations</strong></p>

<p>Intégrez des assistants IA à Slack, Discord, Telegram, WeChat, QQ, Lark et d'autres messageries pour animer votre communauté, décharger votre équipe des tâches courantes et répondre aux questions des clients. Open source : hébergez-le vous-même ou utilisez-le en ligne.</p>

<a href="https://langbot.app">Site web</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Documentation</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_fr_cloud">Utiliser en ligne</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_fr_market">Marketplace d'extensions</a> ｜
<a href="https://langbot.app/en/roadmap">Feuille de route</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / [Español](README_ES.md) / Français / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="Tableau de bord web de LangBot avec l'éditeur de workflows, le chat de débogage, le suivi et les réglages des modèles" width="720"/>
</p>

## Ce que fait LangBot

- **Animer votre communauté**: Il répond aux questions, participe aux échanges et aide à faire respecter les règles dans les groupes Discord, Telegram ou QQ. Quand un nouveau membre demande par où commencer, il répond à partir de la documentation de votre communauté. Voir [déployer un bot IA multiplateforme en 5 minutes](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) et [connecter DeepSeek à WeChat, Discord et Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Aider votre équipe**: Connectez-le à Slack, Lark, DingTalk ou WeCom pour que vos collègues cherchent dans la documentation interne, résument des discussions ou traitent les demandes courantes sans quitter la messagerie. Vous avez déjà un agent dans Dify ? Branchez-le directement sur vos canaux en suivant [faire tourner un agent Dify sur Discord, Telegram et Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **Automatiser les tâches répétitives**: Transformez les rappels programmés, les inscriptions et le transfert d'alertes en workflows déclenchés à heure fixe ou par un événement. Vous pouvez reprendre des flux n8n existants ou construire les étapes sur le canevas de LangBot ; voir [créer un chatbot avec n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Répondre aux questions des clients**: Mettez vos guides produit, votre FAQ et vos tarifs dans une base de connaissances : le bot répond aux questions courantes dans le service client WeCom ou sur un compte officiel WeChat.

---

## Démarrage rapide

Trois étapes suffisent : choisissez une messagerie, choisissez une IA, puis envoyez un message de test.

### LangBot Cloud (recommandé)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_fr_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_fr_cloud)

Pas de code à écrire ni de serveur à louer. L'offre gratuite inclut LangBot Models, vous n'avez donc pas besoin de votre propre clé d'API, et des plateformes comme QQ se connectent en scannant un QR code.

### Application de bureau (macOS / Windows)

Sous macOS ou Windows, nous recommandons l'[application de bureau](https://langbot.app/en/desktop). Téléchargez l'installateur, ouvrez-le, et LangBot tourne. Pas besoin d'installer Python ni Docker : le démarrage, l'arrêt et les mises à jour se font depuis le lanceur. Elle est actuellement en bêta.

L'application de bureau ne tourne que lorsque votre ordinateur est allumé. Pour un bot en ligne en permanence, utilisez LangBot Cloud (ci-dessus) ou déployez sur un serveur avec les options ci-dessous.

<p align="center">
<img src="res/langbot-desktop.png" alt="Lanceur LangBot Desktop à côté de la fenêtre de démarrage rapide de LangBot" width="720"/>
</p>

### Auto-hébergement en une commande

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

Cette commande installe [lbctl](https://github.com/langbot-app/langbot-cli), la CLI de LangBot, puis lance LangBot en mode natif (Python est préparé automatiquement) ou avec Docker. Aucun droit administrateur n'est nécessaire. Une fois terminé, ouvrez `http://localhost:5300`. Pour mettre à jour, lancez `lbctl upgrade`.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

Pour démarrer aussi le service de rendu HTML, utilisez `--profile all`.

### Autres modes de déploiement

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

Voir la documentation : [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Manuel](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Rester informé

Cliquez sur Star et Watch en haut à droite du [dépôt](https://github.com/langbot-app/LangBot) pour suivre les nouvelles versions et les mises à jour.

![star gif](https://langbot.app/star.gif)

---

## Messageries prises en charge

### Maintenues officiellement

| Plateforme | Remarques |
|---|---|
| Discord | Support officiel |
| Telegram | Support officiel |
| Slack | Support officiel |
| LINE | Support officiel |
| QQ | Compte personnel et bot officiel (salons, messages privés, groupes) |
| WeChat | WeChat personnel et compte officiel |
| WeCom | Messages d'application, service client, bot IA |
| Lark | Support officiel |
| DingTalk | Support officiel |

### Maintenues par la communauté

Ces adaptateurs sont maintenus par la communauté et ne font pas partie des tests officiels :

- **KOOK**
- **Matrix** (passerelles possibles vers Signal, WhatsApp et d'autres)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

Pour le détail de chaque plateforme, voir [Fonctionnalités par plateforme](https://langbot.app/docs/en/insight/platform-features).

---

## Modèles et outils d'IA

Connectez les principaux modèles cloud, dont OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot et xAI, ou faites tourner des modèles locaux avec Ollama et LM Studio. Vous pouvez aussi brancher des applications existantes de Dify, Coze, n8n et Langflow, et des outils externes via MCP.

La liste complète des fournisseurs est dans la [documentation](https://langbot.app/docs/en/insight/features).

---

## Fonctionnalités

- **Dans les messageries que tout le monde utilise déjà**: Personne n'a à changer d'outil ni à installer une nouvelle application, et vous gérez toutes les messageries depuis un seul tableau de bord.
- **Avec l'IA que vous avez déjà**: Choisissez un modèle, connectez une application Dify, Coze ou n8n existante, ou chargez vos documents dans une base de connaissances.
- **Des workflows pour les tâches répétitives**: Dites à l'assistant de l'espace de travail ce que vous voulez automatiser : il construit le flux sur le canevas, le teste et l'active une fois que vous avez validé.

Les conversations gèrent le contexte sur plusieurs tours, l'appel d'outils, les images et les fichiers, les réponses en streaming et un bac à sable de code isolé. Bots, processeurs (Chat / Agent / Workflow) et bases de connaissances se gèrent depuis le tableau de bord web, sans écrire de fichiers de configuration à la main, et vous pouvez inviter vos collègues. Pour aller plus loin, installez des plugins, des serveurs MCP et des Skills depuis le [marketplace d'extensions](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_fr_market), ou écrivez votre propre plugin. Plus de détails dans [Fonctionnalités](https://langbot.app/docs/en/insight/features).

### Pour l'usage en entreprise et en équipe

- **Fonctionnement stable**: Gestion des exceptions, limitation de débit, contrôle d'accès et filtrage des mots sensibles.
- **Observabilité**: Historique des messages, journaux des appels aux modèles, suivi de l'usage et du taux de réussite, et alertes.
- **Collaboration par rôles**: Espaces de travail multi-utilisateurs avec des rôles fixes (configuration, exploitation quotidienne, lecture seule) et des invitations, sans partager le mot de passe administrateur.
- **Export des données**: Les membres autorisés peuvent exporter en CSV l'historique des messages, les journaux des appels aux modèles et les retours des utilisateurs.
- **Licence et support** : [Licence communautaire LangBot](LICENSE), basée sur Apache 2.0, usage commercial autorisé ; fournir des services à plus de 5 clients commerciaux nécessite une autorisation écrite. Un support entreprise est disponible si votre équipe en a besoin.

---

## Laissez un agent IA déployer et gérer LangBot

Si vous utilisez des agents de code comme Claude Code, Codex ou Cursor, copiez cette consigne pour qu'il installe, configure et vérifie LangBot à votre place :

```text
Lis d'abord https://langbot.app/llms.txt et suis son guide officiel pour m'aider à déployer et utiliser LangBot, installer la CLI LangBot, puis configurer et gérer mon instance avec la CLI. Adapte-toi à mes objectifs et à mon environnement, réutilise une instance existante si possible, et vérifie un vrai message et sa réponse sur la messagerie visée. Réponds-moi en français.
```

Le dépôt et les outils proposent aussi des interfaces pour les agents :

- **Serveur MCP intégré**: Point d'accès `/mcp` authentifié par clé d'API (à configurer dans **API & MCP** du tableau de bord) pour gérer bots, processeurs, plugins et modèles.
- **CLI (`lbctl`)**: La [CLI LangBot](https://github.com/langbot-app/langbot-cli) permet aux agents de piloter une instance en cours depuis le terminal via la Service API.
- **`skills/` dans le dépôt**: Le dossier [`skills/`](skills/) couvre le développement de plugins et du cœur, les tests de bout en bout, le déploiement et l'usage de MCP.
- **`AGENTS.md`**: Fourni dans le dépôt ([`AGENTS.md`](AGENTS.md)), avec des notes d'architecture et les conventions de développement.
- **`llms.txt`**: Instructions pour les agents IA sur `https://langbot.app/llms.txt`.
- **Serveur MCP de LangBot Space**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_fr_space) fournit un serveur MCP (authentifié par Personal Access Token) pour rechercher et consulter les plugins, serveurs MCP et Skills du marketplace.

---

## Communauté

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Communauté Discord](https://discord.gg/wdNEHETs87)

---

## Contributeurs

Merci à tous les [contributeurs](https://github.com/langbot-app/LangBot/graphs/contributors) qui ont aidé à améliorer LangBot :

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Sources de la documentation](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## Parrainage

Si LangBot vous est utile, pensez à parrainer le projet. Votre soutien contribue à financer son développement et sa maintenance continus :

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
