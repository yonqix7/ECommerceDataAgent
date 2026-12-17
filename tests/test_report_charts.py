import math
import unittest
import warnings
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from matplotlib import font_manager
from matplotlib.text import Text
from PIL import Image

from olist_agent import report_charts
from olist_agent.query_executor import DataCoverage, QueryResult
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.report_spec import BUSINESS_OVERVIEW_V1
from olist_agent.semantic_query import DateRange, SemanticQuery


_CHART_SECTIONS = ("monthly_trends", "regional_structure", "product_structure")
_TEMPLATE = replace(BUSINESS_OVERVIEW_V1, sections=tuple(
    section for section in BUSINESS_OVERVIEW_V1.sections if section.section_id in _CHART_SECTIONS
))
_DATES = DateRange(start="2018-07-01", end="2018-11-01")
_EFFECTIVE = DateRange(start="2018-07-01", end="2018-10-18")


def _entry(section, evidence_id, rows):
    return ReportEvidence(evidence_id, section.section_id, "analysis", QueryResult(
        query_id=f"query-{evidence_id}", status="ok" if rows else "empty",
        data_version="data", semantic_version="semantic",
        query=SemanticQuery(metrics=section.metrics, group_by=section.group_by, date_range=_DATES),
        metrics=(), coverage=DataCoverage(_EFFECTIVE, _DATES, _EFFECTIVE, True),
        sql="", parameters={}, columns=(), rows=rows, undefined_ratios=(), elapsed_seconds=0,
    ))


class ReportChartTests(unittest.TestCase):
    def test_report_charts_render_chinese_axes_units_samples_and_evidence(self):
        source_rows = (
            (
                {"metric_time__month": datetime(2018, 10, 1), "order_count": 4},
                {"metric_time__month": datetime(2018, 7, 1), "order_count": 18},
                {"metric_time__month": datetime(2018, 9, 1), "order_count": 16},
            ),
            (
                {"customer__customer_state": "RS", "late_order_count": 0, "eligible_delivery_order_count": 0},
                {"customer__customer_state": "AL", "late_order_count": 40, "eligible_delivery_order_count": 160},
                {"customer__customer_state": "SP", "late_order_count": 0, "eligible_delivery_order_count": 20},
            ),
            (
                {"product__product_category_name": "beleza_saude",
                 "delivered_item_amount": Decimal("532809.27"), "delivered_item_amount_sample_count": 4236},
                {"product__product_category_name": None, "delivered_item_amount": Decimal("12.80")},
            ),
        )
        entries = tuple(_entry(section, f"E{index:03d}", rows)
                        for index, (section, rows) in enumerate(zip(_TEMPLATE.sections, source_rows, strict=True), start=2))
        evidence = ReportEvidenceSet(_TEMPLATE, "data", "semantic", entries)
        with warnings.catch_warnings(), patch.object(
            report_charts, "_render_png", wraps=report_charts._render_png,
        ) as render:
            warnings.filterwarnings("error", message=r"Glyph.*missing from font")
            charts = report_charts.render_report_charts(evidence)

        self.assertEqual(tuple(chart.section_id for chart in charts), _CHART_SECTIONS)
        self.assertEqual(tuple(chart.evidence_id for chart in charts), ("E002", "E003", "E004"))
        for chart in charts:
            with Image.open(BytesIO(chart.png)) as preview:
                self.assertEqual(preview.format, "PNG")
                self.assertGreater(preview.width, 1000)
                preview.verify()

        trend, regional, product = [call.args[0].axes[0] for call in render.call_args_list]
        self.assertEqual((trend.get_xlabel(), trend.get_ylabel()), ("下单月份", "订单量（笔）"))
        self.assertEqual(trend.lines[0].get_xdata().tolist(), [
            date(2018, 7, 1), date(2018, 8, 1), date(2018, 9, 1), date(2018, 10, 1),
        ])
        self.assertTrue(math.isnan(trend.lines[0].get_ydata()[1]))
        self.assertEqual(trend.lines[0].get_ydata()[2:].tolist(), [16, 4])
        self.assertTrue({"16 笔", "4 笔"}.issubset({item.get_text() for item in trend.texts}))
        self.assertIn("2018-10-18", trend.figure.texts[-1].get_text())
        self.assertTrue(all(font_manager.get_font(trend.yaxis.label.get_fontproperties().get_file()).get_char_index(ord(c))
                            for c in "订单量"))

        self.assertEqual((regional.get_xlabel(), regional.get_ylabel()), ("配送延迟率（%）", "客户州"))
        self.assertEqual([tick.get_text() for tick in regional.get_yticklabels()], ["AL", "SP"])
        self.assertEqual([bar.get_width() for bar in regional.patches], [0.25, 0])
        self.assertIn("25.00%    40/160 笔", {item.get_text() for item in regional.texts})
        self.assertIn("1 个分组的指标不可计算", regional.figure.texts[0].get_text())

        self.assertEqual((product.get_xlabel(), product.get_ylabel()), ("已送达商品金额（BRL）", "商品品类"))
        self.assertEqual(product.get_yticklabels()[0].get_text(), "beleza saude")
        self.assertEqual(product.patches[0].get_width(), 532809.27)
        self.assertEqual({item.get_text() for item in product.texts}, {
            "532,809.27 BRL    4,236 条明细", "12.80 BRL    明细数未记录",
        })

    def test_empty_evidence_has_no_chart_and_missing_font_is_diagnostic(self):
        entries = tuple(_entry(section, f"E{index:03d}", ()) for index, section in enumerate(_TEMPLATE.sections, start=2))
        self.assertEqual(report_charts.render_report_charts(ReportEvidenceSet(_TEMPLATE, "data", "semantic", entries)), ())
        latin_fonts = [font for font in font_manager.fontManager.ttflist if font.name == "DejaVu Sans"]
        with patch.object(font_manager.fontManager, "ttflist", latin_fonts):
            with self.assertRaisesRegex(report_charts.ReportChartError, "缺少可用字形"):
                report_charts._find_font([Text(text="配送延迟率")])
