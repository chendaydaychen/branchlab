# BranchLab 12C3B：候选图批量物化与父代内容迁移

基线为 `50bfb8c53c68f05a2a375249d71b847e60bf5302`（1.17）。扩展 1.18 保留默认 `full / row`，增加独立的 `graph_materialization=batch|transfer`。每代仍生成完整、独立、可查询的 G0，并重建完整 G1/G2；没有跨代物理节点共享，也没有改变原始/语义提交准入、业务锁或原子回执。

## 实现与提交

| 阶段 | 提交 | 内容 |
| --- | --- | --- |
| B0 | `0600ade` | 固定 1.17 重跑与原生 READ 物化分项计数 |
| B1 | `596532b` | 有界批次、完整候选 DataNode、READ/RAW 与独立策略参数 |
| B2 | `9091290` | source SQL 实际 READ 内容验证迁移与新候选身份 |
| B3 | `60dc64f` | SPI 内存上下文修复、完整图差分和原子回滚检查 |
| B4 | `0f07185` | fresh catalog 慢计划修复与交替实验驱动 |
| 补充 | `a629617` | ERS/mask/代数检查、升级前回执兼容、运行说明 |
| 补充 | `f45a13dc6413443fedc7dda2b0ad0c10733dd522` | 完整列集合/PK 检查、私有 provenance 检查、1.17 客户端默认兼容 |
| 最终原生实现 | `c3f5d5403e73b673a524731fd9e64db3b42bb671` | 迁移限于 int2/4/8、有限 numeric、bool、text、varchar，DATE 与 numeric NaN 走当前构造 |

`native/graph_materialization.c` 仅接收内部真实扫描或 RRF/PWS overlay 产生的 `CapturedRow[]`。批次上限为 256 行、2048 cells、1 MiB 输入估计，同时检查实际展开输入不超过 1 MiB；单行超限拒绝，原生批次上下文超过 64 MiB 拒绝，不截断。按当前注册关系独立核对完整列集合和完整 PK；PK 使用 PostgreSQL JSONB 等值，已存在完整 body 使用精确文本表示核对。正常 staged/legacy 初始构图仍逐行执行，WRITE 仍保留原语句边界和新 UUID。

每批按原行序和数据库 locale 的列序 INSERT；另一个 SPI 语句读取当前图/关系 DataNode，以原生排序、完整 JSONB PK 和 column/version 二分查找完成一对一解析。该排序只用于内部查找，不改变 ID 分配或结果数组。随后按当前 DataNode ID 插入 READ，conflict 保留既有 data_set；实际当前 producer 生成 DISTINCT RAW。新节点、READ/RAW 的新增量与 conflict 命中分别计数；READ 在 INSERT 前独立计已有端点，不能把 conflict UPDATE 的 processed 计作新增。

`transfer` 仅匹配已准入父图的对应 SQL 实际 READ，经 schema/PK、真实行 token、完整精确 body 及外部 provenance 核对后，将父代 body 作为新图 INSERT 输入。所有候选 ID 均重新分配；私有数据永远依据当前 scratch PWS。同值 UPDATE 也改变整行全部列的 identity，不迁移旧完整 body。每批生成 source 创建 xid、source SQL、relation、迁移数和 source→current 映射 SHA-256 witness，保存到 SQL body 和 repair_steps evidence，由旧 fingerprint 覆盖。完整映射只在本轮批次内使用。

注意：当前 transfer 为校验仍构造所有当前比较 body；`fresh_body_cells` 指最终选用当前 body 的输入数量，并不表示只进行了这些 JSONB 构造。重复 SQL 的 transfer 计数是 READ incidence，同一父节点可再次计数；实际新插入 DataNode 数不会因此减少。候选完整节点、边数量及 pg_column_size 存储代理由实验驱动独立查询。

Python 默认 row 时不向 1.17 服务端发送新参数；严格刷新沿用 full/row，并在客户端 round report 中明确实际策略和回退原因。advance/record_output 不允许改变模式。新增 migration 为 no-op `1.17--1.18.sql`，没有新持久化表或新公共 body/frame/producer 输入接口。

## 测量与慢计划修复

B0 最后一个 1000 行 frame 样本的 Q1 有 5000 cells，READ 物化约 776 ms（RR 至 finish 1515 ms）；DataNode 286 ms、READ 333 ms、producer 查询 97 ms、RAW 54 ms，各 1000 次 SPI。物化约占一半 RR 成本，因此先做 B1，而非更改 C1/C2 或业务锁协议。

