import hashlib
import json
import multiprocessing
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import Mock, patch

from docx import Document

from olist_agent.model_adapter import ModelAdapter, ModelAdapterError
from olist_agent.report_graph import ReportGraph
from olist_agent.report_jobs import ReportJobStore, ReportLeaseLost
from olist_agent.report_worker import ReportWorker
from test_report_graph import _evidence, _REQUEST, _select_claims


def _publish_test_snapshot(directory, data_version, semantic_version):
    versions = {"data_version": data_version, "semantic_version": semantic_version}
    pair = hashlib.sha256(f"{data_version}:{semantic_version}".encode("ascii")).hexdigest()
    snapshot = directory / "versions" / pair
    snapshot.mkdir(parents=True)
    (snapshot / "warehouse.duckdb").touch()
    (snapshot / "semantic_manifest.json").touch()
    (snapshot / "snapshot.json").write_text(json.dumps(versions), encoding="utf-8")
    (directory / "current.json").write_text(json.dumps(versions), encoding="utf-8")


def _exit_before_render(root):
    store = ReportJobStore(root / "jobs.sqlite", root / "snapshots", clock=lambda: 100)
    model = Mock(spec=ModelAdapter)
    model.complete_json.side_effect = _select_claims
    worker = ReportWorker(store, ReportGraph(model, root / "snapshots"), root / "reports", lease_seconds=10)
    with patch("olist_agent.report_graph.collect_report_evidence", side_effect=_evidence), patch(
        "olist_agent.report_graph.render_report_charts", side_effect=lambda evidence: os._exit(23),
    ):
        worker.run_once()


