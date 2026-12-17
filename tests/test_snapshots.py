import hashlib
import json
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import duckdb

from olist_agent import snapshots
from olist_agent.metricflow_compiler import MetricFlowCompiler
from olist_agent.query_executor import DuckDBQueryExecutor, connect_read_only_snapshot
from olist_agent.report_analysis import analyze_report_evidence
from olist_agent.report_evidence import ReportEvidenceError, collect_report_evidence, plan_report_queries
from olist_agent.report_spec import ReportSpec
from test_import_csv import CSV_CONTENTS


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        # Keep DuckDB files out of Windows sandbox temp paths containing '#'.
        scratch = PROJECT_ROOT / ".olist"
        scratch.mkdir(exist_ok=True)
        temp = TemporaryDirectory(prefix="snapshot-test-", dir=scratch)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source_dir = self.root / "sources"
        self.source_dir.mkdir()
        for filename, contents in CSV_CONTENTS.items():
            (self.source_dir / filename).write_text(contents, encoding="utf-8", newline="")
        with (self.source_dir / "olist_geolocation_dataset.csv").open("a", encoding="utf-8", newline="") as stream:
            stream.write("01001,-23.55,-46.63,Sao Paulo,SP\n00120,-23.55,-46.63,Sao Paulo,SP\n")
        self.project = self.root / "warehouse"
        shutil.copytree(PROJECT_ROOT / "warehouse", self.project, ignore=shutil.ignore_patterns("target", "logs"))
        self.snapshot_dir = self.root / "published"

    def test_pinned_pair_remains_queryable_during_switch(self):
        old = snapshots.publish_snapshot(self.source_dir, self.project, self.snapshot_dir)
        self.assertEqual(snapshots.load_current_snapshot(self.snapshot_dir), old)
        self.assert_snapshot_versions(old)
        old_compiler = MetricFlowCompiler(old)
        request = {"metrics": ["order_count"]}
        old_sql = old_compiler.compile(request).sql
        report_plan = plan_report_queries(ReportSpec.model_validate({
            "template_id": "business_overview",
            "date_range": {"start": "2018-01-01", "end": "2018-07-01"},
            "comparison_range": {"start": "2017-01-01", "end": "2017-07-01"},
            "customer_states": ["SP"],
        }))

        orders_file = self.source_dir / "olist_orders_dataset.csv"
        original_orders = CSV_CONTENTS[orders_file.name]
        orders_file.write_text(original_orders + original_orders.splitlines(keepends=True)[1], encoding="utf-8")
        with self.assertRaisesRegex(snapshots.SnapshotError, "source_unique_olist_raw_orders_order_id"):
            snapshots.publish_snapshot(self.source_dir, self.project, self.snapshot_dir)
        self.assertEqual(snapshots.load_current_snapshot(self.snapshot_dir), old)
        self.assertEqual(list((self.snapshot_dir / "versions").iterdir()), [old.directory])

        orders_file.write_text(
            original_orders + "new,customer,delivered,2018-01-02 01:02:03,,,,\n"
            "canceled,customer,canceled,2018-01-02 01:02:03,,,,\n",
            encoding="utf-8",
        )
        order_metrics = self.project / "models" / "facts" / "fct_orders.yml"
        order_metrics.write_text(order_metrics.read_text(encoding="utf-8").replace(
            "        expr: order_id\n",
            "        expr: case when order_status = 'delivered' then order_id end\n",
            1,
        ), encoding="utf-8")

        ready_to_switch = Event()
        release_switch = Event()
        replace_current = snapshots._replace_current

        def pause_before_switch(source: Path, destination: Path):
            ready_to_switch.set()
            if not release_switch.wait(timeout=30):
                raise TimeoutError("Snapshot test did not release the switch")
            replace_current(source, destination)

        execute_query = DuckDBQueryExecutor.execute

        with connect_read_only_snapshot(old) as old_reader:
            self.assertEqual(old_reader.execute(old_sql).fetchall(), [(1,)])
            with ThreadPoolExecutor(max_workers=1) as executor, patch.object(
                snapshots, "_replace_current", side_effect=pause_before_switch
            ):
                publishing = executor.submit(snapshots.publish_snapshot, self.source_dir, self.project, self.snapshot_dir)
                try:
                    if not ready_to_switch.wait(timeout=45):
                        publishing.result(timeout=5)
                        self.fail("Snapshot publication never reached the switch")
                    pinned = snapshots.load_current_snapshot(self.snapshot_dir)
                    self.assertEqual(pinned, old)
                    self.assertEqual(old_reader.execute(old_sql).fetchall(), [(1,)])

                    def switch_after_first_query(executor, query, **options):
                        result = execute_query(executor, query, **options)
                        if not release_switch.is_set():
                            self.assertEqual(snapshots.load_current_snapshot(self.snapshot_dir), old)
                            release_switch.set()
                            published = publishing.result(timeout=10)
                            self.assertEqual(snapshots.load_current_snapshot(self.snapshot_dir), published)
                        return result

                    with patch.object(DuckDBQueryExecutor, "execute", autospec=True, side_effect=switch_after_first_query):
                        evidence = collect_report_evidence(report_plan, pinned)
                finally:
                    release_switch.set()
                new = publishing.result(timeout=10)
            self.assertEqual(old_reader.execute(old_sql).fetchall(), [(1,)])

        self.assertNotEqual(old.data_version, new.data_version)
        self.assertNotEqual(old.semantic_version, new.semantic_version)
        self.assert_snapshot_versions(new)
        self.assert_snapshot_versions(old)
        self.assert_formatted_json(self.snapshot_dir / "current.json")
        self.assertEqual(snapshots.load_current_snapshot(self.snapshot_dir), new)
        self.assertEqual(snapshots.load_snapshot(self.snapshot_dir, old.data_version, old.semantic_version), old)
        with duckdb.connect(str(new.database_path), read_only=True) as connection:
            new_sql = MetricFlowCompiler(new).compile(request).sql
            self.assertEqual(connection.execute(new_sql).fetchall(), [(2,)])
            self.assertEqual(connection.execute(old_sql).fetchall(), [(3,)])
        with duckdb.connect(str(old.database_path), read_only=True) as connection:
            self.assertEqual(connection.execute(old_compiler.compile(request).sql).fetchall(), [(1,)])

        self.assertEqual((evidence.data_version, evidence.semantic_version), (old.data_version, old.semantic_version))
        self.assertEqual(evidence.template.template_version, report_plan.template.template_version)
        self.assertEqual(len(evidence.entries), 10)
        self.assertEqual(len({entry.result.query_id for entry in evidence.entries}), 10)
        for entry, item in zip(evidence.entries, report_plan.queries, strict=True):
            self.assertEqual((entry.evidence_id, entry.section_id, entry.period), (item.evidence_id, item.section_id, item.period))
            self.assertEqual(entry.result.query.date_range, item.query.date_range)
            self.assertEqual((entry.result.data_version, entry.result.semantic_version), (old.data_version, old.semantic_version))

        regional = evidence.entries[2]
        self.assertEqual(regional.result.rows[0]["order_count"], 1)
        self.assertEqual(evidence.entries[3].result.rows[0]["delivered_item_amount_sample_count"], 1)
        comparison_regional = evidence.entries[7]
        self.assertEqual(comparison_regional.result.status, "empty")
        self.assertIsNone(comparison_regional.result.coverage.effective)
        regional_analysis = next(
            item for item in analyze_report_evidence(evidence) if item.section.section_id == "regional_structure"
        )
        self.assertEqual(regional_analysis.analysis.rows[0].metrics["delivery_delay_rate"].reason, "zero_denominator")
        self.assertEqual(regional_analysis.changes.reason, "no_coverage")

        first_result = evidence.entries[0].result
        for version_field in ("data_version", "semantic_version"):
            with self.subTest(version_field=version_field):
                mismatched = replace(first_result, **{version_field: getattr(new, version_field)})
                with patch.object(DuckDBQueryExecutor, "execute", side_effect=[first_result, mismatched]):
                    with self.assertRaisesRegex(ReportEvidenceError, "版本.*快照不一致") as caught:
                        collect_report_evidence(report_plan, old)
                self.assertEqual(caught.exception.evidence_id, "E002")

    def assert_snapshot_versions(self, snapshot: snapshots.Snapshot):
        metadata = self.assert_formatted_json(snapshot.directory / "snapshot.json")
        self.assert_formatted_json(snapshot.semantic_manifest_path)
        for key, path in (
            ("data_version", snapshot.database_path), ("semantic_version", snapshot.semantic_manifest_path)
        ):
            with path.open("rb") as stream:
                self.assertEqual(hashlib.file_digest(stream, "sha256").hexdigest(), metadata[key])
            self.assertEqual(metadata[key], getattr(snapshot, key))
        self.assertEqual(len(metadata["source_files"]), 9)

    def assert_formatted_json(self, path: Path):
        text = path.read_bytes().decode("utf-8")
        contents = json.loads(text)
        self.assertEqual(text, json.dumps(contents, ensure_ascii=False, indent=2) + "\n")
        return contents
