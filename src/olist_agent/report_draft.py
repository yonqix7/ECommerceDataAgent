"""Draft report sections from structured references and verify them against query evidence."""

import json
from dataclasses import dataclass
from typing import Annotated

from pydantic import Field

from olist_agent.metric_catalog import MetricInfo
from olist_agent.model_adapter import ModelAdapter, generate_structured_output
from olist_agent.report_analysis import (
    GroupKey, PeriodAnalysis, SectionAnalysis, analyze_report_evidence, format_metric_value,
)
from olist_agent.report_evidence import ReportEvidence, ReportEvidenceSet
from olist_agent.semantic_query import DateRange, QueryInput, QueryName


_SUMMARY = "summary"
_INSTRUCTIONS = """
你为 Olist 经营概览组织中文报告。按提示中给出的章节 ID 选择并排列最有代表性的结论引用。
每条引用只填写 evidence_id 和 finding_id，两者必须来自同一个候选条目。
有候选结论的分析章节各选至少一条。若提供摘要章节，从分析章节的候选中选取整体要点。
无需复述候选正文，也无需为无候选的章节撰写内容。程序会填充正文数字、单位、排名和比较方向。
""".strip()
_EXAMPLE = {"sections": [{"section_id": "regional_structure", "claims": [
    {"evidence_id": "E003", "finding_id": "value:1:delivery_delay_rate"},
]}]}
_WINDOW_REASONS = {
    "query_timeout": "查询超时",
    "no_coverage": "至少一期无数据覆盖",
    "partial_coverage": "至少一期数据覆盖不完整",
    "no_samples": "至少一期无匹配样本",
    "different_duration": "两期跨度不同",
}


class DraftClaim(QueryInput):
    evidence_id: QueryName
    finding_id: QueryName


class DraftSection(QueryInput):
    section_id: QueryName
    claims: Annotated[tuple[DraftClaim, ...], Field(min_length=1)]


class ReportDraft(QueryInput):
    sections: tuple[DraftSection, ...]


@dataclass(frozen=True)
class DraftedReport:
    draft: ReportDraft
    evidence_queries: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class VerifiedClaim:
    text: str
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True)
class VerifiedSection:
    section_id: str
    title: str
    claims: tuple[VerifiedClaim, ...]


