# BranchLab Task 12C-1 — ERS-directed incremental conflict detection

工程基线：`semantic-cc` @ `14c66c0581af976a6c4ed17a52f67aa71fc5ce0e`（extension 1.13）。目标版本 1.14。面向 Coding Agent；在现有 WSL / PostgreSQL 16.6 / PGXS C extension 上实现。本阶段只处理增量外部观察与有效依赖检测，不修改任务 11 的最终语义提交条件或任务 12B 的原生完整读集认证器。

## 1. Motivation / scope

Task 07 目前 `bl_validate_conflicts_frame` 调用 `collect_frame`，每张相关业务表完整读取 `(table_id,row_id,value,version_ref)`，再由 `physical_observations` 比较所有历史 READ DataNode，`filter_observations` 求 ERS 交集，最后执行 SVN 与逻辑范围检查。Task 08 通过 `bl_propagate_invalidations_frame` 使用报告；09C `begin_round` 在 refresh=true 时还需要完整 frame 交给 `bl_certify_frame`。因此不允许把 partial frame 作为 full frame 返回给旧调用方。现有性能数据也没有证明业务扫描是当前最大瓶颈；本阶段的科学目标是把 C1 减少依赖的收益转化为实际必要值访问/比较减少，性能目标需实测。

- 保持 full diagnostic path、原 `validate_conflicts`、`propagate_invalidations`、原 managed round 及 refresh 的原接口与报告语义；新增 opt-in ERS 路径，与 full 进行同快照差分。完成后 Python driver 可显式选 incremental；不要静默改变旧 API 的全量诊断含义。
- 原 G0/G1/G2/PWS 持久化结构、历史版本、C1 masks、C2 AST/guard、C3 propagation/repair/activation、Task 12A witness、12B GraphRuntime、最终 RC 强锁及发布协议全部保持。只复用现成模块，必要时抽取共用逻辑。
- 无跨调用数据缓存、change log、WAL decoding、列级假版本、触发器、内核改动或动态锁粒度。仍基于实际 PG row token 与当前值；仍需完整验证逻辑依赖和写入约束；无 LLM 调用。
- 首版 staged managed graph 为主；legacy 模式可走原 full fallback，报告实际策略。只处理现有受控 read / stage_insert，不扩展 SQL/DML 语言。保留原 10000 rows per relation、100000 historical READ DataNodes、64 MiB 报告/帧限制及安全行为，不为跑 benchmark 调大。

## 2. Correctness contract and observation plan

以同一 RR snapshot S 的 full reference 为基准。令 R 为 G0 中实际历史 READ DataNode，E 为 frozen G1 的 physical_data_nodes，E_ext 为 E 中非自产数据，E_own 为其自产数据部分。历史节点身份包含旧版本，不把同键不同版本的 DataNode 合并。物理触发集合为 `(changed ∪ unverifiable) ∩ E_ext`。所有现有 G1 REQUIRED_READ 路径必须保留，不能只从 DATA_FLOW masks 推导 E。物理变化使用 task07 已定义的 JSONB 数值/类型等价语义，不混用 task11/12B 的 canonical JSONB text 精确比较；1 和 1.00 可能在中间数值比较相等，但最终提交仍保留精确表示检查。逻辑成员比较与原 helper 完全一致。

`ObservationPlan` 为一次调用内服务端只读结构，至少包含：

