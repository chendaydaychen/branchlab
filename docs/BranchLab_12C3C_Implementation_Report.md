# 12C-3C 语义计划增量更新与跨代验证复用

## 版本与使用范围

基线为 `7fb0d595a2a09bcaaf31c0e9ca6397a7e5dd959b`（1.18）。1.19 增加显式 `plan_update="validated"` 和 `plan_protocol`。未选择协议时，原有 full 回调接口、full/row 和提交策略保持不变。协议用法见 [README](../README.md#validated-semantic-plans-119)，两个确定性提供者见 [examples/semantic_plans.py](../examples/semantic_plans.py)。

| 阶段 | 提交 | 主要变化 |
| --- | --- | --- |
| S0 | 60523bc | 私有表、事务性迁移与版本化语义视图 |
| S1 | 62cbf75 | repair_steps、实际边和受类型约束的 ID 映射 |
| S2 | 6d91cfe | 独立闭包、整类及目标组决策、合并检查 |
| S3 | c8a3270 | 受控 prepare/install、旧 C 编译器、Python 调度与示例 |
| S4 | d04c9aa | 差分、基准、边查找慢计划局部改写和重试字节数修正 |
| S4 | 3588caa | 补充配置边界、每族模式统计和高命中负载 |
| 分析 | 806ef98 | 配对汇总程序、诊断与接口文档 |
| 正式计时 | 3b28f00 | 双策略逐次换序，三策略轮换 |

## 验收结论

生产和双 compare 构建各通过主回归 1239 项及单列补充 11 项，合计各 1250 项，无跳过。ASAN 扩展专项 120 项通过，另排除升级测试 1 项。[验证日志清单](BranchLab_12C3C_Validation.json) 保存库及日志 SHA-256。保留默认完整生成，建议只在提供者满足协议、独立分支复用机会高且回调开销明显时显式选择 validated。零延迟下未达到计划处理加速 20% 和初始捕获退化不超过 20% 两项目标。未开始 Task 13。

### 正式性能

[基准 JSON](BranchLab_12C3C_Benchmark.json) 记录 1.19 共 54 组策略与负载组合，每组 1 次预热和 10 次正式采样。540 个正式样本中 500 个实际提交，20 个外部键冲突阻断，20 个注入回调异常后取消。失败不计加速。另有固定 1.18 订单 40 个正式提交。相同 workload 和 seed 的模式逐对核对发布值、执行模型调用数、实际更新目标及状态。每次使用独立业务关系，fresh 新建数据库，growing 共享递增目录，先后顺序轮换。没有线上模型调用。

所有订单均实际发布 (1001,B,X)。Full/Validated 在同版 1.19 上使用同样的初始语义视图、模型和配置。订单另有 1.19 原接口 legacy。全部使用 incremental 观察、batch 物化，默认 full SQL，frame 单列。下表为 repair_to_commit 含最终物理提交的中位数 / P95（ms）。P95 按 nearest rank，n=10 等于样本最大值。配对列为逐对相对变化的中位数，负值表示更快。初始建图与捕获另列。计划调用仅计 repair 阶段，初始三族计划单独计量。

| 负载 | Full | Validated | 配对变化 | 计划调用 |
| --- | ---: | ---: | ---: | ---: |
| orders-100-full | 587 / 704 | 579 / 656 | -2.3% | 3 → 3 |
| orders-100-frame | 586 / 608 | 584 / 618 | +0.2% | 3 → 3 |
| orders-1000-full | 2920 / 3069 | 3032 / 3110 | +3.9% | 3 → 3 |
| orders-1000-frame | 3005 / 3057 | 3084 / 3168 | +2.1% | 3 → 3 |
| changed-0 | 513 / 541 | 531 / 560 | +2.6% | 3 → 0 |
| changed-1 | 520 / 540 | 553 / 586 | +7.1% | 3 → 3 |
| changed-2 | 530 / 578 | 572 / 584 | +6.5% | 3 → 3 |
| changed-3 | 545 / 559 | 575 / 621 | +6.0% | 3 → 3 |
| changed-4 | 546 / 554 | 576 / 600 | +5.4% | 3 → 3 |
| single | 269 / 274 | 281 / 297 | +4.9% | 3 → 0 |
| hit-100 | 514 / 549 | 507 / 575 | -1.1% | 3 → 0 |
| hit-1000 | 4089 / 4280 | 3737 / 3922 | -9.1% | 3 → 0 |
| sixteen | 1826 / 1958 | 1887 / 1940 | +2.3% | 3 → 3 |
| two | 614 / 685 | 645 / 653 | +5.0% | 6 → 6 |
| three | 862 / 929 | 909 / 963 | +4.6% | 9 → 9 |
| families | 371 / 403 | 384 / 426 | +2.8% | 3 → 1 |
| semantic | 373 / 386 | 385 / 410 | +3.0% | 3 → 0 |
| exact | 377 / 380 | 388 / 410 | +4.2% | 3 → 0 |
| no_repair | 121 / 124 | 118 / 121 | -2.3% | 0 → 0 |
| refresh | 412 / 429 | 415 / 433 | +0.6% | 3 → 3 |
| delay-100 | 696 / 760 | 391 / 458 | -44.4% | 3 → 0 |
| delay-300 | 1246 / 1265 | 351 / 392 | -71.9% | 3 → 0 |
| delay-1000 | 3347 / 3358 | 354 / 374 | -89.4% | 3 → 0 |

- 新库订单 1000 行 full 和 frame 全失效时，validated 相对同协议 full 的端到端中位数分别增加 3.8% / 2.6%，在 15% 以内。原接口 1.19 同负载为 2720 / 2757 ms，固定 1.18 复跑为 3511 / 3597 ms，跨时间段差异不归因于计划复用。
- 1000 行 full 订单初始捕获至 adopt 中位数约 914 ms，legacy 约 650 ms，增加约 41%。legacy 计时边界还含紧随采用后的表查找与 writer UPDATE，新协议单独计到 adopt，比较有少量边界差异。主要额外工作是准备两次完整视图、传输、保存完整证明和当前编译。执行模型开销与计划开销分开保留。
- 1000 行独立单目标全命中时，计划处理（prepare、回调、install、activation API 合计）由 661 降至 580 ms，约减少 12.3%，端到端减少 8.6%。小图全命中也要核对完整视图和闭包，四目标时反而从 110 增至 131 ms。无修复组未调用计划 API，端到端 121 / 118 ms。严格刷新保持完整生成。语义提交和 exact_refresh 控制都实际完成发布。
- changed-0 至 changed-4 表示四个目标中实际变化的数量。只变一个时，仍需三个回调，输入从 31249 降至 10411 bytes，输出减少 71.5%。变两个时输入/输出减少 46.7% / 48.1%。变三个时只减少 26.6% / 24.3%，未达 30%。十六目标变四个时分别减少 67.2% / 74.6%。字节数是 Python exact_json 序列化的 UTF-8 数据量，未换算 token。原接口缺失的输入字节及明细统计不参与这项对比。
- families 为两个独立作用域族加一个全事务族，3→1。两轮和三轮的部分命中仍需 6 和 9 次实际计划回调。delay 各组仅对 repair 时实际发生的每个计划回调模拟固定等待，两模式使用相同实现。300 ms 组端到端中位数下降 71.8%，达到 20% 目标。该结果取决于实测命中次数与模拟等待，不代表真实 LLM 服务的收益。
- 逐样本另存 API 和回调耗时、阶段、实际决策、最终认证计时及发布值。旧接口和新版部分内部步骤（单独指纹、每次 guard 求值明细、实际峰值内存）没有逐项拆时。零延迟下小图额外开销和大图视图上限仍是选择方案的限制。

## 适用域

提供者须明确接受 semantic_view_v1。只有任务、固定配置、当前历史值与逻辑依赖可以影响其决策。配置 ID 必须随模型、提示、解码策略或语义规则变更。物理 ID 只作编译句柄，不能作为决策特征。旧回调可以读取更多信息，不能自动切换到这个协议。签署 independent_branch_v1 还承诺分支间没有隐含约束，所有组联合充分。数据库无法证明该自然语言承诺。共享预算或全局选择使用 whole_transaction。

原生控制入口在 graph_generations.c，证据和决策函数由 PG 扩展 SQL migration 安装，使用 SQL/PLpgSQL 在数据库内执行。Python 调度、传递回调和计时。没有把静态运行时、历史 TRUE、输出命中或数据版本一致当作跨代计划证明。

## 捕获、比较与安装

1. 初始 staged 图 seal 后且初始化集合前，prepare 获取所属后端的图锁、建立 revision 并生成核心视图。已有集合或已建核心图不能追认最初剪枝意图。任务与 internal SQL 列表随首个请求固定。安装事务创建新集合、应用剪枝并冻结 G1，保存实际原始规则。第二阶段基于已建的 G1 同时准备 SVN 和 reuse，原生编译并原子安装。adopt 核实任务和最终封印。
2. 候选仍由 RR 修复和 finish 提交产生。每次 prepare/install 都经过原事务归属、generation、候选与 attempt 锁、已提交 G0、完整指纹和 PWS 核对。plan_mapping 要求已完成 attempt 一一覆盖父、子执行节点，检查 kind、event 以及映射后实际的 DATA_FLOW、OUTPUT、CONTROL 边。映射字段只包括各类规则的源、目标、covered_input_edge_ids 和 upstream_output.node_id。业务 ID、常量、PK、列名和谓词按原表示保留。
3. 视图按执行顺序保存 SQL 原始请求和解析后参数、逻辑依赖、完整 READ（含非匹配行）、预读键、结果数组、私有前缀和写入，保留模型输入顺序、重复引用、控制、上下文和输出。表签名和完整主键属于比较域。按逻辑 cell 的 DataNode 观察序号区分不同版本出现，物理 token 不作为模型特征。G1 视图含 internal 标记及每条流的有效位置，位置指向本次按 DataNode ID 排序的完整 READ 数组。资格由这些值、类型、生产者、实际边与当前编译器共同决定。精确比较使用完整 JSONB text 和 C collation，保留 Numeric scale，未用 digest 代替内容。
4. 整类精确相同才能选择 REUSE_EXACT_VIEW。支持的独立组从每个目标双向追踪执行边、私有前缀及同表使用者，包含消费者、写入和全局任务、表签名。相关分量任一处变化都会使目标失效。保留组即使为空也显式列出。每族至多一次正常回调，批量替换所有失效目标。新回调只接收需要的闭包、任务、全局模式及相关句柄。规则不得写入保留目标，缺组、伪造作用域、非法 guard 或超限均失败。局部规则名碰撞由特定 SQLSTATE P1190 触发一次完整语义阶段回退。其他错误传播，未激活候选可丢弃或取消。没有回调时单独标记 CONSERVATIVE_EMPTY。
5. plan_requests 保存服务端视图、决策、配置和随机 nonce。跨回调不持有事务锁或原生指针。安装核对 nonce、父/当前 revision 与阶段，原始编译器始终在当前图重建 G1、G2 及参数化契约。旧图缺记录时全部重生，只有真正使用新视图的 generation 才有新记录。每个图的三个 plan_reuse_records 绑定 creation xid、父图、generation、attempt、任务、配置、视图和接受的具体计划。两表撤销 PUBLIC 权限，禁止 UPDATE，删除和 TRUNCATE 使冻结标记失效，随图级联清理。初始、候选及激活均验证封印。计划来源只服务后续优化，最终业务授权仍由原始/语义认证、锁后当前帧和原子回执承担。
6. 上限沿用 1000 执行节点、100000 READ 和各编译器约束。完整视图、含句柄上下文、回调替换及合并计划各限制 1 MiB。视图在数据库内构造后检查字节数，未实现流式硬内存上限。存储指标是 PostgreSQL 列或记录大小代理，无法据此推出 WAL、RSS 或 TOAST 总量。5000 和 10000 行订单各做一次容量探测，均在初始视图超限时拒绝，未计作性能收益。

## 诊断与修正

[嵌套执行计划](BranchLab_12C3C_Profile.json) 记录了 fresh 单目标 1000 行的独立诊断。首版将父、子边直接连接，Nested Loop 对源边表做 4005 次扫描，每次丢弃 8008 条无关记录。保留原始日志后，将候选执行边筛出，按受唯一约束的 (src,dst,type) 建立本次映射，再逐一核对父执行边。两阶段映射从 4176/3934 ms 降到 25/23 ms。改写后映射语句低于 30 ms 日志阈值。其他旧 READ、expected 和 effective 查询仍有约 1.8–2.6 s 样本。诊断期间另有回归测试，以上只用于定位，未混入正式分布。

首次重试测试还发现 TOAST 压缩前后的 proposal 存储计数不同。修正为统一从表中取 pg_column_size。测试比较原始计划时，先由 PostgreSQL 规范化对象键序，再用保留 Decimal 的精确 JSON 比较，未重排业务数组。


## 正确性与取证范围

- 100 个真实 PostgreSQL 配对种子 5300–5399。每个种子随机选择执行顺序、表大小、写后读取、replay 和提交模式。等价独立 fixture 使用各自真实 OID、快照和 token。每个图都安装实际剪枝、两条 mandatory guards 及按 protected_output 与复合 PK 解析的契约，包含 Unicode、重复输入、超出 JS 安全整数的 Numeric 和业务 JSON 同名字段。每个目标按当前句柄重新运行确定性生成器核对完整规则，比较实际 mask、ERS 计数、G1/G2 统计、逐路径覆盖、修复决策、外部 tuple token 与发布结果。未将任意非确定模型输出逐字等价作为假设。
- 每四个种子按改变零、一、两个分支和有跨分支控制的一处改变轮换。因此 25 组全部目标命中、25 组局部命中、50 组全再生。独立的必读 signal 表真实 UPDATE 使每组都经历普通修复。全目标命中来自独立作用域，整事务视图因 signal 改变而不同。严格刷新同值 UPDATE 的两个真实 generation 则在发布后用只读结构预言机核对三族 REUSE_EXACT_VIEW。实际刷新仍完整回调，不把诊断命中计为线上节省。
- 边界包括初始非空剪枝历史、旧图缺记录、配置更改、精确小数位、非匹配行、空组、缺回调、ACL、伪造 nonce、相同和不同重试、回调间修改 revision、position/mask、篡改或删除记录、错误 guard、非法/超长提案、标识符碰撞、取消级联、后续外部写、两轮和三轮修复。1.18 已有回执在升级回滚和升级提交后 digest 一致且未重复发布。原套件继续验证并发认证、约束失败、旧快照和锁后新观察。
- 对照库编译使用 BRANCHLAB_FROZEN_RUNTIME=compare 和 BRANCHLAB_CERTIFICATION=compare，主测试库通过独立 pg_proc.probin 固定 .so。升级用例临时库使用全局生产库。新计划差分由 Python 确定性预言机完成，生产路径不调用第二个生成器。首轮开发回归在 544 通过后由开发者中止，未计入最终结果。正式与对照主回归启动后、进入新增配对用例前，两库更新为 d04c9aa 的 SQL 映射函数。后续补充 11 项单列执行，未将它们冒充单次全套输出。
- ASAN 专项只给扩展编译 -fsanitize=address，确认导入 __asan_report_*，单独实例运行，detect_leaks=0，升级用例另测。无远程 CI、整个 PostgreSQL 插桩或泄漏证明。未对所有旧故障、DDL、死锁和旧 RR 竞争逐一穷举新版组合。另有真实订单加独立 signal 的全目标命中测试，未调用计划模型，检查 upstream_output.node_id 映射到本代 L1 且与父 ID 不同。

## 复现

环境变量 PGHOST 指向专用 Unix socket，PGPORT=55432。BRANCHLAB_G0_DSN 和 BRANCHLAB_TASK_DSN 为同一个 UTF8 测试库的非超级用户连接，BRANCHLAB_G0_ADMIN_DSN 为同库管理员连接。PGXS 构建副本、数据库和原始文件都在 Z 盘。主库生产 build，另将 compare build 安装到隔离环境或在专用对照库固定库路径。运行性能采样前切换到单独空性能库，确保无诊断和并行测试。

```bash
export PATH="$HOME/.local/branchlab-pg16/bin:$PATH" PYTHONPATH=.
build="$HOME/branchlab-experiments/tmp/plan119/native"
mkdir -p "$build"
rsync -a native/ "$build/"
make -C "$build" PG_CONFIG="$(command -v pg_config)" clean
make -C "$build" PG_CONFIG="$(command -v pg_config)" -j4 install
python3 -m pytest -q -rs --tb=short
# 在隔离副本 clean 后以两个 compare 参数构建并运行同一套测试。
out=/mnt/z/BranchLab-Experiments/results
python3 -m benchmarks.incremental_semantic_plans --output "$out/12c3c-matrix.jsonl"
python3 -m benchmarks.summarize_semantic_plans "$out"
```

原始矩阵使用新文件，程序拒绝覆盖已有采样。汇总还需相同目录中的 12c3c-baseline118.json 和两个容量探测文件。固定 1.18 在替换全局库前用 incremental_graph_materialization 的 --rows 100 1000 --catalog fresh --strategies C D --samples 10 复跑。
