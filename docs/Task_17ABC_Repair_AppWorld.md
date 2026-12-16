# 17A–C　谓词修复与语义验证

在 node3 独立 PostgreSQL 16.6 实例运行。每次模拟推理等待 3000 ms，规则由确定性代码提供。每个配置跑一次，共 28 个请求。观察目标是已有局部修复能力时，决策级验证还能少做多少次推理。样本量只支持分析这些具体执行，不能估计尾延迟或稳定加速比。

对照 T-Repair 借鉴 [MV3C 第 5–6 节](https://arxiv.org/pdf/1603.00542) 的依赖失效和修复机制。它在 PostgreSQL 上重新验证匹配行的键、值、版本及集合变化，检查写键冲突。发生读冲突后释放锁，重建 SQL 证据和暂存写，复用独立推理分支，重算失效节点及其后代，重新加锁认证。采用项目的 OCC 提交路径，未运行 [MV3C 原生引擎](https://github.com/epfldata/mv3c)。重放会覆盖部分读集和验证计时，故只比较完整耗时、累计调用和修复次数。

| 场景 | T-Repair 秒 | 语义方案秒 | 调用次数（对照→语义） | 修复次数（对照→语义） |
|---|---:|---:|---:|---:|
| 航空共享容量 | 24.307 | 12.575 | 20→12 | 6→2 |
| 仓库共享容量 | 24.391 | 12.873 | 20→12 | 6→2 |
| Retail 库存，任务 0 | 15.114 | 9.540 | 5→3 | 1→0 |
| Retail 库存，任务 1 | 15.114 | 9.491 | 5→3 | 1→0 |
| Retail 改价，任务 0 | 12.133 | 12.881 | 4→4 | 1→1 |
| Retail 改价，任务 1 | 12.114 | 12.910 | 4→4 | 1→1 |
| AppWorld 阈值保持 | 6.052 | 3.227 | 2→1 | 1→0 |
| AppWorld 跨越阈值 | 6.056 | 6.377 | 2→2 | 1→1 |

## 判定依据

- 17A 使用航空改编场景和仓库场景，与 BL-Set 比较。前两行为四并发批次总跨度与累计次数。两种策略均通过批次提交顺序和业务审计，航空均履约 2 单、满座拒绝 2 单，仓库均主备各 2 单。四个批次均无整笔重启。并发推理可重叠，不能用累计减少的调用数直接换算批次耗时。
- 17B 使用 τ-bench Retail 的两个任务，版本 59a200c6d575d595120f1cb70fea53cef0632f6b，与 focused 语义配置比较。外部更新均先提交，8 次单任务执行均通过项目核验。库存组对照已保留键盘选择，改价组还保留了温控器选择。改价时两边都需要补一次推理，语义方案平均多用 0.77 秒。
- 17C 使用 [AppWorld](https://aclanthology.org/2024.acl-long.850/) 训练任务 07b42fd_1，与 BL-Semantic 比较。将搜索结果投影到 PostgreSQL，对已读候选逐行验证阈值两侧的成员关系。只注入已有行的更新。四次均通过独立 SQL 完整集合检查。阈值保持时将结果回放至官方环境，两种策略均通过官方评分。跨越阈值时官方初始数据与更新后的数据库不同，只做 SQL 核验。计时在独立进程内进行，排除官方环境冻结时钟的影响，也排除数据准备、登录、关注操作与评分。该结果只覆盖一个任务的数据库决策阶段。

## 复查

在配置好项目 DSN 和 Python 路径的 node3 仓库执行，使用空输出目录。最后一条在已安装 [AppWorld](https://github.com/StonyBrookNLP/appworld) 0.1.3.post1、psycopg 和官方训练数据的 Python 3.11 环境下，从 AppWorld 数据根目录运行，仓库根目录加入 PYTHONPATH。

```bash
python -m benchmarks.task13.shared_capacity --upstream ../14l/tau --modes T-Repair BL-Set --out ../17a/main
python -m benchmarks.task13.tau_native --upstream ../14l/tau --modes T-Repair focused --cases stock price --out ../17a/retail.jsonl
python -m benchmarks.task13.appworld_follow --out ../appworld.jsonl
```

WSL 下检查归档与样本矩阵。输出末三列依次为秒数、调用数和修复数。

```bash
root=/mnt/z/BranchLab-Experiments/results/17a-node3
(cd "$root" && sha256sum -c SHA256SUMS)
python3 benchmarks/task13/check_repair_comparison.py "$root"
```
