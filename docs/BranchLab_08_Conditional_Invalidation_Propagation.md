# BranchLab 工程任务 08：条件化失效传播与局部修复候选生成

版本 1.0｜2026-12-10｜实施规范

## 0. 基线和范围

- 仓库：<https://github.com/chendaydaychen/branchlab/tree/semantic-cc>；已审查基线 `5edfb540bff9801fa5ccc2f0153e5d88991dd08b`（任务 07）。开工确认分支、HEAD、祖先关系、工作树，保留用户改动。
- 沿用 WSL、本地 PostgreSQL 16.6、C/PGXS/SPI；Python 仅为薄客户端、模型适配和测试。无需 node1，不改 PostgreSQL 内核。阅读任务 01–07 规范、报告和 `native/README.md`；重点查看 `native/conflict_validation.c/.h`、`native/semantic_graph.c/.h`、`native/core_graph.c/.h`、`native/branchlab_g0.c`、`native/execution_helpers.h`、`branchlab/physical_graph.py`、任务 07 测试与示例。使用真实字段、接口和历史语义，不凭文档推测。
- 实现 C3 的第二步：由任务 07 本轮可信验证证据生成 SQL/LLM 节点的 Valid/Pending/Invalid 状态，沿必要执行依赖确定性传播 Pending，记录原因，生成有依赖约束的修复候选及就绪集合。重点是避免无条件地把所有后继判定为 Invalid；不是声称 Pending 已经可以复用。
- 不实现局部重执行、动态 SVN 重绑定、私有写集、图/版本更新、跨轮状态复用、最终 OCC 或提交授权。任务 09 必须在真正重执行业务写操作前引入暂存写集，现有真实 INSERT 不能被当作未提交写入。本阶段不重放、修改、删除或补偿任何业务写入。
- 不重写 G0/G1/G2、版本扫描、位图及 AST。已有全扫描、JSONB、SPI、图存储瓶颈延续优化清单。研究假设仍为语义规则正确充分；本阶段状态不是可串行化证明。

## 1. 可信调用边界

建议新增 `SELECT branchlab_g0.call('propagate_invalidations', payload::jsonb)`，payload 仅包含 graph。复用已有 graph owner/PID/backend_start 和行锁、显式 READ WRITE REPEATABLE READ、G2 已提交等任务 07 前置条件。C 服务端在同一调用内执行一次 `bl_validate_conflicts`（或抽取等价内部 typed helper），消费其真实报告，再完成传播。不要由 Python 调用后把可篡改 JSON 作为可信输入传回；拒绝外部 supplied results、报告、validation_id、状态、节点、快照、修复列表等参数。任务 07 的 `validate_conflicts` 旧入口及实验 supplied 门控语义不变。

只在一次调用内保存临时状态和邻接表，返回报告复用该次验证 UUID/snapshot；没有持久状态表、跨轮 TRUE、历史更新或恢复协议。允许显式固定了旧快照的 RR，继承 task07 限制（调用方应新开 RR 且没有业务 DML）；观察不是最终提交证据。源读取仍使用 session_user 权限，系统异常正常失败，禁止把异常转成无失效。不能通过 propagation 入口绕过任务 07 的限制。图和业务数据不可变。

## 2. 状态与原因模型

仅 SQL/LLM 执行实例有执行状态；DataNode 作为历史观察/路由身份，SVN 保留本轮 TRUE/FALSE/UNKNOWN/未执行结果，不与执行状态混用。每个 SQL/LLM 初始 VALID；INVALID 表示有直接证据需修复或重新验证，未断言输出必然错误或必须调用 LLM；PENDING 表示上游或本轮门控尚未解除，不能直接复用也不进入立即重执行集合。优先级 `INVALID > PENDING > VALID`。本轮单调提升，不在本阶段执行 Pending→Valid 或 Invalid→Valid；任务 09 基于新输出与新绑定重新判定。新轮从头初始化，不沿用上轮状态。

