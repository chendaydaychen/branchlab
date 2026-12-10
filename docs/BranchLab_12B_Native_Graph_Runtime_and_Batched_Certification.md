# BranchLab 12B — 原生内存图与批量原始读集认证

## 0. 基线、目标及边界

基线：`semantic-cc` @ `2d4f6fd6e16443b39ac402643dbf556959df1279`，扩展 1.12，报告 520 项测试通过。目标扩展 1.13，继续 PostgreSQL 16.6 C/PGXS/SPI、WSL 专用实例，Python 仅驱动/模型适配/实验。保持原有安装升级链、legacy/standalone 行为及历史回执。任务 12A 已将结构预检移出强锁区；本轮优先替换 `bl_certify_frame` 的关系式重建与行匹配，不全面重写 01–11。

现有基线：12A guarded direct 10/100/1000 行中位数 58.503/263.389/438.831 ms，1000 行最大 1141.367 ms，持锁代理中位数 193.160 ms；最慢样本原始认证 817.760 ms（其他四次约 97–105 ms）。数据来自 `docs/BranchLab_12A_Benchmark.json`。1.11 的 8.04 s 是不同批次历史慢路径参考，不作为本轮匹配加速比分母。12A 仍缺独立预检迁移对照、随机差分和完整 SPI 计数；本轮补足与修改范围有关的验证。不得把未完成事项宣称已解决。

交付一个 **持久关系存储 + 调用内原生计算表示** 的双层设计。必须实际接入最终认证主路径，而非仅做内存图 demo。首版保留完整业务帧扫描、所有现有锁、语义规则与约束、完整证书、当前路径/AST 认证。可在原生计算结构上复用 G1/G2 描述供后续开发，但本轮不强制替换 C1、C2、C3 全部算法，不持久缓存、不跨物理事务缓存、不改变逻辑事务协议、不引入增量读取或图更新（12C）、不优化 G0 写入路径、不改 PostgreSQL 内核。不得声称完整算法变为线性。

## 1. 现有代码与职责划分

- `native/final_commit.c`: `bl_final_commit` -> `bl_generation_check_committable` -> `bl_validate_exact_reuse_lineage` -> semantic 模式 `bl_prepare_final_authority` -> `lock_relations` -> `scan_locked` -> `check_intent_values` -> `bl_certify_frame` -> `bl_certify_semantic` -> `publish` -> receipt。保留 12A 的一次性 witness、预检和锁后 fresh RC snapshot；不提前扫描业务表。
- `bl_certify_frame(p,frame)` 目前 SQL CTE f/w/q/raw/h/cur/pairs/checks/write_checks/flags 产生证书；`native/graph_generations.c::begin_round(refresh=true)` 也在 RR 内调用它，作为严格刷新需求判断，不授权提交。两条路径需保持语义一致。
- `native/semantic_commit.c` 依赖证书 `external_row_evidence`, `per_sql`, `version_repair_entries`, `status`, `graph/generation/mode/snapshot/locks` 等；输入字段与排序不得破坏。保留原本按 SQL occurrence 和每条 DATA_FLOW 路径、所有相关 SVN 联合检查的语义，不使用单个全局 ERS 代替。
- `native/exact_observation.h::BL_EXACT_JSON` 规定 canonical JSONB text COLLATE C；`execution_helpers.h::bl_g0_match_expression` 规定 JSONB containment 与 numeric filter 谓词；`private_write_set.c` 规定 own prefix，`core_graph.c` / `semantic_nodes.c` 仍为图与规则权威验证来源。
- 建议新增 `native/graph_runtime.c/.h` (装载、索引、生命周期)，`native/native_certification.c/.h` (历史行重建、匹配、验证、输出)。名称可调整；不重复实现 DB 事务、AST 或序列化协议。原 SQL 认证器保留为内部 reference（重命名如 `bl_certify_frame_reference`），不接受用户提供的帧、模式绕过或证书。

## 2. Runtime 生命周期与信任边界