首版 batch 的 identity 解析产生约 445 万行 join filter；加入 lateral 后，fresh catalog 的错误行数估计仍可能选择 graph 前缀索引，每个身份反复扫整图。最终采用一次图/关系扫描与原生完整键查找，避免依赖“刚插入图估计只有一行”的计划选择。

fresh catalog 又暴露了约 2500 万行过滤的历史证明/RAW witness 连接：相同 SQL 在成熟目录很快，在新目录可耗时数秒。真实 nested auto_explain 定位后，将节点查找明确约束为 globally unique PK 的内部查询，归属检查仍在外层保留；READ adjacency 先聚合，RAW 展开从实际 RAW→WRITE→Data→READ 驱动，避免先组合全量 READ。改动只重写等价查询，不改变传播条件、认证字段、FK 或 revision trigger。优化前/后计划和原始慢样本均保留，没有全局关闭 JIT 或增大 work_mem。

诊断与正式计时分离，auto_explain 使用 nested statements、ANALYZE、BUFFERS、TRIGGERS、JSON。正式主实验同版五策略交替，fresh 每样本新库、growing 同库保留历史，每组一次预热和十次正式独立修复。计入 RR、计划、activation、最终认证及物理 COMMIT，初始 G0 另列。模型/计划为零延迟 stub，实际调用次数和发布结果保留。

## 冻结版本结果

正式构建 1118 项通过（444.46 s），双 compare 构建 1118 项通过（458.43 s），均无跳过。ASAN 扩展专项 150 项通过（426.60 s），排除单独升级用例，后者在两套完整回归中通过。legacy grouped_cleaning 实际发布 fill_20。日志摘要及校验见 [Validation](BranchLab_12C3B_Validation.json)。

[逐样本结果](BranchLab_12C3B_Benchmark.json) 含 104 组策略与负载组合，每组 1 次预热及 10 次正式样本。1040 次正式运行中 1010 次 COMMITTED，30 次预期 WRITE_BLOCKED，未见审计异常。按相同 workload、catalog、index 核对真实 DML 的选中 ID、发布值、模型和计划调用数，各策略一致。统计仅用正式提交样本，P95 取 nearest rank，n=10 时等于样本最大值，不能推断稳定尾分布。growing 使用共享增长目录并轮换策略，各样本实际起止规模不同。

### 订单

均为 incremental observation，A/C 为 full + row/batch，B/D/E 为 frame + row/batch/transfer。下表单位 ms，单元格为中位数 / P95。物化为各 SQL 的原生 READ 物化时间之和，RR 为开始到 finish，端到端至物理提交，三项范围嵌套。初始 G0、freeze/adopt 另计。

| 行数与目录 | 组 | 物化 | RR | 端到端 |
| --- | --- | ---: | ---: | ---: |
| 100 fresh | A | 79 / 89 | 273 / 286 | 536 / 548 |
| 100 fresh | B | 81 / 87 | 296 / 329 | 564 / 609 |
| 100 fresh | C | 32 / 59 | 229 / 285 | 492 / 554 |
| 100 fresh | D | 32 / 52 | 243 / 281 | 515 / 562 |
| 100 fresh | E | 45 / 52 | 255 / 269 | 524 / 534 |
| 100 growing | A | 85 / 92 | 290 / 306 | 555 / 606 |
| 100 growing | B | 84 / 91 | 310 / 355 | 579 / 620 |
| 100 growing | C | 34 / 54 | 235 / 260 | 497 / 543 |
| 100 growing | D | 35 / 39 | 254 / 294 | 526 / 570 |
| 100 growing | E | 47 / 55 | 275 / 302 | 549 / 599 |
| 1000 fresh | A | 1784 / 1827 | 2718 / 2758 | 4003 / 4027 |
| 1000 fresh | B | 888 / 1890 | 1907 / 2914 | 3187 / 4232 |
| 1000 fresh | C | 367 / 400 | 1231 / 1370 | 2530 / 2634 |
| 1000 fresh | D | 362 / 383 | 1326 / 1431 | 2594 / 2866 |
| 1000 fresh | E | 523 / 560 | 1440 / 1578 | 2708 / 2839 |
| 1000 growing | A | 858 / 987 | 1532 / 1715 | 2571 / 2753 |
| 1000 growing | B | 858 / 920 | 1578 / 1643 | 2594 / 2741 |
| 1000 growing | C | 468 / 478 | 1106 / 1169 | 2108 / 2350 |
| 1000 growing | D | 462 / 505 | 1200 / 1295 | 2216 / 2464 |
| 1000 growing | E | 643 / 661 | 1349 / 1404 | 2355 / 2519 |

