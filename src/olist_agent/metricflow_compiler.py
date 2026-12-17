"""Compile validated metric requests against a pinned DuckDB semantic manifest."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import NoReturn

import duckdb
from metricflow.engine.metricflow_engine import MetricFlowEngine, MetricFlowQueryRequest
from metricflow.protocols.sql_client import SqlClient, SqlEngine
from metricflow.sql.render.duckdb_renderer import DuckDbSqlPlanRenderer
from metricflow_semantic_interfaces.type_enums import AggregationType
from metricflow_semantics.errors.error_classes import MetricFlowException
from metricflow_semantics.model.semantic_manifest_lookup import SemanticManifestLookup
from metricflow_semantics.specs.column_assoc import ColumnAssociation
from metricflow_semantics.specs.dunder_column_association_resolver import DunderColumnAssociationResolver
from metricflow_semantics.specs.instance_spec import InstanceSpec
from metricflow_semantics.sql.sql_bind_parameters import SqlBindParameterSet

from olist_agent.metric_catalog import DimensionInfo, MetricCatalog
from olist_agent.semantic_query import ComparisonFilter, DimensionFilter, MembershipFilter, SemanticQuery, validate_query
from olist_agent.snapshots import Snapshot


ParameterValue = date | int | str
COMPARISON_OPERATORS = {"eq": "=", "ne": "<>", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}


class MetricFlowCompilationError(ValueError):
    """MetricFlow could not produce a single DuckDB SELECT with the expected parameters."""


@dataclass(frozen=True)
class CompiledQuery:
    snapshot: Snapshot
    query: SemanticQuery
    sql: str
    parameters: dict[str, ParameterValue]
    sample_count_columns: tuple[str, ...] = ()
    reported_sample_counts: tuple[tuple[str, str], ...] = ()


class MetricFlowCompiler:
    """Render SQL and its bound values without opening the snapshot database."""

    def __init__(self, snapshot: Snapshot, *, include_sample_counts: bool = False) -> None:
        self._snapshot = snapshot
        self._catalog = MetricCatalog.from_snapshot(snapshot)
        self._sample_counts: dict[str, str] = {}
        manifest_lookup = self._catalog.manifest_lookup
        if include_sample_counts:
            manifest_lookup, self._sample_counts = _with_sample_counts(manifest_lookup)
        self._engine = MetricFlowEngine(
            semantic_manifest_lookup=manifest_lookup,
            sql_client=_DuckDBRenderClient(),
            column_association_resolver=_DuckDBColumnResolver(),
        )

    @property
    def catalog(self) -> MetricCatalog:
        return self._catalog

    def compile(
        self, request: SemanticQuery | Mapping[str, object], *, sample_count_metrics: tuple[str, ...] = (),
    ) -> CompiledQuery:
        query = validate_query(self._catalog, request)
        predicates: list[str] = []
        parameters: dict[str, ParameterValue] = {}
        if query.date_range is not None:
            predicates.extend((
                "{{ TimeDimension('metric_time', 'day') }} >= $date_start",
                "{{ TimeDimension('metric_time', 'day') }} < $date_end",
            ))
            parameters.update(date_start=query.date_range.start, date_end=query.date_range.end)
        for index, item in enumerate(query.filters, start=1):
            dimension = self._catalog.find_dimension(item.dimension)
            assert dimension is not None  # validate_query already matched the name against this catalog.
            predicates.append(_filter_predicate(item, dimension, index, parameters))

        if any(name not in query.metrics or name not in self._sample_counts for name in sample_count_metrics):
            raise MetricFlowCompilationError("样本量须对应查询中可计数的简单指标。")
        sample_columns = tuple(
            self._sample_counts[name] for name in query.metrics
            if name in self._sample_counts and (not query.group_by or name in sample_count_metrics)
        )
        reported = tuple((self._sample_counts[name], f"{name}_sample_count") for name in sample_count_metrics)
        mf_request = MetricFlowQueryRequest.create(
            metric_names=(*query.metrics, *sample_columns),
            group_by_names=query.group_by,
            where_constraints=predicates,
            order_by_names=tuple(f"-{sort.field}" if sort.direction == "desc" else sort.field for sort in query.order_by),
            limit=query.limit,
        )
        try:
            sql = self._engine.explain(mf_request).sql_statement.without_descriptions.sql.strip()
            statements = duckdb.extract_statements(sql)
        except (MetricFlowException, duckdb.Error, NotImplementedError) as error:
            raise MetricFlowCompilationError(f"无法编译查询。{error}") from error
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise MetricFlowCompilationError("编译结果必须是一条 SELECT 查询。")
        if statements[0].named_parameters != parameters.keys():
            raise MetricFlowCompilationError("编译结果的参数名称与请求不匹配。")
        return CompiledQuery(self._snapshot, query, sql, parameters, sample_columns, reported)


def _with_sample_counts(lookup: SemanticManifestLookup) -> tuple[SemanticManifestLookup, dict[str, str]]:
    """Count input rows using the same dates, joins and fixed filters as each simple metric."""
    manifest = lookup.semantic_manifest
    names = {metric.name for metric in manifest.metrics}
    sample_counts = {}
    helpers = []
    for metric in manifest.metrics:
        params = metric.type_params
        aggregation = params.metric_aggregation_params
        if aggregation is None or params.is_private:
            continue
        name = f"olist_sample_count_{metric.name}"
        while name in names:
            name += "_internal"
        names.add(name)
        sample_counts[metric.name] = name
        helpers.append(metric.copy(update={
            "name": name,
            "label": name,
            "type_params": params.copy(update={
                "expr": "1",
                "is_private": True,
                "join_to_timespine": False,
                "fill_nulls_with": None,
                "metric_aggregation_params": aggregation.copy(update={"agg": AggregationType.SUM}),
            }),
        }))
    return SemanticManifestLookup(manifest.copy(update={"metrics": [*manifest.metrics, *helpers]})), sample_counts


def _filter_predicate(
    item: DimensionFilter, dimension: DimensionInfo, index: int, parameters: dict[str, ParameterValue]
) -> str:
    if dimension.value_type == "date":
        name, grain = dimension.name.rsplit("__", 1)
        reference = f"{{{{ TimeDimension('{name}', '{grain}') }}}}"
    elif dimension.is_entity:
        reference = f"{{{{ Entity('{dimension.name}') }}}}"
    else:
        reference = f"{{{{ Dimension('{dimension.name}') }}}}"

    def bind(name: str, value: str | int) -> str:
        parameters[name] = date.fromisoformat(str(value)) if dimension.value_type == "date" else value
        return f"${name}"

    if isinstance(item, ComparisonFilter):
        return f"{reference} {COMPARISON_OPERATORS[item.operator]} {bind(f'filter_{index}', item.value)}"
    if isinstance(item, MembershipFilter):
        values = ", ".join(bind(f"filter_{index}_{slot}", value) for slot, value in enumerate(item.values, start=1))
        operator = "IN" if item.operator == "in" else "NOT IN"
        return f"{reference} {operator} ({values})"
    operator = "IS NULL" if item.operator == "is_null" else "IS NOT NULL"
    return f"{reference} {operator}"


class _DuckDBRenderClient(SqlClient):
    sql_engine_type = SqlEngine.DUCKDB
    sql_plan_renderer = DuckDbSqlPlanRenderer()

    def query(self, stmt: str, sql_bind_parameter_set: SqlBindParameterSet = SqlBindParameterSet()) -> NoReturn:
        raise NotImplementedError("The MetricFlow compiler only renders SQL.")

    execute = query
    dry_run = query

    def close(self) -> None:
        return None

    def render_bind_parameter_key(self, bind_parameter_key: str) -> str:
        return f"${bind_parameter_key}"


class _DuckDBColumnResolver(DunderColumnAssociationResolver):
    def resolve_spec(self, spec: InstanceSpec) -> ColumnAssociation:
        column = super().resolve_spec(spec)
        # The existing semantic entity `order` is a reserved DuckDB identifier.
        return replace(column, column_name='"order"') if column.column_name == "order" else column

    def with_options(self, dunder_prefix_simple_metric_inputs: bool) -> "_DuckDBColumnResolver":
        return type(self)(dunder_prefix_simple_metric_inputs=dunder_prefix_simple_metric_inputs)
