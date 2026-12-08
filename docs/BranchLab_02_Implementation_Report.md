# 任务 02：共享数据集合、行列索引与位图实现报告

日期：2026-12-08。范围为服务端确定性集合管理层；不生成 LLM 规则，不实现完整 C1、ERS、语义节点、冲突检测或提交协议。

## 基线与环境

- 起始分支 `semantic-cc`，起始提交 `723a93c448848abd2a19c623004db4ea760770d3`，与任务指定的已审查基线一致。开工仅有用户新增的 `docs/BranchLab_02_Shared_Data_Set_and_Bitmap.md` 未跟踪，已保留原文并纳入交付，没有回退任何改动。
- 实现及验收结束提交：`0f4ee590578763df2c3a517c07da5a0f11e04035`（代码、测试、真实 benchmark 与示例结果）。本报告随后独立提交，补充验收说明和实际提交号，不改运行代码；完整交付 HEAD 可通过 `git log -1` 查询。
- WSL Ubuntu 24.04、Python 3.12.3、PostgreSQL 16.6、C/PGXS/SPI；复用任务 01 用户目录运行时 `/home/dayday/.local/branchlab-pg16`，Unix socket `/home/dayday/.local/branchlab-g0-run`，端口 55432，不开启 TCP。
- 原 1.0 实验数据库 `branchlab_g0_utf8` 保留。最终新安装测试库为 `branchlab_sets_final`，独立性能库为 `branchlab_sets_bench_final`；均为 UTF8。正常执行使用非超级用户 `branchlab_g0_runner`。管理员 dayday 只负责扩展安装、升级实验、刻意损坏测试和空间测量维护。
- 修改前完整基线实际为 **86 passed，0 skipped**。
- 验收和九组 benchmark 完成后已正常停止实验服务；保留运行时与全部原实验库。下次启动命令与任务 01 相同：`/home/dayday/.local/branchlab-pg16/bin/pg_ctl -D /home/dayday/.local/branchlab-g0-run/data -l /home/dayday/.local/branchlab-g0-run/postgres.log -o "-p 55432 -k /home/dayday/.local/branchlab-g0-run -c listen_addresses=''" start`。

## 文件和版本策略

| 文件 | 作用 |
| --- | --- |
| `native/effective_sets.c`、`.h` | 独立 C 模块：初始化、共享映射、结构化选择器、位图校验/运算、单调剪除、检查和空间统计 |
| `native/branchlab_g0.c` | 在原所有权检查/图行锁之后分派新增操作；原 G0 操作保持原义 |
| `native/branchlab_g0--1.0--1.1.sql` | 派生表、归属外键、索引、ACL；1.0 到 1.1 的增量升级 |
| `native/Makefile`、`.control`、`.gitignore` | 链接新模块；默认 1.1；从 1.0 与升级脚本生成完整 1.1 安装 SQL，不重复维护两份基础定义 |
| `branchlab/physical_graph.py` | 薄客户端包装，无 Python 核心位图逻辑 |
| `tests/test_effective_data_sets.py` | 原生服务端验收，包含固定种子随机对照、边界、权限、生命周期和升级 |
| `examples/effective_data_sets.py` | 复用真实服务器→物流→订单例子，演示两条边的不同有效集合 |
| `examples/physical_dependency_graph.py` | 仅增加可选的封存后检查回调，默认行为和原测试不变 |
| `benchmarks/effective_data_sets.py` | 可重复 benchmark；普通角色调用 C API 和有归属校验的服务端 JSONB 对照 |
| `docs/BranchLab_02_Benchmark.json` | 实际测量的全部样本、median、p95、空间明细与方法说明 |
| `docs/BranchLab_02_Example.json` | 真实订单例子派生选择后的有效 ID、列名和 G0 不变校验 |
| `native/README.md` | 版本/升级、全部新 API、编码、边界、复杂度和测量复现步骤 |

保留 1.0 安装脚本，新增可在旧库执行的 `ALTER EXTENSION branchlab_g0 UPDATE TO '1.1'`。升级只新增派生对象和 G0 边 `(graph,id)` 的归属校验索引，不改原记录。在临时新库内实际测试：先安装 1.0、普通角色创建并封存 G0，再升级至 1.1，原快照完全不变，新层可用。未对原任务 01 数据库做升级或删除。

## 结构及约束

`shared_sets` 每图每 SQL 源唯一；`set_positions` 的 position 连续且按去重后的原始 DataNode ID 数值排序；`edge_effective_sets` 每条 DATA_FLOW 边唯一，持有独立 bytea。位置映射不再持久复制一份 ID 数组，物化时按位置批量读取。位置表的主键与节点唯一约束分别为 `(universe_id,position)`、`(universe_id,data_node_id)`；行列键不唯一，因此不会按逻辑行列合并不同版本。

