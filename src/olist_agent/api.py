"""FastAPI entry point for interactive Olist analytics and reporting."""

from typing import Annotated, Literal
from uuid import uuid4

import duckdb
from fastapi import FastAPI, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from olist_agent.ask_graph import AskAnswer, AskChart, AskChatReply, AskFailureStatus, AskGraph, AskResponse
from olist_agent.config import RuntimeConfig, load_runtime_config
from olist_agent.metric_catalog import DimensionInfo, MetricCatalog, MetricInfo
from olist_agent.model_adapter import ModelAdapter, OpenAICompatibleModel
from olist_agent.query_executor import QueryResult, QueryStatus, connect_read_only_snapshot
from olist_agent.query_planner import QueryPlanFailure, QueryPlanFailureStatus
from olist_agent.report_api import create_report_router
from olist_agent.snapshots import Snapshot, load_current_snapshot


NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
ThreadId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{1,128}$")]
_INTENT_TIMEOUT_SECONDS = 10.0


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: NonEmptyText
    thread_id: ThreadId | None = None


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: NonEmptyText


class ChatResult(BaseModel):
    thread_id: str
    status: QueryStatus
    text: str
    result: QueryResult
    chart: AskChart | None


class ChatTextResult(BaseModel):
    thread_id: str
    status: Literal["chat_reply"] = "chat_reply"
    text: str


class ChatProblem(BaseModel):
    thread_id: str
    status: AskFailureStatus | QueryPlanFailureStatus
    code: str
    message: str
    field: str | None = None
    retryable: bool = False
    candidates: tuple[MetricInfo, ...] = ()
    available_dimensions: tuple[DimensionInfo, ...] = ()
    ambiguous_term: str | None = None


ChatReply = Annotated[ChatResult | ChatTextResult | ChatProblem, Field(discriminator="status")]
ResumeReply = Annotated[ChatResult | ChatProblem, Field(discriminator="status")]


class SnapshotVersions(BaseModel):
    data_version: str
    semantic_version: str


class MetricsResponse(SnapshotVersions):
    status: Literal["ok"] = "ok"
    metrics: tuple[MetricInfo, ...]


class HealthResponse(SnapshotVersions):
    status: Literal["ok"] = "ok"
    service: Literal["olist-agent"] = "olist-agent"


class SnapshotProblem(BaseModel):
    status: Literal["snapshot_unavailable"] = "snapshot_unavailable"
    code: Literal["snapshot_load_failed", "snapshot_database_unreadable"]
    message: str


_CHAT_HTTP_STATUS = {
    "invalid_question": 400,
    "invalid_thread": 400,
    "invalid_choice": 400,
    "no_pending_clarification": 409,
    "query_failed": 500,
    "invalid_model_response": 502,
    "model_request_failed": 502,
    "model_unavailable": 503,
    "snapshot_unavailable": 503,
    "checkpoint_unavailable": 503,
    "timeout": 504,
}

_CHAT_RESPONSES = {
    400: {"model": ChatProblem, "description": "问题、会话 ID 或口径选择无效"},
    409: {"model": ChatProblem, "description": "会话没有待澄清的查询"},
    500: {"model": ChatProblem, "description": "查询编译或执行失败"},
    502: {"model": ChatProblem, "description": "模型请求失败或返回无效内容"},
    503: {"model": ChatProblem, "description": "模型、快照或会话检查点不可用"},
    504: {"model": ChatResult, "description": "查询执行超时"},
}

_SNAPSHOT_RESPONSES = {503: {"model": SnapshotProblem, "description": "当前分析快照不可用"}}


