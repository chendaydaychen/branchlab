# BranchLab Task 13A：传统 OCC / 严格 2PL 基线与公平对照实验框架

**工程基线**：`857938b815d70ad7432b897692aefd019ebfb522`（PostgreSQL 扩展 1.19，semantic-cc）。**任务性质**：新增实验基础设施和独立传统基线，不开启 13B/13C，不修改既有 C1/C2/C3 核心协议。除非修复明确的正确性缺陷，保持扩展 1.19；基准脚本、测试及实验适配层可新增。若确需改动 native，单独提交、说明理由、固定新版本并重新回归，不将性能优化混入基线定义。本文是实施规范，不是已实现代码或实测结果。

## 0. 研究目标、边界与验收原则

研究问题保持三项：C1 如何利用语义信息缩小事务冲突范围；C2 如何利用语义信息放宽冲突条件；C3 如何利用语义依赖降低冲突修复成本。13A 只回答基线是否真实、正确、可复现、可比较；不预先要求 BranchLab 一定更快。13B 将分别消融三项机制，13C 扩展多事务并发、规模与模型延迟。此前 12 系列组件实验不能替代传统基线实验。LLM 提供的正确、充分语义计划及其可组合性是研究前提；传统基线不获得这些计划，也不承担生成它们的费用。BranchLab 的语义提交认证在此假设下允许历史模型输出仍满足当前任务，而不是声称原始物理读取历史总是冲突可串行化。传统基线按原始完整读写历史提供保守串行化保证；共同实验契约为原子性、隔离下的合法业务结果、持久性、任务约束及全部真实写入。不得通过放宽业务正确性获得性能优势。理论证明和真实模型规则正确性不在本任务解决范围；不得将有限测试称作完整 ACID 或形式化证明。

现有系统保持 PostgreSQL 16.6、PGXS C extension、psycopg 薄客户端。限制业务操作为当前支持的单表受控 read、确定性 JSON containment/数值谓词、完整显式列 INSERT、私有写入前缀、固定执行 DAG、显式绑定、LLM 回调；UPDATE/DELETE 仅作为外部竞争者，不扩展 Agent 写类型。不支持任意 SQL、触发器副作用、外部不可撤销 API、DDL 并发作为常规性能场景。遇到不支持的事务或值类型须显式拒绝或共同回退，不悄悄缩减工作量。

## 1. 基线与配置（必须区分）

| ID | 名称 | 实现与语义 | 失败处理 |
|---|---|---|---|
| T-2PL | 独立 strict/rigorous relation-level 2PL | 一个 PostgreSQL 物理 RC 事务内，所有相关关系预先按 OID 顺序取得 S（SHARE）/X（SHARE ROW EXCLUSIVE）锁，持有到 COMMIT/ROLLBACK，真实 SQL 和 LLM 在锁内执行；预声明允许的关系读写集合，不使用语义信息 | 锁超时/死锁/序列化异常整体重试，失败全部回滚 |
| T-OCC | 独立 traditional full-read OCC | 无语义图、无模型计划；分步观察完整外部读集、逻辑读及私有写入；最终短 RC 事务锁后采集新完整数据帧、严格版本验证、原子发布 | 任何无法认证的完整依赖变动导致整个逻辑事务重新开始，不允许跨尝试复用模型结果 |
| BL-Raw | BranchLab 内部控制 | 真实 G0，空 C1 plan，internal_sql_ids=[]，空 SVN 与 reuse plan；原始 full-read strict_version 提交；整个事务重新执行，无局部修复、无语义回调；原生 graph/certification 开销如实计入 | REFRESH_REQUIRED 后取消未提交逻辑事务，重新建图，不能使用 repair_to_commit 的局部修复 |
| BL-Semantic | BranchLab 完整机制 | 1.19 原有 C1/C2/C3，`semantic_commit`，条件修复，incremental observation，显式 Batch；主配置选 full SQL replay、legacy/full plan generation；Frame/Validated 为预先声明的附加变量 | 原有局部修复、保守完整刷新及最终认证，失败按统一预算处理 |

T-2PL 的锁粒度必须标明 relation-level，不能说 PostgreSQL RC/Serializable 本身就是严格 2PL，也不能声称 `SELECT FOR UPDATE` 锁定已存在行即可防止幻读。当前原始 G0 观察整个可见关系，关系级范围锁是公平、保守且可直接实现的选择。禁止用 2PL 全库锁对照只访问几个表的 OCC；仅锁本事务实际声明的关系。可增加可选细粒度基线 T-2PL-Key（仅已证明完整固定键访问，无范围读、无缺键语义且所有写者遵守相同锁协议）或 PG-SSI（真正 SERIALIZABLE，单物理事务，40001 整体重试），必须分别命名并说明适用域；二者不是主 2PL 的替代，不在 13A 强制实现。严格 2PL 可预先获锁（conservative rigorous 2PL），比按需锁更保守，必须写进报告；可附加按需获取且持有到结束的 strict-2PL variant，但不能为避免死锁提前释放锁。锁申请等待也属于计时。

