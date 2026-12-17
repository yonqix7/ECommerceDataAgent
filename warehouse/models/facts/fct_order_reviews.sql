with latest_valid_reviews as (
    select
        order_id,
        review_id,
        review_score,
        review_creation_date,
        review_answer_timestamp
    from {{ source('olist_raw', 'order_reviews') }}
    where review_score between 1 and 5
    qualify row_number() over (
        partition by order_id
        order by
            review_answer_timestamp desc nulls last,
            review_id asc nulls last,
            review_creation_date desc nulls last,
            review_score asc
    ) = 1
)

select
    reviews.*,
    orders.customer_id,
    orders.order_purchase_date
from latest_valid_reviews as reviews
left join {{ ref('fct_orders') }} as orders on reviews.order_id = orders.order_id
