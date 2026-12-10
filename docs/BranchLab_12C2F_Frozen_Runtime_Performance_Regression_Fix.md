# BranchLab 12C-2F：冻结图复用性能回归修复

**交付对象：Coding Agent**
工程基线：`semantic-cc` @ `1fa6d1148220468e94d35c4da87f57c0ebebe978`（1.15）。历史对照：`297acf3309c0db56686c0c3cfdd654c9708b12df`（1.14）。建议目标扩展版本 1.16，PG16.6 / WSL Ubuntu / PGXS C extension。任务独立于 12C-3；不修改 PostgreSQL 内核，不将核心算法转移到 Python，不增加面向模型的 SQL 或证据注入接口。

## 1. 问题、目标与范围

12C-2 已完成单后端冻结图缓存（resident + pending）、事务性 revision marker、ERS 静态选择器、SVN AST 复用。其静态优化有效，但完整工作负载出现严重性能回归。应保留这些成果；本任务目标是复现、定位并修复慢路径，建立可复现的端到端性能基线，而非再次扩大缓存内容或全面重写图算法。

上一轮原始样本（1000 行订单、有效外部节点 7/5004，真实更新、真实发布；独立实验库）：

| 指标（ms 中位数） | 1.14 | 1.15 reference | 1.15 native |
|---|---:|---:|---:|
| 无 RR 直接提交 | 309.11 | 333.43 | 325.41 |
| 第一轮 RR | 137.09 | 4227.90 | 4330.05 |
| 暖 RR | 137.33 | 4198.89 | 4115.73 |
| 四轮后最终提交 | 247.99 | 329.83 | 203.47 |
| 四轮观察与提交（不含初始构建） | 798.71 | 14465.24 | 15742.85 |
| 暖物理比较计时 | 2.87 | 1356.40 | 1354.74 |
| 零 RR 场景 G0 setup | 1026.01 | 2541.76 | 2923.16 |
| 暖选择计划 + revision check | 42.53 | 58.06 | 1.99 |
| 暖提交 authority preflight | 66.74 | 104.87 | 1.54 |

1.15 两个构建均出现 80 秒以上的 freeze 样本。动态比较与总耗时的差额不可直接用各项中位数相减作单次归因。上述跨版本数字是不同目录状态的描述性比较，不证明触发器、缓存或某一个 SQL 是根因。原始来源 `docs/BranchLab_12C2_Benchmark.json` 与实现报告，固定于上述基线。

本任务只涉及：A）动态观察及其外层开销，B）revision 维护及初始构建开销，C）冻结 G1/G2 慢路径，D）受控复测与安全回归。维持 12C-1 的 full / incremental / fallback 范围、12B 原始认证、12A 锁前预检、任务 11 语义提交。12C-3 的按需 SQL 执行、局部图更新、修复补证缩减，任务13 的正式 OCC/2PL 对照、吞吐量与论文证明均不在本任务。模型规则联合充分性假设不变。

## 2. Phase F0：建立诊断与可重现基线（先做，保留修改前数据）

阅读 `native/conflict_validation.c`、`private_write_set.c`、`invalidation_propagation.c`、`repair_workspace.c`、`graph_generations.c`、`frozen_graph_runtime.c/.h`、`semantic_commit.c`、`semantic_nodes.c`、`core_graph.c`、`effective_sets.c`、`semantic_graph.c`、`branchlab_g0.c`、`branchlab_g0--1.14--1.15.sql`、`benchmarks/frozen_graph_runtime_reuse.py` 与原 12C-2 spec / report。对 1.14 与 1.15 固定 SHA 独立构建、记录 .so 路径及 build flags，禁止误把 1.15 binary + 1.14 catalog 当 1.14 baseline。清理 PGXS 产物再编译。保留当前生产 native、`BRANCHLAB_FROZEN_RUNTIME=reference`、`compare`、`BRANCHLAB_CERTIFICATION=compare` 及原观察对照构建。

### 2.1 先复现，不凭猜测调参

