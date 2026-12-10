# BranchLab 工程任务 05：原生语义验证节点（SVN）

版本 1.0｜2026-12-09｜实施规范

## 0. 基线、范围与目标

- 仓库：<https://github.com/chendaydaychen/branchlab/tree/semantic-cc>；已审查基线 `799a2d242846d3198a84052e90c06bf9efac99ee`（任务 04）。开工确认分支、HEAD、工作树及基线祖先关系，保留用户改动。
- 继续本机 WSL、PostgreSQL 16.6、C/PGXS/SPI，Python 仅做模型调用、薄客户端、测试与实验；不用 node1，不改 PostgreSQL 内核。
- 阅读任务 01–04 的规范、实现报告和 `native/README.md`。重点检查 `native/core_graph.c/.h`、`native/effective_sets.c/.h`、`native/pruning_rules.c/.h`、`native/branchlab_g0.c`、`native/branchlab_g0--1.1--1.2.sql`、`branchlab/pruning.py`、`branchlab/physical_graph.py` 及对应测试。以实际 API/schema 为准。
- 本任务实现 C2 的基础组件：LLM 结构化规则协议、真实 G1 上下文适配器、原生 SVN 定义/绑定、类型化表达式编译和确定性求值。系统负责绑定和执行，LLM 提供语义知识。仍假设语义规则正确且充分；结构合法与历史样本成立不证明规则语义正确。
- 不重写 G1、不屏蔽任何实际传播路径、不实现 G2、反向语义索引、真实版本检测、当前数据库快照读取、失效调度、局部重执行、私有写集、版本修复、OCC/提交或正确性证明。任务 06 才插入 SVN 并替换被覆盖路径。本任务的 TRUE 只是某节点对给定输入帧的结果。

## 1. SVN 逻辑结构及路径身份

```text
SemanticValidationNode
    graph_id
    svn_id                  // 服务端分配，图内稳定；与 G0 节点使用不同命名空间
    rule_id                 // 模型提供的图内唯一短名称，如 S1
    protected_result_id     // G0 LLM node ID，首版只接受 LLM
    bindings[]             // 见下
    predicate               // 经过类型检查的规范化 AST
    covered_routes[]       // 系统推导的 (data_node_id, via_sql_id, edge_id, target_id)
    original_result        // 安装时在对应历史值上求值；必须 TRUE

Binding
    name
    source_sql_id
    table_id
    row_id                 // 完整主键 JSONB 对象
    column_id
    data_node_id           // 解析得到的确切历史 DataNode，不由 LLM 提供
    historical_version_ref // G0 已记录的真实版本
    type_oid / type_kind   // 已注册 schema 类型；首版 exact numeric
    route_ref              // 原 G1 MASKED_DATA_FLOW 路径身份
```

上述为逻辑模型，物理表示可用内部表与 JSONB 描述；原生求值时解析为受控 C AST/typed expression，不能把任意 SQL 字符串当作谓词。不得直接修改 G0 节点类型约束或把 SVN 混入历史执行图。保留 G1 所有引用/冻结状态。

覆盖路径是逐数据项逐边确定的，不是整个 SQL 或整个 DataNode 的全局覆盖。首版只允许覆盖从绑定数据到 protected LLM 的 `MASKED_DATA_FLOW` 路径；`REQUIRED_READ`、`LOGICAL_READ`、OUTPUT、CONTROL、READ_OWN_WRITE、WRITE 都不在覆盖范围。即使同一数据另有必要直达读也不能消除该路径。一个规则可依赖多个来源 SQL；同一数据可参与多个规则，多个规则保护同一路径时保留全部覆盖记录，任务 06 再定义合取门控，不能用“任意一条 TRUE”替代。

固定历史绑定不是动态选择器。A.weight 绑定到 A 的确切历史 DataNode；如果 L1 重新选择 B，不能继续用旧 A 的值证明 L2 有效。C2 图重构需保留执行输出依赖；动态参数重绑定及重新验证由后续任务定义。此版不生成自动重绑定或输出依赖覆盖。若只读 SQL 的用途未声明，仍保留 G1 的 REQUIRED_READ，即使存在 SVN。

## 2. 模型输入与规则协议 v1

