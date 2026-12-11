# BranchLab 12C-3B：候选依赖图批量物化与未变化子图复用

## 0. 任务定位与执行约束

- 工程基线：`semantic-cc`，固定 commit `50bfb8c53c68f05a2a375249d71b847e60bf5302`（extension 1.17）；目标版本 1.18。环境沿用 WSL Ubuntu 24.04、PostgreSQL 16.6、PGXS、原生 C/SPI，Python 仅负责调度、模型回调、实验。
- 本文面向 Coding Agent，先阅读现有实现及 12C-3A 报告，然后按 B0→B1→B2→B3→B4 顺序执行。每阶段单独提交，保留可运行的对照路径。不要同时开展 12C-3C。
- 目标：把 C3 的局部修复从 SQL/LLM 结果复用推进到依赖结构构建过程的复用，减少逐行 metadata SPI、重复 JSONB 构造及不必要的历史内容重建；使实际修复成本下降，而不仅是业务扫描计数下降。
- 设计边界：现有 `nodes`、`edges`、`shared_sets`、`set_positions`、`edge_effective_sets` 都有 graph 内所有权约束。首版保留每代独立、完整可查询的 G0；使用批量物化及经过当前观察验证的父代不可变内容迁移，不允许将旧 graph 的节点 ID 直接接入候选图。**这里的内容复用不是跨代物理行共享；复制旧 body 到新 graph 仍算一次 INSERT。** 若批量化已经达到总体目标，不强行引入全局内容寻址存储或 copy-on-write 关系层。真正的跨代物理共享若确有必要，须单独提案与验收，不能在本阶段偷偷改变既有 FK、级联删除及认证语义。
- 不修改 C1 剪枝、C2 SVN 覆盖、C3 条件传播/LLM 决策、reuse contracts、最终锁协议、原始/语义提交准入、回执与原子 DML。不引入新的 LLM 调用、不提前复用 C1/C2/reuse plan；仍然重新生成候选 G1/G2。保留 legacy、full replay、frame replay 及 1.17 旧历史兼容性。

## 1. 基线与本次可验证假设

12C-3A 的 1000 行真实订单（A.price→12000，最终 B/X）中，full replay 完整扫描 7 次，frame replay 3 次，四个 SQL step 均存在；frame 的实际决策为 1 EXACT、2 FRAME、1 STAGE。两组每笔实际调用修复模型 1 次、计划模型 3 次。1000 行修复 RR 至 finish 中位数 full 2258.38 ms / frame 2431.45 ms；修复至物理提交 full 3743.34 ms / frame 3970.94 ms；100 行分别 476.12/499.86 ms、980.13/1019.57 ms。当前 959 项回归通过（项目本机报告，尚未独立复现）。初始 12C-3A 曾通过改写证明/审计关联消除两处 1.9 s 级慢查询。

重要：`capture_row()` 每行插 DataNode、按行查节点并写 READ、再查询 producer 和写 RAW；1.16 已把同一行 READ 边批量化，但仍在 `execute_sql()` 按行循环。即使 `SQL_REUSE_EXACT` 也执行相同循环。RRF exact proof、frame store/load、overlay 和 finish 的双向审计同样有开销。候选图全量物化是待测瓶颈，不是已确认的唯一根因。旧实验只有 3 张表 4 个 SQL、最大表只读一次，不能代表多次读同一关系的工作流。

核心代码阅读清单（固定基线）：

- `native/branchlab_g0.c`: `capture_row`, `execute_sql`, `edge`, `dataset`, `bl_repair_execute_frame`, `resolve_bindings`, `bl_g0_match_expression`。
- `native/repair_read_frame.c`: `bl_repair_frame_store/load/exact/finish`, `frame_identity`, `check_local_writes`。
- `native/repair_workspace.c`: `bl_repair_start_mode`, `record_step`, `next_step`, `edge_changes`, `diagnostic`, `finish_repair`。
- `native/graph_generations.c`: `fingerprint`, `check_frozen`, `candidate`, `activate_candidate`, `bl_generation_check_committable`；`native/private_write_set.c`：overlay/normalize/add/validate_history。
- `native/core_graph.c`, `effective_sets.c`, `semantic_nodes.c`, `semantic_graph.c`, `frozen_graph_runtime.c`, `graph_runtime.c`, `semantic_commit.c`, `final_commit.c`：现有图内身份、掩码、认证与版本失效约束。
- SQL migration `native/branchlab_g0--1.0.sql`, `--1.0--1.1.sql`, `--1.15--1.16.sql`, `--1.16--1.17.sql`；`tests/test_repair_read_frame.py`, `tests/test_frozen_runtime_regression.py`, `benchmarks/repair_read_frame.py`。

