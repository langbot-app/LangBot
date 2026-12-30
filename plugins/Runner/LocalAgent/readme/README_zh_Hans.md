# Local Agent

Local Agent 是 LangBot 官方的进程内运行器。它在 LangBot 插件进程中完成提示词组装、模型调用、工具循环、知识库检索、上下文压缩和技能调用，适合使用 LangBot 托管模型与工具的通用 Agent 场景。

## 运行器 ID

`plugin:langbot-team/LocalAgent/default`

## SDK 兼容性

此版本要求 `langbot-plugin>=0.7.38,<0.8`。请使用同一工作树的 Core、插件运行时和 SDK。版本不匹配时，运行时会在加载 Runner 前拒绝该插件包。CI 使用 `uv.lock` 和仓内 SDK 验证接口与行为。

LocalAgent 通过 `ctx.get_scheduled_task()` 读取宿主核实过的任务，通过 `await ctx.get_prompt()` 获取本轮参考资料。后续工具循环复用这份上下文。

## 主要能力

- 支持主模型与 fallback 模型切换。
- 支持流式与非流式模型调用。
- 支持 LangBot 工具调用，并可选择同批工具并行或串行执行。
- 支持多知识库检索、重排和 Top-K 控制。
- 支持文本、图片、音频和文件等结构化输入。
- 支持基于模型上下文窗口的 token 预算与自动压缩。
- 支持 Host 管理的技能发现、激活和注册工具。
- 支持运行中断和同一会话内的 steering 跟进消息。

## 工作方式

LangBot 负责运行信封、资源授权与结果投递；Local Agent 负责 Agent 循环。每次运行会收到当前事件、输入、会话句柄、授权资源和运行时信息。需要历史、模型、工具、知识库或状态时，插件通过 `RunnerAPIProxy` 调用 Host API，不直接访问 LangBot 内部管理器。

典型流程如下：

1. 获取预处理后的有效提示词和授权的历史记录。
2. 组装当前输入、历史、RAG 结果、技能提示和工具定义。
3. 使用 Host token 计数 API计算上下文预算。
4. 必要时生成或复用会话级压缩摘要。
5. 调用模型并处理工具调用，直到得到最终回复或达到迭代上限。首轮回答既没有文本也没有工具调用时，视为空回复：先按顺序切换到下一个备用模型；没有备用模型时，运行以 `runner.empty_response` 失败，由流水线按异常处理设置回复用户，不再当作成功静默结束。工具执行后的空结束仍视为正常完成。
6. 将流式增量、工具事件、状态更新和最终结果交给 LangBot 投递。

## 配置

| 字段 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `model` | `model-fallback-selector` | 是 | 主模型为空，fallback 为空，reasoning 为 {} | 选择主模型及备用模型 |
| `timeout` | `integer` | 否 | `300` | 整次运行超时秒数；`0` 或 `null` 仅关闭插件本地超时，Host 截止时间仍有效 |
| `prompt` | `prompt-editor` | 是 | `You are a helpful assistant.` | 默认系统提示词；Host 提供有效提示词 API 时优先使用预处理后的结果 |
| `remove-think` | `boolean` | 否 | `false` | 请求模型适配器移除思考内容 |
| `knowledge-bases` | `knowledge-base-multi-selector` | 否 | `[]` | 用于 RAG 的知识库 |
| `advanced-settings` | `boolean` | 否 | `false` | 展开检索、工具、超时和上下文管理的高级参数；仅影响表单显示 |
| `date-grounding` | `boolean` | 否 | `true` | 注入当前 UTC 日期，并提醒核实时效信息 |
| `knowledge-tool-enabled` | `boolean` | 否 | `true` | 允许模型用 `knowledge` 工具主动补查已选且获授权的知识库。默认保留自动检索。支持段落阅读的 Core 和 SDK 可在全文库中按命中块阅读上下文，或按文档分页阅读。 |
| `retrieval-top-k` | `integer` | 否 | `5` | 每个知识库请求的检索条数 |
| `rerank-model` | `rerank-model-selector` | 否 | 空 | 可选重排模型 |
| `rerank-top-k` | `integer` | 否 | `5` | 重排后保留的结果数 |
| `max-tool-iterations` | `integer` | 否 | `100` | 最大工具跟进轮数 |
| `tool-execution-mode` | `select` | 否 | `parallel` | 同批工具调用使用 `parallel` 或 `serial` |
| `max-tool-result-chars` | `integer` | 否 | `20000` | 注入下一次模型请求的工具结果字符上限 |
| `context-history-fetch-limit` | `integer` | 否 | `50` | 从 Host 历史 API 拉取的消息数 |
| `context-window-tokens` | `integer` | 否 | `-1` | 使用当前候选模型窗口；未知时按 8192 保护。正数为更低的本地上限，0 关闭预算 |
| `workspace-direct-threshold` | `integer` | 否 | `-1` | 比较工作区直接工具与渐进式披露的整次请求成本；非负数保留按操作数量选择的旧行为 |
| `context-injection-percent` | `integer` | 否 | `25` | 检索片段、技能目录、工作区领域概览共用的剩余输入空间百分比；设为 0 不注入这些可选内容，不撤销授权 |
| `context-reserve-tokens` | `integer` | 否 | `16384` | 为模型输出和 provider 开销预留的 token |
| `context-keep-recent-tokens` | `integer` | 否 | `20000` | 压缩时保留的近期历史 token |
| `context-summary-tokens` | `integer` | 否 | `8000` | 压缩摘要的最大 token |

