# BranchLab 12C-2：冻结图认证与语义规则复用

**交付对象：Coding Agent**

基线：`semantic-cc` @ `297acf3309c0db56686c0c3cfdd654c9708b12df`（1.14），PG16.6 / WSL / PGXS C extension；目标 1.15。不得修改 PostgreSQL 内核，不将算法移到 Python，不更改 C1/C2/C3 的语义及事务正确性假设。本任务单独提交实现、测试及实验报告，不提前实现 12C-3。

## 1. 目标与非目标

12A 的 `FinalAuthorityWitness` 已将静态认证移出业务表强锁区，但每次语义提交仍调用 `check_authority()`；12B 的 `GraphRuntime` 是单次调用内的原始读集认证表示；12C1 的 `incremental_counts()`、`fetch_effective()`、`collect_ranges()` 仍反复读取冻结图元数据并构建计划；`evaluate_node()` 每次读取 SVN definition 并编译 AST。12B 1000 行样本的结构复核中位数 109.69ms，锁后语义认证 51.54ms；12C1 20 列负载的静态计划审计仍昂贵。这些数据是历史参考，不是本阶段同构对照。

目标：在受控冻结图身份下跨物理事务复用静态审计、ERS 选择计划及已编译 AST，降低冷启动后的重复工作。保留每次实际数据观察、逻辑范围、自产及写义务、版本检查、谓词求值、最终锁和发布；不缓存 TRUE/FALSE/UNKNOWN、当前值、快照、提交权、业务表 OID 名称解析结果、权限判断、当前目录签名或可执行 SPI plan。最终提交仍完整扫描并使用 12B raw certification；保留 12C1 全量补证、全量刷新、旧诊断接口及 dense/legacy fallback。仅优化本阶段指定的静态路径，不改变模型输入、重执行算法、图生成/激活、数据粒度、最终版本修复语义。静态证书不是正确性证明，也不替代联合充分性假设。

## 2. 基线核对与计时

先阅读 `native/semantic_commit.c`（`check_authority`, `bl_prepare_final_authority`, `bl_certify_semantic`, `evaluate_guards`）、`semantic_nodes.c`（`compile_rule`, `compile_plan`, `evaluate_node`, `SemExpr`, `Compiled`）、`core_graph.c`（`bl_core_validate_frozen_authority`）、`conflict_validation.c`（`incremental_counts`, `typed_source`, `fetch_effective`, `collect_ranges`, `evaluate_affected`, `bl_validate_conflicts_mode`）、`semantic_graph.c`（reverse lookup/gates）、`graph_generations.c`（managed lifecycle, `bl_generation_check_committable`）、`final_commit.c`、`repair_workspace.c`、`graph_runtime.c` 与 1.14 的 tests/benchmarks。保留 12A 的结构检查完整覆盖，不能以 `sealed=true` 或现有 `derived_digest` 代替；现有 derived digest 未完整涵盖 shared_sets/set_positions。`check_authority` 会校验 G0/G1、positions、mask、ERS、internal SQL/RAW、重新编译历史规则、比较 installed definitions 与 coverage；`incremental_counts` 有自身 ERS/READ/绑定检查；二者不能互相冒充。旧精确复用谱系检查、PWS history、候选 digest、模板、权限及提交准入仍按基线执行。

先记录冷/暖重复执行的实际瓶颈与 SPI 次数（编译规则/单个 binding/路径检查/静态选择计划）。不能将 12A 或 12B 的历史数字与本阶段不同目录状态的数字直接当严格加速比。

## 3. 最小架构：后端私有 FrozenGraphRuntime

建议 `native/frozen_graph_runtime.c/.h`，以 opaque 类型暴露内部接口，不增加可注入证据的公共 API。持久化 G0/G1/G2 catalog 仍是 authority source；缓存只是已校验静态投影。现有 12B `GraphRuntime` 继续调用级使用，不在本阶段合并或永久保存整个历史行/当前帧。

