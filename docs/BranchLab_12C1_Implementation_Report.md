# BranchLab 12C1 按有效读集增量检测

工程基线为 `14c66c0581af976a6c4ed17a52f67aa71fc5ce0e`（1.13）。实现提交为 `843fdc2d80c8bfec372a60df2639bf8d15c8a322`（1.14）。升级无目录 DDL。在本机 Ubuntu WSL、PostgreSQL 16.6、UTF-8 和 C locale 中验证。

增量入口与全量入口使用相同的图所有权检查和读写 RR 事务边界。原生实现从冻结的有效读集取得外部与自产节点，核对掩码及 REQUIRED_READ 的并集、节点归属和 SVN 绑定完整性。业务关系先按 OID 顺序获取 ACCESS SHARE 并检查当前目录、ACL 和私有写入目标。之后以登录角色扫描主键清单，按每批 256 个完整强类型键查询有效列、私有写入键和真实行版本。返回键用 PostgreSQL JSONB 等价语义验证，并与同快照主键清单核对覆盖。有效历史节点逐个比较，同键的历史版本保留各自的证据。

过滤逻辑独立查询外部匹配主键。同表同过滤条件共用结果，无过滤时使用主键清单。每个读节点随后按其历史可见私有意图叠加，写入项保留原约束校验义务。缺失的外部键可与未观测的剪枝节点区分。增量报告将全局物理诊断置为 JSON `null`，另外提供有效版本变化和有作用域的证据。

Python 驱动显式选择增量托管轮。刷新仍将完整帧交给 12B，最终提交仍走原有认证和发布协议。实际启动托管修复时，如果此前跳过了外部节点，修复入口同快照补取全量物理不可验证证据，保存在私有尝试记录中。09B 原有的输入可复用判断依赖这份证据。全量回退用于 legacy、非默认主键索引形状，以及至少 1024 个外部历史节点且全部保留的情况。最后一项来自预实验中全保留负载的测量，当前阈值只覆盖全保留。

## 回归

正式构建和对照构建分别通过 748 项，用时 134.22 s 和 135.78 s，均零失败和零跳过。119 项新增用例包括 108 个固定种子（1400–1507）真实 PostgreSQL 同快照配对。对照覆盖有效变化、版本证据、私有读写义务、逻辑匹配和传播节点状态。专项覆盖实际剪枝、跨表守卫完整绑定、257 键跨批、超过 10000 行拒绝及重试、旧 RR 对并发插入的一致性、新 RR 发现空范围幻读、1.13 升级与历史回执、历史有效集合破坏拒绝、托管两轮修复和实际 B/Y 发布。旧 grouped_cleaning 实际发布了 `fill_20`。

专项覆盖仍有缺口。并发插入测试把写入提交安排在同一 RR 的两次 API 调用之间，未独立设置物理与逻辑阶段之间的屏障。逐项 ACL 撤销、非默认 opclass 路径、跨阶段取消、64 MiB 超限和长时间内存占用没有新增专项。未运行 ASAN 或 Valgrind。升级测试使用 1.14 共享库验证 1.13 目录升级。定时的 1.13 基线另外用固定提交编译的独立共享库和独立数据库。

## WSL 基准

每组 1 次预热和 10 个正式样本。1.14 全量与增量交替顺序，在各自新开的 RR 事务观察同一冻结图和已提交业务状态。正式计时包含客户端事务、报告传输和解析。除新库试验外，同负载在一份冻结图上重复测量。`jit=on`、`work_mem=4MB`、`shared_buffers=128MB`、`autovacuum=on`。合成表装载后执行 `ANALYZE`。初始化开销和全部正式样本保存在原始数据。

