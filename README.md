# Olist Data Agent

Olist 订单数据的本地分析与报告项目。

## Windows 基础环境

在 Windows x64 上使用 Python 3.12 和 uv 0.13.9 或更高版本。在项目根目录打开 PowerShell，运行以下命令。`uv sync` 会根据 `uv.lock` 创建 `.venv` 并安装项目及依赖。

```powershell
uv sync --locked
uv run --locked python --version
uv pip check
uv run --locked python -c "import olist_agent, duckdb; print(duckdb.sql('SELECT 1').fetchall())"
uv run --locked dbt --version
uv run --locked mf --help
```

DuckDB 检查应输出 `[(1,)]`。`dbt --version` 应列出 `duckdb` 插件，`mf --help` 应显示 MetricFlow 命令帮助。

## 验证 LangGraph、MetricFlow 和 DuckDB

完成基础环境安装后，在项目根目录运行以下命令。

```powershell
uv --cache-dir .uv-cache run --locked --offline python examples/metricflow_smoke/run.py
```

样例用 3 笔模拟订单构建临时 DuckDB 数据库和 dbt 语义清单。LangGraph 接收包含指标、分组和排序的结构化请求，调用 `mf query --explain --quiet` 获取 SQL，再将 SQL 交给独立的 DuckDB 只读连接执行。

脚本打印请求、完整 SQL 和结果，并核对列名及行。预期结果为 `[("RJ", 1), ("SP", 2)]`，通过时输出 `PASS: LangGraph -> MetricFlow -> DuckDB`。

在 Windows x64 和 Python 3.12.0 上通过验证的组合为 LangGraph `1.2.25`、MetricFlow `0.214.0`、`dbt-metricflow` `0.16.0`、dbt Core `1.12.8`、`dbt-duckdb` `1.11.1` 和 DuckDB `2.0.1`。这些版本已由 `uv.lock` 固定。

## 运行配置

