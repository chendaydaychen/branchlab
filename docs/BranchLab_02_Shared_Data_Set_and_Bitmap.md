# BranchLab 工程任务 02：共享数据集合、行列索引与位图操作

版本：1.0 | 2026-12-08 | 状态：可实施

## 0. 给 Coding Agent 的任务说明

在现有 BranchLab `semantic-cc` 分支增量实现服务端集合管理层，为 C1 图剪枝、C2 图重构及 C3 冲突处理提供确定性集合原语。本任务不实现 LLM 剪枝规则生成、完整 C1、有效读集 ERS、语义节点、冲突检测或提交协议。

- 仓库：https://github.com/chendaydaychen/branchlab/tree/semantic-cc
- 已审查的任务 01 基线提交：`723a93c448848abd2a19c623004db4ea760770d3`。开工先确认实际 HEAD、工作树状态以及是否包含此提交；不要回退用户已有修改。
- PostgreSQL 16（任务 01 使用 16.6），C/PGXS/SPI；Python 只负责调用、测试和示例。
- 先读 `docs/BranchLab_01_Implementation_Report.md`、`native/README.md`、`native/branchlab_g0--1.0.sql`、`native/branchlab_g0.c`、`branchlab/physical_graph.py`、`tests/test_physical_graph.py`。
- 保留旧版 BranchLab 与任务 01 API；不要从零建立仓库，也不要改 PostgreSQL 内核。优先复用现有图所有权检查、事务生命周期及邻接索引。

## 1. 现状与目标

任务 01 在 `branchlab_g0.edges.data_set` 保存 `{"data_nodes":[...],"logical_reads":[...]}`，同一 SQL 节点的 DATA_FLOW 边通常复制相同的原始读取集合。原始数据节点存于 `branchlab_g0.nodes`，`body` 包含 `table_id`, `row_id`（主键 JSON 对象）, `column_id`, `version_ref`, `value_ref` 等。G0 可封存，现有 `create_independent_data_set_view` 返回 JSON 值副本。

本任务在封存 G0 上新增独立的有效集合层：每个 SQL 源共享一个不可变的有序数据节点集合，每条 DATA_FLOW 边拥有独立的有效位图，行列索引只建立一次。修改位图不改原始查询结果、G0 节点、边、版本或执行记录，也不改其他边的位图。

注意：保留 G0 原有 JSONB 存储，故本阶段不会直接减少 G0 既有空间占用，新增层还会占用额外空间。共享方案的存储优势只针对有效集合层与逐边复制有效 ID 的方案比较；不得把理论估算当成整库实测收益。

## 2. 数据模型及约束

以下为逻辑模型，物理表名可适配现有命名；需要在实现报告中说明差异。首版继续使用 PostgreSQL 内部持久表，核心操作在 C 扩展中完成，不引入外部 bitmap 库或 Python 核心集合逻辑。

```text
SharedDataSet
    graph_id
    source_sql_id
    universe_id             // 唯一且不可变；同图、同 SQL 源唯一
    size                    // N
    logical_reads           // 不可变的逻辑读取引用集合

DataSetPosition
    universe_id
    position                // 0..N-1，无间隙
    data_node_id            // G0 Data 节点 ID
    table_id                // 源表 OID
    row_id                  // 完整主键 JSONB 对象
    column_id               // 列名

EdgeEffectiveSet
    graph_id
    edge_id                 // G0 DATA_FLOW 边 ID，唯一
    universe_id
    mask                    // 长度 ceil(N/8) 的 bytea
```

有序 ID 数组是逻辑上的位置→DataNode 映射，首版可通过 `DataSetPosition` 按 position 排序物化为 C 数组，不必再持久存储一份重复数组。位置必须按原始 DataNode ID 数值升序确定，去重后生成，不能以主键值或全局 ID 直接作为位图偏移。同一逻辑数据项的多个版本必须各自保留位置，不按行列键合并。只允许从相应 G0 原始集合建立映射；不要通过重新扫描数据库源表构建集合。

建议约束：`UNIQUE(graph_id,source_sql_id)`；`PRIMARY KEY(universe_id,position)`；`UNIQUE(universe_id,data_node_id)`；边与 universe 均属于同图，边源 SQL 必须与 universe 一致。新增表应受到与 G0 同等 ACL 保护，释放图时级联清理，不能留悬挂记录。原始 G0 封存不妨碍派生层更新，但只允许更新派生层。跨图、跨会话访问拒绝。失败的操作必须随物理事务或子事务原子回滚。

