# BranchLab 工程任务 06：C2 语义依赖图 G₂ 重构与合取门控

版本 1.0｜2026-12-10｜实施规范

## 0. 基线、目标与边界

- 仓库：<https://github.com/chendaydaychen/branchlab/tree/semantic-cc>；已审查基线 `713b098f1320eefea172763af5bdf4c5308e31c7`（任务 05 报告），实现提交 `2af6b61881c1d85275556c1555698722d8a35d3c`。开工确认 HEAD、分支、工作树和基线祖先关系，保留用户已有改动。
- 继续本机 WSL、PostgreSQL 16.6、C/PGXS/SPI，Python 仅负责薄客户端、测试与示例。不要使用 node1，不修改 PostgreSQL 内核，不重写旧版 BranchLab。
- 阅读任务 01–05 规范、实现报告及 `native/README.md`。重点检查 `native/core_graph.c/.h`、`native/semantic_nodes.c/.h`、`native/effective_sets.c/.h`、`native/branchlab_g0.c`、`native/branchlab_g0--1.2--1.3.sql`、`branchlab/physical_graph.py`、`examples/semantic_nodes.py` 和对应测试。以实际接口/schema 为准。
- 本任务完成 C2 的图操作：将已经安装的不可变 SVN 插入 G1 有效物理传播路径，替换其直接失效传播能力；保留全部未覆盖路径及非物理依赖；建立覆盖索引、数据→SVN 反向索引及确定性路由/门控接口。无需再次调用 LLM。
- 本阶段只建立静态 G2 和纯门控判断，不做真实版本检测、当前数据读取、验证状态缓存、失效调度、图外用途识别、局部重执行、重新绑定、私有写集、版本修复、OCC 或提交协议。C3 的任务 07–10 才使用 G2 处理真实并发变化。规则语义正确且充分仍是研究假设，不把结构验证、历史 TRUE 或实验帧等价为正确性证明。

## 1. 逻辑定义：路径分区而非节点删除

G0 为原始执行历史；G1 为任务 04 冻结的核心依赖投影；任务 05 的 SVN 已在冻结 G1 上完成精确历史绑定。本任务新增独立、不可变的 G2 语义覆盖层，复用三者，不修改任何原节点、原边、逻辑读取、写记录、版本、有效位图或已安装 SVN 定义。

令 P1 为 G1 的全部有效物理首跳路径（不是 G0 READ 边集合，也不是不同 DataNode 的集合）。路径标识为 `(data_node_id, via_sql_id, edge_id, target_id, route_type)`，其中 DATA_FLOW 是 `MASKED_DATA_FLOW`；必要直接读为 `REQUIRED_READ`。使用图内 ID，所有引用必须属于同 graph。`producer_sql_id` 等 G1 元数据继续透传，不参与路径主键。

定义 `C(r) = {s | r ∈ s.covered_routes}`。若 `C(r)` 非空且 r 为 MASKED_DATA_FLOW，则 r 属于 Covered；否则 r 属于 Residual。`P1 = Covered ⊎ Residual`，两者不相交。有效 G2 路由：

- Residual 仍使用原 G1 的直接物理传播路径及类型。
- Covered 不再是直接物理失效路径，而是数据输入→SVN→受保护执行结果的条件传播关系。保留原路径身份作为来源/审计引用，但不能在 G2 的 direct routes 中同时出现。一个原路径可以由多个 SVN 共同覆盖。
- 同一 DataNode 在不同边、不同目标、不同 SQL 或不同读取义务中有不同路径。只屏蔽精确匹配的路径；不能因某个数据节点或执行节点拥有 SVN 就全局屏蔽它的其他传播路径。
- 多输入 SVN 以各个历史 DataNode 为输入，每个 SVN 到 protected result 只存在一个逻辑条件输出关系；不要为每个输入复制 SVN 本体。原路径与 SVN 的多对多映射描述哪些条件控制哪条路径，不代表每个映射都需要新建一个独立 SVN。
- G1 的 REQUIRED_READ、LOGICAL_READ（包括范围、存在性和插入约束）、OUTPUT、CONTROL、READ_OWN_WRITE、WRITE 全部保留，类型与端点不变。不能把历史 `via_sql_id` 当作数据失效后必须先触发 SQL 的传播边，不能恢复原 READ 广播旁路。若残余 REQUIRED_READ 真实需要到达 SQL，则仍直接到达该 SQL；其后续执行依赖由 C3 处理。
- G2 的 ERS_phys、ERS_logical、WS 与 G1 完全相同。本任务不因为规则成立而删除 ERS 中的数据，不提前缩减逻辑读取，也不产生新的历史版本。C1 缩减检查范围，C2 放宽有效路径的失效条件。

