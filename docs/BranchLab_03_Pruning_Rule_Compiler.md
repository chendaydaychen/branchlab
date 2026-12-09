# BranchLab 工程任务 03：C1 结构化剪枝规则与确定性图剪枝

版本 1.0（2026-12-09）｜基于当前研究设计的实施规范

## 0. 基线与任务边界

- 仓库：<https://github.com/chendaydaychen/branchlab/tree/semantic-cc>。基线 HEAD `2003c3b64a6f95f56990cacef0594556ffb33062`（任务 02 代码与实验报告）。开工先确认分支、HEAD、工作树和基线祖先关系，保留用户现有改动。
- PostgreSQL 16.6、C/PGXS/SPI，Python 仅负责模型调用、上下文准备、薄客户端和测试。
- 阅读 `docs/BranchLab_01_Implementation_Report.md`、`docs/BranchLab_02_Implementation_Report.md`、`docs/BranchLab_02_Shared_Data_Set_and_Bitmap.md`、`native/README.md`、`native/effective_sets.c`、`native/branchlab_g0.c`、`native/branchlab_g0--1.0--1.1.sql`、`branchlab/physical_graph.py` 和对应测试。确认现有 API 的真实参数和返回值。
- 本任务实现 LLM 剪枝规则输入/输出协议、可注入规则生成适配器、服务端结构校验、规则编译和独立边位图批量剪枝。不构建完整 ERS 或独立 G1 拓扑，不实现 C2、C3、提交协议或正确性证明。当前有效掩码只是 G1 的数据集合层，不是完整可用于冲突检测的图。
- 不在本阶段重写 G0 或位图存储层。任务 02 的实测初始化、持久索引空间与 G0 构建成本需要后续优化，但不影响本任务功能验收。不得声称位图降低整个系统的存储空间或已取得端到端加速。

## 1. 研究设计

LLM 提供任务相关的语义知识：哪些行列对于某个既有执行结果无关。系统负责将集合级规则编译为确定性索引与位图操作。不要把核心数据识别改成数据库端启发式规则，也不要要求 LLM 逐个枚举 DataNode ID。

输入由封存 G0 的任务描述、SQL 元数据、相关真实查询结果、实际 LLM 输出和最终写入信息构成；每条规则只针对一条 SQL→LLM DATA_FLOW 边和一张注册表。规则生成器可按整个任务生成一批规则；不要求将整个物理依赖图或全部扫描但未返回的物理数据节点发给模型。结构合法不代表语义正确；本研究阶段假设语义信息正确且充分，不能据此提前提交业务事务。

## 2. 规则生成接口（Python 薄适配器）

建议 `build_pruning_context(graph, task)` 读取封存 G0，提供以下信息：

- 用户任务与明确的约束；
- SQL 执行节点 ID、实际操作/参数、所涉及的表 OID、列名、完整主键字段及类型、实际返回结果（引用或实际内容）；
- 每个相关 LLM 节点 ID、实际输出、真实 SQL 上下文引用；
- 最终订单等实际写入及其绑定来源；
- 可剪枝 DATA_FLOW 的 source/target 对列表；所有非 DATA_FLOW 边不可由本协议修改。

模型需要真实数据结果，不能只收到无法解析的引用。禁止用推测值或重查当前源表替代已保存结果。允许从现有执行记录构造上下文；调试或示例输出使用非敏感数据。较大上下文不应静默截断后继续生成剪枝规则，若不能提供充分信息则不生成规则或明确失败。适配器接受可注入 callable，例如 `generate_pruning_plan(model, context) -> dict`；支持模型返回结构化 JSON 对象或严格 JSON 文本（不执行代码，不自动修复含糊表达式）。无需新增外部 API 凭据，不要求真实外部模型服务成为测试前置条件。集成测试采用固定输出桩，若配置真实模型可另行演示并报告，不能把桩测试称为模型语义质量评估。

## 3. 结构化协议 v1

调用仍由外层 `graph` 确定图归属，不能让模型选择其他事务。一个 plan 示例：

```json
{
  "version": 1,
  "rules": [
    {
      "source_sql_id": 101,
      "target_llm_id": 102,
      "table_id": 20001,
      "remove_rows": {"mode": "except", "row_ids": [{"id": "A"}]},
      "remove_columns": ["id", "weight", "brand"]
    },
    {
      "source_sql_id": 101,
      "target_llm_id": 104,
      "table_id": 20001,
      "remove_rows": {"mode": "except", "row_ids": [{"id": "A"}]},
      "remove_columns": ["id", "price", "memory", "brand"]
    }
  ]
}
```

