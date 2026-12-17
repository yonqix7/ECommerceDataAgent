# Design

## Context

项目处于首版规划阶段，已有 9 个 Olist CSV，约 126 MB。订单表包含 99,441 笔订单，下单时间覆盖 2016 年 9 月 4 日至 2018 年 10 月 17 日，其中 2018 年 9 月和 10 月分别只有 16 笔和 4 笔订单。[变更提案](proposal.md)说明交付目标。

运行基线为 Windows x64 和 Python 3.12。T02 已在 Python 3.12.0 上用 `uv.lock` 中的版本通过验证。样例以 `mf query --explain --quiet` 编译 SQL，由独立的 DuckDB 只读连接执行。版本和复跑命令见 [README](../../../README.md)。

## Goals / Non-Goals

- 使问数和报告通过同一查询契约读取同版本数据，便于对账与复现。
- 使交互会话可澄清和恢复，使报告任务可后台执行、重试和下载。
- 首版设计边界为 Windows 单机、单用户、结构化指标分析及 DOCX 经营概览。评价分析以评分为主。

## Decisions

### 两条 LangGraph 流程共享语义查询服务

FastAPI 提供问数、报告和指标目录接口，Streamlit 提供两个使用入口。`AskGraph` 在请求内完成一次问数或返回澄清，`ReportGraph` 在本地工作进程中完成多章节分析和文件生成。两个图依赖同一个语义查询服务。报告排队使查询和渲染可以独立于 HTTP 请求继续运行。[LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api)

```mermaid
flowchart LR
    subgraph Build[离线构建]
        CSV[Olist CSV] --> DBT[dbt 清洗建模与质量检查]
        DBT --> Snapshot[版本化 DuckDB 和语义清单]
    end
    subgraph Runtime[本地服务]
        UI[Streamlit 或 API 客户端] --> API[FastAPI]
        API --> Ask[AskGraph]
        API --> Jobs[(SQLite 报告任务)]
        Jobs --> Worker[报告工作进程]
        Worker --> Report[ReportGraph]
        Ask <--> Checkpoints[(SQLite 会话检查点)]
        Ask --> Query[共享语义查询服务]
        Report --> Query
        Query --> MF[MetricFlow 编译 SQL]
        MF --> Duck[DuckDB 只读执行]
        Report --> Files[DOCX 与分析证据]
    end
    Snapshot --> MF
    Snapshot --> Duck
```

### 数据模型保留各业务粒度

导入显式设置列类型，保留邮编前导零，金额使用定点小数。保留源时间的自然日含义。dbt 构建标准化模型与事实表，并校验源文件、键的唯一性、关联覆盖和金额。客户键用于关联，买家键用于跨订单去重。

| 模型 | 粒度与关键关联 |
|---|---|
| `fct_orders` | 每笔订单一行。通过 `customer_id` 关联客户，保留下单日期、状态和配送日期，预先计算有效配送样本与延迟标记。 |
| `fct_order_items` | 每个 `order_id + order_item_id` 一行，关联订单、商品和卖家。`price` 与 `freight_value` 可按品类或卖家聚合。 |
| `fct_payments` | 每个 `order_id + payment_sequential` 一行，关联订单，可按支付方式或分期切分。 |
| `fct_order_reviews` | 有有效评价的订单每单一行。优先采用最新提交时间，时间相同时以稳定键排序。原始评价在导入层可核对。 |
| 客户、商品、卖家、地理与日历维度 | 客户实体以 `customer_id` 唯一，`customer_unique_id` 用于买家去重。商品关联品类翻译，地理坐标按邮编归并，日历为按日和按月聚合提供统一时间轴。 |