调用内、只读、当前 graph scope 的 `GraphRuntime`。在已有逻辑事务/图行锁、committable 和精确复用历史审计后建立；semantic 模式仍完成 12A authority audit。最终提交在**业务表强锁前**批量装载纯元数据及重建历史行，业务帧仅从 `scan_locked` 在全部强锁之后取得。若为 RR refresh，装载同一已锁定活跃图，使用 `bl_repair_observe_frame` 的原生观察帧，永远不给提交授权。不要把 static witness 误认为当前数据证据。所有未认证/不适用图必须 fail closed。元数据不可变性沿用受控 session/PID/backend_start、graph/generation 和锁契约；管理员并发直接改写内部目录不在支持范围，但在尝试前注入的不一致仍必须检测。无全局元数据表强锁，无公共修改接口。不得在本轮削弱 preflight 或在业务锁内重复执行完整 authority audit。

建议 opaque `GraphRuntime` 记录 graph id、logical txn/generation（适用时）、mode、顶层 FullTransactionId、创建路径、不可变标记；当前认证 frame 为独立对象，每次重新取得。使用 PostgreSQL MemoryContext 生命周期，SPI 结果 Datum/字符串/JSONB/bytea 复制到自有 context（不得悬挂 SPI_tuptable/短生命周期 detoast 指针），PG_TRY/PG_FINALLY 或 context 自动清理，错误/中断/回滚不泄漏或留下可重用证据。检查整数乘法溢出、长度、数组索引、内存上限；长循环 CHECK_FOR_INTERRUPTS。不要用跨调用 static 指针、shared memory 或后端永久缓存。可按实际使用量延迟装载可选结构，不为尚未接入的模块构建冗余索引。原生运行时不是新的持久化权威。

## 3. 批量装载与内存结构

每种记录用固定数量的 SPI 查询读取当前 graph 范围的数据，采用参数化 SQL、现有 ACL/SECURITY DEFINER 约束；不逐 DataNode/逐 row/逐 edge 查询。不读取当前业务行、不执行业务 DML。按实际字段选择，不把整个 graph 序列化后反复 jsonb merge。优先 typed SPI Datum（id int64、Oid、Jsonb、bytea 等），允许最初复用现有 JSONB frame，避免引入新业务扫描协议。记录每类查询的行数、SPI 次数、字节和耗时。最小必需结构：

| 结构 | 关键字段/索引 |
|---|---|
| RelationDesc | OID, 完整 PK 列列表、原始 signature，按 OID 索引，列名到 ordinal 的映射 |
| NodeRec | 原始 int64 node_id, kind, event, body 引用；id -> dense index 哈希（id 非连续） |
| EdgeRec | edge_id, src/dst dense index, type；按源/目标与类型的紧凑邻接区间（CSR 或排序数组均可），原始 ID 保留 |
| SqlReadRec | sql_id, relation index, 原始模板/parameters/logical_dependencies, pre_read_keys, result_ref, ordered visible_intent_refs, READ/WRITE 引用 |
| DataRec | table_id, full row_id, column ordinal/name, historical version token, value_ref, producer/own 来源 |
| IntentRec | intent_id, producer_sql_id, relation, row_id, row_value, intent_version_ref；按 producer 顺序、id 索引 |
| HistoricalRow | SQL occurrence + table + full PK + token + own；列位图/值数组、真实 READ data IDs，重建 JSONB row |
| CurrentRow | table OID, full PK JSONB, row JSONB, 真实 token；按 relation 分组，键索引 |

`NodeRec`/`EdgeRec` 是通用基础，不把每个 DataNode 与所有消费者物化成独立边。G1/G2 可选只读描述：shared immutable universe positions、每条 DATA_FLOW 独立 mask、覆盖/规则 ID 数组；如本轮使用，须完整复用既有校验（bitmap 位序、tail、跨 universe、真实覆盖），否则保留原 SQL 路径。不得为追求“统一内存图”强行加载本轮无用数据。不要用 pk 的文本拼接或固定大小截断当哈希唯一身份，不要把全局 node_id 当 array index。保留 G0 原始历史、原始关系及 derived metadata 不变。