- 1000 行 B→D，fresh 的物化、RR、端到端中位数分别减少 59.3%、30.5%、18.6%，growing 分别减少 46.2%、23.9%、14.6%。growing 的物化未达到 50%，A→C 同样仅减少约 45%。按样本 index 配对后，B→D 端到端相对差值的中位数为 −20.2% / −15.4%。同环境固定 1.17 新库 A/B 端到端为 6045 / 6186 ms，跨版本还包含证明查询变化。
- 各订单都发布 (1001, B, X)，修复模型 1 次、计划 3 次。full 业务完整扫描 3+4 次，frame 为 3+0 次。1000 行 Q1 的 READ 物化计数 row/batch/transfer 为 4000/25/33，batch 降低 99.4%，四条 SQL 合计 4012/40/52。三者 Q1 均实际新增 5000 个 DataNode 和 5000 条 READ。E 选中 4995 个父代 body，5 个来自当前行。D→E 新库物化中位数增加 44.7%，未达减少 15% 的目标。
- 5000 行 growing，B/D/E 端到端中位数为 13636/12893/14855 ms。10000 行为 32391/33782/42094 ms，P95 为 50778/36540/43406 ms。D 每批都读取该图该表已存在的 DataNode，批次数与待扫描节点数同时增长。5000→10000 行，Q1 的 D 身份解析由约 1940 增至 7518 ms，E 另付父图验证约 8192 ms。减少 SPI 次数仍无法抵消反复扫描成本。

### 重复读取与写集

下表为 fresh 端到端中位数（ms）。自定义读取仅返回 id=1，完整行、列和 READ 仍全部采集。原全结果 1000×5×16 触发 1 MiB semantic context 限制，未放宽限制。旧驱动在取消后访问已不存在的候选，掩盖了拒绝原因。修复后全部重复读取组统一选择性重跑，旧样本及日志单列为 Z 盘 12c3b-repeat5-full-output-before-boundary.*，未计入这里的统计。

| 行×列×次数 | B | D | E |
| --- | ---: | ---: | ---: |
| 100×5×1 | 615 | 560 | 577 |
| 100×5×4 | 992 | 831 | 879 |
| 100×5×16 | 2726 | 1944 | 2123 |
| 1000×5×1 | 5834 | 4396 | 4571 |
| 1000×5×4 | 8594 | 6303 | 7713 |
| 1000×5×16 | 62363 | 18167 | 20493 |
| 100×20×1 | 1316 | 1275 | 1338 |
| 100×20×4 | 2284 | 2187 | 2384 |
| 1000×20×1 | 41573 | 41720 | 43661 |
| 1000×20×4 | 68502 | 40417 | 45285 |

1000×5 从一次开始即有收益，16 次下目标表 5000 个不同 DataNode、80000 条 READ，含其他表候选共 5004 / 80004。20 列单次的 D 物化反而从 1523 升至 2030 ms。随机真实更新 0/1/10/100/500/1000 行时，逐样本核实 E 迁移 5000/4995/4950/4500/2500/0 cells。同值 UPDATE 一行同样仅迁移 4995。全变更 B/D/E 为 6198/4776/4872 ms。

100 行 PWS 0/1/10 条的 D 分别为 517/548/1370 ms。独立单轮四路模型 B/D/E 为 611/568/580 ms，双 SVN 父图为 593/545/561 ms（仅初始图配置上下界，候选沿用默认计划生成，未模拟外部计划服务延迟）。四路模型、十条写入、两轮修复为 2504/2360/2406 ms，逐样本检查仅发布 id 1–10 且 n=3。冲突组保留外部 (1,999)，不计算加速。

### 慢路径与验收边界

[执行计划及环境](BranchLab_12C3B_Profile.json) 保留独立诊断。最终 1000 行 E 新库三次样本中，选取的最慢父图匹配、节点、READ 语句分别约 29/29/34 ms。额外 50 ms 阈值诊断发现两处阻塞，诊断耗时不混入正式分布。

1. fresh 1000×20×4 的 D 在 conflict_validation.c 的 effective 与 READ 身份关联出现 Nested Loop，过滤 400140012 对，用时 29.29 s，另有 frame 证明约 3.63 s。该负载正式 D 的 RR 中位数 16.54 s，P95 30.41 s。尾延迟目标未通过。
2. fresh 10000 行 D 的 semantic_nodes.c 路径展开约 9.36 s，计划记录 154223 个临时写块。该次新库诊断只能说明大表存在额外计划成本，无法直接解释 growing 某个样本的耗时。

建议 1000 行订单与高重复读显式选 batch，默认保持兼容的 row，transfer 仅实验。后续需控制大图身份扫描量、稳定 effective 关联计划并减少路径展开临时写入。未启动 12C-3C。