- graph / active generation（managed 时）、RR snapshot observation identity、已审计的 relation OID、PK 列及类型、schema signature。
- `effective_external_ids`（按 ID 排序去重）、`effective_own_ids`、原始 READ / external / own / historical row version 数等独立静态计数。
- `fetch_keys[relid]`：来自 E_ext 的完整 PK 去重，并加入该关系全部 active private intent PK（检查真实碰撞；不是只检查 ERS 中的 intent）。`fetch_columns[relid]`：该表 E_ext 实际所需列的并集，加 PK 列与必要系统版本字段。可采用表级列并集，报告它带来的额外单元读取，不做任意逐行 SQL。intent-only key 仅需要 PK/token，不需业务 payload。
- `logical_checks`：每个 SQL 节点、dependency index、完整历史 filter/predicates、历史结果中的 PK 集合、执行时 `visible_intent_refs`，含写入/空结果/unsupported 义务。逻辑谓词列集合与 E_ext 分开，不能被剪枝。
- SVN reverse index 和绑定闭包：所有可被触发的 SVN 的固定绑定都应由 G1/05 保证属于 E_ext；使用批量元数据检查，若不满足则报结构错误/不可认证，不在运行时悄悄添加不可解释的有效依赖。跨 SQL/跨表的其他未变化 binding 也必须在同一次观察中可得。所有 binding 的 version/source/route 必须保留，不接受客户端传来的 TRUE/changed IDs/rows。多个 SVN 共守卫必须保持原 gate 语义；不要借本阶段放宽最终提交的联合充分性检查。

静态结构校验依赖受保护 frozen G2 与现有 session/owner/PID/backend_start/managed graph 锁协议。至少检查所选 ID 存在于真实 READ 且图内，所有实际 E ID 均有有效 metadata，绑定闭包无缺项，mask/route 仍由原 authority 校验负责。检测结构不一致 fail closed，不能用空 ERS 当无冲突。采用现有 `bl_g0_validate_current_relation` / `bl_pws_validate_target`；在读取任何业务数据前按 OID 顺序取得所有相关关系的 ACCESS SHARE 并验证当前 ACL/schema/PK。原关系选择应包含所有逻辑范围、READ 及 active PWS target，不因 ERS 为空而漏表。保留 unsupported PK/collation 及 DDL fail-closed 行为。

## 3. Physical observation — projected batched key fetch

每张 eligible relation 用批量完整键请求（例如参数化 JSONB key array -> `jsonb_to_recordset` / typed recordset -> typed PK equality join），而非逐 DataNode 或逐 PK SPI 查询。由服务器已验证的 schema/PK attnums/type 构造 identifier/type fragments，使用 `quote_ident`/qualified identifiers，用户值只走参数，禁止把任意 SQL/谓词字符串作为代码执行。按 session_user 经原 `bl_g0_run_source(..., true)` 执行，不用 SECURITY DEFINER 权限读取业务表。仅允许现有支持且能证明 equality 一致的 built-in PK 类型（20/21/23/1700/16/25/1043）、deterministic collation、valid ready immediate default B-tree primary key；不满足 typed join 等价条件，走原 full fallback（若原路径拒绝则同样拒绝）。非有限 Numeric PK 或无法规范转换的 key fail closed，不能隐式截断/舍入。保持精确 Numeric、bigint、复合键与 Unicode；不经 Python float，不将 JSONB text hash 当主键等价。类型化 join 的返回键仍须用 PG JSONB equality 核对原完整请求键，处理 1 与 1.00 数学等价但表示不同；不同表相同 PK 不混合。禁止用单列 IN 实现 composite PK。

示意（非可直接执行 SQL）：

```sql
WITH wanted AS (SELECT DISTINCT ... FROM jsonb_to_recordset($1->'keys') AS k(...typed PK...))
SELECT <actual full PK JSONB>, <projected JSONB of required columns>,
       pg_relation_filenode(t.tableoid)::text || ':' || t.xmin::text || ':' || t.ctid::text AS version_ref
FROM ONLY <validated relation> t JOIN wanted k ON <all typed PK equalities>;
```

明确只对 required columns 生成 `jsonb_build_object` 或等价 projection，不先执行 `to_jsonb(t.*)` 再删除列。缺失请求键是已执行查询后的 MISSING，而不是未读取。每个有效历史 DataNode 独立比较历史值、当前值及真实 row token；同键不同历史版本共享当前 observation，但分别产生证据。旧 `physical_observations` 可抽取共用 comparator SQL / C 代码，增量路径必须先限制历史集合为 E_ext 与 E_own 再比较，不得先比较全部再丢弃结果。即使 token 相同仍执行必要值比较以检测 anomaly，保留 unsupported/nonfinite/null 等规则；缺失或不可比较 -> effective_unverifiable；版本变化但值相同 -> version evidence，不制造物理失效；own reads 依历史 PWS 查找并保留 unresolved obligations，不用业务表找 staged token。禁止以当前 token 重写历史节点。

