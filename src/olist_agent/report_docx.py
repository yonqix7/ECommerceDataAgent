"""Render verified report sections, charts and their query evidence to Word."""

from collections.abc import Sequence
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from lxml.etree import XMLSyntaxError

from olist_agent.metric_catalog import DIMENSION_LABELS, MetricInfo
from olist_agent.report_charts import ReportChart
from olist_agent.report_draft import VerifiedSection
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.semantic_query import ComparisonFilter, DateRange, MembershipFilter


_SUMMARY = "summary"
_APPENDIX = "methodology"
_DETAIL_STYLE = "Report Evidence Detail"
_STATUS_LABELS = {"ok": "成功", "empty": "无匹配样本", "timeout": "查询超时"}


class ReportDocumentError(ValueError):
    """The report content cannot be rendered against its registered evidence."""


def render_report_docx(
    evidence: ReportEvidenceSet, sections: Sequence[VerifiedSection], charts: Sequence[ReportChart],
) -> bytes:
    """Return a standalone DOCX from the verified conclusions and chart images."""
    entries = {item.evidence_id: item for item in evidence.entries}
    if len(entries) != len(evidence.entries):
        raise ReportDocumentError("报告中有重复的证据编号。")
    for entry in entries.values():
        if (entry.result.data_version, entry.result.semantic_version) != (evidence.data_version, evidence.semantic_version):
            raise ReportDocumentError(f"证据 {entry.evidence_id} 的版本与报告不一致。")

    sections_by_id = {section.section_id: section for section in sections}
    if len(sections_by_id) != len(sections):
        raise ReportDocumentError("报告中有重复的章节。")
    template_sections = {section.section_id: section for section in evidence.template.sections}
    charts_by_section: dict[str, list[ReportChart]] = {}
    for section in sections:
        if section.section_id not in template_sections:
            raise ReportDocumentError(f"报告模板未定义章节 {section.section_id}。")
        for claim in section.claims:
            if not claim.evidence_ids:
                raise ReportDocumentError(f"章节 {section.section_id} 有结论缺少证据编号。")
            _require_evidence(entries, section.section_id, claim.evidence_ids)
    for chart in charts:
        if chart.section_id not in sections_by_id or chart.section_id == _SUMMARY:
            raise ReportDocumentError(f"图表 {chart.title} 缺少对应分析章节。")
        _require_evidence(entries, chart.section_id, (chart.evidence_id,))
        charts_by_section.setdefault(chart.section_id, []).append(chart)

    document = Document()
    _configure_document(document)
    document.core_properties.title = evidence.template.title
    document.core_properties.author = "Olist Data Agent"
    document.add_paragraph(evidence.template.title, style="Title")
    for period, label in (("analysis", "分析期"), ("comparison", "比较期")):
        period_dates = next((entry.result.query.date_range for entry in evidence.entries if entry.period == period), None)
        if period_dates is not None:
            document.add_paragraph(f"{label} {_date_text(period_dates)}", style=_DETAIL_STYLE)

    summary = sections_by_id.get(_SUMMARY)
    if _SUMMARY in template_sections:
        document.add_heading(template_sections[_SUMMARY].title, level=1)
        if summary is not None and summary.claims:
            _add_claims(document, summary)
        else:
            document.add_paragraph("所选范围没有可用的摘要证据。")

    document.add_heading("结论", level=1)
    figure_number = 0
    for section in evidence.template.sections:
        if not section.metrics:
            continue
        document.add_heading(section.title, level=2)
        verified = sections_by_id.get(section.section_id)
        section_charts = charts_by_section.get(section.section_id, ())
        for chart in section_charts:
            figure_number += 1
            _add_chart(document, chart, figure_number)
        if verified is not None and verified.claims:
            _add_claims(document, verified)
        elif not section_charts:
            document.add_paragraph("本节没有可用的结论。")

    appendix = template_sections.get(_APPENDIX)
    document.add_heading(appendix.title if appendix else "口径与方法附录", level=1)
    _add_appendix(document, evidence)
    with BytesIO() as buffer:
        document.save(buffer)
        return buffer.getvalue()


