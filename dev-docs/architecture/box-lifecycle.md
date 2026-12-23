# Box 生命周期与兼容升级

## 先确定所有者

| 状态 | 负责维护的代码 | 可以释放的条件 |
| --- | --- | --- |
| 业务作用域、运行绑定和导入回执 | Core `box/binding.py`、`runner.py`、`binding_recovery.py` | 运行结束先关闭入口，再清理本轮目录、释放持有和临时文件授权 |
| 计算实例及代次 | SDK `box/session_registry.py`、`session_acquisition.py` | 同一实例的清理完成。不能确认停止时保留资源，等待核查 |
| 在途命令、文件传输和进程 | Runtime `SessionOperations`、`runtime_files.py`、`runtime_processes.py` | 只归还实际取得的那一代操作计数。旧回调不能更改新实例 |
| 回合持有 | Core `ManagedBoxTurn`、Runtime `TurnHolds` | 显式归还或已协商的租约过期。归还本身不强制删除实例 |
| 目录和卷 | `SessionWorkspace`、`DurableWorkspaceManager`、`ManagedFiles` | 临时目录随实例释放，命名目录按所有者重置或到期，托管文件池还受容量淘汰影响 |
| 槽位和资源单位 | `CapacityManager`、`ManagedSandboxRecovery` | 确认停止后释放。暂停可释放运行槽位，保留的内存仍占节点预算 |
| 已确认计算用量 | `SessionMeter`、`SandboxUsageOutbox`、Core `billing.py` | 确认窗口持久化后才能推进游标。Space 确认整批后 ACK |

同一代可以有多个使用者。Run 的文件授权和交付句柄独立，复用同一环境的命令仍共享工作目录。选择复用范围时必须考虑这个约束。

## 请求路径

1. Core 根据可信上下文确定 `BoxScope`，应用原有的后端与配置版本后缀。Runtime 在实例和工作区对应的部署代次下分配物理 ID。
2. 申请返回的 `SessionHandle` 由本次运行保存。绑定时点查目标，验证安装、可见范围、配置、目录和实例代次。显式选择已列出的会话仍可用。没有本轮申请回执的资源级 API 不提供跨调用的同代承诺。
3. `BoxSpec` 保留为已有 RPC 和提供方的兼容格式。`EnvironmentSpec` 只比较环境属性，连接、配额和挂载另行校验。`ExecutionRequest` 保存单次命令及环境变量，隐式启动时不将这次命令的变量安装到实例。
4. 命令超时后，仅 Runtime 已确认完成清理的超时退役回执能授权后继实例。重建前后都检查原 run 和部署代次。临时目录重新导入已授权输入，检查内容摘要和原路径。持久目录只验证已有文件，不覆盖用户修改。工作流固定在原代次，丢失时要求重新开始。
5. 只对明确在执行前拒绝的请求重试一次。超时命令、结果未知的命令、导出和消息投递都不能因切换版本而重放。成功接收文件后，源文件清理失败仅报告警告。

## 分批发布

先部署兼容版 Box Runtime，再启用配套 Core 和 SDK，最后更新独立插件。源码、Docker 与独立 Core wheel 的依赖路径见 [SDK 发布说明](../../sdk/RELEASING.md)。每个 Runtime 独占自己的身份和数据目录。先排空旧进程，再由新实例接管。重连需重新协商能力。

| 能力 | 新链路 | 旧端或未确认时 |
| --- | --- | --- |
| `conditional_session_delete` | 在同一个会话操作锁内核对代次并删除 | 自动工作流回收留给正常到期机制，关注关闭 TTL 的部署。禁止用先查后删模拟条件删除 |
| `managed_process_generation` | 创建、查询、停止和 WebSocket 连接都携带会话代次 | 保留旧版行为。已取得的受保护句柄不得静默降级 |
| `managed_turn_lease` | Core 请求 120 秒租约，每 40 秒续期。续期不唤醒或重新取得会话 | 旧调用者仍走原回合释放与空闲回收 |
| `structured_file_operation` | 通过专用动作返回有界结构化结果 | Core 在命令展示截断前解析原始记录 |
| `box.selected_ids` | Runner 按本批路径顺序读取尚未投递的句柄 | 只有确认未尝试导出才可以选择原 run 级接口 |

自托管新配置中 `box.allow_workspace_capacity_expansion` 默认关闭。旧配置缺少该项时保留按工作区需求提高节点限制的行为。迁移前核对 `box.limits.max_sessions`，工作区设置不能通过查询状态改变节点上限。

## 回退与核查

- 先停止新申请，待在途执行和已受理的文件处理结束。保留未确认请求的原回执。按插件、Core、Runtime 的顺序回退，保留数据目录、实例标识和原有密钥来源。
- 现有恢复记录和 `pending` 表继续可读。新增的 `reservations_v1` 与 `confirmed_windows_v1` 只补充信息。旧 Runtime 不处理新增暂存窗口，重新升级后才能继续迁入待投递队列。不得人工重放或按停机时长补计。
- 优先观察创建结果未明数及最久等待时间、队列超时、已知和未知预留、确认窗口损坏及未 ACK 事件。工作区仍在续签授权不能证明某个 Turn 还在使用。
- 先按 [跨组件测试说明](../CROSS_COMPONENT_TESTING.md) 跑 Core、SDK 和安装后的 Runner 文件交付链路，再按变更选择 Docker、远程提供方及真实挂载验证。FakeBackend 可以确定时序和回执，不能证明外部资源已经回收。
- [形式化模型](../formal/box/README.md) 检查有限状态下的代次、持有、容量和回收。负例必须命中预期不变量。模型检查不覆盖真实提供方的时延和故障分布。