对每个 requested key 建立 coverage 记录（found/missing），检查返回无重复、无未请求键、所需列均被实际读取；缺失列与真实 JSON null 区分。所有 native metadata buffer/SPI tuple ownership 遵照 12B MemoryContext；不保留跨调用指针。支持合理 bounded batch，例如 256/1024 keys，可按关系分块；按批次与关系而非每列/节点发查询。显式限制 request/projection/report 体积、节点数与中断检查；超限失败或受控 full fallback，不截断，不把错误捕获后当成功。记录实际查询数/返回 rows/cells/bytes。对于 dense ERS 或 unsupported path，可明确选择 full fallback 并完整返回诊断；记录 reason，不强行要求 planner 使用 index，不设置 enable_seqscan=off 作为生产优化。至少用 EXPLAIN (ANALYZE, BUFFERS) 验证选择性访问是否真实使用 PK 索引，报告 heap/index block 读取与 CPU，不将 projection rows 直接等同于物理 I/O（PG 行存储）。

## 4. Independent logical membership and write obligations

不能用 sparse physical frame 计算逻辑范围；必须有独立的 `LogicalObservation`。保持每个 SQL / dependency index 的当前匹配 PK 集合、historical keys、added/removed、reason、status 与 full reference 一致。具体实现：

1. 每表首先进行 bounded key-only observation（全表完整 PK projection，不读全部 payload），验证原 10000 行上限、PK 完整/唯一/有效，保留空表 anchor；可用此集合回答无过滤的 membership 和检测候选键，且避免每个 SQL 重扫全行。该阶段会扫描所有 keys，因此不得声称总数据访问从 N 变为 E；只声明物理值读取/比较缩减，统计 range/key scans 的开销。可以把计数/键验证融合，但不能省略原限制或 PK 安全检查。
2. 对每个不同的 `(relid, filter, predicates)` 批量/逐逻辑查询执行完整匹配键查询，复用 `bl_g0_match_expression`，仅构造 PK + filter/predicate 实际引用列的 JSONB projection（与原 `to_jsonb(t.*) @> filter` 及 numeric type guard 精确等价）。无过滤使用 key-only 结果；相同逻辑查询可共享 external matching keys，仅在同一 RR call 内。不要直接转写为 SQL `WHERE col=...` 导致 null/containment/类型语义漂移。若无法保证等价，回退 full reference；unsupported filter/type 沿用 UNVERIFIABLE。任何新匹配成员、删除/移出成员必须被检测，即使其历史 DataNode 从未进入 ERS。非匹配行值变化不单独制造 membership conflict。
3. 每个历史 reader 叠加其 `visible_intent_refs` 中该关系的真实 PWS 行，应用同一 filter/predicates；不得叠加后续 intent，不修改历史。外部与历史 own PK 碰撞即原逻辑 `UNVERIFIABLE`，不可用 overlay 隐藏外部行。对 writing SQL 的逻辑项保持 `UNRESOLVED_WRITE_DEPENDENCY` 与原 reason/metadata，不把 INSERT result_ref 当 pre-read matching set。unsupported/missing relation 必须沿用 fail-closed 路径。
4. 所有 active PWS key 使用实际 sparse observation 或 key scan + 实际 token lookup 检查，沿用 `bl_pws_write_observations` 输出：KEY_COLLISION / OBSERVED_KEY_ABSENT，external_version_ref，commit_candidate_blocked，final_constraint_validation_required=true；仅后者不意味着可提交。own read 和写入义务仍全部保留。legacy 实际写入的情况走 full reference。