- 每个后端最多 1 个 resident entry + 1 个待提交 entry（可更少）；单个 entry 目标硬上限 64 MiB（包含所有子 context 分配，临时建造峰值另计并限制），超过容量明确使用原完整路径或 fail closed；不可隐式截断。避免 LRU/shared memory/磁盘二进制指针序列化。切换 graph 可直接逐出；同 graph 不同 generation 或 revision 绝不命中。由 PG `AllocSetContextCreate` 管理，长寿命 context 在 TopMemoryContext 下，call-local scratch 与其严格分离。
- Key 至少包括 MyDatabaseId、图 ID、图创建身份（如 `start_xid` + owner/backend/backend_start）、冻结 G2 标记身份、revision UUID、静态编译 ABI/协议版本。managed 情况另验证 transaction UUID + active generation + expected_generation；缓存绑定于真实图身份，不能跨图/父子 generation 复制。采用结构字段比较，禁止用可能歧义的拼接字符串作为唯一身份。未托管的冻结 staged G2 可选支持（如不能完整证明不可变/身份，走旧路径）；legacy、未冻结、当前 xid 才创建的 G2、BUILDING/READY、RETIRED/取消/终止图均不作为当前 managed 缓存执行来源。普通诊断仍遵循原权限与生命周期。
- 内容：静态 audit flags（区分 FULL_AUTHORITY 与 INCREMENTAL_PLAN）、历史 DataNode/SQL/edge/位置描述的必要投影、原始 counts、按关系的 E_ext/E_own、完整键集合与必要列、distinct logical filter/predicates 模板、已核验的规则定义/绑定/覆盖关系、native compiled rules、sparse reverse coverage 或已有反向索引的紧凑静态投影。PWS key 列表每次从当前冻结图真实 PWS 装载并与物理计划合并，PWS history/own 前缀/碰撞证据不缓存。已有 bitmap 不可变；避免展开所有 cell×consumer 的稠密笛卡尔积。缓存可先只存必要 id/JSONB 定义和 index；路径 SQL 的原生全面重写不是本轮硬门槛。
- 冷路径执行原完整结构校验与历史编译；FULL_AUTHORITY 仅在 `check_authority` 同等检查全部通过后置位。INCREMENTAL_PLAN 必须通过 1.14 `incremental_counts` 等检查及 plan identity/coverage 核对。可按首次需求懒建独立能力位，但必须让 normal incremental round 与 final semantic commit 共享同一个 entry；首次增量观察可直接完成完整 authority 以便后续提交命中（需单列冷开销）。未完成能力只能运行对应旧检查再置位，不能当作已认证。AST 可从通过完整编译/一致性验证的 definition 构建（复用现有 `compile_expr` 和 `evaluate`），定义与 plan、规则 ID、所有绑定、覆盖精确核对；不得使用客户端给的 compiled 数据。

## 4. 不可变性与 revision 协议（正确性硬门槛）

仅凭 `sealed`、graph ID、节点数或现有 derived digest 不足以作为跨事务 cache key。采用受保护的 per-graph revision marker（1.15 migration），不是提交凭证。建议：`branchlab_g0.frozen_graph_revisions(graph text PRIMARY KEY REFERENCES graphs(id) ON DELETE CASCADE, revision uuid NOT NULL DEFAULT gen_random_uuid(), format_version int NOT NULL)`；保留 graph 创建身份和 G2 committed 检查。marker 在成功 build G2 的事务中由 native 内部创建；升级对已有完整 G2 回填 marker，不授予已认证状态。旧 binary/catalog 不匹配应明确拒绝或使用原路径。缓存缺少 marker 时冷检查/旧路径，禁止从用户参数创建可信 marker。revision 用 UUID 每次变更重新生成，避免 rollback/recreate 的数值复用 ABA；禁止用户指定。数据库内表/函数权限与现有元数据一致，无 PUBLIC DML/EXECUTE 绕过；安全 definer 函数固定 search_path、完全限定对象名，使用真实触发器参数与 graph key。

