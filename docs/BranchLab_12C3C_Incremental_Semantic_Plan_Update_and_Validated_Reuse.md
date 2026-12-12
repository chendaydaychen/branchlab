# BranchLab 工程任务 12C-3C：语义计划增量更新与跨代验证复用

**交付对象：Coding Agent** | **基线：`7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b` / extension 1.18** | **目标：1.19**

## 0. 任务定位与必须保留的边界

本阶段是正式实验 Task 13 前最后一个主要机制开发任务。前置任务：09B 条件修复与参数化输出复用，09C managed generation，10/11 原子最终认证与语义提交，12A/B 锁前审计与原生认证，12C-1 ERS 观察，12C-2/F 冻结静态运行时及回归修复，12C-3A RRF，12C-3B Batch/Transfer。当前主基准建议 Full + Batch 或 Frame + Batch；Transfer 仅实验。默认 full/row 保持兼容。不得为了计划复用改变 C1/C2/C3 的语义定义、最终锁后新快照、真实 tuple token、完整逻辑范围、PWS 约束、原子发布和 receipt。不要同时修复全部大图慢计划；本阶段若发现直接阻塞本功能的慢查询，先保存 nested EXPLAIN，再做局部等价改写。

目标是减少 repair 后不必要的 **plan generation**、重复上下文处理和规则重新推导，不是减少必要的当前图原生编译/安装或证明当前业务数据有效。C1、SVN 与复用契约为三个独立计划 family；模型输出执行 callback 与这三个计划 callback 分开统计。LLM 提供语义信息正确、充分的研究前提仍成立，但该前提不能推出旧规则在新上下文下仍然正确。必须有明确复用适用域和当前证据。系统不推断任务语义，不求助另一个 LLM 判断是否复用，不增加在线模型调用来冒充节省。

基线实测：1000 行 fresh 订单 Frame+Batch 端到端中位数 2593.62ms，候选 context/core/semantics/activation 四类 API（含两次 context）合计中位约 777.94ms。三次计划 callback 均为零延迟 stub；不是实际 LLM 延迟实测。12C-3B 1118 tests，ASAN 扩展专项 150（非整个 PG、未检查泄漏）；1040 正式样本，1010 COMMITTED/30 预期 WRITE_BLOCKED。Batch 仍写完整独立图，Transfer 不减少节点 INSERT。当前大图批次反复扫描、ERS join 与语义路径展开慢样本保留，不能选择性删除。环境已迁移 Z 盘，使用匹配 1.18 基线，不引用旧盘绝对时间做加速比。

## 1. 源码接口与当前缺口（先核对再实施）

- `native/graph_generations.c`：`adopt()` gen0 只记录 ACTIVE/G2_READY，不保存 `core_plan`、`semantic_plan` 原始请求；`replay()` finish 后保存 `g0_digest`；`context()` 分 core/G1_READY semantics；`build_core()` init sets -> apply pruning -> map parent internal SQL ids -> build G1，保存 `{plan,origin}`；`build_semantics()` install SVN -> build G2 -> install reuse -> derived fingerprint -> READY，保存 `{svn_plan,reuse_plan,origin}`；`activate()` 核对 committed G2 与 digest 后原子切换；`bl_generation_check_committable()` 按现有协议审计。不要绕开这些阶段。`derived_fingerprint` 目前未包含所有 shared_sets/set_positions，完整 authority 仍保留；若本任务将其用作 plan identity，必须增加独立完整 identity/audit，不得把旧 digest 当完整证明。
- `native/pruning_rules.c`：`get_pruning_context` 返回 tables、sql、llm、writes、data_flow_edges；SQL record 包含解析后参数/结果/逻辑依赖及本轮记录字段，未含完整 READ 集；`apply_pruning_plan` 不保存原始 plan，允许在 G1 freeze 前 monotonic mask removal。gen0 不能从最终 bitmap 推断原始 `except` 意图或策略。`native/semantic_nodes.c` 持久化原始 `semantic_plans.plan` 及 compiled nodes；`get_semantic_context` 展开有效 numeric binding candidates，1MiB 限制。`native/reuse_contracts.c` 持久化 `reuse_plans.plan` 和 compiled；保护输出与实际 edge/binding 约束独立于固定 SVN。
- `native/repair_workspace.c` 中 `repair_steps(attempt,original,candidate,initial,decision,evidence,...)` 提供执行节点一对一映射。`edge_changes`、REUSE_EXACT/SEMANTIC/REEXECUTE 只证明输出复用决策，不能代替 plan applicability。
- `branchlab/graph_generations.py` 中 `repair_until_observed_valid()` 在 RR finish commit 之后分别获取 context 并调用 pruning、svn、reuse；调用缺失回调时安装 empty 保守计划，调用存在时完整生成。`repair_to_commit` 传递 kwargs；hook after_finish/ready/activate 边界保持。`examples/semantic_commit.py::build` 为 initial stub；`examples/graph_generations.py::candidate_contract` 使用 actual candidate edges 与 records。更新示例可选 1.19 路径；不改变 legacy API。
- `native/frozen_graph_runtime.c` 1.15+ cache 复用的是同一 revision 的 static authority/selectors/compiled AST，12C-3C 不允许把 resident runtime 当作跨 generation 计划证据，不修改其安全生命周期。

