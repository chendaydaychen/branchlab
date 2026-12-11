# BranchLab 12C-3A：SQL 结果验证与按需重执行

**交付对象：Coding Agent**
基线：`semantic-cc` @ `9f009e8dd2bb1765c91532b92d9a9933bfc32ee4`（1.16）。目标版本 1.17。PG16.6 / WSL Ubuntu / PGXS C extension。保持 PostgreSQL 原生 C 算法、Python 薄适配器、受控读及 staged INSERT 模型；不修改 PostgreSQL 内核，不引入任意 SQL、外部副作用或客户端证据注入。

## 1. 目标与范围

09B/09C 的修复现在按原执行拓扑重建所有 SQL（`SQL_REFRESH`）并按 exact / semantic / reexecute 处理 LLM。12C-1 的增量检测只采集 ERS；真正开始修复时，`bl_repair_start()` 调用 `bl_observe_replay_unverifiable()` 补充全量不可验证输入，随后 `next_step()` 对每个 SQL 再调用 `execute_sql()`，再次完整扫描其业务表。即使同一 RR 快照、同一表已完整观察，多次 read / stage_insert 仍重复取数。G2 VALID 只表示相关依赖在语义上可保留，不能作为完整 SQL 结果相同的依据。

本任务优化 **修复时的物理业务取数及 SQL 结果计算**：仅在实际启动修复时建立完整、可信的 Repair Read Frame（RRF）；全量观察可直接传递同一原生帧；增量观察需要补全时，完整取数与补证合并，供整个修复尝试复用。逐步按当前已映射的上游输出解析原始 SQL 模板，对可严格认证的只读步骤复用旧完整结果；其他受支持步骤从 RRF 与当前 scratch PWS 前缀重新计算；所有步骤仍真实构建候选 G0（包括未匹配行、READ/RAW、逻辑范围、版本及 provenance）。SQL 结果复用不等于复制旧节点、不等于缩减完整读集、不等于旧 G0 已经满足最终提交条件。

范围控制：保留 12B 原始认证、12C-2 冻结缓存、12C-2F revision 安全机制、09B LLM 决策优先级及 09C generation 管理；保留 1.16 全 SQL replay 作为基线；不共享旧 graph 的 DataNode / Edge / universe / SVN ID，不增量维护 G1/G2，不复用旧语义计划（12C-3B/C），不改变最终锁、锁后完整数据帧及发布协议。不新增跨物理事务业务值缓存。保留 full refresh 原路径作为首版默认；任务 13 的 2PL/OCC 及正式吞吐量实验不在本阶段。

**成功标准**：实际发生 repair 的选择性负载，消除同一 RR 内重复完整业务扫描；在严格证据下至少一个只读步骤无需重算谓词/结果；新候选的完整执行内容及最终发布与同快照全 replay 等价（允许新的节点/意图身份和诚实的执行来源），而不是仅比较最后订单。不得把 RRF 优化宣称为底层只扫描受影响行；当前仍需完整帧保证 G0 和补证。

## 2. 源码基线与入口

优先阅读：`native/repair_workspace.c` (`bl_repair_observe_mode`, `bl_repair_start`, `load_attempt`, `remap_request`, `edge_changes`, `record_step`, `next_step`, `finish_repair` 路径)，`native/conflict_validation.c` (`lock_sources`, `collect_frame`, `physical_observations`, `bl_observe_replay_unverifiable`)，`native/branchlab_g0.c` (`execute_sql`, `resolve_bindings`, `capture_row`, `bl_g0_match_expression`, `external_rows`, `overlay_rows`, `new_execution`, `link_inputs`)，`native/private_write_set.c` (`bl_pws_overlay`, `bl_pws_normalize`, `bl_pws_add`, history check)，`native/graph_generations.c` (`begin_round`, candidate finish/fingerprint, activation, guard)，`native/graph_runtime.c`，`branchlab/graph_generations.py`，`branchlab/final_commit.py` 及 09B/09C、12C1、12C2F 的测试和 benchmark。

当前 `collect_frame()` 记录 `{table_id,row_id,value,version_ref}`，版本是真实 filenode:xmin:ctid，`bl_pws_overlay()` 在当前 graph 的外部行与先前 intent 之间做完整键碰撞检查并按键排序，以同一 `bl_g0_match_expression()` 计算匹配。原 SQL body 记录 resolved parameters、完整 read_dependencies、logical_dependencies、snapshot、pre_read_keys、visible_intent_refs、result_ref、original_request、physical_xid；stage 另有真实新 intent。保留所有契约及历史数据格式；新增来源和证据字段须向后兼容。

