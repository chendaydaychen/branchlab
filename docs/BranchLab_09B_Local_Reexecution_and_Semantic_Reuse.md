# BranchLab 工程任务 09B：局部重执行与语义结果复用

版本 1.0｜2026-12-10｜实施规范

## 0. 基线与边界

- 仓库 `https://github.com/chendaydaychen/branchlab/tree/semantic-cc`；已审查基线 `c68080023826045e7637af77dbc42c048ebf0478`。确认 HEAD、祖先关系和工作树，保留用户修改。继续本机 WSL PostgreSQL 16.6、C/PGXS/SPI，Python 仅模型调用及流程驱动；不用 node1，不改 PG 内核、main 或旧发布协议。
- 阅读 01–09A 规范与报告，尤其 `native/branchlab_g0.c`、`private_write_set.c`、`conflict_validation.c`、`invalidation_propagation.c`、`propagation_walk.h`、`semantic_nodes.c`、`semantic_graph.c`、`branchlab/physical_graph.py`、`examples/physical_dependency_graph.py`、`examples/private_write_set.py`。以实际 schema/API 为准。
- 目标：从真实并发修改触发的一轮 task08 验证出发，重建完整输入、局部重执行 LLM、对 Pending 节点做确定性精确/语义复用，产生独立候选执行记录及 PWS。C1/C2 提供语义规则的正确充分性仍为研究假设。核心决策、数据绑定、谓词求值、工作区和依赖控制必须在 C 内完成。
- 本阶段选择**完整 SQL 输入刷新 + 局部 LLM 重执行**的保守首版：按历史拓扑在独立 staged 候选图中重放受控 SQL（包括原 Valid SQL、stage_insert），以真实同快照读记录建立可验证输入。只选择性调用 LLM。不声称已经节省 SQL 执行；09C 可复用未变化记录或优化刷新范围。这样避免在尚无 graph generation 层时引入旧节点 ID、历史读版本、自产可见性混接的问题。
- 09B 不构建/激活候选 G1/G2、不修改旧图、不原地换 PWS、不发布业务数据、不修复旧版本 token、不提供提交授权。09C 负责生成候选剪枝/语义计划、图更新及活跃版本管理、后续冲突轮次；10 负责最终验证及原子发布。不要为了省 SQL 次数伪造读记录。旧 legacy 图不进入本流程。

## 1. 工作区：隔离的一次修复尝试

输入为同会话拥有的 committed、sealed staged G0、G1、SVN、G2。由可信运行时提供明确任务/模型适配器及一轮参数化复用计划（见 §3）。无规则也可运行，仅精确/原证据复用及保守重执行。

调用方显式开始一个新的 READ WRITE REPEATABLE READ 物理事务；一次内部调用 `bl_propagate_invalidations`，继承 task07/08 的 graph lock、源关系最新 catalog 验证、业务 snapshot、权限、上限和真实证据约束。不得接收客户端提供的 report、state、current values、TRUE、候选节点 ID 作为验证证据。整个尝试的当前业务读取、参数化绑定、PWS pre-read 均处于同一 RR；调用之间不能切换事务或沿用另一个轮次。为此首版**允许在有限时长的 RR 内调用模型**，明确这是原型取舍，不是推荐长期持有快照；模型失败/超时、取消、重连或事务结束须终止该 attempt。未来可拆分快照/模型阶段并做重新验证，不在此阶段实现。

服务端创建独立 scratch staged graph（不同 graph ID，服务端生成），从原图注册关系重新验证 OID/签名/权限；禁止直接从业务表写入。只复制任务配置和可执行请求模板，不复制旧图 DataNode、边、历史版本或已消费的 intent。维护 `old_execution_id -> candidate_execution_id` 一一映射（事件名、类型、原序顺序），及 decision/evidence、原始 validation_id、快照、owner、transaction identity。候选按原 topo 顺序逐步创建，因此新 ID 仍满足 G0 时间顺序，所有 RAW/WRITE/READ 属候选图。新 graph PWS 仅含候选 stage_insert 写意图；原图 PWS 不参与 overlay。候选未完成时不得直接通过普通 dispatcher 改写、seal、release、构建 G1/G2 或访问别的 attempt；允许只读诊断。使用受保护目录和内部可信 C 调用/明确 capability guard，不能依赖 Python 自律或客户端 token 就可绕过。禁止候选调用真实 insert、旧 publish。

