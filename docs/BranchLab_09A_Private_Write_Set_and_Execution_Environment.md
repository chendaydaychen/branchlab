# BranchLab 工程任务 09A：暂存写集与修复执行环境

版本 1.0｜2026-12-10｜实施规范

## 0. 基线与本阶段目标

- 仓库 `https://github.com/chendaydaychen/branchlab/tree/semantic-cc`；已审查基线 `c5269886261e1be5a9f37a750de9e4e9074ae9f8`（任务 08）。开工确认 HEAD、分支、祖先关系及工作树，保留用户改动。继续本机 WSL、PostgreSQL 16.6、C/PGXS/SPI，Python 仅作薄客户端、模型调用和测试；不用 node1，不改 PG 内核。
- 阅读任务 01–08 规范、报告及 `native/README.md`，重点检查 `native/branchlab_g0.c`（`execute_sql`、`capture_row`、`resolve_bindings`、`link_inputs`、`check_graph`、`bl_g0_validate_relation`、`bl_g0_run_source`）、`native/conflict_validation.c`、`native/core_graph.c`、`native/invalidation_propagation.c`、`native/execution_helpers.h`、`branchlab/physical_graph.py`。实际 schema/API 优先。
- 目标：建立一种显式的 staged graph 执行模式，写操作只生成真实、受控、可读取的私有写入意图（Private Write Set，PWS），绝不执行业务 INSERT；事务自身读取通过外部可见行与本图暂存行的覆盖视图实现。真实 G0 记录其数据/执行/写入依赖，复用现有 C1/C2/G2 和任务 07/08，使原始执行和未来局部修复都可在不发布业务写入的环境下运行。
- 保留 legacy graph 的旧 read/insert/LLM/验证/传播行为，所有旧 384 项测试继续回归。旧业务 INSERT 已经发生，不迁移成 PWS、不补偿、不删除。首版仅受控单行 INSERT 意图，不实现 UPDATE/DELETE、任意 SQL、通用约束模拟、私有 UPDATE overlay、外部副作用回滚、实际修复调度或 LLM 重执行、语义动态重绑定、图派生版本发布、最终提交及可串行化证明。任务 09B/C 与 10 分别实现这些后续机制（不扩大本阶段 SQL 范围）。

## 1. 两种执行模式和生命周期

建议 `create_graph` 保持原有默认 legacy 模式；新增明确 `create_staged_graph`（或受控 `create_graph` 的 mode 枚举，兼容旧 payload）。在 graph catalog 保存不可变 `execution_mode`，原图迁移默认 legacy。staged graph 只允许 `stage_insert`，禁止旧 `insert`，legacy graph 禁止 `stage_insert`；所有原生入口均执行该检查，不只依靠 Python。现有 `read` 在 staged 模式自动读取本图 overlay；LLM、register、add_edge、seal、C1/C2/G2 查询按已有协议。禁止客户端提供 producer、虚构 version、scope 或伪造暂存行。

PWS 只在未封存 staged graph 上由受控 `stage_insert` 追加；一个事件一次写入，同一事件同一请求重试返回原 SQL node/intent（复用现有 event 幂等比较，不因当前外部状态变化而重新执行成功事件）；相同 event 不同请求拒绝。每一新意图只能由一个新 SQL 事件产生。首版同图、同表、同 PK 只允许一个意图；第二个不同事件试图插入该键必须拒绝，不做覆盖/upsert。图封存后所有 PWS 写入口拒绝。没有独立 `replace/delete_intent`：旧写入的后继可能已读过它，直接替换将破坏历史。09C 在新派生图/候选 generation 内构建新的活跃写集，用相同逻辑写步骤的新版意图替代旧版，旧图不修改。09A 只准备正确的暂存环境和 provenance。