T-OCC 不使用 BranchLab 图表、图计划、SVN 或 repair_steps。允许平坦的原始读集及按关系/完整 PK 分组的内存索引；一次采集多表、批处理、避免逐行网络往返。禁止刻意实现低效逐 cell SPI/SQL 验证。若 Python 客户端基线与 native 系统实现差异较大，报告语言、序列化和 IPC 开销；BL-Raw 提供同实现栈对照；可追加 native 独立 OCC 认证实现但不得假称 Python 与 C CPU 耗时完全可比。BL-Raw 的 G0 初始构建当前仍逐行（12C-3B Batch 仅修复路径），如有优化必须所有 BranchLab 配置共享；不借此改变 T-OCC 的算法。BL-Semantic 不选 Transfer（无性能收益），Frame、Validated 默认不启用以避免选择性报告；额外配置明确叫 BL-Semantic-Frame、BL-Semantic-Validated。Validated 超 1MiB 仍显式拒绝，记录拒绝率；不得忽略。所有配置 pin 到相同提交、编译参数、任务与机器环境。

## 2. 共同事务接口与数据访问语义

建议 `benchmarks/task13/workload.py` 定义纯 workload 和执行 engine 接口，`benchmarks/task13/engines/{occ.py,two_pl.py,branchlab.py}` 分别适配，`benchmarks/task13/runner.py` 驱动。Python API 示例（名称可调整，但功能不可缩减）：

```python
class Engine:
    def begin(self, logical_id, task, relation_specs, budget, trace): ...
    def read(self, event, relation, *, filter=None, predicates=(), inputs=(), controls=(), bindings=()): ...
    def invoke(self, event, provider, context, *, inputs=(), controls=()): ...
    def insert(self, event, relation, values, *, bindings=(), controls=()): ...
    def finish(self): ...
    def cancel(self): ...
# runner owns common task templates, deterministic provider, trace, retry budget,
# conflict schedule and observation of actual durable rows.
```

同一 workload 描述包含：任务 JSON/字符串、关系 schema 和完整 PK、步骤顺序、SQL 原始参数与解析绑定、排序语义、读写关系声明、模型输入序列（保留顺序及重复引用）、控制依赖、模型输出格式、任务约束检查器、实际业务写目标。不得在各 engine 内手写不同业务选择算法。共同 deterministic model stub 使用当前传入的真实上下文；同一 provider 配置、同一模型执行延迟、同样输入及输出 schema；只允许 BranchLab 在真实证据允许时减少模型调用。业务语义是任意满足要求的选项，不要求最便宜/最优/第一个；确定性 stub 可选第一条作为实验生成策略，但 oracle 必须允许其他合法选择。完整输出差异需分类为合法差异或错误，不以逐字一致替代业务正确性。若任务确实需要精确结果（例如完整清单/计数），则必须精确一致。

读定义以 `native/branchlab_g0.c` 的 `execute_sql`、`bl_g0_match_expression`、`copy_rows` 与 `capture_row` 为准：原始依赖采集全部可见外部行（含非匹配行和空表），返回按 PostgreSQL JSONB PK 顺序的匹配结果。禁止 Python 字符串排序代替 PostgreSQL JSONB 顺序；复用 SQL helper 或构造等价参数化 SQL，使用服务器端比较、JSONB containment、精确 Numeric；不能把原始全表观察缩小为匹配结果读集再与 BranchLab 直接比较。每个 SQL 步骤记录实际关系身份、完整主键、全列数据、`pg_relation_filenode(tableoid)||':'||xmin||':'||ctid`、逻辑范围、查询参数、实际匹配成员与结果顺序；对 2PL 不强制持久化完整证据，但测试/测量适配可采集同一结果形态，不为基线增加 BranchLab 专属元数据。T-OCC 原始 read 可以每一步 RC 短语句/短事务（与 BranchLab 初始 staged 图分步读取相同的观察粒度），不允许把初始快照默认为整个事务唯一快照；另列 RR 快照读变体（无原生写冲突检测替代 OCC），不同快照策略不得混用。初始 read/insert 前读的锁、采集和模型阶段计入开销。

