"""Render Olist report evidence as PNG charts for the Word report."""

from dataclasses import dataclass
from datetime import date
from io import BytesIO
from math import ceil, nan
from textwrap import fill

from matplotlib import font_manager
from matplotlib.axes import Axes
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import DateFormatter
from matplotlib.figure import Figure
from matplotlib.text import Text
from matplotlib.ticker import FuncFormatter, MaxNLocator, PercentFormatter, StrMethodFormatter

from olist_agent.report_analysis import PeriodAnalysis, analyze_report_evidence, format_metric_value
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet


_CHART_COLOR = "#246580"
_INK = "#203840"
_MUTED = "#546870"
_GRID = "#DBE5E9"
_MAX_GROUPS = 10
_PREFERRED_FONTS = (
    "Microsoft YaHei", "Noto Sans SC", "Noto Sans CJK SC", "Source Han Sans SC", "DengXian", "SimHei",
)


class ReportChartError(RuntimeError):
    """A report chart could not be rendered."""


@dataclass(frozen=True)
class ReportChart:
    section_id: str
    evidence_id: str
    title: str
    png: bytes


def render_report_charts(evidence: ReportEvidenceSet) -> tuple[ReportChart, ...]:
    """Render analysis-period charts using the same evidence as the report body."""
    entries = {entry.evidence_id: entry for entry in evidence.entries}
    charts = []
    for section in analyze_report_evidence(evidence):
        period = section.analysis
        section_id = section.section.section_id
        if period.status != "ok":
            continue
        if section_id == "monthly_trends":
            title, figure = "月度订单趋势", _trend_figure(period)
        elif section_id in ("regional_structure", "product_structure"):
            regional = section_id == "regional_structure"
            title = "各州配送延迟率" if regional else "商品品类金额对比"
            figure = _category_figure(period, entries[period.evidence_id], regional=regional)
        else:
            continue
        if figure is not None:
            chart_axes = figure.axes[0]
            chart_axes.set_title(title, loc="left", fontsize=17, pad=18, color=_INK)
            charts.append(ReportChart(section_id, period.evidence_id, title, _render_png(figure)))
    return tuple(charts)


def _trend_figure(period: PeriodAnalysis) -> Figure | None:
    counts: dict[date, int] = {}
    for row in period.rows:
        count = row.metrics["order_count"].value
        month = row.group[0]
        if isinstance(month, date) and isinstance(count, int):
            counts[month] = count
    if not counts:
        return None
    months = _month_axis(min(counts), max(counts))
    stride = max(1, ceil(len(months) / 12))
    figure = Figure(figsize=(8.6 if stride == 1 else 10.6, 4.5), dpi=160, facecolor="white")
    axes = figure.subplots()
    figure.subplots_adjust(left=0.13, right=0.96, top=0.82, bottom=0.25)
    _style_axes(axes, "y")
    axes.plot(months, [counts.get(month, nan) for month in months], color=_CHART_COLOR, linewidth=2,
              marker="o", markersize=5, clip_on=False)
    ticks = sorted({*months[::stride], months[-1]})
    axes.set_xticks(ticks)
    axes.xaxis.set_major_formatter(DateFormatter("%Y-%m"))
    axes.tick_params(axis="x", labelrotation=0 if len(ticks) <= 6 else 32)
    axes.set_xlabel("下单月份", color=_INK, labelpad=8)
    axes.set_ylabel("订单量（笔）", color=_INK, labelpad=8)
    axes.yaxis.set_major_locator(MaxNLocator(nbins=5, integer=True))
    axes.yaxis.set_major_formatter(StrMethodFormatter("{x:,.0f}"))
    axes.set_ylim(0, max(1, max(counts.values()) * 1.20))
    axes.margins(x=0.06)
    for index, month in enumerate(months):
        if month in counts and (index % stride == 0 or index >= len(months) - 2):
            axes.annotate(format_metric_value(counts[month], "笔"), (month, counts[month]), textcoords="offset points",
                          xytext=(0, 8), ha="center", color=_INK, fontsize=9)
    _footer(figure, period)
    return figure


def _month_axis(start: date, end: date) -> list[date]:
    months = [start]
    while months[-1] < end:
        last = months[-1]
        months.append(date(last.year + (last.month == 12), last.month % 12 + 1, 1))
    return months