订单和商品、支付、评价分别建模。涉及多个事实模型时，各指标按其事实粒度计算并在兼容的分组键上合并结果。每次发布生成一对分析数据库和 `semantic_manifest.json`，并登记 `data_version` 与 `semantic_version`。校验成功后更新当前快照指针。查询和报告在运行开始时固定成套版本。[MetricFlow 关联规则](https://docs.getdbt.com/docs/build/join-logic)

### 语义查询服务集中处理口径和 SQL

dbt YAML 定义实体、维度、指标公式、固定筛选及默认日期字段。中文指标目录根据语义清单提供别名和可用维度。`SemanticQuery` 包含 `metrics`、`group_by`、`date_range`、`filters`、`order_by` 和 `limit`。日期按左闭右开解释，编译适配器负责转换为锁定版本的 MetricFlow 接口参数。

服务校验每个指标可访问的维度和筛选值。统一用受控的类型化过滤值生成谓词。MetricFlow 编译合法请求，执行器逐条校验 SQL 为只读查询且仅访问允许的分析关系，设置超时与行数预算。结果附查询 ID、指标口径、有效范围、版本及实际执行的 SQL。异构指标组合使用共同维度对齐，比例从对应的分子和分母计算。

| 口径 | 实现规则 |
|---|---|
| 商品金额与运费 | 在商品明细层分别汇总价格和运费，应用已送达状态。金额以 BRL 展示。 |
| 支付金额 | 在支付明细层汇总，按所属订单的下单日归属。按品类拆分需要先有支付分摊规则。 |
| 配送延迟率 | 实际与预计送达日期齐备且已送达的订单进入分母。实际自然日晚于预计自然日进入分子。零分母返回不可计算。 |
| 评分 | 汇总每单选定的 1 至 5 星评价，1 至 2 星计为低分，附有效评价数。 |

实现时对每个指标固定合适的聚合粒度。月度和区域汇总复算比率，买家数按查询范围重新去重。API 用独立状态表达空结果和超时，结果行用空值表示不可计算的指标。

### 问数图支持澄清与已确认条件的复用

```mermaid
flowchart LR
    Question[中文问题] --> Context[加载上轮条件和指标目录]
    Context --> Plan[模型生成结构化计划]
    Plan --> Validate{语义校验}
    Validate -->|通过| Query[执行语义查询]
    Validate -->|业务歧义| Clarify[保存检查点并返回选项]
    Clarify -->|用户回复| Plan
    Validate -->|组合不可用| Explain[返回原因和可选维度]
    Query --> Answer[展示结果 口径和 SQL]
```

`AskGraph` 的状态保存本轮问题、上轮已通过校验的计划和待澄清内容。同一 `thread_id` 的更新按序执行。业务歧义节点使用 `interrupt()`，API 将可选口径返回客户端。恢复时以相同 `thread_id` 调用 `Command(resume=...)`，校验用户选择后再执行原问题的查询。检查点只保存继续工作所需的状态和结果引用。[LangGraph 中断与恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)

### 报告图按模板生成可核对证据

```mermaid
flowchart LR
    Spec[已确认的 ReportSpec] --> Plan[展开章节指标查询]
    Plan --> Query[固定快照并查询]
    Query --> Evidence[计算对比与登记证据]
    Evidence --> Draft[模型组织章节结论]
    Draft --> Verify{核验证据引用}
    Verify -->|通过| Render[渲染图表和 DOCX]
    Verify -->|失败| Failed[记录阶段及原因]
    Render --> Publish[验证产物后发布]
```

`ReportSpec` 接收模板 ID、分析日期、客户州、商品章节筛选及可选比较区间。用户从问数切换到报告时，页面用已确认的日期和适用筛选预填参数，用户确认后提交。任务登记固定 `data_version`、`semantic_version` 与 `template_version`。模板定义摘要、核心指标、月度趋势、州或品类结构、配送与评价及方法附录。整体筛选作用于所有兼容章节，品类条件仅作用于商品章节。

章节分析调用共享语义查询。程序使用查询结果计算分子分母、排名、比较窗口与差值，并生成包含查询 ID、规格、结果引用和版本的证据。模型在结构化草稿中为关键结论提供 `evidence_id`，核验后由程序填充数值、排名及方向，图表和报告附录复用同一证据。可选章节遇到无可比样本时说明覆盖，必需证据缺失或核验失败时记录失败阶段。

图表由 matplotlib 的非交互后端渲染，使用可用中文字体。报告由 python-docx 生成。暂存文件检查可读性、图表、证据清单与版本后，再发布至报告目录。

### SQLite 区分会话检查点和报告任务

| 存储 | 职责 |
|---|---|
| DuckDB 快照 | 业务数据和配套语义清单。构建进程创建新版本，在线进程读取已发布版本。 |
| `checkpoints.sqlite` | LangGraph 会话检查点，按 `thread_id` 恢复澄清和追问。 |
| `jobs.sqlite` | 报告参数、快照标识、状态、阶段、重试次数、租约和最终产物位置。 |
| 报告文件目录 | 保存按 `report_id` 组织的聚合证据、图表与 DOCX。 |

任务状态为 `queued`、`running`、`succeeded` 或 `failed`。工作进程以短事务领取任务并续期租约。进程故障后，可重领租约过期的任务，复用校验通过的阶段产物。幂等键和请求指纹共同识别重复提交，同键且请求一致返回原任务，同键且请求变化返回冲突。每轮尝试使用独立暂存路径，只有持有当前租约的进程可以登记成功产物。重启时核对阶段产物绑定的报告 ID 与版本，以恢复状态或继续渲染。

### API 和本地运行环境

| 接口 | 行为 |
|---|---|
| `POST /chat` | 提交问题和可选会话 ID，返回成功、待澄清或可诊断的失败。 |
| `POST /chat/{thread_id}/resume` | 提交澄清选择并恢复对应会话。 |
| `GET /metrics` 与 `GET /health` | 分别提供指标及维度目录，以及快照和服务状态。 |
| `POST /reports` | 校验并登记报告请求，成功接受时返回 HTTP 202 与 `report_id`。 |
| `GET /reports/{report_id}` | 返回任务状态、阶段、错误摘要及成功任务的下载入口。 |
| `GET /reports/{report_id}/download` | 下载已发布的 DOCX。 |

运行使用 Python 3.12、uv、dbt Core 和 DuckDB 适配器、MetricFlow、LangGraph 和 SQLite 检查点依赖，以及 FastAPI、Uvicorn、Streamlit、matplotlib 与 python-docx。项目用 `uv.lock` 固定依赖。分析快照、状态库和输出目录需要本地写权限。建议以 8 GB 内存和 3 GB 可用磁盘作为开发起点。

模型配置包含端点、模型名与凭据。结构化查询规划和报告撰稿复用模型客户端。模型获得候选语义元数据及必要的聚合证据。导入、dbt 构建及指标对账独立于模型服务验证。

项目模块按职责组织。数据建模位于 `warehouse/`。共享查询、两个图、报告渲染、后台任务及 API 位于 `src/olist_agent/`，页面位于 `ui/`。运行产生的快照、状态库及报告写入配置的数据目录。

## Risks / Trade-offs

- **订单多明细导致重复计量** → 在各事实粒度计算指标，校验支持的分组路径，用源文件独立复算核对。
- **时间边界与稀疏月份影响比较** → 保留实际覆盖和样本量，按自然日比较配送，遇到不可比窗口时按报告模板标记。
- **模型结论缺少可信证据** → 查询计划先校验，报告结论使用证据引用，数值与图表由程序生成并核验。
- **报告重试与文件发布存在中断窗口** → 保持快照和模板版本，使用幂等任务及阶段产物，恢复时核验已发布文件。
- **MetricFlow 与适配器有版本耦合** → 先在 Windows 验证编译到只读执行的最短链路，再锁定版本，编译接口集中在适配器中。

## Migration Plan

1. 用 uv 同步依赖，配置源路径、构建路径、SQLite 状态路径、报告目录和模型端点。
2. 导入 Olist CSV，运行 `dbt build` 和 MetricFlow 语义校验。发布经对账的第一对数据库与语义清单。
3. 启动 FastAPI、报告工作进程和 Streamlit。先验收问数及澄清恢复，再生成并下载一份经营报告。
4. 更新数据时先构建并验证新快照，再切换当前指针。构建异常时沿用已验证的快照，切换异常时将指针恢复到上一个版本。为进行中的任务保留已固定的快照。

### 共用验收基准

2018 年上半年按客户州统计，AL 的配送延迟率为 **40 / 160 = 25.00%**，全样本为 **3,477 / 40,270 = 8.63%**。问数、报告区域章节与原始 CSV 独立复算应一致。配套验收场景见[语义查询](specs/semantic-queries/spec.md)、[交互式问数](specs/interactive-analytics/spec.md)与[报告](specs/analysis-reporting/spec.md)。