可用 `repair_attempts`、`repair_steps`、`repair_plans` 等受保护目录（具体 schema 可调整），外键/级联和 owner 同 G0；建议 attempt 与 scratch 的创建及更新全在本次 RR，失败整轮 rollback。记录顶层 xid（使用 xid8 等真实事务身份）、backend start/owner、原 graph、validation_id、RR snapshot；每个状态推进检查本轮身份和锁，包含 savepoint 情形；不得仅比较 snapshot 字符串。一个原 graph 同一时刻仅一个活跃尝试；重试从新 RR 重新验证。源图历史和 PWS 不变。

`finish_repair` 仅在所有历史执行步骤成功处理、前驱映射和自产证据完整、所有输出有 provenance、候选 PWS 无观察到的碰撞时封存 scratch G0，返回 CANDIDATE_READY、`authoritative_for_commit=false`。候选完成后允许调用方提交**元数据**，不得视为业务提交/活跃图切换；候选标记保留源图和 attempt lineage，09C 前拒绝普通发布/激活。不得让半成品跨事务继续执行：若客户端误 commit，遗留 attempt 状态不可恢复/不可激活，应能由同会话受控 discard 清理；事务回滚应移除同轮 scratch/step 记录。显式 discard 不触及源图或业务表。断线沿用 09A 管理员清理限制。可选一键 wrapper，但不得自动提交用户已有物理事务；调用方持有事务边界。

## 2. 真实输入重建与执行计划

以 G0 的原始 nodes.request / body.parameters、input_context_ref、实际 edges 和 task08 topo order 为输入。不要从历史已解析参数反推模板：原 SQL `bindings` 中的 LLM 输出路径和未解析静态参数须保留；检查当前代码 `resolve_bindings` / `new_execution` 的 request 记录，如果历史模板不可无损恢复，明确拒绝该 graph 或为新图增加单独的 immutable original_request 捕获，保留 1.7 旧图只读兼容，禁止猜测。任务 09B 正常测试使用可重建历史，旧 staged 缺模板时应有保守错误。复用已有 `read`、`stage_insert`、`resolve_bindings`、`link_inputs`、`capture_row`、PWS normalization/overlay；禁止执行历史 statement 任意 SQL 字符串。

每个执行节点按原始 topo 到达：

1. SQL read：用当前候选上游输出重新解析参数/controls，真实执行受控查询，完整返回候选集合（包括之前剪掉的行列），记录当前外部版本、snapshot、可见私有 intents 及实际 result_ref。原 SQL 即使 Valid 也刷新；区别初始状态、SQL_REFRESH 动作和真正模型重执行。
2. LLM：从已完成候选 SQL/LLM 的当前完整结果重建 `context,inputs,controls`；按原有有序引用列表映射，保留输入顺序和重复（不能简单 sort/unique 语义输入）。若 G0 手工 add_edge 额外依赖或未记录的动态上下文无法重建，拒绝本轮/安全降级，不省略。使用原语义任务/提示文本；不将旧 A 的隐藏值替换为当前 B 的猜测。§4 决定 REUSE_EXACT/REUSE_VALIDATED/REUSE_SEMANTIC/REEXECUTE。只有 REEXECUTE 向 Python 返回完整输入和服务端待执行步骤标识；模型返回实际 output，C 记录新事件。reuse 由 C 直接取历史 output 并写候选记录，不接受客户端指定复用值。
3. stage_insert：重新解析当前 LLM 输出及静态字段，真实走 09A stage_insert 创建新 UUID 意图、完整 typed 行、pre-read 和自产图；不重放旧真实 INSERT。即使值相同也生成本 scratch 独立意图，不修改原 UUID 或业务表。键碰撞必须失败或返回明确不可修复结果，禁止自动改订单 ID 或覆盖外部行。后续 read 只读 scratch 之前的 intents。

候选 LLM record 需要明确 `execution_origin=executed|reused_exact|reused_validated|reused_semantic`、source_graph、source_node、source_validation_id、当前输入引用及复用证据。**复用的 output 不是在新输入上实际调用模型得到的**，不能伪造 model invocation 或统计为重执行；新增显式 record 标志并让 09C 能区分当前有效结果与历史调用 provenance。原历史不可变。若不支持某类控制条件/工作流分支变化（首版只支持固定拓扑，无新增/删除步骤），返回 unsupported/abort，不能静默继续旧分支。CONTROL 若对应真实条件需可信 runtime 明确相同分支；变化的控制值默认不允许复用受控 LLM，不能由数值 SVN 覆盖任意分支。

