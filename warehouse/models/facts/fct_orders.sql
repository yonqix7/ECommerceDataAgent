with orders as (
    select
        order_id,
        customer_id,
        order_status,
        cast(order_purchase_timestamp as date) as order_purchase_date,
        cast(order_delivered_customer_date as date) as order_delivered_customer_date,
        cast(order_estimated_delivery_date as date) as order_estimated_delivery_date,
        coalesce(order_status = 'delivered', false)
            and order_delivered_customer_date is not null
            and order_estimated_delivery_date is not null as is_delivery_eligible
    from {{ source('olist_raw', 'orders') }}
)

select
    orders.*,
    is_delivery_eligible
        and order_delivered_customer_date > order_estimated_delivery_date as is_delivery_late,
    customers.customer_unique_id
from orders
left join {{ ref('dim_customers') }} as customers using (customer_id)
