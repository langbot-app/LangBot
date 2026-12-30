# 圣诞帽头像（XmasHat）

[English](../README.md)

@机器人，它就把你的头像戴上圣诞帽发回来。带一张图再 @，就给这张图戴帽子。
改图交给图片编辑模型，人物、画风和背景都保持不变。

适合在活动现场当公开机器人：把机器人拉进群，开启一次，之后谁 @ 它都能拿到图。

## 工作方式

1. 插件监听 `GroupNormalMessageReceived` 和 `PersonNormalMessageReceived`。
   消息命中触发条件时，插件会拦下流水线的默认回复，智能体不会再回答。
2. 先回一句「正在给你戴圣诞帽」。
3. 选取原图：
   - 消息里有图片，就用第一张；
   - 否则用发送者的头像：
     - **QQ 官方机器人**：`https://q.qlogo.cn/qqapp/<appid>/<openid>/640`；
     - **OneBot / aiocqhttp**：`https://q1.qlogo.cn/g?b=qq&nk=<QQ号>&s=640`。

   QQ 的默认占位头像不到 3 KB。拿到的是占位头像时，插件会提示用户直接发一张图。
4. 把图片和提示词发给 OpenAI 兼容的 `/chat/completions` 接口，从返回里取出编辑后的图片。
   支持这几种返回格式：
   - `content` 中的 markdown data URL（New API / LangBot Models）；
   - `image_url` 内容块；
   - OpenRouter 风格的 `images` 列表；
   - 普通图片 URL。
5. 回复图片和配文。

## 触发方式

| 场景 | 触发条件 |
|------|----------|
| 任意会话 | 消息包含关键词（默认 `圣诞帽`、`戴帽`、`圣诞快乐`） |
| 群聊 | 只 @ 机器人、不带文字（`trigger_on_bare_at`） |
| `always_groups` 里的群 | 机器人收到的每条消息 |
| 用开启口令打开的群 | 机器人收到的每条消息 |

在群里 @机器人 发 `开启圣诞帽模式`（默认 `enable_phrase`），本群就会开启；发 `关闭圣诞帽模式` 关闭。
开关按「机器人 + 群」存在插件存储里，不用去查群号。没有命中触发条件的消息，照常走流水线。

## 配置项

| 配置 | 默认值 | 说明 |
|------|--------|------|
| `api_key` | — | 下方接口的 Key，可以用 LangBot Models（Space）的 Key |
| `api_base_url` | `https://api.langbot.cloud/v1` | OpenAI 兼容接口地址 |
| `model` | `gemini-3.1-flash-image-preview` | 能在 chat completion 里返回图片的图片编辑模型 |
| `prompt` | 圣诞帽提示词 | 和图片一起发出的编辑指令 |
| `keywords` | `圣诞帽`、`戴帽`、`圣诞快乐` | 触发关键词 |
| `always_groups` | 空 | 群 ID 列表，列表里的群每条消息都触发 |
| `enable_phrase` / `disable_phrase` | `开启圣诞帽模式` / `关闭圣诞帽模式` | 群开关口令 |
| `trigger_on_bare_at` | `true` | 群里只 @、不带文字时也触发 |
| `qq_appid` | 空 | QQ 官方 AppID，用来拼头像地址；留空则从机器人配置读取 |
| `cooldown_seconds` | `20` | 每人冷却时间 |
| `max_concurrency` | `8` | 同时生成的数量，超出的请求排队等待 |
| `waiting_text` / `done_text` | 中文默认文案 | 生成中提示和出图配文，留空则不发送 |

## 权限

- `bot.read`：读取机器人的适配器类型和 QQ AppID。
- `storage.plugin`：记录哪些群开启了圣诞帽模式。

## 说明

- 生成一张大约 10～25 秒，失败会自动重试一次。仍然失败时只给用户一句友好提示，不会把报错发进群。
- QQ 官方接口对每条消息只允许少量被动回复，本插件最多回三条（提示、图片、配文）。
- 头像和图片只会发给你配置的接口，不会写入磁盘。