每个节点保存 direct_reasons、pending_reasons（直接前驱/门控原因）、blocked_by_predecessor_ids（所有当前 non-VALID 的直接执行前驱，去重）、state。即使节点已 INVALID 也保留上游阻塞与原因。不要为每个节点存储所有祖先路径（可能指数增长），保留直接前驱引用即可追溯。原因携带稳定身份（data_node_id、via_sql_id、edge_id、target_id、gate state、svn IDs 或 sql_id/logical_dependency_index、producer ID 等）；按确定性顺序去重，不能仅按 target 合并而丢失独立证据。可将原因索引到原 validation report，避免复制大段值/谓词。

### 2.1 物理首跳的种子

只消费本轮 G2 `physical_routes`，不得重新将 G1 原始物理路径或 G0 READ 广播混入。

| 证据 | 状态/处理 |
| --- | --- |
| direct_routes（MASKED_DATA_FLOW 残余或 REQUIRED_READ） | target INVALID，记录 DIRECT_PHYSICAL 或 UNVERIFIABLE_PHYSICAL（依据 trigger_ids / effective U） |
| guarded BLOCKED | 不提升状态，保留该路径通过证据；不能清除其他原因 |
| guarded OPEN_FALSE / OPEN_UNKNOWN | target INVALID，记录相应 gate/规则/路径；UNKNOWN 表示需要保守处理，不宣称业务谓词为假 |
| guarded PENDING | target PENDING，记录缺失门控；不能当作已通过。任务 07 正常完整可信轮不应产生 PENDING；若真实内部报告有缺失，应保守待定并显式记录，不能伪造 TRUE |
| 被 C1 剪掉且无其他有效路径的数据、仅行版本变化但可比较有效列不变 | 不产生物理种子；保留版本证据 |

检查 effective_changed/effective_unverifiable 的覆盖路由完整性，异常拒绝或明确 unresolved 阻塞；尤其不能让有效 U 被误归 VALID（正常任务 07 对其 guarded evaluator 返回 UNKNOWN）。同一节点多个来源独立保留；同一数据跨多个历史版本/边不能仅以 PK 合并。由任务 07 门控结果得到的是本次物理首跳，不是最终节点状态；不能直接使用 `blocked_physical_target_ids` 作为 Valid 集合。via_sql 只是上下文，A.price→L1 的开放物理路径不自动把 Q1 判成 Invalid。若 Q1 另有 REQUIRED_READ/逻辑变化，才独立作为种子。任务 09 可以为 L1 修复刷新历史 SQL 输入，此时 Q1 并非必须先被本轮标记 Invalid。

### 2.2 逻辑种子、自产及写义务

逐条检查任务 07 `logical_checks`（sql_id, logical_dependency_index）与 `logical_routes` 对应关系。

- MEMBERSHIP_UNCHANGED：不产生逻辑种子；并不证明其他条件。
- MEMBERSHIP_CHANGED：源 SQL INVALID（LOGICAL_MEMBERSHIP_CHANGED），记录 added/removed key 证据或报告引用。其 LOGICAL_DATA_FLOW 消费者作为该 SQL 结果的直接依赖待定，即至少 PENDING，等刷新 SQL 结果后重新判定。如果消费者有自己的物理 Invalid 则仍为 Invalid。本版明确选择先修复查询再判断消费者，而非把范围变化无条件扩展成所有消费者 Invalid。不得忽略逻辑路径、不得用 SVN 阻断；空物理掩码/空原查询结果也仍传播。使用实际 LOGICAL_READ_SQL/LOGICAL_DATA_FLOW 身份及 DATA_FLOW 邻接实现，避免同一原因重复膨胀。
- UNVERIFIABLE（非写逻辑依赖）：源 SQL INVALID（LOGICAL_UNVERIFIABLE），后继待定，保留诊断；不能当作成员不变。
- UNRESOLVED_WRITE_DEPENDENCY：原样保留独立 unresolved obligation，不单凭该状态产生 Invalid 或 Pending。现有每个实际 INSERT 固有两条未解决逻辑记录；若仍有独立物理或上游失效，正常标记其状态。任务 07 `logical_routes` 含这些写 SQL 的路由，必须按具体 logical_checks 状态过滤种子，不能把全部 logical_routes 无条件标为失效。
- `own_read_obligations`、`write_obligations` 全部独立透传，不把自产读当外部已验证数据。单纯存在义务不触发执行状态，但需要展示/计数，不能因所有节点 VALID 或候选空就断言事务可提交。若 producer 失效或待定，沿真实自产依赖传播 Pending（见下节）；本阶段不解决其外部写可见性、冲突或补偿。