- 固定 1000 行原订单、四轮价格 9000、8999、8998、8997，全部守卫通过、generation=0、实际发布 (1001,A,X)（按实际 fixture 核对），四轮均 NO_REPAIR_NEEDED。另跑零轮直接提交。每轮新 RW RR，同 backend；final 新 RC，另连接真实 DML 在观察前提交。每个成功提交只执行一次，不能将重复回执算作暖提交。
- 对每个构建记录数据库 encoding/locale/collation、PG build、CPU/内存/WSL 环境、jit/work_mem/shared_buffers/autovacuum/plan_cache_mode、统计目标、table/index 大小和 n_live_tup/n_dead_tup/reltuples、ANALYZE 时间、保留图数及 nodes/edges/positions/revision 行数。区分新库、匹配增长目录、保留历史、清理历史、首次/暖后端、物理 cache 热度；不能声称新库等于冷磁盘缓存。
- 先做同版本 reference/native 交替顺序的可比实验，另用固定 1.14 和 1.15 在相同业务/元数据规模和统计策略的独立实验库进行对照。可由预构建模板库或确定性历史填充重建，不能跨数据库使用同一个 graph ID 的缓存；图/节点 ID 允许重映射但数据、规则及执行步骤同构。测试主键覆盖、规则结果、实际发布一致。若无法稳定复现 4s/80s 慢路径，保留所有样本及环境差异，结论为“未复现/根因未确定”，继续定位，禁止凭历史极端值宣布加速。

### 2.2 计时必须覆盖客户端到服务端全链路

使用 monotonic clock（C `instr_time`、Python `perf_counter`），低开销统计，仅输出计数/聚合，不在每个 DataNode 记录日志。现有 timing 字段含义保持不变；新增独立细分字段。为每一轮生成 sample_id / phase / backend PID / graph规模 / generation / validation_id 关联实际执行计划与慢样本。若 benchmark 将 writer UPDATE 纳入 lifecycle，单列该时间。

| 阶段 | 必须细分 |
|---|---|
| Managed admission | root/graph lock、load_transaction、模板/PWS/relations 检查、revision read/lock、pending candidate 检查 |
| Static | hit/miss/fallback、authority audit、AST compile、selector build、cache bytes、各类 SPI 次数 |
| Frame | ACCESS SHARE/目录/权限、key inventory、typed fetch、coverage、独立 logical match、frame assembly |
| Physical compare | `bl_pws_write_observations`、`physical_observations`、`load_observations`（及必要 JSON parse/encode）分别计时 |
| Dynamic | filter/version group、reverse lookup、SVN eval、gate、logical_checks/diff、report assembly |
| Propagation/round | invalidation graph load、walk、report merge、last_round_xid UPDATE、round decision、补证（实际 repair 时单独记录） |
| Final | committable、exact lineage、static preflight、12B runtime load、lock wait、lock后 scan/raw/semantic、publish、receipt INSERT、返回序列化、物理 COMMIT |
| Setup/freeze | schema/table/fixture setup、register、各 SQL/LLM stub record、DataNode/READ/edge DML、seal、set init、prune compile/apply、core build、SVN context/compile/install、G2 build、revision creation、reuse plan、adopt |
| Client | BEGIN/SET、writer update、call round-trip（含 JSON 传输与 decode）、COMMIT/ROLLBACK、client wrapper、全生命周期（含/不含 G0/freeze/adopt） |

报告原 1.15 `native_stages_ms` 计时边界，它不包括整个 managed call；原 `physical_compare_ms` 是写观察+物理观察+装载的复合阶段，禁止将其整个归给 `physical_observations`。每样本核对非重叠 stage、外层 timing 和 residual，记录无法拆分的通信/规划/调度部分；不虚构精确分解，不用中位数相加代替 sample-wise 加总。回执写入后可用客户端或测试探针补充测量实际 COMMIT 时间，不改变原 receipt digest。

### 2.3 捕获慢路径的实际 SQL 计划