行索引为 `(universe_id,table_id,row_id,position)`，列索引为 `(universe_id,table_id,column_id,position)`。额外建立 `(graph,data_node_id)` 与 `(graph,universe_id)` 反向索引，避免释放 G0 节点和 universe 时外键查找反复扫描派生表。图/源节点/边/universe 之间的外键级联清理，不留下悬挂记录。普通角色不能直接修改或查询这些表。

初始化只读取封存 G0，按集合比较 SQL read_dependencies 和每条原始边，校验 Data/SQL 引用类型、图归属和注册表/列元数据。每个源的映射和索引项只写一次；所有边各自获得全量位图。再次初始化不重建已有掩码，也不恢复已剪位置。构建错误随 SQL 事务原子回滚；没有消费者成功返回零 universe，空读取有零长度位图但保留 logical_reads。

位 i 为 `mask[i/8] & (1u << (i%8))`；空集合 N=0 是空 bytea，尾部未用高位必须为零。Mask 外部编码为 `{universe_id,hex}`。C 检查 ID/位置整数、归属、长度、hex 和尾位；即便长度相等也不能跨 universe。SELECT 用稀疏索引批量返回 positions；C 完成置位、并/交/差、contains、cardinality 和 materialize，不逐位调用 SPI。

行键按完整主键 JSONB 对象等值，校验组件及注册元数据中的 JSON 类型，不读取当前源表。重复选择幂等；合法未知行为空，未知表/列、缺失/错误主键结构、非法节点和越界位置拒绝。通过测试确认源表删除后依然可按已保存元数据选择。JSONB 主键索引超出 PostgreSQL B-tree 键长限制时显式报错、回滚，没有用哈希近似代替完整键。

所有派生操作复用图的登录角色、PID、backend_start 所有权检查及原图行锁。封存限制仅阻止改 G0，不阻止派生层操作。`remove_from_edge` 唯一持久写法为 `old AND NOT selector`；任意纯集合运算都无法恢复清除位。logical_reads、原始查询结果、节点、边、控制/输出/写入依赖和执行记录不变。旧 get_edge_data_set/create_independent_data_set_view 保留原义。

## API 清单

保持 `SELECT branchlab_g0.call(operation,payload)`：

- `init_effective_sets`：初始化及幂等重入；返回新增和总 universe/边数。
- `get_shared_data_set(source_sql_id)`：完整有序原始 ID、size、universe、logical_reads、全量 hex。
- `get_effective_set(edge)`：该边当前有效 ID、cardinality、hex 和始终保留的 logical_reads。
- `select_positions(universe 或 edge,selector)`：all、empty、table、rows、columns、nodes、positions，返回带 universe 的 Mask。
- `mask_op(op,a,b?,node?)`：union、intersection、difference、contains、cardinality、materialize。
- `remove_from_edge(edge,mask 或 selector)`：单调清除并返回 removed_count/remaining_count。
- `effective_storage`：位图净载荷、当前图派生记录大小，以及各扩展表 heap/index/含 TOAST 总空间。

详细 payload、返回结构和可运行示例见 `native/README.md`。选择器与 Mask 拒绝未知字段；不执行 SQL、C 代码或自由文本表达式。

## 验收

最终新库安装成功，扩展编译无警告。完整测试实际为 **108 passed，0 failed，0 skipped**（包含原 86 项和新增 22 项）。全部普通角色约束已生效；管理员仅用于上文列出的实验控制。真实派生例子输出 A.memory/A.price 与 A.weight，g0_unchanged=true；旧 grouped_cleaning 例子仍成功发布 fill_20 并保留外部备注。验收对应如下：

开发首轮测试曾在 release 时出现外键级联顺序错误，已通过级联约束及反向索引修复，最终在全新安装库回归通过。先导性能运行曾主动取消一次既有 G0 建图，最终 benchmark 文件为最终版本重新完成的全部九组结果，不混入被取消或旧索引版本的数据。