## 3. 构建执行结果依赖 DAG

物理数据变化已由 G2 门控处理；接下来传播的是 **执行结果尚未修复所带来的不确定性**，不是重新传播原始 DataNode 版本变化。基于 G1/G2 继承依赖和 G0 真实端点，构造执行节点之间的邻接表。可以一次或少量批量 SPI 获取节点、依赖及自产关联，在 C 中构造 DAG。不要逐节点 SPI，不复制完整数据图。

| 边种类 | 投影到执行依赖 DAG |
| --- | --- |
| OUTPUT | 直接 src execution→dst execution，保留边 ID |
| CONTROL | 同上；上游结果可能改变下游参数、分支或节点是否存在 |
| 原 DATA_FLOW | SQL→LLM 的执行结果依赖，保留 edge ID，包括物理 mask 全零的边；这是 SQL 本身已失效/待定之后的结果不确定传播，不是 DataNode→SQL→LLM 物理旁路 |
| LOGICAL_DATA_FLOW | 由原 DATA_FLOW 表达的 SQL 结果依赖；逻辑来源证据单独保留，不重复建同一边 |
| READ_OWN_WRITE | 当前真实 G0 是 Data→SQL，不是 SQL→SQL；通过该 DataNode 的 producer 和相应 WRITE 边投影 producer SQL→reader SQL，保留 data ID、WRITE edge ID、READ_OWN_WRITE edge ID |
| 自产 DataNode 的有效 G2 路由 | 若自产历史数据通过有效 MASKED_DATA_FLOW 到 LLM 或 REQUIRED_READ 到 SQL，将 producer SQL→consumer execution 作为执行依赖（带原 data/edge 身份）；不要将自产值误认为外部物理变化，不复用固定 SVN 消除 producer 未决影响 |
| 原始普通 READ、外部 WRITE-only data | 不作为独立执行依赖；普通 READ 的物理触发已在 task07 G2 路由中体现。WRITE 仅用于自产 provenance 和独立写义务 |

对自产关联使用真实 `body.producer` / WRITE edge / READ_OWN_WRITE / 权威有效路由或 G1 对应有效位图关系，精确图内校验；可批量使用已有接口，不能自行扩大到同表的所有消费者。保留 READ_OWN_WRITE 执行义务即使低层某条 DATA_FLOW mask 被剪；不要把一个自产 DataNode 的原始 READ 广播到无关 SQL。检查节点存在、类型、端点、producer 及边关系，所有执行依赖须为 DAG；现有正常 G0 按执行时间构造。用 Kahn/topological 或验证严格递增的合法节点 ID 后进行拓扑排序；发现环、坏端点等拒绝整轮，不能静默忽略。多边类型并存，状态传播可去重邻接，原因仍保留各边身份。空图和独立节点合法。

重要：现阶段的 SVN 只保护固定历史 DataNode→LLM 路径，不保护执行输出变化。即使 S3 对 A/X 的当前重量/承重 TRUE，当 L1 Invalid 或 Pending 时，L2 仍须 Pending，不能用旧 A/X 证明未来选择 B 时物流仍适用。上游 Q1 的实际查询结果尚未修复时同理。任务 09 才可用新的绑定/输出重新验证，或保守重执行。绝不将 SVN 旧 TRUE 当作 OUTPUT/CONTROL/DATA_FLOW 执行边的 gate。