PWS 物理存于受保护扩展内部目录（不是 Python dict，不是业务表，也不是跨逻辑事务共享 overlay）；与图元数据一起可随物理 COMMIT 保存，ROLLBACK/SAVEPOINT 回滚则原子撤销。owner、session_user、backend PID、backend_start 及 graph row lock 沿用现有契约。其他普通角色/后端/其他 graph 无权读或改本图 PWS，也不会通过其业务表 SELECT 看到暂存行。这里的私有指业务可见性与正常接口隔离，不声称对数据库管理员隐藏元数据。

`release` 清理图及 PWS（级联）；如使用取消接口，等价于 owner 授权 release，不做业务 DML。已断线会话的持久目录沿用原图的不可接管边界，不声称自动回收；可记录管理员离线清理建议，任务 09A 不引入后台任务。最终发布接口本阶段不存在，不能以 COMMIT 扩展元数据为业务发布。

## 2. PWS 目录、版本与依赖

建议 `branchlab_g0.private_write_set`：graph FK、intent_id（服务端 UUID 或稳定 ID）、producer_sql_id、relid OID、row_id JSONB、operation='INSERT'、row_value JSONB、intent_version_ref、observation_snapshot（可选但建议记录），以及必要 schema/约束证据引用。主键 `(graph,intent_id)`，唯一 `(graph,producer_sql_id)` 和 `(graph,relid,row_id)`，图内 producer/注册表外键及 release 级联。可按工程惯例调整字段；无普通角色直接写权限；不得独立发布行或修改历史。新增 1.6→1.7 增量脚本、新安装链，保留所有旧版本升级路径。旧库升级不自动生成 PWS 或改变旧图。

暂存行没有业务表中的 xmin/ctid/relfilenode，必须与真实外部行版本分离：

- 外部 DataNode 保持真实 `relfilenode:xmin:ctid`，`version_granularity=row` 和 `producer=null`（legacy 自产沿用原定义）。
- staged DataNode 使用明确命名空间的 `version_ref`，如 `staged:<intent_uuid>`，共享同一个暂存行版本引用；增加 `version_source=private_intent`（可保留 `version_granularity=row` 并注明它是逻辑暂存行版本），保存 `intent_id`、producer SQL ID 和真实归一化行值/列值。不得伪造 xmin/ctid 或称它为已存在的物理行版本。原唯一索引 `(graph,table_id,row_id,column_id,version_ref)` 能区分两类。后续读同一意图复用同一 DataNode。
- `stage_insert` 本身是 SQL 执行实例，保留原请求、已解析 LLM 参数/控制依赖、真实外部观察、返回的暂存行、WRITE 边、write_set_ref 与 intent 引用；`write_snapshot` 不得填成真实业务 DML 快照，使用 null 或明确 staging_snapshot 字段。
- `read` 看到暂存行，记录 READ (Data→reader SQL)；同时记录真实现有 G0 的 READ_OWN_WRITE **producer SQL→reader SQL**，不是 Data→SQL。后续 SQL→LLM DATA_FLOW 继续共享原读取 universe。自产节点不得安装外部固定 SVN；保留 provenance 与 own_read_obligations，不用外部版本比较验证它。
- PWS 写集按完整行意图计数，G0 WS 仍按列 DataNode/WRITE 关系计数，两个数不混用。封存及 G1/G2 构建前至少校验每个 staged write SQL 对应唯一 PWS、每个 intent 对应完整列 WRITE/producer，row_id、值、版本一致，无 legacy 写混入。有效掩码不剪写意图。必要时在 seal 复用检查，在验证时检查 frozen 目录一致性。

## 3. `stage_insert` 的安全受控路径

沿用现有 `resolve_bindings` 与 `link_inputs` 机制，可信运行时调用，完整记录实际参数。复用关系 OID、注册 signature、普通表、内建类型/opclass、立即 PK、ACL、ACCESS SHARE DDL 防护及现有 insert 限制；真实 SELECT、类型转换和目录检查不能绕开 session_user 权限。不要执行真实 INSERT 再回滚/删除作为 staging，也不要创建持有业务行锁的假写入；无序列、触发器、默认表达式、任意模型 SQL 或外部副作用。

