# BranchLab G0 服务端扩展

任务范围：`G0 → C1 → C2 → C3` 中的 G0、C1/共享集合、G1/ERS、原生 SVN、G2、RR 真实验证、条件失效传播和任务 09A 的私有 INSERT 暂存环境。C 扩展通过受控 SPI 入口构图；不安装 executor hook，不修改旧原型发布逻辑。尚无局部重执行、动态重绑、派生版本或最终 OCC/提交授权。

## 构建与运行

在 WSL/Linux、PostgreSQL **16**、Python 3.12 下，从项目根目录运行。需要与目标服务端一致的服务端头文件、PGXS、GCC 和 make。

```bash
export PG_CONFIG=/path/to/postgresql16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG"
make -C native PG_CONFIG="$PG_CONFIG" install
# 系统安装目录可能需要管理员安装；用户目录安装不需要。

# 使用有扩展安装权限的管理员，在可丢弃的 UTF8 数据库安装。
psql "$ADMIN_DSN" -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION branchlab_g0'

# 运行角色不需要超级用户；需要建测试 schema、源表和访问源表的权限。
export BRANCHLAB_G0_DSN='host=/path/to/socket port=55432 dbname=branchlab_test user=test_user'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
python3 -m examples.physical_dependency_graph
python3 -m examples.grouped_cleaning
```

扩展没有 `shared_preload_libraries` 要求。更新 `.so` 后，用新数据库连接测试。默认版本为 **1.8**。PGXS 从 1.0 和八个增量脚本生成完整的 1.1–1.8 安装文件。1.7→1.8 增加修复尝试、步骤和复用计划目录。已有图保留历史。升级前创建的 staged 执行缺少原始请求模板，仍可使用 09A 接口。实验推荐使用独立新库。运行中的旧连接继续使用已经加载的 binary。

## 客户端入口

`branchlab.physical_graph.PhysicalGraph` 仅传参、读取记录、调用模型或测试桩；图构建、版本去重、边验证和数据库执行均在 C 服务端完成。

```python
g = PhysicalGraph(db, "agent-task-unique-id")
g.register("public.servers")
q = g.read("sql-call-1", "public.servers", predicates=[
    {"column": "price", "op": "le", "value": 10000},
])
l = g.invoke_llm("model-call-1", model_callable, "选择服务器", inputs=[q])
g.seal()
snapshot = g.snapshot()  # 显式导出，可能包含敏感值
g.release()             # 导出/使用完历史后显式释放
```

物理事务由调用方管理，客户端不自行 commit。逻辑 graph ID 必须唯一。相同事件 ID + 相同完整请求复用已有调用；不同事件 ID 执行相同查询仍创建新 SQL 节点。事件 ID 冲突但内容不同会报错。模型调用成功后才登记 LLM 事件；已登记的事件重投递不会再次调用模型。模型已返回、但客户端未成功登记时的重试不提供外部服务的 exactly-once 保证。

## 原生 API

唯一 C 入口为 `SELECT branchlab_g0.call(operation, payload::jsonb)`。payload 总是包含字符串 `graph`。返回 JSON 值。

| operation | 其他字段 | 效果 |
| --- | --- | --- |
| `create_graph` | 无 | 创建当前登录角色、当前 backend 专属图 |
| `create_staged_graph` | 无 | 创建不可变 staged 模式的专属图（需 1.7 catalog） |
| `register` | `relation`：可解析的表名 | 注册表 OID、主键和 schema 签名 |
| `read` | `event, relation`；可选 `filter, predicates, bindings, controls` | 真实扫描、构建 SQL/Data/READ 记录，返回 `node` |
| `insert` | `event, relation, values`；可选 `bindings, controls` | 预读关系范围后实际插入一行，记录 READ/WRITE |
| `stage_insert` | 同 insert，完整显式列值（可由 bindings 补齐） | 仅 staged；归一化后生成私有 INSERT 意图，返回 node/intent_id/staged/duplicate |
| `get_private_write_set` | 无 | 模式、冻结标志、完整行意图、producer/版本/WRITE refs；legacy 返回空集合 |
| `llm` | `event, context, output`；可选 `inputs, controls` | 登记调用记录与实际上下文引用，返回 `node` |
| `add_edge` | `src, dst, type` | 显式登记已发生的 DATA_FLOW/OUTPUT/CONTROL；验证类型、方向和端点 |
| `get_node`, `get_execution_record` | `node` | 返回节点及原始记录 |
| `get_event` | `event` | 返回该事件的节点，未找到返回 JSON null |
| `get_edge` | `edge` | 返回边及数据集合 |
| `incoming`, `outgoing` | `node` | 通过邻接索引返回直接入/出边 |
| `find_data` | `table_id, row_id, column_id` | 查找逻辑数据项的所有已记录版本；row_id 为主键 JSON 对象 |
| `get_edge_data_set` | `edge` | 返回原始只读集合的 JSON 副本 |
| `create_independent_data_set_view` | `edge` | 返回可供调用方独立修改的 JSON 值；不改动 G0 |
| `seal` | 无 | 封存；之后拒绝注册、执行和加边，可继续读取和创建独立视图 |
| `snapshot` | 无 | 显式导出节点、边和封存状态 |
| `release` | 无 | 显式删除图及其历史；封存后也允许生命周期清理 |

`filter` 是列名到值的 JSON 对象，采用 JSONB containment 的相等包含语义。`predicates` 是数值列上的 `eq/lt/le/gt/ge` 合取，NULL 不满足范围条件。不接受 SQL 文本、表达式或模型生成的代码。

SQL 的 `bindings` 是 `[{"column":"server_id","node":L1,"key":"server"}]`。服务端从对应 LLM 记录的 `output_ref` 中取值，覆盖该列的字面量，并自动创建 OUTPUT 边；SQL 的 `inputs` 只能等于这些实际绑定的来源。`controls` 显式记录决定调用发生的 LLM 节点。LLM `inputs` 则表示客户端真正传入上下文的全部 SQL 结果和历史 LLM 输出。Python 入口会先解析这些引用、将实际内容传给 callable，再记录输出；直接调用原生 LLM 入口的集成方同样需要遵守这一约定。控制依赖来源由调用方登记，不推测模型内部推理。

DATA_FLOW 集合为 `{"data_nodes":[...],"logical_reads":[SQLNodeID]}`。保守保留源 SQL 的完整读取依赖，包括实际扫描但未返回的行和范围记录。相同端点的 OUTPUT 与 CONTROL 是不同边。同类型边重投递复用原边，不替换原集合。

## 覆盖范围与生命周期

- 仅支持显式立即主键的普通表、内建基础类型和内建索引 opclass。拒绝分区/继承、视图、外表、RLS、规则、用户触发器和出向外键。插入还拒绝默认表达式、identity/生成列、CHECK、入向外键、表达式/部分索引。每次执行重新检查限制和 schema 签名，并持有 ACCESS SHARE 锁防止执行中 DDL。
- 每次受控读取明确扫描所有当前可见行、所有用户列，随后计算结构化筛选条件。这些行确实经由 SPI 读取；不是仅把最终返回行当成读取集。单次最多 10000 可见行，超限整次操作报错并回滚。
- 这仍不是 PostgreSQL executor 的完整物理访问集：不可见 tuple、索引探测、内部约束读取没有逐项追踪。范围、存在性、零结果和插入约束以保守的关系级逻辑记录保留。它们不能直接作为精确冲突检测或放宽提交验证的依据。任意 SQL、JOIN、聚合、UPDATE/DELETE 不在受控接口中；直接在连接上执行的 SQL 不会自动构图。
- DataKey 是 `(表OID,主键对象,列名)`；版本引用来自真实的 `(relfilenode,xmin,ctid)`，所有列共享行级版本。`ctid` 不是逻辑主键。已知相同版本复用节点；同事务内多次 UPDATE 即使 xmin 相同，也因 ctid 不同而区分。每个源扫描在同一 SQL 语句中记录实际 MVCC snapshot，包括空表。插入另存 write_snapshot。
- 当前后端总能取得上述版本字段，不暴露手工创建/伪造 Data 节点的入口。未知版本数据源尚未接入；未来接入时必须创建独立记录，不能按 DataKey 合并。为避免长期 xid 回绕导致错误复用，图的新增事件生命周期限制为创建后少于十亿个物理事务；超限仍可读取、导出、释放历史。此版本标识不适合作为跨数据库或永久版本身份。
- 使用 PostgreSQL 表保存与逻辑图同生命周期的记录，不保留 SPI tuple 指针。数据图的 ID 映射、版本映射和双向邻接分别由主键、唯一索引和邻接索引提供。API 返回值复制到 SPI 外层内存上下文。
- 图属于创建它的登录角色、backend PID 与 backend_start；同一连接可跨 COMMIT 使用，不同会话即使同一角色也不能读取或修改。物理事务/子事务回滚会原子回滚其中的图事件与源写入，之前已提交的历史保留。未提交且被中止的调用历史不单独持久化。
- `seal` 后 G0 不可改写；视图是 JSON 值副本，可由未来 C1 独立处理。`release` 删除历史。连接断开后图保留为不可由新会话接管的历史，管理员可按需导出或清理 `graphs`（级联清理其余表）；首版不实现自动回收、跨会话恢复、模型服务提交协调或新提交协议。
- 普通角色不可直接改写存储表。C API 的存储操作使用 SECURITY DEFINER，源表 SQL 则显式切回登录角色执行，并在出错时恢复权限。源表访问权限仍需满足。只在显式检查/导出时返回完整上下文和值，不自行写 Prompt 或值到普通日志；数据库管理员自行配置的 SQL 参数日志不由扩展控制。

真实验收结果与环境见 `../docs/BranchLab_01_Implementation_Report.md`，完整示例图见 `../docs/g0_example_snapshot.json`。

## 任务 02：共享集合与独立有效位图（1.1）

在已封存 G0 上调用 `init_effective_sets`。每个有 DATA_FLOW 消费者的 SQL 源拥有一个不可变 universe；其所有边共享按 DataNode ID 数值升序去重的位置映射与稀疏行列索引，每条边仅保存独立的 `bytea` 位图。不同 SQL 调用即使读到相同 DataNode，仍属于不同 universe。

三个新增表为 `shared_sets`、`set_positions`、`edge_effective_sets`。位置为连续的 `0..N-1`；不会把全局节点 ID 直接当偏移，也不会按行列键合并不同版本。行索引为 `(universe_id,table_id,row_id,position)`，列索引为 `(universe_id,table_id,column_id,position)`，节点索引为 `(universe_id,data_node_id)`。不存在每行一张 N 位的稠密位图。

初始化校验 SQL 原始 read_dependencies、同源各边原始集合的集合等价性、Data/SQL 类型及图归属。只读取保存的 G0，不重新扫描源表。初始化幂等；再次执行不会恢复清除的位。无 DATA_FLOW 时成功返回零 universe；空查询建立 N=0 universe，并保留 logical_reads。所有新增表受原有 ACL/会话所有权保护，释放图级联删除，事务和子事务中止原子回滚。

