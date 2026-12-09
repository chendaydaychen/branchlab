# BranchLab 工程任务 04：有效读集 ERS 与核心依赖图 G₁

版本 1.0｜2026-12-09｜实施规范

## 0. 基线与目标

- 仓库：<https://github.com/chendaydaychen/branchlab/tree/semantic-cc>；已审查基线 `3b7d326556e50e8cb37eab753b22887ab3808be1`（任务 03）。开工确认 HEAD、分支、工作树和基线祖先关系；保留用户改动。继续本机 WSL、PostgreSQL 16.6、C/PGXS/SPI，Python 为薄客户端与测试；不要使用 node1，不修改 PostgreSQL 内核。
- 阅读任务 01–03 的规范、实现报告和 `native/README.md`；重点查看 `native/branchlab_g0.c`、`native/effective_sets.c`、`native/pruning_rules.c`、`native/branchlab_g0--1.0--1.1.sql`、`branchlab/physical_graph.py` 及对应测试。确认真实 API 与 schema。
- 本任务完成 C1 的最后一步：从封存 G0 与任务 03 的有效掩码建立不可变的 G1 有效依赖投影，并构建事务级有效读集 ERS，提供确定性的有效传播路由查询。禁止将原始 READ 路径作为无条件失效传播路径。
- 不实现 C2 语义谓词、真实版本冲突检测、失效状态传播调度、局部重执行、版本修复、私有写集、最终 OCC 或可串行化证明。路由查询输入是已知的历史数据节点 ID，不自行比较数据库版本。
- 不重写现有 G0 和位图层，不为了性能结果绕过真实执行。任务 02 已发现的 G0 建图与持久索引开销仍是后续优化事项。

## 1. 必须区分执行依赖与有效传播依赖

G0 是完整历史；G1 是基于同一历史的有效冲突依赖投影。G0 的所有节点、原始边、执行记录、值、版本、读写记录保持不变。G1 可以复用节点 ID、边 ID、universe ID 和冻结后的位图，不必复制整个物理图，也不要为每个有效单元格与消费者创建独立持久边记录。

G1 的节点包括原 SQL/LLM 节点以及仍被引用的数据节点（含读写节点）。原 G0 中已剪数据仍可由历史接口访问。G1 必须明确表达以下不同关系，而不是返回一个让调用方自行猜测传播方式的 G0 快照：

| 类型 | 语义 |
|---|---|
| MASKED_DATA_FLOW | 以原 DATA_FLOW 边为单位，携带源 SQL、目标 LLM、universe、有效 mask 和 logical_reads；对某个变化 DataNode，只有其有效位为 1 才存在到该消费者的物理传播路由 |
| REQUIRED_READ | 未被 DATA_FLOW 剪枝覆盖的必要读取，保留 DataNode → SQL 的直接物理路由 |
| LOGICAL_READ | 所有原 SQL 的逻辑范围、存在性及约束记录，不依赖物理位图；保留源 SQL 及关联 DATA_FLOW 消费者 |
| OUTPUT、CONTROL、READ_OWN_WRITE | 原执行依赖，保留端点、类型及原边 ID；不把它们误当成外部数据版本依赖 |
| WRITE | 保留原 SQL → DataNode 的写入关系；不是外部读冲突根 |

禁止把普通原始 READ 边无条件复制到 G1 的物理传播拓扑，再沿源 SQL 的所有 DATA_FLOW 边广播。一个 d 变化时，MASKED_DATA_FLOW 的有效物理路由为 `(d, via_sql=Q, target=L, edge_id=e)`，仅在 d 属于 e 的有效集合时产生。可以将其实现为虚拟边/压缩路由；`via_sql` 是历史与重执行上下文引用，不表示必须立即使 Q 失效。

