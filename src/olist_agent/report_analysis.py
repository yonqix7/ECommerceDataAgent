"""Calculate rankings, ratios and period changes from registered query evidence."""

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
from typing import Literal

from olist_agent.query_executor import RATIO_INPUTS, DataCoverage, QueryStatus, Scalar
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.report_spec import ReportSection
from olist_agent.semantic_query import DateRange


_MONTH = "metric_time__month"
GroupKey = tuple[Scalar, ...]
ValueReason = Literal["missing_value", "zero_denominator"]
WindowReason = Literal["query_timeout", "no_coverage", "partial_coverage", "no_samples", "different_duration"]
ChangeReason = ValueReason | Literal["missing_sample", "different_duration"]


@dataclass(frozen=True)
class MetricValue:
    value: int | Decimal | None
    numerator: int | None = None
    denominator: int | None = None
    reason: ValueReason | None = None

    def exact(self) -> Fraction | None:
        if self.value is None:
            return None
        if self.numerator is not None and self.denominator:
            return Fraction(self.numerator, self.denominator)
        return Fraction(self.value)


@dataclass(frozen=True)
class ReportRow:
    group: GroupKey
    metrics: dict[str, MetricValue]
    rank: int | None = None
    month_coverage: DateRange | None = None


@dataclass(frozen=True)
class PeriodAnalysis:
    evidence_id: str
    date_range: DateRange
    coverage: DataCoverage | None
    status: QueryStatus
    rows: tuple[ReportRow, ...]


@dataclass(frozen=True)
class MetricChange:
    """The change in the metric's native unit, including fractions for rate changes."""

    delta: Decimal | None = None
    direction: Literal["up", "down", "unchanged"] | None = None
    reason: ChangeReason | None = None


@dataclass(frozen=True)
class GroupComparison:
    analysis_group: GroupKey | None
    comparison_group: GroupKey | None
    metrics: dict[str, MetricChange]


@dataclass(frozen=True)
class PeriodComparison:
    reason: WindowReason | None = None
    groups: tuple[GroupComparison, ...] = ()


@dataclass(frozen=True)
class SectionAnalysis:
    section: ReportSection
    analysis: PeriodAnalysis
    comparison: PeriodAnalysis | None
    changes: PeriodComparison | None


def format_metric_value(value: int | Decimal, unit: str | None) -> str:
    """Format report and chart values with the same units and rounding."""
    with localcontext(Context(prec=40, rounding=ROUND_HALF_UP)):
        if unit == "比例":
            return f"{value * 100:,.2f}%"
        if unit == "百分点":
            return f"{value * 100:,.2f} 个百分点"
        if unit in ("BRL", "星"):
            return f"{value:,.2f} {unit}"
        return f"{value:,}" + (f" {unit}" if unit else "")


def analyze_report_evidence(evidence: ReportEvidenceSet) -> tuple[SectionAnalysis, ...]:
    """Produce report-ready results while retaining the dates and IDs of their evidence."""
    entries = {(entry.section_id, entry.period): entry for entry in evidence.entries}
    sections = []
    for section in evidence.template.sections:
        if not section.metrics:
            continue
        analysis = _analyze_period(section, entries[section.section_id, "analysis"])
        comparison_entry = entries.get((section.section_id, "comparison"))
        comparison = _analyze_period(section, comparison_entry) if comparison_entry is not None else None
        changes = _compare_periods(section, analysis, comparison) if comparison is not None else None
        sections.append(SectionAnalysis(section, analysis, comparison, changes))
    return tuple(sections)


def _analyze_period(section: ReportSection, entry: ReportEvidence) -> PeriodAnalysis:
    result = entry.result
    date_range = result.query.date_range
    if date_range is None:
        raise ValueError(f"报告证据「{entry.evidence_id}」缺少分析区间。")
    monthly = section.group_by == (_MONTH,)
    rows = []
    for source in result.rows:
        group = tuple(source[name] for name in section.group_by)
        month_coverage = None
        if monthly and result.coverage is not None and result.coverage.effective is not None:
            month = group[0]
            if isinstance(month, datetime):
                month = month.date()
            if isinstance(month, date):
                group = (month,)
                month_coverage = _month_coverage(month, result.coverage.effective)
        metrics = {metric: _metric_value(metric, source) for metric in section.metrics}
        rows.append(ReportRow(group, metrics, month_coverage=month_coverage))
    return PeriodAnalysis(entry.evidence_id, date_range, result.coverage, result.status, _sort_rows(rows, section.rank_by))


