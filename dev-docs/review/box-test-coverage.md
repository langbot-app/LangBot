# Box 系统测试覆盖分析

> 更新日期：2026-12-17
>
> 分支：`feat/box-governance`，基于 `master` 的 `42a791fae`
>
> 代码快照：`706ff4c`（PR 联合复核 6 轮收敛修复完成） · [Box 系统架构](./box-architecture.md) · [形式化模型](../formal/box/README.md)

## 1. 治理结果

本轮拆分了 SDK 的 `BoxRuntime` 和 Core 的 `BoxService`，将会话、资源和文件操作分别交给职责明确的模块，并完成 6 个 Review 收敛提交（`c748de4`..`706ff4c`）。Core Box 单测已消除原有的严格 `xfail`，四个并发与恢复模型的 12 项 TLC 检查均符合预期。在 `706ff4c` 上已完成 Ruff、6 项架构/静态门禁、TLA+ 12 项、DST-lite（500 种子 × 40 步；`3b03d83` 基线另完成 2,000 种子 × 40 步）、300 样本扩展 Hypothesis、SDK Box、Core Box + Schedule + i18n、Node 单测及 Docker 集成测试全量复验；部分真实后端与外部服务仍存在环境边界限制。

| 入口文件 | 拆分前 → 拆分后（行） | 职责划分 |
| --- | ---: | --- |
| [BoxRuntime](../../sdk/src/langbot_plugin/box/runtime.py) | 4,919 → 2,288 | 会话获取、容量准入、持久工作区、托管 E2B 生命周期、用量检查点、文件、进程、诊断分别由 8 个模块负责 |
| [BoxService](../../src/langbot/pkg/box/service.py) | 2,885 → 1,330 | 连接、用量上报、制品、绑定恢复、传输、策略、兼容适配分别由 7 个模块负责 |

行数按各入口文件拆分前后的版本统计。下列文件均与对应入口文件同目录。

- **SDK** 的 8 个模块依次为 `session_acquisition.py`、`runtime_admission.py`、`durable_workspaces.py`、`managed_e2b_lifecycle.py`、`usage_checkpoint.py`、`runtime_files.py`、`runtime_processes.py`、`runtime_diagnostics.py`。Runtime 按 [backend.py](../../sdk/src/langbot_plugin/box/backend.py) 声明的能力分派操作。[protocol.py](../../sdk/src/langbot_plugin/box/protocol.py) 统一处理 INIT 的 v2 协议版本和能力协商，缺少版本字段时按 v1 处理。
- **Core** 的 7 个模块依次为 `connection.py`、`usage_reporting.py`、`artifacts.py`、`binding_recovery.py`、`transfers.py`、`policy.py`、`compat.py`。实例级 Box 配置集中在 [config.py](../../src/langbot/pkg/box/config.py)。

## 2. 分层验证结果

| 验证层 | 实测结果 | 覆盖范围 |
| --- | --- | --- |
| Core Box + Schedule + i18n | 573 通过，2 跳过，0 xfailed | `tests/unit_tests/box`、`test_managed_box_turn.py`、`test_pr6_box_mcp_workflow.py` 与 `test_backend_i18n.py` |
| SDK Box 单测 | 1,281 通过，6 跳过 | `sdk/tests/box` 全部契约、崩溃恢复、状态机、属性测试、协议与能力边界 |
| Web 状态钩子 | 2 通过 | [use-box-status.test.mjs](../../web/tests/unit/use-box-status.test.mjs) 验证序列号防旧覆盖及慢响应 settle 后再调度与卸载清理 |
| TLA+ / TLC | 12 项检查均符合预期 | 4 个模型各运行 3 种配置，包括应产生反例的配置 |
| T3 确定性模拟（DST-lite） | 17 个场景均通过（500 种子 × 40 步，`ok=true`；`3b03d83` 跑满 2,000 种子 × 40 步） | 含 `same-binding`；`tools/tests` 729 通过 |
| 扩展 Hypothesis / 属性 Fuzz | Core 13 通过 + SDK 6 通过（`LANGBOT_HYPOTHESIS_EXAMPLES=300`） | 覆盖 Core/Runtime 状态机与编解码属性 Fuzzing |
| Docker 集成测试 | 25 通过，2 跳过（1 项外网镜像排除，1 项 live 凭据文件忽略） | `tests/integration/box` 实容器运行；零测试残留容器 |
| T4 跨后端差分 | 5 通过，2 跳过 | `host`、`docker`、`fake_e2b` 通过，`nsjail` 跳过 |

### 2.1 Core、SDK 与集成测试入口

