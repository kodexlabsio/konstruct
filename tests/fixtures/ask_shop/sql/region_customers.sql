-- Customers and their orders, by region.
create table main.region_customers as
select
    c.region,
    count(distinct c.id) as customers,
    count(o.order_id) as orders
from read_csv('data/customers.csv') c
left join main.orders o on o.customer_id = c.id
group by c.region
