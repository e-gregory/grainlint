{{ config(materialized='incremental', unique_key=['user_id', 'activity_date'], incremental_strategy='delete+insert') }}
select
    user_id,
    cast(ts as date) as activity_date,
    count(*) as events
from {{ ref('stg_events') }}
{% if is_incremental() %}
where cast(ts as date) >= (select max(activity_date) from {{ this }})
{% endif %}
group by 1, 2