### 3.1 三类比较必须严格分开

1. **键身份**：与原 SQL `jsonb =` 及默认 PK 语义完全一致，使用 PostgreSQL 自身 JSONB equality/hash（例如调用 PG16 的 jsonb_hash 和 jsonb_eq，或等价经验证的原生函数），先比较 table OID，再比较完整 PK；哈希碰撞必须用相等性验证。Numeric 1 与 1.00 在键身份可能相同；不能使用 JSONB text hash 代替等价 hash。不要按列名/主键字符串排序代替 PostgreSQL JSONB B-tree 顺序。
2. **证据/输入精确值**：canonical JSONB text 的字节级相等性 (C collation)，保留 numeric scale、数组顺序、重复元素、SQL NULL 与 JSON null 区别。使用 `JsonbToCString` 或等价经差分验证的转换；不允许 C double，不允许 `compareJsonbContainers()==0` 代替精确内容相等。row 重建必须保证 canonical key ordering 与 Numeric scale 保留；可以缓存每行一次 canonical 表示。主键身份相等仍可能因键的精确表示不同而导致 full key sequence 不同。
3. **数学谓词与排序**：保持 `bl_g0_match_expression` 的 JSONB containment、eq/le/lt/ge/gt 与 numeric guard、NULL/missing 语义；使用 PG Numeric/JSONB 原生函数或批量 SQL。匹配输出排序采用 PostgreSQL JSONB 比较（如 `compareJsonbContainers` 并对照 `ORDER BY row_id`），表 ID 与 SQL ID 按数值；data IDs 升序。所有非唯一排序的 tie 必须明确定义或按现有不合法状态拒绝，不产生伪确定性。Composite PK、text、bigint、numeric、bool/varchar（若现有协议支持）分别验证。保留现有支持类型及当前 schema/collation 限制，不扩大类型集合。

## 4. Native raw certification 算法

### 4.1 锁前历史准备（不看当前数据）

A. 批量装载 relations/nodes/edges/PWS。核对 graph scope、node type、所有 READ 边的端点和元数据；以原始 READ edges 为原始读集权威，而非 `result_ref`、ERS 或剪枝后 bitmap。校验每个 SQL read_dependencies 的 data IDs 与 READ 边完全一致、logical_reads、logical_dependencies kind/count/table/filters/predicates、历史 snapshot、staged/write flag。保留原本 strict/exact 路径的准入约束；预检提前发生的错误顺序变化若影响 public status 要记录并测试。

B. 按 `(sql_id, table_id, row_id identity, version_ref, own)` 聚合实际 READ cells；每组逐列验证存在/类型/NULL/列数/重复/完整 signature，构造完整历史 JSONB row、原始 data IDs。每个 SQL 内同一 row_id 不允许多个 historical row groups（包含 own/external 冲突）；跨 SQL 的同键不同版本是独立历史 occurrence，不可合并。校验 row_id 与完整 PK 一致、external token 格式、own token 及 producer 对应 PWS。完整 READ 包括不满足 SQL filter 的行。使用历史 own prefix 精确核对 earlier intents，不能使用最终全量 PWS 代替每条 SQL 执行时的前缀。保持现有 staged history 校验。

C. 按 SQL 构造历史完整键序列，核对 `pre_read_keys`；重建历史匹配结果及有序匹配键，核对原始 `result_ref`（stage_insert 的结果是写入，不是 pre-read 结果；保持原 SQL 特例）。锁前可完成历史 filter 匹配。优先复用 PG 自身函数或内部批量调用现有 `bl_g0_match_expression`，禁止自行使用 C double 或简化过滤条件。若采用 SQL batch，传入经过验证的历史行/查询元数据（不接受用户 SQL），一次或有界分批求值，避免逐行 SPI；不得重新引入随全局目录历史增长而膨胀的多表 join。记录匹配耗时、批数和行数。

