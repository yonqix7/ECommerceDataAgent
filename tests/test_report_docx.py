import unittest
from dataclasses import replace
from io import BytesIO
from zipfile import ZipFile

from docx import Document
from PIL import Image

from olist_agent.metric_catalog import MetricInfo
from olist_agent.query_executor import DataCoverage, QueryResult
from olist_agent.report_charts import ReportChart
from olist_agent.report_docx import ReportDocumentError, render_report_docx
from olist_agent.report_draft import VerifiedClaim, VerifiedSection
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.report_spec import BUSINESS_OVERVIEW_V1
from olist_agent.semantic_query import DateRange, SemanticQuery


def _report_content():
    template = replace(BUSINESS_OVERVIEW_V1, sections=tuple(
        section for section in BUSINESS_OVERVIEW_V1.sections
        if section.section_id in ("summary", "regional_structure", "methodology")
    ))
    dates = DateRange(start="2018-01-01", end="2018-07-01")
    query = SemanticQuery(metrics=("delivery_delay_rate",), group_by=("customer__customer_state",), date_range=dates)
    metric = MetricInfo(
        "delivery_delay_rate", "配送延迟率", (), "延迟订单量除以有效配送订单量。", None, "比例", (), (), (),
    )
    result = QueryResult(
        query_id="query-regional", status="ok", data_version="data-version", semantic_version="semantic-version",
        query=query, metrics=(metric,), coverage=DataCoverage(dates, dates, dates, False),
        sql="", parameters={}, columns=(), rows=(), undefined_ratios=(), elapsed_seconds=0,
    )
    entry = ReportEvidence("E003", "regional_structure", "analysis", result)
    evidence = ReportEvidenceSet(template, "data-version", "semantic-version", (entry,))
    claim = VerifiedClaim("AL 的配送延迟率为 25.00%（40/160）。", ("E003",))
    sections = (
        VerifiedSection("summary", "摘要", (claim,)),
        VerifiedSection("regional_structure", "州结构", (claim,)),
    )
    with BytesIO() as image:
        Image.new("RGB", (640, 360), "#246580").save(image, format="PNG")
        chart = ReportChart("regional_structure", "E003", "各州配送延迟率", image.getvalue())
    return evidence, sections, chart


class ReportDocxTests(unittest.TestCase):
    def test_export_is_readable_and_has_evidenced_sections_figures_and_appendix(self):
        evidence, sections, chart = _report_content()
        contents = render_report_docx(evidence, sections, (chart,))
        with ZipFile(BytesIO(contents)) as package:
            self.assertIsNone(package.testzip())
            images = [name for name in package.namelist() if name.startswith("word/media/")]
            self.assertEqual(len(images), 1)
            self.assertEqual(package.read(images[0]), chart.png)

        document = Document(BytesIO(contents))
        texts = [paragraph.text for paragraph in document.paragraphs]
        self.assertEqual([paragraph.text for paragraph in document.paragraphs if paragraph.style.name == "Heading 1"],
                         ["摘要", "结论", "口径与方法附录"])
        self.assertIn("AL 的配送延迟率为 25.00%（40/160）。 [E003]", texts)
        self.assertIn("图 1  各州配送延迟率 [E003]", texts)
        self.assertIn("模板版本 business_overview 1.0.0", texts)
        self.assertIn("数据版本 data-version", texts)
        self.assertIn("语义版本 semantic-version", texts)
        self.assertTrue(any("延迟订单量除以有效配送订单量" in text for text in texts))
        self.assertEqual(len(document.inline_shapes), 1)
        self.assertEqual(document.inline_shapes[0]._inline.docPr.get("descr"), "各州配送延迟率，证据 E003")
        table = document.tables[0]
        self.assertEqual(table.cell(0, 0).text, "证据编号")
        self.assertEqual(table.cell(1, 0).text, "E003")
        self.assertIn("查询 ID query-regional", table.cell(1, 2).text)
        self.assertIn("分组 客户州", table.cell(1, 2).text)

    def test_rejects_unknown_evidence_in_text_or_chart(self):
        evidence, sections, chart = _report_content()
        invalid = replace(sections[0], claims=(VerifiedClaim("正文", ("E999",)),))
        with self.assertRaisesRegex(ReportDocumentError, "E999"):
            render_report_docx(evidence, (invalid, sections[1]), (chart,))
        with self.assertRaisesRegex(ReportDocumentError, "E999"):
            render_report_docx(evidence, sections, (replace(chart, evidence_id="E999"),))
