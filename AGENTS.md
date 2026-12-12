# 实验环境与存储

- 新实验和基准测试在 `node3` 的独立 PostgreSQL 实例上运行。WSL 用于连接、同步源码和归档结果。
- Ubuntu 的虚拟磁盘存放于 `Z:\BranchLab-Experiments\Ubuntu\ext4.vhdx`。Linux 内原有路径保持不变，写入该发行版的 Linux 文件系统实际占用 Z 盘。
- WSL 的历史实验数据库为 `/home/dayday/.local/branchlab-g0-run/data`，对应运行时为 `/home/dayday/.local/branchlab-pg16`。
- 大型原始结果、归档和备份分别存放在 `/mnt/z/BranchLab-Experiments/results`、`/mnt/z/BranchLab-Experiments/archive`、`/mnt/z/BranchLab-Experiments/backups`，不要写入 C 盘项目目录。
- node3 的临时构建和专用实例可放在账号私有的临时目录。实验结束后将原始结果归档到 Z 盘。
- 项目目录保留源码、任务文档和体积较小的可审阅报告；不要在 C 盘新建实验数据库或大型数据副本。
- 迁移存储位置后的首次性能结果需注明环境变更；不要把不同磁盘上的结果直接视为同一环境的性能对比。