### API

所有调用仍使用 `branchlab_g0.call`，`graph` 必填。返回的 Mask 严格为 `{"universe_id":整数,"hex":"小写十六进制"}`。位 i 对应字节 `i/8` 中的低位 `i%8`；例如 N=9 的全量 Mask 为 `ff01`，不是文字顺序的 `111111111`。N=0 的 hex 为空字符串；最后字节的未用高位必须为 0。

| operation | 输入字段 | 返回/作用 |
| --- | --- | --- |
| `init_effective_sets` | 无 | 新建/总 universe 数和边数；只能在封存后调用 |
| `get_shared_data_set` | `source_sql_id` | universe_id、size、有序完整 data_nodes、logical_reads、hex、cardinality |
| `get_effective_set` | `edge` | 同上，data_nodes/hex/cardinality 为该边当前有效集合 |
| `select_positions` | `universe` 或 `edge` 二选一，`selector` | 返回带 universe 的 Mask |
| `mask_op` | `op,a`；二元操作另有 `b`；contains 另有 `node` | 并/交/差返回 Mask；contains/cardinality/materialize 返回对应具名字段 |
| `remove_from_edge` | `edge`，`mask` 或 `selector` 二选一 | 仅清除位置，返回 removed_count、remaining_count |
| `effective_storage` | 无 | 当前图位图净载荷、各派生表当前图记录大小，以及全扩展表 heap/index/含 TOAST 总分配空间 |

结构化 selector 的精确格式：

```json
{"kind":"all"}
{"kind":"empty"}
{"kind":"table","table_id":12345}
{"kind":"rows","table_id":12345,"row_ids":[{"id":"A"}]}
{"kind":"columns","table_id":12345,"column_ids":["price","memory"]}
{"kind":"nodes","data_node_ids":[101,105]}
{"kind":"positions","positions":[0,7]}
```

`positions` 是严格校验的低层调试入口；节点 ID、universe ID 和位置必须是整数 JSON number。选择器和 Mask 拒绝未知字段。行键要求完整主键对象，字段和 JSON 值类型与注册元数据相符；不进行 SQL 类型强制转换或访问当前源表。合法未命中行返回空 Mask；未知表、未知列、不完整主键、越界位置、非本 universe 的 DataNode 均报错。行/列/节点列表可以重复；空列表返回空 Mask。JSONB 主键及其索引大小仍受 PostgreSQL B-tree 的键长限制，超限会显式报错并整体回滚，未采用哈希近似匹配。首版 universe 上限 N=1,000,000。

`mask_op.op` 为 `union`、`intersection`、`difference`、`contains`、`cardinality`、`materialize`。二元运算即使长度相同也禁止跨 universe。位运算、计数和物化选择在 C 内完成；行/列/节点匹配使用一次批量 SPI 查询定位 positions，不逐位发查询。物化按 position 扫描一次映射，返回数值有序 DataNode IDs。logical_reads 不参与位操作，始终独立保留。

```python
g.seal()
g.init_effective_sets()
u = g.shared_data_set(q1)["universe_id"]
rows = g.select(u, {"kind":"rows", "table_id":oid, "row_ids":[{"id":"B"}]})
cols = g.select(u, {"kind":"columns", "table_id":oid, "column_ids":["weight","brand"]})
g.remove_from_edge(edge1, mask=g.mask_op("union", rows, cols))
```

只保留 A 行的指定列时，先计算 `keep = rows(A) intersection columns(...)`，再删除 `all difference keep`。多表操作须先明确表作用域：`id != A` 使用 `table_mask difference rows(A)`，不对整个 universe 无条件取反。纯集合运算可产生全量 Mask，但持久操作始终是 `old AND NOT selector`，不能恢复已删除位。清空物理位不删除边或逻辑范围，也不修改 READ/OUTPUT/CONTROL/WRITE/READ_OWN_WRITE 和 G0 快照。旧版 get_edge_data_set/create_independent_data_set_view 仍返回原始 JSONB 值副本。

当前受控 read 每个 SQL 仅扫描一个表的单个 MVCC snapshot，所以生产入口不会在同一 universe 内产生同一行的多个可见版本，也不会产生多表 universe；位置表本身不对行列键做唯一约束，保留未来多版本、多表映射能力。当前测试使用真实的不同 SQL/版本验证来源和跨域限制，未虚构多版本生产 G0。所有语义选择仅为测试演示，不构成剪枝正确性证明、不生成 ERS、不参与原有提交协议。

### 验证与性能测量

```bash
export BRANCHLAB_G0_DSN='host=/path/to/socket port=55432 dbname=sets_test user=test_user'
# 仅用于刻意损坏存储、检查级联和新建升级测试库；生产调用仍使用普通角色。
export BRANCHLAB_G0_ADMIN_DSN='host=/path/to/socket port=55432 dbname=sets_test user=admin'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q
python3 -m examples.effective_data_sets

# 单独的新建 benchmark 数据库，只有本次 benchmark 的图。
python3 -m benchmarks.effective_data_sets --sizes 1000 10000 100000 \
  --edges 1 10 30 --repetitions 5 --compact-storage --output /tmp/sets_benchmark.json
```

benchmark 使用真正的服务端 JSONB 逐边复制/过滤对照，Python 不执行核心集合运算。初始化和剪除样本分别在事务中回滚，以确保每次样本起点一致；BEGIN/ROLLBACK 不计时。测量含 SPI、Unix socket 往返、编码解码；G0 建图和模型调用排除。仅建图阶段设置 `enable_seqscan=off` 偏向现有元数据索引，所有原语计时前 RESET，不改变读取语义或被测原语的执行计划配置。每项先 warm-up 一次，输出全部样本、median 与 nearest-rank p95；少量样本的 p95 仅供初步参考。行列定位的返回编码不同（hex 对 ID 数组），物化返回相同 JSON。

`--compact-storage` 只允许专用单图实验库，在计时结束后由管理员执行未计时的 VACUUM FULL，排除回滚样本和之前负载的死元组。空间包含 tuple、索引、TOAST 与固定页开销；当前图记录大小与关系级分配大小分开报告。原始 G0 JSONB 保留，因此本阶段会增加 G0+派生层空间；位图理论净载荷不能视为整库实测收益。完整结果、限制及提交基线见 `../docs/BranchLab_02_Implementation_Report.md`。

## 任务 03：C1 结构化规则与批量剪枝

任务 03 的 `pruning_rules.c` 复用任务 02 的 C dispatcher，当时没有改 SQL 对象或持久表，其 C1 接口可在 **1.1** catalog 下使用；后续任务 04 的 G1/ERS 接口要求 **1.2**。重新 `make`/`make install` 后使用新连接加载新库。旧库历史保留。

### 原生 API 与协议

所有操作仍通过 `branchlab_g0.call`，要求当前会话拥有已封存 G0。只接受下表列出的 payload 字段（另加 graph）：

| operation | 输入 | 返回 |
| --- | --- | --- |
| `get_pruning_context` | 无 | 注册表/完整主键及类型、保存的 SQL 结果与参数、LLM 实际输出及输入引用、实际写入与绑定来源、DATA_FLOW source/target 列表 |
| `compile_pruning_plan` | `plan` | rule_count、edge_count、每边 removal_mask/removal_count、summary.planned_removal_count；不改掩码 |
| `apply_pruning_plan` | `plan` | 重新验证/编译后，每边 removed_count/remaining_count、summary 及 changed_edge_count |

上下文不枚举全部物理 DataNode，不读取当前源表；完整 SQL/LLM 结果可通过节点引用解析。SQL 的 read_dependencies/write_set_ref 物理 ID 数组不发送给模型，写入实际值和绑定来源单独保留。数据可能敏感，只有显式构建上下文才返回；不自行写普通日志。

协议 v1 的 plan 必须恰好包含 `version:1` 与 `rules:[]`。每条规则要求正整数 `source_sql_id,target_llm_id,table_id`，以及至少一个 `remove_rows` 或 `remove_columns`：

```json
{"version":1,"rules":[{
  "source_sql_id":101,"target_llm_id":102,"table_id":20001,
  "remove_rows":{"mode":"except","row_ids":[{"id":"A"}]},
  "remove_columns":["id","weight","brand"]
}]}
```

示意 ID 必须替换为真实上下文中的 ID。`listed` 删除指定行，合法未知行为空匹配；`except` 删除**该表**内除指定行外的数据，每个保留键必须匹配原始 universe 的至少一个位置。`except` 不能为空。列数组删除指定表的列；空列数组/空 listed 允许 no-op。删除行与删除列取并集，同一边多个规则的结果也取并集。表必须属于源 SQL 的已记录逻辑范围或 universe，不能仅在图中注册。列/主键结构与 JSON 类型校验复用任务 02，匹配使用完整键，不查当前源表。

Plan 限制为服务端 JSONB 文本表示不超过 1 MiB、最多 256 条规则；每条 row_ids 最多 1024 项、remove_columns 最多 1600 项。拒绝未知字段、空 except、无删除字段、不合法类型/ID/作用域。协议不接受 edge/universe、DataNode 枚举、mask、SQL、自由文本谓词、范围、正则或代码。精细规则无法表达时保留依赖，不扩大语言。

真实 SQL→LLM DATA_FLOW 和其 source universe 必须已初始化，否则明确提示 `init_effective_sets`；不隐藏初始化工作。封存后的空 plan 可以在未初始化时成功返回零统计，未封存图仍拒绝。先在 C 内编译/校验全部规则、按边合并，再为每个目标边做一次单调清除更新；任一规则或运行时失败使整次 SQL 调用原子回滚。apply 不接受或信任 compile 返回的 mask，必须收到原 plan 并重新编译。

`removal_count` 是相对原始全集的待删位数；apply 的 `removed_count` 是相对当前掩码实际清掉的位。edge_count 为唯一目标边数，包含合法 no-op；changed_edge_count 只统计实际变化边。summary.remaining_count 仅累加本次目标边，不是 ERS。重复 apply 同一个计划幂等，不能恢复位。空物理集合仍保留边及 logical_reads；所有原 G0、源表、历史版本、实际输出和非 DATA_FLOW 依赖不变。

### 模型适配器与调用约定

```python
from branchlab.pruning import build_pruning_context, generate_pruning_plan

g.seal()
g.init_effective_sets()
ctx = build_pruning_context(g, actual_task_and_constraints)
plan = generate_pruning_plan(model_callable, ctx)
preview = g.compile_pruning_plan(plan)  # 只读
result = g.apply_pruning_plan(plan)     # 服务端重编译并原子更新
```

