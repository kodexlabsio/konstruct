-- Deferred revenue at the end of each fiscal period: amounts billed for service not yet given.
create table main.fs_deferred_revenue as
select
    period,
    sum(amount) as deferred_revenue
from raw.deferred_revenue
group by period