### 2.1 位图约定

采用 `bytea` 保存紧凑位图，在 C 中进行位操作；position i 映射为 `mask[i/8] & (1u << (i%8))`（字节内低位先行）。文本展示按位置 0 到 N-1 从左至右，并不等价于 bytea 的十六进制书写顺序。N=0 时使用空 bytea；最后一个字节未使用的高位永远为 0。全量位图将全部有效位置置 1，空位图全部置 0。所有位操作验证长度、universe、尾部位和位置范围，避免整数溢出和超界。

禁止不同 universe 直接按位 union/intersection/difference，即使长度相同。未来 C2 若需要跨 SQL 集合表达式，使用多个带 universe_id 的集合引用或按 DataNode ID 显式映射；本任务不实现跨域位运算。

### 2.2 稀疏行列索引

逻辑接口：

```text
RowIndex[(universe_id, table_id, row_id)] -> positions[]
ColumnIndex[(universe_id, table_id, column_id)] -> positions[]
NodeIndex[(universe_id, data_node_id)] -> position
```

首版建议直接在 `DataSetPosition` 表建立两个复合 B-tree 索引：`(universe_id,table_id,row_id,position)` 和 `(universe_id,table_id,column_id,position)`；节点索引由唯一约束提供。行列索引的 postings 即命中 position，无需为每行存储长度 N 的完整位图。根据 G0 主键数据类型范围考虑过大 JSONB 索引键的限制；遇到不支持的键应明确报错且回滚，或使用稳定摘要加完整键复核（不得仅以哈希判断相等）。

行键使用完整 JSONB 主键对象等值；列键使用表 OID 和列名。相同列名、不同表或不同复合主键不可混用。查询命中同一行列的多个已记录版本时，返回全部相应位置。未知合法行键允许返回空匹配（例如未查询到的行）；未知表、非法主键结构、未知列应明确拒绝，不静默放宽规则。可复用注册关系 schema 签名及 pk 元数据；不依赖当前源表内容。仅对 G0 中记录的范围操作，不宣称支持任意 SQL。

## 3. 初始化与操作语义

### 3.1 初始化

输入为已封存 G0 的 graph_id。由服务端确定性读取全部 DATA_FLOW 边。每个源 SQL 只建一个 universe，从其 `read_dependencies` 或对应原始边的 `data_set` 获取 data_nodes 和 logical_reads；校验这些来源集合一致（按集合比较）、节点类型与归属正确。若同源边原始集合不一致，则明确报错，不静默合并或截断。没有 DATA_FLOW 边的图允许初始化成功但不创建 universe。空读取也可创建 N=0 的 universe，其 logical_reads 仍保留。

为每条 DATA_FLOW 边生成全 1 独立位图。非 DATA_FLOW 边不参与本任务的位图层，原样保留；尤其 READ、OUTPUT、CONTROL、WRITE、READ_OWN_WRITE 不得被集合操作修改。初始化需幂等，再次调用不恢复已经剪除的位。未封存 G0 拒绝初始化。原子构建所有记录，错误后无部分初始化状态。

### 3.2 选择器及位图操作

建议实现以下原语（函数名称可调整，必须提供对应能力）：

```text
all_mask(universe) -> Mask
empty_mask(universe) -> Mask
select_rows(universe, table_id, row_ids[]) -> Mask
select_columns(universe, table_id, column_ids[]) -> Mask
select_nodes(universe, data_node_ids[]) -> Mask
union(a,b) -> Mask
intersection(a,b) -> Mask
difference(a,b) -> Mask       // a AND NOT b
contains(mask,data_node_id) -> bool
cardinality(mask) -> integer
materialize(mask) -> ordered DataNode IDs
```

每个 Mask 携带 universe_id，所有入参经校验。重复选择幂等；空行/列选择返回空位图。非法 DataNode ID 拒绝；合法 universe 内节点是否属于 mask 由位决定。按节点 ID 返回有序结果；不按 JSON 文字排序。logical_reads 永远独立于数据位图保留，不参与这些物理位置位运算。