`build_pruning_context` 加入实际任务/约束与 v1 协议说明；默认完整上下文 UTF8 JSON 上限 1 MiB，超限失败，不静默截断。`generate_pruning_plan` 只调用一次注入 callable，接受 dict 或严格 JSON 文本；拒绝重复 JSON 键、NaN/Infinity、代码围栏及非 JSON 输出，不自动修复/重试/切换备选计划。输出结构/作用域由 C 权威校验。

便利函数 `generate_and_apply_pruning(graph,task,model)` 先生成、只读 compile 预检，再 apply。生成或预检失败不触发 apply；失败只保留之前状态，若已经剪过不能声称恢复全量。成功后同一个客户端实例只接受一轮模型计划，重放可显式 `apply_pruning_plan(the_same_plan)`。这个 guard 是客户端局部约定，**不是服务端持久版本管理**。所有业务调用方（包括重新创建客户端、直接使用原生 API）都必须使用同一轮生成且接受的计划，不能累积不同候选计划来做更激进剪枝。替代计划需要未来的新派生图/版本机制，本版没有重置或恢复接口。

模型 callable 是受信任的服务适配器，返回值是待验证数据。固定测试桩不等于真实模型语义质量评估；结构合法不证明语义正确。本阶段不生成完整 G1/ERS，不减少原始 READ 路径，不据掩码变化推断冲突减少或允许提交。

### 验证与轻量测量

```bash
# 使用新连接、1.1 实验库和前文普通角色/管理员 DSN。
python3 -m pytest tests/test_pruning_rules.py -q
python3 -m pytest -q
python3 -m examples.pruning_rules
python3 -m benchmarks.pruning_rules --sizes 100 1000 10000 \
  --edges 2 10 30 --repetitions 5 --output /tmp/pruning_benchmark.json
```

benchmark 的 N 包含主键列，K 是原图 DATA_FLOW 总边数；固定两条集合级规则只覆盖其中两边。分别记录上下文准备/完整 JSON 字节数、规则大小/条数、compile、apply（含重新验证编译）及每边实际删除量。一次 warm-up、五次正式样本；apply 在计时外 BEGIN/ROLLBACK，保证起始掩码一致。包含 C/SPI、验证、序列化与客户端往返；G0/集合初始化及模型桩调用另存耗时，释放不计时。没有模型 token 测量、真实模型成本或端到端加速结论，也未重复任务 02 的昂贵 100,000 项实验。详见 `../docs/BranchLab_03_Implementation_Report.md` 和完整原始样本 JSON。

## 任务 04：冻结 G1、ERS 与首跳路由（1.2）

`core_graph.c` 从封存 G0 和全部已初始化的 DATA_FLOW 掩码构建不可变 G1 投影。新增 `core_graphs` 每图一行，保存 canonical internal_sql_ids、数值排序去重的 ERS 物理 ID 数组、按 SQL 完整分组的逻辑依赖、独立写关系与统计。其存在就是 finalization 标记，不另建计划版本管理。不为每个有效数据项/消费者复制持久边；G1 重用不可变 G0、位置索引和已冻结的掩码。

### 运行时声明与传播语义

```python
g.seal()
g.init_effective_sets()
g.apply_pruning_plan(one_accepted_plan)
g.build_core_graph(internal_sql_ids=[q1, q2])
ers = g.effective_read_set()
routes = g.affected_routes(historical_data_node_ids)
```

`internal_sql_ids` **由受控运行时声明，不能从模型输出接收**：这些是只读、任务内部的暂定结果，所有消费者通过已记录 DATA_FLOW 使用，没有未追踪的外部结果或其他原始读值义务。结构验证要求当前图 SQL、没有 WRITE/非空写集、至少一个 DATA_FLOW、全部有效集合已初始化、没有任何其他出边（含 READ_OWN_WRITE）。结构校验不能证明声明真实性；未知用途不得声明。默认省略/空列表保留所有直接读义务。

- `MASKED_DATA_FLOW`：只有变化 DataNode 的有效位为 1，才返回 `(d,via_sql=Q,target=L,edge_id=DATA_FLOW)`。via_sql 只是历史/重执行上下文，不表示 Q 立即失效。
- `REQUIRED_READ`：未声明的 SQL 保留全部 `(d,via_sql=Q,target=Q,edge_id=原READ)` 直达路由；同时仍可有它自己的 masked consumer 路由。无消费者、直接输出/未知用途及写 SQL 的预读都保守保留。
- `LOGICAL_READ`：按 SQL 保存完整原始范围/存在性/约束数组；逻辑变化的候选首跳保守包含该 SQL 及引用它的 DATA_FLOW 消费者，不看物理位图。
- `OUTPUT/CONTROL/READ_OWN_WRITE`：原端点、类型及边 ID 保留为执行依赖，不当成外部读版本根。`WRITE` 单独保存生产 SQL/数据节点；未读写节点不会自动加入 ERS。

**不要沿 G0 READ 无条件广播到 SQL 的所有消费者。权威物理首跳接口是 get_affected_routes。** 它只返回首跳；L1 输出将来失效时可能继续影响 L2，这是不同事件和未来调度问题。空 ERS 仍可能有逻辑依赖，不能称无冲突。

### API 与压缩表示

所有操作复用原 graph 所有权及行锁，graph 必填；未知字段拒绝：

| operation | 输入字段 | 输出 |
| --- | --- | --- |
| `build_core_graph` | `internal_sql_ids` 可省略（默认 []） | built/frozen、canonical 声明及 stats；相同声明返回相同结果，不同声明拒绝 |
| `get_core_graph` | 无 | 节点 ID 引用、masked_data_flow、required_read、logical_reads、writes、execution_edges、stats |
| `get_effective_read_set` | 无 | physical_data_nodes、logical_reads、write_nodes、writes、self_produced_reads、stats |
| `get_affected_routes` | `data_node_ids` | 每条首跳的 data_node_id/via_sql_id/target_id/edge_id/route_type/producer_sql_id |
| `get_logical_routes` | `sql_node_ids` | 按 SQL 的完整依赖和 LOGICAL_READ_SQL/LOGICAL_DATA_FLOW 候选路由 |

查询要求已 build。输入为最多 100000 个正整数 JSON ID，去重；空列表合法，未知/非 Data 或非 SQL/跨图 ID 拒绝。物理路由按 `(edge_id,data_node_id)` 排序，逻辑组按 SQL ID、消费者按 edge ID 排序。只接收已知历史节点 ID，不接受新版本或当前值，不做冲突检测。

G1 的 masked_data_flow 是按原边压缩的描述，携带 universe_id/size/hex/logical_reads；required_read 是按 SQL 的原始读记录引用及 read_edge_count，解析实际直达路由应使用权威 API，不能把所有原 READ 重接到 masked 源 SQL。logical_reads 字段就是 LOGICAL_READ 分组，writes 就是独立 WRITE 关系。SQL/LLM/有效读写 DataNode 均复用原 ID；值、主键、行级版本和 producer 通过已有 `get_node/get_execution_record` 查询。剪除的数据仍可通过 G0 历史接口访问。

构建前校验原 SQL 读写记录与 READ/WRITE 边、边端点类型、生产者/自读写来源、源/边/universe 集合一致性以及位置连续性、排序和元数据。每个 universe 先做掩码并集，只物化一次；跨 universe 按 DataNode ID 合并，再并入 REQUIRED_READ，不能直接跨域 OR。ERS 按 ID 去重，不按逻辑键合并不同版本。自身写入且被有效读取的数据保留 producer，未解释为可直接做外部版本验证。

首次 build 在一个事务中发布一行 finalization/ERS。所有 init_effective_sets/remove_from_edge/apply_pruning_plan 入口（包括内部 C dispatcher、空/no-op）在服务端拒绝修改已冻结掩码；只读 compile、查询和纯位图运算继续可用。build/freeze/ERS 随事务或子事务回滚；跨 COMMIT 同会话保留，release 级联删除。没有恢复或替换现有 G1 的接口。旧的候选计划累积问题不在此解决，freeze 不提供计划来源审计或语义正确性证明。

统计分别给出 original_read_edge_count、original_distinct_read_node_count、data_flow_edge_count、effective_data_flow_data_reference_count、required_read_edge_count、ers_physical_node_count、logical_dependency_count、write_edge_count/distinct_write_node_count。required_read_sql_count 是所有未声明 SQL 的读取义务引用数，包含预读为空的写 SQL，不等于非空直达路径数；实际路径数看 required_read_edge_count。不同分母不得混算，也不等于冲突率或事务成功率。

### 实验复现

```bash
# 使用新建 1.2 UTF8 实验库（保留旧库）以及普通角色/管理员 DSN。
python3 -m pytest tests/test_core_graph.py -q
python3 -m pytest -q
python3 -m examples.core_graph
python3 -m benchmarks.core_graph --sizes 100 1000 10000 --edges 2 10 30 \
  --repetitions 5 --include-contrasts --output /tmp/core_graph_benchmark.json
```

benchmark 将首次 G1 build 放在回滚事务中采样，保证每次都重建，不拿幂等查询作首次构建。冻结提交后才测命中/未命中/多边/批量路由，不再改掩码；覆盖率不足时“无 masked 命中”的节点仍可能走 REQUIRED_READ。各阶段、候选数/route 数/ERS 数、live tuple 大小与关系级空间增量独立记录。计时含 SPI/验证/序列化/往返，G0 为单次实际观测，其他操作一次 warm-up+五个正式样本；小样本与统计信息/死元组/执行计划等影响不能被当作纯算法成本或普遍加速。没有真实冲突/失效调度实验。详见 `../docs/BranchLab_04_Implementation_Report.md` 与原始测量 JSON。

## 任务 05：原生语义验证节点（SVN，扩展 1.3）

SVN 是独立的 C2 基础定义，不混入 G0，不改变 G1、ERS、mask 或业务表。只有已封存 G0、已冻结 G1 的拥有者会话可调用，复用 graph 行锁及登录角色/PID/backend_start 校验。TRUE 表示某个固定历史绑定的谓词对某帧为真，没有提交或路径门控效力。

| operation | graph 以外的字段 | 返回 |
| --- | --- | --- |
| `get_semantic_context` | 无 | execution、g1_summary、binding_candidates |
| `compile_semantic_plan` | plan | version、rule_count、规范化 rules；不写任何 SVN |
| `install_semantic_nodes` | plan | installed、rule_count、带 svn_id 的 nodes |
| `get_semantic_nodes` | 无 | 同上；未安装时 installed=false |
| `evaluate_semantic_node` | svn_id、mode；supplied 必须附 values | svn_id、rule_id、input_source、result、reason |

模型协议详见任务 05 规范及 `examples/semantic_nodes.py`。规则只接收 rule_id/protected_result/bindings/predicate；binding 只接收 name/source_sql_id/table_id/row_id/column_id。模型不得提供内部 DataNode、版本、route、mask、SVN ID、SQL 或 graph。使用全部声明变量，禁止同规则的重复名字/同一路由别名，允许跨规则重叠。名称为 1–64 字符的 ASCII 标识符；首字符为字母或下划线。