## 3. 对外接口与策略选择

首版显式 opt-in。可在既有 `begin_transaction_round` 和 `begin_transaction_round_incremental` 增加可选、严格枚举字段 `sql_replay`（`"full"` 默认，`"frame"` 新路径）；或者新增两个等价专用 op，二选一，报告最终命名。不要改变 `begin_transaction_refresh`、既有 `begin_repair`/`begin_eager_repair` 或未托管 legacy API 的默认行为。若允许 eager + frame，应对两种 LLM 策略做差分；不得把 eager closure 变更成 conditional。Python `repair_until_observed_valid(..., observation_mode="full"|"incremental", sql_replay="full"|"frame")` 及 `repair_to_commit` 透传，仅正常修复轮次使用；最终 REFRESH_REQUIRED 的严格刷新仍走原有 full 路径。非法组合明确报错或文档化退回，不静默误用。

所有入口继续经 root/active graph/attempt locks、owner/session_user、backend+backend_start、expected_generation、committed frozen staged G2、template、relation、预算、same-xid/5min/step token 等检查。禁止用户传入任何 `frame`、`result_ref`、`version_ref`、`proof`、外部快照、已编译规则或指定复用决策。原 `NO_REPAIR_NEEDED` / `WRITE_BLOCKED` / `REPAIR_LIMIT` 状态、repair budget、报告及证书语义不变；没有实际 repair 时不建立 RRF 或提前刷新业务表。

建议独立 `native/repair_read_frame.c/.h` 及内部共享的 G0 row materialization helper。无需新公共查询服务。调用级参数或 opaque C struct 仅由 native 构建；跨 advance 调用的 RRF 使用 protected attempt-private storage（见下一节），不在通用 JSONB public payload 上增加信任入口。

## 4. Repair Read Frame：身份、范围与生命周期

### 4.1 帧的定义

RRF 是本次 **顶层 RW REPEATABLE READ 修复事务** 内获取的外部基表完整观察，不含旧 PWS 或 scratch PWS。按注册 relation OID 保存完整 schema signature/PK、当前真实 row set、真实 row token、完整 JSONB 行值、观察快照（`pg_current_snapshot()`），包括空表的明确存在标记。行顺序遵循现有 JSONB key 排序，键身份使用类型正确的 PostgreSQL PK/JSONB equality；值的精确比较遵循 `BL_EXACT_JSON` / C collation canonical JSONB text，不以 Numeric 数学等价替代精确表示。复用 12C1/12B 已验证的取数、主键、行版本、类型、空范围、容量及 current catalog checks。禁止只读取旧匹配行或仅 ERS 后宣称完整帧；必须证明表范围完整，无截断、无遗漏列、无重复主键。非支持类型、异常版本/同 token 不同值等按现有保守行为处理，不扩大类型支持。

帧身份至少绑定 database OID、root transaction UUID、source graph + creation identity、source generation、scratch graph、attempt UUID、validation UUID、backend+backend_start、顶层 xid8、RR snapshot、已锁定注册关系列表。源图及 scratch 通过现有受控 API 锁定，相关业务关系保持 ACCESS SHARE 及原目录/ACL 检查；本轮观测开始前 caller 无业务 DML，模型回调不得在本连接直接写业务表/改变事务隔离级别或调用任意 SQL 副作用。外部连接可以正常提交，RR 只观察本轮 snapshot，下一轮和最终提交重新观察。RRF 不得充当最终提交依据或把其版本称为 latest。

### 4.2 取得帧的流程（关键）