## 2. B0：先测量，再选优化策略

在 1.17 固定版本以及 1.18 实验分支中，对同一真实 repair workload 添加细粒度计时与计数，不改变结果。分别报告每次 attempt / 每 SQL / 每关系：

1. observation、full U supplement、RRF acquire/store/load/decode/identity check；历史 READ proof、predicate/overlay、实际参数重绑定、SQL source scan。
2. `capture_row` 的 DataNode body 构造、node INSERT/conflict、查找 existing DataNode、READ INSERT/conflict、producer 查询、RAW INSERT；WRITE capture、PWS normalize/add/validate；按操作类别 SPI 次数（不以客户端 API 次数替代）。
3. 真实新增 node/edge 行数、冲突复用数、行/列数量、输入/输出 bytes、metadata 写入量代理（pg_column_size、统计差值，注明口径）、Revision trigger 次数/耗时、内存峰值代理；不能用 sequence 消耗量代替实际插入数。
4. RRF finish 审计、fingerprint、G0 seal、候选 G1/G2 及计划生成、activation、最终提交；begin→finish RR、物理 COMMIT 与整条 repair_to_commit，计入所有新增证明成本。

使用 `auto_explain.log_nested_statements=on`、ANALYZE/BUFFERS/TRIGGERS、JIT、实际估计偏差、rows removed、目录统计来定位慢样本。诊断模式与正式计时分离。控制同一数据库、交替策略顺序及历史目录规模，另设 fresh/growing 组；原始采样保留慢样本。若捕获到新的关联爆炸，先用真实计划定位，不能盲目增大 work_mem 或全局关闭 JIT 来冒充算法收益。

B0 交付：阶段表、原始 JSON、最慢计划、代码定位、选择 B1/B2 具体设计的理由。若物化并非主要成本，仍完成批量化的最小正确实现并报告收益边界，不扩大至无关模块。

## 3. B1：批量构建完整候选 DataNode、READ、RAW（必要交付）

### 3.1 数据输入和图内身份

`execute_sql` 现有流程保留：原模板与解析参数、当前关系/OID/权限/目录检查、真实扫描或 RRF、当前 scratch PWS overlay、按原算法排序和结果生成。只在已获得内部可信 `CapturedRow[]` 后调用新 `capture_read_batch()`（建议名），不暴露可从公共 API 传入 frame/body/producer 的参数。

每行包含当前表 OID、完整 PK JSONB、完整行 JSONB、真实 version_ref、实际 producer/intent_id（外部均为 NULL）、顺序 ordinal。每个 column 产生与 `capture_row` 相同的 DataNode body；原生 row-level version 粒度不变。DataNode 身份仍为 `(graph,table_id,row_id,column_id,version_ref)`；值及 producer/intent provenance 必须另行核对。PK 匹配采用 PostgreSQL JSONB 等值（numeric 1=1.00），精确值/表示采用 `BL_EXACT_JSON`（numeric scale 不自动等价）。不可用哈希值代替完整键比较。完整列、null、空表、非匹配行一律保留。PK 身份冲突或同 identity 不同精确 body 属异常，拒绝，不覆盖既有历史。

### 3.2 处理算法（可直接作为实现蓝图）

