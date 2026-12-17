import json
import unittest
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb
from docx import Document
from fastapi.testclient import TestClient

from olist_agent.api import create_app
from olist_agent.config import RuntimeConfig
from olist_agent.model_adapter import ModelAdapter, ModelAdapterError
from olist_agent.report_api import DOCX_MEDIA_TYPE
from olist_agent.report_evidence import collect_report_evidence
from olist_agent.report_graph import ReportGraph
from olist_agent.report_jobs import ReportJobStore
from olist_agent.report_worker import ReportWorker
from olist_agent.snapshots import publish_snapshot
from test_report_graph import _select_claims


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = PROJECT_ROOT / "archive"
HALF_YEAR = {"start": "2018-01-01", "end": "2018-07-01"}
SPARSE_PERIOD = {"start": "2018-09-01", "end": "2018-11-01"}
SPARSE_COVERAGE = {"start": "2018-09-01", "end": "2018-10-18"}
HALF_YEAR_PARAMETERS = {"date_start": HALF_YEAR["start"], "date_end": HALF_YEAR["end"]}
STATE = "customer__customer_state"
RATE = "delivery_delay_rate"
NUMERATOR = "late_order_count"
DENOMINATOR = "eligible_delivery_order_count"
_ANALYTICS_INTENT = '{"intent":"analytics"}'


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = PROJECT_ROOT / ".olist"
        scratch.mkdir(exist_ok=True)
        temporary = TemporaryDirectory(prefix="e2e-", dir=scratch)
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name)
        cls.snapshot_dir = cls.root / "snapshots"
        cls.snapshot = publish_snapshot(ARCHIVE, PROJECT_ROOT / "warehouse", cls.snapshot_dir)

    def setUp(self):
        state = Path(self.enterContext(TemporaryDirectory(prefix="state-", dir=self.root)))
        self.config = RuntimeConfig(
            model_endpoint="http://127.0.0.1:1/v1", model_name="test", model_api_key="test",
            snapshot_dir=self.snapshot_dir, checkpoint_db_path=state / "chat.sqlite",
            jobs_db_path=state / "jobs.sqlite", report_output_dir=state / "reports",
        )
        self.versions = {"data_version": self.snapshot.data_version, "semantic_version": self.snapshot.semantic_version}

    def test_ask_and_downloaded_report_reconcile_with_csv_after_retry(self):
        with duckdb.connect() as source:
            late, eligible = source.execute("""
                select countif(o.order_delivered_customer_date::date > o.order_estimated_delivery_date::date),
                       count(*)
                from read_csv(?, all_varchar = true) o
                join read_csv(?, all_varchar = true) c using (customer_id)
                where c.customer_state = 'AL' and o.order_status = 'delivered'
                  and o.order_delivered_customer_date is not null
                  and o.order_estimated_delivery_date is not null
                  and o.order_purchase_timestamp::date >= ?::date
                  and o.order_purchase_timestamp::date < ?::date
            """, [str(ARCHIVE / "olist_orders_dataset.csv"), str(ARCHIVE / "olist_customers_dataset.csv"),
                  HALF_YEAR["start"], HALF_YEAR["end"]]).fetchone()
        self.assertEqual((late, eligible), (40, 160))
        expected = {STATE: "AL", RATE: late / eligible, NUMERATOR: late, DENOMINATOR: eligible}
        rate_text = f"{expected[RATE]:.2%}"
        self.assertEqual(rate_text, "25.00%")

        planner = Mock(spec=ModelAdapter)
        planner.complete_json.side_effect = [
            _ANALYTICS_INTENT,
            json.dumps({"query": {
                "metrics": ["配送延迟率"], "group_by": ["客户州"], "date_range": HALF_YEAR,
                "order_by": [{"field": "配送延迟率", "direction": "desc"}], "limit": 1,
            }}),
            _ANALYTICS_INTENT,
            json.dumps({"query": {"metrics": ["订单量"], "group_by": ["月份"], "date_range": SPARSE_PERIOD}}),
        ]
        with TestClient(create_app(self.config, model=planner)) as client:
            chat = client.post("/chat", json={"question": "2018 年上半年哪个州的配送延迟率最高？"})
            self.assertEqual(chat.status_code, 200, chat.text)
            answer = chat.json()
            self.assertEqual(answer["status"], "ok")
            self.assertEqual(answer["result"]["rows"], [expected])
            for fragment in ("AL 位列首位", rate_text, "40 笔延迟订单", "160 笔有效配送订单"):
                self.assertIn(fragment, answer["text"])
            self._assert_query_basis(answer["result"])

            response = client.post("/chat", json={"question": "2018 年 9 月和 10 月每月有多少笔订单？"})
            self.assertEqual(response.status_code, 200, response.text)
            trend = response.json()
            self.assertEqual(trend["status"], "ok")
            self.assertIn("实际数据覆盖区间为 [2018-09-01, 2018-10-18)", trend["text"])
            self._assert_sparse_coverage(trend["result"])
            monthly_counts = {
                datetime.fromisoformat(row["metric_time__month"]).date().isoformat(): row["order_count"]
                for row in trend["result"]["rows"]
            }
            self.assertEqual(monthly_counts, {"2018-09-01": 16, "2018-10-01": 4})

            request = {"template_id": "business_overview", "date_range": HALF_YEAR, "comparison_range": SPARSE_PERIOD}
            headers = {"Idempotency-Key": "h1-reconciliation"}
            response = client.post("/reports", json=request, headers=headers)
            self.assertEqual(response.status_code, 202, response.text)
            accepted = response.json()
            self.assertEqual(accepted["versions"], {**self.versions, "template_version": "1.0.0"})

            drafter = Mock(spec=ModelAdapter)
            drafter.complete_json.side_effect = ModelAdapterError(
                "model_unavailable", "model_connection_failed", "模型暂时不可用。", retryable=True,
            )
            with patch("olist_agent.report_graph.collect_report_evidence", wraps=collect_report_evidence) as collect:
                self._worker(drafter).run_once()
                queued = client.get(accepted["status_url"]).json()
                self.assertEqual((queued["status"], queued["attempt_count"], queued["download_url"]), ("queued", 1, None))
                replay = client.post("/reports", json=request, headers=headers)
                self.assertEqual(replay.status_code, 202, replay.text)
                self.assertEqual(replay.json(), queued)
                drafter.complete_json.side_effect = _select_claims
                completed = self._worker(drafter).run_once()
                collect.assert_called_once()

            succeeded = client.get(accepted["status_url"]).json()
            self.assertEqual((succeeded["status"], succeeded["attempt_count"]), ("succeeded", 2), succeeded)
            self.assertEqual(succeeded["report_id"], accepted["report_id"])
            self.assertEqual(succeeded["versions"], accepted["versions"])
            download = client.get(succeeded["download_url"])
            self.assertEqual(download.status_code, 200)
            self.assertEqual(download.headers["content-type"], DOCX_MEDIA_TYPE)
            self.assertEqual(download.content, completed.artifact_path.read_bytes())
            self.assertEqual(list(self.config.report_output_dir.rglob("*.docx")), [completed.artifact_path])
            self._assert_report(download.content, completed.artifact_path.with_name("evidence.json"), expected)

    def test_chat_can_resume_after_application_recreation(self):
        planner = Mock(spec=ModelAdapter)
        planner.complete_json.side_effect = [
            _ANALYTICS_INTENT, json.dumps({"query": {"metrics": ["销售额"], "date_range": HALF_YEAR}}),
        ]
        with TestClient(create_app(self.config, model=planner)) as client:
            response = client.post("/chat", json={"question": "2018 年上半年销售额"})
            self.assertEqual(response.status_code, 200, response.text)
            pending = response.json()
            self.assertEqual(pending["status"], "needs_clarification")
            self.assertEqual({item["name"] for item in pending["candidates"]}, {"payment_amount", "delivered_item_amount"})

        restarted_model = Mock(spec=ModelAdapter)
        with TestClient(create_app(self.config, model=restarted_model)) as client:
            response = client.post(f"/chat/{pending['thread_id']}/resume", json={"choice": "payment_amount"})
            self.assertEqual(response.status_code, 200, response.text)
            answer = response.json()
            self.assertEqual((answer["status"], answer["thread_id"]), ("ok", pending["thread_id"]))
            self.assertEqual(answer["result"]["query"]["metrics"], ["payment_amount"])
            self.assertGreater(Decimal(answer["result"]["rows"][0]["payment_amount"]), 0)
            self._assert_query_basis(answer["result"])
        restarted_model.complete_json.assert_not_called()

    def _worker(self, model):
        store = ReportJobStore(self.config.jobs_db_path, self.snapshot_dir)
        return ReportWorker(store, ReportGraph(model, self.snapshot_dir), self.config.report_output_dir)

    def _assert_query_basis(self, result):
        self.assertEqual(result["query"]["date_range"], HALF_YEAR)
        self.assertEqual(result["parameters"], HALF_YEAR_PARAMETERS)
        self.assertTrue(result["sql"].strip())
        self.assertEqual({name: result[name] for name in self.versions}, self.versions)

    def _assert_sparse_coverage(self, result):
        coverage = result["coverage"]
        self.assertTrue(coverage["is_partial"])
        self.assertEqual(coverage["requested"], SPARSE_PERIOD)
        self.assertEqual(coverage["effective"], SPARSE_COVERAGE)

    def _assert_report(self, content, evidence_path, expected):
        entries = json.loads(evidence_path.read_text(encoding="utf-8"))["entries"]
        regional_evidence = {entry["period"]: entry for entry in entries if entry["section_id"] == "regional_structure"}
        regional = regional_evidence["analysis"]
        comparison = regional_evidence["comparison"]
        result = regional["result"]
        self._assert_query_basis(result)
        self._assert_sparse_coverage(comparison["result"])
        al, = (row for row in result["rows"] if row[STATE] == "AL")
        self.assertEqual({key: al[key] for key in expected}, expected)

        document = Document(BytesIO(content))
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        evidence_ref = f"[{regional['evidence_id']}]"
        comparison_ref = f"[{regional['evidence_id']}, {comparison['evidence_id']}]"
        self.assertTrue(any(
            "AL 的配送延迟率为 25.00%（40/160），在本期分组中排名第 1" in text and evidence_ref in text
            for text in paragraphs
        ))
        self.assertTrue(any(
            "无法比较，至少一期数据覆盖不完整" in text and "实际覆盖 2018-09-01 至 2018-10-18" in text
            and comparison_ref in text for text in paragraphs
        ))
        appendix, = (row for row in document.tables[0].rows if row.cells[0].text == regional["evidence_id"])
        self.assertIn("州结构", appendix.cells[1].text)
        self.assertIn(result["query_id"], appendix.cells[2].text)
        self.assertIn("配送延迟率", appendix.cells[2].text)
