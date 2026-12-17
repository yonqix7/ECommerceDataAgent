"""Convert model output into a validated Olist semantic query plan."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, ClassVar, Literal

from pydantic import Field

from olist_agent.metric_catalog import DimensionInfo, MetricCatalog, MetricInfo, QueryValidationError
from olist_agent.model_adapter import ModelAdapter, ModelAdapterError, ModelFailureStatus, generate_structured_output
from olist_agent.semantic_query import DEFAULT_QUERY_LIMIT, QueryInput, QueryName, SemanticQuery, validate_query


QueryPlanFailureStatus = ModelFailureStatus | Literal["needs_clarification", "unsupported_query"]


_INSTRUCTIONS = """
你为 Olist 数据分析生成查询计划。根据 question 和候选指标目录填写 query。
优先使用目录中的标准标识符。如果问题里的指标别名对应多个口径（例如销售额），
在 metrics 中保留原词，由程序提供澄清选项。保留用户要求的指标和分组，即使目录没有对应项
或两者不兼容，由程序校验并解释。与 Olist 数据分析无关的问题返回 {"query": null}。
只使用 SemanticQuery 提供的字段。筛选条件用类型化 filters 表达。日期用 YYYY-MM-DD，
起始日包含在查询范围内，截止日不包含在内。首次查询未指定的日期和筛选保持为空。
要求最高或最低时设置相应排序与行数上限。
""".strip()

_EXAMPLE = {
    "query": {
        "metrics": ["delivery_delay_rate"],
        "group_by": ["customer__customer_state"],
        "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
        "order_by": [{"field": "delivery_delay_rate", "direction": "desc"}],
        "limit": 1,
    }
}

_FOLLOWUP_INSTRUCTIONS = """
previous_query 是上轮已通过校验的查询。本轮只填写用户要修改的字段。指标、日期和筛选条件默认沿用。
追加分组请使用 add_group_by，只列出新增维度。替换原有分组请使用 group_by。
例如原来按州分组，“再按月展示各州”使用 {"query": {"add_group_by": ["metric_time__month"]}}。
显式取消时间范围用 date_range: null，清除筛选、排序、分组时相应字段用空数组。
分组变化后使用本轮的排序和行数限制，用户明确提出时才填写。
如果仅更换指标，请调整或清除不再适用的排序。
""".strip()


class _ModelQueryOutput(QueryInput):
    query: SemanticQuery | None


class _QueryChanges(SemanticQuery):
    # 缺省指标由程序继承，显式提供的指标仍必须是非空列表。
    metrics: Annotated[tuple[QueryName, ...], Field(min_length=1)] = ()
    add_group_by: tuple[QueryName, ...] = ()


class _ModelFollowupOutput(QueryInput):
    query: _QueryChanges | None


@dataclass(frozen=True)
class QueryPlan:
    status: ClassVar[Literal["ok"]] = "ok"
    query: SemanticQuery


@dataclass(frozen=True)
class QueryPlanFailure:
    status: QueryPlanFailureStatus
    code: str
    message: str
    field: str | None = None
    retryable: bool = False
    proposed_query: SemanticQuery | None = None
    candidates: tuple[MetricInfo, ...] = ()
    available_dimensions: tuple[DimensionInfo, ...] = ()
    ambiguous_term: str | None = None


def plan_query(
    model: ModelAdapter,
    catalog: MetricCatalog,
    question: str,
    *,
    candidate_metrics: Sequence[MetricInfo] | None = None,
) -> QueryPlan | QueryPlanFailure:
    """Request a structured plan and check it against the pinned metric catalog."""
    metrics = catalog.metrics if candidate_metrics is None else candidate_metrics
    proposal = draft_query(model, question, candidate_metrics=metrics)
    if isinstance(proposal, QueryPlanFailure):
        return proposal
    return validate_query_plan(catalog, proposal)


def draft_query(
    model: ModelAdapter,
    question: str,
    *,
    candidate_metrics: Sequence[MetricInfo],
    previous_query: SemanticQuery | None = None,
) -> SemanticQuery | QueryPlanFailure:
    """Parse the model's structured proposal before checking business semantics."""
    prompt = json.dumps(
        {
            "question": question,
            **({"previous_query": previous_query.model_dump(mode="json")} if previous_query is not None else {}),
            "metrics": [
                {
                    "name": metric.name,
                    "label": metric.label,
                    "aliases": metric.aliases,
                    "description": metric.description,
                    "dimensions": [
                        {
                            "name": dimension.name,
                            "label": dimension.label,
                            "aliases": dimension.aliases,
                            "value_type": dimension.value_type,
                        }
                        for dimension in metric.dimensions
                    ],
                }
                for metric in candidate_metrics
            ],
        },
        ensure_ascii=False,
    )
    try:
        if previous_query is None:
            output = generate_structured_output(
                model, _ModelQueryOutput, instructions=_INSTRUCTIONS, prompt=prompt, example=_EXAMPLE
            ).query
        else:
            output = generate_structured_output(
                model,
                _ModelFollowupOutput,
                instructions=f"{_INSTRUCTIONS}\n{_FOLLOWUP_INSTRUCTIONS}",
                prompt=prompt,
                example={"query": {"add_group_by": ["metric_time__month"]}},
            ).query
    except ModelAdapterError as error:
        return QueryPlanFailure(error.status, error.code, str(error), field=error.field, retryable=error.retryable)

    if output is None:
        return QueryPlanFailure("unsupported_query", "out_of_scope", "该问题超出 Olist 数据分析范围。")

    if isinstance(output, _QueryChanges) and previous_query is not None:
        return _merge_followup(previous_query, output)
    return output


def _merge_followup(previous: SemanticQuery, changes: _QueryChanges) -> SemanticQuery:
    # 区分模型省略的字段和显式传入的空值，后者用于清除已确认的条件。
    supplied = changes.model_dump(exclude_unset=True, exclude={"add_group_by"})
    merged = previous.model_dump() | supplied
    if changes.add_group_by:
        merged["group_by"] = tuple(dict.fromkeys((*merged["group_by"], *changes.add_group_by)))
    if merged["group_by"] != previous.group_by:
        # 上轮的排行针对旧分组，例如取首州的限制不能裁掉本轮的州与月份。
        merged["order_by"] = supplied.get("order_by", ())
        merged["limit"] = supplied.get("limit", DEFAULT_QUERY_LIMIT)
    return SemanticQuery.model_validate(merged)


def validate_query_plan(catalog: MetricCatalog, proposal: SemanticQuery) -> QueryPlan | QueryPlanFailure:
    """Resolve aliases and check the plan against the pinned catalog."""
    try:
        return QueryPlan(validate_query(catalog, proposal))
    except QueryValidationError as error:
        ambiguous = error.code == "ambiguous_metric"
        return QueryPlanFailure(
            "needs_clarification" if ambiguous else "unsupported_query",
            error.code,
            str(error),
            field=error.field,
            proposed_query=proposal if ambiguous else None,
            candidates=error.candidates,
            available_dimensions=error.available_dimensions,
            ambiguous_term=error.ambiguous_term,
        )