若一个真实 REQUIRED_READ 需要直接到达 SQL，则另有 `(d, via_sql=Q, target=Q, edge_id=原READ边)`。本任务只返回首跳/有效数据路由，不执行后续拓扑传播。未来若 SQL 的实际输出失效或被替换，应按执行结果依赖和语义条件处理，而非把数据变化和 SQL 输出变化混为同一事件。

## 2. 哪些 SQL 的原始 READ 可以不再作为直接传播路径？

当前 G0 只记录受控路径及显式上下文引用，没有通用的外部结果可见性追踪。不能仅凭某个 SQL 存在 DATA_FLOW 边就假定所有用途均被覆盖。采用保守的运行时声明（不是 LLM 规则）：

`build_core_graph(graph, internal_sql_ids=[...])`

调用方声明这些只读 SQL 的结果是任务内部暂定计算，所有相关消费者均通过已记录的 DATA_FLOW 路径使用，没有未追踪的外部结果、直接参数用途或其他需要精确原始读值的业务义务。受控服务器例子可明确声明 Q1/Q2；不允许声明写 SQL。空列表/省略是保守默认：所有 SQL 的原始 READ 均保留为 REQUIRED_READ。

服务端验证声明：ID 属于当前封存 G0、类型为 SQL、实际为只读（无 WRITE 边和非空写集）、至少存在一个 DATA_FLOW 消费者、全部 DATA_FLOW 已初始化，且不存在未覆盖的非 DATA_FLOW 出边（包括 READ_OWN_WRITE 等）。任何声明不满足结构条件则拒绝整次 build；未知业务用途不可声明。声明真实性属于受控运行时集成约定，结构检查不能证明没有图外用途。不要从模型输出接受该声明，不要声称任意 SQL 适用。

对被声明且结构合格的 SQL，数据项仅按每条有效 DATA_FLOW 掩码路由，不再建立原始 READ 的无条件直达路由。对未声明的 SQL、无消费者 SQL、直接结果/未知用途 SQL、写 SQL 的必要读取等，保留其所有原始 READ 为 REQUIRED_READ，同时保留已有有效 DATA_FLOW。写入约束读取、逻辑范围和自读写依赖不因剪枝被省略。

如果未来需要支持更多 SQL 用途，再由运行时补充可靠的用途元数据；不要在本阶段扩大适用范围。

## 3. ERS 数据模型与构建算法

定义 D_e 为每条 DATA_FLOW 边的当前有效 DataNode 集合，R_required 为 REQUIRED_READ 引用的全部 DataNode。有效物理读集为：

`ERS_phys(T) = union_{e in DATA_FLOW} D_e ∪ R_required`

逻辑读集 `ERS_logical(T)` 独立保存所有原 SQL 的逻辑依赖记录（包括没有消费者、空结果、写入约束），用 `(sql_node_id, logical_dependency_index)` 唯一标识具体记录，或按 SQL ID 分组保留完整原始数组；不得仅按表 ID 合并不同范围/谓词。保留 DATA_FLOW 的 logical_reads SQL 引用。对于逻辑依赖改变的有效首跳，保守路由到该 SQL 及其 DATA_FLOW 消费者，不受物理位图过滤；逻辑冲突的检测、语义放宽和必要身份/存在性验证留待后续。空物理 ERS 不等于无冲突。

写集 `WS(T)` 独立保留原 WRITE 数据节点引用及生产 SQL，不因为 ERS 剪枝而缩减。读到自身写入的数据节点如果属于有效读集，保留原 producer 与 READ_OWN_WRITE 关系；不得把它解释为已经可进行外部版本检查的读依赖。后续 C3 再决定外部读与本事务自产版本的验证方式。

以 DataNode ID 去重，不按逻辑键合并不同已读版本。可返回按 ID 数值升序的集合，以及逻辑键/版本信息的查询接口；同一物理节点被多个 SQL/LLM 使用只计一次，同一逻辑数据项的不同版本继续保留。不能直接 OR 不同 universe 的位图。

推荐算法：

