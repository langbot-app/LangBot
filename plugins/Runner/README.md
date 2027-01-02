# LangBot 官方运行器插件

本目录包含 LangBot 官方维护的外部服务运行器插件。每个插件负责把第三方智能体、工作流或应用平台接入 LangBot 运行器协议 v1。

这些插件是协议消费者。LangBot 宿主端负责运行封套、资源授权、事实存储、拉取接口、结果归一化和投递生命周期；插件只负责对应服务的请求/响应映射和状态交接。

## SDK 兼容性

本工作树的 LocalAgent 和 12 个文件运行器要求 `langbot-plugin>=0.7.38,<0.8`。请配套使用同一工作树的 Core、Plugin Runtime 和 SDK。已发布的 Core 4.12.4 自带 SDK 0.7.37，无法执行新版运行器。CI 用 0.7.36 和 0.7.37 验证安装时拒绝，再用仓内 SDK 验证实际执行。

当前清单中的 4.12.4 是本仓库开发版本。发布前需先发布带文件接口的 SDK，确认首个配套 Core 发布版，再更新各插件的最低 Core 版本以及 `tests/test_turn_sdk_contract.py` 的 `FIRST_CORE_WITH_SDK`。

## 文件交付

- 自己生成字节时，读取 `ctx.files.inputs()`，用 `await ctx.files.add(name, data, mime_type=...)` 选定结果。
- 远程服务通过 `run_files.remote_outputs` 绑定同一份文件登记。插件负责识别当前响应的产物、校验来源、下载和提供稳定的来源 ID。私有任务只接受允许名单中的文件。Coze 和百炼通过 SDK 的网关接收回调。
- 本地编程运行器通过 `run_files.local_outputs` 管理本轮临时目录。程序显式选择文件。目录清理后仍可使用已登记的句柄完成交付。
- 交付统一由 `Runner.invoke` 在成功结束时完成。编写测试时也从这里进入。不要在插件中重复调用收尾方法。失败、取消或丢失投递回执时禁止自动重发。

## 仓库边界

本目录不实现 LangBot EventGateway、事件订阅、事件通知、调度器或事件分发。这些系统属于 LangBot 宿主端或独立的事件相关分支。

本目录中的插件消费 LangBot 传入的 `RunnerContext`：

- `ctx.event`：事件优先的触发元数据。
- `ctx.conversation`、`ctx.actor`、`ctx.subject`：当前运行范围的元数据。
- `ctx.input`：当前用户或事件输入，包含多模态内容和 sandbox path / URL 等附件引用。
- `ctx.context`：上下文访问句柄、游标、内联策略和可用的拉取接口。
- `ctx.resources`：当前运行范围内已授权的模型、工具、知识库和存储能力。
- `ctx.state`：宿主端投影给当前运行的小型状态。
- `ctx.runtime`：截止时间、追踪标识、迁移适配路径中的查询标识，以及宿主端运行时元数据。
- `ctx.delivery`：当前投递面和流式输出 / 编辑能力。
- `ctx.config`：运行器绑定配置。
- `ctx.adapter`：迁移期入口适配字段；它不是协议 v1 核心字段。当前仅允许承载一次性入口元数据，例如 `ctx.adapter.extra.params` 里的业务参数；不应承载提示词、历史、RAG 结果、工具结构或已授权资源。

LangBot 默认不会内联完整历史。如果运行器需要更多上下文，应使用已授权的拉取接口，例如历史、事件、状态或存储接口。

## 外部执行器访问 LangBot 资产

进程内运行器，例如 `local-agent`，应直接调用 `RunnerAPIProxy`。

外部执行器通过 SDK 提供的 MCP 桥访问本轮资产。先调用 `langbot_list_assets` 看当前可用项。需要工具参数时传 `include_schemas=true`，宿主只返回有详情权限的参数。历史记录等接口还需要对应的 `ctx.context.available_apis` 授权。

- 知识库由处理器选择。Dify、Coze、Langflow、n8n 和 DashScope 需要启用 LangBot 资产并配置回调地址。
- 用 `langbot_activate_skill` 读取选中的 Skill，还要授权宿主的 `activate` 工具。独立 Agent 的 `allowed_skills` 缺省或为 `null` 时沿用全部可见 Skill，空列表表示禁用。
- 上述五个工作流和三个编码 Runner 都通过 `workspace_operations: ['*']` 提供 Core 公开给插件的全部工作区操作。在「插件权限」勾选允许该安装使用的操作，再在 Agent 或聊天中选取模型可用的子集。自动安装不新增工作区授权，升级保留有效选择。模型通过 `langbot_call_workspace_operation` 调用，自建桥使用 `ctx.api.workspace.call_selected`。旧版 Core 无法识别这个声明，请先升级 Core。
- 在 Agent 监控里展开运行详情，查看 `runner_diagnostics` 中的实际能力、已授权数量和所选资源中不可用的数量。`skill_activation` 表示本轮同时具备可见技能和激活工具。实际调用次数请查看工具事件。

