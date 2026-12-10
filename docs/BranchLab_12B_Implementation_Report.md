# BranchLab 12B 原生图与批量原始认证

基线为 `2d4f6fd6e16443b39ac402643dbf556959df1279`，扩展 1.12。实现提交为 `902f114d8b8d2c0649998508485a54ccc56fe8aa`，扩展 1.13。本机 WSL 实验使用 PostgreSQL 16.6。

最终提交在业务表强锁前通过四次 SPI 查询装载关系、节点、边和私有意图。C 按原始 READ 边重建各次 SQL 的历史行与私有写入前缀，并在锁后对真实帧建立关系与完整键索引。匹配采用 PostgreSQL JSONB 的哈希、相等和排序语义。精确比较使用 JSONB 的规范文本表示，过滤使用 PostgreSQL containment 和 Numeric 比较。每次 SQL 的历史结果、原始值和逐行版本证据进入同一证书。RR 刷新走同一认证器。G1/G2 结构审计、路径求值、规则编译和实际写入继续使用原有实现。

运行时与当前调用、事务、图、代数和模式绑定。装载时复制 SPI 数据，认证完成后释放专用内存上下文。上限为 128 个关系、200000 个节点、1000000 条边、每个当前视图 10000 行、运行时已分配内存 256 MiB 和原始证书 64 MiB。内存值为 PostgreSQL 内存上下文分配量，包含运行时已分配块。父上下文中的业务帧、返回证书和后台进程 RSS 另计。

## 回归与同帧差分

对照构建在一份实际锁后或 RR 帧上同时计算原生和旧 SQL 证书，并按规范 JSONB 文本核对完整证据。通过编译参数控制构建，不需要改变调用参数。同帧比较在语义路径和规则被执行前完成。差异通过原生错误拒绝发布。

- 对照构建全量 629 passed in 110.39s。正式原生构建全量 629 passed in 128.76s。有效运行均零失败和零跳过。
- 新增 109 项，包括固定种子 1200–1307 的 108 个真实图和业务变化组合，以及独立库升级测试。组合覆盖不同模式、多次读取、多个私有意图、复合键、高精度 Numeric、NULL、Unicode、键变化、同键冲突及值恢复。旧测试覆盖锁后观测、预检等待、阶段回滚、并发写偏斜、语义规则和升级。
- 正式构建初次复跑错误配置了管理员 DSN，49 项环境相关用例失败。统一普通角色、管理和旧原型 DSN 后完整重跑成功。旧 grouped_cleaning 独立发布了 fill_20。

专项范围还包括以下限制。升级用例用新共享库测试 1.12 catalog 再升级，旧二进制和新二进制的性能对照则使用独立库。运行时装载位置由原生调用顺序与已有预检锁测试验证，运行时装载单独的阻塞探针尚未实现。强制哈希碰撞、内存超限专项、Valgrind 和 ASAN 尚未运行。

## 实测

三批独立数据库运行分别使用固定 1.12 二进制、1.13 同构 SQL 对照及默认原生路径。各批保留顺序执行产生的历史。10、100 行各五个正式样本，1000 行各十个，均另有一次预热。所有下表样本均实际 COMMIT。时间为中位数，单位 ms。

| 服务器行数 | 1.12 总耗时 | 1.13 SQL 总耗时 | 原生总耗时 | 原生锁后原始认证 | 原生持锁代理 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 49.05 | 49.21 | 45.82 | 0.83 | 14.00 |
| 100 | 80.96 | 81.22 | 69.03 | 1.77 | 20.07 |
| 1000 | 411.07 | 449.71 | 350.97 | 15.34 | 114.76 |

1000 行原生总耗时 p95 为 395.72 ms，锁后原始认证 p95 为 18.30 ms。同构 SQL 的原始认证中位数为 118.59 ms，原生含装载、历史准备和输出的原始认证中位数为 17.00 ms。典型样本装载约 5013 节点、5019 条边、1002 行当前帧，分配约 27.7 MB 运行时内存。持锁代理为服务端取得全部业务锁至开始写回执加物理 COMMIT，回执写入、通道传输和间隔未完整计入。

1/4/16 次同表读与 0/1/10 私有写的三组同构 SQL 总耗时中位数为 52.14/115.36/421.48 ms，原生为 45.17/89.68/272.66 ms。原生还运行了无变化、C1 剪枝、守卫失败和两轮修复。规模上限拓展至 5000/10000 行、独立扇出矩阵及每个样本重置目录的计时尚未完成。

针对基线实际回执中的业务观测，用原 SQL 在独立诊断阶段运行 EXPLAIN ANALYZE BUFFERS。三个 1002 行计划用时 147.21、141.48 和 106.41 ms，未观测到任务 12A 的约 818 ms 原始认证离群值。计划和参数提取脚本均可复跑。 [性能原始样本](BranchLab_12B_Benchmark.json) · [执行计划](BranchLab_12B_Profile.json)

## 重现

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" BRANCHLAB_CERTIFICATION=compare install
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_native_cert_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_native_cert_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q -rs
make -C native PG_CONFIG="$PG_CONFIG" clean
make -C native PG_CONFIG="$PG_CONFIG" install
python3 -m pytest -q -rs
python3 -m examples.grouped_cleaning
python3 -m benchmarks.native_graph_certification --output /tmp/branchlab12b-native.json
python3 -m benchmarks.native_graph_certification --repeated-reads --output /tmp/branchlab12b-repeat.json
python3 -m benchmarks.profile_raw_certification --output /tmp/branchlab12b-profile.json
```

选择 `BRANCHLAB_CERTIFICATION=reference` 可在独立扩展实例中运行同构 SQL 性能对照。执行计划脚本需要含成功语义回执的实验数据库。