1. normal full observe：如果启用 frame replay，在内部保留 `bl_validate_conflicts_mode()` 返回的完整观察帧及 per-relation 完整性证据（仅内部，不返回给用户）；若最后无需 repair，立即释放。`begin_round()` 仍用相同 report 决定是否启动。full fallback 也可保留已经采集的完整帧，但只有明确为 full 才可复用。
2. normal incremental observe：仍按 ERS 批量查询、逻辑范围、写入键验证；若无需 repair 或写冲突/预算耗尽，不启动额外完整读取。若需 repair，使用原 `lock_sources` + `collect_frame` 在同一 RR 快照补齐全部必要表（包含本轮可能读或 stage 的已注册 OID、空表），每个未取得完整帧的表至多一次完整 scan。不得将稀疏投影、键清单或逻辑成员清单直接升级为完整帧。允许简单实现一次全表集合补齐，不要求从投影增量合并列；统计 prior sparse bytes + full bytes。
3. 将 `bl_observe_replay_unverifiable()` 拆为“取得完整帧”和“基于已有完整帧计算全历史不可验证观察”两部分。使用同一 RRF 产生原 `replay_unverifiable_observations`，不重复收集另一份帧。仍覆盖全部历史 READ（包括被剪枝节点）以及相同 source PWS 语义；不改变 09B unknown input 判定。若全量观察已提供完整 U 证据，可直接使用。保留旧 full replay 函数路径用于参照和 fallback。
4. `bl_repair_start()` 在 native 内初始化 scratch、steps、relations 与 RRF 存储，明确实际使用的 replay_mode、fallback reason。完整数据或检查失败必须停止/回退；严禁留下半完整帧却继续标记 frame eligible。原 `observed_frame` 非空与 incremental 互斥保护保留，若需支持 fallback 输出则使用明确 `FullFrame` 类型与 completeness flag，不能复用一个不区分完整度的字符串指针。

### 4.3 跨函数调用、回滚与资源

因为 Python 在同一 RR 内多次调用 advance / record_output，单次 SPI context 无法持有长期帧。首版建议新增受保护表 `branchlab_g0.repair_read_frames`（attempt PK/FK ON DELETE CASCADE、xid8、source identity、validation/snapshot、manifest、frame JSONB；或按 attempt+relid 分行保存，优先后者以减少反复解析全帧）。表和任何关联序列 REVOKE PUBLIC；不存在公开写入/读出原始帧的接口。完整帧行只由 native 创建一次，禁止普通用户更新，依据现有管理员不绕过内部授权的信任模型。不要把完整帧复制进每个 step evidence/report/LLM prompt。可保存 frame UUID、relation summary、digest（用于审计而非授权）、按 SQL 的 evidence；敏感业务值沿用现有图访问控制。frame references 必须验证 attempt/scratch/source/validation/snapshot/xid，不允许外部指定。

与 repair attempt 同一物理事务；成功 `finish_repair` 时先校验候选完整性与 provenance，然后删除临时帧，仅保留 compact witness/metrics，不让 frame 进入跨 generation 持久化结果。取消、discard、失败、回滚、级联删除必须回收；若调用方错误地提交 unfinished attempt，后续不能在另一 xid 恢复该帧，明确 EXPIRED，受控 discard/cleanup 删除。沿用 5min、1000 execution steps、10000 行/表、64 MiB frame/report 等既有上限（另计 scratch overlay、临时解析/缓存内存，明确实际限制；超限不截断、不吞 OOM/取消/死锁）。不使用 TopMemoryContext 长期保存业务值；如选 xact-owned memory 替代关系存储，必须证明 subxact/abort/commit cleanup，首版不推荐。若新 DDL 需 upgrade `1.16--1.17.sql`，不修改旧已冻结图语义。旧 1.16 graph 在新版本可选 frame，缺少模板/合法 history 则原规则拒绝。

## 5. SQL 步骤决策（逐步、拓扑顺序）

`next_step()` 仍按 original execution id，要求全部 DATA_FLOW/OUTPUT/CONTROL/RAW 前驱已有 candidate mapping。`remap_request` 原始有序 inputs/controls/bindings 及重复引用保持，解析实际 candidate 输出，按注册 OID 获取当前限定名而非旧名字。原控制约束（非 ordering-only 控制变化拒绝、ordering-only 不擅自改执行拓扑）不变。每个步骤先走现有 request shape、event、relation/ACL/signature/PK/target、binding、filter/predicate 检查。不能仅比较未解析模板，必须比较 **解析后的语义参数**（relation OID、filter、predicates 及其他实际影响读语义的参数；排除 remapped ID、graph 等无关身份；使用 exact canonical representation）。不可用、未知、结构改变、非支持参数直接走保守重算/拒绝；不从输出推测新参数。

