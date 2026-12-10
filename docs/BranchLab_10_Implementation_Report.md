# BranchLab 10 最终认证与原子提交

基线为 `7c105135ead0d2811fd1a63ba10707d56de6df79`。实现、测试和原始数据提交为 `9168120e3442939a2a2aaafdb76ab2413201a7ca`。实验在本机 WSL2 使用 PostgreSQL 16.6 和独立 UTF8 库 `branchlab_commit_test`。

扩展 1.10 由原生代码认证活跃 generation，并将该版本的私有 INSERT 意图与回执写入同一个 PostgreSQL 事务。物理 COMMIT 前回执显示 PUBLISHED_PENDING_COMMIT。COMMIT 后同一会话可读取稳定回执，同代数同模式的重复调用返回原结果。回执使逻辑事务进入终态。目录和回执保留以支持诊断和幂等调用。连接丢失时驱动区分确认提交和未知提交结果，恢复范围限于原会话协议。

最终步骤按 OID 顺序，由登录用户对注册业务表取得 SHARE 或 SHARE ROW EXCLUSIVE 锁。获取所有锁后，一条 read/write SPI SELECT 读取同一 RC 快照。随后对每条历史 SQL 验证原始 READ 行、列值、完整键集合、有序结果和私有意图前缀。严格模式同时要求物理版本一致。精确刷新模式允许完全相同的原始帧拥有新版本，回执分别保存实际历史和当前 token。比较保留 Numeric 小数表示。锁权限与表权限按 PostgreSQL 16 检查。[LOCK](https://www.postgresql.org/docs/16/sql-lock.html) · [SPI_execute](https://www.postgresql.org/docs/16/spi-spi-execute.html)

最终认证独立读取 G0。09C 判断全部 VALID 后，原始数据仍可能变化。此时驱动释放最终锁，在新 RR 中复用 task08 的同一观察帧做原始检查，并按预算刷新候选。新候选重新生成实际 SQL、模型结果、语义规则与私有写集，然后再次取得最终锁认证。原生最终入口要求显式顶层 READ WRITE READ COMMITTED。正常驱动拥有该物理事务及超时设置。

## 双连接验收

- 外部先后修改 A.price 和 B.weight，实际激活 generation 1 的 B/X 和 generation 2 的 B/Y。最终提交只写入订单 1001 的 B/Y，回执引用 generation 2 的意图。
- A.price 从 8000 改为 9000 时，固定语义门允许准备轮保持 VALID。严格认证返回 REFRESH_REQUIRED。候选刷新后实际提交 A/X。外部 A.brand 在准备完成与取得最终锁之间变化时得到同样的拒绝和刷新流程。
- 无值变化更新与变更后恢复分别验证了严格拒绝和精确刷新成功。回执含旧、新真实 token。历史 G0 保持冻结。
- 双连接观察了真实 pg_locks 等待。写者通过 COMMIT、ROLLBACK 或同键 INSERT 结束时，最终读分别发现变化、成功提交或返回 WRITE_BLOCKED。锁持有期间其他连接可以读取已提交内容，竞争 DML 等待或超时。
- 回执写入故障发生在两条真实 INSERT 之后，物理事务回滚全部业务行和回执。两个逻辑事务互读对方的写表时，先提交者完成，后提交者因旧读帧被拒绝。
- 481 项测试全部通过，含原有 458 项与新增 23 项。旧 grouped_cleaning 得到 published=true、reason=committed、winner=fill_20。完整原始结果见 [双连接示例](BranchLab_10_Example.json)。

## 性能观测

每组一次预热和五个独立正式样本。成功样本包含真实物理 COMMIT。订单使用固定模型桩，conditional 与 09B eager closure 使用相同外部更新和最终认证。下表时间单位为 ms，取各轮准备与最终尝试客户端耗时总和。原始数据保存各阶段、模型及规则调用、回执组装、实体写入、物理 COMMIT、拒绝及逻辑历史字节数。

| 场景 | p50 | p95 | 成功提交 / 业务写入 |
| --- | ---: | ---: | ---: |
| 10 源行，1 写 | 24.16 | 24.97 | 5 / 5 |
| 100 源行，10 写 | 86.79 | 94.57 | 5 / 50 |
| 1000 源行，1 写 | 1424.20 | 1453.64 | 5 / 5 |
| 同值更新，严格 | 42.57 | 45.86 | 0 / 0 |
| 同值更新，精确刷新 | 52.93 | 60.59 | 5 / 5 |
| 非核心值变化，精确刷新 | 41.64 | 44.78 | 0 / 0 |
| 同键冲突 | 17.15 | 17.73 | 0 / 0 |
| 语义 TRUE，conditional | 304.80 | 319.85 | 5 / 5 |
| 语义 TRUE，eager | 308.98 | 311.61 | 5 / 5 |
| 两轮订单，conditional | 442.84 | 486.96 | 5 / 5 |
| 两轮订单，eager | 432.31 | 437.13 | 5 / 5 |

两轮订单模型回调中位数为 3 次和 4 次。固定桩下，conditional 总时间中位数较高。1000 行样本显示全量历史认证有明显成本。并发等待和写偏斜由集成测试覆盖，计时样本集中于独立业务表和固定更新序列。历史体积采用逻辑 JSON 字节数，物理索引和页空间未单独计量。[Benchmark 原始样本](BranchLab_10_Benchmark.json)

## 重现

```bash
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_commit_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_commit_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q -rs
python3 -m examples.final_commit
python3 -m examples.grouped_cleaning
python3 -m benchmarks.final_commit --repetitions 5 --output /tmp/branchlab10-benchmark.json
```

配置环境实测全量 75.88 秒。锁等待返回 SQLSTATE 55P03。权限拒绝为 42501，管理员注入的回执失败为 P0001。支持永久普通表、受控 INSERT 和精确类型。认证结论的理论适用范围限于兼容锁定或隔离协议的参与者，并以语义充分性和最终逻辑执行记录可接受为假设。[PostgreSQL 应用层一致性](https://www.postgresql.org/docs/16/applevel-consistency.html)
