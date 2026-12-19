select 'order' as source, cast(order_id as varchar) as source_id, customer_id as user_id, ordered_at as happened_on
from {{ ref('stg_orders') }}
union all
select 'event' as source, event_id as source_id, user_id, cast(ts as date) as happened_on
from {{ ref('stg_events') }}
