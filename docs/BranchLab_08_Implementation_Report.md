# 任务 08：条件化失效传播与局部修复候选

日期：2026-12-10。完成一次可信 RR 验证之后的 SQL/LLM 执行状态、直接原因/前驱阻塞、必要执行依赖传播、修复依赖前沿及同轮 eager closure 对照。直接证据提升 INVALID，后继结果不确定性仅提升 PENDING，优先级 INVALID > PENDING > VALID。没有重执行、动态重绑、暂存写集、版本修复或提交授权。

## 基线、版本和环境

- 开工分支 `semantic-cc`，HEAD `5edfb540bff9801fa5ccc2f0153e5d88991dd08b`，与指定任务 07 基线一致，祖先检查通过。唯一未跟踪文件为用户任务规范 `BranchLab_08_Conditional_Invalidation_Propagation.md`，保留原文并纳入交付。
- 实现/验收结束提交：`98c2c280f8ed590db66a2ab6afa9178ac8b0bd79`。该提交包含代码、测试、真实示例、接口文档与原始实验数据；本报告随后独立提交记录实际 SHA，不改变验收代码。
- 本机 WSL Ubuntu 24.04、内核 6.6.87.2-microsoft-standard-WSL2、Python 3.12.3、PostgreSQL 16.6、GCC/PGXS/SPI。未使用 node1、修改 PostgreSQL 内核或旧版发布协议。
- 新建独立 UTF8 库 `branchlab_propagation_test`，默认扩展 **1.6**。运行时 `/home/dayday/.local/branchlab-pg16`，专用 socket `/home/dayday/.local/branchlab-g0-run`、55432 端口、TCP 关闭。正常测试/示例/benchmark 为普通角色 `branchlab_g0_runner`；dayday 只安装、隔离升级、故障注入。
- 修改前完整基线 **360 passed，0 failed，0 skipped，41.05 s**。最终完整回归 **384 passed，0 failed，0 skipped，52.09 s**。新增 **24** 项：23 个真实 PostgreSQL 验收案例与 1 个生产共用私有 C walk 内核单测。
- 1.5→1.6 脚本只有说明注释，没有 DDL，不新增持久状态表，不自动改变 G2；保留全部旧安装链。实测新 binary 在 1.5 catalog 已提交 G2 上传播，升级到 1.6 后图/ERS/mask/SVN 不变，旧 validate_conflicts 仍独立工作。
- 实验结束后正常停止专用 PostgreSQL 服务，保留运行时及全部新旧实验库。升级兼容不是旧 backend 热加载或跨会话接管；后续按任务 01 的 pg_ctl 方式重启即可复现。

## 实现与接口

| 文件 | 改动 |
| --- | --- |
| `native/invalidation_propagation.c/.h` | 单次可信验证、批量执行 DAG/自产 provenance、物理/逻辑种子校验、原因/前沿/报告 |
| `native/propagation_walk.h` | 生产与独立 C 单测共用的 SQL-free 线性 topo walk，支持 Pending-only 种子及 eager 对照 |
| `native/branchlab_g0.c`、Makefile、control、1.5→1.6 脚本 | 新 dispatcher、编译依赖和默认 1.6，无新目录 |
| `branchlab/physical_graph.py` | propagate_invalidations 薄方法，只传 graph |
| 三个既有订单示例 | 可选 unfiltered Q1/propagation 回调入口；旧参数默认和旧行为保留 |
| `examples/invalidation_propagation.py` | 15 个独立真实订单历史，包含过滤与未过滤 Q1、真实外部提交和原后端 RR |
| `tests/test_invalidation_propagation.py` | 24 项 I01–I12 验收、参考 DAG/closure 和 private C kernel 单测 |
| `benchmarks/invalidation_propagation.py` | 九组真实 chain/fan/diamond/random、根比例与 SVN 覆盖率实验 |
| `BranchLab_08_Example.json`、`BranchLab_08_Benchmark.json` | 实际状态、完整 task07 报告和所有原始样本 |
| README、`native/README.md` | 状态/快照/引用契约、版本、限制和复现 |

新增 operation `propagate_invalidations` 的 payload **仅 graph**。原 dispatcher 验证 owner/PID/backend_start 并锁 graph 行；模块内恰好一次 bl_validate_conflicts，继承显式 READ WRITE RR、已提交 G2（包括 SAVEPOINT 检查）、源 SELECT/DDL/类型/行数/快照限制。拒绝 report/validation_id/状态/节点/快照/supplied results 等外部证据；不由 Python 采集报告再传回，不主动提交/回滚用户事务。