## 2. 设计选择：先做整类验证复用，再做有显式适用域的局部更新

提供 `plan_update="full"|"validated"`（默认 full，显式 opt-in）。validated 第一层（C1）实现 whole-family exact semantic-view remap；第二层（C2/C3）在有明确可组合适用域的情况下允许 per-target groups。这里 C1/C2 是实施阶段名称时用 S1/S2 避免与研究 C1/C2 混淆。两层均必须由 native 决策，Python 只负责 callback。禁止根据旧节点 VALID、LLM REUSE_EXACT、SQL_REUSE_EXACT、同 token、同 output、同 task、同拓扑任一单条件放行。缺失证据/未支持模型协议 -> 整类 regenerate；不能默认为空计划跳过用户回调。整个 family 保守空计划仅在原调用明确没有 callback 或用户明确选择 conservative policy 时允许，并记录丢弃优化规则，绝不沿用旧 mask。eager baseline 保持原行为（默认 full），严格 refresh 保持 full/row/full plan，记录 fallback reason。

**适用域前提必须外显**：新 `semantic_view_v1` 是约定的模型输入协议，而非任意旧 callback 的等价输入。原始 context 暴露 graph/id/xid/statement/provenance/metrics 等，旧模型可能依赖任意字段；不能删字段之后宣称任意旧 plan 等价。使用 validated 的初始模型及后续 callback 必须显式选择相同语义视图版本，并承诺仅根据该视图与 task、固定配置生成规则；scope 版还承诺每个 group 在声明的完整闭包下充分，合并后的全部规则联合充分，无跨 group 隐式依赖。此为原研究语义信息正确性假设的具体实例，数据库只验证结构与适用域，不证明自然语言意图。未知 scope/模型版本/提示词版本/配置变更 -> regenerate。无需 LLM 另外判断复用；scope 声明与 plan 一次生成。禁止用模型自行声称 `safe=true` 替代实际检查。未启用新协议的已有 plan 不 retroactively 标记可复用。

## 3. S0：记录初始计划来源与可验证身份

新增受保护的 `plan_reuse_records`（建议每 graph/family 一条，FK graph ON DELETE CASCADE；可按实际方案拆表），`REVOKE ALL FROM PUBLIC`。字段示意：graph / family enum pruning,svn,reuse / protocol_version / view_version / provider_config_id (由 trusted caller 明确配置，非模型伪造权限) / task canonical digest / graph creation xid / source plan 原始 canonical JSONB / accepted provenance (model,stub,conservative,remapped) / scope contract / canonical view digest+必要的完整 view 或可重建描述 / applied-plan fingerprint / status / parent provenance (graph identity,generation,revision,record id) / evidence。记录仅由受控 native API 写入，不允许 payload 携带已经验证的 view/hash/current IDs/authority。哈希只作筛选，命中后完整规范表示比较；如果只存 digest，必须从完整受保护历史重建并比较，否则不启用该路径。使用 existing `BL_EXACT_JSON` 或同等 canonical JSONB text COLLATE C；避免 JSONB 数值等值掩盖 scale；Python exact_json Decimal，绝不 float 化。

初始 graph：新增受控 plan capture 入口（例如可选 `record_initial_plan_source` 与原 apply/install 的同事务封装；接口由实现决定），**必须证明模型实际使用的 server-produced semantic view 与随后安装的计划绑定**。推荐先 `get_initial_plan_context(family,view_version,config...)` 返回 snapshot-free immutable semantic view/nonce；在原 API apply/install 的同一 native 事务内保存已接受原始规则及 context identity。对应状态：pruning 仅 sealed G0、尚未冻结 G1、初始全一 masks（完整审计 universe/positions/边）；svn/reuse 在正确的 G1/G2 install 顺序。若历史存在多次 apply，第一版只支持一次 atomic accepted pruning plan；后续 mask mutation 使记录失效，不可只取最后一次 plan。gen0 adoption 时检查 task/view/task config/安装结果匹配并冻结 provenance；task 在初始 plan 时必须明确传入，不用 adopt 时事后补写匹配。旧图/缺失记录/multi-plan 图直接 full fallback；不能从 bitmap 反推 C1，也不能因 semantic_plans/reuse_plans 有原始 JSON 就假定输入适用域已知。