上下文只读取保存的 SQL/LLM/写入、注册 schema 与冻结 G1。候选按有效 DATA_FLOW 位置生成，含逻辑位置、源 SQL、目标 LLM、原类型 OID、历史数值字符串、自产/多版本/支持类型标志，不枚举 DataNode ID。缺失数值以 null 表示，编译器独立拒绝不支持的位置。C 上下文和 Python 加入任务/协议后的上下文均有 1 MiB 上限，超限报错，无截断、重新读源表或推测补值。历史执行记录仍含原始返回值；精确数值绑定使用 C 中的历史 JSONB Numeric 与候选十进制字符串。

绑定必须在源 SQL 的 universe 中恰好命中一个历史位置，完整主键/列/表类型使用注册元数据验证；目标边冻结 mask 为 1，且权威 `get_affected_routes` 返回对应 MASKED_DATA_FLOW。保存确切 data_node_id、historical_version_ref、type_oid、historical_value、route_ref。不同 SQL 的同一逻辑键可绑定不同真实版本，不能合并为最新值。拒绝自产数据、仅有 REQUIRED_READ 的项、被剪项、NULL 和不支持的类型。一个历史输入帧不保证来自同一实际数据库快照。

AST 为封闭形状 ref、const(type=numeric,value=十进制字符串)、op/args；add/sub 为数值，le/lt/ge/gt/eq/ne 为比较，and/or 二元、not 一元。严格检查字段、arity、类型和所有分支，根必须 Bool。每计划最多 256 规则、每规则 32 绑定、AST 深度 16（根为 1）及节点数 256；序列化 JSONB 计划最多 1 MiB。仅支持 OID 21/23/20/1700 的有限 exact numeric，拒绝 float4/float8 和域等其他 OID。常量及 supplied 值符合 `-?[0-9]+(\.[0-9]+)?`，数字总数≤128、scale≤32，拒绝指数、空白、+、NaN/Infinity。C 使用 PostgreSQL Numeric 输入、加减及比较，不转 double，不执行表达式 SQL。中间结果也受数字/scale 上限约束。

整数绑定接受 `1.00` 等规范化后为整数的值，仍检查原 smallint/int/bigint 范围。numeric typmod 不由外部实验帧模拟；未来可信读取器应负责实际列版本和一致快照。JSONB 本身已经规范化数值 ID 的部分写法；JSON 文本重复键只能在转 JSONB 前由严格客户端解析器拒绝。

每图 semantic_plans 一行保存精确 JSONB 计划和安装标记，semantic_nodes 按 `(graph,svn_id)` 保存系统解析定义；外键级联、PUBLIC 无表权限。全部规则先独立编译且历史求值 TRUE，才原子写入。空计划也安装标记；同 JSONB 计划重复安装幂等、ID 稳定，不同计划拒绝；规则/绑定/args 数组顺序影响身份。svn_id 按规则顺序从 1 分配，是与 G0 分离的命名空间。install 总是独立重编译，不接收客户端编译结果；事务/子事务失败撤销标记和所有节点，跨 COMMIT 同会话保留，release 级联删除。

```python
from branchlab.semantic import generate_and_install_semantic_nodes
result = generate_and_install_semantic_nodes(g, actual_task, injected_model)
historical = g.evaluate_semantic_node(1)
supplied = g.evaluate_semantic_node(1, mode="supplied", values={
    "price": {"type": "numeric", "value": "9000"},
})
```

模型适配器只调用一次，复用严格 JSON 解析（重复键、NaN、代码围栏及非法根拒绝），无重试、自动修复或隐式 fallback。原生编译器拒绝未知规则字段。supplied 模式必须明确提供 values 对象，拒绝额外变量/字段；不持久保存帧或求值状态。任一引用输入缺失、NULL、类型不支持、非法十进制或越界返回 UNKNOWN，即使 OR 另一侧为真；所有输入都检查，绝不从历史补齐。标量代替 typed 对象、未知 SVN/mode、越权属于调用错误。系统错误（取消/OOM/SPI）正常中止事务，没有 catch-all 转 UNKNOWN。

reason 包括 predicate_true/predicate_false、missing_input、null_input、missing_value_field、unsupported_input_type、invalid_decimal_type、invalid_decimal、input_out_of_range、intermediate_out_of_range。历史模式读保存的绑定值；supplied 仅是显式实验输入。固定 A/X 的绑定不会随 LLM 选择变化而重绑，OUTPUT/CONTROL/LOGICAL_READ/REQUIRED_READ 等原路径全部保留，任务 06 才定义 G2。

```bash
# WSL，独立 UTF8 1.3 库，普通角色及管理员故障注入 DSN；旧原型也需要 TASK_DSN。
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q
python3 -m examples.semantic_nodes
python3 -m examples.grouped_cleaning
python3 -m benchmarks.semantic_nodes --repetitions 5 --output /tmp/semantic_nodes_benchmark.json
```

benchmark 独立记录 G0/G1 单次准备、模型桩、context、compile/bind、回滚后的首次 install、historical/supplied 单节点求值；深度 2/8/16、绑定 1/4/16/32、规则 1/8/32/256。除 setup 外一次 warm-up + 五次样本，含序列化/SPI/客户端往返，原始 median/p95 见任务 05 报告和 JSON。这些计时不是纯 AST 指令成本，也不表示冲突率或提交率变化。

## 任务 06：G2 稀疏覆盖与合取门控（扩展 1.4）

G2 是冻结 G1 上的独立、不可变覆盖层，要求已安装任务 05 计划（空计划与未安装区分）。不再调用模型，不重新求值历史谓词，不改 G0/G1、SVN、ERS、WS、mask 或业务表。所有入口仍验证图会话身份并持有 graph 行锁。

| operation | graph 以外的字段 | 结果 |
| --- | --- | --- |
| `build_semantic_graph` | 无 | graph/built/frozen/stats；重复 build 幂等 |
| `get_semantic_graph` | 无 | 压缩 G2 描述、coverage、svn_refs、继承依赖及统计 |
| `get_semantic_affected_routes` | data_node_ids | direct_routes、guarded_routes、affected_svn_ids |
| `get_affected_semantic_nodes` | data_node_ids | 去重 SVN 数组，含 svn_id/rule_id/protected_result_id/完整历史 bindings |
| `resolve_semantic_gates` | data_node_ids、validation_results | 原路由分区、逐路径门控、保守目标分类及实验来源标志 |

只允许 build 入口创建 G2；所有查询要求已构建。data_node_ids 与 G1 完全相同：最多 100000 个正整数 JSON 历史 DataNode ID，空输入合法、重复去重，未知/非 Data/跨图拒绝。已剪且无其他读取义务的数据可返回空物理路由；逻辑依赖仍独立保留。

`semantic_graphs` 每图一行 marker/stats，外键依赖 semantic_plans。`semantic_route_coverage` 只保存 Covered 的 `(graph,data_node_id,via_sql_id,edge_id,target_id,svn_id)`；主键 `(graph,data_node_id,edge_id,svn_id)` 同时提供数据→SVN 反向索引，另建 `(graph,svn_id)` 索引。SVN 和历史端点都有图内外键；端点外键使用级联删除，避免 release 时多层级联先后顺序阻塞清理。edge 的完整类型和端点由服务端对照权威 G1 校验。PUBLIC 无表权限。没有持久物化全量 N×K 的 Residual 路由。

首次 build 按 svn_id 顺序读取定义一次，批量验证计划/定义对应、图内 LLM、所有绑定的真实历史 DataNode/版本/值/注册类型及精确 covered_routes；拒绝空/重复/不完整覆盖和非 TRUE 历史标记。一次调用 G1 权威物理路由验证相关数据（SVN 协议上限至多 8192 个绑定，低于既有 100000 输入限额），在 C 按 edge/data 排序合并；不按每个绑定重复扫描整个 G1。全部验证完成后同一事务发布 marker 和批量 coverage。失败及事务/SAVEPOINT 回滚撤销全部写入，跨 COMMIT 同会话保留，release 级联删除。

对于每条原路径 `r=(data_node_id,via_sql_id,edge_id,target_id,route_type)`，有覆盖的 MASKED_DATA_FLOW 仅返回一次 guarded route：`{"route": 原G1路由, "required_svn_ids": [升序去重ID]}`，绝不同时返回为 direct。其他路径原样放入 direct_routes，包括 REQUIRED_READ 和 producer_sql_id。一个 SVN 多个输入只有一个本体和一个逻辑条件输出关系；其路径映射可有多条。跨规则重叠保留全部 memberships，distinct covered route 只计一次。affected_svn_ids 为所有本次 guarded memberships 的并集，按 SVN ID 去重；反向查询返回该 SVN 的全部输入，不只返回变化的那个绑定。

路由查询一次 G1 批量查询加一次覆盖索引查询，在 C 线性合并排序结果；反向查询复用 G1 的 ID 类型/存在性校验后直接查稀疏索引，不物化 G1 路由。所有路由按 edge_id/data_node_id，规则按 svn_id 排序。G2 描述中的 `g1_provenance_only` 仅为来源和冻结掩码引用，不能当作 G2 直接路由；`residual_representation` 明确说明 G1 路由减去稀疏覆盖的解释。

G1 旧 `get_affected_routes/get_logical_routes/get_core_graph` 保持原语义。**C2 生效后的未来 C3 必须使用 G2 物理路由入口，不能混用旧 G1 直接路由传播失效。** `inherited_dependencies` 逐项保留 G1 的 logical_reads/writes/execution_edges/required_read；逻辑范围/存在性/插入约束和 OUTPUT/CONTROL/READ_OWN_WRITE/WRITE 仍需 C3 独立处理。via_sql_id 是原路径上下文，不能据此恢复 READ 广播或自动使 SQL 失效。ERS_phys/ERS_logical/WS 与 G1 相同。

门控输入 `validation_results=[{"svn_id":1,"result":"TRUE"}, ...]` 必须是数组（≤256），仅接受本次受影响的本图 SVN 及 TRUE/FALSE/UNKNOWN，拒绝重复/无关/非法 ID、状态和字段。缺失结果是 UNCHECKED，不从历史 TRUE 补齐。逐 guarded 路径按以下优先级给出 gate_state：

| 条件 | gate_state |
| --- | --- |
| 任一必要规则 FALSE | OPEN_FALSE |
| 否则任一 UNKNOWN | OPEN_UNKNOWN |
| 否则任一未提供 | PENDING |
| 全部 TRUE | BLOCKED |

无覆盖的 residual 始终直接保留，不用空合取将其阻断。每个 guarded 输出 rule_results，缺失结果明确为 UNCHECKED。目标分类数组互斥且升序：至少一条 direct/open 路径进入 `unblocked_target_ids`；否则至少一条 PENDING 进入 `pending_target_ids`；仅本次该目标所有相关物理路径都 BLOCKED 才进入 `blocked_physical_target_ids`。这些均不是全局有效性判断，不包含逻辑、写冲突或其他执行依赖。输出始终有 `input_source: supplied_results`、`authoritative_for_commit: false`。

