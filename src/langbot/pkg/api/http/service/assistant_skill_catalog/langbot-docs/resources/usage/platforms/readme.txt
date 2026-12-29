# Bots

> Connect LangBot to messaging platforms: Discord, Telegram, Slack, WeChat, QQ, Lark, DingTalk, LINE and more.

Bots receive message events from messaging platforms and hand them to a Chat, an Agent, a workflow or a plugin processor according to the bot's event routing.
Bot names can contain up to 255 characters and must include at least one non-whitespace character. If you edit the name or description and use the sidebar to leave before submitting, choose **Cancel** to keep editing or **Discard draft** to clear your edits and leave.
If you choose **Leave page** while the request is in progress, the server may still create the bot. Check the bot list before submitting again.

## Event routing, plugins and message policy
The "Event routing" area of a bot has three tabs:
- **Routes**: decide which processor handles each kind of event. Incoming messages and other platform events can go to a Chat (formerly Pipeline), an Agent, a workflow or a plugin processor. You can add conditional routes; when none matches, the default route applies.
- **Plugins & commands**: choose the plugins enabled on this bot ("Enable all plugins" or a manual selection), and configure built-in system commands and plugin commands (enable/disable, command prefix defaulting to `/`, and `everyone` / `admins` permissions; enabled system commands take priority over same-named plugin commands). With **Reply to commands in groups without @** on, an enabled command such as `/help` sent in a group is answered without @-mentioning the bot (on for new bots). Enabling a plugin enables both its commands and its chat event hooks (formerly EventListener). New bots enable all plugins. A single route can use its own selection. Each plugin shows whether its hooks apply to the processor of the selected route; for example `PromptPreProcessing` only applies to Chats.
- **Message policy**: the trigger, safety and general output settings that used to live in the pipeline now belong to the bot and apply to Chats, Agents and plugin commands. The bot has a default policy; a single route can override it.
The message policy covers:
| Category | Settings |
| --- | --- |
| Trigger | Group response rules (@mention, prefix, regex, random; a matched prefix is removed from the message, so do not use a command name or a keyword a workflow checks as the prefix), access control (blacklist / whitelist), ignore rules, message aggregation, combine quoted messages |
| Safety | Content filter, rate limit |
| General output | Long text, forced delay (finite, nonnegative seconds), @sender, quote the original message, exception handling and notice texts |
In group chats, aggregation combines messages from the same sender. A follow-up can join an active run started by that sender. These rules preserve the configured group history scope.
Access-control entries can have optional notes. Notes are only labels and do not change matching; removing an entry in the WebUI also removes its note.
`group_<chat id>` and `person_<chat id>` match that chat and every forum topic, private-chat topic, and linked channel comment thread in it. A reply in an ordinary group is the same session as the group. Telegram forum topics, topics in a private chat with a bot that has topic mode on, and identifiable channel comment threads keep `<chat id>#<thread id>` as the session id so replies and context stay in the thread. `group_<chat id>#<thread id>` or `person_<chat id>#<thread id>` matches only that thread. The list is either all whitelist or all blacklist, so a topic entry does not override the chat entry: to allow or block a single topic, list only that topic.
Notes:
- The policy applies only to incoming messages (`message.received`); other platform events are not affected.
- Plugin commands match before route rules but use the policy of the route the message would otherwise match. When no route matches, the bot default policy applies.
- Streaming Agent replies apply only delay, @sender and quote; message conversion does not apply. Messages a plugin sends on its own (`send_message`) are not affected by the policy.
- The Chat debug dialog does not go through a bot and uses a neutral policy, so it cannot preview long text, @mention and similar effects.
- After upgrading, existing bots get a default policy that blocks and changes nothing, and every route that points to a pipeline copies that pipeline's former settings as a route override, so behavior stays the same.
Use `lbctl bot get <bot>` to find a route ID. With `lbctl bot routes bind <bot> --binding <id> --agent <agent> --dry-run` you can check a change before applying it with `--yes`. Use `--pipeline` for a Chat target and `--workflow` for a workflow. If the binding changes concurrently, Core returns a conflict and the CLI can read the latest configuration.
**Route one group to its own Chat or Agent**: open the bot's **Sessions** tab and select a session from that group. The full **Group ID** (copyable) appears under the title. Click **Route this group** to add a rule at the top of the event routes that matches chat type = group and chat ID = that group. Choose the target processor and save; other groups keep using the rules below it. The execution detail drawer shows the same Group ID and shortcut.