独立诊断运行使用管理员配置的 `auto_explain`（生产常规性能计时关闭）：`log_min_duration`、`log_nested_statements=on`、`log_analyze=on`、`log_buffers=on`、`log_triggers=on`，必要时 `log_timing=on`，记录 JSON 格式、参数形状/数量、estimated/actual rows、loops、join/scan、planning/execution time、shared/temp buffers、JIT 及 trigger 次数/耗时。逐段安全 SELECT 可用 EXPLAIN (ANALYZE, BUFFERS, VERBOSE, FORMAT JSON)；DML 诊断只在可丢弃测试库/事务执行，禁止重复业务发布。注意 EXPLAIN ANALYZE 实际执行语句和触发器，rollback 也不一定回收序列等非事务资源。长查询可由独立连接捕获 pg_stat_activity wait_event、pg_locks、autovacuum/ANALYZE、日志时间，以区别锁等待、CPU、I/O、JIT、规划和客户端开销。不要将诊断运行的额外开销混入正式结果。

控制变量：jit on/off；plan_cache_mode auto/custom/generic（仅对确实复用 prepared plan 的路径分析，不假定所有 SPI query 受它影响）；匹配 ANALYZE/目录规模与新 backend；不依赖全局强制 join、禁用 seqscan、全局关闭 JIT、任意 VACUUM FULL/清空生产历史作为唯一修复。诊断参数需恢复；若最终确需 scoped GUC 调整，说明适用范围、原值恢复/ERROR handling、安全边界，并以相同设置提供基线与代码修复对照。

必须产出至少一个慢、一个快的真实计划及差异，或诚实记录未能捕获；对 freeze 若出现 80s 级异常须定位到实际子阶段/查询，必要时以诊断阈值捕获所有 >100ms 的内部查询。记录触发器独立成本。先提交 profile/诊断或保留完整未修改数据，之后每一项修改都单独验证，避免同时重写多个模块而无法归因。

## 3. Phase F1：动态物理比较与观察外层慢路径

### 3.1 已知源码入口与候选原因

`bl_validate_conflicts_mode()` 在 `frame_ms` 后执行：

```c
write_observations = staged ? bl_pws_write_observations(q) : "[]";
all = physical_observations(q, staged, sparse);
observations = load_observations(parse(all), &count);
```

`physical_observations()` 的 `h` CTE 当前从 nodes + core_graphs + relations/signature 关联，读取每个 node 的 READ 边聚合；增量分支 `n.id=ANY(c.physical_data_nodes)` 可能仍扫描大量历史节点，也可能在不同统计状态下出现不稳定的连接顺序、相关子查询重复扫描或 JIT。`f` 从本轮 frame JSONB 展开，`joined` 关联当前行和 PWS，`typed/observed` 计算值、版本、缺失与异常，最终聚合证据。不能先验假设这些就是根因。两个 1.15 build 暖路径都约 1.35s，优先定位共用部分；同时测量 `bl_repair_check_source`、propagation、报告组装等未包含在原 native stages 中的外层时间。

### 3.2 最小修改顺序（根据实际 profile 选择）

1. 若主要是 ERS 稀疏 ID 选择计划，增量 h 可从冻结 core_graph 的 `unnest(physical_data_nodes)` 驱动，按全局 nodes PK 定位，再核对 graph / kind / READ / relation / column，保持每个历史 node 身份；仅对命中的 ID 聚合相关 READ 边。避免从所有历史节点扫描后才过滤。全量分支保持原语义，不因稀疏优化丢失非核心诊断。原 `incremental_counts()` 冷审计、当前 ownership 和 coverage 等不得删除。实际 SQL 改写需 EXPLAIN 验证，不能仅凭理论复杂度推断索引命中。
2. 若重复 READ/relations 签名/PWS 关联是瓶颈，可一次物化必要集合，改为明确 typed join 或利用既有索引；需要新索引时记录定义、选择依据、存储/写入/构建成本及升级 DDL。优先小修改，不增加重复大索引。不要把缺失的 PWS/READ/typed metadata 静默过滤掉；保留异常、缺失和原限制。
3. 若 JSONB 比较或结果组装才是瓶颈，可重用 12B 的安全 C 辅助函数进行调用级索引/批量装载；不得新增跨事务当前数据缓存，不将本任务变成全量原生路由重写。保留原 SQL 对照实现和同快照完整证据差分；如无需原生重写则不做。
4. 如果 slow path 来自 PWS history、template audit、propagation、report assembly、重复 catalog 查询，按实际计划分别去除可证明冗余的重复关系操作；不能用已缓存的 FULL_AUTHORITY 替代仍按次检查的 PWS、谱系、活跃身份、模板、候选 digest、当前目录与 ACL。不要将计时移到另一个未测字段“解决”问题。若两次检查同一调用内重复，必须说明相同快照/锁/数据身份及复用边界。

