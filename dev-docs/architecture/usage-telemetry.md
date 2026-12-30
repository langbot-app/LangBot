## 共享契约 usage-telemetry-v1（三个子任务都必须严格遵守，改动须先在父 issue LANG-492 提出）

背景和决策见父 issue LANG-492 的设计评论。Rock 已确认：
- 自部署实例按天汇总即可；
- lbctl 要做到命令级；
- 不做任何纯前端漏斗/前端埋点；
- 用量明细保留 180 天。

原则：不新增上报请求，也不新增原始上报行。用量计数放在进程内存里，作为差值随现有 `instance_heartbeat` 一起发送。不采集任何用户内容：KB、文件、prompt 的名称，query，文件名，URL 和错误 message 都不发。

### 心跳采集边界

`Application.run()` 在各管理器初始化后组装 `RuntimeHeartbeatSource`，向心跳循环注入 `HeartbeatSource` 和发送函数。每轮重新读取活跃工作区和已加载资源。Cloud 对每个运行时注册表只遍历一次，再按工作区汇总。自部署实例保留数据库计数。配置类统计继续通过租户作用域和一小时缓存读取。告警模块只记录生效开关和渠道。

`telemetry/heartbeat.py` 负责组装匿名报文、调度和发送确认。增加指标时，由资源所属模块提供公开的统计接口，在 Core 中组装工作区快照。禁止向心跳循环传入整个 `Application`。模块依赖检查通过 `application_service_access` 限制服务查找，目前仅发送器保留工作区上报身份解析所需的两个服务。

### 1. heartbeat 新增字段（`features` 内）

```jsonc
{
  "usage": {
    "v": 1,
    "batch_id": "<uuid4，每个待发批次一个；重发同一批次时沿用原 id>",
    "since": 1731628800,           // 这批计数的起始 unix 秒
    "c": [["kb.file.ingest", {"engine":"langbot/rag-engine","parser":"builtin","ext":"pdf","outcome":"ok","err":"","dur":"<60s"}, 12]]
  },
  "kb_engines": ["author/name", ...],   // 当前已加载 KB 用到的引擎插件 ID，去重，最多 16 个
  "kb_full_text_count": 2,             // 全文检索
  "kb_vector_count": 1,                // 纯向量检索
  "kb_hybrid_count": 0,                // 混合检索
  "kb_legacy_count": 1,                // 旧版模式，含使用该模式的第三方引擎
  "kb_file_count": 123,                 // 无法得到时为 -1（Cloud runtime 和其他资源计数一样给 -1）
  "deploy_source": "lbctl",             // 取环境变量 LANGBOT_DEPLOY_SOURCE，只接受 ^[a-z0-9_-]{1,32}$，否则省略
  "deploy_tool_version": "0.4.1",       // 取 LANGBOT_DEPLOY_TOOL_VERSION，只接受 ^[0-9A-Za-z.+_-]{1,32}$，否则省略
  "lbctl_versions": ["0.4.1"],          // 本批次内见过的 lbctl UA 版本，最多 5 个
  "workflow_count": 3,                  // 工作流数量；无法得到时为 -1（2026-12 起）
  "workflow_table_count": 1,            // 工作流数据表数量；无法得到时为 -1
  "schedule_count": 4,                  // 未归档的定时任务数（成员、插件、工作流创建的，不含聊天提醒）；无法得到时为 -1（LANG-974 起）
  "schedule_active_count": 3,           // 其中正在运行（active、enabled、未手动暂停）的数量；无法得到时为 -1
  "schedule_reminder_count": 2          // 聊天中设置的未归档提醒数；无法得到时为 -1
}
```

- 四项检索模式计数按工作区统计已加载的知识库，排除草稿。空注册表上报四个 0，读取失败时四项均为 -1。未知模式不生成新字段。自部署的 `knowledge_base_count` 仍取数据库总数，可能与四项之和不同。
- `c` 是 `[metric, dims, count]` 三元组列表。每个 Workspace 每批最多 512 条（2026-12 前为 256）。
- dims 的 key 和 value 都只能取下表白名单。value 是不超过 64 字符的字符串，空值用 `""`。
- count 是 1..1000000 的整数。
- 只有一个周期内没有任何计数时才省略 `usage`。

### 2. metric 白名单（Core 只发这些，Space 只收这些，其余丢弃）

