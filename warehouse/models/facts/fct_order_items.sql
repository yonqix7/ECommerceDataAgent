select
    items.order_id,
    items.order_item_id,
    items.product_id,
    items.seller_id,
    items.shipping_limit_date,
    items.price,
    items.freight_value,
    orders.customer_id,
    orders.order_purchase_date
from {{ source('olist_raw', 'order_items') }} as items
left join {{ ref('fct_orders') }} as orders on items.order_id = orders.order_id
