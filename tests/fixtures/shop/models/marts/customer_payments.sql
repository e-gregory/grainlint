-- declared (in the yml) as one row per customer, but it is one row per payment
select
    c.customer_id,
    c.name,
    o.order_id,
    p.payment_id,
    p.amount
from {{ ref('stg_customers') }} c
join {{ ref('stg_orders') }} o on o.customer_id = c.customer_id
join {{ ref('stg_payments') }} p on p.order_id = o.order_id
