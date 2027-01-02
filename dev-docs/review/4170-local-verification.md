# LangBot #4170 本地验证

首轮基线为 `37901ca95`，后续验收基于 fork 的 `52558e2`。本地使用 macOS、Python 3.11.16、仓库内的 SDK 和 LocalAgent。模型请求使用脚本化 Provider 或本机 HTTP/SSE 服务。所有计数按测试组单独列出，组间有重复。

## 专项验收与原始回执

下表链接到本轮实测记录。每行是一条独立的 JSON 记录。测试仅使用合成数据，记录中不含请求头、密钥、系统提示或媒体原文。

| 回执 | 采集位置与核对方法 |
| --- | --- |
| [双库结构和绑定](4170/database.jsonl) | SQLite 3.53.1 的 `PRAGMA table_info(llm_models)` 和 PostgreSQL 15.19 的 `information_schema.columns`。每种数据库的第 0 步列出种子模型和绑定，随后四步记录实际列、版本及逐行比较结果。 |
| [管理接口](4170/api.jsonl) | 从 `test_model_lifecycle.py` 的本地 HTTP 请求和响应中提取 13 条记录。保留测试模型的写入字段、响应键名、配置和值，省略嵌套的供应商对象。 |
| [附件与工具](4170/requests.jsonl) | 在脚本化 Provider 调用、Host 读取和模拟 ASR 边界采集。QQ 事件后缀 0 和 1 分别表示纯图与图文。输入侧记录类型、长度和 SHA-256，模型请求侧另记录 MIME。测试直接核对发送的 MIME 和完整字节。 |
| [Daily 配额](4170/quota.jsonl) | 按运行记录生成、读取、查询 Box 状态和申请 Box 的次数。运行名末两段为重发间隔秒数及轮次。20 次运行中仅 4 次 `exec` 查询了满额状态，均未申请 Box。 |
| [Daily 浏览器](4170/daily-browser.jsonl) | `LANGBOT_BROWSER_RESULTS` 输出按套件和用例分行，保留重启回执、页面、HTTP 状态与耗时。模型管理 12 项、发现 4 项均通过。 |

### 数据、语音与目录

- `test_model_flags_roundtrip_preserves_workspace_settings` 在 0081 专项模型表旁使用实际的工作区、星标、流水线和 Agent 表。每个工作区有两个模型，流水线和 Agent 的主备顺序相反。0082 升级、重复升级、降回 0081、再次升级后，六条绑定记录均未变更。回滚只恢复空列表。此处比较绑定数据，实际分派由独立的目录与工作流测试验证。
- `test_qq_and_mixed_inputs_only_send_selected_bytes` 还覆盖了启用语音识别的混合输入。正式语音识别阶段将 364 字节的 WAV 交给模拟 ASR，首轮 LLM 看到转写文本、PDF 和图片引用。选择 `att-2` 后只发送原 PNG，两个请求均不含 WAV 字节。测试将正式识别阶段的结果交给 Agent 输入构建器，未经过完整 Chat 预处理或线上识别服务。
- Cloud 测试重开 SQLite 连接并重建同步服务，轮换带旧字段和无旧字段的目录，完整同步均无增删改，保留工作区推理档位、上下文长度及高级参数。Space 测试四次打开同一数据库，每次同步两遍，只有首次创建和目录改名各写入一次。每次均核对星标和工作流实际分派。两者的目录源均为测试数据。

## 后续验收

### 升级后如何恢复旧推理设置

迁移保留已保存的推理档位。若旧模型曾依靠手动勾选启用推理，而当前 Provider 无法识别其档位，继续使用该档位仍会报错。打开模型编辑器，将旧档位重置为供应商默认并保存。若流水线主备模型或工作流节点另有显式设置，还需分别重置对应项。受管模型的设置由管理方维护。

工作流节点未设置档位时继承模型值。显式选择 `provider_default` 时，执行层跳过模型保存的档位。这样可以只修复当前节点，其他使用该模型的流程保持原状。测试覆盖了节点自身、模型和模型高级参数三处的 `high`，以及保存前无写入、保存后刷新和主备独立重置。

模型高级参数里的 `extra_args.reasoning_config` 优先于模型的 `reasoning_config`。在模型上重置会清除该高级参数并将模型档位设为 `provider_default`。Chrome 通过本地 Core 写入旧配置，重置后重新读取列表和详情，验证 UUID、温度、停止词数组和 `null` 值保持不变。

### 工具调用被拒绝时的行为

