# 任务 06：G2 语义覆盖层与多规则合取门控

日期：2026-12-10。完成冻结 G1 与不可变 SVN 上的 G2 构建、精确路径分区、稀疏数据→SVN 反向索引及纯 supplied-results 门控。原 G0/G1/ERS/WS/mask/SVN/业务数据保持不变。没有实现当前版本读取、真实并发验证、调度、修复或提交协议。

## 基线与环境

- 开工分支 `semantic-cc`，HEAD `713b098f1320eefea172763af5bdf4c5308e31c7`，与指定基线一致，包含任务 05 实现 `2af6b61881c1d85275556c1555698722d8a35d3c`；祖先检查通过。唯一未跟踪文件为用户任务规范 `BranchLab_06_Semantic_Dependency_Graph_Rewriting.md`，原文保留并纳入交付。
- 实现/验收结束提交：`5593baba5d0e321659200ae9795ea7ff169d12ac`。该提交包含实现、测试、示例、接口文档和原始测量；本报告随后独立提交记录实际 SHA，不改变验收代码。
- 本机 WSL Ubuntu 24.04，内核 6.6.87.2-microsoft-standard-WSL2，Python 3.12.3，PostgreSQL 16.6、GCC/PGXS/SPI。没有使用 node1，没有修改 PostgreSQL 内核或旧原型发布协议。
- 专用运行时 `/home/dayday/.local/branchlab-pg16`；Unix socket `/home/dayday/.local/branchlab-g0-run`，55432 端口，TCP 关闭。新建独立 UTF8 库 `branchlab_semantic_graph_test`，默认扩展 **1.4**。正常测试、示例和 benchmark 使用普通角色 `branchlab_g0_runner`；管理员 dayday 仅安装、故障注入、升级隔离实验和空间读取。
- 修改前完整基线 **262 passed，0 failed，0 skipped，23.70 s**。最终完整回归 **318 passed，0 failed，0 skipped，32.88 s**；任务 06 新增 **56** 项。旧 grouped_cleaning 独立执行成功。
- 实验完成后正常停止专用 PostgreSQL 服务，保留运行时和全部新旧实验库。后续可按任务 01 的 pg_ctl 启动方式恢复，不需要远端节点。

1.3→1.4 只创建空 G2 目录和索引，不自动生成 G2，不改变旧历史、计划或掩码。保留全部旧升级路径；PGXS 串联生成 1.1/1.2/1.3/1.4 完整安装脚本。升级测试使用新二进制运行 1.3 catalog、安装 SVN 后执行 DDL 升级，验证原会话图完整保留；这不是旧 backend 二进制热迁移或跨会话接管。

## 实现与存储

| 文件 | 改动 |
| --- | --- |
| `native/semantic_graph.c/.h` | 原生批量校验/构建、稀疏覆盖合并、反向索引、压缩导出和纯合取门控 |
| `native/branchlab_g0--1.3--1.4.sql` | semantic_graphs、semantic_route_coverage、主键/外键/反向索引和 ACL |
| `native/core_graph.c/.h` | 只抽出可复用的历史 Data ID 校验 helper，G1 原查询实现与语义不变 |
| `native/branchlab_g0.c`、Makefile、control、`.gitignore` | 新 dispatcher、默认 1.4 和完整安装脚本生成 |
| `branchlab/physical_graph.py` | 五个薄客户端方法，无 Python 图重构/去重或门控逻辑 |
| `examples/semantic_nodes.py` | 增加可选 on_installed 回调，默认任务 05 示例行为保留 |
| `examples/semantic_graph.py` | 真实订单 G2、完整输入实验求值与 supplied-results 门控，前后业务行/图不变断言 |
| `tests/test_semantic_graph.py` | 56 项真实 PostgreSQL 验收；Python reference 仅作断言 |
| `benchmarks/semantic_graph.py` | 七组真实服务端首次构建/同图查询/反向索引/门控及空间采样 |
| `BranchLab_06_Example.json`、`BranchLab_06_Benchmark.json` | 真实输出及所有性能原始样本 |
| README、`native/README.md` | 版本、接口、路径语义和后续 C3 使用边界 |