所有数据读取在同一个显式 read-write RR 事务的同一观察快照下，业务查询使用 read_only SPI；禁止在多个 phase 使用最新业务快照或重新开启 RR。当前 catalog check 可继续按旧代码使用 GetLatestSnapshot，仅限 catalog。不得宣称 RR as-of 是最新或有提交授权；所有业务读取仍 `authoritative_for_commit=false`。遇到 DDL/权限变化、异常、取消、超时沿用现有 ERROR/rollback，不能偷换快照。

## 5. APIs / report contract

保留 graph-only public payload，禁止 supplied frame/evidence/id list/skip flags。新增 `validate_conflicts_incremental` 与 `propagate_invalidations_incremental`（原 dispatcher 中通过相同 `check_graph`, generation/repair guard；incremental operation allowlist 与旧 operation 一致）。建议内部 enum `FULL_DIAGNOSTIC` / `ERS_INCREMENTAL`，分别由可信调用方指定；如果 `observed_frame != NULL` 强制 full，不允许 sparse frame 填入 `char **observed_frame`。可将 propagation 内部入口扩展 mode，原 entry wrappers 不变。

为避免破坏已有使用者对全局诊断的依赖，旧 API 仍执行全量。增量 API 报告必须显式标明：

```json
{"observation_mode":"ers_incremental","physical_diagnostic_scope":"effective_external_only",
 "full_physical_diagnostics_available":false,"authoritative_for_commit":false,
 "changed_data_node_ids":null,"unverifiable_data_node_ids":null,"pruned_changed_data_node_ids":null,
 "version_changes":null,"effective_version_changes":[],"effective_unverifiable_observations":[],
 "effective_changed_data_node_ids":[],"effective_unverifiable_data_node_ids":[],"trigger_ids":[],
 "observation_stats":{"raw_external_read_count":0,"effective_external_read_count":0,
 "compared_external_node_count":0,"skipped_pruned_external_node_count":0,
 "physical_requested_keys":0,"physical_found_keys":0,"physical_projected_cells":0,
 "key_scan_rows":0,"logical_query_count":0,"logical_matching_key_rows":0}}
```

以上为空图示意，真实值计算所得。旧全局 changed/U/pruned counts、unverifiable_observations 等不可观测字段为 null 或在独立明确 scope 中缺省，不可填空数组/0 表示未变；保留静态计数（独立 metadata 计算，不从子集错误推算原始读数）。`effective_version_changes` 仅含 E_ext 的行版本分组及 data IDs，区别于 full version_changes（可能含被剪枝列）；同表同行旧版本不同保留独立条目。有效 U 及 binding observations 完整。对已有 C3 依赖字段保持数组形状及语义：`effective_changed_data_node_ids`, `effective_unverifiable_data_node_ids`, `trigger_ids`, `affected_svn_ids`, `semantic_results`, `physical_routes`, `logical_checks`, `logical_routes`, `own_read_obligations`, `private_write_observations`, `write_obligations`, `execution_dependencies`。保持稳定排序及报告验证 ID/snapshot identity，指向 evidence 的路径有效。full fallback 明确 `requested_mode=ers_incremental, observation_mode=full_diagnostic, fallback_reason=...`, 原诊断字段完整、有效版本字段也可由全量投影计算；不要将 fallback 计为成功 sparse 读取。

Task08 `seed_physical` 用 effective sets/trigger 核对 G2 权威路由；`seed_logical` 用全部逻辑 checks/routes；这些字段不可更改判定。传播状态、ready/blocked、unresolved、eager closure 完全等价（比较时只忽略不同 validation_id、timings 等非决策数据）。不改变传播算法，不将未检查 SVN 默认为 TRUE。

## 6. Managed repair integration