**失效范围**：所有参与缓存权威的 metadata，包括 graphs（id、创建/owner/backend/sealed）、relations、nodes、edges、shared_sets、set_positions、edge_effective_sets、core_graphs、semantic_plans、semantic_nodes、semantic_graphs、semantic_route_coverage。必须列出依赖表和列的实际 audit map，并覆盖 INSERT/UPDATE/DELETE（UPDATE 同时 OLD/NEW graph），cascade；TRUNCATE 必须清除受影响 revision（或禁止/显式使全部缓存不可用）。若实现选择缓存 PWS/reuse 或 generation digests，必须先将相应表及祖先纳入失效范围；本规范明确不缓存这些，仍每次原检查。不要对正常 round 的 `last_round_xid`、repair budget 或 receipt 写入做无关 invalidation；active pointer/终态每次单独验证。revision 行通过 graph PK 索引查询。禁止通过更新 revision 表恢复旧 UUID。

实现建议：使用事务性 AFTER STATEMENT 触发器 + transition tables 收集 distinct 受影响 graph IDs，只更新已有 marker 的 revision；按 graph key 固定顺序更新，INSERT/UPDATE/DELETE 分别定义，graphs 通过 id；新 graph 在 G2 之前无 marker，减少 G0 构建开销。G2 marker 在构建完成后建立，普通受控 API 禁止后续静态修改。若 PG 的 cascade/transition table 行为或旧版本兼容导致无法覆盖某类写入，使用可证明等价的 native/trigger 方案，或者对该路径关闭缓存；禁止仅靠缓存命中时扫描全量 hash 伪装 O(1)。检查 `pg_trigger`/migration 结果，测试 statement 批量/级联。TRUNCATE fallback 即便 marker 不存在也不能命中；故意禁用 triggers、直接重写系统目录、任意 superuser 伪造 marker 等属于不支持的管理员绕过，明确记录；常规 SQL 故障注入（触发器启用）必须能撤销旧认证。所有 mutation/marker 变更同一 PG 事务，rollback 不得导致旧内容与新 revision 错配。若 marker 自身遭删、schema/extension 变更、格式不兼容，不命中。无共享缓存同步，无业务数据变更触发器。

**一致性边界**：所有受控 API 先按现有 dispatcher / logical_transaction / graph row lock 及 owner/backend/start 规则运行，再读取 revision；不能从 cache 跳过准入。RR observation 使用该 RR snapshot 内的 marker 与静态数据，marker 同快照不可见/不匹配则不能使用 entry；旧 RR 仍仅表示旧观察，绝无提交权。若在 RR 取 marker row lock 导致 serialization failure，则可保守重试，不能切换部分数据至最新快照。最终 RC 路径在锁定 root/graph 后，以 fresh internal query 获取 marker row `FOR SHARE`（或等价能阻止 UPDATE/DELETE 的行锁，不是 KEY SHARE），持有至物理事务结束；确保用于读取静态 metadata 的 snapshot 与锁定的 revision 相符：核对旧 active snapshot 可见身份与锁后最新身份，若不同则 fail closed/retry 或重新在统一受保护快照下冷构建。不能以最新 token 匹配旧 snapshot 的内容。RC 后续原 SQL metadata 读取在 marker 保护和受控图锁下必须保持相同版本。外部业务 DML 不修改 marker；业务表强锁仍在 static preflight 之后按原 OID 顺序获取。取 marker 行锁不能锁业务表、不能放宽 PG ACL。触发器与 graph/marker 锁协议在常规受控 API 下须一致；管理员并发故障注入若发生死锁/序列化失败可拒绝，不允许 stale cache publish。验证 marker 加锁与 revocation（普通 DML 修改 metadata 的事务不能在持 marker 的最终认证中间提交其修订）。缓存使用前再次确认本次 graph/generation/mode/xid witness；不得在事务 callback 中执行 SPI。

