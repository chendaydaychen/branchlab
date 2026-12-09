# 任务 04：有效读集 ERS 与冻结核心依赖投影 G1

日期：2026-12-09。完成从真实封存 G0/C1 掩码构建 G1/ERS，并按历史 DataNode ID 查询有效物理首跳与独立逻辑路由。不实现 C2/C3、真实版本冲突检测、失效调度、局部重执行或新提交协议。

## 基线、环境与版本

- 开工分支 `semantic-cc`，HEAD `3b7d326556e50e8cb37eab753b22887ab3808be1`，与任务指定基线一致。唯一新增未跟踪文件是用户的 `docs/BranchLab_04_Effective_Read_Set_and_Core_Graph.md`；原文保留，未回退用户改动。
- 实现/验收结束提交：`7a091b9c790921bb65b1c63db9a8177fc53541dd`（代码、升级脚本、测试、真实示例及原始测量）。本报告随后独立提交记录实际提交号，不改变验收代码；完整交付 HEAD 可通过 `git log -1` 查询。
- 本机 WSL Ubuntu 24.04、Python 3.12.3、PostgreSQL 16.6、C/PGXS/SPI。运行时 `/home/dayday/.local/branchlab-pg16`，专用 Unix socket `/home/dayday/.local/branchlab-g0-run`、端口 55432，无 TCP；不使用 node1。
- 在独立 UTF8 库 `branchlab_core_test` 新安装 **1.2**。普通登录角色 `branchlab_g0_runner` 执行正常测试/benchmark；管理员 dayday 仅安装、隔离升级实验、空间读取和故障注入。旧实验库均保留，没有对其自动升级、剪枝或冻结。
- 修改前完整基线 **154 passed，0 failed，0 skipped**。最终完整回归 **185 passed，0 failed，0 skipped**，新增任务 04 **31** 项原生测试。
- 实验完成后已正常停止专用 PostgreSQL 服务；新旧实验库与用户目录运行时保留。下一轮使用任务 01 报告的 pg_ctl 命令启动后，再按本报告的新库 DSN 运行；不需要 node1。

新增 `branchlab_g0--1.1--1.2.sql`，保留 1.0→1.1 脚本。PGXS 从原脚本生成完整 1.1/1.2 安装文件。升级只创建空的 core_graphs，不改 G0 或已有掩码。实际测试从 1.1 的部分剪枝图升级至 1.2，历史/掩码完全不变，升级后仍可修改掩码，只有显式 build 才冻结。旧 1.0→1.1 回归继续通过。

二进制需新连接加载；同一 backend 已加载的旧库没有热更新/跨会话接管能力。升级测试使用新二进制运行旧 catalog，再原地升级 SQL schema，证明 DDL 兼容性；没有把这个过程宣称为旧 backend 的热迁移。

## 文件与数据表示

| 文件 | 作用 |
| --- | --- |
| `native/core_graph.c`、`.h` | 历史一致性/声明校验、原子 G1/ERS 发布、冻结检查、物理/逻辑路由与投影导出 |
| `native/branchlab_g0--1.1--1.2.sql` | 每图一行的 core_graphs，级联与 ACL |
| `native/effective_sets.c`、`.h` | 抽取内部 bitmap decode/contains、同 universe 并集后一次物化；持久 setter 接入冻结检查 |
| `native/pruning_rules.c` | apply 在任何规则处理之前检查冻结，包括空计划 |
| `native/branchlab_g0.c`、Makefile、control | 新 dispatcher、构建及 1.2 默认版本 |
| `branchlab/physical_graph.py` | 薄 API 包装和运行时声明说明，无 Python 核心 ERS 并集 |
| `tests/test_core_graph.py` | 31 项真实 PostgreSQL 验收；仅断言使用 Python set |
| `tests/test_effective_data_sets.py` | 仅将 fixture 可接受 SQL catalog 版本扩展为 1.1/1.2，其余旧断言保留 |
| `examples/core_graph.py` | 真实订单流程、明确 Q1/Q2 内部用途、G1/ERS 与首跳演示 |
| `benchmarks/core_graph.py` | 分阶段首次构建/冻结后路由/覆盖率/空间测量 |
| `docs/BranchLab_04_Example.json`、`BranchLab_04_Benchmark.json` | 实际示例结果与 12 组全部原始样本 |
| README 与 `native/README.md` | 精确接口、传播语义、版本、部署与限制 |

