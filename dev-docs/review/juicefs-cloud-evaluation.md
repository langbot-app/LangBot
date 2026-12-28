# JuiceFS 工作目录与 Cloud 适用性实测

**建议保留为自托管 Linux 的可选后端，暂不开放托管 Cloud。** 本轮确认了独立挂载、单写者交接、配额和按需读取。读大文件的开头能节省对象下载量，首个结果的等待时间仍受挂载和元数据访问影响。实际 Docker 守护进程在绑定工作目录时被拒绝，nsjail 也未通过就绪检查。两条执行路径都需要在满足运行条件的节点另行验收。

## 范围与证据

基线为 `60b11835` 加本次工作目录候选改动，使用仓内 SDK、Python 3.12.14、Linux 5.10 x86-64、FUSE 3.3.0、JuiceFS CE 1.4.2、PostgreSQL 16 和 MinIO RELEASE.2025-09-07T16-13-09Z。元数据和对象服务均为临时实例，只在本机回环地址发布端口。客户进程、挂载点和文件缓存分开，仍共用一台物理机、操作系统缓存和存储服务。这里只把新启动的客户端称为冷客户端。

| 验证 | 结果与边界 |
| --- | --- |
| [Core 策略](../../tests/unit_tests/box/test_juicefs_workspace.py) 与 [SDK 契约](../../sdk/tests/box/test_juicefs_workspace.py) | 24 项、22 项通过。包括不兼容配置拒绝、旧快照保护、挂载身份校验、交接和异常清理 |
| [SDK 实挂载测试](../../sdk/tests/e2e/test_juicefs_workspace_live.py) | 17 项通过。使用真实 PostgreSQL、MinIO、JuiceFS FUSE，替身仅用于沙箱执行进程。验证重挂、双客户端互斥、旧部署代次拒绝、未清理标记阻止重开、其他租户保留、自动挂载及空闲回收 |
| 同机两个目录、三个独立子目录挂载 | 两个客户端挂同一目录，第三个挂另一目录。两个目录的同名文件内容不同。同目录第二个客户端无法同时获得排他锁，释放后可接管 |
| 独立目录配额 | 设置 8 MiB 和 16 个 inode。超额写入和超额创建文件分别得到 `EDQUOT`，另一目录仍能写入。容量按照文件系统计费块和 inode 计算 |
| 真实 Docker 26.1.3 | Box Runtime 通过所有者与配额检查后，Docker 绑定 `files/` 失败，报 `invalid mount config for type "bind": stat <owner>/files: permission denied`。本机未启用 FUSE 的 `user_allow_other`，未调整全机权限。已确认失败清理没有遗留此实例容器或活动标记 |
| 真实 nsjail | 现有 [沙箱探针](../../scripts/probes/box_lazy_workspace.py) 在命令执行前返回 `nsjail readiness failed`。环境还报告没有可用的 cgroup v2 硬内存限额，未据此推断唯一根因 |

本机另用 SQLite 和本地文件后端做了非特权双挂载读写及卸载检查。这只验证了基础 FUSE 条件，下面的性能数据全部来自 PostgreSQL 和 MinIO。

## 单文件冷读和提交

[自动挂载探针](../../scripts/probes/juicefs_owner_io.py) 通过 SDK 的 `JuiceFSWorkspace` 打开专属挂载，每次切换到新部署代次。管理员挂载保持在线。客户端使用实际自动挂载参数，关闭元数据缓存、磁盘块缓存和异步写回。目录配额为 96 MiB、4,096 个 inode。每次使用相同的 64 MiB 随机二进制源文件，写入新的 8 MiB 增量文件。初次创建目录、配额并认领用时 959 ms，包含写入源文件和卸载累计 1,446 ms。

| 指标 | 第 1 轮 | 第 2 轮 | 第 3 轮 | 中位数 |
| --- | ---: | ---: | ---: | ---: |
| 单对象直接下载并校验 SHA-256，ms | 375 | 600 | 432 | 432 |
| 自动挂载并获得写者锁，ms | 560 | 745 | 610 | 610 |
| 读出并比对前 4 KiB，累计 ms | 611 | 779 | 648 | 648 |
| 首读时 JuiceFS 报告的 GET 数据量，MiB | 8.000 | 0.125 | 4.125 | 4.125 |
| 完整读取并校验 SHA-256，累计 ms | 1,515 | 1,553 | 1,213 | 1,515 |
| 写入 8 MiB、fsync 并重命名，ms | 110 | 150 | 99 | 110 |
| 同一写入含关闭挂载，ms | 243 | 296 | 239 | 243 |
| 新挂载读回 8 MiB 并逐字节核对，ms | 929 | 619 | 654 | 654 |

读延迟从开始认领目录计时，写入和重挂各自重新计时。直接下载对照不含目录恢复或解压。首读中位下载量约为源文件的 6.4%，但本机直接下载整个对象更快。GET 计数包括读前预取，采样点可能早于后台预取结束。不能据此承诺每次读 4 KiB 只下载固定大小的数据。完整读取后的 GET 计数为 64–72 MiB，包含首读、再次读取和预取。此处的提交是普通文件操作，没有验证外部动作、分布式事务或业务回滚。

## 大项目冷启动

第二个工作集包含 LocalAgent、仓内 SDK、运行依赖和仓库跟踪文件。共 11,378 个普通文件、259,352,486 字节，完整树指纹为 `4702347a5e021d84bbe87c2d048b2aab8caa7e18248a0ee714ec91fd5049affd`。打包时排除了插件本地虚拟环境和测试缓存。首次发布使用严格关闭元数据缓存的挂载，日志中从种子挂载就绪到退出约 1,230 秒。这部分成本单列，未计入下表。发布期间的一次采样已累计 459,584 次 getattr 和 427,245 次 lookup，两个操作各累计耗时约 360 秒。元数据服务与目录层级对首次搬迁成本影响很大。