新增 `begin_transaction_round_incremental`（或现有 begin_transaction_round 的显式且向后兼容 observation selector；选其一，避免同时两套控制），使用与原 round 完全相同 owner/generation/last_round_xid/pending/budget locks 和 report provenance。Python `repair_until_observed_valid(..., observation_mode="full"|"incremental")` 默认 full 保持旧行为，显式 incremental 时调用新增 managed op。原 `begin_transaction_refresh` / refresh=True 强制 full regardless of requested observation mode（报告 actual mode），因为必须把完整 `frame` 送进 12B `bl_certify_frame`。检查 `bl_generation_guard`, `bl_repair_guard`, `bl_repair_check_source`，禁止新 op 绕过 managed graph gate。旧 standalone repair API 可继续 full，或显式 opt-in 但不要扩大本阶段范围。最终 `try_commit_transaction` / semantic_commit 不改任何验证/锁/出版路径，不接收增量报告授权。正常修复仍由 09B 重建完整输入、09C 重建派生图，不能用 sparse frame 喂业务模型。版本切换后读取新 E / 新 bindings，绝不复用旧 plan。

算法摘要：

```text
validate_incremental(graph):
  check graph/session/committed G2/RR; audit own history
  plan = derive from frozen ERS + all logical deps + PWS
  lock and validate all relevant source relations
  key_inventory = bounded all-PK scan (same RR)
  physical_frame = batch projected PK fetch(plan, same RR)
  effective_obs = compare E_ext, retain E_own obligations
  triggers = changed OR unverifiable (effective external only)
  affected = reverse_lookup(triggers)
  evaluate each affected SVN once, all bindings from same RR frame
  resolve gates with original route coverage
  logical = independent membership checks + own history prefix
  writes = all PWS key observations; retain constraints
  report scoped evidence, no commit authority
  return report
```

Reference path stays authoritative for full diagnostic requirements. 12C-1 does not reduce final full certification scope; no claim of direct physical I/O savings at commit. Any speculative density threshold must be measured and documented; start with explicit opt-in path and simple supported-shape fallback.

## 7. Same-snapshot differential and acceptance tests

Keep full reference; use private compile-time compare build or test-only C harness invoking both on the SAME real RR snapshot, not a public endpoint accepting a frame or untrusted results. Full/incremental standalone calls may be paired in one RR transaction on unchanged frozen graph (no round side effects), normalized evidence compared; for managed round compare internally before recording attempt; don't run both in timed production benchmarks. Use >=100 seeded real PG cases (seed recorded, representative topology variation rather than only repeated values). Compare full projections to incremental: effective ΔC/U/triggers; full version groups projected onto E_ext (recompute group status from remaining observations, not blindly retain status of pruned anomaly); all relevant semantic binding observations/results; gates/route partitions; logical status and keys/reason; PWS status/token; own/write obligations; propagation states/direct/pending reasons/readiness; no changes to graph. Test native error/malformed input fail closed, not necessarily exact error strings. If a previously accepted behavior is intentionally strengthened, explain and add regression rather than hide differences. 629 old tests must remain.

