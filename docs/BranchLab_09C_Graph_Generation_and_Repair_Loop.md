# BranchLab 工程任务 09C：依赖图版本更新与多轮事务修复

版本 1.0 | 实施规范 | 基线 `5e5ecb22969048b77ff39289ee2b70b76c442219`

## 0. 目标与边界

- 仓库 <https://github.com/chendaydaychen/branchlab/tree/semantic-cc>，仅在 semantic-cc 分支实施。开工检查 HEAD、工作树及基线祖先关系，保留用户改动。阅读 01–09B 规范、报告、native/README.md，重点检查 `native/repair_workspace.c`、`native/reuse_contracts.c`、`native/private_write_set.c`、`native/conflict_validation.c`、`native/invalidation_propagation.c`、各派生图模块及 1.7→1.8 DDL。
- 延续本机 WSL、PostgreSQL 16.6、C/PGXS/SPI；Python 只负责调用模型、编排物理事务、薄 API、测试及实验。扩展建议 1.8→1.9，保留旧升级链。不得改 PG 内核、main、旧 BranchLab 发布协议。
- 目标：同一逻辑事务内，在真实并发修改后完成 09B 修复、候选派生图重建、单活跃图原子切换；新图可再执行 07/08/09B，至少完成两次真实修复。保留历史和实际模型执行/复用出处，不发布业务数据。
- 本阶段选择完整候选 G0 + 完整派生图重建，不实现图结构增量迁移、动态分支、通用 SQL、通用约束、UPDATE/DELETE、模型质量优化、跨后端接管。09B 的全 SQL 刷新仍保留。任务 10 才解决最终读版本验证、写约束与原子业务提交；本阶段不能声称 ACID/可串行化或授权提交。

## 1. 真实基线与设计原则

1.8 已有 `repair_attempts(id,source,scratch,xid,started_at,report,eager,finished)`、`repair_steps(attempt,original,initial,candidate,decision,evidence,step_token,model_request,model_output)`、`reuse_plans`，以及 `begin_repair`/`advance_repair`/`record_repair_output`/`finish_repair`/`get_repair_attempt`/`discard_repair`。finish 只封存 scratch G0，尚无 G1/G2；普通 dispatcher guard 拒绝候选除诊断外的操作。不要通过删除 attempt、临时解除通用 guard 或直接让客户端修改目录绕过这一限制。

原图 G0/G1/G2/ERS/SVN/PWS 始终冻结；候选用新 graph ID、原生真实读取版本、新 SQL/LLM 节点 ID、新 staged:UUID。候选 LLM 已区分 executed/reused_exact/reused_semantic；新的上下文来自候选真实输入，不把历史复用伪装为重新模型调用。保留 source_graph/source_node/source_validation_id/repair_evidence，支持连续两轮乃至多轮追溯。不跨图引用节点、位图、DataNode 或 intent ID。

## 2. 最小单活跃版本目录

建议新增两张内部表（字段允许按实际实现调整，保留语义）：

```text
logical_transactions
  transaction_id       server-generated UUID PK
  owner/backend/backend_start   与既有 graph 会话身份一致
  active_graph         FK -> graphs
  generation           nonnegative integer
  status               ACTIVE | CANCELLED （取消也可直接删除）
  max_repairs          受限正整数（默认 3，上限例如 10）
  attempts_started     已启动的修复次数（含已提交的失败/废弃尝试）

transaction_generations
  transaction_id
  graph_id             UNIQUE FK -> graphs
  generation           logical generation (candidate = parent+1)
  parent_graph_id      nullable for generation 0
  repair_attempt_id    nullable for generation 0; existing attempt provenance
  state                BUILDING | READY | ACTIVE | RETIRED
  build_stage          G0_READY | G1_READY | G2_READY
  created/activated_at optional
```