```text
capture_read_batch(graph, sql_id, rel, captured_rows):
    for batch in ordered_chunks(captured_rows):
        cells = expand(batch, every_column_in_original_order)
        validate uniqueness, full row schema and actual provenance
        INSERT all missing DataNode bodies into current graph
             ORDER BY row_ordinal, original column ordering
             ON CONFLICT DO NOTHING
        # Separate SPI statement: see newly inserted rows and existing nodes.
        resolve every requested identity -> current graph DataNode id
        verify exact body + graph ownership + one-to-one mapping per identity
        INSERT READ(current_data_id, current_sql_id) in deterministic order
             ON CONFLICT DO UPDATE SET data_set = existing.data_set
        derive actual producer SQL ids from current owned DataNode/PWS
        INSERT READ_OWN_WRITE(producer, current_sql_id) DISTINCT
             ON CONFLICT DO NOTHING
        ensure resolved cell count == expected cell count
    generate existing dataset / pre_read_keys / visible_intent_refs
```

建议固定参数化 SQL（`jsonb_to_recordset` + `jsonb_each`、typed parameters 或 native arrays），不要为每一列拼接 SQL literal；`SPI_execute_with_args` 或合适的 prepared SPI plan，保证内存上下文及错误后清理。每批可先设 256 行、再用 cells/bytes 上限（如 4096 cells 或 4 MiB input）共同约束，单行超限按已有容量策略拒绝/安全回退，禁止截断。实际尺寸根据 B0 测量选择并记录。避免 `INSERT ... RETURNING` 与同一 statement 的表扫描混用而漏掉新行；`ON CONFLICT DO NOTHING` 既可能新插也可能命中旧节点，所以必须解析全部请求并核对，不仅使用 RETURNING。查询由 batch identities / 当前图 ID 驱动，使用 existing `data_version_identity`、`incoming_edges`、`outgoing_edges` 或真实计划证明的索引；拒绝 graph-only 连接放大。不得禁用 FK/unique、revision triggers、权限或版本校验。

READ 边 conflict 行为严格沿用 1.16 修复（保留已有 data_set，不改成覆盖/清空）。RAW 只能连接实际当前 producer，不得由表名或未来 intent 推断。`capture_row(...,true)` 的 WRITE 边仍逐条按原语句边界执行，保留 12C-2F 的故障注入语义；PWS 每条 INSERT 仍创建新 UUID、normalize 当前值、检查当前 key collision；不批量重排写入，不共享旧 PWS 或 WRITE 边。

优先在 staged repair SQL（full 和 frame）引入，初始普通 staged/legacy 仍走原路径，除非额外单独证明兼容并报告；旧入口/默认策略保持。`sql_replay=full|frame` 是读数据策略，`graph_materialization=row|batch|transfer` 是独立图构建策略（可调整名称，必须独立对照）。建议先 opt-in，所有策略经过同一 admission；旧 graph 仍可读、修复、commit。`row` 原路径保留为 oracle。`transfer` 包含 batch 基础。未知参数/组合显式拒绝；不支持的安全回退注明实际策略，不能对 malformed metadata/权限错误静默回退。

### 3.3 排序、ID 和语义兼容

现有 execution ID 拓扑排序、ordered context 和 shared universe 位置具有语义；保证 SQL/LLM 步骤拓扑顺序、同一 SQL 的完整结果 PK 排序、列顺序及生成的依赖列表（按候选 ID 排序）与原有规则一致。按旧 CapturedRow 顺序分配新 DataNode，维持原列排序规则（数据库 locale，不任意替换为另一 collation）。批量 READ/RAW 可能改变两类边全局 ID 交错，比较时基于逻辑端点/类型重新映射，不要求绝对 sequence 值相同；必须保留各消费边独立标识、shared set 位置与 mask 绑定，并保证后续 C1/C2 使用当前 graph ID。不能因 bulk SQL 返回顺序不确定而改变 LLM 看到的 ordered JSON 数组。所有读集记录仍使用当前 ID，不引用父代 ID。空输入时也生成完整逻辑范围、snapshot、pre_read_keys。

## 4. B2：经过验证的未变化父代内容迁移（必要机制，性能独立验收）

### 4.1 复用单位与边界

采用 **validated parent transfer**，不是把未变化 node 的历史版本直接带入新图。父代 G0 冻结历史不可变，候选图仍是独立完整逻辑图，首版对已有完整观察的外部数据才允许迁移 body。对当前数据变化行用 B1 普通构造。对 own 数据不迁移，永远依据当前 scratch PWS。SQL/LLM 执行节点仍使用 `repair_steps.original -> candidate` 新 ID、实际参数、当前 snapshot 和 execution_origin，旧输出复用仍由 09B/12C-3A 决定。不要从 `SQL_REUSE_EXACT` 或 G2 VALID 推导 DataNode identity 可复用。

