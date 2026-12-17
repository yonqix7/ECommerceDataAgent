"""Discover Olist metrics and compatible dimensions from a pinned semantic manifest."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence
from unicodedata import normalize

from metricflow_semantic_interfaces.implementations.semantic_manifest import PydanticSemanticManifest
from metricflow_semantic_interfaces.references import MetricReference
from metricflow_semantics.model.dbt_manifest_parser import parse_manifest_from_dbt_generated_manifest
from metricflow_semantics.model.semantic_manifest_lookup import SemanticManifestLookup
from metricflow_semantics.model.semantics.linkable_element import LinkableElementType
from metricflow_semantics.naming.dunder_scheme import DunderNamingScheme

from olist_agent.snapshots import Snapshot


METRIC_METADATA = {
    "order_count": ("笔", ("订单数", "总订单量")),
    "buyer_count": ("人", ("去重买家数", "独立买家数")),
    "eligible_delivery_order_count": ("笔", ("有效配送订单数",)),
    "late_order_count": ("笔", ("延迟订单数",)),
    "delivery_delay_rate": ("比例", ("延迟率", "配送延误率")),
    "delivered_item_amount": ("BRL", ("商品金额", "销售额")),
    "delivered_freight_amount": ("BRL", ("运费", "运费金额")),
    "payment_amount": ("BRL", ("支付总额", "销售额")),
    "average_review_score": ("星", ("平均星级",)),
    "low_review_rate": ("比例", ("低评分率",)),
    "valid_review_count": ("条", ("有效评价量",)),
}

DIMENSION_LABELS = {
    "customer": ("客户编号", ("客户 ID",)),
    "order": ("订单编号", ("订单 ID",)),
    "product": ("商品编号", ("商品 ID",)),
    "seller": ("卖家", ("卖家编号", "卖家 ID")),
    "customer__customer_state": ("客户州", ("州", "客户所在州", "customer_state")),
    "seller__seller_state": ("卖家州", ("卖家所在州", "seller_state")),
    "product__product_category_name": ("商品品类", ("品类", "商品类别", "product_category_name")),
    "product__product_category_name_english": ("英文品类", ("product_category_name_english",)),
    "order__order_status": ("订单状态", ("order_status",)),
    "payment__payment_type": ("支付方式", ("payment_type",)),
    "payment__payment_installments": ("分期数", ("支付分期", "分期", "payment_installments")),
    "metric_time__day": ("下单日", ("日期", "下单日期", "天", "日", "metric_time", "order_purchase_date")),
    "metric_time__week": ("下单周", ("周",)),
    "metric_time__month": ("下单月份", ("月", "月份", "下单月")),
    "metric_time__quarter": ("下单季度", ("季度",)),
    "metric_time__year": ("下单年份", ("年", "年份")),
}


@dataclass(frozen=True)
class DimensionInfo:
    name: str
    label: str
    aliases: tuple[str, ...]
    value_type: Literal["text", "integer", "date"]
    is_entity: bool = False


@dataclass(frozen=True)
class MetricInfo:
    name: str
    label: str
    aliases: tuple[str, ...]
    description: str
    formula: str | None
    unit: str | None
    time_fields: tuple[str, ...]
    fixed_filters: tuple[str, ...]
    dimensions: tuple[DimensionInfo, ...]


class QueryValidationError(ValueError):
    """An invalid request, with options for a clarification or correction when available."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str,
        candidates: tuple[MetricInfo, ...] = (),
        available_dimensions: tuple[DimensionInfo, ...] = (),
        ambiguous_term: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.field = field
        self.candidates = candidates
        self.available_dimensions = available_dimensions
        self.ambiguous_term = ambiguous_term


