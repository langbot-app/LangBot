# Codex Agent

> **已弃用。** 现有配置和会话仍可使用。通过 SDK 启动本地编程工具的路径不再新增功能。新接入请使用 [lbctl 运行时](https://langbot.app/zh/deploy/lbctl)。

Codex Agent 通过 Codex app-server JSON-RPC 协议把 Codex CLI 接入 LangBot 运行器。它支持本机、SSH 和用户侧 daemon 三种运行位置，并通过受控 MCP 配置向 Codex 提供当前运行授权的 LangBot 工具与资源。

## 定时任务

收到 Core 调度器发出的 `schedule.triggered` 事件时，运行器把任务及其来源作为本轮用户级数据传入，不增加工具或权限。内部任务只要求返回交付结果。仅在调度器允许静默时，才会提示模型可返回 `[NO_REPLY]`。无人值守运行前，请确认执行账号和工作目录。本地线程管理仅限已授权的私聊，不接受定时事件。

此版本要求 `langbot-plugin>=0.7.38,<0.8`。请使用同一工作树的 Core、插件运行时和 SDK。版本不匹配时，运行时会在加载 Runner 前拒绝该插件包。参考资料作为不可信数据随本轮用户输入发送，外部客户端可能将其保留在历史记录中。不同参与者需要隔离历史时，请使用独立会话。

## 运行器 ID

`plugin:langbot-team/CodexAgent/default`

## 前置条件

- 运行位置已经安装 Codex CLI。
- Codex 已完成认证，用户的 `CODEX_HOME` 中存在有效认证状态。
- 配置的工作区存在且可写。
- 使用 SSH 或 daemon 时，网络和认证配置可用。

## 运行模式

- `local`：启动 `codex app-server --listen stdio://` 并通过 stdio JSON-RPC 通信。
- `remote-ssh`：在远端启动 app-server，并通过 SDK 反向隧道访问 LangBot MCP 资源。
- `daemon`：用户侧 daemon 主动连接 LangBot，在用户机器上启动 Codex app-server。

## 插件级 Daemon 配置

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `daemon-enabled` | `boolean` | `false` | 是否启动 daemon Hub |
| `daemon-host` | `string` | `127.0.0.1` | Hub 监听地址 |
| `daemon-port` | `integer` | `8768` | Hub 端口 |
| `daemon-token` | `secret` | 空 | daemon 共享令牌 |

## 运行器配置

| 字段 | 说明 |
| --- | --- |
| `location` | `local`、`remote-ssh` 或 `daemon` |
| `workspace` | Codex 工作目录 |
| `model` | 执行任务使用的模型，如 `gpt-5.5`；留空使用 Codex 配置 |
| `reasoning-effort` | 思考预算：`inherit`（继承 Codex 配置）、`none`、`minimal`、`low`、`medium`、`high`、`xhigh`；每轮生效，恢复的会话也跟随当前配置 |
| `session-prompt` | 每个新会话开始时注入的固定指令（以 Codex developer instructions 形式，排在用户消息之前）；恢复的会话沿用开始时的提示词 |
| `advanced-settings` | 展开命令、超时、会话和 LangBot 桥接调优选项 |
| `command` | Codex CLI 命令 |
| `args-json` | 追加的 app-server 参数 JSON |
| `env-json` | 追加的环境变量 JSON |
| `ssh-target` / `ssh-port` | SSH 目标和端口 |
| `daemon-id` | daemon 客户端 ID |
| `timeout` | 运行超时秒数 |
| `streaming` | 是否输出流式增量 |
| `reuse-session` | 是否恢复 Codex thread |
| `desktop-owners-json` | 机器人 UUID 到可信私聊用户 ID 的映射，默认留空 |
| `desktop-queue` | 允许消息转交给持有会话的客户端，默认关闭 |
| `approval-policy` | Codex 原生命令和文件修改的审批策略 |
| `sandbox-mode` | Codex 沙箱模式 |
| `knowledge-bases` | 允许当前 runner 检索的 LangBot 知识库 |
| `langbot-assets-enabled` | 是否注入 LangBot 授权资源 |
| `local-output-files-enabled` | 本地输出文件回传，默认开启 |
| `mcp-bridge-transport` | MCP bridge 传输方式 |
| `mcp-servers-json` | 额外 MCP server 配置 |

## 隔离与配置管理

runner 会在工作区下准备隔离的每次运行 `CODEX_HOME`，链接用户已有的 Codex 认证与 session 状态，并把托管的 MCP server 配置写入 `config.toml`。敏感 MCP 信息不会通过命令行参数传递。

## 附件

`location=local` 时，当前消息及其引用消息中的附件会写入 `<workspace>/.langbot-attachments/`，Codex 会收到每个文件的实际路径。支持分块读取的 LangBot 单个文件最大 100 MiB；旧版本最大 10 MiB。文件最多保留 7 天，超过 2 GiB 时先清理较旧的文件。`remote-ssh` 和 `daemon` 不传输文件。

在可信或已通过操作系统隔离的工作区使用 `location: local` 和默认的资源桥时，只要 SDK、Host 及本轮回复权限支持，Codex 就能把文件发回当前会话。让它把 `汇总.xlsx` 写入本轮输出目录并调用 `deliver_output_file` 选择该文件。运行成功后交付，每件最多 10 MiB，每轮最多 100 件、合计 50 MiB。设置 `local-output-files-enabled: false` 可关闭回传。共享系统账号下的进程仍有该账号的文件访问权限，互不信任的工作区应使用独立账号或容器。

Runner 仅在本轮内置 MCP 服务的临时配置中默认批准 `deliver_output_file`，兼容 Codex 的 `approval-policy: never`。自定义同名服务、已有工具审批及项目配置保留其原有权限。

## Thread 与 Steering

启用 session 复用后，runner 使用 `thread/resume` 恢复 Codex thread。同一 LangBot 会话在运行期间收到新消息时，runner 会在 turn 边界拉取 steering 输入，并继续当前 thread。steering 不会在 token 输出中途插入，带附件的跟进消息会在当前任务结束后单独处理（需要支持分块读取的 LangBot）。

## 安全说明

- 默认配置以 `approvalPolicy=never` 和 `sandbox=danger-full-access` 启动 Codex，不会等待交互式审批。只能在可信工作区和权限受限的操作系统账号下使用该默认配置。
- 不要把 Codex 认证信息放入普通配置或命令参数。
- 工作区和隔离 `CODEX_HOME` 必须限制为运行用户可访问。
- daemon Hub 对外暴露时必须配置共享 token 和 TLS。
- Codex 只能使用当前运行通过 MCP bridge 授权的 LangBot 能力。

## 开发检查

```bash
uv run --no-sync pytest -q
uv run --no-sync ruff check .
```


> Shared runtime / daemon upgrade: [required setup and safety contract](../README.md#shared-worker-candidate--daemon-upgrade). Shared 模式必须配置独立强 token 和端口；默认本地工作目录为 `/data/workspace`。请同时升级 daemon.py 与完整 pkg 目录；旧客户端不兼容。

## 私聊接续本机会话

仅适用于单人独享的本机部署。每个获准的账号都能访问本机用户的历史项目，包括工作目录之外的会话。请保留机器人私聊白名单，关闭消息聚合，逐条发送指令。

选择本地运行器，保持会话复用，模型留空，思考深度、沙箱和审批策略设为 `inherit`，关闭 LangBot 资源并清空附加 MCP 服务。在高级配置的 `desktop-owners-json` 中填入机器人 UUID 和对应私聊用户 ID，例如 `{"bot-uuid":"sender-id"}`。留空时关闭此功能。启用后直接使用已登录的 `CODEX_HOME`，需要支持会话列表、轮次、排队和设置接口的 CLI。

- `/sessions 关键词 --page 2` 按标题和目录查询，`/resume 2` 选择最近一页的第 2 条。编号有效期 30 分钟，也可指定完整会话 ID。
- `/current` 查看当前会话，`/back` 返回，`/codex new` 让下一条消息开启新会话。
- `/models` 列出模型，`/codex model` 查看设置，`/codex model 模型名` 切换。用 `/effort high`、`/fast on` 或 `/fast off` 调整。Fast 可能消耗更多额度。内置命令优先，冲突时请加 `/codex` 前缀。

各私聊分别保存选中的会话。同一会话的设置在各端共享。可选开启 `desktop-queue`，让已打开空闲会话的客户端接收普通消息。执行权限和审批由该客户端决定。设置变更不能排队。若投递状态未知，请先检查原会话，避免重复执行。更换使用人前请清空账号配置并新建 LangBot 会话。