candidate graph：复用或重新生成的计划都保存同样的新记录，在原 `build_core` / `build_semantics` 的同一事务内安装和保存，分别绑定 G0 digest 和实际 G1 证据。记录必须属于当前 graph creation identity、stage、generation、attempt；由原 `repair_steps` map 生成。迁移 1.18--1.19 不为旧图伪造记录，旧 receipt 不变。legacy 1.18 客户端默认 full 不发送新字段；升级 rollback 可测试。

完整性：记录与旧图 revision、节点/边、sets/positions、mask、plan 安装结果关联。增加 revision 失效覆盖新表或另一个事务性 plan revision；所有更新/删除/TRUNCATE/cascade 都失效。不能使写入 provenance 后产生无限 revision 循环。记录创建在相应冻结阶段时绑定最终 committed identity，必要时两步 seal；后续不能自我更新旧记录。锁顺序沿用 root -> active graph -> candidate row -> scratch -> attempt，再按固定顺序锁相关 plan record/revision（如 12C-2 FOR SHARE），冻结记录的读/写一致性考虑旧 RR 与 concurrent owner mutation。受信任管理员故意篡改测试必须拒绝或重新生成，不宣称支持恶意 superuser；不能以普通 API 无权限为由跳过错误检查。对原生新表纳入相应 fingerprint 或独立审计并由 activation/commit 绑定；严禁减弱旧 derived/authority 审计。若新字段仅用于 future optimization，明确它非最终提交证据；已经安装到 G1/G2 的具体计划继续被原认证保护。

## 4. S1：规范化语义视图、执行节点映射及整类复用

### 4.1 规范视图

设计带版本的 allowlist serializer，从当前冻结 graph 的实际记录生成语义视图，不对通用 JSON 做全局递归删除字段/替换数字。允许去除或规范化的仅是协议明确定义的非语义 identity（graph name/UUID, execution ID, edge ID, DataNode ID, actual physical xid/snapshot, receipt id, timing metrics, provenance wrapper），其余有语义意义的字段必须完整保留。表 OID、完整 PK 及 schema signature、数据列/类型、实际值、数字精确表示、查询参数和谓词、ordered result arrays、模型 task/context/output、真实上下游依赖、控制语义、完整 prior PWS 值及逻辑生产者、logical read kinds/empty result membership、execution ordering、输出字段及 repeated input/control refs 都保留。版本 token 可以作为 opaque observation metadata 只在明确该 plan family 不依赖版本身份的协议下排除；保留外部/自产区别、read occurrences 的版本歧义、同 token 异值异常检查、schema/complete read proof，不把不同版本合并为一个观测。没有可靠类型/表示/identity 证据不启用复用。不要删业务 JSON 中恰好名为 node、id、version、graph 的值。

整类视图保守包含完整冻结 G0 语义历史（包括实际 READ 行/列全集、非匹配行、逻辑范围、私有前缀、实际 writes 与所有执行上下文）；不只比较 ERS 或模型输出。可使用按 SQL/row/column 的有序 canonical digest 加同快照完整等值比较；在明确业务协议允许时只比较 value/semantic provenance，不复制历史 token。读取父/候选 G0 是内部 metadata read，不扫描实时业务表、不把最新外部值混进历史语义视图。真实新业务变化由下轮 RR 和最终锁后认证处理。若当前全视图超过现有 1MiB context 约束或 plan 规模上限，按原规则拒绝/保守 fallback，不用 hash 或截断隐藏不完整 context。内部完整比较可用流式/分段 bounded memory；报告内存限制、bytes 与实际范围。

G1 family views (svn, reuse) 还必须包含 **当前 G1** 的 internal SQL 声明、完整有效依赖路径与逻辑读取、逐 DATA_FLOW 的 effective semantic cell identity 集、binding eligibility / ambiguity / supported type / producer status；原 mask 位位置、svn_id 与历史版本不直接复制。reuse contract 还包含全部实际 INPUT/OUTPUT/CONTROL edge 对应、output fields 及 dynamic-key witness scope。不能用 G0 view 相同推出 G1 相同。C1 remap 后需要用当前 universe 重新编译，若当前 C1 结果不同，必须重新判断 SVN/reuse eligibility。

### 4.2 ID mapping