T-OCC staged insert：在当前外部表前读上验证完整 PK 不冲突，按 PostgreSQL 类型/typmod 归一化完整值（参数化 `jsonb_populate_record` 等，禁止 float），私有内存意图每个尝试新身份；执行后续 read 时仅合并此前已创建意图；重复键、外部键碰撞及不支持 schema 拒绝，不使用 ON CONFLICT DO NOTHING。自产记录和外部记录明确区分，不把虚拟 token 当外部 PostgreSQL version。T-2PL 采用物理 INSERT，PostgreSQL 提供 read-own-write 和未提交写隔离；对共同 trace 仍记录写前读取范围、已执行写、顺序、结果。两者均不得对普通读者暴露未提交订单。实际业务表的 schema/索引/约束相同；采用允许的普通持久表、默认立即 PK、无 RLS/用户 trigger/生成列/额外约束，与当前 BranchLab 一致；扩展范围另行定义。所有数据库访问使用普通测试角色和明确 schema，使用 psycopg Identifier 和参数绑定，禁止用户文本拼 SQL。

## 3. T-OCC：独立实现详细要求

### 3.1 读取和私有工作区

`ReadObservation` 至少包含 relation identity（OID、完整 PK 列、schema signature）、event、resolved filter/predicates、observed external rows（完整 key/value/token，按真实顺序）、prior private intents（尝试内序号）、observed logical keys/matched keys、ordered result。每次读保留独立观察，不能把同一行在不同时刻的多个版本合并。PWS 记录 producer event、relation/key/typed row、ordinal；维护 key index。可用完整行级结构替代每列 DataNode，避免图开销。内存中 JSON 使用 Decimal 或 PG canonical text，SQL NULL/JSON null/缺字段区分；不支持类型和非有限 Numeric fail closed；不要使用哈希作为完整相等证明。事务中 LLM 调用不持有业务强锁或开放物理事务，任何重试都从第一步开始，同一逻辑事务 ID 但新 attempt，模型输入由真实当前读构造，旧结果不用于执行决策。必要的全局任务参数不变。

### 3.2 最终验证、锁和发布

参考 `native/final_commit.c`、`native/graph_runtime.c` 的 strict_version。T-OCC 在独立短事务中运行，不调用 `try_commit_transaction`：

```text
BEGIN ISOLATION LEVEL READ COMMITTED READ WRITE
SET LOCAL lock_timeout/statement_timeout/idle_in_transaction_session_timeout
SET LOCAL synchronous_commit=on
for registered accessed relation in ascending OID:
    LOCK TABLE relation IN SHARE MODE                   # read only
    LOCK TABLE relation IN SHARE ROW EXCLUSIVE MODE     # has write intention
recheck OID, table kind, PK, schema signature, type support, privileges
acquire fresh snapshot AFTER all locks (new statement)
collect full visible relation frames, including empty relations, real tokens
for each historical SQL in execution order:
    reconstruct current external frame + exactly its historical prior intents
    require same complete external PK set, columns, exact values and real version tokens
    require same logical dependencies, matched keys, ordered result
    require all own reads match the correct actual prior intents
for each intent:
    require destination key absent in locked external frame
    normalize current typed row and compare with intended row
publish intents in execution order, INSERT ... RETURNING exact actual rows/tokens
write durable receipt (if enabled, same txn), COMMIT
otherwise ROLLBACK all, report conflict/unknown/error, retry entire task if eligible
```

每个关系一帧，一次 SQL statement 统一获取或在持有全部相关锁后进行多个读取；若多个读取，必须证明相关 DML/DDL 已被锁排除且没有自身 DML 混入观察，报告实现差异，推荐同一个 UNION ALL/CTE 查询获取同一 snapshot。不能在拿完锁前建立认证 snapshot（RR 初始 snapshot 不可直接使用）。SHARE 与通常 DML 的 ROW EXCLUSIVE 冲突；SHARE ROW EXCLUSIVE 对同表其他写者及自身类锁互斥。只允许受控 dedicated 事务，不插入额外 DML/DDL。权限、OID 和 schema 检查不能仅依赖早期缓存。按 `final_commit.c` 同样限制每表 10000 行、128 关系和可支持 PK 类型等；基准适用域共同限制，记录其他容量限制。外部 writer 不能绕过正常 PostgreSQL 锁及事务语义。比较真版本，哪怕相同值 UPDATE 也使严格版本 OCC 拒绝；不得以当前值相同自动放过（那是独立 exact-refresh 变体）。PK 集合变化包括缺键、非匹配行、空表变非空。对 same-version/different-value 异常拒绝。完整校验读集包括写前读；不能仅校验输出行或 xmins。所有验证失败无业务写，INSERT 失败全部回滚。锁持有到真实物理 COMMIT 完成。验证成功后不可释放锁再发布。