| 项目 | 覆盖 |
| --- | --- |
| E01 | 未封存拒绝；同源共享 universe，不同 SQL 不同 universe；原始集合一致；顺序/重复项按集合比较 |
| E02 | e1 按行列剪除，e2/G0 完全不变；重复剪除幂等；重复初始化不恢复位 |
| E03 | 行、列、节点、表作用域；复合键和重名列；表范围差集；删除源表不影响索引查询 |
| E04 | 真实更新前后两个 SQL 的不同版本分离，未变行共享 DataNode；同尺寸 universe 禁止混用。单 SQL 多版本的入口边界见限制 |
| E05 | 固定种子 20261208、40 轮随机集合与 Python set 对照；生产运算均在服务端 |
| E06 | 实际原生 read 创建 N=0/1/7/8/9/63/64/65 的 universe，不用模拟映射代替真实 G0；检查尾位和最后位置 |
| E07 | 空/重复选择、非法位置/节点、未知列/表、非法主键、未知字段、错误长度/hex/尾位失败不改状态 |
| E08 | 空查询与清空位图仍保留逻辑范围及边；另有包含 READ/OUTPUT/CONTROL/WRITE/READ_OWN_WRITE 的真实图，剪除后快照完全不变 |
| E09 | 初始化、剪除的物理/子事务回滚；跨 COMMIT；跨图/会话拒绝；普通角色 ACL |
| E10 | 管理员检查 release 全部派生记录级联消失；原 G0 生命周期、去重和查询回归 |
| E11 | 真实订单例子，Q1→L1 仅留 A.memory/A.price，Q1→L2 仅留 A.weight；原 Q1 包括主键等共 10 项，并非伪造八项 |
| E12 | 原型、任务 01、新任务测试一起运行，数据库验收不以 skipped 计通过 |

复现命令（WSL 项目根目录）：

```bash
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install
# 管理员在新 UTF8 数据库：CREATE EXTENSION branchlab_g0;
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_sets_final user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_sets_final user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest tests/test_effective_data_sets.py -q -p no:cacheprovider
python3 -m pytest -q -p no:cacheprovider
python3 -m examples.effective_data_sets
```

## 性能方法

同服务端、同一原始 G0、同选择语义对照 C/SPI bytea 与逐边复制 ID 的服务端 JSONB。对照是 benchmark 专用 PL/pgSQL SECURITY DEFINER 函数，验证同一 graph 登录角色、backend 及封存状态；计时客户端仍为普通角色，不是 Python set 模拟基线。选行/列查找在两边返回各自表示（hex 与 ID 数组），物化返回相同 JSON body。初始化和剪除使用事务回滚，每次样本从相同状态开始；BEGIN/ROLLBACK 在计时外。

N=1000/10000/100000，K=1/10/30，原生受控扫描分别为 100/1000/10000 行 ×10 用户列（含主键），未绕过 10000 行限制。每项一次 warm-up、5 次正式样本，记录 median 和 nearest-rank p95（5 样本时 p95 就是最大值，仅供初步观察）。计时包含 C/SPI、所有权校验、Unix socket 往返、参数编码和 JSON 解码，排除建图、模型和释放；建图和释放时间另存。G0 建图阶段偏向现有索引（enable_seqscan=off），被测集合原语计时前 RESET。

空间统计在专用单图数据库中进行，计时结束后未计时 VACUUM FULL/ANALYZE 扩展表与对照表，清除回滚样本和前一负载的死元组。报告位图净字节、当前图记录大小、映射 heap/index、整个派生层与 G0+派生层的关系分配空间，包含 tuple、索引、TOAST、页/FSM/VM 等开销，不包含源业务表及 WAL/磁盘目录元数据。理论 8NK 或 8N+Kceil(N/8) 仅为 ID/位图载荷，不能代替这些实测空间。

复现 benchmark 时，将两个 DSN 的 dbname 都改为独立的 `branchlab_sets_bench_final`，然后执行：

```bash
python3 -m benchmarks.effective_data_sets --sizes 1000 10000 100000 \
  --edges 1 10 30 --repetitions 5 --compact-storage \
  --output docs/BranchLab_02_Benchmark.json
```

## 实际性能结果

九组均完成，下面为五次正式样本的 median，单位 ms。全部样本和 p95 保存在 `docs/BranchLab_02_Benchmark.json`。B 为 C/SPI 位图层，J 为服务端 JSONB 逐边复制对照。

| N | K | 初始化 B / J | 单边剪除 B / J | 完整物化 B / J |
| --- | --- | --- | --- | --- |
| 1,000 | 1 | 21.091 / 1.139 | 0.775 / 1.413 | 2.759 / 2.070 |
| 1,000 | 10 | 22.958 / 7.697 | 0.857 / 1.312 | 2.731 / 2.140 |
| 1,000 | 30 | 27.624 / 24.220 | 0.858 / 1.440 | 2.745 / 1.990 |
| 10,000 | 1 | 190.783 / 6.755 | 1.051 / 9.540 | 6.664 / 3.196 |
| 10,000 | 10 | 200.324 / 27.262 | 1.052 / 6.870 | 6.501 / 3.310 |
| 10,000 | 30 | 238.003 / 80.445 | 1.042 / 6.929 | 6.921 / 3.281 |
| 100,000 | 1 | 2046.740 / 37.377 | 3.867 / 71.114 | 45.537 / 14.105 |
| 100,000 | 10 | 2190.353 / 266.673 | 4.568 / 74.346 | 45.980 / 14.022 |
| 100,000 | 30 | 2527.593 / 772.684 | 4.492 / 73.617 | 46.720 / 14.452 |