从 `repair_steps` 取得 source execution id -> candidate execution id；校验 attempt 完成、同 logical transaction、source 是当前 ACTIVE、candidate BUILDING/G0_READY 或 G1_READY、唯一完整覆盖、实际 SQL/LLM kind/event、实际有序 request references、实际 relation OID 与 schema。通过对应 `(mapped_src,mapped_dst,type)` 查实际 candidate edge，验证端点与角色；不能只按 event 名找或根据 ID 偏移计算。保留原 order/duplicates；禁止映射业务 PK/输出 numeric ID。以 typed AST/plan schema traversal 对明确的 ID 字段进行 remap。任何缺失/重复/类型错误/拓扑不一致 -> 不复用（历史损坏则拒绝）。父 data_id、universe_id、mask bit position、svn_id、intent UUID、snapshot、version token 永不直接跨代引用。首版不改固定 row key / column / constants / predicate AST。动态绑定只重映射已经显式声明的 `upstream_output.node_id`，现有 compiler 从当前实际 output 解完整 PK；绝不把 A 替换成 B 猜测语义。

映射字段表：
- pruning `{version:1,rules:[{source_sql_id,target_llm_id,table_id,remove_rows:{mode,row_ids},remove_columns}]}`：仅两个执行 ID 映射；`table_id` 必须相同实际 OID；row ids/columns 不改，`except` 不会自动适用于新增/变化候选集合；重新编译每条 rule 到新 universe。
- SVN `{version:1,rules:[{rule_id,protected_result,bindings:[{name,source_sql_id,table_id,row_id,column_id}],predicate}]}`：映射 protected_result 与 source_sql_id，保持固定绑定、predicate、rule_id，重新 compile/install，历史 TRUE 必须以候选实际值重新验证，所有 guards 独立。
- reuse `{version:1,contracts:[{contract_id,protected_result_id,output_field,covered_input_edge_ids,bindings:[{name,source_sql_id,table_id,column_id,row_key:{pk:{kind:fixed,value|kind:upstream_output,node_id,key|kind:protected_output,key}}}],predicate}]}`：映射 target/source、实际 edge ids、upstream node_id；其他字段严格保留，当前 candidate output/eligible numeric witness 与覆盖关系重新检查。不可把旧 compiled bindings 或上轮 reuse TRUE 当证据。

### 4.3 整类决策伪代码

```text
try_plan_reuse(family, transaction, attempt):
  assert original stage, committed candidate, original locks and frozen fingerprints
  load accepted parent plan record and prove installation matches it
  if missing/incompatible view/config/task/revision: return NEED_PLAN(reason)
  validate execution mapping, derive complete parent and candidate semantic views
  if exact semantic views differ: return NEED_PLAN(reason)
  remapped = schema_typed_remap(parent.accepted_plan, map)
  validate plan schema and candidate applicability using original compiler
  return REUSE_EXACT_VIEW proposal bound to this candidate/stage
```

验证复用结果不是 commit authorization。推荐 native `try_reuse_candidate_core` 原子验证+build G1 或返回 NEED_PLAN；`prepare_candidate_semantics` 分别决定 svn/reuse，`build_candidate_semantics_incremental` 在一个事务内重验证并安装两者；命名可调整。若 proposal 与 install 分两次 API，所有证据服务器存储并绑定 candidate digest/revision/family/attempt/config，install 时重验，禁止客户端提供 'reused' origin、自填 token/hash/coverage；也可直接重算 proof，需计成本。无可用 proposal 则使用原 full context/callback/build API。original build_core/semantics 的 origin 白名单不能由外部直接扩展为 remapped 免证明。旧 API 的 strict retry 保留（建议用精确 JSON 比较，数组顺序及 Numeric scale 不可变）。

## 5. S2：有显式适用域的局部规则更新（核心扩展）

整类比较在任一业务值变化时可能失效，尤其订单 A->B。必须明确报告这一事实，不能将所有 repair 都说成 plan HIT。为了让局部更新在独立分支有效，新增可选 `scope_v1` 模型协议，不自动给旧规则推断 scope。**先完成 S1，若 S2 的适用域证明不可靠，必须保守回退全 family，不得降低安全条件换命中率。**