def validate_report_docx(contents: bytes, evidence: ReportEvidenceSet, *, chart_count: int) -> None:
    """Reopen the generated Word package and check its report content."""
    try:
        with ZipFile(BytesIO(contents)) as package:
            if package.testzip() is not None:
                raise BadZipFile("A ZIP member failed its checksum.")
        document = Document(BytesIO(contents))
    except (BadZipFile, KeyError, OSError, ValueError, XMLSyntaxError) as error:
        raise ReportDocumentError("无法打开生成的 DOCX 文件。") from error

    headings = {paragraph.text for paragraph in document.paragraphs if paragraph.style.name.startswith("Heading")}
    required_headings = {section.title for section in evidence.template.sections} | {"结论", "证据清单"}
    if not required_headings.issubset(headings):
        raise ReportDocumentError("DOCX 缺少报告章节或证据清单。")
    if len(document.inline_shapes) != chart_count:
        raise ReportDocumentError("DOCX 中的图表数量与报告不一致。")
    listed = [row.cells[0].text for row in document.tables[0].rows[1:]] if document.tables else []
    if listed != [entry.evidence_id for entry in evidence.entries]:
        raise ReportDocumentError("DOCX 附录中的证据编号与登记记录不一致。")
    if not set(_version_lines(evidence)).issubset({paragraph.text for paragraph in document.paragraphs}):
        raise ReportDocumentError("DOCX 缺少报告所用的模板、数据或语义版本。")


def _require_evidence(entries: dict[str, ReportEvidence], section_id: str, references: tuple[str, ...]) -> None:
    for reference in references:
        entry = entries.get(reference)
        if entry is None:
            raise ReportDocumentError(f"章节 {section_id} 引用了未登记的证据 {reference}。")
        if section_id != _SUMMARY and entry.section_id != section_id:
            raise ReportDocumentError(f"证据 {reference} 不属于章节 {section_id}。")


def _configure_document(document: WordDocument) -> None:
    page = document.sections[0]
    page.page_width, page.page_height = Inches(8.5), Inches(11)
    page.top_margin = page.bottom_margin = page.left_margin = page.right_margin = Inches(1)
    detail = document.styles.add_style(_DETAIL_STYLE, WD_STYLE_TYPE.PARAGRAPH)
    detail.base_style = document.styles["Normal"]
    for name, size in (("Normal", 12), ("Title", 19), ("Heading 1", 15), ("Heading 2", 13),
                       ("Caption", 10), (_DETAIL_STYLE, 10)):
        style = document.styles[name]
        style.font.name = "Times New Roman"
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string("151A1D")
        style.font.italic = False
        fonts = style.element.get_or_add_rPr().rFonts
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fonts.attrib.pop(qn(f"w:{attribute}"), None)
        fonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        paragraphs = style.paragraph_format
        paragraphs.line_spacing = 1.1
        paragraphs.space_before = Pt(10 if name.startswith("Heading") else 0)
        paragraphs.space_after = Pt(6)
    for border in document.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom"):
        border.set(qn("w:val"), "nil")


def _add_claims(document: WordDocument, section: VerifiedSection) -> None:
    for claim in section.claims:
        paragraph = document.add_paragraph(claim.text)
        paragraph.add_run(f" [{', '.join(claim.evidence_ids)}]").font.size = Pt(10)


def _add_chart(document: WordDocument, chart: ReportChart, number: int) -> None:
    paragraph = document.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.keep_with_next = True
    paragraph.paragraph_format.line_spacing = 1
    paragraph.paragraph_format.space_after = Pt(0)
    picture = paragraph.add_run().add_picture(BytesIO(chart.png), width=Inches(6.5))
    picture._inline.docPr.set("descr", f"{chart.title}，证据 {chart.evidence_id}")
    caption = document.add_paragraph(f"图 {number}  {chart.title} [{chart.evidence_id}]", style="Caption")
    caption.alignment = WD_ALIGN_PARAGRAPH.CENTER


