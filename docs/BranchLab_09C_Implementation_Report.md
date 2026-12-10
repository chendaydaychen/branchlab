# BranchLab 09C 实施报告

基线为 `5e5ecb22969048b77ff39289ee2b70b76c442219`。实现、测试和原始数据提交为 `714eb1245c40293031b6d803fe3bceab258a8a0d`。本报告另作后续提交。实验在本机 WSL2 的 PostgreSQL 16.6 上运行。

扩展 1.9 新增事务和 generation 目录。目录约束保证每个事务至多一个 ACTIVE 和一个待处理候选。服务端按事务、活跃图、候选图、attempt 的顺序加锁，并校验会话和 expected_generation。普通 graph API 对 managed 图开放 G0 和 PWS 诊断。生命周期操作通过事务 API 执行。升级保留 1.8 standalone 接口。

每轮在显式 READ WRITE REPEATABLE READ 中调用一次真实 task08。原生结果按写键碰撞、无需修复、超出预算或开始修复分流。同一顶层 xid 只允许观察一次。修复继承 09B 的同事务绑定和期限，G0 完成后提交候选元数据。Python 驱动在空闲 autocommit 连接上运行，分别提交 G0、G1、G2 和激活。异常终止并返回目录状态，调用者可检查或废弃已提交的候选。当前预算限制已启动并提交的尝试，驱动另设有限轮数。

候选阶段复用 C1、G1、SVN、G2、reuse plan 原生接口，以候选 ID 编译新计划。G1 的 internal SQL 声明来自原生 replay 映射，再经结构校验。每个派生阶段把计划和来源保存在目录内。重试要求同一计划与来源。空计划支持保守构建。G0 完成时计算 G0、关系、PWS 和步骤记录的摘要。G2 完成时保存核心、掩码、规则和路由摘要。激活核对摘要和已提交阶段，原子更新父状态、子状态及活跃指针。废弃清理未激活版本，取消清理该事务的成员图及关联目录。

## 双连接实验

外部提交 A 涨价后，第一轮重新调用 L1 并选 B。候选契约用 B.weight=20 和 X.capacity=30 验证 L2 的复用，generation 1 的私有订单为 B/X。A.brand 的变化保留在版本证据中，观察返回 NO_REPAIR_NEEDED。A 重新进入匹配范围时实际检测到成员变化。该诊断尝试回滚，随后恢复价格条件并提交 B.weight=35，第二轮重新执行 L2 并选 Y。generation 2 使用 B/Y，再次观察返回 NO_REPAIR_NEEDED。原图仍保存 A/X。

独立实验在候选 READY 后由第二连接插入同键订单，激活后的 fresh RR 返回 WRITE_BLOCKED。取消后外部订单仍存在。原生验证 ID、快照、旧新 G0、决策、回调和写集见 [订单原始结果](BranchLab_09C_Example.json)。

每策略每组一次预热和五个正式样本。采用独立业务表、相同更新顺序、固定模型桩并交替运行策略。总时间是各轮驱动时间之和，订单诊断钩子的附加观测单列于示例。原始记录保存阶段调用时间、模型和计划回调，以及候选 G0/PWS JSON 大小。该大小用于观察保留历史的逻辑体积，物理索引和页空间未计量。

| 场景 | 模型回调 conditional / eager | 总时间中位数 ms | 总时间 p95 ms |
| --- | ---: | ---: | ---: |
| 订单两轮 | 3 / 4 | 403.9 / 402.1 | 409.3 / 430.2 |
| READY 后同键冲突 | 1 / 2 | 219.5 / 218.7 | 228.9 / 219.0 |
| 8 分支消费者 | 1 / 9 | 292.4 / 268.5 | 297.1 / 272.7 |

固定模型桩下，减少回调带来的时间收益小于本次契约和生命周期的开销。每组数据详见 [Benchmark 原始样本](BranchLab_09C_Benchmark.json)。

## 验收

```bash
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install
export PGHOST=/home/dayday/.local/branchlab-g0-run PGPORT=55432
export BRANCHLAB_G0_DSN='dbname=branchlab_generation_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='dbname=branchlab_generation_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q -rs
python3 -m examples.graph_generations
python3 -m examples.grouped_cleaning
python3 -m benchmarks.graph_generations --output /tmp/branchlab09c-benchmark.json
```

完整回归 458 passed in 70.18s。原有 449 项和新增 9 项均通过，零跳过。独立旧 grouped_cleaning 得到 published=true、reason=committed、winner=fill_20。新增测试使用真实源表和第二连接。管理员用于升级和激活故障注入。阶段测试验证非法计划后的重试、SAVEPOINT 激活回滚、过期尝试清理、模型失败回滚以及旧接口拒绝删除 managed 图。

当前采用完整派生图重建、固定拓扑以及会话内生命周期。任务 10 接管业务行发布和最终验证。实验用模型桩和 8 分支规模，记录业务回调及实际元数据耗时。