scope group 单位为 family + target LLM event/mapped id；pruning 可进一步按实际 DATA_FLOW edge 分组但首版按 target，SVN 以 target 的所有 mandatory guards 为整体（不能独立删除一个 guard），reuse 按 target 的完整 contract（现有一 target 一 contract）。显式覆盖每个 eligible target，包括 empty rule group；空 group 是真实保守决策，不意味着无关。scope contract 由首次 plan 生成器随计划给出，声明所有 target group 的输入闭包充分，target 之间无未声明语义依赖、所有 group 联合充分；native 只允许预定义 scope 类型，不接受任意表达式或模型自行选择忽略字段。默认 `whole_transaction`；可选 `target_ancestor_closure_v1`：从目标的 actual DATA_FLOW/OUTPUT/CONTROL/RAW 与 SQL resolved bindings/request 引用追溯全部祖先，并包括该祖先实际 READ full rows/cols/membership/parameters/ordered result、actual task/context/output、prior own intents、控制及所有相关 writes/consumers 下游约束。因为目标 output 的任务意义可能取决于全局订单写入、其他分支或共同优化目标，**闭包不足时必须扩展到全图**；不能自行假定 graph ancestor closure 完整。对可组合任务，首次模型明确声明该 group 独立且仅依赖协议定义的 scoped view；若有跨 target 约束、共享预算、全局选择、改变下游 writes 或 scope membership，保守纳入这些依赖或 fallback whole. 不引入自由形式 applicability AST，也不将 SVN 谓词 TRUE 当规则适用性证明。

建议首版支持更容易审计的 `independent_branch_v1`：明确分支执行节点集合及全局 task/config；native 检查集合包含所有 actual ancestors、数据/控制/RAW/binding deps、完整下游 observable uses（需要时延伸至写入/消费者）；所有跨 group 依赖都显式包含在 view 或导致 whole fallback。允许两个独立分支分别产生独立订单/结果；共同写入的订单 A->B 很可能两个 group 均 miss，这是正常结果。模型声明 scope 意图正确是研究前提，不由 native 从拓扑推导自然语言独立性。对明确声明的 scope 不变且相关 schema/G1 paths/own provenance/实际 values 全等的 group 允许原规则 remap；变化值即使被剪枝/guard TRUE 也不视为 scope 不变。不能忽略一个非匹配行、范围变动、输出消费者或新的绑定候选。没有跨 scope 完整性/联合充分承诺时使用整类再生。

局部生成协议：native 返回 `REUSE_GROUPS` 与 `NEED_GROUPS` 列表，保留稳定 group key、原因和 server-generated context；每个 family 至多一次 callback 接收所有需要重新生成的 group 与保留 group 的明确边界及必要全局 task context（若需要全局 context，诚实统计 bytes，不宣称 token 缩减）；callback 只能返回完整替换这些 group 的 plan + scope declarations，不能修改保留 group、遗漏 eligible target、向其他 group 注入规则。合并时 native 检查 target coverage、唯一 rule/contract IDs（碰撞 -> 整类 regenerate，不偷偷 rename）、schema、完整 graph references、scope/plan identity 及联合充分 contract；先生成 canonical 完整 family plan，再走现有 compile/apply/install。局部 proposal 无法合并 -> 退回原 full callback，一轮内 fallback 次数有界并完整统计；不得先 apply 一半 plan 再接续。首版若没有独立 callback 协议，直接 whole family callback，不把整类生成包装成局部更新。scope_v1 不允许同一个 guard 被拆到多个 group；保护同一 output 的所有必需 guards 联合安装。每次重新生成 group 可更新 scope declaration；变化后要重新核对全部 group 的独立性与联合契约。

复用统计分别区分整类 callback skipped、局部 group reused、局部 regenerated、全部 regenerated；局部复用仍可能需要 1 次 callback，不能把 group 数当 callback 次数。未发生 repair 不产生任何 plan preparation/context/callback；没有 callback 的 baseline 不得计为节省模型调用。模型生成新 scope 的耗时与输入开销必须记入初次计划建立。禁止为典型订单自动 A->B 重绑定固定 C1/SVN；若未来要支持真正的参数化 C1/SVN 模板，需要独立明确模型协议与 applicability 证明，本阶段不添加。

## 6. S3：安装、失败、生命周期与完整性验证

保留 1.18 物理阶段：RR replay + finish G0 commit -> core context/proposal -> G1 commit -> semantics context/proposal -> G2+reuse commit -> activate commit -> 新 RR observation -> 最终 commit。LLM 计划 callback 不在业务强锁下执行，不持有跨 callback 的 native pointer 或数据库事务锁。读上下文后业务表变化不会改变 frozen candidate history；当前是否可提交仍需原 validation/final certificate。若 parent/candidate revision、digest、expected_generation、owner/backend/start、attempt、stage 在 prepare 和 install 间变化，拒绝 stale proposal，重取当前上下文；不在旧目标上写入。记录全量生成 fallback 的原因，当前真实非法计划按原 compiler 拒绝，不能吞掉任何 ERROR/取消/OOM/死锁/权限异常后将其视为 HIT。仅明确不适用的合法旧规则走 NEED_PLAN；compiler failure 若属于正常重映射不适用，应在受控 subtransaction 回滚全部 tentative work 后 fallback，若来源损坏直接拒绝。选择先 validate 再原子 apply，避免捕获任意 SQL error。