### Message conversion
For plain-text replies longer than the threshold, `image` renders the built-in Markdown card. `html` uses the same card unless you supply a Jinja template, for example `<article>{{ content_html }}</article>`. HTML tags in the reply are shown as text; Markdown, including code blocks and block quotes, is rendered. A new policy defaults to no conversion and threshold 0. Old policies keep their threshold (1000 if an enabled legacy strategy omitted it).
A fixed-height template does not paginate automatically. Pages do not run JavaScript. On a size error, Core reduces the scale to 1, then reflows smaller portions of the reply. If they still exceed 8,000,000 pixels, Core tries a PIL image, then sends the original text.

### Rendering service
Under Workspace settings → Services, choose a custom renderer, the LangBot Models gateway (Space), or Off. Without a selection, self-hosted Core tries the instance renderer first (`RENDER__URL` or `render.url`), then the linked gateway if the instance cannot be reached. Cloud uses the gateway, not the instance URL.
For a self-hosted renderer run `docker compose --profile all up -d` and configure its base URL, not `/v1/render`. A custom connection test uses `/healthz`. The gateway uses the Models API key and `space.models_gateway_api_url` plus `/tools/render`; a successful image (including a connection test) costs 0.1 credits. A 402 means insufficient credits; Core does not retry another paid service.
Raw HTML is not split: at scale 1 a size rejection gives the `convert` step the original text and `code: too_large`; `render.html` returns a 413 error.

## Session Monitoring & Upgrade Checks
- **Session monitoring**: session lists and execution records can be filtered by handling type and show four status badges: **AI**, **Command** (system commands, plugin commands, and command denied), **Plugin** (event processors / lifecycle hook interceptions), and **Blocked by policy** (with the rule name and whether it came from the bot default or a route override). Execution details include a four-stage **Message policy** timeline (**Admission** → **Lifecycle hooks** → **Processor** → **Output**), and the **Routes** tab shows **Last 24h** counts (AI / Commands / Plugins / Blocked) per route.
- **Bot admins**: configure bot admins inside the bot's **Sessions** tab (send `/whoami` to inspect a sender ID). When the admin list is empty, no one can run admin-only system or plugin commands.
- **Upgrade checks**: after upgrading from an earlier release, an **Upgrade checks** banner appears on the Bots and Chats pages summarizing command prefix changes, plugin command collisions or an installed `EssentialCommands` plugin, bots missing admins, newly enabled command plugins, equivalent route overrides that can become the bot default, and moved Chat settings, with one-click actions and acknowledgements.
| Platform | Status | Notes | Tutorial |
| ------ | ---- | ---- | ---- |
| Discord | ✅ |  | Tutorial |
| Telegram | ✅ |  | Tutorial |
| Zalo Bot | ✅ | Use a Bot Token or scan for a private bot. Supports long polling and webhooks. Community maintained | Tutorial |
| Slack | ✅ |  | Tutorial |
| Mattermost | ✅ | Supports the open-source, Free, Professional, and Enterprise editions | Tutorial |
| LINE | ✅ |  | Tutorial |
| WhatsApp | ✅ | Official WhatsApp Business Cloud API; webhook only; community maintained | Tutorial |
| KOOK | ✅ |  | Tutorial |
| Lark | ✅ |  | Tutorial |
| DingTalk | ✅ |  | Tutorial |
| WeCom (Enterprise WeChat) | ✅ | Enterprise internal bot | Tutorial |
| WeCom Intelligent Bot | ✅ | wecom intelligent bot | Tutorial |
| WeCom Customer Service | ✅ | Enterprise external bot | Tutorial |
| WeChat Official Account | ✅ | WeChat public platform bot | Tutorial |
| OneBot v11 | ✅ | Uses a personal QQ account as a bot, requires an independent protocol client, supports OneBot v11 | NapCat <br /> Lagrange <br /> LiteLoaderQQNT |
| QQ Official Bot | ✅ | Connects to the QQ Open Platform bot API | Tutorial |
**Don't want to deal with public IPs and domain setup?** Platforms like Slack, LINE, WeCom, and Lark require webhook callback URLs, meaning you need a public server, domain, and HTTPS certificate. LangBot Cloud (https://space.langbot.app/cloud) comes with built-in domain resolution and HTTPS — sign up and start using it right away, no network configuration needed.
