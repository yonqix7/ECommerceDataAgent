import json
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from docx import Document

from olist_agent.metric_catalog import METRIC_METADATA, MetricInfo
from olist_agent.model_adapter import ModelAdapter
from olist_agent.query_executor import DataCoverage, QueryResult
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.report_graph import ReportFailure, ReportGraph, ReportSuccess, ReportVersions
from olist_agent.snapshots import Snapshot


_REQUEST = {"template_id": "business_overview", "date_range": {"start": "2018-01-01", "end": "2018-07-01"}}
_ROWS = {
    "key_metrics": ({"order_count": 160},),
    "monthly_trends": ({"metric_time__month": datetime(2018, 1, 1), "order_count": 160},),
    "regional_structure": ({
        "customer__customer_state": "AL", "order_count": 160,
        "late_order_count": 40, "eligible_delivery_order_count": 160,
    },),
    "product_structure": ({
        "product__product_category_name": "beleza_saude", "delivered_item_amount": Decimal("532.10"),
        "delivered_item_amount_sample_count": 10,
    },),
    "delivery_and_reviews": ({"average_review_score": 4, "valid_review_count": 100},),
}


def _evidence(plan, snapshot):
    entries = []
    for item in plan.queries:
        dates = item.query.date_range
        main = item.period == "analysis"
        metrics = tuple(MetricInfo(
            name, "订单量" if name == "order_count" else name, (), "", None, METRIC_METADATA[name][0], (), (), (),
        ) for name in item.query.metrics)
        result = QueryResult(
            query_id=f"query-{item.evidence_id}", status="ok" if main else "empty",
            data_version=snapshot.data_version, semantic_version=snapshot.semantic_version,
            query=item.query, metrics=metrics, coverage=DataCoverage(dates, dates, dates if main else None, not main),
            sql="", parameters={}, columns=(), rows=_ROWS[item.section_id] if main else (),
            undefined_ratios=(), elapsed_seconds=0,
        )
        entries.append(ReportEvidence(item.evidence_id, item.section_id, item.period, result))
    return ReportEvidenceSet(plan.template, snapshot.data_version, snapshot.semantic_version, tuple(entries))


def _select_claims(*, instructions, prompt):
    request = json.loads(prompt)
    claims = {}
    for item in request["evidence"]:
        finding = (
            "value:1:delivery_delay_rate" if item["section_id"] == "regional_structure" else next(iter(item["findings"]))
        )
        claims.setdefault(item["section_id"], {"evidence_id": item["evidence_id"], "finding_id": finding})
    claims["summary"] = claims["key_metrics"]
    return json.dumps({"sections": [
        {"section_id": section["section_id"], "claims": [claims[section["section_id"]]]} for section in request["sections"]
    ]})


