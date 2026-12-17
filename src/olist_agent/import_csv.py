"""Load the nine Olist CSV files into typed DuckDB tables."""

import argparse
import csv
import hashlib
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

import duckdb


MONEY_TYPE = "DECIMAL(18,2)"
EXACT_NUMBER_PATTERNS = {
    "INTEGER": r"[+-]?[0-9]+([.]0+)?",
    MONEY_TYPE: r"[+-]?[0-9]+([.][0-9]{1,2})?",
}
CSV_COLUMNS = {
    "customers": {
        "customer_id": "VARCHAR",
        "customer_unique_id": "VARCHAR",
        "customer_zip_code_prefix": "VARCHAR",
        "customer_city": "VARCHAR",
        "customer_state": "VARCHAR",
    },
    "geolocation": {
        "geolocation_zip_code_prefix": "VARCHAR",
        "geolocation_lat": "DOUBLE",
        "geolocation_lng": "DOUBLE",
        "geolocation_city": "VARCHAR",
        "geolocation_state": "VARCHAR",
    },
    "order_items": {
        "order_id": "VARCHAR",
        "order_item_id": "INTEGER",
        "product_id": "VARCHAR",
        "seller_id": "VARCHAR",
        "shipping_limit_date": "TIMESTAMP",
        "price": MONEY_TYPE,
        "freight_value": MONEY_TYPE,
    },
    "order_payments": {
        "order_id": "VARCHAR",
        "payment_sequential": "INTEGER",
        "payment_type": "VARCHAR",
        "payment_installments": "INTEGER",
        "payment_value": MONEY_TYPE,
    },
    "order_reviews": {
        "review_id": "VARCHAR",
        "order_id": "VARCHAR",
        "review_score": "INTEGER",
        "review_comment_title": "VARCHAR",
        "review_comment_message": "VARCHAR",
        "review_creation_date": "TIMESTAMP",
        "review_answer_timestamp": "TIMESTAMP",
    },
    "orders": {
        "order_id": "VARCHAR",
        "customer_id": "VARCHAR",
        "order_status": "VARCHAR",
        "order_purchase_timestamp": "TIMESTAMP",
        "order_approved_at": "TIMESTAMP",
        "order_delivered_carrier_date": "TIMESTAMP",
        "order_delivered_customer_date": "TIMESTAMP",
        "order_estimated_delivery_date": "TIMESTAMP",
    },
    "products": {
        "product_id": "VARCHAR",
        "product_category_name": "VARCHAR",
        "product_name_lenght": "INTEGER",
        "product_description_lenght": "INTEGER",
        "product_photos_qty": "INTEGER",
        "product_weight_g": "INTEGER",
        "product_length_cm": "INTEGER",
        "product_height_cm": "INTEGER",
        "product_width_cm": "INTEGER",
    },
    "sellers": {
        "seller_id": "VARCHAR",
        "seller_zip_code_prefix": "VARCHAR",
        "seller_city": "VARCHAR",
        "seller_state": "VARCHAR",
    },
    "product_category_name_translation": {
        "product_category_name": "VARCHAR",
        "product_category_name_english": "VARCHAR",
    },
}


class CsvImportError(ValueError):
    """An Olist batch could not be imported."""


class ImportedFile(NamedTuple):
    filename: str
    table_name: str
    size_bytes: int
    sha256: str
    row_count: int