在项目根目录用 UTF-8 编辑 `.env`，填入 `OLIST_MODEL_API_KEY`。首次配置时可用下面的命令从模板创建文件。模板预填了 DeepSeek 官方 API 地址和 `deepseek-flash`，可按实际模型修改。项目已忽略本地 `.env`。[DeepSeek API 文档](https://api-docs.deepseek.com/quick_start/agent_integrations/)

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

`OLIST_SNAPSHOT_DIR` 指向版本化 DuckDB 和配套语义清单的发布目录。两个 SQLite 文件路径分别用于会话检查点和报告任务。`OLIST_REPORT_OUTPUT_DIR` 存放报告产物。相对路径以 `.env` 所在目录为基准，也可以使用绝对路径。

保存后，在项目根目录运行配置校验。配置来源为 `.env` 文件，缺失或只有空白的必填项会在标准错误中列出，退出码为 `1`。应用入口也可调用 `olist_agent.config.load_runtime_config()` 读取配置。

```powershell
uv run --locked python -m olist_agent.config
```

校验可在首次构建快照前运行。数据构建和上面的样例验证可独立于模型配置运行。

```powershell
uv run --locked python -m unittest discover -s tests
```

## 导入 Olist CSV

在项目根目录运行以下命令。源目录和 DuckDB 输出路径也可指定为绝对路径。

```powershell
uv run --locked python -m olist_agent.import_csv --source-dir archive --database .olist/olist_raw.duckdb
```

命令逐个核对 CSV 记录数，在同一事务中替换 `raw` schema 下的 9 张原始表和 `raw.source_files`。后者每个源文件一行，包含文件名、目标表、字节数、SHA-256 和记录数。重复导入同一批文件得到相同的表内容和文件记录。导入失败时，事务会回滚并保留上次成功导入的数据。

金额使用 `DECIMAL(18,2)`，超过两位小数的金额会报错。邮编前缀保留为文本，源时间戳按原值存为 `TIMESTAMP`。空字段转为 SQL `NULL`，有内容的文本原样保留。

```sql
SELECT filename, table_name, size_bytes, sha256, row_count
FROM raw.source_files
ORDER BY filename;
```

## 构建和验证维度与事实表

完成环境安装和 CSV 导入后，在项目根目录运行。

```powershell
uv --cache-dir .uv-cache run --locked --offline dbt build --project-dir warehouse --profiles-dir warehouse
```

dbt 以只读方式加载 `.olist/olist_raw.duckdb`，将五张维表和四张事实表写入 `.olist/olist_warehouse.duckdb` 的 `analytics` schema。可用环境变量 `OLIST_RAW_DATABASE` 和 `OLIST_WAREHOUSE_DATABASE` 分别指定输入和输出路径。

| 维表 | 粒度与关联 |
|---|---|
| `dim_customers` | 每个 `customer_id` 一行。订单按该键关联，买家数按 `customer_unique_id` 去重。 |
| `dim_products` | 每个 `product_id` 一行。商品项按该键关联，保留原始品类名和可用的英文翻译。 |
| `dim_sellers` | 每个 `seller_id` 一行。商品项按该键关联。 |
| `dim_geography` | 每个邮编前缀一行。客户和卖家按文本邮编前缀关联。以有效坐标的经纬度中位数代表该前缀，缺少坐标时保留前缀并将坐标留空。 |
| `dim_calendar` | 下单日期范围内每天一行，包含无订单日期。`date_day` 关联下单自然日，`date_month` 为所在月份的首日。 |

`dbt build` 检查维度键非空且唯一、邮编关联覆盖、日历连续性，以及订单和商品项关联后是否各自保留一行。

`fct_orders` 每个 `order_id` 一行，按 `customer_id` 和 `order_purchase_date` 关联客户与日历。已送达且实际、预计送达日期齐备时，`is_delivery_eligible` 为真。在有资格的订单中，实际送达自然日晚于预计送达自然日时，`is_delivery_late` 为真。构建会逐单核对事实表与源表，并验证配送标记的日期边界。

`fct_order_items` 每个 `(order_id, order_item_id)` 一行，关联订单、商品和卖家。构建按商品项核对源表的行数、商品价格 `price` 和运费 `freight_value`。

`fct_payments` 每个 `(order_id, payment_sequential)` 一行，通过 `order_id` 关联订单，保留支付方式和分期数。构建按支付记录核对源表的行数和支付金额 `payment_value`。两张明细事实表均检查订单关联，金额保留 `DECIMAL(18,2)`。

`fct_order_reviews` 为有 1 至 5 星评价的订单保留一条有效评价，通过 `order_id` 关联订单。优先选择提交时间 `review_answer_timestamp` 最新的评价，缺失提交时间的评价排在后面。提交时间并列时按 `review_id` 升序，再按评价创建时间降序和评分升序选取。构建会检查订单键、评分范围和并列规则。

### 验证构建检查

`dbt build` 要求源表 `raw.orders.order_id` 非空且唯一。发现重复时构建返回非零退出码，重复键和记录数写入 `analytics_dbt_test__audit.source_unique_olist_raw_orders_order_id`。

在项目根目录运行以下测试。测试将 `archive` 中的 CSV 重新导入临时库，验证完整构建通过，再在源库副本中复制一笔订单，验证唯一性检查使构建失败并记录该键。

```powershell
uv run --locked python -m unittest discover -s tests -p test_dbt_build.py -v
```

## 发布分析快照

在项目根目录运行发布命令。命令会重新导入 CSV、运行 `dbt build` 并用 MetricFlow 校验语义清单，再切换当前版本。发布目录取自 `.env` 的 `OLIST_SNAPSHOT_DIR`，缺省为 `.olist/snapshots`。可用 `--source-dir` 和 `--snapshot-dir` 指定其它目录。

```powershell
uv --cache-dir .uv-cache run --locked --offline python -m olist_agent.snapshots
```

`current.json` 记录当前的 `data_version` 和 `semantic_version`，分别是 `warehouse.duckdb` 与 `semantic_manifest.json` 的 SHA-256。每对文件保存在独立版本目录，目录内的 `snapshot.json` 同时记录源文件哈希及行数。导入或校验失败时，当前指针继续指向上次成功发布的版本。

在查询或报告开始时，调用 `olist_agent.snapshots.load_current_snapshot(snapshot_dir)` 固定一对路径。使用该对象的 `database_path` 以只读方式打开 DuckDB，并从 `semantic_manifest_path` 读取配套清单。保存两个版本号后，可用 `load_snapshot(snapshot_dir, data_version, semantic_version)` 重新打开同一快照。

## 指标目录与请求校验

从固定快照加载指标目录后，可通过 `catalog.metrics` 获取指标口径、单位、时间字段与兼容维度。`validate_query` 接受中文别名或指标、维度的标识符，并返回使用标准标识符的 `SemanticQuery`。

```python
from olist_agent.config import load_snapshot_dir
from olist_agent.metric_catalog import MetricCatalog
from olist_agent.metricflow_compiler import MetricFlowCompiler
from olist_agent.semantic_query import validate_query
from olist_agent.snapshots import load_current_snapshot

snapshot = load_current_snapshot(load_snapshot_dir())
catalog = MetricCatalog.from_snapshot(snapshot)
query = validate_query(catalog, {
    "metrics": ["支付金额"],
    "group_by": ["客户州", "月份"],
    "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
    "filters": [{"dimension": "客户州", "operator": "in", "values": ["AL", "SP"]}],
    "order_by": [{"field": "支付金额", "direction": "desc"}],
    "limit": 100,
})
compiled = MetricFlowCompiler(snapshot).compile(query)
print(compiled.sql)
print(compiled.parameters)
```

日期范围包含起始日并排除截止日。行数默认上限为 1,000，每次请求可指定 1 至 10,000 行。校验失败会抛出 `QueryValidationError`。用 `code` 区分原因，指标歧义可读取 `candidates`，维度不兼容可读取 `available_dimensions`。

编译适配器使用固定快照的语义清单，输出一条 DuckDB `SELECT` 和独立的绑定参数。日期范围在下单日上生成 `>= $date_start` 和 `< $date_end`。需要核对结果时，可用只读连接打开 `compiled.snapshot.database_path`，将 `compiled.sql` 和 `compiled.parameters` 一起传给 DuckDB。

## 执行语义查询

`DuckDBQueryExecutor(snapshot).execute(query)` 在固定快照上执行类型化查询。执行器检查 SQL、允许读取的分析表及行数上限。可通过 `timeout_seconds` 指定执行时限，默认为 10 秒。

结果包括查询 ID、实际执行的 SQL 与参数、指标口径、版本，以及日历覆盖与请求范围的交集。`empty` 表示无匹配数据，`timeout` 表示查询已超时，`ok` 的结果行保留数字 `0`。零分母时比率为 `None`，可在 `undefined_ratios` 查看对应的行和原因。查询配送延迟率会同时返回延迟订单量与有效配送订单量。

## 问数 HTTP API

配置 `.env` 后，在项目根目录启动本地服务。发布分析快照后即可查询数据。

```powershell
uv run --locked uvicorn olist_agent.api:create_app --factory --host 127.0.0.1 --port 8000
```

服务提供交互式文档和可供客户端生成器读取的接口定义。 [Swagger UI](http://127.0.0.1:8000/docs) · [OpenAPI JSON](http://127.0.0.1:8000/openapi.json)

| 接口 | 请求 | 返回 |
|---|---|---|
| `POST /chat` | JSON `question` 必填，`thread_id` 可省略 | 闲聊回复、问数结果或待澄清状态，并返回 `thread_id` |
| `POST /chat/{thread_id}/resume` | JSON `choice` 填候选指标的 `name` 或可唯一匹配的中文名称 | 用同一会话查询原问题，保留原日期、筛选和快照版本 |
| `GET /metrics` | 无请求体 | 当前数据及语义版本、指标定义和各指标的兼容维度 |
| `GET /health` | 无请求体 | 服务名、当前快照版本及读取状态。检查语义清单和分析库，可独立于远程模型调用 |

省略 `thread_id` 会创建新会话。追问在 `POST /chat` 请求体中带回会话 ID，恢复则把同一个 ID 放在 URL 中。自带的会话 ID 支持 1 至 128 个字母、数字、短横线或下划线。

下面的 PowerShell 示例先读取健康和指标接口，再提交有歧义的“销售额”并选择支付金额。

```powershell
$base = 'http://127.0.0.1:8000'
Invoke-RestMethod "$base/health"
Invoke-RestMethod "$base/metrics"

$question = @{ question = '2018 年上半年销售额' } | ConvertTo-Json -Compress
$reply = Invoke-RestMethod "$base/chat" -Method Post -ContentType 'application/json; charset=utf-8' -Body $question
if ($reply.status -eq 'needs_clarification') {
    $reply.candidates | Select-Object name,label
    $choice = @{ choice = 'payment_amount' } | ConvertTo-Json -Compress
    $reply = Invoke-RestMethod "$base/chat/$($reply.thread_id)/resume" -Method Post -ContentType 'application/json; charset=utf-8' -Body $choice
}
$reply | ConvertTo-Json -Depth 12
```

客户端按 JSON 的 `status` 判断后续动作。`ok`、`empty` 和 `timeout` 带有 `text`、`result` 和可空的 `chart`。在 `result` 中可读取聚合行、查询条件、指标口径、覆盖区间、SQL、绑定参数和版本。日期采用 ISO 格式，定点金额以字符串保留精度，计数和比率是 JSON 数字。不可计算的比率用 `null` 表示，原因见 `result.undefined_ratios`。

| HTTP | `status` | 客户端行为 |
|---|---|---|
| 200 | `chat_reply` | 展示 `text`，沿用返回的 `thread_id` |
| 200 | `ok` / `empty` | 展示结果或空结果提示 |
| 200 | `needs_clarification` | 展示 `candidates`，收到选择后用原会话恢复 |
| 200 | `unsupported_query` | 展示 `message` 和可用的 `available_dimensions` |
| 400 | `invalid_choice` | 保留原会话，从返回过的候选口径中重新选择 |
| 409 | `no_pending_clarification` | 当前会话没有待恢复的澄清 |
| 422 | 请求格式无效 | 读取 FastAPI 的 `detail` 字段定位缺失或无效字段 |
| 500 | `query_failed` | 读取 `code`，区分编译失败和执行失败 |
| 502 | `model_request_failed` / `invalid_model_response` | 读取 `code` 和 `message`，有字段问题时读取 `field` |
| 503 | `model_unavailable` / `snapshot_unavailable` / `checkpoint_unavailable` | 可根据 `code` 定位不可用的依赖，`retryable` 为 `true` 时可在原会话重试 |
| 504 | `timeout` | 提示缩小查询范围，保留返回的查询依据 |

`GET /metrics` 和 `GET /health` 在各自检查通过时返回 `200` 和 `status: "ok"`。无法读取当前快照或语义清单时，两者都返回 `503` 和 `status: "snapshot_unavailable"`。健康接口也用这个状态报告分析库读取失败，具体原因可读取 `code`。

## Streamlit 问数页面

先启动上文的 FastAPI 服务，再在项目根目录打开一个新终端启动页面。

```powershell
uv run --locked streamlit run ui/app.py
```

默认连接 `http://127.0.0.1:8000`。如果 FastAPI 使用其它地址，在启动 Streamlit 的终端设置 `OLIST_API_BASE_URL`。在页面底部输入中文问题，同一会话内可直接追问，例如“再按月展示各州”。遇到“销售额”这类歧义时，选择口径并点击「确认口径」即可恢复查询。结果按数据形状展示表格和图表，展开「查询依据与 SQL」可以查看指标定义、查询 SQL、绑定参数及版本。侧栏「新建会话」用于另起一轮分析。

## Streamlit 报告页面

在问数获得结果后，点击侧栏的「用此范围创建报告」。报告页会预填已确认的分析日期、客户州和可用的商品品类筛选。也可从侧栏直接打开「经营报告」，自行填写范围。选择模板并核对起止日后，点击「提交报告任务」。截止日不计入分析区间，比较区间可留空，品类筛选只作用于商品品类结构章节。

「任务进度」会自动刷新排队和运行中的任务，也可点击「刷新进度」。任务由下述报告工作进程处理，成功后点击「下载 DOCX」保存文件。若生成失败，任务卡会显示失败阶段和原因。

## 报告工作进程

配置 `.env` 并发布分析快照后，在项目根目录启动工作进程。

```powershell
uv run --locked python -m olist_agent.report_worker
```

加上 `--once` 可尝试处理一项已登记的任务后退出。工作进程默认领取 30 秒租约并每 10 秒续租。租约过期后可重领同一任务，按原报告版本继续执行，并复用通过核验的查询证据或草稿。报告默认最多执行三次。成功后，工作进程登记 `OLIST_REPORT_OUTPUT_DIR` 下 `<report_id>/report.docx` 的位置，同目录保存证据清单和图表。

## 报告 HTTP API

按上文启动 FastAPI 服务和报告工作进程，两者使用同一份 `.env`。

| 接口 | 请求与响应 |
|---|---|
| `POST /reports` | 请求头 `Idempotency-Key` 必填。请求体包含 `template_id` 和 `date_range`，可选 `customer_states`、`product_filters.categories` 和 `comparison_range`。成功接受返回 `202 Accepted`，响应含 `report_id` 和 `status_url`，`Location` 也指向状态入口。 |
| `GET /reports/{report_id}` | 返回 `200` 和当前任务状态。`status` 为 `queued`、`running`、`succeeded` 或 `failed`。同时返回执行阶段 `stage`、尝试次数 `attempt_count`，以及 `versions` 中的数据、语义和模板版本。失败原因见 `error_code` 和 `error_message`，成功后 `download_url` 提供下载入口。 |
| `GET /reports/{report_id}/download` | 读取已登记的 DOCX，返回 `200`、Word 文件媒体类型和附件文件名 `olist-report-<report_id>.docx`。 |

日期范围包含起始日 `start`，排除截止日 `end`。每个新请求使用新幂等键。相同键和相同报告参数重试仍返回 `202` 及原 `report_id`，同键改参数返回 `409 idempotency_conflict`。

| HTTP | `code` 或响应字段 | 含义 |
|---|---|---|
| 404 | `report_not_found` / `report_artifact_unavailable` | 报告任务不存在，或已登记的文件不可用。 |
| 409 | `report_not_ready` / `report_failed` | 下载时任务尚未完成或已经失败。可查看状态入口。 |
| 422 | `detail` | 请求头缺失或无效，或报告参数未通过校验。 |
| 503 | `snapshot_unavailable` / `report_store_unavailable` | 提交所需的分析快照或报告任务库不可用。 |

下面的 PowerShell 示例提交 2018 年上半年的经营概览，轮询状态并保存成功报告。

```powershell
$base = 'http://127.0.0.1:8000'
$headers = @{ 'Idempotency-Key' = [guid]::NewGuid().ToString() }
$body = @{
    template_id = 'business_overview'
    date_range = @{ start = '2018-01-01'; end = '2018-07-01' }
} | ConvertTo-Json -Depth 4
$accepted = Invoke-WebRequest "$base/reports" -Method Post -Headers $headers `
    -ContentType 'application/json; charset=utf-8' -Body $body
$accepted.StatusCode  # 202
$report = $accepted.Content | ConvertFrom-Json

for ($poll = 0; $poll -lt 60; $poll++) {
    $job = Invoke-RestMethod "$base$($report.status_url)"
    if ($job.status -in 'succeeded', 'failed') { break }
    Start-Sleep -Seconds 2
}
if ($job.status -eq 'succeeded') {
    Invoke-WebRequest "$base$($job.download_url)" -OutFile "olist-report-$($job.report_id).docx"
} else {
    $job | ConvertTo-Json -Depth 4
}
```

## 项目目录

- `src/olist_agent/` 存放 Python 应用代码。
- `warehouse/` 存放 dbt 数据建模代码。
- `ui/` 存放 Streamlit 页面。
- `archive/` 存放原始 Olist CSV。