`semantic_graphs(graph PK,stats)` 通过外键依赖不可变 semantic_plans。`semantic_route_coverage` 保存 graph/data_node_id/via_sql_id/edge_id/target_id/svn_id，主键 `(graph,data_node_id,edge_id,svn_id)`；其数据前缀同时提供 data→SVN 反向索引，另建 `(graph,svn_id)` 索引。不另建重复反向表，不持久物化全量 N×K 路径。

映射到 SVN 和三个历史端点的外键均为图内引用，级联删除；端点使用 ON DELETE CASCADE，使 release 的多层级联不受节点/覆盖删除先后顺序影响。原 edges 没有 `(graph,id)` 唯一约束，因此没有为本任务修改旧表；edge 的 graph/source/target/type 和有效成员关系由服务端对照权威 G1 严格校验。内部表对 PUBLIC 无权限，普通角色只能通过持有图行锁、验证登录角色/PID/backend_start 的既有入口访问。

每个 SVN 仍只有一个逻辑本体和一个到 protected result 的条件输出。多个输入和多个原路径对应多条 memberships，不复制 SVN；重复规则覆盖同一路径时保留所有 SVN ID，但 distinct covered route 只计一次。

## 构建和路由契约

新入口沿用 `branchlab_g0.call(op,payload::jsonb)`，所有输入包含由运行时传入的 graph。要求封存 G0、冻结 G1、已安装语义计划；空计划是已安装，不等于未安装。构建后所有查询才能使用。

| operation | graph 以外的输入 | 返回 |
| --- | --- | --- |
| build_semantic_graph | 无 | graph/built/frozen/stats，同图重复 build 幂等 |
| get_semantic_graph | 无 | G2 压缩覆盖层、SVN 引用、继承依赖、来源及统计 |
| get_semantic_affected_routes | data_node_ids | direct_routes、guarded_routes、affected_svn_ids |
| get_affected_semantic_nodes | data_node_ids | SVN ID 去重数组及完整历史输入 bindings |
| resolve_semantic_gates | data_node_ids、validation_results | 路由分区、逐规则/路径门控、互斥目标分类和实验来源标志 |

首次构建按 svn_id 顺序读取一次 semantic_nodes。先做集合式 plan/definition/图内 LLM 对照及全体历史 DataNode/版本/值/表/完整主键/列/注册类型校验，再在 C 检查非空、完整、去重的 bindings/covered_routes 与 TRUE 历史标记，且每条 route_ref 与 covered entry、绑定来源和保护目标完全一致。不调用模型，不重新分析规则语义或求值历史谓词。

将所有绑定历史 ID 一次交给 G1 权威物理路由 API；256×32 最多 8192 个绑定输入，低于保留不变的 100000 限额，无须改变用户限制或拆分原子构建。按 edge/data 排序合并，核验每条覆盖都确为有效 MASKED_DATA_FLOW，包括原 via_sql 和目标；已剪、错目标、跨图或不一致定义全部拒绝。全体验证结束后，同一事务写 marker 与批量 memberships。失败/物理或子事务回滚均不留下部分构建。

原 G1 物理路径主键为 `(data,via_sql,edge,target,type)`。对本次输入的 G1 权威路径 P，覆盖索引命中的 MASKED_DATA_FLOW 进入 guarded_routes，其他路径原样进入 direct_routes；每条原路径恰好出现一次，无 covered 直接旁路。guarded 形状为 `{"route":原完整G1路由,"required_svn_ids":[升序ID]}`。原 producer_sql_id 透传但不参与路径身份。统计中 `P1=covered distinct + residual`，membership 数可以大于 covered 数。