OCC correctness rationale：在已完成全部关系强锁且保持至提交的窗口内，原始所有外部读取版本和逻辑范围均与当前帧相符；私有前缀按历史顺序重建，随后执行同一有序写集。因此在支持操作和所有参与者遵守约束的前提下，可用该窗口作为保守串行执行的见证。此为设计论证，不冒充一般化证明。传统 OCC 失败整体重试次数、验证次数与 commit attempts 必须真实记录。

## 4. T-2PL：独立实现详细要求

开始物理事务后，在第一次业务读取之前按关系 OID 顺序获取预声明的全部读写锁，读表 SHARE、可能写表 SHARE ROW EXCLUSIVE，同一关系只申请最强需要的锁，避免升级死锁。通过 `LOCK TABLE ... IN ... MODE` 使用经过验证的 Identifier；声明外部关系变化、动态访问未知表时不能在未锁范围内执行，拒绝或整体重启并重新声明（所有策略任务静态一致）。初始关系解析/目录检查不构成业务读取，锁后重复核对关系身份及权限。读写与 LLM 都在同一物理事务执行，允许 PostgreSQL 真正的 read-own-write；不得把模型调用移到锁外而仍标为 2PL。禁止在阶段中途释放锁、提交子事务或绕过锁。正常 `INSERT` 触发真实约束，禁止模拟等待替代数据库锁。`COMMIT` 后才报告成功；失败 ROLLBACK 并释放锁。锁超时/死锁/取消按统一策略。使用 RC 是为了在获锁后开始业务读，锁协议保证相关业务关系不会被外部合法写者改变；不能仅依赖 RC 隔离。读取和写入对同表的阻塞成本如实报告。额外精细行级 2PL 必须实现范围锁或明确仅固定键 workload，不能拿不安全的行锁作为更快基线。

共同外部写者使用独立连接、真实 PostgreSQL 事务、固定 SQL/seed、相同 statement/lock timeout，记录开始、获锁、commit、失败、重试。对于主动冲突场景，2PL 可能阻塞 writer，这是机制预期，不强制 writer 必须在 Agent 提交之前完成以制造死锁。屏障调度不允许 Agent 在持有锁时同步等待一个被其阻塞的 writer；使用独立线程/进程和超时，确认 writer 已进入请求/等待即可放行 Agent，完成后收集双方结果。对 OCC 与 BL，可在无业务强锁的阶段确保 writer 已提交再继续；把这种不同称为同一冲突请求调度下的不同实现结果，而不是相同实际提交顺序。若测试锁后 writer 等待，必须使用 pg_locks/pg_stat_activity 等真实等待证据，不能只用 sleep 推断。避免把测试屏障等待误计为普通性能数据；单独报告调度等待和真实锁等待。

## 5. BranchLab 适配及语义正确性

参考 `branchlab/final_commit.py` 的 `commit_once`、`repair_to_commit`，`branchlab/graph_generations.py` 的 managed loop，`examples/physical_dependency_graph.py`、`examples/local_reexecution.py`、`examples/semantic_commit.py`。拆除示例中默认 A/X 断言、每次建 schema、DROP SCHEMA、内部 writer 注入与主执行的耦合，保留原示例和测试，不破坏旧接口。新 workload adapter 应让各 engine 都使用相同业务模板和 model 函数，初始与修复都经过真实回调。BL-Raw 可用 `init_effective_sets` + `apply_pruning_plan(empty)` + `build_core_graph([])` + `install_semantic_nodes(empty)` + `build_semantic_graph` + `install_reuse_plan(empty)` + `LogicalTransaction.adopt` + `commit_once(mode='strict_version')`；失败 `cancel_transaction` 后重新建图。不要调用默认 `repair_to_commit` 执行 BL-Raw，否则可能精确复用。BL-Semantic 主路径使用 `repair_to_commit(...mode='semantic_commit', observation_mode='incremental', sql_replay='full', graph_materialization='batch', plan_update='full')`，普通配置 legacy plan callbacks（plan_protocol=None）；真实 C1/C2/C3 plans 必须使用既有 API，不能在测试脚本直接更新内部表。若增加 1.19 validated variant，初始用 `capture_initial_plans` 和显式 `plan_protocol`，后续相同 provider/配置；不把其模拟延迟收益与默认机制合并。最终 strict refresh 原有 full/row 保守路径保留，记录实际回退，不强行变更。

### 5.1 成功的共同业务定义