### 3.3 语义与输出不变量

- 比较集合严格为原 full READ 或 incremental ERS（含 own 义务）；每个 DataNode 按历史 version 独立保留，不能按 row key 折叠不同历史版本。全量实际值比较语义沿用 1.14/1.15 的 JSONB 比较；最终 raw cert 与 REUSE_EXACT canonical JSONB text 规则不变，不擅自把精确语义统一成 numeric 等价。键身份、NULL/unsupported/non-finite、missing、anomaly、版本变化、read_sql_ids、intent_id、producer、排序与原报告一致。
- 增量 full diagnostic 字段仍为 JSON null，不能把未观察数据当 unchanged；逻辑 range/membership、全部必要绑定、PWS key collision 和自己的历史 prefix 检查独立保留。每轮使用同一 RR snapshot；不读取旧 frame；final 仍 fresh lock frame + 12B/11 认证。实际 repair 仍补 `bl_observe_replay_unverifiable`，不偷做 12C-3。
- 每次生产暖 hit 静态完整审核、选择器构建、AST 重编译为 0；实际触发 SVN 的求值次数和证据与参考一致。优化比较 SQL 时不可改变同一图/当前帧的有效冲突、路径、传播及修复决策。

## 4. Phase F2：revision 维护与 G0 写入开销

### 4.1 实测拆分

1.15 migration 的 `revise_frozen_graphs()` 对 12 张内部目录表使用 AFTER STATEMENT INSERT/UPDATE/DELETE transition tables，TRUNCATE 清除 marker。即使无 marker 的未冻结图写入，也执行触发器调用和动态 SQL（distinct graph keys、marker join/lock/update）。这可能解释部分 G0 overhead，尚未证实。必须记录：每 API 触发语句数、每 trigger calls/time、实际受影响 graph key 数、marker 存在/不存在次数、实际 UUID 更新数、锁等待、transition rows（如可低开销测）、SPI DML 时间、WAL/缓冲变化。区分真正的 G0 建图/节点写入与 fixture SQL、快照、模型 stub 等 setup 耗时。测试全新空 marker catalog 及保留多个冻结图的情况，不得以全库 marker 空作为通常负载。

建议在隔离诊断库做 1.15 同构 trigger on/off 的纯 G0 build microbenchmark，关闭触发器只用于未冻结构图的成本归因，不允许在该模式下进行可信缓存认证、最终发布或作为正常参考。必须标注不安全诊断模式并丢弃数据库；不要提交生产禁用入口，不允许调用者通过 session flag/GUC 绕过 revision。正式性能对照始终启用完整失效机制。

### 4.2 优化优先顺序

- 优先保留原触发器完整语义，仅减少函数调用内的动态 SQL 解析、全表关联或无谓重复 work；例如分 INSERT/UPDATE/DELETE 与 `graphs.id`/其他 `graph` 的固定安全 SQL 路径、从 transition rows 的 distinct keys 驱动 marker PK lookup，实测 planner 与 trigger 执行耗时。是否实际改善由 profile 决定，不预先要求某一种写法。仍按 graph key 固定顺序获取 marker 锁并更新一次 UUID（每受影响 graph、每语句；不能为了省成本放宽 revocation）。UPDATE 必须包括 OLD+NEW graph；即使同值 update 也可保守使缓存失效，不能只比较部分字段或 JSONB numeric 相等而跳过。
- 未冻结图优化必须基于可靠身份与受控并发边界。禁止仅凭 backend 内存标志、图 ID 前缀、`sealed=false`、旧 RR 看不到 marker 或单独 EXISTS 结果就无条件跳过后续更新。若提出 early return，要给出 marker 创建/元数据修改并发、不同 snapshot、rollback/recreate、admin 正常 DML/cascade 情况下不漏 revocation 的论证和屏障测试。不能证明则保持原原子 key join/update，接受测得的成本或优化 SQL。特别是旧 RR 看不到后来建立的 marker 时，不得使已提交的新 G2 带着未被修订标记捕获的元数据变化；必要时禁止不兼容的并发修改或使用明确串行化/拒绝机制，记录适用边界。不能以扩大“不支持管理员操作”范围规避普通触发器启用的 SQL 故障注入测试。
- 若实际瓶颈来自建图逐节点 DML，允许有证据的小规模批量 INSERT/去重优化，但保持 event ID/graph ownership、actual READ / WRITE / RAW、历史内容、确定顺序及原权限、错误、savepoint 原子性。禁止引入可篡改 history 的快速写入 API；大规模构建重写留后续。若新 DDL 或触发器函数替换，使用 1.15->1.16 upgrade，保留原 marker/回执、必要时安全逐出旧缓存或更换 ABI/revision（不伪造已认证状态）。