提供冻结 G1 的真实执行上下文：任务约束、注册表/主键/列类型、实际 SQL 参数和返回值、真实 LLM 输出及绑定/写入、可覆盖的有效物理路径。可复用 `get_pruning_context` 与 G1 接口，在 C 中生成紧凑的可绑定候选（例如按 source/target/table 分组，带行键、列名和版本歧义标记，或直接提供历史有效数据元组）。不得让模型枚举所有 G0 DataNode ID；候选信息只用于识别语义位置，实际绑定和覆盖由服务端解析。禁止重新读取当前源表、用推测值代替历史值或静默截断上下文。若体积超限或无法表达则不生成规则，保留精确依赖。

建议 `build_semantic_context(graph, task)`、`generate_semantic_plan(model, context)`（可注入 callable）、`generate_and_install_semantic_nodes(...)`。复用任务 03 的严格 JSON 解析：拒绝重复键、非 JSON 常量、代码围栏、未知字段；模型只调用一次，无隐式重试/自动修复。无需配置真实模型凭据，固定模型桩用于验收，不作为模型语义质量评估。

示例（所有数字 ID 均为示意；实际使用真实 source/target/OID）：

```json
{
  "version": 1,
  "rules": [
    {
      "rule_id": "S1",
      "protected_result": 102,
      "bindings": [
        {"name":"price","source_sql_id":101,"table_id":20001,"row_id":{"id":"A"},"column_id":"price"}
      ],
      "predicate": {"op":"le","args":[{"ref":"price"},{"const":{"type":"numeric","value":"10000"}}]}
    },
    {
      "rule_id": "S3",
      "protected_result": 104,
      "bindings": [
        {"name":"weight","source_sql_id":101,"table_id":20001,"row_id":{"id":"A"},"column_id":"weight"},
        {"name":"capacity","source_sql_id":103,"table_id":20002,"row_id":{"id":"X"},"column_id":"max_weight"}
      ],
      "predicate":{"op":"le","args":[{"ref":"weight"},{"ref":"capacity"}]}
    }
  ]
}
```

规则必须具有唯一 rule_id 和至少一个绑定；名字采用受限 ASCII 标识符（如 `[A-Za-z_][A-Za-z0-9_]{0,63}`）；同规则绑定名唯一；全部声明绑定均须实际被 AST 引用，所有引用均须声明。重复引用同名绑定可用。不同绑定名引用同一条确切路由时建议拒绝，避免歧义；跨规则重叠允许。至少包含一个数据引用，不能用常量 TRUE 声称覆盖数据。拒绝模型指定内部 DataNode、版本、mask、覆盖路由、SQL 代码、SVN ID 或 graph ID。外层 graph 由可信运行时传入。

## 3. 数据绑定与校验算法

要求当前会话拥有已封存 G0 且已冻结 G1。复用已有 graph owner/PID/backend_start 和图行锁。逐绑定：

1. 验证 source SQL、protected LLM、table/完整主键/列名均合法，属于当前图与源 SQL 的记录范围。
2. 查找准确的原始 DATA_FLOW 边、universe 以及历史位置；复用 `set_positions`、注册 schema 与行键校验。查找 `(universe,table_id,row_id,column_id)`；必须唯一命中一个历史 DataNode，零命中或多版本歧义拒绝，不能选最新一个。
3. 检查该位置在目标边冻结后的有效 mask 中为 1，且 G1 权威路由确实是 `MASKED_DATA_FLOW(d,Q,L,e)`。已剪项或仅有 REQUIRED_READ 的项不能通过绑定恢复；跨图、跨边、跨目标及未知来源拒绝。
4. 读取历史 DataNode `value_ref`、`version_ref`、生产者与注册类型，保存绑定和确切路径。首版仅接受外部来源、非自产的数值数据；自产版本仍由现有 G1/后续 C3 处理。数据类型必须受支持，历史值缺失、NULL 或非有限数值不能安装。
5. 由系统生成去重的覆盖路径列表，并与 AST 实际使用的绑定一致；不从模型接受覆盖范围。独立保留 G1 逻辑和必要读取路径。批量规则验证与安装原子执行，任何错误不留下部分节点。