```python
g.build_semantic_graph()
routing = g.semantic_affected_routes(changed_historical_ids)
svns = g.affected_semantic_nodes(changed_historical_ids)
# 实验帧：先为每个受影响 SVN 显式提供完整输入，结果只用于演示纯门控。
ev = g.evaluate_semantic_node(1, mode="supplied", values={
    "price": {"type": "numeric", "value": "9000"}})
gates = g.resolve_semantic_gates(changed_historical_ids,
    [{"svn_id": ev["svn_id"], "result": ev["result"]}])
```

门控入口不调用 evaluator、不读当前源表、不缓存/更新状态，不证明各结果属于同一轮或一致快照。未来 C3 需聚合所有变化、为每个 SVN 从一致快照获取全部输入、每轮最多求值一次，并独立处理逻辑及执行依赖。旧 A/X 固定绑定不会随 L1 重选 B 自动重绑。

```bash
# WSL，独立 UTF8 1.4 库；设置普通角色 G0/TASK DSN 与管理员故障注入 DSN。
python3 -m pytest tests/test_semantic_graph.py -q
python3 -m pytest -q
python3 -m examples.semantic_graph
python3 -m examples.grouped_cleaning
python3 -m benchmarks.semantic_graph --repetitions 5 --output /tmp/semantic_graph_benchmark.json
```

benchmark 选择 N=100/1000、K=2/10/30、SVN=0/1/8/32/256、1/2/4 绑定和重叠/分散覆盖组合。G0/G1/SVN 准备单独记录；首次 G2 build 每样本回滚，正式 build 后对同图同输入测 G1/G2 路由、反向索引及纯门控。每项 1 warm-up+5 样本，保存 median/p95/raw、路径统计、覆盖行 live tuple 大小及表/索引关系分配；分配值包含回滚死元组/旧案例空页，不能当作当前图精确空间。没有吞吐/真实并发/提交率对照。

## 任务 07：真实变化检测与增量语义验证（扩展 1.5）

`validate_conflicts` 只接收 `{graph}`，拒绝 values/data_node_ids/validation_results/snapshot 等外部证据。要求当前图所属后端、封存 G0、冻结 G1、已安装 SVN plan（空合法）、**已提交 G2**，并显式开始 **READ WRITE REPEATABLE READ** 物理事务。拒绝 RC、Serializable、READ ONLY、隐式单语句事务和本事务/SAVEPOINT 内尚未提交的 G2。图行锁仍由原 dispatcher 持有。

```python
# 可信运行时显式管理物理事务，不能自动提交用户已有事务。
g.build_semantic_graph()
db.commit()  # 原 G0 的实际写入也按原语义提交，不是私有写集。
# 另一连接真实提交并发 UPDATE/INSERT/DELETE。
db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
try:
    report = g.validate_conflicts()
finally:
    db.execute("ROLLBACK")  # 只读报告也可 COMMIT；下一轮必须另开新事务。
```

Python wrapper 只调用服务端，不自行开事务/提交/采集业务值。调用方负责新事务且无业务 DML；服务端不能证明它是第一条语句，也不声称快照全局最新。已固定 RR snapshot 后发生的外部提交在本轮不可见，下一轮新事务可见。返回服务端 UUID validation_id 和 `pg_current_snapshot()`，snapshot 字符串不是唯一轮次 ID；不跨调用缓存 TRUE。

当前观察帧在本轮 SPI/PG memory 中生成，不新增持久表。按 OID 顺序锁所有相关注册源表 ACCESS SHARE，复用受控关系校验和 session_user 权限切换；检查实际 OID、PK、schema signature、普通表/类型/opclass/触发器/RLS/规则/继承/FK 支持范围及 SELECT 权限。为避免早已固定的 RR 隐藏后续 DDL，**仅 catalog 校验**显式使用 latest snapshot；持有表锁后校验，所有业务行仍通过 read-only SPI 使用原 RR transaction snapshot。DROP/重建/模式变更/权限撤销直接拒绝本轮，不转成空结果。取消/OOM/SPI 错误正常失败。

每张相关源表批量全可见行扫描一次（≤10000 行，超限拒绝），生成完整 PK、整行 JSONB 与真实 `relfilenode:xmin:ctid`；随后物理比较、所有 SVN 输入和逻辑 membership 均读取同一临时帧，不再次扫描源关系。原始 READ 根最多 100000 个 distinct DataNode；帧/物理中间观察/最终报告各有 64 MiB 文本大小上限，超限报错，无截断。

PK 支持 smallint/int/bigint/numeric/bool/text/varchar 的非 NULL、可可靠 JSONB 表示值，文本要求 deterministic collation；当前帧的非有限 numeric PK 或键歧义拒绝，无法找到的历史键进入缺行义务。列比较支持同组 OID 21/23/20/1700/16/25/1043，JSONB 结构/精确 Numeric 比较，不转 double；NULL 与非 NULL 明确不同，两个 NULL 相等。float、时间、其他类型及非有限 numeric 列保守记为不可验证，即使 token 未变。版本 token 只是受控历史观察标识，非永久全局或列版本；token 相同但值不一致、版本格式异常进入不可验证。

物理根来自 G0 原始 READ，不从 ERS 起步、不把 WRITE-only 当读根。历史 DataNode 按 ID 去重，保留每个历史行版本与所有 SQL 引用；同一当前 PK 只观察一次，与多个历史版本分别比较：

- version_changes：按 `(table,row_id,historical_version_ref)` 分组，含历史/当前 token、DataNode/SQL refs 和 token_changed；缺行/不可验证也保留诊断。
- changed_data_node_ids：所有可比较且当前列值不同的外部读项，包括已剪项。同值 UPDATE 或只改其他列只留下版本证据。
- unverifiable_data_node_ids：缺行、不可靠类型/值、版本身份异常；原因见 unverifiable_observations，不默认相等。
- effective_changed / effective_unverifiable：各自与 ERS_phys 相交；pruned_changed 为变化减 ERS。trigger_ids 为两个有效集合的并集。
- own_read_obligations：有效自产读保持未解决，不作为外部无冲突；write_obligations 单独保留原 SQL 写集/范围/约束，实际 G0 INSERT 不解释为私有写集。

使用 G2 反向索引定位本轮唯一 SVN union，只求值命中的规则；不扫全部 SVN，也不沿旧 G1 READ 广播。每个 SVN 的**所有**绑定都由当前帧提供（含未变输入、跨 SQL/universe），经任务 05 Numeric/type/bounds 检查原生求值一次。缺行/不可靠绑定传入 UNKNOWN，不历史回填；独立 effective_unverifiable 义务不会被目标 blocked 消除。semantic_results 含 result/reason/evaluator_reason 及逐绑定历史/当前版本、状态、原因、当前值；没有本轮求值的规则只计 not_evaluated_svn_count，不冒充 TRUE。

逻辑检查抽取并复用 G0 原安全匹配表达式：JSONB containment filter、numeric type guard、eq/lt/le/gt/ge 的原比较语义；不执行保存的 statement，自由 SQL 不受支持。历史 matching PK 来自真实 result_ref，当前 matching PK 来自同一帧。逐 `(sql_id,logical_dependency_index)` 返回 added_keys/removed_keys 和 MEMBERSHIP_CHANGED/UNCHANGED，并保留变更/未解决 SQL 的原逻辑首跳。未参与匹配的列变化不伪造范围变更；空查询新匹配行也能检出。未知类型或依赖为 UNVERIFIABLE。实际 INSERT 的两个逻辑记录均为 UNRESOLVED_WRITE_DEPENDENCY，不能拿其插入 result_ref 当历史范围结果或把自己的插入当外部 phantom。

native evaluator 的本轮结果交给 G2 同一合取门控，全部命中 SVN 完成 TRUE/FALSE/UNKNOWN，没有人为 PENDING。physical_routes 使用 `input_source: native_results_this_validation`；旧任务 05 supplied/historical、任务 06 supplied_results API 的实验语义不变。真实外层报告为 `input_source: current_database_snapshot`、`snapshot_scope: repeatable_read_transaction`、`authoritative_for_commit: false`。blocked_physical_target_ids 只涉及本次物理首跳，不抵消逻辑、自产、写或其他执行依赖，不是节点/事务全局有效性。

报告另含 stats、timings_ms、logical_routes、execution_dependencies。统计分开不同历史行版本、DataNode、当前行、ERS、DeltaV/DeltaC/U、有效/剪掉变化、唯一 SVN 与三态、路径与门控状态、逻辑 membership/未解决及写数据项数。write_obligation_count 统计原 WS 数据项数，write_obligations 数组按写 SQL 给出。报告不持久化，不返回 commit_allowed/transaction_valid/repair_done，不修改原图/ERS/mask/SVN/G2/历史绑定/业务数据。

```bash
# WSL，独立 UTF8 1.5 库；普通角色 G0/TASK DSN 与管理员故障/升级 DSN。
python3 -m pytest tests/test_conflict_validation.py -q
python3 -m pytest -q
python3 -m examples.conflict_validation
python3 -m examples.grouped_cleaning
python3 -m benchmarks.conflict_validation --repetitions 5 --output /tmp/conflict_validation_benchmark.json
```

真实订单示例每场景独立建图，第二连接提交修改，原后端开启新 RR 验证；仍保留 Q3 已实际写入造成的未解决写/逻辑义务。benchmark 选择 N=100/1000、K=2/10/30、SVN=0/8/32、1/2 输入、不同 C1 有效比例和 none/pruned/core/two-input/high-change/range-insert/NULL 场景，每项一次 warm-up+五个新 RR 轮次。客户端计时含调用/传输/JSON 解码，排除 BEGIN/ROLLBACK；native 分阶段记录帧/物理/ERS+版本证据/反向定位/完整求值/门控/逻辑检查。native_stages_ms 截止最终报告装配之前，不能冒充全部服务端时间或纯 AST 成本。setup 与外部更新另记单次观测。未做全量 SVN、传统 OCC 吞吐或真实模型质量对照；这些报告不提供提交授权。

## 任务 08：条件化失效传播与依赖前沿（扩展 1.6）

新增 `propagate_invalidations`，仅接收 graph；Python 同名方法只传参。调用方仍先提交 G2，再在原后端显式开启 READ WRITE RR。服务端同一调用内恰好执行一次任务 07 bl_validate_conflicts，再消费其真实报告；不能传入 report/validation_id/状态/节点/快照/修复列表/supplied 结果。RR、owner/PID/backend_start、源表权限/DDL/隔离/已提交 G2/SAVEPOINT 防护全部继承，不替调用方 COMMIT/ROLLBACK。只用本轮临时状态，无持久表或跨轮复用。

