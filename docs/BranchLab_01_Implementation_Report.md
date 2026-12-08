# 任务 01：G0 物理依赖图实现报告

日期：2026-12-08。按 v1.1 文档完成受限受控执行路径中的服务端 G0 构建、查询、封存和独立集合视图；未实现 C1/C2/C3。

## 仓库与环境

- 实际工作目录：`C:\Users\26648\Desktop\NEU\branchlab-main1`；命令在 WSL Ubuntu 24.04 中执行。
- 任务 01 开工时，该目录没有 `.git`；`git status --short`、`git rev-parse HEAD` 均报告 not a git repository，因此当时没有可报告的原始分支/HEAD。随后按用户要求初始化 Git 并连接原仓库 `https://github.com/chendaydaychen/branchlab.git`，以 `origin/main` 的 `0fbff1455d92067606ccda9425703e79f16043de` 为基础创建 `semantic-cc` 分支，保留原仓库历史及工作目录中的实现。
- 开工基线：Python 3.12.3，原测试 `68 passed, 1 skipped`；未配置数据库时跳过原数据库集成测试。
- WSL 最初没有 PostgreSQL/PGXS。apt 安装尝试因既有 `linux-headers-6.8.0-142-generic` 中断状态失败；没有修复或删除这些无关包。
- 实际改用官方 PostgreSQL **16.6** 源码，在用户前缀 `/home/dayday/.local/branchlab-pg16` 构建安装。下载的发行源码通过官方 `.sha256` 校验；配置参数为 `--without-readline --without-icu`。PGXS、服务端头文件、gcc 和 make 均可用。
- 专用实验集群：`/home/dayday/.local/branchlab-g0-run/data`，Unix socket `/home/dayday/.local/branchlab-g0-run`，端口 55432；TCP 监听关闭。首次 SQL_ASCII 测试库不支持中文 JSON，随后创建 UTF8 的 `branchlab_g0_utf8` 数据库完成验收。此问题不涉及扩展构图逻辑。
- 管理角色 dayday 安装扩展；全部最终集成/回归测试使用普通登录角色 `branchlab_g0_runner`，不依赖超级用户绕过存储 ACL 或源表权限。
- 验收后已正常停止专用实验服务；保留用户目录中的 PostgreSQL、集群及测试数据，未改系统 PostgreSQL。下次可在 WSL 使用以下命令恢复该实验服务，再运行本文的测试命令：

```bash
/home/dayday/.local/branchlab-pg16/bin/pg_ctl \
  -D /home/dayday/.local/branchlab-g0-run/data \
  -l /home/dayday/.local/branchlab-g0-run/postgres.log \
  -o "-p 55432 -k /home/dayday/.local/branchlab-g0-run -c listen_addresses=''" start
```

## 文件及职责

| 文件 | 职责 |
| --- | --- |
| `native/Makefile`、`branchlab_g0.control` | PGXS 构建与扩展元数据 |
| `native/branchlab_g0--1.0.sql` | 图、注册关系、节点、边、版本/邻接索引，受保护的 C API |
| `native/branchlab_g0.c` | 受控 SPI 执行、真实读取/写入记录、版本复用、数据流/控制边、事件去重、查询与封存 |
| `native/README.md` | 完整接口、安装步骤、支持范围和生命周期限制 |
| `branchlab/physical_graph.py` | 薄客户端，向模型实际传递上下文并登记引用；不实现核心图算法 |
| `examples/physical_dependency_graph.py` | 服务器→物流→订单的真实数据库示例；模型为确定性 callable 测试桩 |
| `tests/test_physical_graph.py` | 17 项真实服务端集成测试 |
| `docs/g0_example_snapshot.json` | 本轮实际执行导出的完整节点/边快照，使用公开测试数据 |
| `README.md`、`.gitignore` | 新任务入口说明和本机构建产物忽略项 |

保留全部旧版源代码、测试与示例，未修改原发布协议。现有仓库没有通用 Agent/模型服务执行框架或原生入口，因此新增独立受控入口，不假称旧版缓存 DAG 已成为 G0。

## 数据结构和执行追踪

图以 logical transaction ID 隔离，节点和边有独立 ID。表/索引实现节点映射、已知数据版本复用、逻辑数据查找、直接入边和出边。复合外键保证边端点属于同一图；同端点不同类型的边不合并。封存阻止所有新增事件与加边，允许查询和 JSON 值副本视图。

受控 `read` 对已注册表执行真实的全可见行扫描，保存每个用户列、主键及真实行版本，并保守保留未命中的行。SQL 节点关联扫描范围、过滤条件、数值范围谓词、实际 snapshot 与返回结果；空表也有关系范围依赖。`insert` 在原物理事务中插入一行、关联 WRITE 集合，后续读取可追溯其生产 SQL（READ_OWN_WRITE）。插入的唯一性等内部探测只保留关系级逻辑依赖，不声称已枚举索引访问。

LLM 节点保存原始任务上下文和历史节点引用、实际输出。Python callable 会收到所引用 SQL 的完整实际结果和历史 LLM 输出。SQL 的参数绑定由 C 服务端解析 LLM 输出字段，自动产生 OUTPUT 边；CONTROL 来自调用方显式登记的调用来源。每条 DATA_FLOW 独立保存完整保守集合，包含逻辑范围引用，未进行语义剪枝。

原始事件的请求保存 SHA256 指纹，避免把 Prompt 再复制进去；相同事件/请求返回原节点，变更请求复用事件 ID 报错。真实再次执行使用新事件 ID。

## 实际示例图

