"""Typed report inputs and versioned definitions for the Olist business overview."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, StrictStr, StringConstraints, field_validator

from olist_agent.semantic_query import DateRange, MembershipFilter, QueryInput, QueryName


CUSTOMER_STATE_DIMENSION = "customer__customer_state"
PRODUCT_CATEGORY_DIMENSION = "product__product_category_name"
BRAZILIAN_STATE_CODES = frozenset(
    "AC AL AM AP BA CE DF ES GO MA MG MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO".split()
)

ReportStage = Literal["plan", "query", "evidence", "draft", "verify", "render", "validate_artifact", "publish"]


@dataclass(frozen=True)
class ReportVersions:
    data_version: str
    semantic_version: str
    template_version: str


def _normalize_customer_state(value: str) -> str:
    code = value.upper()
    if code not in BRAZILIAN_STATE_CODES:
        raise ValueError("客户州必须是有效的巴西州代码，例如 AL 或 SP。")
    return code


CustomerState = Annotated[QueryName, AfterValidator(_normalize_customer_state)]
ProductCategory = Annotated[
    StrictStr, StringConstraints(strip_whitespace=True, min_length=1, pattern=r"^[^\x00]+$")
]


@dataclass(frozen=True)
class ReportSection:
    section_id: str
    title: str
    metrics: tuple[str, ...] = ()
    group_by: tuple[str, ...] = ()
    filter_dimensions: tuple[str, ...] = ()
    rank_by: str | None = None
    required_metrics: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReportTemplate:
    template_id: str
    template_version: str
    title: str
    sections: tuple[ReportSection, ...]


BUSINESS_OVERVIEW_V1 = ReportTemplate(
    template_id="business_overview",
    template_version="1.0.0",
    title="Olist 经营概览",
    sections=(
        ReportSection("summary", "摘要"),
        ReportSection(
            "key_metrics", "核心指标",
            metrics=("order_count", "buyer_count", "delivered_item_amount", "payment_amount"),
            filter_dimensions=(CUSTOMER_STATE_DIMENSION,),
            required_metrics=("order_count",),
        ),
        ReportSection(
            "monthly_trends", "月度趋势",
            metrics=("order_count", "delivered_item_amount", "payment_amount"),
            group_by=("metric_time__month",),
            filter_dimensions=(CUSTOMER_STATE_DIMENSION,),
            required_metrics=("order_count",),
        ),
        ReportSection(
            "regional_structure", "州结构",
            metrics=("order_count", "delivery_delay_rate"),
            group_by=(CUSTOMER_STATE_DIMENSION,),
            filter_dimensions=(CUSTOMER_STATE_DIMENSION,),
            rank_by="delivery_delay_rate",
            required_metrics=("order_count",),
        ),
        ReportSection(
            "product_structure", "商品品类结构",
            metrics=("delivered_item_amount", "delivered_freight_amount"),
            group_by=(PRODUCT_CATEGORY_DIMENSION,),
            filter_dimensions=(CUSTOMER_STATE_DIMENSION, PRODUCT_CATEGORY_DIMENSION),
            rank_by="delivered_item_amount",
        ),
        ReportSection(
            "delivery_and_reviews", "配送与评价",
            metrics=("delivery_delay_rate", "average_review_score", "low_review_rate", "valid_review_count"),
            filter_dimensions=(CUSTOMER_STATE_DIMENSION,),
        ),
        ReportSection("methodology", "口径与方法附录"),
    ),
)

# Keep each published definition available for resuming jobs pinned to that version.
_TEMPLATES = {
    (BUSINESS_OVERVIEW_V1.template_id, BUSINESS_OVERVIEW_V1.template_version): BUSINESS_OVERVIEW_V1,
}
_CURRENT_TEMPLATE_VERSIONS = {
    BUSINESS_OVERVIEW_V1.template_id: BUSINESS_OVERVIEW_V1.template_version,
}


def get_report_template(template_id: str, *, template_version: str | None = None) -> ReportTemplate:
    """Resolve the current template at submission or an exact version when resuming a job."""
    version = template_version if template_version is not None else _CURRENT_TEMPLATE_VERSIONS.get(template_id)
    if version is None:
        raise ValueError(f"未知报告模板「{template_id}」。")
    try:
        return _TEMPLATES[template_id, version]
    except KeyError:
        raise ValueError(f"报告模板「{template_id}」没有版本「{version}」。") from None


def current_report_templates() -> tuple[ReportTemplate, ...]:
    """List the current versions offered to users creating new reports."""
    return tuple(get_report_template(template_id) for template_id in _CURRENT_TEMPLATE_VERSIONS)


class ProductSectionFilters(QueryInput):
    # Use the values from product__product_category_name as stored in the warehouse.
    categories: tuple[ProductCategory, ...] = ()


class ReportSpec(QueryInput):
    """Validated report parameters with half-open analysis and comparison ranges."""

    template_id: QueryName
    date_range: DateRange
    customer_states: tuple[CustomerState, ...] = ()
    product_filters: ProductSectionFilters = Field(default_factory=ProductSectionFilters)
    comparison_range: DateRange | None = None

    @field_validator("template_id")
    @classmethod
    def validate_template(cls, template_id: str) -> str:
        get_report_template(template_id)
        return template_id

    def filters_for(self, section: ReportSection) -> tuple[MembershipFilter, ...]:
        """Return filters for the section, shared by the analysis and comparison periods."""
        values = {
            CUSTOMER_STATE_DIMENSION: self.customer_states,
            PRODUCT_CATEGORY_DIMENSION: self.product_filters.categories,
        }
        return tuple(
            MembershipFilter(dimension=dimension, operator="in", values=values[dimension])
            for dimension in section.filter_dimensions
            if values[dimension]
        )