以订单为例：选择的 server 必须存在、price<=10000、memory>=64；carrier 必须存在且 capacity>=所选 server.weight；订单完整字段及唯一 ID；写前/自产读取的实际顺序正确；成功必须恰好一条订单/全部约定写，失败无新增业务记录（外部 writer 的写需独立区分）。T-OCC/2PL 的成功结果满足其执行串行点的业务契约。BL-Semantic 的输出需要锁后当前输入上的合法语义见证（在计划充分性假设下），允许与确定性模型从头运行的选项不同。外部 writer 在 Agent COMMIT 后再次改变数据不意味着之前提交非法：oracle 在提交串行点记录证据或通过受控事件日志重放，不用任意晚的最终数据库状态反推。若每个事务都对全局 invariant 有责任，明确 writer 同样需遵守；测试中价格上涨导致既有订单不再符合当前价不等于事务执行违反当时任务。独立验证不能只相信 BranchLab receipt 的 status；记录实际 DML、前后状态、外部 commit 顺序和锁后见证，对小型并发历史枚举可接受的串行顺序或等价业务合法见证，并标明物理历史与语义见证的区别。

## 6. 统一重试、失败和计时合同

- 单逻辑事务分配唯一 `logical_id`，初始执行、所有尝试、修复、最终认证、错误和实际提交归同一 ID。统一 wall-clock deadline（实验配置明示）、max_attempts/max_conflict_rounds（建议初始 + 最多 3 次冲突恢复），统一 DB timeout/backoff 规则（例如 3s lock、15s statement，长模型延迟需要更大且对称的 idle timeout）。分别记录全事务重启、局部修复、认证重试和 DB transient retry；不能把一次局部修复和一次完整尝试统计成同一种模型调用。BranchLab 内部 `max_repairs` 与外层 attempt budget 不完全等价，应明确全局预算如何限制嵌套流程，不允许其无限重试；可设统一 recovery-epoch 预算并单列内部只读探测/锁失败，同时用统一 deadline 作最终边界。
- WRITE_BLOCKED（外部已占用不可变订单 ID）、模型无法找到可行对象、参数错误/容量限制不是可重试的普通读冲突；按相同业务合同拒绝或明确一致的替代任务，不悄悄换订单 ID。`55P03`,`40P01`,`40001`,`57014` 归 DB retryable/timeout（按情形），区分用户取消；不盲目重试 `COMMIT_OUTCOME_UNKNOWN`。未知提交先通过真实 durable receipt/业务唯一 id 与完整写集核验，不能确认则标 UNKNOWN，不重复发布。为可比性实现 T-OCC/T-2PL 的轻量实验收据（同业务事务内 INSERT receipt，记录 logical_id/attempt/输出摘要，单独表，不参与业务读范围）或清楚区分有/无收据配置；推荐两者都有收据，避免对照不计额外耐久性成本。BranchLab 原生 receipt 不改。重试使用同 logical id 和业务写 key。错误回滚与锁释放测试必须实际运行。
- **主计时** `logical_total_ms`：预先完成 fixture/连接池准备后，从第一次实际事务执行（含图创建、relation 注册、初始 SQL、模型、暂存、语义计划生成、freeze/adopt）前，到最终物理 COMMIT 确认/终止失败。既有 12 系列 `lifecycle_ms` 通常从 repair_to_commit 开始，不包含初始建图和计划，不能直接用于论文 end-to-end 主图。`repair_to_commit_ms` 作为辅助指标，只在触发冲突后的共同边界统计。包含失败尝试、backoff、所有模型与计划回调（含失败）、验证、等待、物理 COMMIT；独立记录连接/fixture 创建、外部调度等待、收据读取、清理（主计时后），并另报告含必要清理的生命周期；若保留历史是系统运行必需行为，目录增长另作负载，不把清理成本藏起来。用户可见确认边界必须各策略一致（推荐含 receipt 确认）；提交时刻另记。使用 monotonic perf_counter_ns，跨进程时钟需统一或仅计算本地 duration。各计时有嵌套层次，不把重叠阶段直接求和。
- 模型执行与语义计划生成分列，0ms deterministic stub 为数据库成本基线；100/300/1000ms 固定延迟为明确的模拟，不称真实模型性能。初始和修复阶段的每次实际调用都加相同该类别延迟。传统基线无语义计划调用，BL-Raw 无语义计划调用，不能人为给基线增加等量无意义 LLM 请求。真实模型、token、费用留待 13C；字节不是 token。报告模型执行次数、计划生成次数、输入输出字节、实际失败调用、CPU/壁钟（可用时）、总模型等待。不要直接将模型回调次数等同于冲突率。

## 7. 任务工作负载与确定性冲突场景

