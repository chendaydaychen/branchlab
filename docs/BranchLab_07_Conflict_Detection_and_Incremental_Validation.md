# BranchLab 工程任务 07：真实冲突检测与增量语义验证

版本 1.0｜2026-12-10｜实施规范

## 0. 基线与边界

仓库：<https://github.com/chendaydaychen/branchlab/tree/semantic-cc>。已审查基线 `9e38197caeff8ae85038d69d4a4985126fdaaed4`，任务 06，扩展 1.4，报告 318 项测试通过。开始前确认分支、HEAD、祖先关系和工作树；保留用户改动。继续本机 WSL、PostgreSQL 16.6、C/PGXS/SPI；不用 node1，不修改 PostgreSQL 内核，Python 仅作薄客户端、模型调用、测试和 benchmark。

阅读任务 01–06 规范/报告、`native/README.md`、`native/branchlab_g0.c`、`native/core_graph.c/.h`、`native/semantic_nodes.c/.h`、`native/semantic_graph.c/.h`、`native/effective_sets.c/.h`、`branchlab/physical_graph.py` 及测试。以实际 schema/API 为准。现有版本 `relfilenode:xmin:ctid` 是历史行版本观察标识，不是永久全局版本号，不是列版本。

本任务首次接入真实并发修改：获取一致的当前观察快照，检测原始物理读集的行版本变化，识别列值变化与不可验证数据，按 ERS 过滤，通过 G2 反向索引去重定位 SVN，读取全部输入、原生求值、执行合取门控，并独立检测逻辑范围。输出一份只读验证报告，供任务 08 消费。禁止将其作为提交授权；不实现全图失效传播、修复调度、动态重绑、版本修复、私有写集、最终 OCC/ACID 保证。不修改 G0/G1/G2/SVN/ERS/WS/mask 或业务数据，不重新调用 LLM。不提前重写图存储层。

## 1. 一致快照与调用契约（必须先实现）

首版采用 **同一后端中的新 REPEATABLE READ 物理事务** 作为一次验证轮次的观察边界，不引入自建 MVCC 或跨事务 snapshot cache。

1. Agent 原始执行、封存 G0、G1/SVN/G2 构建均已完成，并由原会话 COMMIT（现有内部图目录跨 COMMIT 同会话保留）；G0 已执行的实际 INSERT 仍保留原语义，此处不能将它解释成私有写集。实验用专用测试库。
2. 外部并发事务在独立 PostgreSQL 连接提交 UPDATE/INSERT/DELETE。验证调用仍由原 graph 所属后端发起，不转移 graph 所有权。
3. 可信运行时开始新 `BEGIN ISOLATION LEVEL REPEATABLE READ`（READ WRITE，因为现有入口需锁 graph 行；本操作不写业务数据），不执行其他业务 DML，发起一次服务端验证调用。通常它是本事务首个读取操作。验证结束 COMMIT 或 ROLLBACK，下一轮另开新事务。低层入口检查 isolation 与 G2 构建状态、角色/PID/backend_start/图锁；不接受 READ COMMITTED 假装多次 SPI 共享 snapshot。若实现支持更严格隔离，必须证明并测试，首版不要求。
4. 所有当前业务读（物理行、SVN 完整输入、逻辑范围）使用同一个 RR transaction snapshot。可复用 read-only SPI 读取及现有 session-user 权限切换 helper；禁止每表开独立事务、在 Python 逐项查询、用随时间变化的 RC snapshot、用历史值补齐当前输入。捕获 `pg_current_snapshot()::text` 和验证轮标识，返回 `snapshot_scope=repeatable_read_transaction`、`authoritative_for_commit=false`。同一 snapshot 字符串不能当作唯一轮次 ID；报告可用服务端生成 UUID 或明确由运行时生成的 opaque request ID（不作为可信证据）。不跨调用缓存任何 TRUE。
5. RR 可在调用前已固定 snapshot；服务端不声称能证明这是事务第一条语句或全局最新状态。调用方新事务及无业务 DML 是明确前置条件。测试既覆盖新事务，也覆盖已固定 snapshot 后并发提交的可见性差异；报告注明观察快照不是最终提交快照。验证完成到提交之间仍可能发生修改，本任务不解决。

