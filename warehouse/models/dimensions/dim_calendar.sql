with order_date_bounds as (
    select
        cast(min(order_purchase_timestamp) as date) as first_day,
        cast(max(order_purchase_timestamp) as date) as last_day
    from {{ source('olist_raw', 'orders') }}
),

calendar_days as (
    select cast(day_timestamp as date) as date_day
    from order_date_bounds
    cross join lateral generate_series(first_day, last_day, interval '1 day') as days(day_timestamp)
)

select
    date_day,
    cast(date_trunc('month', date_day) as date) as date_month
from calendar_days