core_graphs 按 graph 主键保存 canonical internal_sql_ids、排序去重的 physical_data_nodes、完整按 SQL 分组的 logical_reads、独立 write_set 和统计；行存在即 finalization。物理 ERS 只持久保存一次，不为每个 d→L 存一行。G1 描述引用原 G0 节点/边及已冻结的 universe/mask，依靠原 ACL、封存、构建校验保持引用一致，不在数组中逐项增加外键。

## 构建算法与声明边界

默认 internal_sql_ids=[]，所有 SQL 的原 READ 保留。显式声明只接受当前图、无写集/WRITE、至少一个已初始化 DATA_FLOW、无任何非 DATA_FLOW 出边的只读 SQL。写 SQL、无消费者、其他出边、未知或跨图 ID 均拒绝。该声明是**受控运行时约定，不从模型输出提取**；结构检查不证明图外没有用途，未知结果可见性必须保留直接读取。

构建前校验：

1. G0 封存，所有 DATA_FLOW 有有效集合，源为 SQL、目标为 LLM，edge/universe/source 归属一致。
2. SQL read_dependencies/write_set_ref 与实际 READ/WRITE 边按集合一致，逻辑依赖数组/引用有效，边端点类型正确。
3. 生产 SQL、WRITE DataNode 的 producer 以及读取自产数据的 READ_OWN_WRITE 来源一致。
4. 每个源/边原始集合与共享映射一致；映射按 DataNode 数值 ID 连续排序，size、表/完整行键/列元数据吻合。

每个 universe 内先在 C 合并全部有效掩码，统计逐边有效引用数，仅物化一次；不同 universe 的结果按 DataNode ID 通过批量 SPI 去重，再并入全部未声明 SQL 的原 READ。不同版本有不同 ID，不按逻辑键合并；没有跨 universe 直接 OR。完整逻辑依赖按 `(SQL ID,数组位置)` 保留，范围/存在性/插入约束不按表合并；DATA_FLOW 的 logical_reads 引用保留。WS 取原 WRITE 关系独立保存，不无条件加入 ERS。

G1 与 ERS 在同一个物理 SQL 调用最后原子 INSERT 发布，复用原 owner/PID/backend_start 与图行锁。相同 canonical 声明重复 build 返回相同结果；不同声明拒绝。build 后所有 init/remove/apply 持久入口和内部 C dispatcher 拒绝，包括空计划/no-op；只读 compile、旧查询和纯集合运算仍可用。事务/子事务中止同时回滚 marker、ERS 和冻结效果；release 级联。没有隐式覆盖、恢复或新计划版本管理。

## 投影与权威路由接口

仍为 `SELECT branchlab_g0.call(operation,payload::jsonb)`，graph 必填，额外未知字段拒绝：

| API | 输入 | 结果/语义 |
| --- | --- | --- |
| `build_core_graph` | internal_sql_ids 可省略 | built/frozen、canonical 声明、统计；无 DATA_FLOW 可直接构建 |
| `get_core_graph` | 无 | SQL/LLM/有效读写 Data 引用、按边 MASKED_DATA_FLOW、按 SQL REQUIRED_READ 引用、LOGICAL_READ 分组、WRITE 与执行边 |
| `get_effective_read_set` | 无 | physical_data_nodes、完整 logical_reads、write_nodes/writes、self_produced_reads、stats |
| `get_affected_routes` | data_node_ids | 历史 DataNode 的物理首跳列表，按 edge_id/data_node_id 排序 |
| `get_logical_routes` | sql_node_ids | 完整逻辑依赖及保守 SQL/消费者路由，按 SQL/edge 排序 |