### 4.3 不可削弱的 revision 协议

保持 1.15 12 表完整失效范围：graphs, relations, nodes, edges, shared_sets, set_positions, edge_effective_sets, core_graphs, semantic_plans, semantic_nodes, semantic_graphs, semantic_route_coverage。所有列变化，INSERT/UPDATE/DELETE、OLD/NEW graph、cascade、TRUNCATE（删 marker 或等效保守拒绝）必须覆盖；保护 marker 表/函数 ACL，fresh UUID，SECURITY DEFINER 固定 search_path 与对象名，不能由普通 caller 传入 authority。PWS、谱系、generation、receipt 继续原逐次验证。保留 marker 本身写入新 UUID，删除/recreate identity 不会 ABA；升级已有图无直接认证权。

保留 `FrozenGraphRuntime` resident/pending 生命周期、当前 backend/db/user/graph creation/G2/managed generation/UUID 身份、64 MiB entry 限制、冷完整审计和每次 live catalog/ACL、savepoint fallback、transaction callback promotion/discard、release/cancel/activate/publish invalidation。不能缓存当前数据、权限、快照、求值或最终 witness。最终 RC 必须在 root/graph lock 后核对当前可见 revision 并取得 FOR SHARE marker 锁直到 COMMIT，阻止相关元数据改动完成提交；锁前旧 snapshot 与锁后 identity mismatch fail closed/retry，随后才获取业务表强锁并读取新 frame。不能把 FOR SHARE 替换为 FOR KEY SHARE，也不能释放 marker 后使用旧 witness。RR 观察只用其一致快照，没有 commit 权限。管理员禁用触发器/直接伪造系统目录不受支持，正常触发器开启的 DML 必须安全失效。若发现基线缺陷，独立最小修复并新增回归；不要将正确性缺陷藏在性能优化里。

## 5. Phase F3：冻结阶段极端慢路径

在 `examples.semantic_commit.build` 及调用的原生 API 划分 freeze 开销（而不是整个 build 的单一计时），重点看 init_effective_sets、apply_pruning_plan、build_core_graph、get_semantic_context、install_semantic_nodes、build_semantic_graph、install_reuse_plan；若包含 seal、snapshot/debug serialization、model stub 或 Python context assemble 单独列出。每项捕获慢/快 SQL、actual loops/JIT/统计和触发器耗时；注意大量重复 JSONB aggregation、相关子查询、稀疏 positions / global node PK、per-binding resolve 和 metadata catalog growth。

根据实际瓶颈采用可验证的局部改写，优先以现有索引或一次装载替代重复全表扫描；保留 12A 优化及全部静态检查。不能省略 compile 历史 TRUE、mask/positions 校验、core ERS 与 G2 coverage 验证，不能把构建耗时推迟到第一次观察而不计入总体。若慢样本与 JIT、autovacuum、目录统计或环境有关，要通过控制实验隔离，不能仅删除慢样本。原始 80 秒样本如无法复现，列出已尝试的目录规模与执行条件，记录 remaining risk。不要以“未复现”冒充根因解决。

## 6. 正确性验收（硬门槛）

原 851 项（正式构建原报告 850 + 单独一项，compare 851）在最终提交版本的 native 与 compare 均完整重跑；报告失败、跳过、环境修复。保留原 reference 路径，新增对照构建应在同一真实 RR/锁后 frame 比较证据，仅剔除明确的时间、metrics、UUID 等非语义字段；不得忽略 NULL、reason、version、路径、排序、membership、PWS、最终 status 等实质字段。业务 DML 仅发布一次；差异 fail closed。建议以下组测试（尽量复用既有 fixtures；实际执行，不仅测试函数存在）：