一事务仅一个 ACTIVE、一个待处理候选/attempt；候选 generation 不等于已激活版本数。以 graph ID/attempt UUID 唯一标识候选，不以可重试的 generation 编号作为身份。保证 active_graph、generation、ACTIVE 行和父子链一致；采用目录唯一约束与服务端事务校验。无需多分支调度、独立图复制服务或跨 session recovery。取消可直接清理目录而不是保留空壳状态。

采用显式 `adopt_transaction` 将已经提交、封存、staged、完整 G2、1.8 原始模板可重放、同会话的 standalone graph 纳入 generation 0。拒绝 legacy、未完成图、已是其他事务成员、作为其他 attempt 的 scratch 或已有未处理 attempt 的图。重复 adopt 同一有效源可返回原身份或明确拒绝，不创建重复事务。已安装 reuse plan 可为空/缺失（保守不做语义复用）。以实际检查为准，不靠客户端声明。旧 standalone 09B API 保留原行为，不能借其绕过 managed lifecycle。

所有 managed 写操作以逻辑事务身份为入口；服务端验证 session_user/PID/backend_start，锁事务目录行，再校验 active graph、期望 generation/attempt，按统一锁顺序锁图/attempt。旧图与候选仅开放受控诊断；普通 graph API 对 managed 图的 mutate/release/begin_repair/advance/discard/derive/validate/propagate 等不得绕过 active/attempt 检查。active 的普通只读诊断可保留；新一轮验证和修复统一走 managed 接口。内部限定操作复用 C helper，不能通过公开 arbitrary operation 转发器绕过 guard。目录 ACL 与旧表一致，跨会话拒绝，即使登录相同。管理员不在隔离威胁模型内。

## 3. 事务轮次与可信验证

建议 `begin_transaction_round` 在一个新显式 READ WRITE REPEATABLE READ 中，针对当前已提交活跃 G2 做恰好一次原生 task08（07+08），不得接受客户端报告、节点状态、snapshot、旧验证 ID 或 supplied results。复用 09B 的 begin 内部实现：拆分“检查/验证”和“由本次可信内存报告创建 attempt”；不重复读取业务快照，不使用外部 report 生成候选。保留原 standalone begin API 的语义。所有候选读、模型交互、finish 仍在同一顶层 RR/xid（继承五分钟及 1000 步限制）；09B 内部实际模型回调和重放算法不改。

分流顺序：

- 若 private_write_observations 中任何 KEY_COLLISION，返回 WRITE_BLOCKED，保留证据，不自动更改业务主键、删除外部行或激活候选；首版由调用者取消/明确终止。正常存在的 unresolved write/own obligations 不等同于执行 Invalid。
- 若 Invalid/Pending 均空，返回 NO_REPAIR_NEEDED，本轮执行结果不要求修复，仍保留全部 version_changes、逻辑/own/write 义务，`authoritative_for_commit=false`。不自动创建新图，也不假装已修复物理版本。任务 10 接管最终检查。若有效不可验证证据与状态不一致，失败关闭。
- 若存在 Invalid/Pending，检查 max_repairs 和未处理候选，创建独立 attempt + scratch staged graph，记录本轮身份并增加 attempts_started。返回 REPAIR_STARTED（含原生报告）。Pending-only 亦须保守处理，不能当作全 Valid。
- 到达限制返回 REPAIR_LIMIT（仅在确需修复且没有预算时）。不无限重试。物理 rollback 撤销该轮新增目录记录与预算增量，因此 Python 编排还须有限制地计数所有启动尝试和异常，不以可回滚目录计数作为唯一防无限循环措施。

只由已核实的 active generation 开始 repair；advance/record/finish 绑定同一 attempt、parent、generation、xid，使用原有 token/幂等规则。finish 后原子标记 candidate G0_READY，并保留原 graph 活跃。候选元数据可以 COMMIT，此后在新短事务中生成语义计划、构建派生图；不再持有 09B RR 等待规则生成。误 COMMIT 半成品、期限过期、模型异常、SQL 失败：不能继续推进，原图保留，可 discard；rollback 不留下候选或半图。禁止在任何接口执行真实业务 INSERT。