行/列定位在 K=30 下的 median（其他 K 的全部结果见 JSON）：

| N | 一行定位 B / J（ms） | 一列定位 B / J（ms） |
| --- | --- | --- |
| 1,000 | 3.022 / 2.586 | 2.664 / 2.660 |
| 10,000 | 7.547 / 7.867 | 4.656 / 6.171 |
| 100,000 | 36.853 / 56.291 | 21.960 / 57.296 |

共享位置映射只建立一次，K 不改变其大小。以下为未计时压实后、包含实际 B-tree 的分配空间（bytes）：

| N | 映射 heap | 映射 indexes |
| --- | --- | --- |
| 1,000 | 131,072 | 335,872 |
| 10,000 | 1,261,568 | 2,473,984 |
| 100,000 | 12,607,488 | 24,059,904 |

派生层与原 G0 的总体空间如下，后三列单位为 KiB（1 KiB=1024 bytes）：

| N | K | 位图净载荷（bytes） | 派生层总计 | G0+派生层 | JSONB 对照层 |
| --- | --- | --- | --- | --- | --- |
| 1,000 | 1 | 125 | 576 | 1960 | 48 |
| 1,000 | 10 | 1250 | 576 | 2000 | 80 |
| 1,000 | 30 | 3750 | 576 | 2104 | 160 |
| 10,000 | 1 | 1250 | 3768 | 14984 | 80 |
| 10,000 | 10 | 12500 | 3776 | 15328 | 400 |
| 10,000 | 30 | 37500 | 3800 | 16104 | 1080 |
| 100,000 | 1 | 12500 | 35928 | 145304 | 384 |
| 100,000 | 10 | 125000 | 35928 | 148400 | 3480 |
| 100,000 | 30 | 375000 | 35928 | 155288 | 10352 |

本次单边剪除较快，但初始化和完整物化更慢；稀疏行列/节点索引、主键 JSONB 和图归属元数据使总派生空间大于对照层，不能宣称整库节省。空间测量时边仍为初始全量掩码（剪除计时样本均回滚），全 1 位图及顺序 ID 都可能被 TOAST 压缩；不是高熵随机稀疏掩码的空间结论。位图净载荷严格等于 Kceil(N/8)，不等于其磁盘占用。

原 G0 建图在 N=100,000 时约 188–230 秒，释放约 4.1–4.3 秒，均独立记录并从上述集合时延排除。较大建图成本属于既有 G0 路径，本任务没有以跳过真实执行或伪造映射来规避。定位和物化计时前没有额外 VACUUM/ANALYZE，初始化回滚样本会留下死元组，计划和可见性检查受此影响；空间压实只在全部计时后进行。这是本次端到端初步测量的限制，后续应增加稳定统计信息、更多重复和不同选择密度/分布的实验，不能将这些数字解释为纯 C 运算成本或普遍加速结论。

## 限制和后续

- 保留原 G0 JSONB，不迁移或删除其副本。派生层增加空间；共享净载荷优势不等于 G0 或整库节省。逐边 JSONB 还可能因 TOAST 压缩而显著小于简单的 8NK 估计。
- 当前原生 read 为单表、单个 snapshot，每行只有一个可见版本；不能自然产生同一 universe 的多版本或多表实例。位置结构按 DataNode ID 唯一，未对行列键做唯一约束，为未来能力预留。没有伪造生产 G0 来宣称覆盖这些尚未接入的来源。
- 稀疏定位使用完整 JSONB 键，受 B-tree 键长限制；N 上限为 1,000,000。无外部 bitmap 库、压缩位图、跨 universe 运算或跨会话接管。
- 位图二元计算/编码为 O(ceil(N/8))；物化为 O(N) 加批量数据库读取；定位为索引匹配及返回位置/编码成本。初始化含原始集合去重排序、引用校验、索引维护和同源各边一致性检查，不能宣称严格 O(N)。
- 沿用任务 01 的事务生命周期：未提交事件与派生变化随物理事务中止回滚，已提交历史跨 COMMIT 保留；释放显式级联，断线历史仍需管理员清理。任务 01 的受控扫描、行级版本、实际 INSERT 边界不变。
- 任务 03 再定义规则协议/校验器。本次结构化选择器只是确定性集合原语，不证明语义剪枝正确，不改变控制/输出/写入依赖，不据此提交业务事务。