```python
db.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
try:
    result = g.propagate_invalidations()
finally:
    db.execute("ROLLBACK")
```

返回同一次 validation_id/snapshot、完整 validation_report，保留 DeltaV/U、所有门控/逻辑与写/自产义务；input_source=current_database_snapshot，authoritative_for_commit=false。SQL/LLM 执行实例初始 VALID，优先级 INVALID > PENDING > VALID；Data/SVN 不获得执行状态。

| 本轮证据 | 种子 |
| --- | --- |
| G2 residual/direct（含 REQUIRED_READ） | target INVALID；DIRECT_PHYSICAL 或 UNVERIFIABLE_PHYSICAL |
| guarded OPEN_FALSE / OPEN_UNKNOWN | target INVALID，保留 gate/规则/精确路径；UNKNOWN 不称为谓词已证伪 |
| guarded BLOCKED | 仅保留通过引用，不清除任何其他原因；有效 U 被 BLOCKED 则拒绝 |
| guarded PENDING | target 至少 PENDING，不伪造 TRUE；正常完整任务 07 不产生此分支 |
| 非写 MEMBERSHIP_CHANGED / UNVERIFIABLE | 源 SQL INVALID，沿其真实结果依赖使消费者至少 PENDING |
| UNRESOLVED_WRITE_DEPENDENCY / own / write 义务 | 独立保留，不单凭存在义务产生状态种子 |

对照一次 G2 权威路由检查本轮 direct/guarded 分区、SVN 覆盖身份以及每个 effective trigger 至少有真实路径；不恢复 G1 READ 广播。via_sql 只是来源上下文，开放 A.price→L1 不自动让 Q1 INVALID；若 Q1 另有 REQUIRED_READ 或逻辑变化才独立触发。逻辑检查逐条对照 frozen dependency 与 LOGICAL_READ_SQL/LOGICAL_DATA_FLOW 身份，未解决写逻辑路由不当作种子。

执行 DAG 批量加载 G0 SQL/LLM、OUTPUT、CONTROL、所有 DATA_FLOW（包括全零物理 mask）。逻辑结果依赖复用同一 DATA_FLOW，不重复建边。当前受控 logical_reads 引用自己的 SQL；未知的跨 SQL 逻辑来源映射保守拒绝，不推测拓扑。

**任务规范的 READ_OWN_WRITE 端点描述与基线有差异：实际 G0 是 producer SQL→reader SQL。** 原 Data→SQL 读是 READ。保留原表示，按每个自产 DataNode 的 producer、WRITE、READ 和 SQL→SQL READ_OWN_WRITE 精确核验并投影，保留 data/write/read/raw edge IDs。即使 mask 全零仍保留 RAW 执行义务。对有效自产 G2 路由另投影 producer→实际 LLM/SQL consumer，分别标记 OWN_G2_MASKED_DATA_FLOW/OWN_G2_REQUIRED_READ，不广播到同表其他 SQL。自产固定 SVN 覆盖不受支持，若发现则拒绝。

所有执行端点须图内、类型正确、ID 为正且 src ID < dst ID（受控 G0 的实际时间顺序），否则拒绝整轮，包括环。按 node ID 排序后即为经验证的 topo order。用 ID 哈希、源邻接和 unique `(src,dst)` 对传播；多种边/自产 witness 保留各 provenance，阻塞父节点去重。每个 non-VALID 源仅把后继提升到 PENDING，后继自身 INVALID 不降级；固定 SVN 的 TRUE 不门控 OUTPUT/CONTROL/DATA_FLOW 等执行结果不确定性。

node_states 按 node ID 返回 kind/event/state、direct_reasons、pending_reasons、blocked_by_predecessor_ids、blocked_physical_evidence_refs。direct 原因带稳定 data/via/edge/target/gate/SVN 或 SQL/逻辑 index 身份，并指向 validation_report；pending 原因只引用直接前驱状态和 execution_dependencies 下的 dependency_index/ref，以及具体 logical_check_refs。不会存储全部祖先路径。

invalid_node_ids / pending_node_ids / valid_node_ids 完整互斥；ready_invalid_node_ids 是无 non-VALID 执行前驱的 Invalid，其他 Invalid 在 blocked_invalid_node_ids。Pending 不进就绪集合；pending_without_execution_predecessor_ids 单列自身门控待定等情况。repair_candidates 按已验证 node ID topo 次序提供 Invalid 与阻塞父 ID，`frontier_semantics=dependency_order_only`，不授权业务执行，也不因就绪忽略自身未决义务。

unresolved_obligations.own_reads/writes 是 `{evidence_ref,count}`，分别解析到完整 validation_report 下的数组；logical 列出 UNRESOLVED_WRITE_DEPENDENCY/UNVERIFIABLE 的 check_index/status/evidence_ref。计数非零、全节点 VALID 或候选为空，都不能推出可提交。

同一可信种子和 DAG 另计算 eager_closure_node_ids，仅 INVALID 直接种子和全部后继进入 eager 立即失效闭包；Pending-only gate seeds 明确排除并单独统计。此为无条件图策略对照，不是 OCC/2PL、实际重执行次数或 LLM 节省数。私有 SQL-free C walk 与生产调用共用，单测覆盖无法由完整 task07 正常产生的 Pending-only seed；没有对外测试注入 API。

传播 walk O(V+E)，每 unique pair 最多处理一次，每 provenance reason 至多记录一次；哈希/排序/元数据与序列化成本另计。显式上限：100000 执行节点、100000 投影依赖、组合报告≤64 MiB，超限报错不截断。memory_context_allocated_bytes_at_assembly 是含任务 07 临时内存的 SPI context 分配观测，不是 peak/RSS。timings_ms 分别记录 validation、DAG/拓扑、种子验证、条件传播+eager、候选装配；native_stages_ms 不含最后外层 JSON 格式化/传输。

```bash
python3 -m pytest tests/test_invalidation_propagation.py -q
python3 -m pytest -q
python3 -m examples.invalidation_propagation
python3 -m examples.grouped_cleaning
python3 -m benchmarks.invalidation_propagation --repetitions 5 --output /tmp/invalidation_propagation_benchmark.json
```

15 个独立真实订单轮次包括过滤与未过滤 Q1：S3 TRUE 仍不能清除 L1→L2 OUTPUT 的 Pending；L2 独立失败保持 INVALID 且受 L1/Q2 阻塞。另测真实新成员、空 mask、自产链和随机 DAG。benchmark 选择链/分支/菱形/随机、32–512 LLM、不同根/覆盖比例；一 warm-up+五个新 RR 样本，保留客户端/阶段/报告大小/内存及状态对照。没有重执行、动态重绑、暂存写集、版本修复或最终提交协议；任务 09 执行业务写前须先引入真正暂存写集，不能重放当前已真实执行的 INSERT。

## 任务 09A：私有 INSERT 暂存环境（扩展 1.7）

```python
g = PhysicalGraph(db, "private-order", staged=True)
g.register("public.orders")
w = g.stage_insert("Q3", "public.orders", {
    "id": 1001, "server_id": "A", "logistics_id": "X"})
q = g.read("Q4", "public.orders", filter={"id": 1001})
assert g.record(q)["result_ref"][0]["server_id"] == "A"
pws = g.private_write_set()
# db.commit() 保存图目录/PWS；普通 SELECT orders 仍没有此订单。
```

模式在建图时选定，原默认 legacy 和真实 insert 保留；服务端拒绝跨模式写及客户端伪造的 intent/producer/version/visible refs。PWS 受扩展 ACL、owner/session_user/backend PID/backend_start 和 graph 行锁保护；不同图独立、不同后端不能接管。元数据可跨物理 COMMIT，失败/ROLLBACK/SAVEPOINT 原子撤销。封存后不追加/替换，release 级联清理目录且不做业务补偿。管理员可访问内部状态；会话断开后不自动回收，管理员可按离线图生命周期安排清理。

stage_insert 复用 G0 的参数绑定、实际输入/控制边和保守全表 pre-read。它执行源 SELECT 和 jsonb_populate_record 类型归一化，仅写扩展目录，从不执行业务 INSERT 再回滚。所有普通列显式给出（nullable 也须 null），类型严格为 JSON number/bool/string/null；NOT NULL 和数值越界拒绝，numeric typmod 接受 PostgreSQL 舍入，原生路径不经过 double。Python JSON 默认解码 decimal 为 float 的行为不构成精确数传输保证；需要精确小数时用参数化原生 JSONB 文本入口，服务端保存和计算始终为 Numeric/JSONB。

源表沿用 plain table、立即 PK、内建类型/opclass、无继承/RLS/规则/用户触发器/外键和签名校验。staged 写目标还要求 SELECT+INSERT、所有列仅 smallint/int/bigint/numeric/bool/text/varchar、确定性文本 collation、内建默认 B-tree PK；禁止默认值/identity/generated/CHECK/其他 unique 或 exclusion/独立 unique index/partial 或 expression index。普通非唯一索引允许。注册只做原受控关系检查，目标附加约束在首次 stage 和含 PWS 的后续受控读取/当前验证时检查；只读来源不被强制要求 INSERT 权限。当前目录检查使用 latest catalog snapshot，真实业务值仍来自该轮源 statement/RR snapshot；ACCESS SHARE 保持至物理事务结束。

staged read 一次真实源扫描取得外部行与实际 snapshot（空表 sentinel），随后在保留的 JSONB 帧上与本图先前成功意图 UNION ALL，使用原 G0 匹配表达式过滤。真实行/私有行完整 PK 重叠则拒绝新读/新 stage，不覆盖真实行。合并 pre-read ≤10000 行，外部/overlay JSON 帧及单条归一化意图 ≤64 MiB，超限报错不截断。全部可见行仍捕获 READ，含非匹配项。每条 staged SQL 保存当时全量 visible_intent_refs（包括 []），当前正在产生的 intent 不在本次 pre-read 中。

每个意图是一条完整行，G0 WRITE/WS 仍按列计数。暂存 Data 版本为 staged:<UUID>，version_source=private_intent，保留 intent_id 和 producer，未伪造业务 xmin/ctid。重复读复用 Data；Data→SQL READ、producer SQL→reader SQL READ_OWN_WRITE 及 producer→Data WRITE 均为真实现有 G0 表示。write_snapshot=null，staging_snapshot 记录观察证据。成功事件同请求重投递直接返回原 node/intent，不重新读取外部状态；新请求、同 PK 新 event 和 sealed 后写入拒绝。

seal、G1 构建与 frozen RR 验证核验 PWS/SQL、完整 WRITE、值/键/token/producer、历史 refs/READ/RAW。G1/G2 不剪写意图；own Data 不能绑定外部固定 SVN。当前物理观察的 own 值读取冻结 PWS，不会因业务表缺行进入 external DeltaV/U；独立 own_read_obligations 继续保留。每条 read 的逻辑当前成员只合并它原来看过的历史 intent refs，后来的意图不回填旧范围。外部同键与其历史 refs 碰撞时逻辑为 UNVERIFIABLE，附 private_key_collision=true；写 SQL 的范围/存在性仍为 UNRESOLVED_WRITE_DEPENDENCY。