Python exact numeric：内部 JSONB/Numeric 不经 double。供模型的上下文、模型输出和规则协议需支持精确 JSON 数值（例如 raw JSON 文本入口或 Decimal 保真 loads/dumps），拒绝 NaN/Infinity、重复键和非法 JSON；不要依赖 psycopg 默认 float 解码保证精度。记录实际模型调用次数和失败，不假设外部模型具有 exactly-once；同轮已完成步骤不再次调用，重复提交相同结果幂等，不同结果拒绝。无模型凭据时固定测试桩可跑全部验收。

## 3. 参数化语义复用规则（不是自动泛化固定 SVN）

新规则为**针对一个受保护 LLM 结果的充分复用条件**，与任务 05 物理路径固定 SVN 区分。可以由同一语义提供方一次生成、测试桩给出；结构合法、历史 TRUE 不证明语义充分。不要在每次 Pending 时询问 LLM 是否复用。模型生成计划的开销计入实验，首版只允许一次 plan 安装且绑定原 graph；不可累积多个替代计划。空 plan 合法。建议由 runtime 在开始 RR 前完成安装；旧固定 SVN 不自动提升为参数化规则，09C 需要为新的执行证据重新生成/绑定图规则。

示意计划（节点 ID 用实际原图 ID，下面事件名仅为说明）：

```json
{
  "version": 1,
  "contracts": [{
    "contract_id": "reuse_logistics",
    "protected_result_id": 104,
    "covered_input_edge_ids": [21, 22, 23],
    "bindings": [
      {"name":"weight","source_sql_id":101,"table_id":20001,"column_id":"weight",
       "row_key":{"id":{"kind":"upstream_output","node_id":102,"key":"server"}}},
      {"name":"capacity","source_sql_id":103,"table_id":20002,"column_id":"max_weight",
       "row_key":{"id":{"kind":"protected_output","key":"logistics"}}}
    ],
    "predicate":{"op":"le","args":[{"ref":"weight"},{"ref":"capacity"}]}
  }]
}
```

示例为 L2 的完整物流任务契约：在既定任务仅要求选择任意合格物流、输出仅含物流 ID 且无其他未声明要求的前提下，明确覆盖 Q1 DATA_FLOW、L1 OUTPUT、Q2 DATA_FLOW 的变化；Q1 当前匹配集合中必须有新服务器 B，Q2 当前匹配集合中必须有待复用物流 X。此处契约覆盖的是**输入边的完整语义影响**，不是因为谓词碰巧使用某个列就自动覆盖整个边。若任务含最便宜/最快物流、距离/路线/区域等其他要求，必须提供充分条件或不允许复用。不可覆盖 CONTROL、RAW、写义务、其他消费者的边；这些条件由独立检查处理。

绑定 key component 支持 `fixed`（类型正确的显式常量）、`upstream_output`（真实已完成候选前驱 LLM，首版直接 JSON object key）、`protected_output`（原 protected LLM output 的 key）。固定 key 示例 `{"kind":"fixed","value":"X"}`。复合 PK 的所有字段必须明确；类型/归一化用现有 registry、精确支持 PK，禁止字符串拼接 SQL、任意 JSONPath/表达式、动态表/列、模糊匹配。所有绑定 source SQL 必须是目标的直接 DATA_FLOW 前驱，upstream_output 必须是目标真实 OUTPUT 前驱；只能从候选 SQL **实际匹配 result_ref** 唯一找到行（不从整表 pre-read、原历史结果或已剪位图找行），记录真实当前 DataNode ID、版本、source/target/edge、取值来源。原始安装时同样用历史匹配结果与旧输出解析，并验证 AST TRUE。缺行/重复匹配、非外部数据、NULL、未知字段、类型不符、不可比较或错误路径 => 不可复用；不自动扩大查询范围。现有 Numeric typed AST 运算/限制复用，不另建解释器，不使用 supplied TRUE。规则可涉及多个 SQL/输出；多个覆盖契约全部必须 TRUE。严格字段、大小、绑定名唯一、所有 binding 被 AST 使用、非布尔根拒绝等复用任务 05。首版每个受保护 LLM 可仅安装一条完整契约以降低复杂度（多条件用 and）；如支持多条，合取全部适用且覆盖并集必须包含所有变化边。

