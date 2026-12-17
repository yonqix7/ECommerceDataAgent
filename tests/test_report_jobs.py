import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from pydantic import ValidationError

from olist_agent.report_jobs import IdempotencyConflict, ReportJobStore, _CREATE_JOBS
from olist_agent.report_spec import ReportSpec, ReportVersions
from olist_agent.snapshots import Snapshot, SnapshotError


_REQUEST = {
    "template_id": "business_overview",
    "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
    "customer_states": ["AL"],
}


class ReportJobStoreTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.db_path = directory / "state" / "jobs.sqlite"
        self.snapshot_dir = directory / "snapshots"
        self.store = ReportJobStore(self.db_path, self.snapshot_dir)
        self.current = self.enterContext(patch(
            "olist_agent.report_jobs.load_current_snapshot",
            return_value=Snapshot(self.snapshot_dir / "original", "data-v1", "semantic-v1"),
        ))

    def test_same_key_and_validated_request_reuse_original_job_after_reopening(self):
        original = self.store.submit(_REQUEST, idempotency_key="overview")
        self.current.return_value = Snapshot(self.snapshot_dir / "new", "data-v2", "semantic-v2")
        reopened = ReportJobStore(self.db_path, self.snapshot_dir)
        replay = reopened.submit({
            "customer_states": [" al "],
            "date_range": {"end": "2018-07-01", "start": "2018-01-01"},
            "template_id": "business_overview",
            "product_filters": {"categories": []},
            "comparison_range": None,
        }, idempotency_key="overview")

        self.current.assert_called_once_with(self.snapshot_dir)
        self.assertEqual(original, replay)
        self.assertEqual(reopened.get(replay.report_id), original)
        self.assertEqual(original.request, ReportSpec.model_validate(_REQUEST))
        self.assertEqual(original.versions, ReportVersions("data-v1", "semantic-v1", "1.0.0"))
        self.assertEqual((original.status, original.stage), ("queued", None))
        new = reopened.submit(_REQUEST, idempotency_key="new-overview")
        self.assertNotEqual(new.report_id, original.report_id)
        self.assertEqual(new.versions, ReportVersions("data-v2", "semantic-v2", "1.0.0"))

    def test_key_conflict_has_a_stable_code_and_preserves_original_job(self):
        original = self.store.submit(_REQUEST, idempotency_key="overview")
        self.current.side_effect = SnapshotError("no current snapshot")
        with self.assertRaisesRegex(IdempotencyConflict, "幂等键已用于不同的报告请求") as caught:
            self.store.submit({**_REQUEST, "customer_states": ["SP"]}, idempotency_key="overview")

        self.assertEqual(caught.exception.code, "idempotency_conflict")
        self.assertEqual(self.store.submit(_REQUEST, idempotency_key="overview"), original)
        self.current.assert_called_once()

    def test_concurrent_submissions_share_one_id(self):
        count = 6
        start = Barrier(count, timeout=10)

        def submit():
            store = ReportJobStore(self.db_path, self.snapshot_dir)
            start.wait()
            return store.submit(_REQUEST, idempotency_key="concurrent").report_id

        with ThreadPoolExecutor(max_workers=count) as pool:
            submissions = [pool.submit(submit) for _ in range(count)]
            report_ids = [submission.result() for submission in submissions]

        self.assertEqual(len(set(report_ids)), 1)
        self.current.assert_called_once()
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM report_jobs").fetchone(), (1,))

    def test_updates_survive_reopening_and_idempotent_replay(self):
        queued = self.store.submit(_REQUEST, idempotency_key="overview")
        report_id = queued.report_id
        running = self.store.update_status(report_id, "running", stage="plan")
        self.assertEqual((running.status, running.stage), ("running", "plan"))
        self.store.update_status(report_id, "running", stage="render")
        reopened = ReportJobStore(self.db_path, self.snapshot_dir)
        self.assertEqual(reopened.get(report_id).stage, "render")

        path = self.db_path.parent / "reports" / report_id / "report.docx"
        done = reopened.update_status(report_id, "succeeded", stage="validate_artifact", artifact_path=path)
        self.assertEqual((done.status, done.stage, done.artifact_path), ("succeeded", "validate_artifact", path))
        self.assertEqual(done.versions, queued.versions)
        self.assertEqual(self.store.submit(_REQUEST, idempotency_key="overview"), done)
        with self.assertRaisesRegex(ValueError, "succeeded 更新为 running"):
            self.store.update_status(report_id, "running", stage="plan")
        self.assertEqual(self.store.get(report_id), done)

    def test_failed_status_keeps_the_cause_and_requires_error_details(self):
        queued = self.store.submit(_REQUEST, idempotency_key="overview")
        report_id = queued.report_id
        with self.assertRaisesRegex(ValueError, "queued 更新为 failed"):
            self.store.update_status(report_id, "failed", stage="evidence", error_code="test", error_message="错误")
        running = self.store.update_status(report_id, "running", stage="evidence")
        with self.assertRaisesRegex(ValueError, "需要错误代码和原因"):
            self.store.update_status(report_id, "failed", stage="evidence")
        self.assertEqual(self.store.get(report_id), running)

        failed = self.store.update_status(
            report_id, "failed", stage="evidence", error_code="missing_required_evidence", error_message="缺少必需证据。",
        )
        self.assertEqual((failed.status, failed.stage), ("failed", "evidence"))
        self.assertEqual((failed.error_code, failed.error_message), ("missing_required_evidence", "缺少必需证据。"))
        self.assertIsNone(failed.artifact_path)
        self.assertEqual(self.store.submit(_REQUEST, idempotency_key="overview"), failed)

    def test_invalid_request_or_unavailable_snapshot_leaves_key_free(self):
        with self.assertRaises(ValidationError):
            self.store.submit({**_REQUEST, "customer_states": ["ZZ"]}, idempotency_key="overview")
        self.current.assert_not_called()
        self.current.side_effect = SnapshotError("no current snapshot")
        with self.assertRaises(SnapshotError):
            self.store.submit({**_REQUEST, "customer_states": ["SP"]}, idempotency_key="overview")

        self.current.side_effect = None
        self.assertEqual(self.store.submit(_REQUEST, idempotency_key="overview").status, "queued")

    def test_existing_database_gains_lease_columns_and_preserves_old_jobs(self):
        original = self.store.submit(_REQUEST, idempotency_key="overview")
        legacy_path = self.db_path.with_name("legacy.sqlite")
        with closing(sqlite3.connect(legacy_path)) as connection, connection:
            connection.execute(_CREATE_JOBS)
            connection.execute("ATTACH DATABASE ? AS current_jobs", (str(self.db_path),))
            columns = ", ".join(row[1] for row in connection.execute("PRAGMA main.table_info(report_jobs)"))
            connection.execute(f"INSERT INTO report_jobs SELECT {columns} FROM current_jobs.report_jobs")

        migrated = ReportJobStore(legacy_path, self.snapshot_dir)
        self.assertEqual(migrated.get(original.report_id), original)
        self.assertEqual(migrated.submit(_REQUEST, idempotency_key="overview"), original)
        lease = migrated.claim(lease_seconds=30)
        self.assertEqual(lease.job.report_id, original.report_id)
        self.assertEqual(lease.job.versions, original.versions)
        self.assertEqual(lease.job.attempt_count, 1)