建议 Python 提供薄 `validate_conflicts()`，由调用方显式管理事务；可另提供只接受 idle connection 的 helper，避免 psycopg implicit transaction 把调用变成旧快照。不得悄悄提交用户已有事务或在图历史未提交时自动提交。使用同一图所有权锁并按固定 OID 顺序锁源表 ACCESS SHARE 防并发 DDL；校验实际表 OID、注册 PK、schema signature、支持范围及 session_user SELECT 权限，复用任务 01 关系校验逻辑，不以扩展 owner 权限读取用户无权访问的业务数据。DROP/重建、schema 改变、权限撤销、不受支持表等必须明确拒绝验证或给出不可验证报告，禁止将错误当作空结果/无冲突；系统错误（取消/OOM/真正 SPI 错误）正常抛出，不 catch-all。

## 2. Physical Conflict Detector

### 2.1 输入与当前观察帧

从 G0 原始 READ 边和 SQL read_dependencies 提取全部真实历史 DataNode（而不是从剪枝后的 ERS 开始，以便统计 C1 前后的差异）。去重 DataNode ID，保留每个节点的全部 SQL/版本引用。历史行身份 `(table_id, full row_id)`，历史版本身份再加 `version_ref`；同一主键被不同 SQL 观察成不同版本不能合并历史记录。当前行可以按 `(table_id,row_id)` 仅读取一次，然后分别与全部历史版本比较。WRITE-only 节点不是读根；READ_OWN_WRITE/producer 非空节点单列为自产依赖，不当作外部版本已验证。

构建服务端 `CurrentObservationFrame`（本轮临时 C/PG memory context，不持久化）：

```text
(table_oid, full_pk_jsonb) -> {
  row_status: PRESENT | MISSING | UNVERIFIABLE,
  current_version_ref,
  current_row_jsonb / typed values
}
```

首版允许沿用 G0 受控全可见行扫描，每张相关注册表在该快照下批量读取一次，复用记录的 PK 生成和版本表达式 `pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text`；可改为批量 PK 查找并额外做逻辑范围扫描，但必须复用同一快照且说明扫描次数。使用安全 identifier quoting、参数化值，禁止从历史 statement/LLM 拼接任意 SQL。遵守原有行数/上下文限制，不截断；超限报错或明确不可验证。至少对源数值、布尔、文本（确定性可表示类型）支持精确历史/当前比较；JSONB 数值不得转 double。对时间、浮点、特殊类型、非有限值、编码/时区/表示变化等若无法证明保存表示可靠，保守标为不可验证，不通过 JSON 文本相似推断相等；列比较采用明确的 NULL、精确值和类型语义，JSONB 结构比较而非字符串比较，记录支持范围。完整 PK 的解析及等值语义必须与 G0 一致；不支持的 PK 类型或匹配歧义拒绝，不能随意挑一行。

### 2.2 行版本与列值变化

输出三个分开的集合：

- `version_changes` (DeltaV)：按历史行版本记录去重的历史/当前 token 差异、缺行或不可验证版本，保留其原 DataNode ID 引用。相同当前行对应多个历史版本时分别记录。版本相等不是跨长时间/DDL/xid wraparound 的永久证明；本任务只在受控实验边界记录观察结果。即便 token 相同，也不忽略可观察的值不一致；记录异常并保守处理。历史版本绝不更新。
- `changed_data_node_ids` (DeltaC)：原始外部读取中可比较且当前列值不同的 DataNode ID（包括已剪项）。行版本改变但值相同不产生列值变化；UPDATE 设置同值、更新非核心列或恢复历史值都应保留版本变化证据。NULL 比较明确区分 NULL 与非 NULL，不能把 SQL NULL 比较的 UNKNOWN 当相等。
- `unverifiable_data_node_ids` (U)：缺失行、无法可靠比较/取得值、版本身份异常等，单独记录理由。与 ERS 的交集必须进入保守未解决依赖，不能漏检。即使数值相同，也不凭同 PK 推断行身份、存在性或约束全部满足。