G2 路由一次 G1 批量查询、一次覆盖索引查询，在 C 合并；没有每路径或每 SVN 的 SPI 查询。反向入口复用 G1 的 bounded 历史 ID 校验，然后直接查询稀疏索引，不先物化 G1 路由；返回所有绑定，提示未来验证器获取完整输入。路径按 edge_id/data_node_id，SVN 按 svn_id 确定性排序。输入与 G1 一致：≤100000 正整数历史 Data ID，重复去重，空输入合法，未知/非 Data/跨图拒绝，合法但已剪且无其他读取义务可返回空路由。

`get_semantic_graph.g1_provenance_only` 是冻结 G1 来源描述，不是 G2 的 direct routes；residual_representation 明示需从权威 G1 路由减去稀疏覆盖。`inherited_dependencies` 原样引用/导出 logical_reads、writes、execution_edges、required_read，ERS 查询继续使用不变的 get_effective_read_set。旧 G1 三类查询保持原语义；**未来 C3 必须以 G2 物理入口传播失效，不能再将旧 G1 直接路由混入覆盖路径**，并须独立合并逻辑/执行依赖。via_sql 只是上下文，不自动使 SQL 失效，不恢复原 READ 广播。

## 合取门控

validation_results 是≤256 个 `{svn_id,result}` 的数组，仅接受本次受影响且图内的 SVN 与 TRUE/FALSE/UNKNOWN；重复、无关、未知/非整数 ID、额外字段和其他状态拒绝。缺失为 UNCHECKED，不用历史 TRUE 补齐。

| 路径情况 | 门控 |
| --- | --- |
| Residual | direct_routes 原样保留 |
| 任一必要 SVN FALSE | OPEN_FALSE |
| 否则任一 UNKNOWN | OPEN_UNKNOWN |
| 否则有未提供结果 | PENDING |
| 所有必要结果 TRUE | BLOCKED |

每个 guarded 输出 gate_state 及 rule_results（缺失明确为 UNCHECKED）。一个目标有 direct/open 路径时归 unblocked_target_ids；否则有 PENDING 则归 pending_target_ids；仅该目标本次相关物理路径全 BLOCKED 才归 blocked_physical_target_ids。三类互斥且升序，不输出 valid/invalid/commit_allowed。

所有门控响应标记 `input_source: supplied_results`、`authoritative_for_commit: false`。纯函数不调用 evaluator、不读取当前业务值、不保存状态或更新图；它不保证结果来自同一轮/快照。OPEN 只表示该路径未受保护，PENDING 也不等于业务失败。未来 C3 必须先聚合受影响 SVN、为每个 SVN 获取同一快照的全部输入，并定义真实 epoch/snapshot 及调度；不得跨轮缓存实验结果。

## 验收与真实示例

| 项目 | 真实覆盖 |
| --- | --- |
| R01 | 未封存/无 G1/未装 plan 拒绝；空 plan 成功且全路径 residual；所有查询要求 build |
| R02 | 订单 7/4/3/3、精确覆盖身份；G0/G1/ERS/masks/SVN/业务行前后相等 |
| R03 | 同一数据跨 SQL/消费者只覆盖指定路径；同键两真实历史版本不合并，无 covered 直接旁路 |
| R04 | S3 两个输入和两个 universe 均命中同一 SVN；批量/重复输入去重，返回完整绑定 |
| R05 | 同路径两规则的 4×4 全组合，FALSE > UNKNOWN > UNCHECKED > all TRUE；distinct/membership 区分 |
| R06 | 同一目标 direct/guarded 混合保守聚合，多 guarded 的 PENDING/全 TRUE，无关规则拒绝，不补历史 TRUE |
| R07 | REQUIRED_READ、LOGICAL_READ、OUTPUT、CONTROL、READ_OWN_WRITE、WRITE 和自产 producer 透传保留；旧物理/逻辑 API 不变 |
| R08 | 空/重复/已剪/未知/非 Data/跨图 ID、100000 限额、错误状态/字段/重复/无关 SVN，失败后图不变 |
| R09 | 幂等、事务/SAVEPOINT 回滚、第二个 membership 的 AFTER INSERT 故障零部分目录/映射；11 类版本/节点/路由/覆盖/类型/历史标记/已剪损坏拒绝 |
| R10 | COMMIT 后同会话保留，跨会话拒绝，普通角色读写 ACL、release 级联 |
| R11 | 种子 20261210 的 8 个随机真实图、每图 8 条有效多输入规则及独立剪枝，Python reference 对比分区/反向索引/纯门控；每条原路径恰好 direct 或 guarded |
| R12 | 新建 1.4、保留 SVN 的 1.3→1.4 升级且不自动 build；全部原 262 项和旧 grouped_cleaning 回归 |