## 4. 候选派生图重新构建（核心）

按固定流水线执行；各阶段需要验证候选完整性、finished attempt、唯一完整 original→candidate 映射（事件、kind、拓扑、snapshot、真实 PWS 与 LLM 来源/决策证据）和 parent 仍 active。不要直接拷贝旧图的位图、固定 SVN、ERS、coverage、reuse plan 或数据版本。源 G0 的 internal_sql_ids 只能由运行时根据可信映射逐项迁移为候选 ID，并重新通过 G1 的只读/全部使用已追踪等结构检查；不确定则不声明。C1/C2/复用契约的语义正确充分仍是研究假设。

### 4.1 G1 构建

- 专用只读候选上下文入口：基于候选 G0 的实际 SQL 结果、当前历史数据/版本、原始任务要求、LLM 真实输出及其 execution_origin/原节点证据、当前输入引用、暂存写意图，生成现有 C1 模型上下文。对 reused 节点明确标注其原模型调用未发生在新上下文，新的输入是经验证可支持该输出的候选依赖。不能把复用说成实际新 LLM inference。
- 运行时调用剪枝模型一次（可选合并后续规则生成，非本任务要求）。使用真实候选 ID、候选表/行/列。服务端复用 init_effective_sets、compile/apply_pruning_plan、build_core_graph；G1 构建一次原子完成。空规则 `{"version":1,"rules":[]}` 合法，未生成可靠规则则使用空计划，保留物理读依赖。若不能证明内部 SQL 声明，则使用空声明；不强制 C1 缩减。不同计划不可在同候选累计剪枝。
- 记录 canonical 计划与来源（model/stub/conservative fallback）、G1 标记。阶段幂等只对同一已安装计划与声明；拒绝替代计划。异常使该阶段全部回滚，不能只回滚部分 mask。

### 4.2 G2 与下一轮复用契约

- 从已冻结候选 G1 生成现有 SVN 上下文；语义提供方基于新输出生成固定规则。例如 A 被 B 替代后，S1/S2 应绑定 B 的实际候选 DataNode，S3 应绑定 B 与 X（若 L2 选择 Y 则绑定 Y）。所有绑定由原生 05 接口检查历史 TRUE、类型、有效路径、确切版本，06 构建新覆盖层；不靠替换字符串或旧 ID remap 直接迁移 fixed predicate。
- 同时生成新一轮 09B 参数化 reuse plan，明确覆盖新候选 DATA_FLOW/OUTPUT edge IDs，核对 protected ID-only 输出和实际匹配行/动态绑定证据。可以复用语义提供方既有参数化模板作为生成输入，但默认重新生成/安装（首版不要求自动模板迁移）。若不能可靠生成，使用空 `{"version":1,"contracts":[]}`，后续仍允许精确复用和保守重执行。旧合同不能假定对新输出仍成立。普通 fixed SVN 仍不覆盖执行输出。
- 实现 `build_candidate_semantics`：在同一个短物理事务中 install_semantic_nodes、build_semantic_graph、install_reuse_plan、校验完整性后标记 READY/G2_READY。仅在候选 G1 已冻结时执行；空 SVN 和空 reuse plan 合法。任何一项失败则全部回滚至 G1_READY；允许显式保守空计划重试或 discard，不静默掩盖系统异常。禁止外部传入 compile 结果、覆盖路由、DataNode 版本或评估结果作为可信证据。
- 若需现有语义上下文依赖 G2（以实际接口为准），可从候选 G1/真实 G0 先提供固定规则上下文及新执行边/匹配行供 reuse 计划生成。不要为了生成 reuse plan 允许任意客户端修改候选目录。实际 schema 与 API 适配需记录。
- 语义生成失败的 fallback 可明确使用全部空计划；如果某阶段已成功冻结，不得原地重置，允许只对尚未安装的后续阶段采用空计划；若要改变已冻结阶段则 discard 整候选。所有语义调用次数和耗时（包括失败调用）分别计量，不混入业务模型调用。