class ReportDraftError(ValueError):
    """A draft or its evidence could not be verified."""

    def __init__(
        self, code: str, message: str, *, section_id: str | None = None,
        evidence_id: str | None = None, finding_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.section_id = section_id
        self.evidence_id = evidence_id
        self.finding_id = finding_id


@dataclass(frozen=True)
class _ReportSources:
    entries: dict[str, ReportEvidence]
    findings: dict[str, dict[str, VerifiedClaim]]
    notes: dict[str, tuple[VerifiedClaim, ...]]

    @property
    def evidence_queries(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted((key, entry.result.query_id) for key, entry in self.entries.items()))


def draft_report(model: ModelAdapter, evidence: ReportEvidenceSet) -> DraftedReport:
    """Ask the configured model to select and order report claims."""
    sources = _report_sources(evidence)
    sections = _draft_section_ids(sources, evidence)
    if not sections:
        return DraftedReport(ReportDraft(sections=()), sources.evidence_queries)
    prompt = json.dumps({
        "template": evidence.template.title,
        "sections": [
            {"section_id": section.section_id, "title": section.title}
            for section in evidence.template.sections if section.section_id in sections
        ],
        "evidence": [
            {
                "evidence_id": evidence_id,
                "section_id": sources.entries[evidence_id].section_id,
                "findings": {finding_id: claim.text for finding_id, claim in findings.items()},
            }
            for evidence_id, findings in sources.findings.items() if findings
        ],
    }, ensure_ascii=False)
    draft = generate_structured_output(model, ReportDraft, instructions=_INSTRUCTIONS, prompt=prompt, example=_EXAMPLE)
    return DraftedReport(draft, sources.evidence_queries)


def verify_report_draft(drafted: DraftedReport, evidence: ReportEvidenceSet) -> tuple[VerifiedSection, ...]:
    """Resolve every reference into program-generated text from the same evidence."""
    sources = _report_sources(evidence)
    if drafted.evidence_queries != sources.evidence_queries:
        raise ReportDraftError("wrong_draft_evidence", "草稿引用的查询与当前报告登记的证据不一致。")
    required = _draft_section_ids(sources, evidence)
    verified: dict[str, tuple[VerifiedClaim, ...]] = {}
    section_ids = {section.section_id for section in evidence.template.sections if section.metrics}
    if any(section.section_id == _SUMMARY for section in evidence.template.sections):
        section_ids.add(_SUMMARY)
    for section in drafted.draft.sections:
        section_id = section.section_id
        if section_id not in section_ids:
            raise ReportDraftError("invalid_section", f"未知撰稿章节「{section_id}」。", section_id=section_id)
        if section_id in verified:
            raise ReportDraftError("duplicate_section", f"章节「{section_id}」重复出现。", section_id=section_id)
        verified[section_id] = tuple(_verify_claim(sources, section_id, claim) for claim in section.claims)

    for section in evidence.template.sections:
        if section.section_id in required and section.section_id not in verified:
            raise ReportDraftError(
                "missing_section", f"章节「{section.section_id}」缺少结论引用。", section_id=section.section_id,
            )
    return tuple(
        VerifiedSection(
            section.section_id, section.title,
            verified.get(section.section_id, ()) + sources.notes.get(section.section_id, ()),
        )
        for section in evidence.template.sections if section.section_id in section_ids
    )


def _verify_claim(sources: _ReportSources, section_id: str, claim: DraftClaim) -> VerifiedClaim:
    entry = sources.entries.get(claim.evidence_id)
    fields = {"section_id": section_id, "evidence_id": claim.evidence_id, "finding_id": claim.finding_id}
    if entry is None:
        raise ReportDraftError("unknown_evidence", f"证据「{claim.evidence_id}」未登记。", **fields)
    if section_id != _SUMMARY and entry.section_id != section_id:
        raise ReportDraftError(
            "wrong_section", f"证据「{claim.evidence_id}」属于章节「{entry.section_id}」。", **fields,
        )
    finding = sources.findings[claim.evidence_id].get(claim.finding_id)
    if finding is None:
        raise ReportDraftError(
            "invalid_finding", f"证据「{claim.evidence_id}」没有可用结论「{claim.finding_id}」。", **fields,
        )
    return finding


def _draft_section_ids(sources: _ReportSources, evidence: ReportEvidenceSet) -> set[str]:
    sections = {sources.entries[key].section_id for key, findings in sources.findings.items() if findings}
    if sections and any(section.section_id == _SUMMARY for section in evidence.template.sections):
        sections.add(_SUMMARY)
    return sections


def _report_sources(evidence: ReportEvidenceSet) -> _ReportSources:
    entries = {}
    periods = set()
    versions = (evidence.data_version, evidence.semantic_version)
    for entry in evidence.entries:
        period = (entry.section_id, entry.period)
        if entry.evidence_id in entries or period in periods:
            raise ReportDraftError("duplicate_evidence", "报告证据重复登记。", evidence_id=entry.evidence_id)
        if (entry.result.data_version, entry.result.semantic_version) != versions:
            raise ReportDraftError("wrong_evidence_version", "证据版本与报告不一致。", evidence_id=entry.evidence_id)
        entries[entry.evidence_id] = entry
        periods.add(period)
    for section in evidence.template.sections:
        if section.metrics and (section.section_id, "analysis") not in periods:
            raise ReportDraftError("missing_evidence", "分析章节缺少查询证据。", section_id=section.section_id)

    findings: dict[str, dict[str, VerifiedClaim]] = {key: {} for key in entries}
    notes = {}
    for section in analyze_report_evidence(evidence):
        current = section.analysis
        previous = section.comparison
        current_metrics = {item.name: item for item in entries[current.evidence_id].result.metrics}
        findings[current.evidence_id].update(_value_findings(current, current_metrics, section.section.rank_by, "分析期"))
        if previous is not None:
            previous_metrics = {item.name: item for item in entries[previous.evidence_id].result.metrics}
            findings[previous.evidence_id].update(
                _value_findings(previous, previous_metrics, section.section.rank_by, "比较期")
            )
            findings[current.evidence_id].update(_change_findings(section, previous, current_metrics))
        notes[section.section.section_id] = _coverage_notes(section)
    return _ReportSources(entries, findings, notes)


def _value_findings(
    period: PeriodAnalysis, metrics: dict[str, MetricInfo], rank_by: str | None, period_label: str,
) -> dict[str, VerifiedClaim]:
    findings = {}
    for index, row in enumerate(period.rows, start=1):
        group = _group_label(row.group)
        subject = f"{group} 的" if group else ""
        for name, item in row.metrics.items():
            if item.value is None:
                continue
            metric = metrics[name]
            value = format_metric_value(item.value, metric.unit)
            if item.numerator is not None and item.denominator:
                value += f"（{item.numerator}/{item.denominator}）"
            rank = f"，在本期分组中排名第 {row.rank}" if name == rank_by and row.rank is not None else ""
            text = f"{period_label}内，{subject}{metric.label}为 {value}{rank}。"
            findings[f"value:{index}:{name}"] = VerifiedClaim(text, (period.evidence_id,))
    return findings


def _change_findings(
    section: SectionAnalysis, previous: PeriodAnalysis, metrics: dict[str, MetricInfo],
) -> dict[str, VerifiedClaim]:
    if section.changes is None:
        return {}
    findings = {}
    evidence_ids = (section.analysis.evidence_id, previous.evidence_id)
    for index, group in enumerate(section.changes.groups, start=1):
        label = _group_label(group.analysis_group)
        subject = f"{label} 的" if label else ""
        baseline = _group_label(group.comparison_group) if group.analysis_group != group.comparison_group else ""
        baseline_label = f"（{baseline}）" if baseline else ""
        for name, change in group.metrics.items():
            if change.delta is None:
                continue
            metric = metrics[name]
            if change.direction == "unchanged":
                movement = "持平"
            else:
                unit = "百分点" if metric.unit == "比例" else metric.unit
                magnitude = format_metric_value(change.delta.copy_abs(), unit)
                direction = "上升" if change.direction == "up" else "下降"
                movement = f"{direction} {magnitude}"
            text = f"分析期内，{subject}{metric.label}较比较期{baseline_label}{movement}。"
            findings[f"change:{index}:{name}"] = VerifiedClaim(text, evidence_ids)
    return findings


def _group_label(group: GroupKey | None) -> str:
    if not group:
        return ""
    return " / ".join(str(value) if value is not None else "未记录分组" for value in group)


def _range_text(date_range: DateRange) -> str:
    return f"{date_range.start} 至 {date_range.end}（不含截止日）"


def _coverage_text(period: PeriodAnalysis, label: str) -> str:
    requested = f"{label}为 {_range_text(period.date_range)}"
    effective = period.coverage.effective if period.coverage else None
    if effective is None:
        return f"{requested}，无已确认的数据覆盖"
    if effective != period.date_range:
        return f"{requested}，实际覆盖 {_range_text(effective)}"
    return f"{requested}，数据覆盖完整"


def _coverage_notes(section: SectionAnalysis) -> tuple[VerifiedClaim, ...]:
    current = section.analysis
    previous = section.comparison
    if previous is not None and section.changes is not None:
        dates = f"{_coverage_text(current, '分析期')}。{_coverage_text(previous, '比较期')}。"
        ids = (current.evidence_id, previous.evidence_id)
        if section.changes.reason is not None:
            return (VerifiedClaim(f"无法比较，{_WINDOW_REASONS[section.changes.reason]}。{dates}", ids),)
        if any(change.reason for group in section.changes.groups for change in group.metrics.values()):
            return (VerifiedClaim(f"部分分组或指标缺少可比数据。{dates}", ids),)
    if current.coverage is None or current.coverage.is_partial or current.status != "ok":
        note = {"timeout": "查询超时。", "empty": "未查询到匹配样本。"}.get(current.status, "")
        return (VerifiedClaim(f"{_coverage_text(current, '分析期')}。{note}", (current.evidence_id,)),)
    return ()
