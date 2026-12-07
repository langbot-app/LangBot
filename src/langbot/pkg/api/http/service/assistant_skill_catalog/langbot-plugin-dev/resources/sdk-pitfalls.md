# SDK Pitfalls and Patterns

Verified gotchas for `langbot-plugin` SDK code. Canonical API docs: `docs/en/plugin/dev/`.

## Pitfalls

### 1. MessageChain is a RootModel — iterate directly

```python
# ❌ WRONG — MessageChain has no .components attribute
for component in event.message_chain.components:

# ✅ CORRECT — MessageChain is a Pydantic RootModel, iterate directly
for component in event.message_chain:
```

### 2. Message.content must be `list[ContentElement]` or `str`, not a single ContentElement

```python
from langbot_plugin.api.entities.builtin.provider import message as provider_message

# ❌ WRONG — single ContentElement
Message(role="user", content=ContentElement.from_text("hello"))

# ✅ CORRECT — list of ContentElement
Message(role="user", content=[ContentElement.from_text("hello")])

# ✅ ALSO CORRECT — plain string
Message(role="user", content="hello")
```

### 3. invoke_llm does NOT accept timeout

```python
# ❌ WRONG
await self.invoke_llm(llm_model_uuid=uuid, messages=msgs, timeout=60)

# ✅ CORRECT
await self.invoke_llm(llm_model_uuid=uuid, messages=msgs)
```

### 4. invoke_llm response.content can be str OR list

```python
response = await self.invoke_llm(...)
if response.content:
    if isinstance(response.content, str):
        return response.content
    elif isinstance(response.content, list):
        parts = [e.text for e in response.content if hasattr(e, "text") and e.text]
        return "\n".join(parts)
```

### 5. get_llm_models() returns UUIDs

```python
# Returns list[str] of model UUIDs
models = await self.get_llm_models()
model_uuid = models[0]  # First available model UUID
```

### 6. invoke_llm parameter is `llm_model_uuid`, NOT `model_uuid`

```python
# ❌ WRONG — will throw "got an unexpected keyword argument"
await self.invoke_llm(messages=msgs, model_uuid=uuid)

# ✅ CORRECT
await self.invoke_llm(messages=msgs, llm_model_uuid=uuid)
```

### 7. prevent_default() alone does NOT block LLM response

To fully prevent the default LLM pipeline from responding when your EventListener handles the message, you must call **both**:

```python
event_context.prevent_default()    # Block default behavior
event_context.prevent_postorder()  # Block subsequent plugins/pipeline
```

Using only `prevent_default()` still allows the LLM to generate a response.

### 8. get_plugin_storage / set_plugin_storage may throw KeyError: 'owner'

This is a version mismatch between the SDK and host. Wrap storage calls in try/except:

```python
try:
    data = await self.get_plugin_storage("my_key")
except Exception:
    data = None  # Fallback gracefully
```

### 9. Component YAML must have full structure, not just name/description

```yaml
# ❌ WRONG — will silently fail to register the component
name: translator
description:
  en_US: 'Does stuff'

# ✅ CORRECT — full component YAML
apiVersion: v1
kind: EventListener
metadata:
  name: translator
  label:
    en_US: Translator
spec:
execution:
  python:
    path: translator.py
    attr: Translator
```

### 10. get_bots() returns bot dicts, not UUIDs

```python
# ❌ WRONG — each item is a dict; passing it as bot_uuid fails silently or errors
bot_uuid = (await self.plugin.get_bots())[0]

# ✅ CORRECT
bots = await self.plugin.get_bots()
bot_uuid = bots[0]["uuid"]
# Prefer a `bot-selector` config field and `self.get_config()["bot"]` over guessing.
```

### 11. BasePlugin import path

```python
# ❌ WRONG
from langbot_plugin.api.definition.base_plugin import BasePlugin

# ✅ CORRECT
from langbot_plugin.api.definition.plugin import BasePlugin
```

## Chat event hooks

Events the EventListener can hook (from most general to most specific):

| Event | When |
|---|---|
| `GroupMessageReceived` | **Any** group message arrives (before trigger rules) |
| `PersonMessageReceived` | **Any** private message arrives |
| `GroupNormalMessageReceived` | Admitted non-command group message before Chat or Agent dispatch |
| `PersonNormalMessageReceived` | Admitted non-command private message before Chat or Agent dispatch |
| `GroupCommandSent` | Group message matched as command |
| `PersonCommandSent` | Private message matched as command |
| `NormalMessageResponded` | Chat or Agent reply; streamed content can only be observed |
| `PromptPreProcessing` | Chat builds model context; not fired on Agent routes |

At bot entry, the host preselects a route to resolve its policy and enabled plugins. `*MessageReceived` fires once per raw message before admission, even for commands and dropped routes. A matching system command takes precedence over a same-name plugin command. Commands run before route dispatch and fire `*CommandSent` after admission. Only admitted non-commands reach `*NormalMessageReceived`.

## EventContext API

```python
@self.handler(events.GroupMessageReceived)
async def on_msg(event_context: context.EventContext):
    event = event_context.event
    event.launcher_id    # Group ID
    event.sender_id      # Sender ID
    event.message_chain  # MessageChain (iterate directly)

    # Reply to the current conversation
    await event_context.reply(MessageChain([Plain(text="hello")]))

    # Block default pipeline behavior
    event_context.prevent_default()

    # Block subsequent plugins
    event_context.prevent_postorder()
```

