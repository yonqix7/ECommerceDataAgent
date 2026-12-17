import unittest
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction

from olist_agent.query_executor import DataCoverage, QueryResult
from olist_agent.report_analysis import analyze_report_evidence
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.report_spec import BUSINESS_OVERVIEW_V1
from olist_agent.semantic_query import DateRange, SemanticQuery


SECTIONS = {section.section_id: section for section in BUSINESS_OVERVIEW_V1.sections}
DEFAULT_DATES = DateRange(start="2018-01-01", end="2018-07-01")


def evidence(section_id, rows, *, period="analysis", dates=DEFAULT_DATES, coverage=None, status="ok"):
    section = SECTIONS[section_id]
    if coverage is None:
        coverage = DataCoverage(dates, dates, dates, False)
    query = SemanticQuery(metrics=section.metrics, group_by=section.group_by, date_range=dates)
    evidence_id = "E001" if period == "analysis" else "E006"
    result = QueryResult(
        query_id=f"query-{evidence_id}", status=status, data_version="data", semantic_version="semantic", query=query,
        metrics=(), coverage=coverage, sql="SELECT 1", parameters={}, columns=(), rows=rows,
        undefined_ratios=(), elapsed_seconds=0,
    )
    return ReportEvidence(evidence_id, section_id, period, result)


def analyze(*entries):
    template = replace(BUSINESS_OVERVIEW_V1, sections=(SECTIONS[entries[0].section_id],))
    return analyze_report_evidence(ReportEvidenceSet(template, "data", "semantic", entries))[0]


def regional_row(state, late, eligible):
    return {
        "customer__customer_state": state, "order_count": eligible,
        "late_order_count": late, "eligible_delivery_order_count": eligible,
    }