| 负载 | 全量中位 / p95 (ms) | 增量请求中位 / p95 (ms) | 比较外部节点 |
| --- | ---: | ---: | ---: |
| 100 行、5 列、5 个有效键 | 53.55 / 57.01 | 28.57 / 30.49 | 500 → 5 |
| 1000 行、5 列、10 个有效键 | 454.85 / 510.57 | 131.04 / 135.87 | 5000 → 10 |
| 1000 行、5 列、100 个有效键、有逻辑过滤 | 465.42 / 506.28 | 209.07 / 219.26 | 5000 → 100 |
| 1000 行、5 列、全部保留 | 598.32 / 623.42 | 646.33 / 696.10 | 5000，全量回退 10/10 |
| 1000 行、20 列、10 个有效键 | 1948.72 / 2010.25 | 576.41 / 607.97 | 20000 → 10 |
| 1000 行订单，价格变更通过守卫 | 396.21 / 402.09 | 168.83 / 179.50 | 5004 → 7 |
| 100 行、每对样本新建数据库及扩展 | 67.04 / 69.51 | 65.05 / 69.99 | 500 → 5 |
| 两轮托管订单修复 | 402.99 / 435.67 | 440.93 / 457.67 | 三轮观察 |

1000 行、5 列、10 个键组的值和键投影从 850431 字节减到 172 字节，另有 40894 字节的全表键清单。服务端 `frame_ms + physical_compare_ms` 中位数从 279.98 ms 减到 83.85 ms。此和包含增量的计划、键扫描、逻辑查询以及双方相关的写入检查。5 列 100 键组额外执行一次逻辑查询，返回 1000 个匹配键，该和从 285.23 ms 减到 157.04 ms。20 列组的冻结计划审计是增量路径的主要单项成本之一。

分开执行的 EXPLAIN ANALYZE BUFFERS 显示 10 键取值使用主键索引，执行 0.149 ms，命中 30 个共享块。键清单扫描执行 1.965 ms，命中 112 块。全量取值执行 5.253 ms，同样命中 112 块。这三次共享块读取均为 0。缓冲命中次数包含重复访问，完整增量流程仍需键清单扫描。投影字节的变化衡量 PostgreSQL 返回值体积。

两轮修复的全部正式样本用了同样的模型回调数 `[1,2,0]` 和计划回调数 `[3,3,0]`，实际提交 `(1001, B, Y)`。增量托管循环的中位数高约 9.4%，计时含真实重建和补证。该行统计修复循环，实际最终提交作为等价性校验在计时区间外执行。

固定 1.13 UTF-8 基线的 100 行、1000 行 10 键、100 键、全保留、20 列及订单组中位数分别为 67.94、1832.42、1901.75、2047.14、1768.10 和 1724.77 ms。独立数据库的目录状态与执行计划可能有差异，性能目标使用同一 1.14 构建和冻结图配对的结果。首次基线实验沿用了 SQL_ASCII 模板，设置读取返回 Python bytes，报告序列化失败。随后在 UTF-8 基线库完整重跑。

规模矩阵仍缺 5000/10000 行、50% 保留、重复 SQL 和扇出矩阵。每对新目录采样只完成 100 行。EXPLAIN 只覆盖三个取数行型，低层 SPI 内存峰值、每表逐批统计、逻辑过滤的独立计划未完整记录。

## 重现

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_native_cert_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_native_cert_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" install
python3 -m pytest -q -rs
python3 -m examples.grouped_cleaning
python3 -m benchmarks.ers_incremental_validation --output /tmp/branchlab-ers-native.json
python3 -m benchmarks.ers_incremental_validation --fresh --output /tmp/branchlab-ers-fresh-utf8.json
python3 -m benchmarks.ers_incremental_validation --order --output /tmp/branchlab-ers-order.json
python3 -m benchmarks.ers_incremental_validation --managed --output /tmp/branchlab-ers-managed.json
python3 -m benchmarks.ers_incremental_validation --profile --output /tmp/branchlab-ers-profile.json
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" BRANCHLAB_CERTIFICATION=compare install
python3 -m pytest -q -rs
```

已有测试库可先执行 `ALTER EXTENSION branchlab_g0 UPDATE TO '1.14'`。在单独的 UTF-8 基线库中安装 1.13 目录并将 `branchlab_g0.call` 指向从 `14c66c0` 构建的共享库，再设置基线 DSN 和运行 `--reference` 或 `--reference --order`。对照构建在记录增量托管轮之前比对同一快照下的全量传播决策，和 12B 同帧原始证书比对共用构建选项。

[基准原始样本](BranchLab_12C1_Benchmark.json) · [取数执行计划](BranchLab_12C1_Profile.json)
