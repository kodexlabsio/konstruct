-- One row per day: the money received, the payments behind it and their average.
create or replace table reporting.daily_summary as
select
    o.order_date,
    sum(p.amount) as revenue,
    count(*) as payments,
    sum(p.amount) / count(*) as avg_payment
from raw.orders as o
join raw.payments as p on p.order_id = o.order_id
where o.status <> 'cancelled'
group by o.order_date;
