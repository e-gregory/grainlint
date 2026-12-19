select customer_id, name, email, region, dbt_valid_from
from {{ ref('customers_snapshot') }}
where dbt_valid_to is null