| 路径 | 适用条件 | 实际动作 |
|---|---|---|
| SQL_REUSE_EXACT | 只读；历史完整读集合与当前外部完整行集合严格等值，实际参数相同；历史与当前均无 own prefix（首版）；历史结果经过完整性认证，无 U/anomaly | 复用经过认证的旧 result_ref；不重跑当前查询匹配计算；从 RRF 重新记录完整当前读集和真实版本 |
| SQL_FRAME_REFRESH | 只读，但结果无法直接复用（参数、非匹配行、值/成员变化或 own prefix 等） | 从完整 RRF + 当前 scratch PWS 计算匹配与有序 result_ref，完整记录 G0 |
| SQL_STAGE_REFRESH | stage_insert（始终重新暂存） | 从 RRF + 当前 scratch 前缀构建写前视图，重新解析并 normalize values，校验目标、键碰撞，创建新 intent + WRITE/READ |
| SQL_REFRESH | 旧 full 策略或明确 unsupported 安全回退 | 调用原 `execute_sql` 真正扫描；报告 reason，不声称复用 |

首版可进一步仅对支持 1.16 最终认证的列类型（int2/4/8,numeric,bool,text,varchar）启用 frame/exact，其他走原路径。禁止 `VALID -> SQL_REUSE_EXACT`、`all SVN TRUE -> SQL_REUSE_EXACT`、`ERS 值相同 -> SQL_REUSE_EXACT`。只要一个历史非匹配行有变化，即使结果仍相同，首版也走 FRAME_REFRESH；此保守策略减少正确性证明范围。可出现初始 INVALID 的 SQL 在真实观察完全相同但传播有其他原因时仍重算，首版宁可保守；LLM 初始 invalid / eager closure / control / GATE_PENDING / U 的强制重执行规则不变。

### 5.1 只读精确复用证据

从原 G0 READ 边重建该 SQL 的完整历史行，以 table OID、完整 PK、真实版本分组，校验列全集、READ/row provenance、每行唯一性、pre_read_keys、logical dependency 描述及 `result_ref` 的内容和顺序。可复用 GraphRuntime 的历史重建/比较 helpers；不必为了重用某一 SQL 而每步重建全图/调用一次全图认证。历史 `result_ref` 必须与原解析参数在历史完整行上得到的有序匹配结果一致（可在一次 attempt preparation 批量验证并保存证明）；旧数据完整性无法证实时拒绝精确复用。不要把 source G2 authority audit 等同于 SQL result 证书。每个 RRF 行和历史行双向匹配，完整 key set、所有列精确文本表示相同、历史和当前版本格式合法。版本可不同，只在确认全部值相同且取得真实新 token 时允许 exact-value reuse；禁止改写历史 token、从历史伪造当前 token。同 token 不同值为 anomaly，不允许复用，按现有拒绝/保守处理。历史 unsupported/unknown 即使 JSON 文本相等也不视为可信（保留原 U forcing）。Numeric 1 与 1.00 在数学上可相等，但完整结果精确复用必须区分；复合 PK 相等规则与原实现相同。

对有 own prefix 的 SQL（哪怕所有旧 PWS 值相等）首版不做直接 exact reuse；使用 scratch 当前真实 prefix 重新 overlay。历史或本轮源观察中的 own collision / duplicate intent 不能被剪枝、语义保护或复用覆盖。需要保留有序 `result_ref` 的数组顺序、null、空结果及完整 logical range，即使未匹配行全部被 C1 剪掉。

### 5.2 基于帧的重算与 stage

为现有 `execute_sql` 抽出公用逻辑：解析验证、取得外部完整行（原 SPI scan 或 native trusted RRF slice）、overlay、构造当前执行节点和边、计算/保存 result、PWS stage、final body。两种输入只能从内部受信路径提供，不能新增可由普通 `branchlab_g0.call('read', payload)` 传入的 synthetic rows。每个 step 都在自己实际执行顺序读取 scratch PWS，而不是源 graph PWS 或后续 intents。复用 `bl_pws_overlay` 的 collision、逻辑谓词、JSONB 排序规则；exact eligible 路径可通过共享 helper 在无 own prefix 且历史认证完备时跳过当前谓词/结果求值，但仍需保存 pre_read_keys、当前 READ。FRAME_REFRESH 使用相同 `bl_g0_match_expression` 或经差分验证的等价 evaluator，不更改 null、Numeric、containment 或排序语义。不要将谓词随意改成原生 SQL `WHERE` 不同类型转换逻辑。