### 4.2 锁后当前帧与历史匹配

D. 复用 12A `lock_relations`/`scan_locked`：OID 有序锁、当前目录/ACL/类型/PK/目标约束校验、一条真实锁后业务扫描（RC）或已授权的同 RR frame；空帧 snapshot anchor、128 关系/10000 行每关系及原限制保留。当前 schema mismatch 不能被历史内存结构掩盖。为当前 external rows 建 `(table_id, PK)` 哈希与每表有序数组；验证每行 PK/完整 signature/可比较类型/token，重复键或未知 table fail closed。`write_checks` 对每个活跃 PWS intent 查 external key（不合并 own）；有同键立即标记 collision，保留 SQL reference 的状态优先级。不要用 intent 遮盖 external collision。

E. 每个 SQL 的 current view = 该表当前 external rows + 该 SQL 历史 visible_intent_refs 对应的私有行。使用 per-relation sorted array 与 own prefix 合并生成 current keys、匹配结果和 matched_keys；不为每条 SQL 复制完整外部 row 数据（共享只读引用即可）。针对每个 SQL occurrence 逐一匹配 historical/current by PK AND own flag，FULL OUTER 语义：既遍历历史找当前，也枚举当前未匹配项，任何新增/缺失均不可忽略，own 与 external 始终分开。核对 current_rows <=10000（包括 own prefix）；确保 raw/matched key sequence 精确相同条件不变；无匹配、空表、非匹配新增行不能被跳过。

F. 计算 per-pair old/new token、old/new value、equal_value（精确比较）、data_ids，own 不一致标 malformed；external 同 token 但不同值标 malformed；外部 token 变化但内容一样根据 mode 处理。保留原 SQL 完整行 shape/types/NULL 检查；任何原先明确拒绝的异常不得变成接受。按 SQL/row_id 输出 `external_row_evidence`（含新增/删除 null 字段），`per_sql`、`write_checks` 与 `raw_cell_count`，保持数据类型（例如 table_id/relid 数值、SQL NULL 序列化为 JSON null）与数组顺序。大字段使用一次构建/序列化（JsonbParseState 或 StringInfo 且合法 JSON escaping），不循环拼接复制全部证书。

G. 保持 decision precedence：collision -> WRITE_BLOCKED；malformed -> UNVERIFIABLE；changed -> REFRESH_REQUIRED；otherwise CERTIFIED。保留 strict_version vs exact_refresh 的原始条件、Exact Refresh 的成功 version_repair_entries，`certified_under_locks` 仅在实际持锁且 raw 成功时 true，`authoritative_for_commit=false` 诊断字段。semantic_commit 的 raw REFRESH_REQUIRED 仍交给现有 `bl_certify_semantic`（raw collision/malformed 不得放宽）。所有必要的 C1/C2/G2 联合规则与原始证据继续从锁后帧得到。RR refresh 不生成锁下认证，不执行 publish。不要根据最终 semantic all-valid 或哈希匹配直接返回 COMMITTED。

H. 原子发布、receipt digest、事务行/图锁和 terminal retry 沿用 1.12，不改变业务写入范围。预检和认证失败不得真实 DML，任何写入/凭证错误整体回滚。无 LLM 在强锁阶段；原始历史 token 不变。

### 4.3 边界与复杂度

记 N=实际节点数，E=原始边数，H=所有历史 row occurrences，R=当前 external rows，K=所有 SQL current view row occurrences（含各自 own prefix），P=谓词计算总工作量，B=证据字节数。批量装载/索引平均 O(N+E)，历史聚合及 row match 平均 O(H+R+K) 加上实际 cell 数、哈希/相等比较的字节成本；排序、predicate evaluation、证书输出另计（至少 O(B)）。重复同一 relation 的 SQL 必须分别核对，不能把 K 伪装成 R；避免 O(H*R) 重复全扫描，避免按历史全局目录大小逐边扫描。报告真实 peak memory 和 load/index time，不声称全部算法线性。限额沿用现有 graph/observation/proof 限额，对无现有限制的 runtime 内存明确给出上限（建议 256 MiB 可配置内部上限，先测真实需求；不能静默截断，超限拒绝/错误且无 DML）。注意 memory accounting 包括 detoast、输出、临时缓冲与重复 frame，不保证精确 RSS；报告测量方法。