### 复用 SDK 组件

从 `langbot_plugin.api.agent_tools` 按需导入。以下组件从 SDK 0.7.35 起提供。

- CodexAgent、ClaudeCodeAgent、ACPAgentRunner 已弃用。旧配置继续生效，SDK 启动本地编程工具的路径不再新增功能。新接入请使用 [lbctl 运行时](../../docs/zh/deploy/lbctl.mdx)。
- 编码类 Runner 使用 `coding_relay` 对接用户端 daemon，`runtime_support` 管理工作目录和子进程，`steering.run_with_steering` 处理追问和会话续接。示例见 [Codex](codex-agent/pkg/native_cli.py)。
- 需要让外部工作流回调的 Runner 使用 `async_asset_gateway.register_assets`。监听器归当前组件所有，每次运行结束时释放自己的注册。示例见 [Dify](dify-agent/components/runner/default.py)。
- 同步厂商 SDK 可由 `vendor_process.vendor_stream` 在子进程执行。插件传入自己的 worker 路径并负责协议转换，`reasoning` 提供流式思考标签过滤和输出限制。示例见 [DashScope](dashscope-agent/pkg/dashscope_client.py)。

## 插件列表

| 插件 | 运行器标识 | 替代对象 | 说明 |
| --- | --- | --- | --- |
| `acp-agent-runner` | `plugin:langbot-team/ACPAgentRunner/default` | - | Agent Client Protocol 统一编码智能体集成 |
| `claude-code-agent` | `plugin:langbot-team/ClaudeCodeAgent/default` | - | Claude Code CLI 专属集成 |
| `codex-agent` | `plugin:langbot-team/CodexAgent/default` | - | Codex CLI 专属集成 |
| `deerflow-agent` | `plugin:langbot-team/DeerFlowAgent/default` | `deerflow-api` | DeerFlow LangGraph 集成 |
| `dify-agent` | `plugin:langbot-team/DifyAgent/default` | `dify-service-api` | Dify 应用集成 |
| `multica-agent` | `plugin:langbot-team/MulticaAgent/default` | - | 与选定的 Multica 智能体直接对话 |
| `n8n-agent` | `plugin:langbot-team/N8nAgent/default` | `n8n-service-api` | n8n 工作流 webhook 集成 |
| `coze-agent` | `plugin:langbot-team/CozeAgent/default` | `coze-api` | Coze（扣子）机器人集成 |
| `dashscope-agent` | `plugin:langbot-team/DashScopeAgent/default` | `dashscope-app-api` | 阿里云 DashScope（百炼）集成 |
| `langflow-agent` | `plugin:langbot-team/LangflowAgent/default` | `langflow-api` | Langflow 流程集成 |
| `tbox-agent` | `plugin:langbot-team/TboxAgent/default` | `tbox-app-api` | 蚂蚁 Tbox（百宝箱）集成 |
| `weknora-agent` | `plugin:langbot-team/WeKnoraAgent/default` | `weknora-api` | WeKnora 智能体和知识库问答集成 |

官方 [LocalAgent](LocalAgent/README.md) 与 [RunnerDemo](RunnerDemo/README.md) 也维护在本目录。LocalAgent 直接调用 LangBot 托管的模型和工具，并保留独立测试。

## 协议 v1 对齐

外部服务运行器通常把 LangBot 输入映射为远端平台调用：

- 从 `ctx.input` 读取原始输入和附件。调度任务的原始文本可能为空。Codex、Claude Code 和 ACP 先处理控制命令和附件，再用 `ctx.get_turn_input()` 组装一次本轮任务与参考资料。LocalAgent 通过 `ctx.get_scheduled_task()` 和 `await ctx.get_prompt()` 读取结构化任务与提示。按接口选择一种方式，避免重复注入。
- 当目标平台需要时，从 `ctx.event`、`ctx.actor` 和 `ctx.subject` 读取事件、操作者和对象元数据。
- 从 `ctx.delivery` 和 `ctx.runtime` 读取投递和运行时决策。
- 从 `ctx.config` 读取静态运行器绑定配置。
- 尊重 `ctx.resources`，并通过 `RunnerAPIProxy` 访问任何由宿主端代理的模型、工具、知识、历史、事件、状态或存储。
- 使用 `ctx.context` 判断是否可以拉取更多历史或状态。
- 当第三方平台的完成事件或响应元数据提供 token usage 时，在 terminal `run.completed` 的 `usage` 字段上报最终聚合 usage；失败前已知的部分 usage 可随 `run.failed` 上报。不能观测 usage 时应省略该字段，表示 unknown，而不是 0。

Pipeline 适配字段只用于适配层：

