# 任务 07：真实冲突检测与增量语义验证

日期：2026-12-10。完成真实外部事务提交后，在原 graph 后端同一 REPEATABLE READ 观察快照内采集当前帧、检测物理/逻辑变化、按 ERS 过滤、去重定位 SVN、读取所有绑定并原生求值，再执行 G2 合取门控。输出只读报告，保留版本证据、不可验证、自产和写义务，不提供提交授权。

## 基线、版本与环境

- 开工分支 `semantic-cc`，HEAD `9e38197caeff8ae85038d69d4a4985126fdaaed4`，与指定任务 06 基线一致，祖先检查通过。唯一未跟踪文件为用户任务规范 `BranchLab_07_Conflict_Detection_and_Incremental_Validation.md`，保留原文并纳入交付。
- 实现/验收结束提交：`495cfd18718c2567aff2164303125c754420c56d`。该提交包含实现、测试、示例、接口文档和全部原始测量；本报告随后独立提交补入实际 SHA，不改变验收代码。
- 本机 WSL Ubuntu 24.04，内核 6.6.87.2-microsoft-standard-WSL2，Python 3.12.3，PostgreSQL 16.6、GCC/PGXS/SPI。没有使用 node1、修改 PG 内核或旧原型发布协议。
- 用户目录运行时 `/home/dayday/.local/branchlab-pg16`；专用 Unix socket `/home/dayday/.local/branchlab-g0-run`、端口 55432，无 TCP。新建独立 UTF8 数据库 `branchlab_conflict_test`，正常测试/示例/benchmark 为普通角色 `branchlab_g0_runner`；管理员 dayday 仅安装、隔离升级、权限/历史故障注入及观察锁屏障。
- 修改前完整基线 **318 passed，0 failed，0 skipped，33.55 s**。最终完整回归 **360 passed，0 failed，0 skipped，41.06 s**，新增任务 07 **42** 项。旧 grouped_cleaning 独立执行成功。
- 默认扩展 **1.5**。1.4→1.5 增量脚本只有说明注释，没有 DDL；不新增持久表或修改任何 G2。新二进制兼容旧 1.4 catalog；实际测试先验证旧 G2，再升级至 1.5，历史/计划/图保持相等。保留旧安装链和全部实验库。
- 实验结束后已正常停止专用 PostgreSQL 服务，运行时与新旧数据库均保留。可按任务 01 的 pg_ctl 命令重启复现；不需要远端节点。

升级测试仍使用新 binary + 旧 catalog，不代表旧 backend 热加载二进制或跨会话接管。没有自动提交用户事务的 wrapper，也没有伪造私有写集。

## 实现文件及内部接口

| 文件 | 作用 |
| --- | --- |
| `native/conflict_validation.c/.h` | RR/提交契约、临时帧、批量历史比较/ERS、增量求值、逻辑 membership、报告和阶段计时 |
| `native/execution_helpers.h`、`branchlab_g0.c` | 复用 session_user 源 SQL、关系校验、原 G0 的精确匹配表达式；仅 Task 07 catalog 检查使用 latest snapshot |
| `native/semantic_nodes.c/.h` | 抽取内部可信 current-frame evaluator，复用原 Numeric typed AST；旧 supplied/historical 接口不变 |
| `native/semantic_graph.c/.h` | 抽取内部本轮真实结果合取入口，保留旧 supplied_results 接口和 authority=false |
| Makefile、control、`branchlab_g0--1.4--1.5.sql` | 默认 1.5、无新增存储的升级链 |
| `branchlab/physical_graph.py` | validate_conflicts 薄包装，只传 graph，不采集/去重/求值或管理用户事务 |
| `tests/test_conflict_validation.py` | 42 项真实双连接提交、RR/DDL/权限/取消/升级/随机参考及完整订单验收 |
| `examples/conflict_validation.py` | 12 个独立真实订单场景，保留实际 INSERT 义务，前后历史及业务数据断言 |
| `benchmarks/conflict_validation.py` | 九组真实外部更新、每样本新 RR、原生阶段与客户端计时 |
| `BranchLab_07_Example.json`、`BranchLab_07_Benchmark.json` | 实际报告及完整原始样本；无模型凭据或外部数据集 |
| README、`native/README.md` | 版本、调用/快照/类型契约、限制与复现 |

临时 CurrentObservationFrame 只存在本调用 SPI/PG memory 中，结束即释放。没有 temp/persistent 业务副本、轮次缓存或历史版本更新。

## 快照、权限及调用契约