建议 S1 使用 per-family完整上下文证明和原生原子安装；S2 再增加 partial group proposal 记录（FK attempt/graph, no PUBLIC grants, bounded count/bytes, cascade cleanup）。完成/失败/discard/cancel/rollback 生命周期继承原状态机；未完成 proposal 不可用于 activation；旧 parent 保持不可变；两轮、三轮修复只能从当前 active parent record 向直接候选映射，不能跨过 lineage 选择任意祖先。新 generation 的 static cache 重新 build；新 plan provenance 不复用 parent revision/Witness。最终 commit 不依赖 plan generation 是否命中，保持现有完整 raw checks、semantic guard coverage、locked frame、receipt。

## 7. Python 与 API 交付

`repair_until_observed_valid(..., plan_update="full", plan_protocol=None, ...)`，`repair_to_commit` 透传。新语义视图模型 callback 与 legacy callback 通过明确协议区分，不能在默认路径悄悄改变 callback 输入。validated 需要明确协议/config id；不支持的旧 extension/旧 graph 明确 `requested_mode=validated, actual_mode=full, reason=...` 或拒绝不支持配置（默认兼容 1.18）；strict refresh 强制原策略。`after_finish/ready/activate` 不变。若 requested validated 但 scope/records 不支持，按原完整 callback 生成，并可在当前 generation 使用新协议正确记录新计划（仅当 callback 实际使用新视图，不能追溯标记旧 context）。对于无 callback 用原 empty conservative 计划；不能把已有非空计划默默移植到用户希望 conservative 的调用。回调配置改变时 whole family miss。API 不允许 raw frame、opaque authority、arbitrary SQL、任意 node map、parent plans 由用户直接注入或覆盖旧记录。测试重试相同请求返回相同结果；不同请求拒绝，若已经 READY 不能再替换规则。

`plan_update_stats`（至少每 generation/family）：requested/actual, source/candidate identity, protocol/config, source record availability, exact-view result, group counts, reason codes (missing_record, legacy_protocol, task_changed, config_changed, scope_changed, full_view_changed, g1_changed, invalid_mapping, unsupported, stale_proposal, ...), mapped rule/edge counts, reused/new groups/rules, actual callbacks attempted/succeeded/failed/fallback（含 partial callback）、input/output bytes（真实 token 仅 provider 提供或明确估计）、view build/compare ms、map ms、compile/install ms、context bytes/ms、G1/G2 build ms、fingerprint/activation ms、metadata storage bytes/memory proxy；LLM execution callback 数另列。保留整个 lifecycle timing、真实发布结果、failure/collision/repair count。区分 `REUSE_EXACT_VIEW`（适用域不变）、`REUSE_SCOPED_GROUP`、`REGENERATE_FULL`、`REGENERATE_GROUPS`、`CONSERVATIVE_EMPTY`。非有效复用时不能伪造 skip/zero cost。report 不属于 commit authority。

## 8. 示例与预期行为

订单 A.price 8000->12000 导致 A 移出范围、L1 选择 B，L2 仍选择 X（B.weight <= X.capacity 且 X 在当前 eligible logistics 结果内）。旧 C1 `remove_rows except A` 禁止自动改成 except B，旧固定 SVN A.price<=10000 不适用 B；即使物流查询 Q2 完全相同，也不能仅据此认定 L2 group 不变，因为上游选择和实际订单约束改变。默认 full family regenerate，当前编译后才可激活。显式 parametric reuse contract 可以在 repair 中按旧 09B 机制验证 X 是否仍可保留；**它允许 LLM output reuse，不自动允许把旧 plan family 移植到新 generation**。新 generation 的 contract 需要适用域证据与新编译。

独立双分支测试：分支 A 产生独立订单/清洗结果且数据变化，分支 B 的完整 scope（包括自身上下游约束与实际 writes、schema、task 和 G1 coverage）不变，初始模型明确声明两个独立且可组合 groups。C1/SVN/reuse 中 B group 可以 remap A family 的不同 group 重新生成；如果有跨分支预算/共享写入/控制依赖则扩大全局 scope 或 miss。若某 family scope 全部不变（例如仅物理版本刷新而语义视图完全不变、独立 family 无任何 changed group），可省掉一次 callback；若另一 family 仍需生成，分别统计。严格 refresh 保持原入口；普通 repair 同值更新不一定触发 repair，不能把 NO_REPAIR_NEEDED 当 plan reuse 测试。用真实额外 invalidation 或支持的 normal repair 构造有机会命中的场景，并明确触发原因；不要制造假 report。

## 9. 正确性测试与差分验收（12 组）