对历史绑定的检查仅在保存的历史数据上求值，不访问当前源关系。可能同一个逻辑数据项被不同 SQL 读成不同版本；不得只按逻辑键合并。历史样本可能来自不同 SQL snapshot，安装时 TRUE 只是历史输入一致性检查，不证明它们来自一个共同数据库快照。C3 必须另外保证当前版本帧的一致性与最终提交验证。

## 4. 原生谓词 AST 与执行语义

首版采用小型封闭表达式语言（实现选型，不是研究贡献本身）。

| 类型 | JSON AST 示例 | 签名 |
|---|---|---|
| 数据引用 | `{"ref":"price"}` | Numeric |
| 常量 | `{"const":{"type":"numeric","value":"10000"}}` | Numeric |
| 加/减 | `{"op":"add","args":[a,b]}` / `sub` | Numeric × Numeric → Numeric |
| 比较 | `le`, `lt`, `ge`, `gt`, `eq`, `ne` | Numeric × Numeric → Bool |
| 逻辑 | `and`, `or`（二元），`not`（一元） | Bool 输入 → Bool |

每个 AST 对象必须恰好匹配一种节点形状；`op` 与 arity 严格匹配，不允许未知字段、未知类型或函数名。根节点必须为 Bool。编译验证全部 AST 和绑定，不能用短路跳过结构验证。建议 plan 最多 1 MiB、256 规则、每规则 32 绑定、AST 最大深度 16、最大 256 节点；以实际实现和测试记录为准，超限显式拒绝。禁止任意函数、除法、字符串/日期比较、表达式 SQL、动态代码、UDF 或隐式强制类型转换。本阶段不支持浮点数据类型（float4/float8），不为追求适用范围引入不确定数值语义。

支持 PostgreSQL smallint/int/bigint/numeric（注册类型 OID 21/23/20/1700）的有限精确十进制值。常量和实验输入以十进制字符串传输，避免 Python/JSON 浮点转换；历史 G0 的 JSONB numeric 在 C 中读取为精确数值，禁止先转 double。可复用 PostgreSQL Numeric 的原生输入/比较/加减能力，在 C typed AST 中调度；不要拼接或执行模型生成的 SQL。对常量/输入严格限定有限十进制词法（如 `-?[0-9]+(\.[0-9]+)?`），建议最多 128 个数字、scale≤32，拒绝 NaN/Infinity、指数、任意表达式；限制中间数值的大小，超出支持范围保守处理。对整数绑定，当前输入需为整数并在原类型范围内（允许规范化为整数的等值十进制也可，明确约定）。numeric typmod 的源表约束由 C3 真实读取保证；本阶段不将外部测试值当成真实列版本。

编译可存储规范化 AST，求值时在 C 内构造有界 typed tree；不要求机器码/JIT，也不要求持久化 C 指针。求值输出 `TRUE`、`FALSE` 或 `UNKNOWN`，带机器可读 reason。首版采用保守的完整输入策略：所有实际引用绑定必须有受支持、非 NULL、合法的精确值，任一缺失/NULL/类型不支持/超界都返回 UNKNOWN，即使另一 OR 分支可能为真；这是刻意的保守约定，而非声称实现 PostgreSQL SQL 三值逻辑全部语义。合法完整输入按确定性比较/布尔运算得到 TRUE 或 FALSE。非法协议、越权、未知 SVN 或重复/多余输入字段属于调用错误，不伪装成正常 FALSE。不得吞掉数据库系统错误（OOM、取消、SPI 错误等），应由数据库事务正常失败。

## 5. 安装、存储及求值 API

沿用 `SELECT branchlab_g0.call(operation,payload::jsonb)`。建议新增（实际字段可适配，保持清晰契约）：

| operation | 输入（另加 graph） | 结果 |
|---|---|---|
| `get_semantic_context` | 无 | 真实历史/可覆盖 G1 路径的模型输入材料 |
| `compile_semantic_plan` | plan | 只读校验，返回规范化规则、绑定、覆盖路径和历史验证结果 |
| `install_semantic_nodes` | plan | 独立重新验证/编译并原子安装；返回服务端 SVN ID |
| `get_semantic_nodes` | 无 | 已安装的不可变 SVN 描述 |
| `evaluate_semantic_node` | svn_id；`mode=historical` 或 `mode=supplied`；后者附 values | 单节点三态结果及原因，注明 input 来源 |