## 4. 确定性传播与修复前沿

```text
report = trusted_validate_conflicts_once(graph)
DAG = load_execution_dependencies(graph)
validate_DAG_and_report(report, DAG)
for each execution node: state = VALID
for each physical seed or logical seed:
    state[target] = max(state[target], seed_state)
    append direct reason / gate pending reason
for u in topological_order(DAG):
    if state[u] == VALID: continue
    for each distinct execution dependency u -> v:
        append upstream reason to v (edge identity, u, state[u])
        add u to blocked_by_predecessor_ids[v]
        state[v] = max(state[v], PENDING)
invalid_ids = sorted(nodes with state INVALID)
pending_ids = sorted(nodes with state PENDING)
valid_ids   = sorted(nodes with state VALID)
ready_invalid_ids = invalid nodes without any non-VALID execution predecessor
blocked_invalid_ids = invalid_ids minus ready_invalid_ids
```

如果节点有自身未决 gate 或其他需要前置处理的原因，不能仅凭没有执行前驱就当作可重执行授权；`ready_invalid_ids` 定义为 **依赖排序前沿**，不是实际业务执行授权。输出独立 pending_without_execution_predecessor_ids（例如缺门控结果），不能漏掉这些节点。Invalid 即使被上游阻塞也不降级 Pending，修复时按依赖先后处理。Pending 不进入 ready_invalid，即使它的 SQL/LLM 类型较便宜；其是否重执行由任务 09 决定。

期望传播复杂度为 O(V+E)（拓扑与直接边处理；排序/装配、自产/G2 查询与验证成本另外计），不得枚举所有祖先到后继路径或逐轮反复扫描全图。可使用 C 结构数组、ID→index 哈希、邻接表；稳定输出按 node ID / edge ID 排序。状态可一次拓扑遍历计算，不需要额外通用调度引擎。每个有效传播边最多处理一次（原因装配可按稳定规则去重）；DAG 的每条边都是待定传播，不直接产生 downstream Invalid。

为性能对照可在同一可信验证种子、同一 DAG 上计算 eager closure：所有 Invalid 种子及其后继都进入立即失效闭包；若存在仅 Pending 的门控种子，独立记录/说明对照处理，正常完整轮无此项。该对照是无条件图传播策略，不是传统 OCC/2PL 实现，也不是实际重执行次数。不得以 `pending_count` 等价于实际节省的 LLM 次数。

## 5. 建议 API 与返回格式

`propagate_invalidations(graph)`：调用方在已提交 G2 后显式新开 RR；仅 graph 字段。Python 增加薄包装，所有传播核心在 native C。返回结构建议：

```json
{
  "graph": "...",
  "validation_id": "...",
  "snapshot": "...",
  "input_source": "current_database_snapshot",
  "authoritative_for_commit": false,
  "validation_report": {"...": "task07 full native report, same UUID/snapshot"},
  "node_states": [
    {"node_id": 101, "kind": "SQL", "state": "INVALID", "direct_reasons": [], "pending_reasons": [], "blocked_by_predecessor_ids": []}
  ],
  "invalid_node_ids": [],
  "pending_node_ids": [],
  "valid_node_ids": [],
  "ready_invalid_node_ids": [],
  "blocked_invalid_node_ids": [],
  "pending_without_execution_predecessor_ids": [],
  "unresolved_obligations": {"own_reads": [], "writes": [], "logical": []},
  "stats": {},
  "timings_ms": {}
}
```

例中 node_states 的原因/ID 只是形状示意，真实 INVALID 必须有直接原因。可用报告内引用代替复制 unresolved 数组，但必须可明确解析，不丢证据。无 `commit_allowed`、`transaction_valid`、`repair_done` 字段，无 persisted repair state。保留 task07 DeltaV/effective U/全部门控、逻辑检查及写/自产义务。统计区分 SQL/LLM 状态、直接种子、DAG 边、访问边、就绪/受阻 Invalid、eager closure 与 Pending 候选；报告体积设置明确上限（建议沿用 64 MiB 或公开合理组合上限），超限拒绝，不静默截断。原 task07 API 仍可单独调用，不能让旧报告成为新轮可信证据。

