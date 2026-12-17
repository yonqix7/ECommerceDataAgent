"""Route Olist chat, run analytics questions and resume clarifications through LangGraph."""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from threading import Lock
from typing import Annotated, ClassVar, Literal, TypedDict
from unicodedata import normalize

from langgraph.channels import UntrackedValue
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from olist_agent.chat_intent import SmallTalkIntent, classify_intent
from olist_agent.metric_catalog import MetricCatalog, MetricInfo, QueryValidationError
from olist_agent.metricflow_compiler import MetricFlowCompilationError
from olist_agent.model_adapter import ModelAdapter, ModelAdapterError, ModelFailureStatus
from olist_agent.query_executor import (
    RATIO_INPUTS, DuckDBQueryExecutor, QueryExecutionError, QueryResult, QueryStatus, Scalar,
)
from olist_agent.query_planner import QueryPlan, QueryPlanFailure, draft_query, validate_query_plan
from olist_agent.semantic_query import SemanticQuery
from olist_agent.snapshots import Snapshot, load_current_snapshot, load_snapshot


_SESSION_LOCKS = tuple(Lock() for _ in range(32))

AskFailureStatus = ModelFailureStatus | Literal[
    "invalid_question", "snapshot_unavailable", "query_failed",
    "invalid_thread", "checkpoint_unavailable", "no_pending_clarification", "invalid_choice",
]


@dataclass(frozen=True)
class AskChart:
    kind: Literal["line", "bar"]
    x: str
    metrics: tuple[str, ...]
    series_by: tuple[str, ...]


@dataclass(frozen=True)
class AskAnswer:
    status: QueryStatus
    text: str
    result: QueryResult
    chart: AskChart | None = None


@dataclass(frozen=True)
class AskChatReply:
    status: ClassVar[Literal["chat_reply"]] = "chat_reply"
    text: str


@dataclass(frozen=True)
class AskFailure:
    status: AskFailureStatus
    code: str
    message: str
    field: str | None = None
    retryable: bool = False


_SNAPSHOT_UNAVAILABLE = AskFailure("snapshot_unavailable", "snapshot_load_failed", "无法加载已发布的分析快照。")
type AskResponse = AskAnswer | AskChatReply | AskFailure | QueryPlanFailure


@dataclass(frozen=True)
class _AskContext:
    model: ModelAdapter
    intent_model: ModelAdapter
    snapshot_dir: Path
    persistent: bool
    snapshot_versions: tuple[str, str] | None = None

    @cached_property
    def snapshot(self) -> Snapshot:
        if self.snapshot_versions is None:
            return load_current_snapshot(self.snapshot_dir)
        return load_snapshot(self.snapshot_dir, *self.snapshot_versions)

    @cached_property
    def executor(self) -> DuckDBQueryExecutor:
        return DuckDBQueryExecutor(self.snapshot)


class _PendingClarification(TypedDict):
    query: dict[str, object]
    term: str
    options: tuple[str, ...]
    data_version: str
    semantic_version: str


class _AskState(TypedDict, total=False):
    question: str
    last_query: dict[str, object]
    pending: _PendingClarification | None
    # 候选目录、执行数据与答复只在本次调用使用，不写入检查点。
    candidates: Annotated[tuple[MetricInfo, ...], UntrackedValue(tuple)]
    proposal: Annotated[SemanticQuery | QueryPlanFailure, UntrackedValue(object)]
    plan: Annotated[QueryPlan | QueryPlanFailure, UntrackedValue(object)]
    execution: Annotated[QueryResult | AskFailure, UntrackedValue(object)]
    response: Annotated[AskResponse, UntrackedValue(object)]


