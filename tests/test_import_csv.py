import hashlib
import subprocess
import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from olist_agent.import_csv import CsvImportError, import_csvs


CSV_CONTENTS = {
    "olist_customers_dataset.csv": (
        "customer_id,customer_unique_id,customer_zip_code_prefix,customer_city,customer_state\n"
        "customer,buyer,01001,São Paulo,SP\n"
    ),
    "olist_geolocation_dataset.csv": (
        "geolocation_zip_code_prefix,geolocation_lat,geolocation_lng,"
        "geolocation_city,geolocation_state\n"
        "01230,-23.55,-46.63,São Paulo,SP\n"
    ),
    "olist_order_items_dataset.csv": (
        "order_id,order_item_id,product_id,seller_id,shipping_limit_date,price,freight_value\n"
        "order,1,product,seller,2018-01-02 01:02:03,123456789.01,0.09\n"
    ),
    "olist_order_payments_dataset.csv": (
        "order_id,payment_sequential,payment_type,payment_installments,payment_value\n"
        "order,1,credit_card,1,123456789.10\n"
    ),
    "olist_order_reviews_dataset.csv": (
        "review_id,order_id,review_score,review_comment_title,review_comment_message,"
        "review_creation_date,review_answer_timestamp\r\n"
        'review,order,4,NULL,"line 1\r\nline ""2""",2018-01-03 00:00:00,2018-01-03 12:30:00\r\n'
        'review-2,order,5,"",,2018-01-04 00:00:00,2018-01-04 12:30:00\r\n'
    ),
    "olist_orders_dataset.csv": (
        "order_id,customer_id,order_status,order_purchase_timestamp,order_approved_at,"
        "order_delivered_carrier_date,order_delivered_customer_date,order_estimated_delivery_date\n"
        "order,customer,delivered,2018-01-01 01:02:03,,2018-01-02 04:05:06,,2018-01-04 00:00:00\n"
    ),
    "olist_products_dataset.csv": (
        "product_id,product_category_name,product_name_lenght,product_description_lenght,"
        "product_photos_qty,product_weight_g,product_length_cm,product_height_cm,product_width_cm\n"
        "product,,1,1.0,,4,,6,7\n"
    ),
    "olist_sellers_dataset.csv": (
        "seller_id,seller_zip_code_prefix,seller_city,seller_state\n"
        "seller,00120,São Paulo,SP\n"
    ),
    "product_category_name_translation.csv": (
        "product_category_name,product_category_name_english\n"
        "beleza_saude,health_beauty\n"
    ),
}


class CsvImportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source_dir = Path(temp.name) / "csv sources"
        self.source_dir.mkdir()
        self.database = Path(temp.name) / "build" / "olist_raw.duckdb"
        for filename, contents in CSV_CONTENTS.items():
            (self.source_dir / filename).write_text(contents, encoding="utf-8-sig", newline="")

    def test_cli_reimports_the_same_typed_rows_and_file_records(self):
        records = import_csvs(self.source_dir, self.database)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "olist_agent.import_csv",
                "--source-dir",
                str(self.source_dir),
                "--database",
                str(self.database),
            ],
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({record.filename for record in records}, set(CSV_CONTENTS))
        with duckdb.connect(str(self.database), read_only=True) as connection:
            self.assertEqual(
                connection.execute("SELECT * FROM raw.source_files ORDER BY filename").fetchall(),
                sorted(records),
            )
            for record in records:
                with self.subTest(filename=record.filename):
                    data = (self.source_dir / record.filename).read_bytes()
                    self.assertEqual(record.size_bytes, len(data))
                    self.assertEqual(record.sha256, hashlib.sha256(data).hexdigest())
                    expected_count = 2 if record.table_name == "order_reviews" else 1
                    self.assertEqual(record.row_count, expected_count)
                    count = connection.execute(
                        f'SELECT count(*) FROM raw."{record.table_name}"'
                    ).fetchone()[0]
                    self.assertEqual(count, expected_count)

            self.assertEqual(
                connection.execute("SELECT price, freight_value FROM raw.order_items").fetchone(),
                (Decimal("123456789.01"), Decimal("0.09")),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT payment_value, typeof(payment_value) FROM raw.order_payments"
                ).fetchone(),
                (Decimal("123456789.10"), "DECIMAL(18,2)"),
            )
            for table, column, prefix in (
                ("customers", "customer_zip_code_prefix", "01001"),
                ("geolocation", "geolocation_zip_code_prefix", "01230"),
                ("sellers", "seller_zip_code_prefix", "00120"),
            ):
                self.assertEqual(
                    connection.execute(f"SELECT {column} FROM raw.{table}").fetchone(),
                    (prefix,),
                )
            self.assertEqual(
                connection.execute(
                    "SELECT order_purchase_timestamp, order_approved_at, "
                    "order_delivered_customer_date FROM raw.orders"
                ).fetchone(),
                (datetime(2018, 1, 1, 1, 2, 3), None, None),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT product_category_name, product_description_lenght, "
                    "product_photos_qty FROM raw.products"
                ).fetchone(),
                (None, 1, None),
            )
            self.assertEqual(
                connection.execute(
                    "SELECT review_comment_title, review_comment_message "
                    "FROM raw.order_reviews ORDER BY review_id"
                ).fetchall(),
                [("NULL", 'line 1\r\nline "2"'), (None, None)],
            )

    def test_rejects_fractional_cents_and_rolls_back_the_batch(self):
        records = import_csvs(self.source_dir, self.database)
        customers = self.source_dir / "olist_customers_dataset.csv"
        customers.write_text(
            CSV_CONTENTS[customers.name].replace("São Paulo", "Recife"), encoding="utf-8"
        )
        payments = self.source_dir / "olist_order_payments_dataset.csv"
        payments.write_text(
            CSV_CONTENTS[payments.name].replace("123456789.10", "123456789.101"), encoding="utf-8"
        )

        with self.assertRaisesRegex(
            CsvImportError,
            r"olist_order_payments_dataset\.csv: .*Invalid DECIMAL\(18,2\) value in payment_value",
        ):
            import_csvs(self.source_dir, self.database)

        with duckdb.connect(str(self.database), read_only=True) as connection:
            self.assertEqual(
                connection.execute("SELECT * FROM raw.source_files ORDER BY filename").fetchall(),
                sorted(records),
            )
            self.assertEqual(
                connection.execute("SELECT customer_city FROM raw.customers").fetchone(),
                ("São Paulo",),
            )

    def test_missing_source_file_does_not_create_database(self):
        (self.source_dir / "olist_orders_dataset.csv").unlink()

        with self.assertRaisesRegex(
            CsvImportError, r"Missing CSV files .*olist_orders_dataset\.csv"
        ):
            import_csvs(self.source_dir, self.database)

        self.assertFalse(self.database.exists())


if __name__ == "__main__":
    unittest.main()
