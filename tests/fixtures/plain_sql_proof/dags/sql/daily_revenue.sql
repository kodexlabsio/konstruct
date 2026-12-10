-- The same revenue, one row per day an order was placed.
create table main.daily_revenue as
select
    o.placed_on as day,
    sum(p.amount) as revenue
from main.stg_payments p
join raw.orders o on o.id = p.order_id
where o.status <> 'cancelled'
group by o.placed_on