class AskGraph:
    """Answer chat messages and use a published snapshot when querying data."""

    def __init__(
        self,
        model: ModelAdapter,
        snapshot_dir: str | Path,
        *,
        checkpoint_db_path: str | Path | None = None,
        intent_model: ModelAdapter | None = None,
    ) -> None:
        self._model = model
        self._intent_model = intent_model if intent_model is not None else model
        self._snapshot_dir = Path(snapshot_dir).expanduser().resolve()
        self._checkpoint_path = Path(checkpoint_db_path).expanduser().resolve() if checkpoint_db_path else None
        self._builder = (
            StateGraph(_AskState, context_schema=_AskContext)
            .add_node("classify_intent", _classify_intent)
            .add_node("retrieve", _retrieve)
            .add_node("plan", _plan)
            .add_node("validate", _validate)
            .add_node("clarify", _clarify)
            .add_node("execute", _execute)
            .add_node("answer", _answer)
            .add_edge(START, "classify_intent")
            .add_edge("plan", "validate")
            .add_conditional_edges("validate", _after_validation)
            .add_edge("clarify", "validate")
            .add_edge("execute", "answer")
            .add_edge("answer", END)
        )
        self._graph = self._builder.compile()

    def invoke(self, question: str, *, thread_id: str | None = None) -> AskResponse:
        """Answer one question, optionally continuing an existing SQLite-backed conversation."""
        if not isinstance(question, str) or not question.strip():
            return AskFailure("invalid_question", "empty_question", "请输入要查询的问题。")
        question = question.strip()
        if thread_id is not None:
            return self._run_session(thread_id, question)

        context = _AskContext(self._model, self._intent_model, self._snapshot_dir, persistent=False)
        state = self._graph.invoke({"question": question}, context=context)
        return state["response"]

    def resume(self, thread_id: str, choice: str) -> AskResponse:
        """Use an offered metric ID or label to continue a paused conversation."""
        if not isinstance(choice, str) or not choice.strip():
            return AskFailure("invalid_choice", "invalid_clarification_choice", "请选择已提供的指标口径。")
        return self._run_session(thread_id, None, choice=choice.strip())

    def _run_session(self, thread_id: str, question: str | None, *, choice: str | None = None) -> AskResponse:
        if not isinstance(thread_id, str) or not thread_id.strip():
            return AskFailure("invalid_thread", "invalid_thread_id", "请提供有效的会话 ID。")
        if self._checkpoint_path is None:
            return AskFailure("checkpoint_unavailable", "checkpoint_not_configured", "会话检查点路径尚未配置。")

        thread_id = thread_id.strip()
        config = {"configurable": {"thread_id": thread_id}}
        # 读取状态、判断待澄清选项及运行图必须在同一把会话锁中完成。
        lock = _SESSION_LOCKS[hash((self._checkpoint_path, thread_id)) % len(_SESSION_LOCKS)]
        try:
            with lock:
                self._checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                with SqliteSaver.from_conn_string(str(self._checkpoint_path)) as saver:
                    return self._invoke_session(saver, config, question, choice)
        except (sqlite3.Error, OSError):
            return AskFailure("checkpoint_unavailable", "checkpoint_access_failed", "无法读写会话检查点。")

    def _invoke_session(
        self, saver: SqliteSaver, config: dict[str, dict[str, str]], question: str | None, choice: str | None
    ) -> AskResponse:
        graph = self._builder.compile(checkpointer=saver)
        saved = graph.get_state(config)
        pending = saved.values.get("pending") if "clarify" in saved.next else None
        if choice is not None and pending is None:
            return AskFailure("no_pending_clarification", "no_pending_clarification", "该会话没有待选择的指标口径。")

        # 新问题仅在进入问数分支时固定快照。恢复使用暂停时记录的版本。
        versions = (pending["data_version"], pending["semantic_version"]) if pending is not None else None
        context = _AskContext(
            self._model, self._intent_model, self._snapshot_dir, persistent=True, snapshot_versions=versions,
        )
        if pending is None:
            assert question is not None
            graph_input = {"question": question}
        else:
            try:
                catalog = context.executor.catalog
            except (OSError, ValueError):
                return _SNAPSHOT_UNAVAILABLE
            if choice is None:
                return _pending_response(pending, catalog)
            selected = _select_metric_option(catalog, pending, choice)
            if selected is None:
                return AskFailure("invalid_choice", "invalid_clarification_choice", "请选择已提供的指标口径。")
            if not saved.interrupts:
                # 进程可能在落盘待澄清计划后、中断节点运行前退出。
                graph.invoke(None, config, context=context, durability="sync")
            graph_input = Command(resume=selected)

        state = graph.invoke(graph_input, config, context=context, durability="sync")
        if state.get("__interrupt__"):
            return _pending_response(state["pending"], context.executor.catalog)
        return state["response"]


