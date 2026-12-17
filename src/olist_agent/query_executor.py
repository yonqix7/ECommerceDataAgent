"""Run Olist semantic queries on a pinned DuckDB snapshot."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import isfinite
from threading import Event, Timer
from time import monotonic
from typing import Literal
from uuid import uuid4

import duckdb
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from olist_agent.metric_catalog import MetricCatalog, MetricInfo
from olist_agent.metricflow_compiler import CompiledQuery, MetricFlowCompiler, ParameterValue
from olist_agent.semantic_query import DateRange, SemanticQuery, validate_query
from olist_agent.snapshots import Snapshot


DEFAULT_TIMEOUT_SECONDS = 10.0
RATIO_INPUTS = {
    "delivery_delay_rate": ("late_order_count", "eligible_delivery_order_count"),
    "low_review_rate": ("valid_review_count",),
}
Scalar = str | int | float | Decimal | date | datetime | None
Relation = tuple[str, str, str]
QueryStatus = Literal["ok", "empty", "timeout"]


class QueryExecutionError(RuntimeError):
    """A query was rejected before execution or failed for a reason other than a timeout."""


@dataclass(frozen=True)
class DataCoverage:
    available: DateRange | None
    requested: DateRange | None
    effective: DateRange | None
    is_partial: bool


@dataclass(frozen=True)
class UndefinedRatio:
    row_index: int
    metric: str
    reason: Literal["zero_denominator"] = "zero_denominator"


@dataclass(frozen=True)
class QueryResult:
    query_id: str
    status: QueryStatus
    data_version: str
    semantic_version: str
    query: SemanticQuery
    metrics: tuple[MetricInfo, ...]
    coverage: DataCoverage | None
    sql: str
    parameters: dict[str, ParameterValue]
    columns: tuple[str, ...]
    rows: tuple[dict[str, Scalar], ...]
    undefined_ratios: tuple[UndefinedRatio, ...]
    elapsed_seconds: float


def connect_read_only_snapshot(snapshot: Snapshot) -> duckdb.DuckDBPyConnection:
    """Open the snapshot with the same read-only settings for queries and health checks."""
    return duckdb.connect(str(snapshot.database_path), read_only=True, config={
        "enable_external_access": False,
        "autoinstall_known_extensions": False,
        "autoload_known_extensions": False,
        "lock_configuration": True,
    })


class DuckDBQueryExecutor:
    def __init__(self, snapshot: Snapshot, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        if isinstance(timeout_seconds, bool) or not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("查询超时必须是有限正数。")
        self._snapshot = snapshot
        self._timeout_seconds = timeout_seconds
        self._compiler = MetricFlowCompiler(snapshot, include_sample_counts=True)
        manifest = self._compiler.catalog.manifest_lookup.semantic_manifest
        relations = [model.node_relation for model in manifest.semantic_models]
        relations.extend(spine.node_relation for spine in manifest.project_configuration.time_spines or ())
        database = snapshot.database_path.stem.lower()
        self._allowed_relations: set[Relation] = {
            (database, "analytics", relation.alias.lower())
            for relation in relations
            if (relation.database or database).lower() == database and relation.schema_name.lower() == "analytics"
        }

    @property
    def catalog(self) -> MetricCatalog:
        """Expose the semantic catalog used to validate and compile queries."""
        return self._compiler.catalog

    def execute(
        self, request: SemanticQuery | Mapping[str, object], *, sample_count_metrics: tuple[str, ...] = (),
    ) -> QueryResult:
        catalog = self._compiler.catalog
        query = validate_query(catalog, request)
        metrics = dict.fromkeys(query.metrics)
        for name in query.metrics:
            metrics.update(dict.fromkeys(RATIO_INPUTS.get(name, ())))
        compiled = self._compiler.compile(
            query.model_copy(update={"metrics": tuple(metrics)}), sample_count_metrics=sample_count_metrics,
        )
        _validate_sql(compiled, self._allowed_relations, self._snapshot.database_path.stem.lower())

        started = monotonic()
        coverage = None
        columns: tuple[str, ...] = ()
        rows: tuple[dict[str, Scalar], ...] = ()
        try:
            connection = connect_read_only_snapshot(self._snapshot)
        except duckdb.Error as error:
            raise QueryExecutionError(f"无法以只读模式打开分析快照。{error}") from error
        with connection:
            finished = Event()
            expired = Event()
            deadline = monotonic() + self._timeout_seconds

            def interrupt() -> None:
                expired.set()
                # If the timer fires between two statements, interrupt the one about to start as well.
                while not finished.is_set():
                    connection.interrupt()
                    finished.wait(0.01)

            timer = Timer(self._timeout_seconds, interrupt)
            timer.start()
            try:
                coverage = _read_coverage(connection, query.date_range)
                if not expired.is_set():
                    columns, rows = _fetch_result(connection, compiled)
            except duckdb.InterruptException as error:
                if not expired.is_set():
                    raise QueryExecutionError("DuckDB 查询被中断。") from error
            except duckdb.Error as error:
                raise QueryExecutionError(f"DuckDB 查询执行失败。{error}") from error
            finally:
                completed_at = monotonic()
                finished.set()
                timer.cancel()
                timer.join()

        status: QueryStatus = "ok" if rows else "empty"
        if expired.is_set() or completed_at >= deadline:
            status, columns, rows = "timeout", (), ()
        return QueryResult(
            query_id=uuid4().hex,
            status=status,
            data_version=self._snapshot.data_version,
            semantic_version=self._snapshot.semantic_version,
            query=compiled.query,
            metrics=tuple(catalog.resolve_metric(name) for name in compiled.query.metrics),
            coverage=coverage,
            sql=compiled.sql,
            parameters=compiled.parameters,
            columns=columns,
            rows=rows,
            undefined_ratios=_undefined_ratios(rows),
            elapsed_seconds=completed_at - started,
        )


def _validate_sql(compiled: CompiledQuery, allowed: set[Relation], database: str) -> None:
    try:
        statements = duckdb.extract_statements(compiled.sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise QueryExecutionError("只允许执行单条 SELECT 查询。")
        if statements[0].named_parameters != compiled.parameters.keys():
            raise QueryExecutionError("SQL 占位符与绑定参数不匹配。")

        tree = parse_one(compiled.sql, read="duckdb")
        if not isinstance(tree, exp.Select) or tree.find(exp.DML, exp.DDL, exp.Into, exp.Command):
            raise QueryExecutionError("查询必须是只读 SELECT。")
        limit = tree.args.get("limit")
        bound = limit.expression if isinstance(limit, exp.Limit) else None
        if not isinstance(bound, exp.Literal) or not bound.is_int or not 1 <= int(bound.this) <= compiled.query.limit:
            raise QueryExecutionError("查询 SQL 缺少有效的行数上限。")

        cte_references = set()
        for scope in traverse_scope(tree):
            if not isinstance(scope.expression, exp.Query):
                raise QueryExecutionError("查询只允许读取快照中的分析表及其子查询。")
            for table in scope.tables:
                if not table.db and not table.catalog and isinstance(scope.sources.get(table.alias_or_name), Scope):
                    cte_references.add(id(table))
        for table in tree.find_all(exp.Table):
            if not isinstance(table.this, exp.Identifier):
                raise QueryExecutionError("查询只允许读取快照中的分析表。")
            if id(table) in cte_references:
                continue
            relation = ((table.catalog or database).lower(), table.db.lower(), table.name.lower())
            if relation not in allowed:
                raise QueryExecutionError(f"查询引用了快照允许范围以外的表「{table.name}」。")
    except (duckdb.Error, SqlglotError) as error:
        raise QueryExecutionError(f"无法校验查询 SQL。{error}") from error


def _read_coverage(connection: duckdb.DuckDBPyConnection, requested: DateRange | None) -> DataCoverage:
    first, last = connection.execute("SELECT MIN(date_day), MAX(date_day) FROM analytics.dim_calendar").fetchone()
    if first is None or last is None:
        return DataCoverage(None, requested, None, requested is not None)
    available = DateRange(start=first, end=last + timedelta(days=1))
    if requested is None:
        return DataCoverage(available, None, available, False)
    start, end = max(requested.start, available.start), min(requested.end, available.end)
    effective = DateRange(start=start, end=end) if start < end else None
    return DataCoverage(available, requested, effective, effective != requested)


def _fetch_result(
    connection: duckdb.DuckDBPyConnection, compiled: CompiledQuery
) -> tuple[tuple[str, ...], tuple[dict[str, Scalar], ...]]:
    cursor = connection.execute(compiled.sql, compiled.parameters)
    columns = tuple(column[0] for column in cursor.description)
    values = cursor.fetchmany(compiled.query.limit + 1)
    if len(values) > compiled.query.limit:
        raise QueryExecutionError("DuckDB 查询结果超出了请求的行数上限。")
    sample_indexes = tuple(columns.index(name) for name in compiled.sample_count_columns)
    reported = dict(compiled.reported_sample_counts)
    visible = tuple(
        (index, reported.get(name, name))
        for index, name in enumerate(columns) if index not in sample_indexes or name in reported
    )
    rows = tuple(
        {name: row[index] for index, name in visible}
        for row in values
        if compiled.query.group_by or not sample_indexes or any(row[index] for index in sample_indexes)
    )
    return tuple(name for _, name in visible), rows


def _undefined_ratios(rows: tuple[dict[str, Scalar], ...]) -> tuple[UndefinedRatio, ...]:
    undefined = []
    for index, row in enumerate(rows):
        for metric, inputs in RATIO_INPUTS.items():
            if metric not in row or row[metric] is not None:
                continue
            denominator = row[inputs[-1]]
            # The review fact has no row for an unevaluated order in a combined query.
            if denominator == 0 or (metric == "low_review_rate" and denominator is None):
                undefined.append(UndefinedRatio(index, metric))
    return tuple(undefined)
