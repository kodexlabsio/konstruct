-- ARR as the board pack has always reported it: the month's invoiced amount, annualised.
create table main.kpi_arr as
select
    period,
    sum(amount) * 12 as arr
from raw.invoice_lines
group by period
