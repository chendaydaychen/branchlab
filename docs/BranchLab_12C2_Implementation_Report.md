# BranchLab 12C2 冻结图认证复用

基线 `297acf3309c0db56686c0c3cfdd654c9708b12df`（1.14）。实现 `4f94829a920a4ba46feb8ea3cb429dc58a5bd6ac`（1.15）。在 Ubuntu WSL、PostgreSQL 16.6、UTF-8 和 C locale 中验证。

1.15 为已建立或新建立的 G2 保存受保护的 UUID 标记。冻结目录的 INSERT、UPDATE、DELETE 使用语句级触发器，按受影响的图更新标记。UPDATE 覆盖 OLD 和 NEW，TRUNCATE 删除标记。依赖目录包括 `graphs`、`relations`、`nodes`、`edges`、`shared_sets`、`set_positions`、`edge_effective_sets`、`core_graphs`、`semantic_plans`、`semantic_nodes`、`semantic_graphs` 和 `semantic_route_coverage`。这些目录的所有列均触发失效。PWS、谱系、托管代数和回执走原有逐次校验。

每个后端保留一个已提交的冻结图缓存，最多另有一个待提交对象。查找核对数据库、图创建身份、登录角色、后端启动、G2 事务身份、标记版本和托管活跃代数。冷路径运行完整静态认证并从核验过的定义编译 AST。正常增量轮再建立独立的 ERS 计数、按表选择的键和列，以及逻辑过滤模板。当前私有意图键、关系目录、权限、主键清单、逻辑范围和业务行按次读取。实际启动修复时执行原有补证。路径和 gate 继续由原 SQL 计算。

最终 RC 在静态预检中锁住版本标记，核对调用快照和加锁后的身份，再进入业务强锁及 12B 完整认证。每个证书重新计算路径、绑定观测和 guard 结果。RR 使用其自身快照可见的版本。提交回调提升待提交对象，回滚回调释放它。保存点走原路径。取消、发布、释放或激活时逐出本地对象。任意超级用户绕过（例如禁用触发器或直接伪造系统目录）在此模型之外。

## 验证

正式构建全量 850 项通过（184.51 s）。之后新增的标记锁验证在正式构建单独通过。对照构建全量 851 项通过（198.08 s）。有效测试均零失败、零跳过。100 个种子（2500–2599）使用真实暂存图、按边剪枝、多目标和跨行绑定。各图运行四轮真实 RR，更新 Numeric 或 NULL 后重新求值，并执行真实最终提交。专项验证回滚后冷建、冻结目录变更失效、常规角色写入限制、迁移回填和回滚、终态重复回执，以及最终发布事务持锁期间元数据写入等待。旧 grouped_cleaning 实际发布了 `fill_20`。

首次暖轮暴露 AST 分配到 SPI 调用上下文的问题，第二次求值导致后端退出。修复后在读出元数据时显式恢复缓存分配上下文，并在每次求值后释放其独立的临时上下文。定向测试和正式全量回归均在修复后的构建运行。

仍缺逐表针对 INSERT/DELETE、跨图 UPDATE、级联和 TRUNCATE 的专项矩阵，固定 RR 快照与 RC 预检竞争的双屏障测试，以及容量超限、ASAN 和 Valgrind。现有升级专项以 1.15 二进制运行旧目录，固定 1.14 二进制用于性能实验。300 多次暖轮中检查的是每个图的缓存分配字节稳定性。缓存字节和后端 RSS 是不同指标。

## 1000 行订单基准

三组在独立 UTF-8 实验数据库中顺序运行，各组对直接提交和四轮 RR 后提交分别使用 10 个独立逻辑事务。每轮由另一连接真实更新价格，最终实际发布。每条直接提交均为冷路径。四轮组保留每图第一轮冷数据及其余三轮暖数据，共 30 个暖样本。配置为 PostgreSQL 16.6、`jit=on`、`work_mem=4MB`、`shared_buffers=128MB`、`autovacuum=on`。数据库各自保留图历史，图规模、各阶段耗时和全部样本记录在 JSON 中。

| 指标，毫秒中位数 / p95 | 1.14 基线 | 1.15 reference | 1.15 native |
| --- | ---: | ---: | ---: |
| 无前置 RR，最终提交 | 309.11 / 321.16 | 333.43 / 404.52 | 325.41 / 359.66 |
| 第一轮 RR | 137.09 / 2791.45 | 4227.90 / 4417.08 | 4330.05 / 4623.77 |
| 后三轮 RR | 137.33 / 2772.12 | 4198.89 / 4870.77 | 4115.73 / 4221.18 |
| 四轮后最终提交 | 247.99 / 290.06 | 329.83 / 390.75 | 203.47 / 209.77 |
| 四轮和最终提交总耗时 | 798.71 / 11383.92 | 14465.24 / 19036.83 | 15742.85 / 17044.36 |

1.15 暖轮的计划阶段含版本检查从 58.06 ms 降到 1.99 ms。四轮后的提交静态预检从 104.87 ms 降到 1.54 ms。全部 30 个生产暖样本的完整审核、选择器构建和 AST 重编译次数为 0，每轮实际求值 1 次。四轮后的最终认证实际求值 3 次。典型缓存占 131072 字节。各组实际提交 20 笔订单，四轮组的最终提交相对同版本参考下降约 38%。

暖观察端到端中位数仅改善约 2%，完整四轮总耗时未达性能目标。两个 1.15 实验库的动态物理比较中位数约为 1.35 s，部分轮次还有更大的其他开销。1.15 两组单次冻结的最慢样本超过 80 s，所有耗时均保留。首轮和最终提交的样本内加总中位数为 4528.85 ms（native）和 4563.41 ms（reference）。目录状态和执行顺序可能影响这些结果，当前数据不足以确定稳定回收点。无前置 RR 的 G0 初始化中位数约为 1026、2542、2923 ms，含目录触发器构建成本的 1.15 样本明显退化。根因尚未通过独立计划和触发器计时隔离。

未运行逐样本重置目录、交错构建顺序、其他轮数及表宽、5000/10000 行和扇出矩阵。JSON 记录了各静态调用计数及业务取数阶段统计。逐类 SPI 计数、触发器单独成本和动态比较慢样本的 EXPLAIN 尚未覆盖。

[基准原始数据](BranchLab_12C2_Benchmark.json)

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
python3 -m benchmarks.frozen_graph_runtime_reuse --rows 1000 --rounds 0 4 --output /tmp/branchlab-frozen-native.json
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" BRANCHLAB_FROZEN_RUNTIME=compare BRANCHLAB_CERTIFICATION=compare install
python3 -m pytest -q -rs
python3 -m examples.grouped_cleaning
```

同版本参考构建使用 `BRANCHLAB_FROZEN_RUNTIME=reference` 并安装 1.15 目录。固定基线从 `297acf3` 构建共享库，在独立测试数据库安装 1.14 目录并将 `branchlab_g0.call` 指向该共享库。升级前后的编译选项需先清理 PGXS 产物。