## 2. 数据模型：稀疏语义覆盖层

推荐物理表示（表名可按现有工程风格调整）：

```text
semantic_graphs
    graph PK → semantic_plans(graph) ON DELETE CASCADE
    stats / immutable metadata

semantic_route_coverage
    graph
    data_node_id
    via_sql_id
    edge_id
    target_id
    svn_id
    PRIMARY KEY(graph, data_node_id, edge_id, svn_id)
    FK(graph, svn_id) → semantic_nodes(graph, svn_id) ON DELETE CASCADE
    FK(graph) → semantic_graphs(graph) ON DELETE CASCADE
```

仅记录 Covered 的映射。由于 edge_id 在同图确定 source、target 和 route type，复合主键可用 `(graph,data_node_id,edge_id,svn_id)`；仍要校验完整路径身份及端点。在存储层利用现有 G0 外键（若兼容），否则服务端强一致校验；禁止跨图引用。

索引建议：

- 主键前缀 `(graph,data_node_id,edge_id)`：覆盖路径查找与 changed historical DataNode→SVN 反向索引；同数据多个映射结果去重为 svn_id。
- `(graph,svn_id)`：查询一个 SVN 的全部覆盖路径；可附必要字段。

不必另建重复的 data→SVN 表；上述索引已可表达。一个 SVN 的所有绑定仍以原 `semantic_nodes.definition.bindings` 为权威，其输出目标以 `protected_result_id` 为权威。反向索引覆盖所有已声明且 AST 实际使用的绑定。不能只索引某个比较式的左操作数或只索引实际发生变化的那个绑定。

不要物化全量 G1 的 N×K 路径为持久行。Residual 通过 G1 的权威路由与稀疏覆盖索引做差集得到。G2 压缩描述可复用冻结的 universe/mask；明确标记原 G1 描述仅作为来源，不是 G2 直接路由。不要在 Python 实现生产图重构或依赖去重。

## 3. 确定性图重构算法

建议入口 `build_semantic_graph(graph)`，仅接收可信运行时的 graph，不接受客户端提供的覆盖路径、SVN ID 列表或图拓扑。要求拥有当前图、G0 已封存、G1 已冻结、任务 05 语义计划已安装（空计划也是已安装；未安装与空计划区分）。复用原 graph row lock、session owner/PID/backend_start 与现有权限规则。

```text
require sealed G0, frozen G1, installed immutable semantic plan
if G2 exists: return existing summary
read semantic_nodes once in stable svn_id order
for each SVN s:
    check protected_result and bindings refer to graph-local objects
    for each bound historical DataNode and exact route r:
        require r == corresponding covered_routes entry
        require r exists in G1 authoritative MASKED_DATA_FLOW paths
        require r.target_id == s.protected_result_id
        require r is effective in its frozen mask
        require binding data/version identity matches G0
        add (r,s.svn_id) to coverage mapping
    require nonempty, complete, deduplicated bindings/coverage and historical TRUE marker
validate all coverage before publishing any externally visible G2
compute statistics using G1 counts and distinct covered routes
publish G2 and coverage mapping atomically
```