为了避免实现通用 PostgreSQL 约束执行器，首版 staged 写入目标进一步限制：

- 仅 ordinary table；无默认值、identity、generated、用户触发器、规则、RLS、外键、CHECK、表达式/部分索引；禁止其他唯一/排斥约束（包括独立 unique index），只允许有效立即主键作为唯一性约束。普通非唯一索引可保留。明确拒绝不支持的目标，不默认为通过。注册/执行/后续观察时重新检查必要约束与签名，锁保持至物理事务结束。
- 所有普通列及 PK 限定任务 07 可可靠处理的 smallint/int/bigint/numeric/bool/text/varchar，文本键要求 deterministic collation、内建默认 B-tree 等价语义（非标准 PK opclass 拒绝）。要求完整显式列值（nullable 列也显式 null），拒绝额外/缺少列、PK null、违反 NOT NULL、不匹配 JSON 类型、非有限 numeric、无法转换或类型越界。允许 PostgreSQL 类型归一化后的值，例如 numeric typmod 舍入，以实际归一化值返回/记录；若选择拒绝有损转换，报告具体契约。禁止 double 近似。
- 使用参数化 JSONB 和 `jsonb_populate_record(NULL::qualified_table,$1->'values')` 等真实 PostgreSQL 类型转换；显式校验 NOT NULL 等，不将类型转换成功等同于约束全部成立。完整 PK 由归一化行推导，不能信任单独客户端 row_id。名称安全引用，值参数绑定；不执行历史 statement 字符串。
- 在同一源读取 statement snapshot 中读取真实当前可见行，沿用原 insert 的保守全表 pre-read/范围证据；把本图此前 PWS 意图作为自身可见行（见 §4）。若真实当前行或此前暂存行存在同 PK，拒绝本次意图；它只是观察时不存在检查，不加业务排他锁，不宣称已预留 PK。并发事务之后仍可能插入相同 PK。
- 构建 SQL 节点、READ、RAW、WRITE、PWS、执行结果和逻辑依赖，在同一扩展调用/物理事务原子完成；失败、取消、SAVEPOINT rollback 无部分节点或意图。保持既有 event retry 语义和 graph 锁。不对业务表执行 DML。

逻辑依赖保留原 `visible_relation_range`（pre-read，而不是 insert result_ref）及 `insert_constraint_existence`，可显式注明 `write_mode=staged`，保存 pre-read 的匹配键/先前 intent 引用与约束信息。任务 07 对写 SQL 的这两项仍为 unresolved write dependency；不要仅凭 staging 成功认为约束最终满足。任务 10 重新验证并用真正 PostgreSQL INSERT 原子发布。

## 4. 读取自身暂存写入（read-your-writes）

staged graph 中每次新的受控 read 的逻辑输入为：

```text
external = source visible rows at the actual read statement snapshot
own      = this graph's already successful staged INSERT intents for table
if external and own overlap on a full primary key:
    fail this new read conservatively (do not silently overwrite/hide real row)
visible  = external UNION ALL own
result   = existing G0 filter / numeric predicate expression over visible
```

这是 INSERT-only 私有视图，不是通用 MVCC 或 UPDATE merge；只在本图的受控入口生效，不要求普通 SQL SELECT 自动看到 PWS。真实源表 SELECT 由 session_user 执行；PWS 目录由受控扩展读取，两者在同一调用中合并。先批量取得源行及实际 snapshot（空表也有 sentinel）、本图成功意图，按现有安全匹配表达式计算 filter/predicates。不要跨多条业务读 SQL 混用 RC 快照；可在单个业务扫描后基于保留 JSONB 帧与目录计算匹配，复用 task07 的 `bl_g0_match_expression`。外部和 own 逐行 provenance 不丢，使用实际记录的类型化值；限制合并后的可见行数（沿用 10000 上限）和中间体积（64 MiB 或说明实际限制），超限拒绝，不能截断。

