select
    id as order_id,
    customer_id,
    status,
    amount,
    cast(ordered_at as date) as ordered_at
from {{ ref('raw_orders') }}
where amount >= {{ var('min_amount') }}