订单示例实测 P1=7，covered distinct=4、memberships=4、residual=3、SVN=3、输入=4、逻辑条件输出=3。ERS_phys=7、WS=3、逻辑依赖=4 均不变。A.price→L1 被 S1、A.memory→L1 被 S2；A.weight→L2 和 X.max_weight→L2 共用 S3；X.id/Y.id/Y.max_weight 三条原路径直接保留。

price=9000 时 S1 TRUE→BLOCKED；12000 FALSE→OPEN_FALSE；缺失结果→PENDING。A.weight 与 X.max_weight 同时变化时只返回一个 affected SVN=3、两条 guarded，20/30→两条 BLOCKED，35/30→两条 OPEN_FALSE，缺 capacity 的 evaluator UNKNOWN→两条 OPEN_UNKNOWN。A.brand/B.price 无物理路由；A.weight 与 Y.max_weight 同时变化、S3 TRUE 时，L2 仍归 unblocked，不能因一条受保护路径推断目标全局有效。完整输出保存在 `BranchLab_06_Example.json`。

WSL 实际验证命令：

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG"
make -C native PG_CONFIG="$PG_CONFIG" install
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_semantic_graph_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_semantic_graph_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest tests/test_semantic_graph.py -q
python3 -m pytest -q
python3 -m examples.semantic_graph > docs/BranchLab_06_Example.json
python3 -m examples.grouped_cleaning
python3 -m benchmarks.semantic_graph --repetitions 5 --output docs/BranchLab_06_Benchmark.json
```

原生新增测试 `56 passed in 9.49s`；完整输出 `318 passed in 32.88s`。旧 grouped_cleaning 仍 published=true、reason=committed、winner=fill_20、ignored_events=1，保留独立 note 变更；没有将 G2 接入旧原型发布协议。

## 性能及空间

七组实验均真实执行，failures=[]。N 是含主键的 distinct 历史数据项数，每行五列；K 个 LLM 消费者共享一个 universe，所有 N×K MASKED_DATA_FLOW 均保留，SQL 由受控 benchmark 明确声明 internal。固定测试计划不代表 LLM 质量。G0/G1/SVN compile/install 为独立单次 setup observation（建表/装载除外），不计入首次 G2 构建。

每项 1 warm-up+5 正式样本；首次 build 每次事务回滚，结束确认 marker 不存在后再正式 build，未用幂等快路径。正式构建后在同图同输入比较 G1/G2 单个、多个绑定、32 个批量及未覆盖 ID 的查询，另测反向索引和纯 TRUE-results 门控；求值不计入这些阶段。时间包含会话/锁、SPI、JSON 序列化、Unix socket 往返和 Python 解码，不是纯算法指令成本。

以下每格为 median / nearest-rank p95，单位 ms；查询列取 batch（32 个历史 ID），其余输入的全部原始样本也在 JSON 中：

| N/K/SVN/每规则绑定 | 首次 G2 build | G1 路由 | G2 路由 | 反向索引/全绑定返回 | 纯门控 |
| --- | --- | --- | --- | --- | --- |
| 100/2/0/1 | 2.713 / 2.745 | 4.195 / 5.152 | 4.416 / 4.569 | 2.396 / 2.759 | 4.576 / 4.614 |
| 100/2/1/1 | 3.077 / 3.600 | 4.579 / 7.633 | 4.338 / 4.474 | 2.975 / 3.810 | 5.220 / 6.205 |
| 100/2/8/2 | 4.296 / 4.457 | 4.298 / 4.394 | 4.737 / 4.901 | 2.827 / 2.859 | 4.574 / 5.581 |
| 100/10/32/4 | 13.144 / 13.223 | 7.482 / 7.748 | 7.978 / 8.052 | 5.247 / 5.340 | 7.748 / 7.984 |
| 1000/10/8/4 | 20.619 / 24.383 | 21.692 / 24.163 | 21.761 / 22.547 | 3.576 / 3.899 | 22.575 / 23.608 |
| 1000/30/32/4 | 49.141 / 49.953 | 47.746 / 48.790 | 49.862 / 51.491 | 7.216 / 7.513 | 51.041 / 53.871 |
| 1000/30/256/1 | 35.318 / 38.953 | 107.056 / 112.654 | 109.112 / 115.534 | 100.591 / 102.112 | 109.843 / 111.112 |

| N/K/SVN | distinct covered | memberships | 图内覆盖 live tuple 字节和 |
| --- | --- | --- | --- |
| 100/2/0 | 0 | 0 | 0 |
| 100/2/1 | 1 | 1 | 97 |
| 100/2/8 | 16 | 16 | 1597 |
| 100/10/32（全规则重叠四路径） | 4 | 128 | 12797 |
| 1000/10/8 | 32 | 32 | 3197 |
| 1000/30/32 | 128 | 128 | 12797 |
| 1000/30/256（全规则重叠一路径） | 1 | 256 | 25597 |

关系级 heap/index/total 的测量前后值、marker live tuple 字节、G1/P1/residual 计数均保存在原始 JSON。关系分配包含回滚死元组、先前测试/案例空页、索引与 TOAST；不能作为当前图独占空间，也不能拿 live tuple 和 allocated total 直接比较。持久覆盖行数始终等于 memberships，没有持久 N×K residual 行。

观察到首次 build 随相关绑定/路由规模变化，单纯规则数不能解释全部成本；同一个历史数据项覆盖多条规则时，G1 数据 ID 校验去重，但 memberships/输出仍增加。256 重叠规则案例反向入口需返回大量完整绑定，端到端成本明显增加。G1/G2 的输出语义、负载和序列化量不同，缓存/元组统计/旧案例页与系统噪声也影响计时；不假定 G2 一定更快，不从小样本推断稳定尾延迟、吞吐、冲突率或事务提交率。未运行十万节点实验、真实模型、当前版本读取或失效修复实验。

## 保留的限制与后续

- 本次是静态 G2 与纯门控，不包括真实版本检测、当前快照采集、epoch 状态缓存、反向失效调度、局部执行、动态重绑、版本修复、私有写集、OCC 或提交协议。 supplied_results 不保证来自同一轮/快照，不能跨轮缓存为真实验证证据。
- ERS_phys/ERS_logical/WS 不缩小，所有逻辑范围/存在性/插入约束和 OUTPUT/CONTROL/READ_OWN_WRITE/WRITE 保留。现有受控 read 入口按原协议记录实际读取范围，不宣称支持任意 SQL；同一 SQL 内多版本等不可自然构造的场景仍维持任务 05 记录的边界。
- 固定 A/X 的 S3 不随 L1 重选 B 自动重绑；保留的输出/控制依赖必须交给后续 C3。规则语义正确、充分仍为研究假设，历史 TRUE、结构校验和所有物理路径 BLOCKED 都不等于结果或事务全局有效。
- 仅 build 发布一次覆盖目录，后续幂等读取已发布摘要。不存在编辑计划或原地改 G2 的普通 API；后续修复应创建新派生版本/图。管理员直接改内部表仅用于隔离故障测试，普通角色无此权限。
- C1 旧低层入口允许累计提交不同剪枝候选的限制未在本任务修复；继续使用一轮受控计划，冻结后不能恢复已剪位。没有扩大 C1 的语义能力。

交付经研究方审查后可进入任务 07：一致快照下的真实冲突检测、完整输入增量语义验证及独立逻辑依赖处理。
