"""Typed query inputs and validation for the Olist semantic layer."""

from collections.abc import Mapping
from datetime import date
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    StringConstraints,
    ValidationError,
    model_validator,
)

from olist_agent.metric_catalog import DimensionInfo, MetricCatalog, MetricInfo, QueryValidationError


DEFAULT_QUERY_LIMIT = 1_000
MAX_QUERY_LIMIT = 10_000
QueryName = Annotated[StrictStr, StringConstraints(strip_whitespace=True, min_length=1)]
FilterValue = StrictStr | StrictInt


def _parse_date(value: object) -> date:
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise ValueError("日期必须采用 YYYY-MM-DD 格式。") from None
        if parsed.isoformat() == value:
            return parsed
    raise ValueError("日期必须采用 YYYY-MM-DD 格式。")


class QueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


class DateRange(QueryInput):
    """The start day is inclusive and the end day is exclusive."""

    start: Annotated[date, BeforeValidator(_parse_date)]
    end: Annotated[date, BeforeValidator(_parse_date)]

    @model_validator(mode="after")
    def validate_range(self) -> Self:
        if self.start >= self.end:
            raise ValueError("开始日期必须早于截止日期。")
        return self


class ComparisonFilter(QueryInput):
    dimension: QueryName
    operator: Literal["eq", "ne", "lt", "lte", "gt", "gte"]
    value: FilterValue


class MembershipFilter(QueryInput):
    dimension: QueryName
    operator: Literal["in", "not_in"]
    values: Annotated[tuple[FilterValue, ...], Field(min_length=1)]


class NullFilter(QueryInput):
    dimension: QueryName
    operator: Literal["is_null", "is_not_null"]


DimensionFilter = Annotated[ComparisonFilter | MembershipFilter | NullFilter, Field(discriminator="operator")]


class SortOrder(QueryInput):
    field: QueryName
    direction: Literal["asc", "desc"] = "asc"


class SemanticQuery(QueryInput):
    metrics: Annotated[tuple[QueryName, ...], Field(min_length=1)]
    group_by: tuple[QueryName, ...] = ()
    date_range: DateRange | None = None
    filters: tuple[DimensionFilter, ...] = ()
    order_by: tuple[SortOrder, ...] = ()
    limit: Annotated[StrictInt, Field(ge=1, le=MAX_QUERY_LIMIT)] = DEFAULT_QUERY_LIMIT


def validate_query(catalog: MetricCatalog, request: SemanticQuery | Mapping[str, object]) -> SemanticQuery:
    """Validate a structured request and normalize all metric and dimension names."""
    try:
        query = SemanticQuery.model_validate(request)
    except ValidationError as error:
        issue = error.errors(include_url=False, include_context=False, include_input=False)[0]
        field = ".".join(map(str, issue["loc"])) or "query"
        raise QueryValidationError("invalid_request", f"字段「{field}」无效。{issue['msg']}", field=field) from error

    metrics = tuple(catalog.resolve_metric(name) for name in query.metrics)
    metric_names = tuple(metric.name for metric in metrics)
    _check_unique(metric_names, "metrics")
    available = catalog.dimensions_for(metric_names)
    dimensions = {dimension.name for dimension in available}

    def require_dimension(name: str, field: str) -> DimensionInfo:
        dimension = catalog.find_dimension(name)
        if dimension is None:
            raise QueryValidationError(
                "unknown_dimension", f"未找到维度「{name}」。", field=field, available_dimensions=available
            )
        if dimension.name not in dimensions:
            raise QueryValidationError(
                "incompatible_dimension", _dimension_error(metrics, dimension), field=field,
                available_dimensions=available,
            )
        return dimension

    group_by = tuple(require_dimension(name, "group_by").name for name in query.group_by)
    _check_unique(group_by, "group_by")
    filters = tuple(_validate_filter(item, require_dimension(item.dimension, "filters")) for item in query.filters)

    order_by = []
    for sort in query.order_by:
        dimension = catalog.find_dimension(sort.field)
        if dimension is not None:
            field = dimension.name
        else:
            try:
                field = catalog.resolve_metric(sort.field).name
            except QueryValidationError as error:
                raise QueryValidationError(
                    "invalid_sort", f"排序字段「{sort.field}」无效。{error}", field="order_by",
                    candidates=error.candidates,
                ) from error
        if field not in (*metric_names, *group_by):
            raise QueryValidationError(
                "invalid_sort", f"排序字段「{sort.field}」必须是已选指标或分组维度。", field="order_by"
            )
        order_by.append(sort.model_copy(update={"field": field}))
    _check_unique(tuple(sort.field for sort in order_by), "order_by")

    return query.model_copy(update={
        "metrics": metric_names, "group_by": group_by, "filters": filters, "order_by": tuple(order_by)
    })


def _dimension_error(metrics: tuple[MetricInfo, ...], dimension: DimensionInfo) -> str:
    labels = "、".join(metric.label for metric in metrics)
    if any(metric.name == "payment_amount" for metric in metrics) and dimension.name.startswith("product__product_category_name"):
        return f"「{labels}」无法按「{dimension.label}」查询，支付流水没有按商品品类分摊。"
    return f"「{dimension.label}」不适用于所选指标「{labels}」。"


def _check_unique(names: tuple[str, ...], field: str) -> None:
    if len(names) != len(set(names)):
        raise QueryValidationError("duplicate_field", f"「{field}」含有重复项。", field=field)


def _validate_filter(item: DimensionFilter, dimension: DimensionInfo) -> DimensionFilter:
    if isinstance(item, ComparisonFilter):
        if dimension.value_type == "text" and item.operator in ("lt", "lte", "gt", "gte"):
            raise QueryValidationError(
                "invalid_filter_operator", f"「{dimension.label}」不支持大小比较。", field="filters"
            )
        _validate_filter_value(item.value, dimension)
    elif isinstance(item, MembershipFilter):
        for value in item.values:
            _validate_filter_value(value, dimension)
    return item.model_copy(update={"dimension": dimension.name})


def _validate_filter_value(value: FilterValue, dimension: DimensionInfo) -> None:
    match dimension.value_type:
        case "integer":
            valid = isinstance(value, int) and value >= 0
            expected = "非负整数"
        case "date":
            try:
                _parse_date(value)
                valid = True
            except ValueError:
                valid = False
            expected = "YYYY-MM-DD 日期"
        case "text":
            valid = isinstance(value, str) and bool(value.strip()) and "\x00" not in value
            expected = "非空文本"
    if not valid:
        raise QueryValidationError(
            "invalid_filter_value", f"「{dimension.label}」的筛选值必须是{expected}。", field="filters"
        )
