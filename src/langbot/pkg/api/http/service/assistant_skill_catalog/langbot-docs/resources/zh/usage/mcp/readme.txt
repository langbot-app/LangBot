# MCP 服务器

> 为 LangBot 接入 MCP（Model Context Protocol）服务器，用外部工具与数据源扩展 AI 机器人能力。

LangBot 支持调用来自 MCP 服务器的工具。添加 MCP 后，启用了工具使用能力的内置 Agent 即可在对话中调用这些工具。
  首选从 LangBot Space (https://space.langbot.app) 安装：已上架的 MCP 服务器配置好、开箱即用。
  也可以从 ModelScope (https://modelscope.cn/mcp)、mcp.so (https://mcp.so)、composio.dev (https://composio.dev/toolkits) 等渠道获取，再按下文手动添加。

## 两种运行模式
| 模式 | 适合场景 | 备注 |
|------|----------|------|
| 远程 (`mode: "remote"`) | 远程 MCP 服务，粘贴 URL 即可 | LangBot 直接连接远程 URL，自动探测传输协议（先试 Streamable HTTP，失败回退 SSE），无需手动选 |
| 本地 / stdio (`mode: "stdio"`) | 本地命令启动的 MCP Server | 仅在 Box Runtime 可用时支持 |
旧版本曾把远程模式拆成 `http`（Streamable HTTP）和 `sse` 两项；现已合并为单一的 `remote`，传输协议由后端自动探测。数据库里存量的 `http` / `sse` 记录会在升级时自动归一为 `remote`，连接参数（URL、请求头、超时）保持不变。
MCP 工具需要聊天使用**内置 Agent**，并选择**已开启工具使用能力**的模型——见模型。Dify、n8n、Langflow、Coze 等外部运行器使用各自平台的工具机制。

## 安装 MCP 服务器

### 从 LangBot Space（首选）
LangBot Space (https://space.langbot.app) 是 LangBot 的官方市场，已上架多种 MCP 服务器。在 WebUI 的 `插件管理` → `MCP 管理` 页面浏览并一键安装，URL、命令、运行模式等参数由市场提供，无需手动填写。
适合大多数场景；接入未上架的服务再走下面的方式。

### 手动添加
进入 `插件管理` → `MCP 管理`：
点击右上角 `添加` → `添加 MCP 服务器`，选择**本地（stdio）**或**远程**模式：远程只需粘贴 URL，本地填写启动命令。点 `测试` 验证连通，点 `提交` 保存：
保存后点击卡片上的开关连接 MCP，点击卡片可查看详情：

## 在聊天中启用
MCP 服务器添加后，还要在聊天的扩展配置里决定 Agent 能看到哪些：
- 开启"启用所有 MCP Server"，或
- 只绑定指定 MCP Server
未绑定的 MCP 工具不会进入该聊天的工具列表。

## stdio MCP 高级配置
stdio MCP 由 Box Runtime 托管，连接前 LangBot 会：
1. 创建或复用共享的 MCP Box session
2. 在 Box 工作区（`/workspace`）内启动基于包管理器的 stdio 命令（如 `npx` 或 `uvx`）
3. 通过认证的 WebSocket relay 连接 MCP 进程的 stdin/stdout
需要细化网络、镜像、资源限制或超时等行为时，可在 MCP 配置的 `extra_args` 里加 `box` 覆盖项：
```json
{
  "mode": "stdio",
  "extra_args": {
    "command": "uvx",
    "args": ["mcp-server-time"],
    "env": {},
    "box": {
      "network": "on",
      "startup_timeout_sec": 120,
      "image": "python:3.11-slim"
    }
  }
}
```
常用字段：
| 字段 | 说明 |
|------|------|
| `network` | 是否允许网络（包下载与外部 API 访问常用） |
| `startup_timeout_sec` | Box 准备和命令启动超时，默认 300 秒 |
| `image` | Docker 后端使用的运行镜像 |
| `memory_mb` | 覆盖该服务的内存上限（MB）；优先级高于全局 `box.default_memory_mb` |
stdio MCP 运行在纯网络 Box 模式下，不再支持通过 `box.host_path` 挂载宿主机项目目录；配置了 `box.host_path` 的服务会在启动时明确报错。请改用 `npx` / `uvx` 等包命令，或改用远程 HTTP/SSE MCP 服务。

## 分享到 LangBot Space
远程 MCP 服务器可以在详情页点击「分享到 Space」投稿到扩展市场，目前只支持远程模式。
- 需要先连接成功，工具列表会随投稿一起发布。
- 凭据不会上传：疑似密钥的请求头、URL 参数和路径片段会被替换为 `${VAR}` 占位符，弹窗中会展示最终发布的配置。
- 其他用户从市场安装后，该 MCP 默认处于停用状态，详情页会提示需要填写的占位符，替换为自己的值并保存后再启用。
- 投稿经过审核后才会公开。
投稿时可以附上图标（PNG、JPEG、WebP 或 GIF，不超过 2 MB），审核通过后生效。发布后也可以在 LangBot Space「个人中心 → 我的投稿」中更换，立即生效。

## 常见问题
| 现象 | 检查项 |
|------|--------|
| MCP 连接失败 | URL、命令、参数、环境变量是否正确 |
| stdio MCP 一直连接中 | Box Runtime 是否可用，`startup_timeout_sec` 是否过短 |
| 依赖安装失败 | sandbox 是否允许网络，包名和参数是否正确 |
| 旧 `box.host_path` 报错 | 移除 `box.host_path`，改用 `npx` / `uvx` 或远程 HTTP/SSE MCP 服务 |
| Agent 看不到 MCP 工具 | 聊天是否使用内置 Agent、模型是否启用工具使用能力、MCP 是否在聊天中绑定 |
