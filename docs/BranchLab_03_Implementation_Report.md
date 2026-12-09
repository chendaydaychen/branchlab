# 任务 03：C1 结构化规则与确定性批量剪枝报告

日期：2026-12-09。完成集合级规则协议、真实上下文准备、可注入模型适配器、服务端校验/编译和独立边掩码批量剪除。不构建完整 ERS、独立 G1 拓扑、C2、C3 或提交协议。

## 基线与环境

- 开工分支 `semantic-cc`，HEAD `2003c3b64a6f95f56990cacef0594556ffb33062`，与任务指定基线完全一致，直接包含任务 02。开工唯一未跟踪文件为用户提供的 `docs/BranchLab_03_Pruning_Rule_Compiler.md`，原文保留并纳入交付。
- 实现/验收结束提交：`a878c02716778d0c2b2905f6f4f381820409e850`（代码、测试、示例和原始测量）。本报告随后独立提交记录实际提交号，不改变验收代码；完整交付 HEAD 可用 `git log -1` 查询。
- 按用户最新要求，全部实验在本机 WSL 运行，不使用 node1。Ubuntu 24.04、Python 3.12.3、PostgreSQL 16.6、C/PGXS/SPI；运行时 `/home/dayday/.local/branchlab-pg16`，Unix socket `/home/dayday/.local/branchlab-g0-run`，端口 55432，无 TCP 监听。
- 使用新 UTF8 数据库 `branchlab_pruning_test`；保留所有旧实验库。普通角色 `branchlab_g0_runner` 完成正常验收和 benchmark；管理员 dayday 仅安装扩展、控制升级实验和故障注入。
- 修改前完整基线实际 **108 passed，0 failed，0 skipped**。最终完整测试 **154 passed，0 failed，0 skipped**，其中任务 03 新增 **46** 项。
- 所有测试和九组 benchmark 完成后已正常停止本地实验服务，运行时和原实验库均保留。可用任务 01 报告中的 pg_ctl 命令恢复服务，再按本报告运行新库实验；不需要 node1。

## 文件与版本决策

| 文件 | 职责 |
| --- | --- |
| `native/pruning_rules.c`、`.h` | 严格 v1 校验、真实上下文导出、源/边/table scope 校验、批量编译与原子执行 |
| `native/branchlab_g0.c`、`native/Makefile` | 所有权/图行锁检查后分派新操作，链接新 C 模块 |
| `branchlab/pruning.py` | 完整上下文和大小检查、严格 JSON 解析、可注入单次模型调用、生成/预检/应用薄编排 |
| `branchlab/physical_graph.py` | 新增 compile/apply 薄包装和业务单轮计划约定 |
| `examples/pruning_rules.py` | 原真实服务器→物流→订单示例的封存回调，固定规则生成桩 |
| `tests/test_pruning_rules.py` | 46 项真实 PostgreSQL 服务端验收（Python set 仅作断言参考） |
| `benchmarks/pruning_rules.py` | 固定两条规则、N/K 变化下的轻量端到端原语 benchmark |
| `docs/BranchLab_03_Example.json` | 实际输入上下文、结构化计划、编译/执行统计、有效边与不变性检查 |
| `docs/BranchLab_03_Benchmark.json` | 九组实际测量，含所有样本、median/p95、字节数和方法说明 |
| `native/README.md`、`README.md` | 接口、限制、升级/重连及复现入口 |

没有新增持久表、SQL 对象或新的位图存储；扩展 SQL 版本保持 **1.1**。仅重建安装 `.so` 并在新连接使用新增 dispatcher operation，旧 1.1 库不需要 DDL。1.0→1.1 的既有升级路径保留，并随完整测试验证升级前后的 G0 一致性。实际新库 CREATE EXTENSION 成功。未修改任务 02 的 effective_sets.c、原 SQL 脚本和原 benchmark 结果。

## 原生接口与确定性算法

保持 `SELECT branchlab_g0.call(operation,payload::jsonb)`：

