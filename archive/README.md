# Olist Dataset

This directory is reserved for the raw Olist CSV dataset.

The original CSV files are not included in this Git repository. Download the Olist Brazilian E-Commerce Public Dataset from its original distribution source and place the extracted CSV files in this directory.

The data import module expects the following 9 files:

- `olist_customers_dataset.csv`
- `olist_geolocation_dataset.csv`
- `olist_orders_dataset.csv`
- `olist_order_items_dataset.csv`
- `olist_order_payments_dataset.csv`
- `olist_order_reviews_dataset.csv`
- `olist_products_dataset.csv`
- `olist_sellers_dataset.csv`
- `product_category_name_translation.csv`

After placing the files here, run the import command from the project root:

```powershell
uv run --locked python -m olist_agent.import_csv --source-dir archive --database .olist/olist_raw.duckdb
```

The raw CSV files are excluded from Git to keep the repository lightweight. Please refer to the original dataset distributor for download terms and licensing information.