## 5. Differential oracle 与 rollout

保留 1.12 SQL 认证器作为内部 oracle。建议生产默认走 native path；测试 build 支持 reference / native / compare 三种内部路径（例如编译宏或仅 admin 在测试实例控制的 GUC），compare 在**同一份** graph/locked frame 上运行两者并比较完整规范证书，绝不重复扫描业务表，不重复 publish，不用调用方提供的数据或可伪造证书。若发现差异，fail closed，记录字段和 case；不得在差分失败后自动尝试较宽松路径。reference 可用于测试/性能对照，不公开用户可跳过验证的 API。生产路径不得为对照重复执行全部认证。可选语义认证差分在同一帧、同一有效 graph 上一次比较 raw result 与 downstream C1/C2 decisions/paths/rules，非确定 timing/snapshot label 等只按明确白名单剔除（同一帧 snapshot 必须一致）。错误输入可接受等价 fail-closed exception 而非相同 error message；明确不允许 native CERTIFIED 对应 reference 拒绝。原 SQL 自身缺陷如发现，单独记录和修复两者，不强行复刻错误放行。保持返回数据与 receipt 兼容，不因新增 diagnostics 改写已提交回执。

## 6. 可选后续复用（不是 12B 完成条件）

在 raw path 稳定后，可把同一个 runtime 的节点/边索引用于静态 audit 或当前 changed occurrence 的路由枚举，保留 12A 的 preflight 与 guard compiler 权威。若尝试替换，须同帧比较完整 route identity/masks/ERS/definitions/evidence；不同 source/target/versions 不合并；同一 edge 必须独立 mask；多 mandatory SVN 全部求值；不存在的路径不等价于 pruned；保留 REQUIRED_READ 与逻辑依赖。未完成则原样保留 `path_sql`、`evaluate_guards`、`check_authority`，报告该范围。不得建立跨调用持久化“已编译规则缓存”。AST 跨调用缓存、增量外部读取与 SQL repair scope、G0 批量写入及图更新可在后续按实测排序，不把所有这些塞入 12B。

## 7. 验收测试（B01–B12）

在专用 PG16.6 数据库，正常 runner 走真实接口；admin 仅安装/故障注入。全量 520 旧测试加新测试；对每种模式同时验证实际 COMMIT 与业务表结果，不仅检查 certificate status。至少包括：