[Core Box 单测目录](../../tests/unit_tests/box/) 下有 26 个测试文件。[test_box_lifecycle_state_machine_hypothesis.py](../../tests/unit_tests/box/test_box_lifecycle_state_machine_hypothesis.py) 覆盖临时执行后的容量与文件回收、启动取消、失败启动回收等路径，原有的严格 `xfail` 已解决。目录外的调用方测试包括：

- [test_managed_box_turn.py](../../tests/unit_tests/agent/test_managed_box_turn.py) 覆盖托管轮次与清理。
- [test_box_controller.py](../../tests/unit_tests/api/test_box_controller.py) 覆盖 Runtime 状态可见性。
- [test_pr6_box_mcp_workflow.py](../../tests/unit_tests/schedule/test_pr6_box_mcp_workflow.py) 覆盖定时脚本的 Box 禁用、输出投递、容量和超时处理。

[SDK Box 单测目录](../../sdk/tests/box/) 下有 43 个测试文件。另有 [test_box_api.py](../../sdk/tests/api/proxies/test_box_api.py) 检查插件代理的调用授权、运行上下文和文件引用。

| SDK 测试入口 | 核对内容 |
| --- | --- |
| T1 [fake_e2b.py](../../sdk/tests/helpers/fake_e2b.py) 与 [test_e2b_contracts_fake.py](../../sdk/tests/box/test_e2b_contracts_fake.py) | 有状态的模拟 E2B 控制面跨 Runtime 重启保留状态，检查暂停计费、删除确认、失败重试与响应丢失后的恢复 |
| T2 [test_runtime_crash_recovery.py](../../sdk/tests/box/test_runtime_crash_recovery.py) | 用 `SIGKILL` 中断 Runtime，检查 host 执行和托管 E2B 的恢复 |
| `test_box_runtime_hypothesis.py`、`test_box_property_fuzz.py` | Runtime 状态机与属性模糊测试 |
| `test_protocol.py`、`test_runtime_backend_boundaries.py` | 协议协商、后端能力声明与分派边界 |

[T4 差分测试](../../tests/integration/box/test_backend_differential.py) 比较文件操作、会话生命周期、超时后旧代会话退出和容量释放。上表的 5 项通过仅统计这个文件。[集成目录](../../tests/integration/box/) 还包括 `test_box_integration.py`、`test_box_mcp_integration.py`、`test_cloud_box_admission_integration.py`、`test_live_explicit_export.py`、`test_outbox_export.py` 和 `test_upgrade_network_only.py`。

### 2.2 形式化验证

从仓库根目录执行 `./dev-docs/formal/box/run_tlc.sh`。每个模型的 `buggy` 和 `unsafe_mutant` 配置都应产生反例，分别验证能复现原问题、能发现移除保护条件后的错误。`fixed` 配置应以零错误完成。

| 模型 | 核对的性质 |
| --- | --- |
| `BoxGenerationFence.tla` | 共享 `reuse_key` 的会话超时后可恢复，已关闭的运行不能继续执行 |
| `BoxManagedHold.tla` | 获取资源与 `finish()` 并发时，轮次结束后不遗留占用 |
| `BoxSessionCapacity.tla` | 启动失败后容量可回收，槽位不会过早复用，租约不会跨代生效 |
| `BoxE2BRecovery.tla` | 删除须确认，暂停结果未知时计费可核对，资源最终可回收 |

### 2.3 T3 确定性模拟

`tools/base/deterministic_clock.py` 和 `tools/base/deterministic_scheduler.py` 提供可控时钟与调度。`tools/capabilities/box/lifecycle_driver.py` 驱动生命周期操作，[lifecycle_scenarios.py](../../tools/cases/box/lifecycle_scenarios.py) 的 `SCENARIOS` 定义了以下 17 个场景。

| 路径 | 场景 |
| --- | --- |
| 创建、取消与超时 | `create`、`cancel`、`cancel-start`、`timeout` |
| 文件租约、启动失败与清理 | `upload-delete-reap`、`failed-unknown`、`failed-live`、`cleanup-cancel` |
| 共享会话与恢复 | `sibling-timeout`、`same-binding`、`close-recovery` |
| 重连 | `reconnect-verify`、`reconnect-sync` |
| 托管轮次与 E2B | `finish-acquire`、`cancel-acquire`、`pause-resume`、`kill-retry` |

运行入口为 [box_dst.py](../../tools/runners/box_dst.py)。[test_box_dst.py](../../tools/tests/test_box_dst.py) 检查种子回放、指定交错顺序、延迟响应和不变量失败时的命令行行为。

## 3. 变异审计