分别求 `effective_changed = DeltaC intersect ERS_phys`、`effective_unverifiable = U intersect ERS_phys`；`pruned_changed = DeltaC minus ERS_phys`。对有效自产读记录 `unresolved_own_reads`，不算外部无冲突。未覆盖 REQUIRED_READ、逻辑依赖、写入约束另行保留。行版本改变但有效值相同，可不触发本轮值传播；必须保留 `version_changes` 作为任务 10 重新验证/版本修复依据。这是 C1/C2 的值级依赖判定，不是已经通过传统版本 OCC。

不在 Python 构造核心集合；批量 C/SPI 查询历史节点、当前帧及 ERS，避免每列/每绑定一次 SPI 调用。确定性排序，统计分别使用不同历史行版本数、不同 DataNode 数、路由数，不混用分母。

## 3. Logical Dependency Validator

G0 的 `visible_relation_range` 记录实际 filter (JSONB containment)、numeric predicates 和 SQL result_ref。逻辑依赖不能简化为表内任意 UPDATE 都产生冲突，也不能被物理 ERS 或 SVN 默默删除。

针对当前已支持的只读 read 入口，在同一观察帧用与原受控查询**完全相同的 filter/predicates 匹配语义**求满足条件的完整 PK 集合。建议抽取现有安全谓词/PK 查询模板，不实现近似 Python 比较，不执行保存的自由 SQL 字符串。历史匹配 PK 来自保存的真实 result_ref（实际结果不是全扫描物理集）。分别计算：

```text
added_keys   = current_matching_keys - historical_matching_keys
removed_keys = historical_matching_keys - current_matching_keys
```

两集合均空 → `MEMBERSHIP_UNCHANGED`（只说明当前匹配主键集合不变，不是整个谓词读已验证/事务可提交）；非空 → `MEMBERSHIP_CHANGED`，记录新增/删除/进入/离开范围的差异，保留原 `(sql_id, logical_dependency_index)` 身份和 `get_logical_routes` 返回的保守首跳。空结果插入命中行也必须检测。对同 PK 删除重插等无法由当前主键集合识别的历史事件，不声称能恢复事件序列或保证行身份；保留已观察版本变化、物理不可验证及提交阶段义务。原全可见行扫描的未匹配行与其历史物理依赖仍按物理路径检查；范围 membership 仅限该受控查询的结果成员语义，不等于完整 executor predicate lock。

INSERT 的 `visible_relation_range` 与 `insert_constraint_existence` 单独返回 `UNRESOLVED_WRITE_DEPENDENCY`，原因是 G0 INSERT 已实际写入，`result_ref` 为插入结果而非历史范围查询结果，不能直接拿它作 pre-read membership 对照；保留原范围/约束、SQL/写集和 READ_OWN_WRITE 信息，禁止默认通过或将自己的插入当作外部 phantom。其他未知逻辑类型、不可验证关系、来源数据不完整返回 `UNVERIFIABLE` 或拒绝本轮。任何逻辑变更/未解决义务均不能被物理 BLOCKED 覆盖。后续任务定义约束验证、私有写集和最终 serializable 协议。

## 4. Incremental Semantic Validator

### 4.1 定位与去重

`trigger_ids = effective_changed union effective_unverifiable`。复用 G2 `get_semantic_affected_routes` 与 `get_affected_semantic_nodes`，查询权威 direct/guarded 分区及每条路径的 required_svn_ids；通过 `semantic_route_coverage` 的反向索引获得本轮 SVN union，每个 ID 至多求值一次。不能沿旧 G1 READ 路径再次传播，不扫描所有 SVN 作为常规增量方案。

### 4.2 完整输入与原生求值

