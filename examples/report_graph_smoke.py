"""用 Olist 已发布快照验证 ReportGraph 生成 2018 年上半年经营概览。"""

import argparse
import json
import sys
from pathlib import Path

from docx import Document

from olist_agent.config import ConfigurationError, load_snapshot_dir
from olist_agent.model_adapter import FixedResponseModel
from olist_agent.report_docx import ReportDocumentError, validate_report_docx
from olist_agent.report_graph import ReportGraph, ReportSuccess
from olist_agent.report_spec import ReportSpec


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"
DEFAULT_OUTPUT = PROJECT_ROOT / ".olist" / "examples" / "report-graph-smoke.docx"
EXPECTED_EVIDENCE = ("E001", "E002", "E003", "E004", "E005")
CLAIMS = {
    "summary": (("E001", "value:1:order_count"), ("E005", "value:1:delivery_delay_rate")),
    "key_metrics": (("E001", "value:1:buyer_count"), ("E001", "value:1:payment_amount")),
    "monthly_trends": (("E002", "value:1:order_count"), ("E002", "value:6:order_count")),
    "regional_structure": (("E003", "value:1:delivery_delay_rate"),),
    "product_structure": (("E004", "value:1:delivered_item_amount"),),
    "delivery_and_reviews": (("E005", "value:1:average_review_score"), ("E005", "value:1:low_review_rate")),
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="DOCX 输出路径。")
    args = parser.parse_args()

    try:
        snapshot_dir = load_snapshot_dir(ENV_FILE)
    except ConfigurationError as error:
        print(f"FAIL 快照配置错误。{error}", file=sys.stderr)
        return 1

    # 固定撰稿选择，查询、核验和 DOCX 渲染均使用 ReportGraph 的正常流程。
    model = FixedResponseModel(json.dumps({"sections": [
        {
            "section_id": section_id,
            "claims": [{"evidence_id": evidence_id, "finding_id": finding_id} for evidence_id, finding_id in claims],
        }
        for section_id, claims in CLAIMS.items()
    ]}))
    request = ReportSpec.model_validate({
        "template_id": "business_overview",
        "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
    })
    result = ReportGraph(model, snapshot_dir).invoke(request)
    if not isinstance(result, ReportSuccess):
        print(f"FAIL {result.stage}（{result.code}）。{result.message}", file=sys.stderr)
        if result.code == "snapshot_unavailable":
            print("可运行 uv run --locked python -m olist_agent.snapshots 发布快照。", file=sys.stderr)
        return 1

    evidence_ids = tuple(entry.evidence_id for entry in result.evidence.entries)
    if evidence_ids != EXPECTED_EVIDENCE:
        print(f"FAIL 预期证据编号 {EXPECTED_EVIDENCE}，实际为 {evidence_ids}。", file=sys.stderr)
        return 1

    output = args.output.expanduser().resolve()
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(result.docx)
        validate_report_docx(output.read_bytes(), result.evidence, chart_count=3)
        if not any(
            "AL 的配送延迟率为 25.00%（40/160）" in paragraph.text and "[E003]" in paragraph.text
            for paragraph in Document(output).paragraphs
        ):
            raise ReportDocumentError("正文缺少 AL 州配送延迟率及证据 E003。")
    except (OSError, ReportDocumentError) as error:
        print(f"FAIL DOCX 导出或检查失败。{error}", file=sys.stderr)
        return 1

    print(f"PASS 报告包含摘要、结论、3 张图表及附录证据 {', '.join(evidence_ids)}。")
    print("AL 州配送延迟率为 40/160（25.00%），引用 E003。")
    print(f"DOCX {output}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
