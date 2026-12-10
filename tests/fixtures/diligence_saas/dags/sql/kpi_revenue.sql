-- Revenue invoiced in each month: every invoice line, recurring or not.
create table main.kpi_revenue as
select
    period,
    sum(amount) as revenue
from raw.invoice_lines
group by period