## 5. 原子激活与历史保留

`activate_candidate(transaction_id, expected_generation, attempt_id)` 必须在短物理事务中由原生 C 完成。核对 owner、parent 正是 active、候选 READY、G0/G1/G2/SVN/reuse/PWS 全部真实存在且完整、映射一一对应、没有不明写入；已有写意图 key collision 证据不能直接忽略。验证候选与任务 09B 完成时的冻结历史一致。普通角色不能直接改目录。然后在同一事务：

```text
old.state = RETIRED
candidate.state = ACTIVE
T.active_graph = candidate.graph
T.generation = old.generation + 1
```

保留 repair_attempt/steps 和原图 provenance；09B 的 scratch guard 必须扩展为基于 managed membership/active status 的精确授权，而不是删除 attempt 或对所有 finished scratch 放行。允许新 active 图成为下一次 repair source（旧 attempt 仍在目录），拒绝退休图或未激活候选作为 source。相同已成功激活的 token 重试可返回同一结果（仅在仍为对应 active 时）或明确 ALREADY_ACTIVATED；过期 generation 一律拒绝，不回切或递增两次。任一步失败/rollback，原活跃指针和原 PWS 保持不变。检查事务子事务原子性、故障注入和并发/跨后端拒绝。

激活只是逻辑版本切换，不是数据库提交。09B RR 与新一轮观察间外部可继续提交；激活不声称新快照仍最新。必须以新物理 RR 再验证新活跃图。候选图中旧 staged PWS 与新 PWS 是不同命名空间，最终任务 10 只允许 active PWS 参与发布；历史 PWS 不合并、不复制为活跃写集、不重复发布。当前没有发布 API。

## 6. 生命周期与清理

- `discard_candidate` 只允许当前尚未激活的候选及其 attempt；删除 scratch、派生图、意图、steps 等，保留 active 和退休历史。已经激活的 candidate 不允许用旧 09B discard 删除，退休图亦不允许 standalone release。处理中途误 COMMIT 的 attempt 可在原会话 discard；未提交失败由 rollback 处理。
- `cancel_transaction` 在一个物理事务内移除整个逻辑事务的全部 managed 图、候选、历史 PWS、attempt/steps/reuse/派生数据及目录；采用明确 FK 安全删除顺序（先解绑 active/成员/attempt 引用，再删除图，或者合理级联）。严禁留下 orphan scratch，严禁通过 cascade 误删除其他事务图；绝不发出业务补偿 DELETE。回滚取消应保留全部状态。可定义取消后查不到事务为终止状态；重试行为明确。
- 无自动跨 backend 接管、崩溃垃圾回收或通用分支管理。断线元数据仍可能遗留，记录管理员离线清理边界；普通会话不得接管。

## 7. 建议 API 与 Python 编排

沿用 `branchlab_g0.call(operation,payload::jsonb)`，对 managed transaction 操作增加严格路由，不能因为没有 graph 字段绕过原 owner 校验。可用 transaction_id 专用 dispatcher，或由服务端解析 graph 后调用现有 check_graph；禁止任意 graph/operation forwarding。以下是建议名，实际返回契约写入报告：

