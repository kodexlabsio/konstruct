-- Cost of sales for each fiscal period: every journal line posted to the cost of sales account.
create table main.fs_cost_of_sales as
select
    period,
    sum(amount) as cost_of_sales
from raw.journal_entries
where account = 'cost_of_sales'
group by period
