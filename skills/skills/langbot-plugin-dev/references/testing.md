# Testing Plugins Against a Running LangBot

For deployment use the `langbot-deploy` skill or `docker/docker-compose.yaml`; for instance setup (models, pipelines, bots) use the `langbot-mcp-ops` skill instead of raw HTTP.

## WebSocket Testing

LangBot's WebUI chat uses WebSocket. Connect to test message flow:

```
ws://<host>:<port>/api/v1/pipelines/<pipeline_uuid>/ws/connect?session_type=group
```

- `session_type=group` for group chat simulation
- `session_type=person` for private chat (always triggers pipeline)

**Requires Origin header** to pass CORS:
```javascript
const ws = new WebSocket(url, {
  headers: { Origin: 'https://your-langbot-domain' }
});
```

Send messages:
```json
{"type": "message", "message": [{"type": "Plain", "text": "hello"}]}
```

Receive:
- `{"type": "connected", ...}` — connection established
- `{"type": "user_message", "data": {...}}` — echo of sent message
- `{"type": "response", "data": {"content": "...", "is_final": true/false}}` — bot reply (streamed)

## Group Trigger Rules

On a real bot, group admission uses the effective `message_policy.trigger`:

```json
{
  "group-respond-rules": {
    "at": true,          // Respond when @bot
    "prefix": ["ai"],    // Respond to messages starting with "ai"
    "random": 0.0,       // Probability of responding to any message (0.0-1.0)
    "regexp": []         // Regex patterns
  }
}
```

On an isolated test bot, set `random: 1.0` in the bot or route policy. Chat debug uses a neutral policy and cannot test group admission or reply formatting.

`GroupMessageReceived` fires before admission; `GroupNormalMessageReceived` fires only for admitted non-commands.

## Plugin Hot-Reload

There is **no hot-reload**. After changing plugin files:

```bash
docker restart <runtime-container>
# Wait ~5 seconds for plugin to re-mount
```

The main LangBot container does NOT need restart for plugin changes — only the runtime container.

## Container Restart Timing

After plugin file changes, **only the runtime container needs restart**:

```bash
docker restart langbot-test-runtime
# Wait ~15 seconds before testing
```

**When to restart both (runtime first, then host):**
- Added/removed Command or Tool components (host caches component lists)
- Changed `manifest.yaml` structure

```bash
docker restart langbot-test-runtime
sleep 8
docker restart langbot-test
sleep 8
```

**⚠️ Do NOT restart both simultaneously** — the host may connect before plugins are mounted, causing 502 errors or missing plugin registrations.

## Testing Webhook Components

1. Install the plugin or attach it with `lbp run`, and confirm its permissions in WebUI. Until then the URL returns 403 and the list is empty.
2. Get the URL from the plugin detail page, `lbctl plugin webhooks <author> <name>`, or `GET /api/v1/plugins/<author>/<name>/webhooks`.
3. Call it with `curl`, including a wrong credential. Webhook names are part of the path; a sub-path arrives as `request.path`.

| Status | Meaning |
| --- | --- |
| 403 | Plugin disabled or permissions unconfirmed |
| 404 | Wrong installation ID or webhook name; reinstalling changes the ID |
| 413 | Request body over 1 MiB |
| 429 | Over the per-installation rate or in-flight limit |
| 502 | `handle()` raised or returned an invalid response; read the plugin logs |
| 503 | Runtime reconnecting or plugin not running |
| 504 | `handle()` exceeded 30 seconds; it is cancelled |

If the component is missing, check that its YAML has a `spec` key (`spec: {}` is enough). Config defaults in `manifest.yaml` are not stored until a member saves the config, so treat an empty token as "reject".

## Debugging Checklist

When a plugin doesn't work:

1. **Check runtime logs**: `docker logs <runtime-container>` — look for mount/init errors
2. **Check host logs**: `docker logs <langbot-container>` — look for pipeline processing errors
3. **Verify plugin loaded**: `GET /api/v1/plugins` — should list your plugin
4. **Test the Chat directly**: Debug Chat bypasses bot admission. If it works there, repeat the test on the bot.
5. **Check the route policy**: On a real bot, inspect group rules and the enabled plugin list on the matched route.
6. **Verify model configured**: The Chat's `config.ai.runner_config[config.ai.runner.id].model.primary` must point to a valid model UUID with working API keys
