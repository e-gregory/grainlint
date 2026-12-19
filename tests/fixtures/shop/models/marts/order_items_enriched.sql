select
    i.order_item_id,
    i.order_id,
    i.line_no,
    o.customer_id,
    c.name as customer_name,
    p.sku,
    p.category,
    i.qty * i.price as line_amount
from {{ ref('stg_order_items') }} i
join {{ ref('stg_orders') }} o on o.order_id = i.order_id
left join {{ ref('stg_customers') }} c on c.customer_id = o.customer_id
left join {{ ref('stg_products') }} p on p.product_id = i.product_id
