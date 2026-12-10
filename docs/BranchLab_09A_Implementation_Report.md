# BranchLab 09A 实施报告：私有写集与暂存执行环境

日期：2026-12-10（Asia/Shanghai）。任务规范为同目录 `BranchLab_09A_Private_Write_Set_and_Execution_Environment.md`。

## 基线、版本与交付

- 开工分支 `semantic-cc`，HEAD `c5269886261e1be5a9f37a750de9e4e9074ae9f8`，已确认任务 08 基线祖先关系。开工工作树只有用户新增的 09A 规范未跟踪，原文保留并交付；未改 main 或旧发布协议。
- 实现/测试/案例/原始 benchmark 提交：`8acec2dd12a01dadbfc57eaed7668470e6b59998`。本报告另作后续文档提交，最终交付 HEAD 由其提交记录标识。
- 扩展默认版本 1.7，新增 `branchlab_g0--1.6--1.7.sql`、`private_write_set.c/.h`；保留全部旧增量链及 1.0–1.7 安装生成。1.6 旧图升级默认为 legacy，不修改已有业务 INSERT、G0/G1/G2、掩码或 SVN。
- 运行：本机 WSL2，Linux 6.6.87.2-microsoft-standard-WSL2，PostgreSQL 16.6，GCC 13.3.0，PGXS/SPI；不用 node1、不改 PG 内核。普通实验登录 `branchlab_g0_runner`；管理员 `dayday` 仅安装、隔离升级、故障/权限注入和目录存储观测。
- 新建独立 UTF8 库 `branchlab_pws_test`；保留既有测试库。实验结束已停止本次专用 PostgreSQL 服务，数据目录/数据库保留。

## 实现契约

`create_graph` 保持默认 legacy，新增 `create_staged_graph`。graph.execution_mode 在正常接口中不可修改；两个写入口在 C dispatcher/execute_sql 路径强制检查模式。Python `PhysicalGraph(..., staged=True)`、`stage_insert`、`private_write_set` 是薄客户端；没有 Python overlay、约束模拟或伪造版本。原 example 默认行为保留，新增可选 staged 参数及 release 后检查回调。

受保护 PWS 保存 graph、服务端 UUID、唯一 producer SQL、relation OID、INSERT、完整归一化行/完整 PK、`staged:<UUID>` token 与 observation_snapshot。唯一约束为 graph+intent、graph+producer、graph+relation+PK；图、producer、registered relation 均有级联外键。getter 确定排序并返回 producer、token、完整值、WRITE refs、冻结标志；legacy 返回明确模式和空集合。目录 ACL 不对 PUBLIC 开放，沿用 session_user/owner/backend PID/backend_start 和 graph 行锁。

stage_insert 复用 resolve_bindings/link_inputs、实际源 SELECT、保守 pre-read、capture_row 和原事件请求比较。参数由实际 LLM 输出绑定后再校验完整行。类型归一化执行参数化 `jsonb_populate_record(NULL::qualified_table,...)`，原生 Numeric/JSONB 不经 double；按归一化值推导 PK。允许 numeric typmod 的 PostgreSQL 舍入，例如 1.235→1.24，超范围/错误类型/非有限值/NOT NULL/缺列/多列拒绝。测试用原生 JSONB 文本证明 bigint >2^53 与 19 位小数的精确保存；Python 默认 JSON decimal 解码为 float 不提供精确小数传输契约，精确输入需使用原生文本 JSONB 参数。

目标附加限制：所有列仅 smallint/int/bigint/numeric/bool/text/varchar，确定性 collation，内建默认立即 B-tree PK；无默认/identity/generated/CHECK/FK/额外 unique 或 exclusion/独立 unique index/partial 或 expression index。保留原 plain table、无继承/RLS/规则/用户触发器、schema signature、内建类型/opclass 和权限限制。普通非唯一索引允许。注册沿用原通用读来源检查；staged 写目标附加检查在首次 stage、该表已有 PWS 的后续 read 和 RR 观察时执行，只读来源不被要求 INSERT 权限。最新 catalog 检查与业务 snapshot 分离，持有 ACCESS SHARE 至物理事务结束。

业务 DML 分支只在 legacy insert 执行；stage 分支只向扩展目录写行意图和 G0 元数据，未执行真实业务 INSERT 后回滚，也无业务排他锁、预留键、序列/触发器/默认表达式副作用。成功同 event/同请求返回原 node/intent，即使外部后来出现同键；不同请求、同图同 PK 新 event、混合模式、封存后追加、客户端 provenance 字段均拒绝。

## 私有读取、冻结与 RR 兼容

每条 staged read/stage pre-read 在一次真实源 statement 中扫描全部可见外部行并取得实际 snapshot，空表也保留 sentinel；之后基于保留 JSONB 帧加入本图先前成功意图，调用原 G0 filter/predicate 表达式。外部和私有完整 PK 重叠则拒绝新执行，不覆盖/隐藏真实行。全部可见行仍捕获 conservative READ，含非匹配项；只有匹配行进入结果。合并 pre-read 上限 10000 行，外部/overlay JSON 帧及单条归一化意图限制 64 MiB，超限报错而不截断。