结构验证覆盖边必须为当前原图 target 的确切 DATA_FLOW/OUTPUT；历史和当前模型上下文/任务文本不变；保护结果首版必须为约定的 ID-only JSON 对象，契约声明输出字段范围且不得忽略额外字段（例如历史输出含旧价格/旧服务器 ID 则不能仅验证物流承重就复用整个输出）。可限定单字段 ID 输出、字段名和候选查询 PK 对应关系，明确 schema。任何图外使用、非固定工作流、未追踪控制、无法确认任务充分性按受控前提拒绝/重执行。语义提供方对充分性负责；C 层验证结构与可执行条件，不声称自动证明语义规则正确。

## 4. 决策算法（服务端）

对每个 LLM，必须先完成全部实际执行前驱。比较原与候选实际输入值（不比较 graph/node ID 字面值），context 与控制值/分支均需可比较。SQL 返回成员和顺序是完整输入的一部分；JSONB 精确数字/结构比较只在支持类型和无损表示下使用，未知保守失败。区分 `changed_input_edges`、`unverifiable_input_edges`，逐边记录证据。候选输入虽来自同一 RR，仍不允许跳过上游已重建的新输出。

```text
for step in original_topological_order:
    ensure all execution predecessors completed
    if SQL: refresh read or stage_insert in isolated scratch graph; continue
    context = materialize_actual_candidate_inputs(step)
    if initial_state == INVALID:
        REEXECUTE
    else if complete input/context/control equality, no unresolved gate or unsupported obligation:
        REUSE_EXACT
    else if initial_state == VALID and old G2 evidence remains applicable:
        REUSE_VALIDATED
    else if eligible PENDING or VALID with changed inputs:
        verify parameterized complete-output contract
        if all changed input edges explicitly covered, controls unchanged,
           membership/binding valid, every required predicate TRUE,
           no residual/unverifiable obligation affecting this result:
            REUSE_SEMANTIC
        else REEXECUTE
    else REEXECUTE
    record actual output or server-derived reused historical output + evidence
```

`REUSE_VALIDATED` 可作为首版可选优化：要求每个引用 SQL 的已解析请求、控制、来源、实际匹配成员与历史相同，上游 LLM 输出未变，候选刷新在 task08 相同 RR，原有外部有效变化已在 task07/08 阻断且无独立 U、own/逻辑不确定性、未覆盖路径、参数/拓扑变化；只允许原 C1/C2 已覆盖的变化，保留确切原报告证据。若无法可靠实现该检查，禁用该分支并明确报告，不能仅凭 initial VALID 就复用变化的完整输入。对于独立 PENDING gate 缺结果、UNKNOWN 及不可验证输入，不得用精确复用掩盖未解决的直接证据。对于 INVALID，首版即使重新构造的输入恰好相同也重执行；未来可进一步放宽，不在本阶段。无参数契约时变化且无法证明原证据适用 → REEXECUTE；不要假定固定 S3 自动重绑。

语义复用不消除原轮的写碰撞、外部版本证据、最终验证义务。状态完成仅指候选执行步骤已处理；新图尚未构建 G1/G2，不能将所有旧状态简单改为 Valid。对模型返回错误、无合法候选、控制分支变化、无法恢复请求模板、超限/权限/DDL、PWS collision，终止或显式 unsupported；保留历史，不静默复用/丢步骤。允许有限上限（如 1000 执行步骤、64 MiB 单帧/报告、每次调用有界，模型 timeout 由调用方），记录实际值。

## 5. API 建议及阶段边界

沿用 `branchlab_g0.call(operation,payload::jsonb)`，下列为建议契约，允许符合现有工程风格的命名调整。