对每个命中 SVN，取任务 05 immutable bindings 中的全部历史绑定（包括没有变化的输入）；从本轮 CurrentObservationFrame 按真实表 OID、完整 PK、列读取当前值及当前版本，验证类型/来源。两个 SQL/universe 的绑定也使用同一快照。精确 numeric 类型按任务 05 AST 和 Numeric 边界；任何缺失、NULL、超界、不支持或身份无法可靠绑定则 UNKNOWN，并记录具体原因，不回填历史数据。对因缺行/不可验证触发的路径，不得让可能无效的绑定通过；保留独立不可验证路径/义务。复用/抽取 `semantic_nodes.c` evaluator 内部接口，C 内部以可信帧调用，允许内部 JSON 转换作为首版兼容层，不允许将帧交给 Python 再提交 supplied API。对外调用不接受 data_node_ids/validation_results/values 作为真实检测证据。原任务 05/06 supplied 实验 API 保持原义，不当成当前数据库证据。

无变化且可可靠比较全部绑定的 SVN 不需要本轮重复计算；返回 `not_evaluated` 数量或 ID，而不是将其写成当前轮 TRUE。不存在跨轮缓存、epoch 状态持久化或借用上一轮结果。如果有另一绑定不可验证，它应进入 trigger_ids（有效绑定一定在 ERS 中），从而触发该 SVN。未来上游输出或数据绑定改变必须重新验证/重绑，本任务仅针对冻结 G2 固定绑定；不因旧 S3 TRUE 消除 L1→L2 输出/控制依赖。

每个实际求值 SVN 记录 `{svn_id, result, reason, binding_observations:[{name,data_node_id,table_id,row_id,column_id,historical_version_ref,current_version_ref,status,current_value?}]}`，全部绑定来自本轮帧；输出过大时显式拒绝或采用可控摘要/调试模式，不能截断必需证据。不得持久化用户业务数据副本、更新历史绑定或存储可跨轮复用的 TRUE。验证计数按 unique svn_id，不按触发路径计数。

### 4.3 门控

复用任务 06 的纯合取语义：对 trigger_ids 的 direct routes 原样返回；guarded routes 按其 required_svn_ids 使用本轮 native evaluator 实际结果，FALSE > UNKNOWN > UNCHECKED > all TRUE。所有必要规则 TRUE 才为 BLOCKED；其他状态 OPEN_FALSE/OPEN_UNKNOWN/PENDING；未覆盖为 DIRECT。当前完整轮次应为每个命中 SVN 取得 TRUE/FALSE/UNKNOWN，不人为制造 PENDING；如将来有尚未完成的轮次，不能视作 TRUE。若 G2 门控内部 API 返回 supplied_results 字样，外层真实报告必须明确区分来源，保留旧实验入口且不可把其 authority 标记改为 true。不可验证/逻辑/自产/写义务独立汇总，不由目标级 blocked 覆盖。

输出仅描述物理首跳和逻辑受影响入口，不直接标记 LLM/SQL 全局 Valid/Invalid，不执行传递传播、修复、提交。一个目标同时有 direct/open 与 blocked 时按保守优先级聚合，原全部路径保留供任务 08 使用。

## 5. 建议原生 API 与报告形状

沿用 `SELECT branchlab_g0.call('validate_conflicts', '{"graph":"..."}'::jsonb)`。要求已封存 G0、冻结 G1、安装 SVN plan（空 plan 允许）、构建 G2，校验权限/隔离级别。拒绝未知字段/外部指定结果。返回一次完整验证轮次的结构化报告，建议字段（实际名字可调整，文档说明）：

```text
{
  graph, validation_id, snapshot, snapshot_scope,
  input_source: "current_database_snapshot",
  authoritative_for_commit: false,
  version_changes: [...],
  changed_data_node_ids: [...],
  unverifiable_data_node_ids: [...],
  effective_changed_data_node_ids: [...],
  effective_unverifiable_data_node_ids: [...],
  pruned_changed_data_node_ids: [...],
  own_read_obligations: [...],
  logical_checks: [...],
  write_obligations: [...],
  affected_svn_ids: [...],
  semantic_results: [...],
  physical_routes: {direct_routes, guarded_routes, ...},
  logical_routes: [...],
  stats: {...}
}
```

