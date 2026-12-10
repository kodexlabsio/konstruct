-- One row per order with the money received for it; cancelled orders do not count.
create or replace table reporting.order_revenue as
select
    o.order_id,
    o.order_date,
    o.channel,
    o.coupon_code,
    o.status,
    coalesce(sum(p.amount), 0) as revenue
from raw.orders as o
left join raw.payments as p on p.order_id = o.order_id
where o.status <> 'cancelled'
group by o.order_id, o.order_date, o.channel, o.coupon_code, o.status;