class MetricCatalog:
    def __init__(self, manifest: PydanticSemanticManifest) -> None:
        self._manifest_lookup = SemanticManifestLookup(manifest)
        self._names = DunderNamingScheme()
        self._metrics: dict[str, MetricInfo] = {}
        self._metric_aliases: dict[str, list[MetricInfo]] = {}
        self._dimension_aliases: dict[str, DimensionInfo] = {}
        dimensions_by_name: dict[str, DimensionInfo] = {}

        for metric in manifest.metrics:
            params = metric.type_params
            if params.is_private:
                continue
            unit, aliases = METRIC_METADATA.get(metric.name, (None, ()))
            time_specs = self._manifest_lookup.metric_lookup.get_aggregation_time_dimension_specs(
                MetricReference(metric.name)
            )
            formula = params.expr
            if params.metric_aggregation_params and formula:
                formula = f"{params.metric_aggregation_params.agg.value}({formula})"
            if params.numerator and params.denominator:
                formula = f"{params.numerator.name} / {params.denominator.name}"
            fixed_filters = tuple(rule.where_sql_template for rule in metric.filter.where_filters) if metric.filter else ()
            info = MetricInfo(
                name=metric.name,
                label=metric.label or metric.name,
                aliases=aliases,
                description=metric.description or "",
                formula=formula,
                unit=unit,
                time_fields=tuple(sorted({spec.element_name for spec in time_specs if spec.element_name != "metric_time"})),
                fixed_filters=fixed_filters,
                dimensions=self.dimensions_for((metric.name,)),
            )
            self._metrics[info.name] = info
            for key in dict.fromkeys(map(_key, (info.name, info.label, *info.aliases))):
                self._metric_aliases.setdefault(key, []).append(info)
            dimensions_by_name.update((dimension.name, dimension) for dimension in info.dimensions)

        for dimension in dimensions_by_name.values():
            for alias in (dimension.name, dimension.label, *dimension.aliases):
                self._dimension_aliases[_key(alias)] = dimension

    @classmethod
    def from_manifest(cls, path: str | Path) -> "MetricCatalog":
        manifest = parse_manifest_from_dbt_generated_manifest(Path(path).read_text(encoding="utf-8"))
        return cls(manifest)

    @classmethod
    def from_snapshot(cls, snapshot: Snapshot) -> "MetricCatalog":
        return cls.from_manifest(snapshot.semantic_manifest_path)

    @property
    def metrics(self) -> tuple[MetricInfo, ...]:
        return tuple(self._metrics.values())

    @property
    def manifest_lookup(self) -> SemanticManifestLookup:
        return self._manifest_lookup

    def search_metrics(self, question: str) -> tuple[MetricInfo, ...]:
        """Prioritize metrics whose names, labels or aliases occur in the question."""
        text = _key(question)
        scores: dict[str, int] = {}
        for alias, metrics in self._metric_aliases.items():
            if alias in text:
                for metric in metrics:
                    scores[metric.name] = max(scores.get(metric.name, 0), len(alias))

        # 优先完整名称，并保留同义口径与未命中的条目，覆盖歧义和目录外的自然表达。
        return tuple(sorted(self.metrics, key=lambda item: -scores.get(item.name, 0)))

    def resolve_metric(self, name: str) -> MetricInfo:
        matches = tuple(self._metric_aliases.get(_key(name), ()))
        if not matches:
            raise QueryValidationError("unknown_metric", f"未找到指标「{name}」。", field="metrics")
        if len(matches) > 1:
            labels = "、".join(metric.label for metric in matches)
            raise QueryValidationError(
                "ambiguous_metric", f"「{name}」可指{labels}，请选择口径。",
                field="metrics", candidates=matches, ambiguous_term=name,
            )
        return matches[0]

    def find_dimension(self, name: str) -> DimensionInfo | None:
        return self._dimension_aliases.get(_key(name))

    def dimensions_for(self, metric_names: Sequence[str]) -> tuple[DimensionInfo, ...]:
        """Return the dimensions shared by the supplied canonical metric names."""
        group_by = self._manifest_lookup.metric_lookup.get_common_group_by_items(tuple(map(MetricReference, metric_names)))
        dimensions: dict[str, DimensionInfo] = {}
        for item in group_by.annotated_specs:
            if item.date_part is not None or len(item.entity_link_names) > 1:
                continue
            # Use the shared metric time axis and the direct names of join entities.
            if item.element_type == LinkableElementType.TIME_DIMENSION and item.element_name != "metric_time":
                continue
            if item.element_type == LinkableElementType.ENTITY and item.entity_link_names:
                continue
            name = self._names.input_str(item.spec)
            if name is None:
                continue
            label, aliases = DIMENSION_LABELS.get(name, (name, ()))
            value_type: Literal["text", "integer", "date"] = "text"
            if item.element_type == LinkableElementType.TIME_DIMENSION:
                value_type = "date"
            elif name == "payment__payment_installments":
                value_type = "integer"
            dimensions[name] = DimensionInfo(
                name, label, aliases, value_type, is_entity=item.element_type == LinkableElementType.ENTITY
            )
        return tuple(dimensions[name] for name in sorted(dimensions))


def _key(name: str) -> str:
    return normalize("NFKC", name).strip().casefold()