第一套必须是共同订单 workload：servers(id text PK, price int, memory int, weight int, brand text)、logistics(id text PK, max_weight int)、orders(id int PK, server_id text, logistics_id text)。A(8000,128,15), B(7000,64,20), X(30), Y(40 或 10 按场景固定)，额外 Z 行明确不匹配。Q1 查询 price<=10000 AND memory>=64；L1 选任意合格服务器（stub 按真实结果第一行）；Q2 物流查询；L2 基于 Q1、L1、Q2 选择承重足够的物流；Q3 INSERT；Q4 read-own-write。相同 provider、完整原始读定义、ID、数据分布和真实 writer SQL。逻辑范围变化可能使 C1/C2 保守刷新，不能预设所有语义更新都直接提交。

| 场景 | 外部变更（在指定观察后请求） | 必查结果 |
|---|---|---|
| N | 无变更 | 所有策略提交，首次模型次数一致；BL 额外成本可见 |
| V | 同值 UPDATE A.price=A.price | strict OCC 版本冲突；语义/精确刷新行为实测 |
| P | A.brand 改变 | 原始 OCC 拒绝；C1 可能免修复；验证完整规则覆盖 |
| G | A.price=9000 | C2 guard TRUE、范围不变；合法保留 A |
| F | A.price=12000 | 范围变化，L1 改选 B；C3 可按契约保留 X |
| D | A.weight=35、Y.capacity=40 | X 不足，必须修复 L2 或换合法选择 |
| J | 多绑定联合变化（price/memory/weight） | 所有必要 guard 与 residual 路径一起检查 |
| R | 新增匹配候选、删除匹配行/PK 移动 | 幻读、缺失、范围变化不漏检 |
| U | 新增非匹配行/空表变非空 | 原始范围/全量证据不得遗漏；语义路径保守限制如实记录 |
| W | 外部 INSERT 同一 order id | 非法覆盖禁止；报告 WRITE_BLOCKED 或约束拒绝，外部行保留 |
| M | 两次真实更新（第一次 A→B，后续 B.weight=35） | 有界多轮修复，旧意图不泄漏，最终合法 |
| Z | 事务在模型/验证/发布后故障注入 | 无部分发布、锁释放、收据与业务写原子 |

同样构造第二套多分支 workload：独立目标与共享预算/控制连接目标，1/4/16 LLM target，统一任务合法性 oracle；用于 13B C3 与 12C-3C，可在 13A 只完成小规模正确性 smoke。第三套竞争 workload：共享同一实际业务 schema，多 Agent 事务，订单 ID 唯一，读共享热点及写竞争；至少 2 个并发 agent 或 agent+writer 的真实正确性测试。不能把每个 worker 独立 schema 的并行运行当作事务竞争。13A 不要求全面吞吐矩阵，但必须将 runner 设计为可扩展到 worker>1 的共享 schema。对 write skew 测试采用两个事务读同一约束、写不同键或不同表，oracle 检查共同 invariant；不使用未支持任意 SQL 作为主 Agent workload，可在独立 DB-level 基线安全测试中使用。清晰区分同一 workload 的正确性测试和专门的底层锁测试。

## 8. 实现顺序（一次只推进本任务）

A0 固定基线与 contract：锁定 repo sha、PG16.6、编译模式、数据/任务/模型/计划配置，写共同 workload adapter、business oracle、真实 writer scheduler；先验证原有 BranchLab 能通过 N/F/D/W 场景。记录现有 final_commit.py、graph_generations.py、physical_graph.py 的真实 API。A1 独立 2PL：实际事务、关系 S/X、真实阻塞、read-own-write/原子提交；加 concurrent barrier、死锁/超时测试。A2 独立 OCC：完整平坦读集、私有前缀、批量锁后认证、真实 DML、重试；与独立原始串行 oracle 对照，避免依赖 BranchLab semantic graph。A3 BL-Raw/BL-Semantic adapters：控制组必须验证空计划、所有 internal SQL 禁用、零 reuse calls；保留原有路径，收集实际模式、fallback 和 receipt。A4 公平性/正确性与 smoke benchmark：全部测试、固定小矩阵、输出原始样本与环境、分解初始/冲突/模型成本；只准备 Task13B 接口，不开始正式消融。

建议目录：`benchmarks/task13/{__init__.py,workloads.py,engines.py,runner.py,oracle.py,metrics.py,report.py}`（可拆包），`tests/test_task13_baselines.py`、`tests/test_task13_concurrency.py`、`tests/test_task13_metrics.py`，`docs/BranchLab_13A_Implementation_Report.md`、`docs/BranchLab_13A_Benchmark.json`、`docs/BranchLab_13A_Validation.json`、`docs/BranchLab_13A_Profile.json`。大日志继续保存 Z 盘，仓库保存可审查逐样本摘要/配置/sha256 与复现命令。请不要提交连接密码、真实服务凭据或全部数据库文件。不要把未经运行的测试标为通过。