唯一新增外部操作：`SELECT branchlab_g0.call('validate_conflicts', payload::jsonb)`，payload **只允许 graph**。拒绝 values、data_node_ids、validation_results、外部 snapshot 或轮次证据。复用原登录角色/PID/backend_start 校验和 graph 行锁，要求封存 G0、冻结 G1、已装 SVN plan（可空）、已构建且已提交 G2。

首版只接受显式 READ WRITE REPEATABLE READ 事务；RC、Serializable、READ ONLY、隐式事务或本事务内构建的 G2 均拒绝。用 `TransactionIdIsCurrentTransactionId(marker.xmin)` 检查，包括已经 RELEASE 的 SAVEPOINT 子事务，不能以子 xid 不等于顶层 xid 绕过提交前置条件。

调用方必须明确提交原始图/实际 G0 写入，另开无业务 DML 的新 RR 事务。服务端不声称能证明这是第一条语句；已固定快照也允许，但只能观察该旧帧。返回原 RR `pg_current_snapshot()`、服务端 UUID validation_id、`snapshot_scope=repeatable_read_transaction`、`input_source=current_database_snapshot`、`authoritative_for_commit=false`。snapshot 文本不是唯一轮次 ID，不缓存任何上一轮 TRUE。

按注册 OID 顺序锁所有相关源表 ACCESS SHARE，再读任何业务行，复用 G0 的普通表/立即 PK/schema signature/内建类型和 opclass/SELECT/RLS/规则/触发器/继承/FK 检查；原 G0 入口原行为保留。当前关系检查通过 explicit latest **catalog** snapshot 防止已固定 RR 隐藏后续 DDL；注册 OID 对照、PK 类型和 deterministic collation 也检查，锁保持到事务结束。所有业务行读取依然是 read-only SPI、同一原 RR transaction snapshot。

源扫描临时切换到 session_user，错误时在 PG_FINALLY 恢复上下文，不借 SECURITY DEFINER owner 权限读业务表。DROP、重建、schema/type 变更、撤权、未知支持范围等直接抛错，不能变成空结果。取消、OOM、真实 SPI 错误正常失败。单独实测了“固定 RR 后 ADD COLUMN”必须拒绝，以及新权限/取消后的权限上下文恢复。

## 当前帧、物理变化与边界

相关表由原 READ 根和保存的逻辑范围引用确定，每表一次批量全可见行扫描，构建 `(table_oid,full row_id) → 整行 JSONB/current_version_ref`；后续比较/求值/逻辑阶段只用这一个帧。不按列/绑定重读源表，不在 Python 构造生产集合。沿用 `pg_relation_filenode(t.tableoid):xmin:ctid` token，按完整 PK JSONB 结构匹配。

当前表≤10000 行、原始读 DataNode≤100000，帧/物理中间观察/最终报告各≤64 MiB 文本，超限拒绝，无截断。PK 支持 OID 21/23/20/1700/16/25/1043，即 smallint/int/bigint/numeric/bool/text/varchar；文本要求 deterministic collation。当前帧 NULL/非有限 numeric PK 或歧义拒绝；找不到历史键保留缺行义务。unsupported PK（例如 date/float）拒绝整轮。

可靠列比较同样只支持上述 OID，采用 JSONB 结构与精确 Numeric 语义，不转 double；SQL NULL 转 JSON null，两个 null 相等，null/非 null 不同。float、时间、其他特殊类型、非有限 numeric 或不可靠表示进入 U，即使 token 相同。NULL 本身是可比较的物理值；若是 SVN 输入，则由原 evaluator 返回 UNKNOWN。native evaluator 的 128 数字/scale≤32/整数范围/中间值上限不变，当前超界值保守 UNKNOWN。

G1 冻结时已校验 SQL read_dependencies 与原 READ 边一致；本轮以原 READ 的 distinct DataNode 作为根，不先剪到 ERS，WRITE-only 不是读根。保留每个历史 DataNode 的全部 SQL 引用和历史版本；同 PK 多历史版本分别比较，一张表当前只扫描一次。自产 producer 非空另列 own，不算外部无冲突。

- DeltaV/version_changes：按 table/完整 PK/历史 version_ref 分组，返回历史/当前 token、全部 DataNode/SQL 引用、token_changed 与诊断；缺行/不可验证也保留。版本相同但值不同或 token 格式异常进入 VERSION_IDENTITY_ANOMALY/U。
- DeltaC/changed_data_node_ids：所有可比较且当前列不同的外部历史读取，包括已剪列。版本变但值相同不传播，仍保留 DeltaV。恢复历史值也只保留版本证据。
- U/unverifiable_data_node_ids：缺行/不可可靠比较/版本异常；unverifiable_observations 带逐项原因，缺失不是无变化。
- effective_changed/effective_unverifiable 分别与 ERS_phys 相交；pruned_changed 为 DeltaC 减 ERS；trigger_ids 为两个有效集合的并集，C/SPI 内批量计算。
- 有效自产读作为 own_read_obligations，原 WRITE SQL/范围/约束作为 write_obligations；不拿实际 INSERT 视为私有写集或默认为验证通过。