private_write_observations 逐 intent 从同一个真实外部 RR 帧输出 OBSERVED_KEY_ABSENT 或 KEY_COLLISION；碰撞带真实外部 token 和 commit_candidate_blocked=true。所有意图均有 final_constraint_validation_required=true。task08 unresolved_obligations.private_writes 引用该数组及碰撞数；写义务本身不成为无条件 Invalid 种子。生产者状态变化沿真实执行/自产路由传播 Pending；看到碰撞键的历史 reader 可独立因范围 UNVERIFIABLE 而 Invalid。验证/传播不变更图、PWS 或业务数据。

本阶段仅提供环境，不提供 publish/replay/replace_intent/update/delete、派生 generation、修复调度、LLM 重执行或最终提交。观察不存在、全节点 VALID、物理元数据 COMMIT 都不代表可发布；未来仍需真实 PostgreSQL 唯一性/约束验证和原子写入。

```bash
# WSL；普通角色 G0/TASK DSN 与隔离故障/升级所用 ADMIN DSN。
python3 -m pytest -q -rs
python3 -m examples.private_write_set
python3 -m examples.grouped_cleaning
python3 -m benchmarks.private_write_set --repetitions 5 --output /tmp/pws_benchmark.json
```

案例包含真实 A/X 暂存订单 1001、Q4 own read、C1/SVN/G2、第二连接价格更新及真实同键订单；metadata COMMIT 后 orders 为空，release 保留外部事务实际行。benchmark 原始样本及轻量组合缩减理由见任务 09A 报告；计时含 SPI、序列化和往返，allocated 关系空间含其他图和回滚死元组，不是当前图独占存储或修复/提交成本证明。

## 任务 09B 局部重执行与结果复用（扩展 1.8）

先提交源 staged 图的 G0–G2。可以在源图安装一次参数化复用计划，重复安装同一计划返回同一结果。每条契约保护一个单字段 ID 输出，显式列出覆盖的 DATA_FLOW/OUTPUT 边。绑定以完整主键在实际匹配结果中查找唯一外部行，证据含 DataNode、READ 边和物理版本。支持固定键、上游候选输出键和被保护输出键。主键值采用与实际结果相同的 JSON 类型及归一化表示。谓词使用任务 05 的 Numeric AST，安装时要求历史 TRUE。任务语义充分性由规则提供方承担。

```python
from branchlab.local_reexecution import repair_once

g.call_exact("install_reuse_plan", plan=plan)  # 可选，在 RR 前执行
with db.transaction():  # 这里从空闲连接开始事务
    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    receipt = repair_once(g, model_for_event)
    # 此处可检查 CANDIDATE_READY 和 receipt["private_write_set"]。
# 此次 commit 保存候选元数据。discard_repair 可按 attempt_id 释放候选。
```

原生操作包括 `compile_reuse_plan`、`install_reuse_plan`、`begin_repair`、`advance_repair`、`record_repair_output`、`finish_repair`、`get_repair_attempt`、`discard_repair`。每次 advance 处理一个 SQL 或 LLM 步骤。begin 调用一次真实 task08，用原图的模板和事件顺序，在独立 staged graph 刷新全部 SQL。服务端按原顺序和重复次数映射实际输入，并用候选输出重新绑定 SQL。改变的控制值仅在历史请求明确标记 `ordering_controls=true` 时支持固定拓扑重放。该声明应只用于顺序依赖。

INVALID 强制调用模型。相同输入允许 REUSE_EXACT，已变化的可验证输入需要完整契约覆盖且当前条件 TRUE 才允许 REUSE_SEMANTIC。发生变化的 OUTPUT 还须参与当前绑定。REUSE_VALIDATED 保留为后续可选优化。`begin_eager_repair` 同样调用一次真实验证，并按 eager closure 强制模型执行，用于对照。两个入口都只接收 graph。

模型回调 `(event, context)` 接收 Decimal 保真的完整输入。原始 JSON 响应用 `branchlab.exact_json.loads` 解析以拒绝重复键和非有限值，再交给 `record_repair_output`。直接 SQL `jsonb` 入口遵循 PostgreSQL 已归一化后的 JSONB 语义。客户端负责模型超时和异常后的事务回滚。服务端将尝试绑定到同一顶层 xid 和原 graph 会话，推进期限五分钟，每轮最多 1000 个执行步骤，JSON 尺寸 64 MiB。误提交半成品后可同会话 discard；回滚撤销本轮候选。

候选的普通 dispatcher 入口只提供诊断。完成后 scratch G0 封存，返回原/新节点映射、决策、验证身份与新 PWS。候选 G1/G2 和版本激活由 09C 接管，业务提交由任务 10 接管。可用以下命令重现实验。

```bash
python3 -m examples.local_reexecution
python3 -m pytest -q -rs
python3 -m benchmarks.local_reexecution --repetitions 5 --output /tmp/repair_benchmark.json
```
## 任务 09C 图版本与多轮修复（扩展 1.9）

构建并提交初始 staged G2 后，用 `LogicalTransaction.adopt(graph, task=task)` 创建逻辑事务。服务端维护单一活跃图、父子版本和修复预算。managed 图的普通入口仅用于 G0/PWS 诊断。生命周期操作通过事务 ID，并使用 expected_generation 和 attempt_id 校验版本。

`repair_until_observed_valid` 在空闲 autocommit 连接上驱动独立 RR、候选 G0 COMMIT、C1/G1、SVN/G2 和复用契约重建、原子激活及后续 RR。模型收到真实候选上下文，候选规则使用新的节点与边。省略规则回调可使用空计划。成功结束状态为 NO_REPAIR_NEEDED，碰撞和超限分别返回 WRITE_BLOCKED 和 REPAIR_LIMIT。

`discard_candidate` 清理未激活版本。`cancel_transaction` 清理所有关联版本、尝试和 PWS。任务 10 接管业务发布。复现实验使用 `python3 -m examples.graph_generations` 和 `python3 -m benchmarks.graph_generations --output /tmp/graph_generations.json`。

## 任务 10 最终认证与原子提交（扩展 1.10）

先使用已提交的 managed generation。从空闲 autocommit 连接调用 `commit_once(transaction, mode="strict_version")`，它打开短 READ COMMITTED 事务、限制锁等待并在成功后执行物理 COMMIT。`exact_refresh` 接受完整原始帧和结果字节表示相同的行版本变化，并记录真实旧、新 token。`repair_to_commit` 可先调用 09C，再在最终认证发现原始变化时启动新的限次 RR 刷新。

原生 `try_commit_transaction` 使用 transaction_id、expected_generation 和 mode。锁定事务目录与活跃图后，服务端按 OID 顺序对全部注册业务表加锁。业务表锁由 session_user 获取，读表使用 SHARE，写表使用 SHARE ROW EXCLUSIVE。最终认证需要 PostgreSQL 16 对这些锁模式规定的表权限，以及来源 SELECT 和目标 INSERT 权限。来源和目标须为普通永久表，类型限于 exact numeric、整数、布尔、text 或 varchar。

所有表锁获取后，一次 RC SPI 查询建立真实业务快照。最终检查重建每条 SQL 的原始 READ 行、列值、完整键集合和有序查询结果，将其同当前外部行及该 SQL 的历史私有写入前缀比较。通过后仅写活跃 PWS，并在同一个物理事务保存回执。`PUBLISHED_PENDING_COMMIT` 表示回执和业务写仍在当前物理事务内。物理 COMMIT 后，同一会话 `get_commit_receipt` 返回 COMMITTED。相同模式和代数的重试返回已有回执。终态保留元数据和回执以支持重复调用。

`try_commit_transaction` 要求显式顶层 READ WRITE READ COMMITTED。调用方负责保持该事务专用于最终提交。断线时驱动区分提交已确认与提交结果未知。跨会话恢复属于后续范围。理论范围限于遵守兼容协议的参与者及可接受的最终逻辑执行记录。

```bash
python3 -m examples.final_commit
python3 -m pytest -q -rs
python3 -m benchmarks.final_commit --repetitions 5 --output /tmp/branchlab10-benchmark.json
```

## 任务 11 语义提交与正确性（扩展 1.11）

可信调用者通过 `commit_once(transaction, mode="semantic_commit")` 选择 `joint_sufficiency_v1`。该契约要求对每一个被保留的模型输出，所有输入边的剪枝条件、保留值和守卫联合成立时，原输出对当前完整输入仍是允许的结果。任务、身份、成员条件与模型输出的外部可见性都在契约范围内。固定拓扑中所有使用必须进入执行边。若任务需要保留每一次 SELECT 的原始结果，使用严格模式。若任务要求确定性模型输出，在此前修复也使用空语义复用计划。

最终检查使用取得全部业务表锁后的一次 READ COMMITTED 快照。直接读和写前读要求完整值相等。每条 SQL 要求完整主键集合与有序匹配键一致。内部读 SQL 的每个变化都按当前图的原始 DATA_FLOW 边逐条核对实际位图。所有受影响结果的固定规则在同一个帧上求值。未保护的保留变化、成员变化、FALSE、UNKNOWN 和 Numeric 表示变化要求刷新。键碰撞返回 WRITE_BLOCKED。成功回执保存逐边证据与当前真实版本。

精确复用使用 PostgreSQL canonical JSONB text 比较模型可见值。数组顺序、重复引用、小数 scale 及 SQL NULL 与 JSON null 的区别纳入比较。JSON 对象键顺序和输入空白由 PostgreSQL JSONB 归一化。语义提交回查已保留历史里的精确复用，无法满足当前相等规则时拒绝提交。

```bash
python3 -m examples.semantic_commit
python3 -m pytest -q -rs
python3 -m benchmarks.semantic_commit --repetitions 5 --output /tmp/branchlab11-benchmark.json
```

## 任务 12A 最终提交预检（扩展 1.12）

三种模式在请求业务表强锁前核对历史精确复用。语义提交在同一原生调用内预先核对冻结图的结构。一次性 C 对象绑定逻辑事务、活跃图、代数、模式和顶层 xid。托管图的事务行锁和图锁贯穿调用，扩展目录的并发修改限于受控入口。

业务表强锁获取后，最终步骤检查当前目录、权限和约束，再用一条查询取得新快照。最终证据继续记录逐边守卫、原始读取和真实行版本。计时字段区分预检、锁获取命令和从取得全部业务锁到生成回执的区间。配置 WSL 环境后，运行 `python3 -m pytest -q -rs` 和 `python3 -m benchmarks.commit_preflight_optimization --output /tmp/branchlab12a.json`。

## 任务 12B 原生图与批量原始认证（扩展 1.13）