| operation | 输入（另加 graph） | 结果 |
| --- | --- | --- |
| `get_pruning_context` | 无 | 完整注册表/主键类型、实际 SQL 参数/返回值、LLM 输出/输入引用、真实写入/绑定来源、DATA_FLOW 配对 |
| `compile_pruning_plan` | `plan` | rule_count、唯一目标 edge_count、每边带 universe 的 removal_mask、相对原全集 removal_count、汇总 |
| `apply_pruning_plan` | `plan` | 服务端重新验证/编译后，每边实际 removed_count/remaining_count、changed_edge_count、汇总 |

当前会话必须拥有封存 G0。复用已有登录角色/PID/backend_start 校验和图行锁。有实际规则时必须存在任务 02 的已初始化 universe，未初始化明确提示调用 init_effective_sets，不隐藏初始化。封存后空计划不要求先初始化、返回零统计；未封存即使空计划也拒绝，遵循两个操作均要求封存的前置条件。

协议要求正整数 source_sql_id/target_llm_id/table_id、真实且唯一的 SQL→LLM DATA_FLOW。表必须在源 SQL 的已记录逻辑范围或 universe 中，不能仅因在图中注册而通过。列名、完整主键对象及 JSON 类型复用任务 02 校验。无删除字段、未知字段/ID/列/表、错误类型/作用域、自由文本/代码、客户端 edge/universe/mask 全部拒绝。

每条规则将 `listed` 编译为行掩码，或将 `except` 编译为 **表掩码减行掩码**，然后与列掩码做并集。except 非空，逐个保留键必须匹配原始位置集合，用一次批量 SPI 查询验证，不按当前有效位判断。合法未知 listed 行为空匹配。重复选择和重复规则幂等；同边多规则在 C 内合并为一个删除掩码。

所有规则先验证并编译，之后每个目标边只更新一次 `old_mask AND NOT removal`。apply 只接收原 plan，不接受 compile 输出或其他客户端预编译 mask，独立重编译。后续规则非法时没有前置更新；第二阶段运行时失败时 PostgreSQL 原子回滚已执行更新。没有逐数据节点 SPI 请求，核心集合识别与位图运算全部在 C/SPI 中。

限制：plan 的服务端 JSONB 文本表示最多 1 MiB，256 条规则；每条最多 1024 行键、1600 列。Python 默认完整上下文和模型输出也限制为 1 MiB。超限明确失败，不截断。相对全集的 removal_count 不是当前实际删除量，重复 apply 的实际 removed_count 为零；edge_count 包含合法 no-op 目标边，summary.remaining_count 只累计本次目标边，不是 ERS。

## 上下文、模型边界及状态保护

上下文只从保存的执行记录和注册 schema 签名读取，包含真实查询结果、类型、参数/绑定、LLM 历史输出和最终实际写入。SQL 的物理 read_dependencies/write_set_ref ID 数组不发送给模型，避免要求其逐个枚举 DataNode。没有重查当前源表或以推测值替代历史值。测试更新或删除源表后仍使用保存的结果和元数据。

`generate_pruning_plan` 只调用一次注入 callable，接受 dict 或严格 JSON 文本；拒绝非 JSON、重复键、NaN/Infinity、围栏代码和错误 root 格式，不 eval、不自动修复、不重试、不换备选方案。结构和 scope 的权威检查在 C。便利编排 `generate_and_apply_pruning` 先生成、只读预检，然后 apply；模型或预检失败不触发 apply。首次失败保留全量，之前已剪时失败保留失败前状态，不假称恢复全量。

同一个客户端实例成功接受一次模型计划后拒绝再次生成替代方案；重放同计划可显式调用 apply。这个 guard **不是持久计划版本管理**，低层 API 仍按设计允许增量删除。所有业务调用方必须维护同一轮已接受计划的约定，不能用不同候选计划不断累积剪除；替代分析需要后续新派生图/版本。本阶段没有重置、恢复或持久 plan 表。