每个模式启动独立 Python 进程，从恢复目录导入 LocalAgent 的模型选择代码并构造 SDK 消息，校验预期输出 `a,b`。随后核对全树的路径、文件摘要、可执行位、符号链接和空目录。压缩包先下载并核验摘要、解压。JuiceFS 模式先删除发布端缓存，再使用独立挂载和客户端缓存，元数据缓存关闭。这里使用运维预挂载方式的客户端设置，区别于上节的自动挂载路径。

**每种模式仅一次完整样本，不能估算尾延迟。** 首轮三个模式都完成校验，保留探针逐条输出的原始 JSON 后终止了第二轮重复测量。运行中通过 `.stats` 读取客户端计数。全量复制阶段同期发生约 50 秒的额外目录占用扫描，可能增加元数据竞争或预热缓存，该项仅作定性参考。压缩包恢复和直接运行两项都在该次扫描前完成。

| 模式 | 首个正确结果 | 首次 GET | 全树校验累计耗时 | 全量 GET |
| --- | ---: | ---: | ---: | ---: |
| 下载单个压缩包并解压 | 8.841 s | 135,790,515 B | 10.545 s | 135,790,515 B |
| JuiceFS 直接运行 | 4.338 s | 6,499,614 B | 337.534 s | 265,291,304 B |
| 从 JuiceFS 全量复制后运行 | 513.488 s | 265,635,745 B | 515.241 s | 265,635,745 B |

本次按需读取首个结果只取回逻辑文件量的 2.51%，包含 308 ms 的挂载耗时。全树读取则用时约为压缩包方案的 32 倍。需要在多个节点频繁切换、每次仅读少量文件的工作目录可进一步做部署试验。全仓重建、整体扫描、首次迁移应同时评估整包恢复。下载字节数仅计 JuiceFS 的对象 GET 载荷或压缩包的对象长度，未包含协议、数据库和本机磁盘流量。

两个 FUSE 样本都另写 8 MiB 数据，重命名文件、删除一个旧文件、卸载并在新挂载逐字节验证。直接运行和全量复制的更新至卸载分别为 246 ms、216 ms，重新挂载并读回校验分别为 444 ms、328 ms。全量复制只回传已知差异，不含扫描查找改动的成本。

## 运营成本和上线条件

- 三个独立子目录客户端在一次顺序启动中共耗时 1.72 s。各自 `.stats` 的 `juicefs_memory` 瞬时值约 84–88 MiB。这个采样不能当作每个活跃工作目录的资源上限。需要把管理员挂载、客户端、元数据服务、对象存储、后台清理和闲置挂载卸载计入容量规划。
- [Core 选择策略](../../src/langbot/pkg/box/backend_policy.py) 拒绝多工作区部署、托管准入和同时启用助手快照的配置。[SDK 存储提供方](../../sdk/src/langbot_plugin/box/workspace_storage.py) 要求自托管 Linux 上的 Docker 或 nsjail。保留这些检查。即使 FUSE 能正常读写，也要验证实际执行后端只能挂到当前所有者的 `files/`，不能看到管理目录、挂载凭据或其他租户的数据。
- 本轮覆盖同机双客户端和软件模拟的旧代次，未做跨节点网络分区、旧节点失联后继续运行、数据库主备切换、对象服务故障或数据中心级恢复。托管接入前，需要独立的租户凭据与存储访问边界、跨节点写者隔离、失联处理、读写计量和可审计的回收流程。存在未确认停止的旧写者时，应保留活动标记，禁止另一节点强行接管。
- 工作目录内容按已有后端管理。只有显式交付的成果才走用户文件发布流程。切换存储前应先停写、保留独立备份并核对内容，再按[用户指南](../../docs/zh/usage/sandbox/readme.mdx)执行迁移。目录持久化不承诺重放外部操作，也不把临时的 Agent Team 调度目录变成长期卷。

## 复现

在已准备好本地镜像、非特权 FUSE 权限和锁定依赖的专用 Linux 测试环境运行。镜像和 JuiceFS 客户端版本可参考[冷恢复工作流](../../.github/workflows/box-cold-recovery.yml)。`JUICEFS` 指向已校验的可执行文件，`POSTGRES_IMAGE`、`MINIO_IMAGE` 指向已安装的本地镜像，`SCRATCH` 是仓库外新建的私有目录。保留 stdout 结果，勿发布含内部地址或凭据的原始日志。

```sh
export SPACE__DISABLE_TELEMETRY=true LANGBOT_TEST_JUICEFS="$JUICEFS"
export POSTGRES_IMAGE MINIO_IMAGE
uv run --no-sync pytest -q tests/unit_tests/box/test_juicefs_workspace.py
(cd sdk && uv run --no-sync pytest -q tests/box/test_juicefs_workspace.py)
(cd sdk && PYTHONPATH="$PWD/.." ../.venv/bin/python -m pytest -q tests/e2e/test_juicefs_workspace_live.py)
.venv/bin/python -m scripts.probes.juicefs_owner_io --work-dir "$SCRATCH" --juicefs "$JUICEFS" \
  --postgres-image "$POSTGRES_IMAGE" --minio-image "$MINIO_IMAGE" --rounds 3
.venv/bin/python scripts/probes/box_workspace_fixture.py "$SCRATCH/source" --with-checkout
.venv/bin/python scripts/probes/box_lazy_workspace.py --fixture "$SCRATCH/source" \
  --work-dir "$SCRATCH" --juicefs "$JUICEFS" --postgres-image "$POSTGRES_IMAGE" \
  --minio-image "$MINIO_IMAGE" --strict-client --delta-bytes 8388608 --rounds 1
```