## Plugin Config Types

Supported `type` values in `manifest.yaml` `spec.config`:

| Type | Description | Value |
|---|---|---|
| `string` | Text input | string |
| `int` / `integer` | Number input | int |
| `float` | Decimal input | float |
| `bool` / `boolean` | Toggle | bool |
| `select` | Dropdown (needs `options`) | string |
| `prompt-editor` | Multi-line prompt editor | string |
| `llm-model-selector` | LLM model picker UI | UUID string |
| `bot-selector` | Bot picker UI | UUID string |

Example — let users choose which model the plugin uses:

```yaml
spec:
  config:
    - name: model
      type: llm-model-selector
      label:
        en_US: 'LLM Model'
        zh_Hans: 'LLM 模型'
      description:
        en_US: 'Select the LLM model. Falls back to first available if not set.'
        zh_Hans: '选择 LLM 模型。未设置时使用第一个可用模型。'
      required: false
```

Read config in plugin code:

```python
model_uuid = self.get_config().get("model")
```

## EventListener-Only Plugin Pattern

For plugins that react to messages without commands or tools (e.g., auto-summarize URLs, collect messages, translate):

```
MyPlugin/
├── manifest.yaml       # Only EventListener in spec.components
├── main.py             # BasePlugin with shared logic (fetch, LLM calls)
├── components/
│   └── event_listener/
│       ├── detector.yaml
│       └── detector.py
└── requirements.txt
```

**manifest.yaml** — only declare EventListener:
```yaml
spec:
  components:
    EventListener:
      fromDirs:
      - path: components/event_listener/
```

**detector.py** — hook `*MessageReceived`, extract text, process, reply:
```python
@self.handler(events.PersonMessageReceived)
async def on_msg(event_context: context.EventContext):
    event = event_context.event
    text_parts = []
    for component in event.message_chain:
        if isinstance(component, platform_message.Plain):
            text_parts.append(component.text)
    text = "".join(text_parts).strip()
    
    if should_handle(text):
        event_context.prevent_default()
        event_context.prevent_postorder()
        result = await self.plugin.process(text)
        await event_context.reply(platform_message.MessageChain([
            platform_message.Plain(text=result)
        ]))
```

**Key:** Access shared plugin logic via `self.plugin` (the BasePlugin instance).


## Background Work (dedicated plugins)

Valid for uncertified plugins on a Plugin Runtime with `langbot-plugin` >= 0.7.30. On older Runtimes `get_config()` is `{}` inside `initialize()` and background calls fail with `Plugin invocation has ended`. Certified (shared) plugins must not do this at all.

### Poll an external source and push to a group

```python
import asyncio
import logging

from langbot_plugin.api.definition.plugin import BasePlugin
from langbot_plugin.api.entities.builtin.platform import message as platform_message

logger = logging.getLogger(__name__)


class FeedPlugin(BasePlugin):
    async def initialize(self):
        # Config is readable here; a config save restarts the plugin.
        if not self.get_config().get("api_token"):
            logger.warning("api_token is empty; polling disabled")
            return
        self._poll_task = asyncio.create_task(self._poll_loop())  # keep the reference

    async def _poll_loop(self):
        while True:
            config = self.get_config()
            try:
                for item in await fetch_new_items(config):
                    await self.send_message(
                        bot_uuid=config["bot"],          # bot-selector field
                        target_type="group",
                        target_id=config["group_id"],    # platform session ID
                        message_chain=platform_message.MessageChain(
                            [platform_message.Plain(text=item)]
                        ),
                    )
            except Exception:
                logger.exception("poll round failed")  # never let the loop die
            await asyncio.sleep(int(config.get("interval_seconds", 300)))
```

Deduplicate with plugin storage (`set_plugin_storage` / `get_plugin_storage`), not a JSON file under the plugin directory: the plugin directory is replaced on upgrade.

### Acknowledge a webhook fast, send afterwards

```python
import asyncio

from langbot_plugin.api.definition.components.webhook import (
    Webhook, WebhookRequest, WebhookResponse,
)


class AlertWebhook(Webhook):
    async def handle(self, request: WebhookRequest) -> WebhookResponse:
        config = self.plugin.get_config()
        if request.query.get("token") != config.get("webhook_token"):
            return WebhookResponse.json({"status": "unauthorized"}, status=401)
        payload = request.json_body()
        # Keep a reference; the send continues after this handler returns.
        self.plugin.pending = asyncio.create_task(self.plugin.forward(payload))
        return WebhookResponse.json({"status": "accepted"}, status=202)
```

### Symptoms to recognize

| Symptom | Cause |
| --- | --- |
| Plugin logs "not configured" at startup although the config page is filled | Runtime SDK < 0.7.30 (empty config in `initialize()`), or a certified plugin reading config in `initialize()` |
| `RuntimeError: Plugin invocation has ended` from a background task | Runtime SDK < 0.7.30, or a certified (shared) plugin doing background work |
| External system gets `404` from the webhook | Plugin was reinstalled; the installation UUID in the URL changed |
| External system gets `401`/`403` | The plugin's own caller check failed (missing `?token=` etc.) |
| "No bot found for this group" although the Workspace has a bot | Code treats `get_bots()` items as UUID strings; they are dicts (`bot["uuid"]`) |