## 9. 正确性验收测试（最低要求）

T01 无冲突等价：四策略，真实 SQL 返回顺序、完整 PK、Decimal、重复输入、Unicode、NULL、空表；真实订单与收据，初始模型调用数一致。T02 原始读集完整性：OCC 对非匹配行、空表插入、删除、PK 变更、同值 UPDATE、同一 key 多历史版本均严格拒绝旧尝试；精确值/scale 不被 float 损失。T03 OCC 私有写入：stage 后外部不可见、后续读见自身前缀、不读未来意图、同键重复失败、键冲突、全部成功或全部回滚。T04 锁后新快照：锁等待期间外部 writer 提交后 OCC 必须观察新版本；不得使用旧 RR snapshot；验证持锁后 writer 真阻塞，直至 commit/rollback。T05 2PL 真实阻塞：S/X 锁在模型回调期间持续，writer pg_locks 显示等待；读读可并发，冲突写不能穿过锁；所有锁在终止后释放。T06 幻读与 write skew：两个实际并发连接，逻辑范围和共同 invariant，记录合法提交顺序；OCC 至少拒绝一个过期尝试，2PL 阻塞/死锁后合法重试，不能两个旧观察都提交非法结果。T07 锁顺序与 schema：多关系 OID 排序、反向任务顺序、DDL/权限/关系重建检测，真正 lock_timeout/deadlock/cancel，错误后连接恢复。T08 故障原子性：第二条 INSERT 失败、receipt 写入失败、模型异常、验证异常、取消、连接丢失/未知 commit（可控模拟须明确），无部分写入，未知不重复发布。T09 预算与统计：初次 attempt 与重试模型计数、计划调用、真实物理 commit、失败/超时/拒绝分类、计时覆盖初始建图、无冲突 baseline 不漏计；注入固定等待验证计时；模型未被调用不计。T10 BranchLab 机制隔离：BL-Raw 空掩码删除（全部保留）、空 SVN/reuse、无 internal SQL、严格版本认证、全重启；BL-Semantic real pruning/guard/repair；对 P/G/F/D/W 测试实际发布与 oracle，允许合法不同输出。T11 随机配对：至少 100 个固定 seed 的真实 PostgreSQL 小规模 fixture，四策略与独立业务 oracle；每个 seed 记录实际 writer schedule/commit、schema、模型输入/结果、真实版本（跨 fixture 不比较裸 OID/token）、受控无解/异常；不能用纯 Python 模拟替代数据库。T12 回归与兼容：原 1250 项报告覆盖全部重新执行，若代码冻结且无 native 修改仍跑全部；新增测试正式和至少主要 native compare 构建各通过；记录 ASAN 已知范围，如仅 Python 新基线无需新全库插桩，但 native 有改动需专项；无远程 CI 就说明。禁止将此前的 1239+11 冒充本次单次运行，记录准确命令、时间、commit、版本、失败、跳过和修正。测试先于性能正式样本。

## 10. 13A 最小性能 smoke 矩阵（非论文最终实验）

四策略 × 行数 100/1000 × 场景 N/P/G/F/D/W（至少）× 模型执行模拟延迟 0/100ms；每组一次预热、至少 10 个正式独立样本。预算可分批运行，但必须披露实际完成的矩阵和未测组，不从部分样本推断全面性能。额外计划模拟延迟 0/100/300ms，先选代表 N/P/F/独立高命中分支，传统不加计划延迟；同样报告实际调用。1000 行与 100 行完全相同业务候选及额外非匹配填充逻辑。每个 seed 的策略顺序轮换、同一 PG 配置、相同 CPU/存储/内存/数据规模/索引/统计设置；避免后台测试并行、诊断 instrumentation 混入正式计时。fresh 每样本清洁目录（必要时独立数据库），growing 持续保留历史（明确 catalog node/edge 数、大小）；分别报告，不混合。禁止清理一类策略却让另一类目录无限增长。主 smoke 优先 fresh，growing/5000/10000 容量探测单独记录，13C 再完整扩展。1.19 validated 1MiB 限制不更改，超限拒绝纳入容量报告。每个样本单独真实业务事务和实际 writer；不要重复读取已提交 receipt 作为新的成功事务。