**事务/内存生命周期**：构建结果先存在 pending context（原始 SPI 数据全部 copy/detoast，规则 Numeric/字符串/数组指针归属明确）。仅在顶层事务成功提交时通过 XactCallback 将有效 pending entry 提升为 resident（回调只做状态/内存清理）；abort/error discard pending，已有 resident 不得被未提交静态数据污染。首个调用允许消费本次刚冷建的局部结构，不能把它当已跨事务生效的缓存。子事务首版只用 uncached/call-local path，或严格跟踪 subxact abort/commit；现有 final commit top-level 限制不变。每次使用前核对 marker 与 generation，即使同一顶层事务也不允许在 mutation 后沿用旧 entry。激活新图、取消、release、drop graph、成功物理提交、extension upgrade/reload 后清理或逐出相应 entry；rollback 不恢复已逐出的内存，允许下一次冷建。后台退出由 PG 清理。禁止将 raw SPI tuptable/Datum、snapshot/ResourceOwner、scratch evaluation results 保存在 resident；避免跨调用 palloc 泄漏。每次求值使用短生命周期 scratch context，定期 CHECK_FOR_INTERRUPTS，容量不足或构造失败不生成可用认证。发生 ERROR 后重试必须重新准入。

## 5. 三条执行路径

### 5.1 增量观察（12C1）

保持 `validate_conflicts_incremental` / `propagate_invalidations_incremental` / `begin_transaction_round_incremental` 原 API 与 RR 边界、G2 已提交、图 ownership、PWS history 检查。先进行原逻辑锁与权限检查，核对 revision，取得/构建静态读取模板；所有相关业务关系仍按 OID 取得 ACCESS SHARE，执行当前目录/权限/表与 PK shape 检查（`typed_source` 等），不可因 cache hit 省略。legacy/dense/unsupported PK fallback 行为保持一致。静态模板可保存 `(relid, complete typed key JSONB, columns, external DataNode ids, logical filter/predicates)`；当前 qualified name / type mapping 必须经过实时 catalog 验证；不缓存 executable SQL/plan。每次从 PWS 真实键合并探测；重新扫描完整主键清单、按 batch=256 查询当前必要行/列/row token，核对键回环/coverage，独立范围匹配和历史自产 prefix。每次重新比较有效节点、确定触发集合和 affected SVN，所有绑定从同一当前 RR frame 取值。缺失/NULL/unsupported 保留 UNKNOWN/UNVERIFIABLE 语义；不可从缓存补当前值。报告 scope、null global diagnostics、stats、fallback 与 1.14 兼容。实际 repair start 仍走 `bl_observe_replay_unverifiable` 补全旧 09B 依赖，不做 12C3 的按需补证。`begin_transaction_refresh` 继续完整观察帧 + 12B raw cert，不能接收 sparse/cached frame。完整 diagnostic 默认语义和输出不变。

### 5.2 SVN 编译与求值

在 `semantic_nodes.c` 内将 stored-definition decode/compile 和 per-observation evaluate 拆为可复用内部函数（示意 `bl_compile_frozen_svn(...)`, `bl_eval_compiled_svn(...)`）；共享现有 `compile_expr`, Numeric/typed checks, `evaluate`，不引入另一个解释器或新 AST 语言。保持原限制 256 rules、32 bindings、depth16、256 AST nodes、1 MiB 及 numeric bounds；历史规则必须 TRUE、所有 bindings used、定义/覆盖已核验。按 `(graph identity, svn_id)` 保存 compiled handle，resident 只读；当前 frame 参数严格逐绑定核对名称/type/身份及可靠性；frame 值内存每次独立，不修改 resident Numeric/AST。UNKNOWN 的原因、输入来源、输出格式、排序与原 evaluator 一致，不能根据 OR/AND 短路绕过原 missing/invalid 检查。普通 supplied/historical debug API 仍走旧接口，不接受 cache handle、当前值或 authority 由客户冒充。现有 `evaluate_affected` 只求受触发的 SVN 一次；最终 `evaluate_guards` 保留任务11 对 affected target 的全部必要规则联合验证（不是只求覆盖变更 cell 的一个 SVN），不得放宽。共享已编译结构不代表共享结果。

### 5.3 最终 semantic commit

