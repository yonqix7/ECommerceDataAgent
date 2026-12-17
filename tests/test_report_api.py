import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from docx import Document
from fastapi.testclient import TestClient

from olist_agent.api import create_app
from olist_agent.config import RuntimeConfig
from olist_agent.model_adapter import ModelAdapter
from olist_agent.report_graph import ReportGraph
from olist_agent.report_jobs import ReportJobStore
from olist_agent.report_worker import ReportWorker
from test_report_graph import _evidence, _REQUEST, _select_claims
from test_report_worker import _publish_test_snapshot


_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class ReportApiTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory(prefix=".report-api-test-", dir=Path.cwd())))
        self.config = RuntimeConfig(
            model_endpoint="http://127.0.0.1:1/v1", model_name="test", model_api_key="test",
            snapshot_dir=root / "snapshots", checkpoint_db_path=root / "checkpoints.sqlite",
            jobs_db_path=root / "jobs.sqlite", report_output_dir=root / "reports",
        )
        _publish_test_snapshot(self.config.snapshot_dir, "a" * 64, "b" * 64)
        self.model = Mock(spec=ModelAdapter)
        self.model.complete_json.side_effect = _select_claims
        self.client = self.enterContext(TestClient(create_app(self.config, model=self.model)))

    def test_submit_returns_202_and_download_returns_the_corresponding_worker_output(self):
        accepted = self.client.post("/reports", json=_REQUEST, headers={"Idempotency-Key": "overview"})
        self.assertEqual(accepted.status_code, 202)
        reply = accepted.json()
        report_id = reply["report_id"]
        status_url = f"/reports/{report_id}"
        download_url = f"{status_url}/download"
        self.assertEqual(accepted.headers["Location"], status_url)
        self.assertEqual((reply["status"], reply["status_url"], reply["download_url"]), ("queued", status_url, None))
        self.assertEqual(reply["versions"], {"data_version": "a" * 64, "semantic_version": "b" * 64, "template_version": "1.0.0"})
        self.assertEqual(self.client.get(status_url).json(), reply)
        pending = self.client.get(download_url)
        self.assertEqual((pending.status_code, pending.json()["code"]), (409, "report_not_ready"))
        self.model.complete_json.assert_not_called()

        store = ReportJobStore(self.config.jobs_db_path, self.config.snapshot_dir)
        worker = ReportWorker(store, ReportGraph(self.model, self.config.snapshot_dir), self.config.report_output_dir)
        with patch("olist_agent.report_graph.collect_report_evidence", side_effect=_evidence):
            completed = worker.run_once()
        self.assertEqual(completed.report_id, report_id)
        status = self.client.get(status_url)
        self.assertEqual(status.status_code, 200)
        self.assertEqual((status.json()["status"], status.json()["stage"], status.json()["download_url"]), (
            "succeeded", "publish", download_url,
        ))
        self.assertEqual(status.json()["versions"], reply["versions"])

        download = self.client.get(download_url)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.headers["Content-Type"], _DOCX)
        self.assertEqual(download.headers["Content-Disposition"], f'attachment; filename="olist-report-{report_id}.docx"')
        self.assertEqual(download.content, completed.artifact_path.read_bytes())
        document = Document(BytesIO(download.content))
        self.assertEqual(len(document.inline_shapes), 3)
        self.assertTrue(any("25.00%（40/160）" in paragraph.text for paragraph in document.paragraphs))

        completed.artifact_path.unlink()
        missing = self.client.get(download_url)
        self.assertEqual((missing.status_code, missing.json()["code"]), (404, "report_artifact_unavailable"))

    def test_idempotent_replay_reuses_the_status_url_and_conflict_returns_409(self):
        headers = {"Idempotency-Key": "overview"}
        original = self.client.post("/reports", json=_REQUEST, headers=headers)
        replay = self.client.post("/reports", json={**_REQUEST, "comparison_range": None}, headers=headers)
        self.assertEqual((original.status_code, replay.status_code), (202, 202))
        self.assertEqual(replay.json(), original.json())
        self.assertEqual(replay.headers["Location"], original.headers["Location"])
        conflict = self.client.post("/reports", json={**_REQUEST, "customer_states": ["SP"]}, headers=headers)
        self.assertEqual((conflict.status_code, conflict.json()["code"]), (409, "idempotency_conflict"))

    def test_invalid_requests_and_unknown_jobs_have_distinct_http_statuses(self):
        missing_key = self.client.post("/reports", json=_REQUEST)
        self.assertEqual(missing_key.status_code, 422)
        self.assertEqual(missing_key.json()["detail"][0]["loc"], ["header", "Idempotency-Key"])
        invalid = self.client.post("/reports", json={**_REQUEST, "customer_states": ["ZZ"]}, headers={
            "Idempotency-Key": "overview",
        })
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["detail"][0]["loc"], ["body", "customer_states", 0])
        for url in ("/reports/unknown", "/reports/unknown/download"):
            with self.subTest(url=url):
                missing_job = self.client.get(url)
                self.assertEqual((missing_job.status_code, missing_job.json()["code"]), (404, "report_not_found"))

    def test_running_and_failed_status_expose_stage_and_failure_details(self):
        accepted = self.client.post("/reports", json=_REQUEST, headers={"Idempotency-Key": "overview"}).json()
        store = ReportJobStore(self.config.jobs_db_path, self.config.snapshot_dir)
        lease = store.claim(lease_seconds=30)
        store.record_stage(lease, "evidence")
        running = self.client.get(accepted["status_url"]).json()
        self.assertEqual((running["status"], running["stage"], running["attempt_count"]), ("running", "evidence", 1))

        store.finish_failure(lease, "evidence", code="missing_required_evidence", message="缺少必需证据 E002。")
        status = self.client.get(accepted["status_url"])
        self.assertEqual(status.status_code, 200)
        failed = status.json()
        self.assertEqual((failed["status"], failed["stage"], failed["error_code"], failed["error_message"]), (
            "failed", "evidence", "missing_required_evidence", "缺少必需证据 E002。",
        ))
        self.assertIsNone(failed["download_url"])
        download = self.client.get(f"{accepted['status_url']}/download")
        self.assertEqual((download.status_code, download.json()["code"]), (409, "report_failed"))

    def test_snapshot_and_jobs_database_failures_have_distinct_codes(self):
        missing_snapshot = replace(self.config, snapshot_dir=self.config.snapshot_dir / "missing")
        bad_database = replace(self.config, jobs_db_path=self.config.snapshot_dir)
        for config, code in ((missing_snapshot, "snapshot_unavailable"), (bad_database, "report_store_unavailable")):
            with self.subTest(code=code), TestClient(create_app(config, model=self.model)) as client:
                response = client.post("/reports", json=_REQUEST, headers={"Idempotency-Key": "overview"})
                self.assertEqual((response.status_code, response.json()["code"]), (503, code))

    def test_openapi_describes_the_submission_header_and_binary_download(self):
        endpoints = self.client.get("/openapi.json").json()["paths"]
        submit = endpoints["/reports"]["post"]
        self.assertEqual((submit["parameters"][0]["name"], submit["parameters"][0]["required"]), ("Idempotency-Key", True))
        self.assertIn("Location", submit["responses"]["202"]["headers"])
        download = endpoints["/reports/{report_id}/download"]["get"]["responses"]
        self.assertEqual(download["200"]["content"][_DOCX]["schema"]["format"], "binary")