原 nodes、edges.data_set、执行记录、源表、版本和返回结果不变；READ/OUTPUT/CONTROL/WRITE/READ_OWN_WRITE 不受规则影响。logical_reads 独立保留，即使物理有效位清空也不删边。仅有效掩码变化不能证明任意直接 READ 路径已失效或实际冲突已减少。

## 实际示例

`examples/pruning_rules.py` 复用原真实数据库执行流程；Q1 原始十项（含两个主键），模型桩从真实写入/输出选择 A。规则对 Q1→L1 删除非 A 行与 id/weight/brand 列，对 Q1→L2 删除非 A 行与 id/price/memory/brand 列。

- Q1→L1 保留 **A.memory、A.price**，原十位删除八位。
- Q1→L2 保留 **A.weight**，原十位删除九位。
- 编译 planned_removal_count=17，apply removed_count=17、目标边 remaining_count 合计 3。
- Q2→L2 等未覆盖边完全不变，所有 logical_reads 保留；g0_unchanged=true、uncovered_edges_unchanged=true。

实际完整上下文和诊断在 `docs/BranchLab_03_Example.json`，仅使用公开测试数据。例子导出后删除自身图与测试 schema，没有根据剪枝结果发布业务事务；删除 id 只是本次语义假设示意，不是普遍正确的规则。模型为固定输出桩，不是语义质量评估。

## 测试命令与结果

全部在本机 WSL 项目根目录执行：

```bash
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install
# 管理员在新 UTF8 数据库 branchlab_pruning_test：CREATE EXTENSION branchlab_g0;
export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_pruning_test user=branchlab_g0_runner'
export BRANCHLAB_G0_ADMIN_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_pruning_test user=dayday'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest tests/test_pruning_rules.py -q -p no:cacheprovider
python3 -m pytest -q -p no:cacheprovider
python3 -m examples.pruning_rules > docs/BranchLab_03_Example.json
python3 -m examples.grouped_cleaning
```

构建无警告；新增测试 **46 passed**；完整回归 **154 passed，0 failed，0 skipped**。旧清洗示例仍选择 fill_20、成功发布并保留外部备注（version_changed=true、ignored_events=1）。

| 验收 | 实际覆盖 |
| --- | --- |
| P01/P02 | 模型桩实际收到任务约束、真实两服务器/物流结果、类型、输出、绑定和订单；两边分别剩两列/一列，G0 不变 |
| P03 | listed/except、行列并集、重复/同边多规则、空 no-op；原全集待删与当前实删统计区分 |
| P04 | 完整复合键、同名列不同表、注册但非源表 scope 拒绝；未知 listed 空匹配，未知 except 拒绝 |
| P05 | 26 类非法协议/类型/ID/字段/作用域/空 except/数组越界，compile/apply 均失败且状态不变 |
| P06 | compile 只读，伪造编译结果/edge/universe/任意代码不接受；apply 重编译 |
| P07 | 后续规则非法不产生前置效果；第二个边存储位图故障时第一个更新回滚；物理与子事务中止恢复 |
| P08/P09 | 空 plan/查询/掩码、重复 apply、未覆盖边不变；逻辑范围、所有非 DATA_FLOW 依赖、原写入/源表和输出不变 |
| P10 | 未封存/未初始化拒绝，跨图/跨会话拒绝；旧 ACL 测试仍通过 |
| P11 | 模型失败、非法/重复键 JSON、错误格式/代码围栏、超限不触发 apply；局部剪过后失败仍保留原状态，无隐式备选轮次 |
| P12 | 原型/G0/任务 02 完整回归，新库安装及原 1.0→1.1 升级一致性测试通过 |
| 额外 | 种子 20261209、20 轮测试批次对照表内参考集合；Python set 仅断言，不执行生产位图算法 |

运行时故障测试由管理员故意把第二条边掩码改成错误长度，仅用于证明整批回滚，finally 恢复；普通角色不能制造这类存储篡改。不以伪造 G0 或 Python 模拟代替服务端验收。

