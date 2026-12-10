# BranchLab 12C2F 冻结图性能回归修复

工程基线为 `1fa6d1148220468e94d35c4da87f57c0ebebe978`（1.15），固定历史对照为 `297acf3309c0db56686c0c3cfdd654c9708b12df`（1.14）。实现使用 `39253cb`、`e760e5d` 和 `0671ecb`。实验在 Ubuntu WSL、PostgreSQL 16.6、UTF-8 和 C locale 中完成。

## 诊断与修改

实际嵌套执行计划将约 103 秒的冻结慢样本定位到 `get_semantic_context` 的绑定候选 SQL。在同一图中，边、共享集合、位置和 DataNode 的连接先按 graph 扩大候选集合，随后移除约 5.01 亿组候选。关闭 JIT 的独立诊断仍超过 103 秒。改写先按边取得共享集合及其位置，再按 DataNode 主键验证图归属。保留了原排序和按边、键、列计算的历史版本歧义证据。修改后的增长目录诊断中，该 SQL 耗时 109.43 ms，整个冻结阶段 703.44 ms。

在不同目录状态中，传播阶段的端点类型检查查询耗时最高约 4.55 秒。将原来的两次 graph 加 ID 多表连接改为按边对两个全局节点主键分别取值，保留原边类型和端点类型谓词。稀疏物理观察从冻结 ERS 的节点 ID 驱动查询，仍核对图归属、READ、关系和列。对照构建对同一帧执行原 SQL 并逐字比较有序 JSONB 结果。新计时将原 `physical_compare_ms` 拆为帧参数、私有写入观察、物理观察和解码。原历史 1.15 的 1.35 秒复合比较在修改前的两次 1.15 诊断中未复现。固定 1.14 的一部分增长样本复现了毫秒和秒级两种区间。完整的内部阶段计时和代表性 nested EXPLAIN 计划随附。[执行计划](BranchLab_12C2F_Profile.json)

1.16 的 revision 触发器使用固定 SQL，从 transition rows 收集当前语句影响的图，按图 ID 加锁并更新 UUID。覆盖 1.15 的全部 12 张依赖表、各列和原事件类型。首次创建 marker 时更新图根行。元数据写入先按序取得图根锁，在 RC 下随后用独立语句更新 marker，在旧 RR 下遇到已更新的根行则拒绝。升级更新已有 UUID。READ 边按行批量插入，保持 DataNode ID 顺序。首次将 WRITE 同时批量化导致原故障注入测试失败，随后恢复每条 WRITE 的语句边界。最终修订也恢复了重复 READ 插入保留现有边数据的语义。

## 回归

最终版本的正式构建和对照构建各通过 853 项，分别用时 183.44 s 和 202.64 s，均无失败或跳过。原 108 个增量差分种子、100 个语义规则种子，以及 RR 修复、最终发布和回执测试均包含在套件内。新增测试覆盖旧 RR 写入与首次 marker 发布的冲突，以及 1.15 目录升级回滚保留旧 UUID、升级提交撤销暖缓存。初次正式回归 852 通过、1 失败，失败是 WRITE 批量化改变故障注入边界，修复后复跑。旧 grouped_cleaning 实际发布 `fill_20`。

F05 的逐表 INSERT/DELETE、跨图移动与 TRUNCATE，F08 的 RC 身份初读与标记锁之间双屏障，缓存容量故障、100 轮单图压力和内存检查工具未补齐。现有 `pins_revision` 仍验证实际最终事务阻止元数据撤销。升级专项用新共享库运行旧目录。

## 1000 行真实订单

各构建使用独立初始空 UTF-8 目录，依次累积 0 轮、1 轮和 4 轮的真实图历史。1.14 匹配基线运行 0 和 4 轮，故 4 轮进入时的累积目录规模有差异。各组首样本保留并从正式统计排除，每组 10 个正式独立逻辑事务。暖轮以四轮组中后三轮计算，共 30 个观察样本。配置 `jit=on`、`work_mem=4MB`、`shared_buffers=128MB`、`autovacuum=on`、`plan_cache_mode=auto`。实际发布订单为 `(1001, A, X)`。脚本同时记录冻结子阶段、客户端 BEGIN/调用/COMMIT、外部 UPDATE 和全流程。阶段计时按样本记录。