所有已安装 SVN 定义来自任务 05 原生编译器；本阶段不重新调用 LLM，不重新分析语义、不再重复评估历史谓词，也不信任客户端自造的 compiled data。建议一次批量读取相关历史 DataNode 的 G1 路由并匹配覆盖，或使用集合式 SQL JOIN 与位图成员检查；不要每个绑定重复扫描整个 G1。复用 `bl_core_call("get_affected_routes", ...)` 或抽取共享 typed helper。若已有权威路由 API 对输入批量有限制，使用有界批次并去重，保持整个 build 原子，不通过修改用户可见限制规避验证。

规则重叠不是异常。只要两个 SVN 均覆盖同一路径，就保留两条映射，且 covered distinct count 只计该路径一次。遇到未知路线、已剪位置、跨图/错目标引用或不一致定义，拒绝构建而不是忽略；可使用管理员故障注入验证该防御，不能允许普通角色修改内部定义。

## 4. 对 C3 提供的权威路由与反向索引接口

沿用 `SELECT branchlab_g0.call(operation,payload::jsonb)`；所有 API 复用图所有权、锁和输入验证。建议操作（字段可适配，文档需明确实际契约）：

| operation | 输入（另加 graph） | 结果 |
|---|---|---|
| `build_semantic_graph` | 无 | 构建/幂等返回 G2 摘要 |
| `get_semantic_graph` | 无 | G2 压缩描述、SVN 引用、覆盖映射、残余路由表示、非物理依赖及统计 |
| `get_semantic_affected_routes` | `data_node_ids` | G2 的 direct_routes、guarded_routes、dedup affected_svn_ids |
| `get_affected_semantic_nodes` | `data_node_ids` | 受影响 SVN 列表及历史输入绑定（可用 SVN ID 查详情），按 SVN ID 去重 |
| `resolve_semantic_gates` | `data_node_ids`, `validation_results` | 纯门控判断：按有效路径给出状态和目标候选，不修改任何状态 |

所有查询要求已构建 G2。`data_node_ids` 是当前图已记录的历史 DataNode ID，不是当前数据库 tuple ID、行键或版本。空输入合法，重复 ID 去重，非法 ID/非 Data/跨图 ID 拒绝；保持与 G1 既有查询的输入语义一致。合法但不在物理 ERS 的数据可返回空路由；不因此忽略逻辑范围依赖。

G2 物理路由算法：

```text
P = G1.authoritative_physical_routes(distinct(historical_data_node_ids))
for each r in P:
    if r.type == MASKED_DATA_FLOW and coverage(r) is nonempty:
        guarded_routes += (r, sorted_distinct(required_svn_ids))
    else:
        direct_routes += r
affected_svn_ids = union(required_svn_ids over guarded_routes)
```

`direct_routes` 和 `guarded_routes` 中每条原路径只出现一次；后者包含 `route` 或完整原身份字段以及 `required_svn_ids`，不得作为直接失效边返回。多数据变化同时触发同一 SVN 时只返回一次 affected_svn_id；但各原路径仍各自保留。可使用原 G1 批量路由结果与一次 coverage 查询在 C 中合并，或等价的 indexed join。避免每条路径/每个 SVN 发一次 SPI 查询。所有输出确定性排序。`get_affected_semantic_nodes` 可复用同一索引直接查询；测试确认与 guarded routes 导出的并集一致。

G1 旧 `get_affected_routes`、`get_logical_routes` 和 `get_core_graph` 保持原语义，不能为了 G2 兼容性偷偷改变旧接口；G2 客户端文档明确禁止拿 G1 的旧直接路由作为 C2 生效后的失效传播入口。未来 C3 必须使用 G2 路由并单独合并逻辑及其他执行依赖。G2 的 `get_semantic_graph` 应说明如何获取/解析继承的逻辑与执行依赖；可嵌入引用而非全量副本。

## 5. 多规则合取门控（纯逻辑，不是运行时提交判定）

一个路径 r 的所有覆盖 SVN 是必须共同满足的条件，不能把它们当成任一成立即可通过的备选规则。令每个规则对同一验证轮次的一致输入帧返回 TRUE/FALSE/UNKNOWN；未提供结果为 UNCHECKED（不是已求值 UNKNOWN）。

