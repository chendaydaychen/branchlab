# 15A 共享容量的集合验证

node3，PostgreSQL 16.6，沿用 14X 的 τ-bench 航空派生任务与五商品仓库任务。规则由任务适配器生成。每个参数组合运行一批，计时取首个请求开始至末个请求结束。原始结果在 Z 盘 BranchLab-Experiments/results/15a-node3，pilot 和 pilot2 是调试数据。

## 机制

BL-Set 先尝试最终提交。原生扩展从冻结的读请求取 set_guard，在最终锁内使用同一份外部行证据，对历史及当前集合分别求值。按 choices 顺序选首个全部条件成立的组，编号从 1 开始，无可行组返回 0。两次结果都必须与指定消费者的整个输出相符。证书 set_checks 记录通过的 SQL 和消费者。失败时沿用原有验证及修复，修复观察阶段仍保守处理集合变化。

第一版限内部整表读、单一消费边、无可见私有写入。最多 64 组，where 支持数值等值过滤。COUNT 计行，SUM 空集按 0，空集 MIN/MAX 或参与数值聚合的 NULL 使保护失效。支持 EXISTS 和 NOT EXISTS。规则需要正确表达任务语义。当前逐条件扫描行证据，尚无增量聚合缓存。

append_only 仅用于暂存插入，允许其内部扫描看见其他键的变化。原始认证先检查写入碰撞、私有行与历史一致性，发布仍执行数据库约束。独立读取同一表的 SQL 各自验证。

## 4 并发，主容量 2，每次模拟推理 3000 ms

|任务|原图 BL-Semantic|BL-Set|手写 T-Predicate|
|---|---:|---:|---:|
|航空批次秒数|20.20|13.03|12.25|
|仓库批次秒数|21.35|13.68|12.30|
|每批模型调用|16|12|12|

每组航空成功 2、满座拒绝 2，仓库主仓和备仓各 2。仓库原图计时期间有一段边界测试并行运行，计时仅供小样本参考。

## 1 ms 机制检查

4 并发消融在两个任务中结果一致。固定先提交和追加写优化，BL-Append 与 BL-Set 在容量充足时分别调用 14 和 8 次，修复 6 和 0 次。主容量减半时分别调用 16 和 12 次，修复 6 和 2 次。

8 并发 BL-Set 在充足、半量、最后一份三档共 48 个请求，全部按时提交并通过提交顺序、容量、金额及同事务写入审计。两种任务每档分别修复 0、4、7 次。另有 15 个冻结后变更用例通过。

## 复现

使用 14X 的私有实例、连接变量和 τ-bench 目录，重新构建安装 native 扩展后执行。

```bash
python -m benchmarks.task13.set_guard_checks
python -m benchmarks.task13.shared_capacity --upstream ../14l/tau --out ../15a/main --modes BL-Set BL-Semantic T-Predicate
python -m benchmarks.task13.shared_capacity --upstream ../14l/tau --out ../15a/ablation --sizes 4 --levels full partial --delay 1 --modes BL-Append BL-Set
python -m benchmarks.task13.shared_capacity --upstream ../14l/tau --out ../15a/stress --sizes 8 --levels full partial last --delay 1 --modes BL-Set
```