| operation | 输入（graph 为原图） | 输出/作用 |
| --- | --- | --- |
| compile_reuse_plan | plan | 只读结构/历史绑定与历史 TRUE 检查 |
| install_reuse_plan | plan | 原图专用不可变一轮契约；原子安装、相同幂等、不同拒绝；不改固定 SVN/G2 |
| begin_repair | graph only | 同轮 task08 可信报告、attempt_id、scratch graph ref、状态；服务端创建候选 |
| advance_repair | attempt_id | 自动推进一个或多个 SQL/reuse 步骤，至 NEED_MODEL / READY_TO_FINISH / failure；模型请求包含原 event/实际当前完整输入 |
| record_repair_output | attempt_id, step_token, output | 仅当前服务端指定 REEXECUTE 步骤接收模型真实输出，不能传 state/values/current frame/TRUE/任意候选 ID；严格幂等 |
| finish_repair | attempt_id | 完整一致性检查，seal 候选 G0，输出决策/映射/PWS/验证证据与统计，非提交授权 |
| get_repair_attempt | attempt_id | 只读状态/诊断；不恢复过期尝试 |
| discard_repair | attempt_id | 清理未激活 scratch 和 attempt，绝不修改业务表或源图 |

所有推进逻辑在 native；Python `repair_once(graph, model_for_event)` 只驱动 next/record、调用真实模型或桩、传输精确数据，不自行决定 reuse 或 SQL 参数绑定。仅支持当前同会话原 graph；普通调用不能直接向 scratch 注入 llm/read/insert/stage_insert/edge/seal 或提前 build G2。源 graph 不被标记 superseded，不自动 release；09C 接管候选身份和激活。升级建议 1.7→1.8，新安装与旧升级链保留。无新发布接口。

## 6. 贯穿案例与实际收益

基线使用 09A 真实 staged 订单：A(8000,128,15)、B(7000,64,20)，X 承重30、Y 承重10。Q1 价格/内存筛选；L1 原 A；Q2 物流查询（已有 L1 control，需明确当前示例 control 仅表示顺序/无真实分支，不能普遍假设；若 control 值变化，则 Q2 必须按当前请求重读，L2 只接受其已记录 OUTPUT/DATA_FLOW，真实 L2 无 CONTROL）；L2 原 X；Q3 stage order1001=A/X；Q4 读取该意图。原 G2 已提交，第二连接真实 UPDATE A.price=12000 后开始新 RR。

- Q1 refresh 仅匹配 B；L1 INVALID，真实调用模型一次，输出 B。
- Q2 refresh，X 仍在当前匹配结果；L2 PENDING，契约解析 B.weight=20、X.max_weight=30，完整覆盖其变化输入且语义 TRUE → REUSE_SEMANTIC，保留 X，不再次调用 L2。
- Q3 stage 新候选 B/X（新的 intent UUID），Q4 refresh 读 B/X；旧 PWS 仍 A/X，两个 graph 各自只看自己意图。业务 orders 对正常连接均为空。
- 失败例：B.weight=35，X 不够且提供另一个实际合格物流（如 Y.capacity=40）；若 Y 变化会给 L2 独立 INVALID，应诚实计为直接重执行；若要隔离语义失败，可在原始建图前设置 Y=40，原 L2 仍选 X。L2 重新调用一次选择 Y。若无可行物流，模型返回明确失败，终止候选。另测 X 从当前 Q2 匹配范围消失（成员条件失败）、无参数契约、未覆盖变化边、同输出精确复用、旧绑定 A 不可误用于 B。
- 与 eager 对照：对同一个已提交外部状态、同一任务与模型桩、同等 SQL/PWS 刷新和快照要求，实际运行另一独立候选，强制重执行原 Invalid 及所有其执行后继的 LLM；不得仅用 eager closure 大小冒充执行次数。可在实验内部可信策略参数/独立 harness 中实现 eager 模式，但不开放客户端伪造验证结果。实际 L1/L2 调用分别 1/2（总 1 vs 2）是成功语义复用案例预期，不是既有实测。不同模型输出时明确记录候选任务条件是否满足，不强制宣称完全相同结果。

## 7. 验收测试（至少 12 组）