```text
if r is residual: DIRECT
else if any required SVN has result FALSE: OPEN_FALSE
else if any required SVN has result UNKNOWN: OPEN_UNKNOWN
else if any required SVN result is missing: PENDING
else: BLOCKED   // every required SVN is TRUE, same validation round
```

优先顺序 FALSE > UNKNOWN > UNCHECKED > all TRUE，作为诊断约定；除 BLOCKED 之外均不能消除该候选失效路径。PENDING 表示待验证，不应提前宣布谓词失败。UNKNOWN 保守不能阻断，也不必等同于已证明业务不满足。这里 OPEN 仅表示本路径没有被成功保护，不表示业务结果一定无效或应立刻回滚。无规则的路径不因空集合的逻辑合取真值而被阻断。

`resolve_semantic_gates` 仅做确定性门控运算，不读取数据库当前值、不调用 SVN evaluator、不保存状态、不更新图。输入为一次模拟验证轮次的结果数组，例如 `[{"svn_id":1,"result":"TRUE"},{"svn_id":2,"result":"FALSE"}]`，仅接受属于本图且本次受影响的 SVN，拒绝重复 ID、非法 ID、未知状态和无关结果；缺失结果保留为 PENDING。可接受空结果数组。输出须标记 `input_source: supplied_results` / `authoritative_for_commit: false` 或等价明确标记。不要使用任务 05 的 historical TRUE 自动补齐结果，不接受客户端传入路径绕过 G2 索引。真实当前值的 SVN 求值仍可使用任务 05 `evaluate_semantic_node`，示例/测试可将其返回结果传入此纯函数，但这仍是实验帧，不是可信并发验证器。

输出建议含原直接路径、每条 guarded route 的 required SVN IDs、逐规则结果或缺失标志、gate_state、不同目标 ID 分类。若输出目标候选，采用保守聚合：至少一条 DIRECT/OPEN_FALSE/OPEN_UNKNOWN 路径则该目标存在未阻断路径；否则存在 PENDING 则为待验证；仅所有本次相关路径均 BLOCKED 才为本次物理路径全部阻断。不输出 `valid`/`invalid`/`commit_allowed` 等具有全局含义的状态；逻辑依赖、上游执行结果失效、未覆盖路径、写冲突等另行处理。目标可能同时有已阻断与未阻断路径，不能因其中一条通过就把目标归为全局有效。

重要：同一 SVN 可绑定多个数据项；当任一变化时，C3 需要以一致快照获取全部输入，不能只验证变化值而默认其余为历史值。同一轮多变化需先聚合 SVN，之后每个 SVN 至多求值一次（C3 实现）。本任务接口接受结果仅作纯逻辑测试，不证明不同结果来自同一快照或验证轮次；不缓存，不跨轮复用。后续 C3 才引入真实 epoch/snapshot 状态及复用条件。若 L1 重选 B，仍保留的 OUTPUT/CONTROL 会触发下游处理，不能用旧 A/X 固定绑定自动证明 L2 有效。

## 6. 生命周期、版本与保护

- `semantic_graphs` 每图至多一行，coverage 仅随 G2 build 发布一次；同一图同一计划重复 build 幂等。任务 05 已阻止替代 semantic plan，不引入额外可变计划编辑入口。空计划 build 产生 G2，所有 G1 物理路径均为 residual；不得将没有安装 plan 当成空计划。
- G0、G1、semantic_plans/nodes、ERS、mask、业务数据只读。G2 build 失败、物理事务/子事务回滚时，无部分目录、索引或 marker。跨 COMMIT 同会话可读，跨图/跨会话拒绝，普通角色不能直接修改内部表；release 级联清理。
- 推荐 1.3→1.4 SQL 升级脚本与新安装路径，保留旧版本链。升级不自动构建任何 G2，不修改已有历史/计划。按现有说明使用独立实验库，不能把新 binary + 旧 catalog 的升级测试称为旧 backend 热迁移。
- 后续局部修复需要新的派生版本/图。不要原地改 G2 或恢复已剪位。本阶段未解决 C1 旧客户端重复提交不同候选剪枝计划导致累计删除的限制，记录待办，禁止扩大其语义。

