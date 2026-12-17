select order_id, customer_state, ordered_on
from (
    values
        (1, 'SP', date '2018-01-01'),
        (2, 'SP', date '2018-01-02'),
        (3, 'RJ', date '2018-01-02')
) as orders(order_id, customer_state, ordered_on)
