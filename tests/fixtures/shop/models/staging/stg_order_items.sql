select
    {{ surrogate_key(['order_id', 'line_no']) }} as order_item_id,
    order_id,
    line_no,
    product_id,
    qty,
    price
from {{ ref('raw_order_items') }}
