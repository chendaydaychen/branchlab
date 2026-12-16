# 17E　τ-bench 航空预订的多 Agent 支付冲突

在 node3 独立 PostgreSQL 16.6 上执行。固定 τ-bench 版本 59a200c6d575d595120f1cb70fea53cef0632f6b，使用航空任务索引 8、9 的原始 book_reservation 参数。每笔预订由独立连接执行，模拟选择和确认两次推理，每次 3 秒。配置顺序轮换，六个独立 schema 序列并行运行，共用同一机器。每个配置三轮，共 30 批、105 个请求。

- split 将任务 9 中的三笔预订并发执行。它们共享账户，各自使用不同凭证。
- mixed 加入任务 8 的一笔预订。它与任务 9 的第一笔共用一张凭证和两张礼品卡，只有先提交的请求能成功兑付。两种预订涉及的旅客数量不同，确认结果按实际提交顺序检查。

## 结果

下表是三轮批次跨度的中位数，单位秒。计时从首个请求开始至最后一个结束，排除建表和审计。详见[逐轮结果](Task_17E_wallet.csv)。

| 场景 | 关系级 2PL | 全版本 OCC | PostgreSQL SSI | MV3C-style | BL-Set |
|---|---:|---:|---:|---:|---:|
| split | 18.13 | 18.22 | 18.13 | 18.19 | 6.24 |
| mixed | 24.18 | 24.31 | 24.21 | 24.28 | 12.67 |

split 中，语义方案和 2PL 均调用 6 次，2PL 持锁串行执行。其他三种策略调用 12 次。mixed 中，语义方案调用 10 次，局部修复 1 次。OCC 和 SSI 各重启 6 次，MV3C-style 局部修复 6 次，三者都调用 20 次。2PL 只调用 8 次，但更新要等待前序事务完成。

## 适用范围与审计

本实验把上游动作映射到 PostgreSQL 追加式支付账本。该版本的上游工具检查座位但没有扣减座位，实验只建模支付竞争。选中的凭证和礼品卡均全额使用，信用卡不设余额约束。各策略读取同一账户的全部兑付记录，语义方案按本次所需支付工具分别验证累计兑付额。若业务改成逐凭证点查，物理冲突范围会变化，以上倍数不能直接外推。

每批按提交时间在同一份初始数据副本上依次调用原版 BookReservation，检查成功或拒绝、支付金额、每项兑付、决策与支付记录的事务 ID。所有批次均通过，split 每批 3 笔成功，mixed 每批 3 笔成功、1 笔业务拒绝。完整行程和账户保存在上游审计环境，PG 只持久化决策与支付投影。任务拆分、并发调度和确定性语义规则由本项目提供。未运行官方对话评分或原版 MV3C。

## 复现

使用与 17D 相同的 DSN 和项目环境，开启 track_commit_timestamp，输出目录须为空。在 node3 仓库执行以下命令。

```bash
mkdir -p ../17e
pids=""
for c in split mixed
do
 for i in 0 1 2
 do
  python -m benchmarks.task13.tau_wallet --upstream ../14l/tau --case "$c" --trial "$i" --out "../17e/$c-$i.jsonl" &
  pids="$pids $!"
 done
done
for pid in $pids
do
 wait "$pid"
done
python -m benchmarks.task13.check_wallet ../17e
```

WSL 归档目录为 /mnt/z/BranchLab-Experiments/results/17e-node3。排除 100 ms 的试跑。可在该目录执行 sha256sum -c SHA256SUMS，并从仓库用 check_wallet 重新生成汇总。