使用 `tools.runners.mutation_audit`。括号内为各轮的击杀数与总数。`managed_turn.py` 和 `e2b_recovery.py` 两轮的变异总数有变化，表中保留各自的分母。

| 模块 | 治理前 | 治理后 | 遗留项 |
| --- | ---: | ---: | --- |
| `sdk/src/langbot_plugin/box/security.py` | 33.3% (5/15) | **100.0% (15/15)** | 无 |
| `sdk/src/langbot_plugin/box/error_codec.py` | 89.3% (25/28) | **100.0% (30/30)** | 无 |
| `sdk/src/langbot_plugin/box/timeout_retirement.py` | 51.7% (15/29) | **100.0% (29/29)** | 无 |
| `src/langbot/pkg/box/managed_turn.py` | 74.1% (20/27) | **98.0% (50/51)** | 1 个闭合路径等价变异（`M018`），`c748de4` 前为 37/37 |
| `sdk/src/langbot_plugin/box/e2b_recovery.py` | 51.4% (54/105) | **97.3% (110/113)** | 3 个存活 |
| `src/langbot/pkg/box/agent_retention.py` | 72.7% (64/88) | **95.5% (84/88)** | 4 个存活 |
| `src/langbot/pkg/box/admission.py` | 53.4% (39/73) | **84.9% (62/73)** | 11 个存活，审计记录另注明 1 个 `TYPE_CHECKING ERROR(2)` |

## 4. 静态检查与架构门禁

| 入口 | 检查范围 |
| --- | --- |
| [test_box_sdk_boundaries.py](../../tests/unit_tests/box/test_box_sdk_boundaries.py) | 用 AST 扫描 `src/langbot/` 对 Box SDK 的导入。唯一例外按文件和模块匹配，即 `src/langbot/pkg/box/checkpoints.py` 导入 `workspace_checkpoint`，当前位于第 70、119 行 |
| [test_runtime_backend_boundaries.py](../../sdk/tests/box/test_runtime_backend_boundaries.py) | 用 AST 检查 `runtime.py` 和 8 个拆分模块，禁止按具体后端类型做 `isinstance` 判断、用 `hasattr` 探测后端能力或按后端名称字面量分派 |
| `scripts/gates/check_module_graph.py`、`scripts/gates/check_refactor_readiness.py --base-ref master` | 模块依赖方向，以及清理历史依赖和存储边界例外时的准入条件 |
| `scripts/gates/check_storage_boundaries.py`、`scripts/gates/check_tools_boundaries.py` | 存储访问边界与工具分层依赖 |
| `scripts/gates/check_traceback_logging.py master` | 相对基线的异常堆栈日志检查 |
| `sdk/scripts/check_action_consistency.py`、`tools/tests/test_tools_test_discovery.py` | SDK 动作发送与接收处理器的一致性、工具测试的 unittest 发现范围 |

[日志白名单](../../tools/log_scan_allowlist.yaml) 对 [test_skill_network_runtime.py](../../tests/e2e/test_skill_network_runtime.py) 中的负例 `register_skill /workspace/../../etc` 单独登记。该路径触发预期的 `BoxValidationError`，对应日志最多允许出现 1 次。待 Core 对该预期错误停止记录 `exc_info` 后，再收紧此条目。

## 5. 环境限制与待验证项

| 项目 | 186 上的实测边界 | 后续验证 |
| --- | --- | --- |
| nsjail | 已安装 `/usr/local/bin/nsjail`，`NsjailBackend.is_available()` 返回 `True`。主机缺少所需的 userns / cgroup v2 委派，`probe_available()` 返回 `False`，原因为 `isolation_unavailable` | 在具备委派条件的 Linux 主机或 CI 上补跑 `test_nsjail_v1_live.py` 的 1 项和 T4 的 2 项 |
| Windows host | Linux 上跳过 5 项 Windows 测试 | 在 Windows 主机或 CI 上验证 `test_windows_host_backend.py` 和 `test_windows_workspace_operations.py` |
| 完整远程 Runtime 链路 | [test_box_integration.py](../../tests/integration/box/test_box_integration.py) 中的 `test_full_service_to_remote_runtime` 需要默认镜像 `rockchin/langbot-sandbox:latest`。186 访问 `docker.io` 超时，拉取受阻 | 默认镜像可用后补跑。T4 Docker 使用本机已缓存的 `python:3.12-alpine`（48.9 MB），未验证默认镜像 |
| 真实模型显式导出 | [test_live_explicit_export.py](../../tests/integration/box/test_live_explicit_export.py) 需要真实 LLM 服务凭据 `BOX_LIVE_API_KEY` | 在已配置凭据的环境验证 |