保留 `bl_generation_check_committable`、old exact reuse lineage、G0/PWS/template/digest/活跃身份检查、终态回执短路（已提交历史 digest 不变）、原业务锁/锁后 catalog 检查、fresh frame、`check_intent_values`、12B raw native cert。`bl_prepare_final_authority` 在 graph+revision 保护下使用 FULL_AUTHORITY hit 或完整 cold `check_authority`，无论 hit/miss 均生成新 `FinalAuthorityWitness`（当前 xid + transaction/graph/generation/mode + revision，consume once）；该 witness 不是 resident entry，不得跨调用/提交。`bl_certify_semantic` 消费前核对当前身份与保护状态，重新根据当前 raw evidence 做全部 path classification/representation_only/required read/direct/guard/range 检查；不得缓存 `paths` 中的变化实例、guard_evaluations、版本修复条目或 `certified_under_locks`。所有 live bindings 读取锁后 frame，guard 结果非 TRUE 维持原拒绝。Strict/Exact 不引入语义放行且继续公共准入检查；可以不使用缓存。实际 INSERT 与 receipt 原子性、锁持有、rollback/重试以及仅 active PWS 发布完全保留。

### 5.4 静态路由索引（限定范围）

保存必要的稀疏 `data_node_id -> covered route tuple -> svn_id list` 以及 `target_id -> svn_id list`。源、目标、edge、via_sql、universe/position 必须保持边级身份，多个 guard 不能合并成 OR 或全局 data-id mask。保留所有直接/required read/residual/RAW/logic 路由。首版可以继续用原 `get_affected_semantic_nodes`/gate SQL 与 `path_sql`，优先使用 cache 减少 compile 和 selector 冷构造；如果改用 native reverse lookup，必须按相同输出顺序与完整证据做差分，禁止通过跳过原检查实现性能目标。独立 native full-path 重写可依据实测延期并在报告写明。不得提前实现 12C3。

## 6. 内部 API、输出及对照

建议内部函数 `bl_frozen_get_or_prepare(source, managed_identity, capability, observation_boundary)` -> opaque checked reference；`bl_frozen_get_plan(...)`/`bl_frozen_get_svn(...)`；`bl_frozen_invalidate_local(...)`；`bl_frozen_cache_stats` 只内部生成计时指标。无需公开缓存启停/注入 API，优先编译选项 `BRANCHLAB_FROZEN_RUNTIME=reference|compare|native`（default native 或 staged opt-in；报告实际选择），与 `BRANCHLAB_CERTIFICATION=compare` 和 12C1 compare 兼容。reference 保留 1.14 audit / plan / evaluator 完整路径，勿改成假 reference；compare 在同一冻结身份、同一 RR 或锁后业务帧上比较 cached/uncached 的静态投影、authority outcome、AST results、有效路由/传播、最终 certificate（不含独立时间字段、validation UUID、纯 metrics 等明确白名单，不忽略证据）。业务 DML 仅执行一次；任何差异 fail closed，不产生 receipt。正式 benchmark 不开启双算。冷命中/暖命中只能由 native 内部决定。

保留原 payload/status/scope/report/certificate 格式，新增独立 metrics，如 `cache_state` (`MISS`, `HIT`, `FALLBACK`, `REBUILT`), `static_revision`, `capability`, `cache_miss_reason`, `cache_bytes`, `revision_check_ms`, `static_build_ms`, `authority_audit_count`, `svn_compile_count`, `selector_build_count`, `compiled_eval_count`, `static_spi_calls`, `dynamic_spi_calls`, `cache_evictions`, `fallback_reason`。实际次数而不是固定写 0；warm hit 的相应静态审核/编译次数应为 0，当前求值数非零（存在触发时），并如实保留原 timing 字段定义；不能假造 `authority_audit_count=1`。在 receipt 中若 timing/semantic_timings 的变化影响 digest，比较证据时只排除 timing，已存在 receipt digest 字节保持不变。不得改变旧回执 COMMITTED 语义或增量 `null` 字段。任何 diagnostic 都不泄露其他 graph/owner 的 metadata 或数据。

## 7. 正确性不变量与测试（硬门槛）

