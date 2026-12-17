import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from olist_agent.metric_catalog import MetricInfo
from olist_agent.model_adapter import FixedResponseModel, ModelAdapter, ModelAdapterError
from olist_agent.query_executor import DataCoverage, QueryResult
from olist_agent.report_draft import ReportDraftError, draft_report, verify_report_draft
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.report_spec import BUSINESS_OVERVIEW_V1
from olist_agent.semantic_query import DateRange, SemanticQuery


_TEMPLATE = replace(BUSINESS_OVERVIEW_V1, sections=tuple(
    section for section in BUSINESS_OVERVIEW_V1.sections
    if section.section_id in ("summary", "key_metrics", "regional_structure", "methodology")
))
_METRICS = {
    name: MetricInfo(
        name=name, label=label, aliases=(), description="", formula=None, unit=unit,
        time_fields=(), fixed_filters=(), dimensions=(),
    )
    for name, label, unit in (("order_count", "订单量", "笔"), ("delivery_delay_rate", "配送延迟率", "比例"))
}
_RANK = {"evidence_id": "E003", "finding_id": "value:1:delivery_delay_rate"}
_COUNT = {"evidence_id": "E001", "finding_id": "value:1:order_count"}
_CHANGE = {"evidence_id": "E003", "finding_id": "change:1:delivery_delay_rate"}


def _entry(evidence_id, section_id, rows, *, comparison=False, covered=True):
    section = next(section for section in _TEMPLATE.sections if section.section_id == section_id)
    dates = DateRange(start="2017-07-01", end="2018-01-01") if comparison else DateRange(
        start="2018-01-01", end="2018-07-01",
    )
    effective = dates if covered else None
    result = QueryResult(
        query_id=f"query-{evidence_id}", status="ok" if rows else "empty", data_version="data",
        semantic_version="semantic",
        query=SemanticQuery(metrics=section.metrics, group_by=section.group_by, date_range=dates),
        metrics=tuple(_METRICS[name] for name in section.metrics if name in _METRICS),
        coverage=DataCoverage(effective, dates, effective, not covered),
        sql="SELECT confidential_sql", parameters={}, columns=(), rows=rows, undefined_ratios=(), elapsed_seconds=0,
    )
    return ReportEvidence(evidence_id, section_id, "comparison" if comparison else "analysis", result)


def _region(state, numerator, denominator):
    return {
        "customer__customer_state": state, "order_count": denominator,
        "late_order_count": numerator, "eligible_delivery_order_count": denominator,
    }


def _registered_evidence():
    return ReportEvidenceSet(_TEMPLATE, "data", "semantic", (
        _entry("E001", "key_metrics", ({"order_count": 99},)),
        _entry("E003", "regional_structure", (_region("SP", 13, 100), _region("AL", 40, 160))),
        _entry("E008", "regional_structure", (_region("AL", 20, 160),), comparison=True),
    ))


def _response(*regional_claims):
    return {"sections": [
        {"section_id": "regional_structure", "claims": list(regional_claims)},
        {"section_id": "summary", "claims": [_RANK]},
        {"section_id": "key_metrics", "claims": [_COUNT]},
    ]}