| ID | 必测内容 |
| --- | --- |
| B01 | graph-only begin、staged/committed G2/RR/owner/锁要求，拒绝 legacy、外部报告/TRUE、跨会话、过期事务，SAVEPOINT/误 commit 边界 |
| B02 | 原模板完整性、实际参数重绑定、完整候选结果恢复已剪 B；非法模板/图外边/动态分支保守失败 |
| B03 | 真实成功 A→B、L2 语义复用，actual model callback 计数为 1；验证真实候选行、绑定版本、路径和输出来源；旧 PWS A/X 与新 B/X 隔离，Q4 读自身新写 |
| B04 | 语义 FALSE/UNKNOWN、缺行/不匹配 X、无 plan、未覆盖变化边、控制变化、残余直接 INVALID；实际重新调用 L2，不能假复用 |
| B05 | 精确复用与初始 Valid 的保守处理；Invalid 必重执行，多父/顺序/重复 input，控制与输出边区别 |
| B06 | 参数契约编译/历史 TRUE、完整 PK、跨 SQL、输出 key/字段限制、精确 Numeric >2^53 和小数，恶意 AST/未知类型/跨图/错 edge/旧 A 绑定拒绝 |
| B07 | 原 G0/G1/ERS/SVN/G2/PWS 不变，候选当前真实读/执行 provenance 与新 DataNode/WRITE/RAW 完整，不伪造模型调用/版本 |
| B08 | 同轮 RR 外部两表并发提交后不混读；新尝试重新验证；源权限撤销、DDL、类型不支持或快照错误安全失败 |
| B09 | PWS key collision、多个 staged intents 与历史可见顺序、原 intent 不混入候选、业务表无 DML；discard/rollback 不删除外部行 |
| B10 | 模型失败/取消/非法 JSON/重复结果/不同结果、非当前 step、任意 scratch 注入、partial finish 拒绝；原子性及 ACL/清理 |
| B11 | 同真实并发状态下实际 eager 与 conditional 对照，统计 SQL refresh、模型重执行、复用、规则调用、候选可行性；固定种子多父图参考 |
| B12 | 1.8 新装/1.7→1.8，旧图/旧真实 INSERT 与旧协议回归；全 424 项原测试（报告基线）无回归，不把 skip 算通过 |

正常测试使用普通角色、真实第二连接提交、实际 PostgreSQL 受控读取；管理员故障注入只用于错误路径。模型桩可重复，但必须真的被调用并计数，不能用人工提供的修复决策冒充原生判断。若某场景不受当前受控接口支持，说明边界，不伪造生产历史。至少测试无冲突、pruned-only、semantic TRUE、semantic FALSE、上游结果改变但下游可复用、无法复用、碰撞/失败。运行完整回归和旧 grouped_cleaning。

## 8. 实验与交付

提供 `examples/local_reexecution.py`、`tests/test_local_reexecution.py`、`benchmarks/local_reexecution.py`（或同义命名）、native 独立模块如 `repair_workspace.c/.h` 与 `reuse_contracts.c/.h`，必要共用 helper，扩展 upgrade、README。报告原图/候选 ID 映射、每节点初始状态/决策/原因、当前输入真实来源、谓词结果、实际模型调用与失败、SQL refresh 次数、旧/新 PWS、业务表前后状态。完整历史和原始数据样本保留但不含凭据。

实验重点比较相同工作负载下条件复用与实际 eager 重执行：真实订单成功/失败，适度链/分支或多消费者（例如 8/32/128 LLM，按可运行规模），不同语义通过比例、输入变更范围；每组至少一次 warm-up + 5 正式样本，记录原始 samples/median、环境/误差/限制。分别计 task07/08 验证、workspace/SQL refresh、参数绑定/AST、LLM 回调实际次数与耗时、规则生成调用数/耗时、候选 PWS/图记录与总时间；固定桩不模拟真实 LLM latency，不加任意 sleep 冒充实测。若额外用真实模型，单独报告，不与桩混淆。两种策略需要相同业务快照内容和同等约束，不将外部写入差异/模型非确定性误判性能收益。可记录 original→candidate 全图元数据物化开销，不能称局部图重构性能已经完成。没有完整 OCC/2PL 对照、事务吞吐/提交率、最终正确性证明。

将本文纳入 `docs/BranchLab_09B_Local_Reexecution_and_Semantic_Reuse.md`，另交 `docs/BranchLab_09B_Implementation_Report.md`、Example/Benchmark JSON 及代码测试；在 semantic-cc 增量提交，记录真实起止 SHA、测试命令/结果、偏离与未解决限制。完成条件：真实外部冲突下至少一个 Pending LLM 被 C 端参数化验证后实际复用，并有反例实际重执行；产生独立、完整、可供 09C 使用的候选执行记录和 PWS；原图与业务表不变。经审查后进入 09C，不提前激活或发布。
