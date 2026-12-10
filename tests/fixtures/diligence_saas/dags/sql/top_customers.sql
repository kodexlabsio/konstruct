-- The ten largest customers of the latest month, for the counterparty's concentration check.
create table main.top_customers as
select email, revenue
from main.customer_revenue
where period = (select max(period) from main.customer_revenue)
order by revenue desc
limit 10