G0 保留全部可见行的 conservative READ 数据项（含非匹配行），结果只含匹配行，旧 G0 执行语义不改变。每条 staged read 的执行记录新增 `visible_intent_refs` 或等价的**当时可见的 intent ID 列表**，含全量 own pre-read 而非只含匹配项；即使无 own 也明确 []。保存查询结果、实际外部 snapshot、原 filter/predicates、当前 own provenance。之后生成的 intent 不能 retroactively 出现在先前 read 的历史查询中。stage_insert 的 pre-read 也同样记录当时可见的 own，不包含当前正在生成的 intent。所有标识和列表均由服务端生成，不能从请求任意指定。

为避免重复实现，建议在 `execute_sql` 受控适配器内部抽出 typed row frame/overlay helper，并复用 `capture_row`、`dataset`、`link_inputs` 及记录生成，不重写所有执行路径。Python `PhysicalGraph` 新增薄方法，不在 Python 合并行、模拟约束、制造版本或 provenance。LLM 仍走既有客户端记录的实际输入/输出接口；后续 09B 使用历史参数和可插拔模型重执行，本阶段不实现新的 replay engine。

## 5. 对现有验证和传播机制的最小兼容改动（必须）

任务 07/08 必须能接收真实 staged graph，不能因为 own 行在业务表尚未出现就误判删除，或因为自己的暂存行出现在原 result_ref 中而虚报范围成员减少。保留 legacy 语义不变。

### 5.1 当前物理观察

- `validate_conflicts` 仍要求已提交冻结 G2 + 显式 READ WRITE RR，一轮真实外部观察帧；不能由客户端传入 current 值。外部行继续使用真实行版本比较。当前帧中的同 PK 外部行不得被暂存行覆盖。
- staged 自产读取单独识别：校验 intent 存在、同图、producer、表/键/列、值、staged token、WRITE/READ/RAW provenance。其当前私有值来自冻结 PWS，不从业务表查找，也不当作外部缺行或 version anomaly，不进入 external DeltaV/DeltaC/U；继续独立返回 own_read_obligations（明确 private_intent），未来 producer 被修复时任务 08 DAG 传播不确定性。坏 provenance 拒绝整轮。旧 legacy producer 仍沿用旧路径。
- 写义务：逐 intent 从同一真实 RR frame 检查目标外部 PK 是否存在，输出 `OBSERVED_KEY_ABSENT` / `KEY_COLLISION`（或等价结构），附 intent/producer、表、键、当前外部 token（若存在）。不存在只是该轮 observation；不可可靠检查/不支持的 schema、约束、权限按现有 fail-closed 路径拒绝或明确 UNKNOWN，不准成功。每个 intent 仍为未解决写义务，不授权提交，不自行换键/覆盖外部行。`KEY_COLLISION` 必须显式阻塞后续提交候选；任务 08 保留为独立 unresolved obligation，不当作普通 LLM 输出失效种子。09B/C 根据需要停止、修复或上报，10 负责最终真实唯一性及原子写入。

### 5.2 逻辑范围成员

对每个 staged **read SQL**，历史匹配键仍来自真实历史 result_ref（外部+当时 own）。本轮可比成员基于真实当前外部行与**该 SQL 原来看到的** immutable intent refs 合并，再用原 G0 filter/predicates 判断；不把图中之后才创建的所有 PWS 都加入。校验这些 refs 的 producer 早于 reader，且确切对应历史 own read/provenance，记录空列表。若当前真实行与该历史可见 intent 同 PK，逻辑检查明确 UNVERIFIABLE 并附冲突原因/写义务；不能把重叠键 dedup 后宣称成员不变。其余范围变化仍按任务 07 的 added/removed keys 判定。对于 staged 写 SQL 的 pre-read/range/constraint 暂保守 unresolved，不拿 INSERT 返回值当读范围；不因它的正常未解决义务制造无条件执行失效。