```text
require sealed G0 and initialized effective layer for all DATA_FLOW edges
validate internal_sql_ids and graph metadata
for each universe u:
    U = empty_mask(u)
    for each DATA_FLOW e referencing u:
        U = union(U, effective_mask(e))
    add materialize(U) to ERS_phys  // once per universe
for each SQL q not declared eligible:
    add original READ node IDs of q to ERS_phys
    retain REQUIRED_READ routes for q
ERS_phys = sorted_distinct(ERS_phys)
ERS_logical = all original SQL logical dependency records
WS = all original WRITE relations
retain all OUTPUT/CONTROL/READ_OWN_WRITE and masked-flow descriptors
publish immutable G1 descriptor + ERS atomically
```

允许在 C 中维护有序 ID 合并或哈希集合，或使用批量参数化 SPI 查询完成去重；不得在 Python 实现核心并集。复用 `effective_sets.c` 的位图原语，避免逐 DataNode 发送 SPI 请求。建议抽取内部 typed 接口或使用现有 dispatcher；避免对每条边反复完整物化。对原始读取记录与 READ 边、universe/edge 源、位置映射进行必要一致性校验；异常应拒绝构建，不静默丢依赖。

## 4. 一致性与生命周期：冻结一次 G1

本阶段新增简单的服务端 G1 finalization 状态，不引入完整计划版本管理。可采用 `core_graphs`（graph 主键、已声明内部 SQL ID、ERS 及必要统计/描述）和按需辅助表；物理 schema 可调整。优先使用冻结后的掩码与已有索引表达路由，不重复持久化每个 d→L。G1 与 ERS 必须来自同一批冻结掩码，在同一物理 SQL 事务内原子发布。

- build 前要求 G0 已封存，所有 DATA_FLOW 的有效集合已初始化；无 DATA_FLOW 的图允许直接构建。空规则计划及未覆盖边视为保留全量。没有要求新接入真实 LLM。
- 复用现有 owner/PID/backend_start 及图行锁，确保 build 与集合修改互斥。build 后 `remove_from_edge`、`apply_pruning_plan`、`init_effective_sets` 等任何持久掩码修改/重建入口拒绝（包括空或 no-op 写操作）；纯查询、纯位图运算、只读 compile 保留。不能只在 Python guard 中限制。
- 对同一 canonical internal_sql_ids 重复 build 返回同一结果；不同声明拒绝，不能隐式覆盖。冻结随物理事务/子事务回滚；失败无半成品。release 级联清理，跨会话/跨图拒绝，普通角色不能直接修改内部表。
- build 前仍沿用任务 03 的“只接受同一轮计划”调用方约定。本阶段不解决已累计的不同候选计划；不能假称 G1 冻结机制已提供计划来源审计或语义正确性证明。未来 C3 的修复需要创建新派生版本或新图，不要就地恢复已剪位。
- 新增 SQL 对象应提供 1.1→1.2 增量升级和新安装路径，保留 1.0→1.1；不要破坏旧实验库。记录实际版本策略。已有 1.1 图的掩码和历史升级后不自动冻结、不自动剪枝。

## 5. 建议 API

沿用 `SELECT branchlab_g0.call(operation, payload::jsonb)`。graph 必填，C 服务端校验参数/归属；可按工程风格调整字段，但需文档明确。

| operation | 输入（另加 graph） | 输出 |
|---|---|---|
| `build_core_graph` | `internal_sql_ids`（可选，默认 []） | G1 构建状态、ERS 统计、保留直接读的 SQL 数等 |
| `get_core_graph` | 无 | G1 描述：SQL/LLM 节点引用、有效数据/写节点引用或可解析集合、MASKED_DATA_FLOW 描述、REQUIRED_READ 路由/引用、LOGICAL_READ 描述、其他执行依赖。不要将原始 READ 当作有效路径 |
| `get_effective_read_set` | 无 | `physical_data_nodes`、`logical_reads`（完整按 SQL 分组的记录）、`write_nodes`/写关系或独立写集字段、清晰计数 |
| `get_affected_routes` | `data_node_ids` | 对输入历史 DataNode ID 的物理首跳路由，含 data_node_id、via_sql_id、target_id、edge_id、route_type；合法但被剪数据可返回空；未知/非 Data/跨图拒绝 |
| `get_logical_routes` | `sql_node_ids` | 原 SQL 逻辑依赖记录及保守受影响的 SQL、DATA_FLOW 目标引用；仅路由查询，不检测范围是否改变 |

