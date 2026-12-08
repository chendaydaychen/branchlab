# BranchLab G0 服务端扩展

任务范围：`G0 → C1 → C2 → C3` 中的 G0。C 扩展通过受控 SPI 执行入口增量构图；不安装 executor hook，不修改原型的并发控制或发布逻辑。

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

扩展没有 `shared_preload_libraries` 要求。更新 `.so` 后，用新数据库连接测试；开发期间修改安装 SQL，应在新的可丢弃数据库重新 `CREATE EXTENSION`。本仓库不提供扩展升级脚本。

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
| `register` | `relation`：可解析的表名 | 注册表 OID、主键和 schema 签名 |
| `read` | `event, relation`；可选 `filter, predicates, bindings, controls` | 真实扫描、构建 SQL/Data/READ 记录，返回 `node` |
| `insert` | `event, relation, values`；可选 `bindings, controls` | 预读关系范围后实际插入一行，记录 READ/WRITE |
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
