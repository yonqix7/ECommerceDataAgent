"""Report form, job progress, and Word download for the Streamlit app."""

from dataclasses import dataclass, replace
from uuid import uuid4

import streamlit as st
from api_client import ApiError, ApiResponse, request_api
from pydantic import ValidationError

from olist_agent.metric_catalog import DIMENSION_LABELS
from olist_agent.report_api import DOCX_MEDIA_TYPE, ReportProblem, ReportStatusResponse
from olist_agent.report_spec import (
    BRAZILIAN_STATE_CODES, CUSTOMER_STATE_DIMENSION, PRODUCT_CATEGORY_DIMENSION, ReportSpec, current_report_templates,
)
from olist_agent.semantic_query import ComparisonFilter, MembershipFilter, SemanticQuery


_ACTIVE = {"queued", "running"}
_STATUS = {"queued": "排队中", "running": "生成中", "failed": "生成失败", "succeeded": "报告已完成"}
_STAGE = {
    "plan": "准备查询", "query": "执行查询", "evidence": "核对证据", "draft": "撰写草稿", "verify": "核验结论",
    "render": "渲染 Word", "validate_artifact": "检查文件", "publish": "发布文件",
}


@dataclass(frozen=True)
class ReportDraft:
    template_id: str = ""
    start: str = ""
    end: str = ""
    states: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    comparison_start: str = ""
    comparison_end: str = ""
    skipped_filters: tuple[str, ...] = ()
    imported: bool = False

    def validated(self) -> ReportSpec:
        comparison = None
        if self.comparison_start.strip() or self.comparison_end.strip():
            comparison = {"start": self.comparison_start.strip(), "end": self.comparison_end.strip()}
        return ReportSpec.model_validate({
            "template_id": self.template_id,
            "date_range": {"start": self.start.strip(), "end": self.end.strip()},
            "customer_states": self.states, "product_filters": {"categories": self.categories},
            "comparison_range": comparison,
        })


@dataclass
class ReportTask:
    spec: ReportSpec
    status: ReportStatusResponse


def import_scope() -> None:
    confirmed = st.session_state.get("ask_confirmed_query")
    if confirmed is None:
        return
    query = SemanticQuery.model_validate(confirmed)
    draft = st.session_state.get("report_draft", ReportDraft())
    st.session_state.report_draft = _apply_scope(draft, query)
    for key in ("report_start", "report_end", "report_states", "report_categories"):
        st.session_state.pop(key, None)


def _apply_scope(draft: ReportDraft, query: SemanticQuery) -> ReportDraft:
    allowed: dict[str, set[str]] = {}
    skipped: set[str] = set()
    for condition in query.filters:
        dimension = condition.dimension
        if isinstance(condition, ComparisonFilter) and condition.operator == "eq":
            values = (condition.value,)
        elif isinstance(condition, MembershipFilter) and condition.operator == "in":
            values = condition.values
        else:
            values = ()
        if (
            dimension not in {CUSTOMER_STATE_DIMENSION, PRODUCT_CATEGORY_DIMENSION}
            or not values
            or any(not isinstance(value, str) or not value or value != value.strip() for value in values)
            or (dimension == CUSTOMER_STATE_DIMENSION and not BRAZILIAN_STATE_CODES.issuperset(values))
        ):
            skipped.add(dimension)
            continue
        if dimension in allowed:
            allowed[dimension].intersection_update(values)
        else:
            allowed[dimension] = set(values)
        if not allowed[dimension]:
            skipped.add(dimension)
    skipped_labels = tuple(DIMENSION_LABELS.get(name, (name, ()))[0] for name in sorted(skipped))
    return replace(
        draft, start=query.date_range.start.isoformat() if query.date_range else "",
        end=query.date_range.end.isoformat() if query.date_range else "",
        states=tuple(sorted(allowed.get(CUSTOMER_STATE_DIMENSION, ()))),
        categories=tuple(sorted(allowed.get(PRODUCT_CATEGORY_DIMENSION, ()))),
        skipped_filters=skipped_labels, imported=True,
    )


def render_report_page() -> None:
    if "report_draft" not in st.session_state:
        st.session_state.report_draft = ReportDraft()
        import_scope()
    if "report_tasks" not in st.session_state:
        st.session_state.report_tasks = {}
        st.session_state.report_pending_keys = {}

    st.title("经营报告")
    form, jobs = st.columns((3, 2), gap="large")
    with form:
        _render_form()
    with jobs:
        _render_tasks()


