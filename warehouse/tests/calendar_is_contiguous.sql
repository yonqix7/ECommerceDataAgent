with order_date_bounds as (
    select
        cast(min(order_purchase_timestamp) as date) as first_order_day,
        cast(max(order_purchase_timestamp) as date) as last_order_day
    from {{ source('olist_raw', 'orders') }}
),

calendar_bounds as (
    select min(date_day) as first_day, max(date_day) as last_day, count(*) as day_count
    from {{ ref('dim_calendar') }}
)

select *
from order_date_bounds
cross join calendar_bounds
where first_day is distinct from first_order_day
    or last_day is distinct from last_order_day
    or day_count <> coalesce(date_diff('day', first_order_day, last_order_day) + 1, 0)
