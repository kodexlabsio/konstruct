-- Revenue as finance reports it: settled payments on orders that were not cancelled.
create table main.revenue as
select
    sum(p.amount) as total_revenue,
    count(*) as payments,
    sum(p.amount) / count(*) as revenue_per_payment,
    max(p.amount) as largest_payment
from main.stg_payments p
join raw.orders o on o.id = p.order_id
where o.status <> 'cancelled'