## 轻量性能测量

```bash
python3 -m benchmarks.pruning_rules --sizes 100 1000 10000 \
  --edges 2 10 30 --repetitions 5 --output docs/BranchLab_03_Benchmark.json
```

九组完成，每组固定两条规则、两个目标边；K 是原图 DATA_FLOW 总边数，K 增加不意味着生成更多规则。N 包含主键，为 N/5 行 ×5 列，未绕过原生扫描限制。每项一次 warm-up、五次正式样本，记录全部样本、median 和 nearest-rank p95（少量样本仅初步观察）。上下文准备包括完整结果构造和字节预算检查；compile/apply 包含 C/SPI、校验、序列化/反序列化、Unix socket 往返。apply 含服务端重新编译，在计时外 BEGIN/ROLLBACK 保证每个样本起点一致。G0 建图、共享集合初始化和单次模型桩调用单独标记、不计入下表。

下表为实际 median，时间单位 ms；完整数据在 `docs/BranchLab_03_Benchmark.json`：

| N | K | 上下文 bytes | 规则 JSON bytes | 上下文准备 | compile | apply（含重编译） |
| --- | --- | --- | --- | --- | --- | --- |
| 100 | 2 | 4899 | 353 | 3.062 | 5.802 | 4.130 |
| 100 | 10 | 7219 | 353 | 3.186 | 5.706 | 4.326 |
| 100 | 30 | 13039 | 353 | 3.545 | 5.680 | 4.635 |
| 1000 | 2 | 14764 | 353 | 4.494 | 8.075 | 6.807 |
| 1000 | 10 | 17084 | 353 | 4.674 | 7.995 | 6.394 |
| 1000 | 30 | 22904 | 353 | 4.699 | 7.672 | 6.307 |
| 10000 | 2 | 122375 | 355 | 16.958 | 24.411 | 22.795 |
| 10000 | 10 | 124740 | 357 | 16.891 | 24.889 | 23.445 |
| 10000 | 30 | 130660 | 357 | 16.805 | 27.722 | 26.181 |

每组两边分别留下 3/1 项，实际合计删除 2N−4；按边计数保存在 JSON。上下文字节为准备完成对象的 UTF8 JSON 表示，不等于模型 token。规则字节微小变化来自真实节点/表 ID 的位数。compile 包含相对原全集的 mask 诊断/计数，apply 返回实际计数，不能假定后者时延一定更大；不据单组时差推断算法普遍优劣。

没有真实外部模型服务、token 测量、逐节点枚举性能对照或端到端业务加速测试。固定桩延迟不是模型成本，也不评价规则语义质量。任务 02 初始化和持久索引空间限制继续有效，未重复十万项昂贵实验或声称降低整个系统存储。

## 限制与后续

- 结构合法仅保证协议、归属、范围及执行确定性；研究假设语义信息正确且充分，服务端不证明语义真伪或可串行化。
- v1 无任意谓词、范围/正则、单元格条件或语义验证节点；不能精确表达时保守保留，不扩大语言。同边多表作用域由算法显式限制，当前原生 read 仍为单表/单 snapshot，没有虚构多表或多版本生产入口。
- 编译器复用内部 C dispatcher，避免改写稳定的位图实现；代价是多次 JSON 编解码/元数据查询，属于当前测量的真实开销，未来可抽取 typed C 接口优化。
- Python 文本边界严格拒绝重复键；直接原生入口接收 JSONB，数据库已规范化的信息无法再恢复原文本重复键。模型输出应通过适配器进入流程。
- 不持久记录计划轮次，不自动恢复掩码。新客户端或低层调用必须继续遵守同一已接受计划约定；需要替代计划时等待新派生图/版本机制。
- 有效掩码只是未来 G1 的数据集合层。原 G0 的 READ、逻辑存在性/范围和写入依赖仍在，当前不推断 ERS 或冲突减少；任务 04 再定义有效读集及核心依赖图。