返回同一次 validation_id、snapshot、snapshot_scope、input_source=current_database_snapshot、authoritative_for_commit=false，并嵌入完整原始 validation_report。该调用之后只查历史/覆盖元数据，不再次采集业务观察帧，不重算另一轮验证。没有持久执行状态、缓存 TRUE、历史版本更新或业务 DML。

## 种子与义务

| 任务 07 证据 | 本阶段处理 |
| --- | --- |
| G2 direct_routes | target INVALID，区分 DIRECT_PHYSICAL / UNVERIFIABLE_PHYSICAL |
| guarded OPEN_FALSE / OPEN_UNKNOWN | target INVALID，保留具体 gate/SVN/路径；UNKNOWN 只是保守需处理，不称为业务谓词已假 |
| guarded BLOCKED | 仅保留通过引用，不能清除其他直接证据或上游不确定性 |
| guarded PENDING | target 至少 PENDING；正常完整 task07 不产生此状态，fallback 不伪造 TRUE |
| 非写 MEMBERSHIP_CHANGED / UNVERIFIABLE | 原 SQL INVALID，沿真实执行结果 DATA_FLOW 使消费者至少 PENDING |
| UNRESOLVED_WRITE_DEPENDENCY / own / write | 独立保留，不单凭存在义务产生状态种子 |
| C1 已剪或仅版本变化而值相同 | 不产生物理种子，保留原版本证据 |

再次对照一次 G2 权威路由，核验 task07 direct/guarded 精确分区、guarded required SVN IDs 和 effective_changed/U union；每个有效 trigger 必须至少有真实路径，U 的 BLOCKED 异常直接拒绝。只以 G2 本轮物理首跳为种子，不使用旧 G1 READ 广播。via_sql 是上下文，不让 Q1 因 A.price→L1 开放就自动 Invalid；独立 REQUIRED_READ 或逻辑证据才会使它 Invalid。

逻辑组逐项校验 source SQL、frozen dependency index/content、LOGICAL_READ_SQL 与实际 DATA_FLOW edge/端点。写逻辑组在 task07 的 logical_routes 中出现，也必须按具体 UNRESOLVED_WRITE_DEPENDENCY 过滤，不扩展成失效。逻辑消费者通过同一 DATA_FLOW 传播 Pending，原因附具体 logical_check_refs，不重复建 LOGICAL_DATA_FLOW 边。

unresolved_obligations.own_reads/writes 为 `{evidence_ref,count}`，解析到 validation_report 完整数组；logical 数组保留 UNRESOLVED_WRITE_DEPENDENCY/UNVERIFIABLE 的 check_index/status/ref。空修复列表或全节点 VALID 不等于义务消失。当前 G0 INSERT 仍是真实已执行写入，本阶段未重放、删除、补偿或伪装为暂存写集。

## 执行 DAG 与规范差异

SQL/LLM 节点和 OUTPUT/CONTROL/DATA_FLOW 批量读取；DATA_FLOW 即使物理 mask 全零，也保留为 SQL 结果不确定性的执行依赖。DataNode 只用作历史观察/路由/provenance，SVN 保留 task07 三态/未执行记录，不获得执行状态。

**规范第 3 节称 READ_OWN_WRITE 当前为 Data→SQL，与已审查基线不一致。** 实际 `branchlab_g0.c` 从自产 Data 的 producer 建 **producer SQL→reader SQL READ_OWN_WRITE**；Data→reader SQL 另外由普通 READ 表示，G1 validate_history 也要求此 SQL→SQL 类型。没有为迎合该描述重写 G0。新模块批量校验 producer/WRITE/Data/READ/SQL→SQL RAW，按精确 witness 投影，保留原 data、WRITE、READ、READ_OWN_WRITE ID。与 Data→SQL 描述的逻辑意图一致，但遵守真实存储表示。

有效自产 G2 路由另投影 producer→实际 LLM/SQL consumer，带 original edge/data/via/provenance；未覆盖 REQUIRED_READ 不丢，mask 全零也不删除 RAW 执行义务。只关联真实读过该自产 Data 的消费者，绝不广播到同表其他 SQL。若自产数据竟被 fixed SVN 覆盖，拒绝整轮而不是拿规则阻断 producer 不确定性。

