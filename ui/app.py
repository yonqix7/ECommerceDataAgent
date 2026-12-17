"""Streamlit entry point for Olist analytics and reports."""

from dataclasses import dataclass, field
from uuid import uuid4

import altair as alt
import pandas as pd
import streamlit as st
from api_client import ApiError, request_api
from pydantic import TypeAdapter, ValidationError
from report_page import import_scope, render_report_page

from olist_agent.api import ChatProblem, ChatReply, ChatResult, ChatTextResult
from olist_agent.query_executor import QueryResult
from olist_agent.semantic_query import DateRange


_CHAT_REPLY = TypeAdapter(ChatReply)
_EXAMPLES = ("2018 年上半年哪个州的配送延迟率最高？", "2018 年上半年销售额是多少？")
_CLARIFICATION_RETRY = {"invalid_choice", "snapshot_unavailable", "checkpoint_unavailable"}


@dataclass
class Conversation:
    thread_id: str = field(default_factory=lambda: uuid4().hex)
    turns: list[tuple[str, ChatReply | str]] = field(default_factory=list)
    pending: ChatProblem | None = None


def _request_chat(path: str, body: dict[str, str]) -> ChatReply:
    response = request_api(path, body=body, timeout=90)
    try:
        return _CHAT_REPLY.validate_json(response.body)
    except ValidationError as error:
        raise ApiError("问数服务返回了无法读取的响应，请稍后重试。") from error


def _new_conversation() -> None:
    st.session_state.ask_conversation = Conversation()
    st.session_state.pop("ask_confirmed_query", None)


def _send(conversation: Conversation, label: str, path: str, body: dict[str, str]) -> None:
    with st.spinner("正在回复…"):
        try:
            reply = _request_chat(path, body)
        except ApiError as error:
            conversation.turns.append((label, str(error)))
            return

    conversation.thread_id = reply.thread_id
    conversation.turns.append((label, reply))
    if isinstance(reply, ChatProblem) and reply.status == "needs_clarification":
        conversation.pending = reply
    elif reply.status not in _CLARIFICATION_RETRY:
        conversation.pending = None
    if isinstance(reply, ChatResult) and reply.status in {"ok", "empty"}:
        st.session_state.ask_confirmed_query = reply.result.query.model_dump(mode="json")


def _render_clarification(conversation: Conversation, problem: ChatProblem) -> None:
    candidates = {metric.name: metric for metric in problem.candidates}
    with st.container(border=True):
        choice = st.radio(
            "选择统计口径", tuple(candidates), index=None,
            format_func=lambda name: f"{candidates[name].label} · {candidates[name].description}",
            key=f"ask_choice_{len(conversation.turns)}",
        )
        if st.button("确认口径", type="primary", disabled=choice is None) and choice is not None:
            _send(conversation, candidates[choice].label, f"/chat/{conversation.thread_id}/resume", {"choice": choice})
            st.rerun()


def _render_reply(reply: ChatReply | str) -> None:
    if isinstance(reply, str):
        st.error(reply)
    elif isinstance(reply, ChatTextResult):
        st.text(reply.text)
    elif isinstance(reply, ChatProblem):
        if reply.status == "needs_clarification":
            st.info(reply.message)
        else:
            st.error(reply.message)
            if reply.available_dimensions:
                st.caption("可用维度  " + "、".join(dimension.label for dimension in reply.available_dimensions))
    else:
        _render_result(reply)


def _render_result(reply: ChatResult) -> None:
    result = reply.result
    dimensions = {dimension.name: dimension for metric in result.metrics for dimension in metric.dimensions}
    labels = {name: dimension.label for name, dimension in dimensions.items()}
    if reply.status == "timeout":
        st.warning(reply.text)
    elif reply.status == "empty":
        st.info(reply.text)
    else:
        st.markdown(reply.text)

    if result.rows:
        metrics = {metric.name: metric for metric in result.metrics}
        rows = pd.DataFrame.from_records(result.rows, columns=result.columns)
        columns = dict(labels)
        for name, metric in metrics.items():
            columns[name] = f"{metric.label}（{metric.unit}）" if metric.unit and metric.unit != "比例" else metric.label
        display = rows.copy()
        for name, metric in metrics.items():
            if metric.unit == "比例" and name in display:
                display[name] = display[name].map(lambda value: f"{float(value):.2%}" if pd.notna(value) else None)
        st.dataframe(display.rename(columns=columns), hide_index=True)
        if result.undefined_ratios:
            st.caption("分母为零时，比率留空。")
        if reply.chart is not None:
            _render_charts(reply, rows, columns)

    _render_evidence(result, labels)


