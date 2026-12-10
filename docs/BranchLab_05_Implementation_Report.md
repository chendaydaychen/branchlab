# 任务 05：原生语义验证节点 SVN

日期：2026-12-10。实现冻结 G1 上的精确历史绑定、封闭类型 AST、不可变 SVN 安装及 historical/supplied 原生三态求值。保留原 G0/G1/ERS 和业务数据；没有实现 G2、路径门控、真实冲突检测或提交决策。

## 基线、版本和环境

- 开工分支 `semantic-cc`，HEAD `799a2d242846d3198a84052e90c06bf9efac99ee`，即任务指定基线。原工作树仅新增用户任务规范 `BranchLab_05_Semantic_Validation_Node.md`；原文保留并纳入交付。
- 实现/验收结束提交：`2af6b61881c1d85275556c1555698722d8a35d3c`。该提交包含代码、测试、原始测量、示例及接口文档；本报告随后独立提交记录实际 SHA，不改变验收代码。
- 本机 WSL Ubuntu 24.04，内核 6.6.87.2-microsoft-standard-WSL2，Python 3.12.3，PostgreSQL 16.6，GCC/PGXS/SPI；不用 node1，不修改 PostgreSQL 内核。
- 运行时 `/home/dayday/.local/branchlab-pg16`；专用 Unix socket `/home/dayday/.local/branchlab-g0-run`，端口 55432，无 TCP。新建独立 UTF8 库 `branchlab_semantic_test`，普通角色 `branchlab_g0_runner` 执行正常测试、示例和 benchmark；dayday 只用于安装、隔离升级和受控故障注入。旧实验库保留。
- 默认扩展 **1.3**。PGXS 保留旧脚本并串联生成 1.1/1.2/1.3 完整安装文件。1.2→1.3 只创建 semantic_plans/semantic_nodes，不自动安装计划，不改变已冻结图。
- 修改前完整基线 **185 passed，0 failed，0 skipped**。最终 **262 passed，0 failed，0 skipped，23.36 s**，新增任务 05 **77** 项测试。旧 grouped_cleaning 独立执行成功。
- 实验结束后正常停止专用 PostgreSQL 服务；运行时和全部新旧数据库保留。后续按任务 01 报告的 pg_ctl 命令重启后可复现实验。

旧 backend 不具备二进制热更新或跨会话接管能力。升级验收使用新二进制运行 1.2 catalog，再在图所属会话仍存活时执行 DDL 升级，验证历史/ERS/mask 不变及升级后可显式安装；不将此称为旧 backend 热迁移。

## 实现和接口

| 文件 | 作用 |
| --- | --- |
| `native/semantic_nodes.c/.h` | 独立 C 编译器、精确位置/路由绑定、Numeric AST、上下文、原子安装和三态求值 |
| `native/branchlab_g0--1.2--1.3.sql` | 每图不可变计划标记、独立 SVN 目录、级联与 ACL |
| `native/branchlab_g0.c`、Makefile、control | 在原会话所有权/图锁后分发新操作；默认 1.3 |
| `branchlab/semantic.py` | 真实上下文适配、可注入单次模型调用、只读预编译与独立安装 |
| `branchlab/pruning.py` | 仅提取原严格 JSON 解析器供两类模型复用，原 C1 规则/剪枝语义不变 |
| `branchlab/physical_graph.py` | compile/install/get/evaluate 薄包装，无 Python 谓词执行 |
| `tests/test_semantic_nodes.py` | 77 项普通角色真实 PostgreSQL 验收；Decimal 只作测试参考 |
| `examples/semantic_nodes.py` | 真实订单、C1/G1、模型桩、S1/S2/S3 和显式实验帧 |
| `benchmarks/semantic_nodes.py` | 九组真实服务端分阶段采样 |
| `BranchLab_05_Example.json`、`BranchLab_05_Benchmark.json` | 实际示例和完整原始性能样本 |

