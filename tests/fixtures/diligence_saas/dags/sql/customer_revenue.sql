-- Revenue per customer and month.
create table main.customer_revenue as
select
    l.period,
    l.customer_id,
    c.email,
    sum(l.amount) as revenue
from raw.invoice_lines l
join raw.customers c on c.customer_id = l.customer_id
group by l.period, l.customer_id, c.email
