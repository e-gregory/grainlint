-- one row per order, with paid and itemised totals pre-aggregated before joining
with paid as (
    select order_id, sum(amount) as paid_amount, count(*) as payment_count
    from {{ ref('stg_payments') }}
    group by order_id
),
items as (
    select order_id, sum(qty * price) as item_amount, sum(qty) as units
    from {{ ref('stg_order_items') }}
    group by order_id
)
select
    o.order_id,
    o.customer_id,
    o.amount,
    coalesce(paid.paid_amount, 0) as paid_amount,
    coalesce(items.item_amount, 0) as item_amount,
    items.units
from {{ ref('stg_orders') }} o
left join paid on paid.order_id = o.order_id
left join items on items.order_id = o.order_id