设当前 observation cell c，历史父代实际 READ cell h：

```
Reusable(h,c) = parent is the admitted frozen source graph
             ∧ h is a DataNode on the corresponding source SQL READ edge
             ∧ same table OID, complete PK, column, schema/type
             ∧ external(h) ∧ external(c)
             ∧ same real row version_ref (valid format)
             ∧ exact JSONB representation of value and PK/body fields
             ∧ no anomaly / unsupported / ambiguous historical identity
```

严格区分：同值 UPDATE 导致 version_ref 变化时，**不能迁移旧完整 body 或声称版本复用**；当前行版本变化意味着该行所有列的完整 DataNode identity 变化，即便只更新了一个属性。Numeric scale-only 变化、PK 重命名、删除/新增、表 OID 或 schema 变化、NULL 与 missing、unsupported 值等均由真实观察和旧认证规则决定。存在同版本不同值异常时拒绝，不构建虚假证据。旧 frame 仅属于当前 repair attempt；父代图身份来自原有 root/source locks，不信任客户端映射。已有 `check_frozen` / `bl_repair_check_source` / committed graph / template / PWS / revision 保护继续生效。

### 4.2 批量迁移与局部映射

在 repair 内部把 source SQL 的实际 READ 边作为历史候选集合（`incoming_edges(graph,dst,id)` → `nodes.id` PK lookup）；同当前完整 cell 批量匹配，不按整个图与整个图 cross join。可采用 12B 的原生哈希索引、排序归并或定向 set-based SQL，需保留完整 key 比较与 exact value check。若需要复用当前 `bl_repair_frame_exact()` 的历史构建结果，可拆为受控 per-attempt/per-relation index；不要为每列/每步反复重建全图，不跨 xid 缓存当前行值。先实现最小 SQL 批量版，是否增加 memory structure 由 profiling 决定。

对匹配项，使用已经验证的父代 DataNode body 直接作为当前图 INSERT 输入，仍由数据库分配新 ID；候选 DataNode identity 与当前 observation 严格一致。对未匹配项按当前数据生成 body。当前图内已有相同 identity 的节点走 B1 去重，**每次仍验证精确 body**。READ 边通过对应 SQL 的新 node id 和当前 DataNode id 生成；若继承关系结构，必须验证该 edge 实际源自父 SQL READ、映射在当前 step 完整，当前 frame 中新增行也必须生成 READ；旧缺失行不能进入候选。RAW/WRITE/OUTPUT/CONTROL 保持现有构建。父代 mask/SVN/ERS/semantic_route_coverage 不复制，本阶段不触及 G1/G2 计划更新。

建议内部 `TransferMap` 仅保存本轮匹配证明：`source_graph, source_start_xid, source_sql_id, source_data_id, current_data_id, relation, version_ref, decision`，按需按批返回紧凑计数；用 `repair_steps.evidence`/新 internal attempt stats 保存必要 provenance 与摘要。若完整 mapping 太大，只在本轮使用内存或有级联 FK 的内部临时用途关系，finish 审计后释放；不可把巨型逐 cell 证据直接塞进模型 context。映射或 fingerprint 必须能在候选冻结前核对；若使用新持久化 witness，现有 `fingerprint` 必须覆盖它或将其绑定进已哈希的 repair_steps evidence，不能留下可改写旁路。原 graph 原样保存，删除 scratch/rollback 不影响 parent。新 graph 激活仍经原 G0_READY→G1_READY→G2_READY→ACTIVE，旧缓存按 graph/generation 重新认证。

### 4.3 复用收益的诚实口径

