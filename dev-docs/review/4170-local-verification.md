# LangBot #4170 本地验证

基线为 `37901ca95`。本次验证使用 macOS、Python 3.11.16、仓库内的 SDK 和 LocalAgent。模型请求使用脚本化 Provider 或本机 HTTP/SSE 服务。所有计数按测试组单独列出，组间有重复。

## 数据与兼容性

SQLite 与 PostgreSQL 15.19（独立容器，pgvector 0.8.1）均跑过空库启动和历史库升级。专项回环测试用两个工作区、两个 Provider、四个模型，分别写入空列表、单值、组合值和含未知值的列表。每次迁移后反射真实表结构，按 UUID 比较所有行。

| 阶段 | SQLite 和 PostgreSQL 的实测结构与数据 |
| --- | --- |
| 0081 | 专项测试表含 `abilities JSON NOT NULL` |
| 0082 和重复升级 | 旧列不存在，四行的 UUID、工作区、Provider、名称、排序、推理设置、上下文长度与高级参数保持原值 |
| 降回 0081 | 恢复 JSON 非空列，四行均为 `[]` |
| 再升 0082 | 再次删除旧列，其余值保持不变 |

回滚要恢复历史勾选值时，须使用升级前备份。专项表没有模拟聊天绑定。历史库和模型绑定另由各自的测试覆盖。

在 `test_model_service.py` 中，旧客户端创建输入为
```json
{"name":"New LLM","provider_uuid":"provider-uuid","abilities":["legacy"],"llm_abilities":["unexpected"],"extra_args":{}}
```
插入语句不含两个旧字段。仅提交旧字段的更新没有写库或重载。独立序列化用例校验的输出片段为
```json
{"reasoning_config":{"level":"high"},"reasoning_capabilities":{"supported":true,"levels":["provider_default","low","high"],"source":"litellm"}}
```
以上是服务层断言，使用合成数据。Cloud 与 Space 测试使用模拟目录，覆盖旧载荷、重复同步和配置保留。

## 请求与工具证据

- 在 `test_local_runner_fake_provider.py` 中，真实 Core 加载仓库内 LocalAgent，经 SDK Runtime 调用本地假模型。两图请求首轮为 `att-1`、`att-2` 两个引用，图片数为 0。模型调用 `langbot_read_input_attachment({"ref":"att-2","mode":"native"})`，Host 读取记录仅有 `att-2`。下轮图片数为 1，数据 URI 的 MIME 和完整字节与第二张一致。两次运行分别开关知识库工具，均断言计数与生成用到的工具名称、描述和参数一致。Box 绑定次数均为 0。
- 原生 PDF 的计数和生成分别模拟明确拒绝。模型发起一次读取，拒绝一次，原工具调用 ID 下出现含文档标记和 `text_only` 的提取结果，重试请求不含 PDF 字节。未选择的附件不因回退而读取。纯图片扫描件没有可提取正文时不自动重试。
- Daily 中将节点状态设为满额，按当前时间和推进 3601 秒两组运行。纯文本、忽略图片、读取图片、未授权四种场景查询 Box 状态均为 0 次。调用 `exec` 时状态查询为 1 次，工具结果含配额错误。各场景实际申请次数均为 0。使用的是模拟状态接口。
- 知识库先只发送图注和引用。存储测试检查选中第二张时只返回该预览，工具回执被压缩掉或权限撤销后不再发送图片。跨运行或过期引用不能读取。

## 本地回执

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

尚未实测真实 QQ 投递、线上模型服务商、真实 Cloud/Space 目录、完整 Daily 和 Docker Box 后端矩阵。浏览器用例使用模拟管理接口，未覆盖全部真实浏览器导入导出流程。

## 静态检查与基线差异

Ruff、Prettier、模块依赖图、SDK 工作区代理、配方生成与 `lbs` 校验通过。对基线归档和工作树分别运行助手文档检查，均有两处旧版知识库迁移文案与生成源不一致，涉及 `articles/langbot-v490-rag-plugin-architecture.txt` 和 `usage/knowledge/readme.txt`。保留基线中无关的迁移说明，仅同步本次配图工具的文案。
