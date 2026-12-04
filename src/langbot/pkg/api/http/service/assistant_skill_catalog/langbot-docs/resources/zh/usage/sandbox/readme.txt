# 沙箱 (Sandbox)

> LangBot Box Runtime 为内置 Agent 提供命令执行与文件工具，并可选择沙箱或可信本机后端。

Box Runtime 给内置 Agent 一个统一的执行环境：跑命令、读写文件、运行长驻进程。日常 Agent 应用（数据处理、文件操作、运行用户代码、托管 stdio MCP）都依赖它。Docker、nsjail 和 E2B 后端提供沙箱隔离；显式选择的 Host 后端用于可信本地开发，不提供隔离。
启用 Box 后，内置 Agent 会自动获得六个工具，无需在聊天里逐项开启。

## 内置工具
| 工具 | 用途 |
|------|------|
| `exec` | 在沙箱内执行 Shell 命令 |
| `read` | 读取工作区文件 |
| `write` | 创建或覆盖文件 |
| `edit` | 字符串替换式修改文件 |
| `glob` | 按 glob 模式查找文件 |
| `grep` | 按正则搜索文件内容 |
这六个工具均在所选 Box 会话内操作 `/workspace`。选择 Host 时，命令直接运行在 Box Runtime 主机上。
这些工具面向内置 Agent。使用 Dify、n8n、Langflow、Coze 等外部运行器时，请使用对应平台自己的工具机制。

## 沙箱作用域
在聊天的 AI 配置中可选择沙箱在不同消息间如何共享。默认"每个会话"足够大多数场景使用。
| 作用域 | 模板 | 共享范围 |
|--------|------|---------|
| 全局 | `{global}` | 所有用户共用一个沙箱 |
| 每个会话（默认） | `{launcher_type}_{launcher_id}` | 同一群/私聊共用 |
| 每个用户 | `{launcher_type}_{launcher_id}_{sender_id}` | 群里每位成员独立 |
| 每个对话 | `{launcher_type}_{launcher_id}_{conversation_id}` | 按对话隔离 |
| 每条消息 | `{query_id}` | 完全无状态 |
同一作用域内的命令共享文件系统状态。需要独立工作区请选择"每条消息"。作用域是会话复用规则，不是安全边界；Host 后端即使使用不同作用域，也没有主机级隔离。

## 生命周期
| 情况 | 行为 |
|------|------|
| 空闲超过 5 分钟 | 自动清理 |
| 有 Box 托管进程（如 stdio MCP）在跑 | 不清理，进程结束后才释放 |
| 配置 `persistent: true` | 永不自动清理 |
这些生命周期行为也适用于 Host。回收时会终止该会话的托管进程树并移除该会话的 Runtime 私有工作区目录。Runtime 关闭或显式删除会话时也会执行清理。

## 快速开始
可信的 Linux / macOS 本地开发可以直接选择 Host，不需要安装 Docker：
1. **写入 `config.yaml`**：
   ```yaml
   box:
     enabled: true
     backend: 'host'
   ```
2. **启动 LangBot**：Box Runtime 自动启用
3. **在聊天里**选择内置 Agent + 支持函数调用的模型
之后 Agent 会自动获得六个工具。详细配置见沙箱配置。
Host 会以 LangBot / Box Runtime 用户的权限直接执行命令，只能处理可信输入。需要执行不受信任的代码时，请将 `backend` 改为 `local`（自动选择 Docker / Nsjail）、`docker`、`nsjail` 或 `e2b`。

## 关闭 Box
设置 `box.enabled: false`。所有依赖沙箱的能力（内置工具、Skill 创建/编辑/激活、stdio MCP）会一并停用；http/sse 模式的 MCP 不受影响。

## 下一步
- 沙箱配置 — 后端、安全预设、挂载、环境变量
- 运行时与扩展关系 — 沙箱、Skills、MCP、插件如何分工

## 助手沙盒
工作区助手有一个专用沙盒，用来运行代码、处理文件、编写和构建插件。点助手面板顶部的盒子图标可以查看状态、占用和设置。
- 一个工作区一个，所有能使用助手的成员共用，**成员之间看得到彼此的文件**。插件、Agent 和工作流看不到它。
- 放在 `/workspace` 里的文件和安装的依赖会保留，重启后仍在。空闲 10 分钟自动休眠，下次使用时唤醒。
- 一个工作区连续 30 天没有使用助手沙盒，后台每小时的维护会清空它的文件。天数由配置 `box.assistant_sandbox_retention_days` 决定，设为 `0` 则一直保留。
- 默认允许联网，管理员可以在面板里关闭。单条命令最长 120 秒，同一时间只运行一条。
- 默认上限 2 GB，**设置 → 工作区 → 执行环境 → 工作区限额**里的磁盘配额优先。满了可以让助手清理，或由管理员**清空沙盒**，清空后无法恢复。
- 助手导出的文件可以在回答下方下载；构建好的插件会先预览，由你确认后安装。
- 不要在里面放密码和密钥。
需要 Docker、nsjail 或 E2B，并使用 `box.file_transfer_mode: network` 和 `box.workspace_mode: private`（默认值）。`host` 后端没有隔离，助手不会使用；云端暂不支持。不可用时面板会说明原因。
Docker 和 nsjail 的文件在 Box Runtime 工作目录的 `.langbot-durable-workspaces` 下，备份时请一并保留；容器部署要把这个目录挂载到持久卷。E2B 的文件在暂停的沙盒里。

## 工作区沙箱配置
在**设置 → 工作区 → 执行环境**中选择 Docker、E2B 或 nsjail，确认后保存。配置只应用于新任务；已运行的任务和 stdio MCP 连接保留原来的后端、E2B 凭据、模板和资源限制。新能力需要配套版本的 Core、SDK 和 Box Runtime；旧 SDK 可继续启动，但不能使用此配置入口。
连接检查和保存不会创建沙箱。“测试运行”会创建、执行并删除一个临时 E2B 沙箱，占用配额且可能产生费用。磁盘限制在命令前后检查，不是持续的硬配额。沙箱配置仅供成员或 API Key 管理，不加入插件或 Runner 的 Workspace 工具目录；管理 MCP 客户端可显式调用，HTTP 和 MCP 使用同一 Application API。
在网络传输模式下，E2B 支持工作区磁盘限额。LangBot 在命令前后检查用量；如果命令执行后超限，会移除该 Box，其中的工作文件可能丢失。
