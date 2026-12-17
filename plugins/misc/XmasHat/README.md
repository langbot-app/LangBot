# Christmas Hat (XmasHat)

[简体中文](readme/README_zh_Hans.md)

Mention the bot and it sends back your avatar wearing a Santa hat. If you
attach an image, the hat goes on that image instead. An image-editing model
does the work, so the character, art style and background stay the same.

It works well as a public bot for an event: add the bot to a group, switch
the group on once, and everyone who mentions the bot gets a picture.

## How it works

1. The plugin listens to `GroupNormalMessageReceived` and
   `PersonNormalMessageReceived`. When a message triggers it, the plugin
   stops the pipeline's default reply, so the agent stays quiet.
2. It replies with a short "working on it" text.
3. It picks the source image:
   - the first image in the message, if there is one;
   - otherwise the sender's avatar:
     - **QQ official bot** (`qqofficial`): `https://q.qlogo.cn/qqapp/<appid>/<openid>/640`;
     - **OneBot / aiocqhttp**: `https://q1.qlogo.cn/g?b=qq&nk=<qq>&s=640`.

   The QQ placeholder avatar is under 3 KB. When the plugin gets that, it
   asks the user to send an image instead.
4. It sends the image and the prompt to an OpenAI-compatible
   `/chat/completions` endpoint and reads the edited image from the response.
   These response formats are supported:
   - a markdown data URL in `content` (New API / LangBot Models);
   - `image_url` content parts;
   - an OpenRouter-style `images` list;
   - a plain image URL.
5. It replies with the image and a caption.

## Triggers

| Where | What triggers |
|-------|---------------|
| Any chat | A message containing a keyword (default `圣诞帽`, `戴帽`, `圣诞快乐`) |
| Group | A bare mention with no text (`trigger_on_bare_at`) |
| Group listed in `always_groups` | Every message that reaches the bot |
| Group switched on with the enable phrase | Every message that reaches the bot |

Mention the bot with exactly `开启圣诞帽模式` (the default `enable_phrase`) to
switch the current group on. Use `关闭圣诞帽模式` to switch it off. The
switch is stored in plugin storage per bot and group, so nobody has to look
up a group ID. Messages that do not trigger the plugin go through the
pipeline as usual.

## Configuration

| Field | Default | Description |
|-------|---------|-------------|
| `api_key` | — | Key for the endpoint below. A LangBot Models (Space) key works. |
| `api_base_url` | `https://api.langbot.cloud/v1` | OpenAI-compatible base URL. |
| `model` | `gemini-3.1-flash-image-preview` | An image-editing model that returns the image in a chat completion. |
| `prompt` | Santa hat prompt | Edit instruction sent with the image. |
| `keywords` | `圣诞帽`, `戴帽`, `圣诞快乐` | Trigger words. |
| `always_groups` | `[]` | Group IDs where every message triggers. |
| `enable_phrase` / `disable_phrase` | `开启圣诞帽模式` / `关闭圣诞帽模式` | Group on/off phrases. |
| `trigger_on_bare_at` | `true` | A group mention with no text triggers. |
| `qq_appid` | `""` | QQ official AppID for avatar URLs. Empty means it is read from the bot's config. |
| `cooldown_seconds` | `20` | Per-user cooldown. |
| `max_concurrency` | `8` | Generations running at the same time. Extra requests wait. |
| `waiting_text` / `done_text` | Chinese defaults | The "working on it" reply and the caption. An empty value sends nothing. |

## Permissions

- `bot.read`: reads the bot's adapter type and QQ AppID.
- `storage.plugin`: stores which groups are switched on.

## Notes

- One generation takes about 10–25 s. The plugin retries once. If it still
  fails, the user gets a friendly message; errors are never posted to the chat.
- The QQ official API only allows a few passive replies per message. This
  plugin sends at most three (waiting text, image, caption).
- Avatars and images go only to the endpoint you configure. Nothing is
  written to disk.

## Development

```sh
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt pytest pytest-asyncio
.venv/bin/python -m pytest tests -q
lbp build --output ../../../dist   # run inside this directory
```