以上 ID 仅为示意；实际使用服务器示例中的真实节点 ID 和表 OID。规则表示删除行与删除列的**并集**，不是交集。作用域为指定表内在该 SQL universe 中的已记录数据节点。`remove_rows` 可省略；若存在，`mode` 只能为 `listed`（删除列出的行）或 `except`（删除该表内除列出行之外的其他行），`row_ids` 为完整主键 JSON 对象数组。`remove_columns` 可省略，若存在则为列名数组。至少存在一个删除字段；允许空 `listed` 或空列数组作为无操作，不允许空 `except`（本版不引入隐式全删语义）。不支持自由文本条件、SQL、任意谓词、范围表达式、正则、单元格级条件或语义验证谓词。确有无法表达的规则时保守保留依赖，记录限制，不擅自扩大语言。

同一 plan 可为多条边和多张表提供多条规则；同一边的多个删除集合按并集合并。不同边独立。对于同一边需要保留不同列组合的多组行时，该协议不一定能精确表达；保留更多数据而不是强行剪除。不能用原始全集取反替代指定表作用域取反。

结构校验：严格版本、字段、类型和数组边界；SQL/LLM ID 必须为有效整数，属于当前图，存在真实且唯一的 DATA_FLOW 边，源 SQL 与 universe 一致；表必须属于源 SQL 的已记录逻辑读取范围或其 universe，不能只凭在图中注册就通过。校验列名及完整主键结构/类型，沿用任务 02 的 JSONB 键语义。额外保守约束：`except` 中每个保留行必须在该 universe 中匹配至少一个位置，避免拼写错误导致整个表被删；`listed` 的合法未知行可作为空匹配（任务 02 的既有约定）。这并不验证这些行是任务真正需要的行。空结果仍保留逻辑范围。未知字段和不合法 ID 拒绝。

## 4. 服务端编译与执行

沿用 `branchlab_g0.call(operation,payload::jsonb)`。新增建议 API：

```text
compile_pruning_plan(graph, plan) -> per-edge removal masks / diagnostics
apply_pruning_plan(graph, plan) -> per-edge removed_count, remaining_count, summary
```

实际 payload 示例：`{"graph":"...","plan":{"version":1,"rules":[...]}}`。两个操作均要求当前会话拥有图且 G0 已封存，复用已有检查和图行锁。使用任务 02 初始化后的 universe；若未初始化，明确报错并提示调用 init_effective_sets，不偷偷执行大量初始化工作。空 plan 不修改任何集合，可返回成功及零统计。编译本身不写派生掩码；apply 在服务端重新验证并编译，不信任客户端提供的 compiled mask。低层现有集合测试 API 保持原义。

每条规则的确定性编译算法：

```text
edge = lookup_exact_DATA_FLOW(source_sql_id, target_llm_id)
u = universe_of(edge)
T = select_positions(u, {kind:table, table_id:t})
R = empty(u)
C = empty(u)
if remove_rows exists:
    X = select_positions(u, {kind:rows, table_id:t, row_ids:...})
    if mode == except:
        validate_every_exception_row_matches_original_universe()
        R = difference(T, X)
    else:
        R = X
if remove_columns exists:
    C = select_positions(u, {kind:columns, table_id:t, column_ids:...})
D[edge] = union(D[edge], union(R,C))
```

全部规则通过后，每条受影响边只做一次持久更新 `remove_from_edge(edge, D[edge])`，即 `old_mask AND NOT D[edge]`。无操作与重复规则幂等。整个 plan 在同一个服务端 SQL 调用内执行，出现非法规则或运行时错误时回滚全部掩码更新；不得由 Python 逐条提交。可以抽取任务 02 的 C 内部函数或复用内部 dispatcher；不要在 Python 里重新实现位图或行列匹配。不要为每个数据节点发送 SPI 请求。compile 可返回带 universe_id 的 mask 及待删位数（相对原全集）；apply 返回实际从当前掩码删除的数量，不能混淆二者。统计至少包含规则数、唯一影响边数、每边删除与剩余数量。

当前持久掩码单调删除，不支持恢复。每次 apply 是对当前掩码的增量删除；重复同一 plan 结果不变。业务调用方只允许对一个图使用同一轮 LLM 生成并接受的计划，不得把不同候选计划累积为更激进的剪枝。若想重新分析并采用替代规则，需要新派生图/新版本（后续任务设计）；当前不增加隐式重置接口或持久计划版本管理。代码/文档明确该限制。首次生成失败则保留全量初始掩码；已剪枝后失败只保留失败前状态，不能假称恢复为全量。

## 5. G0 与逻辑依赖保护