I1: hit 仅当完整身份、revision、能力已核验且对应可见冻结数据；I2: immutable runtime 无当前值、快照、授权；I3: 每次 current observations 同一 RR 或锁后 snapshot，业务锁/ACL/catalog 独立验证；I4: 所有依赖、联合 guard、逻辑范围、自产写约束与 1.14 相同；I5: 失败/rollback/升级/取消/新代不会复活过期缓存，原历史和发布原子性不变。至少以下 12 组；全量原 748 回归在 native 与 compare 构建都运行（真实 PG16.6）。

1. C2-01 cold/warm：真实 managed staged G2，首次 RR normal round 冷构建，commit 后另一 RR 命中；再 final RC 命中（若 lazy authority 需要第一次补全，显式验证下一次可复用并报告首次代价）。改变业务数据但不改图：再次验证必须重新取值，不能复用上次 TRUE。至少一次 TRUE->FALSE->TRUE，使用同 backend 多 physical transactions，确认 snapshot/row tokens 真变化。
2. C2-02 identity/activation：不同 graphs 相同 event/PK/SVN ID；同 logical txn A/X -> B/X -> B/Y，新代 miss，旧版本禁止参与当前提交；expected_generation stale/retired/cancelled 拒绝；新 backend 即使相同 owner 也不能借用原 entry；release/recreate 同 graph id、drop/recreate DB、graph create xid/revision 改变均不能误命中。空计划和无 writes 图可正确复用。
3. C2-03 mutation/revocation：管理员故障注入（触发器开启）先 warm cache 再分别改变 nodes/edges、shared_sets/set_positions、masks、ERS/internal declarations、plan/definitions/coverage、relation metadata、G2 marker；不允许继续用旧 authority；原来应该拒绝的坏结构仍拒绝（包括 12A/11 负测）。每个表触发器 INSERT/UPDATE/DELETE/cascade 及跨 graph UPDATE、TRUNCATE/missing marker 验证；合法同值 UPDATE 可保守 miss。单次批量变更只需一次 per graph revision（若实际不同报告）。不能仅验证 cold 故障。
4. C2-04 rollback/subtransaction：冷构建后 rollback、savepoint 回滚、异常退出、cancel/statement_timeout、candidate activation rollback、metadata mutation rollback；新 marker 与旧缓存不可错配，未提交 entry 不提升；同 xid 重试不复用无效 witness；重复调用已提交 receipt 不重新 publish。事务回调不访问 SPI；连接重建无悬挂内存。
5. C2-05 concurrency：真实独立 PG 连接设置 preflight/metadata revision lock 屏障，证明 warm final 在业务强锁之前完成静态检查，外部业务 writer 可提交，随后 fresh lock frame 读到最新状态；final 锁期间普通 UPDATE/INSERT 等待；metadata revocation 与 marker 锁竞争要么安全观察一致版本，要么拒绝/重试。旧 RR 中已固定 snapshot 与随后提交 revision/data 的情况不能出现混用；RC lock 后 token 不同不能用旧 snapshot 冷建；admin disabled triggers 非支持范围明确说明。
6. C2-06 catalog/ACL：warm 后改表名/替换 OID/DDL schema/PK shape/权限撤销/不支持类型或新增约束等，仍触发 live 检查与原错误/fallback；源 SPI 以 session_user，不能由于 SECURITY DEFINER cache 缓存权限而扩大访问；测试普通用户无 marker 写权限、无 compiled handle 注入、无跨图 diagnostics。
7. C2-07 AST differential：至少 100 个固定种子真实冻结图/计划组合，实际剪枝且随机独立 mask、多 guard / 多路径/跨行绑定、different targets、Numeric 精度/范围、NULL/UNKNOWN、全部运算符与联合条件、边界类型。对每个组合比较 original compiled/eval 与 cached evaluation（结果+原因+binding evidence+order），至少一次冷和一次暖，外部更新在两次之间。不能只重复空规则或只验证模型输出计数；非法历史 AST/绑定不能安装/缓存。额外构造当前 TRUE 后 FALSE，确保未缓存求值。
8. C2-08 ERS differential：同 RR 比对 1.14 full/incremental 与 cached incremental 的有效集合、versions（effective scope）、own/write、逻辑成员、gate、传播 states；主键复合/Numeric 1 vs 1.00/Unicode/NULL、257 keys、跨表重复 SQL、空/幻读、key collision、row missing、dense/fallback；包含真实随机 pruning/guard 配置，补齐 12C1 已知差分缺口。未读 pruned 字段仍 null；PWS 补证仍发生且一致。
9. C2-09 final same-frame differential：C1-only、C2 TRUE/FALSE/UNKNOWN、联合 guard、残余 direct、representation-only、range/full key sequence、key collision、multi-row rollback、两 managed Agent 竞争；reference/native 最终证据（除计时）一致且实际业务 COMMIT 等价。旧 weak REUSE_EXACT 各模式仍拒绝，原子回执不变；最终 witness 绑定当前 xid/revision 并一次消费。
10. C2-10 lifetime/limits：多次 warm 调用/切换 entry/失败，memory context allocated/resident bytes 稳定，不随调用次数增长；强制容量超限通过可控测试构建或真实大图（禁止生产客户端传 fake cap/authority），明确 fallback/failure；SPI 数据跨下一次查询后仍有效；ASAN/Valgrind/PG assertions 有条件执行，未运行标注。不得把 cache memory 当后端总 RSS，报告两者区别。
11. C2-11 upgrade：1.14->1.15 真实库（新共享库兼容旧目录或明确旧路径）、已有未提交 staged G2 冷构建、历史 receipt digest unchanged、已取消 graph 不出现 orphan marker、legacy grouped_cleaning 实际发布；测试新 marker/triggers migration 回填及回滚。至少独立数据库升级；若未使用旧 1.14 binary 明确限制。
12. C2-12 regression/lifecycle：真实两轮 A/X->B/X->B/Y，业务/计划 callback 数与基线一致，历史不可变，只发布活跃 PWS，candidate/reuse plans 仍按 09C 重建，不缓存父代 AST。正常 round -> no repair -> final commit 全路径；完全无前置观察直接提交 cold，不因 caching 改变业务结果。严格/Exact 与 full refresh 都保留。

