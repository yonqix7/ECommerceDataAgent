select
    payments.order_id,
    payments.payment_sequential,
    payments.payment_type,
    payments.payment_installments,
    payments.payment_value,
    orders.customer_id,
    orders.order_purchase_date
from {{ source('olist_raw', 'order_payments') }} as payments
left join {{ ref('fct_orders') }} as orders on payments.order_id = orders.order_id