| ID | Required real PostgreSQL tests |
|---|---|
| C01 | full APIs compatible, empty graph/empty ERS/empty result; E contains required external reads when internal declaration absent; correct metadata scope/null diagnostics; no source evidence injection. |
| C02 | multiple per-edge masks: prune brand or B.price on one path but retain on another; ERS union, residual REQUIRED_READ; same key different versions; no pruning of effective route. |
| C03 | same-value UPDATE, ordinary value change, same token/value anomaly (admin fault), delete, PK move, unsupported or nonfinite values, numeric scale-only change. Match task07 effective evidence; final 11/12B unchanged. |
| C04 | typed composite PK (numeric 1 vs 1.00, bigint >2^53, Unicode/varchar/text/bool), different tables same key, all key columns, collision, missing, empty request, batch boundary. No lossy cast. Unsupported PK/collation fallback or reject. |
| C05 | multi-binding and overlapping SVN; unchanged binding on other relation, simultaneous changes, FALSE/UNKNOWN, missing/null, all required gates. Verify complete current binding frame even when only one input changes; old fixed TRUE never reused. |
| C06 | new matching row/empty-to-nonempty, removed member, existing row starts/stops matching, nonmatching addition (membership unchanged, final full may reject), filter null/numeric/compound predicates; logical checks independent of ERS; unsupported type reason. |
| C07 | multiple own intents, before/between/after reader prefixes, external collision with prior and future intent, PWS-only target outside physical ERS, own READ/RAW obligations and legacy fallback. |
| C08 | all source locks/ACL/DDL; concurrent writer between physical and logical phases commits; same RR as-of observation remains consistent across phases, subsequent fresh RR sees new change; old RR permitted as-of, RC/read-only/uncommitted G2 rejected as before. Use real multi-connection barriers, no public unsafe hooks. |
| C09 | all task08 propagation cases plus diamond/multiple roots/zero mask; incremental normalized decisions equal full, same unresolved write/own/logical obligations; affected SVN counts equal. |
| C10 | managed round with opt-in incremental, stale generation and pending candidate rejection, repair A/X -> B/X -> B/Y, actual callback counts, new E binding next round; no-repair cases; refresh and final commit always full; external key collision remains WRITE_BLOCKED; original graph/PWS immutable. |
| C11 | sparse vs dense/fallback, graph/table/byte caps, 10000 visible rows incl pruned ones (no bypass), too-large request, interrupt/timeout, failed attempt cleanup and retry; no leaked session privileges or stale memory. Complement 12B hash collision/memory limit tests if touched; explicitly report remaining sanitizer coverage. |
| C12 | 1.13 -> 1.14 upgrade and fresh install, committed receipt unchanged, old legal graphs work, old grouped_cleaning, full regression native and compare builds. >=100 seeded actual PG comparisons and failures reproducible. |

For C08 a concurrent writer may commit while RR reader holds ACCESS SHARE; assert both paths observe the SAME old/new consistent snapshot, not necessarily latest. If compare mode produces two validation IDs, compare normalized paths not UUIDs. A full fallback must retain original full diagnostics and be explicitly identified; do not use fallback to hide incorrect differential results.

## 8. Benchmarks and metrics

Create `benchmarks/ers_incremental_validation.py` and raw `docs/BranchLab_12C1_Benchmark.json`; use same implementation build full vs incremental and pinned 1.13 reference on matched states. Do not compare old full commit vs incremental observation; isolate observation costs, then separately test managed repair loop with same outcome and model/plan counts. PG16.6 WSL settings, one warmup + >=10 formal samples per key comparison, 20 preferred for P95, alternate full/sparse order in equivalent fresh RR snapshots and retain-history / fresh catalog modes. Profile separate from timing. Report all slow samples, fallback frequency, errors and no cherry-picking. No model latency simulation necessary in component test. Real concurrent external changes committed before observation. Record setup/initial G0/G1/G2/plan generation separately (can be expensive; no hiding it). Equal constraints and final actual outcomes where relevant.

Suggested matrix: external N=100,1000 and 5000/10000 if feasible within existing graph/frame limits; same table with 5/20 columns including non-core payload; ERS external retention ~1%,10%,50%,100% (report actual fraction, distinct row fraction and projected column fraction separately; same cell fraction can mean different row access); 1/4/16 SQL reads with repeated keys, 1/8/32 DATA_FLOW consumers or guards in feasible cases. Fixed fixture uses valid pruning and guard stubs; don't prune semantically essential data to hit target. Cases: no change, only pruned change (full detects, incremental diagnostics unavailable but effective behavior identical), retained change C2 TRUE/FALSE, cross-row/SQL rule, residual direct route, logical-only phantom, own key collision, dense E. Separate physical-only selective vs logical full membership workloads (unfiltered key scan, selective range filter, dense range predicate) and large non-core payload. Reproduce original 1000-row order case. Include pruned-only physical work elimination with no guard, and true guard case to show both C1/C2 effects. Use independent setup for 1.13 cross-version, same-revision full/incremental primary controlled comparison.