def _classify_intent(
    state: _AskState, runtime: Runtime[_AskContext],
) -> Command[Literal["retrieve", "__end__"]]:
    try:
        intent = classify_intent(runtime.context.intent_model, state["question"], previous_query=state.get("last_query"))
    except ModelAdapterError as error:
        failure = AskFailure(error.status, error.code, str(error), field=error.field, retryable=error.retryable)
        return Command(update={"response": failure}, goto=END)
    if isinstance(intent, SmallTalkIntent):
        return Command(update={"response": AskChatReply(intent.reply)}, goto=END)
    return Command(goto="retrieve")


def _retrieve(state: _AskState, runtime: Runtime[_AskContext]) -> Command[Literal["plan", "__end__"]]:
    try:
        executor = runtime.context.executor
    except (OSError, ValueError):
        return Command(update={"response": _SNAPSHOT_UNAVAILABLE}, goto=END)
    return Command(update={"candidates": executor.catalog.search_metrics(state["question"])}, goto="plan")


def _plan(state: _AskState, runtime: Runtime[_AskContext]) -> _AskState:
    previous = SemanticQuery.model_validate(state["last_query"]) if "last_query" in state else None
    proposal = draft_query(
        runtime.context.model, state["question"], candidate_metrics=state["candidates"], previous_query=previous
    )
    return {"proposal": proposal}


def _validate(state: _AskState, runtime: Runtime[_AskContext]) -> _AskState:
    proposal = state["proposal"]
    if isinstance(proposal, QueryPlanFailure):
        return {"plan": proposal, "pending": None}

    context = runtime.context
    plan = validate_query_plan(context.executor.catalog, proposal)
    if isinstance(plan, QueryPlan):
        return {"plan": plan, "last_query": plan.query.model_dump(mode="json"), "pending": None}
    if context.persistent and plan.ambiguous_term:
        return {"plan": plan, "pending": {
            "query": proposal.model_dump(mode="json"),
            "term": plan.ambiguous_term,
            "options": tuple(metric.name for metric in plan.candidates),
            "data_version": context.snapshot.data_version,
            "semantic_version": context.snapshot.semantic_version,
        }}
    return {"plan": plan, "pending": None}


def _pending_response(pending: _PendingClarification, catalog: MetricCatalog) -> QueryPlanFailure:
    # 可选口径的完整定义从固定版本重建，检查点只需保存标识和原计划。
    plan = validate_query_plan(catalog, SemanticQuery.model_validate(pending["query"]))
    assert isinstance(plan, QueryPlanFailure)
    return plan


def _after_validation(state: _AskState) -> Literal["execute", "answer", "clarify"]:
    if state.get("pending") is not None:
        return "clarify"
    return "execute" if isinstance(state["plan"], QueryPlan) else "answer"


def _select_metric_option(catalog: MetricCatalog, pending: _PendingClarification, choice: str) -> str | None:
    try:
        selected = catalog.resolve_metric(choice).name
    except QueryValidationError:
        return None
    return selected if selected in pending["options"] else None


def _clarify(state: _AskState) -> _AskState:
    pending = state["pending"]
    assert pending is not None
    selected = interrupt({"code": "ambiguous_metric", "metric": pending["term"], "options": list(pending["options"])})
    original = SemanticQuery.model_validate(pending["query"])
    term = normalize("NFKC", pending["term"]).casefold()

    def choose(name: str) -> str:
        return selected if normalize("NFKC", name).casefold() == term else name

    # 只替换待澄清的指标引用，保留已确认的日期、分组、筛选及排序方向。
    return {"proposal": original.model_copy(update={
        "metrics": tuple(choose(name) for name in original.metrics),
        "order_by": tuple(sort.model_copy(update={"field": choose(sort.field)}) for sort in original.order_by),
    }), "pending": None}


