select
    c.region,
    o.status,
    count(*) as orders,
    sum(o.amount) as amount
from {{ ref('stg_orders') }} o
join {{ ref('stg_customers') }} c on c.customer_id = o.customer_id
group by all