节点 ID 用哈希查找；全部端点为本图 SQL/LLM、类型正确、正 ID，且每条执行依赖 src ID < dst ID，符合受控 G0 时间顺序。按 ID 排列即为经验证的 topo order；环必有逆序边，因此一律拒绝环/逆序/坏端点。该实现不声称接受任意非时间编号的图。

provenance 按 src/dst/原 edge/类型/data/write/raw/read/via 排序、精确去重，多个类型和自产 witness 仍保留；状态邻接按 unique `(src,dst)` 合并。当前 controlled logical_reads 仅引用自身 SQL，来源不一致的跨 SQL 逻辑映射明确拒绝，未扩展成未经生产入口支持的拓扑。

## 状态、原因与前沿

初始全 VALID。直接 INVALID 种子持有 direct_reasons；门控待定及上游不确定性进入 pending_reasons。一次 topo walk 中，每个 non-VALID 源沿 unique pair 把后继提升到至少 PENDING，保留 INVALID，不反复扫描，不枚举祖先路径。每个 active provenance 记录一次原因。

node_states 按 node ID 返回 kind/event/state/direct_reasons/pending_reasons/blocked_by_predecessor_ids/blocked_physical_evidence_refs。直接原因含 data/via/edge/target/gate/SVN 或 sql_id/logical_dependency_index，并有原 validation_report 引用；上游原因只含直接前驱 ID/本轮状态、dependency index/ref 与具体 logical refs。execution_dependencies 逐项保留原边/自产出处，引用可完整追溯，不复制整段值或所有祖先路径。

Invalid/Pending/Valid 为完整互斥分区。blocked_by_predecessor_ids 包括全部当前 non-VALID 的直接执行前驱，按 ID 去重，Invalid 本身也保留阻塞。ready_invalid_node_ids 仅为没有这类前驱的 Invalid；其余 Invalid 在 blocked_invalid_node_ids。Pending 不进就绪列表，独立 Pending 在 pending_without_execution_predecessor_ids。repair_candidates 按已验证 topo ID 次序列出 Invalid/类型/依赖前沿标志/阻塞父 ID；frontier_semantics 明确只是 dependency_order_only，不授权实际重执行业务写入或忽略自身门控/写义务。

同一可信种子和 DAG 计算 eager_closure_node_ids：INVALID 种子及全部后继作为无条件立即失效策略；Pending-only gate seeds 排除并单独计数。不是 OCC/2PL 对照，更不是实际重执行、实际节省的 LLM 次数。生产与 private C 单测共用 walk，单测覆盖 Pending-only root、多父菱形及 Invalid 覆盖优先级；没有外部 supplied 状态 API。

walk 为 O(V+E)（unique pair 一次、provenance 原因一次）；哈希/排序/元数据/SPI/原因与报告装配另外计。显式上限 100000 execution nodes、100000 projected dependencies、完整组合报告≤64 MiB，超限抛错不截断。状态均在本次 SPI memory 内，事务失败/取消后不留派生状态。

## 验收与真实场景

| ID | 实际覆盖 |
| --- | --- |
| I01 | graph-only、RR/committed G2/SAVEPOINT/owner/跨会话；拒绝 supplied report/ID/节点/候选；旧 validate_conflicts 仍可独立使用 |
| I02 | 无更新、pruned-only、同值/全部规则 TRUE，全 VALID 仍保留原 INSERT 写/逻辑义务 |
| I03 | 15 个真实独立订单；price=12000/memory=32 有逻辑与物理种子，S3 TRUE/FALSE、via_sql 不自动 Invalid、未过滤 Q1 隔离 L1 失效 |
| I04 | BLOCKED 与 residual 同目标不清原因，多规则 FALSE/NULL→UNKNOWN，DELETE 的有效 U；独立 REQUIRED_READ 使 SQL INVALID，规则 TRUE 的消费者仍 Pending |
| I05 | 链/分支/菱形、多父、多边、空图/孤立 LLM；状态不降级、前驱去重、原因保留多边 |
| I06 | 空原查询/空 mask 的真实新成员、logical UNVERIFIABLE，SQL INVALID/消费者 Pending，写 unresolved 非种子 |
| I07 | OUTPUT/CONTROL/DATA_FLOW，真实自产 WRITE/READ/RAW 以及有效 own G2 MASKED/REQUIRED；producer Pending 影响后继，mask 全零 RAW 仍保留；旧 S3 TRUE 不门控 L1 输出 |
| I08 | 完整互斥分区、ready/blocked Invalid、Invalid 受上游阻塞不降级；private C walk 检查 Pending-only 种子/eager 排除，没有伪造真实 task07 缺门控轮次 |
| I09 | UUID/snapshot 与内嵌同轮一致、validation_call_count=1、固定 RR 看旧提交、下一 RR 重算；恢复历史值只保留版本证据 |
| I10 | 图/ERS/mask/SVN/G2/业务行相等；statement_timeout/SAVEPOINT 失败无状态，跨会话拒绝、release 后不可访问 |
| I11 | 种子 20261211 的 6 个真实随机 16 LLM DAG，对照原 G0 边/独立直接根和参考 topo/closure；管理员注入逆序环、坏类型、错 own provenance 均拒绝并恢复 |
| I12 | 1.6 新装、1.5→1.6 no-DDL 保留已构建图；原 360 项完整通过，旧 grouped_cleaning 独立执行 |