| Operation | 输入/结果 |
|---|---|
| adopt_transaction | source graph、max_repairs → transaction_id, active graph, generation=0 |
| get_transaction | transaction_id → active/version、候选/历史/attempt 摘要、PWS 引用 |
| begin_transaction_round | transaction_id、expected_generation → REPAIR_STARTED / NO_REPAIR_NEEDED / WRITE_BLOCKED / REPAIR_LIMIT，可信验证报告 |
| advance/record/finish_transaction_repair | transaction_id、generation、attempt_id、原有 step_token/output 等 → 09B 状态 |
| get_candidate_context | transaction_id、generation、attempt_id、phase → 当前合法阶段真实模型上下文 |
| build_candidate_core | 同上 + pruning plan → G1_READY |
| build_candidate_semantics | 同上 + SVN plan/reuse plan → READY |
| activate_candidate | 同上 → 新 active graph/generation，非提交授权 |
| discard_candidate / cancel_transaction | 受控清理 |

Python `repair_until_observed_valid`（名称可调整）驱动：fresh RR begin → 若需修复则执行 callbacks 与 finish → COMMIT 候选 G0 → 生成并构建 G1 → 生成并构建 G2/reuse → 原子激活 COMMIT → fresh RR；无修复需要/碰撞/超限/异常终止并返回结构化结果。每次阶段事务边界明确；API 不替用户隐式提交。驱动程序仅在成功 COMMIT 后更新本地 active 缓存，以服务端 `get_transaction` 为准；失败 rollback 后重新读取。真实外部并发修改由测试第二连接在指定阶段提交，不能使用客户端伪造冲突报告。保留 exact_json Decimal 路径，禁止将关键数值经 float；模型适配器的 callback 计数仅是调用计量，不等于模型准确性验证。初始任务文本由运行时传递，记录为受控同任务上下文，不允许换任务借用旧结果。

## 8. 两轮真实订单实验（必须）

复用 09B staged 订单，A price=8000，B price=7000、weight=20，X capacity=30，另提供 Y capacity=40（具体值保证后续选择确定）。初始 L1 选择 A、L2 选择 X；G0/G1/G2/reuse plan 和 PWS 完整；两个连接确认 orders 空。

1. 外部提交 A.price=12000。fresh RR 触发 Q1/L1 失效。L1 真实调用选 B；L2 参数化绑定 B.weight=20 / X.capacity=30，复用 X。候选 G0/PWS=B/X，建立候选 G1/G2/reuse，全部 ID 指向候选，激活 generation 1；原 A/X 历史完整。业务表仍空。
2. 修改 A.brand 或已剪非核心 A 字段，验证 generation 1 不错误沿旧 A 核心路径传播（A 若不在过滤结果，仍可能在 conservative G0；不要求原始版本变化消失）。另验证 A 重新进入范围必须产生真实逻辑成员变化，不得以剪枝忽略。
3. 外部提交 B.weight=35（或 X.capacity 下降）导致新 S3 FALSE；fresh RR 以 generation 1 为 source，L2 重新执行选择 Y，L1 在完整输入变化时若无适用契约仍可保守重执行，不硬性声称只调用一次。重新构建新图及 PWS=B/Y，激活 generation 2。确认新 SVN 绑定 B/Y，下一轮真实验证依据新图；最终仍未发布订单。
4. 在独立场景中，在 candidate 完成后、激活或下一轮之前第二连接修改核心值，证明激活不等于最新验证，fresh RR 仍发现冲突；若外部插入 order 主键，返回 WRITE_BLOCKED。保留外部行，取消只清理目录。

实际 callback 计数、生成规则调用数、每轮图 ID/节点映射、原生验证 ID/快照、predicate witness、PWS、版本证据与旧历史不变性写入 `docs/BranchLab_09C_Example.json`。不同 candidate 的 node IDs 即使同 event 也不可混用。

## 9. 验收测试

新增 `tests/test_graph_generations.py`（命名可调整）。必须真实 PostgreSQL 16 普通角色 + 第二连接，管理员仅升级/故障注入；完整回归基线报告为 449 passed。至少覆盖下列 12 组：