| metric | dims（全部必填，按此顺序） | 取值 |
| --- | --- | --- |
| `api.call` | group, method, client, status | group = RouterGroup.name；method = GET/POST/PUT/PATCH/DELETE；client = webui / lbctl / mcp / api_other；status = 2xx/3xx/4xx/5xx |
| `lbctl.cmd` | cmd, status | cmd 取 `X-LangBot-Client-Command`，须匹配 `^[a-z0-9-]+(\.[a-z0-9-]+){0,5}$` 且 ≤64 字符，否则记为 `other`；status 同上 |
| `lbctl.client` | version, os | 解析自 `User-Agent: lbctl/<version> (<os>/<arch>)`；version 规则同 deploy_tool_version；os = linux/darwin/windows/other |
| `kb.create` / `kb.update` / `kb.delete` | engine | engine = knowledge_engine_plugin_id（author/name），截断到 64 字符 |
| `kb.file.upload` | engine, ext, size | ext = pdf/docx/doc/md/txt/html/xlsx/csv/pptx/json/zip/other；size = <1M / <10M / <50M / >=50M |
| `kb.file.ingest` | engine, parser, outcome, err, dur | parser = builtin/plugin；outcome = ok/failed/cancelled；err = 异常类名（匹配 `^[A-Za-z0-9_.]{0,64}$`，成功时为 ""）；dur = <10s / <60s / <5m / >=5m |
| `kb.file.delete` | engine | |
| `kb.document.write` | action, by, outcome | action = create/save/edit/restore，by = webui/assistant/api/agent，outcome = ok/conflict/failed。每次进入文档写入服务计一次，版本或原文匹配冲突计入 conflict，其他失败计入 failed。lbctl 归入 api，其命令名称由 lbctl.cmd 另行记录。 |
| `kb.retrieve` | engine, origin, outcome, hit, dur | origin = pipeline/agent/workflow/plugin/webui_test/api；outcome = ok/failed；hit = empty/nonempty；dur = <500ms / <2s / <10s / >=10s |
| `kb.migration.run` | outcome | ok/failed |
| `ugc.share.preview` | type | prompt/skill/mcp/plugin |
| `ugc.share.submit` | type, mode, outcome, err | mode = new/update；outcome = ok/failed；err 同上 |
| `ugc.library.browse` | kind | messaging/agent/other |
| `ugc.prompt.apply` | kind | 同上 |
| `ugc.install` | type, source, outcome, unfilled | type = plugin/mcp/skill；source = market/community/local/github/other；outcome = ok/failed；unfilled = yes/no（仅 MCP 有意义，其他填 no） |
| `ugc.install.failure` | type, source, transport, err | 每次安装失败时与 `ugc.install`（outcome=failed）同时记一次。transport = stdio/remote（仅 MCP），其他为 none；err = 异常自带的 `code`（如 `mcp_stdio_disabled`、`extension_limit`），没有或不合规时取异常类名。不含错误消息、地址和参数 |
| `alert.state` | enabled, channel | enabled = yes/no；channel = auto/instance/space/off |
| `alert.settings.update` | enabled, channel | 同上 |
| `alert.incident` | rule, event | rule = pipeline_failures/model_failures/bot_offline/other；event = opened/resolved |
| `alert.delivery` | notice, via, outcome | notice = fired/reminder/resolved/test；via = email/space/webhook；outcome = ok/failed/rate_limited |
| `workflow.run` | trigger, outcome | 工作流的一次运行（试运行不计）。trigger = message/command/event/schedule/webhook/workflow（被其他处理器调用）；outcome = ok/failed |
| `workflow.step` | step, outcome | 一次运行里走过的每个步骤。step = `telemetry/usage.py` 的 `WORKFLOW_STEPS`（与 `workflow/graph.py` 的 CATALOG 一致）之一，否则 `other`；outcome = ok/failed |
| `workflow.step.detail` | step, detail, outcome | 有细分的步骤用了什么：start 的触发方式、operation 的操作 id、platform 的动作、tool 的来源、call/handoff 的目标类型、table 的动作。只取 LangBot 自己定义的值，否则 `other` |
| `workflow.step.error` | step, err | 失败步骤的异常类名（没有异常的失败记 `StepError`） |
| `workflow.size` | steps, dur | steps = <=3/<=10/<=30/<=100/>100；dur = <1s/<10s/<60s/<5m/>=5m |
| `workflow.test` | outcome | 试运行；试运行不计入其它 workflow 运行指标 |
| `workflow.save` | action, by | action = create/copy/update/restore/enable/disable/delete；by = webui/assistant/api |
| `workflow.design` | step, change, by | 保存时按步骤类型统计的增减（change = added/removed），by=assistant 即助手搭建的节点 |
| `assistant.conversation` | action | create |
| `assistant.turn` | kind, end, outcome, err | kind = message/approval/choice/continue；end = ready/approval/choice/paused/failed/stopped；outcome = ok/failed/cancelled；err = 会话错误代码 |
| `assistant.size` | rounds, tools, dur | rounds = 0/1/<=5/<=15/>15；tools = 0/1/<=5/<=20/>20；dur 同 workflow.size |
| `assistant.ktokens` | dir | input/output，单位为千 token，每轮向上取整 |
| `assistant.model` | source, outcome, err | source = official/own，不报模型名 |
| `assistant.tool` | tool, outcome | 助手内置工具名；outcome = ok/failed/denied |
| `assistant.operation` | operation, outcome | workspace_call 调用的操作 id |
| `assistant.skill` | skill | 读取的内置技能 |
| `assistant.output` | type, action | 产出或改动：资源类别（操作 id 去掉动词，如 `workflow.table`；导出文件为 `artifact`）+ create/update/delete |
| `assistant.approval` | decision | approved/declined/superseded |
| `assistant.feedback` | rating | up/down，不含备注 |
| `schedule.run` | action, owner, trigger, outcome, reason | 定时任务的一次运行（LANG-974）。action = agent/bot_message/conversation/workflow/plugin_handler/box_script；owner = user/plugin/workflow/conversation（聊天提醒）；trigger = schedule/manual/retry；outcome = ok/failed/skipped/misfired/cancelled/interrupted；reason = `SCHEDULE_REASONS` 中的原因代码，ok 时为 "" |
| `schedule.size` | action, dur, lag | 真正执行了的运行。dur = <1s/<10s/<60s/<5m/>=5m；lag = 开始时间相对计划时间的延迟，同一分桶，手动和重试运行为 "" |
| `schedule.circuit` | action | 连续失败导致熔断打开的次数 |
| `schedule.manage` | op, action, cadence, by | op = create/update/pause/resume/archive/delete/trigger/cancel_run/self_upsert（插件更新自己的任务；新建计为 create）；cadence = once/interval/cron；by = webui/assistant/api/plugin/agent。聊天提醒不计入 |
| `schedule.reminder` | op, cadence, by | 聊天提醒：op = create/cancel/pause/resume；cadence 只在 create 时有值，其余为 ""；by = agent（运行中的 Agent 工具）/command（`/remind`）/webui/assistant/api |

