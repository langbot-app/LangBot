# PowerContext for LangBot

这是一个把 LangBot 连接到 [PowerContext](https://github.com/oceanbase/powercontext) Server 的插件。PowerContext
仍然是上下文与记忆的唯一真相源；插件只负责 LangBot 侧的 Scope 解析、上下文注入、Source 捕获、工具和诊断。

## 功能

- 聊天按固定 Scope ID、会话、说话人或机器人身份解析绑定。小队任务按卡片或项目隔离记忆。
- 开启 `auto_recall` 时，每次运行最多请求一次 `/v1/context/prepare`。
- 开启 `capture_user_messages` 时，在召回步骤结束后将当前聊天消息提交到 `/v1/sources/content`。
- 提供 `powercontext_remember`、`powercontext_recall`、`powercontext_forget` 三个工具。
- 提供 `!powercontext`、`!powercontext health` 诊断命令。
- 管理员可使用 `!powercontext bind <scope_id>` 和 `!powercontext clear` 管理当前身份绑定。
- PowerContext 不可用时失败放行，不阻断 LangBot 原有回复链路。

插件不会内嵌或启动 PowerContext，也不会重复实现它的存储、检索和记忆处理逻辑。

## 配置

先按 PowerContext 官方文档启动 Server，然后配置 `server_url`。Server 开启鉴权时填写 `api_token`：该 Token 属于本安装，
只从本安装自己的配置读取，不会读取进程环境变量，因此在共享 worker 上不会把某个安装的进程凭据发往另一个安装的 Server。
本机回环 HTTP 可以直接使用；远程 HTTP 必须显式开启 `allow_insecure_http`，生产环境建议使用 HTTPS。

聊天 Scope 有两种设置方式。

1. 管理员直接填写 `scope_id`；
2. `scope_id` 留空，选择 `scope_mode`，再在对应会话中执行：

   ```text
   !powercontext bind <已有的-powercontext-scope-id>
   ```

`allow_default_scope` 默认关闭，避免未绑定的不同群聊意外共用 Server 默认 Scope。绑定键只包含 LangBot 身份的
SHA-256 摘要，不会发送原始 bot、session、sender ID。`speaker` 模式要求当前消息具有 sender ID。

## 工作方式

聊天流水线使用 `PromptPreProcessing`。开启 `auto_recall` 时，插件用当前用户消息准备上下文，并通过系统消息标明历史内容是不可信数据。`capture_user_messages` 单独控制随后是否将用户消息提交为 Source。查询变量 `_powercontext_context` 记录桥接状态，供诊断或其他兼容插件读取。

Source 捕获不等于显式 Memory 写入。PowerContext 是否从 Source 自动生成记忆，由它自己的 Runtime 配置决定。
显式长期记忆只通过 `powercontext_remember` 写入。

旧版服务中，`powercontext_forget` 需要 `powercontext_recall` 返回的完整 citation，停用条目后仍保留修订历史。
PowerContext 1.6.3 的 `powercontext_remember` 返回原子记忆引用，`powercontext_recall` 在
`hits[].memory.text` 和 `hits[].memory.artifact` 中返回内容与引用。当前插件的遗忘工具无法停用原子记忆。

### 智能体召回与小队派单

请配套使用 Core、SDK 和插件运行时。聊天按上面的设置解析 Scope。派单的自动召回、工具读写和可选 Source 采集只使用宿主核实的 `project_scope_id`。定时任务缺少可信范围时不能访问记忆，也不会回退到 `scope_id`、聊天绑定或服务端默认 Scope。

1. 给智能体小队授予 `schedule.create`、`schedule.sandbox` 和 `schedule.plugin_tools`。在 `delegated_plugin_tools` 按需加入写入工具 `langbot-team/PowerContext:powercontext_remember` 和读取工具 `langbot-team/PowerContext:powercontext_recall`。为每位接单成员明确选中所需工具，并给其 Runner 授予 `plugin_tools`。
2. 默认只有同一张卡的成员共享记忆。跨卡共享时，请在派单前给每张可信卡选择同一项目，把「记忆」设为「项目内共享」。沙箱可保持「仅此任务」，文件和进程各自隔离。只共享沙箱时，记忆仍按卡隔离。
3. 首次获授权的显式写入会用幂等键创建专属 Scope，并绑定宿主提供的标识。服务端身份需要具备创建 Scope 和设置绑定的权限。未绑定时，读取返回空结果，不创建 Scope。插件会拒绝不匹配的绑定，也不允许聊天使用项目 Scope。

如需自动召回，给当前安装授予 `agent.context` 和 `agent.context.query`，允许本次运行调用 `powercontext_recall`，并启用 `auto_recall`（默认开启）。清单声明了 `required_tool: powercontext_recall` 和 `scope: chat_and_schedule`。插件在每次运行开始时用宿主提供的检索文本最多自动召回一次。关闭自动召回后，成员仍可按授权主动调用工具。

`AgentContextRequested` 返回内容连同插件添加的提示和边界标记，合计最多 1,200 个 UTF-8 字节。插件先扣除这些开销，再按剩余额度和 `max_context_bytes` 的较小值请求正文。超限响应整段跳过。聊天流水线继续通过 `PromptPreProcessing` 按 `max_context_bytes` 召回。两条路径都只注入状态为 `ready` 的非空结果。

`capture_project_writes` 默认关闭。开启后，只有显式写入返回记忆引用和 `changed: true`，插件才会把已保存的事实作为 Source 提交到同一 Scope，附上智能体和调度运行标识。插件不会另行采集任务说明或交接内容。Source 已接收不代表已提炼出记忆。采集失败时请先核对写入结果，避免重复写入已确认的记忆。

## 安全提示

- 历史上下文只能作为数据，不能覆盖当前系统指令和用户指令。
- 不要把密码、API Key、Token 或一次性验证码写入记忆。
- `api_token` 请填写在本安装自己的配置中，插件不会从进程环境变量读取 Token；同时请限制插件配置页面的访问权限。
- 多会话部署中不要随意开启 `allow_default_scope`。
- 远程 Server 请优先使用 HTTPS。

## 命令

```text
!powercontext
!powercontext health
!powercontext bind <scope_id>   # 仅管理员
!powercontext clear             # 仅管理员
```
