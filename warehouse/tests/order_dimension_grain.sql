select
    orders.order_id,
    count(*) as joined_rows,
    count(customers.customer_id) as customer_matches,
    count(calendar.date_day) as calendar_matches
from {{ source('olist_raw', 'orders') }} as orders
left join {{ ref('dim_customers') }} as customers
    on orders.customer_id = customers.customer_id
left join {{ ref('dim_geography') }} as customer_geography
    on customers.customer_zip_code_prefix = customer_geography.zip_code_prefix
left join {{ ref('dim_calendar') }} as calendar
    on cast(orders.order_purchase_timestamp as date) = calendar.date_day
group by orders.order_id
having orders.order_id is null
    or joined_rows <> 1
    or customer_matches <> 1
    or calendar_matches <> 1
