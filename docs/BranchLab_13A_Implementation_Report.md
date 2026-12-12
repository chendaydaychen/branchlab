# BranchLab 13A 实现报告

## 实验合同

四种策略执行同一个订单 DAG 和确定性选择模型。订单依赖服务器价格、内存和物流承重约束。独立检查器读取真实订单，用受控写入顺序对应的业务状态验证合法性。2PL 代理先提交时使用写入前的状态，其他策略的冲突写入已在最终提交前完成。状态检查、fixture、连接建立和清理单独计时。主计时从首次尝试开始到最终确认，覆盖建图、读取、模型、计划、重启、局部修复、提交和重试间隔。

| 策略 | 实现 |
| --- | --- |
| T-2PL | RC 物理事务，全部已声明的表按 OID 顺序获取 SHARE 或 SHARE ROW EXCLUSIVE，跨模型调用持锁至结束 |
| T-OCC | 分步 RC 观察完整外部关系和有序私有前缀，最终在全部关系锁到手后用新语句统一采集当前帧，比较完整行、PK、真实版本和逻辑匹配 |
| BL-Raw | 原生 G0 与空计划，strict_version，认证拒绝后从头执行 |
| BL-Semantic | 原生 1.19 semantic_commit，incremental observation、full replay、batch 物化、legacy/full 计划 |

传统策略共用参数化 SQL、精确 JSON 和独立原子收据。OCC 的验证用同一锁后帧重建各历史读的私有可见性，不发逐行 SQL。2PL 使用真实 INSERT 和 PostgreSQL 的自产读取。两者不查询 BranchLab 图目录。此模型限于静态声明的普通关系、受控单表读取和完全指定的 INSERT。保守 2PL 的锁粒度为关系，对写索引和幻读的保护来自正常 PostgreSQL 表锁冲突。

## 调度与口径

外部写入独立连接在 Q1 后请求，订单键碰撞改在 Q4 后。2PL 用 pg_locks 和 pg_blocking_pids 证实等待后放行代理，另外三组等待真实外部提交，记录不同提交顺序和 writer 耗时。共享并发用两条连接对同一 schema 运行，50/50 的固定屏障只同步开始。其吞吐是观测窗口样本。调度 Git 版本与逐样本原始文件的 SHA-256 随发布记录保存。

默认初始加三次恢复预算，数据库 lock_timeout 3 s、statement_timeout 与 idle timeout 15 s。传统完整重启和已完成的 BranchLab 局部修复分别计数。原生刷新内部探测仍遵循自身有界状态机。90 s 期限在调用边界合作式检查，单条 SQL 或锁由对应数据库超时限制。未知提交终止自动重试。传统策略可用独立收据和完整业务行确认，回执丢失测试采用提交后模拟。BranchLab 以原有确认协议为准，无法确认时归为未知。

真实行与键比较保留 SQL NULL、Unicode、Numeric scale 和复合键 PostgreSQL JSONB 排序。完整业务写入观测使用提交后独立连接。基线单独记录锁获取、持有及最终验证耗时。BranchLab 原生锁持有时间使用其可取得的阶段字段与物理 COMMIT 耗时作为近似，回执查询未从原客户端总耗时中独立拆出。Python 客户端的 JSON 传输与解码和原生 C 计算开销均计入相应策略耗时。缺少统一读取行数、SPI 或 RSS 观测的字段保留为空。

## 复现

运行于 Ubuntu WSL、PostgreSQL 16.6、UTF8、扩展 1.19。设置 PGHOST 和 PGPORT 指向专用实例，BRANCHLAB_G0_DSN 和 BRANCHLAB_TASK_DSN 指定同一个测试数据库中的普通角色，BRANCHLAB_G0_ADMIN_DSN 指定该库管理员。原始 JSONL、测试记录和 DB 文件存放在 Z 盘。

```bash
export PYTHONPATH=.
export TASK13_TRACE=/mnt/z/BranchLab-Experiments/results/13a-cases
mkdir -p "$TASK13_TRACE"
python3 -m pytest -q -rs --tb=short
result_dir=/mnt/z/BranchLab-Experiments/results
python3 -m benchmarks.task13.benchmark --matrix main --out "$result_dir/13a-main.jsonl"
python3 -m benchmarks.task13.benchmark --matrix plans --out "$result_dir/13a-plans.jsonl"
python3 -m benchmarks.task13.benchmark --matrix capacity --samples 0 --out "$result_dir/13a-capacity.jsonl"
python3 -m benchmarks.task13.report --out docs/BranchLab_13A_Benchmark.json \
  "$result_dir/13a-main.jsonl" "$result_dir/13a-plans.jsonl" "$result_dir/13a-capacity.jsonl"
```