Core 向 Runner 提供只读工具 `knowledge`，编辑文档需单独授权。LocalAgent 0.2.24 不再自行注册该工具。升级时请配套部署支持此工具的 Core，再恢复流量。

LocalAgent 0.2.24 绑定知识库后，默认开启主动检索（`knowledge-tool-enabled`）和自动检索（`knowledge-auto-retrieve`）。已保存的开关值优先，显式关闭后再添加知识库也不会重新开启。只想按需查库时，关闭自动检索并保留主动检索，模型不查库时检索次数为零。两项都关闭时不检索。其他插件仍可能独立召回记忆。

模型可用 `knowledge` 的 `list`、`search`、`read` 列库、搜索和阅读原文。搜索范围限于已选且获授权的库。指定单库用 `kb_id`，指定多库用非空且不重复的 `kb_ids` 数组。结果为空时先看 `failed_kb_ids`，区分未命中与检索失败。

## 上下文管理

每个候选模型分别计算输入和输出空间。自动工具模式比较带完整 schema 和必要路由提示的两种请求：多操作场景下，若直接模式比渐进模式多花的 token 不超过后者剩余空间的 1/8，优先直接调用以省去发现步骤；单操作场景下放宽至 40%，避免多轮发现反而把同一份 schema 重读进历史。首轮成功后不再换模式。发送前按预算选取完整检索块、技能条目和领域描述，不写入历史，也不为它们截断当前问题或必要指令；在剩余空间充裕时，系统级的技能与领域目录会在多轮工具调用间保持稳定以利于前缀缓存复用。

只有 Host 和模型接口声明支持时，才向实际请求传递输出上限和留给知识库图片的注入余额；旧 Host 及 Codex 订阅等未支持的接口只做输入预算。协商了输出预算的接口如果最后无法计数，会明确失败，不能拿纯文本估算代替最终检查。Host 计数不是远端账单或延迟的保证。已保存的正数窗口上限和非负工具阈值继续生效，设为 `-1` 才切换自动模式。历史分页、工具授权和大结果存储这次不变。

Local Agent 不按固定对话轮数截断历史，而是按最终 provider 消息和工具 schema 的 token 数进行预算。超过输入预算时，会通过授权模型生成结构化摘要，并保留近期历史。Host 支持状态 API 时，摘要会以会话级 checkpoint 持久化；下次运行可从 checkpoint 游标之后继续拉取历史。

如果 provider 在尚未输出内容前返回上下文溢出错误，Local Agent 会跳过可选注入并使用更激进的预算再压缩一次，然后重试当前模型调用一次。Host 无法计数时，纯文本可退回保守估算；媒体无法安全估算时停止，不把估算当作实测。

## 工具与大结果

工具调用通过 Host 授权列表执行。过大的工具结果只向模型提供有界预览；工具明确返回的路径、URL 或其他外部引用会被保留。工具可返回顶层 `terminate: true`，当同批所有工具结果都请求终止时，Local Agent 会跳过额外模型调用并结束当前运行。