`stage_insert` 仍然必须 `bl_pws_validate_target`、实际 `bl_pws_normalize`（PostgreSQL 类型/typmod 语义）、`bl_pws_add` 检查外部+先前 scratch intents 键碰撞、生成新 UUID 和 `staged:<UUID>`，创建 WRITE nodes/edges。禁止复制旧 PWS 或旧 intent token。`Q4` 读取新 Q3 intent 应使用新 producer/new token 和真实 RAW edge。RRF 没有业务 INSERT；真实 INSERT 仍由最终提交原协议发布。每次 stage 重新检查当前值/权限及 catalog，不因为有 RRF 跳过。

### 5.3 完整 G0 与 provenance

候选 graph 所有 SQL 节点仍是新 id，按原事件、实际 remapped references、当前 resolved params 创建。对每个实际观察的完整行及列捕获 DataNode/READ（含不匹配行）；真实 external version 来自 RRF，own version 来自当前 scratch PWS。构建 `read_dependencies`、`logical_dependencies`、`pre_read_keys`、`visible_intent_refs`、`write_set_ref`，保持原有 ID/排序/去重/own provenance 约束。实际 RRF snapshot 与本轮 report 的 snapshot 一致，`physical_xid` 记录本轮构建事务，不声称每个 SQL 都实际访问了表。`statement` 保留可复现的生成 SQL 模板，而不是证明该 SQL 已运行；新增 `execution_origin`（如 `sql_executed`, `sql_reused_exact`, `sql_frame_recomputed`, `sql_frame_stage`）、`source_graph`, `source_node`, `source_validation_id`, `repair_attempt_id`, `frame_ref`, `observation_source`, `source_scan_performed`, `predicate_recomputed`, `reuse_evidence` 等必要字段（命名可调整）；`coverage` 明确来自本轮完整真实外部观察 + 当前 own overlay，不再把未发出的 SQL 标记为实际 statement scan。保持旧 G0 读者、template audit、authority、final cert 兼容；必要时新增对 frame origin 的严格检查。紧凑 witness 记 relation/row counts、版本证据、参数等价及历史 result 校验（不能只一个 `reused=true`）。原 history 不变，不更新旧 read versions。候选 `finish` 必须检查所有 SQL 当前 snapshot + provenance + complete READ/own prefix 对应关系，再封图与计算现有 fingerprint；不允许用户通过新字段伪造执行来源。

## 6. LLM 决策与 generation 边界

原 `edge_changes` 对 old/current SQL result 与 LLM output/control 使用 BL_EXACT_JSON；frame SQL 输出必须进入原决策，不能因为 SQL_REUSE_EXACT 直接强制下游 LLM REUSE_EXACT。完整历史 U 证据（含 pruned）继续参与。原 stage SQL 输入 unknown 保守语义不变。`CHECK_CONTRACT` 仍使用实际当前 scratch 数据与 upstream output 绑定，不能用旧结果作为当前证据。`REUSE_SEMANTIC` 不等于精确 SQL 复用。新 generation 仍通过 G0_READY -> G1_READY -> G2_READY -> READY -> ACTIVE 原流程，重新生成 C1/C2/reuse plans，旧图 retired，静态缓存重新认证；不自动复制掩码或规则，不能减少 plan callback 次数来冒充本任务收益。后续真正改变 G0 storage sharing 由 12C-3B，semantic plan reuse 由 12C-3C 单独处理。

最终 `try_commit_transaction` 三种 mode、12A witness、12B 原始认证、12C-2F revision lock、业务表强锁后新 RC frame、PWS 发布及原子回执全部保留。不得给 RRF 或 repair outcome `authoritative_for_commit=true`。同 snapshot frame 不能进入最终认证 API，最终 read certificate 独立重新构建。若外部 writer 在 RR 结束前后改变业务值，最终必须按现有协议拒绝或重新验证；逻辑成员变化/写冲突仍不可由 frame reuse 绕过。已经提交的 receipt 重复获取不算新提交。严格模式及 exact/semantic 最终提交都继续审核旧 LLM reuse lineage；不能通过新增 SQL provenance 绕过已有历史审计。

## 7. Fallback、统计与可审计性

默认 full 基线必须保留、结果不变；frame mode 不支持某 relation/模板/操作时可在任何持久化 frame step 前退回整轮旧 full replay（推荐），或为单个步骤安全回退原 SQL 并明确计数。元数据损坏、row version 异常、权限错误、来源不一致不属于可静默吞掉的优化 fallback，必须拒绝或按既有保守策略；不捕获所有 PostgreSQL 异常后继续。禁止自动采用旧 source PWS 覆盖 scratch PWS。任何异常不得发布业务写入或部分候选；用户 rollback/discard 后可开始新 repair，同 attempt 重试遵循旧 token/idempotency guard。旧 RR 若已固定 snapshot，按原 contract 仅 as-of，不伪称最新。

