-- BUG (kept on purpose): joining payments and items directly multiplies them with each other,
-- so both sums are inflated for orders with several payments and several lines.
select
    o.order_id,
    sum(p.amount) as paid_amount,
    sum(i.qty * i.price) as item_amount,
    sum(o.amount) as order_amount
from {{ ref('stg_orders') }} o
left join {{ ref('stg_payments') }} p on p.order_id = o.order_id
left join {{ ref('stg_order_items') }} i on i.order_id = o.order_id
group by o.order_id