正式性能测试在完成回归后串行运行，fresh 每个策略每个样本建新库，初始化和清理在主计时之外。每个种子使用相同业务参数、固定写入场景及模型延迟，并以固定种子打乱策略先后。

## 正确性验证

原有 1250 项生产库回归全部通过。新增测试在生产和对照库各通过 144 项，分为 115 项基础与配对、26 项并发与计时、3 项精确类型。计时汇总修正后，两个库各复跑了其中 10 项计时测试。对照库固定既有的冻结运行时与认证 compare 扩展。详细命令、原始日志校验和值域见 [验证记录](BranchLab_13A_Validation.json)。

100 个固定种子各执行四种策略，共 400 条真实历史，每种构建独立运行。实验还包含 1、4、16 个独立或有控制依赖的目标、同一 schema 上的双代理、非匹配完整读集变化、自产前缀、逐条失败回滚、锁后新快照、死锁与 timeout。复合键样本验证了数据库排序、Unicode、NULL 和保留小数位的高精度 Numeric。业务校验允许满足约束的不同结果。

第一次旧回归运行中断，随后完整重跑。首次性能启动时 Decimal 和 float 的原生与客户端计时字段相加失败。修改汇总后重新从首个样本开始，旧原始样本和失败日志单列，最终矩阵只汇总修正后的版本。13A 的变更位于 Python 实验框架。既有 ASAN 证据属于先前的 12C3C 扩展测试，本轮执行了普通和对照验证。

[进程阻塞与共享事务记录](BranchLab_13A_Profile.json) 保存实际 pg_locks 阻塞证据、锁申请模式、writer 时间线和四种策略的双代理观察窗口。关系级锁粒度会让同一订单表的写事务竞争，即使它们写入不同键。

## 正式样本结果

主矩阵含 960 个正式样本，840 次提交和 120 次预期的订单键冲突阻断。补充计划延迟和独立分支矩阵另有 600 个正式样本，全部提交。下表为 fresh 1000 行、零模拟延迟的端到端中位数，单位 ms。逐样本、P95、失败分布、配对比率和 writer 耗时随数据发布。[基准数据](BranchLab_13A_Benchmark.json)

| 场景 | T-2PL | T-OCC | BL-Raw | BL-Semantic |
| --- | ---: | ---: | ---: | ---: |
| 无冲突 | 29 | 50 | 1344 | 2020 |
| 品牌变化 | 30 | 100 | 2868 | 2045 |
| 守卫仍成立 | 30 | 100 | 2855 | 2030 |
| 价格越界 | 30 | 98 | 2883 | 4065 |
| 承重不足 | 30 | 97 | 2881 | 4020 |

品牌与守卫场景的语义策略各执行两次模型调用并避免完整重启。价格越界修复只重跑一个模型，承重不足修复会调用两个模型。语义策略在后两组还重新生成三类计划。2PL 的时间包含锁内模型执行和调度等待，外部 writer 的完成时间单独计量。

独立分支首次实测发现请求中的关系名拼写与回放不同，三个计划族均按全量重新生成处理。仅在可选 Validated 适配中调用 PostgreSQL format 生成与回放一致的限定名。补采同一组后，真实修复保留了三类计划，含初始化的计划回调从六次降为三次。每次计划模拟等待 300 ms 的两个样本组中位数分别为 2659 和 1716 ms。复现补采使用 `--matrix hits`，汇总时加入 `13a-hits.jsonl`。

容量组每策略每规模只做一次探测。5000 行 BL-Raw 耗尽恢复预算并返回语句超时，超时发生于原生 READ 边写入。10000 行 BL-Raw 和 BL-Semantic 分别在约 25 s 和 53 s 提交。这些数据未形成容量分布。另有独立 1000 行 BL-Raw 承重场景的嵌套执行计划，采样命令的日志阈值为 200 ms。该次约 3.1 s，未重现正式样本中约 10 s 的长尾，因此具体长尾归因仍待验证。

正式计时覆盖 fresh 目录，growing 入口可用于后续测量。共享并发证据仅覆盖每策略一次双代理窗口。容量探测使用主配置，Validated 的大表超限由 12C3C 独立实验记录。取消、回滚、锁释放和传统收据确认均在本地 PostgreSQL 验证。计时注入采用本地固定等待。