| ID | 必须覆盖 |
|---|---|
| C01 | 原 1118 项测试全通过；1.18 升级/回滚、旧图/旧 receipt/default full 兼容；初始 raw C1 record 缺失/multi-apply/后来 mask 变更必须 miss，不推断规则。|
| C02 | 真实 source/candidate mapping，新 ID、重复输入/control 引用、复合 PK、numeric 9007199254740993、Unicode；业务 JSON 字段名碰巧与系统字段相同不被重写。|
| C03 | 完整语义视图精确相同而 opaque graph/ID/版本身份不同，合法命中；参数、结果顺序、task/config/provider、Numeric scale、非匹配行、逻辑范围、own prefix、write binding、schema/类型变更分别导致正确 miss。|
| C04 | A->B 订单，旧 fixed PK/except A/SVN 不盲目迁移；B.weight<=capacity/false/unknown、残余路径、多个 mandatory guards，保持原 LLM 决策与 final behavior。|
| C05 | 只 changed G1 mask/required route/coverage/ambiguity 即使 G0 view 相同，SVN/reuse 必须重新判断；C1 仍须按当前 universe 编译。|
| C06 | scope_v1 独立分支 HIT+MISS，empty group/全部 HIT/全部 MISS；真实多 LLM、fanout、跨分支控制、共同写入、共享预算声明、未知 scope/联合契约缺失 -> whole fallback；局部 callback 越界/遗漏/ID 冲突拒绝。|
| C07 | typed remap 所有三类 plan fields；dynamic binding 重映射 upstream ID 后用真实当前 output 解完整 PK；固定绑定不改；old edge_id/DataNode/universe/SVN token 注入拒绝。|
| C08 | metadata ACL、proposal forge、父记录 plan/ctx/hash/graph identity/revision 篡改、shared position/mask、旧快照与修改竞争、prepare/install 间 stale stage/generation；锁顺序/回滚/级联失效。|
| C09 | core 或 semantics 安装中途失败、callback 错误/超限、重试相同/不同请求、discard/cancel/unfinished attempt、两轮和三轮修复 lineage；不出现部分计划、旧图修改或业务提前发布。|
| C10 | 真实外部 writer 在 finish/context/build/ready/activate/final 之间变化；phantom/collision/DDL/privilege/guard false，最后仍走原 RR/锁后认证；旧 receipt repeat 不能被计划路径绕过。|
| C11 | >=100 seeded real-PG paired/differential cases，实际 pruning/多守卫/parametric contracts/独立 scopes/变化范围/复合 PK/scale/own prefix，覆盖 actual hits/misses/partial/fallback；比较确定性 oracle 生成的计划经 ID map 后的规则、实际 mask/ERS/coverage/guard eval/propagation/repair choices/最终 DML/receipt status。|
| C12 | 1MiB plan/context、group/rules/binding limits、memory allocation/fault/cancel、ASAN 扩展专项，旧 native/frozen compare 构建 + 新 plan compare；常规与差分构建均完整回归。|

差分注意：真实 LLM 非确定性，即使上下文相同也可能返回不同充分计划，因此一般不能要求任意 LLM 再生成 JSON 与旧 plan 字节一致。测试使用固定 deterministic oracle stub（只基于所声明的 semantic view 或 scope），同 snapshot/冻结 history 比较映射后完整逻辑计划和原 compiler 结果；另外用不同但同样充分的策略验证保守 fallback/正确性，不把模型输出一致当数据库普遍保证。可在 debug compare 中重新生成 oracle plan（Python 测试，不 native 调用 LLM），比较 actual full vs reuse compiled mask/ERS/semantic routes/最终 outcome。所有 modes 的 current DataNode version 必须来自真实观测，不能归一化为旧 token；不同独立试验物理 token 不同，按各自真实 tuple 验证。记录 seed 和完整失败案例；禁止 100 个随机案例全 fallback 当完成复用验收。建议 >=20 whole/group hits、>=20 misses、>=20 mixed groups，余下自由覆盖。旧 12C-3B ASAN 范围说明保持。

## 10. 性能实验与验收目标