### 5.3 传播与安全边界

复用 `propagate_invalidations` 可信入口、原任务 08 SQL→SQL RAW/自产 G2 路由投影与三态算法，staged 自产仍不得用 fixed SVN 覆盖。保持图和 intent 冻结，验证/传播无业务 DML，无跨轮缓存、无写授权；报告带 PWS 义务及可信 references。即使全 VALID 或所有观察键不存在，仍不代表可提交。保持旧验证报告字段/调用兼容，新增字段有明确语义，不能以 mock result 绕开任务 07。

## 6. 建议 API 与实际案例

沿用 `branchlab_g0.call(operation,payload::jsonb)`；graph 为可信运行时提供。

| operation | 输入（另加 graph） | 输出 |
|---|---|---|
| create_staged_graph | 无 | created, execution_mode |
| stage_insert | event, relation, values, inputs/controls 及原受控参数绑定 | node, intent_id, staged=true, duplicate；get_node 可读真实暂存结果 |
| read | 原 read 请求 | staged 模式自动 overlay；legacy 不变 |
| get_private_write_set | 无 | 模式、intent 列表、write references、冻结状态；按 producer/intent 确定排序 |
| release | 无 | 清理图与意图，不写业务表 |
| validate_conflicts / propagate_invalidations | 无 | 原可信报告及新增 staged/own/write observation 证据 |

不要暴露 publish、commit、replace_intent、任意 business DML 或 supplied evidence 接口。`get_private_write_set` 对 legacy 可明确拒绝或返回 mode=legacy + 空 PWS，不能把 legacy WS 称为私有意图。

复用真实服务器/物流订单示例，保持旧 example 默认 behavior；新增 `examples/private_write_set.py` 或明确 staged 模式：Q1/L1/Q2/L2 执行不变，Q3 只产生一条订单 intent（3 个 WRITE DataNode），此时从第二连接查询 orders 仍为空，即使已提交 G0/G1/SVN/G2 元数据。增加 Q4 从 orders 读取自身订单（在适当时间构造，另一个独立示例即可避免改变旧基准），验证实际返回 A/X 和真实 RAW/own provenance。后续冻结、另一个连接 UPDATE A.price=12000，原后端 fresh RR 执行真实传播：Q1/L1 INVALID，后继等待；没有原订单被提前发布，不执行任何 repair。另测一个第二连接真实插入 order_id=1001，write observation 为 KEY_COLLISION，真实业务订单不被修改，若 Q4 原来看到了该暂存键则逻辑 UNVERIFIABLE。取消图后业务表保持外部事务实际状态。

## 7. 验收测试

新增 `tests/test_private_write_set.py`，真实 PostgreSQL 16 普通角色/双连接，管理员仅用于隔离故障与升级。至少覆盖以下十二组：