统计至少区分原始不同历史读 DataNode、外部/自产读、历史行版本数、当前行数、version changes、changed/unverifiable、ERS 数、有效变化/不可验证、剪掉的变化、受影响/实际求值 SVN、TRUE/FALSE/UNKNOWN、各类物理路径、logical membership changes/未解决义务。缺行及未知不能被统计成无变化。`blocked_physical_target_ids` 不是全局有效节点；不得返回 commit_allowed、transaction_valid、repair_done。报告仅在本次观察快照下有意义，不持久化。

工程组织建议 `native/conflict_validation.c/.h` + C 现有 helper 抽取、Makefile/dispatcher、Python 薄 wrapper；尽量不新增持久表。可升级至 1.5，若无 DDL 可保留 1.4 schema 或空增量升级脚本，解释版本策略并测试旧库兼容，不自动改变 G2。图冻结、普通角色 ACL、release 语义保持不变。任何错误不留下部分状态；事务锁随结束释放。

## 6. 贯穿示例与预期

使用真实订单例子（14 原始读项、7 ERS、3 SVN、4 guarded/3 residual、4 逻辑依赖、3 写数据节点）。原 graph 的 Q3 INSERT 已实际执行，因此订单示例只演示物理/逻辑验证，不意味着完整事务可提交。每个场景在独立可复现图/测试数据上运行，或者明确当前状态和原历史基准；从第二连接真实提交并发修改，不把 supplied 值当真实数据。

| 并发修改 | 预期 |
|---|---|
| 仅 A.brand 修改 | 行版本改变；DeltaC 含 brand；ERS 排除；无受影响 SVN；查询 membership 不变 |
| A.price 8000→9000 | DeltaD 含 price；S1 一次 TRUE；对应路径 BLOCKED；历史版本变化保留 |
| A.price 8000→12000 | S1 FALSE；对应路径 OPEN_FALSE |
| A.memory 128→32 | S2 FALSE |
| A.weight 15→20，X.max_weight 30→25 | S3 只执行一次，读取两项真实当前值，TRUE |
| A.weight 15→35，X.max_weight 30→25 | S3 FALSE，两条对应路径 OPEN_FALSE |
| 仅 A.weight 改变，X 未改 | S3 仍从当前快照读取 X.max_weight，绝非历史回填 |
| S3 TRUE 且 Y.max_weight 改变 | L2 仍有 direct route，不能全局判有效 |
| A 删除或绑定行缺失 | 有效不可验证、SVN UNKNOWN、范围变化，不能阻断对应失效路径 |
| 向原空查询插入匹配行；或原有行跨 predicate 边界 | 新增/移除 PK，独立逻辑路由即使物理 ΔD 为空也保留 |
| UPDATE 赋同值 | 记录版本变化；无值变化传播（受控支持类型） |

预期统计是设计目标，不能预先当成实验结果。若 Q3 已写入使某些逻辑/写义务 unresolved，照实报告，不为了示例“全部通过”隐藏。

## 7. 验收测试（真实 PostgreSQL 16 双连接）

新增 `tests/test_conflict_validation.py` 或等价文件，沿用 `BRANCHLAB_G0_DSN` 普通角色。真实并发连接和 commit 为必需，Python set/Decimal 只能做参考断言。至少覆盖：