固定 1.18 baseline `7fb0d59` 与同版本 1.19 FULL/VALIDATED，主对照同一 native build、相同 observation/replay/materialization（优先 incremental + full/batch，另 Frame+Batch 做复测），同一固定任务、相同业务数据变化、相同 oracle、同一提交模式。两组初始 plan protocol/initial view capture 一致以隔离复用收益，另 legacy full 测记录和视图的新开销。相同 workload/catalog/seed 交替执行，fresh 每样本独立库或等价初始化，growing 轮换顺序保留所有目录状态；每组一次 warmup、>=10 formal（P95 nearest rank n=10 等于 max，不能当稳定尾分布）；主场景 100/1000 行、单轮/两轮/三轮、1/4/16 个独立 target 或重复读取、0/25/50/75/100% groups 可复用、mixed family hits、A->B 必须重生、无 repair、strict refresh、collision、失败。至少一组真实语义提交模式与 strict/exact 控制。大图 5000/10000 若现有容量允许，不放宽上限；当前已知慢计划作为限制明确列出，不删除。保留真实 business DML、selected IDs、guard status、callback counts、plan input/output bytes、初始建图/plan capture/freeze、RR replay、plan prep/map/proof/compile/install、activation、后续观察、final locked cert/COMMIT、生命周期。报告 paired sample、median/p95/min/max、raw JSON SHA/environment/settings/commit；如果外部原始文件本地 Z 盘，提交可审阅紧凑样本及路径/hash。

主实验用零延迟 deterministic stub 测数据库实际开销。另用固定 100/300/1000ms 可控 callback 延迟做 sensitivity（明确模拟不是实际 LLM 服务时延，所有策略一致），可选真实模型实验单独标注模型/配置/输入 token/响应时间/样本数，不把网络波动当数据库性能提升。每个 repair 的真实 callback 次数从调用记录计，不以 rule/group 数推导。对 all-hit 的三类计划均存在 callback 的负载目标 3->0；对 two family hit 一 family miss 3->1；对 partial group 但三类均需要 callback，可能仍 3->3，此时仅报告 scope/bytes 和实际耗时差异。订单 A->B full miss 允许 3->3，必须报告；不得通过人为省略 callbacks 或固定返回空 plans 获得收益。无 repair 不应产生额外 plan generation。

硬门槛：原测试全通过、>=100 有效差分、所有当前计划重新原生编译、旧 plan 适用性无法证明 100% 保守 miss、无跨代权威/当前值/TRUE 缓存、合并与安装原子、业务发布正确；真实 no-repair 无额外计划调用；全命中负载 actual plan callbacks=0（原对照每轮3次且均真实提供），合法 partial scope 只再生受影响 groups，旧/不支持策略按原 full。性能目标（不是实测）：可复用负载语义计划 callback 次数减少 >=50%（指定 family-hit workload）；局部计划生成上下文/输出 bytes 减少 >=30%（明确 scoped callback 实际输入，若需要完整 context 如实报告）；plan processing+build+activation 无延迟 stub 中位耗时减少 >=20% 为目标；包含 300ms 模拟 callback 延迟的 high-hit repair-to-commit 中位减少 >=20%；all-miss 端到端退化 <=15%，初始 plan capture/freeze 退化 <=20%，no-repair 路径 <=5%（同机匹配基线，噪声说明）。C1/SVN/reuse 本身重编译与完整图构建仍需执行，不能规定暖路径编译为0。本次不要求每个 workload 达到加速，也不能把非命中定义成错误；若 S2 增益不佳，保留 S1 和明确实验 opt-in，写清尚未实现的内容；所有失败或部分未达标目标不得改指标或删样本。Task 13 正式实验前冻结可复现实验配置，主方案不得声称跨代物理共享或所有规则自动迁移。

## 11. 提交与验收材料

分阶段提交 S0 (baseline+provenance+protocol), S1 (whole-family remap), S2 (scoped groups), S3 (managed integration/atomicity), S4 (tests/benchmarks/docs)。每阶段先回归；不要把不相关重构混入。建议新增 `native/semantic_plan_update.c/.h`，保持原编译器与 generation 状态机单一实现；migration `branchlab_g0--1.18--1.19.sql`、control/Makefile、Python adapters/examples、tests/test_incremental_semantic_plans.py、benchmarks/incremental_semantic_plans.py（名称可调整）。提交 `docs/BranchLab_12C3C_Implementation_Report.md`、`..._Benchmark.json`、`..._Validation.json`、必要 Profile 与原始采样索引。报告区分代码 SHA/benchmark SHA、模型协议和 scope 假设、每阶段完成/未完成、tests/CI/ASAN 实际范围、actual calls 与真实发布；明确高命中与全 miss、性能瓶颈与限制。不得提前开始 Task13 或修改用户的研究问题。待 review 后决定是否冻结主方案。

## 12. 参考基线（固定链接）

- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/native/graph_generations.c
- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/native/pruning_rules.c
- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/native/semantic_nodes.c
- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/native/reuse_contracts.c
- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/branchlab/graph_generations.py
- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/docs/BranchLab_12C3B_Implementation_Report.md
- https://github.com/chendaydaychen/branchlab/blob/7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b/docs/BranchLab_12C3B_Benchmark.json

本文为工程设计规范，尚未实现代码或执行 1.19 测试，接口命名和内部表结构是建议；实际实现须保留上述语义与安全边界。
