select
    items.order_id,
    items.order_item_id,
    count(*) as joined_rows,
    count(orders.order_id) as order_matches,
    count(products.product_id) as product_matches,
    count(sellers.seller_id) as seller_matches
from {{ source('olist_raw', 'order_items') }} as items
left join {{ source('olist_raw', 'orders') }} as orders
    on items.order_id = orders.order_id
left join {{ ref('dim_products') }} as products
    on items.product_id = products.product_id
left join {{ ref('dim_sellers') }} as sellers
    on items.seller_id = sellers.seller_id
left join {{ ref('dim_geography') }} as seller_geography
    on sellers.seller_zip_code_prefix = seller_geography.zip_code_prefix
group by items.order_id, items.order_item_id
having items.order_id is null
    or items.order_item_id is null
    or joined_rows <> 1
    or order_matches <> 1
    or product_matches <> 1
    or seller_matches <> 1