例：1000×5 = 5000 个历史外部 DataNode，若仅 1 行发生一次 UPDATE 且其他 999 行真实版本不变，可验证迁移的候选内容最多 4995 个（99.9%）；变更行的 5 个节点全部重新生成。**此方案仍然向新图写入 5000 个 DataNode（若当前图还没有这些节点），不会将持久化节点行数减少为 5。** 它减少的是重新构造不可变内容/重复查找的工作，结合 B1 降低 SPI 次数。单独记录 `parent_transfer_cells`、`fresh_body_cells`、`candidate_existing_cells`、`actual_node_inserts`、`actual_edge_inserts`，不可将 transfer count 当作 avoided INSERT count。相同父代节点被多次读取，要同时报告 distinct node 与 READ incidence，不重复计为独立存储收益。

如果 B2 transfer 不比 B1 快，保留为显式实验路径、默认选择 batch；不能以负优化证明 C3 的端到端收益。不得为了减少 INSERT 将 graph 内 FK 改成全局 ID 或直接从 source 查询时伪装为 candidate。只有在 B0/B4 显示 metadata storage/写入仍为主瓶颈，并明确共享内容不可变、引用计数/GC、权限、generation identity、revision/fingerprint、所有读者迁移及旧版升级方案后，才能提出真正物理共享（另立子任务，不是本阶段硬门槛）。

## 5. B3：完整候选证明与安全边界

- `bl_repair_frame_finish()` 原有双向 `EXCEPT ALL`、完整 external frame + 当前 prior intents 审计、真实版本及 provenance 检查保留；候选 READ/RAW/WRITE、`read_dependencies`、`logical_dependencies`、`visible_intent_refs`、`pre_read_keys`、result_ref/order 不得缺失。B1/B2 新写入必须经相同 PWS/模板/核心图/语义覆盖及 final raw/semantic cert。可以用 native 等价实现减少认证计算成本，但必须保留 reference 并逐项差分，不能跳过证明。full replay 无 RRF 时依据其真实 CapturedRow 批次构造和审计，不能将 partial frame 当作完整输入。
- 对 `SQL_REUSE_EXACT` 仍检查完整历史结果、实际参数、当前值与旧结果；frame candidate 保留 `source_scan_performed=false`、真实 snapshot/version、source validation id；不把 transfer 伪装为实际 source scan。G0 `statement` 仍是可重现模板。所有 LLM context/duplicate inputs/controls、eager closure、unknown 判定及回退语义保持。
- RRF 只在同一顶层 RR repair attempt 内有效。12C-3A 的 local writes guard 依赖 PG16 `track_counts`，继续遵循受控调用方不得在 repair physical transaction 内进行业务 DML/DDL/会改变序列化语义的会话设置这一契约。补测本地 UPDATE/INSERT/DELETE、TRUNCATE、savepoint 回滚/释放、track_counts off、DDL/filenode/权限变化、同一快照外部 writer、修复结束后本地写入的边界；不能把统计 guard 视为针对任意用户 SQL 的完整安全沙箱。若发现已存在的正确性漏洞优先封堵或明确拒绝，不引入绕过。不得将外部旧 snapshot 说成 latest。
- 原有 5 min repair expiry、≤1000 execution steps、≤10000 visible rows/table、64 MiB frame/report 等上限继续严格执行；新增 batch/temp/transfer 的独立内存上限、CHECK_FOR_INTERRUPTS、无截断。OOM、statement timeout、deadlock、serialization failure、取消均回滚或原协议处理，不吞错误继续。PostgreSQL MemoryContext/ResourceOwner 或事务级关系管理生命周期；不得把当前业务 frame 放在跨事务 FrozenGraphRuntime。
- 保留 metadata ACL、SECURITY DEFINER search_path、root→active graph→candidate→scratch→attempt 锁序、1.16 revision 触发器的首次 marker/旧 RR 安全约束；不禁用 trigger 或以特殊 GUC 跳过。成功 finish 保留旧 fingerprint 和最终 receipt 权威路径；不改业务强锁与锁后新快照。故障注入必须验证新批量语句失败不留下可发布半候选，WRITE 原语句边界保留。已有 committed receipts 不重新发布或改变 digest。
- 若没有新增持久化 schema，可只增加 no-op `1.17--1.18.sql` migration（版本仍明确），或保持必要小型 DDL；旧 1.17 图/回执兼容。不要为了版本号修改历史 schema。若新增表，明确 FK/ACL、upgrade/rollback、级联删除及 fingerprint/revision 依赖覆盖。

