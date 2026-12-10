-- Revenue by month: payments on orders that were not cancelled.
create table main.monthly_revenue as
select
    date_trunc('month', ordered_at) as month,
    sum(amount) as revenue,
    count(*) as orders
from main.orders
where status <> 'cancelled'
group by 1
