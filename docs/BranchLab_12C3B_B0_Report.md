# 12C3B B0 测量记录

固定基线为 50bfb8c（1.17），原版 full/frame 各 100、1000 行，预热一次、正式十次，在同一数据库交替运行。原始数据见 BranchLab_12C3B_Baseline_1.17.json。实验已整体迁到 Z 盘，不能将旧 C 盘报告的耗时作为本次配对基线。

附加原生计数构建（仍为 1.17）对 1000 行另做两次正式样本，见 BranchLab_12C3B_B0.json。最后一个 frame 样本 Q1 为 1000 行、5000 cells：物化约 776 ms，其中 node INSERT 286 ms、READ INSERT 333 ms、producer 查询 97 ms、RAW INSERT 54 ms，各 1000 次 SPI；整个 RR 至 finish 1515 ms。物化占约一半 RR 时间，值得实施 B1。实际新增 DataNode 和 READ 各 5000，未以序列消耗估计。

B1 选择按最多 256 行、4096 cells 和 4 MiB 输入预算切块，保留逐行 WRITE，批次之间用独立 SQL 解析所有 identity 并核对完整 body。B2 在同一实际 source SQL 的 READ 边上定向匹配，验证真实 token、精确 body 后复制父代 body；不共享物理节点行。

本阶段计数仅覆盖 READ 物化的四类 SPI；row READ 的 processed 计数依赖候选 SQL 为新消费者（无预存 READ），后续专项以目录差值独立校验。总 SPI、revision trigger 耗时、逐操作 CPU、真实峰值内存尚未单独计量，不能把输入字节代理称作实际内存峰值。详细计划与其他阶段的证据在最终报告汇总。
