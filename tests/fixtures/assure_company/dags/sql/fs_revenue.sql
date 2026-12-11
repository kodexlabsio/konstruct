-- Revenue for each fiscal period: every journal line posted to the revenue account.
create table main.fs_revenue as
select
    period,
    sum(amount) as revenue
from raw.journal_entries
where account = 'revenue'
group by period