| ID | 场景与断言 |
|---|---|
| F01 | sparse/full same RR，1000 行仅 7 retained，实际 C1/C2 TRUE/FALSE/UNKNOWN、残余 direct、逻辑-only phantom、pruned-only change，scope 与所有有效证据等价 |
| F02 | 复用 12C1 108 + 12C2 100 seeds，额外覆盖多 SQL、重复历史 row/version、复合 PK bigint/numeric 1 vs 1.00/Unicode/NULL、缺失及 unsupported 值；新增 SQL/native 修改路径做同帧差分 |
| F03 | own prefix、PWS collision、write-only relation、257 keys、dense/legacy/nondefault PK fallback、10000 行/64MiB 限制；保留补证及完整刷新路径，最终不得接收 sparse frame |
| F04 | 冷 MISS、commit 后 HIT、rollback pending discard、savepoint/cancel/error timeout、cache capacity，重复暖求值不泄漏当前值；连续至少 100 轮或合理 stress，记录 allocator 与 RSS 区别 |
| F05 | 12 个 revision 依赖表逐表验证 INSERT/UPDATE/DELETE（对受 FK 限制表用合法新记录或隔离故障注入，不能造假触发）、同值 update、OLD/NEW graph 移动、批量、多图/级联/TRUNCATE、marker 删除及 graph 重建；有效冻结图在普通 SQL 修改后不能命中旧缓存，坏结构不能放行。rollback 不产生提交的 revocation |
| F06 | 普通用户无 metadata/marker 写、无跨图取证、旧 exact reuse 谱系拒绝；warm 后 ACL 撤销、DDL/replaced relation/PK shape/schema 检查仍生效 |
| F07 | 双连接屏障：旧 RR 已固定后另连接提交 revision 与业务变化；允许一致旧观察或安全拒绝，禁止新旧混合；新 RR 需 miss/rebuild 观察真实变化 |
| F08 | 双连接屏障：RC identity 初读与 marker FOR SHARE 之间正常元数据 DML 提交；必须发现 mismatch/retry 或证明统一认证快照；marker 持锁后 revocation 等待/失败，最终业务锁后取值正确。用测试专用可同步机制或原 PG 锁，禁止生产 bypass |
| F09 | 若修改 marker fast path：在未冻结/新 marker 创建、旧 RR/并发冻结、跨图移动与 cascade 情况下证明不丢 revision；若无法安全复现可禁用该优化而不是跳过验证。普通启用触发器 DML 不得留下 stale authority |
| F10 | 两代/三代修复、新 generation miss、失败激活/rollback/取消、同 graph 名重建、终态重复 receipt；仅 active PWS 发布。真实两 Agent 并发提交、multi-write 失败原子回滚仍通过 |
| F11 | 1.15->1.16 正式升级及 rollback；现有冻结/待修复图可重新认证或走明确 fallback；既有 receipt digest 不变；普通用户不能使用旧 ABI 缓存绕过修订，记录 binary/catalog compatibility |
| F12 | 慢路径专项复现和性能安全检查：新/增长目录、触发器启用、统计/JIT 对照；计数实际匹配、无假 HIT、无额外 LLM/plan calls、旧 grouped_cleaning 真实发布。内存专项有条件运行 ASAN/Valgrind，未运行明确说明 |

F05 的各类操作如果因 FK/约束在 SQL 层被拒绝，记录具体拒绝及为何不可发生，另在可执行的合法路径测试对应 trigger；不得为完成矩阵关闭约束/trigger。F07/F08/F09 若新加同步探针，只允许受控测试构建；测试后生产编译中不存在可触发 bypass。使用锁超时、屏障或 polling 确认阻塞关系，不以 sleep 猜测并发顺序。所有错误路径明确 rollback，校验无业务残留、缓存无误提升。任何已知影响 stale cache、遗漏有效冲突、发布不原子问题均为阻塞项，与性能达标无关。

## 7. 性能实验与归因（不允许只报告 warm hit）