| ID | 验收内容 |
|---|---|
| G01 | adopt 仅完整 staged G2、原始模板；legacy/旧模板/未封存/重复归属/已有 attempt 拒绝；跨会话、ACL |
| G02 | no-change、非核心变化、C2 TRUE、仅版本变化时 NO_REPAIR_NEEDED，保留义务，恰好一次 task08，不创建图 |
| G03 | 真实两轮 A/X→B/X→B/Y，旧图不变、新 SVN/ERS/coverage/reuse/PWS 正确，下一轮引用 active |
| G04 | G1 迁移可信 internal 声明；候选上下文真实、reused 来源明确；拒绝旧图 ID/错误 binding/伪造覆盖；空规则保守回退 |
| G05 | 固定/参数化新绑定及新输出正确，原旧合同不能继承；新候选跨轮继续可 replay，模型回调来源与记录一致 |
| G06 | 候选阶段顺序、同计划幂等、不同计划拒绝；G1/G2/复用安装中途失败全阶段回滚；保守重试、discard |
| G07 | 激活原子性、故障注入、SAVEPOINT/ROLLBACK、重复 token/stale generation 拒绝、不回切；只一个 ACTIVE |
| G08 | retired/unfinished 不能作为新验证修复源；旧 standalone discard/release/derive 等绕过拒绝；active 可作第二轮 source |
| G09 | 外部更新发生在 repair 后/activate 后，fresh RR 检出；固定 RR 结果不作为提交证据；外部 key collision WRITE_BLOCKED |
| G10 | 模型失败/误 COMMIT/超限/候选废弃，原 active 不变；有限尝试、异常退出不无限循环；半成品无法激活 |
| G11 | cancel 清除全 generation/attempt/steps/PWS/图目录，无 orphan，不动真实业务行，不影响其他事务；rollback cancel 恢复 |
| G12 | 1.8→1.9 新装与升级、旧 standalone 09B 和旧 legacy 示例保留，449 旧测试完整回归；精确数值与重复输入顺序 |

尽量对真实目录/业务表做独立断言，不能用 mock 报告冒充验证；若生产入口不能构造某异常，明确管理员故障注入用途。测试中至少覆盖“READY 后外部再次提交”及“旧 discard 试图删除新 active”两个高优先级风险。

## 10. 轻量性能实验与交付

使用真实双连接，订单两轮正/反例以及 8/32 分支中有限规模（可选 8 即可）。同等业务状态/更新序列下比较 conditional 与 eager 实际回调；两者都构建新 G1/G2/reuse 并走完整激活和后续验证，不能把只跑一次的旧 09B 时间作为等价 baseline。分别报告业务模型回调数/耗时、C1 规则生成、固定 SVN 生成、reuse plan 生成的调用数/耗时、候选 G0 重放/SQL 刷新、G1/G2 构建、激活、下一轮验证、每轮总时间、历史存储增长；失败/保守回退独立计数。至少 1 warmup + 5 样本，记录原始数据、median/p95、环境/顺序/快照。可加入可控模型延迟（明确模拟），真实模型非必须。不声称仅因少调用就必然降低端到端时间；不测真正提交率/吞吐、传统 OCC/2PL，不重复十万节点实验。

建议新增 `native/graph_generations.c/.h`、`branchlab/graph_generations.py`、增量 SQL 和 Makefile/dispatcher/guard 适配；尽量复用已有模块，不复制整个 09B 或 C1/C2 算法。交付本文、`docs/BranchLab_09C_Implementation_Report.md`、Example.json、Benchmark.json、测试、可复现命令、native/README.md 更新。报告实际实现偏差、起止 SHA、测试结果、模型桩与真实性限制、各阶段失败和成本。独立业务表仍没有由 Agent 发布的任何新订单。

完成条件：同一 logical transaction 成功执行两轮真实修复、完整派生图重建与原子激活，活跃 PWS 唯一，后续验证使用新 graph，历史不可篡改，失败可回滚/取消，所有结果明确非提交授权。经审查后进入任务 10：最终版本修复与 PostgreSQL 原子提交。