| ID | 必测内容 |
|---|---|
| W01 | legacy 默认与 staged 明确模式；原生接口拒绝混合 insert、伪造 intent/provenance、封存后追加；旧 insert 仍真实执行 |
| W02 | 真实订单 stage 后跨物理 COMMIT 仍可查询 PWS，业务表两连接均无新行，正常 G0 WRITE/结果/LLM 参数绑定完整 |
| W03 | read-your-writes：同图 read 含 own，其他图/后端普通 SELECT 不见；外部+own filter/range/null、空表、非匹配 own；真实 READ/RAW/WRITE、重复读取复用 token |
| W04 | 完整 composite PK、numeric >2^53/精确小数、bool/text/varchar、归一化值、类型/NOT NULL/完整列、外键/额外 unique/生成列/默认/trigger/不支持 PK 拒绝，不执行业务 DML |
| W05 | 当前真实 PK 或同图已暂存 PK 重复拒绝；不同图可同键暂存；stage 后并发插入相同 PK，下一次 read 拒绝重叠，不静默掩盖外部行 |
| W06 | 幂等事件原请求重试不新增意图；不同请求拒绝；同 PK 不同 event 拒绝；没有原地替换 API |
| W07 | stage 中途失败、SQL 物理 rollback、SAVEPOINT rollback、第二条写边故障注入、取消；PWS/G0 原子一致，业务表无暂存写入 |
| W08 | 普通角色 ACL、跨会话/图拒绝、源 SELECT/INSERT 权限及 DDL/约束变更检测、release 级联清理、无业务补偿 |
| W09 | 真实 staged G0→G1→SVN→G2，ERS/WS/RAW 正确，外部 fixed SVN 不绑定 own；冻图/PWS 检查，legacy 回归 |
| W10 | 真实 RR 验证 staged own 不进入 external DeltaV/U，外部更新仍按 C1/C2 处理；Q4 范围不因自身 staged 行虚报删除，先读后 stage 的后续 intent 不污染旧范围；真实外部范围变化独立检出 |
| W11 | 真实外部同键 INSERT 产生 KEY_COLLISION/必要逻辑 UNVERIFIABLE，报告不可提交权威；真实 task08 传播 producer/own reader/LLM 的 Pending，正常未解决写义务不生成无条件失效；验证/传播/业务表/PWS/G0 不变 |
| W12 | 1.7 新装与 1.6→1.7 升级，旧图默认 legacy、所有旧 384 项完整回归，无 skip 当 pass；旧 grouped_cleaning 独立成功 |

故障注入只用于验证原子性和 fail-closed，不作为任意 SQL 支持证明。若测试边界不可自然构造，明确记录限制。所有真实写测试用隔离临时业务表/独立测试库，不触碰旧历史或生产数据。

## 8. 性能与交付

轻量 benchmark：真实业务表 0/100/1000 行，PWS 1/10/100 个意图（必要时缩小组合并解释），比较相同外部表的 staged read 无 own 与含 own、stage_insert 首次创建、PWS 查询、真实验证/传播（含 own/无 own、外部更新/同键碰撞）。首次写操作不要以幂等快路径代替；各样本使用独立等价图或事务回滚且确认无残留。至少 1 warm-up + 5 正式样本，记录原始样本/median、环境、setup、实际读取/意图/WRITE DataNode 数、PWS live tuple 和关系/索引空间（区分 allocated/dead tuples）。明确 SPI/序列化/客户端往返及约束范围；不比较不等价的真实 INSERT 提交耗时来证明 staging 更快，不声称实际修复成本或提交率提高。无需重跑高成本十万节点实验。

建议新增 `native/private_write_set.c/.h` 或受控 helper，更新 `native/execution_helpers.h`、dispatcher、必要的 G0/validation/propagation glue、Makefile、1.6→1.7 安装链、`branchlab/physical_graph.py`、`native/README.md`，提交真实示例、测试、benchmark、原始输出、本文 `docs/BranchLab_09A_Private_Write_Set_and_Execution_Environment.md` 与 `docs/BranchLab_09A_Implementation_Report.md` 至 `semantic-cc`。记录起止 SHA、真实 API/类型/约束、模式/overlay 与验证兼容、命令/测试结果、实验、偏差与限制；不得推送 main 或改旧发布协议。

完成条件：从 staged graph 的原始执行直到真实 G2 冲突检测和失效传播，业务表没有任何本图暂存写入；PWS 可安全读取自身写入，依赖记录真实、生命周期原子、独立写义务保留，原有 384 项回归与新验收通过。新图/候选 generation 的写意图替换、重执行、动态语义复用及提交仍未实现。经研究方审查后才进入 09B（输入重建、局部重执行及 Pending 重新判断），09C 更新派生图与活跃 PWS，任务 10 最终验证与原子发布。
