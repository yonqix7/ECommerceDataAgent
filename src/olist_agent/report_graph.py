"""Run a report from request validation through verified Word output."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import ValidationError

from olist_agent.model_adapter import ModelAdapter, ModelAdapterError
from olist_agent.report_analysis import analyze_report_evidence
from olist_agent.report_charts import ReportChart, ReportChartError, render_report_charts
from olist_agent.report_docx import ReportDocumentError, render_report_docx, validate_report_docx
from olist_agent.report_draft import DraftedReport, ReportDraftError, VerifiedSection, draft_report, verify_report_draft
from olist_agent.report_evidence import (
    ReportEvidenceError, ReportEvidenceSet, ReportQueryPlan, collect_report_evidence, plan_report_queries,
)
from olist_agent.report_spec import ReportSpec, ReportStage, ReportVersions
from olist_agent.snapshots import SnapshotError, load_current_snapshot, load_snapshot


@dataclass(frozen=True)
class ReportSuccess:
    versions: ReportVersions
    evidence: ReportEvidenceSet
    charts: tuple[ReportChart, ...]
    docx: bytes
    status: Literal["succeeded"] = "succeeded"


@dataclass(frozen=True)
class ReportFailure:
    stage: ReportStage
    code: str
    message: str
    versions: ReportVersions | None = None
    section_id: str | None = None
    evidence_id: str | None = None
    field: str | None = None
    retryable: bool = False
    status: Literal["failed"] = "failed"


type ReportResponse = ReportSuccess | ReportFailure


@dataclass(frozen=True)
class ReportCheckpoint:
    evidence: ReportEvidenceSet
    draft: DraftedReport | None = None


@dataclass(frozen=True)
class _ReportContext:
    model: ModelAdapter
    snapshot_dir: Path
    on_stage: Callable[[ReportStage, ReportCheckpoint | None], None] | None = None


class _ReportState(TypedDict, total=False):
    request: ReportSpec | Mapping[str, object]
    versions: ReportVersions
    plan: ReportQueryPlan
    evidence: ReportEvidenceSet
    draft: DraftedReport
    sections: tuple[VerifiedSection, ...]
    charts: tuple[ReportChart, ...]
    docx: bytes
    failure: ReportFailure


class ReportGraph:
    """Run one report on the current snapshot or an explicitly pinned version pair."""

    def __init__(self, model: ModelAdapter, snapshot_dir: str | Path) -> None:
        self._context = _ReportContext(model, Path(snapshot_dir).expanduser().resolve())
        builder = StateGraph(_ReportState, context_schema=_ReportContext)
        steps: tuple[tuple[ReportStage, ReportNode], ...] = (
            ("plan", _plan), ("query", _query), ("evidence", _check_evidence),
            ("draft", _draft), ("verify", _verify), ("render", _render), ("validate_artifact", _validate_artifact),
        )
        for name, node in steps:
            builder.add_node(name, _track_stage(name, node))
        builder.add_edge(START, "plan")
        for (name, _), (next_name, _) in zip(steps, steps[1:]):
            if name == "plan":
                builder.add_conditional_edges(name, _after_plan, {"query": "query", "evidence": "evidence", "failed": END})
            elif name == "evidence":
                builder.add_conditional_edges(name, _after_evidence, {"draft": "draft", "verify": "verify", "failed": END})
            else:
                builder.add_conditional_edges(name, _after_stage, {"continue": next_name, "failed": END})
        builder.add_edge("validate_artifact", END)
        self._graph = builder.compile()

    def invoke(
        self, request: ReportSpec | Mapping[str, object], *, versions: ReportVersions | None = None,
        checkpoint: ReportCheckpoint | None = None,
        on_stage: Callable[[ReportStage, ReportCheckpoint | None], None] | None = None,
    ) -> ReportResponse:
        """Return checked DOCX bytes or the phase and cause of the failure."""
        initial: _ReportState = {"request": request}
        if versions is not None:
            initial["versions"] = versions
        if checkpoint is not None:
            if versions is None:
                raise ValueError("恢复报告时必须指定原任务版本。")
            initial["evidence"] = checkpoint.evidence
            if checkpoint.draft is not None:
                initial["draft"] = checkpoint.draft
        state = self._graph.invoke(initial, context=replace(self._context, on_stage=on_stage))
        if "failure" in state:
            return state["failure"]
        return ReportSuccess(state["versions"], state["evidence"], state["charts"], state["docx"])


type ReportNode = Callable[[_ReportState, Runtime[_ReportContext]], _ReportState]


def _track_stage(stage: ReportStage, node: ReportNode) -> ReportNode:
    def run(state: _ReportState, runtime: Runtime[_ReportContext]) -> _ReportState:
        on_stage = runtime.context.on_stage
        if on_stage is not None:
            checkpoint = None
            if stage == "draft":
                checkpoint = ReportCheckpoint(state["evidence"])
            elif stage == "render":
                checkpoint = ReportCheckpoint(state["evidence"], state["draft"])
            on_stage(stage, checkpoint)
        return node(state, runtime)

    return run


def _after_plan(state: _ReportState) -> Literal["query", "evidence", "failed"]:
    if "failure" in state:
        return "failed"
    return "evidence" if "evidence" in state else "query"


def _after_evidence(state: _ReportState) -> Literal["draft", "verify", "failed"]:
    if "failure" in state:
        return "failed"
    return "verify" if "draft" in state else "draft"


def _after_stage(state: _ReportState) -> Literal["continue", "failed"]:
    return "failed" if "failure" in state else "continue"


def _fail(
    state: _ReportState, stage: ReportStage, code: str, message: str, *,
    section_id: str | None = None, evidence_id: str | None = None, field: str | None = None,
    retryable: bool = False,
) -> _ReportState:
    return {"failure": ReportFailure(
        stage=stage, code=code, message=message, versions=state.get("versions"),
        section_id=section_id, evidence_id=evidence_id, field=field, retryable=retryable,
    )}


def _plan(state: _ReportState, _runtime: Runtime[_ReportContext]) -> _ReportState:
    try:
        spec = ReportSpec.model_validate(state["request"])
    except ValidationError as error:
        issue = error.errors(include_url=False, include_context=False, include_input=False)[0]
        field = ".".join(map(str, issue["loc"])) or "request"
        return _fail(state, "plan", "invalid_report_spec", f"字段「{field}」无效。{issue['msg']}", field=field)
    versions = state.get("versions")
    try:
        return {"plan": plan_report_queries(spec, template_version=versions.template_version if versions else None)}
    except ValueError as error:
        return _fail(state, "plan", "invalid_template_version", str(error), field="template_version")


def _query(state: _ReportState, runtime: Runtime[_ReportContext]) -> _ReportState:
    directory = runtime.context.snapshot_dir
    versions = state.get("versions")
    try:
        snapshot = (
            load_snapshot(directory, versions.data_version, versions.semantic_version)
            if versions else load_current_snapshot(directory)
        )
    except (OSError, SnapshotError):
        return _fail(state, "query", "snapshot_unavailable", "无法打开报告所用的分析快照。")
    plan = state["plan"]
    pinned: _ReportState = {"versions": ReportVersions(
        snapshot.data_version, snapshot.semantic_version, plan.template.template_version,
    )}
    try:
        pinned["evidence"] = collect_report_evidence(plan, snapshot)
    except ReportEvidenceError as error:
        return _fail(pinned, "query", "query_failed", str(error), section_id=error.section_id,
                     evidence_id=error.evidence_id)
    except (OSError, ValueError):
        return _fail(pinned, "query", "snapshot_unavailable", "无法读取成套快照的语义清单。")
    return pinned


def _check_evidence(state: _ReportState, _runtime: Runtime[_ReportContext]) -> _ReportState:
    evidence, plan, versions = state["evidence"], state["plan"], state["versions"]
    if (evidence.data_version, evidence.semantic_version, evidence.template) != (
        versions.data_version, versions.semantic_version, plan.template,
    ):
        return _fail(state, "evidence", "evidence_version_mismatch", "登记证据的版本与报告计划不一致。")
    entries = {entry.evidence_id: entry for entry in evidence.entries}
    if len(entries) != len(evidence.entries):
        return _fail(state, "evidence", "duplicate_evidence", "报告中有重复的证据编号。")
    required = {section.section_id: section.required_metrics for section in plan.template.sections if section.required_metrics}
    for item in plan.queries:
        entry = entries.get(item.evidence_id)
        if entry is None:
            required_entry = item.period == "analysis" and item.section_id in required
            code = "missing_required_evidence" if required_entry else "missing_evidence"
            return _fail(state, "evidence", code, f"章节「{item.section_id}」缺少已登记的证据 {item.evidence_id}。",
                         section_id=item.section_id, evidence_id=item.evidence_id)
        result = entry.result
        if (entry.section_id, entry.period, result.query.date_range, result.data_version, result.semantic_version) != (
            item.section_id, item.period, item.query.date_range, versions.data_version, versions.semantic_version,
        ):
            return _fail(state, "evidence", "invalid_evidence", f"证据 {item.evidence_id} 与报告计划不一致。",
                         section_id=item.section_id, evidence_id=item.evidence_id)
    if len(entries) != len(plan.queries):
        return _fail(state, "evidence", "unexpected_evidence", "报告包含计划之外的证据。")
    try:
        sections = analyze_report_evidence(evidence)
    except (ArithmeticError, KeyError, ValueError):
        return _fail(state, "evidence", "invalid_evidence", "报告证据缺少计算所需的分组或指标数据。")
    for section in sections:
        needed = required.get(section.section.section_id, ())
        period = section.analysis
        for metric in needed:
            if period.status == "ok" and any(row.metrics[metric].value is not None for row in period.rows):
                continue
            return _fail(
                state, "evidence", "missing_required_evidence",
                f"章节「{section.section.title}」的证据 {period.evidence_id} 缺少可用指标 {metric}。",
                section_id=section.section.section_id, evidence_id=period.evidence_id, retryable=period.status == "timeout",
            )
    return {}


def _draft(state: _ReportState, runtime: Runtime[_ReportContext]) -> _ReportState:
    try:
        return {"draft": draft_report(runtime.context.model, state["evidence"])}
    except ModelAdapterError as error:
        return _fail(state, "draft", error.code, str(error), field=error.field, retryable=error.retryable)
    except ReportDraftError as error:
        return _fail(state, "draft", error.code, str(error), section_id=error.section_id, evidence_id=error.evidence_id)


def _verify(state: _ReportState, _runtime: Runtime[_ReportContext]) -> _ReportState:
    try:
        return {"sections": verify_report_draft(state["draft"], state["evidence"])}
    except ReportDraftError as error:
        return _fail(state, "verify", error.code, str(error), section_id=error.section_id, evidence_id=error.evidence_id)


def _render(state: _ReportState, _runtime: Runtime[_ReportContext]) -> _ReportState:
    try:
        charts = render_report_charts(state["evidence"])
        return {"charts": charts, "docx": render_report_docx(state["evidence"], state["sections"], charts)}
    except (OSError, ValueError, ReportChartError) as error:
        return _fail(state, "render", "report_render_failed", str(error))


def _validate_artifact(state: _ReportState, _runtime: Runtime[_ReportContext]) -> _ReportState:
    try:
        validate_report_docx(state["docx"], state["evidence"], chart_count=len(state["charts"]))
    except ReportDocumentError as error:
        return _fail(state, "validate_artifact", "invalid_report_artifact", str(error))
    return {}