锁相关性能使用独立线程/连接请求 writer，所有策略同样调度时点（如初始 Q1 完成后发起请求；另有初始完整执行后、最终加锁前/后），不强制 2PL writer 在持锁阶段提交。场景 N 不注入等待。主动冲突场景记录各策略实际读/写/commit 时间，报告 writer 成功/阻塞/超时，与 agent 成功共同统计。若只比较成功事务 latency，旁边必须同时给成功率、失败原因和失败耗时，不把被阻塞的 writer 成本忽略。2PL 锁内模型等待是实际代价，不额外人为延迟；OCC/BL 无锁阶段同样执行模型延迟。13A 并发 smoke 至少两 agent 在共享业务关系上运行相同任务，另记录 writer latency；不宣称吞吐饱和。13C 再增加 1/2/4/8/16 worker、冲突比例、热点、模型执行 DAG、模型延迟与 open/closed-loop 驱动。

## 11. 指标与报告格式

逐样本 JSON（建议 JSONL 原始 + JSON 汇总），字段：`schema_version, engine, config, repo_sha, pg_version, build_mode, workload, seed, sample_index, warmup, randomized_order, catalog_mode, fixture_signature, logical_id, outcome, reason, sqlstate, actual_business_rows, oracle_pass, logical_total_ms, setup_ms, initial_execution_ms, initial_plan_ms, repair_ms, validation_ms, lock_wait_ms, lock_hold_ms, commit_ms, receipt_ms, cleanup_ms, schedule_wait_ms, attempts, whole_restarts, local_repairs, validation_attempts, final_attempts, model_calls, plan_calls, model_input_bytes, plan_input_bytes, actual_read_rows/cells, logical_checks, business_scan_count, metadata_spi (if measured), writer_outcome, writer_latency_ms, writer_commit_order, trace, actual_modes, fallback_reasons, catalog_before, catalog_after, capacity_reject, memory_proxy`。无法测量填 null，不填 0。baseline 不存在的 SVN/bitmap 字段不适用；业务读行与依赖 cell incidence 分列；模型调用次数、语义计划调用次数分列；实际 CPU/IO 和代理指标分列。锁计时边界说明，至少实际 first request 到 all locks acquired、all locks acquired 到 COMMIT/ROLLBACK、可测等待；2PL 模型等待在持锁内，OCC/BL 最终锁持有阶段单列；无测量时不凭估算。`pg_locks`/`pg_stat_activity` 用于正确性及独立诊断；auto_explain 分离，不能混入正式样本。实际 DML 与 oracle 验证若在主边界后须统一报告，不让某个策略免费承担额外测试。

汇总成功数/所有尝试、写冲突阻断、读认证拒绝、超时、无可行解、模型异常、容量拒绝、UNKNOWN、真实重试数、吞吐（共享并发窗口内完成的逻辑事务/秒，另外列成功吞吐）、p50/p95、失败延迟、配对差值及比率。10 样本 nearest-rank P95 等于最大值，不声称稳健尾部；13C 增大样本并使用置信区间/重复 trial。不得平均单次加速比冒充总体加速；标明 ratio of medians 与 paired median 的区别。所有收益需报告分母、样本量、配置。zero-delay 与 synthetic-delay 分开。不存在业务错误提交才能进行性能主张；若发现正确性失败立即停对应实验并保留样本，修正后固定新代码完整复跑。报告失败不是删除失败。

## 12. 验收门槛、交付与后续衔接

硬门槛：独立 T-OCC/T-2PL 不依赖 BranchLab 图或语义计划；真实 PostgreSQL 锁、完整读集、范围、私有写入与原子发布；同一事务任务和 provider；四策略实际成功/失败均经独立 oracle；无非法提交、无部分发布、未知提交不重发；T01–T12 和原回归通过；至少 100 个配对 seed；主计时含初始执行及所有恢复；原始样本、环境和复现命令齐备；所有不适用/未完成明确标记。性能烟测不设 BranchLab 必须胜出的门槛，也不为追求结果改变基线。若旧版本极端慢查询重现，单列真实样本和 nested EXPLAIN；可以修复明确错误计划但冻结版本、为所有受影响组复测，不能只优化语义组。报告至少包含四组定义、同任务证明、锁证据、OCC 完整验证证据、成功与失败分布、初始成本、模型/计划调用、典型 P/G/F/D 处理、真实提交结果及限制。任何未完成测试给出阻塞与复现步骤，不宣称全面验收。

13B 预留配置矩阵但不提前实现消融：Raw、C1-only、C1+C2、C1+C2+C3（以及固定 C1/C2 比较 eager/conditional C3）；需要确保 C1 与 C2 正交对照、空 SVN 时 C1 保留路径真正生效、禁用 C3 意味着完整重启而非仅禁用参数化契约；单独消融 Batch/Frame/Frozen/Validated 作为工程变量，不冒充 C1/C2/C3 研究贡献。13C 使用完整端到端和真实并发，公平调优，真实 LLM 可选并单独披露语义充分性、成本、token 和随机性。完成本任务后提交并给出 commit sha，等待审查后再开始 13B。
