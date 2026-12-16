# 17D　五种策略的三轮小规模对照

本轮使用 node3 的独立 PostgreSQL 16.6 实例，每次推理等待 3000 ms，语义规则由确定性代码生成。各负载分开建 schema，部分运行时间重叠，共用机器。每个配置三轮，汇总取中位数，逐轮值及范围见 [CSV](Task_17D_matrix.csv)。这组数据适合检查机制和方向，无法评估长尾或小幅差异的统计显著性。

## 结果

共 80 个配置、240 次测量、330 个请求。下表单位为秒。多任务行给出各任务三轮中位数的范围。

| 场景 | 2PL | OCC | SSI | T-Repair | 语义方案 |
|---|---:|---:|---:|---:|---:|
| 航空批次 | 24.18 | 24.33 | 24.22 | 24.30 | 12.62 |
| 仓库批次 | 24.22 | 24.40 | 24.27 | 24.36 | 12.97 |
| 零售库存 | 9.06 | 18.13–18.14 | 9.05 | 15.12 | 9.54–9.59 |
| 零售改价 | 9.05–9.06 | 18.13–18.14 | 18.09–18.10 | 12.11–12.13 | 12.93–12.96 |
| AppWorld 集合不变 | 3.03 | 6.06–6.07 | 3.02–3.03 | 6.04–6.06 | 3.19–3.57 |
| AppWorld 集合改变 | 3.02–3.03 | 6.06–6.07 | 3.02–3.03 | 6.05–6.06 | 6.24–6.71 |

共享容量下语义方案每批调用 12 次，OCC、SSI、T-Repair 各 20 次，2PL 仅 8 次但持锁串行执行。语义方案三轮跨度分别落在 12.61–12.65 秒和 12.92–13.01 秒。单任务中 2PL 的更新方耗时约 3 秒或 9 秒，语义方案约 2–3 毫秒。

AppWorld 越界时，单决策路径将两个 Spotify 任务的非推理耗时中位数从 399、374 ms 降至 269、240 ms，两个 Phone 任务从 1150、915 ms 降至 712、593 ms。两种路径都推理两次，端到端节省 0.13–0.44 秒。零售改价组批量重放为 12.98、12.97 秒，均未优于原配置，保留为对照选项。这里的差额包含建图和修复，不能全部归因于谓词求值。

## 实验口径

- 共享容量使用航空改编任务和仓库任务。每批 4 个请求竞争 2 份主容量，记录首个开始至最后一个结束的跨度，调用与重试是批次合计。航空每批 2 单成交、2 单满座拒绝。仓库每批主备各 2 单。通过业务状态及提交顺序审计。2PL 使用等待模式，避免把超时当作提速。语义配置是 BL-Set。
- τ-bench Retail 任务 0、1 分别改变库存和价格，语义配置是 focused。各次执行都核对交换结果、支付差额和用户确认。SSI 在提交前保护已接受报价，库存正向增加无需重选。2PL 让写方等到旧报价提交。writer_ms 为更新端总耗时，含锁等待。
- AppWorld 0.1.3.post1 使用 4 个训练任务，来自 2 个模板。Spotify 对候选歌手按关注数筛选，Phone 将文本与语音消息按类型、发送者分组，目标发送者编码为 0，其他编码为负数。模拟变化只改 PostgreSQL 投影中的一行。稳定更新保持入选集合，越界更新移出一个原本入选的候选。计时在独立进程中进行，覆盖数据库决策和暂存写提交，排除 AppWorld 搜索、登录、执行和评分。
- 每个任务在官方环境实际执行一次稳定集合并评分，其余稳定样本检查集合完全一致。越界组依靠 SQL 校验。外部写是单次盲更新，SSI 可以按读时快照排在写方之前，2PL 持锁到提交。两者越界时返回原集合。OCC、T-Repair 和语义策略返回更新后的集合。这些结果不能用于主张同等新鲜度下 SSI 更快或更慢。
- T-Repair 是项目中的 MV3C-style 谓词修复实现，细节见 [17A–C](Task_17ABC_Repair_AppWorld.md)。2PL 为关系级，OCC 为项目的全版本检查，SSI 使用 PostgreSQL 原生 SERIALIZABLE。各负载使用相应语义配置，未运行真实 LLM 或原生 MV3C 引擎。
- AppWorld 的 original 保留多节点修复流程，BL-Semantic 启用单决策路径。在只有一个推理节点时先做语义认证，失败则重启并严格验证新版本，重启计入 restarts。零售的 focused-batch 仅在改价时作为附加实验，使用批量步骤与帧重放。other_ms 从逻辑耗时扣除实测模型时间，包含建图、重试、锁和写入。validation_ms 的覆盖因策略而异，T-Repair 只计最后一轮，不用于跨策略开销比较。

## 复现

使用项目 DSN、启用提交时间戳的独立实例、与 17A–C 相同的上游数据及空输出目录。在 node3 仓库运行以下命令。

```bash
mkdir -p ../17d
for i in 1 2 3
do
case "$i" in
1) modes="T-2PL-Wait T-OCC T-SSI T-Repair BL-Set";;
2) modes="T-SSI T-Repair BL-Set T-2PL-Wait T-OCC";;
3) modes="BL-Set T-2PL-Wait T-OCC T-SSI T-Repair";;
esac
python -m benchmarks.task13.shared_capacity --upstream ../14l/tau --modes $modes --out ../17d/run$i
done
pids=""
for i in 0 1
do
 for c in stock price
 do
  python -m benchmarks.task13.tau_native --upstream ../14l/tau --modes T-OCC T-SSI T-2PL focused T-Repair --cases $c --task-index $i --trials 3 --out ../17d/retail-$i-$c.jsonl &
  pids="$pids $!"
 done
done
for pid in $pids
do
 wait "$pid"
done
python -m benchmarks.task13.tau_native --upstream ../14l/tau --modes focused-batch --cases price --trials 3 --out ../17d/batch.jsonl
```

在 AppWorld 数据根目录运行以下命令，使用已安装 AppWorld 和 psycopg 的 Python 3.11，PYTHONPATH 包含仓库根目录。输出目录按 node3 布局给出。

```bash
python -m benchmarks.task13.appworld_matrix 07b42fd_1 ../../17d/music.jsonl
python -m benchmarks.task13.appworld_matrix 07b42fd_2 ../../17d/music2.jsonl
python -m benchmarks.task13.appworld_matrix 771d8fc_1 ../../17d/phone.jsonl
python -m benchmarks.task13.appworld_matrix 771d8fc_2 ../../17d/phone2.jsonl
```

在 WSL 仓库复查归档。

```bash
root=/mnt/z/BranchLab-Experiments/results/17d-node3
(cd "$root" && sha256sum -c SHA256SUMS)
python3 benchmarks/task13/check_matrix.py "$root"
```
