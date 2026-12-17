import hashlib
import json
import os
import shutil
import subprocess
import sysconfig
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from olist_agent.import_csv import import_csvs
from olist_agent.query_executor import DuckDBQueryExecutor
from olist_agent.snapshots import Snapshot


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_DIR = PROJECT_ROOT / "archive"
WAREHOUSE_DIR = PROJECT_ROOT / "warehouse"
DBT_EXECUTABLE = Path(sysconfig.get_path("scripts")) / ("dbt.exe" if os.name == "nt" else "dbt")
MF_EXECUTABLE = DBT_EXECUTABLE.with_name("mf.exe" if os.name == "nt" else "mf")


class DbtBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # dbt-duckdb treats '#' in the Windows sandbox temp path as a URI fragment.
        scratch_dir = PROJECT_ROOT / ".olist"
        scratch_dir.mkdir(exist_ok=True)
        temp = TemporaryDirectory(prefix="dbt-build-", dir=scratch_dir)
        cls.addClassCleanup(temp.cleanup)
        cls.build_dir = Path(temp.name)
        cls.raw_database = cls.build_dir / "raw.duckdb"
        import_csvs(ARCHIVE_DIR, cls.raw_database)

    def test_archive_builds_and_order_metrics_compile(self):
        warehouse_database = self.build_dir / "archive" / "warehouse.duckdb"
        result = self.build(self.raw_database, warehouse_database)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        compiled = self.compile_metrics(
            warehouse_database,
            "order_count,buyer_count,eligible_delivery_order_count,late_order_count,delivery_delay_rate",
            "customer__customer_state,metric_time__month",
        )
        self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)

        with duckdb.connect(str(warehouse_database), read_only=True) as connection:
            for table, expected in (
                ("fct_orders", 99_441),
                ("fct_order_items", 112_650),
                ("fct_payments", 103_886),
                ("fct_order_reviews", 98_673),
            ):
                with self.subTest(table=table):
                    count = connection.execute(f"select count(*) from analytics.{table}").fetchone()[0]
                    self.assertEqual(count, expected)

            rows = connection.execute(f"""
                select order_count, buyer_count, eligible_delivery_order_count,
                       late_order_count, delivery_delay_rate
                from ({compiled.stdout}) as order_metrics
                where customer__customer_state = 'SP'
                    and metric_time__month in (date '2018-06-01', date '2018-10-01')
                order by metric_time__month
            """).fetchall()
            self.assertEqual(rows, [(2_773, 2_757, 2_735, 20, 20 / 2_735), (2, 2, 0, 0, None)])

        self.check_item_payment_and_review_metrics(warehouse_database)

        manifest = warehouse_database.with_name("semantic_manifest.json")
        shutil.copyfile(warehouse_database.parent / "target" / manifest.name, manifest)
        with warehouse_database.open("rb") as database_file, manifest.open("rb") as manifest_file:
            snapshot = Snapshot(
                warehouse_database.parent,
                hashlib.file_digest(database_file, "sha256").hexdigest(),
                hashlib.file_digest(manifest_file, "sha256").hexdigest(),
            )
        self.check_csv_metric_reconciliation(DuckDBQueryExecutor(snapshot))

    def check_item_payment_and_review_metrics(self, warehouse_database: Path):
        common_dimensions = "customer__customer_state,metric_time__month"
        for metrics, dimensions, condition, expected in (
            (
                "delivered_item_amount,delivered_freight_amount",
                f"{common_dimensions},product__product_category_name,seller__seller_state",
                "product__product_category_name = 'beleza_saude' and seller__seller_state = 'SP'",
                (Decimal("23650.21"), Decimal("3202.38")),
            ),
            (
                "payment_amount",
                f"{common_dimensions},payment__payment_type,payment__payment_installments,order__order_status",
                """payment__payment_type = 'credit_card' and payment__payment_installments = 1
                    and order__order_status = 'canceled'""",
                (Decimal("289.05"),),
            ),
            (
                "average_review_score,low_review_rate,valid_review_count",
                common_dimensions,
                "true",
                (11_898 / 2_766, 293 / 2_766, 2_766),
            ),
        ):
            with self.subTest(metrics=metrics):
                compiled = self.compile_metrics(warehouse_database, metrics, dimensions)
                self.assertEqual(compiled.returncode, 0, compiled.stdout + compiled.stderr)
                with duckdb.connect(str(warehouse_database), read_only=True) as connection:
                    rows = connection.execute(f"""
                        select {metrics}
                        from ({compiled.stdout}) as metric_results
                        where customer__customer_state = 'SP'
                            and metric_time__month = date '2018-06-01'
                            and ({condition})
                    """).fetchall()
                self.assertEqual(rows, [expected])

        category = "product__product_category_name"
        rejected = self.compile_metrics(warehouse_database, "payment_amount", category)
        self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
        self.assertIn(category, rejected.stdout + rejected.stderr)

    def check_csv_metric_reconciliation(self, executor: DuckDBQueryExecutor) -> None:
        period = {"start": "2018-01-01", "end": "2018-07-01"}
        with duckdb.connect() as reference:
            reference.execute("""
                create table csv_orders as
                select order_id, customer_id, order_status,
                    cast(order_purchase_timestamp as date) as purchase_date,
                    cast(order_delivered_customer_date as date) as delivered_day,
                    cast(order_estimated_delivery_date as date) as estimated_day
                from read_csv(?, header = true, all_varchar = true)
            """, [str(ARCHIVE_DIR / "olist_orders_dataset.csv")])
            counts = reference.execute("""
                select (select count(*) from csv_orders),
                    countif(delivered_day > estimated_day), count(*)
                from csv_orders
                where purchase_date >= date '2018-01-01' and purchase_date < date '2018-07-01'
                    and order_status = 'delivered' and delivered_day is not null and estimated_day is not null
            """).fetchone()
            self.assertEqual(counts, (99_441, 3_477, 40_270))
            order_count, late_count, eligible_count = counts

            orders = executor.execute({"metrics": ["order_count"]})
            self.assertEqual(orders.status, "ok")
            self.assertEqual(orders.rows, ({"order_count": order_count},))

            delivery = executor.execute({"metrics": ["delivery_delay_rate"], "date_range": period})
            self.assertEqual(delivery.status, "ok")
            self.assertEqual(delivery.rows, ({
                "late_order_count": late_count,
                "eligible_delivery_order_count": eligible_count,
                "delivery_delay_rate": late_count / eligible_count,
            },))

            reference.execute("""
                create table csv_customers as
                select customer_id, customer_state
                from read_csv(?, header = true, all_varchar = true)
            """, [str(ARCHIVE_DIR / "olist_customers_dataset.csv")])
            for dimensions in (("customer__customer_state",), ("customer__customer_state", "metric_time__month")):
                with self.subTest(dimensions=dimensions):
                    self.check_csv_amounts(reference, executor, dimensions)

    def check_csv_amounts(
        self, reference: duckdb.DuckDBPyConnection, executor: DuckDBQueryExecutor, dimensions: tuple[str, ...]
    ) -> None:
        keys = "c.customer_state"
        if "metric_time__month" in dimensions:
            keys += ", date_trunc('month', cast(o.purchase_date as timestamp))"
        item_rows = reference.execute(f"""
            select {keys}, sum(cast(i.price as decimal(18, 2))), sum(cast(i.freight_value as decimal(18, 2)))
            from read_csv(?, header = true, all_varchar = true) as i
            join csv_orders as o using (order_id)
            join csv_customers as c using (customer_id)
            where o.order_status = 'delivered'
            group by all
        """, [str(ARCHIVE_DIR / "olist_order_items_dataset.csv")]).fetchall()
        payment_rows = reference.execute(f"""
            select {keys}, sum(cast(p.payment_value as decimal(18, 2)))
            from read_csv(?, header = true, all_varchar = true) as p
            join csv_orders as o using (order_id)
            join csv_customers as c using (customer_id)
            group by all
        """, [str(ARCHIVE_DIR / "olist_order_payments_dataset.csv")]).fetchall()
        key_count = len(dimensions)
        reference_by_metric = {
            "delivered_item_amount": {row[:key_count]: row[key_count] for row in item_rows},
            "delivered_freight_amount": {row[:key_count]: row[key_count + 1] for row in item_rows},
            "payment_amount": {row[:key_count]: row[key_count] for row in payment_rows},
        }
        single_results = {}
        for metric, expected in reference_by_metric.items():
            result = executor.execute({"metrics": [metric], "group_by": dimensions})
            self.assertEqual(result.status, "ok", metric)
            amounts = {tuple(row[key] for key in dimensions): row[metric] for row in result.rows}
            self.assertEqual(len(amounts), len(result.rows), metric)
            self.assertEqual(amounts, expected, metric)
            single_results[metric] = amounts

        metrics = tuple(reference_by_metric)
        combined = executor.execute({"metrics": metrics, "group_by": dimensions})
        self.assertEqual(combined.status, "ok")
        amounts_by_group = {
            tuple(row[key] for key in dimensions): tuple(row[metric] for metric in metrics)
            for row in combined.rows
        }
        groups = set().union(*(amounts.keys() for amounts in single_results.values()))
        expected = {key: tuple(single_results[metric].get(key) for metric in metrics) for key in groups}
        self.assertEqual(len(amounts_by_group), len(combined.rows))
        self.assertEqual(amounts_by_group, expected)

    def test_duplicate_order_key_fails_dbt_build(self):
        duplicate_database = self.build_dir / "duplicate_raw.duckdb"
        shutil.copyfile(self.raw_database, duplicate_database)
        with duckdb.connect(str(duplicate_database)) as connection:
            order_id = connection.execute("select min(order_id) from raw.orders").fetchone()[0]
            self.assertIsNotNone(order_id)
            connection.execute(
                "insert into raw.orders select * from raw.orders where order_id = ?",
                [order_id],
            )

        warehouse_database = self.build_dir / "duplicate" / "warehouse.duckdb"
        result = self.build(duplicate_database, warehouse_database)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)

        result_path = warehouse_database.parent / "target" / "run_results.json"
        build_results = json.loads(result_path.read_text(encoding="utf-8"))["results"]
        unique_test = "test.olist_warehouse.source_unique_olist_raw_orders_order_id."
        failures = [
            (entry["status"], entry["failures"])
            for entry in build_results
            if entry["unique_id"].startswith(unique_test)
        ]
        self.assertEqual(failures, [("fail", 1)], output)

        with duckdb.connect(str(warehouse_database), read_only=True) as connection:
            duplicate_keys = connection.execute("""
                select unique_field, n_records
                from analytics_dbt_test__audit.source_unique_olist_raw_orders_order_id
            """).fetchall()
            self.assertEqual(duplicate_keys, [(order_id, 2)])

    def build(self, raw_database: Path, warehouse_database: Path) -> subprocess.CompletedProcess[str]:
        build_dir = warehouse_database.parent
        # MetricFlow reads target/semantic_manifest.json relative to the dbt project.
        shutil.copytree(WAREHOUSE_DIR, build_dir, ignore=shutil.ignore_patterns("target", "logs"))
        return self.run_cli(
            [str(DBT_EXECUTABLE), "build", "--no-use-colors"], raw_database, warehouse_database
        )

    def compile_metrics(
        self, warehouse_database: Path, metrics: str, group_by: str
    ) -> subprocess.CompletedProcess[str]:
        return self.run_cli(
            [str(MF_EXECUTABLE), "query", "--explain", "--quiet", "--metrics", metrics, "--group-by", group_by],
            self.raw_database,
            warehouse_database,
        )

    def run_cli(
        self, command: list[str], raw_database: Path, warehouse_database: Path
    ) -> subprocess.CompletedProcess[str]:
        build_dir = warehouse_database.parent
        return subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            env={
                **os.environ,
                "OLIST_RAW_DATABASE": str(raw_database),
                "OLIST_WAREHOUSE_DATABASE": str(warehouse_database),
                "DBT_PROJECT_DIR": str(build_dir),
                "DBT_PROFILES_DIR": str(build_dir),
                "DBT_LOG_PATH": str(build_dir / "logs"),
                "DBT_TARGET_PATH": str(build_dir / "target"),
                "PYTHONIOENCODING": "utf-8",
            },
            capture_output=True,
            encoding="utf-8",
        )