- 本地 HTTP 服务分别返回明确的工具不支持错误码、两种 Ollama 风格的错误体和 OpenAI 兼容参数拒绝。流式和普通请求共八种组合，每次均只收到一次含完整 `lookup` 定义的请求。返回 `unsupported_tools` 和本地化提示，不回显服务商的诊断文本。参数格式错误、内容审核和服务异常仍保留原有分类。
- 真实 Core、SDK 和 LocalAgent 配合脚本化模型。主模型拒绝工具后，备用模型调用一次授权的 `e2e_lookup` 并继续完成回答。三次请求都带查询工具，无 `exec`，工具定义与计数一致。
- LocalAgent 分别覆盖普通与流式调用都耗尽候选、首次输出为隐藏推理、已输出可见内容。前两项仅尝试主备各一次，后两项不切换模型。最终拒绝为 `runner.unsupported_tools`，不可重试。

### 补充证据

- `test_model_lifecycle.py` 通过真实 HTTP 管理接口创建模型，分别提交仅含旧字段和同时修改上下文长度的更新。详情、全量列表、按供应商查询和复制后的模型均无旧字段。SQLite 实表无旧列，原模型的上下文长度从 32000 变为 16000。
- Daily 在 Chrome 和本地 Core 上运行。首次设置、从含旧字段的模拟 New API 目录扫描添加、重复扫描、编辑、刷新和默认模型切换均通过。`test_catalog_sequences.py` 在 SQLite 中保留 UUID 导入，重开目录后核对原默认模型和导入模型的实际分派。
- `test_qq_and_mixed_inputs_only_send_selected_bytes` 离线构造 QQ 私聊、群聊、群聊 @ 的纯图和图文事件，模拟图片下载，经正式事件转换器、Bot 输入构建、Core、SDK 和 LocalAgent 到达脚本化模型。六种场景首轮仅给引用和元数据，读取后核对 PNG 的 MIME 与完整字节。
- 多附件入口依次传入 PDF、PNG 和 WAV。两个独立会话分别读取 `att-2` 和 `att-1`，下一轮各有一份与原件一致的媒体。再用独立会话选择 `att-3`，验证未配置转写时原生 WAV 读取返回 `artifact_read_unsupported`，下一轮不含任何附件字节。三个会话均未读取未选附件。计数与生成的工具定义一致，Box 绑定为 0 次。
- Daily 配额测试在同一模拟服务、同一会话内发起两次独立运行，分别验证立即重发和推进 3601 秒后重发。每轮检查状态查询、工具权限和 Box 申请次数。

| 后续测试组 | 结果 |
| --- | --- |
| 推理、工作流、目录、附件、QQ、工具与 Daily 语义回归 | 623 通过 |
| LiteLLM 请求、错误映射、插件调用、请求策略与多语言 | 376 通过 |
| LocalAgent 完整套件 | 645 通过，依赖安装使用本地索引 |
| 保留 UUID 导入及流水线迁移与资源绑定 | 98 通过 |
| HTTP 模型管理和 LocalAgent 端到端 | 16 通过，排除 11 个 Docker Box 用例 |
| Chrome Daily 模型管理和发现 | 两组通过，共 16 个场景 |
| Chrome 模拟接口的推理编辑、工作流与供应商操作 | 40 通过 |
| WebUI 单元测试与生产构建 | 355 通过，TypeScript 检查和构建通过 |

本轮未连接真实 QQ、线上模型服务商或线上 Cloud/Space，未跑完整 Daily 和 Docker Box 矩阵。管理接口中未找到独立的单模型文件导出入口。已验证可移植字段复制、扫描导入、保留 UUID 导入及流水线迁移，未验证完整浏览器文件导出再导入。QQ 多附件投递由 #4158 跟踪。

## 首轮数据与兼容性

SQLite 与 PostgreSQL 15.19（独立容器，pgvector 0.8.1）均跑过空库启动和历史库升级。专项回环测试用两个工作区、两个 Provider、四个模型，分别写入空列表、单值、组合值和含未知值的列表。每次迁移后反射真实表结构，按 UUID 比较所有行。

| 阶段 | SQLite 和 PostgreSQL 的实测结构与数据 |
| --- | --- |
| 0081 | 专项测试表含 `abilities JSON NOT NULL` |
| 0082 和重复升级 | 旧列不存在，四行的 UUID、工作区、Provider、名称、排序、推理设置、上下文长度与高级参数保持原值 |
| 降回 0081 | 恢复 JSON 非空列，四行均为 `[]` |
| 再升 0082 | 再次删除旧列，其余值保持不变 |