查询要求 G1 已构建。输入最多 100000 个正整数 JSON ID，重复去重、空数组合法，未知/错误类型/跨图节点拒绝。值/主键/版本/生产者通过原 get_node/get_execution_record 解析，剪除节点仍保留在 G0 历史中。

**get_affected_routes 是权威物理传播入口，不得由调用方从 G0 原 READ 推导广播。** MASKED_DATA_FLOW 返回 `(d,via_sql=Q,target=L,原DF边ID)`，仅有效位为 1 才有首跳；via_sql 是历史/重执行上下文，不表示 Q 已失效。REQUIRED_READ 返回 `(d,via_sql=Q,target=Q,原READ边ID)`，只用于未声明 SQL。实现使用批量位置/掩码/原边查询，每个命中边解码一次，不全图逐数据节点查询。未声明 SQL 同时可能有必要直达读和 masked 消费者路由。

get_core_graph 的 required_read 用 SQL 记录引用及 read_edge_count 压缩表达，masked_data_flow 用原边/universe/size/hex/logical_reads 表达；logical_reads 就是 LOGICAL_READ 分组，writes 是 WRITE 关系。OUTPUT/CONTROL/READ_OWN_WRITE 保留原端点/边 ID，为执行依赖，不是外部数据版本根。

逻辑查询独立于物理位图，保守路由到该 SQL 及直接/引用其 logical_reads 的 DATA_FLOW 消费者；空物理集合仍可有这些逻辑首跳。读取自身写入时保留 producer_sql_id 与原 READ_OWN_WRITE，不解释为可立即外部版本验证的依赖。没有接收新值/新版本、比较数据库版本、计算传递闭包或设置失效状态。

## 真实服务器示例

沿用实际服务器/物流/订单 G0 和任务 03 两条规则，运行时明确声明 Q1/Q2，不声明 Q3。完整结果在 `docs/BranchLab_04_Example.json`：

- 原始 READ 边引用 14、不同读 DataNode 14；有效 DATA_FLOW 数据引用 7、DATA_FLOW 边 3。
- ERS_phys 为 `{A.price,A.memory,A.weight,X.id,X.max_weight,Y.id,Y.max_weight}`，**7 项而非 3 项**。
- Q3 的独立 WRITE 为 3 项；未读的写节点不进入 ERS。逻辑依赖 4 条，按 Q1/Q2/Q3 分别保留 1/1/2（最后两条为预读范围与插入约束）。
- A.price/A.memory 首跳仅 L1，A.weight 仅 L2，A.brand/B.price 没有物理首跳；Q2 的四项未剪，仍到 L2。
- L1→L2 OUTPUT、L1→Q2 CONTROL、L1/L2→Q3 OUTPUT/CONTROL、Q3 WRITE 全部保留。首跳只到 L1 不代表将来 L1 输出变化不会影响 L2。
- G0 和 C1 掩码在 build 前后完全一致。G1 的数据节点引用为 7 个有效读 +3 个写，共 10 项。

同例不声明内部用途时，ERS 保守为 14 项，A.brand 仍通过 REQUIRED_READ 到 Q1。新增非空写 SQL 预读测试也证明：即使全部 DATA_FLOW 位已清空，原预读十项仍保留。订单 INSERT 是原任务 01 的真实物理事务示例，未将其称为私有写集或新语义提交。

## 验收与复现

```bash
# WSL 项目根目录。保留旧库，在新 UTF8 数据库 branchlab_core_test 安装。
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install
# 管理员：CREATE EXTENSION branchlab_g0;  默认 1.2
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_core_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_core_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q -p no:cacheprovider
python3 -m examples.core_graph > docs/BranchLab_04_Example.json
python3 -m examples.grouped_cleaning
```

编译无警告，1.2 新安装及 1.1→1.2 升级成功。最终实际 **185 passed，0 failed，0 skipped**（原 154 项 +31 项）。旧 grouped_cleaning 继续成功发布 fill_20 并保留外部备注更新（version_changed=true、ignored_events=1）。