扩展 `benchmarks/frozen_graph_runtime_reuse.py` 或新增 `benchmarks/frozen_runtime_regression.py`，复用真实订单 fixture。版本/构建：A=固定 1.14；B=固定 1.15 reference；C=固定 1.15 native；D=1.16 reference（启用同等 revision 和共用动态优化但无静态复用）；E=1.16 native；compare 构建只 correctness，不参与性能。A/C/E 为跨版本对照，D/E 同修复版隔离静态缓存效果；如实际可做到，再保留 F1-only、F2-only、F3-only 同样安全的中间提交，或逐组件 profile 作消融。不能把关闭 revision 的构建当公平生产对照。

核心矩阵：100/1000 行，0/1/2/4/8 RR rounds（0/4 为硬门槛，至少补 1 或 2、8 中一项）；1000 行 sparse order 原负载；1000 行全保留回退；至少 1000 行 20 列/10 键或多消费者/多 SVN 一组；有余力 5000/10000 行及更多 SQL/扇出，受既有容量约束。不在本任务提高容量上限。每组至少 1 warmup + 10 formal independent logical tx，关键 1000 行 0/4 建议至少 20（P95 用 nearest-rank 并报告 n）；每图首轮 cold、其余 warm，warm 轮不能伪装独立事务样本（按图与按轮均报告，保留 graph-level correlation）。每组真实 COMMIT，独立订单/表/图，不重复读 receipt。保证对比模型/plan calls、语义规则、结果、行/列/有效依赖规模、snapshot 边界一致。对延迟超时/失败记录原样本、timeout 和失败率，不只统计成功后声称普遍加速。

实验至少两个目录场景：

1. Fresh/matched catalog：各构建同环境、每组或每对独立相同初始模板/确定性 setup，业务与历史图数/元数据行数一致，明确相同 ANALYZE 策略；交替构建顺序或随机固定种子顺序，记录序号。确保不因 reference 先填充大量历史而 native 使用空库，反之亦然。
2. Retained/growing catalog：固定历史保留数量或同样的增长序列（例如每组 1/10/20 个已完成图，按实际可行规模），同等索引/统计维护策略，捕获慢尾。不人为在 native 每轮 ANALYZE、却在 baseline 不做。不把模板创建、清理、profile 或数据库初始化混入调用时间；setup/freeze/adopt 另列且纳入完整生命周期。报告 cold/warm OS cache 条件只能按实际测量描述。

同一构建的 JIT on/off 与 plan 诊断独立于主实验，记录真实设置与实际使用的 plan；最终默认设置复测。记录中间构建/trigger 计时与 cache 统计、SPI count（按静态/物理/逻辑/传播/回执/trigger 分组）、buffers/rows/loops、actual payload size、memory、失败、fallback。每个样本保留上述阶段和 client wall / physical COMMIT，报告 median/p95/min/max；四轮生命周期按 sample-wise 计算；完整事务含 fixture/G0/freeze/adopt/业务观察/最终提交的时间另报（可按明确边界将 schema setup 单列），不得只展示组件提速。计算 1/2/4/8 轮冷成本回收点，只基于实际匹配样本；没有稳定交叉点就说明。

## 8. 工程性能门槛与决策

以下为待验证工程目标（非实测、非生产 SLO）；原 1.14 历史数字仅用作初始参考，以匹配基线结果判断。

| 指标 | 12C-2F 目标 |
|---|---|
| 全量测试、差分、权限/并发/回滚 | 全通过，0 未解释差异 |
| 生产暖 HIT 的完整 audit/selector build/AST compile | 0 / 0 / 0 |
| 1000 行 sparse 动态物理比较中位数 | <= 20 ms（包含原复合阶段） |
| 暖 RR wall 中位数 | <= 150 ms |
| 暖最终语义提交中位数 | <= 250 ms |
| 暖选择计划+revision / authority preflight | 仍相对同版 reference 减少 >=70%，不以强制 fake hit 达标 |
| G0 setup 相对匹配 1.14 中位数 | 退化 <=20%；另外报告纯建图、触发器开销 |
| 冷直接提交/小规模/dense fallback | 不出现可重复 >20% 退化；如出现需定位、修复或报告未达标 |
| 1000 行 freeze | 不再出现已定位的多秒/80s 级慢路径；报告 p95/max 与匹配基线，建议中位退化 <=20% |
| 4 RR + final lifecycle（同样业务写入） | 目标优于匹配 1.14；相对 D 报告静态缓存真实收益 |
| 完整 lifecycle 含初始执行/冻结 | 报告真实结果及冷开销回收点，不隐藏代价 |
| 尾延迟 | 1000 行暖 RR P95 目标 <=500ms、4 round+final P95 目标 <=2s；小样本描述性，不虚称生产 SLA |

