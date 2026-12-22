select
    id as customer_id,
    name,
    lower(email) as email,
    region
from {{ ref('raw_customers') }}