24 项中 23 项依赖真实 PostgreSQL 普通角色/第二连接，1 项是生产共享私有 walk 的 C 单测。正常完整 task07 不自然产生 gate PENDING；只测试私有内核的保守 Pending 传播，没有用 mock 报告或增加生产注入入口冒充真实验证。环同样不能由正常 add_edge 创建，明确使用管理员隔离故障测试。

自产无变化案例使用独立写表，避免把“先读同一表、再真实 INSERT”造成的真实 membership 差异误当无外部变化。后者会被 task07 合法报告为范围变化；没有为了全 VALID 隐藏该证据。写/自产义务本身始终不直接触发执行状态。

订单状态实测（顺序 Q1/L1/Q2/L2/Q3）：

| 场景 | 状态 | 依赖前沿 |
| --- | --- | --- |
| 无更新、brand-only、同值、price≤10000、memory=64、S3 TRUE | 全 VALID | 空；写义务仍在 |
| price=12000 或 memory=32（有过滤） | INVALID / INVALID / PENDING / PENDING / PENDING | Q1；L1 自身 Invalid 但受 Q1 阻塞 |
| S3 FALSE 或 S3 TRUE + Y residual | VALID / VALID / VALID / INVALID / PENDING | L2 |
| DELETE A | INVALID / INVALID / PENDING / INVALID / PENDING | Q1；U 与各上游原因独立保留 |
| 未过滤 Q1，price=12000 + weight=20（S3 TRUE） | VALID / INVALID / PENDING / PENDING / PENDING | L1；S3 通过仍不能清 L1 OUTPUT |
| 未过滤 Q1，price=12000 + S3 FALSE | VALID / INVALID / PENDING / INVALID / PENDING | L1；L2 保持 Invalid 且在 blocked_invalid |

额外的真实空查询插入测试：DeltaC 为空仍使 SQL INVALID、消费者 Pending，没有因空物理 mask 丢逻辑路由。所有示例在独立图上实际第二连接提交，验证/传播没有重放原 Q3 INSERT 或修改订单行；完整 task07 版本/门控/逻辑/写证据嵌在 `BranchLab_08_Example.json`。

