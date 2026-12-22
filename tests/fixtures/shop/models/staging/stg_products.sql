select id as product_id, sku, category
from {{ ref('raw_products') }}
