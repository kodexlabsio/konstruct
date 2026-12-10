-- Gross margin: invoiced revenue less the cost of delivering it, over the revenue.
create table main.kpi_margin as
select
    period,
    (sum(amount) - sum(cost)) / sum(amount) as gross_margin
from raw.invoice_lines
group by period