新增报告 `sql_replay_stats`（原 report/repair counts 兼容）：requested/actual replay mode、fallback reason、SQL step 总数、exact_reuse/frame_refresh/stage_refresh/real_scan counts、per relation full acquisition scans、incremental observation scans（key scan / range / projected fetch 分开）、补证完整 scan 次数、完整观察复用次数、各表行/列/bytes、每 step 的 logical evaluation 和 result reuse、候选 DataNode/READ/WRITE 数、frame temp storage bytes、peak memory proxy、frame acquire/build/store/load、full U evidence、parameter resolution、historical integrity/exact check、overlay/predicate、G0 materialization、LLM decisions/actual callback counts、plans and activation、client RR/commit times。禁止将 0 个 predicate replay 说成 0 个 SQL step 或无数据读取；stage normalization/metadata SPI 不是业务表 scan。计时必须区分业务源扫描、内部 metadata SPI、logical predicate evaluation 与实际写入。失败也报告真实次数（不要只统计成功步骤）。建议每个 step evidence compact，记录 skip reason/actual scan provenance，debug 对照构建的额外扫描不得混入生产 benchmark。

## 8. 最小实现示例

订单流程（A.price 8000, A.weight15, B.weight20, X.capacity30）：外部 A.price -> 12000，Q1 选择范围变化，L1 重新选择 B。若 Q2 物流查询与选择无关且其完整表、实际参数不变，则 Q2 SQL_REUSE_EXACT；若 Q2 predicate 绑定 L1 的 server/weight，实际参数改变则 SQL_FRAME_REFRESH，即使最终仍选择 X。L2 根据旧 parametric contract 与真实 scratch 当前 bindings 判断是否保留 X。Q3 重新 normalize B/X 并 stage INSERT（新 intent），Q4 用新 intent overlay 得到 B/X。B.weight35 则 L2 contract 失败，调用模型选择符合条件的 Y（fixture 中 Y 承重足够）。外部 A.brand 改变但不影响实际结果，若已触发其他 repair，Q1 全行不相同故 FRAME_REFRESH；不能因 C1 剪掉 brand 就跳过全量 SQL 结果更新。若只有可忽略 brand 变化无需 repair，则不建立 RRF，最终按原 semantic commit 判定。

对 Q1/Q2/Q3/Q4 涉及 3 张表的简单示例，旧增量 repair 补证可能扫描 3 张表、随后 4 次 SQL 扫描，共约 7 次完整业务 scan；RRF 方案通常补齐 3 张表，每表一次（此外保留初始 sparse key/range/projected scans）。这是设计示意，不是实测；实际次数取决于图、fallback、refresh 和现有逻辑。业务表完整读取范围仍可能相同，减少的是同一 RR 重复访问与传输，不是磁盘块 I/O 的保证。

## 9. 测试与正确性验收（硬门槛）

保留原 853 项正式与 compare 构建回归，新增 `tests/test_repair_read_frame.py`（或分文件）。使用真实 PG16.6 WSL 数据库、独立外部连接、控制真实 RR/RC/commit；不能只 mock Python。建议编译期 `BRANCHLAB_COMPARE_REPAIR_FRAME`：生产 frame path 每一步用同一 RR 的真实 reference scan + 原 overlay/predicate 函数做 side-by-side 认证（不二次执行 stage/PWS、不得写入第二次业务结果；对比 phase rows、key/order/token/value、prefix、full result、logical obligations）。对 exact reuse 的 skipped predicate 在 compare 中执行参照并比较，任何差异 ERROR；reference scan 只用于测试。再通过独立等价工作负载执行完整 full vs frame repair，归一化 ID/UUID/事件映射/物理版本（不同真实事务下不能假定 token 相同），精确值、数据项集合、边类型、read/write/PWS/logic、LLM decisions/callback count、最终业务行必须一致。不能只比较 result_ref 或最终提交状态；真实版本必须在各自 snapshot 证实，不能从差分 normalization 丢失关键事实。现有 compare certification 和 compare observation 仍可启用，避免额外扫描进入正式计时。