批量删除逻辑：`M_new = M_old AND NOT (M_row OR M_col)`；需要仅保留某表选定行与列的交集时，使用 `M_old AND (M_rows AND M_cols)`，但多表 universe 的 keep 操作必须明确作用域，不能误删其他表数据。对于 `id != A`，用表作用域掩码减去 A 行掩码，而非对全 universe 直接取反。只允许受控结构化选择器，不执行 LLM 生成的 SQL、C 代码或自由文本表达式。任务 03 再定义 LLM 规则协议和规则验证器。

### 3.3 持久边操作

```text
get_effective_set(graph, edge) -> {universe_id, size, data_nodes, logical_reads}
remove_from_edge(graph, edge, selector_mask) -> {removed_count, remaining_count}
```

`remove_from_edge` 只能清除位，不能恢复已剪除的数据，不能用另一 universe 的 mask。纯集合原语可以计算任意同域并/交/差集，但不能借此绕过持久边的单调剪枝约束。空物理有效集合不等于没有逻辑依赖，不删除边，不修改控制依赖，也不生成 ERS。后续图重构或修复如需重建有效集合，将另行定义新版本/新派生图机制。

## 4. API 与工程组织

沿用 `SELECT branchlab_g0.call(operation,payload::jsonb)` 入口。建议新增操作：

| operation | 主要入参（graph 必填） | 返回/行为 |
|---|---|---|
| `init_effective_sets` | 无 | 初始化结果、universe/edge 数量 |
| `get_shared_data_set` | source_sql_id | universe ID、N、有序节点 ID、logical_reads |
| `get_effective_set` | edge | 有效节点 ID、数量、logical_reads、universe ID |
| `select_positions` | edge 或 universe、结构化选择器 | 受控 Mask（携带 universe ID）或位置数组 |
| `mask_op` | 两个同域 Mask、op | 同域集合运算；仅用于受控调用/测试，不更新 G0 |
| `remove_from_edge` | edge、受控选择器或 Mask | 清除位并返回删除和剩余数量 |

外部 Mask 编码可采用十六进制 bytea 与 universe_id 的 JSON 对象，输入必须严格校验，不将 JSON 数组或字符串运算当作核心算法。若 Coding Agent 选择仅暴露结构化选择器、将纯位图原语留在 C 内部，允许通过原生测试辅助入口验证所有原语；报告需明确接口。核心位运算应在 C 中完成，行列匹配与定位可用参数化 SPI 批量查询，不能针对每一位发一次 SPI 请求。Python 可以添加薄封装，但不能承担核心集合计算。

建议拆分集合模块至 `native/` 下独立 C/H 文件并更新 Makefile；可按实际工程风格调整。现有 `get_edge_data_set` 和 `create_independent_data_set_view` 保持原语义。不得通过直接更新 G0 的 `edges.data_set` 实现剪枝。新增安装 SQL / 升级脚本需要明确版本策略；若暂只支持全新实验数据库安装，保留旧实验库，文档说明使用独立新库并重新执行测试，不破坏用户数据。

## 5. 示例与复杂度目标

以同一 SQL 源的八项数据为例（此处位置为示意；实际位置按节点 ID 排序）：

```text
position   0       1        2        3       4       5        6        7
item       A.price A.memory A.weight A.brand B.price B.memory B.weight B.brand
initial e1 11111111
initial e2 11111111
remove B on e1                  => 11110000
remove weight, brand on e1      => 11000000
retain A.weight on e2           => 00100000
G0 sets remain unchanged; logical_reads remain unchanged on both edges.
```

实际测试用 `native` 受控 read 产生主键列等额外数据节点，不能伪造只有八项的 G0。断言按语义标识匹配，不依赖示意位置。

理论载荷（忽略 tuple/索引/TOAST 等元数据）：N 个 8-byte ID、K 条边，逐边 ID 数组为 8NK，共享 ID 数组 + 位图为 8N + K ceil(N/8) 字节；稀疏索引另计。位图二元操作 O(ceil(N/8))，命中位置清除可 O(m)，物化扫描 O(N)，索引查询及实际数据库访问开销另计。建索引涉及 N 项和排序/索引维护，不能宣称所有初始化均严格 O(N)。不把模型调用或 G0 建图开销混入原语性能。

## 6. 验收测试（必做）

新增 `tests/test_effective_data_sets.py` 或等效文件，使用真实 PostgreSQL 16，沿用 `BRANCHLAB_G0_DSN` 和普通角色，禁止把纯 Python 模拟作为服务端验收。至少覆盖：