若原慢路径未复现或部分目标受目录/环境影响，不能自动判定通过。首先确保有实际 plans、阶段计时、匹配的样本；若 correctness 已通过、主要中位数恢复且尾部风险已明确定位但未完全消除，报告部分验收并说明是否需下一小修复。若暖 RR 仍多秒、构建仍反复 80s、或者完整生命周期显著慢于基线，12C-2F 不能按整体性能通过。不要通过删除 checks、修改实际任务语义、减少数据、改变模型/计划次数、排除慢样本、调整统计口径来达到数字。通过门槛后才建议进入 12C-3；最终由审查决定，不自行开启下一任务。

## 9. 交付与复现

- 代码优先局部修改 `native/conflict_validation.c`、实际 profile 指向的 `private_write_set.c` / `repair_workspace.c` / `invalidation_propagation.c` / `graph_generations.c` / `core_graph.c` / `semantic_nodes.c` 等；trigger 优化需 `native/branchlab_g0--1.15--1.16.sql` 与 control/Makefile、必要 ABI 处理；保留原 `frozen_graph_runtime` 和 final protocol。不要为了版本号添加无用 DDL。测试/benchmark 诊断探针与生产分离。
- `tests/test_frozen_runtime_regression.py` 或拆分测试；原 851 tests 及新专项完整运行，`examples.grouped_cleaning` 真实发布；记录 native、reference（相关专项）、compare build 的实际命令、PG_CONFIG/DSN 使用方式（不提交密码）、升级和复现。
- `benchmarks/frozen_runtime_regression.py`（或扩展旧脚本），`docs/BranchLab_12C2F_Profile.json`（实际慢/快 plans、trigger、stats、诊断环境）、`docs/BranchLab_12C2F_Benchmark.json`（所有样本/原始计数和设置）、`docs/BranchLab_12C2F_Implementation_Report.md`（根因证据、逐修改收益、未定位项、完整性能与安全回归）、本 spec、README/native README。较大原始日志可压缩或独立文件，报告链接并保留可审计计划，不只提交截图/汇总。
- 分诊断、修复、报告提交于 semantic-cc，记录固定 baseline/implementation SHA 和构建 flags。未执行的测试/矩阵/内存诊断、失败和超时须如实列明。不得报告未实际运行的实验。保留 1.15 historical benchmark，不覆盖或删慢样本。

建议复现命令沿用项目 WSL PG16.6：`make -C native PG_CONFIG="$PG_CONFIG" clean`，`make -C native PG_CONFIG="$PG_CONFIG" install`；使用隔离的实验数据库与 `BRANCHLAB_G0_DSN`/`BRANCHLAB_G0_ADMIN_DSN`，`python3 -m pytest -q -rs`；compare 构建先 clean，再使用 `BRANCHLAB_FROZEN_RUNTIME=compare BRANCHLAB_CERTIFICATION=compare`；reference 使用 `BRANCHLAB_FROZEN_RUNTIME=reference`。以实际新增 benchmark 参数为准，报告完整命令、顺序、DB reset/fixture 生成策略。不要在业务生产库执行诊断 DDL 或 EXPLAIN ANALYZE DML。

参考 PostgreSQL 16 官方文档（诊断工具，不作为本项目性能实测证据）：
- https://www.postgresql.org/docs/16/auto-explain.html
- https://www.postgresql.org/docs/16/sql-explain.html
- https://www.postgresql.org/docs/16/runtime-config-query.html
- https://www.postgresql.org/docs/16/jit-configuration.html

**最终交付判定：保留 12C-2 静态认证和编译结构复用收益，恢复动态观察与建图性能，明确根因及证据，保持完整的版本撤销和提交正确性边界。12C-3 不属于本任务。**
