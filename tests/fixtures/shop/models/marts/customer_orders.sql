select
    customer_id,
    count(*) as order_count,
    sum(amount) as lifetime_value,
    min(ordered_at) as first_order_at
from {{ ref('stg_orders') }}
where status <> 'cancelled'
group by customer_id
