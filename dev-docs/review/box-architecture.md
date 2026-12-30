# Box 系统架构深度分析

> 更新日期: 2026-07-12
> 状态更新: 自部署社区版已具备发布条件（box 可选、降级完善、无迁移欠债）；工具调用循环上限、配额遍历异步化、`host_path` 挂载白名单等已落地。剩余多租户 / 安全硬化项见 [SaaS 阻塞项清单](./box-issues.md)。
> 分支: `feat/sandbox` (LangBot + langbot-plugin-sdk)
> 相关文档: [SaaS 阻塞项](./box-issues.md) | [Session 作用域](./box-session-scope.md) | [Runtime 对比](./box-vs-plugin-runtime.md) | [测试覆盖](./box-test-coverage.md) | [toB 分析](./box-tob-analysis.md)

---

## Box 策略归属与协议协商

Core 通过 `pkg/box/config.py` 读取实例配置，通过 `settings.py` 管理工作区设置。Core 将权益投影为准入授权，决定保留期限、文件传输上限和执行轮次归属。Runtime 负责后端生命周期，执行物理容量、进程和文件系统限制。Runtime 声明支持某项能力，不会自动授予工作区使用权限。

双方在 INIT 中取各自支持的最高协议版本的较小值，缺少版本字段时按 v1 处理。Runtime 在 `capabilities` 中声明能力，同时保留旧版布尔字段。Core 通过 SDK 合并两者，按实际确认的能力启用功能。PING 仅沿用原有心跳响应。

## Cloud 命令超时与资源排查

Core 在 `BoxService._managed_policy_payload` 中用 `box.admission.max_timeout_sec`（默认 120 秒）补齐或限制单次命令的超时。工作区沿用 `limits.timeout_sec`，只有准入后端声明支持且预设未锁定时才能修改。保存时校验策略、预设上限和 `box.workspace_limit_caps.timeout_sec` 的最小值。执行时重新取单次请求、工作区和上述上限的最小值。Box Runtime 的 `_normalize_admitted_spec` 再次执行准入限制，E2B 收到最终的 `spec.timeout_sec`。工作区助手入口另有 60 秒默认值和 120 秒上限。RPC 等待时间和会话空闲回收时间独立计算。

用 `query_id` 查 Core 的 `LangBot Box request`，对照请求值、工作区值、准入上限和最终 spec。用 `session_ref` 和时间窗口关联 Box 的 `box_e2b_command`。该引用是会话代次的 SHA-256 前 16 个十六进制字符，未绑定时为空。命令日志记录执行阶段耗时（毫秒）、结果和退出码。非零退出保留受限长度的输出供调用方处理，共享执行链只记录失败类别和退出码。命令超时会触发会话重置。连接不可达、沙箱停止和 HTTP 传输异常走错误路径。单凭 SDK 超时无法判断是否有网络拥塞。