以上新增指标（LANG-811）的观测点在 `api/http/service/workflow_usage.py` 和 `assistant_usage.py`，取值范围见 `telemetry/usage.py` 的 `METRIC_ENUMS`。名称、文本、参数、结果、资源 id 和错误消息一律不进入这些函数的输出，未知值归一为 `other`。**Space 必须先上线对应白名单，再发布 Core。**

告警扩展（LANG-508）：`alert.state` 在每个 Workspace 的 heartbeat 构建时、取 usage 批次前计一次；只有实例和工作区同时启用时 enabled=yes，无设置行时采用 `default_enabled()`（默认关闭），channel 为保存的 email_channel。设置读取使用缓存，最多等待一秒；不可用时跳过，不影响心跳。`alert.settings.update` 在成功保存后使用工作区保存值计一次。

`alert.incident` 只计成功 INSERT 的 opened，以及 UPDATE 实际从 firing 转为 resolved 的行数（包括静默自动恢复）；重复触达、唯一约束冲突、0 行更新不计。多副本各自只计本副本成功的数据库变更。`alert.delivery` 按 dispatch（含测试发送）保存的每条投递记录计一次，sent 映射为 ok，失败和限流保留对应值。

告警维度非法值仅 rule 归一化为 other，其余丢弃整个计数；rate_limited 只允许用于 alert.delivery。批量增量必须是正整数，单次最多 1000000，仍遵守每 Workspace 的 key 上限和原有确认语义。关闭遥测时不记录任何告警计数，也不为心跳读取告警设置。仅上报上述枚举，不包含收件人、目标、错误文本或事件详情。

### 3. Core → Space 的确认语义

- Core 只在 `telemetry.send()` 返回 True 时，从计数器里**减去已发送的部分**。不能直接清零，因为发送期间可能有新的增量。
- 发送失败时保留该批次（同一个 batch_id），下一次连同新增量一起发。实现方式：把未确认批次和新增量合并成一个新批次，这时生成新的 batch_id。
- Space 用 `telemetry_usage_batches(batch_id)` 去重：已见过的 batch_id 直接忽略 usage，但 heartbeat 本身照常处理并返回成功。
- Space 对非法条目逐条丢弃，**绝不能**因为 usage 有问题而拒绝整个 heartbeat。

### 4. 存储与保留（Space）

- 新表 `telemetry_usage_daily(day date, workspace_uuid text, metric text, dims jsonb, dims_key text, count bigint, reporter_trusted bool, updated_at)`，主键 `(day, workspace_uuid, metric, dims_key)`，`count` 用 upsert 累加。
  - `dims_key` 是按 key 排序后的 dims 规范化 JSON。
  - `day` 取 Space 接收时间的 UTC 日期。