1. B01 runtime 装载/边界：空图、无 intent、纯 read、多个表、非连续 int64 node IDs、不同 graph 同键、重复 node/edge/非法引用（admin fault）；内存 ownership、失败释放、重试重新装载；无新增公共可注入 frame/authority 参数。
2. B02 typed key 与 canonical exactness：composite PK、不同表相同 PK、bigint >2^53、高精度 Numeric、1/1.00、NULL/缺失、Unicode/text 转义、数组顺序/重复；hash collision 用私有单元测试或强制常量 hash 测试，不能改变生产 hash；核对 PG 排序和类型限制。
3. B03 raw 完整性：多 SQL 读取同表，不同 filter、同 DataNode 多 READ、同键不同历史版本、非匹配行、空结果、删除/插入/改 PK、更新后恢复、同 token 异值故障；read edges/keys/column count/type/signature/duplicate group 等篡改时 fail closed。
4. B04 own 历史前缀：多个 stage_insert、读取前/后/中间结果、跨 relation、external 与 own PK 碰撞、仅未来 intent 不得出现在历史读取中；检查 RAW、producer、token、write_checks、实际发布顺序；INSERT 前读与实际结果区分。
5. B05 same-frame raw differential：三种 mode，对照完整证据（包括 old/new tokens, data_ids, per_sql, rows, matching keys, versions, status）、缺失/新增 FULL OUTER 分支；多 SQL/多 generation。使用 seeded 随机生成至少 100 小规模真实图/变化 case（可分测试批次）；记录 seed，任何失败保存最小可复现输入。若用纯 C 单元测试补充，不能替代真实 PG case。
6. B06 filter 差分：真实 PG SQL `@>`、eq/le/lt/ge/gt、多谓词、NULL/missing、边界及 numeric 精度；历史和当前匹配序列均与原 helper/reference 一致；支持范围外拒绝，不扩大输入语言。
7. B07 task11 全部语义提交场景（C1-only、C2 TRUE、joint、FALSE/UNKNOWN、多 guard/独立 direct、scale-only、成员变化、主键冲突），同一 generation 直接成功仍零新业务模型/计划调用；reference 与 native 下游决策等价，故障注入保留 11/12A 准入。
8. B08 preflight/锁后观察：真实 `pg_locks` 证明 runtime load/static prepare 在业务强锁前，期间其他事务 commit pass/fail 或 DDL；最终使用 fresh snapshot；在持锁阶段普通 UPDATE/INSERT/DDL 等待；拒绝用旧 frame 或 authority witness 跨尝试。
9. B09 atomicity/terminal：多写失败、回执故障、rollback、timeout/cancel、重复提交、同一尝试只能 publish 一次；两 managed 事务互读写表并发、独立表并发；保持 12A 旧 weak exact reuse 三模式拒绝。
10. B10 RR refresh：`begin_transaction_refresh` 原 reference 与 native 同帧决策一致，旧 snapshot 不作为最终提交；多轮 A/X->B/X->B/Y，候选刷新、G2 激活、history immutable、只发布 active；预算用完保守停止。
11. B11 lifetime/scale：重复失败及成功数十次，无 stale pointer、明显内存单调增长（区分 catalog growth 和 runtime memory）、长循环中断、frame/evidence/memory 限制，oversize fail closed；所有 SPI detoast/array owned 数据可在下一 SPI 调用后正确读取；有条件用 ASAN/Valgrind 或 PostgreSQL assertions（如未运行说明）。
12. B12 1.12->1.13 独立真实数据库升级，历史 committed receipt/digest unchanged、未提交旧合法 graph 可认证、legacy grouped_cleaning、全量回归；所有随机/differential 测试结果、实际执行命令、失败/跳过计数与限制。若替换额外 graph 算法，增加独立 masks/coverage/ERS/random DAG 差分，不能仅依赖最终订单测试。

## 8. 性能实验及门槛

建议 `benchmarks/native_graph_certification.py`：以 1.12 固定基线、1.13 native 和同一构建 reference path（用于隔离 raw algorithm）对比。真实成功物理 COMMIT，采用固定模型/语义计划桩，初始化成本单列。1.12 baseline 与 1.13 native 独立匹配业务状态和 metadata size；reference/native 随机轮换或交错，不能在同一证书差分模式下测生产速度。保留慢样本及 timeout/拒绝；10/100/1000 external rows，目标进一步 5000/10000（仍服从原 frame/图限制，G0 build 可很慢，报告可达规模与实际 setup，不为了 benchmark 改 correctness 限制）。负载包括：guarded 通过、C1-only、无变化、guard FALSE、two-round repair；至少一组多 SQL 重读同表（1/4/16）与 PWS 0/1/10 intents，另有 fanout 2/8/32 或 binding 1/8/32 microbench 若资源允许。不要把不同成功/拒绝结果比为加速比。相同记录数量、columns、schema、plan、output、实际 SQL rows；报告 metadata history 字节及关系统计。