token 不是永久全局或列版本，不证明跨长期、DDL 重写、xid wraparound 或同 PK 删除重插的身份历史。即使值相同，本报告也没有宣布传统版本 OCC 通过；DeltaV 保留给后续版本修复/提交验证。

## 增量 SVN、门控与逻辑依赖

trigger_ids 经 G2 反向索引得到 unique SVN union，常规路径不遍历所有 SVN 求值。每个命中规则一次 native evaluation，全部 binding 从本轮帧读取，含未变输入和跨 SQL/universe 输入；不历史回填。缺行或身份不可靠给 UNKNOWN，binding_observations 记录 name/data ID/table/full PK/column/历史和当前 token/status/reason/current value。未变且可靠的规则不求值，只返回 not_evaluated_svn_count，不伪装当前 TRUE。

本轮 TRUE/FALSE/UNKNOWN 交给原 G2 合取：FALSE > UNKNOWN > UNCHECKED > 全 TRUE；全部命中规则都有结果，不人为引入 PENDING。physical_routes 中为 `input_source=native_results_this_validation`，仍 authority=false；旧实验 API 的 supplied/historical/supplied_results 标签及语义保留。direct/open/PENDING/blocked 目标分类只描述本次物理首跳，不消除独立 U、自产、逻辑、写或 OUTPUT/CONTROL/READ_OWN_WRITE 义务，不做全图传播或节点 Valid/Invalid 判断。

Logical Validator 共享 G0 的安全 JSONB containment 和带 numeric type guard 的 eq/lt/le/gt/ge 表达式。历史匹配键从真实 result_ref 提取，当前匹配键来自同一帧；不执行保存的 statement，也不做 Python 近似。按 `(sql_id,logical_dependency_index)` 返回 added_keys/removed_keys、MEMBERSHIP_CHANGED/UNCHANGED；只有成员差异才产生范围变更。空结果插入匹配行可在 DeltaC 为空时单独检出。范围未变只说明当前匹配主键集合不变，不等于 predicate lock、事件历史或整个结果有效。

不支持的 filter/predicate 列类型或逻辑种类为 UNVERIFIABLE。G0 INSERT 的 visible_relation_range 和 insert_constraint_existence 两项都为 UNRESOLVED_WRITE_DEPENDENCY，保存原范围/写集，不能把插入 result_ref 当 pre-read 范围结果。变更或未解决 SQL 的原 get_logical_routes 首跳单独返回；execution_dependencies 保留 OUTPUT/CONTROL/READ_OWN_WRITE，逻辑/约束不由物理 BLOCKED 覆盖。

stats 分开历史行版本/DataNode/当前行、外部/自产、版本/值/U、ERS/effective/pruned、唯一 SVN/三态/未执行、direct/guarded/gate_state、逻辑与写义务。write_obligation_count 按 WS 数据项计数，write_obligations 数组按写 SQL。没有 commit_allowed、transaction_valid 或 repair_done。

## 真实验收

| ID | 证据 |
| --- | --- |
| V01 | 原 graph 会话、显式 RR、已提交 G2；无 G2、RC/Serializable/read-only/跨会话/外部证据拒绝，当前顶层及已 RELEASE SAVEPOINT 中的 G2 都拒绝 |
| V02 | 外部只读无更新时 DeltaC/U/DeltaV 为空、SVN 不执行、每轮 UUID 不同、历史目录完全不变 |
| V03 | 真实非核心/核心/多列/同值 UPDATE；版本变化与列变化分离，C1 排除 pruned 列 |
| V04 | 12 个独立订单、价格/内存边界和 TRUE/FALSE；跨表两输入 S3 只执行一次，未变输入仍从当前帧读取 |
| V05 | 同路径两规则 TRUE/FALSE 合取、未覆盖消费者 direct、无关 SVN 不执行 |
| V06 | DELETE/PK 修改/NULL、超过 2^53 的复合主键、exact decimal 的极小差异、bool/text、float U、numeric NaN/超界 UNKNOWN |
| V07 | 同一逻辑键两次真实历史读有不同版本，只观察一份当前行、分别比较全部历史 ID |
| V08 | filter containment/null 和全部 numeric operators；空范围插入、删除/进出范围、非匹配行更新及 unchanged membership；逻辑独立保留 |
| V09 | 实际 INSERT、READ_OWN_WRITE/有效自产/写义务保留，WS 与历史业务记录不额外改写 |
| V10 | RR 先固定 snapshot 后跨表一次真实提交，旧帧不变、新 RR 见新帧；另有真实 ACCESS EXCLUSIVE 屏障，在验证函数等待表锁期间提交两表修改，帧仍为旧轮而非混读 |
| V11 | DROP/重建/type/ADD COLUMN、固定 RR 后 DDL、独立 owner 源表撤权、行数上限、unsupported PK、同 token 值异常、statement_timeout QueryCanceled；失败后图及权限上下文保留 |
| V12 | 固定种子 20261210 的 6 个真实随机小图/外部事务，对比 DeltaC/DeltaV/SVN 与集合/Decimal 断言；1.4 新 binary 验证/升级无改写；全部旧 318 项和 grouped_cleaning |

