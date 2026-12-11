# 实验环境与存储

- 实验、基准测试和 PostgreSQL 命令在 WSL 的 Ubuntu 中执行。
- Ubuntu 的虚拟磁盘存放于 `Z:\BranchLab-Experiments\Ubuntu\ext4.vhdx`。Linux 内原有路径保持不变，写入该发行版的 Linux 文件系统实际占用 Z 盘。
- 实验数据库继续使用 `/home/dayday/.local/branchlab-g0-run/data`，PostgreSQL 运行时为 `/home/dayday/.local/branchlab-pg16`。数据库保持在 Linux 文件系统内。
- 大型原始结果、归档和备份分别存放在 `/mnt/z/BranchLab-Experiments/results`、`/mnt/z/BranchLab-Experiments/archive`、`/mnt/z/BranchLab-Experiments/backups`，不要写入 C 盘项目目录。
- 临时构建和实验工作目录优先使用 `/home/dayday/branchlab-experiments/tmp`，避免把需跨重启保留的库放入 `/tmp`。
- 项目目录保留源码、任务文档和体积较小的可审阅报告；不要在 C 盘新建实验数据库或大型数据副本。
- 迁移存储位置后的首次性能结果需注明环境变更；不要把不同磁盘上的结果直接视为同一环境的性能对比。