| 组 | 覆盖 |
| --- | --- |
| G01 | 未封存/未初始化/未 build 查询拒绝；无消费者与全空图可构建且保留必要读/空逻辑集合 |
| G02/G03 | 真实 14→7/WS=3 与按实际数据标签验证；不同首跳、Q2 保留、无 READ 绕过；G0/规则掩码不变 |
| G04 | 同节点多边、多 universe 去重；真实更新产生的同逻辑键不同版本分离，首跳各自保留 |
| G05 | 默认/未知用途/无消费者/非空写预读保留；六类非法声明整次失败，非 DATA_FLOW 出边用受控故障注入测试 |
| G06 | 空查询/空位图/空 ERS 保留逻辑依赖；同表不同 SQL 的范围不合并；逻辑首跳不看物理掩码 |
| G07 | 写节点不自动变外部读根；自产版本 producer 与 READ_OWN_WRITE/独立 WS 保留 |
| G08 | 同声明幂等、不同声明拒绝；直接原生 init/remove/apply 的空/no-op 均拒绝，pure/compile 允许 |
| G09 | 物理/子事务回滚、跨 COMMIT；读记录/位置/掩码/边故障没有半成品；AFTER INSERT 故障也回滚发布 marker/ERS |
| G10 | 非法/跨图/跨会话/重复/空/超限输入，普通角色 ACL，release 级联；原接口回归 |
| G11 | 固定种子 20261209，8 个真实多 SQL/多边规则图，ERS/逐边首跳与参考集合完全一致 |
| G12 | 新库/升级保持历史和部分掩码、升级不自动冻结；全旧测试及旧发布例子通过 |

当前受控 read 每个 SQL 仍是单表、单 snapshot，因此使用实际不同 SQL 的版本测试，没有伪造单 universe 多版本/任意 SQL 支持。管理员故障只用于失败原子性，finally 恢复，不称为正常生产路径。

## 轻量性能方法

```bash
python3 -m benchmarks.core_graph --sizes 100 1000 10000 --edges 2 10 30 \
  --repetitions 5 --include-contrasts --output docs/BranchLab_04_Benchmark.json
```

九个 N/K 基础负载，另三个 SQL 数/覆盖率对照，共 **12 组**，均由真实扫描/记录产生 G0。N 为 5 用户列（含主键），SQL 默认两个，重复扫描相同未变行，产生不同 universe 但复用真实同版本 DataNode。默认声明覆盖率 100%、共同保留行比例 25%；第一条边额外保留末行，以构造单边命中，首行对所有边命中，中间剪除行没有 masked 首跳。实际 ERS 为 30/255/2505，比例不伪装为精确 25%。对照有 0%、50% 声明及三个 SQL、50% 保留行。

G0 是每图单次实际构建观测；初始化、C1 apply、首次 G1 build、每类路由均先一次 warm-up、五个正式样本，记录所有样本和 median/p95。前三类样本使用计时外 BEGIN/ROLLBACK，因此每次 G1 build 都重建状态，**不是幂等返回耗时**；再提交一次 build，冻结后才测路由，不改掩码。计时含 C/SPI、校验、序列化和客户端往返；模型/清理不计时，没有真实模型质量测量。

下表时间均为 ms。G0 只有一个样本，其余为五样本 median：

| N | K | SQL/覆盖率 | G0 | 初始化 | C1 apply | 首次 G1/ERS | ERS 项 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 100 | 2 | 2/100% | 57.908 | 5.552 | 4.001 | 7.286 | 30 |
| 100 | 10 | 2/100% | 75.218 | 5.660 | 19.139 | 7.386 | 30 |
| 100 | 30 | 2/100% | 136.430 | 7.236 | 56.082 | 9.000 | 30 |
| 1000 | 2 | 2/100% | 438.519 | 36.865 | 14.605 | 69.642 | 255 |
| 1000 | 10 | 2/100% | 345.665 | 38.619 | 111.957 | 38.737 | 255 |
| 1000 | 30 | 2/100% | 413.057 | 42.185 | 315.220 | 56.843 | 255 |
| 10000 | 2 | 2/100% | 2922.329 | 364.401 | 913.336 | 219.538 | 2505 |
| 10000 | 10 | 2/100% | 2955.457 | 378.529 | 133.719 | 219.285 | 2505 |
| 10000 | 30 | 2/100% | 15111.748 | 403.776 | 367.595 | 396.000 | 2505 |
| 1000 | 10 | 1/0% | 243.002 | 20.242 | 98.572 | 156.895 | 1000 |
| 1000 | 10 | 2/50% | 447.929 | 38.024 | 113.893 | 286.894 | 1000 |
| 1000 | 10 | 3/100% | 715.559 | 61.092 | 201.507 | 422.973 | 505 |

