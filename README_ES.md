<h1 align="center">
  <a href="https://langbot.app/#gh-light-mode-only"><img src="res/brand/readme-light-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
  <a href="https://langbot.app/#gh-dark-mode-only"><img src="res/brand/readme-dark-en.png" width="100%" alt="LangBot — AI agents that work in your chats."></a>
</h1>

<div align="center">

<p><strong>Agentes de IA que trabajan en tus chats</strong></p>

<p>Lleva asistentes de IA a Slack, Discord, Telegram, WeChat, QQ, Lark y otras apps de chat para cuidar tu comunidad, quitarle trabajo rutinario a tu equipo y responder preguntas de clientes. Código abierto: instálalo en tu servidor o úsalo en línea.</p>

<a href="https://langbot.app">Sitio web</a> ｜
<a href="https://langbot.app/docs/en/insight/guide">Documentación</a> ｜
<a href="https://cloud.langbot.app?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_es_cloud">Usar en línea</a> ｜
<a href="https://space.langbot.app/market?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=signup&amp;utm_content=readme_es_market">Marketplace de extensiones</a> ｜
<a href="https://langbot.app/en/roadmap">Hoja de ruta</a>

[English](README.md) / [简体中文](README_CN.md) / [繁體中文](README_TW.md) / [日本語](README_JP.md) / Español / [Français](README_FR.md) / [한국어](README_KO.md) / [Русский](README_RU.md) / [Tiếng Việt](README_VI.md) / [Türkçe](README_TR.md) / [Português](README_PT.md) / [हिन्दी](README_HI.md) / [العربية](README_AR.md) / [ไทย](README_TH.md)

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&labelColor=%20%235462eb&logoColor=%20%23f5f5f5&color=%20%235462eb)](https://discord.gg/wdNEHETs87)
[![X](https://img.shields.io/badge/X-%40langbotapp-000000?logo=x&logoColor=white)](https://x.com/langbotapp)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask%20AI-1f6feb)](https://deepwiki.com/langbot-app/LangBot)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/langbot-app/LangBot)](https://github.com/langbot-app/LangBot/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/langbot-app/LangBot?style=social)](https://github.com/langbot-app/LangBot/stargazers)

<a href="https://trendshift.io/repositories/15848?utm_source=repository-badge&amp;utm_medium=badge&amp;utm_campaign=badge-repository-15848" target="_blank" rel="noopener noreferrer"><img src="https://trendshift.io/api/badge/repositories/15848" alt="langbot-app%2FLangBot | Trendshift" width="250" height="55"/></a>

</div>

---

<p align="center">
<img src="res/langbot-overview.png" alt="Panel web de LangBot con el editor de flujos, el chat de depuración, la monitorización y la configuración de modelos" width="720"/>
</p>

## Qué puede hacer LangBot

- **Cuidar tu comunidad**: Responde preguntas, participa en las conversaciones y ayuda a mantener el orden en grupos de Discord, Telegram o QQ. Cuando alguien nuevo pregunta por dónde empezar, contesta con la documentación de tu comunidad. Consulta [desplegar un bot de IA multiplataforma en 5 minutos](https://langbot.app/en/blog/deploy-ai-bot-in-5-minutes/) y [conectar DeepSeek a WeChat, Discord y Telegram](https://langbot.app/en/blog/connect-deepseek-to-wechat/).
- **Ayudar a tu equipo**: Conéctalo a Slack, Lark, DingTalk o WeCom para que tus compañeros busquen documentos internos, resuman conversaciones o resuelvan tareas del día a día sin salir del chat. Si ya tienes un agente en Dify, puedes conectarlo directamente a tus canales; consulta [ejecutar un agente de Dify en Discord, Telegram y Slack](https://langbot.app/en/blog/dify-agent-discord-telegram-slack/).
- **Automatizar tareas repetitivas**: Convierte recordatorios programados, inscripciones y reenvío de alertas en flujos que se ejecutan a una hora fija o cuando llega un evento. Puedes conectar flujos de n8n que ya tengas o crear los pasos en el lienzo visual de LangBot; consulta [crear un chatbot con n8n](https://langbot.app/en/blog/n8n-multi-platform-ai-chatbot/).
- **Responder preguntas de clientes**: Pon tus guías de producto, preguntas frecuentes y precios en una base de conocimiento para que el bot responda las preguntas habituales en el servicio al cliente de WeCom o en una cuenta oficial de WeChat.

---

## Inicio rápido

Empezar lleva tres pasos: elige una app de chat, elige una IA y envía un mensaje de prueba.

### LangBot Cloud (recomendado)

[![Use LangBot Cloud](res/langbot-cloud.svg)](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_es_cloud)

[cloud.langbot.app](https://cloud.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_es_cloud)

No hay que escribir código ni alquilar un servidor. El plan gratuito incluye LangBot Models, así que no necesitas tu propia clave de API, y plataformas como QQ se conectan escaneando un código QR.

### App de escritorio (macOS / Windows)

Si usas macOS o Windows, te recomendamos la [app de escritorio](https://langbot.app/en/desktop). Descarga el instalador, ábrelo y LangBot ya está en marcha. No hace falta instalar Python ni Docker, y desde el lanzador puedes iniciar, detener y actualizar LangBot. Por ahora está en beta.

La app de escritorio solo funciona mientras tu ordenador está encendido. Si el bot tiene que estar en línea todo el día, usa LangBot Cloud (arriba) o despliégalo en un servidor con las opciones de abajo.

<p align="center">
<img src="res/langbot-desktop.png" alt="Lanzador de LangBot Desktop junto a la ventana de inicio rápido de LangBot" width="720"/>
</p>

### Instalación propia con un comando

macOS / Linux:

```bash
curl -fsSL https://langbot.app/install.sh | bash
```

Windows (PowerShell):

```powershell
irm https://langbot.app/install.ps1 | iex
```

Esto instala [lbctl](https://github.com/langbot-app/langbot-cli), la CLI de LangBot, y arranca LangBot de forma nativa (Python se prepara solo) o con Docker. No hacen falta permisos de administrador. Cuando termine, abre `http://localhost:5300`. Para actualizar, ejecuta `lbctl upgrade`.

### Docker Compose

```bash
git clone https://github.com/langbot-app/LangBot
cd LangBot/docker
docker compose --profile default up -d
```

Para iniciar también el servicio de renderizado HTML, usa `--profile all`.

### Más formas de desplegar

[![Deploy on Sealos](https://cdn.jsdelivr.net/gh/labring-actions/templates@main/Deploy-on-Sealos.svg)](https://sealos.io/products/app-store/langbot)
[![Deploy on Railway](https://railway.com/button.svg)](https://railway.app/template/yRrAyL?referralCode=vogKPF)

Consulta la documentación para: [Docker](https://langbot.app/docs/en/deploy/langbot/docker) · [Manual](https://langbot.app/docs/en/deploy/langbot/manual) · [BTPanel](https://langbot.app/docs/en/deploy/langbot/one-click/bt) · [Kubernetes](https://langbot.app/docs/en/deploy/langbot/kubernetes) · [fnOS](https://langbot.app/docs/en/deploy/langbot/one-click/fnos)

---

## Mantente al día

Pulsa Star y Watch arriba a la derecha del [repositorio](https://github.com/langbot-app/LangBot) para enterarte de nuevas versiones y novedades.

![star gif](https://langbot.app/star.gif)

---

## Apps de chat compatibles

### Mantenidas oficialmente

| Plataforma | Notas |
|---|---|
| Discord | Soporte oficial |
| Telegram | Soporte oficial |
| Slack | Soporte oficial |
| LINE | Soporte oficial |
| QQ | Cuenta personal y bot oficial (canales, mensajes directos, grupos) |
| WeChat | WeChat personal y cuenta oficial |
| WeCom | Mensajes de aplicación, servicio al cliente, bot de IA |
| Lark | Soporte oficial |
| DingTalk | Soporte oficial |

### Mantenidas por la comunidad

Estos adaptadores los mantiene la comunidad y quedan fuera de las pruebas oficiales:

- **KOOK**
- **Matrix** (puede hacer de puente con Signal, WhatsApp y otros)
- **Mattermost**
- **Satori**
- **WhatsApp** (Business Cloud API)
- **Zalo** (Zalo Bot API)

Para ver los detalles de cada plataforma, consulta [Funciones por plataforma](https://langbot.app/docs/en/insight/platform-features).

---

## Modelos e integraciones de IA

Conecta los principales modelos en la nube, como OpenAI, Anthropic Claude, Google Gemini, DeepSeek, Qwen / Alibaba Cloud Bailian, Zhipu, Moonshot y xAI, o ejecuta modelos locales con Ollama y LM Studio. También puedes conectar aplicaciones que ya tengas en Dify, Coze, n8n y Langflow, y herramientas externas mediante MCP.

La lista completa de proveedores está en la [documentación](https://langbot.app/docs/en/insight/features).

---

## Funciones

- **En las apps de chat que la gente ya usa**: Nadie tiene que cambiar de herramienta ni instalar una app nueva, y gestionas todas las apps de chat desde un solo panel.
- **Funciona con la IA que ya tienes**: Elige un modelo, conecta una app de Dify, Coze o n8n que ya tengas, o carga tus documentos en una base de conocimiento.
- **Flujos para tareas repetitivas**: Cuéntale al asistente del espacio de trabajo qué quieres automatizar: monta el flujo en el lienzo, lo prueba y lo activa cuando lo confirmas.

Las conversaciones admiten contexto de varios turnos, llamadas a herramientas, imágenes y archivos, respuestas en streaming y un sandbox de código aislado. Bots, procesadores (Chat / Agente / Flujo) y bases de conocimiento se gestionan desde el panel web sin editar archivos de configuración a mano, y puedes invitar a tu equipo. Para añadir más funciones, instala plugins, servidores MCP y Skills desde el [marketplace de extensiones](https://space.langbot.app/market?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_es_market), o escribe tu propio plugin. Más detalles en [Funciones](https://langbot.app/docs/en/insight/features).

### Para el trabajo diario de negocio y equipos

- **Funcionamiento estable**: Gestión de excepciones, límites de uso, control de acceso y filtrado de palabras sensibles.
- **Observabilidad**: Historial de mensajes, registros de llamadas a modelos, seguimiento del uso y de la tasa de éxito, y alertas.
- **Colaboración por roles**: Espacios de trabajo multiusuario con roles fijos (configuración, operación diaria, solo lectura) e invitaciones, sin compartir la contraseña de administrador.
- **Exportación de datos**: Los miembros con permiso pueden exportar a CSV el historial de mensajes, los registros de llamadas a modelos y los comentarios de usuarios.
- **Licencia y soporte**: [Licencia Comunitaria de LangBot](LICENSE), basada en Apache 2.0, con uso comercial permitido; prestar servicios a más de 5 clientes comerciales requiere autorización por escrito. Hay soporte empresarial disponible si tu equipo lo necesita.

---

## Deja que un agente de IA despliegue y gestione LangBot

Si usas agentes de programación como Claude Code, Codex o Cursor, copia esta instrucción para que el agente instale, configure y verifique LangBot por ti:

```text
Lee primero https://langbot.app/llms.txt y sigue su guía oficial para ayudarme a desplegar y usar LangBot, instalar la CLI de LangBot y configurar y gestionar mi instancia con la CLI. Adáptate a mis objetivos y a mi entorno, reutiliza una instancia existente si la hay y verifica un mensaje y una respuesta reales en la app de chat elegida. Respóndeme en español.
```

El repositorio y las herramientas también ofrecen interfaces para agentes:

- **Servidor MCP integrado**: Expone el endpoint `/mcp` con autenticación por clave de API (se configura en **API & MCP** del panel web) para gestionar bots, procesadores, plugins y modelos.
- **CLI (`lbctl`)**: La [CLI de LangBot](https://github.com/langbot-app/langbot-cli) permite a los agentes manejar una instancia en marcha desde la terminal a través de la Service API.
- **`skills/` en el repositorio**: El directorio [`skills/`](skills/) cubre el desarrollo de plugins y del núcleo, las pruebas de extremo a extremo, el despliegue y el uso de MCP.
- **`AGENTS.md`**: Incluido en el repositorio ([`AGENTS.md`](AGENTS.md)), con notas de arquitectura y convenciones de desarrollo.
- **`llms.txt`**: Instrucciones para agentes de IA en `https://langbot.app/llms.txt`.
- **Servidor MCP de LangBot Space**: [LangBot Space](https://space.langbot.app?utm_source=github&utm_medium=readme&utm_campaign=signup&utm_content=readme_es_space) ofrece un servidor MCP (autenticado con un Personal Access Token) para buscar y consultar plugins, servidores MCP y Skills del marketplace.

---

## Comunidad

[![Discord](https://img.shields.io/discord/1335141740050649118?logo=discord&label=Discord)](https://discord.gg/wdNEHETs87)

- [Comunidad en Discord](https://discord.gg/wdNEHETs87)

---

## Colaboradores

Gracias a todos los [colaboradores](https://github.com/langbot-app/LangBot/graphs/contributors) que han ayudado a mejorar LangBot:

<a href="https://github.com/langbot-app/LangBot/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=langbot-app/LangBot" />
</a>

[Código de la documentación](https://github.com/langbot-app/LangBot/tree/master/docs) · [langbot-docs archive](https://github.com/langbot-app/langbot-docs)

---

## Patrocinio

Si LangBot te resulta útil, considera patrocinar el proyecto. Tu apoyo ayuda a financiar su desarrollo y mantenimiento continuos:

- [GitHub Sponsors](https://github.com/sponsors/langbot-app)
- [Afdian (爱发电)](https://ifdian.net/a/langbot)