- 业务参数可以出现在 `ctx.adapter.extra.params`。
- 不应从 `ctx.adapter.extra.prompt` 读取提示词数据。
- 如果运行器有静态绑定提示词，这类配置属于 `ctx.config.prompt`。如果需要有效提示词 / 指令数据，应在 `ctx.context.available_apis.prompt_get` 可用时通过宿主端提示词接口拉取。
- 历史不会通过 `ctx.bootstrap` 投递；需要更多上下文时应使用已授权的历史拉取接口。

不要依赖顶层 `ctx.params`、`ctx.prompt`、`ctx.messages` 或 `ctx.bootstrap` 作为协议 v1 字段。新的运行器代码应优先使用事件优先字段和拉取接口。

第三方智能体平台通常有自己的提示词、应用、机器人或工作流配置。除非某个具体平台集成明确需要这种映射，运行器不应把 LangBot 提示词重新解释为第三方平台提示词。

## 状态和历史

外部会话标识、会话期标识、工作流运行标识和检查点应存储在插件存储或宿主端状态接口中。运行器不应依赖 LangBot 内部会话 UUID 结构作为私有实现细节。

推荐模式：

- 使用 `RunnerAPIProxy.state_set(...)` 等宿主端状态接口或插件存储保存外部会话期标识。
- 只在需要时分页或搜索转录历史。
- 大型载荷应由 sandbox 或目标平台保存为 path、URL 或平台原生引用，不应通过 LangBot 额外维护一套文件持久化接口。
- 当运行器希望 LangBot 持久化小型 JSON 状态时，返回 `state.updated`。
- 当运行器生成文件或大型输出时，返回 sandbox path、URL 或平台原生引用。

## 运行中的追问与恢复

声明 `spec.capabilities.steering: true` 后，直连 Agent 和 Chat 会把普通追问送给同一工作区、机器人、处理器、Runner、会话和线程中的活跃运行。等待交互的运行优先。带新附件的普通消息走独立运行，以便为附件建立新的访问引用。

- Runner 应在所有传输路径上处理追问。没有 `ctx.context.available_apis.steering_pull` 时按单轮执行。
- ACP、Claude Code 和 Codex 复用 `steering.run_with_steering`，每轮结束后续接原生会话。支持 `steering_ack` 时，每次只领取一条，完成对应轮次后确认。未确认的普通追问可以在下一次匹配的运行中重投，交互回答仅限原运行。外部动作完成后、确认前中断可能造成重复执行。旧宿主保留拉取即消费语义。
- `run_retry()` 用当前配置和授权重新执行。对宿主执行的任务会创建新的 Run。外部队列继续使用原有重新入队逻辑。
- `run_resume()` 从最新的已提交检查点继续运行。LocalAgent 恢复工具调用和结果，三个编码 Runner 续接原生会话。检查点缺失、工具结果未确认、输入无法还原或原生会话不可恢复时会明确失败。重复请求同一来源的恢复会复用进行中或已完成的恢复任务。
- 声明 `spec.resume: true` 的 Runner 能够在不依赖消息增量、进度和日志的情况下恢复时，可加上 `spec.resume_checkpoint: committed_events`。宿主保留原事件游标，省略这些临时帧。
- Codex 和 Claude Code 还声明了 `spec.resume_questions: true`。显式恢复时，宿主可向原提问对象重新发出因运行中断而取消的单个文本问题。新请求有独立 ID 和期限。旧按钮失效，审批和多字段表单不会重发。

## 开发

### 环境要求

- Python 3.11+
- `uv` 包管理器

### 安装依赖

本目录的 `uv sync` 使用仓内 SDK。独立部署时，先将 Plugin Runtime 和用户端 daemon 环境中的 `langbot-plugin` 升到插件 `requirements.txt` 要求的版本，再更新插件。Runtime 不会为每个插件另装 SDK。

```bash
cd plugins/Runner  # from the repository root
uv sync --locked --dev
```

### 运行测试

```bash
uv run pytest
```

### 运行代码检查

```bash
uv run ruff check .
```

## 架构

- 每个运行器插件都是 `Runner/` 下的独立目录，不使用 `packages/<plugin>` 结构。
- 本仓库作为插件集合分发，不作为可导入的 `langbot_runner` Python 包使用。
- 每个插件声明一个或多个 Runner 组件。
- 所有运行器都使用 Runner 协议 v1。
- 宿主端授权限定在单次运行范围内，并通过 `run_id`、`ctx.resources` 和调用方插件身份执行校验。
- Pipeline 适配转换由 LangBot 宿主端在调用运行器前完成；本仓库不拥有 Pipeline 内部逻辑。

## 相关仓库

- [LangBot Plugin SDK](../../sdk/)：插件开发 SDK 和运行时（LangBot 仓库 `sdk/`，PyPI 包 `langbot-plugin`）。
- [LangBot](https://github.com/langbot-app/LangBot)：LangBot 主应用和 Host 实现。
- Runner Protocol v1：见 LangBot 仓库中的 `LangBot/docs/agent-runner-pluginization/PROTOCOL_V1.md`。