所有新操作复用 `SELECT branchlab_g0.call(op,payload::jsonb)`，外层 graph 由可信运行时传入。要求封存 G0 和冻结 G1，沿用登录角色、PID、backend_start 和 graph 行锁。新目录不扩展 G0 node kind；svn_id 是图内从 1 开始、按计划规则顺序分配的独立命名空间。

| operation | graph 以外的字段 | 结果 |
| --- | --- | --- |
| get_semantic_context | 无 | execution、g1_summary、binding_candidates |
| compile_semantic_plan | plan | version、rule_count、规范化 rules，无 SVN 写入或 ID |
| install_semantic_nodes | plan | installed、rule_count、带 svn_id 的 nodes |
| get_semantic_nodes | 无 | installed、rule_count、nodes |
| evaluate_semantic_node | svn_id、mode；supplied 附 values | svn_id、rule_id、input_source、result、reason |

上下文读取真实保存的 SQL 参数/结果、LLM 输出、写入和绑定、注册类型/主键，以及有效 G1 位置，不重新读取业务源表。候选提供逻辑位置/来源/目标、原类型、历史十进制字符串及版本歧义/自产/类型支持标志，不枚举 DataNode ID。C 输出及 Python 加入任务/协议后各执行 1 MiB 上限，超限直接报错，无静默截断。旧执行记录的普通 JSON 返回值保持原格式；用于精确绑定的数值在 C 中直接读 JSONB Numeric，模型候选使用精确字符串。

原生绑定复用 select_positions 的完整主键验证，解析源 SQL universe 内的精确 `(table,row,column)`；必须唯一命中一个历史 DataNode。检查目标 mask 成员和权威 MASKED_DATA_FLOW 路由，记录 data_node_id、historical_version_ref、type_oid、historical_value、route_ref，并系统生成 covered_routes。跨 SQL 的同键不同版本保留不同 ID/版本。只允许外部、非自产的 finite exact numeric 历史值；不覆盖 REQUIRED_READ/LOGICAL_READ/OUTPUT/CONTROL 等路径。

协议严格限制已知字段；所有声明变量必须使用、所有引用必须声明，同规则拒绝重复名和同路由别名，跨规则重叠合法。根 AST 必须 Bool，全部语法/类型检查不短路。支持 ref、numeric const、add/sub、le/lt/ge/gt/eq/ne、and/or/not。最大 256 规则、32 绑定、AST 深度 16/节点数 256、JSONB 计划 1 MiB；测试同时验证接受恰好上限和拒绝超限。

支持 OID 21/23/20/1700。常量/实验值使用 `-?[0-9]+(\.[0-9]+)?` 十进制字符串，总数字数≤128、scale≤32；拒绝指数、NaN/Infinity、空白、+、float4/float8 和其他 OID。C 直接调用 PostgreSQL Numeric 输入、比较、加减，不转 double，不拼接模型表达式为 SQL。中间结果同样受数字/scale 上限控制。整数绑定允许 `1.00` 等规范化后的整数，仍检查原类型范围；numeric typmod 不由实验帧模拟。

所有规则的历史求值必须 TRUE；FALSE/UNKNOWN 拒绝整批。先完整编译，再原子写入一个计划标记及全部节点。空计划也占用这一轮定义；同 JSONB 计划重复安装幂等、ID 稳定，不同计划拒绝，数组顺序影响身份。install 独立重新编译，不接收客户端编译结果。事务/子事务失败撤销所有写入，跨 COMMIT 同会话保留，release 外键级联删除。

supplied 帧按绑定名提供 typed 对象；缺失/NULL/不支持类型/非法十进制/越界返回 UNKNOWN，任何引用都不从历史补齐。完整输入策略会检查所有输入，即使另一 OR 分支为真。额外字段/变量、标量代替 typed 对象、未知 SVN/mode、越权属于调用错误。reason 包括 predicate_true/false、missing_input、null_input、missing_value_field、unsupported_input_type、invalid_decimal_type、invalid_decimal、input_out_of_range、intermediate_out_of_range。没有 catch-all 异常转 UNKNOWN，取消/OOM/SPI 错误按数据库事务正常失败。