def _category_figure(period: PeriodAnalysis, entry: ReportEvidence, *, regional: bool) -> Figure | None:
    metric = "delivery_delay_rate" if regional else "delivered_item_amount"
    eligible = [row for row in period.rows if row.metrics[metric].value is not None]
    if not eligible:
        return None
    rows = eligible[:_MAX_GROUPS]
    values = [float(row.metrics[metric].value) for row in rows]
    group_names = [
        fill(str(row.group[0]).replace("_", " "), width=25) if row.group[0] is not None else "未记录分组"
        for row in rows
    ]
    sample_counts = {} if regional else {
        row["product__product_category_name"]: row.get("delivered_item_amount_sample_count")
        for row in entry.result.rows
    }
    figure = Figure(figsize=(8.6, max(3.2, 2.0 + 0.39 * len(rows))), dpi=160, facecolor="white")
    axes = figure.subplots()
    left_margin = 0.14 if regional else 0.28
    figure.subplots_adjust(left=left_margin, right=0.69, top=0.82, bottom=0.24)
    _style_axes(axes, "x")
    positions = range(len(rows))
    axes.barh(positions, values, height=0.63, color=_CHART_COLOR)
    axes.set_yticks(positions, labels=group_names)
    axes.invert_yaxis()
    axes.set_ylabel("客户州" if regional else "商品品类", color=_INK)
    axes.set_xlabel("配送延迟率（%）" if regional else "已送达商品金额（BRL）", color=_INK, labelpad=9)
    axes.xaxis.set_major_locator(MaxNLocator(nbins=4))
    if regional:
        axes.xaxis.set_major_formatter(PercentFormatter(xmax=1))
        axes.set_xlim(0, min(1, max(0.05, max(values) * 1.1)))
    else:
        axes.xaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.2f}".rstrip("0").rstrip(".")))
        axes.set_xlim(min(0, min(values) * 1.1), max(0.01, max(values) * 1.1))

    for index, row in enumerate(rows):
        value = row.metrics[metric]
        if regional:
            annotation = f"{format_metric_value(value.value, '比例')}    {value.numerator:,}/{value.denominator:,} 笔"
        else:
            count = sample_counts.get(row.group[0])
            sample_label = f"{count:,} 条明细" if count is not None else "明细数未记录"
            annotation = f"{format_metric_value(value.value, 'BRL')}    {sample_label}"
        axes.text(1.03, index, annotation, transform=axes.get_yaxis_transform(), va="center",
                  color=_INK, fontsize=9)
    unit_note = "样本量为延迟订单 / 有效配送订单" if regional else "样本量为已送达商品明细"
    if len(eligible) > len(rows):
        unit_note += f"  |  显示前 {len(rows)} 个分组"
    if len(period.rows) > len(eligible):
        unit_note += f"  |  {len(period.rows) - len(eligible)} 个分组的指标不可计算"
    _footer(figure, period, unit_note)
    return figure


def _style_axes(axes: Axes, grid_axis: str) -> None:
    axes.spines[["top", "right", "left", "bottom"]].set_visible(False)
    axes.set_axisbelow(True)
    axes.grid(axis=grid_axis, color=_GRID, linewidth=0.7)
    axes.tick_params(axis="both", length=0, pad=6, colors=_MUTED, labelsize=9)


def _footer(figure: Figure, period: PeriodAnalysis, note: str = "") -> None:
    if note:
        figure.text(0.04, 0.095, note, fontsize=9, color=_MUTED)
    text = f"证据 {period.evidence_id}"
    effective = period.coverage.effective if period.coverage else None
    if effective is not None:
        text += f"  |  实际覆盖 {effective.start} 至 {effective.end}（不含截止日）"
    figure.text(0.04, 0.04, text, fontsize=9, color=_MUTED)


def _render_png(figure: Figure) -> bytes:
    for axes in figure.axes:
        axes.get_xticklabels()
        axes.get_yticklabels()
    texts = figure.findobj(match=Text)
    font_path = _find_font(texts)
    for text in texts:
        properties = text.get_fontproperties().copy()
        properties.set_file(font_path)
        text.set_fontproperties(properties)
        text.set_parse_math(False)

    with BytesIO() as buffer:
        FigureCanvasAgg(figure).print_png(buffer)
        return buffer.getvalue()


def _find_font(texts: list[Text]) -> str:
    required = {ord(character) for text in texts for character in text.get_text() if not character.isspace()}
    priority = {name: index for index, name in enumerate(_PREFERRED_FONTS)}
    fonts = sorted(font_manager.fontManager.ttflist, key=lambda font: (
        priority.get(font.name, len(priority)), font.style != "normal", font.weight != 400, font.fname,
    ))
    for font in fonts:
        try:
            if required.issubset(font_manager.get_font(font.fname).get_charmap()):
                return font.fname
        except (OSError, RuntimeError):
            continue
    raise ReportChartError("图表文字缺少可用字形，请安装微软雅黑或 Noto Sans CJK SC。")
