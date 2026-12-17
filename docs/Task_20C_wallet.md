# 20C 航空支付冲突的执行开销

沿用 [20B](Task_20B_wallet.md) 的 node3 实例、业务审计、两组订单和所有对照。每次模拟推理 3 秒，每组 3 轮。[正式矩阵](Task_20C_summary.csv) 78 批 273 笔，[同步配对](Task_20C_paired.csv) 9 批 36 笔。全部通过上游提交顺序回放，混合组每批如期拒付一笔。

| 配置 | 独立中位秒 | 混合中位秒 | 同步配对混合中位秒 |
|---|---:|---:|---:|
| BL-Set 原版 | 6.365 | 13.648 | 14.401 |
| BL-Batch 批量修复 | 6.355 | 13.459 | 14.571 |
| BL-Chain 单链重试 | 6.425 | 12.962 | 13.336 |

两项实验配置均合并图初始化与关系注册。BL-Batch 批量推进修复步骤，无计划回调时省去对应候选上下文导出，保留保守计划构建和提交验证。BL-Chain 沿用已有的单决策回退机制，首次语义验证发现失效后整笔重试，严格验证重试结果。这里手动声明选择和确认全部依赖同一支付决定，不能推广到有其他可复用分支的任务。两者都保留为可选配置。

[耗时拆分](Task_20C_profile.csv) 取每批最后完成请求。原版混合组的非推理时间中位数为 1604 ms，修复接口 789 ms，验证 81 ms。验证与等待是附加观测值，不和其他列重复求和。原版与手写谓词本轮相差 1.35 秒，上轮的 2.51 秒没有稳定复现。批处理将修复接口调用从 18 降到 10，配对耗时没有稳定改善。

配对组在同一屏障启动 12 个请求，三套账本彼此独立。单链路径三轮分别比原版节省 1.120、1.029、1.144 秒，三种配置均调用 10 次模拟推理。独立组中单链路径稍慢。全账本 OCC 和 SSI 在混合组分别调用 20 次，按键调度和预留余额仍有耗时优势。实验在共享机器上进行，三轮数据只支持当前负载下的观察。

## 复现

按 20B 配置环境，在空的输出目录执行以下命令。

```bash
python -m benchmarks.task13.wallet_baselines --upstream ../14l/tau --out main.jsonl --batch
python -m benchmarks.task13.wallet_summary main.jsonl summary.csv --batch
python -m benchmarks.task13.wallet_profile main.jsonl profile.csv
python -m benchmarks.task13.wallet_paired --upstream ../14l/tau --out paired.jsonl
```