def _execute(state: _AskState, runtime: Runtime[_AskContext]) -> _AskState:
    plan = state["plan"]
    assert isinstance(plan, QueryPlan)
    try:
        return {"execution": runtime.context.executor.execute(plan.query)}
    except (MetricFlowCompilationError, QueryValidationError):
        return {"execution": AskFailure("query_failed", "query_compilation_failed", "无法将查询计划编译为 SQL。")}
    except QueryExecutionError:
        return {"execution": AskFailure("query_failed", "query_execution_failed", "分析快照查询失败。")}


def _answer(state: _AskState, runtime: Runtime[_AskContext]) -> _AskState:
    plan = state["plan"]
    if isinstance(plan, QueryPlanFailure):
        return {"response": plan}
    result = state["execution"]
    if isinstance(result, AskFailure):
        return {"response": result}

    catalog = runtime.context.executor.catalog
    # 执行器会补入比例样本量，摘要和图表仅以用户选择的指标为主。
    metrics = tuple(catalog.resolve_metric(name) for name in plan.query.metrics)
    text = _answer_text(result, metrics, catalog)
    coverage = result.coverage
    if coverage and coverage.is_partial:
        effective = coverage.effective
        text += (
            f"实际数据覆盖区间为 [{effective.start}, {effective.end})。"
            if effective else "请求区间与快照覆盖范围没有交集。"
        )
    return {"response": AskAnswer(result.status, text, result, _select_chart(result, plan.query.metrics))}


def _answer_text(result: QueryResult, metrics: tuple[MetricInfo, ...], catalog: MetricCatalog) -> str:
    if result.status == "timeout":
        return "查询超时，请缩小查询范围后重试。"
    if result.status == "empty":
        return "没有符合查询条件的数据。"
    if len(result.rows) > 1:
        labels = "、".join(metric.label for metric in metrics)
        return f"查询返回 {len(result.rows)} 组结果，包含{labels}。"

    row = result.rows[0]
    scope = "、".join(
        f"{_dimension_label(catalog, name)} {_format_value(row[name])}" for name in result.query.group_by
    )
    order = result.query.order_by
    # 只有查询明确按指标降序取首行时，才将结果描述为排名首位。
    ranked = (
        scope and result.query.limit == 1 and order and order[0].direction == "desc"
        and order[0].field in result.query.metrics and row[order[0].field] is not None
    )
    prefix = f"{scope} 位列首位，" if ranked else f"{scope} 的" if scope else ""
    description = "，".join(_describe_metric(metric, row, catalog) for metric in metrics)
    return f"{prefix}{description}。"


def _dimension_label(catalog: MetricCatalog, name: str) -> str:
    dimension = catalog.find_dimension(name)
    return dimension.label if dimension else name


def _describe_metric(metric: MetricInfo, row: dict[str, Scalar], catalog: MetricCatalog) -> str:
    # 样本量直接来自计算该指标的查询结果，避免从舍入后的比例反推。
    samples = []
    for name in RATIO_INPUTS.get(metric.name, ()):
        if row[name] is not None:
            info = catalog.resolve_metric(name)
            samples.append(f"{_format_value(row[name], info.unit)}{info.label.removesuffix('量')}")
    sample_text = f"（{' / '.join(samples)}）" if samples else ""
    value = row[metric.name]
    display = "不可计算" if value is None and metric.unit == "比例" else _format_value(value, metric.unit)
    return f"{metric.label}为 {display}{sample_text}"


def _format_value(value: Scalar, unit: str | None = None) -> str:
    if value is None:
        return "无值"
    if unit == "比例" and isinstance(value, (int, float, Decimal)):
        return f"{value:.2%}"
    return f"{value} {unit}" if unit else str(value)


def _select_chart(result: QueryResult, metrics: tuple[str, ...]) -> AskChart | None:
    if result.status != "ok" or len(result.rows) < 2 or not result.query.group_by:
        return None
    groups = result.query.group_by
    # 月份、日期等时间维度优先用作横轴，其余分组字段标识系列。
    time_axis = next((name for name in groups if name.startswith("metric_time__")), None)
    if time_axis is not None and len({row[time_axis] for row in result.rows}) > 1:
        x, kind = time_axis, "line"
    else:
        x = next((name for name in groups if len({row[name] for row in result.rows}) > 1), groups[0])
        kind = "bar"
    return AskChart(kind, x, metrics, tuple(name for name in groups if name != x))