- 新表 `telemetry_usage_batches(batch_id text pk, created_at)`，保留 7 天。
- 新表 `content_events_daily(day, content_type, item_key, action, count)`，主键 `(day, content_type, item_key, action)`。
  - content_type = plugin/mcp/skill/prompt。
  - item_key = `author/name`。
  - action = view_detail/use/favorite/unfavorite/install/submit/approve/reject/unlist/relist/delete。
- 原始 heartbeat 行存入 `telemetry_events.features` 前必须删掉 `usage`。其余新字段体积很小，保留在 features 里。
- `telemetry_usage_daily` 和 `content_events_daily` 保留 180 天，`telemetry_usage_batches` 保留 7 天。都复用现有 retention ticker 分批删除。

### 5. 测试钩子

Core 新增一个未在文档中公开的环境变量 `LANGBOT_TELEMETRY_HEARTBEAT_SECONDS`（最小 30），用于覆盖 heartbeat 周期，方便 E2E 测试。不设置时行为不变。
# Message policy measurements

`command.run` counts `builtin`, `plugin` and `processor` outcomes (`ok`, `denied`, `failed`, `intercepted`). Only built-in command names are reported; other names collapse to `plugin`. The corresponding execution-node family is `command` with operation `builtin:<name>`, `plugin` or `processor`.

`policy.drop` and `message_policy` execution nodes record the rule, `bot|route` layer and `discarded` outcome. Rules: `access-control`, `group-respond-rules`, `rate-limit`, `ignore-rules`, `content-filter`, `outbound-content-filter`. `hook.intercept` identifies the lifecycle event and `output.transform` the action kind. Suppressed branches and telemetry-disabled instances send none of these observations.

### 6. 工作流（2026-12，LANG-746）

- `api.call` 的 MCP group 增加 `mcp:workflow`、`mcp:schedule`。
- 执行链：每次工作流运行都属于一条执行链。机器人事件触发的运行沿用该事件的链；定时、Webhook 和试运行没有平台事件，由 `WorkflowService._execute_traced` 自建一条链，根节点是模拟的 `platform_event`（`schedule.triggered` / `webhook.received` / `message.received`，`synthetic=true`），试运行标记 `debug=true`、`origin=webui|api`。运行在链上记一个 `family=runner, operation=execute, mode=workflow, runner=workflow` 节点（outcome success/failed/cancelled，步骤里的 Agent、工具和平台 API 节点都挂在它下面，error 已脱敏）；机器人路由投递时还有 `event_route` 节点 `mode=workflow`。Space 的节点 mode 白名单必须包含 `workflow`。
- 执行链 `resources.workflow`（LANG-811）：`run_count`，以及最多 8 次运行的 `runs[]`，每项为 `trigger`、`step_count`、`nodes`（各步骤类型的次数，始终完整）和 `steps[]`（`type`、`detail`、`outcome`、`ms`、`err`，按经过顺序，整条链合计最多 64 个）。由 `telemetry/resources.py` 的 `note_workflow_run` 写入，不新增节点行。

### 7. 定时任务（2026-12，LANG-974）

- 运行计数由 `SchedulerEngine.run_observer` 产生。`pkg.schedule` 不能依赖遥测，组合层（`core/stages/build_app.py`）把 `api/http/service/schedule_usage.run_observer(ap)` 挂上。引擎在两处调用：运行完成并写库成功后（`_complete`，含超时、执行器异常、宿主关闭导致的 interrupted），以及认领时直接跳过、没有执行动作的运行（错过宽限期 `misfired`、熔断中、任务或工作区并发上限 `skipped`）。用户取消的运行在动作被中止时计一次 `cancelled`。观察器抛出的异常只记 debug 日志，不影响运行。
- 任务变更在 `ScheduleService` 每次成功写入后计数（与操作审计同一位置）；提醒在 `ReminderService` 中计数，`/remind` 命令传 `by='command'`，工作区管理入口按调用方计。
- reason 只取白名单内的代码，执行器写入的其他 `status_reason`（可能含自由文本）一律记为 `other`。不上报任务名、指令、提示词、目标、cron 表达式、时间、结果摘要或错误消息。
- Space 的 `GET /api/v1/telemetry/usage-metrics?prefix=schedule.` 返回 `codes`：每个 action 上未成功运行的 `outcome:reason` 排行；环境分布 `schedules` 汇总最新心跳中的 `schedule_*_count`（只统计上报了该字段的 Workspace）。管理后台「功能使用 → 定时任务」展示这些数据。
- **发布顺序：先上线 Space 白名单，再发布 Core。** 旧 Space 会逐条丢弃未知 metric，不会拒绝心跳。