每条 staged SQL 保存当时全部 `visible_intent_refs`，没有 own 时显式 []；本次正在创建的 intent 不在该 pre-read 中。之后的 intent 不回填先前 SQL。Data token 明确为 `staged:<UUID>`、version_source=private_intent、intent_id 和 producer；未伪造 relfilenode/xmin/ctid。重复读复用列 Data；真实边为 producer SQL→Data WRITE、Data→reader SQL READ、producer SQL→reader SQL READ_OWN_WRITE，符合既有 G0 端点定义。write_snapshot=null，staging_snapshot 单独保存。

seal、G1 构建、getter 和 frozen RR 验证检查 staged SQL/PWS/完整 WRITE、值/键/token/producer、历史 refs 与 READ/RAW。G1/G2 和有效掩码不剪写意图；自产列不能安装外部 fixed SVN。物理事务 COMMIT 保存元数据/PWS；ROLLBACK、SAVEPOINT、超时取消、写边中途故障均原子撤销。release 级联清理 PWS/G0，不补偿业务行。

RR 仍要求先提交冻结 G2，再显式 READ WRITE REPEATABLE READ。同轮一次真实外部帧供物理观察、逻辑成员和 PWS 键观察共用。own 当前值来自冻结 PWS，校验其 provenance 后不当作外部缺行或异常，不进入 external DeltaV/C/U，独立 own_read_obligations 保留。逻辑当前成员只合并该 SQL 当时的历史 refs；外部同键与这些 refs 重叠则 UNVERIFIABLE 并附原因；普通范围变化仍独立检测。写 SQL pre-read/存在性保持 UNRESOLVED_WRITE_DEPENDENCY。

逐意图 `private_write_observations` 返回 OBSERVED_KEY_ABSENT / KEY_COLLISION、真实外部 token、commit_candidate_blocked（碰撞为 true）和 final_constraint_validation_required=true。task08 `unresolved_obligations.private_writes` 引用完整数组及碰撞数。正常写义务不产生无条件 Invalid；生产者 Invalid/Pending 沿真实执行/自产依赖传播 Pending；看到碰撞意图的历史 reader 可独立因逻辑 UNVERIFIABLE 而 Invalid。验证和传播不改变图、PWS、业务数据，也不授权提交。

## 真实案例

`examples/private_write_set.py` 复用真实 Q1/L1/Q2/L2 与既有 C1、S1/S2/S3 模型测试桩，Q3 暂存订单 1001=A/X，Q4 读取该意图；三个场景各独立建图。完整原生输出保存为 `BranchLab_09A_Example.json`。

| 场景 | 实际结果 |
| --- | --- |
| 基线 | PWS=1 行、WRITE=3 列、ERS=10、own READ=3；提交 G0/G1/SVN/G2 元数据后两个连接查 orders 均为空；六个执行实例全 VALID；KEY_ABSENT，own 不进 external U |
| 第二连接提交 A.price=12000 | Q1/L1 INVALID，Q2/L2/Q3/Q4 PENDING；未执行任何 repair，orders 仍为空 |
| 第二连接真实插入订单 1001 | KEY_COLLISION、commit_candidate_blocked=true；Q4 逻辑 UNVERIFIABLE/执行 INVALID，Q3 保持 VALID 且写义务未解决；真实外部订单不被覆盖 |

每场景比对 G0/G1/G2/PWS 前后相等；release 后再检查业务表等于外部事务实际状态。没有本图提前发布的订单，也没有撤销外部行。

## 命令与验收结果