class ReportGraphTests(unittest.TestCase):
    def setUp(self):
        self.model = Mock(spec=ModelAdapter)
        self.model.complete_json.side_effect = _select_claims
        self.directory = Path(".olist/snapshots").resolve()
        self.snapshot = Snapshot(self.directory / "test", "data", "semantic")
        self.graph = ReportGraph(self.model, self.directory)
        self.load_current = self.enterContext(patch(
            "olist_agent.report_graph.load_current_snapshot", return_value=self.snapshot,
        ))
        self.collect = self.enterContext(patch("olist_agent.report_graph.collect_report_evidence", side_effect=_evidence))

    def test_complete_docx_and_keep_coverage_note_for_unavailable_comparison(self):
        result = self.graph.invoke({
            **_REQUEST, "comparison_range": {"start": "2015-01-01", "end": "2015-07-01"},
        })
        self.assertIsInstance(result, ReportSuccess)
        self.assertEqual((result.status, result.versions), ("succeeded", ReportVersions("data", "semantic", "1.0.0")))
        self.load_current.assert_called_once_with(self.directory)
        self.assertEqual(len(result.evidence.entries), 10)
        self.assertEqual([chart.evidence_id for chart in result.charts], ["E002", "E003", "E004"])
        document = Document(BytesIO(result.docx))
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        self.assertEqual(len(document.inline_shapes), 3)
        self.assertTrue({"摘要", "结论", "口径与方法附录"}.issubset(paragraphs))
        self.assertTrue(any("25.00%（40/160）" in text and "[E003]" in text for text in paragraphs))
        self.assertTrue(any("无法比较" in text and "2015-01-01" in text for text in paragraphs))
        self.assertEqual([row.cells[0].text for row in document.tables[0].rows[1:]], [
            f"E{index:03d}" for index in range(1, 11)
        ])

    def test_explicit_versions_reopen_the_pinned_pair(self):
        versions = ReportVersions("data", "semantic", "1.0.0")
        with patch("olist_agent.report_graph.load_snapshot", return_value=self.snapshot) as load:
            result = self.graph.invoke(_REQUEST, versions=versions)
        self.assertIsInstance(result, ReportSuccess)
        self.assertEqual(result.versions, versions)
        self.load_current.assert_not_called()
        load.assert_called_once_with(self.directory, "data", "semantic")

    def test_missing_entry_stops_at_evidence(self):
        def without_monthly(plan, snapshot):
            bundle = _evidence(plan, snapshot)
            return replace(bundle, entries=tuple(entry for entry in bundle.entries if entry.evidence_id != "E002"))

        self.collect.side_effect = without_monthly
        result = self.graph.invoke(_REQUEST)
        self.assertIsInstance(result, ReportFailure)
        self.assertEqual((result.stage, result.code), ("evidence", "missing_required_evidence"))
        self.assertEqual((result.section_id, result.evidence_id), ("monthly_trends", "E002"))
        self.assertEqual(result.versions, ReportVersions("data", "semantic", "1.0.0"))
        self.model.complete_json.assert_not_called()

    def test_required_metric_unavailable_stops_before_drafting_and_rendering(self):
        for status, rows, retryable in (("empty", (), False), ("timeout", (), True), ("ok", ({"order_count": None},), False)):
            with self.subTest(status=status), patch("olist_agent.report_graph.render_report_docx") as render:
                def without_count(plan, snapshot):
                    bundle = _evidence(plan, snapshot)
                    entry = bundle.entries[0]
                    updated = replace(entry, result=replace(entry.result, status=status, rows=rows))
                    return replace(bundle, entries=(updated, *bundle.entries[1:]))

                self.collect.side_effect = without_count
                result = self.graph.invoke(_REQUEST)
                self.assertIsInstance(result, ReportFailure)
                self.assertEqual((result.stage, result.code), ("evidence", "missing_required_evidence"))
                self.assertEqual((result.section_id, result.evidence_id, result.retryable), ("key_metrics", "E001", retryable))
                self.model.complete_json.assert_not_called()
                render.assert_not_called()

    def test_invalid_model_reference_stops_at_verify(self):
        self.model.complete_json.side_effect = None
        self.model.complete_json.return_value = json.dumps({"sections": [{
            "section_id": "regional_structure",
            "claims": [{"evidence_id": "E999", "finding_id": "value:1:delivery_delay_rate"}],
        }]})
        with patch("olist_agent.report_graph.render_report_docx") as render:
            result = self.graph.invoke(_REQUEST)
        self.assertIsInstance(result, ReportFailure)
        self.assertEqual((result.stage, result.code, result.evidence_id), ("verify", "unknown_evidence", "E999"))
        render.assert_not_called()

    def test_corrupt_docx_stops_at_artifact_validation(self):
        with patch("olist_agent.report_graph.render_report_docx", return_value=b"invalid"):
            result = self.graph.invoke(_REQUEST)
        self.assertIsInstance(result, ReportFailure)
        self.assertEqual((result.stage, result.code), ("validate_artifact", "invalid_report_artifact"))
