"""Preview the local Olist DuckDB or run a SQL query."""

import argparse
import sys
from pathlib import Path

import duckdb


DATABASE_PATH = Path(__file__).resolve().parents[1] / ".olist" / "olist_raw.duckdb"
PREVIEW_QUERIES = (
    ("Raw tables", "SHOW TABLES FROM raw"),
    (
        "Order sample",
        "SELECT order_id, order_status, order_purchase_timestamp FROM raw.orders LIMIT 5",
    ),
    (
        "Imported files",
        "SELECT filename, row_count FROM raw.source_files ORDER BY filename",
    ),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sql", help="Run this SQL in place of the default preview.")
    args = parser.parse_args()
    queries = PREVIEW_QUERIES if args.sql is None else (("Query result", args.sql),)

    try:
        with duckdb.connect(str(DATABASE_PATH), read_only=True) as db:
            for title, sql in queries:
                result = db.sql(sql)
                print(title, flush=True)
                if result is None:
                    print("No result set.")
                else:
                    result.show()
    except duckdb.Error as error:
        print(f"DuckDB query failed: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