class ReportDraftTests(unittest.TestCase):
    def test_model_selects_claims_and_same_evidence_supplies_numbers_rank_and_direction(self):
        model = Mock(spec=ModelAdapter)
        model.complete_json.return_value = json.dumps(_response(_CHANGE, _RANK))
        evidence = _registered_evidence()
        draft = draft_report(model, evidence)
        summary, key_metrics, regional = verify_report_draft(draft, evidence)

        prompt = json.loads(model.complete_json.call_args.kwargs["prompt"])
        self.assertEqual([item["evidence_id"] for item in prompt["evidence"]], ["E001", "E003", "E008"])
        self.assertNotIn("confidential_sql", model.complete_json.call_args.kwargs["prompt"])
        self.assertEqual(key_metrics.claims[0].text, "分析期内，订单量为 99 笔。")
        change, ranking = regional.claims[:2]
        self.assertEqual(ranking.text, "分析期内，AL 的配送延迟率为 25.00%（40/160），在本期分组中排名第 1。")
        self.assertEqual(ranking.evidence_ids, ("E003",))
        self.assertEqual(summary.claims, (ranking,))
        self.assertEqual(change.text, "分析期内，AL 的配送延迟率较比较期上升 12.50 个百分点。")
        self.assertEqual(change.evidence_ids, ("E003", "E008"))

    def test_rejects_unknown_evidence_wrong_section_and_missing_finding(self):
        evidence = _registered_evidence()
        for claim, code in (
            ({**_RANK, "evidence_id": "E999"}, "unknown_evidence"),
            (_COUNT, "wrong_section"),
            ({**_RANK, "finding_id": "value:99:delivery_delay_rate"}, "invalid_finding"),
        ):
            with self.subTest(code=code):
                draft = draft_report(FixedResponseModel(json.dumps(_response(claim))), evidence)
                with self.assertRaises(ReportDraftError) as caught:
                    verify_report_draft(draft, evidence)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.section_id, "regional_structure")
                self.assertEqual(caught.exception.evidence_id, claim["evidence_id"])
                self.assertEqual(caught.exception.finding_id, claim["finding_id"])

    def test_model_cannot_submit_its_own_body_or_numbers(self):
        evidence = _registered_evidence()
        for key, value in (("text", "延迟率是 99%"), ("value", 99)):
            with self.subTest(field=key):
                model = FixedResponseModel(json.dumps(_response({**_RANK, key: value})))
                with self.assertRaises(ModelAdapterError) as caught:
                    draft_report(model, evidence)
                self.assertEqual(caught.exception.code, "invalid_response_fields")
                self.assertTrue(caught.exception.field.endswith(key))

    def test_undefined_ratios_and_unavailable_comparisons_are_not_claims(self):
        baseline = _registered_evidence()
        model = FixedResponseModel(json.dumps(_response(_RANK)))
        no_delivery = _entry("E003", "regional_structure", (_region("AL", 0, 0),))
        evidence = replace(baseline, entries=(baseline.entries[0], no_delivery, baseline.entries[2]))
        draft = draft_report(model, evidence)
        with self.assertRaises(ReportDraftError) as caught:
            verify_report_draft(draft, evidence)
        self.assertEqual(caught.exception.code, "invalid_finding")

        no_coverage = _entry("E008", "regional_structure", (), comparison=True, covered=False)
        evidence = replace(baseline, entries=(*baseline.entries[:2], no_coverage))
        verified = verify_report_draft(draft_report(model, evidence), evidence)
        coverage_notice = verified[2].claims[-1]
        self.assertIn("无法比较", coverage_notice.text)
        self.assertIn("2017-07-01 至 2018-01-01", coverage_notice.text)
        self.assertEqual(coverage_notice.evidence_ids, ("E003", "E008"))

    def test_rejects_evidence_from_another_snapshot(self):
        evidence = _registered_evidence()
        draft = draft_report(FixedResponseModel(json.dumps(_response(_RANK))), evidence)
        wrong = replace(evidence.entries[1], result=replace(evidence.entries[1].result, semantic_version="other"))
        corrupted = replace(evidence, entries=(evidence.entries[0], wrong, evidence.entries[2]))
        with self.assertRaises(ReportDraftError) as caught:
            verify_report_draft(draft, corrupted)
        self.assertEqual(caught.exception.code, "wrong_evidence_version")
        self.assertEqual(caught.exception.evidence_id, "E003")

    def test_same_evidence_number_cannot_substitute_for_the_original_query(self):
        evidence = _registered_evidence()
        draft = draft_report(FixedResponseModel(json.dumps(_response(_RANK))), evidence)
        unrelated = replace(evidence.entries[1], result=replace(evidence.entries[1].result, query_id="other-query"))
        switched = replace(evidence, entries=(evidence.entries[0], unrelated, evidence.entries[2]))
        with self.assertRaises(ReportDraftError) as caught:
            verify_report_draft(draft, switched)
        self.assertEqual(caught.exception.code, "wrong_draft_evidence")