建议独立 `native/invalidation_propagation.c/.h`，新增 dispatcher 与版本 1.5→1.6（若无需 DDL，注释升级脚本即可），保留旧安装链、旧行为。只读报告无需持久表；若现有工程命名不同按风格适配并报告。所有系统错误、环/元数据异常按数据库事务错误正常退出；不修改历史/业务，也不主动 COMMIT/ROLLBACK 用户事务。

## 6. 贯穿案例与期望状态

使用 task07 真实服务器订单示例，先完成并提交 G0/G1/SVN/G2，再用第二连接更新后提交，在原 graph 会话新 RR 中调用 propagation。Q1/Q2 受控内部 SQL，实际 L1→Q2 CONTROL、L1→L2 OUTPUT、Q1/Q2→LLM DATA_FLOW、L1/L2→Q3 OUTPUT/CONTROL 等按真实快照确定。Q3 原 INSERT 已真实发生；每个场景独立建图，不重复/补偿写入。保留 Q3 写义务，状态只描述历史执行结果是否待修复。

| 并发变化 | 预期物理/逻辑种子 | 预期传播（按实际边验证） |
| --- | --- | --- |
| 无更新 / 仅 A.brand / 同值 UPDATE | 无 | 全执行节点 VALID；写义务仍未解决；版本证据按真实变化保留 |
| A.price=9000 | S1 TRUE，成员不变 | L1/L2 等均 VALID；不可断言可提交 |
| A.price=12000 | S1 FALSE→L1 INVALID；Q1 范围成员改变→Q1 INVALID | Q2/L2/Q3 PENDING（若无独立种子）；Q1 为先处理前沿，L1 虽 INVALID 但受 Q1 阻塞 |
| A.memory=32 | S2 FALSE、Q1 范围变更 | 同上 |
| A.weight=20, X.capacity=25 | S3 TRUE | 若无独立逻辑/残余变化则 VALID |
| A.weight=35, X.capacity=25 | S3 FALSE→L2 INVALID | Q3 PENDING；Q1/Q2/L1 不因 via_sql 自动失效（若无独立种子） |
| A.weight=20, Y.capacity 改变 | S3 TRUE + residual L2 INVALID | L2 INVALID，Q3 PENDING，不能被 S3 TRUE 清除 |
| DELETE A | 缺行使相关 SVN UNKNOWN，范围变化 | Q1/L1/L2 可为 INVALID，其他受影响后继至少 PENDING；保留不可验证原因 |
| 插入匹配 Q1 的新行（原物理 DeltaC 为空） | Q1 逻辑 INVALID | L1 及后继至少 PENDING，不因空 DeltaC 遗漏 |

另建真实未过滤 Q1 的受控示例（price 上涨不改变范围），仅 S1 FALSE 导致 L1 INVALID，Q1 仍 VALID，L2 即使本轮 S3 为 TRUE 仍因 L1 OUTPUT 为 PENDING；用于隔离研究的条件传播。再建具有 L2 独立 residual/失败 SVN 的组合例，L1 与 L2 都 INVALID，L2 不因 upstream pending 被降级且不在 ready 前沿。真实自产写读图中 producer 受上游影响时 reader 至少 PENDING；无 producer 失效时独立 own/write 义务仍保留。

## 7. 验收测试（12 组）

建议 `tests/test_invalidation_propagation.py`，沿用普通角色 DSN 和真实第二连接提交；Python 参考 DAG 仅用于断言，禁止在 Python 实现生产传播。至少覆盖：