## 7. 贯穿服务器/物流示例与预期结果

复用 `examples/semantic_nodes.py` 的真实订单流程与任务 05 模型桩。G1 ERS_phys=7（A.price、A.memory、A.weight、X.id、X.max_weight、Y.id、Y.max_weight），WS=3，逻辑记录=4。以真实历史节点 ID 验证，不硬编码全局 ID。该特定案例每个有效数据项仅出现一条 MASKED_DATA_FLOW 路径，故 G1 物理路径=7；一般情况下 distinct data count 与 route count 不同。

| 原 G1 路径 | G2 路径 |
|---|---|
| A.price → L1 | S1: price ≤ 10000 |
| A.memory → L1 | S2: memory ≥ 64 |
| A.weight → L2 | S3: weight ≤ capacity |
| X.max_weight → L2 | 同一个 S3 |
| X.id → L2 | 原物理路径 |
| Y.id → L2 | 原物理路径 |
| Y.max_weight → L2 | 原物理路径 |

预期 4 条 distinct covered routes、4 条 coverage memberships、3 条 residual routes、3 个 SVN（4 个输入绑定，3 个逻辑条件输出）；ERS 仍为 7。全部逻辑及执行依赖保留。

- 输入 A.price，affected SVN={S1}，direct=[]；使用 price=9000 的 evaluator TRUE，门控 BLOCKED；12000 FALSE，OPEN_FALSE。未提供 S1 结果 PENDING。
- 输入 A.weight 与 X.max_weight，affected SVN={S3}，两条 guarded routes，一次 S3 求值；weight=20/capacity=30 均 BLOCKED；35/30 均 OPEN_FALSE；缺失 capacity 的 UNKNOWN 均 OPEN_UNKNOWN。
- 输入 A.brand 或 B.price，物理路由为空（示例已剪，且无其他读义务）；逻辑路径仍在，不宣称无任何冲突。
- 输入 A.weight 和 Y.max_weight，S3 TRUE 时，L2 仍有来自 Y.max_weight 的直接未阻断路径。
- 另建独立测试图（不能替换同图已安装计划），令同一 A.price→L1 路径被预算与总价两条规则共同覆盖；两条均 TRUE 才 BLOCKED，任一 FALSE/UNKNOWN/未检查均不阻断。相同 DataNode→其他消费者若未覆盖则直接保留。
- 使用未声明内部用途的 SQL 构造 REQUIRED_READ，验证即便同一数据的 LLM 传播路径被 SVN 覆盖，必要 Data→SQL 路径仍保留。

## 8. 验收测试（真实 PostgreSQL 16）

新增 `tests/test_semantic_graph.py` 或等效文件。普通角色 DSN 运行真实服务端测试，Python set/reference 仅作断言。至少覆盖：