回滚要恢复历史勾选值时，须使用升级前备份。首轮专项表只检查模型，绑定检查见上方双库回执。

在 `test_model_service.py` 中，旧客户端创建输入为
```json
{"name":"New LLM","provider_uuid":"provider-uuid","abilities":["legacy"],"llm_abilities":["unexpected"],"extra_args":{}}
```
插入语句不含两个旧字段。仅提交旧字段的更新没有写库或重载。独立序列化用例校验的输出片段为
```json
{"reasoning_config":{"level":"high"},"reasoning_capabilities":{"supported":true,"levels":["provider_default","low","high"],"source":"litellm"}}
```
以上是服务层断言，使用合成数据。Cloud 与 Space 测试使用模拟目录，覆盖旧载荷、重复同步和配置保留。

## 首轮请求与工具证据

- 在 `test_local_runner_fake_provider.py` 中，真实 Core 加载仓库内 LocalAgent，经 SDK Runtime 调用本地假模型。两图请求首轮为 `att-1`、`att-2` 两个引用，图片数为 0。模型调用 `langbot_read_input_attachment({"ref":"att-2","mode":"native"})`，Host 读取记录仅有 `att-2`。下轮图片数为 1，数据 URI 的 MIME 和完整字节与第二张一致。两次运行分别开关知识库工具，均断言计数与生成用到的工具名称、描述和参数一致。Box 绑定次数均为 0。
- 原生 PDF 的计数和生成分别模拟明确拒绝。模型发起一次读取，拒绝一次，原工具调用 ID 下出现含文档标记和 `text_only` 的提取结果，重试请求不含 PDF 字节。未选择的附件不因回退而读取。纯图片扫描件没有可提取正文时不自动重试。
- Daily 中将节点状态设为满额，按当前时间和推进 3601 秒两组运行。纯文本、忽略图片、读取图片、未授权四种场景查询 Box 状态均为 0 次。调用 `exec` 时状态查询为 1 次，工具结果含配额错误。各场景实际申请次数均为 0。使用的是模拟状态接口。
- 知识库先只发送图注和引用。存储测试检查选中第二张时只返回该预览，工具回执被压缩掉或权限撤销后不再发送图片。跨运行或过期引用不能读取。

## 首轮本地回执

| 入口 | 结果 |
| --- | --- |
| Core 的 Provider、Cloud、模型服务、插件、Agent、预处理、工作流和负载相关测试 | 1412 通过，1 个 Windows 专用测试跳过 |
| LocalAgent 完整测试 | 635 通过 |
| Linux 容器 Python 3.12，LocalAgent 的 agent_core、run_assembly、box_lazy | 153 通过 |
| migration_branch_convergence、SQLite migrations、PostgreSQL populated_historical | 46 通过 |
| 执行 API、插件路由及 LLM 请求链路 | 153 通过，含 31 个本地 HTTP/SSE 与 SDK 兼容测试 |
| LocalAgent 运行时用例，排除 Docker Box 后端组 | 13 通过 |
| 知识库图片、文档版本、Runner Box、编排器 | 205 通过，52 个额外存储后端组合跳过 |
| Daily semantic 的 model_attachment_dispatch、catalog_sequences、model_dispatch、knowledge | 17 通过，其中 10 个附件和配额场景 |
| Chrome 的 reasoning-edit-semantics、provider-delete-footer、workspace-assistant | 54 通过，TypeScript 检查通过 |

运行时依赖下载超时后，使用本地环境的 Pydantic 依赖构建临时离线索引。Linux 重点测试复用纯 Python 包并使用锁文件哈希校验过的 Linux 原生包。未跑完整 Linux CI。Intel Mac 无锁定版 onnxruntime 的可用 wheel，本地 Core 环境未安装该包，cbor2 使用 5.9.0。未修改仓库依赖锁。

首轮未实测真实 QQ 投递、线上模型服务商、真实 Cloud/Space 目录、完整 Daily 和 Docker Box 后端矩阵。首轮浏览器用例使用模拟管理接口，未覆盖全部真实浏览器导入导出流程。

## 首轮静态检查与基线差异

Ruff、Prettier、模块依赖图、SDK 工作区代理、配方生成与 `lbs` 校验通过。对基线归档和工作树分别运行助手文档检查，均有两处旧版知识库迁移文案与生成源不一致，涉及 `articles/langbot-v490-rag-plugin-architecture.txt` 和 `usage/knowledge/readme.txt`。保留基线中无关的迁移说明，仅同步本次配图工具的文案。