`mode=historical` 只读实际保存的历史值；安装前每个规则必须在其历史输入上为 TRUE，否则整批拒绝。空规则计划合法；安装空计划也可封存一轮语义定义。`mode=supplied` 仅供测试及后续可信 C3 验证器对接，输入例如：

```json
{"graph":"order-demo","svn_id":1,"mode":"supplied","values":{"price":{"type":"numeric","value":"9000"}}}
```

values 按绑定名精确对应，不允许额外键；缺少必要值或显式 null 返回 UNKNOWN。不要自动从历史值补齐缺失输入；不读当前数据库，不能声称值来自同一个实际 snapshot。输出注明 `input_source: supplied` / `historical`、`result` 和 `reason`，不生成 commit_allowed、abort_required 或路径已阻断的状态，不修改节点状态或任何 G1/ERS/掩码。C3 将负责从一致快照采集所有输入并传给 native evaluator；当前结果不具备实际提交效力。

建议使用 `semantic_plans`（每图一行，保存 canonical 规则计划或其精确内容、安装标识）与 `semantic_nodes`（graph、svn_id、rule_id、protected_result_id、bindings、predicate、covered_routes 等），图归属外键/级联、ACL 同 G1，普通角色不能直接修改。可调整 schema，但同图安装一轮不可变语义计划；同一规范化计划重复安装幂等返回原 SVN ID，替代计划拒绝，不进行累积覆盖。允许精确 JSONB 等值比较；数组顺序按定义是否规范化需明确，不得仅用哈希假定相等。原计划、全部节点及安装 marker 在同一事务原子发布，失败/物理或子事务回滚不留半成品；release 级联。跨会话/跨图拒绝。无需改变 G1 freeze 规则。新版本建议 1.2→1.3 增量 DDL，同时保留 1.0→1.1→1.2 路径与新安装，旧库升级后不自动生成 SVN。若采用不同存储版本策略，报告实际理由，不破坏用户历史数据。

不持久保存 supplied 验证值或最终验证状态，不把该评估 API 当作事务授权。替代规则和绑定重建在未来新 G2/修复版本中实现，不原地改历史 SVN。

## 6. 贯穿服务器/物流例子

复用真实 `examples/core_graph.py` 的订单流程：任务 03 两条剪枝规则和 Q1/Q2 内部用途声明；G1 ERS_phys=7（A.price、A.memory、A.weight、X.id、X.max_weight、Y.id、Y.max_weight），WS=3、逻辑依赖=4。通过真实 G1 定位绑定，不硬编码全局 ID。固定模型桩生成：

- S1：A.price≤10000，保护 L1，覆盖 Q1→L1 中 A.price。
- S2：A.memory≥64，保护 L1，覆盖 Q1→L1 中 A.memory。
- S3：A.weight≤X.max_weight，保护 L2，覆盖 Q1→L2 中 A.weight 与 Q2→L2 中 X.max_weight，跨两个 universe。

历史值 8000、128、15、30，三个节点历史求值 TRUE。更新后的实验帧：S1 price=9000 → TRUE，12000 → FALSE，10000 → TRUE；S2 memory=32 → FALSE；S3 weight=20/capacity=30 → TRUE，35/30 → FALSE，20/缺失 capacity → UNKNOWN。可验证精确十进制加法，例如 0.1+0.2≤0.3。其余 G1 路径（如 X.id、Y.max_weight、逻辑范围、执行依赖）未覆盖，原状保留；本任务连上述已覆盖路径也尚未改写。

即使 S1、S2、S3 都为 TRUE，也不能推断身份/存在性约束、未覆盖读取、写入值、其他必要条件或整个任务有效，更不能推断事务可提交。S3 固定 A 与 X；若 L1 输出改变，未来必须重绑定或保守重执行，不能依赖原固定 S3 直接消除 L1→L2 OUTPUT 路径。

## 7. 验收测试

新增 `tests/test_semantic_nodes.py`，真实 PostgreSQL 16 服务端、普通角色 DSN；Python 参考 Decimal/集合仅作断言，不执行生产谓词。至少覆盖：