| ID | 验收要求 |
|---|---|
| E01 | 封存后初始化；同一 Q1 的两条 DATA_FLOW 边共享一个 universe，初始集合等于 G0；不同 SQL 节点不共用 universe，即使数据相同。未封存拒绝初始化。 |
| E02 | 两边独立；仅 e1 删除某行和某列，e2 与 G0 快照完全不变；重复初始化不恢复 e1。 |
| E03 | 行、列、指定节点选择；按完整主键/表 OID/列名区分，复合主键及重名列；`id != A` 等价受控集合差集，不误删作用域外数据。 |
| E04 | 同一逻辑数据项的不同版本占不同位置；两个 SQL universe 可能引用同一 DataNode，不允许跨域位运算。若受控 read 无法在同一 universe 产生多版本，可测试内部映射构造/明确能力边界，不能伪造生产 G0。 |
| E05 | 并、交、差、contains、cardinality、materialize 与参考 Python set 的结果一致；使用固定随机种子多轮交叉验证。 |
| E06 | N=0、1、7、8、9、63、64、65 等边界的位图运算与尾位规范；可结合 C 原语测试辅助入口。 |
| E07 | 空匹配、重复选择、非法位置、未知列、错误长度、非法尾位、其他 universe 和其他图，均符合定义且失败不改状态。 |
| E08 | 零数据的 SQL 仍保留 logical_reads；清空有效位图后边和逻辑范围仍存在；控制、输出和写入边不变。 |
| E09 | 子事务/物理事务中止后有效位图恢复；同会话跨 COMMIT 保留派生层；跨会话/跨图拒绝，普通角色不能直接改写表。 |
| E10 | release 级联清理，原有 G0 的生命周期、事件去重及查询接口无回归。 |
| E11 | 真实服务器→物流→订单例子：Q1→L1 仅保留 A.price/A.memory（示意依赖），Q1→L2 仅保留 A.weight；用结构化测试选择器执行，不调用 LLM 生成规则，不据此提交事务。 |
| E12 | 重新运行全部旧测试、任务 01 测试和新测试；报告实际 passed/failed/skipped、运行环境及命令，不能将 skipped 算作通过。 |

## 7. 初步性能测量（不是正确性验收的替代）

提供可重复运行的 benchmark（如 `benchmarks/effective_data_sets.py`）。建议 N 约 1000/10000/100000，K=1/10/30，受控读的 10000 行限制不能绕过；实际 N 包含主键列。对照组为逐边复制同一 ID 集合并过滤的 JSONB 方案，尽量同服务端、同数据、同选择器；若只实现理论对照或 Python 参考，不把它称为公平性能基线。

分别报告初始化、行/列定位、单边批量剪枝、物化耗时（重复次数、median、p95 或注明样本不足），位图净载荷、共享映射/索引空间、派生层总空间及 G0+派生层总空间。说明是否包含 SPI、事务、客户端往返、TOAST/索引空间和 warm-up；数据小于预期或受资源限制时报告实际规模。没有要求位图在所有负载优于 JSONB；不预设加速比例，也不为追求结果改变语义。

## 8. 不做事项及待解决限制

- 不调用 LLM 生成或优化规则，不实现完整 C1/ERS、C2、C3。
- 不删除 G0 物理读取、范围、存在性、写入、控制或输出依赖；不声称语义选择器本身证明了正确性。
- 不处理任意 SQL 的 executor hook、列级物理版本、逻辑 Agent 私有写集和最终 OCC；任务 01 的受控扫描、行级版本及实际 INSERT 边界继续有效。
- 不把共享集合优化强制迁移进原始 G0；未来根据测量决定 G0 去重与内存化。
- 不擅自重写历史提交、推送 main 或改动旧版发布协议。

## 9. 交付与完成条件

在 `semantic-cc` 上提交增量代码、测试、可重复 benchmark、更新后的 `native/README.md`，以及 `docs/BranchLab_02_Implementation_Report.md`。将本任务文档保存在 `docs/`。报告包含：实际起始/结束 commit、文件及 API 清单、数据结构选择及偏差、测试命令与结果、benchmark 方法与实际结果、仍有的限制和待办。若现有代码与任务假设冲突，保守实现并记录具体问题，禁止无声修改研究机制。

完成条件：原始 G0 与旧系统保持兼容；有效层独立；所有必要集合原语和行列定位可通过真实服务端验收；测试及性能结果可复现。完成后由研究方审查，再进入任务 03（LLM 结构化剪枝规则及确定性图剪枝）。