最终提交在业务表强锁前通过四次 SPI 查询装载关系、节点、边和私有意图。C 重建历史 READ 行，并在锁后用真实当前帧核对每次读取。RR 刷新也使用同一原生认证器。事务、图和顶层 xid 绑定调用内运行时，处理结束即释放。生产构建默认使用原生路径。需要重现同帧差分时，先清理 PGXS 编译产物，再以 BRANCHLAB_CERTIFICATION=compare 编译。该构建在一份观测上运行两个认证器，逐字段比较规范证书。

## 任务 12C1 按有效读集增量检测（扩展 1.14）

`validate_conflicts_incremental` 和 `propagate_invalidations_incremental` 接收冻结图 ID。两者需要显式的读写 RR 事务。增量路径按有效外部键批量读取必要列和真实行版本，同时独立构造全表主键清单及逻辑匹配键集，并核对全部私有写入键。全局物理诊断在增量结果中为 JSON `null`。全量回退报告会给出实际模式和原因。

托管修复可以调用 `begin_transaction_round_incremental`。刷新会继续提供完整业务帧给任务 12B 的认证器。`BRANCHLAB_CERTIFICATION=compare` 构建会在记录增量托管轮之前比对同一快照下的全量传播决策。1.13 到 1.14 的升级无目录 DDL。

## 任务 12C2 冻结图认证复用（扩展 1.15）

执行 `ALTER EXTENSION branchlab_g0 UPDATE TO '1.15'` 会为已有 G2 目录回填受保护的 UUID 版本标记。原生后端在顶层事务提交后保留一个已审核的冻结图。后续托管增量轮可复用有效读集和过滤模板，最终语义认证可复用同一图的静态审核和已编译规则。每次观察仍读取业务值并重新求值。最终语义提交在业务锁前以 `FOR SHARE` 保护版本标记。

PGXS 默认使用缓存。`BRANCHLAB_FROZEN_RUNTIME=reference` 禁用复用，`BRANCHLAB_FROZEN_RUNTIME=compare` 重跑静态检查并比对运行时值的求值结果。可与 `BRANCHLAB_CERTIFICATION=compare` 一起编译。更换构建选项前执行 `make clean`。

扩展 1.16 为语义上下文、稀疏物理观测和传播的边端点检查限定了连接顺序。升级会更新现有版本标记。首次创建标记会更新图根行，使持旧 RR 快照的元数据写入者遇到序列化冲突。 [12C2F 实验报告](../docs/BranchLab_12C2F_Implementation_Report.md)

扩展 1.17 的托管普通修复轮可以指定 `sql_replay="frame"`。完整帧按表保存在受保护的修复尝试中，SQL 步骤使用同一份外部观察，并基于当前私有意图重建候选读集。修复完成后审计读集并删除帧。 [12C3A 实验报告](../docs/BranchLab_12C3A_Implementation_Report.md)
# Candidate graph materialization (1.18)

Managed ordinary repair accepts independent `sql_replay="full"|"frame"` and
`graph_materialization="row"|"batch"|"transfer"` options. Both defaults preserve
the 1.17 strategy (`full` / `row`). Unknown values are rejected; the mode is fixed
in the internal attempt report. Strict refresh retains full / row and the Python
round report records that fallback explicitly. Ordinary staged/legacy creation
and staged WRITE statement boundaries retain their original implementation.

```python
result = repair_to_commit(
    transaction, model, observation_mode="incremental",
    sql_replay="frame", graph_materialization="batch",
    pruning=pruning_model, svn=svn_model, reuse=reuse_model,
)
```

`batch` constructs complete independent candidate graphs in chunks of at most
256 rows, 2048 cells and a 1 MiB input estimate; expanded input is also checked
against 1 MiB. Oversized single rows and native batch contexts above 64 MiB are
rejected, without truncation. All DataNode identities are resolved in a separate
statement followed by a native sorted lookup using PostgreSQL JSONB key equality
and exact body representation checks. READ conflict handling preserves its old
data set. Incoming/outgoing adjacency and globally unique node primary keys
bound proof queries even before new-graph statistics become available.

`transfer` additionally matches the admitted source SQL's actual external READ
cells, including genuine row versions, schema/PK identity and exact bodies.
Private data always comes from the current PWS. Validated parent bodies are
inserted with NEW candidate IDs; this is content migration, with no physical row
sharing and no avoided INSERT claim. The current implementation constructs
comparison bodies for all observed cells before matching, so transfer does not
avoid that comparison construction cost. `fresh_body_cells` counts the final
INSERT inputs selected from the current observation rather than a parent body.
Per-step transfer counts are READ incidences; repeated reads can count the same
parent node again. They are not distinct storage savings. Compact mapping
witnesses in SQL bodies and repair-step evidence are covered by the existing G0
fingerprint. No schema change is required by the 1.17 → 1.18 migration.

Native per-SQL metrics are in `finish.steps[*].evidence.graph_materialization_stats`.
They cover READ materialization, excluding WRITE and the other admission/proof
queries. Context bytes are a scoped allocation proxy, not a server RSS peak.
Actual candidate counts/bytes and client lifecycle stages are independently
collected by `python3 -m benchmarks.incremental_graph_materialization`.

### 1.19 semantic plans

Upgrade with `ALTER EXTENSION branchlab_g0 UPDATE TO '1.19'`. The new private tables and server functions live in `branchlab_g0--1.18--1.19.sql`. The managed dispatcher owns graph and generation admission. Prepare and install use separate autocommit statements for each of core and semantics. Installation validates a server-issued nonce and both revisions before calling the existing native compilers. The request and accepted records live with the graph and are deleted by cascade. No 1.18 graph receives an inferred provider identity.

The view's READ arrays hold table OID, complete key, column, exact value, logical producer and an observation rank. Effective path positions index the same SQL's current sorted READ array. Callback handles are excluded from equality. A partial provider receives only the requested closed components plus the global task and schemas. The full semantic view and callback context each have a 1 MiB limit. Use the default legacy mode for workloads outside that domain. See [the Python example](../README.md#validated-semantic-plans-119).

### 14B 可选认证与修复路径

安装新的原生库并重连客户端即可使用，SQL 版本仍为 1.20。仅升级 Python 包无法调用新增的原生批量操作。

- `repair_to_commit(tx, model, mode="semantic_commit", certify_first=True, batch_steps=True, sql_replay="frame", observation_mode="incremental", graph_materialization="batch", ...)` 适用于已经完成语义图构建和托管的事务。首次锁后认证通过时不调用修复及激活回调。`before_final` 仍在每次最终尝试之前执行。只有认证要求刷新时才进入修复。
- `advance_transaction_batch` 与单步操作使用相同的 transaction_id、expected_generation 和 attempt_id。最多前进 32 步，若返回 STEP_DONE 可以继续调用，若返回 NEED_MODEL 需要提交相应的模型输出，READY_TO_FINISH 表示可结束本轮。客户端通过 finish 的 steps 取得所有决定。
- `SET branchlab_g0.reuse_catalog_plan=on` 在当前后端复用固定目录查询的参数化执行计划。默认关闭。每次仍重新读取对应快照并完成表结构和权限检查。需要还原时可执行 `RESET branchlab_g0.reuse_catalog_plan`。
- 独立分支模板绑定只接入了 14B 实验工作流，通用计划提供方需要单独定义并验证自己的参数化规则。

### 14D 延迟语义物化（扩展 1.21）

重新构建、安装并重连。现有 1.20 数据库由扩展所有者执行 `ALTER EXTENSION branchlab_g0 UPDATE TO '1.21'`。升级只涉及事务代际元数据表的检查约束；升级期间需取得该表的 DDL 锁。

`branchlab.final_commit.commit_physical(graph)` 是显式选择的第一步。仅用于当前会话内已独立提交封存操作的原始 staged 图，且业务允许在物理证据完全一致时直接提交。不能用于必须经过额外业务审核的任务。客户端需要空闲的 autocommit 连接。操作不接收外部认证证据、模式或自定义事务标识。

- 原生 `try_commit_physical` 强制 strict_version，执行历史模板、私有意图、精确复用、关系锁和新鲜帧检查。成功后在同一个事务里记录 G0_COMMITTED、业务写入及回执。底层返回 PUBLISHED_PENDING_COMMIT 时必须等待实际 COMMIT。Python 包装器负责提交和读取回执。
- 仅当 Python 包装器返回 REFRESH_REQUIRED，才对同一个已经封存的图构建语义层、托管并调用 repair_to_commit。此时严格尝试已回滚，不再持有业务锁。无需重复 seal 或调用初始模型。参考 benchmarks/task13/engines/branchlab.py。
- 写入碰撞、不可验证、数据库错误和结果未知均不能当作物理版本变化。特别是 COMMIT_OUTCOME_UNKNOWN 和 COMMIT_CONFIRMED_RECEIPT_UNAVAILABLE 不可自动重执行。已确认的严格提交可使用回执中的 transaction_id 在原连接构造 LogicalTransaction，并读取 get_commit_receipt 或用 commit_once 按严格模式重取回执。再以同一图发起新的物理发布会被托管检查拒绝。


### 14E 首次执行与物理依赖图记录

重新编译原生库并重连即可使用。扩展 SQL 版本仍为 1.21。两个后端设置默认为关闭。

- `SET branchlab_g0.reuse_history_plans = on` 复用三条固定的暂存历史校验查询计划。
- `SET branchlab_g0.reuse_graph_plans = on` 复用会话归属检查和暂存目标目录检查的查询计划。后者仍显式读取最新目录快照。两项设置每次都执行原有检查，并由 PostgreSQL 管理计划失效。
- 在空闲的 autocommit 连接上，`read_model_input` 接收原有 `read` 请求和 `model_event`，一次返回实际读取结果和已有模型输出。可在该调用提交后执行模型。
- `record_model_branch` 接收模型请求、目标暂存 INSERT、自读请求、输出字段 `key` 和目标列 `column`。输出绑定指向刚记录的模型节点，三个步骤在同一个事务内追加原有节点与依赖。任一步骤失败都会回滚这批追加，先前已提交的输入节点可用于重试。完整请求与事件 ID 仍按原规则校验。示例见 `benchmarks/task13/engines/branchlab.py` 中的 `independent_branch`。


### 14F 批量注册与首次执行

- `open_staged_graph` 接收新图 ID 和最多 128 个关系注册对象。每个对象包含 `relation`，主键范围注册另传 `point_key`。一次事务创建图并执行原有目录、权限、主键和关系锁检查。返回按输入顺序排列的规范化关系名。任一注册失败会回滚整个创建操作。
- `SET branchlab_g0.compact_initial_recording = on` 合并首次执行阶段的 SQL 节点更新。在 `record_model_branch` 中，暂存写入和自读在同一事务内共享一次历史前缀检查。两步分别验证目标和当前观察范围，封图与最终提交继续检查完整历史。设置默认关闭。