## 6. 接口与源码组织建议

建议：`native/graph_materialization.c/.h`（或原 `branchlab_g0.c` 小型模块），职责为 typed batches、当前 identity resolution、body transfer、READ/RAW materialization、metrics；与 `repair_read_frame.c` 的证据采集分离；`repair_workspace.c` 管理策略、每 step evidence、finish summary；`graph_generations.c` 只传递受控模式参数和原 admission；Python `repair_until_observed_valid(..., sql_replay='full'|'frame', graph_materialization='row'|'batch'|'transfer')` 默认兼容 1.17。`repair_to_commit` 参数透传，strict refresh 保留 full/row 旧路径（若允许 batch 必须独立证明）。不能扩展公共 G0 read API 以接受任意 source_data_id/body/frame。参数在 attempt 创建时固定，并写入内部 report；后续 advance/record_output 不允许临时改变策略。新统计保持 additive，原有 step decisions 不变。

建议 `graph_materialization_stats` 字段：requested/actual_mode, fallback_reason, sql_steps, input_rows, input_cells, unique_cell_identities, source_transfer_cells/distinct, fresh_body_cells, current_graph_hits, actual_node_inserts, actual_read_edge_inserts, actual_raw_edge_inserts, write_edges（单列），batch_count, metadata_spi_by_kind, revision_trigger_counts（若真实可测），node_insert_ms, identity_resolve_ms, read_insert_ms, raw_insert_ms, transfer_proof_ms, frame_exact_ms, frame_finish_ms, total_materialize_ms, input_bytes, peak_memory_proxy。区分尝试值与提交后持久化值；使用 `RETURNING` 或明确计数获得实际新增 vs conflict，不能将 SPI_processed 的 ON CONFLICT UPDATE 计作新行。总耗时各阶段不重叠，原始样本保存 per-step。所有 counter 由 native 产生，不接受客户端声明。

## 7. B4：正确性验收矩阵（硬门槛）

原有 959 项正式与对照构建全部通过，无 skip；新增 ≥100 个固定种子随机真实 PostgreSQL 差分，覆盖旧 row、batch、transfer 路径；在相同 RR 快照或等价独立 fixture 下比较完整逻辑图，不比较全局序列号、UUID/物理 xid 等自然不同身份。须建立 event/step、table+PK+col+实际 version、intent producer 的规范化映射；精确 JSONB 表示与 array 顺序不能丢失；对不同独立 fixture 的真实 token 用对应实际观察校验，不能简单删除版本字段掩盖错误。不能只比较最终订单。至少一部分随机案例有实际剪枝、多消费者、多 SVN/guard、实际参数绑定、RAW。对照构建的额外执行不得混入性能测量。

| 编号 | 必须覆盖的行为 |
|---|---|
| B01 | 空表、1 行、跨 batch 边界、宽表、复合 PK、Unicode/NULL/数值精度；row vs batch 的完整 result/READ/逻辑范围/顺序一致。 |
| B02 | 同表连续 2/4/16 次读取，重复读取同一 identity 在当前图正确去重，READ 每消费者独立；重复 event id 幂等，保留原 conflict data_set。 |
| B03 | 父代全部不变、单行/多行更新、同值 UPDATE 新 token、numeric scale-only、PK 变化、删除新增；实际 version/精确值/transfer 与 fresh counts 正确；不能只依据 ERS 或 VALID 复用。 |
| B04 | 父代同一 PK 多版本（不同 SQL 历史）、同版本不同值故障、重复/缺失列、跨 graph 错节点、旧不合法 source READ、metadata tampering；拒绝或原保守路径，不静默覆盖。 |
| B05 | 多个 stage INSERT + read-own-write，候选重新生成 intent，实际 producer 与 RAW 正确；同表外部/own key collision、可见前缀变化、后续 intent 不得提前出现；WRITE 故障注入语句边界不变。 |
| B06 | 动态 filter/predicate binding、重复输入与 controls、ordering-only 及非 ordering control 变化；SQL result 与 LLM callback count/decision、模型上下文与原策略一致。 |
| B07 | C1/C2 G1/G2 重新构建、mask 独立性、SVN coverage/ERS 及 semantic commit 兼容；TRUE/FALSE/UNKNOWN、多 mandatory guards、残余直连、多轮 repair 后只发布 active PWS。 |
| B08 | RRF full/incremental/dense fallback、no repair/write blocked/limit 无多余帧；external writer 在 RR 期间更新、local DML guard、savepoint、timeout/expired/capacity/权限/schema/filenode；新路径没有跨 xid 观察复用。 |
| B09 | 批次中间 node/READ/RAW/WRITE/finish 失败，回滚、取消、discard、级联删除、重复调用；无部分发布，父代不变，已完成回执幂等。 |
| B10 | 1.17→1.18 升级与回滚、旧 graph/receipt 兼容、Revision 正常失效、旧 RR 首次 marker 及最终标记锁测试；不得通过关闭触发器提速。 |
| B11 | 同快照随机差分 ≥100，比较真实观察、归一化 G0/完整节点边、候选 PWS、修复传播、后续 G1/G2/提交结果；至少分别覆盖 transfer hit/miss，不允许全回退通过。 |
| B12 | 真实并发最终提交/写偏斜/phantom/DDL/约束失败、原 atomic receipt，内存超限/异常 cleanup；优先运行 ASAN/Valgrind，若环境不具备明确报告，不宣称内存安全已证明。 |