| ID | 内容 |
| --- | --- |
| I01 | 可信入口仅 graph、显式 RR/已提交 G2/owner 等 task07 前置条件；拒绝 supplied report/伪造状态；旧 validate_conflicts 不变 |
| I02 | 无变化、pruned-only、同值更新、全部受影响 SVN TRUE；全 VALID 与 unresolved write/own 义务共存；不授权提交 |
| I03 | 真实订单 price=12000/memory=32（过滤范围变化），price=9000，S3 TRUE/FALSE；精确初始种子和状态；via_sql 不自动 Invalid |
| I04 | 同目标 direct + BLOCKED、多规则 FALSE/UNKNOWN；U 保守、已剪变化无种子，多个直接原因不丢失；物理 BLOCKED 不覆盖逻辑/其他直接原因 |
| I05 | 链、分支、菱形、多父、多边类型、独立节点；跨多层 Pending；Invalid > Pending > Valid；原因稳定去重，不枚举所有路径 |
| I06 | 逻辑范围新增/删除/进出、空结果/空物理 mask、非写 UNVERIFIABLE；SQL INVALID、消费者 Pending、无物理旁路；写义务非种子 |
| I07 | OUTPUT、CONTROL、DATA_FLOW 与自产 READ_OWN_WRITE 投影真实端点；producer 待定/失效时后继待定；旧固定 S3 TRUE 不屏蔽上游结果不确定性 |
| I08 | invalid/pending/valid 完整互斥分区；ready 与 blocked invalid 分区，多层和多父阻塞；独立 Pending 与缺 gate 保守处理（真实可信轮一般无 PENDING gate，纯内部算法测试/故障注入可单列，不能暴露生产 supplied API） |
| I09 | 验证 UUID/snapshot 一致、同一调用不重复采集帧；真实固定 RR/并发更新，下一 RR 独立重算；不复用上一轮结果 |
| I10 | 图和业务不变、无新业务 DML、事务/子事务错误/取消后无部分状态、跨会话拒绝、ACL、release 不残留派生状态 |
| I11 | 固定种子生成可由真实 G0 入口构建的 DAG/剪枝/规则与外部更新，参考 topo/closure 对照；环/坏端点在受控管理员故障注入或内部单测中拒绝，标明不可自然构造的边界 |
| I12 | 1.6 新安装及 1.5→1.6 升级保留已构建图，原 360 项完整回归、旧 grouped_cleaning；实际报告 pass/fail/skip；不把跳过算通过 |

## 8. 性能与交付

新增轻量真实 benchmark：控制执行节点数、依赖边数、链/分支/菱形、受影响根比例与 SVN 覆盖率；同一可信 seed 和执行 DAG 比较 eager closure 与条件传播的即时 Invalid 数、Pending 数、ready Invalid 数、访问边数（不是实际重执行或 OCC 基线）。建议 1 次 warm-up + 5 次以上正式样本，新 RR 每轮，记录实际外部提交、验证耗时、邻接构建、拓扑传播、候选/报告装配、总客户端耗时、内存/报告大小；同轮阶段计时分开，不把 task07 全扫描成本误称传播成本。不要用 fake graph 替代真实图实验，不要求十万节点昂贵 G0；不从小样本声称吞吐、提交率或实际修复加速。

交付至 `semantic-cc`：代码、薄 Python API、扩展升级链、真实示例、测试、benchmark 原始数据、README；将本文放入 `docs/BranchLab_08_Conditional_Invalidation_Propagation.md`，另交 `docs/BranchLab_08_Implementation_Report.md`，列出实际基线/验收 commit、接口、状态与原因、实例/实验结果、测试命令、偏离和限制。不得擅自重写历史、推送 main 或修改旧发布协议。

完成条件：真实外部变更经 task07 在单一观察轮产生证据，C 服务端以 G2 路由与必要执行依赖完成保守、确定性传播，输出完整状态与有序修复候选；保留全部未解决义务及历史版本；原 G0/G1/G2/ERS/SVN/业务不变。经研究方审查再进入任务 09（局部重执行、真实暂存写集、绑定与派生图更新）。本任务不提前实现任务 09 或任务 10。