def _metric_value(metric: str, row: dict[str, Scalar]) -> MetricValue:
    source_value = row.get(metric)
    value = Decimal(str(source_value)) if isinstance(source_value, float) else source_value
    value = value if isinstance(value, (int, Decimal)) else None
    inputs = RATIO_INPUTS.get(metric)
    if inputs is None:
        return MetricValue(value, reason="missing_value" if value is None else None)

    count = row.get(inputs[-1])
    denominator = count if isinstance(count, int) else None
    count = row.get(inputs[0]) if len(inputs) == 2 else None
    numerator = count if isinstance(count, int) else None
    if metric == "low_review_rate":
        # The semantic metric averages a 0/1 flag. Recover its integer sum using the sample count.
        denominator = denominator if denominator is not None else 0
        numerator = round(Fraction(value) * denominator) if value is not None else (0 if denominator == 0 else None)
    if denominator == 0:
        return MetricValue(None, numerator, denominator, "zero_denominator")
    if numerator is None or denominator is None:
        return MetricValue(None, numerator, denominator, "missing_value")
    return MetricValue(_decimal(Fraction(numerator, denominator)), numerator, denominator)


def _decimal(value: Fraction) -> Decimal:
    with localcontext(Context(prec=34)):
        return Decimal(value.numerator) / Decimal(value.denominator)


def _group_order(group: GroupKey) -> tuple:
    return tuple((value is None, value) for value in group)


def _sort_rows(rows: list[ReportRow], rank_by: str | None) -> tuple[ReportRow, ...]:
    ordered = sorted(rows, key=lambda row: _group_order(row.group))
    if rank_by is None:
        return tuple(ordered)

    ranked = [(row.metrics[rank_by].exact(), row) for row in ordered]
    ranked.sort(key=lambda item: (item[0] is None, -(item[0] or 0)))
    previous, rank = None, None
    result = []
    for index, (value, row) in enumerate(ranked, start=1):
        if value is None:
            result.append(row)
            continue
        if value != previous:
            previous, rank = value, index
        result.append(replace(row, rank=rank))
    return tuple(result)


def _month_coverage(month: date, effective: DateRange) -> DateRange:
    end = effective.end
    if _month_index(end) > _month_index(month):
        end = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    return DateRange(start=max(month, effective.start), end=end)


def _month_index(day: date) -> int:
    return day.year * 12 + day.month


def _same_duration(first: DateRange, second: DateRange) -> bool:
    if all(boundary.day == 1 for boundary in (first.start, first.end, second.start, second.end)):
        return _month_index(first.end) - _month_index(first.start) == _month_index(second.end) - _month_index(second.start)
    return first.end - first.start == second.end - second.start


def _window_reason(current: PeriodAnalysis, previous: PeriodAnalysis) -> WindowReason | None:
    if "timeout" in (current.status, previous.status):
        return "query_timeout"
    coverage = (current.coverage, previous.coverage)
    if any(item is None or item.effective is None for item in coverage):
        return "no_coverage"
    if any(item is not None and item.is_partial for item in coverage):
        return "partial_coverage"
    if not current.rows or not previous.rows:
        return "no_samples"
    if not _same_duration(current.date_range, previous.date_range):
        return "different_duration"
    return None


def _comparison_groups(period: PeriodAnalysis, monthly: bool) -> dict[GroupKey, ReportRow]:
    if not monthly:
        return {row.group: row for row in period.rows}
    start_month = _month_index(period.date_range.start)
    return {
        (_month_index(row.group[0]) - start_month,): row
        for row in period.rows if isinstance(row.group[0], date)
    }


def _compare_periods(section: ReportSection, current: PeriodAnalysis, previous: PeriodAnalysis) -> PeriodComparison:
    reason = _window_reason(current, previous)
    if reason is not None:
        return PeriodComparison(reason=reason)

    monthly = section.group_by == (_MONTH,)
    left = _comparison_groups(current, monthly)
    right = _comparison_groups(previous, monthly)
    groups = []
    for key in sorted(left.keys() | right.keys(), key=_group_order):
        analysis_row, comparison_row = left.get(key), right.get(key)
        groups.append(_compare_group(section, analysis_row, comparison_row))
    return PeriodComparison(groups=tuple(groups))


def _compare_group(section: ReportSection, current: ReportRow | None, previous: ReportRow | None) -> GroupComparison:
    if current is None or previous is None:
        changes = dict.fromkeys(section.metrics, MetricChange(reason="missing_sample"))
    elif current.month_coverage and previous.month_coverage and not _same_duration(
        current.month_coverage, previous.month_coverage
    ):
        changes = dict.fromkeys(section.metrics, MetricChange(reason="different_duration"))
    else:
        changes = {metric: _metric_change(current.metrics[metric], previous.metrics[metric]) for metric in section.metrics}
    return GroupComparison(
        current.group if current is not None else None,
        previous.group if previous is not None else None,
        changes,
    )


def _metric_change(current: MetricValue, previous: MetricValue) -> MetricChange:
    left, right = current.exact(), previous.exact()
    if left is None or right is None:
        return MetricChange(reason=current.reason or previous.reason or "missing_value")
    change = left - right
    direction = "up" if change > 0 else "down" if change < 0 else "unchanged"
    return MetricChange(_decimal(change), direction)