Per attempt record (counts actual, not only planner estimates): raw historical READ nodes, distinct external historical row-version groups, E_ext nodes, E_own, retained cell/row fraction, actual compared node count, skipped nodes, distinct requested/found/missing keys per relid, projected columns/cells, projected JSONB bytes, key inventory rows/bytes, logical external query count and returned matching keys, per-SQL own overlay count, write-key probes, affected/evaluated SVN, route count, full/fallback/sparse mode, memory allocated/peak proxy, report bytes, metadata SPI queries vs physical fetch vs logical/key scans, business query plans + actual buffers/rows/loops; counts per batch. Time: static plan/audit, metadata/lock/catalog, key scan, projected fetch, physical comparison, ERS grouping, SVN reverse/eval/gates, logical matching/diff, write obligations, report assembly, client total, propagation; no overlapping phase double-counting. Use actual PG EXPLAIN ANALYZE BUFFERS on safe SELECTs with matching typed parameters in separate diagnostic run; observe plan choices, not force indexes. Keep source value projection data volume and actual buffer I/O distinct. For physical data access measurement note shared buffers and heap tuple layout; logical key scan may dominate, index-only scan not guaranteed. Full baseline collects full row values, sparse reads only necessary values, no claim that it touches fewer disk blocks without measurements.

Provisional targets (not correctness gates based on a synthetic percentage): for 1000-row, <=10% effective external cell retention cases with sparse key/column selection and comparable logical obligations, observed external comparison count exactly |E_ext|, zero comparison of pruned external DataNodes; physical value projection and comparison costs measured separately; target >=50% reduction in physical payload bytes and >=30% physical collect+compare CPU/wall component reduction, <=20% reproducible total regression at dense ERS (otherwise choose documented full fallback). End-to-end validation median improvement target >=20% on selective workload, but report actual results if key/range overhead offsets gains. Keep effective states/gates identical and final outcomes unchanged. No performance promise for total business I/O or final commit. Report median/p95/min/max, sample n; small n P95 descriptive. If not achieving target, identify component and decide whether to optimize key scans or reuse projected observations before proceeding. Final experiments with 2PL/OCC/real LLM remain task13.

## 9. Deliverables / review gate

Suggested modules: `native/conflict_validation.c/.h`, new `native/incremental_observation.c/.h` if needed for plan/projected fetch/key membership; `native/invalidation_propagation.c/.h`, `native/graph_generations.c`, `native/repair_workspace.c` (only selection/glue), dispatcher and managed guard allowlist, Python wrappers and explicit opt-in driver, extension Makefile/control/1.13->1.14 upgrade (prefer no DDL). Keep full functions as shared reference; avoid copying whole algorithm or adding public bypass. Preserve existing GraphRuntime / final_commit / semantic_commit semantics. Include tests, benchmark/profile scripts, `docs/BranchLab_12C1_Implementation_Report.md`, `docs/BranchLab_12C1_Benchmark.json`, actual explain plans `docs/BranchLab_12C1_Profile.json`, this spec, README/native README. Code and report commits on semantic-cc; pin baseline and implementation SHA, give full run commands, actual test counts, failure/skip info, benchmark settings and limitations. Report any unimplemented test matrix cells or unsupported path honestly.

Hard gate: full diagnostics remain compatible; incremental reports explicitly scoped; same-snapshot effective obligations and propagation match; all real data access respects ACL/RR and actual row tokens; separate logical membership and all writes verified; no sparse frame enters refresh/commit; no unauthorized new op; all old tests plus new differential tests pass. Performance gate: demonstrate real reduced physical comparison/projected payload, report full cost including all key/range scans and plan overhead. If sparse path slower, don't claim overall improvement or remove full reference. No general correctness proof or production-scale claim from this task. Next task 12C-2 may optimize static SVN/graph compilation and paths after profiling; 12C-3 local SQL execution and incremental derived graph updates remain separate. No cross-call certificate cache introduced here.