在 Cubelet 节点运行 `python3 scripts/probes/cubelet_resources.py` 可读取一次[资源指标](https://github.com/TencentCloud/CubeSandbox/blob/v0.8.0/docs/zh/guide/resource-metrics.md)。加 `--interval 5` 每五秒输出一批带 UTC 时间的 JSON 行，需由部署方另行接入日志收集。脚本只读本机回环地址，不自动安装服务。按 `sandbox_ref`（服务商沙箱 ID 的 SHA-256 前 16 个十六进制字符）和时间窗口关联命令，分别比较宿主机沙箱和客户机工作负载，不能将两者相加。

对同一沙箱和作用域比较 CPU 使用秒数、限流周期数和内存限制失败次数的增量。内存当前值与上限的单位都是字节。计数回退时重新建立基线。采集异常标为 `scrape_error`，缺失值和采样间隔内结束的命令都无法据此判断资源用量。退出码 137 或内存限制失败次数增加都不足以单独确认 OOM，需要结合节点或客户机的进程终止记录。

### 平台沙箱与自有 E2B

`required_backend` 指定平台沙箱；只有 OpenSandbox 注册了平台计量能力。`workspace_backends` 默认为空。开放 E2B 后，Core 和 Runtime 都校验工作区提供的两个 HTTPS 端点；Runtime 在探测、准入和创建后端连接前执行 `workspace_e2b_allowed_hosts` 策略。自有 E2B 使用零个平台单位，仍占工作区会话名额，不写入平台 usage outbox。切换为平台算力需要在工作区设置中明确保存。

托管会话发起暂停时先进入 `pause_unknown`（保留容量与计量窗口）。确认暂停后进入 `paused`，释放计算槽位并在有 `SessionMeter` 时按最后确认运行时间结算。若 E2B 暂停回执不明，则保留槽位直至下次恢复时校验并重连；OpenSandbox 暂停未确认则直接清理退役。删除返回 `False` 时，只有详情明确返回实例不存在才视为已删除；托管会话还需通过所有权列表复核才能清除恢复记录。

## 持久助手工作区的存储选择

Core 在 INIT 中发送 `box.workspace_storage.provider`，选择 JuiceFS 时要求 SDK 与 Box Runtime 确认能力。普通临时工作区保持 Runtime 私有目录。部署方在每个写入节点上为同一持久 owner 准备专属挂载，Box 只向 Docker 或 nsjail 绑定 `files/`。Core、Runner 和沙盒均不接收 JuiceFS 凭据。详细步骤见[助手沙盒配置](../../docs/zh/usage/sandbox/readme.mdx)。

[工作目录存储接口](../../sdk/src/langbot_plugin/box/workspace_storage.py)只处理 Runtime 负责的持久目录。`DurableWorkspace` 按原有 owner 解析句柄，`describe` 查询不占写入权，`acquire` 返回路径、设备和 inode，`close` 接收后端是否已确认停止。使用本地目录时保留原有扫描与检查点行为。挂载实现继承 `MountedWorkspace`，在 `from_mount` 解析部署方准备的挂载，用 `usage` 校验活动目录身份及原生配额。运行中、发生异常和主动清空时均需维持单写约束。配置变更仍需重启 Runtime。

新增实现时在 SDK 内置列表中登记独立的 provider 名称和能力标记。INIT 应答与状态查询使用同一个标记，客户端要求显式确认。Core 的部署许可和助手策略仍需单独评估和放行。配置不接受任意 Python 类、宿主路径或挂载参数。先运行[存储契约测试](../../sdk/tests/box/test_workspace_storage.py)，再按[跨组件验收指南](../CROSS_COMPONENT_TESTING.md)验证真实挂载、跨代次接管、配额、异常退出和网络文件交付。测试用的第三种存储只验证分派流程。

`juicefs_workspace.py` 先核对挂载、缓存设置与归属。持锁期间核对部署代次，原子创建活跃标记，等根目录与子树的原生容量和 inode 配额生效后才允许启动。执行和文件操作检查目录身份，使用 statvfs 读取额度。停止后才释放标记和锁，失联时保留标记以阻止误接管。部署必须先停止旧写入者再迁移，不能依赖多客户端配额计数提供一致性。重置只移除工作子树。工作区快照与 JuiceFS 互斥，显式发布仍走原有 Artifact 授权。

## 私聊 Agent 目录与自动挂载

Box 读取标准入站事件的 `MessageReceivedEvent.thread_id`。若 Runner 会话作用域尚未包含话题，Agent 目录键再加入该 ID。没有话题的消息沿用原目录键，Runner 的状态范围保持不变。维护按上次检查时间轮转，过期判据仍是最近申请时间。

归还回合时仍有命令、传输或存储统计占用会话，Runtime 会保留会话。下一轮申请时，确认原回合已结束且占用已解除后，先关闭旧会话，再分配新代次。卷状态查询与卸载互斥，可与沙盒命令并行。活动卷和休眠卷均拒绝过旧的部署代次。

本地持久目录在 Docker 启动前记录容器名。若启动结果不明，清理也未得到确认，Runtime 保留槽位，目录旁的 `.docker-start` 记录会阻止重启或更换会话 ID 后再次启动。即使关闭空闲回收，Runtime 也会退避重试探测。确认未启动或已停止后，清理临时目录或仅移除持久目录的启动标记，清理成功才释放槽位。状态中的 `failed_start_pending` 和 `failed_start_oldest_age_sec` 分别表示待确认数和最长等待秒数。

文件传输租约和执行计数随会话实例隔离。代际围栏保留每个工作区的最新代际，到达容量上限时拒绝新工作区并记录拒绝次数，已有工作区仍可推进代际。

自动 JuiceFS 首次开通失败时，仅回滚能确认由当前操作创建且尚未发布的标记和空目录。进程中断或回滚失败留下的归属不明目录仍需管理员核实。

普通 Runner 默认沿用临时目录。开启 `box.agent_workspaces.enabled` 后，Host 为机器人绑定的私聊 Agent 从可信会话作用域、发送者、Agent 和实际安装标识派生目录名。Runner 不能指定目录。每一轮均需重新申请并绑定，Host 核对安装、目录及会话代次，先收回本轮文件授权，再归还回合。Runtime 对同一目录的不同回合互斥，重试同一回合不重复计数。工作区元数据记录目录上限和最近申请时间。清理先短事务认领，再请求 Runtime 仅删除休眠目录。未确认的删除保留名额，等待维护任务重新核对。

自动模式复用 JuiceFS 单写约束。由管理员准备专用管理卷，节点按需开通子目录及原生配额，使用独立的内存缓存。节点锁覆盖挂载、使用及卸载，远端锁与活跃标记保护跨节点交接。状态查询不触发新挂载。使用结束后卸载本地视图，重置及到期清理回收工作文件，保留远端归属、配额及放置代次。禁止将管理卷传入沙盒。部署条件见[沙盒指南](../../docs/zh/usage/sandbox/readme.mdx)。

使用 `LANGBOT_NETWORK_AGENT_WORKSPACES=1 LANGBOT_NETWORK_PLUGIN_E2E=1 LANGBOT_CORE_NETWORK_BACKEND=docker` 执行 [network_plugin](../CROSS_COMPONENT_TESTING.md) 以验证真实重启与跨私聊隔离。[真实挂载验收](../../sdk/tests/e2e/test_juicefs_workspace_live.py) 使用独立 PostgreSQL、MinIO 和 JuiceFS 客户端，沙盒进程为测试替身。两组结果不能替代同一环境中的 Docker 加 JuiceFS 验收。

## 1. 全局架构

```
┌──────────────────────────────────────────────────────────────────┐
│                       LangBot 主进程                              │
│                                                                   │
│  Runner ──> SDK call_tool / scoped MCP bridge                │
│       │                    │                                      │
│       └────────────────> ToolManager ──> NativeToolLoader         │
│       │                    │              │                       │
│       │                    │      exec / read / write / edit      │
│       │                    │              glob / grep             │
│       │                    │                                      │
│       │                    ├──> MCPLoader ──> BoxStdioSession     │
│       │                    │       (shared 容器, 多 process)       │
│       │                    │                                      │
│       │                    ├──> SkillToolLoader (activate 工具)    │
│       │                    │       └─ build_execution_mounts()    │
│       │                    │                                      │
│       │                    ├──> SkillAuthoringToolLoader          │
│       │                    │                                      │
│       │                    └──> PluginToolLoader                  │
│       │                                                           │
│  BoxService (门面)                                                 │
│    ├─ Profile 管理 (locked 字段)                                   │
│    ├─ Host mount 校验 (allowed_mount_roots)                        │
│    ├─ Workspace quota 检查                                         │
│    ├─ 输出截断 (head+tail)                                         │
│    ├─ Host scope 哈希 (resolve_box_session_id)                     │
│    ├─ 通用只读挂载接收 (read_only_mounts)                          │
│    ├─ 重连循环 (_reconnect_loop, 指数退避)                          │
│    └─ BoxRuntimeConnector                                          │
│         ├─ 心跳 loop (20s ping)                                    │
│         └─ ActionRPCBoxClient                                      │
│              │  Action RPC (stdio 或 WebSocket)                    │
│                                                                    │
│  SkillManager (skill_mgr)                                          │
│    └─ 从 Core SkillRepository 加载 Workspace-scoped skills          │
└──────────────────────────────────────────────────────────────────┘
               │
               ▼
┌──────────────────────────────────────────────────────────────────┐
│              Box Runtime 进程 (SDK 侧)                            │
│                                                                   │
│  BoxServerHandler (Action RPC 处理, INIT 配置注入)                  │
│       │                                                           │
│  BoxRuntime (session 管理 / 进程生命周期 / TTL reaper)              │
│       │       └─ session.managed_processes: dict[pid, _ManagedProcess]
│       │                                                           │
│  Backend (启动时根据 box.backend 配置选择):                          │
│    DockerBackend ──┐                                              │
│    PodmanBackend ──┤── CLISandboxBackend                          │
│    NsjailBackend ──┘  (本地 CLI 或 fallback 到容器内 CLI)            │
│    E2BBackend         (云沙箱, 需要 E2B_API_KEY)                    │
│                                                                   │
│  Generic mount admission                                         │
│    └─ allow-list + read-only + normalized target validation       │
│                                                                   │
│  aiohttp 单端口服务 (默认 :5410):                                    │
│    /rpc/ws                                       — Action RPC      │
│    /v1/sessions/{id}/managed-process/ws          — 默认 process     │
│    /v1/sessions/{id}/managed-process/{pid}/ws    — 指定 process     │
└──────────────────────────────────────────────────────────────────┘
               │
               ▼
┌──────────────────────────────────────────────────────────────────┐
│  容器 / 沙箱 (Docker/Podman 容器, nsjail sandbox, 或 E2B 远程沙箱)  │
│  - 隔离文件系统 / 网络 / PID 命名空间                                │
│  - 资源限制 (CPU, 内存, PID 数, 可选 workspace 配额)                 │
│  - 主挂载 (host_path → mount_path) + 任意条 extra_mounts             │
│      └─ Skills 通过 extra_mounts 挂在 /workspace/.skills/<name>     │
│  - exec: 用户命令在此执行                                            │
│  - managed process: 多个长驻进程并存 (MCP Server / 自定义服务)        │
└──────────────────────────────────────────────────────────────────┘
```

**核心设计原则**:
- Box Runtime 作为独立进程运行，通过 Action RPC 与 LangBot 主进程通信，两者复用 SDK 的 IO 层（Handler → Connection → Controller）
- 一个 session_id 对应一个容器/沙箱实例。同一 session 内可并存多条 mount 与多个 managed process
- Runner 无权指定 session scope。SDK/Python `call_tool` 与 scoped MCP bridge 都发出同一个 `PluginToRuntimeAction.CALL_TOOL`，最终由 Host 的 ToolManager 执行，并使用当前 run 保存的同一个 execution Query
- Box 内托管的 stdio MCP server 使用独立的长期 `mcp-shared` session；它不是 Runner 本次事件的 sandbox session（详见 [box-session-scope.md](./box-session-scope.md)）
- Skill 仅是 Core 组装 mount 的业务来源；Box 与默认 exec / MCP Server 只共享通用 session 和 mount 机制（详见 [box-session-scope.md](./box-session-scope.md)）

---

## 2. LangBot 侧模块

### 2.1 BoxService (`pkg/box/service.py`, 722 行)

应用层门面，协调 Profile、安全校验、配额、连接、Host scope 哈希与 Core 生成的只读挂载：

主要公开方法（按定义顺序）：

```
BoxService
  ├─ initialize()                              连接 Box Runtime + 默认 workspace 准备
  ├─ _on_runtime_disconnect(connector)         触发重连
  ├─ _reconnect_loop(connector)                指数退避重连
  ├─ available (property)                      连接状态
  │
  ├─ resolve_box_session_id(query)             哈希 Host 私有 scope，生成固定长度 session_id
  ├─ execute_tool(..., read_only_mounts=...)   接收 Core 组装的通用只读挂载
  │
  ├─ execute_tool(parameters, query)           Agent 调用 exec 时的入口
  │    ├─ _apply_profile / build_spec
  │    ├─ _validate_host_mount
  │    ├─ _enforce_workspace_quota (phase=pre)
  │    ├─ client.execute(spec)
  │    ├─ _enforce_workspace_quota (phase=post)
  │    └─ _truncate (stdout/stderr)
  │
  ├─ execute_spec_payload(spec_payload, ...)   内部入口（其他 loader 调用）
  ├─ create_session(spec_payload, ...)         显式创建 session
  ├─ start_managed_process(session_id, ...)    启动 managed process
  ├─ get_managed_process(session_id, pid)      查询进程状态（pid 默认 'default'）
  ├─ stop_managed_process(session_id, pid)     单独停止某个 managed process
  ├─ get_managed_process_websocket_url(...)    返回 WS attach URL
  │
  ├─ shutdown() / dispose()                    清理：RPC SHUTDOWN + 进程终止
  ├─ get_status() / get_sessions() / get_recent_errors()
  └─ get_system_guidance()                     LLM 系统提示
```

**Profile 系统**: 4 个内置 Profile（`default` / `offline_readonly` / `network_basic` / `network_extended`），`locked` frozenset 字段不可被 LLM 覆盖。参数合并顺序：Profile defaults → LLM 请求参数 → locked 强制值。

**输出截断**: 默认 4000 字符上限，保留前 60% + 后 40%，中间插入 `[...truncated...]`。

**Session 所有权**: `resolve_box_session_id(query)` 只接受 Host 已确定的私有 scope 或 Query launcher/session identity，并输出 `lb-box-` + 64 位小写 SHA-256 十六进制摘要（固定 71 个 ASCII 字符）。哈希输入是 canonical JSON，包含 instance、workspace、bot、platform adapter、target type/id 与 thread；原始用户、群组、conversation 或 event id 不会出现在 Box session id 中。相同 Host scope 稳定复用，不同 target/thread/workspace/bot/adapter/instance 相互隔离；缺少可用 identity 时 fail closed。Pipeline、Agent 或 Runner 配置都不能覆盖该规则。

**Skill 挂载合并**: native loader 调用 `skill.build_execution_mounts()`，把当前 pipeline-bound 的所有 skill 的 `package_root` 转成普通只读 mount，再通过 `BoxService.execute_tool(..., read_only_mounts=...)` 交给 Box，挂在 `/workspace/.skills/<name>`。LLM 通过 `activate` 工具显式激活某个 skill 后，工具调用才允许引用这个 skill 的虚拟路径；BoxService 和 Box Runtime 都不知道这些 mount 来自 Skill。

### 2.2 BoxRuntimeConnector (`pkg/box/connector.py`, 357 行)

管理与 Box Runtime 的通信连接：

- **本地 stdio**: Core 自己拉起 Box 时的唯一路径（Windows / Linux / macOS 相同），启动 `python -m langbot_plugin.cli.__init__ box -s --ws-control-port {port}` 子进程（与 plugin runtime 统一走 `lbp` CLI 入口）。SDK 自 0.6.0 起在 Windows 子进程侧用线程阻塞读写 stdio，不再需要 subprocess + WS 分支
- **远程 WebSocket**: Docker 部署 / `--standalone-box` / `box.runtime.endpoint` 显式配置时，连接 `ws://{host}:{port}/rpc/ws`。选择逻辑与 Plugin Runtime 共用 `ManagedRuntimeConnector.select_runtime_transport()`
- **同步等待**: `asyncio.Event` + `wait_for(timeout=30s)` 模式确认连接
- **心跳**: `_heartbeat_loop()` 每 20s 调用 `ping()`，失败仅 DEBUG 日志（断开检测靠 connection close）
- **重连**: `runtime_disconnect_callback` 由 BoxService 提供，触发 `_reconnect_loop`
- **INIT 注入**: 连接建立后立即下发当前 `box.*` 配置子树（剔除 `runtime` 私有字段），Runtime 据此初始化 backend

> **历史改进**: 2026-04-16 版本本文档曾列 P0 「Box 无心跳 / 无重连」，已修复（commit `2dfd9d5d`、`c6882cf`、`5029d9c` 等）。

### 2.3 BoxWorkspaceSession 工具 (`pkg/box/workspace.py`, 413 行)

此文件目前提供两类能力：

1. **路径与命令重写工具函数** — `normalize_host_path` / `rewrite_mounted_path` / `unwrap_venv_path` / `rewrite_venv_command` / `infer_workspace_host_path`，被 MCP loader 与 Skill 路径解析共用。
2. **`BoxWorkspaceSession`** — 围绕 BoxService 的轻量包装，专供 MCP-in-Box 场景使用（管理一个共享 session 的 session_id、构建挂载 payload、stage host 文件到共享 workspace）。

**变化点**: 早期 Skill exec 会为每个 skill 创建独立 BoxWorkspaceSession（独占 session）；当前实现已转为 `extra_mounts` 模式，Skill 不再独占容器，只追加挂载。这部分 wrapping 逻辑已从 native loader 移除。

### 2.4 policy.py (`pkg/box/policy.py`, 98 行) — 仍是死代码

三层安全策略设计（`SandboxPolicy` / `ToolPolicy` / `ElevatedPolicy`），全项目无任何导入或调用。详见 [SaaS 阻塞项 S2](./box-issues.md)。

### 2.5 SkillManager (`pkg/skill/manager.py`, 186 行)

```
SkillManager
  ├─ initialize()                  调用 reload_skills()
  ├─ reload_skills()               从 Core SkillRepository 加载
  ├─ refresh_skill_from_disk()     检查单 skill 的缓存状态
  ├─ get_skill_by_name(name)
  └─ build_skill_aware_prompt_addition() 生成渐进披露索引
```

skill 元数据通过 `parse_frontmatter` 解析 `SKILL.md` 头部（`name` / `description` / `instructions`），不再做整体扫描的代价（典型 < 50 个）。

### 2.6 Skill activation (`pkg/skill/activation.py`, 33 行) + Skill loader 辅助

历史上 skill 通过 LLM 在文本中输出 `[ACTIVATE_SKILL:name]` 标记激活；当前已改为 **Tool Call 机制**：

- `SkillToolLoader` (`pkg/provider/tools/loaders/skill.py`, 157 行) 暴露 `activate` 工具，参数为 skill 名
- 工具实现调用 `register_activated_skill(query, skill_data)`，将激活态写入 `query.variables['_activated_skills']`
- 这种 KV-cache-friendly 模式对齐 Claude Code 设计；详见 [box-session-scope.md §4.3](./box-session-scope.md) 的 Tool Call 描述

`activation.py` 现仅保留对外辅助函数（pipeline 层调用 loader 的 `register_activated_skill`）。

---

## 3. SDK 侧模块

### 3.1 BoxRuntime (`box/runtime.py`, 599 行)

核心编排器，管理 session 生命周期与 backend 调度：

```
Session 生命周期:

  Client EXEC / CREATE_SESSION
       │
       ▼
  _get_or_create_session(spec)
    ├─ _reap_expired_sessions_locked()   清理 TTL 过期 session
    ├─ 已存在? → _assert_session_compatible() → 复用
    ├─ Backend session 失踪? → 重建 (commit c6882cf)
    └─ 新建? → backend.start_session(spec) → 创建容器
       │       └─ 应用 spec.extra_mounts （多挂载）
       ▼
  execute(spec)
    ├─ 获取 session lock (每 session 独立)
    ├─ backend.exec(session, spec)       在容器中执行命令
    ├─ 更新 last_used_at
    └─ 超时? → 销毁 session
       │
       ▼
  Session 保持存活直到:
    ├─ TTL 过期 (默认 300s，下次操作时清理)
    ├─ 执行超时 (自动销毁)
    ├─ 客户端 DELETE_SESSION
    └─ SHUTDOWN
```

**关键设计**:
- 每 session 有独立 `asyncio.Lock`，同一 session 内的命令串行执行
- 每 session 维护 `managed_processes: dict[process_id, _ManagedProcess]`，支持多个长驻进程并存（MCP / 自定义）
- 全局 `_lock` 保护 `_sessions` dict 的读写
- 兼容性检查：比较核心 spec 字段，`image` 字段对不支持自定义镜像的 backend（nsjail/E2B）会跳过
- Cloud 使用 `box.admission.required_backend` 选择严格就绪检查，Core 只接受 `grant_enforced` Runtime。每次执行从同一份工作区配置决定准入与 E2B 连接。Free 工作区缺少自有凭据时，Runtime 仅对有准入记录的工作区写撤销记录。控制面明确撤销时始终写入记录。
- Cloud 工作区自有（BYO）E2B 沙箱沿用实例 Box profile 的网络与资源默认值（`default` 可联网）。Core 与 Runtime 都以「携带工作区 `e2b_config`」判定 BYO。平台托管沙箱仍强制断网并使用 admission 资源上限。
- Cloud 使用权益 `sandbox.units.max` 和 `sandbox.scope.custom`。旧快照按 1 单位、固定 `global`；启用自定义范围后保留 Runner 的复用键，并在 Runtime 加工作区与 placement 命名空间。助手使用同一供应来源，固定范围时共用 `global`，否则使用独立的临时 `assistant` 会话。
- 平台沙盒按 CPU 与内存两个维度分别向上取整，取较大值（1 vCPU / 512 MiB 为一单位）。暂停的沙盒和 BYO 不占运行单位。`box.admission.max_sessions`（默认 16）限制每个工作区的会话总数。`box.limits.max_units` 默认沿用 `max_sessions`。
- `box.limits` 中 `workspace_queue_length`、`queue_wait_sec`、`create_concurrency` 默认分别为 20、60 秒、8。创建前预留资源，等待不打开计费窗口。provider 连续失败 `provider_failure_threshold` 次（默认 3）后停止新建 `provider_cooldown_sec` 秒（默认 10）。结果不确定的创建在供应侧清理确认前不能重发。
- 恢复暂停会话与新建共用工作区 FIFO 和全局轮转队列。回收运行中的平台沙盒要求无执行、租约和活跃 turn，且距最后使用已满 `box.limits.reclaim_idle_sec`（默认 30 秒）。助手的临时会话与 Agent 一样，在最后一个托管 turn 释放后暂停。

**Backend 选择 (`_select_backend`)**: 优先级
1. 显式 `box.backend` 配置（`docker` / `nsjail` / `e2b`）
2. `local` (默认) → Docker / Podman / nsjail CLI 顺序探测
3. `get_status` 调用时若当前 backend 不可用，会尝试重新选择 (commit `e5617c7`)

自托管助手在创建具名工作区会话时可以登记轮次。最后一个已登记的轮次结束且无执行、传输、托管进程时，Runtime 回收该代会话并保留工作区。旧客户端参与的会话仍使用空闲超时。

具名工作区保存多页快照时，Runtime 在首次扫描后暂存本次操作的文件清单和 inode 元数据。后续页按摘要读取待发送的文件，最后复核目录与文件身份。工作区被重新打开、删除或 placement 变化会使原捕获失效。缓存的清单受容量限制，淘汰后调用方可重新发起保存。已有目标的恢复在 Core 的 revision CAS 和 Runtime 的空闲检查下比对完整本地内容；匹配时只传清单。空白目标仍从 ContentStore 下载所有所需内容并原子安装。旧 writer 的周期清理会跳过其他 Runtime 已接管的恢复点。

固定大小基准在两个独立 Docker Runtime 上写入 8 个不同的 8 MiB 文件，分别记录首次保存、冷恢复、相同树恢复和单文件改写后的增量保存。准备 `python:3.12-alpine` 后，从仓库根目录运行 `uv run pytest -q -s tests/e2e/bench_workspace_checkpoint.py`。可用 `RESULTS` 指定 JSONL 路径。计时不含沙箱创建，读取量是进程读取并计算摘要的字节数，物理磁盘读量受系统缓存影响。

#### 助手文件版本、分支与按需加载

管理入口是 `POST /api/v1/assistant/sandbox/versions`，参数和恢复步骤见[助手项目版本](../../docs/zh/usage/sandbox/readme.mdx#管理助手项目的文件版本)。`assistant.sandbox.versions` 限有 `workspace.update` 权限的账号使用，按危险写操作审计，`exposure=none`。它不进入插件 SDK 目录、助手或 LocalAgent 的模型工具、工作流、MCP 或通用 CLI 操作目录。WebUI 仍只管理原有沙盒设置和重置。文件切换不接触事件、工具调用记录、进程或消息投递队列。

Core 的 `box/checkpoints.py` 保留原有单头格式，未配置历史时仍只保存最近一次成功提交。`box/checkpoint_history.py` 将原有清单视为初始主分支。启用历史后，当前清单仍在同一条 WorkspaceMetadata 中，非当前版本才独立存清单。分支只持有版本号，文件内容沿用私有 ContentStore 的去重对象。管理操作以 `revision` 做条件更新，文件版本 ID 独立于管理变更和写入者迁移。最近保留的版本以及全部分支头构成回收根。更新头、归档旧清单、释放无引用对象在同一租户事务中完成，S3 删除由 ContentStore 在提交后安排。重置和到期清理同时清除全部历史。

Runtime 返回的 `atomic_checkout` 仅允许本地 Linux 目录走条件交换。先在睡眠状态核验原树、持久化待确认的目标，再通过原检查点协议传输缺失内容。Runtime 持有原工作区的所有者锁，检查当前清单摘要、复用内容相同的本地文件、校验暂存树并执行 `renameat2(RENAME_EXCHANGE)`。文件系统拒绝交换时保留原目录。交换后回执丢失或数据库提交失败，下一次同目标请求可通过清单确认已安装的文件。确认前拒绝执行、保存和定期回收。只能在原树未变时取消。旧节点失效后，更高部署代次的空节点可显式接管上次成功提交。回退旧版前先结束待确认操作，加载完整工作区，备份需保留的历史，并确认旧版只能维护单头。

大项目可直接分页浏览清单和按路径读取单个对象。按需恢复以顶层条目为单位，保存时保留未加载条目并核对完整项目的链接、条目数与字节配额。新建文件与未加载路径冲突会使提交失败。全量恢复仍需完整文件，首次捕获和原地切换仍有目录扫描及本地复制成本。现有测试通过两个独立 Docker Runtime、SQLite 和真实 RPC 验证分支隔离、失去响应后的重试、部分恢复与回写，测试入口为 `LANGBOT_TEST_WORKSPACE_CHECKPOINT=1 uv run --no-sync pytest tests/unit_tests/box/test_workspace_checkpoints.py`。

**后端取舍**。本次复用已有 ContentStore 与 Box 挂载和授权流程，无需新增服务。[Ephemeral-AI-Lab 的 LayerFS](https://github.com/Ephemeral-AI-Lab/layerfs) 在 [v2 架构说明](https://layerfs.ai/docs/introduction/) 中提供按打开文件取数、可写分支和共享历史。挂载工作区依赖守护进程与 FUSE 或本地 NFS，存储使用独立 SQLite 或 PostgreSQL，回收需要安排压缩。若大量并行分支使目录扫描或本地复制成为瓶颈，再用相同项目对比首读延迟、存储增量、故障恢复及回收成本。接入前需验证工作区隔离、放置代次、挂载权限、关闭后写入围栏及与现有检查点的双向迁移。尚未对 LayerFS 做实机基准。

### 3.2 Backend 系统

#### CLISandboxBackend (`box/backend.py`, 411 行)

Docker / Podman 公共基类：

```
start_session(spec):
  1. validate_sandbox_security(spec)
  2. docker/podman run -d --rm --name <name>
     --network none (可选)
     --cpus/--memory/--pids-limit
     --read-only + --tmpfs /tmp
     -v <host>:<mount>:<mode>          主挂载
     -v <extra.host>:<extra.mount>:..  额外挂载 (extra_mounts)
     <image> sh -lc 'while true; do sleep 3600; done'
  3. 返回 BoxSessionInfo

exec(session, spec):
  docker/podman exec -e KEY=VAL <container>
    sh -lc 'mkdir -p <workdir> && cd <workdir> && <cmd>'

start_managed_process(session, spec):
  docker/podman exec -i <container>
    sh -lc 'mkdir -p <cwd> && cd <cwd> && exec <command> <args>'
  返回 asyncio.subprocess.Process (stdin/stdout PIPE)
```

容器以 idle 进程启动，实际命令通过 `docker exec` 执行。`--rm` 确保容器退出时自动清理。

**Windows 支持**: backend 内对 Windows 路径处理与 subprocess 调用做了适配（commit `120817a`）。

**孤儿清理**: 启动时枚举 `langbot.box=true` 标签的容器，instance_id 不匹配的强制删除。

#### NsjailBackend (`box/nsjail_backend.py`, 552 行)

轻量级 Linux 沙箱（无容器引擎依赖）：

- 使用 namespace 隔离（user/mount/pid/ipc/uts/cgroup/net）
- 挂载宿主 `/usr`/`/lib`/`/bin`/`/sbin` 只读 + 选定 `/etc` 条目
- 每 session 创建独立目录（workspace/tmp/home）
- 资源限制: cgroup v2 优先，fallback 到 rlimit
- **CLI 兼容**: 通过 `shutil.which(self._nsjail_bin)` 检测系统安装版 nsjail；不存在时再尝试容器内 nsjail（commit `686fcc0`、`feed530`）
- **无自定义镜像**: 使用宿主 OS，`image` 字段固定为 `'host'`，兼容性检查跳过 image

#### E2BBackend (`box/e2b_backend.py`, 429 行)

云沙箱后端（commit `75b547f` 引入）：

- 通过 `e2b` SDK 与 E2B 平台通信
- 配置：`box.e2b.api_key` / `api_url` / `template`
- 支持 `extra_mounts`（commit `0fea9b1` 同步上传文件）
- 无本地容器引擎依赖，适合无 Docker 的部署或 SaaS 多租户场景
- 不支持自定义 image 字段，由 template 控制

### 3.3 Server (`box/server.py`, 508 行)

单端口 aiohttp 服务（默认 5410），通过路径区分（commit `8c71ec5` 合并端口）：

1. **Action RPC** (`/rpc/ws`): `BoxServerHandler` 处理 `INIT`、exec、session、managed-process 与状态等通用 action
2. **WS Relay** (`/v1/sessions/{id}/managed-process/ws` 与 `/v1/sessions/{id}/managed-process/{pid}/ws`): 双向桥接 WebSocket ↔ 指定 managed process stdin/stdout

stdio 模式同样会在 5410 启动 aiohttp，专门承担 managed process attach；Action RPC 走 stdin/stdout。

### 3.4 Client (`box/client.py`)

`ActionRPCBoxClient` 封装 `Handler.call_action()` 调用：

- 方法对应 exec / session / managed-process / status / shutdown 等通用 RPC action，不暴露 Skill CRUD
- Box action 抛出的异常和显式错误响应都保留 `ClassName: message`，并在 `data.box_error` 中发送 `v=1`、`code`（异常类名）、`phase` 和按错误码筛选的 `details`。阶段可取 `preflight`、`execution`、`cleanup`、`transport`、`unknown`。客户端遇到未知版本、未知错误码或无效结构时返回 `BoxError`。仅当字段不存在时，才匹配旧 Runtime 消息开头的完整类名前缀。
- `execute()` 默认等待 `max(300, spec.timeout_sec + 90 + 30)` 秒，分别为启动和清理预留 90 秒和 30 秒。显式 `timeout` 优先。`create_session()` 预留 300 秒供冷启动使用。
- 执行、创建会话或启动托管进程时，RPC 超时或断连后不能直接重放。调度器将执行结果不明归为 `DELIVERY_UNKNOWN`。只有明确的 `BoxArtifactNotPreparedError` 允许补齐制品后重试，结构化错误还须满足 `phase=preflight`。
- `BoxRuntimeClient` 是 ABC，供后续可能的非 RPC 实现复用

包级别 `__init__.py` 显式导出：`BoxRuntimeClient`、`ActionRPCBoxClient`（commit `df9c722`）。

### 3.5 Actions (`box/actions.py`, 34 行)

`LangBotToBoxAction` 枚举共定义 **25 个** action：

| 类别 | Actions |
|------|---------|
| 控制 | `INIT`、`HEALTH`、`STATUS`、`GET_BACKEND_INFO`、`SHUTDOWN` |
| 执行 | `EXEC` |
| Session | `CREATE_SESSION` / `GET_SESSION` / `GET_SESSIONS` / `DELETE_SESSION` |
| Managed Process | `START_MANAGED_PROCESS` / `GET_MANAGED_PROCESS` / `STOP_MANAGED_PROCESS` |
| Skill | `LIST_SKILLS` / `GET_SKILL` / `CREATE_SKILL` / `UPDATE_SKILL` / `DELETE_SKILL` / `SCAN_SKILL_DIRECTORY` / `LIST_SKILL_FILES` / `READ_SKILL_FILE` / `WRITE_SKILL_FILE` / `PREVIEW_SKILL_ZIP` / `INSTALL_SKILL_ZIP` |

### 3.6 Models (`box/models.py`, 331 行)

核心数据模型：

| 模型 | 用途 |
|------|------|
| `BoxNetworkMode` | `OFF` / `ON` |
| `BoxExecutionStatus` | `COMPLETED` / `TIMED_OUT` |
| `BoxHostMountMode` | `NONE` / `READ_ONLY` / `READ_WRITE` |
| `BoxManagedProcessStatus` | `RUNNING` / `EXITED` |
| `BoxMountSpec` | 单条挂载（host_path/mount_path/mode）— **新增** |
| `BoxSpec` | 执行请求；新增 `extra_mounts: list[BoxMountSpec]`、`persistent`、`workspace_quota_mb` |
| `BoxProfile` | 4 个内置 Profile + `locked` frozenset |
| `BoxSessionInfo` | Session 状态（含 backend_name/created_at/last_used_at） |
| `BoxManagedProcessSpec` | 长驻进程参数（process_id/command/args/env/cwd） |
| `BoxManagedProcessInfo` | 进程状态（status/exit_code/stderr_preview/attached） |
| `BoxExecutionResult` | 执行结果（status/exit_code/stdout/stderr/duration_ms） |

`BoxSpec` 校验器: `workdir` 默认继承 `mount_path`；`host_path` 支持 POSIX 和 Windows 路径；设置 `host_path` 时 `workdir` 必须在 `mount_path` 下。

### 3.7 SkillStore (`langbot_plugin.skill_store`)

Skill 包存储最初位于 Box Runtime；issue #2410 将通用实现抽到 Plugin SDK 顶层，由 Core 独占存储和 revision 语义：

```
SkillStore
  ├─ list_skills() / get_skill(name)
  ├─ create_skill(data) / update_skill(name, data) / delete_skill(name)
  ├─ scan_skill_directory(path)            扫描目录返回候选 skill 包列表
  ├─ list_skill_resources(name, path, revision)  按 revision 浏览只读资源
  ├─ read_skill_resource(name, path, revision)   按 revision 读取 UTF-8 资源
  ├─ read_skill_file(...) / write_skill_file(...) 管理侧文件接口
  ├─ preview_skill_zip(zip_bytes, ...)     不落盘预览 zip 内容
  └─ install_skill_zip(zip_bytes, ...)     解压、校验、复制到 skills_root
     └─ 支持 source_subdir / target_suffix（commit 1aa043f）
```

GitHub 安装路径由 Core HTTP 层下载归档，再交给 SkillRepository。Skill 文件位于独立的 `skills.root`，执行时由 Core 组装成通用只读 `BoxMountSpec` 并挂载到 `/workspace/.skills/`。Box 的模型、客户端和 Runtime 不包含 `skill_name`、Skill CRUD、revision 或 `SKILL.md` 语义。Core 与 Box Runtime SDK 按同一发布单元同步升级；Box 不保留旧 Skill RPC，也会拒绝旧的 Skill-aware payload 字段。

仍保留的兼容仅用于已有数据的在线升级，不用于混版本协议：

1. Core 暂时读取 `box.local.skills_root`，兼容尚未生成 `skills.root` 的持久化配置。
2. 新安装默认暂时沿用历史 `./data/box/skills`，避免升级时搬迁已安装 Skill；下一大版本切换到 `./data/skills`。

### 3.8 Security (`box/security.py`, 52 行)

`validate_sandbox_security()`: 黑名单校验 host_path，阻止挂载 `/etc`/`/proc`/`/sys`/`/dev`/`/root`/`/boot` 及 Docker/Podman socket。

**已知缺陷**: 根路径 `/` 未拦截，用户 home 目录未拦截，是 denylist 而非 allowlist 策略。详见 [SaaS 阻塞项 S5](./box-issues.md)。

### 3.9 Errors (`box/errors.py`, `box/error_codec.py`)

| 异常类型 | 含义 |
|----------|------|
| `BoxError` | 基类 |
| `BoxValidationError` | spec/参数校验失败 |
| `BoxBackendUnavailableError` | 无可用 backend |
| `BoxRuntimeUnavailableError` | Runtime 服务不可用 |
| `BoxSessionConflictError` | session 已存在但 spec 不兼容 |
| `BoxSessionNotFoundError` | session 不存在 |
| `BoxSessionRetiredByTimeoutError` | 超时后回收的会话，兼容会话不存在，可携带 `details.retired_generation` |
| `BoxExecutionOutcomeUnknownError` | Runtime 可能已开始执行，结果未知 |
| `BoxStalePlacementError` | 放置代次过期，兼容 `PermissionError` |
| `BoxFenceCapacityError` | 代次记录已满，兼容 `BoxCapacityExceededError` 和 `PermissionError` |
| `BoxManagedProcessConflictError` | session 已有同名 process |
| `BoxManagedProcessNotFoundError` | process 不存在 |

---

## 4. 工具系统集成

### 4.1 ToolManager 编排 (`toolmgr.py`)

```
ToolManager.initialize()
  ├─ NativeToolLoader      (exec / read / write / edit / glob / grep)
  ├─ PluginToolLoader      (插件工具)
  ├─ MCPLoader             (MCP Server 工具)
  ├─ SkillToolLoader       (activate 工具 — Tool Call 激活)
  └─ SkillAuthoringToolLoader  (Skill CRUD)

工具调用优先级: native → plugin → mcp → skill → skill_authoring
```

### 4.2 Native Tools (`native.py`, 846 行)

| 工具 | 是否在 Box 中执行 | 是否访问宿主文件系统 |
|------|:---:|:---:|
| `exec`  | 是 | 否 |
| `read`  | **否** | **是** — 直接 `open()` 宿主文件 |
| `write` | **否** | **是** — 直接 `open()` 宿主文件 |
| `edit`  | **否** | **是** — 直接 `open()` 宿主文件 |
| `glob`  | **否** | **是** — 直接遍历宿主目录 |
| `grep`  | **否** | **是** — 直接读宿主文件 |

**沙箱边界不对称**: 这是刻意的设计权衡 — `read`/`write`/`edit`/`glob`/`grep` 绕过沙箱以获得性能（避免容器 I/O 开销与跨进程拷贝），但意味着 LLM 可以直接读写 `allowed_mount_roots` 下任何文件。Skill 路径经 `_resolve_host_path()` 重写，禁止穿越 `package_root`。

**exec 的 Skill 分支**: 命令中引用 `/workspace/.skills/<name>` 的 skill 时：
1. 验证 skill 已激活
2. 单次 exec 只能引用一个 skill 包
3. 若 skill 是 Python 项目（有 `requirements.txt` 或 `pyproject.toml`），命令会被 venv bootstrap 包裹（在 skill 挂载点内创建 `.venv`）
4. 调用 `box_service.execute_tool()` → 走 Host 从当前事件生成的 session_id 与已组装好的 `extra_mounts`，**不再为每 skill 起独立 session**

Runner 可以直接通过 SDK/Python `RunnerAPIProxy.call_tool` 调用这些工具，也可以让外部 harness 通过 SDK-owned scoped MCP bridge 回调。两条入口都发送 `PluginToRuntimeAction.CALL_TOOL`，共享同一个 run authorization、Host session 中保存的 execution Query、ToolManager 与 `resolve_box_session_id(query)` 规则；Runner 不能提交自定义 Box session id。Pipeline run 保存原 Query；纯 EBA run 由 Host 构造 `pipeline_config=None`、`pipeline_uuid=None` 的最小 Query。

### 4.3 MCP-in-Box (`mcp_stdio.py`, 354 行)

`BoxStdioSessionRuntime` 让 MCP stdio 服务器在 Box 容器中运行，**共享 session、多 process**模式（commit `529088e`）：

```
initialize()
  1. 复用/创建共享 session (`session_id = mcp-shared`)
     - persistent=True，长期保持
  2. workspace.execute_raw(install_cmd) 安装依赖 (可选)
  3. 将每个 MCP server 文件 stage 到 /workspace/.mcp/<process_id>/
  4. workspace.start_managed_process(process_id=<server>)
  5. websocket_client(ws_url) 通过 WS relay 连接
  6. ClientSession.initialize() MCP 协议握手
```

配置 (`MCPServerBoxConfig`): `network='on'` (MCP 服务器通常需要网络)，`host_path_mode='ro'` (默认只读)，`startup_timeout_sec=120` (留时间给 pip install)。

每条 MCP server 是同一 session 中的一个 managed process，独立的 `process_id`、独立 attach URL，互不阻塞。

这里的 `mcp-shared` 只承载 LangBot 管理的 stdio MCP server 进程。Runner 的 scoped MCP bridge 是回调 Host 工具的协议入口，不会把事件运行的 exec/read/write 改到 `mcp-shared`。

---

## 5. 启动与生命周期

### 5.1 启动顺序 (`build_app.py`)

```
BuildAppStage.run(ap)
  ├─ ... (persistence, models, sessions) ...
  │
  ├─ BoxService(ap)
  ├─ box_service.initialize()
  │    └─ connector.initialize()
  │         ├─ [stdio] Core 拉起 box 子进程（含 Windows）
  │         └─ [remote WS] Docker / --standalone-box / endpoint
  │    └─ 启动心跳 _heartbeat_task
  ├─ ap.box_service = box_service
  │
  ├─ ToolManager(ap)
  ├─ tool_mgr.initialize()
  │    ├─ NativeToolLoader   (检查 box_service.available)
  │    ├─ PluginToolLoader
  │    ├─ MCPLoader          (Box 可用时，stdio MCP 走沙箱)
  │    └─ SkillAuthoringToolLoader
  ├─ ap.tool_mgr = tool_mgr
  │
  ├─ ... (platform, pipeline) ...
  ├─ SkillManager.initialize()    (从 Core SkillRepository 加载 skill 列表)
  └─ ... (RAG, HTTP, plugins) ...
```

BoxService 在 ToolManager **之前**初始化。ToolManager 创建 loader 时检查 `box_service.available`。

### 5.2 初始化失败处理

```python
try:
    await self._runtime_connector.initialize()
    self._available = True
except Exception as e:
    self._available = False
    logger.warning(f"Box runtime unavailable: {e}")
```

**静默降级**: Box 初始化失败不会阻止应用启动。6 个 native tool、`register_skill` 和 MCP-in-Box 工具不暴露给 LLM；`activate` 与 Skill 只读资源工具继续由 Core 提供。与 Plugin 的行为不同（Plugin 失败会抛异常）。

### 5.3 销毁流程

```
app.dispose()
  └─ box_service.dispose()
       ├─ connector.dispose()
       │    ├─ cancel _heartbeat_task
       │    ├─ cancel _handler_task / _ctrl_task
       │    └─ terminate subprocess (SIGTERM)
       └─ loop.create_task(client.shutdown())
            └─ RPC SHUTDOWN → Box Runtime 清理所有容器
```

Box 额外做了 RPC SHUTDOWN 通知 Runtime 主动清理容器，比 Plugin 的直接杀进程更安全。

---

## 6. 配置

### config.yaml (重构后)

```yaml
skills:
    root: './data/box/skills'  # Core-owned；Box 关闭时仍可管理/读取

box:
    enabled: true         # 整个 Box 子系统的总开关。设为 false 时：
                          #  - 不连接远程 Box runtime，不 fork 本地 stdio 子进程
                          #  - sandbox 工具 (exec/read/write/edit/glob/grep) 不暴露给 LLM
                          #  - Agent 从 sandbox 注册 skill 的能力不可用
                          #  - stdio 模式的 MCP server 启动时报错（http/sse 模式不受影响）
                          #  - skill 管理、激活和只读资源保持可用
                          # BOX__ENABLED 环境变量可覆盖（统一约定）
    backend: 'local'      # 'local' (探测) / 'docker' / 'nsjail' / 'e2b'
                          # 由 box.backend / BOX__BACKEND 选择后端
    runtime:
        endpoint: ''      # 外部 Runtime 的 WS 基地址 'ws://host:5410'
                          # 留空 = 本地自管 Runtime
    local:
        profile: 'default'
        image: ''                       # 覆盖 profile 默认 image
        host_root: './data/box'         # 工作区挂载根，Docker 部署需绝对路径
        default_workspace: ''           # 默认 '<host_root>/default'
        allowed_mount_roots:            # 默认 ['<host_root>']
            - './data/box'
            - '/tmp'
        workspace_quota_mb: null        # 配额覆盖，null = 走 profile
    e2b:
        api_key: ''                     # 也可走 E2B_API_KEY 环境变量
        api_url: ''                     # 自托管 E2B 时填写
        template: ''                    # 默认 template ID
```

> **重大变更**: 较 2026-04-16 文档，配置结构完全重组（commit `eefdea4`）。原字段 `box.profile` / `box.runtime_url` / `box.shared_host_root` / `box.allowed_host_mount_roots` 全部迁入 `box.local.*` 子表，新增 `box.backend` 与 `box.e2b.*` 配置组。

### docker-compose.yaml

`langbot_box` 服务受 compose profile 控制,默认 `docker compose up` **不会**启动它。需要 sandbox 时:

```bash
docker compose --profile box up        # 启动 langbot + langbot_box + plugin runtime
docker compose --profile all up        # 同上
docker compose up                       # 只起 langbot + plugin runtime (box 关闭)
```

若不起 `langbot_box`,需要同步在 `data/config.yaml` 中设 `box.enabled: false`(或 langbot 容器 env 加 `BOX__ENABLED=false`),否则 LangBot 会一直尝试连接不存在的 Box runtime 并报错。

```yaml
# langbot_box 的关键 volume
volumes:
  - ${LANGBOT_BOX_ROOT}:${LANGBOT_BOX_ROOT}         # 工作区挂载(源/目标同路径)
  - /var/run/docker.sock:/var/run/docker.sock       # Docker backend 复用宿主 docker
```

### 关闭/连接失败时的行为矩阵

`box.enabled = false` 与"启用但连接失败"在用户可观察行为上**完全一致**——都通过 `BoxService.available = False` 表达,只是 `get_status` 多返回 `enabled` 字段供前端区分文案。

| 消费方 | Box 可用 | Box 不可用(disabled 或 failed) |
|---|---|---|
| native exec/read/write/edit/glob/grep 工具 | 暴露给 LLM | **不暴露** |
| `activate` / Skill resource 工具 | 暴露给 LLM | 暴露给 LLM |
| `register_skill` 工具 | 暴露给 LLM | **不暴露**；直接调用返回 `sandbox_unavailable` |
| stdio MCP server | 在 Box 内启动 | **`_init_stdio_python_server` 抛 RuntimeError** 拒绝;不退化到宿主 stdio |
| http/sse MCP server | 正常 | 正常(不依赖 Box) |
| Skill 列表/读取 (`list_skills`/`get_skill`/`read_skill_file`) | 走 Core SkillRepository | 走 Core SkillRepository |
| Skill 创建/编辑/安装/写文件 | 走 Core SkillRepository | 走 Core SkillRepository |
| Pipeline 扩展页 `enable_all_skills` / 绑定 skill | 可编辑 | 可编辑 |
| 仪表盘 Box 状态卡片 | 绿点 / "已连接" | 灰点 / "已禁用"(disabled) 或 红点 / "已断开"(failed) |

> Core 的 SkillRepository 是 `langbot_plugin.skill_store.SkillStore` 的异步 Workspace 适配层。默认 `skills.root` 保持原 `data/box/skills/tenants/...` 布局，升级时无需移动已安装 Skill；旧 `box.local.skills_root` 仅作为在线升级 fallback，并将在下一大版本删除。Box 只消费 Core 下发的通用只读 mount。

自定义 `skills.root` 若位于 Box 的 `allowed_mount_roots` 之外，Skill 仍可管理和读取，但脚本执行的只读挂载会被拒绝。执行这些 Skill 时，需将该路径加入允许的挂载根；分离部署还需让 Core 和 Box Runtime 在相同路径看见这份目录。

### Session scope

Pipeline 与 Runner 配置不再暴露 sandbox session 模板。Host 将当前平台会话/事件 scope 规范化后哈希成固定长度的 `lb-box-<sha256>`；相同 scope 稳定复用，不同 scope 隔离，缺少 identity 时拒绝执行。SDK/Python 与 scoped MCP bridge 的工具调用遵守同一规则。详见 [box-session-scope.md](./box-session-scope.md)。

### REST API

| 端点 | 方法 | 说明 | 前端 |
|------|------|------|:---:|
| `/api/v1/box/status` | GET | 可用性、Profile、后端信息 | ✅ 监控页 |
| `/api/v1/box/sessions` | GET | 活跃 session 列表 | ❌ |
| `/api/v1/box/errors` | GET | 最近 50 条错误 | ❌ |
| `/api/v1/skills` 等 | GET/POST/PUT/DELETE | Skill CRUD、文件浏览、zip/GitHub 安装、preview | ✅ Skill 管理页 |

前端 `web/src/app/home/monitoring/components/overview-cards/SystemStatusCards.tsx` 已接入 `/api/v1/box/status`，展示 backend 名称、profile 与活跃 session 数。Sessions 与 errors API 仍未接入。