class ReportAnalysisTests(unittest.TestCase):
    def test_ranks_exact_ratios_with_stable_ties_and_keeps_zero_distinct_from_undefined(self):
        source = (
            regional_row("SP", 50, 200),
            regional_row("MG", 0, 0),
            regional_row("RJ", 24_999, 100_000),
            regional_row("AL", 40, 160),
            regional_row("AC", 0, 100),
        )
        result = analyze(evidence("regional_structure", source)).analysis
        reordered = analyze(evidence("regional_structure", tuple(reversed(source)))).analysis
        self.assertEqual(result, reordered)
        self.assertEqual([(row.group[0], row.rank) for row in result.rows], [
            ("AL", 1), ("SP", 1), ("RJ", 3), ("AC", 4), ("MG", None),
        ])
        top = result.rows[0].metrics["delivery_delay_rate"]
        self.assertEqual((top.numerator, top.denominator, top.value), (40, 160, Decimal("0.25")))
        self.assertEqual(result.rows[3].metrics["delivery_delay_rate"].value, 0)
        undefined = result.rows[-1].metrics["delivery_delay_rate"]
        self.assertEqual((undefined.value, undefined.denominator, undefined.reason), (None, 0, "zero_denominator"))

    def test_review_ratio_and_delta_use_the_evidenced_counts(self):
        current = evidence("delivery_and_reviews", ({
            "low_review_rate": 1 / 3, "valid_review_count": 3, "late_order_count": 0,
            "eligible_delivery_order_count": 1,
        },))
        previous = evidence("delivery_and_reviews", ({
            "low_review_rate": 2 / 3, "valid_review_count": 3, "late_order_count": 0,
            "eligible_delivery_order_count": 0,
        },), period="comparison")
        result = analyze(current, previous)
        low_review = result.analysis.rows[0].metrics["low_review_rate"]
        self.assertEqual((low_review.numerator, low_review.denominator, low_review.exact()), (1, 3, Fraction(1, 3)))
        changes = result.changes.groups[0].metrics
        self.assertEqual(changes["low_review_rate"].direction, "down")
        self.assertEqual(changes["low_review_rate"].delta, Decimal("-0.3333333333333333333333333333333333"))
        self.assertEqual(changes["delivery_delay_rate"].reason, "zero_denominator")
        self.assertIsNone(changes["delivery_delay_rate"].delta)

        no_reviews = analyze(evidence("delivery_and_reviews", ({"valid_review_count": None},))).analysis.rows[0]
        low_review = no_reviews.metrics["low_review_rate"]
        self.assertEqual((low_review.value, low_review.denominator, low_review.reason), (None, 0, "zero_denominator"))

    def test_sparse_months_keep_sample_counts_and_actual_coverage(self):
        dates = DateRange(start="2018-09-01", end="2018-11-01")
        effective = DateRange(start="2018-09-01", end="2018-10-18")
        previous_dates = DateRange(start="2018-07-01", end="2018-09-01")
        current = evidence("monthly_trends", (
            {"metric_time__month": datetime(2018, 10, 1), "order_count": 4, "payment_amount": Decimal("589.67")},
            {"metric_time__month": datetime(2018, 9, 1), "order_count": 16, "payment_amount": Decimal("4439.54")},
        ), dates=dates, coverage=DataCoverage(effective, dates, effective, True))
        previous = evidence("monthly_trends", (
            {"metric_time__month": datetime(2018, 7, 1), "order_count": 6292},
        ), period="comparison", dates=previous_dates)
        result = analyze(current, previous)
        self.assertEqual(result.analysis.evidence_id, "E001")
        self.assertEqual(result.comparison.evidence_id, "E006")
        self.assertEqual([row.group for row in result.analysis.rows], [(date(2018, 9, 1),), (date(2018, 10, 1),)])
        self.assertEqual([row.metrics["order_count"].value for row in result.analysis.rows], [16, 4])
        self.assertEqual(result.analysis.rows[1].month_coverage, DateRange(start="2018-10-01", end="2018-10-18"))
        self.assertIsNone(result.analysis.rows[0].metrics["delivered_item_amount"].value)
        self.assertEqual(result.comparison.date_range, previous_dates)
        self.assertEqual(result.changes.reason, "partial_coverage")
        self.assertEqual(result.changes.groups, ())

    def test_compares_by_relative_month_without_imputing_missing_samples(self):
        current = evidence("monthly_trends", (
            {"metric_time__month": datetime(2018, 4, 1), "order_count": 10, "payment_amount": Decimal("12.19")},
            {"metric_time__month": datetime(2018, 5, 1), "order_count": 20},
        ), dates=DateRange(start="2018-04-01", end="2018-06-01"))
        previous = evidence("monthly_trends", (
            {"metric_time__month": datetime(2018, 1, 1), "order_count": 10, "payment_amount": Decimal("10.06")},
        ), period="comparison", dates=DateRange(start="2018-01-01", end="2018-03-01"))
        result = analyze(current, previous)
        self.assertIsNone(result.changes.reason)
        first, missing = result.changes.groups
        self.assertEqual((first.analysis_group, first.comparison_group), ((date(2018, 4, 1),), (date(2018, 1, 1),)))
        self.assertEqual(first.metrics["order_count"].direction, "unchanged")
        self.assertEqual(first.metrics["payment_amount"].delta, Decimal("2.13"))
        self.assertEqual(first.metrics["payment_amount"].direction, "up")
        self.assertIsNone(missing.comparison_group)
        self.assertEqual(missing.metrics["order_count"].reason, "missing_sample")
        self.assertIsNone(missing.metrics["order_count"].delta)

    def test_incomparable_windows_preserve_reason_and_dates(self):
        current = evidence("key_metrics", ({"order_count": 5},))
        dates = DateRange(start="2017-07-01", end="2018-01-01")
        shorter = DateRange(start="2017-10-01", end="2018-01-01")
        cases = {
            "no_coverage": evidence("key_metrics", (), period="comparison", dates=dates, status="empty",
                                    coverage=DataCoverage(DEFAULT_DATES, dates, None, True)),
            "no_samples": evidence("key_metrics", (), period="comparison", dates=dates, status="empty"),
            "query_timeout": evidence("key_metrics", (), period="comparison", dates=dates, status="timeout"),
            "different_duration": evidence("key_metrics", ({"order_count": 2},), period="comparison", dates=shorter),
        }
        for reason, previous in cases.items():
            with self.subTest(reason=reason):
                result = analyze(current, previous)
                self.assertEqual(result.changes.reason, reason)
                self.assertEqual(result.changes.groups, ())
                self.assertEqual(result.comparison.date_range, previous.result.query.date_range)
        self.assertIsNone(analyze(current).changes)