10/100 行至少 5 正式样本；1000 行至少 10（建议 20，1 warmup 分开），fresh catalog 和 retained-history growth 两个模式；报告 median/p95/max 及每次样本。配置 PG16.6、jit/work_mem/autovacuum/shared_buffers、ANALYZE 策略，必要时隔离 JIT/plan effect。12A 原始慢样本 `certification_ms=817.760` 需要 profile（auto_explain ANALYZE BUFFERS，诊断与正式计时分开），不是默认把所有变化归咎 JSONB。重复实验保存计划。缺少的 12A only-preflight 对照可以另列，不是本轮原生算法加速比分母。

计时边界（每次尝试，所有模式）：committable / exact lineage / authority prelock / runtime load / historical group / historical predicate / graph index / lock acquire & catalog / locked frame scan / current index / current match & predicate / row exact comparison / certificate assembly / semantic guards & paths / actual DML / receipt insert / physical COMMIT/ROLLBACK / client total。分开 phase 独立计时与累计时长，避免重复统计；记录 SPI calls per phase 及实际读取 rows、runtime allocated/peak proxy、证书 bytes、raw cells/row occurrences/total current occurrences。以另一个连接的真实 writer wait / pg_locks 或客户端外部时间界定持锁释放；若仍使用 all_locks_acquired_to_receipt + COMMIT，标为 proxy，明确 receipt insert/network 缺口。统计 setup 和最终提交次数，业务 model/plan calls；不能隐瞒初始成本。记录 read-only RR refresh separate cost（不计业务锁）。

暂定目标（非保证）：
- 正确性为硬门槛：520 旧测试 + B01–B12，无未解释 native/reference 差异，无丢失真实读/写证据；C1/C2 direct commit 能力与 12A prelock intact。
- 1000 行 guarded direct：raw certificate 计算（包含历史准备+锁后 native 认证与输出）相对同构 reference 有可重复改善；目标中位数降低 >=30%，锁后 raw 认证中位数 <=50 ms，p95 <=200 ms；持锁代理 median <=150 ms、p95 <=500 ms；client total median <=400 ms，p95 <=1 s。历史 preparation cost 必须纳入总时间，不得仅移动工作伪称总计算优化。以匹配对照和统计样本为准，未达到报告实际瓶颈及下一步。
- 10/100 行不出现可重复 >20% 总耗时退化；runtime loader SPI 数与 N/E/R 无逐项增长（允许按批量大小/查询种类增长）；报告实际次数，不能仅用源码声称。大规模内存开销可解释，且无超限绕过。若额外模块优化收益不足保留现有实现。
- 如尾部慢路径尚存，用 profile 定位；不能直接删校验、截断数据、改 lock、降低隔离、伪造测试桩输出或缩小读集来过门槛。实验不等同一般 CC 吞吐结论。

## 9. 交付与评审

修改 `native/Makefile`、extension control/1.12->1.13 upgrade（优先无 DDL）、`native/final_commit.c/.h`、必要 `graph_generations.c` RR 入口、新 runtime/certification C 模块；保留 semantic_commit 原语义路径和 12A witness，除非实际差分验证后明确替换。新增 `tests/test_native_graph_certification.py`（私有 C tests 如需）、`benchmarks/native_graph_certification.py`、`docs/BranchLab_12B_Implementation_Report.md`、`docs/BranchLab_12B_Benchmark.json`、`docs/BranchLab_12B_Profile.json`（或计划文件）、本规范、README/native README。提交在 semantic-cc，基线为祖先，报告 commit IDs、实际 PostgreSQL 版本、测试命令、采样与设置、性能未达标/未实现项。不要承诺未运行的实验或把性能 target 当已测结果。

本轮完成标准：通用调用内 runtime + 真实 native raw certification + 可靠同帧差分 + 锁后业务安全 + 完整回归和实际性能数据。全图持久化结构保持不变；下一阶段 12C 优先依据结果决定增量版本检测、逻辑范围维护与局部图更新。C1/C2/C3 科学机制和联合充分性/兼容并发协议正确性假设保持不变，本任务不替代一般形式化正确性证明或 OCC/2PL 正式实验。