| ID | 验收要求 |
|---|---|
| V01 | 未建 G2/跨会话/跨图/错误隔离/非法外部输入拒绝；G0 建图与验证均由所属会话执行；新 RR 事务正常工作 |
| V02 | 无并发修改基线（外部只读图）；外部有效读无变化、无 SVN 求值；写/自产义务不默认通过 |
| V03 | 真实 UPDATE 非核心列、核心列、多个列、赋同值；行版本变化与 DeltaC/DeltaD 分离，C1 过滤正确 |
| V04 | S1/S2 TRUE/FALSE 边界；真实并发跨 SQL 两输入，S3 一次求值；一个输入未变也确实从当前快照取得 |
| V05 | 多规则覆盖、同一数据多消费者/SQL、残余 direct 与 guarded 同时触发，合取门控不旁路；无关 SVN 不求值 |
| V06 | DELETE、PK 改变、NULL/超界/不支持值、复合 PK；不可验证及 UNKNOWN 不丢失，不以历史补齐 |
| V07 | 同逻辑键不同历史版本真实读取，当前行只需一次观察，分别比较历史 ID；保留全部版本变化证据 |
| V08 | filter containment/numeric predicates 完整语义；空查询新匹配行、删除、进出范围、非匹配行更新；membership 不变不产生伪范围变更，不能清除写约束 |
| V09 | 实际 INSERT 的逻辑/写义务、自产读取与 READ_OWN_WRITE 保守保留，禁止伪造私有写集；WS 与历史业务数据无额外修改 |
| V10 | 一致 snapshot：在验证 RR tx 固定 snapshot 后另一连接提交涉及两个表的同一物理事务，再验证仍观察旧帧；新 RR 观察新帧，不得混读；最好增加受控 barrier/故障注入覆盖验证进行中提交。说明测试能证明的范围；不能用 mock 冒充真实并发 |
| V11 | DROP/DDL/权限变化、未知类型/超限、故障/取消路径 fail closed；普通角色无权限绕过，错误后无部分状态；图/ERS/mask/SVN/G2/WS 及历史版本不变；跨 COMMIT 再验证不复用上一轮 TRUE |
| V12 | 全量旧 318 项回归、新增测试、旧 grouped_cleaning；若升级则验证新安装与旧 G2 原样升级。报告真实 passed/failed/skipped，不将跳过计为通过 |

对可构造的随机双连接小图，用参考集合与 Decimal 判断验证结果交叉检查；不得为了测试伪造真实版本或在 production 代码注入 supplied 结果。对于不支持场景，明确保守行为，不声称覆盖任意 SQL 或全部 PG 类型。

## 8. 初步性能实验

轻量真实 benchmark，建议 N=100/1000/10000，K=2/10/30 或报告实际可行范围；独立改变有效比例、变更行/列比例、SVN 数量、受影响 SVN 比例。重点比较无更新、非核心更新、少量核心更新、多个输入命中同一 SVN、高变更比例、范围变更。独立记录 G0/G1/G2 setup、真实外部更新成本、本轮当前帧采集、版本/列比较、ERS 过滤、反向定位、实际 SVN 求值、门控、逻辑 membership 检查、端到端 validation。若内部阶段计时无法无侵入测量，明确实际可测边界，不用总耗时冒充纯 AST/索引时间。

可以构造同一真实快照、相同完整输入下的全量 SVN 求值对照，用于证明增量验证次数和组件成本差异；全量方案不需要进入生产路径，且不能比较不同快照/不同真实结果。传统物理版本全量检查的冲突候选数可作参考，不能称为已完成公平传统 OCC 对照或事务吞吐实验。保持 N、保留规则、写入数、快照及输出语义一致；区分 row version count / cell count / affected SVN count。每组 warm-up + 至少 5 次正式样本，记录环境、原始样本、median/p95、SPI/序列化/往返是否计入，明确样本不足；每次验证使用独立新 RR tx，不缓存 TRUE；对照若未实现如实说明。无须重跑昂贵十万节点实验。不把测试桩或人为规则的覆盖率当作真实 LLM 质量。

## 9. 交付

在 `semantic-cc` 提交增量代码、测试、真实双连接示例、benchmark 和原始结果；更新 `native/README.md`。将本文保存 `docs/BranchLab_07_Conflict_Detection_and_Incremental_Validation.md`，另交 `docs/BranchLab_07_Implementation_Report.md`，记录基线/交付 SHA、实现文件/API、快照与权限契约、类型和 PK 支持边界、实际示例（含版本变化与逻辑检查）、测试命令与结果、测量与限制、未解决事项。保留旧实验库和 Git 历史，不推送 main，不修改旧版发布协议。遇到实际代码与规范冲突采用保守行为并报告，不无声扩大机制。

完成条件：真实独立事务提交后，原 graph 会话能够在单一一致观察快照下确定性检测物理/逻辑变化，按 ERS 排除非核心值变化、去重定位并原生求值全部命中 SVN，得到权威来源的路径级验证报告；原历史与业务数据不变，不可验证和写义务保留。经审查后进入任务 08 条件化失效传播。任务 07 不宣布实现了传统 ACID/OCC 提交。