查询 API 要求 G1 已构建；返回确定性排序，重复输入去重，空输入合法。`get_affected_routes` 应批量查询 `set_positions`、`edge_effective_sets`（利用 `set_data_owner` 等索引）并检查位图成员；再合并 REQUIRED_READ。可以对命中的边解码 mask 一次，不需要全图逐节点遍历或为每个数据项逐次调用 SPI。不要接受新版本/当前值并声称已做冲突检测；这是旧 DataNode ID 到有效路由的查找。若 G1 使用压缩描述，在文档中给出如何解析以及哪个入口是权威传播接口。

统计必须区分：原始 READ 边引用数、原始不同读 DataNode 数、有效 DATA_FLOW 边引用数、ERS 不同物理 DataNode 数、逻辑依赖记录数、写集数。不同分母不可混用；不把依赖缩减称为实际冲突率或事务成功率提升。

## 6. 贯穿示例

使用真实 `examples/physical_dependency_graph.py`/`examples/pruning_rules.py` 的服务器与物流订单。Q1 原始十项：A/B 各 id、price、memory、weight、brand；Q2 原始四项：X/Y 各 id、max_weight。Q3 为插入订单，通常预读空订单表但保留范围与插入约束记录，产生三个 WRITE DataNode。

沿用任务 03 的两条规则，仅剪 Q1→L1 至 A.price/A.memory，Q1→L2 至 A.weight。Q2→L2 未覆盖，保留四项。由测试/运行时明确声明 Q1/Q2 的只读内部用途（不声明 Q3）。

预期（以实际节点内容验证，不硬编码全局 ID）：

- Q1 局部 union 为 `{A.price,A.memory,A.weight}`。
- 若订单表为空且无其他读，G0 不同物理读节点为 14，ERS_phys 为 7（不是 3）；WRITE 为 3。真实预读不为空时按额外 REQUIRED_READ 计算。
- `A.price`/`A.memory` 的直接有效 DATA_FLOW 路由仅到 L1；`A.weight` 仅到 L2；`A.brand` 和 `B.price` 无物理首跳（假定无其他读取义务）。`X.max_weight` 等 Q2 保留项到 L2。
- 原始 L1→L2 OUTPUT、L1→Q2 CONTROL、L1/L2→Q3 OUTPUT/CONTROL 与 Q3 WRITE 均保留。这不意味着 L2 一定不会受 L1 变化影响；首跳与传递影响不同。
- 所有 Q1/Q2/Q3 的逻辑依赖独立保留；订单 INSERT 仍是真实写入的任务 01 受控示例，不能当作已实现的私有写集或语义提交。
- 如果不声明 Q1 为内部用途，A.brand 等仍通过 REQUIRED_READ 到达 Q1，ERS 保守扩大。即使两条边都剪掉某项，也不能丢弃未覆盖的读取。

## 7. 验收测试

建议 `tests/test_core_graph.py`，使用真实 PostgreSQL 16 普通角色及既有 DSN；参考 Python set 仅用于断言。至少覆盖以下 12 组。

