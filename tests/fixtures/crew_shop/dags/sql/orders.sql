-- One row per order with the payments made against it.
create table main.orders as
select
    o.id as order_id,
    o.customer_id,
    cast(o.ordered_at as date) as ordered_at,
    o.status,
    coalesce(sum(p.amount), 0) as amount
from read_csv('data/orders.csv') o
left join main.stg_payments p on p.order_id = o.id
group by o.id, o.customer_id, o.ordered_at, o.status
