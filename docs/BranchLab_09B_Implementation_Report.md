# BranchLab 09B 实施报告

2026-12-10。起始基线为 `c68080023826045e7637af77dbc42c048ebf0478`，实现、测试和实验数据提交为 `b15d04cfa920b085c8c54dd2ac4a51cbf69817b2`。本报告单独提交。交付分支为 `semantic-cc`。

## 执行与证据

扩展 1.8 在同一个显式 READ WRITE REPEATABLE READ 事务内执行一次 task08，再按原图执行顺序生成独立 staged 候选。服务端记录顶层 xid、原图、验证 ID 和快照。原图会话身份和行锁贯穿所有操作。候选由专用接口管理，普通接口仅允许诊断。完成后封存候选 G0，返回 CANDIDATE_READY、执行 ID 映射、初始状态、决策与证据、私有写集及 `authoritative_for_commit=false`。误提交半成品后推进接口拒绝继续，原会话可以 discard。回滚撤销本轮候选。

1.8 的 staged 事件保存原始请求。重放前比对原事件与真实执行边，并用历史输出重新解析 SQL 模板核对已记录参数。候选按原始有序引用重建完整输入，保留重复引用。每条 SQL 都在候选图真实刷新，包括旧状态为 VALID 的 SQL。写步骤创建新的私有 INSERT 意图，后续读取由候选自己的 PWS 提供。测试比对了原图的 G0、G1、ERS、SVN、G2 和 PWS，并从第二连接检查业务表。

LLM 决策在 C 中产生。INVALID 强制重新执行。完整输入相等且证据可比时采用 REUSE_EXACT。变化输入进入参数化契约检查。每条契约保护一个单字段 ID 输出，显式覆盖 DATA_FLOW 或 OUTPUT 边，使用实际匹配结果中的完整主键和外部 READ 证据。覆盖变化的 OUTPUT 时，新输出必须参与当前绑定。固定键采用与原生结果一致的类型和归一化表示。历史和当前谓词共用任务 05 的 Numeric AST，安装时要求历史 TRUE。TRUE 才允许语义复用，FALSE、UNKNOWN 或缺失覆盖转为模型执行。旧 fixed SVN 继续负责各自的物理路径。

候选 LLM 记录带有 executed、reused_exact 或 reused_semantic 来源，并引用原图、原节点和本轮验证。只有 NEED_MODEL 触发 Python 回调。提交结果使用本轮步骤 token，同结果幂等。模型适配器使用 Decimal 保真的 JSON 路径，原始响应可通过 exact_json.loads 拒绝重复键和非有限数。直接 jsonb 接口遵循 PostgreSQL 已解码的 JSONB 语义。

## 实验结果

真实订单例由另一连接提交 A 涨价，L1 用刷新后的完整查询结果选 B。B 重 20 时，L2 从候选 Q1 绑定 B.weight=20，从候选 Q2 绑定 X.capacity=30，实际复用 X。候选 Q3/Q4 返回 B/X，原意图为 A/X。B 重 35 时，契约为 FALSE，L2 实际再执行并选择 Y。完整映射、输入、版本、谓词结果、回调和候选写集见 [订单原始结果](BranchLab_09B_Example.json)。

每组在相同已提交业务状态上以独立 RR 跑 conditional 和 eager，各有一次预热和五个正式样本。eager 入口从自己的真实 task08 eager closure 决定强制模型执行。订单和分支图每轮均刷新 4 条 SQL，生成 1 条私有意图。分支消费者共享服务器、物流 SQL 及上游选定服务器的输出。表中时间为客户端总耗时中位数，单位 ms。

| 场景 | conditional 回调 | eager 回调 | conditional 总耗时 | eager 总耗时 |
| --- | ---: | ---: | ---: | ---: |
| 订单 TRUE | 1 | 2 | 87.4 | 83.9 |
| 订单 FALSE | 2 | 2 | 90.7 | 85.4 |
| 8 个分支消费者，0% 契约通过 | 9 | 9 | 180.8 | 136.8 |
| 8 个分支消费者，100% 契约通过 | 1 | 9 | 158.5 | 131.8 |
| 32 个分支消费者，50% 契约通过 | 17 | 33 | 525.1 | 293.1 |

固定模型桩的执行成本很低，五组 conditional 总耗时均高于 eager。数据可用于分析模型调用次数与当前契约开销的取舍。采样包含 SPI、客户端往返和 JSON 传输。原始记录分开保存 task08 验证、begin、SQL refresh、绑定和 AST、模型回调、结果记录和 finish。计划生成与安装各在每个源图上测一次，单列于样本外。压缩实验规模选用 8 和 32 个消费者，另保留两个订单反例和正例。 [Benchmark 原始样本](BranchLab_09B_Benchmark.json)

## 验收

本机 WSL2 使用 PostgreSQL 16.6、C/PGXS/SPI。独立 UTF8 库为 `branchlab_repair_test`。正常运行使用普通登录 `branchlab_g0_runner`，管理员连接用于隔离升级和原有回归的受控测试。以下命令在仓库根执行。

```bash
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_repair_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_repair_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q -rs
python3 -m examples.grouped_cleaning
python3 -m examples.local_reexecution
python3 -m benchmarks.local_reexecution --repetitions 5 --output /tmp/branchlab09b-benchmark.json
```

全量结果为 449 passed in 64.30s，包含原有 424 项和新增 25 项，零跳过和失败。覆盖候选隔离与诊断、SAVEPOINT 与误 COMMIT、幂等、真实外部并发快照、实际参数重绑、输入顺序和重复、主键碰撞、精确小数、契约覆盖追踪和 1.7→1.8 升级。旧 grouped_cleaning 独立执行得到 published=true、reason=committed、winner=fill_20、ignored_events=1。

## 实现范围

采用首版的完整 SQL 刷新和单契约方案，REUSE_VALIDATED 留作后续优化。旧 1.7 staged 事件继续支持读取和验证，修复要求 1.8 原始模板。具有执行分支含义的控制变化会停止重放，明确记录为顺序依赖的控制支持固定拓扑重放。原生推进要求同一顶层 xid，期限为五分钟。模型调用自身的超时由适配器负责，数据库操作失败时由调用方回滚。修复上限为 1000 个执行步骤和 64 MiB JSON。提交候选元数据后由 09C 接管候选 G1/G2 和激活，业务提交由任务 10 接管。