| ID | 必测内容 |
|---|---|
| G01 | 未封存/未初始化拒绝构建；无 DATA_FLOW 的封存图可以构建并保留必要读；未 build 拒绝查询 |
| G02 | 真实服务器例子，按上述物理读集/写集计数和实际数据标识验收；原 G0 快照、结果、规则位图不变 |
| G03 | A.price/memory、A.weight 的首跳区分；A.brand/B.price 无路由；未剪 Q2 全部保留；严禁原 READ 绕过有效掩码 |
| G04 | 同一 DataNode 多边、多 universe 读取，ERS 去重、路由仍各自保留；同一逻辑键不同版本不合并 |
| G05 | 无消费者 SQL、未声明/直接输出 SQL、写 SQL 预读和未覆盖用途保守保留；非法声明（写 SQL、未知/跨图、无消费者、其他出边）整次拒绝 |
| G06 | 空查询、空位图与空物理 ERS 仍保留所有逻辑范围；插入约束、范围/存在性引用不被物理剪枝；逻辑路由不受掩码过滤 |
| G07 | 保留 OUTPUT/CONTROL/WRITE/READ_OWN_WRITE 类型及端点；自读写保留 producer，不将写节点无条件算为外部读根 |
| G08 | 同声明 build 幂等；不同声明拒绝；finalize 后直接原生 remove/apply/init 均拒绝，不可绕过 Python；纯查询及纯集合运算不受影响 |
| G09 | build、冻结状态、ERS 和派生记录物理/子事务回滚；失败无部分状态；跨 COMMIT 同会话保留 |
| G10 | 跨图/跨会话、非法 DataNode/SQL ID、重复与空输入；普通角色 ACL；release 级联清理；原 G0 接口无回归 |
| G11 | 固定种子随机规则与不同目标边/SQL 数量，ERS 与 `union(all effective sets, required reads)` 参考结果一致；首跳与逐边成员参考一致 |
| G12 | 新库安装及 1.1→1.2（如采用该版本）升级保持旧 G0/掩码，原有 154 项测试完整回归，不将 skip 算作 pass；旧 grouped_cleaning 示例继续运行 |

若测试确实无法构造某个受控路径（例如同一 universe 中多版本），注明能力边界，用实际不同 SQL 的版本测试；禁止伪造生产 G0 宣称已支持任意 SQL。可由管理员做受控故障注入验证原子性，明确区别正常运行。

## 8. 初步性能与报告

提供轻量可重复 benchmark：N=100/1000/10000，K=2/10/30 或说明实际范围；分别记录 G0 构建、任务 02 初始化、任务 03 规则执行（可用固定桩）、G1/ERS 构建、已冻结 G1 物理路由查找（命中/未命中/多边命中/批量）、空间增量。控制保留比例、声明覆盖率、不同 SQL 数和输入批量；可对照原始 READ 全量路由的候选数量，但不要实现真实冲突检测冒充对照。

报告各阶段时间分开、median、样本数量与原始样本，说明 SPI/序列化/客户端往返是否计入。若重复 build 仅走幂等返回，不能用它代表首次构建时间；首次构建样本应在可回滚事务中或使用等价独立图。冻结后测量路由时不再修改掩码。区分 edge reference count、distinct DataNode count、logical count、route count；不声称语义冲突实际下降。记录图/映射持久化成本，不要求本阶段重做十万节点昂贵实验。

## 9. 交付

在 `semantic-cc` 增量提交代码、升级脚本（如需要）、原生测试、薄 Python API、真实示例、benchmark 与原始结果；更新 `native/README.md`；将本文放入 `docs/BranchLab_04_Effective_Read_Set_and_Core_Graph.md`，另交 `docs/BranchLab_04_Implementation_Report.md`。报告基线/结束 commit、文件/API、具体 G1 表示及路径语义、测试命令/结果、示例 ERS、测量及限制。不得擅自重写历史、推送 main 或修改旧发布协议。

完成条件：在受控、明确覆盖的内部 SQL 路径下，剪枝项不再进入有效物理读集或首跳；任何未覆盖或逻辑/写依赖均保守保留；G1 和 ERS 一致且冻结、G0 不变、验收通过。待研究方审查后再进入 C2（任务 05：原生语义验证节点）。