- 不改 `nodes`、`edges.data_set`、SQL/LLM 执行记录、源表、历史版本或原始查询结果；不删除 G0 节点/边。
- 只更新 `edge_effective_sets.mask`。`logical_reads` 不参与位图并交差且保持不变。即使某边物理位图变成空，也不删除边或逻辑依赖。
- READ、OUTPUT、CONTROL、WRITE、READ_OWN_WRITE 不受规则影响。插入约束和未被 DATA_FLOW 覆盖的物理读取保持原样。任务 04 再定义 ERS 及有效传播路径，不能根据 G0 上的任意直接 READ 路径推断已减少实际冲突。
- 本任务不生成 C2 语义谓词，不更新版本，不将语义结构校验视为可串行化保证。

## 6. 示例与验收

复用 `examples/physical_dependency_graph.py` 的真实服务器/物流/订单例子与任务 02 的封存回调。在真实 G0 中 Q1 含两个服务器的五个用户列（含主键 id），共 10 个 DataNode。采用上述规则时，Q1→L1 只保留 A.price、A.memory；Q1→L2 只保留 A.weight。Q2 的其他边如未提供规则则保持全量。Q1 两条边的 logical_reads 都保留，A 的身份/存在性和范围后续仍须处理；这里只演示掩码，不认定删除 id 的规则普遍正确或订单可安全提交。

至少新增以下 PostgreSQL 16 原生集成测试（沿用普通角色 DSN，Python 参考集仅用于断言）：

| ID | 验收要求 |
|---|---|
| P01 | 封存 G0 的真实上下文和可剪边元数据准确；模型桩收到实际结果、任务、输出和写入信息，返回集合级规则。 |
| P02 | 正常两条边分别剪至 A.price/A.memory 与 A.weight；G0 snapshot 完全不变。 |
| P03 | listed 与 except、行列并集、重复规则、同边多规则；与参考集合一致；不误剪其他边。 |
| P04 | 完整复合主键、同名列不同表、正确表作用域；合法未知 listed 行不误剪，未知 except 保留行拒绝。 |
| P05 | 非法协议版本、未知字段、非法主键/类型、未知列/表/节点、反向/非 DATA_FLOW 边、跨图节点、错误 scope、空 except 均拒绝。 |
| P06 | compile 不改变任何掩码；apply 服务端独立校验；禁止客户端伪造 edge/universe 或提交任意代码。 |
| P07 | 多规则批次中后续规则非法，前面有效规则也不生效；运行时失败/物理事务或子事务回滚不留部分状态。 |
| P08 | 空 plan、空匹配、重复 apply 幂等；未覆盖边不变；已删除位不能由本 API 恢复。 |
| P09 | 空结果与空物理掩码保留 logical_reads；所有非 DATA_FLOW 依赖、写入记录、源表内容和执行结果不变。 |
| P10 | 未封存或未初始化拒绝有实际规则的编译/执行；跨会话拒绝；普通角色不能绕过存储 ACL。 |
| P11 | 模型调用失败、非法 JSON、格式错误均不触发 apply；禁止隐式使用备选 plan 继续剪枝。 |
| P12 | 旧版、G0、任务 02 的测试全部回归；实际报告 passed/failed/skipped；验证扩展新安装及升级（如变更 SQL 版本）。 |

可增加固定种子随机批次测试，对照表内行列集合差集验证结果。不要以虚构 G0 或纯 Python 实现替代真实服务端集成。

## 7. 初步性能测量与交付

提供真实服务器示例与可复现的轻量 benchmark，分别记录上下文准备（字节数/耗时）、规则 JSON 大小及数量、规则编译、apply（包含重新编译）、每边删除量。比较固定规则数量下 N 的变化与 K 的变化；计时注明 SPI、序列化、事务、模型是否计入，记录原始样本和 median；模型桩延迟不当作真实模型成本。若比较逐节点枚举，只可明确标记为表示尺寸/同等语义的工程对照，不宣称 LLM token 或端到端加速未测即成立。任务 02 现有 benchmark 和局限保留，不需重复 10 万节点的昂贵实验才能验收本阶段。性能不是正确性测试的替代。

建议新增独立 C/H 模块或在现有模块中合理复用内部位图函数，更新 Makefile、客户端薄封装和 `native/README.md`。如涉及扩展对象或版本变更，新增 1.1 升级脚本并保持旧库历史；不破坏已有实验库。不要求新增计划持久表。记录实际选择与原因。

提交至 `semantic-cc`，保留原历史；将本文保存到 `docs/BranchLab_03_Pruning_Rule_Compiler.md`，另交 `docs/BranchLab_03_Implementation_Report.md`、测试代码、示例结果及实际 benchmark（如执行）。报告开工/交付 commit、实际 API、算法/限制、测试命令和结果、任何偏离设计的事项。完成后由研究方审查，再进入任务 04（有效读集与核心依赖图）。本任务不提前实现任务 04。