| 组 | 验收场景与预期 |
|---|---|
| A01 | 订单 TRUE/FALSE、多目标、多轮 B/X 与 B/Y；完整原始 SQL / LLM 决策 / PWS / 最终提交一致；无变化独立 Q2 exact eligible，变化 Q1 frame recompute |
| A02 | 同表 1/4/16 次读，参数相同/不同/重复绑定，上游 LLM 改变导致 filter 参数变；帧只完整采集一次，逻辑结果顺序与参照一致 |
| A03 | 只读 SQL 版本改变但精确值相同、改变后恢复原值；真实新 token，旧记录不修改；1 vs 1.00（Numeric scale）禁止精确复用，null、Unicode、复合 PK、空表；不修改谓词数学语义 |
| A04 | pruned 非匹配行变化、非匹配新行/删除、匹配成员新增/移出/空转非空/非空转空、原完整键清单变化；不以 ERS/VALID 作为 exact 证据；当前全 READ 和逻辑范围正确 |
| A05 | 同 relation 多次 stage、读前/读后/未来 intent 可见性；新 intent UUID、producer+RAW、完整 current overlay；新 key 与外部或前 intent 冲突拒绝；Q4 不读旧 intent |
| A06 | 源历史 U（包括被 C1 剪枝）仍触发原 LLM unknown；缺失/unsupported/non-finite/异常 token/同 token 异值、损坏 result_ref/READ/pre_read_keys/模板/类型/关系 OID/权限；不错误放行 |
| A07 | 在 frame capture 后外部连接改业务数据并真实提交，当前 RR 所有 step 仍同一快照；下一轮及最终锁后 RC 可见真实变化并正确拒绝/修复，不能把旧 frame 当 commit 证据 |
| A08 | full observation / sparse observation / dense fallback 三路径，只有实际 repair 采集或保存 RRF；NO_REPAIR_NEEDED/WRITE_BLOCKED/REPAIR_LIMIT 不创建帧；refresh 保持旧完整认证 |
| A09 | session/backend 隔离、stale generation、伪造 frame fields/versions/decision、重复 event、模型 callback 异常、错误 attempt/xid、超时、rollback/savepoint/unfinished commit 后不可恢复、discard/cancel/finish 删除帧；原 root guard 和权限保留 |
| A10 | 多次真实发布、回执幂等、最终冲突与故障注入 rollback、三种 mode 最终认证；候选 frame provenance 不影响现有 strict/exact/semantic 准入，历史 G0 不变 |
| A11 | 同快照随机差分 >=100 seeds，随机列/行/类型/谓词/非匹配/剪枝/own prefix/实际参数变化；至少一部分随机 SVN、多 guards、多 LLM；每类含 reuse 与重算分支，不能全 fallback 通过 |
| A12 | 1.16->1.17 upgrade（包括回滚），旧图与新图兼容、ACL；frame bytes/rows/attempt 时间上限、失败资源释放、内存安全（ASAN/Valgrind 如环境支持，未运行说明）；修复中候选图诊断不能输出受保护帧 |

新增专项：证明普通原始 `read`/`stage_insert` 不能接受 synthetic frame；实际扫描计数通过 native 计数器和至少一份 nested EXPLAIN 交叉验证；捕获旧精确结果/当前结果在 changed filter 情况下的差分；单步 frame source 对应的 current snapshot 不能伪造。报告 compare 实际覆盖数、错误/跳过、构建 flags、测试命令和未完成事项。不要删减旧测试或把异常屏蔽为 skip。

## 10. 性能实验（与 C3 直接相关）

固定 1.16 SHA 与 1.17 同版本 full vs frame，主对照使用同版本相同 C1/C2/C3、模型桩、初始/修复 plan callbacks、同结果和约束。另可做 2x2 observation_mode(full/incremental) × sql_replay(full/frame)，不要将不同 LLM 策略混成 SQL 优化收益。conditional/eager 作为附加维度；不能把旧全量补证成本隐藏在 setup。完整 RR 修复尝试从 begin 到 finish 的真实时间包含 RRF acquire/store/load/U evidence + 所有 SQL/LLM step；图 freeze/plan regeneration/activation/final physical commit 分项列出并测整条 repair_to_commit lifecycle；初始 G0 setup/freeze 单列。对成功、拒绝、重试、fallback 全部保留样本。重复观察无 repair 的 cache warm 不是本任务主 workload，必须真正启动 repair（无 repair 作为无退化控制）。无前置 RR 的直接提交不应受到新路径影响。