def create_app(config: RuntimeConfig | None = None, *, model: ModelAdapter | None = None) -> FastAPI:
    """Create the API using the configured local stores and an optional model adapter."""
    settings = config if config is not None else load_runtime_config()
    adapter = model if model is not None else OpenAICompatibleModel(settings)
    intent_adapter = (
        model if model is not None else OpenAICompatibleModel(settings, timeout_seconds=_INTENT_TIMEOUT_SECONDS)
    )
    ask = AskGraph(
        adapter, settings.snapshot_dir, checkpoint_db_path=settings.checkpoint_db_path, intent_model=intent_adapter,
    )
    app = FastAPI(title="Olist Data Agent")
    app.include_router(create_report_router(settings))

    def current_catalog() -> tuple[Snapshot, MetricCatalog]:
        snapshot = load_current_snapshot(settings.snapshot_dir)
        return snapshot, MetricCatalog.from_snapshot(snapshot)

    @app.post("/chat", responses=_CHAT_RESPONSES)
    def chat(body: ChatRequest, response: Response) -> ChatReply:
        """提交问题，沿用指定会话或创建一个新会话。"""
        thread_id = body.thread_id if body.thread_id is not None else uuid4().hex
        return _chat_reply(response, thread_id, ask.invoke(body.question, thread_id=thread_id))

    @app.post("/chat/{thread_id}/resume", response_model=ResumeReply, responses=_CHAT_RESPONSES)
    def resume(thread_id: ThreadId, body: ResumeRequest, response: Response) -> ChatReply:
        """选择已返回的指标口径，在指定会话恢复查询。"""
        return _chat_reply(response, thread_id, ask.resume(thread_id, body.choice))

    @app.get("/metrics", responses=_SNAPSHOT_RESPONSES)
    def metrics(response: Response) -> MetricsResponse | SnapshotProblem:
        """列出当前语义版本的指标口径和兼容维度。"""
        try:
            snapshot, catalog = current_catalog()
        except (OSError, ValueError):
            return _snapshot_problem(response)
        return MetricsResponse(
            data_version=snapshot.data_version, semantic_version=snapshot.semantic_version, metrics=catalog.metrics
        )

    @app.get("/health", responses=_SNAPSHOT_RESPONSES)
    def health(response: Response) -> HealthResponse | SnapshotProblem:
        """检查当前分析快照的语义清单和数据库是否可读。"""
        try:
            snapshot, _ = current_catalog()
        except (OSError, ValueError):
            return _snapshot_problem(response)

        # 只读检查分析库的基础关系，健康请求不调用远程模型。
        try:
            with connect_read_only_snapshot(snapshot) as connection:
                connection.execute("SELECT date_day FROM analytics.dim_calendar LIMIT 1").fetchone()
        except duckdb.Error:
            response.status_code = 503
            return SnapshotProblem(code="snapshot_database_unreadable", message="当前分析数据库无法读取。")
        return HealthResponse(data_version=snapshot.data_version, semantic_version=snapshot.semantic_version)

    return app


def _chat_reply(response: Response, thread_id: str, reply: AskResponse) -> ChatReply:
    # HTTP 状态反映请求或依赖是否失败，业务状态继续由 JSON 的 status 表达。
    response.status_code = _CHAT_HTTP_STATUS.get(reply.status, 200)
    if isinstance(reply, AskAnswer):
        return ChatResult(
            thread_id=thread_id, status=reply.status, text=reply.text, result=reply.result, chart=reply.chart
        )
    if isinstance(reply, AskChatReply):
        return ChatTextResult(thread_id=thread_id, text=reply.text)
    if isinstance(reply, QueryPlanFailure):
        return ChatProblem(
            thread_id=thread_id, status=reply.status, code=reply.code, message=reply.message,
            field=reply.field, retryable=reply.retryable, candidates=reply.candidates,
            available_dimensions=reply.available_dimensions, ambiguous_term=reply.ambiguous_term,
        )
    return ChatProblem(
        thread_id=thread_id, status=reply.status, code=reply.code, message=reply.message,
        field=reply.field, retryable=reply.retryable,
    )


def _snapshot_problem(response: Response) -> SnapshotProblem:
    response.status_code = 503
    return SnapshotProblem(code="snapshot_load_failed", message="无法加载已发布的分析快照。")
