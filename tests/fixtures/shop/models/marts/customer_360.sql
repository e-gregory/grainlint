select
    c.customer_id,
    c.name,
    c.region,
    co.order_count,
    co.lifetime_value,
    le.last_seen_at
from {{ ref('stg_customers') }} c
left join {{ ref('customer_orders') }} co on co.customer_id = c.customer_id
left join {{ ref('latest_event') }} le on le.user_id = c.customer_id
