# BranchLab 12C3A SQL 结果验证与按需重执行

基线为 `9f009e8`，实现为 `e8f6bc0` 和 `1b0fe06`，目标扩展版本为 1.17。实验使用 Ubuntu WSL、PostgreSQL 16.6 和 UTF-8。

托管普通修复轮可以显式传入 `sql_replay="frame"`。全量观察或全量回退已有完整帧时直接使用，增量观察实际启动修复时采集完整帧，共用它计算历史不可验证证据。每表帧保存在修复尝试专用表中，读取核对数据库、托管事务、代数、图创建身份、后端、事务、验证 ID 和快照。修复完成后审计所有候选 SQL 的 READ 边与完整外部帧及对应私有前缀，再删除帧。回滚和尝试级联删除也会回收原始帧。

每步用当前上游候选输出解析参数，并执行实时关系、权限和写入目标检查。精确复用逐行核对历史 READ 重建值、完整键集合和当前精确表示，并验证旧结果内容和顺序。支持类型白名单之外的值及存在自产前缀的读取走重算。新候选记录本轮真实行版本及 SQL 执行来源，暂存写入创建新 intent。保护逻辑使用 PostgreSQL 16 后端的当前事务统计检测本地业务 DML，另核对 relation filenode。默认策略为全量重放，严格刷新使用原入口。

## 回归

最终版本的正式构建和对照构建各通过 959 项，分别用时 368.07 秒和 370.33 秒，均无失败或跳过。旧 `grouped_cleaning` 示例实际发布了 `fill_20`。

测试覆盖 100 个固定种子（3200–3299），包括复合主键、高精度整数、Unicode、NULL、小数 scale、行删除和新增、同值更新和可见私有前缀。订单专项验证实际发布、帧只在启动修复时保存、完整和增量入口、外部提交后 RR 继续读原快照、本地写入拒绝、权限和 1.16 到 1.17 升级及回滚。对照构建在一份 RR 快照内再执行真实 SELECT 和原 overlay，核对完整行集、顺序、版本、私有前缀及匹配结果。比较构建的附加读取未计入性能测量。

## 基准与诊断

1.17 同版本比较在同一个实验库交替运行，使用增量观察和独立订单历史。各组一次预热和十次正式样本。所有正式样本实际发布同一 B/X 订单，配对模型与计划调用次数一致。服务器设置为 jit=on、work_mem=4MB、shared_buffers=128MB、autovacuum=on。

| 服务器行数 | 全量重放 RR 中位 / p95 | 帧重放 RR 中位 / p95 | 全量重放修复到提交中位 / p95 | 帧重放修复到提交中位 / p95 |
| ---: | ---: | ---: | ---: | ---: |
| 100 | 476 / 520 ms | 500 / 587 ms | 980 / 1034 ms | 1020 / 1131 ms |
| 1000 | 2258 / 6370 ms | 2431 / 6652 ms | 3743 / 8421 ms | 3971 / 8705 ms |

这组订单每轮有四个 SQL 步骤。全量重放为三次补证完整扫描和四次重放扫描，帧方式为三次补全扫描和零次重放扫描。两组均保留增量观察的主键、逻辑范围和投影查询。一个只读步骤精确复用，两个只读步骤从帧重算，一个步骤重新暂存。1000 行典型帧存储约 197 KB。全量观察入口已用真实测试验证可直接使用完整帧。

第一版 1000 行帧修复事务中位数约 6945 ms。独立 nested EXPLAIN 捕获到历史读集证明约 1952 ms，候选读集审计约 1857 ms。两处分别有约 1250 万行被连接过滤。随后两处从对应 SQL 的 READ 边驱动，按节点主键取数。重测中帧方式的修复事务和修复到提交中位数仍分别比同版全量重放高约 8% 和 6%，耗时目标未达到。基准保存冷、暖及慢样本，优化前与最终采样的目录状态不同。

尚未覆盖固定 1.16 性能重跑、同表 16 次读取和高写入数矩阵、全量观察性能矩阵、所有过期与容量故障、ASAN 或 Valgrind。当前原始样本区分源扫描、逻辑重算和端到端时间，逐个原生函数的 CPU、SPI 及内存峰值未完整测量。

[最终基准](BranchLab_12C3A_Benchmark.json) · [优化前基准](BranchLab_12C3A_Benchmark_Before_Proof_Join.json) · [优化前诊断计划](BranchLab_12C3A_Profile.json)

## 复现

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_native_cert_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_native_cert_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" install
python3 -m pytest -q -rs
python3 -m benchmarks.repair_read_frame --output /tmp/branchlab-rrf.json
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" BRANCHLAB_FROZEN_RUNTIME=compare BRANCHLAB_CERTIFICATION=compare install
python3 -m pytest -q -rs
python3 -m examples.grouped_cleaning
```