专项测试要分别检查实际新插入行数、current graph hit、parent body transfer、READ 边数量；不能只依靠 report 自报计数。保留已有差分 flags `BRANCHLAB_FROZEN_RUNTIME=compare`、`BRANCHLAB_CERTIFICATION=compare` 和 RRF compare；新增必要编译 flag 或 test-only 诊断 oracle，不新增可任意写入 metadata 的正式公共 API。生产构建不运行双份计算。

## 8. 性能实验：区分批量化与内容迁移收益

主要实验使用固定 1.17 baseline（复跑）及同版本 1.18：

| 组别 | observation | SQL replay | graph materialization | 目的 |
|---|---|---|---|---|
| A | incremental | full | row | 旧策略同版基准 |
| B | incremental | frame | row | 12C-3A 对照 |
| C | incremental | full | batch | 单独批量化收益 |
| D | incremental | frame | batch | RRF+批量化收益 |
| E | incremental | frame | transfer | 单独验证内容迁移相对 D 的边际收益 |

可增 full+transfer 若支持，另做 full observation 对照及 strict refresh/直接提交/无 repair 控制。不能把 observation/replay/LLM policy 同时改动的组别解释为某一个优化的独立收益。每组至少 1 次预热+10 次正式独立修复，代表性尾部建议 ≥30，记录 nearest-rank P95、median、min/max、配对差值和成功/拒绝/回退；小样本 P95 只是样本统计。使用同一环境、按 pair 或 Latin/交替顺序、匹配目录大小与统计，避免一次组全跑完才跑下一组；fresh 与 growing 分别报告。固定 jit/work_mem/shared_buffers/autovacuum/locale/PG build 等，原样保留原始样本；必要时分库但初始状态和增长计划匹配。Stub 延迟、模型/plan call 数与发布结果一致。整个 lifecycle 包含所有 proof、freeze、plan、activation、最终物理 commit；另列初始 G0 构建。不能以 no-repair/cache-hit/已提交 receipt replay 冒充真实修复性能。

负载至少包括：
- 100/1000 行订单（原 A.price→12000，B/X，单轮真实 commit），复现原报告；5000/10000 行在既有容量限制内补测，超限明确拒绝而非截断。原基准 3 表 4 SQL 是低重复读取负载。
- 同一业务表 1/4/16 次读取，独立控制列数 5/20、行数 100/1000、实际 full READ incidence 与 unique DataNode 数，至少一次真实 C3 修复与最终发布。16 次读取可在 1000×5 及现有上限内选择；不要突破 100k 历史 READ/64 MiB 约束。
- 父代真实版本变化比例 0%（由其他表触发 repair）、0.1%、1%、10%、50%、100%；同值 UPDATE 单独组；随机生成真实 DML，报告按行版本计的 changed cells，不能用更新列比例代替 DataNode identity delta。控制保留比例和模型输出；不同选择性只影响 ERS，不省略完整 frame / logical checks。
- PWS 0/1/10 条，同表 reads 与 actual prefix，write collision 阻断、两轮 repair；独立多 LLM fanout / 多 SVN，分别报告。