所有正常验收使用普通角色和真实第二连接 commit，Python set/Decimal 只作测试参考。管理员只用于故障和元数据防护测试，不伪造生产图支持任意 SQL。

最终完整命令与输出（WSL）；随后给示例补上 idle 事务前置检查，防止显式事务中的 autocommit 连接被示例提交，并重跑全部任务 07 测试验证（42 项通过）：

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG"
make -C native PG_CONFIG="$PG_CONFIG" install
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_conflict_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_conflict_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q  # 360 passed in 41.06s; 0 failed, 0 skipped
python3 -m examples.conflict_validation > docs/BranchLab_07_Example.json
python3 -m examples.grouped_cleaning
python3 -m benchmarks.conflict_validation --repetitions 5 --output docs/BranchLab_07_Benchmark.json
```

grouped_cleaning 独立执行仍 published=true、reason=committed、winner=fill_20、ignored_events=1；它是旧协议回归，没有接入本轮真实验证作为提交判断。

## 订单示例实测

每个场景独立建真实 G0/C1/G1/SVN/G2、由另一连接提交修改、原后端新 RR 验证。原始读 14、ERS 7、SVN 3、WS 3、逻辑记录 4。每场景都保留 Q3 两个未解决逻辑记录和真实写义务，没有人为宣布订单可提交。版本变化按历史行版本数计，DeltaC 按 DataNode 计：

| 修改 | DeltaV | DeltaC | 有效 U | 本轮 SVN |
| --- | --- | --- | --- | --- |
| 仅 A.brand | 1 | 1（pruned） | 0 | 无 |
| price=9000 / 12000 / 10000 | 各 1 | 各 1 | 0 | S1 TRUE / FALSE / TRUE |
| memory=32 / 64 | 各 1 | 各 1 | 0 | S2 FALSE / TRUE |
| weight=20、X.capacity=25 | 2 | 2 | 0 | S3 一次 TRUE |
| weight=35、X.capacity=25 | 2 | 2 | 0 | S3 一次 FALSE |
| 仅 weight=20 | 1 | 1 | 0 | S3 TRUE，X 当前值 30 仍明确采集 |
| weight=20、Y.capacity=25 | 2 | 2 | 0 | S3 TRUE，但 L2 仍有 residual direct |
| A DELETE | 1 | 0（缺行不可比较） | 3 | S1/S2/S3 全 UNKNOWN，独立范围变化 |
| price=price | 1 | 0 | 0 | 无；版本证据仍在 |

price=12000、memory=32 与 A 删除各产生 Q1 membership 变化；其他场景 Q1/Q2 的当前匹配 PK 集合不变。写依赖始终未解决=2。所有历史图/ERS/mask/SVN/G2/业务行在验证前后相等（业务基准取外部更新已经提交之后），原始 token 不更新。

## 九组性能实验

`BranchLab_07_Benchmark.json` 保存环境、所有原始样本、median/p95、阶段计时、统计、setup/外部更新成本和空 failures 列表。N 为五列一行的 distinct 历史读数据项，K 为共享一个源 SQL 的消费者；SVN=0/8/32、每规则 1/2 输入。C1 删除 c3/c4 并按指定比例保留行，控制 ERS 与 changed 的交集。

每项一次 warm-up + 五个正式样本，每个样本均另开新 RR，不缓存 TRUE。外部修改每案例实际提交一次，之后各样本相对同一不可变历史观察该已提交状态；setup 与更新另记单次真实观测。客户端计时含 C 调用、图锁/校验、SPI、报告装配/序列化、Unix socket 与 JSON 解码，排除 BEGIN/ROLLBACK。

下表单位 ms，为 median / nearest-rank p95；小样本 p95 不是稳定尾延迟估计。V/C/eC/pC 分别为版本变化/列变化/有效变化/剪掉变化数量，不能混用分母：

| N/K/SVN/输入 | 修改 / 保留行比例 | validation median / p95 | V/C/eC/pC | 实际 SVN |
| --- | --- | --- | --- | --- |
| 100/2/0/1 | 无 / 1.0 | 14.367 / 16.113 | 0/0/0/0 | 0 |
| 100/2/8/1 | pruned c3 / .75 | 15.051 / 16.758 | 2/2/0/2 | 0 |
| 100/2/8/1 | 一个核心值 / .75 | 14.440 / 16.642 | 1/1/1/0 | 2 |
| 100/2/8/2 | 同行两个输入 / .75 | 14.356 / 14.617 | 1/2/2/0 | 2 |
| 1000/10/32/2 | 无 / .25 | 75.843 / 76.801 | 0/0/0/0 | 0 |
| 1000/10/32/2 | 一个核心值 / .75 | 82.005 / 83.451 | 1/1/1/0 | 10 |
| 1000/10/32/2 | 更新一半行 / .25 | 95.349 / 96.033 | 100/100/50/50 | 32 |
| 1000/30/32/2 | 插入范围成员 / .75 | 105.174 / 108.011 | 0/0/0/0 | 0；逻辑变化 1 |
| 1000/10/32/2 | 核心值 NULL / .75 | 78.954 / 81.904 | 1/1/1/0 | 10 UNKNOWN；逻辑变化 1 |

原生阶段按实现区域计时，不是纯算法指令：frame 包含身份/权限/模式/表锁与帧采集，physical_compare 包含批量历史 JSONB 比较及构造观察，ERS 阶段包含版本证据分组，reverse 返回完整绑定，evaluator 包含 typed AST 重建/输入和输出序列化，gating 包含 G1 权威路由/G2 索引查询/合并及门控，logical 包含同帧 membership 差集和逻辑首跳。native_stages_ms 在最终报告装配之前结束，因此低于客户端总体，不能当作完整服务端总耗时。

例如 N=1000 的一个核心值案例：帧约 4.211 ms、物理比较 38.180、ERS+版本证据 14.201、反向定位 .836、十个 SVN 求值 .897、路由/门控 13.229、逻辑 7.852，各值是独立样本的中位数，不要求其和精确等于总中位数。高变更案例 32 个 SVN 原生求值中位数 3.078 ms；无更新和 pruned 更新为零次求值。空 trigger 的门控阶段仍有 SQL 计划/校验/空路由成本，不能误读为求值了所有规则。

现阶段每轮仍全表观察、比较全部原始读根，物理/JSONB/SPI 成本明显；“增量”特指按变化 union 定位和执行 SVN，尚未使整条 pipeline 增量。N 限于 100/1000，未重跑十万节点或增加 N=10000 的高成本 G0。没有实现全量 SVN 同快照对照、传统 OCC 公平对照、吞吐、冲突恢复或提交率实验，不从这些组件计时推断研究收益或 LLM 准确性。

## 保留限制与后续任务

- RR 观察帧不是最终提交快照。调用前可能已经固定快照，验证结束后仍可并发变化；本任务不锁定业务值、不提供最终串行化/OCC 保证。ACCESS SHARE 用于 DDL 防护，不是业务冲突互斥。
- 只支持受控 read/insert 图和明确列/PK类型。当前行全扫描重用 G0 的实际读取范围；logical membership 仅为保存查询结果的匹配 PK，不是通用 executor predicate lock，也不能恢复同 PK 删除重插的事件序列。unsupported 类型/来源/写约束保守保留或拒绝。
- 没有持久验证状态、历史 token 修复、跨轮 TRUE、动态重绑或图外用途识别。旧 A/X 绑定不会随 L1 重选 B 改变；OUTPUT/CONTROL 等依赖留给任务 08。
- 当前真实 INSERT 已按原协议执行/提交，write/own/logical 义务不默认消失；本报告不把它包装成私有写集。C1 旧低层可累积不同剪枝候选的限制维持原待办，一轮受控计划及冻结语义没有扩大。
- 管理员故障注入只验证拒绝和原子性；普通角色不能直接编辑图目录。输出/帧超限会失败，不静默丢弃必要证据。OOM 没有人工注入，正常数据库错误路径保持传播；实际测试了 statement_timeout 取消。

完成的报告可供任务 08 读取物理首跳、独立逻辑与未解决义务；没有提前实现全图失效传播、修复调度、重执行、私有写集、版本修复或提交授权。