## 8. 性能实验：冷启动、暖复用与完整生命周期

新增 `benchmarks/frozen_graph_runtime_reuse.py` 和原始 JSON。三组：固定 1.14 baseline；同 1.15 构建 reference（migration/trigger 开销保留但不命中）；1.15 native。相同真实冻结图、业务状态、逻辑范围、模型/语义 plan 桩及结果；冷、warm 单独统计。交错或随机轮换，独立库和 retained history/fresh catalog 两种；记录配置、数据/图规模、实际业务变化、目录大小、schema/JIT/work_mem/autovacuum；每组至少 10 个正式样本（1000 行建议 20），1 次预热仅用于测 warm，不从 cold 结果中删除。保留全部拒绝、fallback、超时、异常和慢样本。不得重复 COMMIT 同一个已结束事务来测 cache hit（那只是 receipt fast path）。

- 冷：新 backend/新 graph 首次 observation、直接 final commit（无前置 round）、每代 activation 后首次使用。记录所有 cold preflight 与构造额外成本。并测 G0 build/graph freeze/adopt/activate 开销，尤其 revision triggers 对 1.14 之前执行成本的影响。
- 暖：同一 frozen graph 多次 fresh RR observation，每轮真实 external update 同值/不同值（分别 TRUE/FALSE），确保重新求值；1/2/4/8 轮观测、最后一次真正 final RC COMMIT。用独立逻辑事务重复 warm final 测量：先至少一次 managed RR no repair 完成并提交，随后对同一 active generation 尝试 final；若 cold build capability 仅部分则单列补建。可用真实拒绝后 rollback/后续重试检验 warm hit，但不把拒绝与成功提交做加速比。对比 cold+warm 总和及跨同一图重复次数的 break-even，不只报告 warm hit。两轮修复不同 generation 可能无法命中，单独统计。
- 数据矩阵：100/1000 external rows，5/20 columns，ERS retain ~1%/10%/50%/100%（实际 fraction），SVN count 1/8/32/128（可达）、fanout 1/8/32，binding 1/8/16，重复 SQL 1/4/16，PWS 0/1/10（同组不混淆变量）。优先 1000 行 guarded direct + 1000 行 20 列 sparse + order C1/C2; 大规模 5000/10000 在现有限制内尽可能补测，setup 慢或超过限制明确报告；不要扩大限制来通过性能目标。基于 12C1 full/sparse 选择策略保持相同。
- Metrics: cache lookup/revision lock+check、cold audit/compile、selector build、hit/miss/evict/fallback、resident/peak proxy、static vs dynamic SPI count、rows/bytes、affected/evaluated SVN、guard evaluation time、path/gates、key scan/physical fetch/logic、PWS supplement、client wall、physical commit/rollback、锁 proxy（原缺口注明）、初始构图/计划 generation 及实际模型调用数。真实 source value/frame/key range 数据与 version observation 保持一致。统计 median/p95/max/每样本、cache hit ratio、cold+warm 累计时间，P95 小样本限制。业务 I/O 与元数据开销分开；不声称生产吞吐量或正式论文 baseline 收益。

