# Proposal

## Why

项目已有 Olist 公开订单数据和业务口径规划，需要把它们变成两个可用的入口。用户可以用中文问数，也可以按指定时间范围生成可核对的经营分析报告。

## What Changes

- 把 9 个 Olist CSV 构建为可重复发布的本地分析快照，统一事实表粒度、维度和数据质量检查。
- 通过共享语义查询服务集中执行订单、商品、支付、配送和评分指标，为问数与报告提供一致口径和版本信息。
- 提供中文问数、多轮追问、口径澄清和恢复，交付结构化结果、图表和统计依据。
- 提供经营概览报告任务、进度与下载，导出包含指标、趋势、结论及证据的 DOCX 文件。

## Capabilities

### New Capabilities

- `olist-data-snapshots`: Olist 源数据导入、分析建模、质量校验与版本化快照发布。
- `semantic-queries`: 指标目录、查询校验、只读指标执行及可追溯结果。
- `interactive-analytics`: 中文交互式问数、澄清恢复和结果展示。
- `analysis-reporting`: 经营分析报告的证据生成、后台任务、状态查询和文件交付。

### Modified Capabilities

## Impact

新增 Python 分析应用、dbt 数据项目、FastAPI 服务和 Streamlit 页面。首版部署在 Windows 单机，使用 LangGraph、MetricFlow、DuckDB 和 SQLite，按需接入支持结构化输出的模型端点。验收使用项目的 Olist 原始 CSV。
