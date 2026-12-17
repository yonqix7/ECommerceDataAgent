with source_counts as (
    select order_id, count(*) as source_rows
    from {{ source('olist_raw', 'orders') }}
    group by order_id
),

fact_counts as (
    select order_id, count(*) as fact_rows
    from {{ ref('fct_orders') }}
    group by order_id
)

select
    order_id,
    source_rows,
    fact_rows
from source_counts
full outer join fact_counts using (order_id)
where order_id is null
    or source_rows is distinct from 1
    or fact_rows is distinct from 1