## 验收证据

| 验收项 | 实际覆盖 |
| --- | --- |
| S01 | 未封存/未建 G1 拒绝；真实上下文、C/Python 体积上限；UPDATE/DROP 源表后上下文不变且仍能安装/历史求值 |
| S02/S03 | 真实订单 S1/S2/S3、准确逐路由覆盖、跨两个 SQL/universe，历史全部 TRUE；9000/12000/10000、memory=32、20/30、35/30、缺失 capacity |
| S04 | 超 2^53 精确历史/候选字符串，smallint/int/bigint 正负边界，0.1+0.2，极小差异、负数、加减及布尔组合 |
| S05 | 缺失/NULL/NaN/Infinity/指数/错类型/超界、OR 的完整输入策略、协议错误、中间结果超界 UNKNOWN |
| S06 | 非法字段/操作/arity/类型/根、未绑定/未使用变量、名字/别名、深度/节点/绑定/规则/计划体积上下限、严格 JSON 单次模型调用 |
| S07 | 行/列/PK/表/源/目标/跨图错误、被剪目标与其他消费者分离、复合主键、自产拒绝、真实跨 SQL 不同历史版本 |
| S08 | 同路径多规则、同数据多消费者、REQUIRED_READ 原状保留；历史 FALSE/UNKNOWN 整批拒绝 |
| S09 | compile 只读、install 独立验证、幂等/不可替换、空计划标记 |
| S10 | 后规则错误零写入、物理及 SAVEPOINT 回滚、第二节点 AFTER INSERT 受控失败零部分安装、COMMIT 保留、普通角色 ACL、跨会话拒绝、release 级联 |
| S11 | 安装/求值前后 G0/G1/ERS/masks/业务行相等；权威旧路由仍返回全部原路径 |
| S12 | 种子 20261210 的 24 个 AST × 12 个精确 Decimal 帧共 288 次参考比较；新建 1.3、1.2→1.3 冻结图升级；全部旧测试与 grouped_cleaning |

订单示例保留任务 04 的 ERS=7、WS=3、逻辑依赖=4。S1 保存 A.price=8000；S2 保存 A.memory=128；S3 保存 A.weight=15 和 X.max_weight=30。covered_routes 数分别为 1、1、2；S3 保留各自源 SQL 和边身份。七个 supplied 场景依次得到 TRUE、FALSE、TRUE、FALSE、TRUE、FALSE、UNKNOWN。所有原 G1 路径在安装/求值后继续存在，覆盖描述没有触发改写。

WSL 实际复现命令（DSN 指向专用测试库）：

```bash
export PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG="$PG_CONFIG"
make -C native PG_CONFIG="$PG_CONFIG" install
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_semantic_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_semantic_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest -q
python3 -m examples.semantic_nodes > docs/BranchLab_05_Example.json
python3 -m examples.grouped_cleaning
python3 -m benchmarks.semantic_nodes --repetitions 5 --output docs/BranchLab_05_Benchmark.json
```

最终输出 `262 passed in 23.36s`。一次中间完整回归因未设置旧原型 TASK_DSN 跳过 1 项，补齐环境后全量重跑得到上述零跳过结果。旧 grouped_cleaning 仍发布 fill_20、保留并发 note，receipt 为 published=true、reason=committed、ignored_events=1；这是旧协议回归，没有将 SVN 接入该发布流程。

## 初步性能实验

`BranchLab_05_Benchmark.json` 保存 9 组所有原始样本、median/p95、环境和空 failures 列表。除 G0/G1 setup 为单次真实观测外，各阶段 1 次 warm-up、5 次正式样本。表中每格为 median / p95，单位 ms；阶段含 SPI、绑定/验证、序列化及客户端往返。setup_g0 为建表/装载后真实追踪开销，setup_sets_g1 为初始化有效集合及冻结 G1，二者与模型桩计时独立保存。