| ID | 验收要求 |
|---|---|
| R01 | 未封存、未建 G1、未安装 plan 拒绝；已安装空 plan 构建成功且所有原路径直接保留；未 build 拒绝查询 |
| R02 | 真实订单案例 7/4/3/3 计数，准确覆盖身份；G0/G1/ERS/WS/masks/SVN/真实业务表完全不变 |
| R03 | 同一数据多个 SQL/消费者，仅覆盖精确路径；同一逻辑键不同历史版本不合并；无直接旁路 |
| R04 | 多输入 S3，任一输入变化均可查到，重复/批量数据变化时 SVN 去重、原路径不丢；跨 universe 不做非法位运算 |
| R05 | 同路径多 SVN：distinct route 与 membership 区别，所有 TRUE、任一 FALSE、UNKNOWN、未检查及组合的门控优先级 |
| R06 | residual 与 guarded 混合时不全局判定目标有效；无关规则不影响本次路径，历史 TRUE 不补缺失结果 |
| R07 | 所有 REQUIRED_READ、LOGICAL_READ、OUTPUT、CONTROL、READ_OWN_WRITE、WRITE 保留；同数据必要读旁路不是被覆盖的直接 DATA_FLOW 旁路 |
| R08 | 空/重复输入、已剪数据、未知/非 Data/跨图 ID、无关/重复 SVN 结果、非法状态/字段；失败不改状态 |
| R09 | build 幂等；物理/子事务回滚，受控故障注入失败零部分构建；内部损坏的 coverage/route 定义拒绝（管理员隔离测试） |
| R10 | 同会话跨 COMMIT，跨会话/图拒绝，普通角色 ACL、release 级联；旧 G1 路由/API 不改变 |
| R11 | 固定种子随机有效规则/覆盖组合，比较 G2 分区及反向索引和 Python reference；每个原路径恰好 direct 或 guarded，不遗漏、不重复；纯门控和 evaluator 组合测试 |
| R12 | 1.3→1.4 升级保留既有图/计划且不自动生成 G2、新库安装、全部旧 262 项测试及旧 grouped_cleaning 示例回归；报告实际 passed/failed/skipped |

若某路径无法通过当前受控 SQL 生产入口构造，记录限制，不能伪造生产 G0 来证明任意 SQL 支持。管理员故障注入仅用于验证保守拒绝与原子性。

## 9. 初步性能实验

提供 `benchmarks/semantic_graph.py` 或等效脚本；不要重复十万节点昂贵 G0 实验。建议 N=100/1000（可加 10000 视资源）、K=2/10/30、SVN 数 0/1/8/32（必要时 256）、每 SVN 1 或多个绑定、不同覆盖密度/重叠度；使用现有协议限额内的真实计划。控制未覆盖路径比例、同一数据多边命中、多个绑定命中同一 SVN；不把固定模型桩生成结果解释成 LLM 准确性。选若干组合即可，不必笛卡尔积穷举。

分别记录 G0、G1、SVN compile/install（可单次 setup observation），G2 首次 build（不能用幂等返回冒充；可回滚每次样本），G1/G2 单个及批量历史 ID 路由查询、反向索引查询、纯门控开销、覆盖表/索引空间及路径统计。尽可能使用同图/同输入作 G1 与 G2 查询比较，但两者输出语义不同，不能将其称为实际事务吞吐对照。分离 SPI/客户端往返/序列化/求值开销或明确计时包含哪些；至少 1 次 warm-up 和 5 次正式样本，保存原始样本、median/p95（注明小样本）、实际规模及环境。不要假定 G2 一定比 G1 查询更快；主要看稀疏覆盖开销与受影响 SVN 的准确定位。没有真实版本读取、模型调用、失效修复或提交率实验。性能结果不替代正确性验收。

## 10. 交付与下一步

建议独立 `native/semantic_graph.c/.h`，更新 Makefile/extension control、升级脚本、`branchlab/physical_graph.py` 薄封装、`native/README.md`。交付实际代码、测试、真实示例、benchmark 及原始结果；将本文纳入 `docs/BranchLab_06_Semantic_Dependency_Graph_Rewriting.md`，另交 `docs/BranchLab_06_Implementation_Report.md`，记录起止 commit、数据结构及接口、路径分区、门控语义、版本策略、测试命令和真实结果、性能与局限。增量提交 `semantic-cc`；不修改 main、旧协议或重写历史。若现有代码与假设冲突，保守实现并报告具体差异。

完成条件：对冻结 G1 和已安装 SVN，服务端无需模型生成即可构建唯一 G2；被覆盖物理路径不再直接传播，未覆盖及非物理路径完整保留，反向索引准确、重叠规则合取保守，G0/G1/ERS/业务数据不变，全部验收可复现。经研究方审查后进入任务 07：真实冲突检测与增量语义验证（从一致快照采集全部相关输入、处理行级版本与列级逻辑依赖的区别、范围/存在性依赖及验证轮次）。本任务不提前实现任务 07。