批次内存采样最大 55233728 bytes，覆盖输入字节超限拒绝，未独立触发 64 MiB 上下文拒绝。该代理不覆盖进程 RSS、SPI 结果和执行器全部内存。metadata_spi 只计显式分类的 READ 物化调用，不含辅助验证、WRITE、FK 内部及整个事务其他调用。未完整测得全链路 SPI、WAL、每个内部子阶段与全部 revision 触发器成本。保留原协议的回归覆盖，未对每个旧并发及故障用例逐一穷举三种模式。无远程 CI 结论。

JSON 的 *_columns 给出紧凑数组列序，时间保留至小数点后四位，原始精度、完整步骤、调用、更新 ID 和 witness 见各组 raw_path 与 SHA-256。主实验使用冻结原生版本，重复读取等补充组使用 b1c6dcc，独立双 SVN、fanout 使用 f16c0d0。

## 正确性与边界

100 个固定种子 4100–4199 在同一真实业务关系上分别建立三个父图，再执行真实外部 DML，随机交替 row/batch/transfer。比较完整 G0 节点/逻辑端点边、结果和数组顺序、当前 PWS provenance、ERS、独立 mask 和 shared universe 位置及 G1/G2 统计；外部 version token 必须逐个等于独立真实 tuple 查询，不能删除版本字段掩盖错误。仅归一化自然不同的执行/数据 ID、UUID、快照/xid 与计时。部分随机案例有真实 C1 剪枝、双 mandatory SVN、重复 inputs、fanout 和实际 SQL binding；至少部分案例真实提交，parent 保持原样。

专项包括三策略订单的完整计划重建及真实发布、同值 UPDATE/scale/PK 变更/删除新增、空表与跨批次、可见私有前缀、node/READ/RAW/WRITE/finish 故障、第二批失败、输入字节容量拒绝、metadata ACL、track_counts off、本地 UPDATE/INSERT/DELETE/TRUNCATE/DDL、savepoint rollback/release、RR 期间外部 writer、1.17 图与回执升级/回滚兼容。普通调用方不能修改 RRF；管理员故意注入缺列、多列、错误 PK、重复行时，正式构建由批次/帧完整性检查拒绝，compare 构建可以由更早的旧路径差分拒绝。曾因测试只接受晚期错误文字导致假失败，已修正断言，未放宽实现。

RRF 的统计 guard 不是任意 SQL 的安全沙箱。回滚并释放 savepoint 后，已完全撤销的写入不再影响可见值，测试验证继续使用原帧；release 后仍存在的写入拒绝。受控调用方仍不得在 repair physical transaction 中执行业务 DML/DDL 或改变序列化语义的设置。strict refresh 和最终锁后新快照协议保持原样。

ASAN 为单独实例与单独库文件，验证 instrumented extension 实际导入 `__asan_report_*` 并链接 libasan；未将 PostgreSQL 整体重编译，也关闭了 LeakSanitizer。因此结果不等于完整内存安全或无泄漏证明。正常构建仍有基线 final_commit.c 的一处 C90 mixed-declaration warning；没有新增编译错误。

## 复现与存储

所有实验命令在 WSL 执行。Ubuntu/ext4、数据库、临时构建和固定版本库位于 Z 盘；大原始日志和采样在 `/mnt/z/BranchLab-Experiments/results`。仓库仅保存可审阅报告和 JSON。磁盘从 C 迁移到 Z 后性能环境已变化，不能把旧 12C3A 报告的 C 盘时间当作本轮匹配基线。

```bash
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_mat_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_mat_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
build=/home/dayday/branchlab-experiments/tmp/build12c3b
rsync -a native/ "$build/"
make -C "$build" PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config clean
make -C "$build" PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config -j4 install
python3 -m pytest -q -rs
make -C "$build" PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config clean
make -C "$build" PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config \
  BRANCHLAB_FROZEN_RUNTIME=compare BRANCHLAB_CERTIFICATION=compare -j4 install
python3 -m pytest -q -rs
make -C "$build" PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config clean
make -C "$build" PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config -j4 install
# 使用单独的性能库，growing 复现实验需从空目录开始。
export BRANCHLAB_G0_DSN='dbname=branchlab_mat_perf_verified user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_mat_perf_verified user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m benchmarks.incremental_graph_materialization --rows 100 1000 \
  --samples 10 --output /mnt/z/BranchLab-Experiments/results/12c3b-main-reproduction.json
```

逐样本基准、补充矩阵、环境与目录统计见 `BranchLab_12C3B_Benchmark.json`；计划总索引见 `BranchLab_12C3B_Profile.json`，并保留 B0、首版 batch 和 fresh catalog 优化前文件。未启动 12C3C。