暂定工程目标（正确性优先，未达报告原因）：

| 指标 | 目标 |
|---|---|
| 原 748 tests + 新增专项与真实随机差分 | 全通过；零未解释差异 |
| warm FULL_AUTHORITY hit | 完整 check_authority / plan 重编译次数 0 |
| warm INCREMENTAL_PLAN hit | selector/counts 静态重构次数 0，live catalog/keys/range 不减 |
| warm compiled SVN | 每轮 AST 重编译 0；有触发时真实 eval >0 |
| 1000 行 warm static authority/plan 开销 | 同构 reference 中位数减少 >=70%（含 revision 检查） |
| 1000 行选择性 warm 增量检测/语义提交 | 可复现总耗时减少目标 >=20%，分别报告 |
| cold+warm（1 RR+1 final 或多 RR+final） | 报告真实收益与回收点，不设虚假保证 |
| cold、G0 构建/小规模/dense fallback | 尽量无可复现 >20% 退化，否则诊断或关闭收益不足路径 |
| 内存 | 单 entry <=64 MiB（建议上限）；无调用次数驱动单调增长，超限安全 |

若 static audit 减少但总时间被原始读集、目录检查、SQL 路由、证据组装或动态数据读取支配，保留实际 profile 并报告 12C3/后续优化选择，不删除原安全检查。一次调用 `check_authority` 在 cold path 的开销不能从总时间剔除；不能将 benchmark 中故意人为延长的 reference 或缓存旧 TRUE 当性能收益。

## 9. 交付

建议新增/修改 `native/frozen_graph_runtime.c/.h`、`native/semantic_nodes.c/.h`、`native/semantic_commit.c/.h`、`native/conflict_validation.c`、必要 `native/semantic_graph.c`/`graph_generations.c`/dispatcher/`final_commit.c`、Makefile/control、1.14->1.15 migration（revision catalog + triggers）；保持 12B raw runtime 与 final publication。补 `tests/test_frozen_graph_runtime.py` 等、`benchmarks/frozen_graph_runtime_reuse.py`、`docs/BranchLab_12C2_Implementation_Report.md`、`docs/BranchLab_12C2_Benchmark.json`、诊断计划/计数原始记录、本规范、README/native README。若名称或拆分不同，以实际源码为准。提交于 semantic-cc，报告基线/实现 SHA、PG 版本、构建/升级/测试命令、全部失败/跳过、对照构建及正式构建、内存和性能未完成项、revision 安全边界、哪些路由仍走 SQL。不得将目标冒充实测，不得假造证据。

完成门槛：受保护的冻结 revision 与跨事务复用生命周期、可复用已编译 SVN 和 ERS 静态模板、真实 warm path、每次动态观察/最终提交保持等价、故障及差分回归、冷暖完整成本。允许首先只缓存一个后端内的单图；不需要全图共享缓存、全路径内存重写或增量 G0 构造。12C-3 再研究局部 SQL 执行、减少补证、按需图更新；任务13 正式 OCC/2PL/消融/真实模型成本与一般正确性分析尚未完成。
