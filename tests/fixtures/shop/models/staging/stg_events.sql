-- the raw feed delivers some events twice: keep one row per event
select event_id, user_id, ts, type
from {{ ref('raw_events') }}
qualify row_number() over (partition by event_id order by ts) = 1