| ID | 必测内容 |
|---|---|
| S01 | 未封存/未建 G1 拒绝；真实模型上下文、固定桩和规则结构；上下文不重读源表、超限不截断 |
| S02 | 真实订单 S1/S2/S3 安装；历史结果 TRUE；逐路由覆盖精确，跨 SQL/universe 的 S3 不混用位图 |
| S03 | S1 9000/12000/10000 与 S2 边界，S3 两输入同时改变、等值边界；TRUE/FALSE 符合预期 |
| S04 | exact numeric、负数、整数边界、大整数超过 2^53、0.1+0.2、加减与布尔组合；历史 numeric 不经 double 转换 |
| S05 | 缺失/NULL/非有限/超界/错误值类型 UNKNOWN 或按明确的非法协议拒绝；不补历史值；完整输入策略与 OR 的保守行为 |
| S06 | 非法 AST 字段/操作符/arity/类型/非布尔根/未绑定或未使用变量/深度及大小限制、重复规则名、非法 JSON；不执行代码 |
| S07 | 未知行列、错误主键、被剪数据、不同消费者路径、跨图、错误 SQL/LLM、无有效边均拒绝；复合主键；自产版本不覆盖；多版本歧义（若现有生产入口不能构造，注明并测试跨 SQL 版本分离） |
| S08 | 同数据多消费者和同路径多规则：覆盖描述独立、不触碰其他路径；保留 REQUIRED_READ、LOGICAL_READ、OUTPUT 等；历史 FALSE/UNKNOWN 的计划拒绝 |
| S09 | compile 不写；install 不信任客户端编译结果；重复同计划幂等、不同计划拒绝；空计划定义明确 |
| S10 | 多规则后项非法无部分安装；物理/子事务回滚及受控故障注入；跨 COMMIT 同会话保留，跨会话/图拒绝，普通角色 ACL，release 级联 |
| S11 | 安装/评估前后 G0 snapshot、G1 描述、ERS、有效掩码和真实业务表完全不变；旧路由 API 仍返回原路径，不误以为已构建 G2 |
| S12 | 固定种子随机合法 AST 对照 Decimal/布尔参考；全旧测试（报告基线 185 项）回归，验证新安装/升级不修改既有图及旧 grouped_cleaning 示例 |

任何无法由当前受控生产入口构造的场景必须明确记录，不伪造真实图证明任意 SQL 支持。管理员故障注入只用于原子性测试。

## 8. 初步性能实验与交付

提供轻量真实服务端 benchmark，分别测量历史上下文准备、规则编译/绑定、首次安装（不使用幂等返回冒充首次安装）、单 SVN supplied/historical 求值、不同 AST 深度/绑定数量/规则数量的开销；可选对照同等表达式的参数化 SQL（仅 benchmark，不能执行任意模型 SQL），明确输入、往返与编译/取值差异，不预设 AST 必然更快。至少一次 warm-up、建议 5–10 次以上正式样本，保留原始时间、median/p95、环境和失败情况；模型桩和 G0/G1 开销独立记录。测量时不生成真实冲突或宣称提高事务提交率。不重复任务 02 昂贵十万节点实验。已有 G0、持久索引和路由的开销仍作为后续优化事项。

建议独立 `native/semantic_nodes.c/.h`，更新 Makefile、扩展版本脚本、薄 Python API 和 `native/README.md`。提交代码、测试、真实示例、可复现 benchmark 与原始结果至 `semantic-cc`，保留旧版 BranchLab 与历史；不擅自推送 main、修改旧发布协议或更改已审查的 C1 语义。将本文纳入 `docs/BranchLab_05_Semantic_Validation_Node.md`，另交 `docs/BranchLab_05_Implementation_Report.md`，记录实际起止 commit、接口、类型及边界、偏离、测试命令/结果、实验及限制。若现有实现与规范冲突，采用保守行为并报告，不静默扩大语义能力。

完成条件：真实 G1 的语义规则可以由固定模型桩生成、服务端确定性编译、精确绑定、原子安装，并对历史或显式输入帧原生求值；原 G0/G1/ERS/业务数据不变。经研究方审查后进入任务 06（G2 语义依赖图重构与覆盖路径门控），不提前执行 C3。