冻结后路由 median（批量为 32 个不同历史节点）：

| N | K | SQL/覆盖率 | 单 masked 命中 | 无 masked 命中 | 多 masked 命中 | 批量 |
| --- | --- | --- | --- | --- | --- | --- |
| 100 | 2 | 2/100% | 3.262 | 3.610 | 3.274 | 5.180 |
| 100 | 10 | 2/100% | 3.366 | 3.488 | 3.437 | 7.871 |
| 100 | 30 | 2/100% | 3.469 | 3.593 | 3.660 | 12.462 |
| 1000 | 2 | 2/100% | 3.665 | 3.911 | 4.065 | 4.708 |
| 1000 | 10 | 2/100% | 11.983 | 12.658 | 12.889 | 67.792 |
| 1000 | 30 | 2/100% | 138.750 | 137.857 | 136.093 | 305.372 |
| 10000 | 2 | 2/100% | 131.654 | 132.431 | 133.619 | 257.309 |
| 10000 | 10 | 2/100% | 3.983 | 3.868 | 3.786 | 5.356 |
| 10000 | 30 | 2/100% | 3.678 | 3.780 | 3.900 | 10.154 |
| 1000 | 10 | 1/0% | 19.949 | 18.837 | 18.573 | 451.341 |
| 1000 | 10 | 2/50% | 31.176 | 30.559 | 30.584 | 808.827 |
| 1000 | 10 | 3/100% | 43.765 | 43.310 | 43.224 | 1224.761 |

“无 masked 命中”在声明不足时仍有 REQUIRED_READ，这是正确的保守行为。例如 2 SQL/50% 时 ERS 仍为 1000，而不是 255。候选数也分开记录：N=1000/K=10/全声明的 32 节点输入有 64 个原 READ 边候选、320 个未剪 DATA_FLOW 引用候选、82 个实际 masked 首跳；三者分母/目标类型不同，不能据此计算真实冲突率或事务成功率。

时延明显非单调，当前未隔离执行计划、统计信息、缓存和回滚死元组等影响，不作未测的具体归因；只报告本环境端到端初步样本，不宣称通用加速。路由 C 层每命中边只解码一次，但单次 SQL 结果的候选行仍可能重复携带同边 hex，未来可优化传输/计划；这不是额外持久边。

空间在 JSON 中分别记录 live composite/array 的 pg_column_size、映射 live payload、各扩展关系 heap/index/TOAST 分配，以及 build 前后 core_graphs 关系级增量。空间未压实，包含回滚样本和此前负载页，增量为零不代表零成本。以 N=10000/K=30 为例，core live composite=9370 bytes、physical array=8163 bytes，core 关系本次增加 81920 bytes；映射 live payload 约 2.40 MB，但 positions 全关系分配约 135.39 MB（含此前负载/索引/死元组），不能等同单图净占用或声称节省整库空间。没有重跑昂贵十万项实验。

## 结论与后续边界

在声明真实、覆盖完整的受控内部 SQL 路径下，剪除项不再进入 ERS_phys 或 masked 物理首跳；任何未覆盖读取、逻辑/写依赖保守保留。G1/ERS 同源、原子冻结，G0 不变。

本阶段没有计划来源审计、替代候选计划纠正、任意 SQL 执行器 hook、私有写集或跨会话恢复。新派生版本/新图是未来修复方向，不提供原地恢复掩码。仍假设任务 03 的语义规则正确且充分，不提供可串行化证明。后续经研究方审查再进入任务 05 原生语义验证节点，当前不提前实现。