| 指标，毫秒中位数 / p95 | 1.16 reference | 1.16 native |
| --- | ---: | ---: |
| 零轮 G0 setup | 1118.52 / 2200.48 | 1095.05 / 1155.37 |
| 零轮直接提交 | 338.50 / 369.21 | 318.85 / 345.79 |
| 一轮加提交 | 504.69 / 586.43 | 472.52 / 488.97 |
| 四轮组 G0 setup | 1946.88 / 2162.08 | 1978.35 / 2054.82 |
| 四轮组冻结 | 613.25 / 704.85 | 534.47 / 609.99 |
| 四轮组冷观察 | 176.24 / 191.03 | 274.78 / 281.04 |
| 暖观察 | 176.69 / 189.45 | 129.48 / 144.02 |
| 暖观察物理比较 | 5.89 / 6.76 | 5.73 / 7.02 |
| 暖计划含 revision | 35.48 / 39.86 | 1.94 / 2.94 |
| 暖提交 authority preflight | 99.61 / 103.34 | 1.61 / 2.01 |
| 四轮后最终提交 | 294.91 / 312.01 | 216.28 / 252.48 |
| 四轮加提交 | 1009.12 / 1062.62 | 882.01 / 968.66 |
| 四轮完整流程含构建 | 3627.51 / 3957.04 | 3455.51 / 3576.09 |

零轮 G0 中位数相对匹配 1.14 的 1011.03 ms 增加约 8%。目录增长后，1.16 两个构建的 G0 仍接近 2 秒。当前实验没有独立隔离触发器累计成本，目录状态也影响阶段差异，因此整体性能只部分验收。暖观察、暖最终提交、复合比较和四轮观察加提交的主要中位数与尾部目标达到。固定轮数的同版本总耗时显示一轮已可观察到适度收益，四轮收益更大，现有样本不足以确定稳定回收点。

1.14 四轮加提交中位数与 p95 分别为 11340.17 和 16839.28 ms，完整流程为 21107.16 和 91104.76 ms。该组物理比较中位数为 10.13 ms，p95 为 1412.47 ms，传播加载中位数为 2601.65 ms。1.16 直接提交及四轮基准在 `e760e5d` 上采集，随后 `0671ecb` 修改了常规基准未触发的重复 READ 冲突分支。诊断的 1.16 样本采于 READ 批量化之前。旧 1.15 的两组完整样本保持原样。[1.15 历史原始数据](BranchLab_12C2_Benchmark.json)

100 行补测每组同为 10 个正式样本，继续使用原实验库。1.14、1.16 reference 和 1.16 native 的零轮生命周期中位数分别为 70.97、77.54 和 78.85 ms。四轮加提交分别为 396.72、309.24 和 288.42 ms。

单独创建的 1.16 诊断库只执行 G0 到 seal，marker 表初始为空。通过管理员 DDL 交替启用或停用 12 张表上的四类 revision 触发器，首对预热，每种状态 5 个正式样本。开启时中位数 1096.49 ms，停用时 866.90 ms。该库未执行 G2 或业务发布，测试结束恢复触发器并删除诊断库。结果衡量空 marker 目录下整组触发器的开销。

正式计时为分库顺序执行。未完成交错构建顺序、每对样本重置目录、1.15 两个构建的匹配重跑、全保留和 20 列矩阵，也未完整记录每类 SPI 次数与每个触发器独立总耗时。Profile JSON 保留捕获的相关计划中最快和最慢计划及环境统计。Benchmark JSON 保留每个正式和预热样本。

## 复现

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_native_cert_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_native_cert_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" install
python3 -m pytest -q -rs
python3 -m benchmarks.frozen_runtime_regression --rounds 0 1 4 --samples 11 --output /tmp/branchlab-c2f-native.json
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" BRANCHLAB_FROZEN_RUNTIME=compare BRANCHLAB_CERTIFICATION=compare install
python3 -m pytest -q -rs
python3 -m examples.grouped_cleaning
```

参考构建用 `BRANCHLAB_FROZEN_RUNTIME=reference` 并安装 1.16 目录。固定 1.14 用 `297acf3` 构建的共享库和原版目录，通过独立数据库的入口绑定该共享库。诊断使用官方 PG16.6 源码的 auto_explain，通过 `--auto-explain` 传入共享库路径，另用 `--explain-ms` 和 `--jit off` 控制诊断。常规性能运行未启用该插件。

[基准样本](BranchLab_12C2F_Benchmark.json)