完整快照：`docs/g0_example_snapshot.json`。共 **22 个节点、25 条边**：17 个 Data、3 个 SQL、2 个 LLM；14 条 READ、3 条 DATA_FLOW、3 条 OUTPUT、2 条 CONTROL、3 条 WRITE。

```text
服务器 A/B 的 10 个列数据节点 -> Q1                 READ
Q1 -> L1                                         DATA_FLOW
Q1 -> L2                                         DATA_FLOW
L1 -> Q2                                         CONTROL
物流 X/Y 的 4 个列数据节点 -> Q2                  READ
L1 -> L2                                         OUTPUT
Q2 -> L2                                         DATA_FLOW
L1 -> Q3                                         OUTPUT（server_id 的真实绑定）
L2 -> Q3                                         OUTPUT（logistics_id 的真实绑定）
L2 -> Q3                                         CONTROL
Q3 -> 订单的 3 个列数据节点                        WRITE
```

模型桩选择 A、X，实际插入订单 `{id:1, server_id:"A", logistics_id:"X"}`。示例在显式导出后释放图并删除自己的源 schema；完整快照仍保留在交付文件中。

## 构建与验收命令

以下命令均从 WSL 项目根目录执行，实际通过；用户前缀安装不需要 sudo。

```bash
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config
make -C native PG_CONFIG=/home/dayday/.local/branchlab-pg16/bin/pg_config install

/home/dayday/.local/branchlab-pg16/bin/psql \
  -h /home/dayday/.local/branchlab-g0-run -p 55432 \
  -d branchlab_g0_utf8 -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION branchlab_g0'

export BRANCHLAB_G0_DSN='host=/home/dayday/.local/branchlab-g0-run port=55432 dbname=branchlab_g0_utf8 user=branchlab_g0_runner'
export BRANCHLAB_TASK_DSN="$BRANCHLAB_G0_DSN"
python3 -m pytest tests/test_physical_graph.py -q -p no:cacheprovider
python3 -m pytest -q -p no:cacheprovider
python3 -m examples.grouped_cleaning
python3 -m examples.physical_dependency_graph > docs/g0_example_snapshot.json
```

最终结果：扩展编译无警告、安装及 CREATE EXTENSION 成功；G0 集成测试 **17 passed**；完整测试 **86 passed，0 skipped**。旧版 grouped_cleaning 示例成功发布 fill_20，识别并保留外部订单备注更新（version_changed=true、ignored_events=1）。G0 示例生成上述真实图。

## 验收对应与边界

| 项目 | 实际验证 |
| --- | --- |
| T01 | 多行多列扫描产生全部 Data/READ，版本字段来自真实 tuple |
| T02/T03 | Q1 同时进入 L1/L2；修改独立视图不影响原始集合或另一条边；封存后仍可创建视图 |
| T04 | 同版本复用、更新后不同版本区分、同物理事务内两次 UPDATE 的 xmin 相同但 ctid 不同；未知版本数据源未接入，不接受伪造 Data 记录 |
| T05 | L2 实际接收历史 Q1/L1 和新 Q2，保留全部引用 |
| T06 | 同事件重投递不重复 SQL/模型；同文本新事件创建新 SQL；变更请求复用事件 ID 拒绝 |
| T07 | 实际 INSERT、写集合、LLM 输出的真实参数绑定、READ_OWN_WRITE；源写入和图在异常时一起回滚 |
| T08 | 同会话多图、跨 COMMIT 历史、不同会话隔离、子事务/建图中止、封存与显式释放 |
| T09 | 未命中、空表、数值范围谓词保留逻辑依赖；视图/RLS/未知列/不支持的写入明确拒绝 |
| T10 | 入/出边索引一致；拒绝不存在端点、跨图边和错误边类型；同类型边重投递不复制 |
| T11 | 全部原测试含数据库测试通过，原 grouped_cleaning 示例通过 |
| 额外 | 普通角色无法直接修改图表；源表 SELECT/INSERT 权限撤销后 API 同样拒绝 |

## 与目标规范的实现选择及后续接口

采用持久 PostgreSQL 表而非跨事务可变 C 内存上下文，提供跨 COMMIT 的明确生命周期与物理回滚原子性。不会保留失效 SPI 指针。未提交事件随物理事务中止而回滚；已提交历史不会提前释放。连接断开后保留历史供管理员清理，尚无自动回收或跨会话恢复。若后续修复要求保留已中止物理事务内的完整历史，需增加独立的会话记录层；当前不宣称已支持。

读取粒度为实际显式扫描的全部可见行和列，版本粒度为行，逻辑读取范围为关系/过滤条件/存在性。它是保守的初始依赖图，不是任意 SQL 的完整物理访问追踪。当前仅注册普通表的简单读取与单行 INSERT；JOIN、聚合、UPDATE/DELETE、隐藏索引读取、不可见 tuple、任意查询计划、真实外部模型服务均未集成。扩大这些能力需要更深的 executor/访问路径 hook 或额外受控算子，不能通过 SQL 文本解析或返回值推测补齐。

节点/执行记录、逻辑范围引用、不可变原集合与独立 JSON 视图可作为后续 C1/C2 接口；未实现有效读集生成、语义剪枝、图重写、版本修复、反向语义索引、新 OCC 提交协议或可串行化证明。

版本和 SPI 内存处理依据 PostgreSQL 16 官方文档：[System Columns](https://www.postgresql.org/docs/16/ddl-system-columns.html)、[SPI Memory Management](https://www.postgresql.org/docs/16/spi-memory.html)。