以下均从仓库根目录在 WSL 执行；DSN 指向本次独立库，G0/TASK 为普通角色，ADMIN 为隔离管理连接。

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG" install
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_pws_test user=branchlab_g0_runner'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_pws_test user=dayday'
python3 -m pytest -q -rs
python3 -m examples.private_write_set
python3 -m examples.grouped_cleaning
python3 -m benchmarks.private_write_set --repetitions 5 --output docs/BranchLab_09A_Benchmark.json
```

- 开工旧基线：384 passed in 52.62s。最终扩展 1.7：**424 passed in 56.05s，零 fail、零 skip**；原有 384 项完整保留，新增 40 项。构建/安装无编译警告，git diff --check 通过。
- 新增测试按 W01–W12 分组，覆盖模式/封存/伪造拒绝、真实订单与绑定、双连接/跨 COMMIT、完整 typed/composite PK/精确 Numeric、过滤/空表/null/非匹配 own、READ/RAW/WRITE 复用、外部/私有重复和重叠、事件幂等、ROLLBACK/SAVEPOINT/第二条 WRITE 故障、ACCESS EXCLUSIVE 等待时 statement_timeout 取消、目录 ACL/跨会话/跨图、源 SELECT/INSERT 撤销、DDL/独立 unique 等新约束、release 无补偿、frozen Data/token/refs/WRITE refs 损坏拒绝、own fixed SVN 拒绝、真实 G1/G2/RR/传播和独立 1.6→1.7 升级。
- W12 升级保留旧图的真实 INSERT/历史 snapshot、默认 legacy 和空 PWS，新 staged 图只产生私有行。旧各版本升级用例也包含在 384 项回归中。
- grouped_cleaning 单独运行成功：published=true、reason=committed、winner=fill_20、ignored_events=1。该原型发布不接入本次 staged graph API。
- 故障注入只验证原子性和拒绝路径；取消测试是 PostgreSQL statement_timeout 取消阻塞调用，未声称覆盖每种信号/崩溃恢复路径。

## 轻量性能观测

最终 benchmark 在完整测试和案例之后顺序执行；每项 1 warm-up + 5 正式样本，原始 samples、median、nearest-rank p95、环境/setup/实际计数均在 `BranchLab_09A_Benchmark.json`。选 (外部行,PWS)=(0,1)/(0,10)/(100,1)/(100,10)/(1000,1)，未做 100 意图及全笛卡尔组合：保守 pre-read 对先前意图逐列记录 READ/RAW，意图数上升时历史依赖数量按二次增长，本次仅做轻量功能成本观测。

首次 stage 的每个样本从无意图图开始，在显式物理事务中真实创建新 SQL/UUID/PWS 后 rollback，并确认 PWS/G0 无残留；不是成功 event 的幂等快路径。两类 read 也 rollback 新事件，源表相同；PWS getter 读取冻结前真实目录；validation/propagation 各用新 RR，BEGIN/ROLLBACK 在所计 action 内。计时包括 C/SPI、类型/目录/历史检查、JSON 格式化、传输/客户端解码，不是纯 overlay 算法时间。setup_and_sampling_ms 是建表/构图/前段采样的累计观测，不冒充纯 setup。

下表为客户端 median（ms）；验证/传播的 own 图除最终 read 外还含真实 stage SQL 的保守 pre-read 历史，工作量本身不同。

| 外部行/PWS/WRITE列数 | 首次 stage | read 无 own / 有 own | PWS getter | validate 有 own | propagate 有 own | 同键碰撞传播 |
| --- | --- | --- | --- | --- | --- | --- |
| 0/1/3 | 6.921 | 5.241 / 7.273 | 4.227 | 15.586 | 20.894 | 20.937 |
| 0/10/30 | 6.802 | 5.658 / 17.520 | 8.431 | 25.524 | 57.508 | 56.653 |
| 100/1/3 | 77.162 | 73.478 / 88.059 | 19.477 | 113.174 | 249.878 | 245.041 |
| 100/10/30 | 75.367 | 73.295 / 404.718 | 328.016 | 563.476 | 1733.533 | 77.988 |
| 1000/1/3 | 674.111 | 617.830 / 1546.877 | 975.937 | 347.475 | 331.897 | 297.081 |

存在明显阶段/样本波动，例如 100/10 的 baseline propagation 与后续 update/collision 轮次差异很大；自动统计/目录增长/计划及缓存状态可能影响结果，未隔离其因果。即使后续碰撞轮次或某组含 own 观测更快，也不能归因于 overlay 加速。未禁用 autovacuum、未固定执行计划、未做稳定尾延迟或规模趋势证明。外部 n 更新和同键插入均由第二连接真实提交，采样只观察，PWS 数不变；业务行数为原外部行+1，且只有那条外部碰撞行新增。

存储：每个简单三列意图 live tuple 为 244 bytes，1/10 个意图分别为 244/2440 bytes；这是 pg_column_size 整行值总和，不含索引/页空闲和其 G0 provenance。目录关系 allocated heap=8192、indexes=49152、total=98304 bytes（含 TOAST/辅助空间），为共享关系级观测，不是当前图独占空间。回滚样本/先前 release 产生 dead tuples，统计估计异步（本次各阶段约 16–88），不能把 allocated/dead 算作 live 意图。未 VACUUM FULL 消除膨胀。未拿不等价真实 INSERT 提交耗时作速度对照，也未测真实修复、模型质量、提交率或吞吐。

## 限制与后续边界

本阶段仅单行 INSERT 意图及受控 read，不支持 UPDATE/DELETE overlay、任意 SQL、一般约束模拟、意图原地替换、replay/模型重执行、动态重绑、新 generation、最终发布或可串行化证明。不存在 publish/commit/replace_intent 接口。即使所有键观察不存在或全 VALID，写/own/逻辑义务仍未解决；后续必须真实最终验证与 PostgreSQL 原子 INSERT。

私有是正常业务接口/图/会话隔离，不对数据库管理员隐藏。断线后不可接管且不自动回收，管理员离线清理仍需按图生命周期处理。ACCESS SHARE 不预留主键；观察后外部可继续插入，RR 也可能已经固定，不能把本轮结果称为最新提交证据。

本次不重复高成本十万节点实验，不更改旧 C1 计划协议。09B 的输入重建/局部重执行、09C 的派生图活跃写集替换和任务 10 的最终验证/原子发布均留在后续阶段。
