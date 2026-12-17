with source_items as (
    select
        order_id,
        order_item_id,
        count(*) as source_rows,
        sum(price) as source_price,
        sum(freight_value) as source_freight_value
    from {{ source('olist_raw', 'order_items') }}
    group by order_id, order_item_id
),

fact_items as (
    select
        order_id,
        order_item_id,
        count(*) as fact_rows,
        sum(price) as fact_price,
        sum(freight_value) as fact_freight_value
    from {{ ref('fct_order_items') }}
    group by order_id, order_item_id
)

select
    order_id,
    order_item_id,
    source_rows,
    fact_rows,
    source_price,
    fact_price,
    source_freight_value,
    fact_freight_value
from source_items
full outer join fact_items using (order_id, order_item_id)
where order_id is null
    or order_item_id is null
    or source_rows is distinct from 1
    or fact_rows is distinct from 1
    or source_price is distinct from fact_price
    or source_freight_value is distinct from fact_freight_value