| 绑定 / AST 深度 / 规则 | context | compile/bind | 首次 install | historical 单节点 | supplied 单节点 |
| --- | --- | --- | --- | --- | --- |
| 1 / 2 / 1 | 6.139 / 7.026 | 4.483 / 4.653 | 2.882 / 3.087 | 2.263 / 3.379 | 3.607 / 3.972 |
| 1 / 8 / 1 | 6.340 / 6.925 | 4.724 / 5.014 | 2.995 / 3.236 | 2.281 / 2.520 | 2.199 / 2.210 |
| 1 / 16 / 1 | 6.493 / 6.564 | 4.662 / 4.867 | 3.105 / 3.540 | 2.454 / 2.677 | 2.252 / 2.302 |
| 4 / 4 / 1 | 6.365 / 6.496 | 11.445 / 11.954 | 9.865 / 10.085 | 2.495 / 2.596 | 2.486 / 2.646 |
| 16 / 6 / 1 | 7.074 / 7.449 | 38.284 / 40.104 | 33.842 / 38.908 | 2.591 / 2.946 | 2.640 / 2.684 |
| 32 / 7 / 1 | 7.085 / 7.347 | 75.298 / 78.013 | 74.030 / 76.133 | 2.672 / 3.156 | 2.668 / 2.871 |
| 1 / 2 / 8 | 6.567 / 7.365 | 22.985 / 24.433 | 20.073 / 20.802 | 2.215 / 2.289 | 2.375 / 2.475 |
| 1 / 2 / 32 | 6.309 / 6.671 | 72.437 / 80.480 | 74.004 / 77.091 | 2.284 / 2.377 | 2.247 / 2.745 |
| 1 / 2 / 256 | 5.995 / 6.911 | 574.524 / 586.832 | 552.150 / 566.113 | 2.193 / 2.344 | 2.201 / 2.277 |

首次安装的每个样本都在独立事务中回滚；测量结束断言 installed=false，再正式安装并测试单节点求值，没有用幂等返回冒充首次安装。固定模型桩单独计时，包含深拷贝/协议 JSON 尺寸检查；不代表真实模型延迟或质量。编译/安装重复做位置与路由校验，随规则/绑定数增加明显；单节点求值重建有界 typed tree，不重绑定整套计划。小样本、缓存、事务方式和系统噪声导致 compile/install 次序波动，不能据此断言 install 比 compile 更快。未做参数化 SQL 对照、真实冲突或提交率实验，也未重跑十万节点实验。

## 限制和保守选择

- 当前受控 read 入口每次单关系扫描，每逻辑位置只观察一个版本，不能自然构造同一 SQL universe 内同位置多版本；实现通过 exact-one 查询明确拒绝歧义，真实测试验证跨 SQL 两个版本分离，没有伪造生产入口支持任意 SQL。
- 类型域、float4/float8、字符串/日期、NULL 历史、自产值均不覆盖。decimal 的数字/scale 限制也作用于中间值，超出支持范围返回 UNKNOWN；这不是完整 PostgreSQL SQL 三值逻辑。
- numeric typmod、当前真实版本和一致输入 snapshot 由未来可信 C3 读取器负责。supplied 帧完全是显式实验值，不保存、不推断来源。历史值可能来自不同 SQL snapshots，历史 TRUE 仅是样本一致性校验。
- 规则与绑定/AST 数组顺序参与计划身份；JSONB 对象顺序不参与。JSONB 在服务器入口前已规范化/丢弃重复键信息，严格模型 JSON 解析在客户端先行；底层 JSONB API 不声称恢复原始 JSON 文本。
- 未配置真实模型，固定桩只用于功能验收；结构合法、历史 TRUE 不证明语义规则正确或充分。全部 TRUE 也不能推出身份/存在性、未覆盖读、写入值或整个事务有效。
- S3 固定 A/X；L1 重选 B 时旧绑定不自动变化。原 OUTPUT/CONTROL/必要读取等依赖全部保留，任务 06 才构造 G2/多规则合取门控；本次没有提前实现 C3、反向索引、调度、重执行或提交判断。
