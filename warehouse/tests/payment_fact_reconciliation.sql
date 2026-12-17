with source_payments as (
    select
        order_id,
        payment_sequential,
        count(*) as source_rows,
        sum(payment_value) as source_payment_value
    from {{ source('olist_raw', 'order_payments') }}
    group by order_id, payment_sequential
),

fact_payments as (
    select
        order_id,
        payment_sequential,
        count(*) as fact_rows,
        sum(payment_value) as fact_payment_value
    from {{ ref('fct_payments') }}
    group by order_id, payment_sequential
)

select
    order_id,
    payment_sequential,
    source_rows,
    fact_rows,
    source_payment_value,
    fact_payment_value
from source_payments
full outer join fact_payments using (order_id, payment_sequential)
where order_id is null
    or payment_sequential is null
    or source_rows is distinct from 1
    or fact_rows is distinct from 1
    or source_payment_value is distinct from fact_payment_value