def import_csvs(source_dir: str | Path, database_path: str | Path) -> list[ImportedFile]:
    """Replace the raw tables and their file records in a single transaction."""
    source_dir = Path(source_dir).expanduser().resolve()
    database_path = Path(database_path).expanduser().resolve()
    source_files = {
        table: source_dir / (
            "product_category_name_translation.csv"
            if table == "product_category_name_translation"
            else f"olist_{table}_dataset.csv"
        )
        for table in CSV_COLUMNS
    }
    missing = [path.name for path in source_files.values() if not path.is_file()]
    if missing:
        raise CsvImportError(f"Missing CSV files in {source_dir}: {', '.join(missing)}")
    if any(database_path == path.resolve() for path in source_files.values()):
        raise CsvImportError(f"Database path points to a source CSV: {database_path}")

    try:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="olist-import-") as temp, duckdb.connect(
            str(database_path)
        ) as connection:
            connection.execute("BEGIN TRANSACTION")
            connection.execute("CREATE SCHEMA IF NOT EXISTS raw")
            connection.execute("SET schema = 'raw'")
            records = [
                _load_file(connection, table, path, Path(temp) / path.name)
                for table, path in source_files.items()
            ]
            connection.execute(
                """
                CREATE OR REPLACE TABLE source_files (
                    filename VARCHAR PRIMARY KEY,
                    table_name VARCHAR NOT NULL,
                    size_bytes BIGINT NOT NULL,
                    sha256 VARCHAR NOT NULL,
                    row_count BIGINT NOT NULL
                )
                """
            )
            connection.executemany("INSERT INTO source_files VALUES (?, ?, ?, ?, ?)", records)
            connection.execute("COMMIT")
    except (duckdb.Error, OSError) as error:
        raise CsvImportError(f"Cannot build {database_path}: {error}") from error

    return records


def _load_file(
    connection: duckdb.DuckDBPyConnection, table: str, source: Path, local_copy: Path
) -> ImportedFile:
    columns = CSV_COLUMNS[table]
    try:
        # Hash and load the same bytes even if the original is subsequently edited.
        shutil.copyfile(source, local_copy)
        with local_copy.open("rb") as stream:
            sha256 = hashlib.file_digest(stream, "sha256").hexdigest()

        with local_copy.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            header = next(reader, None)
            if header != list(columns):
                raise CsvImportError(
                    f"{source}: expected header {', '.join(columns)}, found {header!r}"
                )
            source_row_count = sum(1 for row in reader if row)

        read_types = columns.copy()
        expressions = []
        for name, data_type in columns.items():
            column = f'"{name}"'
            pattern = EXACT_NUMBER_PATTERNS.get(data_type)
            if pattern is None:
                expressions.append(column)
                continue

            # DuckDB can round numeric casts. Validate the CSV text before casting.
            read_types[name] = "VARCHAR"
            expressions.append(
                f"CASE WHEN {column} IS NULL OR regexp_full_match({column}, '{pattern}') "
                f"THEN CAST({column} AS {data_type}) "
                f"ELSE error('Invalid {data_type} value in {name}') END AS {column}"
            )

        connection.execute(
            f"""
            CREATE OR REPLACE TABLE "{table}" AS
            SELECT {", ".join(expressions)}
            FROM read_csv(
                ?, columns = ?, auto_detect = false, header = true,
                delim = ',', quote = '"', escape = '"', strict_mode = true,
                nullstr = '', allow_quoted_nulls = true, ignore_errors = false
            )
            """,
            [str(local_copy), read_types],
        )
        row_count = connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        if row_count != source_row_count:
            raise CsvImportError(
                f"{source}: found {source_row_count} CSV records, imported {row_count}"
            )
        return ImportedFile(source.name, table, local_copy.stat().st_size, sha256, row_count)
    except (csv.Error, UnicodeError, duckdb.Error, OSError) as error:
        raise CsvImportError(f"{source}: {error}") from error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path("archive"),
        help="directory containing the nine CSV files (default: %(default)s)",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=Path(".olist/olist_raw.duckdb"),
        help="output DuckDB file (default: %(default)s)",
    )
    args = parser.parse_args()
    try:
        records = import_csvs(args.source_dir, args.database)
    except CsvImportError as error:
        print(f"CSV import failed: {error}", file=sys.stderr)
        return 1

    for record in records:
        print(f"{record.filename} -> raw.{record.table_name}: {record.row_count:,} rows")
    print(f"Imported {len(records)} files into {args.database.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
