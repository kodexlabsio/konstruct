-- Concentration: the largest customer's share of the month's revenue.
create table main.kpi_concentration as
select
    period,
    max(revenue) / sum(revenue) as largest_customer_share
from main.customer_revenue
group by period