WSL 最终命令：

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG"
make -C native PG_CONFIG="$PG_CONFIG" install
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_propagation_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_propagation_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q  # 384 passed in 52.09s; 0 failed, 0 skipped
python3 -m examples.invalidation_propagation > docs/BranchLab_08_Example.json
python3 -m examples.grouped_cleaning
python3 -m benchmarks.invalidation_propagation --repetitions 5 --output docs/BranchLab_08_Benchmark.json
```

旧 grouped_cleaning 独立执行仍 published=true、reason=committed、winner=fill_20、ignored_events=1；没有把本报告接入旧发布协议。

## 九组真实 DAG 性能实验

benchmark 使用受控 read/LLM 入口实际创建 chain/fan/diamond/random，不使用 fake graph 替代实验。每个图只有一个源 SQL、一个真实源行，C1 只留 n 列；控制 32–512 LLM、1/4/16 直接根、0/.5/1 SVN 覆盖，第二连接真实提交 n=11（OPEN）、n=2（规则 TRUE）或仅 noise 变化。不同语义传播和 eager 在**同一调用、同一真实种子/DAG**内对照。

每案例一次 warm-up+五个新 RR 正式样本。G0/C1/G1/SVN/G2/外部更新分开单次记录；客户端计时含验证、SPI、JSON 格式化/传输/解码，排除 BEGIN/ROLLBACK/setup。原生阶段分 validation、DAG/hash/provenance/topology、seed consistency、walk+eager、candidate assembly；native_stages_ms 截止最终外层 JSON 格式化前，不是完整服务端计时。

以下时间为 median / nearest-rank p95（ms）。V 为 LLM 数，另有 1 SQL；E 是保留多边 provenance 的 DAG dependency 数：

| 拓扑/V/根/覆盖/变化 | E | Invalid / Pending / ready / eager | client median / p95 | walk+eager median |
| --- | --- | --- | --- | --- |
| chain/32/1/0/OPEN | 36 | 1 / 31 / 1 / 32 | 14.375 / 14.498 | .009 |
| chain/128/1/0/OPEN | 146 | 1 / 127 / 1 / 128 | 18.556 / 19.552 | .032 |
| chain/512/1/0/OPEN | 585 | 1 / 511 / 1 / 512 | 62.475 / 64.866 | .125 |
| fan/128/1/0/OPEN | 146 | 1 / 127 / 1 / 128 | 17.775 / 18.933 | .036 |
| diamond/128/1/0/OPEN | 188 | 1 / 127 / 1 / 128 | 18.867 / 19.081 | .043 |
| random/128/4/.5/OPEN | 278 | 4 / 124 / 1 / 128 | 22.616 / 24.720 | .068 |
| random/128/16/1/TRUE | 290 | 0 / 0 / 0 / 0 | 25.079 / 27.191 | .001 |
| diamond/256/16/.5/TRUE | 392 | 8 / 240 / 1 / 248 | 34.378 / 35.689 | .085 |
| fan/128/1/1/pruned | 146 | 0 / 0 / 0 / 0 | 17.301 / 17.672 | .001 |

512 链：conditional visited dependencies=584、unique visited pairs=511（原 source SQL VALID，其唯一 DATA_FLOW 未传播），保留 511 个 Pending。128 菱形：E=188、unique pairs=170，active provenance=187，直接前驱按 pair 去重但各边原因完整保留。部分覆盖菱形有 8 个 Invalid，其中 ready=1、blocked=7；不能因节点已 Invalid 就丢弃阻塞父信息。

阶段示例：512 链的 validation 10.171 ms、DAG/load 43.754、seed check 1.300、walk+eager .125、candidate assembly .341（各独立 median 不要求相加精确等于总 median）。128 链相应 DAG/load 6.347 ms，说明元数据/SPI/JSONB 成本不是纯 O(V+E) walk；没有把任务 07 扫描或 DAG 加载成本说成传播指令成本。

所有样本/median/p95、实际 V/E/pair/访问边/分类计数、setup 和外部更新均在 `BranchLab_08_Benchmark.json`，failures=[]。紧凑客户端报告首样本约 22509–292087 字节；assembly 时 SPI context 分配观测约 1.6–9.9 MB，包含 task07 临时对象及分配器容量，不是 peak/RSS，也不是独占图存储大小。小样本 p95 不能推广稳定尾延迟。

该对照只说明条件策略的即时 Invalid/Pending 前沿不同。Pending 不能直接复用，不能将 511 Pending 解释成省去 511 次 LLM 或实际修复加速；没有执行修复、传统 OCC/2PL、吞吐、提交率或模型质量实验，也未重复十万节点昂贵 G0。

## 限制与下一步

- 状态仅针对冻结历史执行实例在本次 RR 观察下的证据。快照可已固定，验证后仍可再变化；没有最终提交快照、OCC/ACID 或图外用途保证。
- 排序/元数据查询/JSONB 和旧 task07 全扫描成本保留，没有重写存储层或提高通用 SQL/PK/类型支持范围。projected dependencies 的上限独立于原物理数据项上限。
- 旧固定 SVN 不保护执行输出；L1 重选 B 需要新绑定/派生图。当前不把 Pending/Invalid 转回 Valid，不缓存跨轮状态，未来任务 09 负责按新输出重新判定。
- 就绪前沿只是依赖排序，没有授予业务写重执行权。现有 INSERT 已实际发生，任务 09 必须先引入真正暂存写集；不重放/补偿/删除旧写入。
- C1 旧低层不同候选可能累计剪枝的待办不在此修复；继续一轮受控计划和冻结边界。规则正确充分仍是研究假设，VALID 状态也不是事务可串行化证明。
- 管理员故障测试用于拒绝/原子性，不作为任意 SQL 或任意编号 DAG 的支持证明。普通角色没有新持久状态可编辑，release 按原语义清理，派生内存不跨调用。

交付可供任务 09 消费依赖前沿、Pending、直接证据和完整未解决义务；尚未执行任何局部修复或任务 10 提交动作。