class ReportWorkerTests(unittest.TestCase):
    def setUp(self):
        # Keep the versioned snapshot paths within Windows' path length limit.
        self.root = Path(self.enterContext(TemporaryDirectory(prefix=".worker-test-", dir=Path.cwd())))
        self.snapshot_dir = self.root / "snapshots"
        self.output = self.root / "reports"
        self.now = 100
        _publish_test_snapshot(self.snapshot_dir, "a" * 64, "b" * 64)
        self.store = ReportJobStore(self.root / "jobs.sqlite", self.snapshot_dir, clock=lambda: self.now)
        self.original = self.store.submit(_REQUEST, idempotency_key="overview")
        self.report_id = self.original.report_id
        self.model = Mock(spec=ModelAdapter)
        self.model.complete_json.side_effect = _select_claims
        self.graph = ReportGraph(self.model, self.snapshot_dir)
        self.worker = ReportWorker(self.store, self.graph, self.output, lease_seconds=10)

    def test_concurrent_claim_renewal_and_stale_lease_cannot_publish(self):
        barrier = Barrier(4, timeout=10)

        def claim():
            barrier.wait()
            return self.store.claim(lease_seconds=10)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(claim) for _ in range(4)]
            leases = [future.result() for future in futures]
        first, = (lease for lease in leases if lease is not None)

        self.now = 106
        self.store.renew(first, lease_seconds=10)
        self.now = 110
        self.assertIsNone(self.store.claim(lease_seconds=10))
        self.now = 116
        with self.assertRaises(ReportLeaseLost):
            self.store.renew(first, lease_seconds=10)
        second = self.store.claim(lease_seconds=10)
        self.assertEqual(second.job.report_id, first.job.report_id)
        self.assertEqual(second.job.attempt_count, 2)
        self.assertNotEqual(second.token, first.token)

        install = Mock()
        with self.assertRaises(ReportLeaseLost):
            self.store.publish(first, self.output / "report.docx", install=install)
        with self.assertRaises(ReportLeaseLost):
            self.store.record_stage(first, "render")
        with self.assertRaises(ReportLeaseLost):
            self.store.finish_failure(first, "render", code="expired", message="旧任务")
        with self.assertRaises(ReportLeaseLost):
            self.store.update_status(self.report_id, "running", stage="render")
        install.assert_not_called()
        self.assertEqual(self.store.get(self.report_id), second.job)

    def test_process_exit_before_render_recovers_original_id_version_and_evidence(self):
        process = multiprocessing.get_context("spawn").Process(target=_exit_before_render, args=(self.root,))
        process.start()
        try:
            process.join(25)
            self.assertEqual(process.exitcode, 23)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()

        interrupted = self.store.get(self.report_id)
        self.assertEqual((interrupted.status, interrupted.stage, interrupted.attempt_count), ("running", "render", 1))
        self.assertIsNone(self.store.get_artifact(self.report_id))
        self.assertIsNone(self.worker.run_once())

        _publish_test_snapshot(self.snapshot_dir, "c" * 64, "d" * 64)
        self.now = 110
        reopened = ReportJobStore(self.root / "jobs.sqlite", self.snapshot_dir, clock=lambda: self.now)
        worker = ReportWorker(reopened, self.graph, self.output, lease_seconds=10)
        with patch("olist_agent.report_graph.collect_report_evidence") as collect:
            result = worker.run_once()
        collect.assert_not_called()
        self.model.complete_json.assert_not_called()
        self.assertEqual((result.report_id, result.versions, result.status, result.attempt_count), (
            self.report_id, self.original.versions, "succeeded", 2,
        ))
        self.assertEqual(reopened.submit(_REQUEST, idempotency_key="overview"), result)
        self._assert_one_document(result)
        evidence = json.loads(result.artifact_path.with_name("evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence["entries"][3]["result"]["rows"][0]["delivered_item_amount"], "532.10")
        self.assertIsNone(worker.run_once())

    def test_valid_bundle_is_readopted_if_worker_exits_after_install_before_commit(self):
        publish = self.store.publish

        def interrupted_publish(lease, path, *, install):
            def install_then_exit():
                install()
                raise SystemExit(23)

            return publish(lease, path, install=install_then_exit)

        with patch("olist_agent.report_graph.collect_report_evidence", side_effect=_evidence), patch.object(
            self.store, "publish", side_effect=interrupted_publish,
        ), self.assertRaises(SystemExit):
            self.worker.run_once()
        docx = self.output / self.report_id / "report.docx"
        self.assertTrue(docx.is_file())
        self.assertIsNone(self.store.get_artifact(self.report_id))
        before = docx.read_bytes()

        self.now = 110
        with patch.object(self.graph, "invoke") as invoke:
            recovered = self.worker.run_once()
        invoke.assert_not_called()
        self.assertEqual(docx.read_bytes(), before)
        self.assertEqual(recovered.versions, self.original.versions)
        self._assert_one_document(recovered)

    def test_retryable_draft_failure_reuses_verified_queries(self):
        def retry_once(*, instructions, prompt):
            if self.model.complete_json.call_count == 1:
                raise ModelAdapterError("model_unavailable", "temporary", "模型暂时不可用。", retryable=True)
            return _select_claims(instructions=instructions, prompt=prompt)

        self.model.complete_json.side_effect = retry_once
        with patch("olist_agent.report_graph.collect_report_evidence", side_effect=_evidence) as collect:
            queued = self.worker.run_once()
            recovered = self.worker.run_once()
        self.assertEqual((queued.status, queued.attempt_count), ("queued", 1))
        self.assertEqual((recovered.status, recovered.attempt_count), ("succeeded", 2))
        collect.assert_called_once()
        self._assert_one_document(recovered)

    def test_worker_renews_during_a_long_graph_stage(self):
        worker = ReportWorker(self.store, self.graph, self.output, lease_seconds=3)
        renewed = Event()
        renew = self.store.renew

        def mark_renewal(lease, *, lease_seconds):
            self.now = 102
            renew(lease, lease_seconds=lease_seconds)
            renewed.set()

        def wait_for_renewal(plan, snapshot):
            self.assertTrue(renewed.wait(timeout=5))
            self.now = 104
            self.assertIsNone(self.store.claim(lease_seconds=3))
            return _evidence(plan, snapshot)

        with patch.object(self.store, "renew", side_effect=mark_renewal), patch(
            "olist_agent.report_graph.collect_report_evidence", side_effect=wait_for_renewal,
        ):
            result = worker.run_once()
        self._assert_one_document(result)

    def _assert_one_document(self, job):
        self.assertEqual(job.status, "succeeded")
        path = self.store.get_artifact(job.report_id)
        self.assertEqual(path, job.artifact_path)
        self.assertEqual(list(self.output.rglob("*.docx")), [path])
        document = Document(path)
        self.assertEqual(len(document.inline_shapes), 3)
        text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        for version in (job.versions.data_version, job.versions.semantic_version, job.versions.template_version):
            self.assertIn(version, text)
        self.assertIn("25.00%（40/160）", text)
        with closing(sqlite3.connect(self.root / "jobs.sqlite")) as connection:
            count = connection.execute("SELECT count(*) FROM report_jobs WHERE artifact_path IS NOT NULL").fetchone()
        self.assertEqual(count, (1,))