def _render_form() -> None:
    draft = st.session_state.report_draft
    templates = {template.template_id: template for template in current_report_templates()}
    st.subheader("报告范围")
    if st.session_state.get("ask_confirmed_query") is not None:
        st.button("带入问数范围", on_click=import_scope, icon=":material/input:")
    if draft.imported:
        st.caption("已带入问数中确认的范围，可在提交前调整。")
        if not draft.start:
            st.caption("问数使用全量范围，请为报告填写分析起止日。")
        if draft.skipped_filters:
            st.warning(f"{'、'.join(draft.skipped_filters)}的筛选无法完整带入，请在提交前核对报告范围。")

    options = tuple(templates)
    template_id = st.selectbox(
        "报告模板", options, index=options.index(draft.template_id) if draft.template_id in options else 0,
        format_func=lambda name: f"{templates[name].title} · v{templates[name].template_version}", key="report_template",
        required=True,
    )
    first, last = st.columns(2)
    start = first.text_input("分析开始日", value=draft.start, placeholder="YYYY-MM-DD", key="report_start")
    end = last.text_input("分析截止日（不含）", value=draft.end, placeholder="YYYY-MM-DD", key="report_end")
    states = st.multiselect(
        "客户州", sorted(BRAZILIAN_STATE_CODES), default=draft.states, placeholder="全部客户州", key="report_states",
    )
    categories = st.multiselect(
        "商品品类", draft.categories, default=draft.categories, accept_new_options=True,
        placeholder="输入品类代码后按回车添加", help="品类筛选仅用于商品品类结构章节。", key="report_categories",
    )
    with st.expander("比较区间（可选）"):
        first, last = st.columns(2)
        comparison_start = first.text_input("比较开始日", value=draft.comparison_start, placeholder="YYYY-MM-DD", key="report_comparison_start")
        comparison_end = last.text_input("比较截止日（不含）", value=draft.comparison_end, placeholder="YYYY-MM-DD", key="report_comparison_end")

    draft = replace(
        draft, template_id=template_id, start=start, end=end, states=tuple(states), categories=tuple(categories),
        comparison_start=comparison_start, comparison_end=comparison_end,
    )
    st.session_state.report_draft = draft
    if st.button("提交报告任务", type="primary", icon=":material/description:"):
        try:
            _submit(draft.validated())
        except ValidationError as error:
            issue = error.errors(include_url=False, include_input=False, include_context=False)[0]
            fields = {"date_range": "分析区间", "comparison_range": "比较区间", "product_filters": "商品品类"}
            label = fields.get(issue["loc"][0], "报告范围")
            st.error(f"请检查{label}。{issue['msg']}")
        except ApiError as error:
            st.error(str(error))


def _submit(spec: ReportSpec) -> None:
    tasks = st.session_state.report_tasks
    existing = next((task for task in tasks.values() if task.spec == spec and task.status.status in _ACTIVE), None)
    if existing is None:
        pending = st.session_state.report_pending_keys
        fingerprint = spec.model_dump_json()
        key = pending.setdefault(fingerprint, uuid4().hex)
        response = request_api("/reports", body=spec.model_dump(mode="json"), headers={"Idempotency-Key": key})
        receipt = _decode_status(response, expected=202)
        pending.pop(fingerprint)
        tasks[receipt.report_id] = ReportTask(spec, receipt)
    else:
        receipt = existing.status
    st.session_state.report_job_id = receipt.report_id
    st.session_state.report_job_picker = receipt.report_id


def _decode_status(response: ApiResponse, *, expected: int) -> ReportStatusResponse:
    if response.status != expected:
        raise _api_error(response)
    try:
        return ReportStatusResponse.model_validate_json(response.body)
    except ValidationError as error:
        raise ApiError("无法读取报告任务状态，请稍后重试。") from error


def _api_error(response: ApiResponse) -> ApiError:
    try:
        return ApiError(ReportProblem.model_validate_json(response.body).message)
    except ValidationError:
        return ApiError(f"报告服务请求失败（HTTP {response.status}）。")


def _render_tasks() -> None:
    st.subheader("任务进度")
    tasks = st.session_state.report_tasks
    if not tasks:
        st.caption("提交报告任务后，可在这里查看进度和下载文件。")
        return
    identifiers = tuple(reversed(tasks))

    def task_label(report_id: str) -> str:
        dates = tasks[report_id].spec.date_range
        return f"{dates.start} 至 {dates.end} · {report_id[:8]}"

    report_id = st.selectbox(
        "已提交任务", identifiers, index=identifiers.index(st.session_state.report_job_id),
        format_func=task_label, key="report_job_picker", required=True,
    )
    st.session_state.report_job_id = report_id
    task = tasks[report_id]
    if task.status.status in _ACTIVE:
        _poll_status(task)
    else:
        _render_status(task.status)


@st.fragment(run_every="2s")
def _poll_status(task: ReportTask) -> None:
    st.button("刷新进度", icon=":material/refresh:")
    try:
        response = request_api(task.status.status_url, follow_link=True, timeout=5)
        updated = _decode_status(response, expected=200)
        if updated.report_id != task.status.report_id:
            raise ApiError("返回的任务与当前报告不一致。")
        task.status = updated
    except ApiError as error:
        st.warning(str(error))
    if task.status.status not in _ACTIVE:
        st.rerun()
    _render_status(task.status)


def _render_status(job: ReportStatusResponse) -> None:
    with st.container(border=True):
        st.markdown(f"**{_STATUS[job.status]}**")
        st.caption(f"{_STAGE.get(job.stage, '等待工作进程领取')} · 已尝试 {job.attempt_count} 次")
        st.caption(f"报告 ID  `{job.report_id}`")
        if job.error_message:
            st.error(job.error_message)
        if job.status == "succeeded" and job.download_url is not None:
            _render_download(job)
        with st.expander("数据与模板版本"):
            st.caption(f"模板版本  `{job.versions.template_version}`")
            st.caption(f"数据版本  `{job.versions.data_version}`")
            st.caption(f"语义版本  `{job.versions.semantic_version}`")


def _render_download(job: ReportStatusResponse) -> None:
    assert job.download_url is not None
    cached = st.session_state.get("report_download")
    if cached is None or cached[0] != job.report_id:
        try:
            response = request_api(job.download_url, follow_link=True)
            if response.status != 200:
                raise _api_error(response)
            if response.media_type != DOCX_MEDIA_TYPE:
                raise ApiError("报告接口未返回 Word 文件，请稍后重试。")
            cached = (job.report_id, response.body)
            st.session_state.report_download = cached
        except ApiError as error:
            st.warning(str(error))
            st.button("重新获取文件", icon=":material/refresh:")
            return
    st.download_button(
        "下载 DOCX", cached[1], mime=DOCX_MEDIA_TYPE, file_name=f"olist-report-{job.report_id}.docx",
        type="primary", icon=":material/download:", on_click="ignore",
    )