建议 100/1000 行，1/4/16 read steps（同表重复 + 多表）、1/10 staged intents（可行范围）；低/high changed relation 比例、0/50/100% SQL exact eligibility、逻辑范围变化、上游动态 bindings、own overlay、pruned-only change + unrelated real repair；订单 TRUE/FALSE、两轮 generation；宽表/5000 或 10000 行如容量与环境允许，否则报告限制。基准至少预热1 + 每组10正式独立逻辑事务，20更适合 P95。固定数据库规模或分层报告 fresh/grown，记录表行数、内部 catalog rows/index size/statistics、PG jit/work_mem/shared_buffers/plan_cache_mode、真实 .so SHA、环境、实际结果，交错执行顺序并留全部慢样本。12C2F 已显示查询计划随目录状态剧烈变化，因此不能只挑 warm 最快或拿 1.15 退化样本当新机制速度基线。诊断使用 `auto_explain` 嵌套计划和缓冲区计数，与正式计时分开。

指标：每轮 actual full scan/table、源查询/bytes（含 initial sparse / key / range）、是否重复扫描、逻辑谓词重算次数、SQL result reuse 数、全 U 补证次数及成本、frame 载入/存储大小、原 G0 节点/边数和 capture time、LLM/plan callbacks、候选 generation 次数、final receipt 与真实业务行、median/P95/min/max。测 `BUFFERS` 只描述实际测量（cache hits 不等于磁盘 I/O）；数据扫描减少不是整体时间按同比例减少。完整帧可能让同表只读一次的 workload 增加存取成本，记录不利情况，不要求所有负载收益。

暂定目标（工程目标非已测结果）：
- 硬门槛：成功 frame repair 中已完整观察的每个 relation 不再次完整业务扫描（不含 compare 构建、独立最终 commit、明确 fallback；初始 sparse 扫描单独计）；所有支持 SQL step 有真实证据，原完整 G0 与参照等价；未触发 repair 不额外采集帧。
- 同表 4/16 读的代表性 1000 行场景，实际完整 scan 次数相对旧 full replay（含补证）降低 >=50%，至少一个 eligible read 真实跳过当前 predicate/result 重算。
- SQL replay + repair 补证阶段耗时中位数目标降低 >=30%，实际 RR repair 总耗时目标降低 >=20%；完整 repair-to-commit 目标降低 >=10%（包含未优化图 rebuild/plan），并报告模型调用相同情况下的结果。无 repair/直接提交、仅一次 read 等控制组中位数退化目标 <=20%；如未达到，报告瓶颈（frame serialization / repeated G0 construction / metadata）而非调整口径。
- 不要求本阶段减少持久化 G0 节点或语义 plan calls；不能提前实现 12C-3B/C 冒充 3A 性能。对 12C2F 853 项测试及 12C1/2 缓存/差分/最终协议回归全部通过。

## 11. 交付物与下一阶段准入

建议文件：`native/repair_read_frame.c/.h`，`native/repair_workspace.c`、`native/conflict_validation.c/.h`、`native/branchlab_g0.c` 或独立受信 G0 capture helper、`native/graph_generations.c`、`native/Makefile`、extension control + `branchlab_g0--1.16--1.17.sql`（如需 schema）；Python wrappers；`tests/test_repair_read_frame.py`、`benchmarks/repair_read_frame.py`，`docs/BranchLab_12C3A_Implementation_Report.md`，`docs/BranchLab_12C3A_Benchmark.json`（raw samples）、可选 `docs/BranchLab_12C3A_Profile.json`（实际计划），本规范、README/native README。提交至 semantic-cc，记录实现/报告 SHA、测试运行命令、真实环境、测试数、失败与修复、原始统计数据、未覆盖矩阵及性能退化。生产默认 full 或显式 frame opt-in，由验收后另行决定默认；不得移除 1.16 baseline。

先通过 correctness gate（原测试 + 同快照差分 + 完整 G0 / PWS / provenance / snapshot / 生命周期 / 最终提交），再评估真实扫描减少及性能。若重复扫描已经消除但整体修复仍慢，明确把 G0 materialization / graph rebuild 留给 12C-3B，plan generation/compile 重复留给 12C-3C，不为追逐单个时间目标扩展本任务。不声称一般形式化正确性证明已完成；仍以完整依赖追踪、语义联合充分性、受控 API/兼容并发协议为前提。
