"""Expand report sections into semantic queries and collect their evidence."""

from dataclasses import dataclass
from typing import Literal

from olist_agent.metric_catalog import QueryValidationError
from olist_agent.metricflow_compiler import MetricFlowCompilationError
from olist_agent.query_executor import DuckDBQueryExecutor, QueryExecutionError, QueryResult
from olist_agent.report_spec import ReportSpec, ReportTemplate, get_report_template
from olist_agent.semantic_query import DateRange, SemanticQuery
from olist_agent.snapshots import Snapshot


ReportPeriod = Literal["analysis", "comparison"]


@dataclass(frozen=True)
class ReportQuery:
    evidence_id: str
    section_id: str
    period: ReportPeriod
    query: SemanticQuery


@dataclass(frozen=True)
class ReportQueryPlan:
    template: ReportTemplate
    queries: tuple[ReportQuery, ...]


@dataclass(frozen=True)
class ReportEvidence:
    evidence_id: str
    section_id: str
    period: ReportPeriod
    result: QueryResult


@dataclass(frozen=True)
class ReportEvidenceSet:
    template: ReportTemplate
    data_version: str
    semantic_version: str
    entries: tuple[ReportEvidence, ...]


class ReportEvidenceError(RuntimeError):
    """A chapter query could not provide evidence from the pinned snapshot."""

    def __init__(self, item: ReportQuery, message: str) -> None:
        super().__init__(f"章节「{item.section_id}」的证据「{item.evidence_id}」{message}")
        self.section_id = item.section_id
        self.evidence_id = item.evidence_id
        self.period = item.period


def plan_report_queries(spec: ReportSpec, *, template_version: str | None = None) -> ReportQueryPlan:
    """Assign evidence IDs in template order, with analysis IDs preceding comparisons."""
    template = get_report_template(spec.template_id, template_version=template_version)
    periods: list[tuple[ReportPeriod, DateRange]] = [("analysis", spec.date_range)]
    if spec.comparison_range is not None:
        periods.append(("comparison", spec.comparison_range))

    queries: list[ReportQuery] = []
    for period, date_range in periods:
        for section in template.sections:
            if not section.metrics:
                continue
            query = SemanticQuery(
                metrics=section.metrics,
                group_by=section.group_by,
                date_range=date_range,
                filters=spec.filters_for(section),
            )
            queries.append(ReportQuery(f"E{len(queries) + 1:03d}", section.section_id, period, query))
    return ReportQueryPlan(template, tuple(queries))


def collect_report_evidence(plan: ReportQueryPlan, snapshot: Snapshot) -> ReportEvidenceSet:
    """Run every query against the snapshot pinned for this report."""
    executor = DuckDBQueryExecutor(snapshot)
    versions = (snapshot.data_version, snapshot.semantic_version)
    entries: list[ReportEvidence] = []
    for item in plan.queries:
        try:
            counts = ("delivered_item_amount",) if item.section_id == "product_structure" else ()
            result = executor.execute(item.query, sample_count_metrics=counts)
        except (QueryValidationError, MetricFlowCompilationError, QueryExecutionError) as error:
            raise ReportEvidenceError(item, f"查询失败。{error}") from error
        if (result.data_version, result.semantic_version) != versions:
            raise ReportEvidenceError(item, "返回的数据或语义版本与报告固定的快照不一致。")
        entries.append(ReportEvidence(item.evidence_id, item.section_id, item.period, result))
    return ReportEvidenceSet(plan.template, snapshot.data_version, snapshot.semantic_version, tuple(entries))