def _render_charts(reply: ChatResult, rows: pd.DataFrame, labels: dict[str, str]) -> None:
    chart = reply.chart
    assert chart is not None
    units = {metric.name: metric.unit for metric in reply.result.metrics}
    x_title = labels.get(chart.x, chart.x)
    temporal = chart.x.startswith("metric_time__")
    if temporal:
        x = alt.X("axis:T", title=x_title, axis=alt.Axis(format="%Y-%m" if chart.x.endswith("__month") else "%Y-%m-%d"))
    else:
        x = alt.X("axis:N", title=x_title, sort=None)

    for metric in chart.metrics:
        plotted = pd.DataFrame({"axis": rows[chart.x], "value": pd.to_numeric(rows[metric], errors="coerce")})
        if not plotted["value"].notna().any():
            continue
        metric_label = labels.get(metric, metric)
        ratio = units.get(metric) == "比例"
        tooltip = [
            alt.Tooltip("axis:T" if temporal else "axis:N", title=x_title),
            alt.Tooltip("value:Q", title=metric_label, format=".2%" if ratio else alt.Undefined),
        ]
        if chart.series_by:
            groups = rows[list(chart.series_by)].astype("string").fillna("（空）")
            plotted["series"] = groups.agg(" / ".join, axis=1)
            series_title = " / ".join(labels.get(name, name) for name in chart.series_by)
            tooltip.append(alt.Tooltip("series:N", title=series_title))
        graph = alt.Chart(plotted, height=280)
        if chart.kind == "line":
            graph = graph.mark_line(point=True, invalid="break-paths-show-domains")
        else:
            graph = graph.mark_bar(cornerRadiusTopLeft=3, cornerRadiusTopRight=3)
        graph = graph.encode(
            x=x, y=alt.Y("value:Q", title=metric_label, axis=alt.Axis(format=".0%" if ratio else alt.Undefined)),
            tooltip=tooltip,
        )
        if chart.series_by:
            graph = graph.encode(color=alt.Color("series:N", title=series_title, legend=alt.Legend(orient="bottom")))
            if chart.kind == "bar" and not temporal:
                graph = graph.encode(xOffset="series:N")
        st.altair_chart(graph, width="stretch", alt=f"{metric_label}{'趋势' if chart.kind == 'line' else '对比'}")


def _date_range(period: DateRange | None) -> str:
    return f"{period.start} 至 {period.end}（不含截止日）" if period else "全量"


def _render_evidence(result: QueryResult, labels: dict[str, str]) -> None:
    with st.expander("查询依据与 SQL"):
        st.caption(f"查询范围  {_date_range(result.query.date_range)}")
        if result.coverage and result.coverage.effective:
            st.caption(f"数据覆盖  {_date_range(result.coverage.effective)}")
        if result.query.group_by:
            st.caption("分组  " + "、".join(labels.get(name, name) for name in result.query.group_by))
        if result.query.filters:
            st.caption("筛选条件")
            st.json(result.query.model_dump(mode="json")["filters"], expanded=False)
        for metric in result.metrics:
            st.markdown(f"**{metric.label}**  {metric.description}")
            if metric.formula:
                st.caption(f"计算式  `{metric.formula}`")
        if result.sql:
            st.code(result.sql, language="sql")
            if result.parameters:
                st.caption("SQL 绑定参数")
                st.json(result.parameters, expanded=False)
        st.caption(f"查询 ID  {result.query_id}")
        st.caption(f"数据版本  {result.data_version}  ·  语义版本  {result.semantic_version}")


def _open_report() -> None:
    import_scope()
    st.session_state.olist_page = "经营报告"


def _render_ask_page() -> None:
    if "ask_conversation" not in st.session_state:
        _new_conversation()
    conversation = st.session_state.ask_conversation
    with st.sidebar:
        st.header("会话")
        st.button("新建会话", width="stretch", on_click=_new_conversation)
        if query := st.session_state.get("ask_confirmed_query"):
            if period := query.get("date_range"):
                st.caption(f"当前查询范围  {period['start']} 至 {period['end']}（不含截止日）")
            st.button("用此范围创建报告", width="stretch", on_click=_open_report)

    st.title("Olist 问数")
    suggested_question = None
    if not conversation.turns:
        with st.container(key="ask_examples"):
            st.caption("可以直接输入问题，也可以从下面的例子开始。")
            for column, example in zip(st.columns(len(_EXAMPLES)), _EXAMPLES, strict=True):
                if column.button(example, width="stretch"):
                    suggested_question = example

    for question, reply in conversation.turns:
        with st.chat_message("user"):
            st.text(question)
        with st.chat_message("assistant"):
            _render_reply(reply)

    if conversation.pending is not None:
        _render_clarification(conversation, conversation.pending)
    question = st.chat_input("输入消息", disabled=conversation.pending is not None) or suggested_question
    if question and question.strip():
        question = question.strip()
        _send(conversation, question, "/chat", {"question": question, "thread_id": conversation.thread_id})
        st.rerun()


def main() -> None:
    st.set_page_config(page_title="Olist 数据分析", layout="wide")
    st.html("""<style>
        [data-testid="stMainBlockContainer"] { max-width: 1080px; padding-top: 2.5rem; }
        .st-key-ask_examples button { min-height: 3.3rem; justify-content: flex-start; text-align: left; }
    </style>""")
    page = st.sidebar.radio("页面", ("问数", "经营报告"), key="olist_page", label_visibility="collapsed")
    if page == "经营报告":
        render_report_page()
    else:
        _render_ask_page()


if __name__ == "__main__":
    main()