### 验收性能门槛（实验目标，不是保证）

1. 硬门槛：row/batch/transfer 正确性等价；批量步骤不再逐行发出 DataNode/READ/RAW SPI；metadata SPI 次数随批次增长（约 O(ceil(rows/batch_size))，按实际 cells/bytes 分批），WRITE 原语句边界除外；1000 行 ×5 的读步骤 metadata SPI 次数目标减少 ≥90%。不包括其他模板、权限/目录、PWS/报告查询，另计总 SPI。
2. 1000 行订单的候选 G0 DataNode+READ/RAW 物化组件中位数目标减少 ≥50%；完整 RR repair 中位数目标减少 ≥20%；repair-to-commit 中位数目标减少 ≥10%（相对于相同 snapshot/replay strategy 的 1.18 row 对照，另与固定 1.17 比较）。
3. frame+batch 或 frame+transfer 组合在 1000 行重复读取代表负载中，应有实际总收益；保留 12C-3A 的 7→3 业务 scan 与 0 重放 scan 指标。优先给出 1/4/16 次读取的收益拐点，不能要求所有负载都加速。100 行、全版本变化、单次读取等负载目标无明显退化（中位数 ≤10% 退化）。不符合时保留原默认并报告原因。
4. transfer 相对 batch 的收益必须计入父代匹配和 provenance 审计；低变化负载目标物化组件减少 ≥15%，若无法达到，`batch` 作为推荐路径，transfer 仅实验功能。不得把复制父代 body 宣称为实际存储行数减少；若追求物理存储增量，单独设计后续任务。
5. P95 及最慢样本不得重新引入多秒级关联爆炸；以匹配基线和实际计划判断，不能仅凭中位数通过。测量真实 memory、frame bytes、metadata rows/writes；若新增内存超限或容量测试未完成，列为未验收。无法达到目标应给出分阶段成本及剩余瓶颈，不删正确性检查或事后改统计口径。

## 9. 交付物及阶段结束条件

- 可编译扩展 1.18、必要 SQL migration、原生实现/头文件、Python 调度与 README；原 row 路径可用。命名参考 `native/graph_materialization.c`、`tests/test_incremental_graph_materialization.py`、`benchmarks/incremental_graph_materialization.py`。
- `docs/BranchLab_12C3B_Implementation_Report.md`：基线/实现 SHA、真实计划、批量算法、transfer 准入与生命周期、失败修复、测试命令及结果、未完成事项、默认策略选择依据。
- `docs/BranchLab_12C3B_Benchmark.json`：逐样本真实结果/模式/配置/目录统计/扫描/节点边/SPI/阶段计时，保留失败和慢样本；`docs/BranchLab_12C3B_Profile.json`：代表计划与慢路径证据；若分阶段优化，保留 before/after 文件。
- 运行 PGXS clean/install、正式与差分两种构建的完整 pytest（原 DSN 环境配置），真实 order + legacy grouped_cleaning 发布；独立升级/回滚测试。提交报告须准确注明实际运行的版本，不能将旧版本测试冒充最新。没有 CI 或 ASAN 证据时明确说明。
- 完成 B1 和 B2 的功能及差分验收后，根据 B4 确定推荐策略。若批量化达到整体目标但 transfer 无额外收益，可以进入 12C-3C，保留实验路径及局限；若仍存在多秒异常，先定位证据和明确阻塞原因，不启动无关的大规模重写。没有性能数据就不能宣称 C3 已得到端到端加速。

下一任务 12C-3C 仅处理 C1/C2/reuse 计划的经过认证的增量复用与重新生成边界；本阶段仍按现有机制生成完整计划。正式研究结论在任务 13 使用一致的 OCC/2PL 基线、相同正确性契约、真实/受控模型开销、消融实验验证。本文中的工程指标和算法候选为待实现方案，不是已经验证的结果。