## 技能支持

当 Host 提供技能资源并允许 `activate` 或 `register_skill` 工具时，Local Agent 会将可见技能事实加入模型上下文。技能包、挂载路径和可见性策略由 LangBot 与 Box 管理，Local Agent 只负责把授权能力呈现给模型并转发工具调用。

## 权限与安全边界

插件声明并使用以下 Host 权限：

- 模型：`count_tokens`、`invoke`、`stream`、`rerank`
- 工具：`detail`、`call`
- 知识库：`list`、`retrieve`
- 历史：`page`

“Local”表示 Agent 循环运行在本地插件进程中，并不表示模型可以访问运行机器的任意文件。文件和沙箱操作必须通过本次运行授权的 Host 或 Box 工具完成。

## 开发与测试

```bash
uv sync --locked --extra dev
uv run --no-sync pytest -q
uv run --no-sync ruff check .
```

在本插件目录执行以上命令。`uv` 通过 `../../../sdk` 加载同一工作树的开发版 SDK。

## 当前边界

- 不负责 EventGateway、事件订阅、调度器或事件广播。
- 不绕过 `ctx.resources` 访问未授权模型、工具、知识库或平台 API。
- 不在插件实例上保存可变的跨会话状态；需要持久化时使用 Host 管理的状态或存储接口。

## 原生运行器迁移说明

以上字段属于**每条流水线的 Runner 绑定配置**（`ai.runner_config[plugin:langbot-team/LocalAgent/default]` / 解析后的
`binding.runner_config`），不是插件全局配置。`model.reasoning` 默认 `{}`，按模型 UUID
保存 provider-neutral 等级：`provider_default`、`disabled`、`enabled`、`minimal`、`low`、
`medium`、`high`、`xhigh`、`max`。Host 必须从描述符声明的模型选择器读取配置，在运行开始时
冻结到授权快照，并对主模型、fallback、工具跟进与摘要请求使用请求级模型副本。插件不生成
供应商参数，也不扩展 SDK/wire；需要支持该桥接的 Host，单纯保存配置不代表推理等级已生效。
`remove-think` 只控制思考输出过滤，不代表推理强度。

`date-grounding=true` 默认在 token 预算计算前注入当前 UTC 日期与时效信息核实提示，
并保留静态或 Host 有效提示词。UTC 不等于推测用户时区；已有独立日期提示时可设为 `false`。
SDK 支持的结构化提示词内容与消息元数据会保留；无效内容显式报错，不再静默丢弃。

迁移采用新默认：token 预算与 checkpoint 压缩替代 `max-round`，不做轮数到 token 的伪换算；
工具结果上限 20000 字符、总运行超时 300 秒、工具跟进上限 100 轮；保留有界且独立的 RAG 上下文。
`timeout=0`/`null` 只关闭插件本地超时，不能取消 Host 截止时间。`retrieval-top-k=5` 为每个知识库
请求 5 条，无重排时合并后也最多保留 5 条；有重排时使用 `rerank-top-k=5`。

保留 `tool-execution-mode=parallel` 默认以并发执行独立工具，结果仍按源顺序返回。
**结果排列不代表执行顺序**，有副作用或依赖顺序的操作可能竞争，应选择 `serial`；
两种模式均不能扩大 Host 授权范围。工具、MCP 附件/可见性、技能、Box 会话隔离由 Host 管理，
不可移到插件全局配置。旧 `knowledge-base` 和字符串 `model` 分别需要显式迁移为
`knowledge-bases` 与模型选择器；旧历史与 Box 文件共享范围必须另行分析，压缩不等于数据导入。

## Box 沙箱

`box-enabled` 控制是否使用沙箱。`box-session-id-template` 默认 `{launcher_type}_{launcher_id}` 按聊天复用，使用 `{global}` 可在工作区共享，也支持 `{sender_id}`、`{bot_id}`、`{run_id}` 和请求变量。只读附件不会打开 Box。执行命令时直接使用 Host 提供的完整路径，按需导入引用的附件并创建本轮 outbox。调用 `export_box_files` 交付选中的文件。
