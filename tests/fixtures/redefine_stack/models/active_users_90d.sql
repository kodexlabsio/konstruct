{{ config(materialized='table') }}

-- Same meaning as active customers, written the other way round.
select
    count(distinct o.customer_id) as active_users_90d
from {{ source('raw', 'orders') }} as o
where current_date - 90 <= o.order_date