def _date_text(dates: DateRange) -> str:
    return f"{dates.start} 至 {dates.end}（不含截止日）"


def _dimension_label(name: str) -> str:
    return DIMENSION_LABELS.get(name, (name, ()))[0]


def _query_details(entry: ReportEvidence) -> tuple[str, ...]:
    result = entry.result
    query = result.query
    labels = {metric.name: metric.label for metric in result.metrics}
    details = [f"查询 ID {result.query_id}"]
    details.append(f"指标 {'、'.join(labels.get(name, name) for name in query.metrics)}")
    if query.group_by:
        details.append(f"分组 {'、'.join(_dimension_label(name) for name in query.group_by)}")
    for item in query.filters:
        if isinstance(item, MembershipFilter):
            value = "、".join(map(str, item.values))
        elif isinstance(item, ComparisonFilter):
            value = str(item.value)
        else:
            value = ""
        details.append(f"筛选 {_dimension_label(item.dimension)} {item.operator} {value}".rstrip())
    coverage = result.coverage
    if coverage is not None and coverage.is_partial:
        effective = _date_text(coverage.effective) if coverage.effective is not None else "无数据覆盖"
        details.append(f"实际覆盖 {effective}")
    if result.status != "ok":
        details.append(f"状态 {_STATUS_LABELS[result.status]}")
    return tuple(details)


def _version_lines(evidence: ReportEvidenceSet) -> tuple[str, str, str]:
    return (
        f"模板版本 {evidence.template.template_id} {evidence.template.template_version}",
        f"数据版本 {evidence.data_version}",
        f"语义版本 {evidence.semantic_version}",
    )


def _add_appendix(document: WordDocument, evidence: ReportEvidenceSet) -> None:
    for text in _version_lines(evidence):
        paragraph = document.add_paragraph(text, style=_DETAIL_STYLE)
        paragraph.paragraph_format.keep_with_next = True
    document.add_heading("证据清单", level=2)
    table = document.add_table(rows=1, cols=3)
    table.autofit = False
    borders = OxmlElement("w:tblBorders")
    divider = OxmlElement("w:insideH")
    divider.set(qn("w:val"), "single")
    divider.set(qn("w:sz"), "4")
    divider.set(qn("w:color"), "D9D9D9")
    borders.append(divider)
    table._tbl.tblPr.insert_element_before(borders, "w:tblLayout", "w:tblLook")
    widths = (Inches(0.75), Inches(1.35), Inches(4.40))
    for column, width in zip(table.columns, widths, strict=True):
        column.width = width
    header = table.rows[0]
    header._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for cell, width, label in zip(header.cells, widths, ("证据编号", "章节与期间", "查询依据"), strict=True):
        cell.width = width
        shading = OxmlElement("w:shd")
        shading.set(qn("w:fill"), "EAF0F3")
        cell._tc.get_or_add_tcPr().append(shading)
        paragraph = cell.paragraphs[0]
        paragraph.style = _DETAIL_STYLE
        paragraph.paragraph_format.keep_with_next = True
        paragraph.add_run(label).bold = True
    titles = {section.section_id: section.title for section in evidence.template.sections}
    metrics: dict[str, MetricInfo] = {}
    for entry in evidence.entries:
        row = table.add_row()
        row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
        period = "分析期" if entry.period == "analysis" else "比较期"
        items = (entry.evidence_id, f"{titles.get(entry.section_id, entry.section_id)}\n{period}",
                 "\n".join(_query_details(entry)))
        for cell, width, content in zip(row.cells, widths, items, strict=True):
            cell.width = width
            paragraph = cell.paragraphs[0]
            paragraph.style = _DETAIL_STYLE
            paragraph.text = content
        for metric in entry.result.metrics:
            metrics.setdefault(metric.name, metric)
    if metrics:
        document.add_heading("指标口径", level=2)
        for metric in metrics.values():
            if metric.description:
                paragraph = document.add_paragraph(style=_DETAIL_STYLE)
                paragraph.add_run(f"{metric.label} ").bold = True
                paragraph.add_run(metric.description)
