select user_id, event_id, ts as last_seen_at, type as last_event_type
from {{ ref('stg_events') }}
qualify row_number() over (partition by user_id order by ts desc, event_id desc) = 1
